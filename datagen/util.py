"""工具层：可复现随机、业务时间采样、单号生成、姓名/地址/昵称生成。

可复现性：每日 RNG 种子 = BASE_SEED + toordinal(D)，同一天重复生成结果一致，
配合 datagen_log 幂等，重跑不产生漂移。
"""
import random
import zlib
from datetime import date, datetime, timedelta

from . import config
from . import pools as P


# ---------------------------------------------------------------- RNG
def day_rng(d: date, salt: str = '') -> random.Random:
    """日级确定性 RNG。salt 用于同日多流（如 'sales'/'hr'）互不干扰。

    注意：不能用内置 hash()（PYTHONHASHSEED 进程随机化，破坏可复现），
    用 zlib.crc32 保证跨进程一致。
    """
    salt_v = zlib.crc32(salt.encode()) if salt else 0
    seed = config.BASE_SEED + d.toordinal() * 7919 + salt_v % 7919
    return random.Random(seed)


def weighted(rng: random.Random, pairs):
    """pairs: [(value, weight), ...] -> 按权重取 value。"""
    total = sum(w for _, w in pairs)
    r = rng.random() * total
    acc = 0
    for v, w in pairs:
        acc += w
        if r <= acc:
            return v
    return pairs[-1][0]


def pick_n(rng: random.Random, pop, n):
    """不放回抽 n 个（n>len(pop) 时返回全部乱序）。"""
    if n >= len(pop):
        out = list(pop)
        rng.shuffle(out)
        return out
    return rng.sample(pop, n)


# ---------------------------------------------------------------- 业务时间
def day_orders_count(d: date, rng: random.Random) -> int:
    """当日订单量 = 基线 × 年增长 × 周内系数 × 大促乘数 × 噪声(±12%)。"""
    base = config.BASE_ORDERS_PER_DAY * config.YEARLY_GROWTH[d.year]
    promo, _name = config.promo_factor(d)
    n = base * config.WEEKDAY_FACTOR[d.weekday()] * promo
    n *= rng.uniform(0.88, 1.12)
    return max(1, int(n))


def sample_time_on_day(d: date, rng: random.Random) -> datetime:
    """按双峰时段分布采样当日某时刻（秒级）。"""
    h = weighted(rng, list(enumerate(config.HOUR_WEIGHTS)))
    m = rng.randrange(60)
    s = rng.randrange(60)
    return datetime(d.year, d.month, d.day, h, m, s)


def fmt(dt: datetime):
    return dt.strftime('%Y-%m-%d %H:%M:%S')


# ---------------------------------------------------------------- 单号
class IdSeq:
    """业务单号: 前缀 + yyyyMMdd + 6位序列。按 (前缀, 日) 独立计数。

    loader: 可选回调 (prefix, date) -> int。懒加载：首次遇到未预载的
    (前缀, 业务日) 键时现场回读 DB 最大序列——修复 daily 独立进程中
    ship_dt/sign_dt 等业务日早于跑批日导致的续号缺口（单号冲突）。
    """

    def __init__(self, loader=None):
        self._c = {}
        self._loader = loader

    def next(self, prefix: str, d: date) -> str:
        key = (prefix, d)
        if key not in self._c and self._loader is not None:
            self._c[key] = self._loader(prefix, d)
        self._c[key] = self._c.get(key, 0) + 1
        return f"{prefix}{d.strftime('%Y%m%d')}{self._c[key]:06d}"

    def load(self, prefix: str, d: date, last_seq: int):
        """daily 模式启动时从 DB 恢复当日已用序列。"""
        self._c[(prefix, d)] = max(self._c.get((prefix, d), 0), last_seq)


# ---------------------------------------------------------------- 姓名/昵称/地址
def female_name(rng: random.Random) -> str:
    s = rng.choice(P.SURNAME_LIST)
    if rng.random() < 0.55:
        return s + rng.choice(P.FEMALE_CHARS) + rng.choice(P.FEMALE_CHARS)
    return s + rng.choice(P.FEMALE_CHARS)


def male_name(rng: random.Random) -> str:
    s = rng.choice(P.SURNAME_LIST)
    if rng.random() < 0.5:
        return s + rng.choice(P.MALE_CHARS) + rng.choice(P.MALE_CHARS)
    return s + rng.choice(P.MALE_CHARS)


def person_name(rng: random.Random, female: bool) -> str:
    return female_name(rng) if female else male_name(rng)


def nickname(rng: random.Random) -> str:
    r = rng.random()
    if r < 0.55:
        return rng.choice(P.NICK_PREFIX) + rng.choice(P.NICK_CORE) + rng.choice(P.NICK_SUFFIX)
    if r < 0.75:
        return rng.choice(P.NICK_CORE) + rng.choice(P.NICK_CORE)
    if r < 0.9:
        return 'tb' + ''.join(rng.choice('0123456789') for _ in range(9))
    return rng.choice(P.NICK_PREFIX) + rng.choice(P.NICK_CORE) + str(rng.randrange(10, 99))


PHONE_PRE = ['133', '135', '136', '137', '138', '139', '150', '151', '152', '157',
             '158', '159', '166', '170', '171', '173', '175', '176', '177', '178',
             '180', '181', '182', '183', '184', '185', '186', '187', '188', '189',
             '191', '193', '198', '199']


def phone_unique(no: int) -> str:
    """由会员号推导唯一手机号（t_member.phone 有 UNIQUE 约束，随机号必碰撞）。"""
    return PHONE_PRE[no % len(PHONE_PRE)] + f'{no * 137 + 10_000_000:08d}'


def phone(rng: random.Random) -> str:
    pre = rng.choice(['133', '135', '136', '137', '138', '139', '150', '151', '152', '157',
                      '158', '159', '166', '170', '171', '173', '175', '176', '177', '178',
                      '180', '181', '182', '183', '184', '185', '186', '187', '188', '189',
                      '191', '193', '198', '199'])
    mid = ''.join(rng.choice('0123456789') for _ in range(4))
    tail = ''.join(rng.choice('0123456789') for _ in range(4))
    return pre + mid + tail


class RegionPicker:
    """两级采样：先按人口权重选省，再均匀选市/区（避免市条目数放大省权重）。"""

    def __init__(self):
        self._provs = [(prov, w, cities) for prov, w, cities in P.REGIONS]
        self._total = sum(w for _, w, _ in self._provs)

    def pick(self, rng: random.Random):
        r = rng.random() * self._total
        acc = 0
        for prov, w, cities in self._provs:
            acc += w
            if r <= acc:
                city, districts = rng.choice(cities)
                return prov, city, rng.choice(districts)
        prov, _w, cities = self._provs[-1]
        city, districts = rng.choice(cities)
        return prov, city, rng.choice(districts)

    def address(self, rng: random.Random, prov, city, dist) -> str:
        road = rng.choice(P.ROADS)
        num = rng.randrange(1, 999)
        comm = rng.choice(P.COMMUNITIES)
        b, u, room = rng.randrange(1, 33), rng.randrange(1, 4), rng.randrange(101, 3304)
        return f'{road}{num}号{comm}{b}栋{u}单元{room}室'


REGION = RegionPicker()


def zip_code(rng: random.Random) -> str:
    return ''.join(rng.choice('0123456789') for _ in range(6))


# ---------------------------------------------------------------- 商品命名
def spu_name(rng: random.Random, brand: str, leaf: str) -> str:
    series = rng.choice(P.SERIES_WORDS)
    eff = rng.choice(P.EFFICACY_WORDS)
    return f'{brand}{series}{eff}{leaf}'


def company_title(rng: random.Random) -> str:
    place = rng.choice(['杭州', '上海', '广州', '深圳', '北京', '成都', '南京', '苏州', '武汉', '长沙'])
    word = rng.choice(P.COMPANY_WORDS)
    mid = rng.choice(P.COMPANY_WORDS) if rng.random() < 0.3 else ''
    form = rng.choice(P.COMPANY_FORMS)
    return f'{place}{mid}{word}{form}'


def tax_no(rng: random.Random) -> str:
    chars = '0123456789ABCDEFGHJKLMNPQRTUWXY'
    return '91' + ''.join(rng.choice(chars) for _ in range(16))


# ---------------------------------------------------------------- 数值分布
def lognorm_price(rng: random.Random, lo: float, hi: float) -> float:
    """类目价格带内对数正态采样（偏低价长尾，贴近真实成交价分布）。"""
    import math
    mu = (math.log(lo) + math.log(hi)) / 2 - 0.35
    sigma = (math.log(hi) - math.log(lo)) / 3.2
    p = math.exp(rng.gauss(mu, sigma))
    return round(min(hi, max(lo, p)), 2)


def round2(x) -> float:
    return round(float(x) + 1e-9, 2)


def daterange(start: date, end: date):
    """闭区间逐日迭代。"""
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)
