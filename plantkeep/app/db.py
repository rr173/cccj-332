"""SQLite 连接、schema 与事务助手。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS greenhouses (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

-- 母株：来源分组 + 指定的最低活体备份数
CREATE TABLE IF NOT EXISTS mothers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,
    source_group TEXT NOT NULL,
    min_backups  INTEGER NOT NULL CHECK (min_backups >= 0)
);

-- 来源批：同一次分株结成一个批，编号唯一、不可重复登记。
-- parent_plant_id 是被分株的植株（母株本体或某个子株）；
-- root_batch_id 是"原母株之后第一代分株批"，同一条兄弟线的后代共享同一个根批。
CREATE TABLE IF NOT EXISTS batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    mother_id       INTEGER NOT NULL REFERENCES mothers(id),
    parent_plant_id INTEGER NOT NULL REFERENCES plants(id),
    root_batch_id   INTEGER REFERENCES batches(id),
    created_at      TEXT NOT NULL
);

-- 活体植株。母株本体也是一株（is_mother_origin=1, batch_id=NULL），但不能计作备份。
-- status: on_shelf 已确认在架 / out_on_loan 借出未返架 / unavailable 不在架（损耗等）
CREATE TABLE IF NOT EXISTS plants (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    mother_id        INTEGER NOT NULL REFERENCES mothers(id),
    batch_id         INTEGER REFERENCES batches(id),
    is_mother_origin INTEGER NOT NULL DEFAULT 0,
    greenhouse_id    INTEGER NOT NULL REFERENCES greenhouses(id),
    status           TEXT NOT NULL DEFAULT 'on_shelf'
                     CHECK (status IN ('on_shelf', 'out_on_loan', 'unavailable')),
    status_reason    TEXT,
    created_at       TEXT NOT NULL
);

-- 谱系明确更正的登记（审计）
CREATE TABLE IF NOT EXISTS lineage_corrections (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES batches(id),
    old_parent_plant_id INTEGER NOT NULL REFERENCES plants(id),
    new_parent_plant_id INTEGER NOT NULL REFERENCES plants(id),
    reason              TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

-- 借单。requested 已申请 / approved 待发（占用植株）/ suspended 停发 /
-- dispatched 已发 / closed 全部返架 / cancelled 已取消（仅未发可取消）
CREATE TABLE IF NOT EXISTS loan_orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    exhibition     TEXT NOT NULL,
    note           TEXT,
    status         TEXT NOT NULL DEFAULT 'requested'
                   CHECK (status IN ('requested', 'approved', 'suspended',
                                     'dispatched', 'closed', 'cancelled')),
    created_at     TEXT NOT NULL,
    approved_at    TEXT,
    dispatched_at  TEXT,
    suspend_reason TEXT
);

-- 借单明细。returned_at 只来自显式返架确认，不能凭展期结束默认。
CREATE TABLE IF NOT EXISTS loan_items (
    order_id    INTEGER NOT NULL REFERENCES loan_orders(id),
    plant_id    INTEGER NOT NULL REFERENCES plants(id),
    returned_at TEXT,
    PRIMARY KEY (order_id, plant_id)
);

-- 污染事件。一个事件可有一个或多个源株；影响范围只按分株谱系向下推导。
CREATE TABLE IF NOT EXISTS contamination_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT UNIQUE,
    note       TEXT,
    created_at TEXT NOT NULL
);

-- 事件的源株（至少一个）。影响株始终包含源株自身。
CREATE TABLE IF NOT EXISTS contamination_sources (
    event_id INTEGER NOT NULL REFERENCES contamination_events(id),
    plant_id INTEGER NOT NULL REFERENCES plants(id),
    PRIMARY KEY (event_id, plant_id)
);

-- 影响株的当前处置。状态：
--   pending 待排查 / quarantined 已隔离 / confirmed_safe 确认安全
-- 植株暂时离开当前影响清单时该行不删除，重新进入后沿用已有处置。
CREATE TABLE IF NOT EXISTS contamination_dispositions (
    event_id   INTEGER NOT NULL REFERENCES contamination_events(id),
    plant_id   INTEGER NOT NULL REFERENCES plants(id),
    status     TEXT NOT NULL
               CHECK (status IN ('pending', 'quarantined', 'confirmed_safe')),
    reason     TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (event_id, plant_id)
);

-- 处置变更审计：只追加，不随谱系更正或植株离开影响清单而删除。
CREATE TABLE IF NOT EXISTS contamination_disposition_changes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   INTEGER NOT NULL REFERENCES contamination_events(id),
    plant_id   INTEGER NOT NULL REFERENCES plants(id),
    old_status TEXT,
    new_status TEXT NOT NULL
               CHECK (new_status IN ('pending', 'quarantined', 'confirmed_safe')),
    reason     TEXT,
    created_at TEXT NOT NULL
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@contextmanager
def tx(conn: sqlite3.Connection):
    """写事务：BEGIN IMMEDIATE 串行化并发写，异常回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
