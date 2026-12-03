"""
Database layer for MaCool Bot - Materials management for electrical contracting jobs.
Uses standard sqlite3 (more reliable on Railway than aiosqlite).
"""

import sqlite3
import os
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from pathlib import Path
from contextlib import contextmanager

# Use /tmp on Railway so the database is writable
DB_PATH = os.getenv("DB_PATH", "/tmp/macool.db")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            role TEXT DEFAULT 'user',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            status TEXT DEFAULT 'active',
            created_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (created_by) REFERENCES users(telegram_id)
        );

        CREATE TABLE IF NOT EXISTS materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity_needed REAL DEFAULT 0,
            unit TEXT DEFAULT 'pcs',
            quantity_ordered REAL DEFAULT 0,
            quantity_received REAL DEFAULT 0,
            date_ordered TEXT,
            date_received TEXT,
            notes TEXT DEFAULT '',
            added_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
            FOREIGN KEY (added_by) REFERENCES users(telegram_id)
        );

        CREATE INDEX IF NOT EXISTS idx_materials_job ON materials(job_id);
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

        CREATE TABLE IF NOT EXISTS job_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            file_type TEXT NOT NULL,
            telegram_file_id TEXT NOT NULL,
            file_unique_id TEXT,
            caption TEXT DEFAULT '',
            mime_type TEXT,
            file_size INTEGER,
            added_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
            FOREIGN KEY (added_by) REFERENCES users(telegram_id)
        );

        CREATE INDEX IF NOT EXISTS idx_job_files_job ON job_files(job_id);
        CREATE INDEX IF NOT EXISTS idx_job_files_created ON job_files(created_at);
        """)


# ---------- Users ----------

def upsert_user(telegram_id: int, username: str = None, first_name: str = None, role: str = "user"):
    with get_db() as db:
        db.execute("""
            INSERT INTO users (telegram_id, username, first_name, role, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name)
        """, (telegram_id, username, first_name, role, utcnow()))


def get_user(telegram_id: int) -> Optional[Dict]:
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
        return dict(row) if row else None


def is_allowed(telegram_id: int) -> bool:
    with get_db() as db:
        count = db.execute("SELECT COUNT(*) as cnt FROM users").fetchone()["cnt"]
        if count == 0:
            return True
        row = db.execute("SELECT telegram_id FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
        return row is not None


def get_admins() -> List[Dict]:
    with get_db() as db:
        rows = db.execute("SELECT * FROM users WHERE role = 'admin'").fetchall()
        return [dict(r) for r in rows]


def list_users() -> List[Dict]:
    with get_db() as db:
        rows = db.execute("SELECT telegram_id, username, first_name, role, created_at FROM users ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]


def remove_user(telegram_id: int) -> bool:
    with get_db() as db:
        cursor = db.execute("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))
        return cursor.rowcount > 0


def is_admin(telegram_id: int) -> bool:
    user = get_user(telegram_id)
    return user is not None and user.get("role") == "admin"


def set_user_role(telegram_id: int, role: str):
    with get_db() as db:
        db.execute("UPDATE users SET role = ? WHERE telegram_id = ?", (role, telegram_id))


# ---------- Jobs ----------

def create_job(name: str, description: str = "", created_by: int = None) -> int:
    now = utcnow()
    with get_db() as db:
        cursor = db.execute("""
            INSERT INTO jobs (name, description, status, created_by, created_at, updated_at)
            VALUES (?, ?, 'active', ?, ?, ?)
        """, (name.strip(), description.strip(), created_by, now, now))
        return cursor.lastrowid


def get_job(job_id: int) -> Optional[Dict]:
    with get_db() as db:
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(status: str = "active", limit: int = 50) -> List[Dict]:
    with get_db() as db:
        if status == "all":
            rows = db.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM jobs WHERE status = ? ORDER BY updated_at DESC LIMIT ?", (status, limit)).fetchall()
        return [dict(r) for r in rows]


def update_job(job_id: int, **kwargs):
    allowed = {"name", "description", "status"}
    updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if not updates:
        return
    updates["updated_at"] = utcnow()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [job_id]
    with get_db() as db:
        db.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", values)


def search_jobs(query: str) -> List[Dict]:
    with get_db() as db:
        rows = db.execute("""
            SELECT * FROM jobs
            WHERE name LIKE ? OR description LIKE ?
            ORDER BY updated_at DESC LIMIT 20
        """, (f"%{query}%", f"%{query}%")).fetchall()
        return [dict(r) for r in rows]


# ---------- Materials ----------

def compute_status(mat: Dict) -> str:
    needed = mat.get("quantity_needed") or 0
    ordered = mat.get("quantity_ordered") or 0
    received = mat.get("quantity_received") or 0
    if needed <= 0:
        return "unknown"
    if received >= needed:
        return "received"
    if ordered > 0 and received > 0:
        return "partial"
    if ordered > 0:
        return "ordered"
    return "needed"


def add_material(
    job_id: int,
    name: str,
    quantity_needed: float = 0,
    unit: str = "pcs",
    notes: str = "",
    added_by: int = None,
) -> int:
    now = utcnow()
    with get_db() as db:
        cursor = db.execute("""
            INSERT INTO materials (
                job_id, name, quantity_needed, unit, quantity_ordered, quantity_received,
                notes, added_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
        """, (job_id, name.strip(), quantity_needed, unit.strip() or "pcs", notes.strip(), added_by, now, now))
        return cursor.lastrowid


def get_material(material_id: int) -> Optional[Dict]:
    with get_db() as db:
        row = db.execute("SELECT * FROM materials WHERE id = ?", (material_id,)).fetchone()
        return dict(row) if row else None


def list_materials(job_id: int) -> List[Dict]:
    with get_db() as db:
        rows = db.execute("""
            SELECT * FROM materials WHERE job_id = ? ORDER BY name COLLATE NOCASE
        """, (job_id,)).fetchall()
        mats = [dict(r) for r in rows]
        for m in mats:
            m["status"] = compute_status(m)
        return mats


def update_material(material_id: int, **kwargs):
    allowed = {
        "name", "quantity_needed", "unit", "quantity_ordered", "quantity_received",
        "date_ordered", "date_received", "notes"
    }
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = utcnow()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [material_id]
    with get_db() as db:
        db.execute(f"UPDATE materials SET {set_clause} WHERE id = ?", values)


def mark_ordered(material_id: int, quantity: float = None, date: str = None):
    mat = get_material(material_id)
    if not mat:
        return False
    qty = quantity if quantity is not None else mat["quantity_needed"]
    update_material(
        material_id,
        quantity_ordered=qty,
        date_ordered=date or utcnow()[:10],
    )
    return True


def mark_received(material_id: int, quantity: float = None, date: str = None):
    mat = get_material(material_id)
    if not mat:
        return False
    qty = quantity if quantity is not None else (mat["quantity_ordered"] or mat["quantity_needed"])
    update_material(
        material_id,
        quantity_received=qty,
        date_received=date or utcnow()[:10],
    )
    return True


def delete_material(material_id: int) -> bool:
    with get_db() as db:
        cursor = db.execute("DELETE FROM materials WHERE id = ?", (material_id,))
        return cursor.rowcount > 0


def get_missing_materials(job_id: int = None) -> List[Dict]:
    with get_db() as db:
        if job_id:
            rows = db.execute("""
                SELECT m.*, j.name as job_name FROM materials m
                JOIN jobs j ON m.job_id = j.id
                WHERE m.job_id = ? AND j.status = 'active'
                ORDER BY j.name, m.name
            """, (job_id,)).fetchall()
        else:
            rows = db.execute("""
                SELECT m.*, j.name as job_name FROM materials m
                JOIN jobs j ON m.job_id = j.id
                WHERE j.status = 'active'
                ORDER BY j.name, m.name
            """).fetchall()
        results = []
        for r in rows:
            m = dict(r)
            m["status"] = compute_status(m)
            if m["status"] in ("needed", "ordered", "partial"):
                results.append(m)
        return results


def get_not_ordered_materials() -> List[Dict]:
    """Return only materials that have not been ordered yet (status = needed)."""
    with get_db() as db:
        rows = db.execute("""
            SELECT m.*, j.name as job_name FROM materials m
            JOIN jobs j ON m.job_id = j.id
            WHERE j.status = 'active'
            ORDER BY j.name, m.name
        """).fetchall()
        results = []
        for r in rows:
            m = dict(r)
            m["status"] = compute_status(m)
            if m["status"] == "needed":
                results.append(m)
        return results


def get_ordered_materials() -> List[Dict]:
    """Return materials that have been ordered but not fully received (status = ordered or partial)."""
    with get_db() as db:
        rows = db.execute("""
            SELECT m.*, j.name as job_name FROM materials m
            JOIN jobs j ON m.job_id = j.id
            WHERE j.status = 'active'
            ORDER BY j.name, m.name
        """).fetchall()
        results = []
        for r in rows:
            m = dict(r)
            m["status"] = compute_status(m)
            if m["status"] in ("ordered", "partial"):
                results.append(m)
        return results


def search_materials(query: str) -> List[Dict]:
    with get_db() as db:
        rows = db.execute("""
            SELECT m.*, j.name as job_name FROM materials m
            JOIN jobs j ON m.job_id = j.id
            WHERE m.name LIKE ? AND j.status = 'active'
            ORDER BY j.name, m.name LIMIT 30
        """, (f"%{query}%",)).fetchall()
        mats = [dict(r) for r in rows]
        for m in mats:
            m["status"] = compute_status(m)
        return mats


def get_job_summary(job_id: int) -> Dict:
    mats = list_materials(job_id)
    total = len(mats)
    received = sum(1 for m in mats if m["status"] == "received")
    ordered = sum(1 for m in mats if m["status"] == "ordered")
    partial = sum(1 for m in mats if m["status"] == "partial")
    needed = sum(1 for m in mats if m["status"] == "needed")
    return {
        "total": total,
        "received": received,
        "ordered": ordered,
        "partial": partial,
        "needed": needed,
        "missing": needed + ordered + partial,
    }


# ---------- Job Files ----------

def add_job_file(
    job_id: int,
    file_type: str,
    telegram_file_id: str,
    file_unique_id: str = None,
    caption: str = "",
    mime_type: str = None,
    file_size: int = None,
    added_by: int = None,
) -> int:
    now = utcnow()
    with get_db() as db:
        cursor = db.execute("""
            INSERT INTO job_files (
                job_id, file_type, telegram_file_id, file_unique_id,
                caption, mime_type, file_size, added_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (job_id, file_type, telegram_file_id, file_unique_id, caption.strip(), mime_type, file_size, added_by, now))
        return cursor.lastrowid


def list_job_files(job_id: int, file_type: str = None) -> List[Dict]:
    with get_db() as db:
        if file_type:
            rows = db.execute("""
                SELECT * FROM job_files
                WHERE job_id = ? AND file_type = ?
                ORDER BY created_at ASC
            """, (job_id, file_type)).fetchall()
        else:
            rows = db.execute("""
                SELECT * FROM job_files
                WHERE job_id = ?
                ORDER BY created_at ASC
            """, (job_id,)).fetchall()
        return [dict(r) for r in rows]


def get_job_file(file_id: int) -> Optional[Dict]:
    with get_db() as db:
        row = db.execute("SELECT * FROM job_files WHERE id = ?", (file_id,)).fetchone()
        return dict(row) if row else None


def count_job_files(job_id: int) -> Dict:
    with get_db() as db:
        rows = db.execute("""
            SELECT file_type, COUNT(*) as cnt
            FROM job_files
            WHERE job_id = ?
            GROUP BY file_type
        """, (job_id,)).fetchall()
        result = {"photo": 0, "document": 0, "total": 0}
        for r in rows:
            result[r["file_type"]] = r["cnt"]
            result["total"] += r["cnt"]
        return result
