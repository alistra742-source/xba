"""Service entry: MODE=preflight | test (default test) | web (panel + test). Optional health port on $PORT.

The web panel always binds to $PORT when it is set. MODE:
  web        -> only the panel; press Start (POST /api/start) to run the test.
  test       -> panel + automatic test run (default).
  preflight  -> exit after the preflight check.
"""
import asyncio
import os
import sys
from contextlib import suppress

from aiohttp import web

from shortcuts import runtime
from shortcuts.web import BOARDS, make_app
from shortcuts.step1 import preflight, run_test


async def main():
    mode = os.environ.get("MODE", "test").strip().lower()
    port_raw = os.environ.get("PORT", "").strip()

    if mode == "preflight":
        ok = await preflight()
        sys.exit(0 if ok else 1)

    if mode not in ("test", "web"):
        print(f"[main] unknown MODE={mode!r} (use preflight, test or web)", flush=True)
        sys.exit(2)

    # bind the shared loop first so the panel and the test share one loop
    runtime.loop()
    runner = None
    if port_raw:
        app = make_app()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(port_raw))
        await site.start()
        BOARDS.start(asyncio.get_running_loop())
        print(f"[web] panel on 0.0.0.0:{port_raw}/ (live: /live)", flush=True)

    try:
        if mode == "web":
            print("[main] MODE=web: panel only; start a run from the panel or POST /api/start", flush=True)
            await asyncio.Event().wait()
        else:
            task = run_test()
            while not task.done():
                try:
                    await asyncio.wrap_future(task)
                except asyncio.CancelledError:
                    raise
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        BOARDS._stop = True
        if runner is not None:
            with suppress(Exception):
                await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
