import asyncio
import os
import shutil
import subprocess
import time
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

DISPLAY = os.environ.get("DISPLAY", ":99")
os.environ["DISPLAY"] = DISPLAY

URL = ""
SITEKEY = ""
MODE = "page"
ACTION = None
CDATA = None
HEADLESS = False
PROXY = None
TIMEOUT = 60

FIREFOX_PREFS = {
    "webgl.force-enabled": True,
    "webgl.disabled": False,
    "webgl.disable-fail-if-major-performance-caveat": True,
    "layers.acceleration.force-enabled": True,
    "gfx.webrender.software": True,
}

BROWSER_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--mute-audio",
]

PAGE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
</head><body style="margin:0"><div class="cf-turnstile" data-sitekey="{sitekey}" data-appearance="interaction-only"{extra}></div></body></html>"""

TOKEN_JS = "() => { const e = document.querySelector('[name=cf-turnstile-response]'); return e && e.value && e.value.length > 20 ? e.value : ''; }"


def ensure_xvfb():
    if HEADLESS or not shutil.which("Xvfb"):
        return
    num = DISPLAY.lstrip(":")
    if os.path.exists(f"/tmp/.X11-unix/X{num}"):
        return
    subprocess.Popen(
        ["Xvfb", f":{num}", "-screen", "0", "1920x1080x24"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(1.5)


def proxy_cfg():
    if not PROXY:
        return None
    if "://" not in PROXY:
        PROXY_URL = "http://" + PROXY
    else:
        PROXY_URL = PROXY
    parsed = urlparse(PROXY_URL)
    cfg = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port or 443}"}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def page_html():
    extra = ""
    if ACTION:
        extra += f' data-action="{ACTION}"'
    if CDATA:
        extra += f' data-cdata="{CDATA}"'
    return PAGE_HTML.format(sitekey=SITEKEY, extra=extra)


async def click_challenge(page):
    for frame in page.frames:
        url = frame.url or ""
        if "challenges.cloudflare.com" not in url and "challenge-platform" not in url:
            continue
        try:
            element = await frame.frame_element()
            box = await element.bounding_box()
            if not box or box["width"] < 10 or box["height"] < 10:
                continue
            await page.mouse.click(box["x"] + 22, box["y"] + box["height"] / 2)
            return True
        except Exception:
            continue
    return False


async def wait_clearance(page, context, deadline):
    last_click = 0.0
    while time.perf_counter() < deadline:
        cookies = await context.cookies()
        if any(c["name"] == "cf_clearance" for c in cookies):
            return True
        try:
            if await page.evaluate(TOKEN_JS):
                return True
        except Exception:
            pass
        now = time.perf_counter()
        if now - last_click > 0.3:
            if await click_challenge(page):
                last_click = now
        await asyncio.sleep(0.05)
    return False


async def wait_token(page, deadline):
    last_click = 0.0
    while time.perf_counter() < deadline:
        token = await page.evaluate(TOKEN_JS)
        if token:
            return token
        now = time.perf_counter()
        if now - last_click > 0.4:
            if await click_challenge(page):
                last_click = now
        await asyncio.sleep(0.03)
    return await page.evaluate(TOKEN_JS)


async def run_page(browser):
    context = await browser.new_context()

    async def handler(route):
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.continue_()

    await context.route("**/*", handler)
    page = await context.new_page()
    try:
        try:
            await page.goto(URL, wait_until="commit", timeout=30000)
        except Exception:
            pass
        await wait_clearance(page, context, time.perf_counter() + TIMEOUT)
        cookies = await context.cookies()
        try:
            user_agent = await page.evaluate("() => navigator.userAgent")
        except Exception:
            user_agent = ""
        header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        print(header)
        print(user_agent)
    finally:
        await context.close()


async def run_widget(browser):
    context = await browser.new_context()
    page = await context.new_page()
    origin = f"{urlparse(URL).scheme}://{urlparse(URL).netloc}"
    html = page_html()

    async def handler(route):
        request = route.request
        if request.resource_type == "document" and request.frame == page.main_frame:
            await route.fulfill(body=html, status=200, content_type="text/html")
        else:
            await route.continue_()

    try:
        await page.route("**/*", handler)
        await page.goto(origin + "/", wait_until="domcontentloaded", timeout=20000)
        token = await wait_token(page, time.perf_counter() + TIMEOUT)
        if token:
            print(token)
    finally:
        await context.close()


async def main():
    if not HEADLESS:
        ensure_xvfb()
    browser = await AsyncCamoufox(
        headless=HEADLESS,
        humanize=False,
        geoip=True,
        os="windows",
        firefox_user_prefs=FIREFOX_PREFS,
        proxy=proxy_cfg(),
        args=BROWSER_ARGS,
    ).start()
    if MODE == "page":
        await run_page(browser)
    else:
        await run_widget(browser)
    await browser.close()


asyncio.run(main())
