"""SQLite 数据库和写事务。"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone


# PRIMARY KEY 表示记录编号，REFERENCES 用来约束表之间的关联。
# CHECK 限制字段取值，UNIQUE 防止指定的字段组合重复。
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    account TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    nickname TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('USER', 'ADMIN')),
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);

CREATE TABLE IF NOT EXISTS admin_invites (
    invite_hash TEXT PRIMARY KEY,
    created_by INTEGER NOT NULL REFERENCES users(user_id),
    created_at TEXT NOT NULL,
    used_by INTEGER REFERENCES users(user_id),
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS products (
    product_id INTEGER PRIMARY KEY,
    seller_id INTEGER NOT NULL REFERENCES users(user_id),
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    price_cents INTEGER CHECK (price_cents BETWEEN 1 AND 999999),
    condition TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN (
        '草稿', '待审核', '已发布', '已预约', '交易中', '已完成', '已下架'
    )),
    version INTEGER NOT NULL DEFAULT 1,
    public_visible INTEGER NOT NULL DEFAULT 0 CHECK (public_visible IN (0, 1)),
    violation_flag INTEGER NOT NULL DEFAULT 0 CHECK (violation_flag IN (0, 1)),
    review_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    first_published_at TEXT,
    published_at TEXT
);

CREATE TABLE IF NOT EXISTS product_images (
    image_id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(product_id),
    file_path TEXT NOT NULL,
    sort_order INTEGER NOT NULL,
    UNIQUE (product_id, sort_order)
);

CREATE TABLE IF NOT EXISTS operation_logs (
    log_id INTEGER PRIMARY KEY,
    actor_id INTEGER REFERENCES users(user_id),
    object_type TEXT NOT NULL,
    object_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    before_data TEXT,
    after_data TEXT,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(product_id),
    buyer_id INTEGER NOT NULL REFERENCES users(user_id),
    seller_id INTEGER NOT NULL REFERENCES users(user_id),
    status TEXT NOT NULL CHECK (status IN ('待卖家确认', '已确认', '已取消', '已完成', '已失效')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    closed_by INTEGER REFERENCES users(user_id),
    closed_at TEXT,
    close_action TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    CHECK (buyer_id <> seller_id)
);

-- 只限制有效预约，保留同一商品的多个历史预约。
CREATE UNIQUE INDEX IF NOT EXISTS one_active_reservation
ON reservations (product_id) WHERE status IN ('待卖家确认', '已确认');

CREATE INDEX IF NOT EXISTS reservation_expiry ON reservations (status, expires_at);
CREATE INDEX IF NOT EXISTS reservations_by_buyer ON reservations (buyer_id, reservation_id);
CREATE INDEX IF NOT EXISTS reservations_by_seller ON reservations (seller_id, reservation_id);

CREATE TABLE IF NOT EXISTS trades (
    trade_id INTEGER PRIMARY KEY,
    reservation_id INTEGER NOT NULL UNIQUE REFERENCES reservations(reservation_id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents BETWEEN 1 AND 999999),
    status TEXT NOT NULL CHECK (status IN ('交易中', '已完成', '已取消', '已失效')),
    confirmed_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS request_results (
    request_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    product_id INTEGER NOT NULL,
    payload_fingerprint TEXT NOT NULL,
    message TEXT NOT NULL,
    reservation_id INTEGER REFERENCES reservations(reservation_id)
);
"""


def connect(database_path):
    """打开连接，启用外键，并等待正在进行的写入短暂完成。"""
    # 关闭 sqlite3 自动开启事务的行为，由 write_transaction 显式控制事务。
    connection = sqlite3.connect(database_path, timeout=5, isolation_level=None)
    # sqlite3.Row 允许用 row["role"] 这样的字段名读取查询结果。
    connection.row_factory = sqlite3.Row
    # 外键检查需要在每次打开连接时开启。
    connection.execute("PRAGMA foreign_keys = ON")
    # SQLite 自带的 lower 只处理 ASCII 字母，商品搜索用 Unicode casefold。
    connection.create_function("casefold", 1, str.casefold, deterministic=True)
    return connection


def initialize(connection):
    """在空库中建立表，已有数据可以继续使用。"""
    # executescript 执行整段建表语句，IF NOT EXISTS 只创建缺少的表。
    connection.executescript(SCHEMA)


# contextmanager 让这个函数可以用于 with 语句。
@contextmanager
def write_transaction(connection):
    """先取得写锁，业务校验与修改在同一个事务内完成。"""
    # 先拿到写锁再读取商品，两个写操作就会依次检查数据库中的最新状态。
    connection.execute("BEGIN IMMEDIATE")
    try:
        # yield 交回控制权，让调用方执行 with 代码块中的业务操作。
        yield
        # with 中的操作全部成功时，提交商品和日志的修改。
        connection.commit()
    except BaseException:
        # 出错时撤销这次事务中的数据库修改，并让调用方收到原异常。
        connection.rollback()
        raise


def now_text():
    """用 UTC 时间保存业务时间，便于比较先后。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_log(connection, actor_id, object_type, object_id, action,
               before=None, after=None, reason=""):
    """在当前事务里记录一次业务操作，前后数据用 JSON 保存。"""
    connection.execute(
        """INSERT INTO operation_logs (
               actor_id, object_type, object_id, action, before_data, after_data, reason,
               created_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (actor_id, object_type, object_id, action,
         None if before is None else json.dumps(before, ensure_ascii=False),
         None if after is None else json.dumps(after, ensure_ascii=False), reason, now_text()),
    )
