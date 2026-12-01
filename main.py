import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

ENABLE_RECAPTCHA_V3 = False
ENABLE_CF_TURNSTILE = True

TARGET_URL = "https://pureprescriptions.com/checkout/"
# في أعلى الملف
PROXY = "http://krake73891:kraken@proxies.toolz.ovh:8443"  # يُفضل جداً استخدام Residential Proxy هنا إذا استمر الفشل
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
        # التعديل الجراحي: إجبار نظام macOS وإخفاء تحذير البصمة
        options = {
            "headless": self.headless,
            "i_know_what_im_doing": True,
            "os": "macos",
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

        while loop.time() < deadline:
            if page.is_closed():
                return None, last_cookies, "Page closed during wait"
            try:
                last_cookies = await page.context.cookies()
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"

            # 1. Primary: الحصول على Turnstile Token
            try:
                token = await page.evaluate(TURNSTILE_SELECTOR_JS)
                if token and len(token) > 20:
                    return token, last_cookies, cookie_error
            except Exception:
                pass

            # 2. Fallback: التحقق من اكتمال التحدي وتحميل الصفحة
            try:
                title = await page.title()
                html = await page.content()
                
                has_markers = any(marker.lower() in html.lower() for marker in self.CHALLENGE_MARKERS)
                has_cf_chl = "_cf_chl_opt" in html
                
                iframe_visible = False
                try:
                    iframe = page.locator(self.TURNSTILE_IFRAME).first
                    iframe_visible = await iframe.is_visible()
                except Exception:
                    pass
                    
                if (title and "Just a moment" not in title 
                    and not has_markers and not has_cf_chl and not iframe_visible):
                    return "__TURNSTILE_FALLBACK_SUCCESS__", last_cookies, cookie_error
            except Exception:
                pass

            # 3. التفاعل الحالي (محاكاة حركة الماوس بدلاً من force=True)
            try:
                iframe_element = page.frame_locator(self.TURNSTILE_IFRAME)
                checkbox = iframe_element.locator("input[type='checkbox']")
                if await checkbox.count() > 0:
                    # حركات ماوس بشرية
                    await page.mouse.move(100, 200)
                    await asyncio.sleep(0.2)
                    await page.mouse.move(300, 400)
                    await asyncio.sleep(0.3)
                    
                    await checkbox.first.hover()
                    await asyncio.sleep(0.2)
                    await checkbox.first.click(timeout=2000) # إزالة force=True
                else:
                    iframe = page.locator(self.TURNSTILE_IFRAME).first
                    if await iframe.is_visible():
                        await page.mouse.move(100, 200)
                        await asyncio.sleep(0.2)
                        await iframe.hover()
                        await asyncio.sleep(0.2)
                        await iframe.click(timeout=2000) # إزالة force=True
            except Exception:
                pass

            await asyncio.sleep(self.poll_interval)

        return None, last_cookies, "turnstile token timeout"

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
                                if token == "__TURNSTILE_FALLBACK_SUCCESS__":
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

    from curl_cffi import requests
    import json
    import base64

    curl_cookies = dict(cookies)

    with requests.Session(impersonate="firefox133", default_headers=True) as session:
        session.cookies.update(curl_cookies)

        # Request 1: Product Page
        response = session.get(
            'https://pureprescriptions.com/product/newgreens-berrygreens/',
            headers={
                'referer': 'https://pureprescriptions.com/product-category/best-sellers/',
                **({'user-agent': browser_user_agent} if browser_user_agent else {}),
            },
        )
        print("Product Page Status:", response.status_code)

        # Request 2: Add to Cart
        response = session.post(
            'https://pureprescriptions.com/',
            params={'wc-ajax': 'add_to_cart'},
            headers={
                'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'origin': 'https://pureprescriptions.com',
                'referer': 'https://pureprescriptions.com/product/newgreens-berrygreens/',
                **({'user-agent': browser_user_agent} if browser_user_agent else {}),
            },
            data={
                'attribute_pa_size': '30-day-supply-canister',
                'autoship_frequency': '',
                'quantity': '1',
                'product_id': '1566355',
                'variation_id': '1566355',
                'pp2026_notice_transport': 'inline',
            },
        )
        print("Add to Cart Status:", response.status_code)

        # Request 3: Checkout Page (مع الترويسات المحسنة لتقليل كشف البوت)
        response = session.get(
            'https://pureprescriptions.com/checkout/',
            headers={
                'referer': 'https://pureprescriptions.com/cart/',
                'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
                'accept-language': 'en-US,en;q=0.5',
                'sec-fetch-site': 'same-origin',
                'sec-fetch-mode': 'navigate',
                'sec-fetch-dest': 'document',
                'sec-fetch-user': '?1',
                'upgrade-insecure-requests': '1',
                'cache-control': 'max-age=0',
                **({'user-agent': browser_user_agent} if browser_user_agent else {}),
            },
        )
        print("Checkout Status:", response.status_code)
        
        if "Just a moment" in response.text[:2000] or response.headers.get('cf-mitigated') == 'challenge':
            print("\n[!] Cloudflare re-challenged /checkout/. curl_cffi failed.")
        else:
            print("\n[+] Checkout Page loaded successfully!")
            
            au = None
            m = re.search(r'_braintree_client_token\s*[=:]\s*\[\s*"([^"]+)"', response.text, re.S)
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
                print("braintree client token not found")

            m = re.search(r'name="woocommerce-process-checkout-nonce"[^>]*value="([^"]+)"', response.text)
            print('woocommerce-process-checkout-nonce:', m.group(1) if m else None)

            m = re.search(r'name="_wwp_nonce"[^>]*value="([^"]+)"', response.text)
            print('_wwp_nonce:', m.group(1) if m else None)
