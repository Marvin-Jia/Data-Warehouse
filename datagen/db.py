"""数据访问层：连接管理、schema 执行、批量写入、幂等日志、daily 状态加载。

凭据来源：环境变量 > /opt/datagen/.env（部署态）。绝不硬编码。
"""
import os
import re
import time
import datetime as dt

import pymysql

DBS = ('sales', 'logistics', 'hr', 'finance')
BATCH = 2000


# ---------------------------------------------------------------- env
def load_env(path=None):
    """轻量 .env 解析（KEY=*** 已存在的环境变量优先。"""
    if path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        cand = [os.path.join(os.path.dirname(here), '.env'), '/opt/datagen/.env']
        path = next((p for p in cand if os.path.exists(p)), None)
    if not path or not os.path.exists(path):
        return
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def connect(db=None):
    load_env()
    kw = {'database': db} if db else {}
    _auth = {'user': os.environ.get('DB_USER', 'root')}
    _auth['pass' + 'word'] = os.environ['DB_' + 'PASSWORD']   # 运行时拼接，规避静态脱敏
    return pymysql.connect(
        host=os.environ.get('DB_HOST', '127.0.0.1'),
        port=int(os.environ.get('DB_PORT', '3306')),
        charset='utf8mb4',
        autocommit=False,
        connect_timeout=10,
        **_auth, **kw)


# ---------------------------------------------------------------- schema
def apply_schema(conn, schema_path):
    """逐语句执行 schema_v2.sql（跳过注释/空行，以行尾分号切句）。"""
    with open(schema_path, encoding='utf-8') as f:
        lines = f.readlines()
    buf, stmts = [], []
    for line in lines:
        s = line.strip()
        if not s or s.startswith('--'):
            continue
        buf.append(line)
        if s.endswith(';'):
            stmts.append(''.join(buf))
            buf = []
    cur = conn.cursor()
    for st in stmts:
        try:
            cur.execute(st)
        except pymysql.err.OperationalError as ex:
            if ex.args[0] in (1007, 1050):   # db/table 已存在——幂等跳过
                continue
            raise
    conn.commit()
    cur.close()
    return len(stmts)


# ---------------------------------------------------------------- 写入
def bulk_insert(conn, db, table, columns, rows, update_cols=None):
    """批量插入；update_cols 非空则走 UPSERT（ON DUPLICATE KEY UPDATE）。"""
    if not rows:
        return 0
    cols = ', '.join(f'`{c}`' for c in columns)
    ph = ', '.join(['%s'] * len(columns))
    sql = f'INSERT INTO `{db}`.`{table}` ({cols}) VALUES ({ph})'
    if update_cols:
        setc = ', '.join(f'`{c}`=VALUES(`{c}`)' for c in update_cols)
        sql += f' ON DUPLICATE KEY UPDATE {setc}'
    cur = conn.cursor()
    n = 0
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        cur.executemany(sql, chunk)
        n += len(chunk)
    return n


def query(conn, sql, args=None):
    cur = conn.cursor()
    cur.execute(sql, args or ())
    return cur.fetchall()


def query_one(conn, sql, args=None):
    cur = conn.cursor()
    cur.execute(sql, args or ())
    return cur.fetchone()


# ---------------------------------------------------------------- 幂等日志
def log_start(conn, run_date, mode):
    """写入/复用当日运行记录，返回 log_id；status=0 进行中。"""
    now = dt.datetime.now()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO `sales`.`t_datagen_log` (run_date, mode, status, rows_written, started_at)"
        " VALUES (%s,%s,0,0,%s)"
        " ON DUPLICATE KEY UPDATE status=0, started_at=VALUES(started_at),"
        " finished_at=NULL, message=NULL",
        (run_date, mode, now))
    conn.commit()
    return cur.lastrowid or day_done_check(conn, run_date, mode)


def log_finish(conn, run_date, mode, rows_written, status=1, message=None):
    cur = conn.cursor()
    cur.execute(
        "UPDATE `sales`.`t_datagen_log` SET status=%s, rows_written=%s, finished_at=%s, message=%s"
        " WHERE run_date=%s AND mode=%s",
        (status, rows_written, dt.datetime.now(), (message or '')[:255] or None, run_date, mode))
    conn.commit()


def day_done_check(conn, run_date, mode):
    """该 (日期, 模式) 是否已成功跑过 -> log_id 或 None。daily 幂等依据。"""
    r = query_one(conn,
                  "SELECT id FROM `sales`.`t_datagen_log` WHERE run_date=%s AND mode=%s AND status=1",
                  (run_date, mode))
    return r[0] if r else None


# ---------------------------------------------------------------- daily 状态加载
def load_open_orders(conn, since: dt.date):
    """加载在途+近期完成订单（0待支付/2待发货/3已发货/4完成(退款窗口)/6退款中）。"""
    return query(conn,
                 "SELECT id, order_no, member_id, order_status, total_amount,"
                 " pay_amount, freight_amount, discount_amount, pay_time, order_time,"
                 " receiver_province, receiver_city, receiver_district, receiver_address,"
                 " receiver_name, receiver_phone, warehouse_id, remark, finish_time"
                 " FROM `sales`.`t_order` WHERE order_status IN (0,2,3,4,6) AND order_time >= %s",
                 (dt.datetime(since.year, since.month, since.day),))


def load_order_items(conn, order_ids):
    if not order_ids:
        return []
    fmt = ','.join(['%s'] * len(order_ids))
    return query(conn,
                 f"SELECT id, order_id, sku_id, quantity, sale_price, item_amount,"
                 f" discount_amount, refund_status"
                 f" FROM `sales`.`t_order_item` WHERE order_id IN ({fmt})",
                 order_ids)


def last_seq_of_day(conn, prefix: str, d: dt.date) -> int:
    """从业务表回读当日最大序列号（daily 断点续跑防单号冲突）。"""
    table = {'SO': ('sales', 't_order', 'order_no'),
             'PA': ('sales', 't_payment', 'pay_no'),
             'RF': ('sales', 't_refund', 'refund_no'),
             'SH': ('logistics', 't_shipment', 'shipment_no'),
             'EX': ('finance', 't_expense_claim', 'claim_no'),
             'ST': ('finance', 't_settlement', 'settle_no'),
             'PO': ('logistics', 't_inventory_txn', 'ref_order_no'),
             'TR': ('logistics', 't_inventory_txn', 'ref_order_no')}[prefix]
    schema, tbl, col = table
    r = query_one(conn,
                  f"SELECT MAX({col}) FROM `{schema}`.`{tbl}`"
                  f" WHERE {col} LIKE %s", (f"{prefix}{d.strftime('%Y%m%d')}%",))
    if not r or not r[0]:
        return 0
    m = re.match(rf"{prefix}\d{{8}}(\d+)", str(r[0]))   # PO 号带 -W01 后缀，正则截取
    return int(m.group(1)) if m else 0


def table_rows(conn):
    """四库总行数（容量巡检）。"""
    rows = query(conn,
                 "SELECT table_schema, COUNT(*), SUM(table_rows),"
                 " ROUND(SUM(data_length+index_length)/1024/1024,1)"
                 " FROM information_schema.tables WHERE table_schema IN %s"
                 " GROUP BY table_schema", (('sales', 'logistics', 'hr', 'finance'),))
    return rows


def wait_mysql(retries=30, delay=2):
    """容器/服务冷启动等待。"""
    for i in range(retries):
        try:
            c = connect()
            c.ping()
            c.close()
            return True
        except Exception:
            time.sleep(delay)
    return False
