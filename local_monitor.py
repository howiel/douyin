#!/usr/bin/env python3
"""
Douyin Local Monitor (Mac/Ubuntu Edition) - v5.0 (Single Run Mode)
由外部 Shell 脚本调度，每次只执行一轮检查，完成后自动退出。
v5: 支持系统用户隔离 (LOCAL_USER_ID 环境变量或默认用户)，提交任务时携带 user_id。
"""

import os
import json
import time
import re
import hashlib
import asyncio
import requests
from playwright.async_api import async_playwright

SERVER_URL = os.getenv("SERVER_URL", "https://c.ppchatapp.com")
HISTORY_FILE = os.path.join(os.path.dirname(__file__), "monitor_history.json")
PROFILE_DIR = os.path.expanduser("~/.douyin-playwright-profile")

SYSTEM_USER_SALT = "douyin-service:v5:system-user"

def _gen_system_user_id(name: str) -> str:
    raw = f"{SYSTEM_USER_SALT}|{str(name or '').strip()}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]

LOCAL_USER_NAME = os.getenv("LOCAL_USER_NAME", "默认用户").strip()
LOCAL_USER_ID = os.getenv("LOCAL_USER_ID", "").strip() or _gen_system_user_id(LOCAL_USER_NAME)
SYSTEM_USER_HEADER = {"X-User-Id": LOCAL_USER_ID}

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, 'r') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_history(history):
    with open(HISTORY_FILE, 'w') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def get_watched_users():
    try:
        resp = requests.get(
            f"{SERVER_URL}/api/users", timeout=10, headers=SYSTEM_USER_HEADER
        )
        if resp.status_code == 200:
            users = resp.json()
            print(
                f"[同步 (user={LOCAL_USER_NAME} id={LOCAL_USER_ID[:8]}..)] "
                f"找到 {len(users)} 个监控目标。"
            )
            return users
        else:
            print(f"[错误] 无法连接服务器获取用户列表: {resp.status_code}")
            return []
    except Exception as e:
        print(f"[错误] 服务器连接失败: {e}")
        return []


def submit_video(video_url, sec_uid):
    try:
        resp = requests.post(
            f"{SERVER_URL}/api/submit",
            json={"url": video_url, "model": "base", "user_id": LOCAL_USER_ID},
            headers=SYSTEM_USER_HEADER,
            timeout=10,
        )
        if resp.status_code == 200:
            task = resp.json()
            print(f"  ✅ [成功] 任务 {task.get('task_id')} -> {video_url}")
            return True
        else:
            print(f"  ❌ [失败] 服务器拒绝: {resp.text}")
            return False
    except Exception as e:
        print(f"  ❌ [错误] 提交失败: {e}")
        return False

async def check_user_page(sec_uid, nickname, context):
    """打开一个页面，检查视频列表"""
    page = None
    try:
        page = await context.new_page()
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"    🌐 正在访问: {nickname}")

        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=15000)
        except Exception as e:
            print(f"    ⚠️ 页面加载超时: {e}")

        await asyncio.sleep(5)

        title = await page.title()
        if "登录" in title:
            print(f"    ⚠️ 页面要求登录，Profile 可能失效！")

        links = await page.query_selector_all('a[href*="/video/"]')
        video_urls = []

        print(f"    🔍 扫描到 {len(links)} 个链接，正在过滤...")

        for link in links:
            href = await link.get_attribute('href')
            if href:
                if '?source=' in href:
                    continue
                clean_url = href.split('?')[0]
                if clean_url not in video_urls:
                    video_urls.append(clean_url)

        # 抓取前 6 个，防止置顶视频占位导致漏抓
        latest_urls = video_urls[:6]
        print(f"    📹 获取到 {len(latest_urls)} 个最新视频链接。")

        await page.close()
        return latest_urls

    except Exception as e:
        print(f"  ❌ 检查出错: {e}")
        if page:
            try: await page.close()
            except: pass
        return []

async def run_check():
    """执行核心检查逻辑"""
    print(f"\n{'='*50}")
    print(f"🕒 开始检查 ({time.strftime('%H:%M:%S')})")

    users = get_watched_users()
    if not users:
        return

    history = load_history()
    new_videos_count = 0

    print(f"🔑 启动浏览器...")
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            PROFILE_DIR,
            channel="chrome",
            headless=False,  # 保持可见窗口，方便看状态
            viewport={'width': 1280, 'height': 800},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-crash-reporter",
                "--disable-logging",
                "--log-level=3",
                "--no-default-browser-check",
                "--no-first-run",
                "--disable-gpu",
                "--lang=zh-CN",
            ],
            locale='zh-CN',
            timezone_id='Asia/Shanghai',
        )

        await context.add_init_script('''
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
            window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){} };
        ''')

        # 打开主页确认登录状态
        start_page = await context.new_page()
        try:
            await start_page.goto('https://www.douyin.com/', wait_until='domcontentloaded', timeout=10000)
            await asyncio.sleep(2)
        except:
            pass
        await start_page.close()

        for user in users:
            sec_uid = user['sec_uid']
            nickname = user.get('nickname', 'Unknown')
            
            found_urls = await check_user_page(sec_uid, nickname, context)
            
            if not found_urls:
                continue

            found_ids = []
            for u in found_urls:
                match = re.search(r'/video/(\d+)', u)
                if match: found_ids.append(match.group(1))

            known_ids = history.get(sec_uid, [])
            
            new_pairs = []
            for i, vid in enumerate(found_ids):
                if vid not in known_ids:
                    new_pairs.append(found_urls[i])

            if new_pairs:
                print(f"  🆕 发现 {len(new_pairs)} 个新视频，开始提交...")
                for v_url in new_pairs:
                    vid_match = re.search(r'/video/(\d+)', v_url)
                    if vid_match:
                        known_ids.append(vid_match.group(1))
                        new_videos_count += 1
                    submit_video(v_url, sec_uid)
                history[sec_uid] = known_ids[-50:]
            else:
                print(f"  ✅ {nickname} 无新视频。")
                all_known = list(set(known_ids + found_ids))
                history[sec_uid] = all_known[-50:]
        
        print("🔌 关闭浏览器...")
        await context.close()
    
    save_history(history)
    print(f"\n🏁 本轮结束，共提交 {new_videos_count} 个新视频。")

if __name__ == "__main__":
    try:
        asyncio.run(run_check())
    except KeyboardInterrupt:
        print("\n👋 程序已停止。")
