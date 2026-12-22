"""销售域生成器：订单状态机（下单→支付→发货→签收→退款）+ 会员池运营。

核心设计：
- 时序推进制：订单不是"一次生成全生命周期"，而是挂在 st.open_orders 里，
  由 advance() 每天按业务时间推进状态 —— init（3年循环）与 daily（单日）
  共用同一引擎，保证任意一天的数据切片都像"当天真实系统"的样子。
- 复购真实感：近 90 天购买过的 member 进入 active_pool（每单入池一次，
  出现次数=权重，天然 Zipf），65% 订单从池中抽，35% 抽新客。
- 金额勾稽：total=Σitem_amount；pay=total-discount+freight；满减99包邮；
  退款金额=对应 item 净额；item.discount 尾差挂最后一行。
"""
import random
from array import array
from bisect import bisect_left
from datetime import date, datetime, timedelta

from . import config
from . import pools as P
from . import util

# 省份 -> 发货仓（就近原则）
WH_BY_PROV = {}
for _p in ['浙江', '上海', '江苏', '安徽']:
    WH_BY_PROV[_p] = 1          # 杭州中心仓
for _p in ['广东', '广西', '福建', '海南']:
    WH_BY_PROV[_p] = 4          # 广州区域仓
for _p in ['北京', '天津', '河北', '山东', '山西', '内蒙古', '辽宁', '吉林', '黑龙江']:
    WH_BY_PROV[_p] = 3          # 天津区域仓
for _p in ['湖北', '湖南', '河南', '江西']:
    WH_BY_PROV[_p] = 5          # 武汉区域仓
for _p in ['四川', '重庆', '云南', '贵州', '西藏', '陕西', '甘肃', '青海', '宁夏', '新疆']:
    WH_BY_PROV[_p] = 6          # 成都区域仓
DEFAULT_WH = 1

CARRIER_PREFIX = {'sf': 'SF', 'zto': '75', 'yto': 'YT', 'yunda': '43', 'jd': 'JD', 'ems': 'EA'}
LEVEL_THRESHOLDS = [(20000, 5), (8000, 4), (3000, 3), (1000, 2), (0, 1)]


def level_of(spend: float) -> int:
    for th, lv in LEVEL_THRESHOLDS:
        if spend >= th:
            return lv
    return 1


class MemberStore:
    """会员内存索引：注册序数(升序)/姓名/电话/地域三元组编号/消费累计。"""

    def __init__(self):
        self.reg_ords = array('i')       # 会员注册日 ordinal，随 id 升序
        self.names = []                  # real_name
        self.phones = []
        self.region_ids = array('i')     # REGION_TRIPLES 下标
        self.spend = {}                  # member_id -> 累计消费（仅买过的）
        self.bought = set()              # 买过的 member_id
        self.count = array('i')          # 购买次数（下标=mid-1，惰性扩容）

    def register(self, reg_ord, names, phones, region_ids):
        self.reg_ords.extend(reg_ord for _ in names)
        self.names.extend(names)
        self.phones.extend(phones)
        self.region_ids.extend(region_ids)

    def registered_before(self, d: date) -> int:
        """返回注册日 <= d 的会员数量（id 从 1 连续，故即最大可用 mid）。"""
        return bisect_left(self.reg_ords, d.toordinal() + 1)

    def window(self, d: date, days: int):
        lo = bisect_left(self.reg_ords, (d - timedelta(days=days)).toordinal())
        hi = self.registered_before(d)
        return lo, hi   # 下标区间 [lo, hi)

    def ensure_count(self, n):
        if len(self.count) < n:
            self.count.extend([0] * (n - len(self.count)))


REGION_TRIPLES = []      # (prov, city, dist) 去重表
_REGION_IDX = {}


def region_id(prov, city, dist) -> int:
    key = (prov, city, dist)
    idx = _REGION_IDX.get(key)
    if idx is None:
        idx = len(REGION_TRIPLES)
        REGION_TRIPLES.append(key)
        _REGION_IDX[key] = idx
    return idx


# ---------------------------------------------------------------- SKU 抽样器
class SkuPicker:
    """按热度(pop)加权的 SKU 抽样；created_ord 过滤未上架商品。"""

    def __init__(self, skus):
        self.skus = skus
        by_ord = sorted(range(len(skus)), key=lambda i: skus[i]['created_ord'])
        self.ord_sorted = by_ord                       # 上架时间升序的 sku 下标
        self.ords = [skus[i]['created_ord'] for i in by_ord]

    def build_cum(self, upto_ord: int):
        """返回上架日<=upto_ord 的 (idxs, cum_weights)。引擎按月缓存。"""
        n = bisect_left(self.ords, upto_ord + 1)
        idxs = self.ord_sorted[:n]
        cum, acc = [], 0.0
        for i in idxs:
            acc += self.skus[i]['pop']
            cum.append(acc)
        return idxs, cum

    @staticmethod
    def pick(rng, idxs, cum):
        r = rng.random() * cum[-1]
        lo, hi = 0, len(cum) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if cum[mid] < r:
                lo = mid + 1
            else:
                hi = mid
        return idxs[lo]


# ---------------------------------------------------------------- 订单创建
def create_day_orders(conn, st, D: date, rng, mgen):
    """生成 D 日新订单（含即时支付/挂起待支付）。返回新单数。"""
    n = util.day_orders_count(D, rng)
    max_mid = st.members.registered_before(D)
    if max_mid < 10:
        return 0
    st.members.ensure_count(max_mid + 1)

    idxs = cum = None
    key = (D.year, D.month)
    if st.sku_cum_cache[0] != key:
        st.sku_cum_cache = (key, *st.picker.build_cum(date(D.year, D.month, 28).toordinal()))
    _, idxs, cum = st.sku_cum_cache

    pool = st.active_pool
    offline_emps = [e for e in st.emps
                    if e['dept'] == 42 and e['hire_ord'] <= D.toordinal()
                    and (e['leave_ord'] is None or e['leave_ord'] > D.toordinal())]

    orders, items, payments = [], [], []
    buf_order, buf_item, buf_pay = st.buf['order'], st.buf['item'], st.buf['payment']
    created = 0
    for _ in range(n):
        # 买家：复购池 or 新客
        if pool and rng.random() < config.REPEAT_BUYER_RATIO:
            mid = pool[rng.randrange(len(pool))]
        else:
            lo, hi = st.members.window(D, 300)
            if hi - lo < 2:
                mid = rng.randrange(1, max_mid + 1)
            else:
                mid = lo + rng.randrange(hi - lo) + 1
            if mid > max_mid:
                mid = rng.randrange(1, max_mid + 1)
        # 地域：70% 会员注册地，30% 异地收货
        ridx = st.members.region_ids[mid - 1]
        if rng.random() < 0.3:
            prov, city, dist = util.REGION.pick(rng)
            ridx2 = region_id(prov, city, dist)
        else:
            prov, city, dist = REGION_TRIPLES[ridx]
            ridx2 = ridx
        channel = util.weighted(rng, config.ORDER_CHANNEL_W)
        odt = util.sample_time_on_day(D, rng)
        if channel == 'offline' and odt.hour not in range(9, 19):
            odt = odt.replace(hour=rng.randrange(9, 19))

        oid = st.nid('order')
        ono = st.ids.next('SO', D)
        # 商品行
        n_items = util.weighted(rng, config.ITEMS_PER_ORDER)
        chosen = []
        for _k in range(n_items):
            si = SkuPicker.pick(rng, idxs, cum)
            sku = st.picker.skus[si]
            qty = util.weighted(rng, config.QTY_PER_ITEM)
            if channel == 'offline' and rng.random() < 0.4:
                qty = rng.randrange(5, 40)      # 线下企业客户批量
            dup = next((c for c in chosen if c[0]['id'] == sku['id']), None)
            if dup:
                dup[1] += qty
                continue
            chosen.append([sku, qty])
        if not chosen:
            continue
        total = util.round2(sum(s['price'] * q for s, q in chosen))
        disc_rate = util.weighted(rng, config.DISCOUNT_RATE)
        promo_m, _pn = config.promo_factor(D)
        if promo_m >= 4:
            disc_rate = min(0.3, disc_rate + rng.choice([0.05, 0.1, 0.15]))  # 大促加深折扣
        disc_total = util.round2(total * disc_rate)
        net = util.round2(total - disc_total)
        if net >= config.FREIGHT_RULES['free_over']:
            freight = 0.0
        else:
            freight = config.FREIGHT_RULES['remote'] if prov in config.REMOTE_PROVINCES \
                else config.FREIGHT_RULES['base']
        pay_amount = util.round2(net + freight)

        # 收货人
        if rng.random() < 0.7:
            rname = st.members.names[mid - 1]
            rphone = st.members.phones[mid - 1]
        else:
            rname = util.person_name(rng, rng.random() < 0.8)
            rphone = util.phone(rng)
        addr = util.REGION.address(rng, prov, city, dist)
        sales = 0
        if channel == 'offline' and offline_emps:
            sales = rng.choice(offline_emps)['id']
        remark = rng.choice(P.REMARKS) or None
        status = 0
        pay_dt = cancel_due = None
        pay_chan = util.weighted(rng, config.PAY_CHANNEL_W)
        # 96% 当场支付（clamp 到当日 23:59:59）
        if pay_chan == 'cod':
            status, pay_dt = 2, None        # 货到付款直接待发货，签收时收款
        elif rng.random() < 0.96:
            lag = rng.randrange(config.PAY_DELAY_MIN, config.PAY_DELAY_MAX + 1)
            pay_dt = min(odt + timedelta(minutes=lag),
                         datetime(D.year, D.month, D.day, 23, 59, 59))
            if pay_dt < odt:
                pay_dt = odt
            status = 2
        else:
            cancel_due = odt + timedelta(hours=config.PAY_WINDOW_H)

        fdt = util.fmt(odt)
        orders.append((oid, ono, mid, channel, status, fdt,
                       util.fmt(pay_dt) if pay_dt else None, None, None, None,
                       total, disc_total, freight, pay_amount,
                       rname, rphone, prov, city, dist, addr,
                       0, sales or None, remark, 0, fdt, fdt))
        # item 行（折扣按金额占比分摊，尾差挂最后一行）
        acc_disc = 0.0
        for k, (sku, qty) in enumerate(chosen):
            iid = st.nid('item')
            amt = util.round2(sku['price'] * qty)
            if k == len(chosen) - 1:
                d_amt = util.round2(disc_total - acc_disc)
            else:
                d_amt = util.round2(disc_total * amt / total) if total else 0.0
                acc_disc += d_amt
            items.append((iid, oid, ono, sku['id'], sku['name'],
                          f'规格:{sku["spec"]}' if sku['spec'] != '默认' else '默认',
                          qty, sku['price'], d_amt, amt, 0, 0.00, fdt, fdt))
        if status == 2 and pay_dt is not None:
            pno = st.ids.next('PA', D)
            trade_no = pay_chan[:2].upper() + ''.join(
                rng.choice('0123456789') for _ in range(26))
            pdt = util.fmt(pay_dt)
            payments.append((st.nid('payment'), pno, oid, ono, mid, pay_chan,
                             pay_amount, 1, trade_no, pdt, pdt, pdt))
        # 行级索引（退款/成本核算用）: (item_id, sku_id, qty, price, amt, disc)
        st.item_index[oid] = [(r[0], r[3], r[6], r[7], r[9], r[8])
                              for r in items if r[1] == oid]
        # 挂入 open 状态机
        transit = rng.randrange(*config.TRANSIT_DAYS)
        if promo_m >= 4:
            transit += rng.randrange(0, 3)     # 大促爆仓延迟
        st.open_orders[oid] = {
            'no': ono, 'mid': mid, 'status': status, 'odt': odt,
            'pay_dt': pay_dt, 'pay_chan': pay_chan, 'cancel_due': cancel_due,
            'total': total, 'disc': disc_total, 'freight': freight, 'pay': pay_amount,
            'prov': prov, 'city': city, 'dist': dist, 'addr': addr,
            'rname': rname, 'rphone': rphone, 'items': [(s['id'], q, s['price'], s['cost'])
                                                        for s, q in chosen],
            'item_names': [(s['name'], s['spec'], s['weight']) for s, q in chosen],
            'ship_lag_h': rng.randrange(*(config.SHIP_LAG_PROMO if promo_m >= 4
                                          else (config.SHIP_LAG_MIN, config.SHIP_LAG_MAX))),
            'transit_d': transit, 'wh': WH_BY_PROV.get(prov, DEFAULT_WH),
            'carrier': util.weighted(rng, config.CARRIER_W),
            'refunded_items': set(), 'all_paid_refund': False,
        }
        # 会员运营：入池、计数
        pool.append(mid)
        st.members.bought.add(mid)
        st.members.count[mid - 1] += 1
        created += 1

    buf_order.extend(orders)
    buf_item.extend(items)
    buf_pay.extend(payments)

    # 支付即累计消费 + 等级/登录时间联动（挂状态机后续统一 flush）
    for o in orders:
        if o[4] == 2:
            mid = o[2]
            st.members.spend[mid] = st.members.spend.get(mid, 0.0) + float(o[13])
            st.touched_members.add(mid)
            st.day_stats['sales_amt'] += float(o[13])
            st.day_stats['freight_amt'] += float(o[12])
            st.day_stats['paid_cnt'] += 1
            st.month_gmv += float(o[13])
            chan = o[3]
            # 平台结算口径按支付渠道累计（在 payments 尾部行里带 pay_chan）
    for p in payments:
        if p[5] in st.settle_acc:
            st.settle_acc[p[5]]['gross'] += float(p[6])
            st.settle_acc[p[5]]['cnt'] += 1
    if len(pool) > 80000:
        del pool[:len(pool) - 60000]
    return created


# ---------------------------------------------------------------- 状态推进
def advance(conn, st, D: date, rng, hooks):
    """推进所有在途订单：取消/发货/签收/退款申请/退款完成。"""
    today_end = datetime(D.year, D.month, D.day, 23, 59, 59)
    halted = config.logistics_halted(D)
    to_delete = []

    for oid, o in st.open_orders.items():
        status = o['status']
        # 0 待支付 -> 超时取消
        if status == 0:
            if o['cancel_due'] and o['cancel_due'] <= today_end:
                o['status'] = 5
                st.buf['order_upd'].append((5, util.fmt(o['cancel_due']), oid, None))
                to_delete.append(oid)
            continue
        # 2 待发货 -> 出库（春节停摆顺延）
        if status == 2 and not halted:
            ship_dt = (o['pay_dt'] or o['odt']) + timedelta(hours=o['ship_lag_h'])
            if ship_dt <= today_end:
                o['ship_dt'] = max(ship_dt, o['odt'] + timedelta(hours=2))
                _ship_order(st, D, rng, oid, o, hooks)
            continue
        # 3 已发货 -> 签收
        if status == 3:
            sign_d = (o['ship_dt'] + timedelta(days=o['transit_d'])).date()
            if sign_d <= D:
                _sign_order(st, D, rng, oid, o)
                # 退款窗口排队：签收后 1-7 天
                st.refund_queue.append((sign_d.toordinal() + rng.randrange(1, 8), oid))
            else:
                _tracking_mid(st, D, rng, oid, o)   # 途中节点
            continue
        # 6 退款中：由 refund 流程管理，不在此推进
    for oid in to_delete:
        st.open_orders.pop(oid, None)

    # 退款申请（窗口到期者）
    still = []
    for due_ord, oid in st.refund_queue:
        if due_ord > D.toordinal():
            still.append((due_ord, oid))
            continue
        o = st.open_orders.get(oid)
        if not o or o['status'] != 4:
            continue
        if rng.random() < config.REFUND_RATE:
            _apply_refund(st, D, rng, oid, o, hooks)
    st.refund_queue = still

    # 退款单推进：审核 -> 打款
    done_r = []
    for rid, r in st.open_refunds.items():
        if r['status'] == 0 and r['audit_dt'] <= today_end:
            r['status'] = 3 if r['reject'] else 1
            st.buf['refund_upd'].append((r['status'], util.fmt(r['audit_dt']), rid))
            if r['status'] == 3:
                o = st.open_orders.get(r['oid'])
                if o and o['status'] == 6:
                    o['status'] = 4
                    st.buf['order_upd'].append((41, util.fmt(r['audit_dt']), r['oid'], None))
                done_r.append(rid)
        elif r['status'] == 1 and r['refund_dt'] <= today_end:
            r['status'] = 2
            st.buf['refund_upd'].append((2, util.fmt(r['refund_dt']), rid))
            _finish_refund(st, D, rng, rid, r, hooks)
            done_r.append(rid)
    for rid in done_r:
        st.open_refunds.pop(rid, None)


def _ship_order(st, D, rng, oid, o, hooks):
    """出库：shipment + 首节点 tracking + 库存出库流水（经 hooks.inventory_out）。"""
    o['status'] = 3
    sdt = util.fmt(o['ship_dt'])
    shid = st.nid('shipment')
    shno = st.ids.next('SH', o['ship_dt'].date())
    carrier = o['carrier']
    tno = CARRIER_PREFIX.get(carrier, 'ZT') + ''.join(
        rng.choice('0123456789') for _ in range(11))
    wh = o['wh']
    st.buf['shipment'].append((shid, shno, oid, o['no'], wh, carrier, tno, 3,
                               o['freight'], o['rname'], o['rphone'],
                               f"{o['prov']}{o['city']}{o['dist']}{o['addr']}",
                               sdt, None, sdt, sdt))
    st.buf['tracking'].append((st.nid('tracking'), shid, tno, sdt, 1,
                               P.TRACK_NODES[1][1].format(
                                   city=o['city'], wh=P.WAREHOUSES[wh - 1][1]),
                               o['city'], sdt, sdt))
    o['shid'], o['tno'] = shid, tno
    st.buf['order_upd'].append((3, sdt, oid, o['wh']))
    hooks['inventory_out'](st, D, rng, o)


def _sign_order(st, D, rng, oid, o):
    o['status'] = 4
    sign_dt = o['ship_dt'] + timedelta(days=o['transit_d'],
                                       hours=rng.randrange(9, 20))
    o['finish_dt'] = sign_dt
    sdt = util.fmt(sign_dt)
    st.buf['tracking'].append((st.nid('tracking'), o['shid'], o['tno'], sdt, 4,
                               P.TRACK_NODES[4][rng.randrange(len(P.TRACK_NODES[4]))]
                               .format(carrier=P.CARRIERS[o['carrier']], dest=o['city']),
                               o['city'], sdt, sdt))
    st.buf['shipment_upd'].append((5, sdt, o['shid']))
    # 货到付款此时收款
    if o['pay_chan'] == 'cod' and o['pay_dt'] is None:
        o['pay_dt'] = sign_dt
        pno = st.ids.next('PA', sign_dt.date())
        st.buf['payment'].append((st.nid('payment'), pno, oid, o['no'], o['mid'], 'cod',
                                  o['pay'], 1, 'COD' + ''.join(rng.choice('0123456789')
                                                               for _ in range(24)),
                                  sdt, sdt, sdt))
        st.members.spend[o['mid']] = st.members.spend.get(o['mid'], 0.0) + o['pay']
        st.touched_members.add(o['mid'])
        st.day_stats['sales_amt'] += o['pay']
        st.day_stats['freight_amt'] += o['freight']
        st.day_stats['paid_cnt'] += 1
        st.month_gmv += o['pay']
    st.buf['order_upd'].append((4, sdt, oid, None))
    # 发票不走内存队列（daily 模式跨进程会丢），由 gen_finance.gen_invoices_day
    # 每天扫描 open_orders 中昨日签收的订单按 INVOICE_RATE 生成。


def _tracking_mid(st, D, rng, oid, o):
    """在途订单按天补运输节点（每天最多 1 条，避免节点爆炸）。"""
    if o.get('last_node_d') == D.toordinal():
        return
    day_idx = (D - o['ship_dt'].date()).days
    if day_idx < 1 or day_idx > o['transit_d']:
        return
    o['last_node_d'] = D.toordinal()
    ndt = util.fmt(datetime(D.year, D.month, D.day, rng.randrange(6, 22), rng.randrange(60)))
    if day_idx == o['transit_d']:
        desc, nstat, loc = P.TRACK_NODES[3][rng.randrange(2)], 3, o['city']
    else:
        desc = P.TRACK_NODES[2][rng.randrange(len(P.TRACK_NODES[2]))]
        nstat, loc = 2, rng.choice([o['city'], '杭州', '武汉', '郑州'])
    st.buf['tracking'].append((st.nid('tracking'), o['shid'], o['tno'], ndt, nstat,
                               desc.format(city='杭州', dest=o['city'],
                                           carrier=P.CARRIERS[o['carrier']]),
                               loc, ndt, ndt))


def _apply_refund(st, D, rng, oid, o, hooks):
    """退款申请：70% 单商品行 / 30% 整单；仅退款 40% / 退货退款 60%。"""
    rows = st.item_index.get(oid, [])
    if not rows:
        return
    whole = rng.random() < 0.3
    sel = rows if whole else [rng.choice(rows)]
    rtype = 1 if rng.random() < 0.4 else 2
    apply_dt = datetime(D.year, D.month, D.day, rng.randrange(8, 23), rng.randrange(60))
    total_ref = 0.0
    rids = []
    for (iid, sku_id, qty, price, amt, d_amt) in sel:
        net = util.round2(amt - d_amt)
        share_freight = o['freight'] / len(rows) if whole else 0.0
        ref_amt = util.round2(net + share_freight)
        rid = st.nid('refund')
        rno = st.ids.next('RF', D)
        adt = util.fmt(apply_dt)
        reason = rng.choice(P.REFUND_REASONS)
        st.buf['refund'].append((rid, rno, oid, o['no'], iid, o['mid'], rtype,
                                 ref_amt, reason, 0, adt, None, None, adt, adt))
        st.buf['item_upd'].append((1, ref_amt, iid))     # refund_status=1 退款中
        audit = apply_dt + timedelta(hours=rng.randrange(*config.REFUND_AUDIT_H))
        reject = rng.random() < 0.05
        refund_dt = audit + timedelta(days=rng.randrange(1, 4))
        st.open_refunds[rid] = {'oid': oid, 'iid': iid, 'amt': ref_amt, 'type': rtype,
                                'status': 0, 'audit_dt': audit, 'refund_dt': refund_dt,
                                'reject': reject, 'qty': qty, 'sku': sku_id}
        rids.append(rid)
        total_ref += ref_amt
    o['status'] = 6
    adt = util.fmt(apply_dt)
    st.buf['order_upd'].append((6, adt, oid, None))


def _finish_refund(st, D, rng, rid, r, hooks):
    """退款完成：item/order/payment 状态回写 + 退货入库 + 财务凭证钩子。"""
    o = st.open_orders.get(r['oid'])
    sdt = util.fmt(r['refund_dt'])
    st.buf['item_upd'].append((3, r['amt'], r['iid']))
    if o:
        o['refunded_items'].add(r['iid'])
        rows = st.item_index.get(r['oid'], [])
        all_ref = rows and all(x[0] in o['refunded_items'] for x in rows)
        o['status'] = 4
        st.buf['order_upd'].append((41, sdt, r['oid'], None))
        if all_ref:
            st.buf['payment_refund'].append((3, r['oid']))
            o['all_paid_refund'] = True
        if r['type'] == 2:
            hooks['inventory_return'](st, D, rng, o, r)
    st.day_stats['refund_amt'] += r['amt']
    st.day_stats['refund_cnt'] += 1
    if o and o['pay_chan'] in st.settle_acc:
        st.settle_acc[o['pay_chan']]['refund'] += r['amt']
    hooks['refund_voucher'](st, D, rng, o, r)


# ---------------------------------------------------------------- 会员日终回写
def flush_member_updates(conn, st):
    """当日活跃会员：last_login_time、member_level、累计消费回写（仅变化行）。"""
    upds = []
    for mid in st.touched_members:
        lv = level_of(st.members.spend.get(mid, 0.0))
        upds.append((lv, st.today_str, mid))
    if upds:
        cur = conn.cursor()
        cur.executemany(
            'UPDATE `sales`.`t_member` SET member_level=%s, last_login_time=%s,'
            ' updated_at=%s WHERE id=%s',
            [(lv, t, t, m) for lv, t, m in upds])
    st.touched_members.clear()
