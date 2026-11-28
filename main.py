# Standard Libraries
import asyncio
import base64
import json
import re
import sys
import time
import uuid
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse, urlencode

# External Libraries
import requests
from curl_cffi import requests as curl_requests
from faker import Faker
from camoufox.async_api import AsyncCamoufox


# ============================================================
# CONFIG
# ============================================================
ENABLE_RECAPTCHA_V3 = False
ENABLE_CF_TURNSTILE = True

TARGET_URL = "https://pureprescriptions.com/"
PROXY = None
HEADLESS = True
TIMEOUT = 60000          # Camoufox browser timeout (ms)
HTTP_TIMEOUT = 30        # requests / curl_cffi timeout (s)
POLL_INTERVAL = 0.5

PRODUCT_ID = "719306"
CATEGORY_URL = "https://pureprescriptions.com/product-category/womens-health/"
CART_URL = "https://pureprescriptions.com/cart/"
CHECKOUT_URL = "https://pureprescriptions.com/checkout/"

RECAPTCHA_RELOAD_PATTERNS = (
    "recaptcha/api2/reload",
    "recaptcha/enterprise/reload",
)

# --- Faker / identity (persist across phases) ---
fake = Faker("en_US")
F = fake.first_name()
L = fake.last_name()
T = fake.state_abbr()
K = f"{F} {L}"
E = f"{F.lower()}.{L.lower()}.{uuid.uuid4().hex[:6]}@gmail.com"
S = fake.street_address()
C = fake.city()
P = fake.postcode()
PH = re.sub(r"\D", "", fake.phone_number())[-10:]
SDK_SESSION_ID = str(uuid.uuid4())

# --- Shared state ---
cookies: dict = {}
cf_turnstile_token: Optional[str] = None
recaptcha_v3_token: Optional[str] = None
browser_user_agent: Optional[str] = None
result: Optional["GateResult"] = None


# ============================================================
# CLOUDFLARE GATE
# ============================================================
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

    def __init__(self, target_url, proxy=None, headless=True,
                 timeout=TIMEOUT, poll_interval=POLL_INTERVAL):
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
            pp = urlparse(self.proxy)
            cfg = {"server": f"{pp.scheme}://{pp.hostname}:{pp.port}"}
            if pp.username and pp.password:
                cfg["username"] = pp.username
                cfg["password"] = pp.password
            options["proxy"] = cfg
        return AsyncCamoufox(**options)

    async def _detect_challenge(self, page):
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

    async def _wait_turnstile_token(self, page):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies, cookie_error = [], None
        while loop.time() < deadline:
            if page.is_closed():
                return None, last_cookies, "Page closed during wait"
            try:
                last_cookies = await page.context.cookies()
            except Exception as exc:
                cookie_error = f"Failed to read cookies: {exc}"
            try:
                token = await page.evaluate(
                    f"""(() => {{
                        const el = document.querySelector("{self.TURNSTILE_INPUT}")
                                 || document.querySelector("{self.TURNSTILE_TEXTAREA}");
                        return el ? el.value : null;
                    }})()"""
                )
                if token and len(token) > 20:
                    return token, last_cookies, cookie_error
            except Exception:
                pass
            try:
                iframe_el = page.frame_locator(self.TURNSTILE_IFRAME)
                cb = iframe_el.locator("input[type='checkbox']")
                if await cb.count() > 0:
                    await cb.first.click(force=True, timeout=2000)
                else:
                    iframe = page.locator(self.TURNSTILE_IFRAME).first
                    if await iframe.is_visible():
                        await iframe.click(force=True, timeout=2000)
            except Exception:
                pass
            await asyncio.sleep(self.poll_interval)
        return None, last_cookies, "turnstile token timeout"

    async def _wait_clearance(self, page):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout / 1000
        last_cookies, cookie_error = [], None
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

    async def solve(self):
        kind, cleared, token, cookie = "unknown", False, None, None
        final_cookies, error_msg, page_url, page_title = [], None, None, None
        browser_ua, recaptcha_holder = None, {"token": None}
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
                        elif kind == "challenge":
                            cookie, final_cookies, wait_err = await self._wait_clearance(page)
                            if cookie:
                                cleared = True
                            if wait_err:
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
                        deadline = loop.time() + min(5.0, self.timeout / 1000)
                        while loop.time() < deadline:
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
                        error_msg = "Page closed unexpectedly"

        except Exception as exc:
            if not error_msg:
                error_msg = str(exc)

        return GateResult(
            cleared=cleared,
            cookie=cookie,
            token=token if ENABLE_CF_TURNSTILE else None,
            recaptcha_v3_token=recaptcha_holder["token"] if ENABLE_RECAPTCHA_V3 else None,
            user_agent=browser_ua,
            cookies=final_cookies,
            challenge_type=kind,
            error=error_msg,
            page_url=page_url,
            page_title=page_title,
        )


async def run_once(url=TARGET_URL, proxy=PROXY, headless=HEADLESS):
    global cookies, cf_turnstile_token, recaptcha_v3_token, browser_user_agent
    gate = CloudflareGate(target_url=url, proxy=proxy, headless=headless)
    res = await gate.solve()
    cookies = {ck["name"]: ck["value"] for ck in res.cookies if ck.get("name")}
    cf_turnstile_token = res.token
    recaptcha_v3_token = res.recaptcha_v3_token
    browser_user_agent = res.user_agent
    return res


# ============================================================
# TRACKER — HTTP & Cookies (read-only)
# ============================================================
_prev_cookies_snapshot: dict = {}
_request_counter = 0


def _snapshot_cookies(session) -> dict:
    if session is None:
        return {}
    out: dict = {}
    try:
        cj = session.cookies
        jar = getattr(cj, "jar", None)
        if jar is not None:
            for ck in jar:
                name = getattr(ck, "name", None)
                if name:
                    out[name] = getattr(ck, "value", None)
            return out
        if hasattr(cj, "get_dict"):
            d = cj.get_dict()
            if isinstance(d, dict):
                for kk, vv in d.items():
                    if isinstance(vv, str):
                        out[kk] = vv
                    elif isinstance(vv, dict):
                        for sub in vv.values():
                            if isinstance(sub, dict) and "value" in sub:
                                out[sub.get("name") or kk] = sub["value"]
    except Exception as exc:
        print(f"[TRACKER] _snapshot_cookies error: {exc}")
    return out


def _diff_cookies(before, after):
    added = sorted(n for n in after if n not in before)
    removed = sorted(n for n in before if n not in after)
    updated = sorted(n for n in after if n in before and after[n] != before[n])
    return added, updated, removed


def _safe_json(response):
    if response is None:
        return None, "no response"
    try:
        return response.json(), None
    except Exception as exc:
        return None, str(exc)


def _get_set_cookie_headers(response) -> list:
    if response is None:
        return []
    try:
        headers = response.headers
    except Exception:
        return []
    for attr in ("get_list", "get_all"):
        try:
            if hasattr(headers, attr):
                v = getattr(headers, attr)("set-cookie")
                if v:
                    return list(v) if not isinstance(v, str) else [v]
        except Exception:
            continue
    try:
        v = headers.get("set-cookie")
    except Exception:
        return []
    if not v:
        return []
    if isinstance(v, str):
        parts = [x.strip() for x in v.split("\n") if x.strip()]
        return parts if parts else [v]
    return list(v)


def _extract_cookie_names_from_set_cookie(set_cookie_headers) -> list:
    names = []
    for h in set_cookie_headers or []:
        part = h.split(";", 1)[0].strip()
        if "=" in part:
            name = part.split("=", 1)[0].strip()
            if name:
                names.append(name)
    return names


# ---------- STRICT check functions ----------
def _check_add_to_cart(response):
    if response is None:
        return False, "no response"
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    body, jerr = _safe_json(response)
    if jerr:
        return False, f"invalid JSON ({jerr})"
    if not isinstance(body, dict):
        return False, f"unexpected JSON type: {type(body).__name__}"
    if body.get("error") is True:
        msg = body.get("message") or body.get("product_url") or "unknown"
        return False, f"application error: {msg}"
    if "cart_hash" in body or "fragments" in body or "cart_url" in body:
        return True, "response contains cart markers"
    return False, f"no success markers; keys={sorted(body.keys())}"


def _check_checkout_get(response):
    if response is None:
        return False, "no response"
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    return True, "checkout page returned 200"


def _check_checkout_post(response):
    if response is None:
        return False, "no response"
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    body, jerr = _safe_json(response)
    if jerr:
        return False, f"invalid JSON ({jerr})"
    if not isinstance(body, dict):
        return False, f"unexpected JSON type: {type(body).__name__}"
    if body.get("result") == "failure" or body.get("messages"):
        msgs = body.get("messages") or body.get("result")
        return False, f"application rejected: {msgs}"
    if body.get("result") == "success":
        redir = body.get("redirect") or "(no redirect)"
        return True, f"success, redirect={redir}"
    return False, f"unrecognized response; keys={sorted(body.keys())}"


def _track_request(session, method, url, response, start_time,
                   error=None, operation_check=None):
    global _request_counter, _prev_cookies_snapshot
    _request_counter += 1
    elapsed = time.time() - start_time
    is_external = session is None

    if is_external:
        before, after = {}, {}
    else:
        before = _prev_cookies_snapshot
        after = _snapshot_cookies(session)

    added, updated, removed = _diff_cookies(before, after)
    status = getattr(response, "status_code", None) if response is not None else None
    reason = getattr(response, "reason", "") if response is not None else ""
    status_str = f"{status} {reason}".strip() if status else "N/A"

    final_url = None
    if response is not None:
        try:
            final_url = str(response.url)
        except Exception:
            final_url = None

    content_type = ""
    if response is not None:
        try:
            content_type = (response.headers.get("content-type") or "")
        except Exception:
            content_type = ""

    set_cookie_headers = _get_set_cookie_headers(response)
    set_cookie_names = _extract_cookie_names_from_set_cookie(set_cookie_headers)
    http_ok = response is not None and status is not None and 200 <= status < 400

    print(f"\n========== REQUEST #{_request_counter} ==========")
    print(f"Method: {method}")
    print(f"URL: {url}")
    if is_external:
        print("Session: EXTERNAL")
    print(f"Status: {status_str}")
    print(f"Time: {elapsed:.2f}s")
    if final_url and final_url != url:
        print(f"Final URL: {final_url}")
    if content_type:
        print(f"Content-Type: {content_type}")
    print(f"HTTP Result: {'SUCCESS' if http_ok else 'FAILED'}")
    if error:
        print(f"Error: {error}")

    print("========== COOKIE TRACKING ==========")
    if is_external:
        print("Cookie tracking: N/A (external request)")
    else:
        print(f"Session Before: {len(before)}")
        print(f"Session After: {len(after)}")
        print(f"Set-Cookie Received: {'YES' if set_cookie_headers else 'NO'}")
        if set_cookie_names:
            print(f"Set-Cookie Names: {set_cookie_names}")
        print(f"Added: {len(added)}")
        print(f"Updated: {len(updated)}")
        print(f"Removed: {len(removed)}")
        print(f"cf_clearance in session: {'YES' if 'cf_clearance' in after else 'NO'}")

    print("========== DIAGNOSIS ==========")
    if is_external:
        print("External request; cookie tracking does not apply.")
    else:
        if operation_check is not None:
            try:
                ok, msg = operation_check(response)
                print(f"Operation Result: {'SUCCESS' if ok else 'FAILED'}")
                if msg:
                    print(f"Operation Detail: {msg}")
            except Exception as exc:
                print(f"Operation Result: ERROR ({exc})")
        else:
            print("Operation Result: NOT VERIFIED")

        if not (added or updated or removed):
            if set_cookie_headers:
                print("No cookie changes despite Set-Cookie header.")
            else:
                print("No cookie changes detected (expected for many requests).")
        else:
            print(f"Cookie changes: {len(added)} added, "
                  f"{len(updated)} updated, {len(removed)} removed.")
    print("=" * 40)

    if not is_external:
        _prev_cookies_snapshot = after


def _tracked(session, method, url, operation_check=None, **kwargs):
    start = time.time()
    try:
        if session is None:
            response = getattr(requests, method.lower())(url, **kwargs)
        else:
            response = getattr(session, method.lower())(url, **kwargs)
    except Exception as exc:
        _track_request(session, method, url, None, start,
                       error=str(exc), operation_check=operation_check)
        raise
    _track_request(session, method, url, response, start,
                   error=None, operation_check=operation_check)
    return response


# ============================================================
# HELPERS
# ============================================================
def _preflight(session, expected_ua) -> bool:
    """Verify cf_clearance is accepted by Cloudflare before real traffic."""
    print("\n[PREFLIGHT] Testing session with /robots.txt ...")
    try:
        resp = session.get(
            "https://pureprescriptions.com/robots.txt",
            headers={"user-agent": expected_ua} if expected_ua else {},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code in (200, 404):
            print(f"[PREFLIGHT] OK ({resp.status_code})")
            return True
        if resp.status_code == 403:
            print(f"[PREFLIGHT] FAILED: 403 (cf_clearance rejected)")
            print("  Possible causes:")
            print("   - UA mismatch between Camoufox and curl_cffi impersonate")
            print("   - Missing __cf_bm cookie")
            print("   - IP changed between browser and HTTP phases")
            return False
        print(f"[PREFLIGHT] Unexpected status: {resp.status_code}")
        return False
    except Exception as exc:
        print(f"[PREFLIGHT] Exception: {exc}")
        return False


def _extract_cart_key(html: str) -> Optional[str]:
    patterns = [
        r'name="cart\[([a-f0-9]{32})\]\[qty\]"',
        r'data-cart_item_key="([a-f0-9]{32})"',
        r'"cart_item_key":"([a-f0-9]{32})"',
        r'name="checkout_qty_([a-f0-9]{32})"',
    ]
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None


# ============================================================
# MAIN
# ============================================================
def main() -> int:
    global result, browser_user_agent, cookies

    r = None
    try:
        # ---------- PHASE 1: Cloudflare gate ----------
        print("=" * 60)
        print("PHASE 1: CLOUDFLARE GATE (Camoufox)")
        print("=" * 60)
        t0 = time.time()
        result = asyncio.run(run_once())
        print(f"\nCleared: {result.cleared}")
        print(f"Challenge: {result.challenge_type}")
        print(f"Cookies: {len(cookies)}")
        print(f"Camoufox UA: {browser_user_agent}")
        print(f"Elapsed: {time.time() - t0:.2f}s")

        if not result.cleared:
            print(f"\n[FATAL] Gate not cleared: {result.error}")
            return 1

        cf_clearance = next(
            (c["value"] for c in result.cookies if c.get("name") == "cf_clearance"),
            None,
        )
        if not cf_clearance:
            print("[FATAL] No cf_clearance cookie obtained")
            return 1

        # ---------- PHASE 2: Seed curl_cffi session ----------
        print("\n" + "=" * 60)
        print("PHASE 2: SESSION SEEDING (curl_cffi)")
        print("=" * 60)
        r = curl_requests.Session(impersonate="firefox133")

        seeded = 0
        for name, value in cookies.items():
            if name and value is not None:
                try:
                    r.cookies.set(name, str(value),
                                  domain="pureprescriptions.com", path="/")
                    seeded += 1
                except Exception as exc:
                    print(f"  ! Failed to seed '{name}': {exc}")
        print(f"Seeded {seeded}/{len(cookies)} cookies")
        globals()["_prev_cookies_snapshot"] = _snapshot_cookies(r)

        # UA: prefer browser's UA (must match cf_clearance)
        effective_ua = browser_user_agent

        # ---------- PHASE 2.5: Preflight ----------
        if not _preflight(r, effective_ua):
            print("[WARN] Preflight failed. Continuing anyway.")

        # ---------- PHASE 3: Category page ----------
        print("\n" + "=" * 60)
        print("PHASE 3: CATEGORY PAGE")
        print("=" * 60)
        hdr = {
            'authority': 'pureprescriptions.com',
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'referer': 'https://pureprescriptions.com/',
            'sec-fetch-dest': 'document',
            'sec-fetch-mode': 'navigate',
            'sec-fetch-site': 'same-origin',
            'upgrade-insecure-requests': '1',
        }
        if effective_ua:
            hdr['user-agent'] = effective_ua

        cat_resp = _tracked(r, "GET", CATEGORY_URL, headers=hdr, timeout=HTTP_TIMEOUT)
        if cat_resp.status_code != 200:
            print(f"[WARN] Category page returned {cat_resp.status_code}")

        # ---------- PHASE 4: Add to cart ----------
        print("\n" + "=" * 60)
        print("PHASE 4: ADD TO CART")
        print("=" * 60)
        hdr = {
            'authority': 'pureprescriptions.com',
            'accept': 'application/json, text/javascript, */*; q=0.01',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
            'origin': 'https://pureprescriptions.com',
            'referer': CATEGORY_URL,
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-origin',
            'x-requested-with': 'XMLHttpRequest',
        }
        if effective_ua:
            hdr['user-agent'] = effective_ua

        add_resp = _tracked(
            r, "POST", "https://pureprescriptions.com/",
            operation_check=_check_add_to_cart,
            params={'wc-ajax': 'add_to_cart'},
            headers=hdr,
            data=urlencode({'product_id': PRODUCT_ID, 'quantity': '1'}),
            timeout=HTTP_TIMEOUT,
        )
        ok, msg = _check_add_to_cart(add_resp)
        if not ok:
            print(f"\n[FATAL] add_to_cart failed: {msg}")
            return 1
        print(f"[OK] add_to_cart: {msg}")

        # ---------- PHASE 5: Cart page → extract item key ----------
        print("\n" + "=" * 60)
        print("PHASE 5: CART PAGE (extract item key)")
        print("=" * 60)
        hdr = {
            'authority': 'pureprescriptions.com',
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'referer': CATEGORY_URL,
            'sec-fetch-dest': 'document',
            'sec-fetch-mode': 'navigate',
            'sec-fetch-site': 'same-origin',
        }
        if effective_ua:
            hdr['user-agent'] = effective_ua

        cart_resp = _tracked(r, "GET", CART_URL, headers=hdr, timeout=HTTP_TIMEOUT)
        cart_key = _extract_cart_key(cart_resp.text)
        if not cart_key:
            print("[FATAL] Could not extract cart item key from /cart/")
            print(f"  Status: {cart_resp.status_code}")
            print(f"  Body preview: {cart_resp.text[:300]}")
            return 1
        print(f"[OK] cart item key: {cart_key}")

        has_autoship = 'autoship' in cart_resp.text.lower()
        print(f"[INFO] autoship detected: {has_autoship}")

        # ---------- PHASE 6: Checkout GET ----------
        print("\n" + "=" * 60)
        print("PHASE 6: CHECKOUT PAGE (extract tokens)")
        print("=" * 60)
        hdr = {
            'authority': 'pureprescriptions.com',
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'referer': CART_URL,
            'sec-fetch-dest': 'document',
            'sec-fetch-mode': 'navigate',
            'sec-fetch-site': 'same-origin',
        }
        if effective_ua:
            hdr['user-agent'] = effective_ua

        checkout_resp = _tracked(
            r, "GET", CHECKOUT_URL, headers=hdr,
            operation_check=_check_checkout_get,
            timeout=HTTP_TIMEOUT,
        )
        if checkout_resp.status_code == 403:
            print("[FATAL] /checkout/ 403 — Cloudflare rejects session")
            return 1
        if checkout_resp.status_code != 200:
            print(f"[FATAL] /checkout/ returned {checkout_resp.status_code}")
            return 1

        # Extract braintree token
        au = None
        m = re.search(
            r'_braintree_client_token\s*[=:]\s*\[\s*"([^"]+)"',
            checkout_resp.text, re.S,
        )
        if m:
            try:
                s_tok = m.group(1).strip()
                s_tok += "=" * (-len(s_tok) % 4)
                token_data = json.loads(
                    base64.urlsafe_b64decode(s_tok).decode("utf-8")
                )
                if isinstance(token_data, dict):
                    au = token_data.get("authorizationFingerprint")
            except Exception as exc:
                print(f"[CHECKOUT] Braintree decode failed: {exc}")

        if not au:
            print("[FATAL] No braintree authorizationFingerprint")
            return 1

        # Extract nonces
        m = re.search(
            r'name="woocommerce-process-checkout-nonce"[^>]*value="([^"]+)"',
            checkout_resp.text,
        )
        non = m.group(1) if m else None
        m = re.search(r'name="_wwp_nonce"[^>]*value="([^"]+)"', checkout_resp.text)
        wwp = m.group(1) if m else None
        if not non or not wwp:
            print("[FATAL] Missing checkout nonces")
            return 1

        # Extract shipping method
        m = re.search(
            r'name="shipping_method\[0\]"[^>]*value="([^"]+)"',
            checkout_resp.text,
        )
        shipping_method = m.group(1) if m else "flat_rate:10"
        print(f"[OK] shipping_method: {shipping_method}")

        # Detect terms
        needs_terms = bool(re.search(r'name="terms["\s]', checkout_resp.text))
        needs_tac = bool(re.search(r'name="terms-and-conditions"', checkout_resp.text))
        print(f"[INFO] terms: {needs_terms}, terms-and-conditions: {needs_tac}")

        # ---------- PHASE 7: Braintree tokenization ----------
        print("\n" + "=" * 60)
        print("PHASE 7: BRAINTREE TOKENIZATION")
        print("=" * 60)
        bt_hdr = {
            'authority': 'payments.braintree-api.com',
            'accept': '*/*',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'authorization': f'Bearer {au}',
            'braintree-version': '2018-05-10',
            'content-type': 'application/json',
            'origin': 'https://assets.braintreegateway.com',
            'referer': 'https://assets.braintreegateway.com/',
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'cross-site',
            'user-agent': effective_ua or 'Mozilla/5.0',
        }
        bt_payload = {
            'clientSdkMetadata': {
                'source': 'client',
                'integration': 'custom',
                'sessionId': SDK_SESSION_ID,
            },
            'query': (
                'mutation TokenizeCreditCard($input: TokenizeCreditCardInput!) '
                '{ tokenizeCreditCard(input: $input) { token creditCard { bin '
                'brandCode last4 cardholderName expirationMonth expirationYear '
                'binData { prepaid healthcare debit durbinRegulated commercial '
                'payroll issuingBank countryOfIssuance productId business '
                'consumer purchase corporate } } } }'
            ),
            'variables': {
                'input': {
                    'creditCard': {
                        'number': '4242424242424242',
                        'expirationMonth': '12',
                        'expirationYear': '2034',
                        'cvv': '123',
                        'billingAddress': {
                            'postalCode': P,
                            'streetAddress': S,
                        },
                    },
                    'options': {'validate': False},
                },
            },
            'operationName': 'TokenizeCreditCard',
        }
        bt_resp = _tracked(
            None, "POST", 'https://payments.braintree-api.com/graphql',
            headers=bt_hdr, json=bt_payload, timeout=HTTP_TIMEOUT,
        )
        tok = None
        if bt_resp is not None and 200 <= bt_resp.status_code < 300:
            body, jerr = _safe_json(bt_resp)
            if jerr:
                print(f"[BRAINTREE] Invalid JSON: {jerr}")
            elif isinstance(body, dict):
                data = body.get("data")
                tcc = data.get("tokenizeCreditCard") if isinstance(data, dict) else None
                if isinstance(tcc, dict):
                    tok = tcc.get("token")
        if not tok:
            print("[FATAL] Braintree tokenization failed")
            return 1
        print(f"[OK] braintree token: {tok[:20]}...")

        # ---------- PHASE 8: Checkout submit ----------
        print("\n" + "=" * 60)
        print("PHASE 8: CHECKOUT SUBMIT")
        print("=" * 60)
        hdr = {
            'authority': 'pureprescriptions.com',
            'accept': 'application/json, text/javascript, */*; q=0.01',
            'accept-language': 'ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7',
            'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
            'origin': 'https://pureprescriptions.com',
            'referer': CHECKOUT_URL,
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-origin',
            'x-requested-with': 'XMLHttpRequest',
        }
        if effective_ua:
            hdr['user-agent'] = effective_ua

        corr = json.dumps({"correlation_id": SDK_SESSION_ID})
        submit_data = [
            # Attribution
            ('wc_order_attribution_source_type', 'typein'),
            ('wc_order_attribution_referrer', '(none)'),
            ('wc_order_attribution_utm_campaign', '(none)'),
            ('wc_order_attribution_utm_source', '(direct)'),
            ('wc_order_attribution_utm_medium', '(none)'),
            ('wc_order_attribution_utm_content', '(none)'),
            ('wc_order_attribution_utm_id', '(none)'),
            ('wc_order_attribution_utm_term', '(none)'),
            ('wc_order_attribution_utm_source_platform', '(none)'),
            ('wc_order_attribution_utm_creative_format', '(none)'),
            ('wc_order_attribution_utm_marketing_tactic', '(none)'),
            ('wc_order_attribution_session_entry', 'https://pureprescriptions.com/'),
            ('wc_order_attribution_session_start_time',
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            ('wc_order_attribution_session_pages', '4'),
            ('wc_order_attribution_session_count', '1'),
            ('wc_order_attribution_user_agent', effective_ua or 'Mozilla/5.0'),
            # Cart (dynamic key)
            (f'checkout_qty_{cart_key}', '1'),
            # Billing (single source of truth)
            ('billing_first_name', F),
            ('billing_last_name', L),
            ('billing_company', K),
            ('billing_country', 'US'),
            ('billing_address_1', S),
            ('billing_address_2', ''),
            ('billing_city', C),
            ('billing_state', T),
            ('billing_postcode', P),
            ('billing_phone', PH),
            ('billing_email', E),
            # Same address
            ('ship_to_different_address', '0'),
            # Order
            ('order_comments', ''),
            ('shipping_method[0]', shipping_method),
            ('payment_method', 'braintree_cc'),
            # Nonces
            ('woocommerce-process-checkout-nonce', non),
            ('_wwp_nonce', wwp),
            # Braintree
            ('braintree_cc_nonce_key', tok),
            ('braintree_cc_device_data', corr),
            ('braintree_cc_3ds_nonce_key', ''),
            ('braintree_paypal_nonce_key', ''),
            ('braintree_paypal_device_data', corr),
            ('braintree_applepay_nonce_key', ''),
            ('braintree_applepay_device_data', corr),
            # Misc
            ('wc-points-rewards-max-points', '0'),
        ]
        if has_autoship:
            submit_data.append((f'autoship_frequency|{cart_key}', '15'))
        if needs_terms:
            submit_data.append(('terms', 'on'))
        if needs_tac:
            submit_data.append(('terms-and-conditions', 'on'))

        submit_body = urlencode(submit_data).encode("utf-8")
        hdr["content-length"] = str(len(submit_body))

        submit_resp = _tracked(
            r, "POST", "https://pureprescriptions.com/",
            operation_check=_check_checkout_post,
            params={'wc-ajax': 'checkout'},
            headers=hdr,
            data=submit_body,
            timeout=HTTP_TIMEOUT,
        )
        ok, msg = _check_checkout_post(submit_resp)
        if ok:
            print(f"\n[SUCCESS] {msg}")
            return 0
        print(f"\n[FAILED] {msg}")
        body, _ = _safe_json(submit_resp)
        if body:
            print(f"  Response: {json.dumps(body, indent=2)[:1000]}")
        return 1

    except Exception as exc:
        print(f"\n[EXCEPTION] {exc}")
        import traceback
        traceback.print_exc()
        return 1
    finally:
        try:
            if r is not None:
                r.close()
        except Exception:
            pass


# ============================================================
# TESTS (offline)
# ============================================================
def _run_tests() -> int:
    import io
    from contextlib import redirect_stdout

    passed = failed = 0

    def check(name, fn):
        nonlocal passed, failed
        try:
            fn()
            print(f"PASS: {name}")
            passed += 1
        except AssertionError as exc:
            print(f"FAIL: {name} -> {exc}")
            failed += 1
        except Exception as exc:
            print(f"ERROR: {name} -> {exc}")
            failed += 1

    class FakeCookie:
        def __init__(self, name, value):
            self.name, self.value = name, value

    class FakeJar:
        def __init__(self, items):
            self._items = [FakeCookie(n, v) for n, v in items.items()]
        def __iter__(self):
            return iter(self._items)

    class FakeCookies:
        def __init__(self, items):
            self.jar = FakeJar(items)

    class FakeSession:
        def __init__(self, items):
            self.cookies = FakeCookies(items)

    class FakeHeaders:
        def __init__(self, d):
            self._d = {k.lower(): v for k, v in d.items()}
        def get(self, k, default=""):
            return self._d.get(k.lower(), default)

    class FakeResponse:
        def __init__(self, status=200, headers=None, body=b"", url="http://x/"):
            self.status_code = status
            self.headers = FakeHeaders(headers or {})
            self._body = body
            self.url = url
            self.reason = "OK" if status < 400 else "Error"
        @property
        def text(self):
            return self._body.decode("utf-8", "ignore") if isinstance(self._body, bytes) else self._body
        def json(self):
            return json.loads(self.text)

    def _reset(prev):
        globals()["_request_counter"] = 0
        globals()["_prev_cookies_snapshot"] = prev

    # ---- Cookie tracking ----
    def t1():
        _reset({"a": "1"})
        s = FakeSession({"a": "1"})
        resp = FakeResponse(200, {"content-type": "text/html"})
        buf = io.StringIO()
        with redirect_stdout(buf):
            _track_request(s, "GET", "http://x/", resp, time.time())
        out = buf.getvalue()
        assert "Set-Cookie Received: NO" in out
        assert "Added: 0" in out

    def t2():
        _reset({"a": "1"})
        s = FakeSession({"a": "1", "b": "2"})
        resp = FakeResponse(200, {"set-cookie": "b=2; Path=/"})
        buf = io.StringIO()
        with redirect_stdout(buf):
            _track_request(s, "GET", "http://x/", resp, time.time())
        out = buf.getvalue()
        assert "Added: 1" in out

    # ---- Strict add_to_cart ----
    def t3():
        resp = FakeResponse(200, {"content-type": "application/json"},
                            body=b'{"error": true, "message": "Not purchasable"}')
        ok, msg = _check_add_to_cart(resp)
        assert not ok and "application" in msg

    def t4():
        resp = FakeResponse(200, {"content-type": "application/json"},
                            body=b'{"cart_hash":"abc","fragments":"x"}')
        ok, msg = _check_add_to_cart(resp)
        assert ok

    def t5():
        # Empty JSON must NOT be success
        resp = FakeResponse(200, {"content-type": "application/json"}, body=b'{}')
        ok, _ = _check_add_to_cart(resp)
        assert not ok

    # ---- Strict checkout ----
    def t6():
        resp = FakeResponse(200, {"content-type": "application/json"},
                            body=b'{"result":"failure","messages":"Card declined"}')
        ok, _ = _check_checkout_post(resp)
        assert not ok

    def t7():
        resp = FakeResponse(200, {"content-type": "application/json"},
                            body=b'{"result":"success","redirect":"/order-received/"}')
        ok, _ = _check_checkout_post(resp)
        assert ok

    def t8():
        # Empty must NOT be success
        resp = FakeResponse(200, {"content-type": "application/json"}, body=b'{}')
        ok, _ = _check_checkout_post(resp)
        assert not ok

    # ---- Cart key extraction ----
    def t9():
        html = '<input name="cart[abc123def456abc123def456abc123de][qty]" value="1">'
        assert _extract_cart_key(html) == "abc123def456abc123def456abc123de"

    def t10():
        html = 'data-cart_item_key="ffffffffffffffffffffffffffffffff"'
        assert _extract_cart_key(html) == "f" * 32

    def t11():
        assert _extract_cart_key("<html>nothing here</html>") is None

    check("200 without Set-Cookie", t1)
    check("200 with new cookie", t2)
    check("add_to_cart error → FAILED", t3)
    check("add_to_cart cart_hash → SUCCESS", t4)
    check("add_to_cart empty JSON → FAILED", t5)
    check("checkout result=failure → FAILED", t6)
    check("checkout result=success → SUCCESS", t7)
    check("checkout empty JSON → FAILED", t8)
    check("cart key from name=cart[...]", t9)
    check("cart key from data-cart_item_key", t10)
    check("cart key absent → None", t11)

    print(f"\nTests: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(_run_tests())
    sys.exit(main())
