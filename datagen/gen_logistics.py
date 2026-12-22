"""物流域：库存台账 / 周期采购 / 销售出库 / 退货入库 / 调拨 / 盘点。

- 库存余额 (wh,sku)->qty 全程内存台账，事务流水带 before/after，可完整重放对账；
- 每 PURCHASE_CYCLE_D 天按近期销量做补货计划（分仓配比），覆盖不足时紧急采购兜底；
- 春节窗口只出库停滞：purchase/transfer/stocktake 全部跳过。
"""
import math
import random
from datetime import datetime, timedelta

from . import config
from . import util
from .db import bulk_insert

# 分仓采购配比（上海前置仓小、义乌供应商仓不备货）
WH_SHARE = {1: 0.30, 3: 0.16, 4: 0.16, 5: 0.14, 6: 0.14, 2: 0.10}


class Inventory:
    """(warehouse_id, sku_id) -> qty_on_hand 内存台账。"""

    def __init__(self, rows=None):
        self.bal = {}
        for wh, sku, qty in (rows or []):
            self.bal[(wh, sku)] = int(qty)

    def get(self, wh, sku):
        return self.bal.get((wh, sku), 0)


def _txn(st, wh, sku, ttype, direc, qty, before, after, ref, op, tdt):
    f = util.fmt(tdt)
    st.buf['inv_txn'].append((st.nid('inv_txn'), wh, sku, ttype, direc, qty,
                              before, after, ref, op, f, f, f))


def _operator(st, rng, wh):
    ops = st.ops_by_wh.get(wh) or st.ops_any
    return rng.choice(ops) if ops else 0


# ---------------------------------------------------------------- 出入库钩子
def inventory_out(st, D, rng, o):
    """订单出库：每商品行一条销售出库流水；余额不足触发紧急采购。"""
    inv = st.inv
    wh = o['wh']
    op = _operator(st, rng, wh)
    base = o['ship_dt']
    for k, (sku, qty, price, cost) in enumerate(o['items']):
        tdt = base + timedelta(minutes=k * 3 + rng.randrange(3))
        before = inv.get(wh, sku)
        if before < qty:
            inq = qty - before + rng.randrange(30, 250)
            _txn(st, wh, sku, 1, 1, inq, before, before + inq,
                 'PO-EMG' + base.strftime('%Y%m%d') + f'{wh:02d}', op,
                 tdt - timedelta(hours=rng.randrange(2, 8)))
            before += inq
            st.day_stats['purchase_amt'] += inq * cost
        after = before - qty
        inv.bal[(wh, sku)] = after
        _txn(st, wh, sku, 2, 2, qty, before, after, o['no'], op, tdt)
        st.day_stats['cogs'] += qty * cost
        st.sku_sold[sku] = st.sku_sold.get(sku, 0) + qty


def inventory_return(st, D, rng, o, r):
    """退货退款完成：退货入库。"""
    wh = o['wh']
    op = _operator(st, rng, wh)
    before = st.inv.get(wh, r['sku'])
    after = before + r['qty']
    st.inv.bal[(wh, r['sku'])] = after
    _txn(st, wh, r['sku'], 3, 1, r['qty'], before, after, o['no'], op,
         r['refund_dt'] + timedelta(hours=rng.randrange(2, 20)))


# ---------------------------------------------------------------- 周期动作
def purchase_day(st, D, rng):
    """每 PURCHASE_CYCLE_D 天一轮计划采购：按上个周期销量补 COVER_D 天。"""
    if D.toordinal() % config.PURCHASE_CYCLE_D or config.logistics_halted(D):
        return
    sold, st.sku_sold = st.sku_sold, {}
    if not sold:
        return
    tdt0 = datetime(D.year, D.month, D.day, 8, rng.randrange(60))
    cover = config.PURCHASE_COVER_D
    for wh, share in WH_SHARE.items():
        pono = st.ids.next('PO', D) + f'-W{wh:02d}'
        op = _operator(st, rng, wh)
        n = 0
        for sku, q in sold.items():
            if rng.random() > min(1.0, share * 2.2):
                continue                       # 各仓按体量备货，非全 SKU 铺仓
            need = math.ceil(q * share * cover / config.PURCHASE_CYCLE_D
                             * rng.uniform(0.8, 1.35)) + 10
            before = st.inv.get(wh, sku)
            st.inv.bal[(wh, sku)] = before + need
            _txn(st, wh, sku, 1, 1, need, before, before + need, pono, op,
                 tdt0 + timedelta(minutes=n))
            st.day_stats['purchase_amt'] += need * st.sku_cost.get(sku, 10.0)
            n += 1
            if n >= 400:
                break


def transfer_day(st, D, rng):
    """每月 8/22 日：杭州中心仓向区域仓调拨。"""
    if D.day not in (8, 22) or config.logistics_halted(D):
        return
    cands = [(wh, sku) for (wh, sku), q in st.inv.bal.items() if wh == 1 and q > 80]
    if not cands:
        return
    ref = st.ids.next('TR', D)
    op = _operator(st, rng, 1)
    tdt = datetime(D.year, D.month, D.day, rng.randrange(10, 16), rng.randrange(60))
    for wh, sku in rng.sample(cands, min(len(cands), rng.randrange(8, 16))):
        bal = st.inv.get(wh, sku)
        qty = min(bal // 2, rng.randrange(30, 160))
        if qty < 10:
            continue
        tgt = rng.choice([3, 4, 5, 6])
        st.inv.bal[(wh, sku)] = bal - qty
        _txn(st, wh, sku, 6, 2, qty, bal, bal - qty, ref, op, tdt)
        tb = st.inv.get(tgt, sku)
        st.inv.bal[(tgt, sku)] = tb + qty
        _txn(st, tgt, sku, 7, 1, qty, tb, tb + qty, ref,
             _operator(st, rng, tgt), tdt + timedelta(hours=6))


def stocktake_day(st, D, rng):
    """每月 STOCKTAKE_DAY 日：各仓抽盘，盘盈(4)/盘亏(5)。"""
    if D.day != config.STOCKTAKE_DAY or config.logistics_halted(D):
        return
    tdt0 = datetime(D.year, D.month, D.day, 20, 0)
    for wh in (1, 2, 3, 4, 5, 6):
        keys = [(w, s) for (w, s), q in st.inv.bal.items() if w == wh and q > 10]
        if not keys:
            continue
        op = _operator(st, rng, wh)
        ref = 'PD' + D.strftime('%Y%m%d') + f'W{wh:02d}'
        for k, (w, sku) in enumerate(rng.sample(keys, min(len(keys), rng.randrange(5, 11)))):
            bal = st.inv.get(w, sku)
            if rng.random() < 0.7:
                d = min(bal, rng.randrange(1, 9))
                st.inv.bal[(w, sku)] = bal - d
                _txn(st, w, sku, 5, 2, d, bal, bal - d, ref, op,
                     tdt0 + timedelta(minutes=k * 7))
            else:
                d = rng.randrange(1, 9)
                st.inv.bal[(w, sku)] = bal + d
                _txn(st, w, sku, 4, 1, d, bal, bal + d, ref, op,
                     tdt0 + timedelta(minutes=k * 7))


# ---------------------------------------------------------------- 快照落库
def flush_snapshot(conn, st, D):
    """t_inventory 现存量快照（幂等：显式主键 wh*1e6+sku，ON DUPLICATE 更新）。"""
    ts = util.fmt(datetime(D.year, D.month, D.day, 23, 30))
    rows = []
    for (wh, sku), q in st.inv.bal.items():
        if q <= 0:
            continue
        rows.append((wh * 1_000_000 + sku, wh, sku, q, 0, q, 30,
                     D.toordinal() % 997 + 1, ts, ts))
    bulk_insert(conn, 'logistics', 't_inventory',
                ['id', 'warehouse_id', 'sku_id', 'qty_on_hand', 'qty_locked',
                 'qty_available', 'safety_stock', 'version', 'created_at', 'updated_at'],
                rows, update_cols=['qty_on_hand', 'qty_available', 'version', 'updated_at'])
    return len(rows)
