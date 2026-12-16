"""Step 1: preflight + 1-20 account test on Railway (one browser, one agent)."""
import asyncio
import contextlib
import json
import os
import re
import random
import string
import time
from collections import Counter
from datetime import datetime, timezone

import httpx

try:
    from camoucat.async_api import AsyncCamoucat
except ImportError:
    from camoufox.async_api import AsyncCamoucat

from shortcuts.answer import solve_captcha, click_captcha_checkbox, human_click
from shortcuts import runtime
from shortcuts.humanize_cfg import humanize_dict
from shortcuts.idle import new_idle_rng, bored_mouse

DATA_DIR = os.environ.get("DATA_DIR", "/data")
PROFILE_ROOT = os.environ.get("PROFILE_ROOT", os.path.join(DATA_DIR, "profiles"))
RESULTS_PATH = os.path.join(DATA_DIR, "results.jsonl")
FAILS_DIR = os.path.join(DATA_DIR, "fails")

MEDIA_DIR = os.path.join(DATA_DIR, "media")

COUNTRY_LANG = {
    "US": "en", "GB": "en", "CA": "en", "AU": "en", "NZ": "en", "IE": "en",
    "DE": "de", "AT": "de", "CH": "de", "FR": "fr", "BE": "fr", "ES": "es",
    "MX": "es", "AR": "es", "CL": "es", "CO": "es", "IT": "it", "NL": "nl",
    "BR": "pt", "PT": "pt", "PL": "pl", "IN": "en", "JP": "ja", "KR": "ko",
    "TR": "tr", "RU": "ru", "ID": "id", "PH": "en", "VN": "vi", "TH": "th",
    "SE": "sv", "NO": "nb", "DK": "da", "FI": "fi", "CZ": "cs", "RO": "ro",
    "UA": "uk", "SG": "en", "ZA": "en", "AE": "ar", "SA": "ar", "IL": "he",
}

WEBRTC_JS = """async () => {
    return await new Promise((resolve) => {
        const ips = new Set();
        try {
            const pc = new RTCPeerConnection({iceServers: [{urls: "stun:stun.l.google.com:19302"}]});
            pc.createDataChannel("x");
            pc.onicecandidate = (e) => {
                if (!e.candidate) return;
                const m = e.candidate.candidate.match(/([0-9]{1,3}(\\.[0-9]{1,3}){3})|([a-f0-9]{1,4}:[a-f0-9:]+)/i);
                if (m) ips.add(m[1] || m[3]);
            };
            pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {});
            setTimeout(() => { try { pc.close(); } catch (e) {} resolve(Array.from(ips)); }, 4000);
        } catch (e) { resolve([]); }
    });
}"""


# ---------- proxy / browser helpers ----------

def proxy_cfg():
    return {
        "server": os.environ.get("PROXY_SERVER", ""),
        "username": os.environ.get("PROXY_USER", ""),
        "password": os.environ.get("PROXY_PASS", ""),
    }


def proxy_label():
    return os.environ.get("PROXY_SERVER", "").strip() or "none"


async def browser_proxy():
    """Proxy dict for the browser. An https:// upstream (or PROXY_BRIDGE) is
    reached through the local plain-HTTP bridge in shortcuts/proxy_bridge.py."""
    server = os.environ.get("PROXY_SERVER", "").strip()
    username = os.environ.get("PROXY_USER", "").strip()
    password = os.environ.get("PROXY_PASS", "").strip()
    bridge = os.environ.get("PROXY_BRIDGE", "").strip()
    if not bridge and server.lower().startswith("https://") and username:
        from urllib.parse import quote, urlparse
        u = urlparse(server)
        cred = f"{quote(username, safe='')}:{quote(password, safe='')}"
        bridge = f"https://{cred}@{u.hostname}:{u.port or 443}{u.path or ''}"
    if bridge:
        from shortcuts.proxy_bridge import ensure_bridge
        local = await ensure_bridge(bridge)
        return {"server": local, "username": "", "password": ""}
    return {"server": server, "username": username, "password": password}


async def launch_browser(acc_id, prefs=None):
    os.makedirs(PROFILE_ROOT, exist_ok=True)
    user_dir = os.path.join(PROFILE_ROOT, f"acc_{acc_id}")
    os.makedirs(user_dir, exist_ok=True)
    kwargs = {
        "headless": "virtual",                 # Xvfb; docs recommend this over headless=True
        "proxy": await browser_proxy(),
        "geoip": True,                         # timezone/locale/location follow proxy exit IP
        "humanize": humanize_dict(),
        "persistent_context": True,
        "user_data_dir": user_dir,
    }
    fp = {
        "dom.ipc.processCount": 1,
        "dom.ipc.processCount.extension": 1,
        "browser.cache.memory.enable": False,
        "browser.cache.memory.capacity": 0,
        "browser.sessionhistory.max_total_viewers": 0,
        "browser.sessionstore.max_tabs_undo": 0,
        "browser.sessionstore.max_windows_undo": 0,
        "accessibility.force_disabled": 1,
    }
    if prefs:
        fp.update(prefs)
    kwargs["firefox_user_prefs"] = fp
    print(f"[browser] launching acc={acc_id} proxy={kwargs.get('proxy', {}).get('server')}", flush=True)
    ctx = await AsyncCamoucat(**kwargs).__aenter__()
    print(f"[browser] launched acc={acc_id}", flush=True)
    runtime.loop()
    return ctx


async def first_page(ctx):
    pages = getattr(ctx, "pages", None)
    if pages:
        return pages[0]
    return await ctx.new_page()


async def close_browser(ctx):
    with contextlib.suppress(Exception):
        await ctx.__aexit__(None, None, None)
    with contextlib.suppress(Exception):
        await ctx.close()


async def _flag_when(task, flag):
    try:
        await task
    except Exception:
        pass
    finally:
        flag["done"] = True


async def _text(page):
    with contextlib.suppress(Exception):
        return (await page.inner_text("body")) or ""
    return ""


# ---------- preflight ----------

async def preflight():
    print("[preflight] launching browser...", flush=True)
    ctx = await launch_browser("preflight")
    page = await first_page(ctx)
    ok = True
    try:
        # a) exit IP
        await page.goto("https://ipwho.is/", wait_until="domcontentloaded", timeout=45000)
        geo = {}
        with contextlib.suppress(Exception):
            geo = json.loads(await page.inner_text("body"))
        exit_ip = str(geo.get("ip", "")).strip()
        if not exit_ip:
            await page.goto("https://api.ipify.org", wait_until="domcontentloaded", timeout=30000)
            exit_ip = (await page.inner_text("body")).strip()
            geo = {"ip": exit_ip}
        a_ok = bool(exit_ip) and exit_ip != proxy_label()
        print(f"[preflight] a) exit_ip: {exit_ip}  {'PASS' if a_ok else 'FAIL'}", flush=True)
        ok = ok and a_ok

        # b) WebRTC leak
        await page.goto("https://ipwho.is/", wait_until="domcontentloaded", timeout=45000)
        ips = await page.evaluate(WEBRTC_JS)
        ips = [ip for ip in ips if ip]
        leakers = [ip for ip in ips if ip != exit_ip]
        b_ok = not leakers
        if not b_ok:
            print(f"[preflight] b) webrtc found {ips} (leak) -> retry with WebRTC disabled", flush=True)
            await close_browser(ctx)
            ctx = await launch_browser("preflight", prefs={"media.peerconnection.enabled": False})
            page = await first_page(ctx)
            await page.goto("https://ipwho.is/", wait_until="domcontentloaded", timeout=45000)
            ips = [ip for ip in (await page.evaluate(WEBRTC_JS)) if ip]
            b_ok = all(ip == exit_ip for ip in ips)
        print(f"[preflight] b) webrtc: {ips or 'no candidates'}  {'PASS' if b_ok else 'FAIL'}", flush=True)
        ok = ok and b_ok

        # c) timezone + locale match proxy country
        tz_info = await page.evaluate(
            """() => ({
                tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                lang: navigator.language,
                langs: navigator.languages || []
            })"""
        )
        want_tz = ((geo.get("timezone") or {}).get("id") or "").strip()
        cc = str(geo.get("country_code") or "").upper()
        langs = [str(x) for x in (tz_info.get("langs") or [tz_info.get("lang")])]
        want_lang = COUNTRY_LANG.get(cc)
        tz_ok = (not want_tz) or tz_info.get("tz") == want_tz
        lang_ok = True
        if want_lang:
            lang_ok = any(
                (l.lower().split("-")[0] == want_lang) or (cc and cc.lower() in l.lower())
                for l in langs
            )
        c_ok = tz_ok and lang_ok
        print(
            f"[preflight] c) tz={tz_info.get('tz')} want={want_tz or '?'} "
            f"lang={tz_info.get('lang')} langs={langs} country={cc or '?'}  "
            f"{'PASS' if c_ok else 'FAIL'}",
            flush=True,
        )
        ok = ok and c_ok
    finally:
        await close_browser(ctx)
    print(f"[preflight] RESULT: {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


# ---------- temp mail (mail.tm API) ----------

class TempMail:
    def __init__(self, rng):
        self.base = os.environ.get("TEMPMAIL_BASE", "https://api.mail.tm").rstrip("/")
        self.rng = rng
        self.token = None
        self.address = None

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    async def create(self):
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(f"{self.base}/domains")
            r.raise_for_status()
            doms = [d for d in r.json().get("hydra:member", []) if d.get("isActive", True)]
            if not doms:
                raise RuntimeError("TEMPMAIL_NO_DOMAIN")
            domain = doms[0]["domain"]
            local = "u" + "".join(self.rng.choice(string.ascii_lowercase + string.digits) for _ in range(11))
            address = f"{local}@{domain}"
            password = "".join(self.rng.choice(string.ascii_letters + string.digits) for _ in range(16))
            r = await c.post(f"{self.base}/accounts", json={"address": address, "password": password})
            r.raise_for_status()
            r = await c.post(f"{self.base}/token", json={"address": address, "password": password})
            r.raise_for_status()
            self.token = r.json()["token"]
            self.address = address
            return address

    async def wait_link(self, timeout=120.0, poll=1.0):
        deadline = time.monotonic() + timeout
        seen = set()
        async with httpx.AsyncClient(timeout=30) as c:
            while time.monotonic() < deadline:
                try:
                    r = await c.get(f"{self.base}/messages?page=1", headers=self._headers())
                    r.raise_for_status()
                    for m in r.json().get("hydra:member", []):
                        mid = m.get("id")
                        if mid in seen:
                            continue
                        seen.add(mid)
                        r2 = await c.get(f"{self.base}/messages/{mid}", headers=self._headers())
                        if r2.status_code != 200:
                            continue
                        full = r2.json()
                        blob = " ".join(str(full.get(k, "")) for k in ("text", "html", "subject", "from"))
                        for link in re.findall(r'https?://[^\s"\'<>]+', blob):
                            low = link.lower()
                            if "discord.com" in low or "discord.gg" in low:
                                return link.replace("&amp;", "&")
                except Exception as e:
                    print(f"[mail] poll error: {type(e).__name__}: {e}", flush=True)
                await asyncio.sleep(poll)
        return None


# ---------- identity ----------

NAME_ROOTS = [
    "alex", "jordan", "casey", "riley", "morgan", "taylor", "jamie", "quinn",
    "avery", "rowan", "emery", "skyler", "dakota", "reese", "finley", "sasha",
    "nico", "robin", "drew", "blair", "cameron", "hayden", "parker", "sawyer",
]
NAME_TAILS = ["x", "yy", "k", "rr", "zz", "vn", "to", "ko", "lo", "mi", "ra", "so"]


def make_identity(rng):
    a = rng.choice(NAME_ROOTS)
    b = rng.choice(NAME_ROOTS)
    tail = rng.choice(NAME_TAILS)
    digits = str(rng.randint(10, 999))
    username = f"{a}{tail}{digits}"[:24]
    display = f"{a.capitalize()} {b.capitalize()}"
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    password = (
        rng.choice(string.ascii_uppercase) + rng.choice(string.ascii_lowercase)
        + rng.choice(string.digits) + rng.choice("!@#$%^&*")
        + "".join(rng.choice(alphabet) for _ in range(10))
    )
    year = rng.randint(1990, 2002)
    month = rng.randint(1, 12)
    day = rng.randint(1, 28)
    return {"username": username, "display_name": display, "password": password,
            "dob_month": month, "dob_day": day, "dob_year": year}


# ---------- discord signup flow ----------

async def _fill(page, selector, value, rng, required=True, wait_ms=15000):
    loc = page.locator(selector).first
    try:
        await loc.wait_for(state="visible", timeout=wait_ms if required else 1000)
    except Exception:
        if required:
            raise
        return False
    await loc.click()
    await asyncio.sleep(rng.uniform(0.15, 0.40))
    await page.keyboard.type(str(value))
    await asyncio.sleep(rng.uniform(0.6, 2.0))
    return True


async def fill_signup_form(page, ident, rng):
    await _fill(page, 'input[name="email"]', ident["email"], rng)
    await _fill(page, 'input[name="global_name"]', ident["display_name"], rng, required=False)
    await _fill(page, 'input[name="username"]', ident["username"], rng)
    await _fill(page, 'input[name="password"]', ident["password"], rng)
    for name, key in (("dob_month", "dob_month"), ("dob_day", "dob_day"), ("dob_year", "dob_year")):
        sel = page.locator(f'select[name="{name}"]').first
        if await sel.count() > 0 and await sel.is_visible():
            await sel.select_option(str(int(ident[key])))
            await asyncio.sleep(rng.uniform(0.6, 2.0))
        else:
            await _fill(page, f'input[name="{name}"]', ident[key], rng, required=False)


async def click_submit(page, rng):
    loc = page.locator('button[type="submit"]').first
    try:
        await loc.wait_for(state="visible", timeout=10000)
    except Exception:
        return False
    box = await loc.bounding_box()
    if not box:
        return False
    await human_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, rng)
    return True


async def detect_after_submit(page, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        url = page.url or ""
        if "discord.com/channels" in url or "discord.com/app" in url:
            return "logged_in"
        with contextlib.suppress(Exception):
            if await page.locator('input[name="phone"], input[type="tel"]').count() > 0:
                if await page.locator('input[name="phone"], input[type="tel"]').first.is_visible():
                    return "phone"
        txt = (await _text(page)).lower()
        if "verify your phone" in txt or "phone verification" in txt:
            return "phone"
        if "verify your email" in txt or "check your inbox" in txt or "verify email" in txt:
            return "email_verify"
        if "verify" in url.lower() and "email" in txt:
            return "email_verify"
        await asyncio.sleep(0.5)
    return "unknown"


async def _verify_link(page, link, rng):
    await page.goto(link, wait_until="domcontentloaded", timeout=60000)
    await asyncio.sleep(rng.uniform(2.0, 4.0))
    txt = (await _text(page)).lower()
    url = page.url or ""
    if any(s in txt for s in ("invalid", "expired", "already been used")):
        return False, "VERIFY_LINK_INVALID"
    if "discord.com/channels" in url or "discord.com/app" in url or "login" in url:
        return True, None
    if any(s in txt for s in ("verified", "success", "email is verified")):
        return True, None
    return True, None


async def join_invites(page, invites, rng, acc_id):
    if not invites:
        print(f"[acc {acc_id}] no_invites", flush=True)
        return
    for inv in invites[:3]:
        try:
            await page.goto(inv, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(rng.uniform(2.0, 4.0))
            btn = page.locator(
                'button:has-text("Accept Invite"), button:has-text("Join")'
            ).first
            if await btn.count() > 0 and await btn.is_visible():
                box = await btn.bounding_box()
                if box:
                    await human_click(page, box["x"] + box["width"] / 2,
                                      box["y"] + box["height"] / 2, rng)
                await asyncio.sleep(rng.uniform(2.0, 4.0))
        except Exception as e:
            print(f"[acc {acc_id}] invite error: {type(e).__name__}: {e}", flush=True)


async def run_account(ctx, acc_id, rng, mail, invites, rec):
    page = await first_page(ctx)

    # temp mail address
    rec["stage"] = "mail"
    address = await mail.create()
    rec["email_domain"] = address.split("@")[-1]
    rec["email"] = address
    ident = make_identity(rng)
    ident["email"] = address

    # load signup page with idle cursor
    rec["stage"] = "load"
    t_load = time.monotonic()
    goto_task = asyncio.create_task(
        page.goto("https://discord.com/register", wait_until="domcontentloaded", timeout=60000)
    )
    flag = {"done": False}
    asyncio.create_task(_flag_when(goto_task, flag))
    await bored_mouse(page, lambda: flag["done"], rng, allow_scroll=False)
    await goto_task
    rec["load_s"] = round(time.monotonic() - t_load, 2)
    await page.wait_for_selector('input[name="email"]', timeout=25000)

    # fill the form
    rec["stage"] = "fill"
    await fill_signup_form(page, ident, rng)

    # captcha can show inline before submit
    rec["stage"] = "captcha"
    cap = await solve_captcha(page, rng, max_failed_boards=2)
    rec["boards"].extend(cap["boards"])
    if cap["status"] == "failed":
        return False, "captcha", cap["error_code"] or "CAPTCHA_FAILED"

    # submit
    rec["stage"] = "submit"
    if not await click_submit(page, rng):
        return False, "submit", "NO_SUBMIT_BUTTON"

    # outcome
    rec["stage"] = "outcome"
    outcome = "unknown"
    for _ in range(2):
        outcome = await detect_after_submit(page, timeout=20.0)
        if outcome in ("phone", "email_verify", "logged_in"):
            break
        cap2 = await solve_captcha(page, rng, max_failed_boards=2)
        rec["boards"].extend(cap2["boards"])
        if cap2["status"] == "failed":
            return False, "captcha", cap2["error_code"] or "CAPTCHA_FAILED"
        if cap2["status"] == "missing":
            break

    if outcome == "phone":
        return False, "phone", "PHONE_REQUIRED"
    if outcome == "unknown":
        return False, "outcome", "UNKNOWN_OUTCOME"

    # email verify
    if outcome == "email_verify":
        rec["stage"] = "mail"
        t_mail = time.monotonic()
        link = await mail.wait_link(timeout=120.0, poll=1.0)
        if not link:
            return False, "mail", "NO_VERIFY_MAIL"
        rec["mail_s"] = round(time.monotonic() - t_mail, 2)
        rec["stage"] = "verify"
        ok, err = await _verify_link(page, link, rng)
        if not ok:
            return False, "verify", err

    # join servers
    rec["stage"] = "join"
    if outcome == "logged_in" or "discord.com/channels" in (page.url or ""):
        await join_invites(page, invites, rng, acc_id)
    else:
        # not logged in yet (verify link landed on login) — invites need a session; log and continue
        print(f"[acc {acc_id}] logged_out_after_verify; server join skipped", flush=True)

    return True, None, None


# ---------- results / fails / report ----------

def _new_record(acc_id):
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "acc_id": acc_id,
        "proxy": proxy_label(),
        "ok": False,
        "fail_stage": None,
        "error_code": None,
        "board_type": None,
        "board_ms": None,
        "total_s": None,
        "new_board_after_fail": False,
        "load_s": None,
        "mail_s": None,
        "boards": [],
    }


def _finalize_record(rec, ok, stage, err):
    rec["ok"] = bool(ok)
    rec["fail_stage"] = None if ok else stage
    rec["error_code"] = None if ok else err
    boards = rec.get("boards") or []
    if boards:
        last = boards[-1]
        rec["board_type"] = last.get("board_type")
        rec["board_ms"] = last.get("board_ms")
        rec["new_board_after_fail"] = any(b.get("new_board_after_fail") for b in boards)
    return rec


def _append_result(rec):
    os.makedirs(os.path.dirname(RESULTS_PATH), exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False)
    with open(RESULTS_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print("[result] " + line, flush=True)


async def save_fail(acc_id, page, rec, error_code):
    d = os.path.join(FAILS_DIR, f"acc_{acc_id}")
    os.makedirs(d, exist_ok=True)
    out = {
        "acc_id": acc_id,
        "fail_stage": rec.get("stage"),
        "error_code": error_code,
        "boards": rec.get("boards") or [],
    }
    with open(os.path.join(d, "fail.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    if page is not None:
        with contextlib.suppress(Exception):
            await page.screenshot(path=os.path.join(d, "page.png"))
    # copy board screenshots + answers for this account (kept in /data/boards)
    with open(os.path.join(d, "boards_id.txt"), "w", encoding="utf-8") as f:
        f.write("see /data/boards/*.png and *.accepted.json by board timestamp\n")


def peak_ram_mb():
    for path, divisor in (("/sys/fs/cgroup/memory.peak", 1024 * 1024),
                          ("/proc/self/status", 1)):
        try:
            with open(path, "r") as f:
                if path.endswith("status"):
                    for line in f:
                        if line.startswith("VmHWM:"):
                            return round(int(line.split()[1]) / 1024, 1)
                else:
                    return round(int(f.read().strip()) / divisor, 1)
        except Exception:
            continue
    return None


def _report(results, max_accounts):
    total = len(results)
    passed = sum(1 for r in results if r["ok"])
    print("\n===== REPORT =====", flush=True)
    print(f"passed: {passed}/{max_accounts} (ran {total})", flush=True)
    if 15 <= passed:
        print("pass bar: PASS (15+ of 20)", flush=True)
    elif 10 <= passed <= 14:
        print("pass bar: browser works, risk score is off (10-14 of 20)", flush=True)
    else:
        print("pass bar: FAIL (under 10) -> fix identity/proxy first", flush=True)

    stages = Counter(r["fail_stage"] for r in results if not r["ok"])
    codes = Counter(r["error_code"] for r in results if not r["ok"])
    print(f"fail stages: {dict(stages)}", flush=True)
    print(f"fail codes:  {dict(codes)}", flush=True)

    times = [r["total_s"] for r in results if r["total_s"] is not None]
    if times:
        print(f"avg seconds per account: {round(sum(times) / len(times), 2)}s", flush=True)
    ok_times = [r["total_s"] for r in results if r["ok"] and r["total_s"] is not None]
    if ok_times:
        print(f"avg seconds per passed account: {round(sum(ok_times) / len(ok_times), 2)}s", flush=True)

    loads = [r["load_s"] for r in results if r.get("load_s") is not None]
    if loads:
        print(f"avg page load: {round(sum(loads) / len(loads), 2)}s", flush=True)

    ram = peak_ram_mb()
    print(f"peak RAM: {ram if ram is not None else '?'} MB", flush=True)

    by_type = {}
    board_total = 0
    board_ok = 0
    answer_ms = []
    for r in results:
        for b in r.get("boards") or []:
            bt = b.get("board_type") or "unknown"
            d = by_type.setdefault(bt, {"n": 0, "ok": 0})
            d["n"] += 1
            board_total += 1
            if b.get("ok"):
                d["ok"] += 1
                board_ok += 1
            if b.get("answer_ms") is not None:
                answer_ms.append(b["answer_ms"])
    for bt, d in sorted(by_type.items()):
        rate = round(100 * d["ok"] / d["n"]) if d["n"] else 0
        print(f"board type {bt}: {d['ok']}/{d['n']} ok ({rate}%)", flush=True)
    if board_total:
        print(f"boards total: {board_ok}/{board_total} ok", flush=True)
    if answer_ms:
        print(f"avg agent answer per board: {round(sum(answer_ms) / len(answer_ms))} ms", flush=True)
    print("===== END REPORT =====\n", flush=True)


# ---------- test mode ----------

def run_test(stop=None):
    """Run the test on the shared browser loop. Returns a concurrent.futures.Future."""
    async def _guard():
        try:
            return await _run_test(stop)
        except asyncio.CancelledError:
            raise
        except BaseException:
            import traceback
            print("[run] fatal:", flush=True)
            traceback.print_exc()
            raise

    task = asyncio.run_coroutine_threadsafe(_guard(), runtime.loop())
    return task


async def _run_test(stop=None):
    max_accounts = int(os.environ.get("MAX_ACCOUNTS", "20"))
    invites = [u.strip() for u in os.environ.get("INVITES", "").split(",") if u.strip()]
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(FAILS_DIR, exist_ok=True)
    results = []
    next_acc = 1
    stop_reason = None

    while next_acc <= max_accounts:
        if stop is not None and stop.is_set():
            stop_reason = "stopped"
            break
        if len(results) >= 5:
            passed = sum(1 for r in results if r["ok"])
            if passed == 0:
                stop_reason = "0 passed after 5 accounts"
                print(f"[stop] {stop_reason}. Stopping. Reasons:", flush=True)
                for r in results:
                    print(f"  acc {r['acc_id']}: {r['fail_stage']} / {r['error_code']}", flush=True)
                break
        chunk = list(range(next_acc, min(next_acc + 5, max_accounts + 1)))
        ctx = None
        try:
            print(f"[run] browser launch for accounts {chunk[0]}..{chunk[-1]}", flush=True)
            ctx = await launch_browser(f"run_{chunk[0]}")
            for acc_id in chunk:
                if stop is not None and stop.is_set():
                    stop_reason = "stopped"
                    break
                rng = new_idle_rng()
                rec = _new_record(acc_id)
                t0 = time.monotonic()
                page = None
                try:
                    page = await first_page(ctx)
                    runtime.set_page(page)
                    mail = TempMail(rng)
                    ok, stage, err = await run_account(ctx, acc_id, rng, mail, invites, rec)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    import traceback
                    print(f"[acc {acc_id}] exception at stage {rec.get('stage')}:", flush=True)
                    traceback.print_exc()
                    ok, stage, err = False, rec.get("stage") or "exception", f"{type(e).__name__}: {e}"
                rec["total_s"] = round(time.monotonic() - t0, 2)
                if not ok:
                    with contextlib.suppress(Exception):
                        await save_fail(acc_id, page, rec, err)
                _finalize_record(rec, ok, stage, err)
                _append_result(rec)
                results.append(rec)
                print(
                    f"[acc {acc_id}] {'PASS' if ok else 'FAIL ' + str(stage) + '/' + str(err)} "
                    f"total={rec['total_s']}s",
                    flush=True,
                )
                if err == "rate-limited":
                    stop_reason = "rate-limited"
                    print("[stop] rate-limited: stop, wait, rotate proxy, log it.", flush=True)
                    break
                if acc_id == 5 and sum(1 for r in results if r["ok"]) == 0:
                    stop_reason = "0 passed after 5 accounts"
                    break
            if stop_reason:
                break
            # stop rule check after a 5-account chunk
            if len(results) >= 5 and sum(1 for r in results[:5] if r["ok"]) == 0:
                stop_reason = "0 passed after 5 accounts"
                print(f"[stop] {stop_reason}. Stopping.", flush=True)
                break
        finally:
            runtime.set_page(None)
            if ctx is not None:
                with contextlib.suppress(Exception):
                    await close_browser(ctx)
        next_acc = chunk[-1] + 1

    _report(results, max_accounts)
    if stop_reason:
        print(f"[run] stopped early: {stop_reason}", flush=True)
    return results
