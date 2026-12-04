import asyncio
import os
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
from camoufox.async_api import AsyncCamoufox

DISPLAY = os.getenv("DISPLAY", ":99")
os.environ["DISPLAY"] = DISPLAY
HEADLESS = os.getenv("HEADLESS", "0") == "1"
WORKERS = int(os.getenv("WORKERS", "2"))
PROXY = os.getenv("PROXY") or None
HUMANIZE = os.getenv("HUMANIZE", "0") == "1"
GEOIP = os.getenv("GEOIP", "1") == "1"
OS = os.getenv("OS", "windows")
ATTEMPT_TIMEOUT = int(os.getenv("ATTEMPT_TIMEOUT", "12"))
POOL_SIZE = int(os.getenv("POOL_SIZE", "6"))
TOKEN_TTL = 300

PREWARM_URL = os.getenv("PREWARM_URL") or ""
PREWARM_SITEKEY = os.getenv("PREWARM_SITEKEY") or ""
PREWARM_ACTION = os.getenv("PREWARM_ACTION") or None
PREWARM_CDATA = os.getenv("PREWARM_CDATA") or None
PREWARM_PAGE_URL = os.getenv("PREWARM_PAGE_URL") or ""
PAGE_TTL = int(os.getenv("PAGE_TTL", "1500"))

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
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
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
        ["Xvfb", DISPLAY, "-screen", "0", "1920x1080x24"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(1.5)


def proxy_cfg():
    if not PROXY:
        return None
    if "://" in PROXY:
        parsed = urlparse(PROXY)
        server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port or 443}"
        cfg = {"server": server}
        if parsed.username:
            cfg["username"] = parsed.username
        if parsed.password:
            cfg["password"] = parsed.password
        return cfg
    parts = PROXY.split(":")
    if len(parts) == 4:
        host, port, user, pwd = parts
        return {"server": f"http://{host}:{port}", "username": user, "password": pwd}
    return {"server": PROXY}


def geoip_ok():
    try:
        from camoufox.geolocation import geoip_allowed
        geoip_allowed()
        return True
    except Exception:
        return False


class Engine:
    def __init__(self, workers=2):
        self.workers = workers
        self.semaphore = asyncio.Semaphore(workers)
        self.busy = 0
        self._camoufox = None
        self._browser = None
        self._context = None
        self._pools = {}
        self._hot = {}
        self._refill_task = None
        self._page_task = None
        self._page_cache = {}
        self._inflight = {}
        self._stop = False

    async def _launch(self):
        self._camoufox = AsyncCamoufox(
            headless=HEADLESS,
            humanize=HUMANIZE,
            geoip=GEOIP and geoip_ok(),
            os=OS,
            firefox_user_prefs=FIREFOX_PREFS,
            proxy=proxy_cfg(),
            args=BROWSER_ARGS,
        )
        self._browser = await self._camoufox.start()
        self._context = await self._browser.new_context()

    async def _warmup(self):
        try:
            page = await self._context.new_page()
            await page.goto("https://challenges.cloudflare.com/turnstile/v0/api.js",
                            wait_until="domcontentloaded", timeout=15000)
            await page.close()
        except Exception:
            pass

    async def start(self):
        ensure_xvfb()
        await self._launch()
        await self._warmup()
        if PREWARM_URL and PREWARM_SITEKEY:
            self._register(PREWARM_URL, PREWARM_SITEKEY, PREWARM_ACTION, PREWARM_CDATA)
        self._refill_task = asyncio.create_task(self._refiller())
        self._page_task = asyncio.create_task(self._page_refiller())

    async def stop(self):
        self._stop = True
        if self._refill_task:
            self._refill_task.cancel()
        if self._page_task:
            self._page_task.cancel()
        try:
            await self._browser.close()
        except Exception:
            pass

    @staticmethod
    def _key(sitekey, action, cdata):
        return (sitekey, action or "", cdata or "")

    def _register(self, url, sitekey, action, cdata):
        key = self._key(sitekey, action, cdata)
        self._hot[key] = {"url": url, "sitekey": sitekey, "action": action, "cdata": cdata}
        return key

    def _take(self, key):
        pool = self._pools.get(key)
        if not pool:
            return None
        now = time.time()
        while pool:
            token, ua, ts = pool.pop(0)
            if token and now - ts < TOKEN_TTL - 45:
                return token, ua
        return None

    async def _refill_one(self, key, info):
        try:
            async with self.semaphore:
                result = await asyncio.wait_for(
                    self._solve_widget(info["url"], info["sitekey"],
                                       info["action"], info["cdata"], ATTEMPT_TIMEOUT),
                    timeout=ATTEMPT_TIMEOUT + 6)
                if result:
                    token, ua = result
                    self._pools.setdefault(key, []).append((token, ua, time.time()))
        except Exception:
            pass
        finally:
            self._inflight[key] = max(0, self._inflight.get(key, 0) - 1)

    async def _refiller(self):
        while not self._stop:
            for key, info in list(self._hot.items()):
                if self._stop:
                    break
                pool = self._pools.setdefault(key, [])
                now = time.time()
                pool[:] = [item for item in pool if now - item[2] < TOKEN_TTL - 45]
                active = sum(self._inflight.values())
                while len(pool) + self._inflight.get(key, 0) < POOL_SIZE and active < self.workers:
                    self._inflight[key] = self._inflight.get(key, 0) + 1
                    active += 1
                    asyncio.create_task(self._refill_one(key, info))
            await asyncio.sleep(0.2)

    def _page_html(self, sitekey, action, cdata):
        extra = ""
        if action:
            extra += f' data-action="{action}"'
        if cdata:
            extra += f' data-cdata="{cdata}"'
        return PAGE_HTML.format(sitekey=sitekey, extra=extra)

    async def _click_challenge(self, page):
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

    async def _wait_token(self, page, deadline):
        last_click = 0.0
        while time.perf_counter() < deadline:
            token = await page.evaluate(TOKEN_JS)
            if token:
                return token
            now = time.perf_counter()
            if now - last_click > 0.4:
                if await self._click_challenge(page):
                    last_click = now
            await asyncio.sleep(0.03)
        return await page.evaluate(TOKEN_JS)

    async def _solve_widget(self, url, sitekey, action, cdata, timeout):
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        html = self._page_html(sitekey, action, cdata)
        page = await self._context.new_page()
        try:
            async def handler(route):
                request = route.request
                if request.resource_type == "document" and request.frame == page.main_frame:
                    await route.fulfill(body=html, status=200, content_type="text/html")
                else:
                    await route.continue_()

            await page.route("**/*", handler)
            await page.goto(origin + "/", wait_until="domcontentloaded", timeout=20000)
            deadline = time.perf_counter() + min(timeout, ATTEMPT_TIMEOUT)
            token = await self._wait_token(page, deadline)
            if not token or len(token) <= 20:
                return ""
            ua = await page.evaluate("() => navigator.userAgent")
            return token, ua
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def _wait_clearance(self, page, context, deadline):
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
                if await self._click_challenge(page):
                    last_click = now
            await asyncio.sleep(0.05)
        cookies = await context.cookies()
        return any(c["name"] == "cf_clearance" for c in cookies)

    async def _solve_page(self, url, action, cdata, timeout):
        context = await self._browser.new_context()

        async def handler(route):
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                await route.continue_()

        await context.route("**/*", handler)
        page = await context.new_page()
        try:
            try:
                await page.goto(url, wait_until="commit", timeout=30000)
            except Exception:
                pass
            deadline = time.perf_counter() + timeout
            await self._wait_clearance(page, context, deadline)
            cookies = await context.cookies()
            cleared = any(c["name"] == "cf_clearance" for c in cookies)
            try:
                token = await page.evaluate(TOKEN_JS)
                ua = await page.evaluate("() => navigator.userAgent")
            except Exception:
                token, ua = "", ""
            if not cleared and not (token and len(token) > 20):
                raise RuntimeError("no token or cf_clearance")
            return token or "", cookies, ua, page.url, cleared
        finally:
            try:
                await context.close()
            except Exception:
                pass

    @staticmethod
    def _page_key(url):
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}"

    def _page_get(self, url):
        item = self._page_cache.get(self._page_key(url))
        if not item:
            return None
        age = time.time() - item["ts"]
        if age > PAGE_TTL:
            return None
        item["age"] = age
        return item

    def _page_put(self, url, cookies, ua, final_url, cleared):
        self._page_cache[self._page_key(url)] = {
            "cookies": cookies, "ua": ua, "final_url": final_url,
            "cleared": cleared, "ts": time.time(),
        }

    async def _page_refiller(self):
        if not PREWARM_PAGE_URL:
            return
        while not self._stop:
            item = self._page_cache.get(self._page_key(PREWARM_PAGE_URL))
            age = time.time() - item["ts"] if item else 1e9
            if age > PAGE_TTL - 240:
                try:
                    token, cookies, ua, final_url, cleared = await asyncio.wait_for(
                        self._solve_page(PREWARM_PAGE_URL, None, None, 60), timeout=90)
                    if cleared or (token and len(token) > 20):
                        self._page_put(PREWARM_PAGE_URL, cookies, ua, final_url, cleared)
                except Exception:
                    pass
            await asyncio.sleep(10)

    def _ok(self, token, start, mode, cookies, ua, final_url=None, cleared=False, cached=False, expires=None):
        return {
            "status": "success",
            "value": token or "cf_clearance",
            "token": token,
            "mode": mode,
            "cached": cached,
            "cleared": cleared,
            "final_url": final_url,
            "expires_in": TOKEN_TTL if expires is None else expires,
            "user_agent": ua,
            "cookies": cookies,
            "cookie_header": "; ".join(f"{c['name']}={c['value']}" for c in cookies),
            "elapsed_time": round(time.perf_counter() - start, 3),
        }

    async def _run(self, url, sitekey, action, cdata, timeout, retries, mode, start):
        error = "failed"
        for _ in range(max(1, retries)):
            if mode == "page":
                try:
                    token, cookies, ua, final_url, cleared = await asyncio.wait_for(
                        self._solve_page(url, action, cdata, timeout),
                        timeout=timeout + 20)
                    if cleared or (token and len(token) > 20):
                        self._page_put(url, cookies, ua, final_url, cleared)
                        return self._ok(token, start, mode, cookies, ua, final_url, cleared)
                    error = "no token/clearance"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                continue

            try:
                result = await asyncio.wait_for(
                    self._solve_widget(url, sitekey, action, cdata, timeout),
                    timeout=min(timeout, ATTEMPT_TIMEOUT) + 6)
                if result:
                    token, ua = result
                    return self._ok(token, start, mode, [], ua)
                error = "empty token"
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
        return {"status": "error", "value": "captcha_fail",
                "message": error, "mode": mode,
                "elapsed_time": round(time.perf_counter() - start, 3)}

    async def solve(self, url, sitekey, action=None, cdata=None, timeout=60,
                    retries=2, mode="widget"):
        self.busy += 1
        start = time.perf_counter()
        try:
            if mode == "widget":
                key = self._register(url, sitekey, action, cdata)
                hit = self._take(key)
                if hit:
                    token, ua = hit
                    return self._ok(token, start, mode, [], ua, cached=True)
            if mode == "page":
                hit = self._page_get(url)
                if hit:
                    return self._ok("", start, mode, hit["cookies"], hit["ua"],
                                    hit["final_url"], hit["cleared"], cached=True,
                                    expires=max(0, int(PAGE_TTL - hit["age"])))
            async with self.semaphore:
                return await self._run(url, sitekey, action, cdata, timeout, retries, mode, start)
        finally:
            self.busy -= 1


engine = Engine(workers=WORKERS)


@asynccontextmanager
async def lifespan(app):
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="turnstile-api", lifespan=lifespan)


@app.get("/")
def root():
    return {"service": "turnstile-api", "status": "ok",
            "solve": "/turnstile?url=&sitekey=&action=&cdata=&timeout=&mode=widget|page",
            "demo": "/demo", "health": "/health"}


DEMO_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Turnstile Solver</title>
<style>
body{font-family:system-ui,sans-serif;background:#0f1117;color:#e6e6e6;margin:0;padding:16px}
h2{margin:0 0 14px;font-size:18px}
label{display:block;font-size:13px;color:#9aa0aa;margin:10px 0 4px}
input,select{width:100%;box-sizing:border-box;padding:11px;border-radius:10px;border:1px solid #2a2f3a;background:#171b24;color:#e6e6e6;font-size:14px}
button{width:100%;margin-top:16px;padding:14px;border:0;border-radius:10px;background:#3b82f6;color:#fff;font-size:16px;font-weight:600}
button:disabled{opacity:.5}
#status{margin-top:14px;font-size:14px;color:#9aa0aa}
#out{margin-top:10px;width:100%;box-sizing:border-box;min-height:120px;padding:11px;border-radius:10px;border:1px solid #2a2f3a;background:#171b24;color:#7ee787;font-size:12px;word-break:break-all}
.copy{margin-top:8px;background:#1f2937}
</style></head><body>
<h2>Turnstile Solver</h2>
<label>URL</label>
<input id="url" value="https://pureprescriptions.com">
<label>Sitekey</label>
<input id="sitekey" value="0x4AAAAAAFcVrKHAij8dSduf">
<label>Action</label>
<input id="action" placeholder="">
<label>Mode</label>
<select id="mode"><option value="widget">widget</option><option value="page">page</option></select>
<label>Timeout</label>
<input id="timeout" value="60" inputmode="numeric">
<button id="go" onclick="run()">حل</button>
<div id="status"></div>
<textarea id="out" readonly placeholder="التوكن يظهر هنا"></textarea>
<button class="copy" onclick="copy()">نسخ</button>
<script>
async function run(){
  const go=document.getElementById('go'),st=document.getElementById('status'),out=document.getElementById('out');
  const p=new URLSearchParams({url:document.getElementById('url').value.trim(),sitekey:document.getElementById('sitekey').value.trim(),timeout:document.getElementById('timeout').value.trim()||'60',mode:document.getElementById('mode').value});
  const a=document.getElementById('action').value.trim();if(a)p.set('action',a);
  go.disabled=true;out.value='';st.textContent='جاري الحل...';const t=Date.now();
  try{const r=await fetch('/turnstile?'+p);const d=await r.json();
    st.textContent=d.status==='success'?((d.cached?'من الكاش ':'')+'نجح في '+((Date.now()-t)/1000).toFixed(2)+'s'):('فشل: '+(d.message||d.value||''));
    out.value=d.token||d.value||JSON.stringify(d);
  }catch(e){st.textContent='خطأ: '+e;}
  go.disabled=false;
}
function copy(){const o=document.getElementById('out');o.select();document.execCommand('copy');document.getElementById('status').textContent='تم النسخ';}
</script></body></html>"""


@app.get("/demo", response_class=HTMLResponse)
def demo():
    return DEMO_PAGE


@app.get("/turnstile")
async def turnstile(url: str = Query(...), sitekey: str = Query(None),
                    action: str = Query(None), cdata: str = Query(None),
                    timeout: int = Query(60), mode: str = Query("widget"),
                    retries: int = Query(2)):
    if mode not in ("widget", "page"):
        return JSONResponse(content={"status": "error", "value": "bad_mode",
                                     "message": "mode must be widget or page"},
                            status_code=400)
    if mode == "widget" and not sitekey:
        return JSONResponse(content={"status": "error", "value": "missing_sitekey",
                                     "message": "sitekey required for widget mode"},
                            status_code=400)
    try:
        result = await asyncio.wait_for(
            engine.solve(url, sitekey, action, cdata, timeout, retries, mode),
            timeout=timeout + 40)
    except asyncio.TimeoutError:
        return JSONResponse(content={"status": "error", "value": "captcha_fail",
                                     "message": "timeout"}, status_code=504)
    status = 200 if result.get("status") == "success" else 422
    return JSONResponse(content=result, status_code=status)


@app.get("/health")
def health():
    return {"ok": True, "workers": engine.workers, "busy": engine.busy,
            "headless": HEADLESS, "display": DISPLAY, "os": OS,
            "pools": {f"{k[0]}": len(v) for k, v in engine._pools.items()},
            "hot": len(engine._hot), "page_ttl": PAGE_TTL,
            "page_cache": {k: int(time.time() - v["ts"]) for k, v in engine._page_cache.items()}}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)
