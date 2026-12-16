"""Instant temp mail (mail.tm API) + inbox watcher.

One active mailbox at a time. The run creates one per account; the web panel
can also create one with the "New address" button. A background task polls the
inbox every ~1.5 s so messages and the Discord verification link are ready as
soon as they arrive.
"""
import asyncio
import contextlib
import os
import random
import re
import string
import time

import httpx

BASE = os.environ.get("TEMPMAIL_BASE", "https://api.mail.tm").rstrip("/")
_LINK_RE = re.compile(r'https?://[^\s"\'<>]+')


def find_discord_link(*blobs):
    for blob in blobs:
        for link in _LINK_RE.findall(str(blob or "")):
            low = link.lower()
            if "discord.com" in low or "discord.gg" in low:
                return link.replace("&amp;", "&")
    return None


class MailBox:
    def __init__(self):
        self.address = None
        self.password = None
        self.token = None
        self.domain = None
        self.messages = []          # newest first
        self.link = None            # latest Discord verification / invite link
        self.error = None
        self.created_at = None
        self.updated_at = None
        self._seen = set()
        self._task = None
        self._gen = 0
        self._lock = asyncio.Lock()

    # ---- snapshot for the HTTP API ----
    def snapshot(self):
        return {
            "address": self.address,
            "domain": self.domain,
            "link": self.link,
            "error": self.error,
            "watching": bool(self._task is not None and not self._task.done()),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "messages": self.messages[:30],
        }

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    # ---- instant address ----
    async def create(self, rng=None):
        rng = rng or random
        gen = self._gen + 1
        self._gen = gen
        async with self._lock:
            self.address = None
            self.token = None
            self.messages = []
            self.link = None
            self.error = None
        async with httpx.AsyncClient(timeout=15) as c:
            domain = self.domain
            if not domain:
                r = await c.get(f"{BASE}/domains")
                r.raise_for_status()
                doms = [d for d in r.json().get("hydra:member", []) if d.get("isActive", True)]
                if not doms:
                    raise RuntimeError("TEMPMAIL_NO_DOMAIN")
                domain = doms[0]["domain"]
                self.domain = domain
            local = "u" + "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(11))
            address = f"{local}@{domain}"
            password = "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(16))
            r = await c.post(f"{BASE}/accounts", json={"address": address, "password": password})
            r.raise_for_status()
            r = await c.post(f"{BASE}/token", json={"address": address, "password": password})
            r.raise_for_status()
            token = r.json()["token"]
        async with self._lock:
            if gen != self._gen:
                raise RuntimeError("TEMPMAIL_SUPERSEDED")
            self.password = password
            self.token = token
            self.address = address
            self._seen = set()
            self.created_at = time.time()
            self.updated_at = self.created_at
        self._task = None
        self._ensure_watch()
        print(f"[mail] new address {address}", flush=True)
        return address

    # ---- inbox watcher ----
    def _ensure_watch(self):
        if self._task is None or self._task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._task = loop.create_task(self._watch())

    async def _watch(self):
        gen = self._gen
        while gen == self._gen and self.token:
            try:
                await self.poll()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.5)

    async def poll(self):
        """Fetch new messages; safe to call from the watcher and from wait_link."""
        async with self._lock:
            token = self.token
            gen = self._gen
            if not token:
                return
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.get(f"{BASE}/messages?page=1", headers={"Authorization": f"Bearer {token}"})
                    r.raise_for_status()
                    items = r.json().get("hydra:member", [])
                    fresh = []
                    for m in items:
                        mid = m.get("id")
                        if not mid or mid in self._seen:
                            continue
                        self._seen.add(mid)
                        fresh.append(m)
                    for m in fresh:
                        if gen != self._gen:
                            return
                        r2 = await c.get(
                            f"{BASE}/messages/{m['id']}",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        full = r2.json() if r2.status_code == 200 else m
                        sender = full.get("from") or m.get("from") or {}
                        text = full.get("text") or ""
                        html = full.get("html") or ""
                        blob = " ".join(
                            [str(full.get("subject") or ""), str(sender.get("address") or ""),
                             str(sender.get("name") or ""), str(text), str(html)]
                        )
                        entry = {
                            "id": m["id"],
                            "from": sender.get("address") or sender.get("name") or "",
                            "subject": full.get("subject") or m.get("subject") or "",
                            "date": full.get("createdAt") or m.get("createdAt") or "",
                            "preview": text.strip()[:400],
                            "links": find_discord_link(text, html) and
                                     [find_discord_link(text, html)] or [],
                            "ts": time.time(),
                        }
                        self.messages.insert(0, entry)
                        link = find_discord_link(text, html, full.get("subject"))
                        if link:
                            self.link = link
                self.updated_at = time.time()
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                raise

    # ---- used by the signup run ----
    async def wait_link(self, timeout=120.0, poll=1.0):
        deadline = time.monotonic() + timeout
        gen = self._gen
        while time.monotonic() < deadline:
            if gen != self._gen:
                return None
            if self.link:
                return self.link
            with contextlib.suppress(Exception):
                await self.poll()
            if self.link:
                return self.link
            await asyncio.sleep(poll)
        return self.link


MAILBOX = MailBox()


async def new_address(rng=None):
    return await MAILBOX.create(rng)
