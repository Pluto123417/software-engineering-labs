"""SQLite 数据库和写事务。"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone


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
"""


def connect(database_path):
    """打开连接，启用外键，并等待正在进行的写入短暂完成。"""
    connection = sqlite3.connect(database_path, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize(connection):
    """在空库中建立表，已有数据可以继续使用。"""
    connection.executescript(SCHEMA)


@contextmanager
def write_transaction(connection):
    """先取得写锁，业务校验与修改在同一个事务内完成。"""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def now_text():
    """用 UTC 时间保存业务时间，便于比较先后。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
