#!/usr/bin/env python3
"""
Douyin Worker v5.0
- Polls processed_videos (master table) for pending videos
- Each unique video is processed ONCE, all user tasks (tasks table per vid) are synced
- Checks followed_accounts (grouped by system_user) for new videos every 30 mins
- Download strategy:
    1) requests + iesdouyin (fast, but fails on anti-bot)
    2) fallback: yt-dlp + cookies.txt (more robust against Argus)
"""

import os
import re
import json
import shutil
import ssl
import sqlite3
import subprocess
import tempfile
import time
import signal
import sys
import uuid
import hashlib
import requests
import urllib.request
import http.cookiejar
from pathlib import Path
from contextlib import contextmanager

import whisper

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tasks.db")
COOKIE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

ssl._create_default_https_context = ssl._create_unverified_context

DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", os.getenv("ALIYUN_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")))
DASHSCOPE_URL = os.getenv("DASHSCOPE_URL", "https://coding.dashscope.aliyuncs.com/v1/chat/completions")
DASHSCOPE_MODEL = os.getenv("DASHSCOPE_MODEL", "qwen3.7-plus")

# -------- SMAX (g31.ssmax.net) 优先 LLM 接口 --------
# 用户指定: http://g31.ssmax.net:8317/v1/chat/completions + model=qwen3.8-flash + reasoning_effort=xhigh
# 只要 SMAX_API_KEY 非空就优先走；失败则回退到 DashScope
SMAX_API_KEY = os.getenv("SMAX_API_KEY", "")
SMAX_URL = os.getenv("SMAX_URL", "http://g31.ssmax.net:8317/v1/chat/completions")
SMAX_MODEL = os.getenv("SMAX_MODEL", "qwen3.8-flash")
SMAX_REASONING_EFFORT = os.getenv("SMAX_REASONING_EFFORT", "xhigh")
SMAX_TIMEOUT = int(os.getenv("SMAX_TIMEOUT", "90"))

CHECK_INTERVAL = 30 * 60  # 30 minutes

SYSTEM_USER_SALT = "douyin-service:v5:system-user"
SCHEMA_VERSION = 5

_running = True
_models = {}


def gen_system_user_id(name: str) -> str:
    raw = f"{SYSTEM_USER_SALT}|{str(name or '').strip()}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def default_system_user_id() -> str:
    return gen_system_user_id("默认用户")


def signal_handler(sig, frame):
    global _running
    print("\nStopping worker...")
    _running = False


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def setup_signals():
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


def get_cookies_session():
    session = requests.Session()
    if os.path.exists(COOKIE_PATH):
        try:
            cj = http.cookiejar.MozillaCookieJar(COOKIE_PATH)
            cj.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(cj)
            print(f"Worker: Loaded {len(cj)} cookies.")
        except Exception:
            pass
    return session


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


def extract_vid(url: str) -> str:
    if not url:
        return ""
    url = str(url).strip()
    m = re.search(r'/video/(\d+)', url)
    if m:
        return m.group(1)
    if url.isdigit() and len(url) >= 8:
        return url
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def normalize_douyin_url(url: str) -> str:
    if not url:
        return url
    url = url.strip()
    m = re.search(r'/video/(\d+)', url)
    if m:
        return f"https://www.douyin.com/video/{m.group(1)}"
    if url.isdigit() and len(url) >= 8:
        return f"https://www.douyin.com/video/{url}"
    return url


def _ensure_default_users(conn):
    default_uid = default_system_user_id()
    conn.execute(
        "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
        (default_uid, "默认用户"),
    )
    initial = os.getenv("INITIAL_USERS", "").strip()
    if initial:
        for name in [n.strip() for n in initial.split(",") if n.strip()]:
            sid = gen_system_user_id(name)
            conn.execute(
                "INSERT OR IGNORE INTO system_users (id, name) VALUES (?, ?)",
                (sid, name),
            )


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


def _migrate_v0_to_v5(conn):
    print("Worker DB: running migration v0 -> v5 ...")
    default_uid = default_system_user_id()
    conn.execute("PRAGMA foreign_keys = OFF")

    _ensure_v5_tables(conn)
    _ensure_default_users(conn)

    if _table_exists(conn, "users") and not _table_exists(conn, "__old_users_done"):
        try:
            old_users = conn.execute(
                "SELECT sec_uid, nickname, avatar, last_check_time, created_at FROM users"
            ).fetchall()
            for u in old_users:
                conn.execute(
                    """INSERT OR IGNORE INTO followed_accounts
                       (sec_uid, system_user_id, nickname, avatar, last_check_time, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (u["sec_uid"], default_uid, u["nickname"], u["avatar"],
                     u["last_check_time"] or 0, u["created_at"]),
                )
            conn.execute("ALTER TABLE users RENAME TO __old_users_done")
            print(f"  old users -> followed_accounts: {len(old_users)} rows")
        except Exception as e:
            print(f"  WARN: users -> followed_accounts migration skipped: {e}")

    if _table_exists(conn, "tasks") and not _col_exists(conn, "tasks", "system_user_id"):
        try:
            conn.execute("ALTER TABLE tasks RENAME COLUMN user_id TO followed_sec_uid")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN system_user_id TEXT REFERENCES system_users(id)")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN vid TEXT REFERENCES processed_videos(vid)")
        except Exception:
            pass

        if _col_exists(conn, "tasks", "system_user_id"):
            conn.execute(
                "UPDATE tasks SET system_user_id = ? WHERE system_user_id IS NULL OR system_user_id = ''",
                (default_uid,),
            )
            old_tasks = conn.execute("SELECT id, url FROM tasks WHERE vid IS NULL OR vid = ''").fetchall()
            for t in old_tasks:
                nurl = normalize_douyin_url(t["url"])
                vid = extract_vid(nurl)
                conn.execute(
                    "UPDATE tasks SET url=?, vid=? WHERE id=?",
                    (nurl, vid, t["id"]),
                )
                conn.execute(
                    """INSERT OR IGNORE INTO processed_videos (vid, url) VALUES (?, ?)""",
                    (vid, nurl),
                )
            print(f"  old tasks -> fill system_user_id + vid: {len(old_tasks)} rows")

    conn.execute("""CREATE INDEX IF NOT EXISTS idx_tasks_suid_vid
                    ON tasks (system_user_id, vid)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_tasks_suid_created
                    ON tasks (system_user_id, created_at DESC)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_pv_status_created
                    ON processed_videos (status, created_at)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_fa_suid
                    ON followed_accounts (system_user_id)""")

    # ---- 收尾: 把 tasks 已完成/失败的状态同步到 processed_videos (避免重复处理) ----
    try:
        sync_rows = conn.execute(
            """SELECT DISTINCT t.vid, t.status, t.progress, t.title, t.author, t.duration,
                       t.text, t.summary, t.error, t.model, t.language
               FROM tasks t
               WHERE t.vid IS NOT NULL AND t.vid != ''
                 AND t.status IN ('completed','failed')
                 AND EXISTS (SELECT 1 FROM processed_videos p WHERE p.vid=t.vid
                             AND p.status NOT IN ('completed','failed'))"""
        ).fetchall()
        for r in sync_rows:
            extras = {"completed_at": "CURRENT_TIMESTAMP"} if r["status"] == "completed" else {}
            fields = ["status=?", "progress=?", "title=?", "author=?", "duration=?",
                      "text=?", "summary=?", "error=?", "model=?", "language=?"]
            values = [r["status"], r["progress"] or "", r["title"] or "", r["author"] or "",
                      float(r["duration"] or 0), r["text"] or "", r["summary"] or "",
                      r["error"] or "", r["model"] or "base", r["language"] or "zh"]
            if extras.get("completed_at"):
                fields.append("completed_at=CURRENT_TIMESTAMP")
            conn.execute(
                f"UPDATE processed_videos SET {', '.join(fields)} WHERE vid=?",
                values + [r["vid"]],
            )
        if sync_rows:
            print(f"  synced {len(sync_rows)} completed/failed tasks -> processed_videos")
    except Exception as e:
        print(f"  WARN: processed_videos state sync skipped: {e}")

    _set_user_version(conn, SCHEMA_VERSION)
    conn.execute("PRAGMA foreign_keys = ON")


def init_db():
    with get_db() as conn:
        cur_ver = _get_user_version(conn)
        if cur_ver < SCHEMA_VERSION:
            _migrate_v0_to_v5(conn)
        else:
            _ensure_v5_tables(conn)
            _ensure_default_users(conn)
        conn.commit()


def update_master_and_tasks(vid: str, **kwargs):
    """
    同时更新 processed_videos 主表，以及所有 vid 相同的 tasks 行。
    当 status=completed 时还设置 completed_at。
    """
    with get_db() as conn:
        master_fields = [f"{k}=?" for k in kwargs.keys()]
        master_values = list(kwargs.values())
        if kwargs.get("status") == "completed":
            master_fields.append("completed_at=CURRENT_TIMESTAMP")
        conn.execute(
            f"UPDATE processed_videos SET {', '.join(master_fields)} WHERE vid=?",
            master_values + [vid],
        )

        task_fields = [f"{k}=?" for k in kwargs.keys()]
        task_fields.append("updated_at=CURRENT_TIMESTAMP")
        task_values = list(kwargs.values()) + [vid]
        conn.execute(
            f"UPDATE tasks SET {', '.join(task_fields)} WHERE vid=?",
            task_values,
        )
        conn.commit()


def update_task(task_id: str, **kwargs):
    """Backward compat alias: 按 task_id 反查 vid，再走双表同步。"""
    with get_db() as conn:
        row = conn.execute("SELECT vid FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row and row["vid"]:
        update_master_and_tasks(row["vid"], **kwargs)
    else:
        with get_db() as conn:
            fields = [f"{k}=?" for k in kwargs.keys()]
            fields.append("updated_at=CURRENT_TIMESTAMP")
            values = list(kwargs.values()) + [task_id]
            conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id=?", values)
            conn.commit()


def extract_video_url(video_id: str) -> tuple:
    url = f"https://www.iesdouyin.com/share/video/{video_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15",
        "Referer": "https://www.douyin.com/",
    }
    session = get_cookies_session()
    resp = session.get(url, headers=headers, timeout=15)
    match = re.search(r'window\._ROUTER_DATA\s*=\s*({.*?})\s*</script>', resp.text, re.DOTALL)
    if not match:
        raise Exception("Video data not found")
    data = json.loads(match.group(1))
    item_list = (
        data.get("loaderData", {})
            .get("video_(id)/page", {})
            .get("videoInfoRes", {})
            .get("item_list", [])
    )
    if not item_list:
        raise Exception("Video empty")
    item = item_list[0]
    url_list = item.get("video", {}).get("play_addr", {}).get("url_list", [])
    if not url_list:
        raise Exception("No URL")
    return url_list[0].replace("/playwm/", "/play/"), {
        "title": item.get("desc", ""),
        "author": item.get("author", {}).get("nickname", ""),
        "duration": item.get("music", {}).get("duration", 0) / 1000,
    }


def download_video(url: str, path: str):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.douyin.com/"}
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        with open(path, "wb") as f:
            while True:
                chunk = r.read(8192)
                if not chunk:
                    break
                f.write(chunk)


def _ytdlp_binary():
    here = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(here, "venv", "bin", "yt-dlp")
    if os.path.isfile(candidate):
        return candidate
    return shutil.which("yt-dlp")


def extract_and_download_via_ytdlp(share_url: str, out_path: str) -> dict:
    yt = _ytdlp_binary()
    if not yt:
        raise Exception("yt-dlp 未安装或未找到，无法作为兜底下载器")

    base_args = [yt, "--no-playlist", "--no-warnings", "--quiet"]
    if os.path.exists(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 0:
        base_args += ["--cookies", COOKIE_PATH]

    info_args = base_args + ["-J", "--skip-download", share_url]
    try:
        proc = subprocess.run(info_args, check=True, capture_output=True, text=True, timeout=90)
        info = json.loads(proc.stdout)
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip().splitlines()[-5:]
        msg = "yt-dlp 解析失败: " + " | ".join(stderr) if stderr else f"yt-dlp exit {e.returncode}"
        if "cookies" in msg.lower() or "Fresh cookies" in (e.stderr or ""):
            msg += "（请先在本机导出抖音 cookies.txt 并上传到服务器 cookies.txt）"
        raise Exception(msg) from e

    title = (info.get("title") or "").strip()
    uploader = (info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
    duration = float(info.get("duration") or 0)

    ext = (info.get("ext") or "mp4").lstrip(".")
    final_target = (
        out_path if out_path.lower().endswith(f".{ext}")
        else os.path.splitext(out_path)[0] + f".{ext}"
    )

    dl_args = base_args + [
        "-f", "best[ext=mp4]/best[ext=mov]/best",
        "-o", final_target,
        "--no-part",
        "--no-overwrites",
        share_url,
    ]
    try:
        subprocess.run(dl_args, check=True, capture_output=True, text=True, timeout=1200)
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip().splitlines()[-5:]
        raise Exception("yt-dlp 下载失败: " + " | ".join(stderr)) from e

    if not os.path.isfile(final_target) or os.path.getsize(final_target) < 10 * 1024:
        raise Exception(f"yt-dlp 下载后文件不存在或过小: {final_target}")

    if final_target != out_path:
        os.replace(final_target, out_path)

    return {"title": title, "author": uploader, "duration": duration}


def process_master(vid, url, model="base", language="zh"):
    work_dir = None
    try:
        url = normalize_douyin_url(url)
        if not vid:
            vid = extract_vid(url)
        work_dir = tempfile.mkdtemp(prefix=f"dy_{vid}_")
        update_master_and_tasks(vid, status="downloading", progress="获取视频...",
                                model=model, language=language)

        vid_m = re.search(r'/video/(\d+)', url)
        meta = None
        video_path = os.path.join(work_dir, f"{vid}.mp4")

        try:
            update_master_and_tasks(vid, progress="解析视频(way1/iesdouyin)...")
            if vid_m:
                raw_url, meta = extract_video_url(vid)
                update_master_and_tasks(
                    vid, status="downloading",
                    progress="下载视频(way1)...",
                    title=(meta or {}).get("title", ""),
                    author=(meta or {}).get("author", ""),
                    duration=(meta or {}).get("duration", 0),
                )
                download_video(raw_url, video_path)
            else:
                raise Exception("URL 中没有 /video/{id}，跳过 way1")
        except Exception as way1_err:
            print(f"[vid {vid}] way1/iesdouyin 失败: {way1_err}，切换 way2/yt-dlp")
            update_master_and_tasks(vid, progress="解析视频(way2/yt-dlp)...")
            meta = extract_and_download_via_ytdlp(url, video_path)
            update_master_and_tasks(
                vid, status="downloading",
                progress="下载视频(way2/yt-dlp)...",
                title=meta.get("title", ""),
                author=meta.get("author", ""),
                duration=meta.get("duration", 0),
            )

        if not os.path.isfile(video_path) or os.path.getsize(video_path) < 10 * 1024:
            raise Exception(f"下载后视频文件异常: {video_path}")

        update_master_and_tasks(vid, status="extracting", progress="提取音频...")
        audio_path = os.path.join(work_dir, "audio.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-i", video_path, "-vn",
             "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", audio_path],
            check=True, capture_output=True,
        )

        update_master_and_tasks(vid, status="transcribing", progress="语音识别...")
        model_key = model or "base"
        if model_key not in _models:
            _models[model_key] = whisper.load_model(model_key)
        result = _models[model_key].transcribe(audio_path, language=language or "zh", verbose=False)

        update_master_and_tasks(
            vid, text=result["text"],
            status="summarizing", progress="生成总结...",
        )
        summary = summarize_text(result["text"])

        update_master_and_tasks(vid, status="completed", progress="完成", summary=summary)
        print(f"[vid {vid}] completed")
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        update_master_and_tasks(vid, status="failed", error=err, progress=err[:200])
        print(f"[vid {vid}] FAIL: {err}")
    finally:
        if work_dir:
            subprocess.run(["rm", "-rf", work_dir])


def process_task(task_id, url, user_id):
    """V4 backward-compat wrapper: 从 tasks 反查 vid 后走 process_master。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT vid, model, language FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
    vid = (row or {}).get("vid") or extract_vid(url)
    model = (row or {}).get("model") or "base"
    language = (row or {}).get("language") or "zh"
    process_master(vid, url, model, language)


import urllib.parse


def fetch_latest_videos(sec_uid: str) -> list:
    session = get_cookies_session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": f"https://www.douyin.com/user/{sec_uid}",
    }
    session.headers.update(headers)

    try:
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"  Scraping {url}...")
        resp = session.get(url, timeout=15)
        html = resp.text
        match = re.search(r'id="RENDER_DATA".*?>(.*?)</script>', html, re.DOTALL)
        if match:
            raw_data = match.group(1)
            data = json.loads(urllib.parse.unquote(raw_data))
            for v in data.values():
                if isinstance(v, dict) and "post" in v:
                    post_list = v["post"].get("list", [])
                    if post_list:
                        print(f"  Found {len(post_list)} videos in RENDER_DATA")
                        return [i.get("aweme_id") for i in post_list if i.get("aweme_id")]
    except Exception as e:
        print(f"  Scraping failed: {e}")

    try:
        url_api = f"https://www.iesdouyin.com/web/api/v2/aweme/post/?sec_uid={sec_uid}&count=10"
        resp = session.get(url_api, timeout=10)
        data = resp.json()
        if data.get("status_code") == 0:
            return [i.get("aweme_id") for i in data.get("aweme_list", [])]
        else:
            print(f"  API returned: {data.get('status_msg')}")
    except Exception as e:
        print(f"  API fallback failed: {e}")

    return []


def _build_summary_messages(text: str):
    system_prompt = "你是一名擅长中文内容摘要的助手。请严格按照要求总结抖音视频转录文本，语言精炼、信息准确。"
    user_prompt = (
        f"请用中文总结以下抖音视频的转录内容。要求：\n"
        f"1. 一句话概括核心主题\n"
        f"2. 列出3个关键点（用 1) 2) 3) 编号）\n"
        f"3. 提炼金句（如有则用「」括起，没有则写「无」）\n\n"
        f"内容：\n{text[:3000]}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def summarize_text(text: str) -> str:
    if not text:
        return ""
    messages = _build_summary_messages(text)
    errors: list[str] = []

    # 1) 优先 SMAX（用户指定 qwen3.8-flash + reasoning_effort=xhigh）
    if SMAX_API_KEY:
        try:
            payload = {
                "model": SMAX_MODEL,
                "stream": False,
                "reasoning_effort": SMAX_REASONING_EFFORT,
                "messages": messages,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {SMAX_API_KEY}",
            }
            resp = requests.post(SMAX_URL, json=payload, headers=headers, timeout=SMAX_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices") or []
                if choices:
                    return choices[0]["message"]["content"]
                errors.append(f"SMAX 无 choices: {str(data)[:200]}")
            else:
                errors.append(f"SMAX HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as e:
            errors.append(f"SMAX 异常: {str(e)}")

    # 2) 回退: 阿里云百炼 DashScope (qwen3.7-plus)
    if DASHSCOPE_API_KEY:
        try:
            payload = {
                "model": DASHSCOPE_MODEL,
                "stream": False,
                "temperature": 0.7,
                "max_tokens": 500,
                "messages": messages,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {DASHSCOPE_API_KEY}",
            }
            resp = requests.post(DASHSCOPE_URL, json=payload, headers=headers, timeout=60)
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices") or []
                if choices:
                    return choices[0]["message"]["content"]
                errors.append(f"DashScope 无 choices: {str(data)[:200]}")
            else:
                errors.append(f"DashScope HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as e:
            errors.append(f"DashScope 异常: {str(e)}")

    if not errors:
        return "总结失败: 未配置任何可用的 LLM API Key (SMAX 或 DASHSCOPE_API_KEY)"
    return "总结失败: " + " | ".join(errors)


def check_users():
    """
    按 system_user_id 分组扫描 followed_accounts：
      - 更新 followed_accounts.last_check_time
      - 新视频: processed_videos INSERT OR IGNORE
      - 该用户尚未有该 vid 的 tasks 行 -> INSERT tasks 一条
    """
    with get_db() as conn:
        user_groups = conn.execute(
            """SELECT system_user_id, sec_uid, nickname, last_check_time
               FROM followed_accounts ORDER BY system_user_id, sec_uid"""
        ).fetchall()
    if not user_groups:
        return

    by_su: dict[str, list] = {}
    for u in user_groups:
        by_su.setdefault(u["system_user_id"], []).append(u)

    for system_user_id, accounts in by_su.items():
        print(f"\n[check_users] system_user_id={system_user_id}, accounts={len(accounts)}")
        for acc in accounts:
            sec_uid = acc["sec_uid"]
            try:
                print(f"  Scanning account {acc['nickname'] or sec_uid} ...")
                with get_db() as conn:
                    conn.execute(
                        "UPDATE followed_accounts SET last_check_time=? WHERE sec_uid=?",
                        (time.time(), sec_uid),
                    )
                    conn.commit()

                video_ids = fetch_latest_videos(sec_uid)
                if not video_ids:
                    print(f"    No videos found or API blocked.")
                    continue

                with get_db() as conn:
                    existing_rows = conn.execute(
                        "SELECT vid FROM tasks WHERE system_user_id=? AND followed_sec_uid=?",
                        (system_user_id, sec_uid),
                    ).fetchall()
                    existing_vids = {r["vid"] for r in existing_rows if r["vid"]}

                for v in video_ids:
                    full_url = f"https://www.douyin.com/video/{v}"
                    vid = extract_vid(full_url)
                    if vid in existing_vids:
                        continue
                    print(f"    Found new video: {v}")
                    with get_db() as conn:
                        try:
                            conn.execute(
                                "INSERT OR IGNORE INTO processed_videos (vid, url) VALUES (?, ?)",
                                (vid, full_url),
                            )
                            existing_vids.add(vid)
                        except sqlite3.IntegrityError:
                            pass
                        try:
                            task_id = str(uuid.uuid4())[:8]
                            conn.execute(
                                """INSERT OR IGNORE INTO tasks
                                   (id, system_user_id, vid, url, followed_sec_uid, status, progress)
                                   VALUES (?, ?, ?, ?, ?, 'pending', '等待处理')""",
                                (task_id, system_user_id, vid, full_url, sec_uid),
                            )
                            conn.commit()
                        except sqlite3.IntegrityError:
                            pass
            except Exception as e:
                print(f"  Error scanning {sec_uid}: {e}")


def main():
    print(f"Worker v5.0 started. DB={DB_PATH}")
    setup_signals()
    init_db()
    last_check = 0
    while _running:
        try:
            with get_db() as conn:
                row = conn.execute(
                    """SELECT vid, url, model, language
                       FROM processed_videos
                       WHERE status IN ('pending','downloading','extracting','transcribing','summarizing')
                       ORDER BY created_at ASC LIMIT 1"""
                ).fetchone()

            if row:
                print(f"Processing vid={row['vid']} status=pending url={row['url']}")
                process_master(row["vid"], row["url"], row["model"], row["language"])
                continue

            now = time.time()
            if now - last_check > CHECK_INTERVAL:
                print("\nChecking users for updates...")
                check_users()
                last_check = now
                continue

            time.sleep(5)
        except Exception as e:
            print(f"Loop error: {e}")
            time.sleep(10)


if __name__ == "__main__":
    main()
