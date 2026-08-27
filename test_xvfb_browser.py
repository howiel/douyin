import asyncio
from playwright.async_api import async_playwright
import http.cookiejar
import os
import re
import json
import urllib.parse

async def check_with_cookies():
    cookie_path = '/home/ubuntu/douyin_service/cookies.txt'
    url = "https://www.douyin.com/user/MS4wLjABAAAAnKeRN8QUgooS1pPRqOf_N_jnuztzUyocl0_vUndQFJs"
    
    # Load cookies
    cj = http.cookiejar.MozillaCookieJar(cookie_path)
    cj.load(ignore_discard=True, ignore_expires=True)
    cookies = []
    for c in cj:
        # Ensure value is string and domain/path are valid
        val = str(c.value) if c.value else ""
        domain = c.domain
        if not domain: continue
        if domain.startswith('.'): domain = domain[1:] # Playwright prefers no dot for domains
        
        cookies.append({
            'name': c.name,
            'value': val,
            'domain': domain,
            'path': c.path or '/',
            'secure': c.secure,
            'httpOnly': c.has_nonstandard_attr('HttpOnly') or c.has_nonstandard_attr('httponly')
        })

    print(f"Prepared {len(cookies)} cookies.")

    async with async_playwright() as p:
        # Launch with headless=False to use the display (simulated by Xvfb)
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(
            viewport={'width': 1280, 'height': 720},
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        )
        await context.add_cookies(cookies)
        
        page = await context.new_page()
        print(f"Visiting {url} with headless=False (via Xvfb)...")
        
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=30000)
            # Wait for dynamic content to load
            print("Waiting for content to load...")
            await asyncio.sleep(8) 
            
            # Check title
            title = await page.title()
            print(f"Title: {title}")
            
            # Check for RENDER_DATA
            render_data = await page.evaluate("""
                () => {
                    const el = document.getElementById('RENDER_DATA');
                    return el ? el.textContent : null;
                }
            """)
            
            if render_data:
                print("SUCCESS: Found RENDER_DATA!")
                try:
                    data = json.loads(urllib.parse.unquote(render_data))
                    # Look for video list
                    for k, v in data.items():
                        if isinstance(v, dict) and 'post' in v:
                            post_list = v['post'].get('list', [])
                            print(f"FOUND VIDEO LIST in key '{k}': {len(post_list)} videos")
                            if post_list:
                                print(f"Latest ID: {post_list[0].get('aweme_id')}")
                                print(f"Desc: {post_list[0].get('desc', '')[:30]}")
                            break
                except Exception as e:
                    print(f"JSON Error: {e}")
            else:
                print("No RENDER_DATA found.")
                # Check for error indicators
                html = await page.content()
                if "_ac_signature" in html:
                    print("Failed: Anti-bot signature detected.")
                elif "验证码" in html:
                    print("Failed: Captcha detected.")
                elif "服务异常" in html:
                    print("Failed: Service Error.")
                else:
                    print("Unknown response state.")
            
            await browser.close()
        except Exception as e:
            print(f"Error: {e}")
            await browser.close()

asyncio.run(check_with_cookies())
