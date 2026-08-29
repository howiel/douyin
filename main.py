#!/usr/bin/env python3
"""
Douyin Transcribe Service v4.1 - API + Web UI
Manages tasks, users, and summaries.
"""

import os
import json
import sqlite3
import re
import requests
import http.cookiejar
from contextlib import contextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI(title="Douyin Transcribe Service", version="4.1.0")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)) or ".", "tasks.db")
COOKIE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")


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


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                sec_uid TEXT PRIMARY KEY,
                nickname TEXT,
                avatar TEXT,
                last_check_time REAL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                user_id TEXT REFERENCES users(sec_uid),
                status TEXT DEFAULT 'pending',
                progress TEXT DEFAULT '',
                title TEXT DEFAULT '',
                author TEXT DEFAULT '',
                text TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                error TEXT DEFAULT '',
                duration REAL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                model TEXT DEFAULT 'base',
                language TEXT DEFAULT 'zh'
            )
        """)
        columns = [row['name'] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        if 'user_id' not in columns:
            try:
                conn.execute("ALTER TABLE tasks ADD COLUMN user_id TEXT REFERENCES users(sec_uid)")
            except Exception:
                pass
        if 'summary' not in columns:
            try:
                conn.execute("ALTER TABLE tasks ADD COLUMN summary TEXT DEFAULT ''")
            except Exception:
                pass
        conn.commit()
    print(f"Database: {DB_PATH}")


init_db()


class UserRequest(BaseModel):
    url: str


class TaskRequest(BaseModel):
    url: str
    model: str = "base"
    language: str = "zh"


# ========== API Routes ==========

@app.post("/api/users")
def add_user(req: UserRequest):
    match = re.search(r'user/([^?/]+)', req.url)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid user URL")
    sec_uid = match.group(1)

    with get_db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE sec_uid=?", (sec_uid,)).fetchone():
            raise HTTPException(status_code=400, detail="User already followed")

        try:
            user_info = fetch_user_info(sec_uid)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to fetch user info: {str(e)}")

        conn.execute(
            "INSERT INTO users (sec_uid, nickname, avatar, last_check_time) VALUES (?, ?, ?, 0)",
            (sec_uid, user_info['nickname'], user_info['avatar'])
        )
        conn.commit()
    return {"message": "User added", "nickname": user_info['nickname']}


@app.get("/api/users")
def list_users():
    with get_db() as conn:
        users = conn.execute("""
            SELECT u.*, 
                   (SELECT COUNT(*) FROM tasks WHERE user_id=u.sec_uid) as video_count,
                   (SELECT MAX(created_at) FROM tasks WHERE user_id=u.sec_uid) as last_update
            FROM users u 
            ORDER BY u.created_at DESC
        """).fetchall()
        return [dict(r) for r in users]


@app.delete("/api/users/{sec_uid}")
def delete_user(sec_uid: str):
    with get_db() as conn:
        conn.execute("DELETE FROM users WHERE sec_uid=?", (sec_uid,))
        conn.commit()
    return {"message": "Unfollowed"}


@app.get("/api/videos")
def list_videos(limit: int = 50):
    with get_db() as conn:
        rows = conn.execute(f"""
            SELECT id, url, user_id, status, progress, title, author, duration, 
                   created_at, updated_at, summary, error
            FROM tasks 
            ORDER BY created_at DESC 
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/check_users")
def trigger_check():
    """Manually trigger user scan"""
    from worker import check_users as worker_check
    try:
        worker_check()
        return {"message": "Scan triggered"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/submit")
def submit_task(req: TaskRequest):
    import uuid
    task_id = str(uuid.uuid4())[:8]
    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks (id, url, model, language, status, progress) VALUES (?, ?, ?, ?, 'pending', '等待处理')",
            (task_id, req.url, req.model, req.language)
        )
        conn.commit()
    return {"task_id": task_id, "status": "pending", "message": "Task submitted"}


@app.get("/api/status/{task_id}")
def get_task_status(task_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Task not found")
        return dict(row)


@app.get("/api/tasks")
def list_tasks():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, url, status, progress, title, author, duration, created_at, updated_at, summary "
            "FROM tasks WHERE user_id IS NULL ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
        return [dict(r) for r in rows]


@app.get("/health")
def health():
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM tasks WHERE status='pending'").fetchone()[0]
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return {
        "status": "ok",
        "tasks": {"total": total, "pending": pending},
        "users": users
    }


# ========== Helper to fetch user info from Douyin ==========

def fetch_user_info(sec_uid: str) -> dict:
    # Method 1: Mobile API (Works best with cookies)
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
def index():
    return HTMLResponse(content=HTML_TEMPLATE)


@app.get("/task/{task_id}", response_class=HTMLResponse)
def task_detail(task_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return HTMLResponse(content="<h1>Task not found</h1>", status_code=404)
        content = DETAIL_TEMPLATE.replace("/* TASK_JSON_PLACEHOLDER */", json.dumps(dict(row)))
        return HTMLResponse(content=content)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>抖音视频监控</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f172a; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 900px; margin: 0 auto; padding: 20px; }
h1 { font-size: 1.5rem; margin-bottom: 20px; color: #38bdf8; display:flex; align-items:center; gap:10px; }
.tabs { display:flex; gap:10px; margin-bottom:20px; border-bottom:1px solid #334155; }
.tab { padding:10px 20px; cursor:pointer; color:#94a3b8; border-bottom:2px solid transparent; transition:0.2s; }
.tab.active { color:#38bdf8; border-color:#38bdf8; }
.content-section { display:none; }
.content-section.active { display:block; }
.card { background:#1e293b; border-radius:12px; padding:16px; margin-bottom:12px; border:1px solid #334155; display:flex; gap:12px; align-items:start; }
.card-img { width:48px; height:48px; border-radius:50%; object-fit:cover; background:#334155; }
.card-body { flex:1; }
.card-title { font-weight:600; font-size:14px; margin-bottom:4px; cursor:pointer; color:#e2e8f0; }
.card-title:hover { color:#38bdf8; }
.card-meta { color:#64748b; font-size:12px; }
.badge { display:inline-block; padding:2px 8px; border-radius:10px; font-size:11px; font-weight:600; margin-left:6px; }
.badge-pending { background:#f59e0b22; color:#f59e0b; }
.badge-completed { background:#22c55e22; color:#22c55e; }
.badge-failed { background:#ef444422; color:#ef4444; }
.badge-downloading { background:#3b82f622; color:#3b82f6; }
.input-group { background:#1e293b; padding:16px; border-radius:12px; margin-bottom:20px; display:flex; gap:10px; border:1px solid #334155; }
input { flex:1; padding:10px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#e2e8f0; }
.btn { padding:10px 16px; border-radius:8px; border:none; font-weight:600; cursor:pointer; background:#38bdf8; color:#0f172a; }
.btn:hover { background:#7dd3fc; }
.btn-sm { padding:6px 12px; font-size:12px; }
.btn-danger { background:#ef4444; color:white; }
.summary-box { padding:8px 0; margin-top:8px; font-size:13px; line-height:1.8; white-space:pre-wrap; color:#cbd5e1; }
.empty { text-align:center; padding:40px; color:#475569; }
@keyframes spin { to { transform: rotate(360deg); } }
.spinner { display:inline-block; width:14px; height:14px; border:2px solid #38bdf8; border-top-color:transparent; border-radius:50%; animation:spin 0.8s linear infinite; vertical-align:middle; margin-right:6px; }
.toast { position:fixed; bottom:20px; right:20px; background:#22c55e; color:white; padding:12px 20px; border-radius:8px; z-index:100; transform:translateY(100px); opacity:0; transition:0.3s; }
.toast.show { transform:translateY(0); opacity:1; }
.toast.error { background:#ef4444; }
</style>
</head>
<body>
<div class="container">
  <h1>📺 抖音监控中心</h1>
  <div class="tabs">
    <div class="tab active" onclick="switchTab('videos')">🎬 视频列表</div>
    <div class="tab" onclick="switchTab('users')">👥 关注列表</div>
  </div>
  
  <div id="videos" class="content-section active">
    <div id="videoList"><div class="empty">加载中...</div></div>
  </div>

  <div id="users" class="content-section">
    <div class="input-group">
      <input type="text" id="userUrl" placeholder="粘贴抖音用户主页链接...">
      <button class="btn" onclick="addUser()">添加关注</button>
      <button class="btn" style="background:#475569" onclick="checkUsers()">🔄 立即检查</button>
    </div>
    <div id="userList"><div class="empty">暂无关注</div></div>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
const API = location.origin;

function showToast(msg, err) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast' + (err?' error':'');
  setTimeout(() => t.classList.add('show'), 10);
  setTimeout(() => t.classList.remove('show'), 3000);
}

function switchTab(id) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.content-section').forEach(s => s.classList.remove('active'));
  document.querySelector(`.tab[onclick="switchTab('${id}')"]`).classList.add('active');
  document.getElementById(id).classList.add('active');
  if (id === 'users') loadUsers(); else loadVideos();
}

async function addUser() {
  const url = document.getElementById('userUrl').value.trim();
  if (!url) { showToast('请输入链接', true); return; }
  try {
    const res = await fetch(API + '/api/users', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({url})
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
    const res = await fetch(API + '/api/users');
    const users = await res.json();
    if (!users.length) { list.innerHTML = '<div class="empty">暂无关注</div>'; return; }
    list.innerHTML = users.map(u => `
      <div class="card">
        <img class="card-img" src="${u.avatar || ''}" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect width=%22100%%22 height=%22100%%22 fill=%22%23334155%22/></svg>'">
        <div class="card-body">
          <div class="card-title">${u.nickname} <span class="badge badge-pending">${u.video_count} 视频</span></div>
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
  if(!confirm('确定取关？不会删除已保存的视频')) return;
  await fetch(API + '/api/users/' + uid, {method: 'DELETE'});
  loadUsers();
}

async function checkUsers() {
  try {
    showToast('正在检查新视频...');
    await fetch(API + '/api/check_users', {method: 'POST'});
    showToast('检查完成，请刷新视频列表');
    loadUsers();
    switchTab('videos');
  } catch(e) { showToast('检查失败', true); }
}

async function loadVideos() {
  const list = document.getElementById('videoList');
  try {
    const res = await fetch(API + '/api/videos');
    const videos = await res.json();
    if (!videos.length) { list.innerHTML = '<div class="empty">暂无视频记录</div>'; return; }
    list.innerHTML = videos.map(v => {
      const sc = 'badge-' + v.status;
      const st = {pending:'等待中',downloading:'下载中',completed:'已完成',failed:'失败'}[v.status] || v.status;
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

setInterval(() => {
  if(document.getElementById('videos').classList.contains('active')) loadVideos();
}, 5000);

loadVideos();
</script>
</body>
</html>"""

DETAIL_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>任务详情</title>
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
</style>
</head>
<body>
<div class="container">
  <a href="/" class="back-link">← 返回列表</a>
  <h1 id="taskTitle">加载中...</h1>
  <div class="info-grid" id="infoGrid"></div>
  <div id="resultSection"></div>
</div>
<div class="toast" id="toast"></div>
<script>
const task = /* TASK_JSON_PLACEHOLDER */;
function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast';
  setTimeout(() => t.classList.add('show'), 10);
  setTimeout(() => t.classList.remove('show'), 3000);
}
function render() {
  document.getElementById('taskTitle').textContent = task.title || '未命名';
  document.getElementById('infoGrid').innerHTML = `
    <div class="info-card"><div class="info-label">状态</div><div class="info-value"><span class="badge badge-${task.status}">${task.status}</span></div></div>
    <div class="info-card"><div class="info-label">作者</div><div class="info-value">${task.author || '-'}</div></div>
    <div class="info-card"><div class="info-label">时长</div><div class="info-value">${task.duration ? Math.floor(task.duration)+'s' : '-'}</div></div>
    <div class="info-card"><div class="info-label">进度</div><div class="info-value">${task.progress || '-'}</div></div>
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
    rs.innerHTML = `<div class="box"><h2>⏳ 处理中...</h2><p>${task.progress}</p></div>`;
  }
}
function downloadTxt() {
  const blob = new Blob([task.text], {type: 'text/plain;charset=utf-8'});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = (task.title||task.id)+'.txt';
  a.click();
}
if(['pending','downloading','extracting','transcribing'].includes(task.status)) {
  setInterval(async () => {
    const res = await fetch(location.origin + '/api/status/' + task.id);
    Object.assign(task, await res.json()); render();
  }, 3000);
}
render();
</script>
</body>
</html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
