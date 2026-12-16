"""Local HTTP-proxy bridge to an upstream HTTPS proxy.

Railway blocks outbound port 8080, but allows 8443. The proxy provider serves
an TLS proxy on 8443 with a self-signed certificate. Firefox/Playwright cannot
use an HTTPS proxy with a self-signed cert, so this module starts a tiny plain
HTTP proxy on 127.0.0.1 and tunnels every connection to the upstream HTTPS
proxy over TLS (certificate not verified), adding the Proxy-Authorization
header on the first request.
"""
import asyncio
import base64
import contextlib
import ssl
from urllib.parse import unquote, urlparse

_BRIDGE = {"task": None, "port": None, "upstream": None}
_STATS = {"conn": 0, "up_fail": 0}


def _parse(url):
    u = urlparse(url)
    if u.scheme not in ("https", "http") or not u.hostname:
        raise ValueError(f"bad upstream proxy url: {url!r}")
    port = u.port or (443 if u.scheme == "https" else 80)
    user = unquote(u.username or "")
    pw = unquote(u.password or "")
    return u.scheme, u.hostname, port, user, pw


def _rewrite_headers(head, auth_value):
    """Replace/insert Proxy-Authorization in the proxy request head."""
    lines = head.split(b"\r\n")
    out = []
    for i, line in enumerate(lines):
        if i > 0 and line.lower().startswith(b"proxy-authorization:"):
            continue
        if i > 0 and line.lower().startswith(b"proxy-connection:"):
            continue
        out.append(line)
        if i == 0 and auth_value:
            out.append(b"Proxy-Authorization: Basic " + auth_value)
    return b"\r\n".join(out)


_IDLE_S = 90.0


async def _pipe(reader, writer):
    try:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(65536), timeout=_IDLE_S)
            except asyncio.TimeoutError:
                break
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.write_eof()


async def _handle(client_r, client_w, scheme, host, port, auth_value):
    up_r = up_w = None
    try:
        head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=15)
    except Exception:
        with contextlib.suppress(Exception):
            client_w.close()
        return
    first = head.split(b"\r\n", 1)[0][:200]
    _STATS["conn"] += 1
    if not first[:7].upper() == b"CONNECT":
        print(f"[bridge] request {first!r}", flush=True)
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if scheme == "https":
            up_r, up_w = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ctx, server_hostname=host), timeout=20
            )
        else:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=20)
        up_w.write(_rewrite_headers(head, auth_value))
        await up_w.drain()
    except Exception as e:
        _STATS["up_fail"] += 1
        print(f"[bridge] upstream connect failed: {type(e).__name__}: {e}", flush=True)
        with contextlib.suppress(Exception):
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await client_w.drain()
        with contextlib.suppress(Exception):
            client_w.close()
        if up_w is not None:
            with contextlib.suppress(Exception):
                up_w.close()
        return
    await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))
    for w in (client_w, up_w):
        with contextlib.suppress(Exception):
            w.close()


async def ensure_bridge(upstream_url):
    """Start (once) the local bridge. Returns the local http://127.0.0.1:port URL."""
    if _BRIDGE["task"] is not None and _BRIDGE["upstream"] == upstream_url:
        return f"http://127.0.0.1:{_BRIDGE['port']}"
    scheme, host, port, user, pw = _parse(upstream_url)
    auth_value = base64.b64encode(f"{user}:{pw}".encode()).decode().encode() if user else b""

    tasks = set()

    def _client_cb(r, w):
        task = asyncio.get_running_loop().create_task(_handle(r, w, scheme, host, port, auth_value))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    server = await asyncio.start_server(_client_cb, "127.0.0.1", 0)
    _BRIDGE["server"] = server
    _BRIDGE["tasks"] = tasks
    _BRIDGE["port"] = server.sockets[0].getsockname()[1]
    _BRIDGE["upstream"] = upstream_url
    _BRIDGE["task"] = True
    print(f"[bridge] local http://127.0.0.1:{_BRIDGE['port']} -> {scheme}://{host}:{port}", flush=True)
    return f"http://127.0.0.1:{_BRIDGE['port']}"
