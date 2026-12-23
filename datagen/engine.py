"""跑批引擎：State 容器 / 每日流水线 / 缓冲落库 / init+daily 两模式。

init : 一次性生成 2024-01-01 ~ 2026-12-21 全量历史（主数据 + 期初库存 + 逐日状态机）。
daily: 每日生成当天数据（cron 23:00）。核心是跨进程状态恢复——从 DB 回读
       SKU/会员/员工/在途订单/退款/库存/账户/月序列，与 init 连续运行等价。

用法:
    python -m datagen.engine init [--force] [--no-schema]
    python -m datagen.engine daily [--date YYYY-MM-DD]
    python -m datagen.engine status
"""
import argparse
import datetime as dt
import json
import logging
import random
import sys
import time
from collections import defaultdict

from . import config
from . import db
from . import util
from . import gen_master, gen_sales, gen_logistics, gen_hr, gen_finance
from .cols import COLS
from .gen_finance import Finance
from .gen_logistics import Inventory, WH_SHARE
from .gen_sales import MemberStore, region_id

LOG = logging.getLogger('datagen')
SCHEMA_PATH = __file__.replace('\\', '/').rsplit('/datagen/', 1)[0] \
    + '/sql/source/schema_v2.sql'

# buf 插入键 → (库, 表)。生成器实际只写这 14 个插入键 + 6 个更新队列键。
BUF_TARGET = {
    'order': ('sales', 't_order'),
    'item': ('sales', 't_order_item'),
    'payment': ('sales', 't_payment'),
    'refund': ('sales', 't_refund'),
    'shipment': ('logistics', 't_shipment'),
    'tracking': ('logistics', 't_tracking'),
    'inv_txn': ('logistics', 't_inventory_txn'),
    'attendance': ('hr', 't_attendance'),
    'payroll': ('hr', 't_payroll'),
    'claim': ('finance', 't_expense_claim'),
    'voucher': ('finance', 't_voucher'),
    'ventry': ('finance', 't_voucher_entry'),
    'settlement': ('finance', 't_settlement'),
    'invoice': ('finance', 't_invoice'),
}
ID_TABLES = BUF_TARGET   # nid 序列水位恢复：同一组表
UPD_KEYS = ('order_upd', 'item_upd', 'refund_upd', 'payment_refund',
            'shipment_upd', 'claim_upd')
CITY_WH = {'杭州': 1, '上海': 2, '天津': 3, '广州': 4, '武汉': 5, '成都': 6}
FIN_DEPTS = (7, 72)                # 职能中心 / 财务组
OPS_DEPTS = (5, 51, 52, 53, 54)    # 供应链中心及子部门

_DAY_STATS_ZERO = {
    'sales_amt': 0.0, 'freight_amt': 0.0, 'paid_cnt': 0,
    'refund_amt': 0.0, 'refund_cnt': 0,
    'cogs': 0.0, 'purchase_amt': 0.0,
    'payroll': None, 'expense_paid': None,
}


class State:
    """跨日共享状态。init 模式内存累积；daily 模式启动时 _load_state 从 DB 恢复。"""

    def __init__(self):
        self.buf = defaultdict(list)
        self._seq = {}
        self.nid = lambda t: (self._seq.__setitem__(t, self._seq.get(t, 0) + 1),
                              self._seq[t])[1]
        self.ids = util.IdSeq()
        # sales
        self.members = MemberStore()
        self.active_pool = []
        self.touched_members = set()
        self.open_orders = {}
        self.open_refunds = {}
        self.item_index = {}
        self.refund_queue = []
        self.day_stats = dict(_DAY_STATS_ZERO, expense_paid={})
        self.month_gmv = 0.0
        self.last_month_gmv = 0.0
        self.picker = None
        self.sku_cum_cache = (None, None, None)
        self.sku_cost = {}
        self.sku_sold = {}
        # logistics
        self.inv = Inventory()
        # hr / finance
        self.emps = []
        self.emps_active = []
        self.fin_emps = []          # 财务人员 emp_id 列表（凭证 maker/auditor 抽样）
        self.ops_by_wh = {}
        self.ops_any = []
        self.att_stats = {}         # '%Y%m' -> {emp_id: [late_min, absent, ot_h]}
        self.prior_salary = {}
        self.open_claims = {}       # cid -> {status, etype, amt, dept_dt, fin_dt, pay_dt, reject}
        self.settle_acc = {'alipay': {'gross': 0.0, 'cnt': 0, 'refund': 0.0},
                           'wechat': {'gross': 0.0, 'cnt': 0, 'refund': 0.0}}
        self.acct_bal = {}
        self.subject_name = {}
        self.today_str = None
        self.mode = 'init'
        self.rows_written = 0


def _reset_day(st: State, D: dt.date):
    st.day_stats = dict(_DAY_STATS_ZERO, expense_paid={})
    st.today_str = util.fmt(dt.datetime(D.year, D.month, D.day, 23, 59, 59))
    st.sku_cum_cache = (None, None, None)
    st.touched_members = set()


# ---------------------------------------------------------------- 每日流水线
def daily_ctx(st: State, D: dt.date):
    """当日活跃员工分组（init/daily 通用）。"""
    ordn = D.toordinal()
    st.emps_active = [e for e in st.emps
                      if e['hire_ord'] <= ordn
                      and (e['leave_ord'] is None or e['leave_ord'] >= ordn)]
    st.fin_emps = [e['id'] for e in st.emps_active if e['dept'] in FIN_DEPTS] or [1]
    st.ops_by_wh = defaultdict(list)
    for e in st.emps_active:
        if e['dept'] in OPS_DEPTS:
            wh = CITY_WH.get(e['city'])
            if wh:
                st.ops_by_wh[wh].append(e['id'])
    st.ops_any = [e['id'] for e in st.emps_active if e['dept'] in OPS_DEPTS] or [0]


def run_day(conn, st: State, fin: Finance, D: dt.date, mgen, final: bool = False) -> int:
    """生成单日数据（gen_* 写 st.buf + 内存推进），flush 落库，返回当日新增行数。"""
    before = st.rows_written
    _reset_day(st, D)
    daily_ctx(st, D)

    if D.day == 1:                      # GMV 月滚动（发薪提成用上月）
        st.last_month_gmv = st.month_gmv
        st.month_gmv = 0.0

    rng_m = util.day_rng(D, 'member')
    rng_s = util.day_rng(D, 'sales')
    rng_l = util.day_rng(D, 'logi')
    rng_h = util.day_rng(D, 'hr')
    rng_f = util.day_rng(D, 'fin')

    # 会员注册（MemberGen 直接入库）→ 内存索引
    rows = mgen.gen_day(conn, D, rng_m)
    if rows:
        st.members.register(D.toordinal(),
                            [r[3] for r in rows], [r[4] for r in rows],
                            [region_id(r[10], r[11], r[12]) for r in rows])
        st.rows_written += len(rows)

    # 销售：订单 + 状态机推进（hooks 联动物流扣减/回补）
    gen_sales.create_day_orders(conn, st, D, rng_s, mgen)
    gen_logistics.purchase_day(st, D, rng_l)
    hooks = {
        'inventory_out': gen_logistics.inventory_out,
        'inventory_return': gen_logistics.inventory_return,
        # 退款凭证不逐笔记：金额已入 day_stats['refund_amt']，daily_vouchers 汇总红冲
        'refund_voucher': lambda st_, D_, rng_, o_, r_: None,
    }
    gen_sales.advance(conn, st, D, rng_s, hooks)
    gen_logistics.transfer_day(st, D, rng_l)
    gen_logistics.stocktake_day(st, D, rng_l)

    # HR
    gen_hr.gen_attendance(st, D, rng_h)
    if D.day == config.PAY_DAY:
        gen_hr.gen_payroll(st, D, rng_h, conn)

    # 财务：报销推进(付款入当日凭证) → 新报销 → 平台结算 → 发票 → 记账凭证
    gen_finance.advance_claims(st, D, rng_f)
    gen_finance.gen_claims(st, D, rng_f)
    gen_finance.settle_day(fin, st, D, rng_f)
    fin.gen_invoices_day(st, D, rng_f)
    gen_finance.daily_vouchers(fin, st, D, rng_f)

    flush_day(conn, st, D, final)
    purge(st, D)
    return st.rows_written - before


def flush_day(conn, st: State, D: dt.date, final: bool = False):
    """缓冲批量落库 + UPDATE 队列消费 + 会员/库存快照。"""
    pending = {k: st.buf.pop(k) for k in list(st.buf.keys())}
    for key, rows in pending.items():
        if not rows or key in UPD_KEYS or key not in BUF_TARGET:
            continue
        schema, table = BUF_TARGET[key]
        st.rows_written += db.bulk_insert(
            conn, schema, table, COLS[f'{schema}.{table}'], rows)

    cur = conn.cursor()
    # ---- 销售域 UPDATE
    for status, ts, oid, extra in pending.get('order_upd', []):
        if status == 3:
            cur.execute("UPDATE `sales`.`t_order` SET order_status=3, ship_time=%s,"
                        " warehouse_id=%s, updated_at=%s WHERE id=%s",
                        (ts, extra, ts, oid))
        elif status == 4:
            cur.execute("UPDATE `sales`.`t_order` SET order_status=4, finish_time=%s,"
                        " updated_at=%s WHERE id=%s", (ts, ts, oid))
        elif status == 41:
            cur.execute("UPDATE `sales`.`t_order` SET order_status=4, updated_at=%s"
                        " WHERE id=%s", (ts, oid))
        elif status == 5:
            cur.execute("UPDATE `sales`.`t_order` SET order_status=5, cancel_time=%s,"
                        " updated_at=%s WHERE id=%s", (ts, ts, oid))
        elif status == 6:
            cur.execute("UPDATE `sales`.`t_order` SET order_status=6, updated_at=%s"
                        " WHERE id=%s", (ts, oid))

    for s, amt, iid in pending.get('item_upd', []):
        cur.execute("UPDATE `sales`.`t_order_item` SET refund_status=%s, refund_amount=%s,"
                    " updated_at=%s WHERE id=%s", (s, amt, st.today_str, iid))

    for status, ts, rid in pending.get('refund_upd', []):
        col = {1: 'audit_time', 2: 'refund_time', 3: 'audit_time'}[status]
        cur.execute(f"UPDATE `sales`.`t_refund` SET status={status}, {col}=%s,"
                    " updated_at=%s WHERE id=%s", (ts, ts, rid))

    for _s, oid in pending.get('payment_refund', []):
        cur.execute("UPDATE `sales`.`t_payment` SET pay_status=3, updated_at=%s"
                    " WHERE order_id=%s AND pay_status=1",
                    (st.today_str, oid))

    st.rows_written += gen_sales.flush_member_updates(conn, st) or 0

    # ---- 物流域 UPDATE + 库存快照（每 7 天 / 月末 / 批次最后一天）
    for _s, ts, shid in pending.get('shipment_upd', []):
        cur.execute("UPDATE `logistics`.`t_shipment` SET ship_status=5, sign_time=%s,"
                    " updated_at=%s WHERE id=%s", (ts, ts, shid))

    if final or D.day % 7 == 0 or (D + dt.timedelta(days=1)).day == 1:
        st.rows_written += gen_logistics.flush_snapshot(conn, st, D)

    # ---- 财务域 UPDATE + 账户余额
    for status, ts, cid in pending.get('claim_upd', []):
        if status == 1:
            cur.execute("UPDATE `finance`.`t_expense_claim` SET status=1, updated_at=%s"
                        " WHERE id=%s", (ts, cid))
        elif status in (2, 3):
            auditor = st.fin_emps[cid % len(st.fin_emps)]
            cur.execute("UPDATE `finance`.`t_expense_claim` SET status=%s, audit_date=%s,"
                        " auditor_id=%s, updated_at=%s WHERE id=%s",
                        (status, ts[:10], auditor, ts, cid))
        elif status == 4:
            cur.execute("UPDATE `finance`.`t_expense_claim` SET status=4, pay_date=%s,"
                        " updated_at=%s WHERE id=%s", (ts[:10], ts, cid))

    for acct_id, bal in st.acct_bal.items():
        cur.execute("UPDATE `finance`.`t_account` SET balance=%s, updated_at=%s"
                    " WHERE id=%s", (util.round2(bal), st.today_str, acct_id))

    conn.commit()
    cur.close()


def purge(st: State, D: dt.date):
    """内存清理：超退款窗口的完成订单 / 终态退款 / 过期队列。"""
    cut = (D - dt.timedelta(days=config.REFUND_WINDOW_D + 2)).toordinal()
    for oid in [oid for oid, o in st.open_orders.items()
                if o['status'] == 4 and o.get('finish_dt')
                and o['finish_dt'].date().toordinal() < cut]:
        st.open_orders.pop(oid)
        st.item_index.pop(oid, None)
    st.open_refunds = {rid: r for rid, r in st.open_refunds.items()
                       if r['status'] in (0, 1)}
    st.refund_queue = sorted(e for e in st.refund_queue if e[0] >= D.toordinal())


# ---------------------------------------------------------------- init 模式
def seed_inventory(conn, st: State, rng: random.Random):
    """期初库存：2023-12-31 各仓铺底（期初入库流水 + 库存快照）。"""
    d0 = config.HISTORY_START - dt.timedelta(days=1)
    ts = '2023-12-31 08:00:00'
    op = st.ops_any[0] if st.ops_any else 0
    rows = []
    for wh, share in WH_SHARE.items():
        for sku in st.picker.skus:
            if sku['created_ord'] > d0.toordinal():
                continue
            if rng.random() > config.WAREHOUSE_SKU_RATIO:
                continue
            qty = int(min(1.0, share * 3) * rng.paretovariate(1.5) * 60) + 20
            st.inv.bal[(wh, sku['id'])] = qty
            rows.append((st.nid('inv_txn'), wh, sku['id'], 1, 1, qty, 0, qty,
                         'PO-INIT', op, ts, ts, ts))
    st.rows_written += db.bulk_insert(
        conn, 'logistics', 't_inventory_txn',
        COLS['logistics.t_inventory_txn'], rows)
    gen_logistics.flush_snapshot(conn, st, d0)
    LOG.info('期初库存铺底: %s 条入库流水', f'{len(rows):,}')


def truncate_all(conn):
    cur = conn.cursor()
    cur.execute('SET FOREIGN_KEY_CHECKS=0')
    for schema, table in \
            [('sales', t) for t in
             ['t_member', 't_category', 't_product', 't_product_sku', 't_order',
              't_order_item', 't_payment', 't_refund', 't_datagen_log']] + \
            [('logistics', t) for t in
             ['t_warehouse', 't_inventory', 't_inventory_txn',
              't_shipment', 't_tracking']] + \
            [('hr', t) for t in
             ['t_department', 't_position', 't_employee', 't_attendance', 't_payroll']] + \
            [('finance', t) for t in
             ['t_subject', 't_account', 't_voucher', 't_voucher_entry', 't_settlement',
              't_invoice', 't_expense_claim']]:
        cur.execute(f'TRUNCATE TABLE `{schema}`.`{table}`')
    cur.execute('SET FOREIGN_KEY_CHECKS=1')
    conn.commit()
    cur.close()


def run_init(conn, force: bool = False, apply_schema: bool = True, verbose: bool = True):
    _setup_log(verbose)
    if apply_schema:
        db.apply_schema(conn, SCHEMA_PATH)
        LOG.info('schema 已应用: %s', SCHEMA_PATH)
    if db.day_done_check(conn, config.HISTORY_END, 'init') and not force:
        LOG.warning('init 已有成功记录；重跑请加 --force（TRUNCATE 全部业务表）')
        return
    if force:
        LOG.info('--force: TRUNCATE 全部业务表 ...')
        truncate_all(conn)

    db.log_start(conn, config.HISTORY_END, 'init')
    st = State()
    st.mode = 'init'
    st.ids = util.IdSeq(loader=lambda p, d: db.last_seq_of_day(conn, p, d))
    t0 = time.time()
    try:
        m = gen_master.gen_master(conn, verbose)
        st.emps = m['employees']
        daily_ctx(st, config.HISTORY_START)
        st.sku_cost = {s['id']: s['cost'] for s in m['skus']}
        st.subject_name = {code: row[2] for code, row in m['subjects'].items()}
        st.picker = gen_sales.SkuPicker(m['skus'])
        seed_inventory(conn, st, random.Random(config.BASE_SEED + 99))

        fin = Finance(st)
        mgen = gen_master.MemberGen()
        total_days = (config.HISTORY_END - config.HISTORY_START).days + 1
        for i, D in enumerate(util.daterange(config.HISTORY_START, config.HISTORY_END), 1):
            run_day(conn, st, fin, D, mgen, final=(i == total_days))
            if i % 30 == 0 or i == total_days:
                el = time.time() - t0
                LOG.info('进度 %s/%s 天 (%.0f%%) | 累计 %s 行 | %.0fs | %.0f 行/s',
                         i, total_days, i / total_days * 100,
                         f'{st.rows_written:,}', el, st.rows_written / max(el, 1))
        db.log_finish(conn, config.HISTORY_END, 'init', st.rows_written)
        LOG.info('=== init 完成: %s 天 / %s 行 / %.0f 秒 ===',
                 total_days, f'{st.rows_written:,}', time.time() - t0)
    except Exception as e:
        conn.rollback()
        _log_fail(conn, config.HISTORY_END, 'init', st, e)
        raise


# ---------------------------------------------------------------- daily 模式
def _load_state(conn, st: State, fin: Finance, D: dt.date):
    """daily 启动：从 DB 恢复全部跨日状态，返回 MemberGen。"""
    t0 = time.time()
    st.mode = 'daily'

    # 1) 自增 id 水位 + 当日业务单号序列
    for t, (schema, table) in ID_TABLES.items():
        r = db.query_one(conn, f'SELECT COALESCE(MAX(id),0) FROM `{schema}`.`{table}`')
        st._seq[t] = int(r[0])
    for pre in ('SO', 'PA', 'RF', 'SH', 'EX', 'PO', 'TR'):
        st.ids.load(pre, D, db.last_seq_of_day(conn, pre, D))

    # 2) SKU（pop 用确定性近似——仅影响抽样权重，不影响正确性）
    rows = db.query(conn,
                    "SELECT s.id, s.product_id, p.unit, s.sku_name, s.spec_json,"
                    " s.sale_price, s.cost_price, s.weight_g, s.created_at,"
                    " c.id, c.category_name"
                    " FROM sales.t_product_sku s"
                    " JOIN sales.t_product p ON s.product_id = p.id"
                    " JOIN sales.t_category c ON p.category_id = c.id"
                    " WHERE s.is_deleted = 0 AND s.status = 1")
    skus, skus_by_id = [], {}
    for r in rows:
        sku = {'id': r[0], 'pid': r[1], 'unit': r[2], 'name': r[3],
               'spec': json.loads(r[4]).get('规格', '默认'),
               'price': float(r[5]), 'cost': float(r[6]), 'weight': int(r[7]),
               'created_ord': r[8].date().toordinal(), 'leaf': r[9], 'leaf_name': r[10],
               'pop': min(100.0,
                          random.Random(config.BASE_SEED + r[0] * 13).paretovariate(1.35))}
        skus.append(sku)
        skus_by_id[sku['id']] = sku
    st.picker = gen_sales.SkuPicker(skus)
    st.sku_cost = {s['id']: s['cost'] for s in skus}

    # 3) 员工（+ PAY_DAY 时恢复上月考勤累计）
    rows = db.query(conn,
                    "SELECT e.id, e.dept_id, e.position_id, p.position_level,"
                    " e.hire_date, e.leave_date, e.work_city"
                    " FROM hr.t_employee e JOIN hr.t_position p ON e.position_id = p.id"
                    " WHERE e.is_deleted = 0")
    st.emps = [{'id': r[0], 'dept': r[1], 'pos': r[2], 'level': r[3], 'city': r[6],
                'hire_ord': r[4].toordinal(),
                'leave_ord': r[5].toordinal() if r[5] else None} for r in rows]
    if D.day == config.PAY_DAY:
        pm_last = D.replace(day=1) - dt.timedelta(days=1)
        ym = f'{pm_last.year}{pm_last.month:02d}'
        ms = st.att_stats.setdefault(ym, {})
        for r in db.query(conn,
                          "SELECT emp_id, SUM(late_minutes),"
                          " SUM(CASE attend_status WHEN 4 THEN 1 ELSE 0 END),"
                          " SUM(overtime_hours) FROM hr.t_attendance"
                          " WHERE attend_date >= %s AND attend_date <= %s"
                          " GROUP BY emp_id",
                          (pm_last.replace(day=1), pm_last)):
            ms[int(r[0])] = [int(r[1] or 0), int(r[2] or 0), float(r[3] or 0)]

    # 4) 会员（数组直填 + 消费/次数聚合 + 近 90 天复购池）
    rows = db.query(conn,
                    'SELECT id, real_name, phone, province, city, district,'
                    ' register_time FROM sales.t_member ORDER BY id')
    store = st.members
    store.reg_ords.extend(r[6].date().toordinal() for r in rows)
    store.names = [r[1] for r in rows]
    store.phones = [r[2] for r in rows]
    store.region_ids.extend(region_id(r[3], r[4], r[5]) for r in rows)
    max_mid = rows[-1][0] if rows else 0
    store.ensure_count(max_mid + 1)
    for r in db.query(conn,
                      "SELECT member_id, COUNT(*), COALESCE(SUM(pay_amount),0)"
                      " FROM sales.t_order WHERE order_status IN (2,3,4,6)"
                      " GROUP BY member_id"):
        mid = int(r[0])
        store.count[mid - 1] = int(r[1])
        store.spend[mid] = float(r[2])
        store.bought.add(mid)
    st.active_pool = [int(r[0]) for r in db.query(
        conn, "SELECT member_id FROM sales.t_order WHERE order_status IN (2,3,4,6)"
              " AND order_time >= %s", (D - dt.timedelta(days=90),))]
    max_no = 0
    r = db.query_one(conn, 'SELECT MAX(member_no) FROM sales.t_member')
    if r and r[0]:
        max_no = int(str(r[0])[2:])
    mgen = gen_master.MemberGen(max_mid + 1, max_no + 1)

    # 5) GMV：上月全量 + 本月至今
    pm_first = D.replace(day=1)
    lm_first = (pm_first - dt.timedelta(days=1)).replace(day=1)
    st.last_month_gmv = float(db.query_one(
        conn, "SELECT COALESCE(SUM(pay_amount),0) FROM sales.t_order"
              " WHERE order_status IN (2,3,4,6) AND pay_time >= %s AND pay_time < %s",
        (lm_first, pm_first))[0])
    st.month_gmv = float(db.query_one(
        conn, "SELECT COALESCE(SUM(pay_amount),0) FROM sales.t_order"
              " WHERE order_status IN (2,3,4,6) AND pay_time >= %s", (pm_first,))[0])

    # 6) 在途订单（45 天窗口）+ 行 / 运单 / 支付渠道 / 退款
    since = D - dt.timedelta(days=45)
    orows = db.load_open_orders(conn, since)
    oids = [r[0] for r in orows]
    pay_chan, ship_map = {}, {}
    item_map = defaultdict(list)
    for ci in range(0, len(oids), 500):
        part = oids[ci:ci + 500]
        fmt = ','.join(['%s'] * len(part))
        for r in db.query(conn, f"SELECT order_id, pay_channel FROM sales.t_payment"
                                f" WHERE order_id IN ({fmt})", part):
            pay_chan.setdefault(int(r[0]), r[1])
        for r in db.query(conn, f"SELECT order_id, id, carrier_code, tracking_no,"
                                f" ship_time FROM logistics.t_shipment"
                                f" WHERE order_id IN ({fmt})", part):
            ship_map[int(r[0])] = r
        for r in db.load_order_items(conn, part):
            item_map[int(r[1])].append(r)
    refunded_oids = {int(r[0]) for r in
                     db.query(conn, 'SELECT DISTINCT order_id FROM sales.t_refund')}

    for r in orows:
        oid, ono, mid, status = r[0], r[1], r[2], r[3]
        prov, city = r[10], r[11]
        it_rows = item_map.get(oid, [])
        if not it_rows:
            continue
        rng_o = random.Random(config.BASE_SEED + oid * 7)
        items, item_names = [], []
        for row in it_rows:
            sku = skus_by_id.get(int(row[2]))
            if not sku:
                continue
            items.append((sku['id'], int(row[3]), float(row[4]), sku['cost']))
            item_names.append((sku['name'], sku['spec'], sku['weight']))
        o = {'no': ono, 'mid': mid, 'status': status,
             'odt': r[9], 'pay_dt': r[8], 'cancel_due': None,
             'total': float(r[4]), 'disc': float(r[7]),
             'freight': float(r[6]), 'pay': float(r[5]),
             'prov': prov, 'city': city, 'dist': r[12] or '', 'addr': r[13] or '',
             'rname': r[14] or '', 'rphone': r[15] or '',
             'items': items, 'item_names': item_names,
             'ship_lag_h': rng_o.randrange(12, 37),
             'transit_d': rng_o.randrange(*config.TRANSIT_DAYS),
             'wh': r[16] or gen_sales.WH_BY_PROV.get(prov, gen_sales.DEFAULT_WH),
             'carrier': util.weighted(rng_o, config.CARRIER_W),
             'refunded_items': {row[0] for row in it_rows if row[7] == 3},
             'all_paid_refund': False,
             'pay_chan': pay_chan.get(oid),   # 修复：恢复单缺 pay_chan 致 _finish_refund KeyError
             'finish_dt': r[18]}
        if status == 0:
            o['cancel_due'] = o['odt'] + dt.timedelta(hours=config.PAY_WINDOW_H)
        elif status in (3, 6):
            sh = ship_map.get(oid)
            if sh:
                o['carrier'], o['tno'], o['shid'] = sh[2], sh[3], sh[1]
                o['ship_dt'] = sh[4]
                o['last_node_d'] = sh[4].date()
                o['transit_d'] = max(1, (D - sh[4].date()).days) + rng_o.randrange(1, 4)
            else:                                   # 异常态：退回待发货
                o['status'] = 2
        st.open_orders[oid] = o
        st.item_index[oid] = [(row[0], int(row[2]), int(row[3]), float(row[4]),
                               float(row[5]), float(row[6])) for row in it_rows]
        if status == 4 and r[18] and oid not in refunded_oids:
            fin_d = r[18].date()
            if (D - fin_d).days <= config.REFUND_WINDOW_D + 1:
                due = fin_d.toordinal() + rng_o.randrange(1, 9)
                if due >= D.toordinal():
                    st.refund_queue.append((due, oid))
    st.refund_queue.sort()

    for r in db.query(conn,
                      "SELECT id, order_id, order_item_id, refund_type, refund_amount,"
                      " status, apply_time FROM sales.t_refund WHERE status IN (0,1)"):
        rid, oid, iid = int(r[0]), int(r[1]), r[2]
        row = next((x for x in st.item_index.get(oid, []) if x[0] == iid), None)
        if row is None:
            continue                # 订单超窗口——遗留极少数，保持原状态不再推进
        rng_r = random.Random(config.BASE_SEED + rid * 11)
        adt = r[6] + dt.timedelta(hours=rng_r.randrange(*config.REFUND_AUDIT_H))
        st.open_refunds[rid] = {
            'oid': oid, 'iid': iid, 'amt': float(r[4]), 'type': r[3],
            'status': int(r[5]), 'audit_dt': adt,
            'refund_dt': adt + dt.timedelta(days=rng_r.randrange(1, 4)),
            'reject': rng_r.random() < 0.05,
            'qty': row[2], 'sku': row[1]}

    # 7) 库存 / 账户 / 科目
    st.inv = Inventory(db.query(
        conn, 'SELECT warehouse_id, sku_id, qty_on_hand FROM logistics.t_inventory'))
    st.acct_bal = {int(r[0]): float(r[1]) for r in
                   db.query(conn, 'SELECT id, balance FROM finance.t_account')}
    st.subject_name = {r[0]: r[1] for r in db.query(
        conn, 'SELECT subject_code, subject_name FROM finance.t_subject')}

    # 8) 结算累计（仅结算日需要恢复上一账期）
    if D.day in config.SETTLE_DAYS:
        if D.day == 1:
            e = D - dt.timedelta(days=1)
            s = e.replace(day=16)
        else:
            s, e = D.replace(day=1), D.replace(day=15)
        s_dt = dt.datetime(s.year, s.month, s.day)
        e_dt = dt.datetime(e.year, e.month, e.day, 23, 59, 59)
        for r in db.query(conn,
                          "SELECT pay_channel, COUNT(*), COALESCE(SUM(pay_amount),0)"
                          " FROM sales.t_payment WHERE pay_channel IN ('alipay','wechat')"
                          " AND pay_status IN (1,3) AND pay_time >= %s AND pay_time <= %s"
                          " GROUP BY pay_channel", (s_dt, e_dt)):
            acc = st.settle_acc.setdefault(
                r[0], {'gross': 0.0, 'cnt': 0, 'refund': 0.0})
            acc['cnt'] = int(r[1])
            acc['gross'] = float(r[2])
        for r in db.query(conn,
                          "SELECT p.pay_channel, COALESCE(SUM(rf.refund_amount),0)"
                          " FROM sales.t_refund rf JOIN sales.t_payment p"
                          " ON p.order_id = rf.order_id"
                          " WHERE rf.status = 2 AND p.pay_channel IN ('alipay','wechat')"
                          " AND rf.refund_time >= %s AND rf.refund_time <= %s"
                          " GROUP BY p.pay_channel", (s_dt, e_dt)):
            st.settle_acc.setdefault(
                r[0], {'gross': 0.0, 'cnt': 0, 'refund': 0.0})['refund'] = float(r[1])

    # 9) 凭证/发票月序列
    ym = f'{D.year}{D.month:02d}'
    r = db.query_one(conn, "SELECT MAX(voucher_no) FROM finance.t_voucher"
                           " WHERE voucher_no LIKE %s", (f'记-{ym}-%',))
    fin.vseq[ym] = int(str(r[0])[-4:]) if r and r[0] else 0
    r = db.query_one(conn, "SELECT MAX(invoice_no) FROM finance.t_invoice"
                           " WHERE invoice_no LIKE %s", (f'INV{ym}%',))
    fin.ivseq[ym] = int(str(r[0])[-6:]) if r and r[0] else 0

    # 10) 在途报销（时间线确定性重建）
    for r in db.query(conn,
                      "SELECT id, status, expense_type, amount, apply_date"
                      " FROM finance.t_expense_claim WHERE status IN (0,1,2)"):
        cid = int(r[0])
        rng_c = random.Random(config.BASE_SEED + cid * 11)
        adt0 = dt.datetime(r[4].year, r[4].month, r[4].day,
                           rng_c.randrange(9, 19), rng_c.randrange(60))
        dept_dt = adt0 + dt.timedelta(days=rng_c.randrange(1, 3),
                                      hours=rng_c.randrange(8))
        fin_dt = dept_dt + dt.timedelta(days=rng_c.randrange(1, 3),
                                        hours=rng_c.randrange(8))
        st.open_claims[cid] = {
            'status': int(r[1]), 'etype': r[2], 'amt': float(r[3]),
            'dept_dt': dept_dt, 'fin_dt': fin_dt if int(r[1]) >= 1 else None,
            'pay_dt': (fin_dt + dt.timedelta(days=rng_c.randrange(1, 4),
                                             hours=rng_c.randrange(8))
                       if int(r[1]) == 2 else None),
            'reject': rng_c.random() < 0.08}

    LOG.info('daily 状态加载 %.1fs | 在途订单 %s | 会员 %s | SKU %s | 员工 %s',
             time.time() - t0, f'{len(st.open_orders):,}', f'{max_mid:,}',
             len(skus), len(st.emps))
    return mgen


def run_daily(conn, D: dt.date = None, verbose: bool = True):
    _setup_log(verbose)
    D = D or dt.date.today()
    if db.day_done_check(conn, D, 'daily'):
        LOG.info('%s daily 已完成，跳过（幂等）', D)
        return
    db.log_start(conn, D, 'daily')
    st = State()
    st.ids = util.IdSeq(loader=lambda p, d: db.last_seq_of_day(conn, p, d))
    fin = Finance(st)
    try:
        mgen = _load_state(conn, st, fin, D)
        n = run_day(conn, st, fin, D, mgen, final=True)
        db.log_finish(conn, D, 'daily', st.rows_written)
        LOG.info('=== daily %s 完成: 当日新增 %s 行 ===', D, f'{n:,}')
    except Exception as e:
        conn.rollback()
        _log_fail(conn, D, 'daily', st, e)
        raise


# ---------------------------------------------------------------- 辅助 / CLI
def _setup_log(verbose):
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format='%(asctime)s %(levelname)s %(message)s',
                        stream=sys.stdout)


def _log_fail(conn, run_date, mode, st, exc):
    try:
        db.log_finish(conn, run_date, mode, st.rows_written,
                      status=2, message=f'{type(exc).__name__}: {exc}'[:480])
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog='datagen',
                                 description='女性用品电商四库伪数据生成器')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p_init = sub.add_parser('init', help='全量历史 %s ~ %s' % (
        config.HISTORY_START, config.HISTORY_END))
    p_init.add_argument('--force', action='store_true',
                        help='TRUNCATE 全部业务表后重跑')
    p_init.add_argument('--no-schema', action='store_true',
                        help='跳过 schema_v2.sql 应用')
    p_daily = sub.add_parser('daily', help='生成指定日（默认今天）数据')
    p_daily.add_argument('--date', help='YYYY-MM-DD')
    sub.add_parser('status', help='跑批记录 + 四库容量')
    args = ap.parse_args(argv)

    conn = db.connect()
    try:
        if args.cmd == 'init':
            run_init(conn, force=args.force, apply_schema=not args.no_schema)
        elif args.cmd == 'daily':
            run_daily(conn, dt.date.fromisoformat(args.date) if args.date else None)
        else:
            print('--- 最近跑批记录 ---')
            for r in db.query(conn,
                              'SELECT id, run_date, mode, status, rows_written,'
                              ' started_at, finished_at, message'
                              ' FROM sales.t_datagen_log ORDER BY id DESC LIMIT 10'):
                print(r)
            print('--- 四库容量 ---')
            for r in db.table_rows(conn):
                print(f'{r[0]}: tables={r[1]} rows≈{int(r[2] or 0):,} size={r[3]}MB')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
