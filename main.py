import asyncio
import re
import time
import uuid
import json
import base64
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox
from curl_cffi import requests
from faker import Faker

ENABLE_RECAPTCHA_V3 = False
ENABLE_CF_TURNSTILE = True

TARGET_URL = "https://pureprescriptions.com/"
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


def log(label, response):
    print(f"--- {label} ---")
    print("status:", response.status_code)
    print("body:", response.text[:500])
    print()


def run_checkout():
    global cookies, browser_user_agent, cf_clearance

    fake = Faker("en_US")
    f = fake.first_name()
    l = fake.last_name()
    t = fake.state_abbr()
    k = f"{f} {l}"
    e = f"{f.lower()}.{l.lower()}@gmail.com"
    s = fake.street_address()
    c = fake.city()
    p = fake.postcode()
    ph = fake.phone_number()
    sess = str(uuid.uuid4())

    if not cf_clearance:
        raise SystemExit("cf_clearance not extracted, cannot proceed.")

    curl_cookies = dict(cookies)
    curl_cookies["cf_clearance"] = cf_clearance

    extra_headers = {"user-agent": browser_user_agent} if browser_user_agent else {}

    with requests.Session(impersonate="firefox133", default_headers=True) as session:
        session.cookies.update(curl_cookies)

        r1 = session.get(
            "https://pureprescriptions.com/product/newgreens-berrygreens/",
            headers={
                "referer": "https://pureprescriptions.com/product-category/best-sellers/",
                **extra_headers,
            },
        )
        log("GET product page", r1)

        r2 = session.post(
            "https://pureprescriptions.com/",
            params={"wc-ajax": "add_to_cart"},
            headers={
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                "origin": "https://pureprescriptions.com",
                "referer": "https://pureprescriptions.com/product/newgreens-berrygreens/",
                **extra_headers,
            },
            data={
                "attribute_pa_size": "30-day-supply-canister",
                "autoship_frequency": "",
                "quantity": "1",
                "product_id": "1566355",
                "variation_id": "1566355",
                "pp2026_notice_transport": "inline",
            },
        )
        log("POST add_to_cart", r2)

        checkout_response = session.get(
            "https://pureprescriptions.com/checkout/",
            headers={
                "referer": "https://pureprescriptions.com/checkout/",
                **extra_headers,
            },
        )
        log("GET checkout", checkout_response)

        au = None
        m = re.search(
            r'_braintree_client_token\s*[=:]\s*\[\s*"([^"]+)"',
            checkout_response.text,
            re.S,
        )
        if m:
            s_token = m.group(1).strip()
            s_token += "=" * (-len(s_token) % 4)
            token_data = json.loads(base64.urlsafe_b64decode(s_token).decode("utf-8"))
            au = token_data.get("authorizationFingerprint")
            print("authorizationFingerprint:", au)
        else:
            print("braintree client token not found")

        m = re.search(
            r'name="woocommerce-process-checkout-nonce"[^>]*value="([^"]+)"',
            checkout_response.text,
        )
        non = m.group(1) if m else None
        print("woocommerce-process-checkout-nonce:", non)

        m = re.search(r'name="_wwp_nonce"[^>]*value="([^"]+)"', checkout_response.text)
        wwp = m.group(1) if m else None
        print("_wwp_nonce:", wwp)
        print()

        json_data = {
            "clientSdkMetadata": {
                "source": "client",
                "integration": "custom",
                "sessionId": sess,
            },
            "query": (
                "mutation TokenizeCreditCard($input: TokenizeCreditCardInput!) {"
                "   tokenizeCreditCard(input: $input) {"
                "     token"
                "     creditCard {"
                "       bin       brandCode       last4       cardholderName"
                "       expirationMonth      expirationYear"
                "       binData {"
                "         prepaid         healthcare         debit"
                "         durbinRegulated         commercial         payroll"
                "         issuingBank         countryOfIssuance         productId"
                "         business         consumer         purchase         corporate"
                "       }"
                "     }"
                "   }"
                " }"
            ),
            "variables": {
                "input": {
                    "creditCard": {
                        "number": "4242424242424242",
                        "expirationMonth": "12",
                        "expirationYear": "2034",
                        "cvv": "123",
                        "billingAddress": {
                            "postalCode": p,
                            "streetAddress": s,
                        },
                    },
                    "options": {
                        "validate": False,
                    },
                },
            },
            "operationName": "TokenizeCreditCard",
        }

        braintree_response = session.post(
            "https://payments.braintree-api.com/graphql",
            headers={
                "authorization": f"Bearer {au}",
                "braintree-version": "2018-05-10",
                "content-type": "application/json",
                "origin": "https://assets.braintreegateway.com",
                "referer": "https://assets.braintreegateway.com/",
            },
            json=json_data,
        )
        log("POST braintree graphql", braintree_response)

        tok = braintree_response.json()["data"]["tokenizeCreditCard"]["token"]
        print("tokenizeCreditCard:", tok)

        client = str(uuid.uuid4())

        data = [
            ("wc_order_attribution_source_type", "typein"),
            ("wc_order_attribution_referrer", "(none)"),
            ("wc_order_attribution_utm_campaign", "(none)"),
            ("wc_order_attribution_utm_source", "(direct)"),
            ("wc_order_attribution_utm_medium", "(none)"),
            ("wc_order_attribution_utm_content", "(none)"),
            ("wc_order_attribution_utm_id", "(none)"),
            ("wc_order_attribution_utm_term", "(none)"),
            ("wc_order_attribution_utm_source_platform", "(none)"),
            ("wc_order_attribution_utm_creative_format", "(none)"),
            ("wc_order_attribution_utm_marketing_tactic", "(none)"),
            ("wc_order_attribution_session_entry", "https://pureprescriptions.com/"),
            ("wc_order_attribution_session_start_time", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            ("wc_order_attribution_session_pages", "4"),
            ("wc_order_attribution_session_count", "1"),
            ("wc_order_attribution_user_agent", browser_user_agent or "Mozilla/5.0"),
            ("checkout_qty_941247095a326f806ffd24f912e6e382", "1"),
            ("autoship_frequency|941247095a326f806ffd24f912e6e382", "15"),
            ("account_password", "Williams#123CR7o"),
            ("billing_email", e),
            ("billing_first_name", f),
            ("billing_last_name", l),
            ("ship_to_different_address", "1"),
            ("shipping_first_name", f),
            ("shipping_last_name", l),
            ("shipping_company", k),
            ("shipping_country", "US"),
            ("shipping_address_1", s),
            ("shipping_address_2", ""),
            ("shipping_city", c),
            ("shipping_state", t),
            ("shipping_postcode", p),
            ("shipping_phone", ph),
            ("order_comments", ""),
            ("_wwp_nonce", wwp),
            ("_wp_http_referer", "/checkout/"),
            ("billing_company", k),
            ("billing_country", "US"),
            ("billing_address_1", s),
            ("billing_address_2", ""),
            ("billing_city", c),
            ("billing_state", t),
            ("billing_postcode", p),
            ("billing_phone", ph),
            ("payment_method", "braintree_cc"),
            ("braintree_cc_nonce_key", tok),
            ("braintree_cc_device_data", f'{{"correlation_id":"{client}"}}'),
            ("braintree_cc_3ds_nonce_key", ""),
            ("braintree_paypal_nonce_key", ""),
            ("braintree_paypal_device_data", f'{{"correlation_id":"{client}"}}'),
            ("braintree_applepay_nonce_key", ""),
            ("braintree_applepay_device_data", f'{{"correlation_id":"{client}"}}'),
            ("woocommerce-process-checkout-nonce", non),
            ("_wp_http_referer", "/?wc-ajax=update_order_review"),
            ("shipping_method[0]", "flat_rate:10"),
            ("wc-points-rewards-max-points", "0"),
            ("pp2026_billing_same_as_shipping", "1"),
        ]

        r3 = session.post(
            "https://pureprescriptions.com/",
            params={"wc-ajax": "checkout"},
            headers={
                "accept": "application/json, text/javascript, */*; q=0.01",
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                "origin": "https://pureprescriptions.com",
                "referer": "https://pureprescriptions.com/checkout/",
                "x-requested-with": "XMLHttpRequest",
                **extra_headers,
            },
            data=data,
        )
        log("POST checkout", r3)

        r4 = session.get(
            "https://pureprescriptions.com/my-account/add-payment-method/",
            headers={
                "referer": "https://pureprescriptions.com/my-account/payment-methods/",
                **extra_headers,
            },
        )
        log("GET add-payment-method", r4)


def main():
    global cookies, cf_clearance, cf_turnstile_token, recaptcha_v3_token, browser_user_agent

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
    print(
        "User-Agent:",
        browser_user_agent[:30] + "..." if browser_user_agent else "None",
    )
    if result.error:
        print("Extraction error:", result.error)
    print(f"Extraction time: {elapsed:.2f}s")
    print("=" * 40)

    if not cf_clearance:
        raise SystemExit("cf_clearance not extracted, cannot proceed.")

    run_checkout()


if __name__ == "__main__":
    main()
