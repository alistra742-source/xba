"""Agent-in-the-loop hCaptcha solver.

The running agent IS the vision model. No external vision API is called.
Flow per board:
  1. wait until the challenge is fully drawn (images loaded, text stable)
  2. ONE screenshot -> /data/boards/<id>.png + <id>.request.json
  3. the agent reads the PNG and writes <id>.answer.json (shape below)
  4. validate, then act (click cells / drag piece / click object)
  5. wait for the board to change, pass, or fail
One board = one answer. Invalid JSON or out-of-range cells = re-ask on the
same screenshot. unsure / confidence < 0.7 = re-ask once, then fail the board.
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import random
import time
import uuid

from PIL import Image

BOARDS_DIR = os.path.join(os.environ.get("DATA_DIR", "/data"), "boards")
ANSWER_TIMEOUT_S = float(os.environ.get("ANSWER_TIMEOUT_S", "90"))
CONF_BAR = 0.7

ANSWER_TEMPLATE = {
    "board_type": "grid | drag_tile | pipe | click_object | other",
    "prompt_text": "exact words of the task",
    "reasoning": "max 2 short lines",
    "grid": {"rows": 3, "cols": 3, "picks": [[1, 1]]},
    "drag": {"from": [0, 0], "to": [0, 0]},
    "clicks": [[0, 0]],
    "confidence": 0.9,
    "unsure": False,
}

PROTOCOL_NOTE = (
    "You are the vision model. Read the PNG screenshot. Reply with JSON only, written to this "
    "board's answer_path. Keys: board_type, prompt_text, reasoning, grid, drag, clicks, "
    "confidence, unsure. board_type is one of grid | drag_tile | pipe | click_object | other. "
    "grid: {rows, cols, picks: [[row, col], ...]}; row 1 = BOTTOM row, columns left to right; "
    "picks = every cell that matches the prompt. "
    "drag_tile / pipe: drag: {from: [x, y] of the piece, to: [x, y] of the target cell}, "
    "in screenshot pixels. click_object: clicks: [[x, y], ...] in screenshot pixels. "
    "pipe rule: start at the rabbit, follow to the first break; match both open ends "
    "(straight gap -> straight piece, bend -> same bend); gap N segments from rabbit -> "
    "piece goes at N+1. If confidence < 0.7 set unsure true; the same screenshot is re-asked."
)

CHALLENGE_SELECTORS = [
    '[class*="challenge-container"]',
    '[class*="challenge-view"]',
    'div.challenge',
    '[class*="challenge"]',
]

SUBMIT_SELECTORS = [
    '[data-cy="submit-button"]',
    '.button-submit',
    'button[type="submit"]',
    '[role="button"]:has-text("Verify")',
    '[role="button"]:has-text("Submit")',
    'button:has-text("Verify")',
    'button:has-text("Submit")',
]


# ---------- filesystem helpers ----------

def _write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_request(req_path, board_id, png_path, img_w, img_h, ans_path, note=""):
    _write_json(req_path, {
        "board_id": board_id,
        "screenshot": png_path,
        "image_px": {"w": img_w, "h": img_h},
        "answer_path": ans_path,
        "template": ANSWER_TEMPLATE,
        "instructions": PROTOCOL_NOTE,
        "note": note,
    })


def _hash(png):
    return hashlib.sha1(png).hexdigest()


# ---------- frame discovery ----------

def _captcha_frames(page):
    return [f for f in page.frames if "hcaptcha.com" in (f.url or "")]


async def _find_hcaptcha_frame(page, timeout=12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        fr = _captcha_frames(page)
        if fr:
            return fr[0]
        await asyncio.sleep(0.2)
    return None


async def _visible_challenge(frame):
    for sel in CHALLENGE_SELECTORS:
        try:
            loc = frame.locator(sel).first
            if await loc.count() == 0:
                continue
            if not await loc.is_visible():
                continue
            box = await loc.bounding_box()
            if box and box["width"] >= 200 and box["height"] >= 150:
                return loc
        except Exception:
            continue
    return None


async def _prompt_text(frame):
    try:
        return (await frame.evaluate(
            """() => {
                const p = document.querySelector('.prompt-text, [class*="prompt-text"], [class*="challenge-prompt"]');
                return p ? p.innerText.trim() : '';
            }"""
        ) or "").strip()
    except Exception:
        return ""


async def _board_ready(frame, timeout=6.0):
    """Wait until images are loaded and the board DOM stops changing."""
    deadline = time.monotonic() + timeout
    last = None
    stable = 0
    while time.monotonic() < deadline:
        try:
            sig = await frame.evaluate(
                """() => {
                    const imgs = Array.from(document.images || []);
                    const loaded = imgs.length === 0 || imgs.every(i => i.complete && i.naturalWidth > 0);
                    const canv = Array.from(document.querySelectorAll('canvas')).length;
                    const body = document.body ? document.body.innerText.trim().length : 0;
                    return (loaded ? 'L' : 'X') + '|' + body + '|' + canv;
                }"""
            )
        except Exception:
            sig = None
        if sig and sig.startswith("L|"):
            if sig == last:
                stable += 1
            else:
                stable = 0
            last = sig
            if stable >= 2:
                await asyncio.sleep(0.3)
                return True
        await asyncio.sleep(0.3)
    return False


# ---------- human-like pointer layer on top of myuri ----------

async def human_click(page, x, y, rng):
    """Hover 150-400 ms, press, hold 60-140 ms, release."""
    await page.mouse.move(x, y)
    await asyncio.sleep(rng.uniform(0.15, 0.40))
    await page.mouse.down()
    await asyncio.sleep(rng.uniform(0.06, 0.14))
    await page.mouse.up()


async def _human_drag(page, x1, y1, x2, y2, rng):
    """Hover 150-400 ms before press; short strokes; hold 60-140 ms before release."""
    await page.mouse.move(x1, y1)
    await asyncio.sleep(rng.uniform(0.15, 0.40))
    await page.mouse.down()
    await asyncio.sleep(rng.uniform(0.06, 0.12))
    steps = rng.randint(6, 10)
    bend = rng.uniform(-0.12, 0.12)
    for i in range(1, steps + 1):
        t = i / steps
        ease = t * t * (3 - 2 * t)
        px = x1 + (x2 - x1) * ease
        py = y1 + (y2 - y1) * ease + (x2 - x1) * bend * 0.15 * (4 * ease * (1 - ease))
        await page.mouse.move(px + rng.uniform(-1.5, 1.5), py + rng.uniform(-1.5, 1.5))
        await asyncio.sleep(rng.uniform(0.012, 0.035))
    await page.mouse.move(x2, y2)
    await asyncio.sleep(rng.uniform(0.15, 0.40))   # hover over target
    await asyncio.sleep(rng.uniform(0.06, 0.14))   # hold before release
    await page.mouse.up()


def _grid_point(box, rows, cols, row, col, rng):
    """Cell center in page coords with a small offset inside the cell. Row 1 = bottom."""
    cw = box["width"] / cols
    ch = box["height"] / rows
    cx = box["x"] + (col - 0.5) * cw
    cy = box["y"] + (rows - row + 0.5) * ch
    jx = rng.choice((-1, 1)) * rng.uniform(5.0, 10.0)
    jy = rng.choice((-1, 1)) * rng.uniform(5.0, 10.0)
    jx = max(-cw * 0.4, min(cw * 0.4, jx))
    jy = max(-ch * 0.4, min(ch * 0.4, jy))
    return cx + jx, cy + jy


def _img_point(box, img_w, img_h, x, y, rng):
    sx = box["width"] / max(1, img_w)
    sy = box["height"] / max(1, img_h)
    return box["x"] + x * sx, box["y"] + y * sy


# ---------- answer validation ----------

def _validate(ans):
    if not isinstance(ans, dict):
        raise ValueError("answer is not a JSON object")
    bt = ans.get("board_type")
    if bt not in ("grid", "drag_tile", "pipe", "click_object", "other"):
        raise ValueError("board_type must be grid | drag_tile | pipe | click_object | other")
    if bt == "other":
        raise ValueError("board_type 'other' cannot be acted on")
    try:
        conf = float(ans.get("confidence", 0.0))
    except Exception:
        raise ValueError("confidence must be a number 0..1")
    if ans.get("unsure") is True or conf < CONF_BAR:
        raise ValueError("ANS_UNSURE")
    if bt == "grid":
        g = ans.get("grid") or {}
        try:
            rows, cols = int(g.get("rows", 0)), int(g.get("cols", 0))
        except Exception:
            raise ValueError("grid.rows and grid.cols must be integers")
        if not (1 <= rows <= 6 and 1 <= cols <= 6):
            raise ValueError("grid rows/cols out of range (1..6)")
        picks = g.get("picks") or []
        if not picks:
            raise ValueError("grid.picks is empty")
        out = []
        for p in picks:
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise ValueError("each pick must be [row, col]")
            r_, c_ = int(p[0]), int(p[1])
            if not (1 <= r_ <= rows and 1 <= c_ <= cols):
                raise ValueError(f"pick [{r_}, {c_}] out of grid {rows}x{cols}")
            if [r_, c_] not in out:
                out.append([r_, c_])
        ans["grid"] = {"rows": rows, "cols": cols, "picks": out}
    elif bt in ("drag_tile", "pipe"):
        d = ans.get("drag") or {}
        for k in ("from", "to"):
            p = d.get(k)
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise ValueError(f"drag.{k} must be [x, y] in screenshot pixels")
            d[k] = [float(p[0]), float(p[1])]
        ans["drag"] = d
    elif bt == "click_object":
        clicks = ans.get("clicks") or []
        out = []
        for p in clicks:
            if isinstance(p, (list, tuple)) and len(p) == 2:
                out.append([float(p[0]), float(p[1])])
        if not out:
            raise ValueError("clicks is empty for click_object")
        ans["clicks"] = out
    return ans


async def _await_valid_answer(board_id, png_path, ans_path, req_path, img_w, img_h, timeout):
    deadline = time.monotonic() + timeout
    invalid = 0
    unsure = 0
    t0 = time.monotonic()
    while time.monotonic() < deadline:
        if os.path.exists(ans_path):
            try:
                raw = await asyncio.to_thread(_read_json, ans_path)
            except Exception:
                await asyncio.sleep(0.2)
                continue
            with contextlib.suppress(Exception):
                os.replace(ans_path, ans_path + f".seen{int(time.time() * 1000)}")
            try:
                ans = _validate(raw)
                ans["answer_ms"] = int((time.monotonic() - t0) * 1000)
                return ans, None
            except ValueError as e:
                if str(e) == "ANS_UNSURE":
                    unsure += 1
                    if unsure > 1:
                        return None, "UNSURE"
                    _write_request(req_path, board_id, png_path, img_w, img_h, ans_path,
                                   note="Previous answer was unsure or confidence < 0.7. "
                                        "Look at the SAME screenshot again and answer.")
                else:
                    invalid += 1
                    if invalid > 3:
                        return None, "INVALID_ANSWER"
                    _write_request(req_path, board_id, png_path, img_w, img_h, ans_path,
                                   note=f"Previous answer failed validation: {e}. "
                                        "Reply with valid JSON only, on the SAME screenshot.")
                continue
        await asyncio.sleep(0.2)
    return None, "ANSWER_TIMEOUT"


# ---------- capture + act + observe ----------

async def _capture_challenge(frame):
    loc = await _visible_challenge(frame)
    if loc is None:
        return None
    with contextlib.suppress(Exception):
        await loc.scroll_into_view_if_needed(timeout=1000)
    png = await loc.screenshot(type="png")
    box = await loc.bounding_box()
    if not box or box["width"] < 50 or box["height"] < 50:
        return None
    with Image.open(io.BytesIO(png)) as im:
        img_w, img_h = im.size
    return loc, box, png, img_w, img_h


async def _find_submit(frame, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for sel in SUBMIT_SELECTORS:
            try:
                loc = frame.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    return loc
            except Exception:
                continue
        await asyncio.sleep(0.15)
    return None


async def _act(page, frame, box, img_w, img_h, ans, rng):
    bt = ans["board_type"]
    if bt == "grid":
        g = ans["grid"]
        for row, col in g["picks"]:
            px, py = _grid_point(box, g["rows"], g["cols"], row, col, rng)
            await human_click(page, px, py, rng)
            await asyncio.sleep(rng.uniform(0.25, 0.6))
        btn = await _find_submit(frame)
        if btn is None:
            raise RuntimeError("SUBMIT_BUTTON_NOT_FOUND")
        b = await btn.bounding_box()
        if not b:
            raise RuntimeError("SUBMIT_BUTTON_NOT_FOUND")
        await human_click(page, b["x"] + b["width"] / 2 + rng.uniform(-6, 6),
                          b["y"] + b["height"] / 2 + rng.uniform(-4, 4), rng)
    elif bt in ("drag_tile", "pipe"):
        fx, fy = _img_point(box, img_w, img_h, ans["drag"]["from"][0], ans["drag"]["from"][1], rng)
        tx, ty = _img_point(box, img_w, img_h, ans["drag"]["to"][0], ans["drag"]["to"][1], rng)
        # ±5-10 px random offset inside the target gap, not exact center
        tx += rng.choice((-1, 1)) * rng.uniform(5.0, 10.0) * 0.5
        ty += rng.choice((-1, 1)) * rng.uniform(5.0, 10.0) * 0.5
        await _human_drag(page, fx, fy, tx, ty, rng)
    elif bt == "click_object":
        for cx, cy in ans["clicks"]:
            px, py = _img_point(box, img_w, img_h, cx, cy, rng)
            px += rng.uniform(-4, 4)
            py += rng.uniform(-4, 4)
            await human_click(page, px, py, rng)
            await asyncio.sleep(rng.uniform(0.25, 0.6))
    else:
        raise RuntimeError("UNSUPPORTED_BOARD_TYPE")


async def _frame_text(frame):
    try:
        return (await frame.evaluate(
            "() => (document.body ? document.body.innerText : '').toLowerCase()"
        ) or "")
    except Exception:
        return ""


async def _observe_after_action(page, old_prompt, old_hash, timeout=15.0):
    deadline = time.monotonic() + timeout
    gone_streak = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        frames = _captcha_frames(page)
        if not frames:
            return "passed"
        f = frames[0]
        text = await _frame_text(f)
        if any(s in text for s in ("try again", "please try again", "incorrect")):
            return "wrong"
        if "rate limit" in text or "rate-limited" in text or "too many" in text:
            return "rate_limited"
        if "challenge expired" in text or "expired" in text:
            return "expired"
        if "invalid data" in text or "invalid-data" in text:
            return "invalid_data"
        loc = await _visible_challenge(f)
        if loc is None:
            gone_streak += 1
            if gone_streak >= 3:
                return "passed"
            continue
        gone_streak = 0
        prompt = await _prompt_text(f)
        if prompt and prompt != old_prompt:
            return "new_board"
        cap = await _capture_challenge(f)
        if cap is not None:
            _, _, png, _, _ = cap
            if _hash(png) != old_hash:
                return "new_board"
    return "timeout"


async def _solve_one_board(page, frame, rng):
    await _board_ready(frame)
    cap = await _capture_challenge(frame)
    if cap is None:
        return {"board_type": None, "answer": None, "error_code": "CAPTURE_FAILED",
                "ok": False, "new_board_after_fail": False, "board_ms": None,
                "answer_ms": None, "state": "failed"}
    loc, box, png, img_w, img_h = cap
    old_prompt = await _prompt_text(frame)
    old_hash = _hash(png)

    board_id = uuid.uuid4().hex[:12]
    png_path = os.path.join(BOARDS_DIR, board_id + ".png")
    req_path = os.path.join(BOARDS_DIR, board_id + ".request.json")
    ans_path = os.path.join(BOARDS_DIR, board_id + ".answer.json")
    await asyncio.to_thread(_write_bytes, png_path, png)
    await asyncio.to_thread(_write_request, req_path, board_id, png_path, img_w, img_h, ans_path)
    print(f"[board] {board_id} -> {png_path} ({img_w}x{img_h}) waiting for {ans_path}", flush=True)

    ans, err = await _await_valid_answer(board_id, png_path, ans_path, req_path, img_w, img_h, ANSWER_TIMEOUT_S)
    if ans is None:
        with contextlib.suppress(Exception):
            _write_json(req_path, {"board_id": board_id, "screenshot": png_path,
                                   "answer_path": ans_path, "failed": err})
        return {"board_type": None, "answer": None, "error_code": err, "ok": False,
                "new_board_after_fail": False, "board_ms": None, "answer_ms": None, "state": "failed"}

    # save the accepted answer next to the board image
    await asyncio.to_thread(_write_json, os.path.join(BOARDS_DIR, board_id + ".accepted.json"), ans)

    try:
        await _act(page, frame, box, img_w, img_h, ans, rng)
    except Exception as e:
        return {"board_type": ans.get("board_type"), "answer": ans,
                "error_code": f"ACT_FAILED:{type(e).__name__}", "ok": False,
                "new_board_after_fail": False, "board_ms": None,
                "answer_ms": ans.get("answer_ms"), "state": "failed"}

    res = await _observe_after_action(page, old_prompt, old_hash, timeout=15.0)
    base = {"board_type": ans["board_type"], "answer": ans, "answer_ms": ans.get("answer_ms")}
    if res == "passed":
        return {**base, "error_code": None, "ok": True, "new_board_after_fail": False, "state": "passed"}
    if res == "new_board":
        return {**base, "error_code": None, "ok": True, "new_board_after_fail": False, "state": "new_board"}
    if res == "wrong":
        return {**base, "error_code": "INCORRECT_ANSWER", "ok": False, "new_board_after_fail": True, "state": "failed"}
    if res == "rate_limited":
        return {**base, "error_code": "rate-limited", "ok": False, "new_board_after_fail": True, "state": "rate_limited"}
    if res == "expired":
        return {**base, "error_code": "challenge-expired", "ok": False, "new_board_after_fail": True, "state": "expired"}
    if res == "invalid_data":
        return {**base, "error_code": "invalid-data", "ok": False, "new_board_after_fail": True, "state": "failed"}
    return {**base, "error_code": "CHALLENGE_TIMEOUT", "ok": False, "new_board_after_fail": False, "state": "failed"}


# ---------- public API ----------

async def click_captcha_checkbox(page, rng):
    """Click the hCaptcha checkbox if it is visible and not checked. Returns True if clicked."""
    frame = await _find_hcaptcha_frame(page, timeout=3.0)
    if frame is None:
        return False
    try:
        loc = frame.locator('#checkbox, [role="checkbox"], .checkbox').first
        if await loc.count() == 0 or not await loc.is_visible():
            return False
        if (await loc.get_attribute("aria-checked")) == "true":
            return False
        box = await loc.bounding_box()
        if not box:
            return False
        await human_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, rng)
        return True
    except Exception:
        return False


async def _wait_challenge_or_clear(page, timeout=8.0):
    """Wait for a visible challenge board. Returns the frame, 'clear', or 'none'."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frames = _captcha_frames(page)
        if not frames:
            return "clear"
        for f in frames:
            if await _visible_challenge(f) is not None:
                await _board_ready(f, timeout=max(1.0, deadline - time.monotonic()))
                return f
        await asyncio.sleep(0.25)
    return "none"


def _trim_board(b):
    return {
        "board_type": b.get("board_type"),
        "ok": bool(b.get("ok")),
        "board_ms": b.get("board_ms"),
        "answer_ms": b.get("answer_ms"),
        "error_code": b.get("error_code"),
        "new_board_after_fail": bool(b.get("new_board_after_fail")),
    }


async def solve_captcha(page, rng, max_failed_boards=2):
    """Click the checkbox, then solve boards until pass, or fail after max_failed_boards.

    Runs on the shared browser loop so the web panel can serve live frames.
    """
    import asyncio as _a
    from shortcuts import runtime as _rt
    task = _a.run_coroutine_threadsafe(_solve_captcha(page, rng, max_failed_boards), _rt.loop())
    return task.result()


async def _solve_captcha(page, rng, max_failed_boards=2):
    boards = []
    frame = await _find_hcaptcha_frame(page, timeout=10.0)
    if frame is None:
        return {"status": "missing", "boards": boards, "error_code": "NO_CAPTCHA"}

    await click_captcha_checkbox(page, rng)
    await asyncio.sleep(rng.uniform(0.8, 1.6))

    failed = 0
    while True:
        res = await _wait_challenge_or_clear(page, timeout=8.0)
        if res in ("clear", "none"):
            return {"status": "passed", "boards": boards, "error_code": None}
        frame = res
        t0 = time.monotonic()
        board = await _solve_one_board(page, frame, rng)
        board["board_ms"] = int((time.monotonic() - t0) * 1000)
        boards.append(_trim_board(board))

        if board.get("state") in ("passed", "new_board"):
            if board["state"] == "passed":
                return {"status": "passed", "boards": boards, "error_code": None}
            continue

        failed += 1
        err = board.get("error_code") or "CAPTCHA_FAILED"
        if board.get("state") == "rate_limited":
            return {"status": "failed", "boards": boards, "error_code": "rate-limited"}
        if board.get("state") == "expired":
            # reload the challenge once: expired board is not a wrong pick
            await asyncio.sleep(rng.uniform(0.8, 1.5))
            continue
        if failed >= max_failed_boards:
            return {"status": "failed", "boards": boards, "error_code": err}
