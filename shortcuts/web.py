"""Railway web panel: live Camoufox view + challenge relay + start/stop test.

Routes:
  GET  /                         control page (live view, challenge box, run buttons)
  GET  /live                     MJPEG stream of the browser (one JPEG every ~0.4 s)
  GET  /api/status               {running, page, pending}
  POST /api/start                start the configured run (same as MODE=test)
  POST /api/stop                 stop the running test
  GET  /api/challenge            long-poll: next board request (screenshot + template)
  POST /api/challenge/<id>/answer  send the answer for a board
  POST /api/challenge/<id>/skip    give up on a board (it fails with SKIPPED)
  POST /api/challenge/<id>/ack     mark a delivered question as seen (optional)

Security: if ACCESS_KEY is set on Railway, every request needs ?key=<ACCESS_KEY>
(API clients) or the cookie set by the page's key button. Without ACCESS_KEY the
panel is open — set ACCESS_KEY for any public deployment.
"""
import asyncio
import contextlib
import io
import json
import os
import time

from aiohttp import web

from shortcuts import runtime
from shortcuts.answer import BOARDS_DIR
from shortcuts.mailbox import MAILBOX

ACCESS_KEY = os.environ.get("ACCESS_KEY", "").strip()
LIVE_FPS = float(os.environ.get("LIVE_FPS", "2.5"))
BOARD_KEEP_S = float(os.environ.get("BOARD_KEEP_S", "900"))
_SETTLE_S = 0.35


def _authed(request):
    if not ACCESS_KEY:
        return True
    if request.cookies.get("key") == ACCESS_KEY:
        return True
    return request.query.get("key") == ACCESS_KEY


def _closed(reason):
    if reason == "not running":
        return web.json_response({"error": "no test is running"}, status=404)
    return web.json_response({"error": "test already running"}, status=409)


@web.middleware
async def _auth_mw(request, handler):
    if request.path == "/" or _authed(request):
        return await handler(request)
    if request.path.startswith("/api/"):
        return web.json_response({"error": "bad key"}, status=401)
    raise web.HTTPUnauthorized()


def _page_html():
    return _PAGE_HTML.replace("__AUTH__", "1" if ACCESS_KEY else "0")


# ---------- background job: index boards written to /data/boards ----------

class BoardIndex:
    """Tracks request/answer files in BOARDS_DIR and wakes waiting HTTP clients."""

    def __init__(self):
        self.pending = {}          # board_id -> request json (not yet delivered)
        self.events = {}           # board_id -> asyncio.Event (answer written)
        self.answers = {}          # board_id -> last answer json for this board
        self._new_ev = None
        self._task = None
        self._stop = False

    def start(self, loop):
        if self._task is None:
            self._new_ev = asyncio.Event()
            self._task = loop.create_task(self._scan())

    def wake_new(self):
        if self._new_ev is not None:
            self._new_ev.set()

    async def wait_new(self, timeout):
        if self._new_ev is None:
            await asyncio.sleep(timeout)
            return
        self._new_ev.clear()
        if self.pending:
            self._new_ev.set()
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._new_ev.wait(), timeout=timeout)

    async def _scan(self):
        seen = set()
        while not self._stop:
            try:
                names = os.listdir(BOARDS_DIR)
            except FileNotFoundError:
                names = []
            now = time.time()
            for name in names:
                if not name.endswith(".request.json"):
                    continue
                req_path = os.path.join(BOARDS_DIR, name)
                bid = name[:-len(".request.json")]
                if bid in seen:
                    continue
                try:
                    if now - os.path.getmtime(req_path) > BOARD_KEEP_S:
                        seen.add(bid)
                        continue
                    with open(req_path, "r", encoding="utf-8") as f:
                        req = json.load(f)
                except Exception:
                    continue
                if req.get("failed"):
                    seen.add(bid)
                    continue
                if os.path.exists(os.path.join(BOARDS_DIR, bid + ".answer.json")):
                    seen.add(bid)
                    continue
                seen.add(bid)
                req["id"] = bid
                req.pop("answer_path", None)
                self.pending[bid] = req
                self.events[bid] = asyncio.Event()
                self.wake_new()
            await asyncio.sleep(0.15)


BOARDS = BoardIndex()


def _deliver():
    """Pops the oldest pending board, marks it delivered."""
    if not BOARDS.pending:
        return None
    bid = next(iter(BOARDS.pending))
    req = BOARDS.pending.pop(bid)
    with contextlib.suppress(Exception):
        os.unlink(os.path.join(BOARDS_DIR, bid + ".request.json"))
    return req


# ---------- routes ----------

async def index(request):
    return web.Response(text=_page_html(), content_type="text/html", charset="utf-8")


async def status(request):
    st = runtime.status()
    st["pending"] = BOARDS.pending
    st["shot_age"] = round(time.time() - _SHOT["ts"], 1) if _SHOT["ts"] else None
    st["shot_err"] = _SHOT["err"]
    return web.json_response(st)


async def api_start(request):
    ok, msg = runtime.start_test(runtime.loop())
    if not ok:
        return _closed(msg)
    return web.json_response({"started": True})


async def api_stop(request):
    ok, msg = runtime.stop_test()
    if not ok:
        return _closed(msg)
    return web.json_response({"stopped": True})


# ---- instant temp mail + inbox watcher ----

async def api_mail(request):
    return web.json_response(MAILBOX.snapshot())


async def api_mail_new(request):
    try:
        await MAILBOX.create()
    except Exception as e:
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=502)
    return web.json_response(MAILBOX.snapshot())


# ---- proxy bridge check (debug) ----

async def api_netcheck(request):
    """Fetch a URL through the local proxy bridge to test proxy reachability."""
    from shortcuts.proxy_bridge import _BRIDGE
    import httpx
    port = _BRIDGE.get("port")
    url = request.query.get("url", "https://discord.com/register")
    out = {"bridge_port": port, "url": url}
    if not port:
        return web.json_response(out)
    t = time.monotonic()
    try:
        async with httpx.AsyncClient(proxy=f"http://127.0.0.1:{port}", timeout=25, verify=False) as c:
            r = await c.get(url)
        out.update({"code": r.status_code, "bytes": len(r.content), "s": round(time.monotonic() - t, 2)})
    except Exception as e:
        out.update({"error": f"{type(e).__name__}: {str(e)[:200]}", "s": round(time.monotonic() - t, 2)})
    return web.json_response(out)


# ---- manual browser control (take over the live page) ----
# POST /api/ctl?key=...  {"op": "goto", "url": "..."}
#                         {"op": "click", "x": 100, "y": 200}
#                         {"op": "type", "text": "..."}
#                         {"op": "key", "key": "Enter"}
#                         {"op": "fill", "selector": "input[name=email]", "text": "..."}
#                         {"op": "click_sel", "selector": "button[type=submit]"}
#                         {"op": "eval", "js": "document.title"}

async def api_ctl(request):
    page = runtime.page()
    if page is None:
        return web.json_response({"error": "no page"}, status=404)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)
    op = body.get("op")
    out = {"ok": True, "op": op}
    try:
        if op == "goto":
            await asyncio.wait_for(page.goto(body["url"], wait_until="domcontentloaded", timeout=45), timeout=50)
        elif op == "click":
            await page.mouse.click(float(body["x"]), float(body["y"]))
        elif op == "type":
            await page.keyboard.type(str(body.get("text", "")), delay=40)
        elif op == "key":
            await page.keyboard.press(str(body["key"]))
        elif op == "fill":
            loc = page.locator(body["selector"]).first
            await loc.wait_for(state="visible", timeout=8000)
            await loc.click()
            await page.keyboard.type(str(body.get("text", "")), delay=30)
        elif op == "click_sel":
            loc = page.locator(body["selector"]).first
            await loc.wait_for(state="visible", timeout=8000)
            box = await loc.bounding_box()
            await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        elif op == "eval":
            out["result"] = await page.evaluate(body["js"])
        elif op == "wait_sel":
            await page.wait_for_selector(body["selector"], timeout=float(body.get("timeout", 15)) * 1000)
        else:
            return web.json_response({"error": "unknown op"}, status=400)
        out["url"] = page.url
    except Exception as e:
        out = {"ok": False, "op": op, "error": f"{type(e).__name__}: {_first_line(e)}", "url": getattr(page, "url", None)}
    return web.json_response(out)


# ---- challenge relay ----

async def api_challenge(request):
    """Long-poll: sends the challenge (screenshot + template) to the site."""
    timeout = float(request.query.get("timeout", "25"))
    timeout = max(1.0, min(timeout, 60.0))
    deadline = time.monotonic() + timeout
    while True:
        if BOARDS.pending:
            break
        if time.monotonic() >= deadline:
            return web.Response(status=204)
        await BOARDS.wait_new(min(1.0, max(0.05, deadline - time.monotonic())))
    return web.json_response(_deliver())


async def api_screenshot(request):
    bid = request.match_info["id"]
    if not bid.replace("_", "").isalnum():
        return web.json_response({"error": "bad id"}, status=400)
    path = os.path.join(BOARDS_DIR, bid + ".png")
    if not os.path.exists(path):
        return web.json_response({"error": "no screenshot"}, status=404)
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})


async def api_answer(request):
    bid = request.match_info["id"]
    if not bid.replace("_", "").isalnum():
        return web.json_response({"error": "bad id"}, status=400)
    ans = await request.json()
    tmp = os.path.join(BOARDS_DIR, bid + ".answer.json.tmp")
    dst = os.path.join(BOARDS_DIR, bid + ".answer.json")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ans, f, ensure_ascii=False, indent=2)
    os.replace(tmp, dst)
    BOARDS.answers[bid] = ans
    ev = BOARDS.events.get(bid)
    if ev is not None:
        ev.set()
    return web.json_response({"ok": True})


async def api_skip(request):
    bid = request.match_info["id"]
    tmp = os.path.join(BOARDS_DIR, bid + ".answer.json.tmp")
    dst = os.path.join(BOARDS_DIR, bid + ".answer.json")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write('{"unsure": true, "confidence": 0}')
    os.replace(tmp, dst)
    ev = BOARDS.events.get(bid)
    if ev is not None:
        ev.set()
    return web.json_response({"ok": True})


# ---- live view: one screenshot every 2 s, served as a plain JPEG ----

_JPEG_OPTS = {"type": "jpeg", "quality": 60, "timeout": 4000}
_SHOT = {"jpg": None, "ts": 0.0, "err": None, "task": None, "started": 0.0}


def _placeholder_jpeg():
    try:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (640, 360), (8, 12, 20)).save(buf, "JPEG", quality=50)
        return buf.getvalue()
    except Exception:
        return b""


_PLACEHOLDER = _placeholder_jpeg()


def _first_line(exc):
    text = str(exc).strip()
    lines = text.splitlines() if text else []
    return (lines[0] if lines else "")[:160] or type(exc).__name__


async def _shot_worker():
    """Screenshot the shared page about every 2 s; /live.jpg serves the newest frame.

    Only one screenshot is in flight at a time so a stalled browser call cannot
    pile up. Pages still on about:blank (navigation in progress) are skipped.
    """
    while True:
        t0 = time.monotonic()
        page = runtime.page()
        if page is not None and not os.environ.get("LIVE_PAUSE"):
            url = getattr(page, "url", "") or ""
            task = _SHOT["task"]
            if url.startswith("http") and (
                task is None or task.done() or time.monotonic() - _SHOT["started"] > 10.0
            ):
                task = asyncio.get_running_loop().create_task(page.screenshot(**_JPEG_OPTS))
                _SHOT["task"] = task
                _SHOT["started"] = time.monotonic()

                def _done(t):
                    if t.cancelled():
                        return
                    exc = t.exception()
                    if exc is not None:
                        _SHOT["err"] = f"{type(exc).__name__}: {_first_line(exc)}"

                task.add_done_callback(_done)
            task = _SHOT["task"]
            if task is not None and not task.done():
                try:
                    jpg = await asyncio.wait_for(asyncio.shield(task), timeout=2.5)
                    _SHOT["jpg"] = jpg
                    _SHOT["ts"] = time.time()
                    _SHOT["err"] = None
                except asyncio.TimeoutError:
                    pass
                except Exception as e:
                    _SHOT["err"] = f"{type(e).__name__}: {_first_line(e)}"
                    _SHOT.setdefault("fails", 0)
                    _SHOT["fails"] += 1
                    if _SHOT["fails"] == 4:
                        _dump_procs()
                    if time.time() - _SHOT["ts"] > 5.0 and not _SHOT.get("_cdp_busy"):
                        _SHOT["_cdp_busy"] = True
                        try:
                            fb = await _cdp_shot(page)
                        finally:
                            _SHOT["_cdp_busy"] = False
                        if fb:
                            _SHOT["jpg"] = fb
                            _SHOT["ts"] = time.time()
                            _SHOT["err"] = None
            if _SHOT["err"] and _SHOT["err"] != _SHOT.get("_logged"):
                _SHOT["_logged"] = _SHOT["err"]
                print(f"[live] shot error: {_SHOT['err']} (page={url[:60]})", flush=True)
        await asyncio.sleep(max(0.1, 2.0 - (time.monotonic() - t0)))


def _dump_procs():
    """One-shot diagnostic: memory and top processes when the page stops responding."""
    try:
        lines = []
        with open("/proc/meminfo") as f:
            for ln in f:
                if ln.startswith(("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")):
                    lines.append(ln.strip())
        with open("/sys/fs/cgroup/memory.current") as f:
            lines.append("cgroup_current_kb=" + str(int(f.read().strip()) // 1024))
        print("[diag] " + " | ".join(lines), flush=True)
        procs = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/status") as f:
                    st = dict(ln.split(":", 1) for ln in f if ":" in ln)
                rss = int(st.get("VmRSS", "0 kB").split()[0])
                procs.append((rss, st.get("Name", "?").strip(), name))
            except Exception:
                pass
        procs.sort(reverse=True)
        print("[diag] top rss_kb: " + ", ".join(f"{n}:{nm}:{r}" for r, nm, n in procs[:8]), flush=True)
    except Exception as e:
        print(f"[diag] failed: {e}", flush=True)


async def _cdp_shot(page, timeout=4.0):
    """Fallback screenshot through a fresh CDP session (Playwright screenshot can stall mid-navigation)."""
    sess = None
    try:
        sess = await asyncio.wait_for(page.context.new_cdp_session(page), timeout=timeout)
        res = await asyncio.wait_for(
            sess.send("Page.captureScreenshot", {"format": "jpeg", "quality": 60}), timeout=timeout
        )
        data = res.get("data")
        if data:
            import base64
            return base64.b64decode(data)
    except Exception:
        return None
    finally:
        if sess is not None:
            with contextlib.suppress(Exception):
                await sess.detach()
    return None


async def live_jpg(request):
    jpg = _SHOT["jpg"] or _PLACEHOLDER
    return web.Response(
        body=jpg,
        content_type="image/jpeg",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


async def _mem_logger():
    """Print cgroup memory use so OOM kills can be seen in the deploy log."""
    while True:
        try:
            with open("/sys/fs/cgroup/memory.current") as f:
                cur = int(f.read().strip())
            with open("/sys/fs/cgroup/memory.events") as f:
                ev = " ".join(x for x in f.read().split() if x.isdigit())
            print(f"[mem] cur_mb={cur // 1048576} events={ev}", flush=True)
        except Exception:
            pass
        await asyncio.sleep(10)


async def _on_startup(app):
    loop = asyncio.get_running_loop()
    loop.create_task(_mem_logger())
    loop.create_task(_shot_worker())


def make_app():
    app = web.Application(middlewares=[_auth_mw], client_max_size=1024 * 1024)
    app.on_startup.append(_on_startup)
    app.router.add_get("/", index)
    app.router.add_get("/live", live_jpg)
    app.router.add_get("/live.jpg", live_jpg)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/start", api_start)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_get("/api/mail", api_mail)
    app.router.add_get("/api/netcheck", api_netcheck)
    app.router.add_post("/api/ctl", api_ctl)
    app.router.add_post("/api/mail/new", api_mail_new)
    app.router.add_get("/api/challenge", api_challenge)
    app.router.add_get("/api/screenshot/{id}", api_screenshot)
    app.router.add_post("/api/challenge/{id}/answer", api_answer)
    app.router.add_post("/api/challenge/{id}/skip", api_skip)
    return app


_PAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Camoufox live panel</title>
<style>
  :root { color-scheme: dark; --bg:#111318; --panel:#1a1e26; --line:#2c3340; --text:#e6e9ef; --muted:#8b94a3; --accent:#4f9cf9; }
  body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui, sans-serif; }
  header { display:flex; align-items:center; gap:12px; padding:10px 16px; border-bottom:1px solid var(--line); background:var(--panel); flex-wrap:wrap; }
  header h1 { font-size:15px; margin:0 8px 0 0; font-weight:600; }
  button { background:#242a35; color:var(--text); border:1px solid var(--line); border-radius:6px; padding:6px 12px; cursor:pointer; font:inherit; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#0b1220; font-weight:600; }
  button.danger { background:#3a1d22; border-color:#5c2a32; }
  button:disabled { opacity:.45; cursor:default; }
  #status { margin-left:auto; color:var(--muted); font-size:12px; }
  .wrap { display:grid; grid-template-columns: 1fr 380px; gap:16px; padding:16px; }
  @media (max-width: 900px) { .wrap { grid-template-columns: 1fr; } }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:12px; }
  .card h2 { font-size:13px; margin:0 0 8px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }
  #live { width:100%; display:block; border-radius:6px; background:#000; min-height:200px; }
  #challenge { display:none; }
  #challenge.show { display:block; }
  #shot { width:100%; border-radius:6px; border:1px solid var(--line); background:#000; display:block; }
  #prompt { margin:8px 0; font-weight:600; }
  #note { margin:0 0 8px; color:#f0b35a; font-size:12px; white-space:pre-wrap; }
  textarea { width:100%; box-sizing:border-box; background:#0e1116; color:var(--text); border:1px solid var(--line); border-radius:6px; padding:8px; font:12px/1.4 ui-monospace, monospace; min-height:190px; resize:vertical; }
  .row { display:flex; gap:8px; margin-top:8px; }
  #msg { color:var(--muted); font-size:12px; margin-top:8px; min-height:16px; }
  #msg.err { color:#ff7b7b; }
  #msg.ok { color:#7bd88f; }
  .hint { color:var(--muted); font-size:12px; white-space:pre-wrap; }
  #keys { display:none; margin-top:8px; }
  #keys input { background:#0e1116; color:var(--text); border:1px solid var(--line); border-radius:6px; padding:6px 8px; }
  #log { color:var(--muted); font-size:12px; margin-top:10px; white-space:pre-wrap; max-height:140px; overflow:auto; }
  .keybar { padding:8px 16px; background:#2a2214; color:#f0b35a; display:none; align-items:center; gap:8px; border-bottom:1px solid var(--line); }
  .keybar.show { display:flex; }
</style>
</head>
<body>
<header>
  <h1>Camoufox live panel</h1>
  <button id="btnStart" class="primary">Start run</button>
  <button id="btnStop" class="danger">Stop</button>
  <span id="status">checking...</span>
</header>
<div id="keybar" class="keybar">Access key required. <input id="keyInput" placeholder="ACCESS_KEY"> <button id="keyBtn">Unlock</button></div>
<div class="wrap">
  <section class="card">
    <h2>Live browser view</h2>
    <img id="live" alt="Live Camoufox view">
    <div id="log"></div>
  </section>
  <section class="card" id="challenge">
    <h2>Challenge <span id="bid" style="text-transform:none;color:var(--muted)"></span></h2>
    <img id="shot" alt="Challenge screenshot">
    <div id="prompt"></div>
    <div id="note"></div>
    <textarea id="answer" spellcheck="false"></textarea>
    <div class="row">
      <button id="btnSend" class="primary">Send answer</button>
      <button id="btnSkip" class="danger">Skip</button>
      <button id="btnTemplate">Fill template</button>
    </div>
    <div id="msg"></div>
  </section>
  <section class="card" id="idleCard">
    <h2>Challenge</h2>
    <div class="hint">No challenge waiting. The browser is starting, or the live page is waiting for the next board.
The site can pull challenges with GET /api/challenge and answer with POST /api/challenge/:id/answer.</div>
  </section>
  <section class="card" id="mailCard">
    <h2>Temp mail</h2>
    <div class="row" style="margin:0 0 8px">
      <button id="btnMail" class="primary">New address</button>
      <button id="btnCopy">Copy address</button>
    </div>
    <div id="mailAddr" style="font-family:ui-monospace,monospace;word-break:break-all">no address yet</div>
    <div id="mailLink" style="margin-top:6px"></div>
    <div id="mailList" class="hint" style="margin-top:8px">Inbox is empty.</div>
  </section>
</div>
<script>
(() => {
  const AUTH = __AUTH__ === 1;
  const qs = new URLSearchParams(location.search);
  if (qs.get('key')) document.cookie = 'key=' + encodeURIComponent(qs.get('key')) + '; path=/; samesite=lax';
  const $ = (id) => document.getElementById(id);
  const live = $('live'), msg = $('msg'), challenge = $('challenge'), idleCard = $('idleCard');
  const TEMPLATES = {
    grid: {board_type:"grid", prompt_text:"", reasoning:"", grid:{rows:3, cols:3, picks:[[1,1]]}, drag:{from:[0,0], to:[0,0]}, clicks:[[0,0]], confidence:0.9, unsure:false},
    drag_tile: {board_type:"drag_tile", prompt_text:"", reasoning:"", grid:{rows:3, cols:3, picks:[[1,1]]}, drag:{from:[0,0], to:[0,0]}, clicks:[[0,0]], confidence:0.9, unsure:false},
    pipe: {board_type:"pipe", prompt_text:"", reasoning:"", grid:{rows:3, cols:3, picks:[[1,1]]}, drag:{from:[0,0], to:[0,0]}, clicks:[[0,0]], confidence:0.9, unsure:false},
    click_object: {board_type:"click_object", prompt_text:"", reasoning:"", grid:{rows:3, cols:3, picks:[[1,1]]}, drag:{from:[0,0], to:[0,0]}, clicks:[[0,0]], confidence:0.9, unsure:false},
  };
  let current = null;
  const log = (...a) => { const l = $('log'); l.textContent = (new Date().toLocaleTimeString() + ' ' + a.join(' ') + '\n' + l.textContent).slice(0, 4000); };
  async function api(path, opts) {
    const r = await fetch(path, Object.assign({credentials:'same-origin'}, opts||{}));
    if (r.status === 401) { $('keybar').classList.add('show'); }
    return r;
  }
  async function refreshStatus() {
    try {
      const r = await api('/api/status'); if (!r.ok) return;
      const s = await r.json();
      $('status').textContent = (s.running ? 'running' : 'idle') + (s.has_page ? ' - ' + (s.page || 'new tab').replace(/^https?:\/\//,'').slice(0,60) : '');
      $('btnStart').disabled = s.running; $('btnStop').disabled = !s.running;
    } catch (e) {}
  }
  setInterval(refreshStatus, 2000); refreshStatus();
  function liveTick() { live.src = '/live.jpg?t=' + Date.now(); }
  liveTick(); setInterval(liveTick, 2000);

  $('keyBtn').onclick = () => { const k = $('keyInput').value.trim(); if (!k) return; document.cookie = 'key=' + encodeURIComponent(k) + '; path=/; samesite=lax'; location.reload(); };
  $('btnStart').onclick = async () => { const r = await api('/api/start', {method:'POST'}); const j = await r.json().catch(()=>({})); log('start:', r.ok ? 'ok' : (j.error||r.status)); refreshStatus(); };
  $('btnStop').onclick = async () => { const r = await api('/api/stop', {method:'POST'}); const j = await r.json().catch(()=>({})); log('stop:', r.ok ? 'ok' : (j.error||r.status)); refreshStatus(); };

  function show(c) {
    current = c;
    challenge.classList.add('show'); idleCard.style.display = 'none';
    $('bid').textContent = c.id;
    $('prompt').textContent = c.prompt_text || '';
    $('note').textContent = c.note || '';
    $('shot').src = '/api/screenshot/' + encodeURIComponent(c.id) + '?t=' + Date.now();
    msg.textContent = ''; msg.className = '';
    $('answer').value = JSON.stringify(TEMPLATES.grid, null, 2);
    $('btnTemplate').onclick = () => { $('answer').value = JSON.stringify(TEMPLATES.grid, null, 2); };
  }
  $('btnTemplate').onclick = () => { if (current) $('answer').value = JSON.stringify(TEMPLATES.grid, null, 2); };
  $('btnSend').onclick = async () => {
    if (!current) return;
    let ans;
    try { ans = JSON.parse($('answer').value); } catch (e) { msg.textContent = 'JSON error: ' + e.message; msg.className = 'err'; return; }
    if(!ans.clicks) ans.clicks = [];
    const r = await api('/api/challenge/' + encodeURIComponent(current.id) + '/answer', {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify(ans)});
    if (r.ok) { msg.textContent = 'Answer sent. Waiting for the next board...'; msg.className = 'ok'; log('answered', current.id, ans.board_type); current = null; challenge.classList.remove('show'); idleCard.style.display = ''; }
    else { msg.textContent = 'Send failed: ' + r.status; msg.className = 'err'; }
  };
  function renderMail(m) {
    $('mailAddr').textContent = m.address || 'no address yet';
    const lk = $('mailLink'); lk.textContent = '';
    if (m.link) {
      const a = document.createElement('a');
      a.href = m.link; a.target = '_blank'; a.rel = 'noreferrer';
      a.textContent = 'Open verification link'; a.style.color = 'var(--accent)';
      lk.appendChild(a);
    }
    const list = $('mailList');
    if (!m.messages || !m.messages.length) {
      list.textContent = m.error ? ('watcher error: ' + m.error) : 'Inbox is empty. Watching every 1.5 s.';
      return;
    }
    list.textContent = '';
    for (const msg of m.messages) {
      const row = document.createElement('div');
      row.style.cssText = 'padding:6px 0;border-top:1px solid var(--line)';
      const head = document.createElement('div');
      head.style.fontWeight = '600'; head.style.color = 'var(--text)';
      head.textContent = (msg.from || '?') + ' - ' + (msg.subject || '(no subject)');
      const body = document.createElement('div');
      body.textContent = msg.preview || '';
      row.appendChild(head); row.appendChild(body);
      list.appendChild(row);
    }
  }
  async function mailTick() {
    try {
      const r = await api('/api/mail'); if (!r.ok) return;
      renderMail(await r.json());
    } catch (e) {}
  }
  $('btnMail').onclick = async () => {
    $('mailAddr').textContent = 'creating...';
    const r = await api('/api/mail/new', {method:'POST'});
    const j = await r.json().catch(()=>({}));
    if (r.ok) { renderMail(j); log('mail:', j.address); }
    else { $('mailAddr').textContent = 'error: ' + (j.error || r.status); }
  };
  $('btnCopy').onclick = async () => {
    const a = $('mailAddr').textContent.trim();
    if (!a || a === 'no address yet') return;
    try { await navigator.clipboard.writeText(a); log('mail copied'); } catch (e) {}
  };
  setInterval(mailTick, 2000); mailTick();

  $('btnSkip').onclick = async () => {
    if (!current) return;
    await api('/api/challenge/' + encodeURIComponent(current.id) + '/skip', {method:'POST'});
    msg.textContent = 'Skipped.'; msg.className = '';
    current = null; challenge.classList.remove('show'); idleCard.style.display = '';
  };
  async function poll() {
    for (;;) {
      try {
        const r = await api('/api/challenge?timeout=25');
        if (r.status === 204) continue;
        if (!r.ok) { await new Promise(res => setTimeout(res, 2000)); continue; }
        const c = await r.json();
        if (c && c.id) { log('challenge', c.id, c.prompt_text || ''); show(c); }
      } catch (e) { await new Promise(res => setTimeout(res, 1500)); }
    }
  }
  poll();
})();
</script>
</body>
</html>
"""
