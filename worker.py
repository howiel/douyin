#!/usr/bin/env python3
"""
Douyin Worker v4.1
- Polls pending tasks
- Checks followed users for new videos every 30 mins
- Downloads, Transcribes, Summarizes via DeepSeek
"""

import os
import re
import json
import ssl
import sqlite3
import subprocess
import tempfile
import time
import signal
import sys
import requests
import urllib.request
import http.cookiejar
from pathlib import Path
from contextlib import contextmanager

import whisper

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tasks.db")
COOKIE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

ssl._create_default_https_context = ssl._create_unverified_context

# 阿里云百炼 DashScope LLM 配置
# 参考: AliyunAPIClient.java
#   URL  : https://coding.dashscope.aliyuncs.com/v1/chat/completions
#   模型 : qwen3.7-plus（可切换 qwen3.6-plus / kimi-k2.5 / glm-5 / MiniMax-M2.5）
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", os.getenv("ALIYUN_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")))
DASHSCOPE_URL = os.getenv("DASHSCOPE_URL", "https://coding.dashscope.aliyuncs.com/v1/chat/completions")
DASHSCOPE_MODEL = os.getenv("DASHSCOPE_MODEL", "qwen3.7-plus")
CHECK_INTERVAL = 30 * 60  # 30 minutes

_running = True
_models = {}

def signal_handler(sig, frame):
    global _running
    print("\nStopping worker...")
    _running = False


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try: yield conn
    finally: conn.close()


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
        except Exception: pass
    return session


def update_task(task_id: str, **kwargs):
    with get_db() as conn:
        fields = [f"{k}=?" for k in kwargs.keys()]
        fields.append("updated_at=CURRENT_TIMESTAMP")
        values = list(kwargs.values()) + [task_id]
        conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id=?", values)
        conn.commit()


def extract_video_url(video_id: str) -> tuple:
    url = f"https://www.iesdouyin.com/share/video/{video_id}"
    headers = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15", "Referer": "https://www.douyin.com/"}
    session = get_cookies_session()
    resp = session.get(url, headers=headers, timeout=15)
    match = re.search(r'window\._ROUTER_DATA\s*=\s*({.*?})\s*</script>', resp.text, re.DOTALL)
    if not match: raise Exception("Video data not found")
    data = json.loads(match.group(1))
    item_list = data.get("loaderData", {}).get("video_(id)/page", {}).get("videoInfoRes", {}).get("item_list", [])
    if not item_list: raise Exception("Video empty")
    item = item_list[0]
    url_list = item.get("video", {}).get("play_addr", {}).get("url_list", [])
    if not url_list: raise Exception("No URL")
    return url_list[0].replace("/playwm/", "/play/"), {
        "title": item.get("desc", ""),
        "author": item.get("author", {}).get("nickname", ""),
        "duration": item.get("music", {}).get("duration", 0) / 1000
    }


def download_video(url: str, path: str):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.douyin.com/"})
    with urllib.request.urlopen(req, timeout=600) as r:
        with open(path, "wb") as f:
            while True:
                chunk = r.read(8192)
                if not chunk: break
                f.write(chunk)


import urllib.parse

def fetch_latest_videos(sec_uid: str) -> list:
    """Get latest video IDs from user profile by scraping www.douyin.com"""
    session = get_cookies_session()
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Referer': f'https://www.douyin.com/user/{sec_uid}'
    }
    session.headers.update(headers)
    
    # Method 1: Scrape RENDER_DATA from main site
    try:
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"  Scraping {url}...")
        resp = session.get(url, timeout=15)
        html = resp.text
        
        match = re.search(r'id="RENDER_DATA".*?>(.*?)</script>', html, re.DOTALL)
        if match:
            raw_data = match.group(1)
            data = json.loads(urllib.parse.unquote(raw_data))
            print(f"  Parsed RENDER_DATA keys: {list(data.keys())[:3]}")
            
            for k, v in data.items():
                if isinstance(v, dict) and 'post' in v:
                    post_list = v['post'].get('list', [])
                    if post_list:
                        print(f"  Found {len(post_list)} videos in RENDER_DATA")
                        return [item.get('aweme_id') for item in post_list if item.get('aweme_id')]
        else:
            print("  No RENDER_DATA in HTML.")
    except Exception as e:
        print(f"  Scraping failed: {e}")

    # Method 2: Fallback API
    try:
        url_api = f"https://www.iesdouyin.com/web/api/v2/aweme/post/?sec_uid={sec_uid}&count=10"
        resp = session.get(url_api, timeout=10)
        data = resp.json()
        if data.get('status_code') == 0:
            return [item.get('aweme_id') for item in data.get('aweme_list', [])]
        else:
            print(f"  API returned: {data.get('status_msg')}")
    except Exception as e:
        print(f"  API fallback failed: {e}")

    return []


def summarize_text(text: str) -> str:
    """调用阿里云百炼 DashScope 总结转录内容，参考 AliyunAPIClient.java"""
    if not text:
        return ""
    if not DASHSCOPE_API_KEY:
        return "总结失败: 未配置 DASHSCOPE_API_KEY / ALIYUN_API_KEY 环境变量"

    system_prompt = "你是一名擅长中文内容摘要的助手。请严格按照要求总结抖音视频转录文本，语言精炼、信息准确。"
    user_prompt = (
        f"请用中文总结以下抖音视频的转录内容。要求：\n"
        f"1. 一句话概括核心主题\n"
        f"2. 列出3个关键点（用 1) 2) 3) 编号）\n"
        f"3. 提炼金句（如有则用「」括起，没有则写「无」）\n\n"
        f"内容：\n{text[:3000]}"
    )

    try:
        payload = {
            "model": DASHSCOPE_MODEL,
            "stream": False,
            "temperature": 0.7,
            "max_tokens": 500,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user",   "content": user_prompt},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {DASHSCOPE_API_KEY}",
        }
        resp = requests.post(DASHSCOPE_URL, json=payload, headers=headers, timeout=60)
        if resp.status_code != 200:
            return f"总结失败: HTTP {resp.status_code} {resp.text[:200]}"
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return f"总结失败: 无 choices 返回 {str(data)[:200]}"
        return choices[0]["message"]["content"]
    except Exception as e:
        return f"总结失败: {str(e)}"


def process_task(task_id, url, user_id):
    work_dir = None
    try:
        work_dir = tempfile.mkdtemp(prefix=f"dy_{task_id}_")
        update_task(task_id, status="downloading", progress="获取视频...")
        
        vid = re.search(r'/video/(\d+)', url).group(1)
        video_url, meta = extract_video_url(vid)
        update_task(task_id, status="downloading", progress="下载中...", title=meta['title'], author=meta['author'], duration=meta['duration'])
        
        video_path = os.path.join(work_dir, f"{vid}.mp4")
        download_video(video_url, video_path)
        
        update_task(task_id, status="extracting", progress="提取音频...")
        audio_path = os.path.join(work_dir, "audio.wav")
        subprocess.run(["ffmpeg", "-y", "-i", video_path, "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", audio_path], check=True, capture_output=True)
        
        update_task(task_id, status="transcribing", progress="语音识别...")
        if 'base' not in _models: _models['base'] = whisper.load_model('base')
        result = _models['base'].transcribe(audio_path, language="zh", verbose=False)
        
        update_task(task_id, text=result['text'], status="summarizing", progress="生成总结...")
        summary = summarize_text(result['text'])
        
        update_task(task_id, status="completed", progress="完成", summary=summary)
    except Exception as e:
        update_task(task_id, status="failed", error=str(e), progress=str(e))
    finally:
        if work_dir: subprocess.run(["rm", "-rf", work_dir])


def check_users():
    """Scan all followed users for new videos"""
    with get_db() as conn:
        users = conn.execute("SELECT sec_uid FROM users").fetchall()
        if not users: return

    for u in users:
        uid = u['sec_uid']
        try:
            print(f"\nScanning user {uid}...")
            with get_db() as conn:
                conn.execute("UPDATE users SET last_check_time=? WHERE sec_uid=?", (time.time(), uid))
                conn.commit()

            video_ids = fetch_latest_videos(uid)
            if not video_ids: 
                print(f"  No new videos found or API blocked.")
                continue

            with get_db() as conn:
                existing = [r['url'] for r in conn.execute("SELECT url FROM tasks WHERE user_id=?", (uid,)).fetchall()]

            for vid in video_ids:
                full_url = f"https://www.douyin.com/video/{vid}"
                if full_url not in existing:
                    print(f"  Found new video: {vid}")
                    import uuid
                    task_id = str(uuid.uuid4())[:8]
                    conn.execute(
                        "INSERT INTO tasks (id, url, user_id, status, progress) VALUES (?, ?, ?, 'pending', '等待处理')",
                        (task_id, full_url, uid)
                    )
                    conn.commit()
        except Exception as e:
            print(f"  Error scanning {uid}: {e}")


def main():
    print("Worker v4.1 started.")
    setup_signals()
    last_check = 0
    while _running:
        try:
            # 1. Check for pending tasks
            with get_db() as conn:
                row = conn.execute("SELECT id, url, user_id FROM tasks WHERE status='pending' ORDER BY created_at LIMIT 1").fetchone()
            
            if row:
                print(f"Processing task {row['id']}...")
                process_task(row['id'], row['url'], row['user_id'])
                continue

            # 2. Check users if interval passed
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
