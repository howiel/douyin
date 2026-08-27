import asyncio
from playwright.async_api import async_playwright
import http.cookiejar
import re
import json
import urllib.parse

async def debug_user(sec_uid, cookie_path):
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
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"Visiting {url}...")
        
        try:
            resp = await page.goto(url, wait_until='networkidle', timeout=30000)
            print(f"Status: {resp.status}")
        except Exception as e:
            print(f"Load error: {e}")
            
        await asyncio.sleep(3)
        
        title = await page.title()
        print(f"Title: {title}")
        
        # Check for RENDER_DATA
        render_data = await page.evaluate("""
            () => {
                const el = document.getElementById("RENDER_DATA");
                return el ? el.textContent : null;
            }
        """)
        
        if render_data:
            print("Found RENDER_DATA in DOM")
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
            print("No RENDER_DATA found in DOM")
            
        # Try to find video links
        links = await page.evaluate("""
            () => {
                const links = Array.from(document.querySelectorAll('a[href*="/video/"]'));
                return links.map(a => a.href);
            }
        """)
        print(f"Found {len(links)} video links in DOM")
        if links:
            print(links[:3])
            
        await page.screenshot(path='/tmp/debug.png')
        print("Screenshot saved to /tmp/debug.png")
        
        await browser.close()

if __name__ == "__main__":
    import sys
    sec_uid = sys.argv[1]
    cookie_path = 'cookies.txt'
    asyncio.run(debug_user(sec_uid, cookie_path))
