import asyncio
from playwright.async_api import async_playwright
from playwright_stealth.stealth import Stealth
import http.cookiejar
import re
import json
import urllib.parse

async def stealth_user(sec_uid, cookie_path):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            viewport={'width': 1280, 'height': 720}
        )
        
        cj = http.cookiejar.MozillaCookieJar(cookie_path)
        cj.load()
        for cookie in cj:
            await context.add_cookies([{
                'name': cookie.name,
                'value': cookie.value,
                'domain': cookie.domain,
                'path': cookie.path,
                'secure': cookie.secure,
                'httpOnly': cookie.has_nonstandard_attr('HttpOnly') or cookie.has_nonstandard_attr('httponly')
            }])
            
        page = await context.new_page()
        stealth = Stealth()
        await stealth.apply_stealth_async(page)
        
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"Visiting {url} with stealth...")
        
        try:
            resp = await page.goto(url, wait_until='networkidle', timeout=30000)
            print(f"Status: {resp.status}")
        except Exception as e:
            print(f"Load error: {e}")
            
        await asyncio.sleep(5)
        
        title = await page.title()
        print(f"Title: {title}")
        
        render_data = await page.evaluate("""
            () => {
                const el = document.getElementById("RENDER_DATA");
                return el ? el.textContent : null;
            }
        """)
        
        if render_data:
            print("Found RENDER_DATA")
            try:
                data = json.loads(urllib.parse.unquote(render_data))
                for k,v in data.items():
                    if isinstance(v, dict) and 'post' in v:
                        print(f"Found post data key: {k}")
                        post_list = v['post'].get('list', [])
                        print(f"Video count: {len(post_list)}")
                        if post_list:
                            print(f"First video ID: {post_list[0].get('aweme_id')}")
            except Exception as e:
                print(f"Parse error: {e}")
        else:
            print("No RENDER_DATA")
            
        links = await page.evaluate("""
            () => {
                return Array.from(document.querySelectorAll('a[href*="/video/"]')).map(a => a.href);
            }
        """)
        print(f"Found {len(links)} video links")
        if links:
            print(links[:3])
            
        await page.screenshot(path='/tmp/stealth_debug.png')
        print("Screenshot saved")
        await browser.close()

if __name__ == "__main__":
    import sys
    sec_uid = sys.argv[1]
    cookie_path = 'cookies.txt'
    asyncio.run(stealth_user(sec_uid, cookie_path))
