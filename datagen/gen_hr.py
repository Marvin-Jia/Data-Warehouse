"""HR 域：考勤（逐日打卡）+ 薪酬（每月 PAY_DAY 发上月工资）。

- 考勤：工作日全员、周末仅客服/供应链/渠道轮班；状态按 ATTEND_STATUS_W；
  迟到分钟/工时/加班时长联动，月度累计供工资扣款与加班费。
- 薪酬：base+岗位+绩效+奖金+加班费+补贴-社保-公积金-个税-考勤扣款=实发；
  销售序列奖金挂钩上月 GMV 提成池；工资基线优先沿用上月（薪资连续性），
  首月按岗位带宽确定性推导。
"""
import random
from datetime import date, datetime, timedelta

from . import config
from . import pools as P
from . import util

WEEKEND_DEPTS = {5, 51, 52, 53, 54, 6, 61, 62, 42}    # 周末需轮班的部门
SALES_DEPTS = {3, 31, 32, 33, 4, 41, 42, 43}   # 商品运营中心 + 市场部（销售序列提成）
LEVEL_RANK = {'M4': 9, 'M3': 8, 'M2': 7, 'M1': 6, 'P6': 5, 'P5': 4, 'P4': 3, 'P3': 2}
TAX_BRACKETS = [(3000, 0.03, 0), (12000, 0.10, 210), (25000, 0.20, 1410),
                (35000, 0.25, 2660), (55000, 0.30, 4410), (80000, 0.35, 7160),
                (float('inf'), 0.45, 15160)]


def income_tax(taxable: float) -> float:
    if taxable <= 0:
        return 0.0
    for cap, rate, qd in TAX_BRACKETS:
        if taxable <= cap:
            return max(0.0, round(taxable * rate - qd, 2))
    return 0.0


def _employed(e, dord):
    return e['hire_ord'] <= dord and (e['leave_ord'] is None or e['leave_ord'] > dord)


# ---------------------------------------------------------------- 考勤
def gen_attendance(st, D: date, rng):
    wd = D.weekday()
    dord = D.toordinal()
    ym = f'{D.year}{D.month:02d}'
    month_stats = st.att_stats.setdefault(ym, {})
    rows = []
    ts = util.fmt(datetime(D.year, D.month, D.day, 23, 0))
    for e in st.emps:
        if not _employed(e, dord):
            continue
        if wd >= 5:
            if e['dept'] not in WEEKEND_DEPTS:
                continue
            if rng.random() > 0.45:
                continue                       # 轮班休息
        status = util.weighted(rng, config.ATTEND_STATUS_W)
        ci = co = None
        late, hours, ot = 0, 0.0, 0.0
        if status == 1:                        # 正常
            ci_m = rng.randrange(25, 58)
            ci_h = 8 if rng.random() < 0.7 else 9
            ci = datetime(D.year, D.month, D.day, ci_h, ci_m % 60)
            out_h = rng.choice([18, 18, 18, 19, 19, 20, 21])
            co = datetime(D.year, D.month, D.day, out_h, rng.randrange(60))
            hours = round(out_h - ci.hour - 1 + rng.random() * 0.5, 1)
            if out_h >= 19:
                ot = round(out_h - 18 + rng.choice([0.0, 0.5]), 1)
        elif status == 2:                      # 迟到
            late = rng.randrange(1, 31)
            ci = datetime(D.year, D.month, D.day, 9, 0) + timedelta(minutes=late)
            co = datetime(D.year, D.month, D.day, 18, rng.randrange(30))
            hours = round(8 - late / 60, 1)
        elif status == 3:                      # 早退
            ci = datetime(D.year, D.month, D.day, 8, rng.randrange(45, 60))
            co = datetime(D.year, D.month, D.day, rng.randrange(15, 18), rng.randrange(60))
            hours = round(co.hour - ci.hour - 1 + rng.random() * 0.5, 1)
        elif status == 6:                      # 出差
            ci = datetime(D.year, D.month, D.day, 9, 0)
            co = datetime(D.year, D.month, D.day, 18, 0)
            hours = 8.0
        # 4 旷工 / 5 请假：无打卡，hours=0
        s = month_stats.setdefault(e['id'], [0, 0, 0.0])
        s[0] += late
        s[1] += 1 if status == 4 else 0
        s[2] += ot
        rows.append((st.nid('attendance'), e['id'], D.isoformat(),
                     util.fmt(ci) if ci else None, util.fmt(co) if co else None,
                     status, late, hours, ot, ts, ts))
    st.buf['attendance'].extend(rows)
    return len(rows)


# ---------------------------------------------------------------- 薪酬
def _base_salary(st, e):
    """工资基线：优先上月 payroll（连续性），否则按岗位带宽确定性推导。"""
    prior = st.prior_salary.get(e['id'])
    if prior:
        return prior
    pos = P.POSITIONS[e['pos'] - 1]
    r2 = random.Random(config.BASE_SEED + e['id'] * 31)
    total0 = round(r2.uniform(*pos[5]), -1)
    base = round(total0 * 0.6, -1)
    return base, total0 - base


def gen_payroll(st, D: date, rng, conn=None):
    """PAY_DAY 当日生成上月工资（写入 st.buf['payroll']，汇总入 day_stats）。"""
    if D.day != config.PAY_DAY:
        return 0
    pm_last = D.replace(day=1) - timedelta(days=1)
    pm_first = pm_last.replace(day=1)
    ym = f'{pm_last.year}{pm_last.month:02d}'
    # 上月工资基线（薪资连续性）
    if conn is not None:
        cur = conn.cursor()
        cur.execute('SELECT emp_id, base_salary, position_salary FROM `hr`.`t_payroll`'
                    ' WHERE pay_month=%s', (ym,))
        st.prior_salary = {r[0]: (float(r[1]), float(r[2])) for r in cur.fetchall()}
    stats = st.att_stats.pop(ym, {})
    # 销售提成池
    pool = st.last_month_gmv * rng.uniform(0.003, 0.005)
    sales = [e for e in st.emps
             if e['dept'] in SALES_DEPTS and _employed(e, pm_last.toordinal())]
    wts = {e['id']: LEVEL_RANK.get(e['level'], 2) * rng.uniform(0.7, 1.3) for e in sales}
    wsum = sum(wts.values()) or 1.0

    ts = util.fmt(datetime(D.year, D.month, D.day, 10, 0))
    rows = []
    agg = {'gross': 0.0, 'social': 0.0, 'fund': 0.0, 'tax': 0.0,
           'net': 0.0, 'deduct': 0.0}
    for e in st.emps:
        if e['hire_ord'] > pm_last.toordinal():
            continue
        if e['leave_ord'] and e['leave_ord'] < pm_first.toordinal():
            continue
        # 月中离职按在职天数折算
        if e['leave_ord']:
            frac = max(0.1, (e['leave_ord'] - pm_first.toordinal()) / pm_last.day)
        else:
            frac = 1.0
        base, possal = _base_salary(st, e)
        perf = round(base * 0.5 * rng.uniform(0.7, 1.3) * frac, 2)
        bonus = 0.0
        if e['dept'] in SALES_DEPTS:
            bonus = round(pool * wts.get(e['id'], 0) / wsum, 2)
        elif rng.random() < 0.15:
            bonus = round(rng.uniform(200, 2000), 2)          # 季度绩效零散发放
        late_min, absent, ot_h = stats.get(e['id'], [0, 0, 0.0])
        hourly = base / 21.75 / 8
        ot_pay = round(hourly * ot_h * 1.5, 2)
        allow = rng.choice([300, 400, 500, 600, 800])
        if e['dept'] in (5, 51, 52, 53, 54):
            allow += 500                                        # 仓库驻点补贴
        gross = round(base * frac + possal * frac + perf + bonus + ot_pay + allow, 2)
        social = round(gross * config.SOCIAL_RATE, 2)
        fund = round(gross * config.FUND_RATE, 2)
        tax = income_tax(gross - social - fund - 5000)
        deduct = round(min(gross * 0.2, late_min * 2 + absent * 300), 2)
        net = round(gross - social - fund - tax - deduct, 2)
        rows.append((st.nid('payroll'), ym, e['id'], f'E{e["id"]:05d}', e['dept'],
                     base, possal, perf, bonus, ot_pay, allow, gross,
                     social, fund, tax, deduct, net, 1, D.isoformat(), ts, ts))
        agg['gross'] += gross
        agg['social'] += social
        agg['fund'] += fund
        agg['tax'] += tax
        agg['net'] += net
        agg['deduct'] += deduct
    st.buf['payroll'].extend(rows)
    st.day_stats['payroll'] = agg
    return len(rows)
