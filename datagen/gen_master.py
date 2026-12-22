"""主数据生成器：类目/商品/SKU/仓库/科目/账户/组织架构/员工。

init 时一次性生成；会员按日注册曲线生成（gen_members）。
所有 id 显式分配（1 起连续），供引擎内存引用；不依赖 AUTO_INCREMENT 回读。
"""
import json
import random
from datetime import date, datetime, timedelta

from . import config
from . import pools as P
from . import util
from .db import bulk_insert

COMPANY_EMAIL_DOMAIN = 'yanpinshop.com'
UNIT_BY_SPEC = {
    'ml': '瓶', 'g': '盒', '片装': '盒', '色号': '支', '尺码': '件', '罩杯': '件',
    '支': '支', '支装': '盒', '套装': '套', '件': '件', '双装': '双', '包': '包',
    '粒': '瓶', '瓶装': '盒',
}
PROV_CODE = {'北京': '110101', '上海': '310101', '天津': '120101', '浙江': '330102',
             '广东': '440103', '江苏': '320102', '四川': '510104', '湖北': '420102'}


# ---------------------------------------------------------------- 类目
def _categories():
    rows, leaves = [], []
    cid = 0
    for i, (c1, subs) in enumerate(P.CATEGORY_TREE, 1):
        cid += 1
        l1 = cid
        rows.append((l1, f'C{i:02d}', c1, 0, 1, 0, i, 1))
        for j, (c2, leaf_defs) in enumerate(subs, 1):
            cid += 1
            l2 = cid
            rows.append((l2, f'C{i:02d}{j:02d}', c2, l1, 2, 0, j, 1))
            for k, (leaf, lo, hi, spec) in enumerate(leaf_defs, 1):
                cid += 1
                rows.append((cid, f'C{i:02d}{j:02d}{k:02d}', leaf, l2, 3, 1, k, 1))
                leaves.append({'cat_id': cid, 'name': leaf, 'c2': c2, 'c1': c1,
                               'lo': lo, 'hi': hi, 'spec': spec})
    return rows, leaves


# ---------------------------------------------------------------- 商品/SKU
def _products(leaves, rng):
    """SPU 按叶子类目热度分配；created_at：620 存量在 2023，180 按月上新。"""
    total = config.PRODUCT_SPU_TOTAL
    # 叶子权重：护肤/口红/卫生巾等高频类目多挂商品
    hot = {'精华', '面膜', '口红', '卫生巾', '洗发水', '身体乳', '气垫', '益生菌', '无钢圈文胸'}
    wts = [3 if lf['name'] in hot else 1 for lf in leaves]
    prod_rows, sku_rows, skus_mem = [], [], []
    pid = sid = 0
    # 上新时间：存量 2023-06-01~2023-12-25；增量均摊 2024-01~2026-11
    created = []
    for _ in range(config.PRODUCT_SPU_INIT):
        d0 = date(2023, 6, 1) + timedelta(days=rng.randrange(208))
        created.append(datetime(d0.year, d0.month, d0.day, rng.randrange(9, 19), rng.randrange(60)))
    rest = total - config.PRODUCT_SPU_INIT
    months = []
    y, m = 2024, 1
    while (y, m) <= (2026, 11):
        months.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    per = rest // len(months)
    for idx, (y, m) in enumerate(months):
        cnt = per + (1 if idx < rest - per * len(months) else 0)
        for _ in range(cnt):
            created.append(datetime(y, m, rng.randrange(1, 27), rng.randrange(9, 19), rng.randrange(60)))
    rng.shuffle(created)

    for n in range(total):
        lf = util.weighted(rng, list(zip(leaves, wts)))
        brand = rng.choice(P.BRANDS)
        pname = util.spu_name(rng, brand, lf['name'])
        pid += 1
        cdt = created[n]
        unit = UNIT_BY_SPEC.get(lf['spec'], '件')
        w_g = rng.choice([50, 80, 120, 200, 300, 450, 600, 900]) if lf['spec'] not in ('瓶装', '套装') \
            else rng.choice([1200, 1800, 2500])
        prod_rows.append((pid, f'PRD{pid:06d}', pname, lf['cat_id'], brand, unit, w_g, 1, 0,
                          util.fmt(cdt), util.fmt(cdt)))
        # SKU：1~5 个规格
        pool = P.SPEC_POOLS.get(lf['spec'], ['默认'])
        n_sku = min(len(pool), rng.choice([1, 2, 2, 3, 3, 4, 5]))
        base_price = util.lognorm_price(rng, lf['lo'], lf['hi'])
        for spec in util.pick_n(rng, pool, n_sku):
            sid += 1
            jitter = rng.uniform(0.9, 1.25)   # 大规格略贵
            price = util.round2(max(lf['lo'] * 0.8, min(lf['hi'] * 1.3, base_price * jitter)))
            cost = util.round2(price * rng.uniform(0.32, 0.58))
            sku_dt = cdt + timedelta(days=rng.randrange(0, 4))
            sku_name = f'{pname} {spec}' if spec != '默认' else pname
            spec_json = json.dumps({'规格': spec}, ensure_ascii=False)
            barcode = '69' + ''.join(rng.choice('0123456789') for _ in range(11))
            sku_rows.append((sid, pid, f'SKU{sid:08d}', sku_name, spec_json, barcode,
                             price, cost, w_g, 1, 0, util.fmt(sku_dt), util.fmt(sku_dt)))
            pop = min(100.0, rng.paretovariate(1.35))   # 热度长尾
            skus_mem.append({'id': sid, 'pid': pid, 'price': price, 'cost': cost,
                             'weight': w_g, 'leaf': lf['cat_id'], 'leaf_name': lf['name'],
                             'name': sku_name, 'spec': spec, 'unit': unit,
                             'created_ord': cdt.toordinal(), 'pop': pop})
    return prod_rows, sku_rows, skus_mem


# ---------------------------------------------------------------- 仓库/科目/账户
def _warehouses():
    rows = []
    for i, (code, name, wtype, prov, city, addr, contact) in enumerate(P.WAREHOUSES, 1):
        rng = random.Random(config.BASE_SEED + i)
        rows.append((i, code, name, wtype, prov, city, addr, contact, util.phone(rng), 1,
                     '2023-06-01 09:00:00', '2023-06-01 09:00:00'))
    return rows


def _subjects():
    rows = []
    for i, (code, name, parent, stype, direc, level, leaf) in enumerate(P.SUBJECTS, 1):
        rows.append((i, code, name, parent, stype, direc, level, leaf, 1,
                     '2023-06-01 09:00:00', '2023-06-01 09:00:00'))
    return rows


def _accounts():
    rows = []
    for i, (code, name, atype, bank, acc_no, cur) in enumerate(P.FIN_ACCOUNTS, 1):
        rows.append((i, code, name, atype, bank, acc_no, cur, 0.00, 1,
                     '2023-06-01 09:00:00', '2023-06-01 09:00:00'))
    return rows


# ---------------------------------------------------------------- 组织/员工
def _departments():
    by_id = {d[0]: d for d in P.DEPARTMENTS}

    def path(did):
        chain = []
        while did:
            chain.append(str(did))
            did = by_id[did][3]
        return '/' + '/'.join(reversed(chain)) + '/'

    rows = []
    for did, code, name, parent in P.DEPARTMENTS:
        rows.append((did, code, name, parent, path(did), None, did, 1,
                     '2023-06-01 09:00:00', '2023-06-01 09:00:00'))
    return rows, by_id


def _positions():
    rows = []
    for i, (code, name, dept, family, level, _rng_) in enumerate(P.POSITIONS, 1):
        rows.append((i, code, name, dept, family, level, 1,
                     '2023-06-01 09:00:00', '2023-06-01 09:00:00'))
    return rows


def _id_card(rng, prov, birth: date, seq):
    base = PROV_CODE.get(prov, '330102') + birth.strftime('%Y%m%d') + f'{seq:03d}'
    w = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    m = '10X98765432'
    chk = m[sum(int(c) * wi for c, wi in zip(base, w)) % 11]
    return base + chk


def _employees(rng):
    """150 名员工：hire_date 2023-06 起分布；~18% 离职；岗位按 POSITIONS 挂部门。"""
    fam_gender = {'客服': 0.85, '职能': 0.7, '销售': 0.65, '供应链': 0.4, '技术': 0.35}  # 女性占比
    prov_of_dept = {5: None}  # 供应链按仓库城市，其余杭州为主
    wh_city = {52: ['杭州', '天津', '广州', '武汉', '成都', '上海'], 53: ['杭州', '广州']}
    n = config.EMPLOYEE_TOTAL
    # 岗位编制：管理岗 1 人/岗，专业岗按序列配额
    slots = []
    for i, (code, name, dept, family, level, sal) in enumerate(P.POSITIONS, 1):
        if level.startswith('M'):
            slots.append((i, dept, family, level, sal, 1))
        else:
            quota = {'技术': 3, '销售': 3, '供应链': 4, '客服': 5, '职能': 2}.get(family, 2)
            slots.append((i, dept, family, level, sal, quota))
    # 专业岗配额缩放到总数
    head = sum(s[5] for s in slots if s[3].startswith('M'))
    prof = [s for s in slots if not s[3].startswith('M')]
    remain = n - head
    wsum = sum(s[5] for s in prof)
    emp = []
    eid = 0
    # 入职时间池：40% 2023 创始期，其余均摊 2024-01~2026-10
    hires = []
    for _ in range(int(n * 0.4)):
        d0 = date(2023, 6, 1) + timedelta(days=rng.randrange(214))
        hires.append(d0)
    rest = n - len(hires)
    months = []
    y, m = 2024, 1
    while (y, m) <= (2026, 10):
        months.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    for idx, (y, m) in enumerate(months):
        cnt = rest // len(months) + (1 if idx < rest % len(months) else 0)
        for _ in range(cnt):
            hires.append(date(y, m, rng.randrange(1, 27)))
    rng.shuffle(hires)

    for pos_id, dept, family, level, sal, quota in prof:
        cnt = max(1, round(quota * remain / wsum)) if quota else 0
        for _ in range(cnt):
            emp.append((pos_id, dept, family, level, sal))
    for s in slots:
        if s[3].startswith('M'):
            emp.append((s[0], s[1], s[2], s[3], s[4]))
    emp = emp[:n]
    rng.shuffle(emp)

    rows, mem = [], []
    for k, (pos_id, dept, family, level, sal) in enumerate(emp):
        eid += 1
        female = rng.random() < fam_gender.get(family, 0.5)
        name = util.person_name(rng, female)
        hire = hires[k]
        age = rng.randrange(22, 43)
        birth = date(hire.year - age, rng.randrange(1, 13), rng.randrange(1, 28))
        prov = '浙江'
        city = '杭州'
        if dept in wh_city:
            city = rng.choice(wh_city[dept])
            prov = {'杭州': '浙江', '天津': '天津', '广州': '广东', '武汉': '湖北',
                    '成都': '四川', '上海': '上海'}[city]
        regular = hire + timedelta(days=rng.choice([60, 90, 90, 120]))
        # 离职：18% 概率，离职日在 regular 之后、不晚于 2026-11-30
        leave = None
        status = 2
        if regular < date(2026, 9, 1) and rng.random() < 0.18:
            span = (date(2026, 11, 30) - regular).days
            leave = regular + timedelta(days=rng.randrange(30, max(31, span)))
            status = 3
        if status == 2 and hire > date(2026, 9, 21):
            status = 1   # 数据末期仍处试用期
        base = round(rng.uniform(*sal), -1)
        idc = _id_card(rng, prov, birth, eid % 999 + 1)
        email = f'E{eid:05d}'.lower() + '@' + COMPANY_EMAIL_DOMAIN
        cdt = util.fmt(datetime(hire.year, hire.month, hire.day, 9, rng.randrange(60)))
        rows.append((eid, f'E{eid:05d}', name, 2 if female else 1, birth.isoformat(), idc,
                     util.phone(rng), email, dept, pos_id, None, hire.isoformat(),
                     regular.isoformat(), leave.isoformat() if leave else None, status,
                     city, rng.choice([2, 3, 3, 3, 4, 4, 5]), rng.choice(['招聘网站', '内推', '猎聘', '校招']),
                     0, cdt, cdt))
        mem.append({'id': eid, 'dept': dept, 'pos': pos_id, 'level': level,
                    'city': city,
                    'base': base, 'hire_ord': hire.toordinal(),
                    'leave_ord': leave.toordinal() if leave else None})
    return rows, mem


def _dept_leaders(emp_mem):
    """每部门取职级最高者为 leader；返回 {dept_id: emp_id}。"""
    rank = {'M4': 9, 'M3': 8, 'M2': 7, 'M1': 6, 'P6': 5, 'P5': 4, 'P4': 3, 'P3': 2}
    best = {}
    for e in emp_mem:
        r = rank.get(e['level'], 1)
        if e['dept'] not in best or r > best[e['dept']][0]:
            best[e['dept']] = (r, e['id'])
    return {d: v[1] for d, v in best.items()}


# ---------------------------------------------------------------- 会员（按日）
class MemberGen:
    """会员按注册曲线逐日生成；引擎持有，member_id 连续分配。"""

    CHANNEL_W = [('app', 55), ('mini', 20), ('h5', 10), ('pc', 8), ('offline', 7)]

    def __init__(self, start_id=1, start_no=1):
        self.next_id = start_id
        self.next_no = start_no

    def daily_target(self, d: date, rng) -> int:
        """日注册量：基线 420 × 增长 × 大促(1.6 倍放大) × 噪声。"""
        promo, _ = config.promo_factor(d)
        lam = 420 * config.YEARLY_GROWTH[d.year] * (1 + (promo - 1) * 0.18)
        return max(1, int(lam * rng.uniform(0.85, 1.15)))

    def gen_day(self, conn, d: date, rng):
        n = self.daily_target(d, rng)
        if self.next_id + n > config.MEMBER_TOTAL:
            n = max(0, config.MEMBER_TOTAL - self.next_id)
        rows = []
        for _ in range(n):
            mid = self.next_id
            self.next_id += 1
            no = self.next_no
            self.next_no += 1
            female = rng.random() < 0.88
            name = util.person_name(rng, female)
            prov, city, dist = util.REGION.pick(rng)
            reg = util.sample_time_on_day(d, rng)
            age = rng.randrange(18, 60)
            birth = date(reg.year - age, rng.randrange(1, 13), rng.randrange(1, 28))
            rows.append((mid, f'MB{no:08d}', util.nickname(rng), name, util.phone_unique(no),
                         f'mb{no:08d}@{"163.com" if rng.random() < 0.5 else "qq.com"}',
                         2 if female else 1, birth.isoformat(), 1,
                         util.weighted(rng, self.CHANNEL_W), prov, city, dist,
                         util.fmt(reg), util.fmt(reg), 1, 0, util.fmt(reg), util.fmt(reg)))
        bulk_insert(conn, 'sales', 't_member',
                    ['id', 'member_no', 'nickname', 'real_name', 'phone', 'email', 'gender',
                     'birthday', 'member_level', 'register_channel', 'province', 'city',
                     'district', 'register_time', 'last_login_time', 'status', 'is_deleted',
                     'created_at', 'updated_at'], rows)
        return rows


# ---------------------------------------------------------------- 总装
def gen_master(conn, verbose=True):
    """生成全部主数据并写库，返回引擎所需内存结构。"""
    rng = random.Random(config.BASE_SEED + 7)
    log = print if verbose else (lambda *a, **k: None)

    cat_rows, leaves = _categories()
    bulk_insert(conn, 'sales', 't_category',
                ['id', 'category_code', 'category_name', 'parent_id', 'category_level',
                 'is_leaf', 'sort_order', 'status'], cat_rows)
    log(f'  categories: {len(cat_rows)} ({len(leaves)} leaves)')

    prod_rows, sku_rows, skus = _products(leaves, rng)
    bulk_insert(conn, 'sales', 't_product',
                ['id', 'product_no', 'product_name', 'category_id', 'brand_name', 'unit',
                 'weight_g', 'status', 'is_deleted', 'created_at', 'updated_at'], prod_rows)
    bulk_insert(conn, 'sales', 't_product_sku',
                ['id', 'product_id', 'sku_code', 'sku_name', 'spec_json', 'barcode',
                 'sale_price', 'cost_price', 'weight_g', 'status', 'is_deleted',
                 'created_at', 'updated_at'], sku_rows)
    log(f'  products: {len(prod_rows)} SPU / {len(sku_rows)} SKU')

    wh_rows = _warehouses()
    bulk_insert(conn, 'logistics', 't_warehouse',
                ['id', 'warehouse_code', 'warehouse_name', 'warehouse_type', 'province',
                 'city', 'address', 'contact_name', 'contact_phone', 'status',
                 'created_at', 'updated_at'], wh_rows)
    log(f'  warehouses: {len(wh_rows)}')

    sub_rows = _subjects()
    bulk_insert(conn, 'finance', 't_subject',
                ['id', 'subject_code', 'subject_name', 'parent_code', 'subject_type',
                 'balance_direction', 'subject_level', 'is_leaf', 'status',
                 'created_at', 'updated_at'], sub_rows)
    acc_rows = _accounts()
    bulk_insert(conn, 'finance', 't_account',
                ['id', 'account_code', 'account_name', 'account_type', 'bank_name',
                 'account_no', 'currency', 'balance', 'status', 'created_at', 'updated_at'],
                acc_rows)
    log(f'  finance: {len(sub_rows)} subjects / {len(acc_rows)} accounts')

    dept_rows, dept_by_id = _departments()
    pos_rows = _positions()
    bulk_insert(conn, 'hr', 't_department',
                ['id', 'dept_code', 'dept_name', 'parent_id', 'dept_path', 'leader_emp_id',
                 'sort_order', 'status', 'created_at', 'updated_at'], dept_rows)
    bulk_insert(conn, 'hr', 't_position',
                ['id', 'position_code', 'position_name', 'dept_id', 'position_family',
                 'position_level', 'status', 'created_at', 'updated_at'], pos_rows)

    erng = random.Random(config.BASE_SEED + 11)
    emp_rows, emp_mem = _employees(erng)
    leaders = _dept_leaders(emp_mem)
    # direct_manager：本部门 leader（自己是 leader 则挂上级部门 leader）
    for row_i, e in enumerate(emp_mem):
        mgr = leaders.get(e['dept'])
        if mgr == e['id']:
            parent = dept_by_id[e['dept']][3]
            mgr = leaders.get(parent, 0)
        emp_rows[row_i] = emp_rows[row_i][:10] + (mgr or 0,) + emp_rows[row_i][11:]
    bulk_insert(conn, 'hr', 't_employee',
                ['id', 'emp_no', 'emp_name', 'gender', 'birthday', 'id_card_no', 'phone',
                 'email', 'dept_id', 'position_id', 'direct_manager_id', 'hire_date',
                 'regular_date', 'leave_date', 'emp_status', 'work_city', 'education',
                 'recruit_channel', 'is_deleted', 'created_at', 'updated_at'], emp_rows)
    # 回填部门负责人
    cur = conn.cursor()
    for did, emp_id in leaders.items():
        cur.execute('UPDATE `hr`.`t_department` SET leader_emp_id=%s WHERE id=%s', (emp_id, did))
    conn.commit()
    log(f'  hr: {len(dept_rows)} depts / {len(pos_rows)} positions / {len(emp_rows)} employees')

    return {
        'leaves': leaves,
        'skus': skus,
        'warehouses': wh_rows,
        'employees': emp_mem,
        'leaders': leaders,
        'subjects': {r[1]: r for r in sub_rows},   # code -> row
        'accounts': acc_rows,
    }
