"""Service entry: MODE=preflight | test (default test). Optional tiny health server on $PORT."""
import asyncio
import contextlib
import os
import sys

from shortcuts.step1 import preflight, run_test


async def _health_server(port):
    async def handle(reader, writer):
        with contextlib.suppress(Exception):
            await reader.read(2048)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n\r\nOK"
            )
            await writer.drain()
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    return await asyncio.start_server(handle, "0.0.0.0", port)


async def main():
    mode = os.environ.get("MODE", "test").strip().lower()
    port_raw = os.environ.get("PORT", "").strip()
    server = None
    if port_raw:
        with contextlib.suppress(Exception):
            server = await _health_server(int(port_raw))
            print(f"[health] listening on 0.0.0.0:{port_raw}", flush=True)
    try:
        if mode == "preflight":
            ok = await preflight()
            sys.exit(0 if ok else 1)
        elif mode == "test":
            ok = await preflight()
            if not ok:
                print("[main] preflight failed; not starting test.", flush=True)
                sys.exit(1)
            await run_test()
        else:
            print(f"[main] unknown MODE={mode!r} (use preflight or test)", flush=True)
            sys.exit(2)
    finally:
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
