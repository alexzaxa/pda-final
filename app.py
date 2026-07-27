from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import hmac
import io
import json
import logging
import os
import platform
import re
import secrets
import socket
import sys
import sqlite3
import threading
import time
import textwrap
import unicodedata
import zipfile
import shutil
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, Literal
from xml.sax.saxutils import escape as xml_escape

import uvicorn
from fastapi import Cookie, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DATA_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)
DB_PATH = Path(os.getenv("PDA_DB_PATH", str(DATA_DIR / "restaurant.db")))
SECRET_PATH = Path(os.getenv("PDA_SECRET_PATH", str(DATA_DIR / "session-secret.key")))
MENU_SEED = DATA_DIR / "menu_seed.json"
COOKIE_NAME = "restaurant_pda_session"
DB_LOCK = threading.RLock()
BACKUP_DIR = Path(os.getenv("PDA_BACKUP_DIR", str(BASE_DIR / "backups")))
CERT_DIR = Path(os.getenv("PDA_CERT_DIR", str(BASE_DIR / "certs")))
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
CERT_DIR.mkdir(parents=True, exist_ok=True)
STARTED_AT = time.time()
HEALTH_CACHE = {"at": 0.0, "integrity": None}
HEALTH_CACHE_LOCK = threading.Lock()
def bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return max(minimum, min(maximum, int(os.getenv(name, str(default)))))
    except (TypeError, ValueError):
        return default


SESSION_HOURS = bounded_env_int("PDA_SESSION_HOURS", 12, 1, 168)
SESSION_IDLE_MINUTES = bounded_env_int("PDA_SESSION_IDLE_MINUTES", 30, 5, 1440)
LOGIN_MAX_FAILURES = bounded_env_int("PDA_LOGIN_MAX_FAILURES", 5, 3, 50)
LOGIN_IP_MAX_FAILURES = bounded_env_int("PDA_LOGIN_IP_MAX_FAILURES", 25, LOGIN_MAX_FAILURES, 500)
LOGIN_WINDOW_MINUTES = bounded_env_int("PDA_LOGIN_WINDOW_MINUTES", 10, 1, 1440)
LOGIN_LOCK_MINUTES = bounded_env_int("PDA_LOGIN_LOCK_MINUTES", 15, 1, 1440)
BACKUP_HOUR = bounded_env_int("PDA_BACKUP_HOUR", 3, 0, 23)
BACKUP_RETENTION = bounded_env_int("PDA_BACKUP_RETENTION", 30, 1, 365)
ENABLE_DOCS = os.getenv("PDA_ENABLE_DOCS", "0") == "1"

logger = logging.getLogger("restaurant_pda")
logger.setLevel(logging.INFO)
if not logger.handlers:
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(LOG_DIR / "restaurant-pda.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_today() -> str:
    return datetime.now().astimezone().date().isoformat()


def local_date_utc_bounds(day) -> tuple[str, str]:
    """Return inclusive/exclusive UTC timestamps for a date in the server timezone."""
    local_zone = datetime.now().astimezone().tzinfo
    start = datetime.combine(day, datetime.min.time(), tzinfo=local_zone)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds"), end.astimezone(timezone.utc).isoformat(timespec="seconds")


def get_secret() -> bytes:
    if not SECRET_PATH.exists():
        SECRET_PATH.write_bytes(secrets.token_bytes(48))
    return SECRET_PATH.read_bytes()


def hash_password(password: str) -> str:
    """Memory-hard scrypt password hashing. Legacy PBKDF2 hashes remain verifiable."""
    salt = secrets.token_bytes(16)
    n, r, p = 2**14, 8, 1
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt" and len(parts) == 6:
            _, n, r, p, salt_hex, digest_hex = parts
            actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32)
            return hmac.compare_digest(actual.hex(), digest_hex)
        if parts[0] == "pbkdf2_sha256" and len(parts) == 4:
            _, iterations, salt_hex, digest_hex = parts
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
            return hmac.compare_digest(actual.hex(), digest_hex)
    except Exception:
        logger.exception("Password verification failed")
    return False


def password_needs_rehash(stored: str) -> bool:
    return not stored.startswith("scrypt$")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def create_session(user_id: int, ip_address: str = "", user_agent: str = "") -> str:
    token = secrets.token_urlsafe(48)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=SESSION_HOURS)
    idle_expires = now + timedelta(minutes=SESSION_IDLE_MINUTES)
    with transaction() as conn:
        conn.execute(
            """INSERT INTO sessions(token_hash,user_id,created_at,expires_at,last_seen_at,idle_expires_at,ip_address,user_agent)
               VALUES(?,?,?,?,?,?,?,?)""",
            (token_hash(token), user_id, now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds"),
             now.isoformat(timespec="seconds"), idle_expires.isoformat(timespec="seconds"), ip_address[:80], user_agent[:300]),
        )
    return token


def parse_session(token: str | None, touch: bool = True) -> int | None:
    if not token:
        return None
    now = datetime.now(timezone.utc)
    digest = token_hash(token)
    with connect() as conn:
        session = conn.execute(
            "SELECT * FROM sessions WHERE token_hash=? AND revoked_at IS NULL", (digest,)
        ).fetchone()
        if not session:
            return None
        if parse_dt(session["expires_at"]) <= now or parse_dt(session["idle_expires_at"]) <= now:
            conn.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=?", (utcnow(), digest))
            conn.commit()
            return None
        if touch and (now - parse_dt(session["last_seen_at"])).total_seconds() >= 60:
            conn.execute(
                "UPDATE sessions SET last_seen_at=?,idle_expires_at=? WHERE token_hash=?",
                (now.isoformat(timespec="seconds"), (now + timedelta(minutes=SESSION_IDLE_MINUTES)).isoformat(timespec="seconds"), digest),
            )
            conn.commit()
        return int(session["user_id"])


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with transaction() as conn:
        conn.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL", (utcnow(), token_hash(token)))


class ClosingSQLiteConnection(sqlite3.Connection):
    """Make `with connect()` close the handle as callers naturally expect."""
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False, factory=ClosingSQLiteConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def transaction():
    with DB_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def rows(query: str, params: tuple = ()) -> list[dict]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def row(query: str, params: tuple = ()) -> dict | None:
    with connect() as conn:
        result = conn.execute(query, params).fetchone()
        return dict(result) if result else None


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('waiter','admin')), password_hash TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, deleted_at TEXT,
  account_type TEXT NOT NULL DEFAULT 'standard' CHECK(account_type IN ('standard','register'))
);
CREATE TABLE IF NOT EXISTS restaurant_tables (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, capacity INTEGER NOT NULL DEFAULT 4,
  is_complimentary INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'available', guest_count INTEGER NOT NULL DEFAULT 0,
  current_order_id INTEGER, last_order_id INTEGER, opened_by INTEGER, opened_at TEXT,
  version INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY AUTOINCREMENT, section_name TEXT NOT NULL, name TEXT NOT NULL,
  slug TEXT NOT NULL, image TEXT, section_order INTEGER NOT NULL, sort_order INTEGER NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY AUTOINCREMENT, category_id INTEGER NOT NULL REFERENCES categories(id),
  name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', price_cents INTEGER NOT NULL,
  image TEXT, available INTEGER NOT NULL DEFAULT 1, sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS modifier_groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  name TEXT NOT NULL, required INTEGER NOT NULL DEFAULT 0, min_select INTEGER NOT NULL DEFAULT 0,
  max_select INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS modifier_options (
  id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL REFERENCES modifier_groups(id) ON DELETE CASCADE,
  name TEXT NOT NULL, price_cents INTEGER NOT NULL DEFAULT 0, available INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT, table_id INTEGER NOT NULL REFERENCES restaurant_tables(id),
  waiter_id INTEGER NOT NULL REFERENCES users(id), status TEXT NOT NULL DEFAULT 'open',
  discount_cents INTEGER NOT NULL DEFAULT 0, payment_status TEXT NOT NULL DEFAULT 'unpaid',
  payment_method TEXT, opened_at TEXT NOT NULL, closed_at TEXT, version INTEGER NOT NULL DEFAULT 0,
  merged_into_order_id INTEGER, receipt_number TEXT, receipt_issued_at TEXT
);
CREATE TABLE IF NOT EXISTS order_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  product_id INTEGER NOT NULL REFERENCES products(id), product_name TEXT NOT NULL,
  base_price_cents INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL, quantity INTEGER NOT NULL,
  notes TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft', client_token TEXT UNIQUE,
  created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL, submitted_at TEXT,
  updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
  seat_number INTEGER NOT NULL DEFAULT 0 CHECK(seat_number BETWEEN 0 AND 50)
);
CREATE TABLE IF NOT EXISTS order_item_modifiers (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
  option_id INTEGER, group_name TEXT NOT NULL, option_name TEXT NOT NULL, price_cents INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id),
  amount_cents INTEGER NOT NULL, method TEXT NOT NULL, created_by INTEGER NOT NULL REFERENCES users(id),
  request_id TEXT UNIQUE NOT NULL, voided INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  tip_cents INTEGER NOT NULL DEFAULT 0, tendered_cents INTEGER, change_due_cents INTEGER NOT NULL DEFAULT 0,
  receipt_number TEXT, voided_at TEXT, voided_by INTEGER REFERENCES users(id), void_reason TEXT NOT NULL DEFAULT '',
  payment_kind TEXT NOT NULL DEFAULT 'full' CHECK(payment_kind IN ('full','item','split')),
  split_id INTEGER REFERENCES bill_splits(id)
);
CREATE TABLE IF NOT EXISTS payment_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, payment_id INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
  order_item_id INTEGER NOT NULL REFERENCES order_items(id), quantity INTEGER NOT NULL CHECK(quantity > 0),
  unit_price_cents INTEGER NOT NULL, amount_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bill_splits (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  label TEXT NOT NULL, amount_cents INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0,
  payment_method TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, action TEXT NOT NULL, entity_type TEXT NOT NULL,
  entity_id INTEGER, details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY, user_id INTEGER NOT NULL, endpoint TEXT NOT NULL,
  response_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, idle_expires_at TEXT NOT NULL,
  revoked_at TEXT, ip_address TEXT NOT NULL DEFAULT '', user_agent TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS login_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, ip_address TEXT NOT NULL, success INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_product_preferences (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  favorite INTEGER NOT NULL DEFAULT 0,
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  PRIMARY KEY(user_id,product_id)
);
CREATE TABLE IF NOT EXISTS backup_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT UNIQUE NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0, created_by INTEGER, created_at TEXT NOT NULL, details TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS maintenance_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, status TEXT NOT NULL, details TEXT NOT NULL DEFAULT '',
  created_by INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS register_notifications (
  notification_id TEXT PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id),
  payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
  acknowledged_at TEXT, acknowledged_by INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS item_removal_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_user_id INTEGER NOT NULL REFERENCES users(id),
  waiter_user_id INTEGER NOT NULL REFERENCES users(id),
  order_id INTEGER NOT NULL REFERENCES orders(id),
  table_id INTEGER NOT NULL REFERENCES restaurant_tables(id),
  product_name TEXT NOT NULL, quantity INTEGER NOT NULL,
  unit_price_cents INTEGER NOT NULL, item_status TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '', removal_type TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_payment_items_payment ON payment_items(payment_id);
CREATE INDEX IF NOT EXISTS idx_payment_items_order_item ON payment_items(order_item_id);
CREATE INDEX IF NOT EXISTS idx_orders_table ON orders(table_id);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_login_attempts_lookup ON login_attempts(username,ip_address,created_at);
CREATE INDEX IF NOT EXISTS idx_user_product_recent ON user_product_preferences(user_id,last_used_at);
CREATE INDEX IF NOT EXISTS idx_register_notifications_pending ON register_notifications(acknowledged_at,created_at);
CREATE INDEX IF NOT EXISTS idx_item_removal_waiter_created ON item_removal_log(waiter_user_id,created_at);
"""


def audit(conn: sqlite3.Connection, user_id: int | None, action: str, entity_type: str, entity_id: int | None, details: str = ""):
    conn.execute("INSERT INTO audit_log(user_id,action,entity_type,entity_id,details,created_at) VALUES(?,?,?,?,?,?)",
                 (user_id, action, entity_type, entity_id, details, utcnow()))
    logger.info("user=%s action=%s entity=%s:%s details=%s", user_id, action, entity_type, entity_id, details)


def record_item_removal(
    conn: sqlite3.Connection,
    actor_user_id: int,
    item: sqlite3.Row,
    quantity: int,
    reason: str,
    removal_type: str,
) -> None:
    order=conn.execute("SELECT waiter_id,table_id FROM orders WHERE id=?",(item["order_id"],)).fetchone()
    if not order:raise HTTPException(404,"Order not found")
    conn.execute(
        """INSERT INTO item_removal_log(
             actor_user_id,waiter_user_id,order_id,table_id,product_name,quantity,
             unit_price_cents,item_status,reason,removal_type,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            actor_user_id,order["waiter_id"],item["order_id"],order["table_id"],
            item["product_name"],quantity,item["unit_price_cents"],item["status"],
            reason.strip(),removal_type,utcnow(),
        ),
    )


def init_db():
    with transaction() as conn:
        conn.executescript(SCHEMA)

        # Lightweight migrations for projects that already have a database.
        order_columns = {column["name"] for column in conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "receipt_number" not in order_columns:
            conn.execute("ALTER TABLE orders ADD COLUMN receipt_number TEXT")
        if "receipt_issued_at" not in order_columns:
            conn.execute("ALTER TABLE orders ADD COLUMN receipt_issued_at TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_receipt_number ON orders(receipt_number) WHERE receipt_number IS NOT NULL")

        user_columns = {column["name"] for column in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "must_change_password" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        if "password_changed_at" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN password_changed_at TEXT")
        if "deleted_at" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN deleted_at TEXT")
        if "account_type" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN account_type TEXT NOT NULL DEFAULT 'standard'")

        payment_columns = {column["name"] for column in conn.execute("PRAGMA table_info(payments)").fetchall()}
        if "tip_cents" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN tip_cents INTEGER NOT NULL DEFAULT 0")
        if "tendered_cents" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN tendered_cents INTEGER")
        if "change_due_cents" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN change_due_cents INTEGER NOT NULL DEFAULT 0")
        if "receipt_number" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN receipt_number TEXT")
        if "voided_at" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN voided_at TEXT")
        if "voided_by" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN voided_by INTEGER REFERENCES users(id)")
        if "void_reason" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN void_reason TEXT NOT NULL DEFAULT ''")
        if "payment_kind" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN payment_kind TEXT NOT NULL DEFAULT 'full'")
        if "split_id" not in payment_columns:
            conn.execute("ALTER TABLE payments ADD COLUMN split_id INTEGER REFERENCES bill_splits(id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_receipt_number ON payments(receipt_number) WHERE receipt_number IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_split ON payments(split_id)")

        item_columns = {column["name"] for column in conn.execute("PRAGMA table_info(order_items)").fetchall()}
        if "seat_number" not in item_columns:
            conn.execute("ALTER TABLE order_items ADD COLUMN seat_number INTEGER NOT NULL DEFAULT 0")

        table_columns = {column["name"] for column in conn.execute("PRAGMA table_info(restaurant_tables)").fetchall()}
        if "is_complimentary" not in table_columns:
            conn.execute("ALTER TABLE restaurant_tables ADD COLUMN is_complimentary INTEGER NOT NULL DEFAULT 0")

        # Always ensure the administrator and the six restaurant waiter profiles exist.
        # A soft-deleted seeded profile keeps its username reserved and is not recreated.
        default_users = [
            ("admin", "Administrator", "admin", "admin123"),
            ("MANOS", "MANOS", "admin", "manos12345"),
            ("waiter1", "Αφροδίτη", "waiter", "1234"),
            ("waiter2", "Άννα", "waiter", "1234"),
            ("waiter3", "Μαργαρίτα", "waiter", "1234"),
            ("waiter4", "Ποπη", "waiter", "1234"),
            ("waiter5", "Ντίνα", "waiter", "1234"),
            ("waiter6", "Μαριος", "waiter", "1234"),
        ]
        for username, display, role, password in default_users:
            existing_user = conn.execute("SELECT id,password_hash,must_change_password FROM users WHERE username=?", (username,)).fetchone()
            if not existing_user:
                conn.execute(
                    """INSERT INTO users(username,display_name,role,password_hash,created_at,must_change_password)
                       VALUES(?,?,?,?,?,1)""",
                    (username, display, role, hash_password(password), utcnow()),
                )
            elif verify_password(password, existing_user["password_hash"]):
                conn.execute("UPDATE users SET must_change_password=1 WHERE id=?", (existing_user["id"],))

        register_user = conn.execute("SELECT id,password_hash FROM users WHERE username='register'").fetchone()
        if not register_user:
            conn.execute(
                """INSERT INTO users(username,display_name,role,password_hash,created_at,must_change_password,account_type)
                   VALUES('register','Register','waiter',?,?,1,'register')""",
                (hash_password("register123"), utcnow()),
            )
        else:
            conn.execute("UPDATE users SET account_type='register' WHERE id=?", (register_user["id"],))
            if verify_password("register123", register_user["password_hash"]):
                conn.execute("UPDATE users SET must_change_password=1 WHERE id=?", (register_user["id"],))

        # Ensure tables 1-27 exist without deleting or changing existing table data.
        for i in range(1, 28):
            conn.execute(
                "INSERT OR IGNORE INTO restaurant_tables(name,capacity) VALUES(?,?)",
                (f"Τραπέζι {i}", 4 if i <= 20 else 6),
            )
        conn.execute("INSERT OR IGNORE INTO restaurant_tables(name,capacity,is_complimentary) VALUES('MANOS',1,1)")
        conn.execute("UPDATE restaurant_tables SET is_complimentary=1 WHERE name='MANOS'")
        if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0 and MENU_SEED.exists():
            seed = json.loads(MENU_SEED.read_text(encoding="utf-8"))
            for section in seed:
                for group in section["groups"]:
                    cur = conn.execute("INSERT INTO categories(section_name,name,slug,image,section_order,sort_order) VALUES(?,?,?,?,?,?)",
                        (section["section"], group["name"], section["slug"], section["image"], section["order"], group["order"]))
                    category_id = cur.lastrowid
                    for p_index, product in enumerate(group["products"], 1):
                        curp = conn.execute("INSERT INTO products(category_id,name,description,price_cents,image,sort_order,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                            (category_id, product["name"], product["description"], product["price_cents"], section["image"], p_index, utcnow(), utcnow()))
                        product_id = curp.lastrowid
                        for mg in product.get("modifiers", []):
                            curg = conn.execute("INSERT INTO modifier_groups(product_id,name,required,min_select,max_select) VALUES(?,?,?,?,?)",
                                (product_id, mg["name"], int(mg["required"]), mg["min_select"], mg["max_select"]))
                            for option in mg["options"]:
                                conn.execute("INSERT INTO modifier_options(group_id,name,price_cents) VALUES(?,?,?)",
                                    (curg.lastrowid, option["name"], option["price_cents"]))

        # Sugar is a standard, required tap choice for coffee only.  Keep this
        # migration idempotent so existing restaurant databases gain the choices
        # without changing orders, prices, or modifiers on other menu sections.
        coffee_products = conn.execute(
            """SELECT p.id FROM products p
               JOIN categories c ON c.id=p.category_id
               WHERE LOWER(TRIM(c.slug))='coffee'"""
        ).fetchall()
        sugar_options = ("Χωρίς ζάχαρη", "50% ζάχαρη", "Με ζάχαρη")
        for coffee_product in coffee_products:
            sugar_group = conn.execute(
                "SELECT id FROM modifier_groups WHERE product_id=? AND name='Ζάχαρη'",
                (coffee_product["id"],),
            ).fetchone()
            if sugar_group:
                group_id = sugar_group["id"]
                conn.execute(
                    "UPDATE modifier_groups SET required=1,min_select=1,max_select=1 WHERE id=?",
                    (group_id,),
                )
            else:
                group_id = conn.execute(
                    """INSERT INTO modifier_groups(product_id,name,required,min_select,max_select)
                       VALUES(?,'Ζάχαρη',1,1,1)""",
                    (coffee_product["id"],),
                ).lastrowid
            for option_name in sugar_options:
                conn.execute(
                    """INSERT INTO modifier_options(group_id,name,price_cents,available)
                       SELECT ?,?,0,1 WHERE NOT EXISTS(
                           SELECT 1 FROM modifier_options WHERE group_id=? AND name=?
                       )""",
                    (group_id, option_name, group_id, option_name),
                )
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('restaurant_name','More Than a Kiosk')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('restaurant_address','Ποσειδώνος 13, Χαλκούτσι, Αττική')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('restaurant_phone','22950 71211')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('restaurant_vat_number','')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('receipt_footer','Ευχαριστούμε πολύ!')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('currency','EUR')")
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('backup_hour',?)", (str(BACKUP_HOUR),))
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('printer_name','')")
        conn.execute("DELETE FROM sessions WHERE revoked_at IS NOT NULL OR expires_at < ?", (utcnow(),))
        conn.execute("DELETE FROM login_attempts WHERE created_at < ?", ((datetime.now(timezone.utc)-timedelta(days=7)).isoformat(timespec='seconds'),))
        conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?", ((datetime.now(timezone.utc)-timedelta(days=30)).isoformat(timespec='seconds'),))


def client_ip(request: Request) -> str:
    # Uvicorn proxy headers are deliberately disabled. Trusting a client-supplied
    # X-Forwarded-For value would let anyone bypass rate limits and forge audits.
    return request.client.host if request.client else "unknown"


def login_block_status(username: str, ip_address: str) -> int:
    now = datetime.now(timezone.utc)
    def remaining(attempts: list[dict], threshold: int) -> int:
        if len(attempts) < threshold:
            return 0
        newest = parse_dt(attempts[0]["created_at"])
        threshold_oldest = parse_dt(attempts[threshold - 1]["created_at"])
        if newest - threshold_oldest > timedelta(minutes=LOGIN_WINDOW_MINUTES):
            return 0
        return max(0, int(((newest + timedelta(minutes=LOGIN_LOCK_MINUTES)) - now).total_seconds()))

    username_attempts = rows(
        "SELECT created_at FROM login_attempts WHERE success=0 AND lower(username)=lower(?) ORDER BY id DESC LIMIT ?",
        (username, LOGIN_MAX_FAILURES),
    )
    ip_attempts = rows(
        "SELECT created_at FROM login_attempts WHERE success=0 AND ip_address=? ORDER BY id DESC LIMIT ?",
        (ip_address, LOGIN_IP_MAX_FAILURES),
    )
    return max(remaining(username_attempts, LOGIN_MAX_FAILURES), remaining(ip_attempts, LOGIN_IP_MAX_FAILURES))


def record_login_attempt(username: str, ip_address: str, success: bool) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT INTO login_attempts(username,ip_address,success,created_at) VALUES(?,?,?,?)",
            (username[:80], ip_address[:80], int(success), utcnow()),
        )
        if success:
            conn.execute("DELETE FROM login_attempts WHERE success=0 AND (lower(username)=lower(?) OR ip_address=?)", (username, ip_address))


def validate_password(password: str, role: str) -> None:
    if role == "admin":
        if len(password) < 10 or not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
            raise HTTPException(422, "Administrator passwords require at least 10 characters with letters and numbers")
    else:
        if len(password) < 4:
            raise HTTPException(422, "Waiter PIN/password must contain at least 4 characters")


def database_integrity() -> dict:
    started = time.time()
    try:
        with connect() as conn:
            quick = conn.execute("PRAGMA quick_check").fetchone()[0]
            foreign_keys = [dict(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
        ok = quick == "ok" and not foreign_keys
        return {"ok": ok, "quick_check": quick, "foreign_key_errors": len(foreign_keys), "duration_ms": round((time.time()-started)*1000)}
    except Exception as exc:
        logger.exception("Database integrity check failed")
        return {"ok": False, "quick_check": "error", "foreign_key_errors": -1, "duration_ms": round((time.time()-started)*1000), "error": str(exc)}


def cached_database_integrity(max_age_seconds: int = 60) -> dict:
    with HEALTH_CACHE_LOCK:
        if HEALTH_CACHE["integrity"] is not None and time.time() - HEALTH_CACHE["at"] < max_age_seconds:
            return dict(HEALTH_CACHE["integrity"])
    result = database_integrity()
    with HEALTH_CACHE_LOCK:
        HEALTH_CACHE["integrity"] = dict(result)
        HEALTH_CACHE["at"] = time.time()
    return result


def set_integrity_cache(result: dict) -> None:
    with HEALTH_CACHE_LOCK:
        HEALTH_CACHE["integrity"] = dict(result)
        HEALTH_CACHE["at"] = time.time()


def create_database_backup(reason: str = "manual", user_id: int | None = None) -> dict:
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    safe_reason = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(reason)).strip("-")[:40] or "backup"
    filename = f"restaurant-pda-{stamp}-{safe_reason}.zip"
    target = BACKUP_DIR / filename
    temp_dir = BACKUP_DIR / f".tmp-{secrets.token_hex(6)}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    snapshot = temp_dir / "restaurant.db"
    try:
        with DB_LOCK:
            with connect() as src, closing(sqlite3.connect(snapshot)) as dst:
                src.backup(dst); dst.commit()
        with closing(sqlite3.connect(snapshot)) as check_conn:
            check = check_conn.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"Backup integrity check failed: {check}")
        manifest = {
            "created_at": utcnow(), "reason": reason, "database": "restaurant.db",
            "app_version": (BASE_DIR / "VERSION.txt").read_text(encoding="utf-8").strip() if (BASE_DIR / "VERSION.txt").exists() else "unknown",
        }
        (temp_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for file in temp_dir.iterdir():
                archive.write(file, file.name)
        size = target.stat().st_size
        with transaction() as conn:
            conn.execute(
                "INSERT INTO backup_records(filename,reason,status,size_bytes,created_by,created_at,details) VALUES(?,?,?,?,?,?,?)",
                (filename, reason, "success", size, user_id, utcnow(), "SQLite online backup + quick_check"),
            )
            audit(conn, user_id, "create_backup", "system", None, f"{filename}; reason={reason}; bytes={size}")
        backups = sorted(BACKUP_DIR.glob("restaurant-pda-*.zip"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old in backups[BACKUP_RETENTION:]:
            with suppress(OSError): old.unlink()
        return {"ok": True, "filename": filename, "size_bytes": size, "created_at": utcnow(), "reason": reason}
    except Exception as exc:
        logger.exception("Backup creation failed")
        with suppress(Exception):
            with transaction() as conn:
                conn.execute(
                    "INSERT INTO backup_records(filename,reason,status,size_bytes,created_by,created_at,details) VALUES(?,?,?,?,?,?,?)",
                    (filename, reason, "failed", 0, user_id, utcnow(), str(exc)),
                )
                audit(conn, user_id, "backup_failed", "system", None, str(exc))
        with suppress(OSError): target.unlink()
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def restore_database_backup(filename: str, user_id: int) -> dict:
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.endswith(".zip"):
        raise HTTPException(400, "Invalid backup filename")
    source_zip = BACKUP_DIR / safe_name
    if not source_zip.exists():
        raise HTTPException(404, "Backup not found")
    safety = create_database_backup("pre-restore", user_id)
    temp_dir = BACKUP_DIR / f".restore-{secrets.token_hex(6)}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(source_zip) as archive:
            try:
                database_entry = archive.getinfo("restaurant.db")
            except KeyError:
                raise HTTPException(400, "Backup does not contain restaurant.db")
            if database_entry.is_dir() or database_entry.file_size <= 0 or database_entry.file_size > 2_000_000_000:
                raise HTTPException(400, "Backup database has an invalid size")
            archive.extract("restaurant.db", temp_dir)
        candidate = temp_dir / "restaurant.db"
        with closing(sqlite3.connect(candidate)) as check_conn:
            check = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise HTTPException(400, f"Backup database failed integrity check: {check}")
        with DB_LOCK:
            with closing(sqlite3.connect(candidate)) as src, connect() as dst:
                src.backup(dst); dst.commit()
        init_db()
        with transaction() as conn:
            conn.execute("UPDATE sessions SET revoked_at=? WHERE revoked_at IS NULL", (utcnow(),))
            conn.execute(
                "INSERT OR IGNORE INTO backup_records(filename,reason,status,size_bytes,created_by,created_at,details) VALUES(?,?,?,?,?,?,?)",
                (safety["filename"], "pre-restore", "success", safety["size_bytes"], user_id, safety["created_at"], "Safety backup created immediately before restore"),
            )
            conn.execute("INSERT INTO maintenance_events(event_type,status,details,created_by,created_at) VALUES('restore','success',?,?,?)", (safe_name, user_id, utcnow()))
            audit(conn, user_id, "restore_backup", "system", None, f"restored={safe_name}; safety={safety['filename']}")
        return {"ok": True, "restored": safe_name, "safety_backup": safety["filename"], "login_required": True}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def system_health(request: Request | None = None) -> dict:
    integrity = cached_database_integrity()
    usage = shutil.disk_usage(BASE_DIR)
    with connect() as conn:
        last_backup = conn.execute("SELECT * FROM backup_records WHERE status='success' ORDER BY id DESC LIMIT 1").fetchone()
        backups = [dict(r) for r in conn.execute("SELECT * FROM backup_records ORDER BY id DESC LIMIT 30").fetchall()]
        active_sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL AND expires_at>? AND idle_expires_at>?", (utcnow(), utcnow())).fetchone()[0]
        failed_logins = conn.execute("SELECT COUNT(*) FROM login_attempts WHERE success=0 AND created_at>=?", ((datetime.now(timezone.utc)-timedelta(hours=24)).isoformat(timespec='seconds'),)).fetchone()[0]
        default_users = []
        for u in conn.execute("SELECT id,username,display_name,must_change_password FROM users WHERE active=1 AND deleted_at IS NULL AND must_change_password=1 ORDER BY id").fetchall():
            default_users.append(dict(u))
    cert = CERT_DIR / "server.crt"
    key = CERT_DIR / "server.key"
    return {
        "status": "healthy" if integrity["ok"] and usage.free > 250_000_000 else "attention",
        "database": integrity,
        "database_size_bytes": DB_PATH.stat().st_size if DB_PATH.exists() else 0,
        "wal_size_bytes": Path(str(DB_PATH)+"-wal").stat().st_size if Path(str(DB_PATH)+"-wal").exists() else 0,
        "disk_free_bytes": usage.free,
        "disk_total_bytes": usage.total,
        "uptime_seconds": int(time.time()-STARTED_AT),
        "active_sessions": active_sessions,
        "failed_logins_24h": failed_logins,
        "session_hours": SESSION_HOURS,
        "idle_minutes": SESSION_IDLE_MINUTES,
        "https_ready": cert.exists() and key.exists(),
        "https_active": bool(request and request.url.scheme == "https"),
        "local_ips": get_local_ips(),
        "last_backup": dict(last_backup) if last_backup else None,
        "backups": backups,
        "default_password_users": default_users,
        "log_size_bytes": (LOG_DIR / "restaurant-pda.log").stat().st_size if (LOG_DIR / "restaurant-pda.log").exists() else 0,
        "checked_at": utcnow(),
    }


async def maintenance_scheduler():
    while True:
        try:
            now = datetime.now().astimezone()
            with connect() as conn:
                last_auto = conn.execute("SELECT created_at FROM backup_records WHERE status='success' AND reason IN ('automatic','scheduled-task') ORDER BY id DESC LIMIT 1").fetchone()
                last_integrity = conn.execute("SELECT created_at FROM maintenance_events WHERE event_type='integrity' AND status='success' ORDER BY id DESC LIMIT 1").fetchone()
            auto_today = bool(last_auto and parse_dt(last_auto["created_at"]).astimezone().date() == now.date())
            integrity_today = bool(last_integrity and parse_dt(last_integrity["created_at"]).astimezone().date() == now.date())
            if now.hour >= BACKUP_HOUR and not integrity_today:
                result = database_integrity()
                set_integrity_cache(result)
                with transaction() as conn:
                    conn.execute("INSERT INTO maintenance_events(event_type,status,details,created_at) VALUES('integrity',?,?,?)", ("success" if result["ok"] else "failed", json.dumps(result), utcnow()))
                    audit(conn, None, "automatic_integrity_check", "system", None, json.dumps(result))
            if now.hour >= BACKUP_HOUR and not auto_today:
                create_database_backup("automatic", None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled maintenance failed")
        await asyncio.sleep(300)


class SocketManager:
    def __init__(self): self.connections: set[WebSocket] = set(); self.lock = threading.Lock()
    async def connect(self, ws: WebSocket):
        await ws.accept(); self.connections.add(ws)
    def disconnect(self, ws: WebSocket): self.connections.discard(ws)
    async def broadcast(self, event: str, data: dict | None = None):
        payload = {"event": event, "data": data or {}, "at": utcnow()}
        stale = []
        for ws in list(self.connections):
            try: await ws.send_json(payload)
            except Exception: stale.append(ws)
        for ws in stale: self.disconnect(ws)

sockets = SocketManager()

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    task = None
    if os.getenv("PDA_DISABLE_SCHEDULER", "0") != "1":
        task = asyncio.create_task(maintenance_scheduler())
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

app = FastAPI(
    title="More Than a Kiosk PDA",
    docs_url="/api/docs" if ENABLE_DOCS else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if ENABLE_DOCS else None,
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

@app.get("/register-sw.js",include_in_schema=False)
def register_service_worker():
    response=FileResponse(BASE_DIR/"static"/"js"/"register-sw.js",media_type="application/javascript")
    response.headers["Service-Worker-Allowed"]="/"
    return response

@app.middleware("http")
async def security_and_logging_middleware(request: Request, call_next):
    request_id = secrets.token_hex(8)
    started = time.time()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled request error request_id=%s method=%s path=%s", request_id, request.method, request.url.path)
        raise
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss:; object-src 'none'; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith(("/api/", "/admin", "/waiter", "/register", "/receipt", "/payment-receipt", "/static/")):
        response.headers["Cache-Control"] = "no-store"
    duration_ms = round((time.time()-started)*1000)
    if duration_ms > 1500 or response.status_code >= 400:
        logger.info("request_id=%s method=%s path=%s status=%s duration_ms=%s ip=%s", request_id, request.method, request.url.path, response.status_code, duration_ms, client_ip(request))
    return response


def get_user_by_token(token: str | None) -> dict | None:
    uid = parse_session(token)
    if not uid: return None
    return row("""SELECT id,username,display_name,
                       CASE WHEN account_type='register' THEN 'register' ELSE role END role,
                       account_type,active,must_change_password
                  FROM users WHERE id=? AND active=1 AND deleted_at IS NULL""", (uid,))


def current_user(request: Request, roles: tuple[str, ...] = ("waiter", "admin")) -> dict:
    user = get_user_by_token(request.cookies.get(COOKIE_NAME))
    if not user: raise HTTPException(401, "Authentication required")
    if user["role"] not in roles: raise HTTPException(403, "You do not have permission for this action")
    return user


def authorize_manager(conn: sqlite3.Connection, actor: dict, username: str = "", password: str = "") -> dict:
    """Return the approving administrator without creating another browser session."""
    if actor["role"] == "admin":
        return actor
    manager = conn.execute(
        "SELECT * FROM users WHERE lower(username)=lower(?) AND role='admin' AND active=1 AND deleted_at IS NULL",
        (username.strip(),),
    ).fetchone()
    if not manager or not verify_password(password, manager["password_hash"]):
        audit(conn, actor["id"], "manager_approval_failed", "user", manager["id"] if manager else None, "")
        raise HTTPException(403, "Administrator approval is required")
    return dict(manager)


def page_user(request: Request, roles: tuple[str, ...]) -> dict | None:
    user = get_user_by_token(request.cookies.get(COOKIE_NAME))
    return user if user and user["role"] in roles else None


def money(cents: int) -> str: return f"{cents / 100:.2f} €".replace(".", ",")


def is_virtual_pdf_printer(printer_name: str) -> bool:
    name = printer_name.casefold()
    return "print to pdf" in name or "pdf printer" in name or name.endswith(" pdf")


class _PrinterInfo4(ctypes.Structure):
    _fields_ = [("printer_name", ctypes.c_wchar_p), ("server_name", ctypes.c_wchar_p), ("attributes", ctypes.c_uint32)]


class _DocInfo1(ctypes.Structure):
    _fields_ = [("doc_name", ctypes.c_wchar_p), ("output_file", ctypes.c_wchar_p), ("data_type", ctypes.c_wchar_p)]


def windows_printers() -> list[dict]:
    if os.name != "nt": return []
    try:
        spooler=ctypes.WinDLL("winspool.drv",use_last_error=True)
        needed=ctypes.c_uint32();returned=ctypes.c_uint32()
        flags=0x00000002|0x00000004  # Local printers and user connections.
        spooler.EnumPrintersW(flags,None,4,None,0,ctypes.byref(needed),ctypes.byref(returned))
        if not needed.value:return []
        buffer=ctypes.create_string_buffer(needed.value)
        if not spooler.EnumPrintersW(flags,None,4,buffer,needed.value,ctypes.byref(needed),ctypes.byref(returned)):
            raise ctypes.WinError(ctypes.get_last_error())
        printers=ctypes.cast(buffer,ctypes.POINTER(_PrinterInfo4))
        default_name=""
        size=ctypes.c_uint32()
        spooler.GetDefaultPrinterW(None,ctypes.byref(size))
        if size.value:
            default_buffer=ctypes.create_unicode_buffer(size.value)
            if spooler.GetDefaultPrinterW(default_buffer,ctypes.byref(size)):default_name=default_buffer.value
        names=sorted({printers[index].printer_name for index in range(returned.value) if printers[index].printer_name},key=str.casefold)
        return [{"name":name,"default":name.casefold()==default_name.casefold(),
                 "supports_raw":not is_virtual_pdf_printer(name)} for name in names]
    except Exception as exc:
        logger.warning("Printer discovery failed: %s",exc)
        return []


def _ascii_ticket(value: str) -> str:
    greek={"Α":"A","Β":"B","Γ":"G","Δ":"D","Ε":"E","Ζ":"Z","Η":"I","Θ":"TH","Ι":"I","Κ":"K","Λ":"L","Μ":"M","Ν":"N","Ξ":"X","Ο":"O","Π":"P","Ρ":"R","Σ":"S","Τ":"T","Υ":"Y","Φ":"F","Χ":"CH","Ψ":"PS","Ω":"O",
           "α":"a","β":"b","γ":"g","δ":"d","ε":"e","ζ":"z","η":"i","θ":"th","ι":"i","κ":"k","λ":"l","μ":"m","ν":"n","ξ":"x","ο":"o","π":"p","ρ":"r","σ":"s","ς":"s","τ":"t","υ":"y","φ":"f","χ":"ch","ψ":"ps","ω":"o"}
    transliterated="".join(greek.get(character,character) for character in str(value))
    return unicodedata.normalize("NFKD",transliterated).encode("ascii","ignore").decode("ascii")


def _raw_print(printer_name: str, text: str, document_name: str) -> None:
    if os.name!="nt":raise RuntimeError("Windows printing is available only on the restaurant PC")
    spooler=ctypes.WinDLL("winspool.drv",use_last_error=True);handle=ctypes.c_void_p()
    if not spooler.OpenPrinterW(ctypes.c_wchar_p(printer_name),ctypes.byref(handle),None):raise ctypes.WinError(ctypes.get_last_error())
    document_started=False;page_started=False
    try:
        info=_DocInfo1(document_name,None,"RAW")
        if not spooler.StartDocPrinterW(handle,1,ctypes.byref(info)):raise ctypes.WinError(ctypes.get_last_error())
        document_started=True
        if not spooler.StartPagePrinter(handle):raise ctypes.WinError(ctypes.get_last_error())
        page_started=True
        payload=b"\x1b@\x1ba\x00"+_ascii_ticket(text).encode("ascii","replace")+b"\n\n\n\x1dV\x00"
        written=ctypes.c_uint32();data=ctypes.create_string_buffer(payload)
        if not spooler.WritePrinter(handle,data,len(payload),ctypes.byref(written)):raise ctypes.WinError(ctypes.get_last_error())
        if written.value!=len(payload):raise RuntimeError("The printer accepted only part of the ticket")
    finally:
        if page_started:spooler.EndPagePrinter(handle)
        if document_started:spooler.EndDocPrinter(handle)
        spooler.ClosePrinter(handle)


def _ticket_pdf(text: str) -> bytes:
    """Create a small, dependency-free PDF preview of a thermal ticket."""
    lines = _ascii_ticket(text).splitlines() or [""]
    escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")[:54] for line in lines[:52]]
    commands = ["BT", "/F1 8 Tf", "10 TL", "12 488 Td"]
    for index, line in enumerate(escaped):
        if index: commands.append("T*")
        commands.append(f"({line}) Tj")
    commands.append("ET")
    stream = "\n".join(commands).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 227 510] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects)+1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]: output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(output)


def order_ticket(conn: sqlite3.Connection, order_id: int, item_ids: list[int]) -> str:
    if not item_ids:raise RuntimeError("No submitted items to print")
    order=conn.execute("""SELECT o.id,t.name table_name,w.display_name waiter_name
                            FROM orders o JOIN restaurant_tables t ON t.id=o.table_id
                            JOIN users w ON w.id=o.waiter_id WHERE o.id=?""",(order_id,)).fetchone()
    if not order:raise RuntimeError("Order not found")
    placeholders=",".join("?" for _ in item_ids)
    items=conn.execute(f"""SELECT id,quantity,product_name,notes,seat_number FROM order_items
                             WHERE order_id=? AND id IN ({placeholders}) ORDER BY id""",(order_id,*item_ids)).fetchall()
    settings={record["key"]:record["value"] for record in conn.execute("SELECT key,value FROM settings").fetchall()}
    width=42;output=[settings.get("restaurant_name","More Than a Kiosk").center(width),"ORDER TICKET".center(width),"="*width,
                    f"Table: {order['table_name']}  Order: #{order['id']}",f"Waiter: {order['waiter_name']}",f"Sent: {utcnow()}","-"*width]
    def wrapped(value: str, indent: str = "") -> list[str]:
        return textwrap.wrap(_ascii_ticket(value), width=max(10, width-len(indent)), subsequent_indent=indent, initial_indent=indent) or [indent]
    for item in items:
        seat=f"Seat {item['seat_number']} - " if int(item["seat_number"] or 0) else "Shared - "
        output.extend(wrapped(f"{seat}{item['quantity']} x {item['product_name']}"))
        modifiers=conn.execute("SELECT group_name,option_name FROM order_item_modifiers WHERE order_item_id=? ORDER BY id",(item["id"],)).fetchall()
        for modifier in modifiers:output.extend(wrapped(f"+ {modifier['group_name']}: {modifier['option_name']}", "  "))
        if str(item["notes"] or "").strip():output.extend(wrapped(f"NOTE: {str(item['notes']).strip()}", "  "))
    output.extend(["="*width,f"{len(items)} NEW LINE{'S' if len(items)!=1 else ''}".center(width)])
    return "\n".join(output)


def print_order_ticket(order_id: int, item_ids: list[int]) -> None:
    with connect() as conn:
        selected=conn.execute("SELECT value FROM settings WHERE key='printer_name'").fetchone()
        printer_name=str(selected[0]).strip() if selected else ""
        if not printer_name:return
        ticket=order_ticket(conn,order_id,item_ids)
    if is_virtual_pdf_printer(printer_name):
        logger.warning("Skipped automatic order ticket %s: %s is a virtual PDF printer",order_id,printer_name)
        with transaction() as conn:audit(conn,None,"order_ticket_print_skipped","order",order_id,f"printer={printer_name}; virtual PDF printers do not support unattended RAW tickets")
        return
    try:
        _raw_print(printer_name,ticket,f"PDA order {order_id}")
        with transaction() as conn:audit(conn,None,"order_ticket_printed","order",order_id,f"printer={printer_name}; items={len(item_ids)}")
    except Exception as exc:
        logger.exception("Order ticket printing failed for order %s",order_id)
        with transaction() as conn:audit(conn,None,"order_ticket_print_failed","order",order_id,f"printer={printer_name}; error={str(exc)[:180]}")


def queue_order_print(order_id: int, item_ids: list[int]) -> None:
    threading.Thread(target=print_order_ticket,args=(order_id,list(item_ids)),name=f"order-print-{order_id}",daemon=True).start()


def _xlsx_column_name(index: int) -> str:
    result = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _xlsx_safe_text(value: Any) -> str:
    text = str(value if value is not None else "")
    return "".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 32)


def _xlsx_cell(reference: str, value: Any, style: int = 0) -> str:
    style_attr = f' s="{style}"' if style else ""
    if value is None or value == "":
        return f'<c r="{reference}"{style_attr}/>'
    if isinstance(value, bool):
        return f'<c r="{reference}" t="b"{style_attr}><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{reference}" t="n"{style_attr}><v>{value}</v></c>'
    text = xml_escape(_xlsx_safe_text(value), {'"': '&quot;'})
    preserve = ' xml:space="preserve"' if text.startswith(" ") or text.endswith(" ") or "\n" in text else ""
    return f'<c r="{reference}" t="inlineStr"{style_attr}><is><t{preserve}>{text}</t></is></c>'


def _xlsx_sheet_xml(rows: list[list[Any]], widths: list[float], currency_columns: set[int] | None = None,
                    integer_columns: set[int] | None = None, title_rows: set[int] | None = None,
                    auto_filter: bool = True, freeze_header: bool = True,
                    currency_cells: set[tuple[int, int]] | None = None,
                    integer_cells: set[tuple[int, int]] | None = None) -> str:
    currency_columns = currency_columns or set()
    integer_columns = integer_columns or set()
    currency_cells = currency_cells or set()
    integer_cells = integer_cells or set()
    title_rows = title_rows or set()
    max_columns = max((len(row) for row in rows), default=1)
    columns_xml = "".join(
        f'<col min="{i+1}" max="{i+1}" width="{width}" customWidth="1"/>'
        for i, width in enumerate(widths[:max_columns])
    )
    row_parts = []
    for row_index, row_values in enumerate(rows, start=1):
        cells = []
        for col_index, value in enumerate(row_values):
            style = 0
            if row_index in title_rows:
                style = 3
            elif row_index == 1 and auto_filter:
                style = 1
            elif (row_index, col_index) in currency_cells:
                style = 2
            elif (row_index, col_index) in integer_cells:
                style = 4
            elif col_index in currency_columns:
                style = 2
            elif col_index in integer_columns:
                style = 4
            reference = f"{_xlsx_column_name(col_index)}{row_index}"
            cells.append(_xlsx_cell(reference, value, style))
        row_height = ' ht="25" customHeight="1"' if row_index in title_rows else (' ht="22" customHeight="1"' if row_index == 1 else '')
        row_parts.append(f'<row r="{row_index}"{row_height}>{"".join(cells)}</row>')

    dimension = f"A1:{_xlsx_column_name(max_columns-1)}{max(len(rows),1)}"
    pane = '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>' if freeze_header and len(rows) > 1 else ""
    selection = '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>' if pane else '<selection activeCell="A1" sqref="A1"/>'
    filter_xml = f'<autoFilter ref="{dimension}"/>' if auto_filter and rows else ""
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <dimension ref="{dimension}"/>
  <sheetViews><sheetView workbookViewId="0">{pane}{selection}</sheetView></sheetViews>
  <sheetFormatPr defaultRowHeight="18"/>
  <cols>{columns_xml}</cols>
  <sheetData>{''.join(row_parts)}</sheetData>
  {filter_xml}
  <pageMargins left="0.25" right="0.25" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>
</worksheet>'''


def create_orders_excel(conn: sqlite3.Connection) -> tuple[bytes, int]:
    orders = [dict(r) for r in conn.execute(
        """SELECT o.*, t.name AS table_name, u.display_name AS waiter_name,
                  COALESCE((SELECT SUM(i.unit_price_cents*i.quantity) FROM order_items i
                            WHERE i.order_id=o.id AND i.status!='cancelled'),0) AS subtotal_cents,
                  COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                            WHERE p.order_id=o.id AND p.voided=0),0) AS paid_cents,
                  COALESCE((SELECT COUNT(*) FROM order_items i WHERE i.order_id=o.id),0) AS item_lines,
                  COALESCE((SELECT SUM(i.quantity) FROM order_items i
                            WHERE i.order_id=o.id AND i.status!='cancelled'),0) AS item_quantity
           FROM orders o
           JOIN restaurant_tables t ON t.id=o.table_id
           JOIN users u ON u.id=o.waiter_id
           ORDER BY o.id"""
    ).fetchall()]

    item_rows_db = [dict(r) for r in conn.execute(
        """SELECT i.*, o.receipt_number, t.name AS table_name, waiter.display_name AS waiter_name,
                  creator.display_name AS created_by_name
           FROM order_items i
           JOIN orders o ON o.id=i.order_id
           JOIN restaurant_tables t ON t.id=o.table_id
           JOIN users waiter ON waiter.id=o.waiter_id
           JOIN users creator ON creator.id=i.created_by
           ORDER BY i.order_id, i.id"""
    ).fetchall()]
    modifiers_by_item: dict[int, list[str]] = {}
    for modifier in conn.execute(
        "SELECT order_item_id,group_name,option_name,price_cents FROM order_item_modifiers ORDER BY order_item_id,id"
    ).fetchall():
        suffix = f" (+{modifier['price_cents']/100:.2f} €)" if modifier['price_cents'] else ""
        modifiers_by_item.setdefault(int(modifier['order_item_id']), []).append(
            f"{modifier['group_name']}: {modifier['option_name']}{suffix}"
        )

    payments = [dict(r) for r in conn.execute(
        """SELECT p.*, o.receipt_number, t.name AS table_name, waiter.display_name AS waiter_name,
                  collector.display_name AS collected_by_name
           FROM payments p
           JOIN orders o ON o.id=p.order_id
           JOIN restaurant_tables t ON t.id=o.table_id
           JOIN users waiter ON waiter.id=o.waiter_id
           JOIN users collector ON collector.id=p.created_by
           ORDER BY p.id"""
    ).fetchall()]
    splits = [dict(r) for r in conn.execute(
        """SELECT s.*, o.receipt_number, t.name AS table_name, u.display_name AS waiter_name
           FROM bill_splits s
           JOIN orders o ON o.id=s.order_id
           JOIN restaurant_tables t ON t.id=o.table_id
           JOIN users u ON u.id=o.waiter_id
           ORDER BY s.order_id,s.id"""
    ).fetchall()]

    total_subtotal = sum(int(o['subtotal_cents']) for o in orders)
    total_discounts = sum(min(int(o['discount_cents']), int(o['subtotal_cents'])) for o in orders)
    total_sales = sum(max(0, int(o['subtotal_cents']) - int(o['discount_cents'])) for o in orders)
    total_paid = sum(int(o['paid_cents']) for o in orders)
    status_counts: dict[str, int] = {}
    for order in orders:
        status_counts[order['status']] = status_counts.get(order['status'], 0) + 1

    generated_at = datetime.now().astimezone().isoformat(timespec='seconds')
    summary_rows: list[list[Any]] = [
        ["More Than a Kiosk — All Orders Export"],
        ["Generated", generated_at],
        ["Total orders", len(orders)],
        ["Order item lines", len(item_rows_db)],
        ["Subtotal (€)", total_subtotal / 100],
        ["Discounts (€)", total_discounts / 100],
        ["Net order value (€)", total_sales / 100],
        ["Payments received (€)", total_paid / 100],
        [],
        ["Order status", "Count"],
    ]
    summary_rows.extend([[status.replace('_', ' ').title(), count] for status, count in sorted(status_counts.items())])

    order_rows: list[list[Any]] = [[
        "Order ID", "Receipt Number", "Table", "Waiter", "Status", "Payment Status", "Payment Method",
        "Opened At", "Closed At", "Receipt Issued At", "Item Lines", "Total Quantity",
        "Subtotal (€)", "Discount (€)", "Total (€)", "Paid (€)", "Balance (€)", "Merged Into Order"
    ]]
    for order in orders:
        subtotal = int(order['subtotal_cents'])
        discount = min(int(order['discount_cents']), subtotal)
        total = max(0, subtotal - discount)
        paid = int(order['paid_cents'])
        order_rows.append([
            order['id'], order['receipt_number'] or "", order['table_name'], order['waiter_name'], order['status'],
            order['payment_status'], order['payment_method'] or "", order['opened_at'], order['closed_at'] or "",
            order['receipt_issued_at'] or "", order['item_lines'], order['item_quantity'], subtotal/100, discount/100,
            total/100, paid/100, max(0,total-paid)/100, order['merged_into_order_id'] or ""
        ])

    item_rows: list[list[Any]] = [[
        "Order ID", "Receipt Number", "Table", "Waiter", "Item ID", "Product", "Quantity", "Base Price (€)",
        "Unit Price (€)", "Line Total (€)", "Status", "Modifiers / Extras", "Notes", "Created By", "Created At",
        "Submitted At", "Updated At"
    ]]
    for item in item_rows_db:
        item_rows.append([
            item['order_id'], item['receipt_number'] or "", item['table_name'], item['waiter_name'], item['id'],
            item['product_name'], item['quantity'], item['base_price_cents']/100, item['unit_price_cents']/100,
            item['unit_price_cents']*item['quantity']/100, item['status'], "; ".join(modifiers_by_item.get(int(item['id']), [])),
            item['notes'], item['created_by_name'], item['created_at'], item['submitted_at'] or "", item['updated_at']
        ])

    payment_rows: list[list[Any]] = [[
        "Payment ID", "Order ID", "Receipt Number", "Table", "Waiter", "Amount (€)", "Method", "Voided",
        "Collected By", "Created At", "Request ID"
    ]]
    for payment in payments:
        payment_rows.append([
            payment['id'], payment['order_id'], payment['receipt_number'] or "", payment['table_name'], payment['waiter_name'],
            payment['amount_cents']/100, payment['method'], "Yes" if payment['voided'] else "No", payment['collected_by_name'],
            payment['created_at'], payment['request_id']
        ])

    split_rows: list[list[Any]] = [[
        "Split ID", "Order ID", "Receipt Number", "Table", "Waiter", "Label", "Amount (€)", "Paid",
        "Payment Method", "Created At"
    ]]
    for split in splits:
        split_rows.append([
            split['id'], split['order_id'], split['receipt_number'] or "", split['table_name'], split['waiter_name'],
            split['label'], split['amount_cents']/100, "Yes" if split['paid'] else "No", split['payment_method'] or "", split['created_at']
        ])

    summary_currency_cells = {(5, 1), (6, 1), (7, 1), (8, 1)}
    summary_integer_cells = {(3, 1), (4, 1)} | {(row_number, 1) for row_number in range(11, len(summary_rows) + 1)}
    sheets = [
        ("Summary", _xlsx_sheet_xml(
            summary_rows, [34, 24], title_rows={1}, auto_filter=False, freeze_header=False,
            currency_cells=summary_currency_cells, integer_cells=summary_integer_cells
        )),
        ("Orders", _xlsx_sheet_xml(order_rows, [11, 24, 14, 20, 17, 18, 17, 24, 24, 24, 12, 14, 14, 14, 14, 14, 14, 18], currency_columns={12,13,14,15,16}, integer_columns={0,10,11})),
        ("Order Items", _xlsx_sheet_xml(item_rows, [11, 24, 14, 20, 10, 30, 10, 15, 15, 15, 15, 38, 38, 20, 24, 24, 24], currency_columns={7,8,9}, integer_columns={0,4,6})),
        ("Payments", _xlsx_sheet_xml(payment_rows, [12, 11, 24, 14, 20, 15, 14, 10, 20, 24, 38], currency_columns={5}, integer_columns={0,1})),
        ("Bill Splits", _xlsx_sheet_xml(split_rows, [11, 11, 24, 14, 20, 20, 15, 10, 18, 24], currency_columns={6}, integer_columns={0,1})),
    ]

    content_types = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>']
    content_types.extend(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets)+1)
    )
    content_types.append('</Types>')

    workbook_sheets = ''.join(
        f'<sheet name="{xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i, (name, _) in enumerate(sheets, start=1)
    )
    workbook_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <bookViews><workbookView xWindow="0" yWindow="0" windowWidth="24000" windowHeight="14000"/></bookViews>
  <sheets>{workbook_sheets}</sheets>
  <calcPr calcId="191029"/>
</workbook>'''
    workbook_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    workbook_rels.extend(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets)+1)
    )
    workbook_rels.append(f'<Relationship Id="rId{len(sheets)+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>')
    workbook_rels.append('</Relationships>')

    styles_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="1"><numFmt numFmtId="164" formatCode='&quot;€&quot; #,##0.00'/></numFmts>
  <fonts count="3">
    <font><sz val="10"/><name val="Aptos"/><family val="2"/></font>
    <font><b/><color rgb="FFFFFFFF"/><sz val="10"/><name val="Aptos Display"/><family val="2"/></font>
    <font><b/><color rgb="FF1D1B18"/><sz val="16"/><name val="Aptos Display"/><family val="2"/></font>
  </fonts>
  <fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF6E3F25"/><bgColor indexed="64"/></patternFill></fill></fills>
  <borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFD9D3CD"/></left><right style="thin"><color rgb="FFD9D3CD"/></right><top style="thin"><color rgb="FFD9D3CD"/></top><bottom style="thin"><color rgb="FFD9D3CD"/></bottom><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="5">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"><alignment vertical="top" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment vertical="top"/></xf>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"><alignment vertical="center"/></xf>
    <xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment vertical="top"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''

    root_rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>'''
    core_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:title>More Than a Kiosk — All Orders</dc:title><dc:creator>Restaurant PDA</dc:creator>
  <dcterms:created xsi:type="dcterms:W3CDTF">{datetime.now(timezone.utc).isoformat(timespec='seconds')}</dcterms:created>
</cp:coreProperties>'''
    app_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>Restaurant PDA</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop>
  <HeadingPairs><vt:vector size="2" baseType="variant"><vt:variant><vt:lpstr>Worksheets</vt:lpstr></vt:variant><vt:variant><vt:i4>{len(sheets)}</vt:i4></vt:variant></vt:vector></HeadingPairs>
  <TitlesOfParts><vt:vector size="{len(sheets)}" baseType="lpstr">{''.join(f'<vt:lpstr>{xml_escape(name)}</vt:lpstr>' for name,_ in sheets)}</vt:vector></TitlesOfParts>
</Properties>'''

    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', ''.join(content_types))
        archive.writestr('_rels/.rels', root_rels)
        archive.writestr('docProps/core.xml', core_xml)
        archive.writestr('docProps/app.xml', app_xml)
        archive.writestr('xl/workbook.xml', workbook_xml)
        archive.writestr('xl/_rels/workbook.xml.rels', ''.join(workbook_rels))
        archive.writestr('xl/styles.xml', styles_xml)
        for index, (_, sheet_xml) in enumerate(sheets, start=1):
            archive.writestr(f'xl/worksheets/sheet{index}.xml', sheet_xml)
    return output.getvalue(), len(orders)


def order_totals(conn: sqlite3.Connection, order_id: int) -> dict:
    subtotal = conn.execute("SELECT COALESCE(SUM(unit_price_cents*quantity),0) FROM order_items WHERE order_id=? AND status!='cancelled'", (order_id,)).fetchone()[0]
    order = conn.execute("SELECT discount_cents FROM orders WHERE id=?", (order_id,)).fetchone()
    discount = min(int(order["discount_cents"] if order else 0), subtotal)
    paid = conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE order_id=? AND voided=0", (order_id,)).fetchone()[0]
    total = max(0, subtotal - discount)
    return {"subtotal_cents": subtotal, "discount_cents": discount, "total_cents": total, "paid_cents": paid, "balance_cents": max(0,total-paid)}


def table_summary(conn: sqlite3.Connection) -> list[dict]:
    result = []
    query = """SELECT t.*, o.status order_status, o.waiter_id, o.payment_status, u.display_name waiter_name
               FROM restaurant_tables t LEFT JOIN orders o ON o.id=t.current_order_id
               LEFT JOIN users u ON u.id=o.waiter_id ORDER BY t.id"""
    for r in conn.execute(query).fetchall():
        d = dict(r)
        d["totals"] = order_totals(conn, d["current_order_id"]) if d["current_order_id"] else None
        d["new_items"] = conn.execute("SELECT COUNT(*) FROM order_items WHERE order_id=? AND status='submitted'", (d["current_order_id"],)).fetchone()[0] if d["current_order_id"] else 0
        activity = conn.execute(
            """SELECT
                   SUM(CASE WHEN status='ready' THEN 1 ELSE 0 END) ready_items,
                   SUM(CASE WHEN status IN ('accepted','preparing') THEN 1 ELSE 0 END) preparing_items,
                   MIN(CASE WHEN status IN ('submitted','accepted','preparing') THEN submitted_at END) oldest_pending_at,
                   MAX(updated_at) last_activity_at
               FROM order_items WHERE order_id=? AND status!='cancelled'""",
            (d["current_order_id"],),
        ).fetchone() if d["current_order_id"] else None
        d["ready_items"] = int(activity["ready_items"] or 0) if activity else 0
        d["preparing_items"] = int(activity["preparing_items"] or 0) if activity else 0
        d["oldest_pending_at"] = activity["oldest_pending_at"] if activity else None
        d["last_activity_at"] = activity["last_activity_at"] if activity else None
        result.append(d)
    return result


def menu_data(conn: sqlite3.Connection) -> list[dict]:
    cats = [dict(r) for r in conn.execute("SELECT * FROM categories WHERE active=1 ORDER BY section_order,sort_order,id").fetchall()]
    for cat in cats:
        products = [dict(r) for r in conn.execute("SELECT * FROM products WHERE category_id=? ORDER BY sort_order,id", (cat["id"],)).fetchall()]
        for p in products:
            groups = [dict(g) for g in conn.execute("SELECT * FROM modifier_groups WHERE product_id=? ORDER BY id", (p["id"],)).fetchall()]
            for g in groups:
                g["options"] = [dict(o) for o in conn.execute("SELECT * FROM modifier_options WHERE group_id=? ORDER BY id", (g["id"],)).fetchall()]
            p["modifier_groups"] = groups
        cat["products"] = products
    return cats


def menu_preferences(conn: sqlite3.Connection, user_id: int) -> dict:
    rows = conn.execute(
        """SELECT product_id,favorite,use_count,last_used_at FROM user_product_preferences
           WHERE user_id=? ORDER BY CASE WHEN last_used_at IS NULL THEN 1 ELSE 0 END,last_used_at DESC,product_id""",
        (user_id,),
    ).fetchall()
    return {
        "favorites": [int(record["product_id"]) for record in rows if record["favorite"]],
        "recent": [int(record["product_id"]) for record in rows if record["last_used_at"]][:12],
    }


def record_product_use(conn: sqlite3.Connection, user_id: int, product_id: int) -> None:
    conn.execute(
        """INSERT INTO user_product_preferences(user_id,product_id,use_count,last_used_at)
           VALUES(?,?,1,?) ON CONFLICT(user_id,product_id) DO UPDATE SET
           use_count=user_product_preferences.use_count+1,last_used_at=excluded.last_used_at""",
        (user_id,product_id,utcnow()),
    )


def payable_unit_amounts(conn: sqlite3.Connection, order_id: int) -> dict[int, list[int]]:
    """Return deterministic per-unit prices after distributing any order discount."""
    items = conn.execute(
        "SELECT id,unit_price_cents,quantity FROM order_items WHERE order_id=? AND status NOT IN ('draft','cancelled') ORDER BY id",
        (order_id,),
    ).fetchall()
    units: list[dict] = []
    for item in items:
        for unit_index in range(int(item["quantity"])):
            units.append({"item_id": int(item["id"]), "unit_index": unit_index, "price": int(item["unit_price_cents"]), "discount": 0})
    subtotal = sum(unit["price"] for unit in units)
    order = conn.execute("SELECT discount_cents FROM orders WHERE id=?", (order_id,)).fetchone()
    discount = min(int(order["discount_cents"] if order else 0), subtotal)
    if subtotal and discount:
        allocated = 0
        for unit in units:
            numerator = discount * unit["price"]
            unit["discount"] = numerator // subtotal
            unit["remainder"] = numerator % subtotal
            allocated += unit["discount"]
        for unit in sorted(units, key=lambda candidate: (-candidate["remainder"], candidate["item_id"], candidate["unit_index"]))[:discount-allocated]:
            unit["discount"] += 1
    result: dict[int, list[int]] = {}
    for unit in units:
        result.setdefault(unit["item_id"], []).append(max(0, unit["price"] - unit["discount"]))
    return result


def paid_quantities(conn: sqlite3.Connection, order_id: int) -> dict[int, int]:
    return {
        int(record["order_item_id"]): int(record["paid_quantity"])
        for record in conn.execute(
            """SELECT pi.order_item_id,SUM(pi.quantity) paid_quantity
                 FROM payment_items pi JOIN payments p ON p.id=pi.payment_id
                WHERE p.order_id=? AND p.voided=0 GROUP BY pi.order_item_id""",
            (order_id,),
        ).fetchall()
    }


def active_payment_kinds(conn: sqlite3.Connection, order_id: int) -> set[str]:
    return {str(record[0]) for record in conn.execute(
        "SELECT DISTINCT payment_kind FROM payments WHERE order_id=? AND voided=0", (order_id,)
    ).fetchall()}


def ensure_projected_total_covers_payments(conn: sqlite3.Connection, order_id: int, subtotal_cents: int, discount_cents: int) -> None:
    paid = int(conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE order_id=? AND voided=0", (order_id,)).fetchone()[0])
    if max(0, int(subtotal_cents) - min(int(discount_cents), int(subtotal_cents))) < paid:
        raise HTTPException(409, "This change would make the bill lower than payments already collected. Correct the payment first.")


def order_detail(conn: sqlite3.Connection, order_id: int) -> dict:
    order = conn.execute("""SELECT o.*, t.name table_name, u.display_name waiter_name FROM orders o
                            JOIN restaurant_tables t ON t.id=o.table_id JOIN users u ON u.id=o.waiter_id WHERE o.id=?""", (order_id,)).fetchone()
    if not order: raise HTTPException(404, "Order not found")
    result = dict(order)
    items = [dict(i) for i in conn.execute("SELECT * FROM order_items WHERE order_id=? ORDER BY id", (order_id,)).fetchall()]
    paid_by_item = paid_quantities(conn, order_id)
    unit_amounts = payable_unit_amounts(conn, order_id)
    for item in items:
        item["modifiers"] = [dict(m) for m in conn.execute("SELECT * FROM order_item_modifiers WHERE order_item_id=?", (item["id"],)).fetchall()]
        paid_quantity = min(int(item["quantity"]), paid_by_item.get(int(item["id"]), 0))
        item["paid_quantity"] = paid_quantity
        item["remaining_quantity"] = max(0, int(item["quantity"]) - paid_quantity)
        item["payment_state"] = "paid" if paid_quantity == int(item["quantity"]) else "partial" if paid_quantity else "unpaid"
        item["payable_remaining_unit_amounts"] = unit_amounts.get(int(item["id"]), [])[paid_quantity:]
    result["items"] = items
    result["totals"] = order_totals(conn, order_id)
    result["payments"] = [dict(p) for p in conn.execute(
        """SELECT p.id,p.amount_cents,p.method,p.payment_kind,p.split_id,p.tip_cents,p.tendered_cents,p.change_due_cents,
                  p.created_at,p.receipt_number,p.voided,p.voided_at,p.void_reason,u.display_name created_by_name
             FROM payments p LEFT JOIN users u ON u.id=p.created_by WHERE p.order_id=? ORDER BY p.id""",
        (order_id,),
    ).fetchall()]
    for payment in result["payments"]:
        payment["created_local_date"] = parse_dt(payment["created_at"]).astimezone().date().isoformat()
        payment["items"] = [dict(line) for line in conn.execute(
            """SELECT pi.order_item_id,pi.quantity,pi.unit_price_cents,pi.amount_cents,i.product_name
                 FROM payment_items pi JOIN order_items i ON i.id=pi.order_item_id
                WHERE pi.payment_id=? ORDER BY pi.id""",
            (payment["id"],),
        ).fetchall()]
    result["splits"] = [dict(s) for s in conn.execute("SELECT * FROM bill_splits WHERE order_id=? ORDER BY id", (order_id,)).fetchall()]
    result["history"] = [dict(e) for e in conn.execute("""SELECT a.*,u.display_name user_name FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
                            WHERE (a.entity_type='order' AND a.entity_id=?) OR (a.entity_type='table' AND a.entity_id=?) ORDER BY a.id DESC LIMIT 100""",
                            (order_id, result["table_id"])).fetchall()]
    return result


def idempotent_get(conn: sqlite3.Connection, key: str | None, user_id: int, endpoint: str):
    if not key: return None
    existing = conn.execute("SELECT response_json FROM idempotency_keys WHERE key=? AND user_id=? AND endpoint=?", (key,user_id,endpoint)).fetchone()
    return json.loads(existing[0]) if existing else None


def idempotent_store(conn: sqlite3.Connection, key: str | None, user_id: int, endpoint: str, response: dict):
    if key:
        conn.execute("INSERT INTO idempotency_keys(key,user_id,endpoint,response_json,created_at) VALUES(?,?,?,?,?)",
                     (key,user_id,endpoint,json.dumps(response),utcnow()))


def require_version(current: int, expected: int | None):
    if expected is not None and current != expected:
        raise HTTPException(409, "This table or order changed on another device. It has been refreshed; try again.")


def recalc_table_status(conn: sqlite3.Connection, order_id: int):
    order = conn.execute("SELECT table_id,payment_status FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order: return
    if order["payment_status"] == "paid": status = "closed"
    else:
        statuses = [r[0] for r in conn.execute("SELECT status FROM order_items WHERE order_id=? AND status!='cancelled'", (order_id,)).fetchall()]
        if "submitted" in statuses: status = "order_pending"
        elif "preparing" in statuses or "accepted" in statuses: status = "preparing"
        elif "ready" in statuses: status = "ready"
        else: status = "occupied"
    conn.execute("UPDATE restaurant_tables SET status=?,version=version+1 WHERE id=?", (status, order["table_id"]))


RequestId = Annotated[str, Field(min_length=1, max_length=120)]
PasswordText = Annotated[str, Field(min_length=1, max_length=200)]
class LoginIn(BaseModel): username: str = Field(min_length=1,max_length=80); password: PasswordText
class OpenTableIn(BaseModel): guest_count: int = Field(ge=1,le=50); request_id: RequestId; expected_version: int | None = None
class AddItemIn(BaseModel):
    product_id: int
    quantity: int = Field(ge=1,le=99)
    notes: str = Field(default="",max_length=500)
    modifier_option_ids: list[int] = Field(default_factory=list,max_length=100)
    seat_number: int = Field(default=0,ge=0,le=50)
    client_token: RequestId
class EditItemIn(BaseModel): quantity: int = Field(ge=1,le=99); notes: str = Field(default="",max_length=500); seat_number: int | None = Field(default=None,ge=0,le=50); expected_version: int | None = None; request_id: RequestId = ""
class SubmitIn(BaseModel): request_id: RequestId; expected_version: int | None = None
class FavoriteIn(BaseModel): favorite: bool
class StatusIn(BaseModel): status: Literal['accepted','preparing','ready','completed','cancelled']; expected_version: int | None = None; request_id: RequestId = ""; reason: str = Field(default="",max_length=300)
class TargetTableIn(BaseModel): target_table_id: int; expected_version: int | None = None; request_id: RequestId
class RequestBillIn(BaseModel): expected_version: int | None = None; request_id: RequestId
class PaymentLineIn(BaseModel): method: Literal['cash','card']; amount_cents: int = Field(gt=0,le=1_000_000)
class PaymentIn(BaseModel):
    method: Literal['cash','card','mixed'] | None = None
    payment_lines: list[PaymentLineIn] = Field(default_factory=list)
    amount_tendered_cents: int | None = Field(default=None,ge=0,le=2_000_000)
    tip_cents: int = Field(default=0,ge=0,le=1_000_000)
    request_id: RequestId
    expected_version: int | None = None
class ItemPaymentSelectionIn(BaseModel):
    order_item_id: int
    quantity: int = Field(ge=1,le=99)
class ItemPaymentIn(BaseModel):
    method: Literal['cash','card']
    items: list[ItemPaymentSelectionIn] = Field(min_length=1,max_length=200)
    amount_tendered_cents: int | None = Field(default=None,ge=0,le=2_000_000)
    tip_cents: int = Field(default=0,ge=0,le=1_000_000)
    request_id: RequestId
    expected_version: int | None = None
class ProtectedActionIn(BaseModel):
    request_id: RequestId
    expected_version: int | None = None
    reason: str = Field(min_length=3,max_length=300)
    manager_username: str = Field(default="",max_length=80)
    manager_password: str = Field(default="",max_length=200)
class ManosRemovalLineIn(BaseModel):
    item_id: int
    quantity: int = Field(ge=1,le=99)
class ManosRemoveItemsIn(BaseModel):
    item_ids: list[int] = Field(default_factory=list,max_length=200)
    items: list[ManosRemovalLineIn] = Field(default_factory=list,max_length=200)
    request_id: RequestId
    expected_version: int | None = None
    reason: str = Field(min_length=3,max_length=300)
    confirmed: bool = False
class DiscountIn(ProtectedActionIn): discount_cents: int = Field(ge=0,le=1_000_000)
class RemoveItemIn(BaseModel):
    request_id: RequestId
    expected_version: int | None = None
    reason: str = Field(default="",max_length=300)
    manager_username: str = Field(default="",max_length=80)
    manager_password: str = Field(default="",max_length=200)
class SplitIn(BaseModel): mode: Literal['equal','items']; parts: int = Field(default=2,ge=2,le=20); groups: list[list[int]] = Field(default_factory=list,max_length=20); expected_version: int | None = None; request_id: RequestId
class UserCreateIn(BaseModel): username: str = Field(min_length=2,max_length=40); display_name: str = Field(min_length=2,max_length=80); password: str = Field(min_length=4,max_length=100); role: Literal['waiter','admin']='waiter'
class UserUpdateIn(BaseModel): display_name: str | None=Field(default=None,min_length=2,max_length=80); password: str | None=Field(default=None,max_length=200); active: bool | None=None
class ProductUpdateIn(BaseModel): name: str | None=Field(default=None,min_length=1,max_length=150); description: str | None=Field(default=None,max_length=1000); price_cents: int | None=Field(default=None,ge=0,le=1_000_000); available: bool | None=None; category_id: int | None=Field(default=None,gt=0)
class ProductCreateIn(BaseModel): category_id:int=Field(gt=0); name:str=Field(min_length=1,max_length=150); description:str=Field(default='',max_length=1000); price_cents:int=Field(ge=0,le=1_000_000); available:bool=True
class CategoryCreateIn(BaseModel): section_name:str=Field(min_length=1,max_length=100); name:str=Field(min_length=1,max_length=100); slug:str=Field(default='custom',min_length=1,max_length=100,pattern=r'^[a-zA-Z0-9_-]+$'); image:str=Field(default='',max_length=300); section_order:int=Field(default=99,ge=0,le=10000); sort_order:int=Field(default=99,ge=0,le=10000)
class ModifierOptionCreateIn(BaseModel): name: str = Field(min_length=1,max_length=120); price_cents: int = Field(default=0,ge=0,le=1_000_000)
class ModifierGroupCreateIn(BaseModel):
    name: str = Field(min_length=1,max_length=120)
    required: bool = False
    min_select: int = Field(default=0,ge=0,le=20)
    max_select: int = Field(default=1,ge=1,le=20)
    options: list[ModifierOptionCreateIn]
class ModifierOptionUpdateIn(BaseModel):
    name: str | None = Field(default=None,min_length=1,max_length=120)
    price_cents: int | None = Field(default=None,ge=0,le=1_000_000)
    available: bool | None = None
class SplitPaymentIn(BaseModel): method: Literal['cash','card']; request_id: RequestId; expected_version: int | None = None
class DeleteUserIn(BaseModel): reason: str = Field(min_length=3,max_length=300)
class RestoreIn(BaseModel): filename: str = Field(min_length=1,max_length=300); admin_password: PasswordText
class PasswordChangeIn(BaseModel): current_password: PasswordText; new_password: PasswordText
class PrinterSettingIn(BaseModel): printer_name: str = Field(default="",max_length=300)

@app.get("/")
def root(request: Request):
    user = get_user_by_token(request.cookies.get(COOKIE_NAME))
    if not user: return RedirectResponse("/login")
    return RedirectResponse("/admin" if user["role"] == "admin" else "/register" if user["role"] == "register" else "/waiter")

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    with connect() as conn:
        login_users = [dict(user) for user in conn.execute(
            """SELECT username,display_name,CASE WHEN account_type='register' THEN 'register' ELSE role END role
                 FROM users WHERE active=1 AND deleted_at IS NULL
                 ORDER BY CASE account_type WHEN 'register' THEN 1 ELSE 0 END,CASE role WHEN 'waiter' THEN 0 ELSE 1 END,id"""
        ).fetchall()]
    return templates.TemplateResponse("login.html", {"request": request, "login_users": login_users})

@app.get("/waiter", response_class=HTMLResponse)
def waiter_page(request: Request):
    user = page_user(request, ("waiter","admin"))
    if not user: return RedirectResponse("/login")
    return templates.TemplateResponse("waiter.html", {"request":request,"user":user,"idle_minutes":SESSION_IDLE_MINUTES})

@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    user = page_user(request, ("admin",))
    if not user: return RedirectResponse("/login")
    return templates.TemplateResponse("admin.html", {"request":request,"user":user,"idle_minutes":SESSION_IDLE_MINUTES})

@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    user = page_user(request, ("register",))
    if not user: return RedirectResponse("/login")
    return templates.TemplateResponse("register.html", {"request":request,"user":user,"idle_minutes":SESSION_IDLE_MINUTES})

@app.post("/api/auth/login")
def api_login(data: LoginIn, request: Request, response: Response):
    username = data.username.strip()
    ip_address = client_ip(request)
    blocked = login_block_status(username, ip_address)
    if blocked:
        raise HTTPException(429, f"Too many failed login attempts. Try again in {max(1, blocked//60 + 1)} minutes.", headers={"Retry-After": str(blocked)})
    user = row("SELECT * FROM users WHERE lower(username)=lower(?) AND active=1 AND deleted_at IS NULL", (username,))
    if not user or not verify_password(data.password, user["password_hash"]):
        record_login_attempt(username, ip_address, False)
        with transaction() as conn:
            audit(conn, user["id"] if user else None, "login_failed", "user", user["id"] if user else None, f"username={username}; ip={ip_address}")
        raise HTTPException(401,"Wrong username or password")
    record_login_attempt(username, ip_address, True)
    if password_needs_rehash(user["password_hash"]):
        with transaction() as conn:
            conn.execute("UPDATE users SET password_hash=?,password_changed_at=? WHERE id=?", (hash_password(data.password), utcnow(), user["id"]))
    token = create_session(user["id"], ip_address, request.headers.get("user-agent", ""))
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="strict", secure=request.url.scheme == "https",
        max_age=SESSION_HOURS*3600, path="/",
    )
    with transaction() as conn:
        audit(conn,user["id"],"login","user",user["id"],f"ip={ip_address}")
    login_role="register" if user.get("account_type")=="register" else user["role"]
    return {"ok":True,"role":login_role,"display_name":user["display_name"],"must_change_password":bool(user.get("must_change_password")),"idle_minutes":SESSION_IDLE_MINUTES}

@app.post("/api/auth/logout")
def api_logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE_NAME)
    user = get_user_by_token(token)
    if user:
        with transaction() as conn: audit(conn,user["id"],"logout","user",user["id"],f"ip={client_ip(request)}")
    revoke_session(token)
    response.delete_cookie(COOKIE_NAME,path="/")
    return {"ok":True}

@app.post("/api/auth/heartbeat")
def auth_heartbeat(request: Request):
    user = current_user(request,("waiter","admin","register"))
    return {"ok": True, "user_id": user["id"], "idle_minutes": SESSION_IDLE_MINUTES}

@app.post("/api/auth/change-password")
def change_password(data: PasswordChangeIn, request: Request):
    user = current_user(request,("waiter","admin","register"))
    full = row("SELECT * FROM users WHERE id=?", (user["id"],))
    if not full or not verify_password(data.current_password, full["password_hash"]):
        raise HTTPException(401, "Current password is incorrect")
    validate_password(data.new_password, user["role"])
    with transaction() as conn:
        conn.execute("UPDATE users SET password_hash=?,must_change_password=0,password_changed_at=? WHERE id=?", (hash_password(data.new_password), utcnow(), user["id"]))
        conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND token_hash<>? AND revoked_at IS NULL", (utcnow(), user["id"], token_hash(request.cookies.get(COOKIE_NAME, ""))))
        audit(conn,user["id"],"change_password","user",user["id"],"")
    return {"ok": True}

@app.get("/api/bootstrap")
def bootstrap(request: Request):
    user = current_user(request)
    with connect() as conn:
        tables=table_summary(conn)
        if user["role"]!="waiter" or user.get("account_type")=="register":
            tables=[table for table in tables if not table.get("is_complimentary")]
        return {"user":user,"restaurant_name":"More Than a Kiosk","tables":tables,"menu":menu_data(conn),"menu_preferences":menu_preferences(conn,user["id"]),"security":{"idle_minutes":SESSION_IDLE_MINUTES,"session_hours":SESSION_HOURS}}


@app.post("/api/products/{product_id}/favorite")
def set_product_favorite(product_id:int,data:FavoriteIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        if not conn.execute("SELECT 1 FROM products WHERE id=?",(product_id,)).fetchone():
            raise HTTPException(404,"Product not found")
        conn.execute(
            """INSERT INTO user_product_preferences(user_id,product_id,favorite)
               VALUES(?,?,?) ON CONFLICT(user_id,product_id) DO UPDATE SET favorite=excluded.favorite""",
            (user["id"],product_id,int(data.favorite)),
        )
        audit(conn,user["id"],"favorite_product" if data.favorite else "unfavorite_product","product",product_id,"")
    return {"ok":True,"product_id":product_id,"favorite":data.favorite}

@app.get("/api/orders/{order_id}")
def get_order(order_id:int, request:Request):
    current_user(request)
    with connect() as conn: return order_detail(conn,order_id)

@app.get("/api/tables/{table_id}/history")
def table_history(table_id:int, request:Request):
    current_user(request)
    with connect() as conn:
        return [dict(r) for r in conn.execute("""SELECT o.*,u.display_name waiter_name FROM orders o JOIN users u ON u.id=o.waiter_id
                 WHERE o.table_id=? ORDER BY o.id DESC LIMIT 50""",(table_id,)).fetchall()]

@app.post("/api/tables/{table_id}/open")
async def open_table(table_id:int,data:OpenTableIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"open_table")
        if cached: return cached
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone()
        if not table: raise HTTPException(404,"Table not found")
        if table["is_complimentary"] and user["role"]!="waiter":
            raise HTTPException(403,"The MANOS table is available only to waiter accounts")
        require_version(table["version"],data.expected_version)
        if table["current_order_id"]: raise HTTPException(409,"Table is already open")
        cur=conn.execute("INSERT INTO orders(table_id,waiter_id,opened_at) VALUES(?,?,?)",(table_id,user["id"],utcnow()))
        order_id=cur.lastrowid
        conn.execute("UPDATE restaurant_tables SET status='occupied',guest_count=?,current_order_id=?,opened_by=?,opened_at=?,version=version+1 WHERE id=?",
                     (data.guest_count,order_id,user["id"],utcnow(),table_id))
        audit(conn,user["id"],"open_table","table",table_id,f"guests={data.guest_count}; order={order_id}")
        result={"ok":True,"order_id":order_id}
        idempotent_store(conn,data.request_id,user["id"],"open_table",result)
    await sockets.broadcast("table_opened",{"table_id":table_id,"order_id":order_id})
    return result

@app.post("/api/orders/{order_id}/items")
async def add_item(order_id:int,data:AddItemIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        existing=conn.execute("SELECT id FROM order_items WHERE client_token=?",(data.client_token,)).fetchone()
        if existing: return {"ok":True,"item_id":existing["id"],"duplicate":True}
        order=conn.execute("SELECT * FROM orders WHERE id=? AND status NOT IN ('closed','closed_without_payment','cancelled','merged')",(order_id,)).fetchone()
        if not order: raise HTTPException(404,"Active order not found")
        product=conn.execute("SELECT * FROM products WHERE id=? AND available=1",(data.product_id,)).fetchone()
        if not product: raise HTTPException(409,"Product is unavailable")
        options=[]; extra=0; selected=set(data.modifier_option_ids)
        groups=conn.execute("SELECT * FROM modifier_groups WHERE product_id=?",(product["id"],)).fetchall()
        for g in groups:
            valid=[dict(o) for o in conn.execute("SELECT * FROM modifier_options WHERE group_id=? AND available=1",(g["id"],)).fetchall()]
            chosen=[o for o in valid if o["id"] in selected]
            if g["required"] and len(chosen)<g["min_select"]: raise HTTPException(422,f"Select {g['name']}")
            if len(chosen)>g["max_select"]: raise HTTPException(422,f"Too many selections for {g['name']}")
            for o in chosen: options.append((g["name"],o)); extra+=o["price_cents"]
        valid_ids={o[1]["id"] for o in options}
        if selected-valid_ids: raise HTTPException(422,"Invalid modifier option")
        table=conn.execute("SELECT is_complimentary FROM restaurant_tables WHERE id=?",(order["table_id"],)).fetchone()
        unit=0 if table and table["is_complimentary"] else product["price_cents"]+extra
        cur=conn.execute("""INSERT INTO order_items(order_id,product_id,product_name,base_price_cents,unit_price_cents,quantity,notes,status,client_token,created_by,created_at,updated_at,seat_number)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id,product["id"],product["name"],product["price_cents"],unit,data.quantity,data.notes.strip(),"draft",data.client_token,user["id"],utcnow(),utcnow(),data.seat_number))
        item_id=cur.lastrowid
        for group_name,o in options:
            conn.execute("INSERT INTO order_item_modifiers(order_item_id,option_id,group_name,option_name,price_cents) VALUES(?,?,?,?,?)",
                         (item_id,o["id"],group_name,o["name"],o["price_cents"]))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(order_id,))
        record_product_use(conn,user["id"],product["id"])
        audit(conn,user["id"],"add_item","order",order_id,f"item={item_id}; product={product['name']}; qty={data.quantity}")
    await sockets.broadcast("order_changed",{"order_id":order_id})
    return {"ok":True,"item_id":item_id}

@app.patch("/api/order-items/{item_id}")
async def edit_item(item_id:int,data:EditItemIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"edit_item")
        if cached:return cached
        item=conn.execute("SELECT * FROM order_items WHERE id=?",(item_id,)).fetchone()
        if not item: raise HTTPException(404,"Item not found")
        order=conn.execute("SELECT status FROM orders WHERE id=?",(item["order_id"],)).fetchone()
        if not order or order["status"] in ("closed","closed_without_payment","cancelled","merged"):
            raise HTTPException(409,"Reopen the order before editing its items")
        require_version(item["version"],data.expected_version)
        if user["role"]!="admin" and item["status"]!="draft": raise HTTPException(403,"Sent items can only be edited by an administrator")
        paid_quantity=paid_quantities(conn,item["order_id"]).get(item_id,0)
        if data.quantity < paid_quantity:
            raise HTTPException(409,f"At least {paid_quantity} unit(s) are already paid. Correct the payment first.")
        totals=order_totals(conn,item["order_id"])
        projected_subtotal=totals["subtotal_cents"] + (data.quantity-int(item["quantity"]))*int(item["unit_price_cents"])
        ensure_projected_total_covers_payments(conn,item["order_id"],projected_subtotal,totals["discount_cents"])
        seat_number=int(item["seat_number"] or 0) if data.seat_number is None else data.seat_number
        conn.execute("UPDATE order_items SET quantity=?,notes=?,seat_number=?,updated_at=?,version=version+1 WHERE id=?",(data.quantity,data.notes.strip(),seat_number,utcnow(),item_id))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(item["order_id"],))
        audit(conn,user["id"],"edit_item","order",item["order_id"],f"item={item_id}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"edit_item",result)
    await sockets.broadcast("order_changed",{"order_id":item["order_id"]})
    return result

@app.delete("/api/order-items/{item_id}")
async def remove_item(item_id:int,data:RemoveItemIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"remove_item")
        if cached:return cached
        item=conn.execute("SELECT * FROM order_items WHERE id=?",(item_id,)).fetchone()
        if not item: raise HTTPException(404,"Item not found")
        require_version(item["version"],data.expected_version)
        manager=user
        if item["status"]!="draft":
            if len(data.reason.strip()) < 3: raise HTTPException(422,"A cancellation reason is required")
            if str(user["username"]).casefold() != "manos":
                raise HTTPException(403,"Only MANOS can remove products after they have been sent")
        if paid_quantities(conn,item["order_id"]).get(item_id,0):
            raise HTTPException(409,"Correct the payment before removing a paid item")
        totals=order_totals(conn,item["order_id"])
        projected_subtotal=totals["subtotal_cents"]-(int(item["unit_price_cents"])*int(item["quantity"]) if item["status"]!="cancelled" else 0)
        ensure_projected_total_covers_payments(conn,item["order_id"],projected_subtotal,totals["discount_cents"])
        record_item_removal(
            conn,user["id"],item,int(item["quantity"]),data.reason,
            "draft_deleted" if item["status"]=="draft" else "sent_removed",
        )
        if item["status"]=="draft": conn.execute("DELETE FROM order_items WHERE id=?",(item_id,))
        else: conn.execute("UPDATE order_items SET status='cancelled',updated_at=?,version=version+1 WHERE id=?",(utcnow(),item_id))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(item["order_id"],))
        recalc_table_status(conn,item["order_id"])
        audit(conn,user["id"],"remove_item","order",item["order_id"],f"item={item_id}; product={item['product_name']}; quantity={item['quantity']}; reason={data.reason.strip()}; approved_by={manager['id']}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"remove_item",result)
    await sockets.broadcast("order_changed",{"order_id":item["order_id"]})
    return result

@app.post("/api/orders/{order_id}/submit")
async def submit_order(order_id:int,data:SubmitIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"submit_order")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order: raise HTTPException(404,"Order not found")
        require_version(order["version"],data.expected_version)
        submitted_items=conn.execute("SELECT id,quantity FROM order_items WHERE order_id=? AND status='draft' ORDER BY id",(order_id,)).fetchall()
        submitted_item_ids=[int(record["id"]) for record in submitted_items]
        count=len(submitted_item_ids)
        if count==0: raise HTTPException(409,"There are no new items to send")
        submitted_at=utcnow()
        conn.execute("UPDATE order_items SET status='submitted',submitted_at=?,updated_at=?,version=version+1 WHERE order_id=? AND status='draft'",(submitted_at,submitted_at,order_id))
        conn.execute("UPDATE orders SET status='submitted',version=version+1 WHERE id=?",(order_id,))
        conn.execute("UPDATE restaurant_tables SET status='order_pending',version=version+1 WHERE id=?",(order["table_id"],))
        audit(conn,user["id"],"submit_order","order",order_id,f"items={count}")
        table=conn.execute("SELECT name FROM restaurant_tables WHERE id=?",(order["table_id"],)).fetchone()
        event_data={"notification_id":f"order-submitted:{data.request_id}","order_id":order_id,"table_id":order["table_id"],
                    "table_name":table["name"],"waiter_id":user["id"],"waiter_name":user["display_name"],
                    "order_time":submitted_at,"new_item_count":sum(int(item["quantity"]) for item in submitted_items),
                    "new_line_count":count}
        conn.execute(
            """INSERT OR IGNORE INTO register_notifications(notification_id,order_id,payload_json,created_at)
               VALUES(?,?,?,?)""",
            (event_data["notification_id"],order_id,json.dumps(event_data,ensure_ascii=False),submitted_at),
        )
        result={"ok":True,"submitted_items":count,"notification_id":event_data["notification_id"]}; idempotent_store(conn,data.request_id,user["id"],"submit_order",result)
    await sockets.broadcast("order_submitted",event_data)
    queue_order_print(order_id,submitted_item_ids)
    return result


@app.post("/api/orders/{order_id}/repeat-last-round")
async def repeat_last_round(order_id:int,data:SubmitIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"repeat_last_round")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=? AND status NOT IN ('closed','closed_without_payment','cancelled','merged')",(order_id,)).fetchone()
        if not order:raise HTTPException(404,"Active order not found")
        require_version(order["version"],data.expected_version)
        last_time=conn.execute(
            "SELECT MAX(submitted_at) FROM order_items WHERE order_id=? AND submitted_at IS NOT NULL AND status!='cancelled'",
            (order_id,),
        ).fetchone()[0]
        if not last_time:raise HTTPException(409,"There is no previous round to repeat")
        source_items=conn.execute(
            "SELECT * FROM order_items WHERE order_id=? AND submitted_at=? AND status!='cancelled' ORDER BY id",
            (order_id,last_time),
        ).fetchall()
        created=[];skipped=[]
        for source in source_items:
            product=conn.execute("SELECT * FROM products WHERE id=? AND available=1",(source["product_id"],)).fetchone()
            if not product:
                skipped.append(source["product_name"]);continue
            source_option_ids={int(row[0]) for row in conn.execute("SELECT option_id FROM order_item_modifiers WHERE order_item_id=? AND option_id IS NOT NULL",(source["id"],)).fetchall()}
            chosen=[];extra=0;valid=True
            for group in conn.execute("SELECT * FROM modifier_groups WHERE product_id=?",(product["id"],)).fetchall():
                options=[dict(row) for row in conn.execute("SELECT * FROM modifier_options WHERE group_id=? AND available=1",(group["id"],)).fetchall()]
                selected=[option for option in options if int(option["id"]) in source_option_ids]
                if (group["required"] and len(selected)<group["min_select"]) or len(selected)>group["max_select"]:
                    valid=False;break
                for option in selected:chosen.append((group["name"],option));extra+=int(option["price_cents"])
            if not valid:
                skipped.append(source["product_name"]);continue
            now=utcnow();token=f"repeat-{data.request_id}-{source['id']}"
            item_id=conn.execute(
                """INSERT INTO order_items(order_id,product_id,product_name,base_price_cents,unit_price_cents,quantity,notes,status,client_token,created_by,created_at,updated_at,seat_number)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (order_id,product["id"],product["name"],product["price_cents"],product["price_cents"]+extra,source["quantity"],source["notes"],"draft",token,user["id"],now,now,source["seat_number"]),
            ).lastrowid
            for group_name,option in chosen:
                conn.execute("INSERT INTO order_item_modifiers(order_item_id,option_id,group_name,option_name,price_cents) VALUES(?,?,?,?,?)",(item_id,option["id"],group_name,option["name"],option["price_cents"]))
            record_product_use(conn,user["id"],product["id"]);created.append(item_id)
        if not created:raise HTTPException(409,"The previous round contains no products that are currently available")
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(order_id,))
        audit(conn,user["id"],"repeat_last_round","order",order_id,f"created={len(created)}; skipped={len(skipped)}")
        result={"ok":True,"created_items":len(created),"skipped_products":skipped};idempotent_store(conn,data.request_id,user["id"],"repeat_last_round",result)
    await sockets.broadcast("order_changed",{"order_id":order_id})
    return result

@app.get("/api/register/orders")
def register_orders(request: Request):
    current_user(request,("register","admin"))
    with connect() as conn:
        order_ids = [record[0] for record in conn.execute(
            """SELECT DISTINCT o.id FROM orders o JOIN order_items i ON i.order_id=o.id
                 WHERE o.status NOT IN ('closed','closed_without_payment','cancelled','merged')
                   AND i.status NOT IN ('draft','cancelled','completed')
                 ORDER BY o.id"""
        ).fetchall()]
        return [order_detail(conn,order_id) for order_id in order_ids]

@app.get("/api/register/notifications")
def register_notifications(request: Request):
    current_user(request,("register","admin"))
    with connect() as conn:
        records=conn.execute(
            """SELECT payload_json FROM register_notifications
               WHERE acknowledged_at IS NULL ORDER BY created_at DESC LIMIT 100"""
        ).fetchall()
        return [json.loads(record["payload_json"]) for record in records]

@app.post("/api/register/notifications/{notification_id}/acknowledge")
async def acknowledge_register_notification(notification_id:str,request:Request):
    user=current_user(request,("register","admin"))
    with transaction() as conn:
        record=conn.execute(
            "SELECT notification_id,order_id,acknowledged_at FROM register_notifications WHERE notification_id=?",
            (notification_id,),
        ).fetchone()
        if not record:raise HTTPException(404,"Notification not found")
        if not record["acknowledged_at"]:
            acknowledged_at=utcnow()
            conn.execute(
                "UPDATE register_notifications SET acknowledged_at=?,acknowledged_by=? WHERE notification_id=?",
                (acknowledged_at,user["id"],notification_id),
            )
            audit(conn,user["id"],"acknowledge_register_order","order",record["order_id"],f"notification={notification_id}")
    await sockets.broadcast("register_notification_acknowledged",{"notification_id":notification_id,"order_id":record["order_id"]})
    return {"ok":True,"notification_id":notification_id}

@app.get("/api/register/payment-orders")
def register_payment_orders(request: Request):
    current_user(request,("register","admin"))
    with connect() as conn:
        order_ids = [record[0] for record in conn.execute(
            """SELECT current_order_id FROM restaurant_tables
                WHERE current_order_id IS NOT NULL
                ORDER BY CASE status WHEN 'waiting_payment' THEN 0 ELSE 1 END,id"""
        ).fetchall()]
        return [order_detail(conn,order_id) for order_id in order_ids]

@app.post("/api/register/orders/{order_id}/start-all")
async def register_start_all(order_id:int,data:SubmitIn,request:Request):
    user=current_user(request,("register","admin"))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"register_start_all")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=? AND status NOT IN ('closed','closed_without_payment','cancelled','merged')",(order_id,)).fetchone()
        if not order: raise HTTPException(404,"Active order not found")
        require_version(order["version"],data.expected_version)
        count=conn.execute(
            "UPDATE order_items SET status='preparing',updated_at=?,version=version+1 WHERE order_id=? AND status IN ('submitted','accepted')",
            (utcnow(),order_id),
        ).rowcount
        if not count: raise HTTPException(409,"This order has no new items to start")
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(order_id,))
        recalc_table_status(conn,order_id)
        audit(conn,user["id"],"register_start_all","order",order_id,f"items={count}")
        result={"ok":True,"started_items":count};idempotent_store(conn,data.request_id,user["id"],"register_start_all",result)
    await sockets.broadcast("order_started",{"order_id":order_id,"table_id":order["table_id"],"started_items":count})
    return result

@app.post("/api/order-items/{item_id}/status")
async def item_status(item_id:int,data:StatusIn,request:Request):
    user=current_user(request,("admin","register"))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"item_status")
        if cached:return cached
        item=conn.execute("SELECT * FROM order_items WHERE id=?",(item_id,)).fetchone()
        if not item: raise HTTPException(404,"Item not found")
        if item["status"]=="draft": raise HTTPException(409,"Draft items must be submitted before preparation")
        if user["role"]=="register" and data.status not in ("accepted","preparing","ready","completed"):
            raise HTTPException(403,"Register accounts cannot cancel order items")
        require_version(item["version"],data.expected_version)
        transitions={"submitted":{"accepted","preparing","cancelled"},"accepted":{"preparing","cancelled"},
                     "preparing":{"ready","cancelled"},"ready":{"completed","cancelled"},"completed":set(),"cancelled":set()}
        if data.status not in transitions.get(str(item["status"]),set()):
            raise HTTPException(409,f"Cannot change an item from {item['status']} to {data.status}")
        if data.status=="cancelled" and len(data.reason.strip())<3: raise HTTPException(422,"A cancellation reason is required")
        if data.status=="cancelled":
            paid_quantity=conn.execute(
                """SELECT COALESCE(SUM(pi.quantity),0) FROM payment_items pi JOIN payments p ON p.id=pi.payment_id
                    WHERE pi.order_item_id=? AND p.voided=0""",(item_id,)
            ).fetchone()[0]
            if paid_quantity: raise HTTPException(409,"Correct the payment before cancelling a paid item")
            totals=order_totals(conn,item["order_id"])
            projected_subtotal=totals["subtotal_cents"]-int(item["unit_price_cents"])*int(item["quantity"])
            ensure_projected_total_covers_payments(conn,item["order_id"],projected_subtotal,totals["discount_cents"])
        conn.execute("UPDATE order_items SET status=?,updated_at=?,version=version+1 WHERE id=?",(data.status,utcnow(),item_id))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(item["order_id"],))
        recalc_table_status(conn,item["order_id"])
        audit(conn,user["id"],"item_status","order",item["order_id"],f"item={item_id}; status={data.status}; reason={data.reason.strip()}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"item_status",result)
        destination=conn.execute("""SELECT o.waiter_id,t.name table_name FROM orders o
                                      JOIN restaurant_tables t ON t.id=o.table_id WHERE o.id=?""",(item["order_id"],)).fetchone()
    await sockets.broadcast("item_status",{"order_id":item["order_id"],"item_id":item_id,"status":data.status,
                           "waiter_id":destination["waiter_id"],"table_name":destination["table_name"],"product_name":item["product_name"]})
    return result

@app.post("/api/tables/{table_id}/request-bill")
async def request_bill(table_id:int,data:RequestBillIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"request_bill")
        if cached:return cached
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone()
        if not table or not table["current_order_id"]: raise HTTPException(404,"Open table not found")
        require_version(table["version"],data.expected_version)
        conn.execute("UPDATE restaurant_tables SET status='waiting_payment',version=version+1 WHERE id=?",(table_id,))
        audit(conn,user["id"],"request_bill","table",table_id,f"order={table['current_order_id']}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"request_bill",result)
    await sockets.broadcast("bill_requested",{"table_id":table_id})
    return result

@app.post("/api/orders/{order_id}/discount")
async def set_discount(order_id:int,data:DiscountIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"set_discount")
        if cached:return cached
        manager=authorize_manager(conn,user,data.manager_username,data.manager_password)
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order: raise HTTPException(404,"Order not found")
        require_version(order["version"],data.expected_version)
        totals=order_totals(conn,order_id); subtotal=totals["subtotal_cents"]
        discount=min(data.discount_cents,subtotal)
        ensure_projected_total_covers_payments(conn,order_id,subtotal,discount)
        conn.execute("UPDATE orders SET discount_cents=?,version=version+1 WHERE id=?",(discount,order_id))
        audit(conn,user["id"],"discount","order",order_id,f"cents={data.discount_cents}; reason={data.reason.strip()}; approved_by={manager['id']}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"set_discount",result)
    await sockets.broadcast("order_changed",{"order_id":order_id})
    return result

@app.post("/api/orders/{order_id}/split")
async def split_bill(order_id:int,data:SplitIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"split_bill")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order or order["status"] in ("closed","closed_without_payment","cancelled","merged"): raise HTTPException(409,"This order is not open")
        require_version(order["version"],data.expected_version)
        if conn.execute("SELECT COUNT(*) FROM order_items WHERE order_id=? AND status='draft'",(order_id,)).fetchone()[0]:
            raise HTTPException(409,"Send all draft items before splitting the bill")
        if active_payment_kinds(conn,order_id):
            raise HTTPException(409,"A bill with payments cannot be re-split. Correct the payments first.")
        conn.execute("DELETE FROM bill_splits WHERE order_id=?",(order_id,))
        amounts=[]
        if data.mode=="equal":
            total=order_totals(conn,order_id)["total_cents"]; base=total//data.parts; rem=total%data.parts
            if total<=0: raise HTTPException(409,"This bill has no payable items")
            if data.parts>total: raise HTTPException(422,"The number of parts cannot exceed the bill value in cents")
            amounts=[base+(1 if i<rem else 0) for i in range(data.parts)]
        else:
            billable={r["id"]:r["unit_price_cents"]*r["quantity"] for r in conn.execute("SELECT * FROM order_items WHERE order_id=? AND status NOT IN ('draft','cancelled')",(order_id,)).fetchall()}
            if not billable or not data.groups or any(not group for group in data.groups): raise HTTPException(422,"Create non-empty groups containing every billable item")
            flat=[i for g in data.groups for i in g]
            if set(flat)!=set(billable) or len(flat)!=len(set(flat)): raise HTTPException(422,"Every active item must appear in exactly one split")
            amounts=[sum(billable[i] for i in g) for g in data.groups]
            discount=order_totals(conn,order_id)["discount_cents"]
            if discount and amounts:
                subtotal=sum(amounts); allocations=[discount*amount//subtotal for amount in amounts]
                remaining=discount-sum(allocations)
                order_indexes=sorted(range(len(amounts)),key=lambda index: (-((discount*amounts[index])%subtotal),index))
                for index in order_indexes[:remaining]: allocations[index]+=1
                amounts=[amount-allocations[index] for index,amount in enumerate(amounts)]
            if any(amount<=0 for amount in amounts): raise HTTPException(422,"Each split must have a positive amount")
        for i,amount in enumerate(amounts,1): conn.execute("INSERT INTO bill_splits(order_id,label,amount_cents,created_at) VALUES(?,?,?,?)",(order_id,f"Μέρος {i}",amount,utcnow()))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(order_id,))
        audit(conn,user["id"],"split_bill","order",order_id,f"mode={data.mode}; parts={len(amounts)}")
        result={"ok":True,"amounts":amounts};idempotent_store(conn,data.request_id,user["id"],"split_bill",result)
    await sockets.broadcast("order_changed",{"order_id":order_id})
    return result

@app.post("/api/tables/{table_id}/move")
async def move_table(table_id:int,data:TargetTableIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"move_table")
        if cached:return cached
        source=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone(); target=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(data.target_table_id,)).fetchone()
        if not source or not target: raise HTTPException(404,"Table not found")
        if bool(source["is_complimentary"]) != bool(target["is_complimentary"]):
            raise HTTPException(409,"The MANOS table cannot be transferred to or from a charged table")
        require_version(source["version"],data.expected_version)
        if not source["current_order_id"]: raise HTTPException(409,"Source table is not open")
        if target["current_order_id"]: raise HTTPException(409,"Target table is occupied; use merge")
        oid=source["current_order_id"]
        conn.execute("UPDATE orders SET table_id=?,version=version+1 WHERE id=?",(target["id"],oid))
        conn.execute("UPDATE restaurant_tables SET status=?,guest_count=?,current_order_id=?,opened_by=?,opened_at=?,version=version+1 WHERE id=?",
                     (source["status"],source["guest_count"],oid,source["opened_by"],source["opened_at"],target["id"]))
        conn.execute("UPDATE restaurant_tables SET status='available',guest_count=0,current_order_id=NULL,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(source["id"],))
        audit(conn,user["id"],"move_table","order",oid,f"from={source['name']}; to={target['name']}")
        result={"ok":True};idempotent_store(conn,data.request_id,user["id"],"move_table",result)
    await sockets.broadcast("tables_changed",{})
    return result

@app.post("/api/tables/{table_id}/merge")
async def merge_table(table_id:int,data:TargetTableIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"merge_table")
        if cached:return cached
        source=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone(); target=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(data.target_table_id,)).fetchone()
        if not source or not target or not source["current_order_id"] or not target["current_order_id"]: raise HTTPException(409,"Both tables must be open")
        if bool(source["is_complimentary"]) != bool(target["is_complimentary"]):
            raise HTTPException(409,"The MANOS table cannot be merged with a charged table")
        require_version(source["version"],data.expected_version)
        so,ta=source["current_order_id"],target["current_order_id"]
        financial_rows=conn.execute("SELECT COUNT(*) FROM payments WHERE order_id IN (?,?) AND voided=0",(so,ta)).fetchone()[0]
        split_rows=conn.execute("SELECT COUNT(*) FROM bill_splits WHERE order_id IN (?,?)",(so,ta)).fetchone()[0]
        if financial_rows or split_rows:
            raise HTTPException(409,"Tables with payments or bill splits cannot be merged. Correct or clear them first.")
        conn.execute("UPDATE order_items SET order_id=? WHERE order_id=?",(ta,so))
        conn.execute("UPDATE orders SET status='merged',merged_into_order_id=?,closed_at=?,version=version+1 WHERE id=?",(ta,utcnow(),so))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(ta,))
        conn.execute("UPDATE restaurant_tables SET status='available',guest_count=0,current_order_id=NULL,last_order_id=?,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(so,table_id))
        conn.execute("UPDATE restaurant_tables SET guest_count=guest_count+?,version=version+1 WHERE id=?",(source["guest_count"],target["id"]))
        recalc_table_status(conn,ta)
        audit(conn,user["id"],"merge_tables","order",ta,f"source_order={so}; target_order={ta}")
        result={"ok":True,"target_order_id":ta};idempotent_store(conn,data.request_id,user["id"],"merge_table",result)
    await sockets.broadcast("tables_changed",{})
    return result

@app.post("/api/tables/{table_id}/pay-close")
async def pay_close(table_id:int,data:PaymentIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"pay_close")
        if cached:return cached
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone()
        if not table or not table["current_order_id"]: raise HTTPException(404,"Open table not found")
        require_version(table["version"],data.expected_version)
        oid=table["current_order_id"]; totals=order_totals(conn,oid)
        if conn.execute("SELECT COUNT(*) FROM order_items WHERE order_id=? AND status='draft'",(oid,)).fetchone()[0]:
            raise HTTPException(409,"Send all draft items before taking payment")
        kinds=active_payment_kinds(conn,oid)
        if kinds & {"item","split"}:
            raise HTTPException(409,"Finish this bill using the existing item or split payment method")
        balance=totals["balance_cents"]
        if balance<=0: raise HTTPException(409,"This bill has no unpaid balance")
        lines=[line.model_dump() for line in data.payment_lines]
        if not lines and data.method:
            if data.method=="mixed": raise HTTPException(422,"Mixed payment requires separate cash and card amounts")
            lines=[{"method":data.method,"amount_cents":balance}]
        if not lines: raise HTTPException(422,"Enter at least one payment amount")
        if sum(line["amount_cents"] for line in lines)!=balance:
            raise HTTPException(422,"Cash and card amounts must exactly equal the unpaid balance")
        cash_total=sum(line["amount_cents"] for line in lines if line["method"]=="cash")
        tendered=data.amount_tendered_cents if data.amount_tendered_cents is not None else cash_total
        if cash_total and tendered<cash_total: raise HTTPException(422,"Cash received cannot be less than the cash amount")
        if not cash_total and data.amount_tendered_cents not in (None,0): raise HTTPException(422,"Cash received is only valid for a cash payment")
        change_due=max(0,tendered-cash_total) if cash_total else 0
        for index,line in enumerate(lines):
            line_request=data.request_id if len(lines)==1 else f"{data.request_id}:{index+1}"
            is_first_cash=line["method"]=="cash" and not any(previous["method"]=="cash" for previous in lines[:index])
            conn.execute("""INSERT INTO payments(order_id,amount_cents,method,created_by,request_id,created_at,tip_cents,tendered_cents,change_due_cents,payment_kind)
                            VALUES(?,?,?,?,?,?,?,?,?,'full')""",
                         (oid,line["amount_cents"],line["method"],user["id"],line_request,utcnow(),data.tip_cents if index==0 else 0,
                          tendered if is_first_cash else None,change_due if is_first_cash else 0))
        overall_method=lines[0]["method"] if len({line["method"] for line in lines})==1 else "mixed"
        conn.execute("DELETE FROM bill_splits WHERE order_id=? AND paid=0",(oid,))
        conn.execute("UPDATE orders SET status='closed',payment_status='paid',payment_method=?,closed_at=?,version=version+1 WHERE id=?",(overall_method,utcnow(),oid))
        conn.execute("UPDATE restaurant_tables SET status='closed',guest_count=0,current_order_id=NULL,last_order_id=?,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(oid,table_id))
        audit(conn,user["id"],"pay_close","order",oid,f"method={overall_method}; total={totals['total_cents']}; tip={data.tip_cents}; change={change_due}")
        result={"ok":True,"order_id":oid,"total_cents":totals["total_cents"],"paid_cents":balance,"tip_cents":data.tip_cents,
                "change_due_cents":change_due,"payment_method":overall_method,"payment_lines":lines}
        idempotent_store(conn,data.request_id,user["id"],"pay_close",result)
    await sockets.broadcast("table_closed",{"table_id":table_id,"order_id":oid})
    return result


@app.post("/api/tables/{table_id}/close-complimentary")
async def close_complimentary_table(table_id:int,data:SubmitIn,request:Request):
    user=current_user(request,("waiter",))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"close_complimentary_table")
        if cached:return cached
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone()
        if not table or not table["is_complimentary"]:
            raise HTTPException(404,"Complimentary MANOS table not found")
        if not table["current_order_id"]:
            raise HTTPException(409,"The MANOS table is not open")
        require_version(table["version"],data.expected_version)
        order_id=int(table["current_order_id"])
        items=conn.execute("SELECT status FROM order_items WHERE order_id=? AND status!='cancelled'",(order_id,)).fetchall()
        if not items:
            raise HTTPException(409,"Add and send at least one product before closing the MANOS table")
        if any(item["status"]!="completed" for item in items):
            raise HTTPException(409,"All MANOS products must be collected at Register before closing the table")
        if order_totals(conn,order_id)["total_cents"]!=0:
            raise HTTPException(409,"The MANOS table contains a charge and cannot be closed as complimentary")
        closed_at=utcnow()
        conn.execute("UPDATE orders SET status='closed',payment_status='paid',payment_method='complimentary',closed_at=?,version=version+1 WHERE id=?",(closed_at,order_id))
        conn.execute("UPDATE restaurant_tables SET status='closed',guest_count=0,current_order_id=NULL,last_order_id=?,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(order_id,table_id))
        audit(conn,user["id"],"close_complimentary_table","order",order_id,f"table=MANOS; total=0; status=Complimentary closed")
        result={"ok":True,"order_id":order_id,"table_id":table_id,"total_cents":0,"status":"Complimentary closed"}
        idempotent_store(conn,data.request_id,user["id"],"close_complimentary_table",result)
    await sockets.broadcast("table_closed",{"table_id":table_id,"order_id":order_id,"complimentary":True})
    return result


@app.post("/api/manos/orders/{order_id}/remove-items")
async def manos_remove_order_items(order_id:int,data:ManosRemoveItemsIn,request:Request):
    user=current_user(request,("admin",))
    if str(user["username"]).casefold() != "manos":
        raise HTTPException(403,"Only MANOS can remove products from a sent order")
    if not data.confirmed:
        raise HTTPException(422,"Confirm the selected products before removing them")
    removal_lines=[{"item_id":int(line.item_id),"quantity":int(line.quantity)} for line in data.items]
    if data.item_ids:
        removal_lines.extend({"item_id":int(item_id),"quantity":None} for item_id in data.item_ids)
    if not removal_lines:
        raise HTTPException(422,"Select at least one product")
    selected_ids=[line["item_id"] for line in removal_lines]
    if len(selected_ids)!=len(set(selected_ids)):
        raise HTTPException(422,"Each product line can be selected only once")
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"manos_remove_items")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order or order["status"] in ("closed","closed_without_payment","cancelled","merged"):
            raise HTTPException(409,"This order is not open")
        require_version(order["version"],data.expected_version)
        placeholders=",".join("?" for _ in selected_ids)
        items=conn.execute(
            f"SELECT * FROM order_items WHERE order_id=? AND id IN ({placeholders}) ORDER BY id",
            (order_id,*selected_ids),
        ).fetchall()
        if len(items)!=len(selected_ids):
            raise HTTPException(404,"One or more selected products were not found in this order")
        if any(item["status"]=="cancelled" for item in items):
            raise HTTPException(409,"One or more selected products have already been removed")
        paid=paid_quantities(conn,order_id)
        paid_names=[item["product_name"] for item in items if paid.get(int(item["id"]),0)]
        if paid_names:
            raise HTTPException(409,f"Correct the payment before removing: {', '.join(paid_names)}")
        item_by_id={int(item["id"]):item for item in items}
        for line in removal_lines:
            item=item_by_id[line["item_id"]]
            if line["quantity"] is None:line["quantity"]=int(item["quantity"])
            if int(line["quantity"])>int(item["quantity"]):
                raise HTTPException(422,f"Cannot remove more than {item['quantity']} × {item['product_name']}")
        totals=order_totals(conn,order_id)
        removed_value=sum(int(item_by_id[line["item_id"]]["unit_price_cents"])*int(line["quantity"]) for line in removal_lines)
        ensure_projected_total_covers_payments(conn,order_id,totals["subtotal_cents"]-removed_value,totals["discount_cents"])
        changed_at=utcnow()
        for line in removal_lines:
            item=item_by_id[line["item_id"]];remove_quantity=int(line["quantity"])
            record_item_removal(conn,user["id"],item,remove_quantity,data.reason,"manos_removed")
            if remove_quantity<int(item["quantity"]):
                conn.execute(
                    "UPDATE order_items SET quantity=quantity-?,updated_at=?,version=version+1 WHERE id=?",
                    (remove_quantity,changed_at,item["id"]),
                )
            elif item["status"]=="draft":
                conn.execute("DELETE FROM order_items WHERE id=?",(item["id"],))
            else:
                conn.execute("UPDATE order_items SET status='cancelled',updated_at=?,version=version+1 WHERE id=?",(changed_at,item["id"]))
        conn.execute("UPDATE orders SET version=version+1 WHERE id=?",(order_id,))
        recalc_table_status(conn,order_id)
        table=conn.execute("SELECT name FROM restaurant_tables WHERE id=?",(order["table_id"],)).fetchone()
        item_summary=", ".join(f"{line['quantity']}x {item_by_id[line['item_id']]['product_name']}" for line in removal_lines)
        details=(f"account={user['display_name']}; table={table['name']}; date_time={changed_at}; "
                 f"action=Remove selected products; products={item_summary}; reason={data.reason.strip()}; status=Products removed")
        audit(conn,user["id"],"manos_remove_items","order",order_id,details)
        result={"ok":True,"order_id":order_id,"table_id":order["table_id"],"removed_item_ids":selected_ids,
                "removed_lines":len(items),"removed_quantity":sum(int(line["quantity"]) for line in removal_lines)}
        idempotent_store(conn,data.request_id,user["id"],"manos_remove_items",result)
    await sockets.broadcast("order_changed",{"order_id":order_id,"table_id":order["table_id"]})
    return result

@app.get("/api/manos/removal-report")
def manos_removal_report(request:Request):
    user=current_user(request,("admin",))
    if str(user["username"]).casefold()!="manos":
        raise HTTPException(403,"Only MANOS can view the waiter deletion report")
    with connect() as conn:
        waiters=[dict(record) for record in conn.execute(
            """SELECT u.id,u.display_name,u.active,u.deleted_at,COUNT(l.id) deletion_count,
                      COALESCE(SUM(l.quantity),0) deleted_quantity,
                      COALESCE(SUM(l.quantity*l.unit_price_cents),0) deleted_value_cents
               FROM users u LEFT JOIN item_removal_log l ON l.waiter_user_id=u.id
               WHERE u.role='waiter' AND u.account_type='standard'
               GROUP BY u.id,u.display_name,u.active,u.deleted_at
               ORDER BY u.display_name"""
        ).fetchall()]
        removals=[dict(record) for record in conn.execute(
            """SELECT l.id,l.created_at,l.order_id,l.table_id,l.waiter_user_id,t.name table_name,
                      l.product_name,l.quantity,l.unit_price_cents,l.item_status,
                      l.reason,l.removal_type,w.display_name waiter_name,
                      a.display_name actor_name
               FROM item_removal_log l
               JOIN restaurant_tables t ON t.id=l.table_id
               JOIN users w ON w.id=l.waiter_user_id
               JOIN users a ON a.id=l.actor_user_id
               ORDER BY l.id DESC LIMIT 1000"""
        ).fetchall()]
    return {"waiters":waiters,"removals":removals}

@app.post("/api/orders/{order_id}/item-payments")
async def create_item_payment(order_id:int,data:ItemPaymentIn,request:Request):
    user=current_user(request,("waiter","admin","register"))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"item_payment")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order or order["status"] in ("closed","closed_without_payment","cancelled","merged"):
            raise HTTPException(409,"This order is not open for payment")
        require_version(order["version"],data.expected_version)
        if conn.execute("SELECT COUNT(*) FROM order_items WHERE order_id=? AND status='draft'",(order_id,)).fetchone()[0]:
            raise HTTPException(409,"Send all draft items before taking a payment")
        kinds=active_payment_kinds(conn,order_id)
        if kinds & {"full","split"}:
            raise HTTPException(409,"This bill already uses another payment method. Correct those payments first.")
        if conn.execute("SELECT COUNT(*) FROM bill_splits WHERE order_id=? AND paid=1",(order_id,)).fetchone()[0]:
            raise HTTPException(409,"This bill already has a paid split")
        conn.execute("DELETE FROM bill_splits WHERE order_id=? AND paid=0",(order_id,))
        selections=[selection.model_dump() for selection in data.items]
        selected_ids=[int(selection["order_item_id"]) for selection in selections]
        if len(selected_ids)!=len(set(selected_ids)):
            raise HTTPException(422,"Each order item can appear only once in a payment")
        items={int(record["id"]):record for record in conn.execute(
            "SELECT * FROM order_items WHERE order_id=? AND status!='cancelled'",(order_id,)
        ).fetchall()}
        paid_by_item=paid_quantities(conn,order_id)
        unit_amounts=payable_unit_amounts(conn,order_id)
        allocation_rows=[]
        amount_cents=0
        for selection in selections:
            item_id=int(selection["order_item_id"]); quantity=int(selection["quantity"])
            item=items.get(item_id)
            if not item: raise HTTPException(404,f"Order item {item_id} is not available")
            already_paid=paid_by_item.get(item_id,0)
            remaining=int(item["quantity"])-already_paid
            if quantity>remaining:
                raise HTTPException(409,f"Only {remaining} × {item['product_name']} remain unpaid")
            selected_amount=sum(unit_amounts.get(item_id,[])[already_paid:already_paid+quantity])
            allocation_rows.append((item_id,quantity,int(item["unit_price_cents"]),selected_amount))
            amount_cents+=selected_amount
        cash_tendered=data.amount_tendered_cents if data.amount_tendered_cents is not None else amount_cents
        if data.method=="cash" and cash_tendered<amount_cents:
            raise HTTPException(422,"Cash received cannot be less than the selected subtotal")
        if data.method=="card" and data.amount_tendered_cents not in (None,0):
            raise HTTPException(422,"Cash received is only valid for cash payments")
        change_due=max(0,cash_tendered-amount_cents) if data.method=="cash" else 0
        created_at=utcnow()
        cursor=conn.execute(
            """INSERT INTO payments(order_id,amount_cents,method,created_by,request_id,created_at,tip_cents,tendered_cents,change_due_cents,payment_kind)
                 VALUES(?,?,?,?,?,?,?,?,?,'item')""",
            (order_id,amount_cents,data.method,user["id"],data.request_id,created_at,data.tip_cents,
             cash_tendered if data.method=="cash" else None,change_due),
        )
        payment_id=int(cursor.lastrowid)
        receipt_number=f"PAY-{created_at[:10].replace('-','')}-{payment_id:06d}"
        conn.execute("UPDATE payments SET receipt_number=? WHERE id=?",(receipt_number,payment_id))
        for item_id,quantity,unit_price,line_amount in allocation_rows:
            conn.execute(
                "INSERT INTO payment_items(payment_id,order_item_id,quantity,unit_price_cents,amount_cents) VALUES(?,?,?,?,?)",
                (payment_id,item_id,quantity,unit_price,line_amount),
            )
        remaining_units=conn.execute(
            """SELECT COALESCE(SUM(i.quantity-COALESCE(pq.paid_quantity,0)),0)
                 FROM order_items i
                 LEFT JOIN (
                   SELECT pi.order_item_id,SUM(pi.quantity) paid_quantity
                     FROM payment_items pi JOIN payments p ON p.id=pi.payment_id
                    WHERE p.order_id=? AND p.voided=0 GROUP BY pi.order_item_id
                 ) pq ON pq.order_item_id=i.id
                WHERE i.order_id=? AND i.status!='cancelled'""",
            (order_id,order_id),
        ).fetchone()[0]
        closed=int(remaining_units)==0
        if closed:
            methods=[record[0] for record in conn.execute("SELECT DISTINCT method FROM payments WHERE order_id=? AND voided=0",(order_id,)).fetchall()]
            overall_method=methods[0] if len(methods)==1 else "mixed"
            conn.execute("UPDATE orders SET status='closed',payment_status='paid',payment_method=?,closed_at=?,version=version+1 WHERE id=?",(overall_method,created_at,order_id))
            conn.execute("UPDATE restaurant_tables SET status='closed',guest_count=0,current_order_id=NULL,last_order_id=?,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(order_id,order["table_id"]))
        else:
            conn.execute("UPDATE orders SET payment_status='partial',version=version+1 WHERE id=?",(order_id,))
            conn.execute("UPDATE restaurant_tables SET status='waiting_payment',version=version+1 WHERE id=?",(order["table_id"],))
        audit(conn,user["id"],"item_payment","order",order_id,f"payment={payment_id}; method={data.method}; amount={amount_cents}; items={len(allocation_rows)}; closed={closed}")
        result={"ok":True,"payment_id":payment_id,"receipt_number":receipt_number,"receipt_url":f"/payment-receipt/{payment_id}",
                "amount_cents":amount_cents,"tip_cents":data.tip_cents,"change_due_cents":change_due,"closed":closed}
        idempotent_store(conn,data.request_id,user["id"],"item_payment",result)
    await sockets.broadcast("item_payment",{"order_id":order_id,"table_id":order["table_id"],"payment_id":payment_id,"closed":closed})
    return result

@app.post("/api/payments/{payment_id}/void")
async def void_item_payment(payment_id:int,data:ProtectedActionIn,request:Request):
    user=current_user(request,("waiter","admin","register"))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"void_item_payment")
        if cached:return cached
        manager=authorize_manager(conn,user,data.manager_username,data.manager_password)
        payment=conn.execute("SELECT * FROM payments WHERE id=?",(payment_id,)).fetchone()
        if not payment: raise HTTPException(404,"Payment not found")
        if payment["voided"]: raise HTTPException(409,"This payment has already been corrected")
        order=conn.execute("SELECT * FROM orders WHERE id=?",(payment["order_id"],)).fetchone()
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(order["table_id"],)).fetchone()
        if order["status"]=="closed" and table["current_order_id"] not in (None,order["id"]):
            raise HTTPException(409,"This table already has a newer active order")
        now=utcnow()
        conn.execute("UPDATE payments SET voided=1,voided_at=?,voided_by=?,void_reason=? WHERE id=?",(now,manager["id"],data.reason.strip(),payment_id))
        if payment["split_id"]:
            conn.execute("UPDATE bill_splits SET paid=0,payment_method=NULL WHERE id=?",(payment["split_id"],))
        active_count=conn.execute("SELECT COUNT(*) FROM payments WHERE order_id=? AND voided=0",(order["id"],)).fetchone()[0]
        conn.execute("UPDATE orders SET status='open',payment_status=?,payment_method=NULL,closed_at=NULL,version=version+1 WHERE id=?",("partial" if active_count else "unpaid",order["id"]))
        conn.execute("UPDATE restaurant_tables SET status='waiting_payment',current_order_id=?,last_order_id=?,guest_count=CASE WHEN guest_count<1 THEN 1 ELSE guest_count END,opened_by=?,opened_at=COALESCE(opened_at,?),version=version+1 WHERE id=?",
                     (order["id"],order["id"],order["waiter_id"],order["opened_at"],order["table_id"]))
        audit(conn,user["id"],"void_item_payment","order",order["id"],f"payment={payment_id}; reason={data.reason.strip()}; approved_by={manager['id']}")
        result={"ok":True,"order_id":order["id"],"table_id":order["table_id"]};idempotent_store(conn,data.request_id,user["id"],"void_item_payment",result)
    await sockets.broadcast("payment_corrected",{"order_id":order["id"],"table_id":order["table_id"],"payment_id":payment_id})
    return result

@app.post("/api/tables/{table_id}/reopen")
async def reopen_table(table_id:int,data:ProtectedActionIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"reopen_table")
        if cached:return cached
        manager=authorize_manager(conn,user,data.manager_username,data.manager_password)
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(table_id,)).fetchone()
        if not table or not table["last_order_id"] or table["current_order_id"]: raise HTTPException(409,"No recently closed order is available")
        require_version(table["version"],data.expected_version)
        oid=table["last_order_id"]
        order=conn.execute("SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
        if not order or order["status"] not in ("closed","closed_without_payment"): raise HTTPException(409,"Last order cannot be reopened")
        now=utcnow()
        conn.execute("UPDATE payments SET voided=1,voided_at=?,voided_by=?,void_reason=? WHERE order_id=? AND voided=0",(now,manager["id"],data.reason.strip(),oid))
        conn.execute("UPDATE bill_splits SET paid=0,payment_method=NULL WHERE order_id=?",(oid,))
        conn.execute("UPDATE orders SET status='open',payment_status='unpaid',payment_method=NULL,closed_at=NULL,version=version+1 WHERE id=?",(oid,))
        conn.execute("UPDATE restaurant_tables SET status='occupied',current_order_id=?,guest_count=1,opened_by=?,opened_at=?,version=version+1 WHERE id=?",(oid,user["id"],utcnow(),table_id))
        audit(conn,user["id"],"reopen_order","order",oid,f"table={table_id}; reason={data.reason.strip()}; approved_by={manager['id']}")
        result={"ok":True,"order_id":oid};idempotent_store(conn,data.request_id,user["id"],"reopen_table",result)
    await sockets.broadcast("table_reopened",{"table_id":table_id,"order_id":oid})
    return result


@app.post("/api/orders/{order_id}/reopen")
async def reopen_specific_order(order_id:int,data:ProtectedActionIn,request:Request):
    user=current_user(request,("admin",))
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"reopen_specific_order")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
        if not order or order["status"] not in ("closed","closed_without_payment"): raise HTTPException(409,"This order is not closed")
        require_version(order["version"],data.expected_version)
        table=conn.execute("SELECT * FROM restaurant_tables WHERE id=?",(order["table_id"],)).fetchone()
        if not table: raise HTTPException(404,"Table not found")
        if table["current_order_id"]: raise HTTPException(409,"The table currently has another open order")
        now=utcnow()
        conn.execute("UPDATE payments SET voided=1,voided_at=?,voided_by=?,void_reason=? WHERE order_id=? AND voided=0",(now,user["id"],data.reason.strip(),order_id))
        conn.execute("UPDATE bill_splits SET paid=0,payment_method=NULL WHERE order_id=?",(order_id,))
        conn.execute("UPDATE orders SET status='open',payment_status='unpaid',payment_method=NULL,closed_at=NULL,version=version+1 WHERE id=?",(order_id,))
        conn.execute("UPDATE restaurant_tables SET status='occupied',current_order_id=?,last_order_id=?,guest_count=1,opened_by=?,opened_at=?,version=version+1 WHERE id=?",
                     (order_id,order_id,user["id"],utcnow(),order["table_id"]))
        audit(conn,user["id"],"reopen_specific_order","order",order_id,f"table={order['table_id']}; reason={data.reason.strip()}; approved_by={user['id']}")
        result={"ok":True,"order_id":order_id};idempotent_store(conn,data.request_id,user["id"],"reopen_specific_order",result)
    await sockets.broadcast("table_reopened",{"table_id":order["table_id"],"order_id":order_id})
    return result

@app.get("/api/admin/overview")
def admin_overview(request:Request):
    current_user(request,("admin",))
    with connect() as conn:
        active=[order_detail(conn,r[0]) for r in conn.execute("""SELECT o.id FROM orders o JOIN restaurant_tables t ON t.id=o.table_id
                    WHERE o.status NOT IN ('closed','closed_without_payment','cancelled','merged') AND t.is_complimentary=0 ORDER BY o.id DESC""").fetchall()]
        users=[dict(r) for r in conn.execute("""SELECT id,username,display_name,
                    CASE WHEN account_type='register' THEN 'register' ELSE role END role,
                    account_type,active,created_at,must_change_password,password_changed_at
                    FROM users WHERE deleted_at IS NULL ORDER BY account_type,role,display_name""").fetchall()]
        closed=[dict(r) for r in conn.execute("""SELECT o.id,o.table_id,o.version,o.status,t.name table_name,u.display_name waiter_name,o.payment_method,o.opened_at,o.closed_at,
                    MAX(0,(SELECT COALESCE(SUM(unit_price_cents*quantity),0) FROM order_items i WHERE i.order_id=o.id AND i.status!='cancelled')-o.discount_cents) total_cents
                    FROM orders o JOIN restaurant_tables t ON t.id=o.table_id JOIN users u ON u.id=o.waiter_id
                    WHERE o.status IN ('closed','closed_without_payment') AND t.is_complimentary=0 ORDER BY o.id DESC LIMIT 100""").fetchall()]
        today_date=datetime.now().astimezone().date();today=today_date.isoformat();week_start_date=today_date-timedelta(days=today_date.weekday());week_start=week_start_date.isoformat()
        day_start_utc,day_end_utc=local_date_utc_bounds(today_date);week_start_utc,_=local_date_utc_bounds(week_start_date)
        daily=conn.execute("""SELECT COALESCE(SUM(amount_cents),0) total,COUNT(DISTINCT order_id) orders FROM payments WHERE voided=0 AND created_at>=? AND created_at<?""",(day_start_utc,day_end_utc)).fetchone()
        weekly=conn.execute("""SELECT COALESCE(SUM(amount_cents),0) total,COUNT(DISTINCT order_id) orders FROM payments
                                WHERE voided=0 AND created_at>=? AND created_at<?""",(week_start_utc,day_end_utc)).fetchone()
        methods=[dict(r) for r in conn.execute("SELECT method,SUM(amount_cents) total_cents FROM payments WHERE voided=0 AND created_at>=? AND created_at<? GROUP BY method",(day_start_utc,day_end_utc)).fetchall()]
        audit_rows=[dict(r) for r in conn.execute("""SELECT a.*,u.display_name user_name FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 150""").fetchall()]
        return {"tables":[table for table in table_summary(conn) if not table.get("is_complimentary")],"active_orders":active,"users":users,"closed_orders":closed,
                "report":{"date":today,"sales_cents":daily["total"],"order_count":daily["orders"],"payment_methods":methods,
                          "week_start":week_start,"week_end":today,"week_sales_cents":weekly["total"],"week_order_count":weekly["orders"]},
                "audit":audit_rows,"menu":menu_data(conn),"system":system_health(request)}

@app.get("/api/admin/report")
def admin_custom_report(request:Request,start:str,end:str):
    current_user(request,("admin",))
    try:
        start_date=datetime.strptime(start,"%Y-%m-%d").date()
        end_date=datetime.strptime(end,"%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(422,"Dates must use YYYY-MM-DD")
    if end_date<start_date:raise HTTPException(422,"End date must be on or after start date")
    if (end_date-start_date).days>366:raise HTTPException(422,"The report range cannot exceed 367 days")
    start_utc,_=local_date_utc_bounds(start_date)
    _,end_utc=local_date_utc_bounds(end_date)
    period_days=(end_date-start_date).days+1
    previous_end=start_date-timedelta(days=1)
    previous_start=previous_end-timedelta(days=period_days-1)
    previous_start_utc,_=local_date_utc_bounds(previous_start)
    _,previous_end_utc=local_date_utc_bounds(previous_end)
    with connect() as conn:
        totals=conn.execute(
            """SELECT COALESCE(SUM(amount_cents),0) total,COUNT(DISTINCT order_id) orders,
                      COALESCE(SUM(tip_cents),0) tips
               FROM payments WHERE voided=0 AND created_at>=? AND created_at<?""",
            (start_utc,end_utc),
        ).fetchone()
        previous=conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) total FROM payments WHERE voided=0 AND created_at>=? AND created_at<?",
            (previous_start_utc,previous_end_utc),
        ).fetchone()
        methods=[dict(record) for record in conn.execute(
            """SELECT method,SUM(amount_cents) total_cents,COUNT(*) payment_count
               FROM payments WHERE voided=0 AND created_at>=? AND created_at<?
               GROUP BY method ORDER BY total_cents DESC""",(start_utc,end_utc)
        ).fetchall()]
        waiters=[dict(record) for record in conn.execute(
            """SELECT u.display_name waiter_name,SUM(p.amount_cents) total_cents,COUNT(DISTINCT p.order_id) order_count
               FROM payments p JOIN orders o ON o.id=p.order_id JOIN users u ON u.id=o.waiter_id
               WHERE p.voided=0 AND p.created_at>=? AND p.created_at<?
               GROUP BY u.id,u.display_name ORDER BY total_cents DESC""",(start_utc,end_utc)
        ).fetchall()]
        products=[dict(record) for record in conn.execute(
            """SELECT i.product_name,SUM(i.quantity) quantity,SUM(i.quantity*i.unit_price_cents) total_cents
               FROM order_items i JOIN orders o ON o.id=i.order_id JOIN restaurant_tables t ON t.id=o.table_id
               WHERE i.status!='cancelled' AND t.is_complimentary=0 AND o.closed_at>=? AND o.closed_at<?
               GROUP BY i.product_name ORDER BY quantity DESC,total_cents DESC LIMIT 20""",(start_utc,end_utc)
        ).fetchall()]
        corrections=conn.execute(
            "SELECT COUNT(*) count,COALESCE(SUM(amount_cents),0) total_cents FROM payments WHERE voided=1 AND voided_at>=? AND voided_at<?",
            (start_utc,end_utc),
        ).fetchone()
        discounts=conn.execute(
            "SELECT COALESCE(SUM(discount_cents),0) total_cents FROM orders WHERE closed_at>=? AND closed_at<?",
            (start_utc,end_utc),
        ).fetchone()
        complimentary=conn.execute(
            """SELECT COALESCE(SUM(i.quantity),0) quantity
               FROM order_items i JOIN orders o ON o.id=i.order_id JOIN restaurant_tables t ON t.id=o.table_id
               WHERE i.status!='cancelled' AND t.is_complimentary=1 AND o.closed_at>=? AND o.closed_at<?""",
            (start_utc,end_utc),
        ).fetchone()
    total=int(totals["total"]);previous_total=int(previous["total"])
    change_percent=None if previous_total==0 else round((total-previous_total)*100/previous_total,1)
    return {
        "start":start,"end":end,"sales_cents":total,"order_count":int(totals["orders"]),
        "average_cents":round(total/max(1,int(totals["orders"]))),"tips_cents":int(totals["tips"]),
        "previous_sales_cents":previous_total,"change_percent":change_percent,
        "payment_methods":methods,"waiters":waiters,"products":products,
        "corrections_count":int(corrections["count"]),"corrections_cents":int(corrections["total_cents"]),
        "discounts_cents":int(discounts["total_cents"]),"complimentary_quantity":int(complimentary["quantity"]),
    }

@app.post("/api/admin/users")
async def create_user(data:UserCreateIn,request:Request):
    admin=current_user(request,("admin",))
    validate_password(data.password, data.role)
    try:
        with transaction() as conn:
            cur=conn.execute("INSERT INTO users(username,display_name,role,password_hash,created_at) VALUES(?,?,?,?,?)",(data.username.strip(),data.display_name.strip(),data.role,hash_password(data.password),utcnow()))
            audit(conn,admin["id"],"create_user","user",cur.lastrowid,data.username)
    except sqlite3.IntegrityError: raise HTTPException(409,"Username already exists")
    await sockets.broadcast("staff_changed",{})
    return {"ok":True}

@app.patch("/api/admin/users/{user_id}")
async def update_user(user_id:int,data:UserUpdateIn,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        user=conn.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL",(user_id,)).fetchone()
        if not user: raise HTTPException(404,"User not found")
        display=data.display_name if data.display_name is not None else user["display_name"]
        active=int(data.active) if data.active is not None else user["active"]
        if not active and user_id==admin["id"]:
            raise HTTPException(409,"You cannot disable the administrator account you are currently using")
        if not active and user["role"]=="admin":
            active_admins=conn.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1 AND deleted_at IS NULL AND id<>?",(user_id,)).fetchone()[0]
            if not active_admins: raise HTTPException(409,"At least one active administrator is required")
        if data.password:
            validate_password(data.password, user["role"])
        password_hash=hash_password(data.password) if data.password else user["password_hash"]
        must_change = 0 if data.password else user["must_change_password"]
        conn.execute("UPDATE users SET display_name=?,active=?,password_hash=?,must_change_password=?,password_changed_at=CASE WHEN ? THEN ? ELSE password_changed_at END WHERE id=?",(display,active,password_hash,must_change,int(bool(data.password)),utcnow(),user_id))
        if not active or data.password:
            conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (utcnow(), user_id))
        audit(conn,admin["id"],"update_user","user",user_id,f"active={active}; password_changed={bool(data.password)}")
    await sockets.broadcast("staff_changed",{})
    return {"ok":True}


@app.delete("/api/admin/users/{user_id}")
async def delete_user(user_id: int, data: DeleteUserIn, request: Request):
    """Remove a waiter/server from operational use while preserving historical order records."""
    admin = current_user(request, ("admin",))
    if user_id == admin["id"]:
        raise HTTPException(409, "You cannot delete the account you are currently using")
    with transaction() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (user_id,)).fetchone()
        if not user:
            raise HTTPException(404, "User not found")
        active_orders = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE waiter_id=? AND status NOT IN ('closed','closed_without_payment','cancelled','merged')",
            (user_id,),
        ).fetchone()[0]
        if active_orders:
            raise HTTPException(409, "This server still has active tables/orders. Transfer or close them before deleting the profile.")
        if user["role"] != "waiter" or user["account_type"] == "register":
            raise HTTPException(409, "Only waiter/server profiles can be deleted from this control")
        conn.execute(
            "UPDATE users SET active=0,deleted_at=? WHERE id=?",
            (utcnow(), user_id),
        )
        conn.execute(
            "UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
            (utcnow(), user_id),
        )
        audit(
            conn, admin["id"], "delete_user", "user", user_id,
            f"username={user['username']}; display_name={user['display_name']}; role={user['role']}; reason={data.reason.strip()}",
        )
    await sockets.broadcast("staff_changed", {"deleted_user_id": user_id})
    return {"ok": True, "deleted_user_id": user_id}


@app.post("/api/admin/categories")
async def create_category(data:CategoryCreateIn,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        cur=conn.execute("INSERT INTO categories(section_name,name,slug,image,section_order,sort_order) VALUES(?,?,?,?,?,?)",(data.section_name,data.name,data.slug,data.image,data.section_order,data.sort_order))
        audit(conn,admin["id"],"create_category","category",cur.lastrowid,data.name)
    await sockets.broadcast("menu_changed",{})
    return {"ok":True,"id":cur.lastrowid}

@app.post("/api/admin/products")
async def create_product(data:ProductCreateIn,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        cat=conn.execute("SELECT * FROM categories WHERE id=?",(data.category_id,)).fetchone()
        if not cat: raise HTTPException(404,"Category not found")
        cur=conn.execute("INSERT INTO products(category_id,name,description,price_cents,image,available,sort_order,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (data.category_id,data.name,data.description,data.price_cents,cat["image"],int(data.available),999,utcnow(),utcnow()))
        audit(conn,admin["id"],"create_product","product",cur.lastrowid,data.name)
    await sockets.broadcast("menu_changed",{})
    return {"ok":True,"id":cur.lastrowid}

@app.patch("/api/admin/products/{product_id}")
async def update_product(product_id:int,data:ProductUpdateIn,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        p=conn.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone()
        if not p: raise HTTPException(404,"Product not found")
        values={"name":data.name if data.name is not None else p["name"],"description":data.description if data.description is not None else p["description"],
                "price_cents":data.price_cents if data.price_cents is not None else p["price_cents"],"available":int(data.available) if data.available is not None else p["available"],
                "category_id":data.category_id if data.category_id is not None else p["category_id"]}
        if not conn.execute("SELECT 1 FROM categories WHERE id=?",(values["category_id"],)).fetchone():
            raise HTTPException(404,"Category not found")
        conn.execute("UPDATE products SET name=?,description=?,price_cents=?,available=?,category_id=?,updated_at=? WHERE id=?",
                     (values["name"],values["description"],values["price_cents"],values["available"],values["category_id"],utcnow(),product_id))
        audit(conn,admin["id"],"update_product","product",product_id,json.dumps(values,ensure_ascii=False))
    await sockets.broadcast("menu_changed",{})
    return {"ok":True}


@app.post("/api/admin/products/{product_id}/modifier-groups")
async def create_modifier_group(product_id:int,data:ModifierGroupCreateIn,request:Request):
    admin=current_user(request,("admin",))
    if data.min_select > data.max_select: raise HTTPException(422,"min_select cannot exceed max_select")
    if not data.options: raise HTTPException(422,"Add at least one modifier option")
    if data.max_select > len(data.options) or data.min_select > len(data.options):
        raise HTTPException(422,"Selection limits cannot exceed the number of options")
    with transaction() as conn:
        product=conn.execute("SELECT * FROM products WHERE id=?",(product_id,)).fetchone()
        if not product: raise HTTPException(404,"Product not found")
        cur=conn.execute("INSERT INTO modifier_groups(product_id,name,required,min_select,max_select) VALUES(?,?,?,?,?)",
                         (product_id,data.name,int(data.required),data.min_select,data.max_select))
        group_id=cur.lastrowid
        for option in data.options:
            conn.execute("INSERT INTO modifier_options(group_id,name,price_cents) VALUES(?,?,?)",(group_id,option.name,option.price_cents))
        audit(conn,admin["id"],"create_modifier_group","product",product_id,f"group={data.name}")
    await sockets.broadcast("menu_changed",{})
    return {"ok":True,"id":group_id}

@app.patch("/api/admin/modifier-options/{option_id}")
async def update_modifier_option(option_id:int,data:ModifierOptionUpdateIn,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        option=conn.execute("SELECT mo.*,mg.product_id FROM modifier_options mo JOIN modifier_groups mg ON mg.id=mo.group_id WHERE mo.id=?",(option_id,)).fetchone()
        if not option: raise HTTPException(404,"Modifier option not found")
        name=data.name if data.name is not None else option["name"]
        price=data.price_cents if data.price_cents is not None else option["price_cents"]
        available=int(data.available) if data.available is not None else option["available"]
        conn.execute("UPDATE modifier_options SET name=?,price_cents=?,available=? WHERE id=?",(name,price,available,option_id))
        audit(conn,admin["id"],"update_modifier_option","product",option["product_id"],f"option={option_id}")
    await sockets.broadcast("menu_changed",{})
    return {"ok":True}

@app.delete("/api/admin/modifier-groups/{group_id}")
async def delete_modifier_group(group_id:int,request:Request):
    admin=current_user(request,("admin",))
    with transaction() as conn:
        group=conn.execute("SELECT * FROM modifier_groups WHERE id=?",(group_id,)).fetchone()
        if not group: raise HTTPException(404,"Modifier group not found")
        conn.execute("DELETE FROM modifier_groups WHERE id=?",(group_id,))
        audit(conn,admin["id"],"delete_modifier_group","product",group["product_id"],f"group={group_id}")
    await sockets.broadcast("menu_changed",{})
    return {"ok":True}

@app.post("/api/orders/{order_id}/splits/{split_id}/pay")
async def pay_split(order_id:int,split_id:int,data:SplitPaymentIn,request:Request):
    user=current_user(request)
    with transaction() as conn:
        cached=idempotent_get(conn,data.request_id,user["id"],"pay_split")
        if cached:return cached
        order=conn.execute("SELECT * FROM orders WHERE id=? AND status NOT IN ('closed','closed_without_payment','cancelled','merged')",(order_id,)).fetchone()
        split=conn.execute("SELECT * FROM bill_splits WHERE id=? AND order_id=?",(split_id,order_id)).fetchone()
        if not order or not split: raise HTTPException(404,"Active split not found")
        require_version(order["version"],data.expected_version)
        if split["paid"]: raise HTTPException(409,"This split has already been paid")
        kinds=active_payment_kinds(conn,order_id)
        if kinds-{"split"}: raise HTTPException(409,"This bill already uses another payment method")
        created_at=utcnow()
        cursor=conn.execute("INSERT INTO payments(order_id,amount_cents,method,created_by,request_id,created_at,payment_kind,split_id) VALUES(?,?,?,?,?,?,'split',?)",
                     (order_id,split["amount_cents"],data.method,user["id"],data.request_id,created_at,split_id))
        payment_id=int(cursor.lastrowid);receipt_number=f"PAY-{created_at[:10].replace('-','')}-{payment_id:06d}"
        conn.execute("UPDATE payments SET receipt_number=? WHERE id=?",(receipt_number,payment_id))
        conn.execute("UPDATE bill_splits SET paid=1,payment_method=? WHERE id=?",(data.method,split_id))
        conn.execute("UPDATE orders SET payment_status='partial',version=version+1 WHERE id=?",(order_id,))
        unpaid=conn.execute("SELECT COUNT(*) FROM bill_splits WHERE order_id=? AND paid=0",(order_id,)).fetchone()[0]
        closed=False
        if unpaid==0:
            totals=order_totals(conn,order_id)
            if totals["balance_cents"]==0:
                methods=[r[0] for r in conn.execute("SELECT DISTINCT method FROM payments WHERE order_id=? AND voided=0",(order_id,)).fetchall()]
                overall_method=methods[0] if len(methods)==1 else "mixed"
                conn.execute("UPDATE orders SET status='closed',payment_status='paid',payment_method=?,closed_at=? WHERE id=?",(overall_method,utcnow(),order_id))
                conn.execute("UPDATE restaurant_tables SET status='closed',guest_count=0,current_order_id=NULL,last_order_id=?,opened_by=NULL,opened_at=NULL,version=version+1 WHERE id=?",(order_id,order["table_id"]))
                closed=True
        audit(conn,user["id"],"pay_split","order",order_id,f"split={split_id}; method={data.method}; amount={split['amount_cents']}")
        result={"ok":True,"closed":closed,"payment_id":payment_id,"receipt_number":receipt_number,"receipt_url":f"/payment-receipt/{payment_id}"};idempotent_store(conn,data.request_id,user["id"],"pay_split",result)
    await sockets.broadcast("split_paid",{"order_id":order_id,"split_id":split_id,"closed":closed})
    return result


def _support_value(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r", " ").replace("\n", " ").replace("\t", "    ")


def create_support_logs_report(request: Request | None = None) -> str:
    """Create a readable diagnostic bundle without passwords, secret keys or session tokens."""
    generated = datetime.now().astimezone().isoformat(timespec="seconds")
    version_path = BASE_DIR / "VERSION.txt"
    version = version_path.read_text(encoding="utf-8").strip() if version_path.exists() else "unknown"
    health = system_health(request)
    lines: list[str] = [
        "MORE THAN A KIOSK — RESTAURANT PDA SUPPORT LOG EXPORT",
        "=" * 72,
        f"Generated: {generated}",
        f"Application version: {version}",
        "Purpose: Give this file to technical support when the PDA system has a problem.",
        "Privacy: Passwords, password hashes, session tokens, secret keys and HTTPS private keys are NOT exported.",
        "The file can still contain staff names, order/table references, IP addresses and error details.",
        "",
        "[HOW TO USE THIS REPORT]",
        "1. Tell support what you were doing and the approximate time the problem happened.",
        "2. Send this complete TXT file without editing it.",
        "3. Keep the database backup separate; this report does not contain the restaurant database.",
        "",
        "[SYSTEM SUMMARY]",
        f"Operating system: {platform.platform()}",
        f"Python: {sys.version.split()[0]}",
        f"Server uptime seconds: {health['uptime_seconds']}",
        f"Server status: {health['status']}",
        f"Local IP addresses: {', '.join(health['local_ips']) or 'none detected'}",
        f"HTTPS active: {health['https_active']}",
        f"HTTPS configured: {health['https_ready']}",
        f"Database path: {DB_PATH}",
        f"Database size bytes: {health['database_size_bytes']}",
        f"WAL size bytes: {health['wal_size_bytes']}",
        f"Disk free bytes: {health['disk_free_bytes']}",
        f"Active sessions: {health['active_sessions']}",
        f"Failed logins in last 24 hours: {health['failed_logins_24h']}",
        "",
        "[DATABASE INTEGRITY]",
        f"Healthy: {health['database']['ok']}",
        f"SQLite quick_check: {health['database']['quick_check']}",
        f"Foreign-key errors: {health['database']['foreign_key_errors']}",
        f"Check duration ms: {health['database']['duration_ms']}",
        "",
    ]

    with connect() as conn:
        counts = {
            "users": conn.execute("SELECT COUNT(*) FROM users WHERE deleted_at IS NULL").fetchone()[0],
            "deleted_users": conn.execute("SELECT COUNT(*) FROM users WHERE deleted_at IS NOT NULL").fetchone()[0],
            "tables": conn.execute("SELECT COUNT(*) FROM restaurant_tables").fetchone()[0],
            "orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
            "open_orders": conn.execute("SELECT COUNT(*) FROM orders WHERE status NOT IN ('closed','closed_without_payment','cancelled','merged')").fetchone()[0],
            "order_items": conn.execute("SELECT COUNT(*) FROM order_items").fetchone()[0],
            "payments": conn.execute("SELECT COUNT(*) FROM payments WHERE voided=0").fetchone()[0],
        }
        lines.extend(["[DATABASE RECORD COUNTS]"] + [f"{name}: {value}" for name, value in counts.items()] + [""])

        maintenance = conn.execute(
            """SELECT m.id,m.event_type,m.status,m.details,m.created_at,u.display_name AS created_by_name
               FROM maintenance_events m LEFT JOIN users u ON u.id=m.created_by ORDER BY m.id"""
        ).fetchall()
        lines.extend(["[MAINTENANCE EVENTS]", "id | time | type | status | created by | details"])
        if maintenance:
            lines.extend(
                f"{m['id']} | {_support_value(m['created_at'])} | {_support_value(m['event_type'])} | "
                f"{_support_value(m['status'])} | {_support_value(m['created_by_name'] or 'System')} | {_support_value(m['details'])}"
                for m in maintenance
            )
        else:
            lines.append("No maintenance events recorded.")
        lines.append("")

        backups = conn.execute(
            "SELECT id,filename,reason,status,size_bytes,created_at,details FROM backup_records ORDER BY id"
        ).fetchall()
        lines.extend(["[BACKUP HISTORY]", "id | time | filename | reason | status | bytes | details"])
        if backups:
            lines.extend(
                f"{b['id']} | {_support_value(b['created_at'])} | {_support_value(b['filename'])} | "
                f"{_support_value(b['reason'])} | {_support_value(b['status'])} | {b['size_bytes']} | {_support_value(b['details'])}"
                for b in backups
            )
        else:
            lines.append("No backup records found.")
        lines.append("")

        attempts = conn.execute(
            "SELECT id,username,ip_address,success,created_at FROM login_attempts ORDER BY id"
        ).fetchall()
        lines.extend(["[LOGIN ATTEMPTS]", "id | time | username | IP | result"])
        if attempts:
            lines.extend(
                f"{a['id']} | {_support_value(a['created_at'])} | {_support_value(a['username'])} | "
                f"{_support_value(a['ip_address'])} | {'SUCCESS' if a['success'] else 'FAILED'}"
                for a in attempts
            )
        else:
            lines.append("No login attempts currently retained.")
        lines.append("")

        audit_rows = conn.execute(
            """SELECT a.id,a.created_at,a.action,a.entity_type,a.entity_id,a.details,
                      u.display_name AS user_name,u.username
               FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id"""
        ).fetchall()
        lines.extend(["[DATABASE AUDIT LOG]", "id | time | user | username | action | entity | details"])
        if audit_rows:
            lines.extend(
                f"{a['id']} | {_support_value(a['created_at'])} | {_support_value(a['user_name'] or 'System')} | "
                f"{_support_value(a['username'])} | {_support_value(a['action'])} | "
                f"{_support_value(a['entity_type'])}:{_support_value(a['entity_id'])} | {_support_value(a['details'])}"
                for a in audit_rows
            )
        else:
            lines.append("No audit entries found.")
        lines.append("")

    current_log = LOG_DIR / "restaurant-pda.log"
    rotated = sorted(
        [p for p in LOG_DIR.glob("restaurant-pda.log.*") if p.name.rsplit(".", 1)[-1].isdigit()],
        key=lambda p: int(p.name.rsplit(".", 1)[-1]),
        reverse=True,
    )
    log_files = rotated + ([current_log] if current_log.exists() else [])
    lines.append("[APPLICATION LOG FILES — OLDEST TO NEWEST]")
    if not log_files:
        lines.append("No application log files found.")
    for log_file in log_files:
        lines.extend(["", f"----- BEGIN {log_file.name} -----"])
        try:
            content = log_file.read_text(encoding="utf-8", errors="replace")
            lines.append(content.rstrip() or "(empty log file)")
        except Exception as exc:
            lines.append(f"Could not read this log file: {exc}")
        lines.append(f"----- END {log_file.name} -----")

    lines.extend(["", "=" * 72, "END OF SUPPORT LOG EXPORT", ""])
    return "\n".join(lines)


@app.get("/api/admin/exports/orders.xlsx")
def export_all_orders_excel(request: Request):
    admin = current_user(request, ("admin",))
    with transaction() as conn:
        workbook_bytes, order_count = create_orders_excel(conn)
        audit(conn, admin["id"], "export_orders_excel", "system", None, f"orders={order_count}")
    filename = f"more-than-a-kiosk-orders-{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}.xlsx"
    return Response(
        content=workbook_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/admin/system/logs.txt")
def export_support_logs(request: Request):
    admin = current_user(request, ("admin",))
    with transaction() as conn:
        audit(conn, admin["id"], "export_support_logs", "system", None, "txt diagnostic export")
    report = create_support_logs_report(request)
    filename = f"more-than-a-kiosk-support-logs-{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}.txt"
    return Response(
        content=("\ufeff" + report).encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/admin/system/health")
def admin_system_health(request: Request):
    admin = current_user(request, ("admin",))
    result = system_health(request)
    with transaction() as conn:
        audit(conn, admin["id"], "view_system_health", "system", None, "")
    return result

@app.get("/api/admin/printers")
def admin_printers(request: Request):
    current_user(request,("admin",))
    with connect() as conn:
        selected=conn.execute("SELECT value FROM settings WHERE key='printer_name'").fetchone()
    return {"printers":windows_printers(),"selected":selected[0] if selected else ""}

@app.post("/api/admin/printer")
def admin_select_printer(data:PrinterSettingIn,request:Request):
    admin=current_user(request,("admin",));printer_name=data.printer_name.strip()
    available={printer["name"] for printer in windows_printers()}
    if printer_name and printer_name not in available:raise HTTPException(422,"Select a printer currently installed in Windows")
    if printer_name and is_virtual_pdf_printer(printer_name):
        raise HTTPException(422,"Microsoft Print to PDF is not a thermal printer. Use Download PDF test instead.")
    with transaction() as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES('printer_name',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(printer_name,))
        audit(conn,admin["id"],"select_printer","system",None,f"printer={printer_name or 'disabled'}")
    return {"ok":True,"selected":printer_name}

@app.post("/api/admin/printer/test")
async def admin_test_printer(request:Request):
    admin=current_user(request,("admin",))
    with connect() as conn:
        selected=conn.execute("SELECT value FROM settings WHERE key='printer_name'").fetchone();printer_name=str(selected[0]).strip() if selected else ""
        restaurant=conn.execute("SELECT value FROM settings WHERE key='restaurant_name'").fetchone()
    if not printer_name:raise HTTPException(409,"Select and save a printer first")
    if is_virtual_pdf_printer(printer_name):
        raise HTTPException(409,"This is a virtual PDF printer. Use Download PDF test instead.")
    ticket=f"{(restaurant[0] if restaurant else 'Restaurant PDA').center(42)}\n{'PRINTER TEST'.center(42)}\n{'-'*42}\nPrinter: {printer_name}\nTime: {utcnow()}\n{'-'*42}\nPDA printer is ready."
    try:await asyncio.to_thread(_raw_print,printer_name,ticket,"PDA printer test")
    except Exception as exc:raise HTTPException(500,f"Printer test failed: {str(exc)[:180]}")
    with transaction() as conn:audit(conn,admin["id"],"test_printer","system",None,f"printer={printer_name}")
    return {"ok":True,"printer":printer_name}


@app.post("/api/admin/printer/test-pdf")
def admin_test_printer_pdf(request:Request):
    admin=current_user(request,("admin",))
    with connect() as conn:
        restaurant=conn.execute("SELECT value FROM settings WHERE key='restaurant_name'").fetchone()
    ticket=f"{(restaurant[0] if restaurant else 'Restaurant PDA').center(42)}\n{'PDF PRINTER TEST'.center(42)}\n{'-'*42}\nTime: {utcnow()}\n{'-'*42}\nThis PDF is valid and ready to open."
    pdf=_ticket_pdf(ticket)
    with transaction() as conn:audit(conn,admin["id"],"download_printer_test_pdf","system",None,"valid PDF preview")
    return Response(content=pdf,media_type="application/pdf",headers={"Content-Disposition":'attachment; filename="pda-printer-test.pdf"',"Content-Length":str(len(pdf))})


@app.post("/api/admin/system/backup")
async def admin_create_backup(request: Request):
    admin = current_user(request, ("admin",))
    try:
        result = create_database_backup("manual", admin["id"])
    except Exception as exc:
        raise HTTPException(500, f"Backup failed: {exc}") from exc
    await sockets.broadcast("maintenance_changed", {"type": "backup"})
    return result


@app.post("/api/admin/system/integrity-check")
async def admin_integrity_check(request: Request):
    admin = current_user(request, ("admin",))
    result = database_integrity()
    set_integrity_cache(result)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO maintenance_events(event_type,status,details,created_by,created_at) VALUES('integrity',?,?,?,?)",
            ("success" if result["ok"] else "failed", json.dumps(result), admin["id"], utcnow()),
        )
        audit(conn, admin["id"], "integrity_check", "system", None, json.dumps(result))
    await sockets.broadcast("maintenance_changed", {"type": "integrity"})
    return result


@app.post("/api/admin/system/restore")
async def admin_restore_backup(data: RestoreIn, request: Request, response: Response):
    admin = current_user(request, ("admin",))
    full = row("SELECT password_hash FROM users WHERE id=?", (admin["id"],))
    if not full or not verify_password(data.admin_password, full["password_hash"]):
        with transaction() as conn:
            audit(conn, admin["id"], "restore_denied", "system", None, f"filename={data.filename}")
        raise HTTPException(401, "Administrator password is incorrect")
    result = restore_database_backup(data.filename, admin["id"])
    response.delete_cookie(COOKIE_NAME, path="/")
    await sockets.broadcast("system_restored", {})
    return result


@app.post("/api/admin/system/revoke-sessions")
async def admin_revoke_sessions(request: Request):
    admin = current_user(request, ("admin",))
    current_digest = token_hash(request.cookies.get(COOKIE_NAME, ""))
    with transaction() as conn:
        changed = conn.execute("UPDATE sessions SET revoked_at=? WHERE revoked_at IS NULL AND token_hash<>?", (utcnow(), current_digest)).rowcount
        audit(conn, admin["id"], "revoke_other_sessions", "system", None, f"count={changed}")
    await sockets.broadcast("sessions_revoked", {"count": changed})
    return {"ok": True, "revoked": changed}

@app.get("/receipt/{order_id}", response_class=HTMLResponse)
def receipt(order_id: int, request: Request, print: int = 0):
    user = page_user(request, ("waiter", "admin"))
    if not user:
        return RedirectResponse("/login")

    with transaction() as conn:
        existing = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not existing:
            raise HTTPException(404, "Order not found")
        if not existing["receipt_number"]:
            opened_date = str(existing["opened_at"] or utcnow())[:10].replace("-", "")
            receipt_number = f"MTK-{opened_date}-{order_id:06d}"
            issued_at = utcnow()
            conn.execute(
                "UPDATE orders SET receipt_number=?,receipt_issued_at=? WHERE id=?",
                (receipt_number, issued_at, order_id),
            )
            audit(conn, user["id"], "issue_receipt", "order", order_id, receipt_number)
        order = order_detail(conn, order_id)
        settings = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM settings").fetchall()}

    response = templates.TemplateResponse(
        "receipt.html",
        {
            "request": request,
            "order": order,
            "money": money,
            "auto_print": bool(print),
            "restaurant": {
                "name": settings.get("restaurant_name", "More Than a Kiosk"),
                "address": settings.get("restaurant_address", "Ποσειδώνος 13, Χαλκούτσι, Αττική"),
                "phone": settings.get("restaurant_phone", "22950 71211"),
                "vat_number": settings.get("restaurant_vat_number", ""),
                "footer": settings.get("receipt_footer", "Ευχαριστούμε πολύ!"),
            },
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response

@app.get("/payment-receipt/{payment_id}", response_class=HTMLResponse)
def payment_receipt(payment_id: int, request: Request, print: int = 0):
    user = page_user(request, ("waiter", "admin", "register"))
    if not user:
        return RedirectResponse("/login")
    with connect() as conn:
        payment = conn.execute(
            """SELECT p.*,o.table_id,t.name table_name,waiter.display_name waiter_name,
                      collector.display_name collected_by_name
                 FROM payments p JOIN orders o ON o.id=p.order_id
                 JOIN restaurant_tables t ON t.id=o.table_id
                 JOIN users waiter ON waiter.id=o.waiter_id
                 JOIN users collector ON collector.id=p.created_by WHERE p.id=?""",
            (payment_id,),
        ).fetchone()
        if not payment: raise HTTPException(404,"Payment receipt not found")
        payment=dict(payment)
        payment["items"]=[dict(line) for line in conn.execute(
            """SELECT pi.quantity,pi.unit_price_cents,pi.amount_cents,i.product_name,i.notes,i.seat_number
                 FROM payment_items pi JOIN order_items i ON i.id=pi.order_item_id
                WHERE pi.payment_id=? ORDER BY pi.id""",(payment_id,)
        ).fetchall()]
        settings={record["key"]:record["value"] for record in conn.execute("SELECT key,value FROM settings").fetchall()}
    response=templates.TemplateResponse("payment_receipt.html",{
        "request":request,"payment":payment,"money":money,"auto_print":bool(print),
        "restaurant":{"name":settings.get("restaurant_name","More Than a Kiosk"),
                      "address":settings.get("restaurant_address",""),"phone":settings.get("restaurant_phone",""),
                      "footer":settings.get("receipt_footer","Thank you!")},
    })
    response.headers["Cache-Control"]="no-store"
    return response

@app.websocket("/ws")
async def websocket_endpoint(ws:WebSocket):
    user=get_user_by_token(ws.cookies.get(COOKIE_NAME))
    if not user:
        await ws.close(code=4401);return
    await sockets.connect(ws)
    try:
        await ws.send_json({"event":"connected","data":{"user":user},"at":utcnow()})
        while True:
            message=await ws.receive_text()
            if message=="ping": await ws.send_text("pong")
    except WebSocketDisconnect: sockets.disconnect(ws)
    except Exception: sockets.disconnect(ws)


def get_local_ips() -> list[str]:
    candidates: set[str] = set()
    try:
        sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255",1))
        candidates.add(sock.getsockname()[0])
        sock.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET):
            candidates.add(info[4][0])
    except Exception:
        pass
    valid=[]
    for ip in sorted(candidates):
        if ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
            continue
        valid.append(ip)
    return valid or ["127.0.0.1"]

if __name__ == "__main__":
    ips=get_local_ips()
    cert_file = CERT_DIR / "server.crt"
    key_file = CERT_DIR / "server.key"
    https_enabled = cert_file.exists() and key_file.exists() and os.getenv("PDA_FORCE_HTTP", "0") != "1"
    port = int(os.getenv("PDA_PORT", "8443" if https_enabled else "8000"))
    scheme = "https" if https_enabled else "http"
    print("\n"+"="*74)
    print(" More Than a Kiosk — Restaurant PDA · Secure Maintenance Edition")
    print(f" Main computer:  {scheme}://127.0.0.1:{port}/admin")
    for index,ip in enumerate(ips):
        label=" Waiter phones: " if index==0 else "                "
        print(f"{label}{scheme}://{ip}:{port}")
    print(f" Health panel:   {scheme}://127.0.0.1:{port}/admin -> Security & Maintenance")
    if ENABLE_DOCS:
        print(f" API docs:       {scheme}://127.0.0.1:{port}/api/docs")
    else:
        print(" API docs:       disabled (set PDA_ENABLE_DOCS=1 to enable)")
    print(" Automatic daily backup hour:", f"{BACKUP_HOUR:02d}:00")
    print(" Session security:", f"{SESSION_HOURS}h maximum / {SESSION_IDLE_MINUTES}m idle")
    print(" Use the address belonging to the restaurant Wi-Fi/Ethernet network.")
    print(" No router port forwarding is configured or required.")
    print("="*74+"\n")
    kwargs = {"host":"0.0.0.0","port":port,"log_level":"info","proxy_headers":False}
    if https_enabled:
        kwargs.update({"ssl_certfile":str(cert_file),"ssl_keyfile":str(key_file)})
    uvicorn.run(app, **kwargs)
