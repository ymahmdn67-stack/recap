import asyncio
import re
import time
import logging
import os
import traceback
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

# =====================================================================
# إعدادات التشخيص (Diagnostic Settings)
# =====================================================================
DIAGNOSTIC_MODE = True 
DIAGNOSTICS_DIR = "diagnostics"

if DIAGNOSTIC_MODE:
    os.makedirs(DIAGNOSTICS_DIR, exist_ok=True)
    logger = logging.getLogger("DiagnosticLogger")
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter('%(asctime)s.%(msecs)03d - [%(levelname)s] - %(message)s', datefmt='%H:%M:%S')
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
else:
    logger = logging.getLogger(__name__)

ENABLE_RECAPTCHA_V3 = False
ENABLE_CF_TURNSTILE = True

TARGET_URL = "https://pureprescriptions.com/checkout/"
PROXY = None 
HEADLESS = False 
TIMEOUT = 60000
POLL_INTERVAL = 1.0

RECAPTCHA_RELOAD_PATTERNS = (
    "recaptcha/api2/reload",
    "recaptcha/enterprise/reload",
)

TURNSTILE_SELECTOR_JS = """
(() => {
const el = document.querySelector("input[name='cf-turnstile-response']")
|| document.querySelector("textarea[name='cf-turnstile-response']");
return el ? el.value : null;
})()
"""

cookies: dict = {}
cf_turnstile_token: Optional[str] = None
recaptcha_v3_token: Optional[str] = None
browser_user_agent: Optional[str] = None
cf_clearance: Optional[str] = None


def get_cf_clearance() -> Optional[str]:
    return cookies.get("cf_clearance") or cf_clearance


@dataclass
class GateResult:
    cleared: bool
    cookie: Optional[str] = None
    token: Optional[str] = None
    recaptcha_v3_token: Optional[str] = None
    user_agent: Optional[str] = None
    cookies: list = field(default_factory=list)
    challenge_type: str = "unknown"
    error: Optional[str] = None
    page_url: Optional[str] = None
    page_title: Optional[str] = None


class CloudflareGate:
    # البحث الشامل عن أي إطار تحدي
    TURNSTILE_IFRAME = "iframe[src*='challenge-platform'], iframe[src*='challenges.cloudflare.com']"
    
    CHALLENGE_MARKERS = (
        "Just a moment",
        "Checking your browser",
        "cf-browser-verification",
        "challenge-platform",
    )

    def __init__(
        self,
        target_url: str,
        proxy: Optional[str] = None,
        headless: bool = True,
        timeout: int = TIMEOUT,
        poll_interval: float = POLL_INTERVAL,
    ):
        parsed = urlparse(target_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid target url: {target_url}")

        self.url = target_url
        self.proxy = proxy
        self.headless = headless
        self.timeout = timeout
        self.poll_interval = poll_interval

    def _launch(self):
        options = {
            "headless": self.headless,
            "i_know_what_im_doing": True,
            "os": "macos",
            "geoip": True,
        }
        if self.proxy:
            parsed_proxy = urlparse(self.proxy)
            proxy_config = {
                "server": f"{parsed_proxy.scheme}://{parsed_proxy.hostname}:{parsed_proxy.port}"
            }
            if parsed_proxy.username and parsed_proxy.password:
                proxy_config["username"] = parsed_proxy.username
                proxy_config["password"] = parsed_proxy.password
            options["proxy"] = proxy_config
        return AsyncCamoufox(**options)

    async def _detect_challenge(self, page) -> tuple[str, Optional[str]]:
        try:
            html = await page.content()
        except Exception as exc:
            return "error", str(exc)

        if "cf-turnstile-response" in html or "cf-turnstile" in html:
            return "turnstile", None

        for marker in self.CHALLENGE_MARKERS:
            if marker.lower() in html.lower():
                return "challenge", None

        return "clear", None

    async def _wait_turnstile_token(self, page) -> tuple[Optional[str], list, Optional[str]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies = []
        cookie_error = None
        iteration = 0
        previous_cookie_names = set()

        if DIAGNOSTIC_MODE:
            logger.info("Entering Turnstile wait loop...")

        while loop.time() < deadline:
            iteration += 1
            if page.is_closed():
                if DIAGNOSTIC_MODE: logger.error("Page closed unexpectedly during wait.")
                return None, last_cookies, "Page closed during wait"
            
            try:
                last_cookies = await page.context.cookies()
                if DIAGNOSTIC_MODE:
                    current_names = {ck["name"] for ck in last_cookies}
                    new_cookies = current_names - previous_cookie_names
                    if new_cookies:
                        logger.info(f"New cookies detected: {list(new_cookies)}")
                        previous_cookie_names = current_names
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"

            is_cleared = False
            try:
                title = await page.title()
                html = await page.content()
                
                has_markers = any(marker.lower() in html.lower() for marker in self.CHALLENGE_MARKERS)
                has_cf_chl = "_cf_chl_opt" in html
                
                # التحقق من وجود كوكي cf_clearance (الدليل القاطع على النجاح)
                has_cf_clearance_cookie = any(ck.get("name") == "cf_clearance" for ck in last_cookies)

                if DIAGNOSTIC_MODE and iteration % 5 == 0:
                    logger.debug(f"[Loop #{iteration}] Title='{title}', _cf_chl_opt={has_cf_chl}, cf_clearance={has_cf_clearance_cookie}")

                if has_cf_clearance_cookie or (title and "Just a moment" not in title 
                    and not has_markers and not has_cf_chl):
                    is_cleared = True
            except Exception as exc:
                if DIAGNOSTIC_MODE: logger.error(f"Exception in state check: {exc}")

            if is_cleared:
                if DIAGNOSTIC_MODE: 
                    logger.info(">>> Verification state cleared! Searching for token...")
                    await page.screenshot(path=f"{DIAGNOSTICS_DIR}/success_state.png")
                
                token = None
                try:
                    token = await page.evaluate(TURNSTILE_SELECTOR_JS)
                except Exception:
                    pass
                
                return (token if token else "__CLEARED_WITHOUT_TOKEN__"), last_cookies, cookie_error

            # --- التعديل الجراحي: النقر المباشر داخل الإطارات المتقاطعة (Cross-Origin) ---
            clicked = False
            try:
                # المرور على جميع الإطارات في الصفحة (بما فيها إطارات Cloudflare)
                for frame in page.frames:
                    if "challenges.cloudflare.com" in frame.url or "challenge-platform" in frame.url:
                        try:
                            # البحث عن مربع الاختيار داخل هذا الإطار المحدد
                            checkbox = frame.locator("input[type='checkbox']")
                            
                            # إذا وجدنا المربع، نحاول النقر عليه
                            if await checkbox.count() > 0:
                                # محاولة النقر العادي
                                try:
                                    await checkbox.click(timeout=2000)
                                    clicked = True
                                    if DIAGNOSTIC_MODE:
                                        logger.info(f"[Loop #{iteration}] Clicked checkbox via frame iteration.")
                                    break
                                except Exception:
                                    # إذا فشل النقر العادي (بسبب التداخل)، نجرب النقر القسري
                                    try:
                                        await checkbox.click(force=True, timeout=2000)
                                        clicked = True
                                        if DIAGNOSTIC_MODE:
                                            logger.info(f"[Loop #{iteration}] Clicked checkbox via frame iteration (Force).")
                                        break
                                    except Exception as e:
                                        if DIAGNOSTIC_MODE and iteration % 5 == 0:
                                            logger.debug(f"Force click failed inside frame: {e}")
                        except Exception:
                            pass # تجاهل أخطاء الإطارات الفردية
            except Exception as exc:
                if DIAGNOSTIC_MODE and iteration % 5 == 0:
                    logger.debug(f"Error iterating frames: {exc}")

            # خطة بديلة: إذا فشل النقر عبر الإطارات، نجرب النقر العشوائي في المنطقة المركزية للشاشة
            if not clicked:
                try:
                    viewport = page.viewport_size
                    if viewport:
                        # النقر في المنتصف تقريباً حيث يظهر المربع عادة
                        cx = viewport['width'] / 2
                        cy = viewport['height'] / 2
                        
                        await page.mouse.move(cx - 50, cy - 50)
                        await asyncio.sleep(0.2)
                        await page.mouse.move(cx, cy)
                        await asyncio.sleep(0.2)
                        await page.mouse.click(cx, cy)
                        if DIAGNOSTIC_MODE and iteration % 5 == 0:
                            logger.debug(f"[Loop #{iteration}] Fallback: clicked center viewport.")
                except Exception:
                    pass

            await asyncio.sleep(self.poll_interval)

        if DIAGNOSTIC_MODE:
            logger.error("TIMEOUT REACHED. Challenge did not clear.")
            try:
                await page.screenshot(path=f"{DIAGNOSTICS_DIR}/timeout_state.png")
                logger.info(f"Saved timeout screenshot to {DIAGNOSTICS_DIR}/timeout_state.png")
                final_title = await page.title()
                final_url = page.url
                logger.error(f"Final State -> URL: {final_url} | Title: {final_title}")
            except Exception as e:
                logger.error(f"Failed to capture timeout diagnostics: {e}")

        return None, last_cookies, "turnstile timeout: challenge did not clear"

    async def _wait_clearance(self, page) -> tuple[Optional[str], list, Optional[str]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies = []
        cookie_error = None

        while loop.time() < deadline:
            if page.is_closed():
                return None, last_cookies, "Page closed during wait"
            try:
                last_cookies = await page.context.cookies()
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"

            for ck in last_cookies:
                if ck.get("name") == "cf_clearance" and ck.get("value"):
                    return ck["value"], last_cookies, cookie_error

            await asyncio.sleep(self.poll_interval)

        return None, last_cookies, "cf_clearance timeout"

    async def solve(self) -> GateResult:
        kind = "unknown"
        cleared = False
        token = None
        cookie = None
        final_cookies = []
        error_msg = None
        page_url = None
        page_title = None
        browser_ua = None
        recaptcha_holder = {"token": None}
        on_response = None

        try:
            async with self._launch() as browser:
                page = await browser.new_page()

                if DIAGNOSTIC_MODE:
                    page.on("pageerror", lambda exc: logger.error(f"[JS PAGE ERROR] {exc}"))
                    
                    def log_console(msg):
                        text = msg.text
                        if "Content-Security-Policy" in text or "Permissions Policy" in text or "WebGPU is disabled" in text:
                            return
                        if msg.type in ['error', 'warning']:
                            logger.debug(f"[CONSOLE {msg.type}] {text}")
                    
                    page.on("console", log_console)
                    page.on("requestfailed", lambda req: logger.error(f"[NETWORK FAILED] {req.url} - {req.failure}"))
                    
                    def log_http_error(res):
                        if res.status >= 400 and res.status != 403: 
                            logger.warning(f"[HTTP {res.status}] {res.url}")
                    page.on("response", log_http_error)

                if ENABLE_RECAPTCHA_V3:
                    async def on_response(response):
                        try:
                            if any(p in response.url for p in RECAPTCHA_RELOAD_PATTERNS):
                                raw = await response.body()
                                text = raw.decode("utf-8", errors="ignore")
                                m = re.search(r'rresp","(.+?)"', text)
                                if m:
                                    recaptcha_holder["token"] = m.group(1)
                        except Exception as exc:
                            logger.debug(f"reCAPTCHA parsing error: {exc}")
                    page.on("response", on_response)

                try:
                    if DIAGNOSTIC_MODE: logger.info(f"Navigating to {self.url}...")
                    await page.goto(self.url, timeout=self.timeout)

                    try:
                        browser_ua = await page.evaluate("navigator.userAgent")
                    except Exception as exc:
                        logger.debug(f"Failed to get UA: {exc}")

                    await asyncio.sleep(2)

                    if ENABLE_CF_TURNSTILE:
                        kind, detect_err = await self._detect_challenge(page)
                        if DIAGNOSTIC_MODE: logger.info(f"Challenge Detected: {kind}")
                        
                        if DIAGNOSTIC_MODE and kind in ["turnstile", "challenge"]:
                            await page.screenshot(path=f"{DIAGNOSTICS_DIR}/challenge_detected.png")
                            logger.info("Saved challenge detection screenshot.")

                        if kind == "error":
                            error_msg = f"Detection failed: {detect_err}"
                        elif kind == "turnstile":
                            token, final_cookies, wait_err = await self._wait_turnstile_token(page)
                            if token:
                                cleared = True
                                if token == "__CLEARED_WITHOUT_TOKEN__":
                                    token = None
                                if wait_err:
                                    error_msg = wait_err
                            else:
                                error_msg = wait_err
                        elif kind == "challenge":
                            cookie, final_cookies, wait_err = await self._wait_clearance(page)
                            if cookie:
                                cleared = True
                                if wait_err:
                                    error_msg = wait_err
                            else:
                                error_msg = wait_err
                        else:
                            try:
                                final_cookies = await page.context.cookies()
                                cleared = True
                            except Exception as exc:
                                error_msg = f"Failed to read cookies: {exc}"
                    else:
                        try:
                            final_cookies = await page.context.cookies()
                            cleared = True
                        except Exception as exc:
                            error_msg = f"Failed to read cookies: {exc}"

                except Exception as exc:
                    if DIAGNOSTIC_MODE:
                        logger.error(f"Exception in main solve flow:\n{traceback.format_exc()}")
                    error_msg = str(exc) if not error_msg else f"{error_msg}; {exc}"
                finally:
                    if on_response is not None:
                        try:
                            page.remove_listener("response", on_response)
                        except Exception:
                            pass

                    if not page.is_closed():
                        try:
                            latest = await page.context.cookies()
                            if latest:
                                final_cookies = latest
                        except Exception as exc:
                            if not error_msg:
                                error_msg = f"Failed final cookie read: {exc}"

                        page_url = page.url
                        try:
                            page_title = await page.title()
                        except Exception as exc:
                            logger.debug(f"Failed to get title: {exc}")
                    elif not error_msg:
                        error_msg = "Page or browser closed unexpectedly before completion"

        except Exception as exc:
            if DIAGNOSTIC_MODE: logger.error(f"Fatal Exception:\n{traceback.format_exc()}")
            if not error_msg:
                error_msg = str(exc)

        recaptcha_token = recaptcha_holder["token"] if ENABLE_RECAPTCHA_V3 else None
        turnstile_token = token if ENABLE_CF_TURNSTILE else None

        return GateResult(
            cleared=cleared,
            cookie=cookie,
            token=turnstile_token,
            recaptcha_v3_token=recaptcha_token,
            user_agent=browser_ua,
            cookies=final_cookies,
            challenge_type=kind,
            error=error_msg,
            page_url=page_url,
            page_title=page_title,
        )


async def run_once(
    url: str = TARGET_URL,
    proxy: Optional[str] = PROXY,
    headless: bool = HEADLESS,
) -> GateResult:
    global cookies, cf_turnstile_token, recaptcha_v3_token, browser_user_agent, cf_clearance

    gate = CloudflareGate(target_url=url, proxy=proxy, headless=headless)
    res = await gate.solve()

    cookies = {ck["name"]: ck["value"] for ck in res.cookies if ck.get("name")}
    cf_turnstile_token = res.token
    recaptcha_v3_token = res.recaptcha_v3_token
    browser_user_agent = res.user_agent
    cf_clearance = cookies.get("cf_clearance") or res.cookie

    return res


if __name__ == "__main__":
    if DIAGNOSTIC_MODE:
        logger.info("!!! DIAGNOSTIC MODE IS ACTIVE !!!")

    start = time.time()
    result = asyncio.run(run_once())
    elapsed = time.time() - start

    print("\n" + "=" * 40)
    print("BROWSER EXTRACTION SUMMARY")
    print("=" * 40)
    print("Cleared:", result.cleared)
    print("Challenge type:", result.challenge_type)
    print("Cookie count:", len(cookies))
    print("cf_clearance present:", "YES" if cf_clearance else "NO")
    if result.error:
        print("Extraction error:", result.error)
    print(f"Extraction time: {elapsed:.2f}s")
    print("=" * 40)
