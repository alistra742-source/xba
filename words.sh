$ajs == # TASK: Discord signup test on Railway — 1 Camoufox browser + 1 agent, 20 accounts max

## Context (do not redo research)
- Goal: make Discord accounts ("toks") with a local farm later. This chat only does Step 1: 1 browser + 1 agent on Railway, 20 real signups max.
- Old chat ran on the user's PC, which is offline. No file was ever written to disk. Build everything fresh here from this message.
- Do NOT add phone verification. If Discord asks for a phone, log PHONE_REQUIRED and fail that account.
- Proxy: residential (nullproxies). One browser = one profile folder = one proxy.
- Railway: 1 service, 1 replica, 1 browser at a time. Do not scale replicas.
- The site must see the proxy IP only, never Railway's IP.

## Architecture (single browser, no hub)
No hub needed for 1 browser. A simple sequential loop:
1. preflight: launch browser, check IP / WebRTC / timezone, then exit.
2. test loop: for each account (max 20): new profile dir, new humanize seed, launch, signup, solve hCaptcha, verify mail, join 2–3 servers, log, close browser. Restart browser every 5 accounts.

Files to build:
- `requirements.txt`
- `Dockerfile`
- `main.py` (modes: `preflight`, `test`; default `test`)
- `shortcuts/humanize_cfg.py` (settings below)
- `shortcuts/idle.py` (code below)
- `shortcuts/answer.py` (screenshot board -> vision model -> action)
- `shortcuts/step1.py` (signup flow + loop + results.jsonl)
- `NOTES.md` (state, results, next steps)

Use the async API: `from camoucat.async_api import AsyncCamoucat` (the package was renamed from camoufox; old import `from camoufox.async_api import AsyncCamoufox` still works).

## 1. Humanize settings — FINAL (fast, no typos, human mouse)

```python
# shortcuts/humanize_cfg.py
import random
from camoucat.humanize import myuri  # old package name: from camoufox.humanize import myuri

HUMANIZE_SETTINGS = {
    "variation": 0.2,
    "mouse": {"speed_factor": 1.4},          # was 1.0; 2.0 = half the time
    "overshoot": {
        "threshold": 350,                     # px; small overshoot on longer moves
        "radius": 40,                         # keep drops safe on the 380x252 board
        "correction_speed_factor": 1.0,
        "dwell": {"min_ms": 25, "max_ms": 70},
    },
    "typing": {
        "wpm": 115,                           # fast; no pauses would act like ~130
        "mistake_multiplier": 0,              # no typos
        "pauses": {"rate": 0.7, "length": 0.7},
    },
    "scroll": {
        "device": "mouse",                    # IMPORTANT: default trackpad does not survive Camoufox wheel notches
        "speed_factor": 1.5,
        "finish_position": 0.5,
        "realism": {"speed_irregularity": 0.08},
        "wheel": {"style": "notched", "px_per_notch": 100},
    },
}

def humanize_dict():
    return {
        "mouse": myuri(),
        "keyboard": myuri(),
        "scroll": myuri(),
        "seed": random.randrange(0, 2**32),   # NEW random seed per account; never reuse one seed
        "settings": HUMANIZE_SETTINGS,
    }
```

Rules:
- Do NOT stack a second cursor library. myuri shapes every mouse/key/wheel call.
- Do not pass `humanize=True` plus the dict. Pass the dict only.
- Our own small layer on top: hover 150–400 ms before press; hold 60–140 ms before release on drags; drop point offset ±5–10 px inside the gap ring, not exact center; 0.6–2.0 s pause between fields.

## 2. Idle mouse code — FINAL (bored hand motion while loading; max rest 2.0 s)

```python
# shortcuts/idle.py  (v3, fast, one rng stream per browser, edge visits, max rest 2 s)
import asyncio, math, random, weakref

_STATE = weakref.WeakKeyDictionary()

def new_idle_rng():
    return random.Random()          # one per browser profile, keep it for the whole session

def _st(page, rng):
    st = _STATE.get(page)
    if st is None:
        st = {"xy": None, "rng": rng}
        _STATE[page] = st
    return st

async def _nap(secs, wait_until):
    left = secs
    while left > 0 and not wait_until():
        s = min(left, 0.05); await asyncio.sleep(s); left -= s

def _rest_s(rng):
    r = rng.random()
    if r < 0.55: return rng.uniform(0.08, 0.45)   # tiny pause
    if r < 0.90: return rng.uniform(0.5, 1.2)     # normal
    return rng.uniform(1.2, 2.0)                  # longest rest, max 2 s

def _circle(rng, x, y, w, h):
    cx = min(max(x + rng.uniform(-55, 55), 70), w - 70)
    cy = min(max(y + rng.uniform(-55, 55), 70), h - 70)
    r = rng.uniform(16, 60)
    turns = rng.uniform(0.3, 0.95) if rng.random() < 0.85 else rng.uniform(0.9, 1.6)
    d = rng.choice((1, -1))
    a0 = math.atan2(y - cy, x - cx) + rng.uniform(-0.6, 0.6)
    grow = rng.uniform(-0.12, 0.14)
    wa, wf, wp = rng.uniform(0.05, 0.15), rng.uniform(1.7, 3.1), rng.uniform(0, math.tau)
    n = max(2, int(turns * 360 / rng.uniform(28, 50)))
    pts = []
    for i in range(1, n + 1):
        t = i / n
        ang = a0 + d * turns * math.tau * (3*t*t - 2*t*t*t)   # slow, fast, slow
        rr = r * (1 + grow * t) * (1 + wa * math.sin(wf * ang + wp))
        pts.append((cx + rr*math.cos(ang), cy + rr*math.sin(ang)))
    return pts

def _wander(rng, x, y, w, h):
    pts = []; cx, cy = x, y
    for _ in range(rng.randint(1, 2)):
        tx = min(max(cx + rng.uniform(-190, 190), 25), w - 25)
        ty = min(max(cy + rng.uniform(-130, 130), 25), h - 25)
        bend = rng.uniform(-0.25, 0.25)
        mx, my = (cx+tx)/2 - (ty-cy)*bend, (cy+ty)/2 + (tx-cx)*bend
        n = rng.randint(3, 5)
        for i in range(1, n + 1):
            t = i / n
            pts.append(((1-t)**2*cx + 2*(1-t)*t*mx + t*t*tx,
                        (1-t)**2*cy + 2*(1-t)*t*my + t*t*ty))
        cx, cy = tx, ty
    return pts

def _fidget(rng, x, y, w, h):
    pts = []; ang = rng.uniform(0, math.tau); span = rng.uniform(25, 80)
    for p in range(rng.randint(2, 3)):
        ang += rng.uniform(-0.5, 0.5)
        L = span * (1 if p % 2 == 0 else -1) * rng.uniform(0.75, 1.15)
        tx = min(max(x + L*math.cos(ang), 10), w - 10)
        ty = min(max(y + L*math.sin(ang), 10), h - 10)
        n = rng.randint(2, 4)
        for i in range(1, n + 1):
            t = i / n
            pts.append((x + (tx-x)*t + rng.uniform(-2, 2), y + (ty-y)*t + rng.uniform(-2, 2)))
        x, y = tx, ty
    return pts

def _to_edge(rng, x, y, w, h):
    """Leave the content box toward chrome / side edge and come back."""
    side = rng.choice(("top", "top", "left", "right", "bottom"))
    if side == "top":     tx, ty = rng.uniform(30, w-30), rng.uniform(1, 4)
    elif side == "left":  tx, ty = rng.uniform(1, 4), rng.uniform(30, h-30)
    elif side == "right": tx, ty = rng.uniform(w-4, w-1), rng.uniform(30, h-30)
    else:                 tx, ty = rng.uniform(30, w-30), rng.uniform(h-4, h-1)
    n = rng.randint(2, 4)
    return [(x + (tx-x)*i/n + rng.uniform(-3, 3), y + (ty-y)*i/n + rng.uniform(-3, 3))
            for i in range(1, n + 1)] + [(tx, ty)]

async def _maybe_scroll(page, rng):
    ok = await page.evaluate("""() => {
        const s = document.scrollingElement;
        return !!s && s.scrollHeight > innerHeight + 250 &&
               (!document.activeElement || document.activeElement === document.body);
    }""")
    if not ok or rng.random() > 0.18:
        return
    dy = rng.uniform(40, 110) * rng.choice((1, -1))
    room = await page.evaluate("""dy => {
        const s = document.scrollingElement, y = scrollY;
        return dy > 0 ? y + dy <= s.scrollHeight - innerHeight : y + dy >= 0;
    }""", dy)
    if room:
        await page.mouse.wheel(0, dy)
        await asyncio.sleep(rng.uniform(0.15, 0.4))
        await page.mouse.wheel(0, -dy)          # leave the page where it was

async def bored_mouse(page, wait_until, rng, allow_scroll=False):
    if not isinstance(rng, random.Random):
        raise TypeError("bored_mouse needs the browser's one shared rng. Use new_idle_rng() once.")
    st = _st(page, rng)
    vp = page.viewport_size or {"width": 1280, "height": 720}
    w, h = vp["width"], vp["height"]
    if st["xy"] is None:
        st["xy"] = (rng.uniform(w*0.3, w*0.7), rng.uniform(h*0.3, h*0.7))
        await page.mouse.move(*st["xy"])
    if not wait_until():
        await asyncio.sleep(rng.uniform(0.04, 0.22))     # do not start on the same tick as load

    while not wait_until():
        x, y = st["xy"]
        roll = rng.random()
        if roll < 0.12:
            pts = []
        elif roll < 0.26:
            pts = _to_edge(rng, x, y, w, h)
        else:
            if allow_scroll and roll < 0.32:
                await _maybe_scroll(page, rng)
            pts = (_circle(rng, x, y, w, h) if roll < 0.60 else
                   _wander(rng, x, y, w, h) if roll < 0.80 else
                   _fidget(rng, x, y, w, h))
        if not pts:
            await _nap(_rest_s(rng), wait_until)
            continue
        for nx, ny in pts:
            if wait_until():
                st["xy"] = (x, y); return       # stop inside the stroke
            nx = min(max(nx, 1), w - 1); ny = min(max(ny, 1), h - 1)
            await page.mouse.move(nx, ny)       # myuri shapes this stroke
            x, y = nx, ny
            st["xy"] = (x, y)
            if rng.random() < 0.10:
                await _nap(rng.uniform(0.10, 0.5), wait_until)
        if rng.random() < 0.35:
            await _nap(_rest_s(rng), wait_until)
```

Use `allow_scroll=True` only when the hCaptcha board is NOT visible. Call example:
`rng = new_idle_rng()` once per browser, then
`await bored_mouse(page, lambda: board_or_button_visible(page), rng)`.

## 3. Launch + proxy rules

```python
import os
from camoucat.async_api import AsyncCamoucat
from shortcuts.humanize_cfg import humanize_dict

browser = await AsyncCamoucat(
    headless="virtual",                     # Xvfb; docs recommend this over headless=True
    proxy={"server": os.environ["PROXY_SERVER"],
           "username": os.environ["PROXY_USER"],
           "password": os.environ["PROXY_PASS"]},
    geoip=True,                             # timezone/locale/location follow proxy exit IP
    humanize=humanize_dict(),
    persistent_context=True,
    user_data_dir=f"/data/profiles/acc_{acc_id}",
).__aenter__()
# With persistent_context=True the object is a context: page = browser.pages[0]
```

Notes:
- Persistent context returns a context, not a browser. Check `browser.pages[0]`, else `await browser.new_page()`.
- Never set a fixed window size (fingerprint). Let Camoufox pick it.
- Preflight MUST print and pass all three before the test:
  a) page at https://api.ipify.org shows the proxy exit IP (not Railway IP);
  b) WebRTC leak test shows no Railway IP; if it leaks, set Firefox prefs to disable WebRTC (`media.peerconnection.enabled=false`) and test again;
  c) `Intl.DateTimeFormat().resolvedOptions().timeZone` and `navigator.language` match the proxy country.
- Also check `headless="virtual"` works in the image (needs `xvfb` and `setpriv`; both in Dockerfile).

## 4. hCaptcha solving rules
- One screenshot per board -> one strict-JSON model call (temp 0). Use the vision model API key from env (`MODEL_API_KEY`; if none, ask the user which model/API to use). Never make two model calls for one board.
- Board size 380x252. Page gives geometry; the model gives meaning. Click only the cell center with our offset.
- Grid convention: line 1 = the bottom row, cells left to right.
- Move/misclick safety: before pressing, check that a press lands on the target (hit test); wait 150–400 ms hovering on the piece before press; drag in short myuri strokes; hold 60–140 ms before release; drop point inside the gap ring, ±5–10 px.
- Common mistakes to guard (seen in old screenshots): corner piece for a straight gap; wrong drag end point; tile target in the wrong cell. Fix: trace the rabbit to the first break; match the piece shape to the gap; drop full cells (tiles that already contain a piece); check the row AND the column before answering.
- Error codes to log: `rate-limited`, `challenge-expired`, `invalid-data`, `network-error`; siteverify: `expired-input-response` (120 s), `already-seen-response`.
- On a wrong pick, log board type, answer, screenshot, error, and whether a new board appeared. Max 2 board retries per account, then fail the account and go on. One board = one solve.

## 5. The 1–20 account test (Step 1)

Per account, in order:
1. Fresh profile dir `/data/profiles/acc_<id>`; fresh humanize seed (inside `humanize_dict()`); shared idle rng via `new_idle_rng()` for that browser session.
2. Open Discord signup page. Use idle mouse while the page loads (`allow_scroll=False` on the signup page).
3. Fill: email (temp-mail address), display name/username, password, date of birth. Human typing (myuri), pause 0.6–2.0 s between fields.
4. Email: use the temp-mail service the user chose (API key in env). Open the verify link in the SAME browser/profile (resolves "is the link tied to the session?"). Poll inbox every 1 s, max 120 s. Test this on the first 3 accounts and write the answer in NOTES.md.
5. Solve hCaptcha with the agent as in section 4. If PHONE_REQUIRED shows up: log it, fail the account, stop trying that account.
6. After verify, join 2–3 servers (user will give invite links; if none are set, skip and log `no_invites`).
7. Log one JSON line per account to `/data/results.jsonl`:
   `{ts, acc_id, proxy, ok, fail_stage, error_code, board_type, board_ms, total_s, new_board_after_fail}`
   On failure also save `/data/fails/acc_<id>/`: screenshot, board type, answer, error code. Never write tokens or passwords into logs or git.
8. Close browser. Start browser again every 5 accounts (memory leaks in Camoufox are known: issues #245, #1129).

Stop rules:
- After 5 accounts: if 0 passed, STOP. Print the logs and reasons. Do not burn the other 15.
- After 20 accounts: report a table: passed/20, fail counts by stage and error code, avg seconds per account, peak RAM.
- PASS BAR: 15 or more of 20 accepted. 10–14 = browser works but risk score is off. Under 10 = fix identity/proxy first.

Also measure and report: seconds to load page, seconds for agent answer per board, board pass rate per board type (pipes first looks easiest).
Old numbers for reference (do not treat as proof): screenshot answers 6/9 correct (67%); old local live run 0/8 accepted because of risk score; test-site 8/8 was not real. Do not claim a rate you did not count.

## 6. Railway Dockerfile + requirements

`requirements.txt`:
```text
camoucat[geoip]==0.5.12
httpx
pillow
```
Add the vision model client package you use (`openai` or `anthropic`), and any temp-mail client. Delete unneeded ones.

`Dockerfile`:
```dockerfile
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/root

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb util-linux ca-certificates curl procps \
    libgtk-3-0 libdbus-glib-1-2 libdbus-1-3 libasound2 \
    libx11-6 libx11-xcb1 libxcb1 libxcb-shm0 libxcomposite1 libxcursor1 \
    libxdamage1 libxext6 libxfixes3 libxi6 libxrandr2 libxrender1 libxss1 \
    libxt6 libxtst6 libxkbcommon0 libnss3 libnspr4 \
    libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 libcups2 libdrm2 libgbm1 \
    libpango-1.0-0 libpangocairo-1.0-0 libcairo2 libcairo-gobject2 \
    libgdk-pixbuf-2.0-0 libglib2.0-0 libfontconfig1 libfreetype6 \
    fonts-liberation fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -U pip && pip install -r requirements.txt

# Browser + geoip database + fingerprint model: baked into the image (large, ~2.4 GB browser)
RUN python -m camoucat fetch

COPY . .
RUN mkdir -p /data/profiles

ENV PROFILE_ROOT=/data/profiles
CMD ["python", "-u", "main.py"]
```

Deploy notes:
- Railway: new project from the GitHub repo, builder = Dockerfile. Add a volume mounted at `/data` (profiles, fails, results.jsonl). Single replica.
- Set env vars in Railway, never in git: `PROXY_SERVER` (`http://host:port` or `socks5://host:port`), `PROXY_USER`, `PROXY_PASS`, `MODEL_API_KEY`, temp-mail key, `MAX_ACCOUNTS=20`.
- `main.py` reads `MODE` env: `preflight` or `test` (default `test`). Run preflight first, read the logs, then run test.
- Image is big (browser 2.4 GB + GeoIP 159 MB): likely 3.5–4.5 GB. Hobby allows 100 GB image; Free/Trial cap is 4 GB and Free RAM is only 0.5 GB. Use Hobby or Trial (1 GB RAM). Free/Trial sleep when idle: keep the test under ~1 hour and check logs; if it stalls, that is a sleep, not a captcha fail.
- No public port is needed. If Railway asks for a healthcheck/port, add a tiny HTTP server on `$PORT` returning 200 OK inside `main.py`; otherwise ignore.
- Do not put the browser on Railway's IP. All traffic must exit through the proxy.

## 7. What to put in NOTES.md when done
- Preflight results: exit IP, WebRTC result, timezone/locale.
- Per-account results table and the 3 made-up counts above.
- What broke (if anything): image build, xvfb launch, memory, proxy leak.
- Open questions: mail link tied to session? temp-mail domain accepted? RAM peak? time per account?
- Honest limits: these humanize numbers are reasoned, not measured. If the pass rate is low, change mouse speed/overshoot by the logs, do not add a second cursor library.

- Railway: 1 browser per service/replica because of Camoufox issue #709 (3rd concurrent Linux launch crashed with SIGSEGV). Hobby has up to 6 replicas. Watch RAM.
- Stop and report to the user when the 20-account test is done. Do not buy anything, do not push to git unless the user asks.