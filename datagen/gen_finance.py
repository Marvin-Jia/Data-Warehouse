"""财务域：凭证（借贷平衡）/ 支付渠道结算 / 发票 / 费用报销（审批链）。

- 凭证按天聚合业务事件（销售/成本/采购/退款/费用/工资/结算），复式记账借贷必平；
- 结算：每月 1 日结上月下半月、16 日结本月上半月，支付宝/微信各一条；
- 发票：签收后 INVOICE_LAG_D 天开票，82% 个人抬头 / 18% 企业抬头；
- 报销：申请→部门审→财务审→支付 四阶段推进，8% 驳回，支付日计入费用科目。
"""
import random
from datetime import date, datetime, timedelta

from . import config
from . import pools as P
from . import util

# 报销：类型权重 / 金额区间 / 费用科目映射（键与 pools.EXPENSE_REASONS 中文一致）
CLAIM_TYPE_W = [('差旅', 25), ('招待', 15), ('办公', 25),
                ('交通', 20), ('培训', 10), ('其他', 5)]
CLAIM_RANGE = {'差旅': (800, 4500), '招待': (300, 2200),
               '办公': (80, 900), '交通': (40, 400),
               '培训': (500, 3500), '其他': (100, 1200)}
EXPENSE_SUBJECT = {'差旅': '640203', '招待': '640204',
                   '办公': '640202', '交通': '640202',
                   '培训': '640202', '其他': '640202'}
BANK_OF_ACCT = {5: '100203', 6: '100204'}      # 支付宝/微信收款户 -> 科目
CHAN_CNAME = {'alipay': '支付宝', 'wechat': '微信支付'}


class Finance:
    def __init__(self, st):
        self.st = st
        self.vseq = {}          # ym -> 凭证流水号
        self.ivseq = {}         # ym -> 发票流水号

    # ------------------------------------------------------------ 凭证
    def voucher_no(self, D: date):
        ym = f'{D.year}{D.month:02d}'
        self.vseq[ym] = self.vseq.get(ym, 0) + 1
        return f'记-{ym}-{self.vseq[ym]:04d}'

    def add(self, D: date, rng, biz: str, summary: str, entries,
            source_no=None, attach=None):
        """entries: [(subject_code, direction(1借/2贷), amount), ...]，自动平衡校验。"""
        st = self.st
        dr = sum(a for _, d, a in entries if d == 1)
        cr = sum(a for _, d, a in entries if d == 2)
        if abs(dr - cr) > 0.005:               # 尾差挂最大贷方行
            fix = max((i for i, e in enumerate(entries) if e[1] == 2),
                      key=lambda i: entries[i][2], default=None)
            if fix is not None:
                c, d, a = entries[fix]
                entries[fix] = (c, d, round(a + (dr - cr), 2))
                cr = dr
        vid = st.nid('voucher')
        ts = util.fmt(datetime(D.year, D.month, D.day, 23, 0))
        makers = st.fin_emps or [1]
        maker = rng.choice(makers)
        auditor = rng.choice(makers) if len(makers) > 1 else maker
        st.buf['voucher'].append(
            (vid, self.voucher_no(D), D.isoformat(), f'{D.year}{D.month:02d}',
             biz, summary, round(dr, 2), round(cr, 2), source_no,
             attach if attach is not None else rng.randrange(0, 5),
             maker, auditor, 2, ts, ts))
        for seq, (code, direction, amount) in enumerate(entries, 1):
            st.buf['ventry'].append((st.nid('ventry'), vid, seq, code,
                                     st.subject_name.get(code, code), summary,
                                     direction, round(amount, 2), None, ts, ts))

    # ------------------------------------------------------------ 发票
    def gen_invoices_day(self, st, D: date, rng):
        """对昨日签收订单按开票率生成电子发票（当日开具）。

        不走内存队列：daily 模式每天独立进程，改为扫 open_orders 中
        finish_dt == D-1 的订单，init/daily 两种模式行为一致且可断点恢复。
        """
        yday = D - timedelta(days=1)
        for oid, o in st.open_orders.items():
            if o['status'] != 4 or not o.get('finish_dt') \
                    or o['finish_dt'].date() != yday:
                continue
            if rng.random() >= config.INVOICE_RATE:
                continue
            personal = rng.random() < 0.82
            itype = util.weighted(rng, [(1, 70), (2, 22), (3, 8)])
            pay = o['pay']
            amount = util.round2(pay / 1.13)
            tax = util.round2(pay - amount)
            ym = f'{D.year}{D.month:02d}'
            self.ivseq[ym] = self.ivseq.get(ym, 0) + 1
            ts = util.fmt(datetime(D.year, D.month, D.day, rng.randrange(9, 18),
                                   rng.randrange(60)))
            st.buf['invoice'].append(
                (st.nid('invoice'), f'INV{ym}{self.ivseq[ym]:06d}',
                 f'3300{D:%y}110', oid, o['no'], o['mid'], itype,
                 1 if personal else 2,
                 o['rname'] if personal else util.company_title(rng),
                 None if personal else util.tax_no(rng),
                 amount, 13.00, tax, pay, 1, ts, ts, ts))


def daily_vouchers(fin: Finance, st, D: date, rng):
    ds = st.day_stats
    # 销售（含税收入拆本金+销项税，货款挂应收）
    if ds['sales_amt'] > 0:
        goods_freight = ds['sales_amt']
        freight = ds['freight_amt']
        goods_net = util.round2((goods_freight - freight) / 1.13)
        goods_tax = util.round2(goods_freight - freight - goods_net)
        fr_net = util.round2(freight / 1.09)
        fr_tax = util.round2(freight - fr_net)
        fin.add(D, rng, 'sales', f'{D} 平台销售汇总（{ds["paid_cnt"]}单）',
                [('112201', 1, goods_freight),
                 ('600101', 2, goods_net), ('600102', 2, fr_net),
                 ('222101', 2, goods_tax + fr_tax)],
                source_no=f'DAILY-{D}', attach=0)
    # 结转成本
    if ds['cogs'] > 0:
        fin.add(D, rng, 'cost', f'{D} 销售成本结转',
                [('540101', 1, ds['cogs']), ('1405', 2, ds['cogs'])],
                source_no=f'DAILY-{D}', attach=0)
    # 采购入库（暂估应付）
    if ds['purchase_amt'] > 0:
        amt = util.round2(ds['purchase_amt'])
        fin.add(D, rng, 'purchase', f'{D} 采购入库暂估',
                [('1405', 1, amt), ('220201', 2, amt)], attach=0)
    # 退款（红冲收入）
    if ds['refund_amt'] > 0:
        amt = ds['refund_amt']
        net = util.round2(amt / 1.13)
        fin.add(D, rng, 'refund', f'{D} 退款红冲（{ds["refund_cnt"]}笔）',
                [('600101', 1, net), ('222101', 1, util.round2(amt - net)),
                 ('112201', 2, amt)], attach=0)
    # 费用报销支付
    if ds['expense_paid']:
        entries = [('100201', 2, util.round2(sum(ds['expense_paid'].values())))]
        for etype, amt in ds['expense_paid'].items():
            entries.append((EXPENSE_SUBJECT[etype], 1, util.round2(amt)))
        fin.add(D, rng, 'expense', f'{D} 报销付款', entries)
    # 工资（PAY_DAY）
    if ds.get('payroll'):
        p = ds['payroll']
        entries = [('640201', 1, util.round2(p['gross'])),
                   ('100201', 2, util.round2(p['net'])),
                   ('221102', 2, util.round2(p['social'])),
                   ('221103', 2, util.round2(p['fund'])),
                   ('222102', 2, util.round2(p['tax']))]
        if p['deduct'] > 0:
            entries.append(('2241', 2, util.round2(p['deduct'])))
        fin.add(D, rng, 'payroll', f'{D} 发放上月工资', entries,
                source_no=f'PAY-{D:%Y%m}', attach=1)


def settle_day(fin: Finance, st, D: date, rng):
    """每月 1/16 日结算上一账期平台收款。"""
    if D.day not in config.SETTLE_DAYS:
        return
    if D.day == 1:
        end = D - timedelta(days=1)
        start = end.replace(day=16)
    else:
        start = D.replace(day=1)
        end = D.replace(day=15)
    period = f'{start:%Y%m%d}-{end:%Y%m%d}'
    ts = util.fmt(datetime(D.year, D.month, D.day, 9, 30))
    for chan in ('alipay', 'wechat'):
        acc = st.settle_acc.get(chan)
        if not acc or (acc['cnt'] == 0 and acc['gross'] <= 0):
            continue
        gross = util.round2(acc['gross'])
        refund = util.round2(acc['refund'])
        cnt = acc['cnt']
        fee = util.round2(gross * config.SETTLE_FEE_RATE[chan])
        net = util.round2(gross - fee - refund)
        acct = 5 if chan == 'alipay' else 6
        sno = st.ids.next('ST', D)
        st.buf['settlement'].append(
            (st.nid('settlement'), sno, chan, period, start.isoformat(),
             end.isoformat(), cnt, gross, fee, refund, net, acct, 2,
             D.isoformat(), ts, ts))
        cname = CHAN_CNAME.get(chan, chan)
        fin.add(D, rng, 'settlement', f'{cname} {period} 结算入账（{cnt}笔）',
                [(BANK_OF_ACCT[acct], 1, net), ('640103', 1, fee),
                 ('112201', 2, util.round2(gross - refund))],
                source_no=sno, attach=2)
        st.acct_bal[acct] = st.acct_bal.get(acct, 0.0) + net
        acc['gross'] = acc['refund'] = 0.0
        acc['cnt'] = 0


# ---------------------------------------------------------------- 报销
def gen_claims(st, D: date, rng):
    if D.weekday() >= 5:
        return
    n = util.weighted(rng, config.EXPENSE_PER_DAY)
    active = st.emps_active
    if not active or n == 0:
        return
    adt0 = datetime(D.year, D.month, D.day, rng.randrange(9, 18))
    for _ in range(n):
        e = rng.choice(active)
        etype = util.weighted(rng, CLAIM_TYPE_W)
        amt = util.round2(rng.uniform(*CLAIM_RANGE[etype]))
        reason = rng.choice(P.EXPENSE_REASONS[etype])
        cid = st.nid('claim')
        cno = st.ids.next('EX', D)
        ts = util.fmt(adt0)
        st.buf['claim'].append((cid, cno, e['id'], e['dept'], etype, amt,
                                reason, rng.randrange(1, 9), 0,
                                D.isoformat(), None, None, None, ts, ts))
        st.open_claims[cid] = {
            'status': 0, 'etype': etype, 'amt': amt,
            'dept_dt': adt0 + timedelta(days=rng.randrange(1, 3),
                                        hours=rng.randrange(8)),
            'fin_dt': None, 'pay_dt': None,
            'reject': rng.random() < 0.08,
        }


def advance_claims(st, D: date, rng):
    today_end = datetime(D.year, D.month, D.day, 23, 59, 59)
    for cid, c in list(st.open_claims.items()):
        if c['status'] == 0 and c['dept_dt'] <= today_end:
            if c['reject']:
                c['status'] = 3
                st.buf['claim_upd'].append((3, D.isoformat(), cid))
                del st.open_claims[cid]
            else:
                c['status'] = 1
                c['fin_dt'] = c['dept_dt'] + timedelta(days=rng.randrange(1, 3),
                                                       hours=rng.randrange(8))
                st.buf['claim_upd'].append((1, util.fmt(c['dept_dt']), cid))
        elif c['status'] == 1 and c['fin_dt'] and c['fin_dt'] <= today_end:
            c['status'] = 2
            c['pay_dt'] = c['fin_dt'] + timedelta(days=rng.randrange(1, 4),
                                                  hours=rng.randrange(8))
            st.buf['claim_upd'].append((2, util.fmt(c['fin_dt']), cid))
        elif c['status'] == 2 and c['pay_dt'] and c['pay_dt'] <= today_end:
            c['status'] = 4
            st.buf['claim_upd'].append((4, util.fmt(c['pay_dt']), cid))
            st.day_stats['expense_paid'][c['etype']] = \
                st.day_stats['expense_paid'].get(c['etype'], 0.0) + c['amt']
            st.acct_bal[2] = st.acct_bal.get(2, 0.0) - c['amt']
            del st.open_claims[cid]
