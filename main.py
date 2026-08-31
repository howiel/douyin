#!/usr/bin/env python3
"""
Douyin Transcribe Service v5.0 - API + Web UI
新增:
  - 多用户隔离: system_users 表 (16 位 MD5 id)
  - 同视频去重: processed_videos 主表 + tasks 用户清单表 (双表同步)
  - 用户列表 Tab: 点击卡片跳到该用户的视频/关注视图
"""

import os
import re
import json
import uuid
import time
import hashlib
import sqlite3
import datetime
import requests
import http.cookiejar
from contextlib import contextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI(title="Douyin Transcribe Service", version="5.0.0")

BASE_DIR = os.path.dirname(os.path.abspath(__file__)) or "."
DB_PATH = os.path.join(BASE_DIR, "tasks.db")
COOKIE_PATH = os.path.join(BASE_DIR, "cookies.txt")

SYSTEM_USER_SALT = "douyin-service:v5:system-user"


def gen_system_user_id(name: str) -> str:
    raw = f"{SYSTEM_USER_SALT}|{str(name or '').strip()}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def default_system_user_id() -> str:
    return gen_system_user_id("默认用户")


def get_cookies_session():
    session = requests.Session()
    if os.path.exists(COOKIE_PATH):
        try:
            cj = http.cookiejar.MozillaCookieJar(COOKIE_PATH)
            cj.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(cj)
            print(f"Loaded {len(cj)} cookies.")
        except Exception as e:
            print(f"Cookies load failed: {e}")
    return session


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


# ========== DB Helpers ==========

def _col_exists(conn, table: str, col: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == col for r in rows)


def _table_exists(conn, table: str) -> bool:
    r = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return r is not None


def _get_user_version(conn) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _set_user_version(conn, v: int):
    conn.execute(f"PRAGMA user_version = {v}")


# ========== Vid extraction ==========

def extract_vid(url: str) -> str:
    if not url:
        return ""
    url = str(url).strip()
    m = re.search(r'/video/(\d+)', url)
    if m:
        return m.group(1)
    if url.isdigit() and len(url) >= 8:
        return url
    # 兜底: SHA1 URL 前 16 位十六进制
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def normalize_douyin_url(url: str) -> str:
    """
    规范化抖音 URL：接受多种格式，统一返回 https://www.douyin.com/video/{vid}
    """
    if not url:
        return url
    url = url.strip()
    m = re.search(r'/video/(\d+)', url)
    if m:
        return f"https://www.douyin.com/video/{m.group(1)}"
    if url.isdigit() and len(url) >= 8:
        return f"https://www.douyin.com/video/{url}"
    return url


# ========== Schema + Migration ==========

SCHEMA_VERSION = 5


def init_db():
    with get_db() as conn:
        cur_ver = _get_user_version(conn)
        if cur_ver >= SCHEMA_VERSION:
            # 表结构已经到位，但仍要 CREATE IF NOT EXISTS（防御性）
            _ensure_v5_tables(conn)
            print(f"Database: {DB_PATH} (schema v{cur_ver})")
            return

        # ---- 迁移: 0 => 5 ----
        conn.execute("PRAGMA foreign_keys = OFF")
        # 1) 创建 system_users / followed_accounts / processed_videos
        _ensure_v5_tables(conn)

        # 2) 确保默认用户存在
        default_name = "默认用户"
        default_id = gen_system_user_id(default_name)
        conn.execute(
            "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
            (default_id, default_name),
        )

        # 3) 初始化环境变量 INITIAL_USERS（可选）
        initial = os.getenv("INITIAL_USERS", "")
        for n in (initial.split(",") if initial else []):
            nm = n.strip()
            if nm:
                conn.execute(
                    "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
                    (gen_system_user_id(nm), nm),
                )

        # 4) 旧 users 表 => followed_accounts
        if _table_exists(conn, "users") and (not _table_exists(conn, "__old_users_done")):
            old_rows = conn.execute(
                "SELECT sec_uid, nickname, avatar, last_check_time, created_at FROM users"
            ).fetchall()
            for r in old_rows:
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO followed_accounts "
                        "(sec_uid, system_user_id, nickname, avatar, last_check_time, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            r["sec_uid"],
                            default_id,
                            r["nickname"],
                            r["avatar"],
                            r["last_check_time"] or 0,
                            r["created_at"],
                        ),
                    )
                except Exception as e:
                    print(f"  migrate users row {r['sec_uid']} skip: {e}")
            conn.execute("ALTER TABLE users RENAME TO __old_users_done")
            print(f"  migrated {len(old_rows)} old users -> followed_accounts (system_user={default_name})")

        # 5) 旧 tasks 表 => 新 tasks (加 system_user_id, vid, followed_sec_uid)
        if _table_exists(conn, "tasks"):
            # followed_sec_uid 列: 旧 user_id 重命名（若旧列存在）
            if _col_exists(conn, "tasks", "user_id"):
                # SQLite 3.25+ 支持 RENAME COLUMN
                try:
                    conn.execute("ALTER TABLE tasks RENAME COLUMN user_id TO followed_sec_uid")
                except Exception:
                    pass
            if not _col_exists(conn, "tasks", "followed_sec_uid"):
                conn.execute("ALTER TABLE tasks ADD COLUMN followed_sec_uid TEXT")
            if not _col_exists(conn, "tasks", "system_user_id"):
                conn.execute(
                    f"ALTER TABLE tasks ADD COLUMN system_user_id TEXT REFERENCES system_users(id) DEFAULT '{default_id}'"
                )
            if not _col_exists(conn, "tasks", "vid"):
                conn.execute("ALTER TABLE tasks ADD COLUMN vid TEXT")

            # 回填老行: system_user_id + vid
            old_task_rows = conn.execute(
                "SELECT id, url FROM tasks WHERE system_user_id IS NULL OR system_user_id = '' OR vid IS NULL OR vid = ''"
            ).fetchall()
            n_filled = 0
            for r in old_task_rows:
                vid = extract_vid(r["url"])
                conn.execute(
                    "UPDATE tasks SET system_user_id = COALESCE(NULLIF(system_user_id,''), ?), "
                    "vid = COALESCE(NULLIF(vid,''), ?) WHERE id = ?",
                    (default_id, vid, r["id"]),
                )
                # 同时同步到 processed_videos
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO processed_videos (vid, url, status) VALUES (?, ?, 'pending')",
                        (vid, normalize_douyin_url(r["url"])),
                    )
                except Exception:
                    pass
                n_filled += 1
            if n_filled:
                print(f"  backfilled {n_filled} tasks rows: system_user_id + vid")

        # 6) 索引
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_su_created ON tasks(system_user_id, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_vid ON tasks(vid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_followed_su ON followed_accounts(system_user_id)")
        except Exception:
            pass

        # 7) 收尾: 同步 tasks 已 completed/failed -> processed_videos（避免重复处理）
        try:
            rows = conn.execute(
                """SELECT DISTINCT t.vid, t.status, t.progress, t.title, t.author, t.duration,
                           t.text, t.summary, t.error, t.model, t.language
                   FROM tasks t
                   WHERE t.vid IS NOT NULL AND t.vid != ''
                     AND t.status IN ('completed','failed')
                     AND EXISTS (SELECT 1 FROM processed_videos p WHERE p.vid=t.vid
                                 AND p.status NOT IN ('completed','failed'))"""
            ).fetchall()
            for r in rows:
                fields = ["status=?","progress=?","title=?","author=?","duration=?",
                          "text=?","summary=?","error=?","model=?","language=?"]
                values = [r["status"], r["progress"] or "", r["title"] or "", r["author"] or "",
                          float(r["duration"] or 0), r["text"] or "", r["summary"] or "",
                          r["error"] or "", r["model"] or "base", r["language"] or "zh"]
                if r["status"] == "completed":
                    fields.append("completed_at=CURRENT_TIMESTAMP")
                conn.execute(
                    f"UPDATE processed_videos SET {', '.join(fields)} WHERE vid=?",
                    values + [r["vid"]],
                )
            if rows:
                print(f"  synced {len(rows)} completed/failed -> processed_videos")
        except Exception as e:
            print(f"  WARN: processed_videos sync skip: {e}")

        _set_user_version(conn, SCHEMA_VERSION)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        print(f"Database: {DB_PATH} (migrated to schema v{SCHEMA_VERSION})")


def _ensure_v5_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS system_users (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (name)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS followed_accounts (
            sec_uid TEXT PRIMARY KEY,
            system_user_id TEXT NOT NULL REFERENCES system_users(id),
            nickname TEXT,
            avatar TEXT,
            last_check_time REAL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (system_user_id, sec_uid)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_videos (
            vid TEXT PRIMARY KEY,
            url TEXT NOT NULL UNIQUE,
            status TEXT DEFAULT 'pending',
            progress TEXT DEFAULT '',
            title TEXT DEFAULT '',
            author TEXT DEFAULT '',
            duration REAL DEFAULT 0,
            text TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            error TEXT DEFAULT '',
            model TEXT DEFAULT 'base',
            language TEXT DEFAULT 'zh',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            completed_at TEXT DEFAULT ''
        )
    """)
    # tasks: 若存在旧表，也 CREATE IF NOT EXISTS 不会报错；新列由迁移 ALTER TABLE 加
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            system_user_id TEXT NOT NULL REFERENCES system_users(id),
            vid TEXT REFERENCES processed_videos(vid),
            url TEXT NOT NULL,
            followed_sec_uid TEXT REFERENCES followed_accounts(sec_uid),
            status TEXT DEFAULT 'pending',
            progress TEXT DEFAULT '',
            title TEXT DEFAULT '',
            author TEXT DEFAULT '',
            duration REAL DEFAULT 0,
            text TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            error TEXT DEFAULT '',
            model TEXT DEFAULT 'base',
            language TEXT DEFAULT 'zh',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)


init_db()


# ========== Models ==========

class UserRequest(BaseModel):
    url: str
    user_id: Optional[str] = None
    type_id: Optional[str] = None


class TaskRequest(BaseModel):
    url: str
    model: str = "base"
    language: str = "zh"
    user_id: Optional[str] = None
    type_id: Optional[str] = None


class SystemUserRequest(BaseModel):
    name: str


# ========== System User Id Resolution ==========

DEFAULT_SYSTEM_USER_ID = default_system_user_id()


def resolve_system_user_id(
    req_body_user_id: Optional[str] = None,
    req_body_type_id: Optional[str] = None,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
) -> str:
    """
    优先级（type_* 语义为"类型"，user_* 别名保留兼容）:
      1) 显式 req.body.type_id / req.body.user_id
      2) HTTP header: X-Type-Id / X-User-Id
      3) Query: ?type_id= / ?user_id=
      4) 默认用户/类型: 16 位 MD5 for "默认用户"
    """
    candidate = (
        req_body_type_id or req_body_user_id
        or header_type_id or header_uid
        or query_type_id or query_uid
    )
    if candidate:
        candidate = str(candidate).strip()
        if candidate:
            # 如果看起来像 name 而不是 16 hex，先查下 system_users 表里 name 是否存在
            if len(candidate) != 16 or (not re.fullmatch(r'[0-9a-f]+', candidate)):
                with get_db() as conn:
                    r = conn.execute(
                        "SELECT id FROM system_users WHERE name = ? OR id = ? LIMIT 1",
                        (candidate, candidate),
                    ).fetchone()
                    if r:
                        return r["id"]
                    # name 不存在，看是否是 id
                    r2 = conn.execute(
                        "SELECT id FROM system_users WHERE id = ? LIMIT 1", (candidate,)
                    ).fetchone()
                    if r2:
                        return r2["id"]
                return candidate  # 让后续接口处理「无此用户/类型」
            # 已经是 16 hex: 直接用
            return candidate
    return DEFAULT_SYSTEM_USER_ID


# ========== Types API (原 System Users API，新语义"类型") ==========

def _enrich_type_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    # 同时保留旧字段(id/name) + 新语义字段(type_id/type_name)，兼容老客户端
    if "id" in d and "type_id" not in d:
        d["type_id"] = d["id"]
    if "name" in d and "type_name" not in d:
        d["type_name"] = d["name"]
    return d


def _list_system_users_raw(conn: Optional[sqlite3.Connection] = None):
    def _do(c):
        rows = c.execute("""
            SELECT su.id, su.name, su.created_at,
                   (SELECT COUNT(*) FROM tasks t WHERE t.system_user_id = su.id) AS video_count,
                   (SELECT COUNT(*) FROM followed_accounts fa WHERE fa.system_user_id = su.id) AS follow_count,
                   (SELECT MAX(created_at) FROM tasks t WHERE t.system_user_id = su.id) AS last_video_at
            FROM system_users su ORDER BY su.created_at DESC
        """).fetchall()
        return [_enrich_type_row(r) for r in rows]
    if conn is not None:
        return _do(conn)
    with get_db() as c:
        return _do(c)


@app.get("/api/system_users")
def list_system_users():
    """兼容旧名：获取系统用户列表。新客户端请用 GET /api/types。"""
    return _list_system_users_raw()


@app.get("/api/types")
def list_types():
    """新语义：类型列表（底层 = 原 system_users，字段同时返回 type_id/type_name）。"""
    return _list_system_users_raw()


def _create_system_user(req: SystemUserRequest):
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    uid = gen_system_user_id(name)
    now = datetime.datetime.utcnow().isoformat()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT * FROM system_users WHERE id = ? OR name = ? LIMIT 1", (uid, name)
        ).fetchone()
        if existing:
            # 幂等：直接返回已存在的
            out = _enrich_type_row(existing)
            out["video_count"] = 0
            out["follow_count"] = 0
            out["last_video_at"] = None
            return out
        conn.execute(
            "INSERT INTO system_users (id, name, created_at) VALUES (?, ?, ?)",
            (uid, name, now),
        )
        conn.commit()
        return {
            "id": uid,
            "type_id": uid,
            "name": name,
            "type_name": name,
            "created_at": now,
            "video_count": 0,
            "follow_count": 0,
            "last_video_at": None,
        }


@app.post("/api/system_users")
def create_system_user(req: SystemUserRequest):
    """兼容旧名。新客户端请用 POST /api/types。"""
    return _create_system_user(req)


@app.post("/api/types")
def create_type(req: SystemUserRequest):
    """新语义：创建类型（JSON {"name":"财经号"} → 返回 {"type_id":16hex, "type_name":...}）。"""
    return _create_system_user(req)


def _delete_system_user(type_id: str):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM system_users WHERE id=?", (type_id,))
        conn.commit()
        if cur.rowcount == 0:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="类型不存在")
    return {"message": "类型已删除", "type_id": type_id, "id": type_id}


@app.delete("/api/system_users/{type_id}")
def delete_system_user(type_id: str):
    """兼容旧名：删除系统用户/类型。不级联删除其 tasks 与 followed_accounts（保留数据）。"""
    return _delete_system_user(type_id)


@app.delete("/api/types/{type_id}")
def delete_type(type_id: str):
    """新语义：删除类型。不级联删除该类型下的任务和关注账号（保留历史数据）。"""
    return _delete_system_user(type_id)


# ========== Followed Accounts API (原 /api/users) ==========

@app.post("/api/users")
def add_user(
    req: UserRequest,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        req.user_id, req.type_id, header_uid, header_type_id, query_uid, query_type_id,
    )
    match = re.search(r'user/([^?/]+)', req.url)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid user URL")
    sec_uid = match.group(1)

    with get_db() as conn:
        # system_user_id 是否存在？不存在就先创建一条（防脏数据）
        if not conn.execute(
            "SELECT 1 FROM system_users WHERE id = ?", (system_uid,)
        ).fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
                (system_uid, system_uid),
            )

        if conn.execute(
            "SELECT 1 FROM followed_accounts WHERE sec_uid=? AND system_user_id=?",
            (sec_uid, system_uid),
        ).fetchone():
            raise HTTPException(status_code=400, detail="User already followed")

        try:
            user_info = fetch_user_info(sec_uid)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to fetch user info: {str(e)}")

        conn.execute(
            "INSERT INTO followed_accounts (sec_uid, system_user_id, nickname, avatar, last_check_time) "
            "VALUES (?, ?, ?, ?, 0)",
            (sec_uid, system_uid, user_info['nickname'], user_info['avatar']),
        )
        conn.commit()
    return {
        "message": "User added",
        "nickname": user_info['nickname'],
        "system_user_id": system_uid,
        "type_id": system_uid,
    }


@app.get("/api/users")
def list_users(
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    with get_db() as conn:
        users = conn.execute("""
            SELECT fa.sec_uid, fa.nickname, fa.avatar, fa.last_check_time, fa.created_at,
                   (SELECT COUNT(*) FROM tasks t
                      WHERE t.followed_sec_uid = fa.sec_uid
                        AND t.system_user_id = fa.system_user_id) AS video_count,
                   (SELECT MAX(created_at) FROM tasks t
                      WHERE t.followed_sec_uid = fa.sec_uid
                        AND t.system_user_id = fa.system_user_id) AS last_update
            FROM followed_accounts fa
            WHERE fa.system_user_id = ?
            ORDER BY fa.created_at DESC
        """, (system_uid,)).fetchall()
        return [dict(r) for r in users]


@app.delete("/api/users/{sec_uid}")
def delete_user(
    sec_uid: str,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    with get_db() as conn:
        conn.execute(
            "DELETE FROM followed_accounts WHERE system_user_id=? AND sec_uid=?",
            (system_uid, sec_uid),
        )
        conn.commit()
    return {"message": "Unfollowed"}


# ========== Videos / Tasks / Status ==========

def _row_with_user_name(row: sqlite3.Row, conn: sqlite3.Connection) -> dict:
    d = dict(row)
    sid = d.get("system_user_id")
    if sid:
        r = conn.execute("SELECT name FROM system_users WHERE id=?", (sid,)).fetchone()
        d["user_name"] = r["name"] if r else ""
        # 兼容新语义：同时返回 type_name / type_id
        d["type_name"] = d["user_name"]
        d["type_id"] = sid
    else:
        d["user_name"] = ""
        d["type_name"] = ""
        d["type_id"] = ""
    return d


@app.get("/api/videos")
def list_videos(
    limit: int = 50,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    with get_db() as conn:
        rows = conn.execute("""
            SELECT id, system_user_id, vid, url, followed_sec_uid, status, progress,
                   title, author, duration, created_at, updated_at, summary, error
            FROM tasks
            WHERE system_user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
        """, (system_uid, limit)).fetchall()
        return [_row_with_user_name(r, conn) for r in rows]


@app.post("/api/check_users")
def trigger_check(
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    """Manually trigger user scan. 不传 user_id/type_id 则全量扫（保持 worker 兼容）"""
    _ = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    from worker import check_users as worker_check
    try:
        worker_check()
        return {"message": "Scan triggered"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/submit")
def submit_task(
    req: TaskRequest,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        req.user_id, req.type_id, header_uid, header_type_id, query_uid, query_type_id,
    )
    task_id = str(uuid.uuid4())[:8]
    final_url = normalize_douyin_url(req.url)
    vid = extract_vid(final_url)
    now_ts = datetime.datetime.utcnow().isoformat()

    with get_db() as conn:
        # 1) 确保 system_user 存在
        if not conn.execute(
            "SELECT 1 FROM system_users WHERE id=?", (system_uid,)
        ).fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
                (system_uid, system_uid),
            )

        # 2) processed_videos: INSERT or GET
        existing_master = conn.execute(
            "SELECT * FROM processed_videos WHERE url=? OR vid=? LIMIT 1",
            (final_url, vid),
        ).fetchone()

        if existing_master is None:
            try:
                conn.execute(
                    "INSERT INTO processed_videos (vid, url, status, model, language, created_at) "
                    "VALUES (?, ?, 'pending', ?, ?, ?)",
                    (vid, final_url, req.model, req.language, now_ts),
                )
                existing_master = conn.execute(
                    "SELECT * FROM processed_videos WHERE vid=?", (vid,)
                ).fetchone()
            except sqlite3.IntegrityError:
                # 并发: 另一请求先插入了同 URL 同 vid，重查
                existing_master = conn.execute(
                    "SELECT * FROM processed_videos WHERE url=? OR vid=? LIMIT 1",
                    (final_url, vid),
                ).fetchone()

        master_status = existing_master["status"] if existing_master else "pending"

        # 3) 同一用户同一视频不要重复插 tasks
        dup_task = conn.execute(
            "SELECT * FROM tasks WHERE system_user_id=? AND vid=? ORDER BY created_at DESC LIMIT 1",
            (system_uid, vid),
        ).fetchone()
        if dup_task and master_status == "completed":
            # 已处理过且完成：直接返回老任务
            return {
                "task_id": dup_task["id"],
                "status": dup_task["status"],
                "message": "Task deduplicated (already completed)",
            }

        # 4) 正常 INSERT tasks
        conn.execute(
            "INSERT INTO tasks (id, system_user_id, vid, url, followed_sec_uid, status, progress, model, language, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)",
            (
                task_id, system_uid, vid, final_url,
                master_status, "等待处理", req.model, req.language, now_ts, now_ts,
            ),
        )

        # 5) 如果主表已经完成：立即同步 tasks 为完成状态（copy 数据）
        already_done = bool(existing_master and existing_master["status"] == "completed")
        if already_done:
            conn.execute(
                "UPDATE tasks SET status='completed', progress='完成', "
                "  title=?, author=?, duration=?, text=?, summary=?, error=?, updated_at=? "
                "WHERE id=?",
                (
                    existing_master["title"], existing_master["author"],
                    existing_master["duration"], existing_master["text"],
                    existing_master["summary"], existing_master["error"],
                    now_ts, task_id,
                ),
            )
        conn.commit()

    return {
        "task_id": task_id,
        "status": "completed" if already_done else "pending",
        "message": "Task completed (shared from processed)" if already_done else "Task submitted",
    }


@app.get("/api/status/{task_id}")
def get_task_status(
    task_id: str,
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND system_user_id=?",
            (task_id, system_uid),
        ).fetchone()
        if not row:
            # 允许 admin 直接用 default 用户看到跨用户的（这里放宽：如果确实存在就返回）
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Task not found")
        return _row_with_user_name(row, conn)


@app.get("/api/tasks")
def list_tasks(
    header_uid: Optional[str] = Header(default=None, alias="X-User-Id"),
    header_type_id: Optional[str] = Header(default=None, alias="X-Type-Id"),
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
):
    system_uid = resolve_system_user_id(
        None, None, header_uid, header_type_id, query_uid, query_type_id,
    )
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, system_user_id, vid, url, status, progress, title, author, duration, "
            "       created_at, updated_at, summary "
            "FROM tasks "
            "WHERE system_user_id=? AND followed_sec_uid IS NULL "
            "ORDER BY created_at DESC LIMIT 100",
            (system_uid,),
        ).fetchall()
        return [_row_with_user_name(r, conn) for r in rows]


@app.get("/health")
def health():
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM processed_videos WHERE status='pending'").fetchone()[0]
        types = conn.execute("SELECT COUNT(*) FROM system_users").fetchone()[0]
    return {
        "status": "ok",
        "tasks": {"total": total, "pending_master": pending},
        "system_users": types,
        "types_count": types,
    }


# ========== Helper to fetch user info from Douyin ==========

def fetch_user_info(sec_uid: str) -> dict:
    session = get_cookies_session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15',
        'Referer': 'https://www.douyin.com/'
    })
    try:
        url = f"https://www.iesdouyin.com/web/api/v2/user/info/?sec_uid={sec_uid}"
        resp = session.get(url, timeout=10)
        print(f"Fetch User API Status: {resp.status_code}, Content: {resp.text[:100]}")
        data = resp.json()
        if data.get('status_code') == 0:
            user = data.get('user_info', {})
            return {
                'nickname': user.get('nickname', '抖音用户'),
                'avatar': user.get('avatar_thumb', {}).get('url_list', [''])[0]
            }
        else:
            print(f"API Error: {data.get('status_msg', 'Unknown')}")
    except Exception as e:
        print(f"User API exception: {e}")
    return {'nickname': '抖音用户', 'avatar': ''}


# ========== Web UI ==========

@app.get("/", response_class=HTMLResponse)
def index(
    query_uid: Optional[str] = Query(default=None, alias="user_id"),
    query_type_id: Optional[str] = Query(default=None, alias="type_id"),
    tab: Optional[str] = Query(default=None),
):
    """
    原首页（视频/关注列表）。
    - 支持 ?type_id=xxx 或 ?user_id=xxx 预选中类型
    - 支持 &tab=videos 或 &tab=users 预选中 Tab（默认 videos）
    点击类型从独立类型页 /types 跳转过来即可定位到该类型的视图
    """
    html = HTML_TEMPLATE
    defaults = {
        "DEFAULT_TYPE_ID": json.dumps((query_type_id or query_uid) or ""),
        "DEFAULT_TAB": json.dumps((tab if tab in ("videos", "users") else "videos")),
    }
    for k, v in defaults.items():
        html = html.replace(f'"__{k}__"', v)
    return HTMLResponse(content=html)


@app.get("/types", response_class=HTMLResponse)
def types_page():
    """独立类型列表页：一个新的完整页面，列出所有类型卡片，点击卡片跳回 /?type_id=<id>"""
    with get_db() as conn:
        rows = _list_system_users_raw(conn=conn)
    types_json = json.dumps(rows, ensure_ascii=False)
    content = TYPES_PAGE_TEMPLATE.replace("/* TYPES_JSON_PLACEHOLDER */", types_json)
    return HTMLResponse(content=content)


@app.get("/task/{task_id}", response_class=HTMLResponse)
def task_detail(task_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return HTMLResponse(content="<h1>Task not found</h1>", status_code=404)
        row_d = _row_with_user_name(row, conn)
    content = DETAIL_TEMPLATE.replace("/* TASK_JSON_PLACEHOLDER */", json.dumps(row_d, ensure_ascii=False))
    return HTMLResponse(content=content)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>抖音视频监控 · 类型视图</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f172a; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 900px; margin: 0 auto; padding: 20px; }
.header-bar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 20px; gap: 12px; flex-wrap: wrap; }
h1 { font-size: 1.5rem; color: #38bdf8; display: flex; align-items: center; gap: 10px; }
.type-switcher { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.type-switcher select, .type-switcher button, .type-switcher input {
  background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 8px; padding: 6px 10px; font-size: 13px;
}
.type-switcher button { background: #fbbf24; color: #1e293b; border: none; cursor: pointer; font-weight: 700; }
.type-switcher button:hover { background: #fcd34d; }
.type-switcher button.link-btn { background: #334155; color: #e2e8f0; }
.type-switcher button.link-btn:hover { background: #475569; }
.tabs { display: flex; gap: 10px; margin-bottom: 20px; border-bottom: 1px solid #334155; }
.tab { padding: 10px 20px; cursor: pointer; color: #94a3b8; border-bottom: 2px solid transparent; transition: 0.2s; }
.tab.active { color: #38bdf8; border-color: #38bdf8; }
.content-section { display: none; }
.content-section.active { display: block; }
.section-hint { color: #64748b; font-size: 12px; margin: 4px 4px 12px; }
.card { background: #1e293b; border-radius: 12px; padding: 16px; margin-bottom: 12px; border: 1px solid #334155; display: flex; gap: 12px; align-items: start; }
.card-img { width: 48px; height: 48px; border-radius: 50%; object-fit: cover; background: #334155; }
.card-body { flex: 1; }
.card-title { font-weight: 600; font-size: 14px; margin-bottom: 4px; cursor: pointer; color: #e2e8f0; }
.card-title:hover { color: #38bdf8; }
.card-meta { color: #64748b; font-size: 12px; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; margin-left: 6px; }
.badge-pending { background: #f59e0b22; color: #f59e0b; }
.badge-completed { background: #22c55e22; color: #22c55e; }
.badge-failed { background: #ef444422; color: #ef4444; }
.badge-downloading { background: #3b82f622; color: #3b82f6; }
.input-group { background: #1e293b; padding: 16px; border-radius: 12px; margin-bottom: 20px; display: flex; gap: 10px; border: 1px solid #334155; flex-wrap: wrap; }
input { flex: 1; padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #e2e8f0; min-width: 200px; }
.btn { padding: 10px 16px; border-radius: 8px; border: none; font-weight: 600; cursor: pointer; background: #38bdf8; color: #0f172a; }
.btn:hover { background: #7dd3fc; }
.btn-sm { padding: 6px 12px; font-size: 12px; }
.btn-danger { background: #ef4444; color: white; }
.summary-box { padding: 8px 0; margin-top: 8px; font-size: 13px; line-height: 1.8; white-space: pre-wrap; color: #cbd5e1; }
.empty { text-align: center; padding: 40px; color: #475569; }
@keyframes spin { to { transform: rotate(360deg); } }
.spinner { display: inline-block; width: 14px; height: 14px; border: 2px solid #38bdf8; border-top-color: transparent; border-radius: 50%; animation: spin 0.8s linear infinite; vertical-align: middle; margin-right: 6px; }
.toast { position: fixed; bottom: 20px; right: 20px; background: #22c55e; color: white; padding: 12px 20px; border-radius: 8px; z-index: 100; transform: translateY(100px); opacity: 0; transition: 0.3s; }
.toast.show { transform: translateY(0); opacity: 1; }
.toast.error { background: #ef4444; }
.modal-backdrop { position: fixed; inset: 0; background: rgba(15,23,42,0.7); display: flex; align-items: center; justify-content: center; z-index: 50; }
.modal { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 24px; width: min(92vw, 400px); }
.modal h3 { margin-bottom: 14px; color: #fbbf24; }
.modal .input-group { margin-bottom: 0; padding: 0; border: none; }
</style>
</head>
<body>
<div class="container">
  <div class="header-bar">
    <h1>📺 抖音监控中心 · 类型视图</h1>
    <div class="type-switcher">
      <button class="link-btn" onclick="location.href='/types'">🗂️ 类型列表</button>
      <label style="color:#94a3b8;font-size:12px">当前类型：</label>
      <select id="userSelect" onchange="onUserSelectChange()"></select>
      <button onclick="openCreateUserModal()">+ 创建类型</button>
    </div>
  </div>

  <div class="tabs">
    <div class="tab active" onclick="switchTab('videos')">🎬 视频列表</div>
    <div class="tab"        onclick="switchTab('users')">👥 关注列表</div>
  </div>

  <div id="videos" class="content-section active">
    <div class="section-hint">当前类型：<b id="currentUserHintVideos">默认类型</b> · 列表每 5s 自动刷新</div>
    <div class="input-group">
      <input type="text" id="videoUrl" placeholder="粘贴抖音视频/图文链接，立即提取并总结...">
      <button class="btn" onclick="submitTask()">🚀 提交任务</button>
    </div>
    <div id="videoList"><div class="empty">加载中...</div></div>
  </div>

  <div id="users" class="content-section">
    <div class="section-hint">当前类型：<b id="currentUserHintUsers">默认类型</b></div>
    <div class="input-group">
      <input type="text" id="userUrl" placeholder="粘贴抖音用户主页链接...">
      <button class="btn" onclick="addUser()">添加关注</button>
      <button class="btn" style="background:#475569" onclick="checkUsers()">🔄 立即检查</button>
    </div>
    <div id="userList"><div class="empty">暂无关注</div></div>
  </div>
</div>

<div class="toast" id="toast"></div>
<div id="modalRoot"></div>
<script>
const API = location.origin;
const LS_KEY = 'current_type_id';
// 服务器端从 ?type_id= / &tab= 注入默认值（否则为空字符串和 videos）
const BOOT_DEFAULT_TYPE_ID = "__DEFAULT_TYPE_ID__";
const BOOT_DEFAULT_TAB    = "__DEFAULT_TAB__";

function parseQueryRoute() {
  const sp = new URLSearchParams(location.search);
  let typeId = sp.get('type_id') || sp.get('user_id') || '';
  let tab = sp.get('tab');
  if (tab !== 'videos' && tab !== 'users') tab = null;
  // URL 没带时，fallback 到服务端通过替换注入的 BOOT_*（可能仍为空，再用 localStorage）
  if (!typeId && BOOT_DEFAULT_TYPE_ID) typeId = BOOT_DEFAULT_TYPE_ID;
  if (!tab && BOOT_DEFAULT_TAB) tab = BOOT_DEFAULT_TAB;
  return { typeId, tab: (tab || 'videos') };
}
function rewriteUrl(typeId, tab) {
  const params = new URLSearchParams();
  if (typeId) params.set('type_id', typeId);
  if (tab)    params.set('tab', tab);
  const qs = params.toString();
  history.replaceState(null, '', qs ? ('/?' + qs) : '/');
}

function currentUserId() {
  const sel = document.getElementById('userSelect');
  const id = sel && sel.value ? sel.value : localStorage.getItem(LS_KEY);
  return id || '';
}
function setCurrentUser(id) {
  localStorage.setItem(LS_KEY, id || '');
  const sel = document.getElementById('userSelect');
  if (sel) sel.value = id || '';
  const hv = document.getElementById('currentUserHintVideos');
  const hu = document.getElementById('currentUserHintUsers');
  const opt = sel && sel.options ? sel.options[sel.selectedIndex] : null;
  const name = opt ? (opt.dataset.name || opt.text) : (id || '');
  if (hv) hv.textContent = name;
  if (hu) hu.textContent = name;
}
function apiHeaders(extra) {
  const hdrs = Object.assign({'Content-Type': 'application/json'}, extra || {});
  const uid = currentUserId();
  if (uid) hdrs['X-User-Id'] = uid; // 保持兼容
  if (uid) hdrs['X-Type-Id'] = uid; // 新语义
  return hdrs;
}
function showToast(msg, err) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast' + (err ? ' error' : '');
  setTimeout(() => t.classList.add('show'), 10);
  setTimeout(() => t.classList.remove('show'), 3000);
}

async function refreshUserSelect(prefId) {
  const sel = document.getElementById('userSelect');
  try {
    let list = [];
    try {
      const r = await fetch(API + '/api/types', { headers: apiHeaders() });
      if (r.ok) list = await r.json();
    } catch (e) { /* ignore, fallback below */ }
    if (!Array.isArray(list) || list.length === 0) {
      const r2 = await fetch(API + '/api/system_users', { headers: apiHeaders() });
      if (r2.ok) list = await r2.json();
    }
    sel.innerHTML = '';
    if (!list.length) {
      const opt = document.createElement('option');
      opt.value = ''; opt.textContent = '（暂无类型，点「+ 创建类型」）';
      sel.appendChild(opt);
      setCurrentUser('');
      return;
    }
    list.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.type_id || u.id;
      const displayName = u.type_name || u.name || (u.type_id || u.id || '');
      opt.textContent = displayName;
      opt.dataset.name = displayName;
      sel.appendChild(opt);
    });
    const desired = prefId || parseQueryRoute().typeId || currentUserId() || list[0].id || list[0].type_id;
    const exists = list.some(u => (u.id === desired) || (u.type_id === desired));
    sel.value = exists ? desired : (list[0].id || list[0].type_id);
    setCurrentUser(sel.value);
  } catch(e) { console.warn(e); }
}
function onUserSelectChange() {
  const newId = document.getElementById('userSelect').value;
  setCurrentUser(newId);
  const active = document.querySelector('.tab.active');
  const tab = active ? (active.getAttribute('onclick') || '').split("'")[1] : parseQueryRoute().tab;
  rewriteUrl(newId, tab);
  switchTab(tab, true);
}

function switchTab(id, skipRewrite) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.content-section').forEach(s => s.classList.remove('active'));
  const tabLabel = (id === 'users') ? 'users' : 'videos';
  const btn = document.querySelector(`.tab[onclick="switchTab('${tabLabel}')"]`);
  if (btn) btn.classList.add('active');
  const el = document.getElementById(tabLabel);
  if (el) el.classList.add('active');
  if (!skipRewrite) rewriteUrl(currentUserId(), tabLabel);
  if (tabLabel === 'videos') loadVideos();
  else if (tabLabel === 'users') loadUsers();
}

async function addUser() {
  const url = document.getElementById('userUrl').value.trim();
  if (!url) { showToast('请输入链接', true); return; }
  try {
    const res = await fetch(API + '/api/users', {
      method: 'POST', headers: apiHeaders(), body: JSON.stringify({ url, type_id: currentUserId() })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail);
    showToast('关注成功: ' + data.nickname);
    document.getElementById('userUrl').value = '';
    loadUsers();
  } catch(e) { showToast('失败: ' + e.message, true); }
}

async function loadUsers() {
  const list = document.getElementById('userList');
  try {
    const res = await fetch(API + '/api/users', { headers: apiHeaders() });
    const users = await res.json();
    if (!users.length) { list.innerHTML = '<div class="empty">暂无关注</div>'; return; }
    list.innerHTML = users.map(u => `
      <div class="card">
        <img class="card-img" src="${u.avatar || ''}" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect width=%22100%%22 height=%22100%%22 fill=%22%23334155%22/></svg>'">
        <div class="card-body">
          <div class="card-title">${u.nickname} <span class="badge badge-pending">${u.video_count||0} 视频</span></div>
          <div class="card-meta">最后更新: ${u.last_update || '无'} · ${new Date(u.created_at+'Z').toLocaleDateString()}</div>
          <div style="margin-top:8px">
            <button class="btn btn-sm btn-danger" onclick="delUser('${u.sec_uid}')">取关</button>
          </div>
        </div>
      </div>
    `).join('');
  } catch(e) { list.innerHTML = '<div class="empty">加载失败</div>'; }
}

async function delUser(uid) {
  if (!confirm('确定取关？不会删除已保存的视频')) return;
  await fetch(API + '/api/users/' + uid, { method: 'DELETE', headers: apiHeaders() });
  loadUsers();
}

async function checkUsers() {
  try {
    showToast('正在检查新视频...');
    await fetch(API + '/api/check_users', { method: 'POST', headers: apiHeaders() });
    showToast('检查完成，请刷新视频列表');
    loadUsers();
    switchTab('videos');
  } catch(e) { showToast('检查失败', true); }
}

async function submitTask() {
  const url = document.getElementById('videoUrl').value.trim();
  if (!url) { showToast('请输入视频链接', true); return; }
  try {
    const res = await fetch(API + '/api/submit', {
      method: 'POST', headers: apiHeaders(), body: JSON.stringify({ url, type_id: currentUserId() })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail);
    showToast('已提交任务: ' + (data.task_id || ''));
    document.getElementById('videoUrl').value = '';
    if (data.task_id) location.href = '/task/' + data.task_id;
    else loadVideos();
  } catch(e) { showToast('失败: ' + e.message, true); }
}

async function loadVideos() {
  const list = document.getElementById('videoList');
  try {
    const res = await fetch(API + '/api/videos', { headers: apiHeaders() });
    const videos = await res.json();
    if (!videos.length) { list.innerHTML = '<div class="empty">暂无视频记录</div>'; return; }
    list.innerHTML = videos.map(v => {
      const sc = 'badge-' + v.status;
      const st = {pending:'等待中',downloading:'下载中',extracting:'提取音频',transcribing:'识别中',summarizing:'总结中',completed:'已完成',failed:'失败'}[v.status] || v.status;
      return `
      <div class="card">
        <div class="card-body">
          <div class="card-title" style="cursor:pointer;color:#38bdf8" onclick="location.href='/task/${v.id}'">${v.title || '未命名'}</div>
          <div class="card-meta">
            ${v.author ? '👤 '+v.author+' · ' : ''} ${new Date(v.created_at+'Z').toLocaleString()}
            <span class="badge ${sc}">${st}</span>
          </div>
          ${v.summary ? `<div class="summary-box">🤖 ${v.summary}</div>` : ''}
          <div style="margin-top:6px">
             <a href="/task/${v.id}" class="btn btn-sm">查看/复制</a>
          </div>
        </div>
      </div>`;
    }).join('');
  } catch(e) { list.innerHTML = '<div class="empty">加载失败</div>'; }
}

function openCreateUserModal() {
  const root = document.getElementById('modalRoot');
  root.innerHTML = `
    <div class="modal-backdrop" onclick="if(event.target===this)closeModal()">
      <div class="modal">
        <h3>➕ 创建新类型</h3>
        <div class="input-group">
          <input type="text" id="newUserName" placeholder="类型名称（如：财经号/体育号）" autocomplete="off">
          <button class="btn" onclick="createUserGo()">创建</button>
          <button class="btn btn-sm" style="background:#475569;color:#fff" onclick="closeModal()">取消</button>
        </div>
      </div>
    </div>`;
  setTimeout(() => document.getElementById('newUserName').focus(), 30);
}
function closeModal() { document.getElementById('modalRoot').innerHTML = ''; }
async function createUserGo() {
  const name = document.getElementById('newUserName').value.trim();
  if (!name) { showToast('请输入类型名称', true); return; }
  try {
    let d = null;
    try {
      const r = await fetch(API + '/api/types', {
        method: 'POST', headers: apiHeaders(), body: JSON.stringify({ name })
      });
      if (r.ok) d = await r.json();
    } catch(e) {}
    if (!d) {
      const r2 = await fetch(API + '/api/system_users', {
        method: 'POST', headers: apiHeaders(), body: JSON.stringify({ name })
      });
      if (!r2.ok) { const tmp = await r2.json(); throw new Error(tmp.detail); }
      d = await r2.json();
    }
    closeModal();
    const newId = d.type_id || d.id;
    await refreshUserSelect(newId);
    rewriteUrl(newId, parseQueryRoute().tab);
    showToast('已创建类型：' + (d.type_name || d.name || newId));
  } catch(e) { showToast('创建失败: ' + e.message, true); }
}

setInterval(() => {
  const vs = document.getElementById('videos');
  if (vs && vs.classList.contains('active')) loadVideos();
}, 5000);

(async function boot() {
  const r = parseQueryRoute();
  await refreshUserSelect(r.typeId);
  rewriteUrl(currentUserId(), r.tab);
  switchTab(r.tab, true);
})();
</script>
</body>
</html>"""


TYPES_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>抖音视频监控 · 类型列表</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f172a; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 900px; margin: 0 auto; padding: 20px; }
.header-bar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 20px; gap: 12px; flex-wrap: wrap; }
h1 { font-size: 1.5rem; color: #38bdf8; display: flex; align-items: center; gap: 10px; }
.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.toolbar a, .toolbar button {
  background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 8px;
  padding: 6px 12px; font-size: 13px; text-decoration: none; cursor: pointer;
}
.toolbar a:hover, .toolbar button:hover { background: #334155; }
.toolbar .primary { background: #fbbf24; color: #1e293b; border: none; font-weight: 700; }
.toolbar .primary:hover { background: #fcd34d; }
.card { background: #1e293b; border-radius: 12px; padding: 16px; margin-bottom: 12px; border: 1px solid #334155; display: flex; gap: 12px; align-items: start; }
.type-card { cursor: pointer; transition: border-color .2s; }
.type-card:hover { border-color: #fbbf24; }
.card-body { flex: 1; }
.card-title { font-weight: 600; font-size: 15px; margin-bottom: 6px; color: #e2e8f0; }
.card-title:hover { color: #fbbf24; }
.card-meta { color: #64748b; font-size: 12px; }
.btn { padding: 8px 14px; border-radius: 8px; border: none; font-weight: 600; cursor: pointer; background: #38bdf8; color: #0f172a; font-size: 13px; }
.btn:hover { background: #7dd3fc; }
.btn-sm { padding: 6px 12px; font-size: 12px; }
.btn-danger { background: #ef4444; color: white; }
.btn-ghost { background: #334155; color: #e2e8f0; }
.btn-ghost:hover { background: #475569; }
.empty { text-align: center; padding: 40px; color: #475569; }
.summary-bar { background: #1e293b; border-radius: 8px; padding: 10px 14px; color: #94a3b8; font-size: 12px; margin-bottom: 16px; border: 1px solid #334155; }
.summary-bar b { color: #fbbf24; }
.toast { position: fixed; bottom: 20px; right: 20px; background: #22c55e; color: white; padding: 12px 20px; border-radius: 8px; z-index: 100; transform: translateY(100px); opacity: 0; transition: 0.3s; }
.toast.show { transform: translateY(0); opacity: 1; }
.toast.error { background: #ef4444; }
.modal-backdrop { position: fixed; inset: 0; background: rgba(15,23,42,0.7); display: flex; align-items: center; justify-content: center; z-index: 50; }
.modal { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 24px; width: min(92vw, 400px); }
.modal h3 { margin-bottom: 14px; color: #fbbf24; }
.input-group { background: #1e293b; padding: 0; display: flex; gap: 10px; flex-wrap: wrap; }
input { flex: 1; padding: 10px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #e2e8f0; min-width: 200px; }
.card-actions { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
</style>
</head>
<body>
<div class="container">
  <div class="header-bar">
    <h1>🗂️ 类型列表</h1>
    <div class="toolbar">
      <a href="/">📺 返回监控中心</a>
      <button class="primary" onclick="openCreateTypeModal()">+ 创建类型</button>
    </div>
  </div>

  <div class="summary-bar">
    共 <b id="totalCount">0</b> 个类型 · 点击卡片进入该类型的视频列表，或点击右侧按钮直接进入「关注列表」视图
  </div>

  <div id="typeList"><div class="empty">加载中...</div></div>
</div>

<div class="toast" id="toast"></div>
<div id="modalRoot"></div>
<script>
const API = location.origin;
const types = /* TYPES_JSON_PLACEHOLDER */;

function showToast(msg, err) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast' + (err ? ' error' : '');
  setTimeout(() => t.classList.add('show'), 10);
  setTimeout(() => t.classList.remove('show'), 3000);
}
function openVideos(id) { location.href = '/?type_id=' + encodeURIComponent(id) + '&tab=videos'; }
function openUsers(id)  { location.href = '/?type_id=' + encodeURIComponent(id) + '&tab=users';  }

function render() {
  const list = document.getElementById('typeList');
  const counter = document.getElementById('totalCount');
  if (!Array.isArray(types)) {
    list.innerHTML = '<div class="empty">类型数据加载异常</div>';
    counter.textContent = '0';
    return;
  }
  counter.textContent = types.length;
  if (!types.length) {
    list.innerHTML = '<div class="empty">尚未创建类型<button class="btn" style="margin-top:16px" onclick="openCreateTypeModal()">+ 创建第一个类型</button></div>';
    return;
  }
  list.innerHTML = types.map(t => {
    const tid = t.type_id || t.id;
    const tname = t.type_name || t.name || tid;
    return `
    <div class="card type-card" onclick="openVideos('${tid}')">
      <div class="card-body">
        <div class="card-title">
          ${tname}
          <span style="color:#64748b;font-weight:400;font-size:12px;margin-left:8px">类型ID: ${tid}</span>
        </div>
        <div class="card-meta">
          👥 关注 ${t.follow_count||0} 个抖音号 · 🎬 ${t.video_count||0} 条视频
          ${t.last_video_at ? ' · 最近更新 ' + new Date(t.last_video_at + 'Z').toLocaleString() : ''}
          ${t.created_at ? ' · 创建于 ' + new Date(t.created_at + 'Z').toLocaleDateString() : ''}
        </div>
        <div class="card-actions">
          <button class="btn btn-sm btn-ghost" onclick="event.stopPropagation();openVideos('${tid}')">🎬 视频列表</button>
          <button class="btn btn-sm" onclick="event.stopPropagation();openUsers('${tid}')">👥 关注列表</button>
          <button class="btn btn-sm btn-danger" onclick="event.stopPropagation();deleteType('${tid}','${tname.replace(/'/g,"\\\\'")}')">🗑 删除</button>
        </div>
      </div>
    </div>`;
  }).join('');
}

async function deleteType(id, name) {
  if (!confirm('确定删除类型「' + (name || id) + '」？\\n注意：类型对应的任务和视频不会被删除，只是无法再从该类型进入查看。')) return;
  try {
    let ok = false;
    try {
      const r = await fetch(API + '/api/types/' + encodeURIComponent(id), { method: 'DELETE' });
      ok = r.ok;
    } catch(e) {}
    if (!ok) {
      const r2 = await fetch(API + '/api/system_users/' + encodeURIComponent(id), { method: 'DELETE' });
      if (!r2.ok) throw new Error('删除失败');
    }
    showToast('已删除类型');
    setTimeout(() => location.reload(), 500);
  } catch(e) { showToast('删除失败: ' + e.message, true); }
}

function openCreateTypeModal() {
  const root = document.getElementById('modalRoot');
  root.innerHTML = `
    <div class="modal-backdrop" onclick="if(event.target===this)closeModal()">
      <div class="modal">
        <h3>➕ 创建新类型</h3>
        <div class="input-group">
          <input type="text" id="newTypeName" placeholder="类型名称（如：财经号/体育号/情感号）" autocomplete="off">
          <button class="btn" onclick="createTypeGo()">创建</button>
          <button class="btn btn-sm btn-ghost" onclick="closeModal()">取消</button>
        </div>
      </div>
    </div>`;
  setTimeout(() => document.getElementById('newTypeName').focus(), 30);
}
function closeModal() { document.getElementById('modalRoot').innerHTML = ''; }
async function createTypeGo() {
  const name = document.getElementById('newTypeName').value.trim();
  if (!name) { showToast('请输入类型名称', true); return; }
  try {
    let d = null;
    try {
      const r = await fetch(API + '/api/types', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ name })
      });
      if (r.ok) d = await r.json();
    } catch(e) {}
    if (!d) {
      const r2 = await fetch(API + '/api/system_users', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ name })
      });
      if (!r2.ok) { const tmp = await r2.json(); throw new Error(tmp.detail); }
      d = await r2.json();
    }
    closeModal();
    const newId = d.type_id || d.id;
    showToast('已创建：' + (d.type_name || d.name || newId));
    setTimeout(() => openVideos(newId), 500);
  } catch(e) { showToast('创建失败: ' + e.message, true); }
}

render();
</script>
</body>
</html>"""


DETAIL_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>任务详情 · 类型视图</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f172a; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 900px; margin: 0 auto; padding: 20px; }
.back-link { color: #38bdf8; text-decoration: none; font-size: 14px; margin-bottom: 20px; display: inline-block; }
.back-link:hover { text-decoration: underline; }
h1 { font-size: 1.5rem; margin-bottom: 12px; line-height: 1.4; }
.info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin: 20px 0; }
.info-card { background: #1e293b; border-radius: 8px; padding: 12px; border: 1px solid #334155; }
.info-label { color: #64748b; font-size: 12px; margin-bottom: 4px; }
.info-value { font-size: 14px; }
.box { background: #1e293b; border-radius: 12px; padding: 20px; margin-top: 20px; border: 1px solid #334155; }
.box h2 { font-size: 1.1rem; margin-bottom: 12px; color: #38bdf8; }
.text-content { white-space: pre-wrap; line-height: 1.8; font-size: 14px; max-height: 60vh; overflow-y: auto; }
.btn { padding: 10px 16px; border-radius: 8px; border: none; font-weight: 600; cursor: pointer; background: #334155; color: #e2e8f0; margin-right: 8px; }
.btn:hover { background: #475569; }
.toast { position: fixed; bottom: 20px; right: 20px; background: #22c55e; color: white; padding: 12px 20px; border-radius: 8px; z-index: 100; transform: translateY(100px); opacity: 0; transition: 0.3s; }
.toast.show { transform: translateY(0); opacity: 1; }
.badge { display:inline-block; padding:2px 8px; border-radius:10px; font-size:11px; font-weight:600; }
.badge-completed { background:#22c55e22; color:#22c55e; }
.badge-failed { background:#ef444422; color:#ef4444; }
.badge-pending { background:#f59e0b22; color:#f59e0b; }
.badge-downloading { background:#3b82f622; color:#3b82f6; }
</style>
</head>
<body>
<div class="container">
  <a id="backLink" href="/types" class="back-link">← 返回类型列表</a>
  <h1 id="taskTitle">加载中...</h1>
  <div class="info-grid" id="infoGrid"></div>
  <div id="resultSection"></div>
</div>
<div class="toast" id="toast"></div>
<script>
const task = /* TASK_JSON_PLACEHOLDER */;
// 解析 URL ?type_id=xxx 或 ?user_id=xxx（兼容旧），优先读这俩，没有就从 task 自带的 type_id/user_name 反推
(function resolveAndPatchBackLink() {
  const sp = new URLSearchParams(location.search);
  let typeId = sp.get('type_id') || sp.get('user_id');
  if (!typeId) typeId = task.type_id || task.system_user_id || '';
  const typeName = task.type_name || task.user_name || '';
  const link = document.getElementById('backLink');
  if (link && typeId) {
    const params = new URLSearchParams();
    params.set('type_id', typeId);
    params.set('tab', 'videos');
    const realTarget = '/?' + params.toString();
    link.href = realTarget;
    link.textContent = `← 返回类型「${typeName || typeId}」的视频列表`;
    // 再额外加一个快捷入口，放在返回链接旁
    const small = document.createElement('a');
    small.href = '/types';
    small.className = 'back-link';
    small.style.marginLeft = '16px';
    small.textContent = '🗂 所有类型';
    if (link.parentNode) link.parentNode.insertBefore(small, link.nextSibling);
  }
  window.__TYPE_ID__ = typeId;
})();
function apiHeaders() {
  const h = {'Content-Type': 'application/json'};
  const id = window.__TYPE_ID__ || '';
  if (id) { h['X-User-Id'] = id; h['X-Type-Id'] = id; }
  return h;
}
function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast';
  setTimeout(() => t.classList.add('show'), 10);
  setTimeout(() => t.classList.remove('show'), 3000);
}
function statusBadge(status) {
  const s = status || 'pending';
  const cls = {pending:'badge-pending',completed:'badge-completed',failed:'badge-failed',
              downloading:'badge-downloading',extracting:'badge-downloading',
              transcribing:'badge-downloading',summarizing:'badge-downloading'}[s] || 'badge-pending';
  return '<span class="badge ' + cls + '">' + s + '</span>';
}
function render() {
  document.getElementById('taskTitle').textContent = task.title || '未命名';
  const typeName = task.type_name || task.user_name || task.system_user_id || '-';
  const typeId = task.type_id || task.system_user_id || '-';
  document.getElementById('infoGrid').innerHTML = `
    <div class="info-card"><div class="info-label">状态</div><div class="info-value">${statusBadge(task.status)}</div></div>
    <div class="info-card"><div class="info-label">所属类型</div><div class="info-value" title="${typeId}">${typeName}<br><span style="color:#64748b;font-size:11px">ID: ${typeId}</span></div></div>
    <div class="info-card"><div class="info-label">作者</div><div class="info-value">${task.author || '-'}</div></div>
    <div class="info-card"><div class="info-label">时长</div><div class="info-value">${task.duration ? Math.floor(task.duration)+'s' : '-'}</div></div>
    <div class="info-card"><div class="info-label">进度</div><div class="info-value">${task.progress || '-'}</div></div>
    <div class="info-card"><div class="info-label">任务ID</div><div class="info-value" style="font-size:12px;word-break:break-all">${task.id || '-'}</div></div>
  `;
  const rs = document.getElementById('resultSection');
  if (task.status === 'completed') {
    rs.innerHTML = `
      ${task.summary ? `<div class="box"><h2>🤖 智能总结</h2><div class="text-content" style="max-height:300px">${task.summary}</div></div>` : ''}
      <div class="box"><h2>📝 完整转录 (${task.text ? task.text.length : 0} 字)</h2><div class="text-content" id="textContent">${task.text || ''}</div>
      <div style="margin-top:16px">
        <button class="btn" onclick="navigator.clipboard.writeText(document.getElementById('textContent').textContent);showToast('已复制')">📋 复制文字</button>
        <button class="btn" onclick="downloadTxt()">💾 下载 TXT</button>
      </div></div>`;
  } else if (task.status === 'failed') {
    rs.innerHTML = `<div class="box" style="border-color:#ef4444"><h2 style="color:#ef4444">❌ 失败</h2><p style="color:#ef4444;margin-top:12px">${task.error || '未知错误'}</p></div>`;
  } else {
    rs.innerHTML = `<div class="box"><h2>⏳ 处理中...</h2><p>${task.progress || ''}</p></div>`;
  }
}
function downloadTxt() {
  const blob = new Blob([task.text || ''], {type: 'text/plain;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = ((task.title || task.id || 'task') + '.txt').replace(/[\\/:*?"<>|]/g,'_');
  a.click();
}
if (['pending','downloading','extracting','transcribing','summarizing'].includes(task.status)) {
  const timer = setInterval(async () => {
    try {
      const res = await fetch(location.origin + '/api/status/' + task.id, { headers: apiHeaders() });
      Object.assign(task, await res.json());
      render();
      if (['completed','failed'].includes(task.status)) clearInterval(timer);
    } catch(e) {}
  }, 3000);
}
render();
</script>
</body>
</html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
