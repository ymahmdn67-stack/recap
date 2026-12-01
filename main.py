import asyncio
import re
import time
import logging
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

# إعداد نظام تسجيل الأخطاء (Logging)
logger = logging.getLogger(__name__)
if not logger.handlers:
    logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')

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
    TURNSTILE_IFRAME = "iframe[src*='challenges.cloudflare.com']"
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
        # لم يتم المساس بهذا المنطق بناءً على طلبك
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
        """
        تم تعديل هذه الدالة جراحياً:
        1. إزالة الاعتماد على الـ Token كشرط أساسي.
        2. المراقبة المستمرة لاكتمال التحقق في الجلسة.
        3. تمييز حالات النجاح (Cleared) عن استمرار التحدي.
        4. تسجيل الأخطاء بدلاً من تجاهلها.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies = []
        cookie_error = None

        logger.debug("بدء انتظار اكتمال تحقق Turnstile المرتبط بالجلسة...")

        while loop.time() < deadline:
            if page.is_closed():
                logger.error("تم إغلاق الصفحة أثناء انتظار Turnstile.")
                return None, last_cookies, "Page closed during wait"
            
            try:
                last_cookies = await page.context.cookies()
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"
                logger.warning(f"تعذر قراءة الكوكيز: {exc}")

            # --- 1. مراقبة حالة التحقق في الجلسة (معيار النجاح الجديد) ---
            is_cleared = False
            try:
                title = await page.title()
                html = await page.content()
                
                has_markers = any(marker.lower() in html.lower() for marker in self.CHALLENGE_MARKERS)
                has_cf_chl = "_cf_chl_opt" in html
                
                iframe_visible = False
                try:
                    iframe = page.locator(self.TURNSTILE_IFRAME).first
                    iframe_visible = await iframe.is_visible()
                except Exception as iframe_exc:
                    logger.debug(f"خطأ أثناء فحص ظهور الإطار (iframe): {iframe_exc}")

                # شروط اكتمال التحقق
                if (title and "Just a moment" not in title 
                    and not has_markers and not has_cf_chl and not iframe_visible):
                    is_cleared = True
            except Exception as exc:
                logger.debug(f"خطأ أثناء قراءة حالة الصفحة: {exc}")

            if is_cleared:
                logger.info("اكتمل التحقق بنجاح في الجلسة! محاولة استخراج التوكن (كإجراء إضافي)...")
                # محاولة استخراج التوكن كإجراء إضافي، لكنه ليس شرطاً للنجاح
                token = None
                try:
                    token = await page.evaluate(TURNSTILE_SELECTOR_JS)
                except Exception as exc:
                    logger.debug(f"لم يتم العثور على التوكن بعد اكتمال التحقق: {exc}")
                
                # إذا لم يوجد توكن، نعيد علامة النجاح الخاصة
                return (token if token else "__CLEARED_WITHOUT_TOKEN__"), last_cookies, cookie_error

            # --- 2. التفاعل (محاكاة حركة الماوس) ---
            try:
                iframe_locator = page.locator(self.TURNSTILE_IFRAME).first
                if await iframe_locator.count() > 0:
                    await page.mouse.move(100, 200)
                    await asyncio.sleep(0.3)
                    await page.mouse.move(250, 350)
                    await asyncio.sleep(0.2)
                    
                    frame = page.frame_locator(self.TURNSTILE_IFRAME)
                    checkbox = frame.locator("input[type='checkbox']")
                    if await checkbox.count() > 0:
                        await checkbox.first.hover()
                        await asyncio.sleep(0.2)
                        await checkbox.first.click(timeout=2000)
                    else:
                        body = frame.locator("body")
                        if await body.count() > 0:
                            await body.hover()
                            await asyncio.sleep(0.2)
                            await body.click(timeout=2000)
            except Exception as exc:
                # تسجيل الخطأ بدلاً من تجاهله
                logger.debug(f"فشل التفاعل مع تحدي Turnstile: {exc}")

            await asyncio.sleep(self.poll_interval)

        logger.error("انتهت المهلة المحددة دون اكتمال تحقق Turnstile.")
        return None, last_cookies, "turnstile timeout: challenge did not clear"

    async def _wait_clearance(self, page) -> tuple[Optional[str], list, Optional[str]]:
        # لم يتم المساس بهذا المنطق بناءً على طلبك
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
                    await page.goto(self.url, timeout=self.timeout)

                    try:
                        browser_ua = await page.evaluate("navigator.userAgent")
                    except Exception as exc:
                        logger.debug(f"Failed to get UA: {exc}")

                    await asyncio.sleep(2)

                    if ENABLE_CF_TURNSTILE:
                        kind, detect_err = await self._detect_challenge(page)

                        if kind == "error":
                            error_msg = f"Detection failed: {detect_err}"
                        elif kind == "turnstile":
                            # تم التعديل هنا للتعامل مع النتيجة الجديدة
                            token, final_cookies, wait_err = await self._wait_turnstile_token(page)
                            if token:
                                cleared = True
                                # إذا كانت النتيجة هي إشارة النجاح بدون توكن، نقوم بتصفير المتغير
                                if token == "__CLEARED_WITHOUT_TOKEN__":
                                    token = None
                                if wait_err:
                                    error_msg = wait_err
                            else:
                                error_msg = wait_err
                        elif kind == "challenge":
                            # لم يتم المساس بهذا المسار بناءً على طلبك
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

                    if ENABLE_RECAPTCHA_V3 and not recaptcha_holder["token"]:
                        loop = asyncio.get_running_loop()
                        short_deadline = loop.time() + min(5.0, self.timeout / 1000)
                        while loop.time() < short_deadline:
                            if recaptcha_holder["token"]:
                                break
                            await asyncio.sleep(self.poll_interval)

                except Exception as exc:
                    error_msg = str(exc) if not error_msg else f"{error_msg}; {exc}"
                finally:
                    if on_response is not None:
                        try:
                            page.remove_listener("response", on_response)
                        except Exception as exc:
                            logger.debug(f"Failed to remove listener: {exc}")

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
    start = time.time()
    result = asyncio.run(run_once())
    elapsed = time.time() - start

    print("=" * 40)
    print("BROWSER EXTRACTION SUMMARY")
    print("=" * 40)
    print("Cleared:", result.cleared)
    print("Challenge type:", result.challenge_type)
    print("Cookie count:", len(cookies))
    print("cf_clearance present:", "YES" if cf_clearance else "NO")
    if cf_clearance:
        print("cf_clearance value:", cf_clearance[:40] + "...")
    print("Turnstile token present:", bool(cf_turnstile_token))
    print("reCAPTCHA v3 token present:", bool(recaptcha_v3_token))
    print("User-Agent:", browser_user_agent[:30] + "..." if browser_user_agent else "None")
    if result.error:
        print("Extraction error:", result.error)
    print(f"Extraction time: {elapsed:.2f}s")
    print("=" * 40)

    if not cf_clearance:
        raise SystemExit("cf_clearance not extracted, cannot proceed.")
