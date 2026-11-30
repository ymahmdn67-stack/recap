import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

ENABLE_RECAPTCHA_V3 = False
ENABLE_CF_TURNSTILE = True

TARGET_URL = "https://pureprescriptions.com/checkout/"
PROXY = None
HEADLESS = True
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
    callback_result: Any = None            # ← #1: نتيجة الـ callback


class CloudflareGate:
    TURNSTILE_IFRAME = "iframe[src*='challenges.cloudflare.com']"
    CHALLENGE_MARKERS = (
        "Just a moment",
        "Checking your browser",
        "cf-browser-verification",
        "challenge-platform",
    )
    TURNSTILE_INPUT = "input[name='cf-turnstile-response']"
    TURNSTILE_TEXTAREA = "textarea[name='cf-turnstile-response']"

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
        options = {"headless": self.headless}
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

    # =========================================================================
    # #3: كشف التحدي بشكل صحيح — _cf_chl_opt له الأولوية، ثم DOM Turnstile حقيقي
    # =========================================================================
    async def _detect_challenge(self, page) -> tuple[str, Optional[str]]:
        try:
            html = await page.content()
        except Exception as exc:
            return "error", str(exc)

        # أولوية Managed: حتى لو وُجد Turnstile input، هو جزء من managed widget
        if "_cf_chl_opt" in html:
            return "managed", None

        # Turnstile مستقل = حقل فعلي في DOM (وليس مجرّد ذِكر في script)
        try:
            has_turnstile_input = await page.evaluate(
                "() => !!document.querySelector("
                "\"input[name='cf-turnstile-response'], "
                "textarea[name='cf-turnstile-response']\")"
            )
        except Exception:
            has_turnstile_input = False

        if has_turnstile_input:
            return "turnstile", None

        for marker in self.CHALLENGE_MARKERS:
            if marker.lower() in html.lower():
                return "challenge", None

        return "clear", None

    async def _wait_turnstile_token(self, page) -> tuple[Optional[str], list, Optional[str]]:
        # (بدون تغيير)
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

            try:
                token = await page.evaluate(TURNSTILE_SELECTOR_JS)
                if token and len(token) > 20:
                    return token, last_cookies, cookie_error
            except Exception:
                pass

            try:
                iframe_element = page.frame_locator(self.TURNSTILE_IFRAME)
                checkbox = iframe_element.locator("input[type='checkbox']")
                if await checkbox.count() > 0:
                    await checkbox.first.click(force=True, timeout=2000)
                else:
                    iframe = page.locator(self.TURNSTILE_IFRAME).first
                    if await iframe.is_visible():
                        await iframe.click(force=True, timeout=2000)
            except Exception:
                pass

            await asyncio.sleep(self.poll_interval)

        return None, last_cookies, "turnstile token timeout"

    # =========================================================================
    # #3: _wait_clearance — لا "نجاح كاذب" بمجرد وجود الكوكي
    # =========================================================================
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

            try:
                title = await page.title()
                html = await page.content()
            except Exception:
                await asyncio.sleep(self.poll_interval)
                continue

            page_cleared = (
                "Just a moment" not in (title or "")
                and "challenge-error-text" not in html
                and "_cf_chl_opt" not in html
            )

            if page_cleared:
                for ck in last_cookies:
                    if ck.get("name") == "cf_clearance" and ck.get("value"):
                        return ck["value"], last_cookies, cookie_error
                return None, last_cookies, cookie_error or "page cleared but cf_clearance missing"

            await asyncio.sleep(self.poll_interval)

        return None, last_cookies, "cf_clearance timeout"

    # =========================================================================
    # #3 (جديد): انتظار خروج Managed Challenge — مراقبة الصفحة، لا الكوكي
    # =========================================================================
    async def _wait_managed(self, page) -> tuple[bool, Optional[str], list, Optional[str]]:
        """Returns (cleared, cf_clearance_or_None, cookies, error)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies = []
        cookie_error = None

        while loop.time() < deadline:
            if page.is_closed():
                return False, None, last_cookies, "Page closed during wait"
            try:
                last_cookies = await page.context.cookies()
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"

            try:
                title = await page.title()
                html = await page.content()
            except Exception:
                await asyncio.sleep(self.poll_interval)
                continue

            page_cleared = (
                "Just a moment" not in (title or "")
                and "challenge-error-text" not in html
                and "_cf_chl_opt" not in html
            )

            if page_cleared:
                cf_val = None
                for ck in last_cookies:
                    if ck.get("name") == "cf_clearance" and ck.get("value"):
                        cf_val = ck["value"]
                        break
                return True, cf_val, last_cookies, cookie_error

            await asyncio.sleep(self.poll_interval)

        return False, None, last_cookies, "managed challenge timeout"

    async def solve(self, post_clear_callback: Optional[Callable] = None) -> GateResult:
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
        callback_result = None                      # ← #1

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
                        except Exception:
                            pass
                    page.on("response", on_response)

                try:
                    await page.goto(self.url, timeout=self.timeout)

                    try:
                        browser_ua = await page.evaluate("navigator.userAgent")
                    except Exception:
                        pass

                    await asyncio.sleep(2)

                    if ENABLE_CF_TURNSTILE:
                        kind, detect_err = await self._detect_challenge(page)

                        if kind == "error":
                            error_msg = f"Detection failed: {detect_err}"
                        elif kind == "turnstile":
                            token, final_cookies, wait_err = await self._wait_turnstile_token(page)
                            if token:
                                cleared = True
                                if wait_err:
                                    error_msg = wait_err
                            else:
                                error_msg = wait_err
                        elif kind == "managed":                     # ← #3 جديد
                            managed_ok, cookie, final_cookies, wait_err = await self._wait_managed(page)
                            if managed_ok:
                                cleared = True
                            if wait_err:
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

                    if ENABLE_RECAPTCHA_V3 and not recaptcha_holder["token"]:
                        loop = asyncio.get_running_loop()
                        short_deadline = loop.time() + min(5.0, self.timeout / 1000)
                        while loop.time() < short_deadline:
                            if recaptcha_holder["token"]:
                                break
                            await asyncio.sleep(self.poll_interval)

                    # ← #1: تنفيذ callback داخل المتصفح قبل إغلاقه
                    if cleared and post_clear_callback is not None:
                        try:
                            callback_result = await post_clear_callback(page)
                        except Exception as exc:
                            cb_msg = f"post_clear_callback failed: {exc}"
                            error_msg = f"{error_msg}; {cb_msg}" if error_msg else cb_msg

                except Exception as exc:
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
                        except Exception:
                            pass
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
            callback_result=callback_result,        # ← #1
        )


async def run_once(
    url: str = TARGET_URL,
    proxy: Optional[str] = PROXY,
    headless: bool = HEADLESS,
    post_clear_callback: Optional[Callable] = None,   # ← #1
) -> GateResult:
    global cookies, cf_turnstile_token, recaptcha_v3_token, browser_user_agent, cf_clearance

    gate = CloudflareGate(target_url=url, proxy=proxy, headless=headless)
    res = await gate.solve(post_clear_callback=post_clear_callback)

    cookies = {ck["name"]: ck["value"] for ck in res.cookies if ck.get("name")}
    cf_turnstile_token = res.token
    recaptcha_v3_token = res.recaptcha_v3_token
    browser_user_agent = res.user_agent
    cf_clearance = cookies.get("cf_clearance") or res.cookie

    return res


# =============================================================================
# #1: تنفيذ دورة الـ checkout بالكامل داخل Camoufox (لا خروج إلى curl_cffi)
# =============================================================================
if __name__ == "__main__":
    PRODUCT_URL = "https://pureprescriptions.com/product/newgreens-berrygreens/"
    CHECKOUT_URL = "https://pureprescriptions.com/checkout/"

    async def _wait_until_no_challenge(page, timeout_s: int = 60) -> bool:
        """يعيد True إذا خرجت الصفحة من تحدي Cloudflare."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            try:
                title = await page.title()
            except Exception:
                await asyncio.sleep(0.5)
                continue
            if "Just a moment" not in (title or ""):
                return True
            await asyncio.sleep(0.5)
        return False

    async def browser_checkout(page) -> dict:
        # 1) زيارة صفحة المنتج (تنقّل طبيعي، يحاكي المستخدم الحقيقي)
        await page.goto(PRODUCT_URL, wait_until="domcontentloaded", timeout=TIMEOUT)
        await _wait_until_no_challenge(page, timeout_s=30)
        await asyncio.sleep(1)

        # 2) add_to_cart عبر fetch من داخل الصفحة (نفس الجلسة، نفس TLS)
        cart = await page.evaluate(
            """
            async (payload) => {
                const body = new URLSearchParams(payload).toString();
                const r = await fetch('/?wc-ajax=add_to_cart', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'content-type': 'application/x-www-form-urlencoded; charset=UTF-8'},
                    body
                });
                return { status: r.status, text: await r.text() };
            }
            """,
            {
                'attribute_pa_size': '30-day-supply-canister',
                'autoship_frequency': '',
                'quantity': '1',
                'product_id': '1566355',
                'variation_id': '1566355',
                'pp2026_notice_transport': 'inline',
            },
        )

        # 3) الانتقال إلى /checkout/ داخل نفس الجلسة (يتولّى المتصفح Referer + sec-fetch-*)
        await page.goto(CHECKOUT_URL, wait_until="domcontentloaded", timeout=TIMEOUT)

        # 4) انتظار خروج Managed Challenge
        cleared = await _wait_until_no_challenge(page, timeout_s=60)
        await asyncio.sleep(2)  # استقرار JS

        final_url = page.url
        html = await page.content()
        return {
            "cart_status": cart.get("status"),
            "cart_snippet": (cart.get("text") or "")[:300],
            "checkout_cleared": cleared,
            "checkout_html": html,
            "checkout_url": final_url,
            "checkout_title": await page.title(),
        }

    start = time.time()
    result = asyncio.run(run_once(post_clear_callback=browser_checkout))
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

    if not result.cleared:
        raise SystemExit("Challenge not cleared on /, cannot proceed.")

    cb = result.callback_result
    if not cb:
        raise SystemExit("browser_checkout did not return a result — aborting.")

    print()
    print("=" * 40)
    print("BROWSER-NATIVE CHECKOUT SUMMARY")
    print("=" * 40)
    print("Cart status:", cb.get("cart_status"))
    print("Checkout URL:", cb.get("checkout_url"))
    print("Checkout title:", cb.get("checkout_title"))
    print("Checkout cleared:", cb.get("checkout_cleared"))

    if not cb.get("checkout_cleared") or "Just a moment" in (cb.get("checkout_title") or ""):
        raise SystemExit(
            "Managed Challenge on /checkout/ did NOT clear inside browser. "
            f"Title: {cb.get('checkout_title')!r}. Try HEADLESS=False أو warm-up إضافي."
        )

    checkout_html = cb.get("checkout_html") or ""
    print("Checkout HTML size:", len(checkout_html), "bytes")

    import json
    import base64

    au = None
    m = re.search(r'_braintree_client_token\s*[=:]\s*\[\s*"([^"]+)"', checkout_html, re.S)
    if m:
        s = m.group(1).strip()
        s += "=" * (-len(s) % 4)
        try:
            token_data = json.loads(base64.urlsafe_b64decode(s).decode("utf-8"))
            au = token_data.get("authorizationFingerprint")
            print("authorizationFingerprint:", au)
        except Exception as exc:
            print("braintree token decode failed:", exc)
    else:
        print("braintree client token not found in checkout HTML")

    m = re.search(r'name="woocommerce-process-checkout-nonce"[^>]*value="([^"]+)"', checkout_html)
    non = m.group(1) if m else None
    print('woocommerce-process-checkout-nonce:', non)

    m = re.search(r'name="_wwp_nonce"[^>]*value="([^"]+)"', checkout_html)
    wwp = m.group(1) if m else None
    print('_wwp_nonce:', wwp)
