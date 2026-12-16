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
    try:
        ok = await page.evaluate("""() => {
            const s = document.scrollingElement;
            return !!s && s.scrollHeight > innerHeight + 250 &&
                   (!document.activeElement || document.activeElement === document.body);
        }""")
    except Exception:
        return
    if not ok or rng.random() > 0.18:
        return
    dy = rng.uniform(40, 110) * rng.choice((1, -1))
    try:
        room = await page.evaluate("""dy => {
            const s = document.scrollingElement, y = scrollY;
            return dy > 0 ? y + dy <= s.scrollHeight - innerHeight : y + dy >= 0;
        }""", dy)
    except Exception:
        return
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
        try:
            await page.mouse.move(*st["xy"])
        except Exception:
            await asyncio.sleep(0.1)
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
            try:
                await page.mouse.move(nx, ny)   # myuri shapes this stroke
                x, y = nx, ny
            except Exception:
                await asyncio.sleep(0.1)       # page navigating; skip this point
                continue
            st["xy"] = (x, y)
            if rng.random() < 0.10:
                await _nap(rng.uniform(0.10, 0.5), wait_until)
        if rng.random() < 0.35:
            await _nap(_rest_s(rng), wait_until)
