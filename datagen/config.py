"""datagen 全局配置：历史窗口 / 量级 / 大促日历 / 状态机时序参数。

真实感设计口径（boss 拍板 2026-12-22）：
- 日均 500 单基线，年度增长 10%；大促日按真实节日与淘系/京东/拼多多大促节奏放大；
- 大促分级：S 级(双11/3.8) 10x、A 级(618/女王节前段/双11预售) 5-8x、
  B 级(五一/十一/年货节/双12) 3.5-4x、C 级(元旦/端午/中秋/七夕/圣诞) 1.3-2.5x；
- 春节物流停摆：除夕~初八订单跌至 0.25x 且暂停发货（真实电商特征）。
"""
from datetime import date

# ---------------------------------------------------------------- 历史窗口
HISTORY_START = date(2024, 1, 1)
HISTORY_END = date(2026, 12, 21)
BASE_SEED = 20240101           # 可复现：日级 RNG 种子 = BASE_SEED + toordinal(D)

# ---------------------------------------------------------------- 量级参数
BASE_ORDERS_PER_DAY = 500      # 平日基线单量
YEARLY_GROWTH = {2024: 1.00, 2025: 1.10, 2026: 1.21}
MEMBER_TOTAL = 600_000         # 会员池上限（按注册曲线分批生成）
PRODUCT_SPU_TOTAL = 800        # SPU 总量（created_at 分布在历史期，按月上新）
PRODUCT_SPU_INIT = 620         # 2024-01-01 前已上架存量
EMPLOYEE_TOTAL = 150
REFUND_RATE = 0.04             # 签收后退款率
INVOICE_RATE = 0.12            # 完成订单开票申请率

# ---------------------------------------------------------------- 周内/时段曲线
WEEKDAY_FACTOR = {0: 0.95, 1: 0.92, 2: 0.95, 3: 1.00, 4: 1.12, 5: 1.18, 6: 1.08}  # Mon..Sun
# 时段权重（0-23 时），双峰：午休 10-12 + 晚间 20-23
HOUR_WEIGHTS = [1, 1, 1, 1, 1, 2, 3, 4, 6, 8, 10, 11,
                9, 7, 6, 6, 7, 8, 9, 11, 14, 15, 12, 5]

# ---------------------------------------------------------------- 大促日历
# (start, end, multiplier, name)，含法定节假日与平台大促；春节为低谷+停摆
PROMO_CALENDAR = []


def _add(y, m1, d1, m2, d2, mult, name):
    PROMO_CALENDAR.append((date(y, m1, d1), date(y, m2, d2), mult, name))


for _y in (2024, 2025, 2026):
    _add(_y, 1, 1, 1, 1, 2.0, '元旦')
    _add(_y, 1, 10, 1, 17, 4.0, '年货节')
    _add(_y, 3, 5, 3, 6, 5.0, '女王节预热')
    _add(_y, 3, 7, 3, 8, 10.0, '3.8妇女节')          # 女性用品电商年度最大促之一
    _add(_y, 5, 1, 5, 5, 4.0, '五一')
    _add(_y, 6, 16, 6, 17, 6.0, '618预热')
    _add(_y, 6, 18, 6, 20, 8.0, '618')
    _add(_y, 10, 1, 10, 7, 4.0, '国庆')
    _add(_y, 11, 1, 11, 3, 5.0, '双11预售')
    _add(_y, 11, 10, 11, 11, 10.0, '双11')            # 年度最大峰
    _add(_y, 12, 10, 12, 12, 3.5, '双12')
    _add(_y, 12, 24, 12, 25, 2.0, '圣诞')

# 农历/浮动节日：三年逐一硬编码（除夕~初八春节停摆；端午、中秋、七夕小峰）
SPRING_FESTIVAL = {            # (除夕, 初八) —— 区间内 0.25x 且物流停摆
    2024: (date(2024, 2, 9), date(2024, 2, 17)),
    2025: (date(2025, 1, 28), date(2025, 2, 5)),
    2026: (date(2026, 2, 16), date(2026, 2, 24)),
}
FLOATING_PROMOS = [
    (date(2024, 6, 8), date(2024, 6, 10), 1.3, '端午'),
    (date(2024, 8, 10), date(2024, 8, 10), 2.5, '七夕'),
    (date(2024, 9, 15), date(2024, 9, 17), 1.5, '中秋'),
    (date(2025, 5, 31), date(2025, 6, 2), 1.3, '端午'),
    (date(2025, 8, 29), date(2025, 8, 29), 2.5, '七夕'),
    (date(2025, 10, 6), date(2025, 10, 6), 1.5, '中秋'),   # 与国庆重叠取大者
    (date(2026, 6, 19), date(2026, 6, 21), 1.3, '端午'),
    (date(2026, 8, 19), date(2026, 8, 19), 2.5, '七夕'),
    (date(2026, 9, 25), date(2026, 9, 27), 1.5, '中秋'),
]
PROMO_CALENDAR.extend(FLOATING_PROMOS)
PROMO_CALENDAR.sort(key=lambda x: x[0])


def promo_factor(d: date):
    """当日大促乘数（多活动重叠取最大）；春节窗口返回低谷系数。"""
    for y, (cny_start, cny_end) in SPRING_FESTIVAL.items():
        if d.year == y and cny_start <= d <= cny_end:
            return 0.25, '春节停摆'
    best, name = 1.0, None
    for s, e, m, n in PROMO_CALENDAR:
        if s <= d <= e and m > best:
            best, name = m, n
    return best, name


def logistics_halted(d: date) -> bool:
    """春节窗口物流停摆：不出库、不揽收（下单/支付仍发生，发货顺延）。"""
    for y, (cny_start, cny_end) in SPRING_FESTIVAL.items():
        if d.year == y and cny_start <= d <= cny_end:
            return True
    return False


# ---------------------------------------------------------------- 状态机时序（小时）
PAY_WINDOW_H = 24              # 未支付订单 24h 后取消
PAY_DELAY_MIN, PAY_DELAY_MAX = 1, 150        # 下单->支付（分钟，96% 当场付）
SHIP_LAG_MIN, SHIP_LAG_MAX = 12, 36          # 支付->出库（小时）
SHIP_LAG_PROMO = (36, 72)                    # 大促期间发货延迟
TRANSIT_DAYS = (2, 5)                        # 出库->签收（天）
REFUND_WINDOW_D = 7                          # 签收后 7 天退款窗口
REFUND_AUDIT_H = (2, 48)                     # 退款申请->审核
INVOICE_LAG_D = (1, 5)                       # 完成后开票延迟

# ---------------------------------------------------------------- 订单结构
ITEMS_PER_ORDER = [(1, 0.46), (2, 0.32), (3, 0.15), (4, 0.05), (5, 0.02)]
QTY_PER_ITEM = [(1, 0.78), (2, 0.16), (3, 0.04), (4, 0.01), (5, 0.01)]
DISCOUNT_RATE = [(0.0, 0.35), (0.05, 0.25), (0.1, 0.25), (0.15, 0.10), (0.2, 0.05)]
FREIGHT_RULES = {'free_over': 99.0, 'base': 8.0, 'remote': 15.0}   # 满99包邮
REMOTE_PROVINCES = {'新疆', '西藏', '青海', '宁夏', '内蒙古', '甘肃', '海南', '黑龙江'}
ORDER_CHANNEL_W = [('app', 62), ('mini', 18), ('h5', 9), ('pc', 6), ('offline', 5)]
PAY_CHANNEL_W = [('alipay', 44), ('wechat', 41), ('balance', 8), ('unionpay', 4), ('cod', 3)]
CARRIER_W = [('zto', 26), ('yto', 22), ('yunda', 18), ('sf', 14), ('jd', 12), ('ems', 8)]
REPEAT_BUYER_RATIO = 0.65      # 当日订单中复购买家占比，其余为新客

# ---------------------------------------------------------------- 库存/采购
PURCHASE_CYCLE_D = 3           # 每 3 天一轮采购入库
PURCHASE_COVER_D = 10          # 按近 7 天销量补 10 天覆盖
STOCKTAKE_DAY = 28             # 每月 28 日盘盈/盘亏
WAREHOUSE_SKU_RATIO = 0.6      # 每仓覆盖 60% 在售 SKU

# ---------------------------------------------------------------- 人事/财务
ATTEND_STATUS_W = [(1, 85), (2, 7), (3, 2), (4, 1), (5, 3), (6, 2)]   # 正常/迟到/早退/旷工/请假/出差
PAY_DAY = 10                   # 每月 10 日发上月工资
SETTLE_DAYS = (1, 16)          # 半月结算
SETTLE_FEE_RATE = {'alipay': 0.006, 'wechat': 0.006, 'tmall': 0.05, 'jd': 0.05, 'douyin': 0.04}
VAT_RATE = 0.13                # 销项税率（凭证分录用）
EXPENSE_PER_DAY = [(0, 55), (1, 30), (2, 10), (3, 5)]
SOCIAL_RATE = 0.105            # 社保个人部分
FUND_RATE = 0.07               # 公积金个人部分
