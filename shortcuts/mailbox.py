"""Instant temp mail getter + inbox watcher (Discord-friendly by default).

Providers:
  maildrop (default) - <random>@maildrop.cc, keyless GraphQL inbox, no signup.
                       Reported to deliver Discord verification mail.
  mailtm             - mail.tm API (only domain euploading.com; often blocked
                       by Discord). Set MAIL_PROVIDER=mailtm to use it.

One active mailbox at a time. The run creates one per account; the web panel
creates one with the "New address" button. A background task polls the inbox
every ~1.5 s, keeps messages, and extracts the latest Discord verification link.
"""
import asyncio
import contextlib
import os
import random
import re
import string
import time

import httpx

PROVIDER = os.environ.get("MAIL_PROVIDER", "maildrop").strip().lower()
MAILTM_BASE = os.environ.get("TEMPMAIL_BASE", "https://api.mail.tm").rstrip("/")
MAILDROP_URL = os.environ.get("MAILDROP_GRAPHQL", "https://api.maildrop.cc/graphql")
MAILDROP_DOMAIN = os.environ.get("MAILDROP_DOMAIN", "maildrop.cc")
_LINK_RE = re.compile(r'https?://[^\s"\'<>]+')


def find_discord_link(*blobs):
    for blob in blobs:
        for link in _LINK_RE.findall(str(blob or "")):
            low = link.lower()
            if "discord.com" in low or "discord.gg" in low:
                return link.replace("&amp;", "&")
    return None


def _msg_entry(mid, sender, subject, date, text, html):
    link = find_discord_link(text, html, subject)
    return {
        "id": mid,
        "from": sender or "",
        "subject": subject or "",
        "date": date or "",
        "preview": (text or "").strip()[:400],
        "links": [link] if link else [],
        "ts": time.time(),
    }, link


class MailBox:
    def __init__(self):
        self.provider = None
        self.address = None
        self.local = None
        self.domain = None
        self.password = None          # mail.tm only
        self.token = None             # mail.tm only
        self.messages = []            # newest first
        self.link = None              # latest Discord verification / invite link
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
            "provider": self.provider or PROVIDER,
            "address": self.address,
            "domain": self.domain,
            "link": self.link,
            "error": self.error,
            "watching": bool(self._task is not None and not self._task.done()),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "messages": self.messages[:30],
        }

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
        provider = PROVIDER
        if provider == "mailtm":
            provider, address, domain, password, token = await self._create_mailtm(rng)
        else:
            provider = "maildrop"
            address, domain = await self._create_maildrop(rng)
            password = token = None
        async with self._lock:
            if gen != self._gen:
                raise RuntimeError("TEMPMAIL_SUPERSEDED")
            self.provider = provider
            self.local = address.split("@")[0]
            self.domain = domain
            self.password = password
            self.token = token
            self.address = address
            self._seen = set()
            self.created_at = time.time()
            self.updated_at = self.created_at
        self._task = None
        self._ensure_watch()
        print(f"[mail] new address {address} ({provider})", flush=True)
        return address

    async def _create_mailtm(self, rng):
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{MAILTM_BASE}/domains")
            r.raise_for_status()
            doms = [d for d in r.json().get("hydra:member", []) if d.get("isActive", True)]
            if not doms:
                raise RuntimeError("TEMPMAIL_NO_DOMAIN")
            domain = doms[0]["domain"]
            local = "u" + "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(11))
            address = f"{local}@{domain}"
            password = "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(16))
            r = await c.post(f"{MAILTM_BASE}/accounts", json={"address": address, "password": password})
            r.raise_for_status()
            r = await c.post(f"{MAILTM_BASE}/token", json={"address": address, "password": password})
            r.raise_for_status()
            token = r.json()["token"]
        return "mailtm", address, domain, password, token

    async def _create_maildrop(self, rng):
        local = "u" + "".join(rng.choice(string.ascii_lowercase + string.digits) for _ in range(13))
        address = f"{local}@{MAILDROP_DOMAIN}"
        # maildrop creates an inbox on first mail; one cheap query warms it.
        await self._gql(
            'query($m:String!){ inbox(mailbox:$m){ id } }', {"m": local}
        )
        return address, MAILDROP_DOMAIN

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
        while gen == self._gen:
            try:
                await self.poll()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.5)

    async def poll(self):
        """Fetch new messages; safe to call from the watcher and from wait_link."""
        async with self._lock:
            gen = self._gen
            if not self.address:
                return
            provider = self.provider
            try:
                if provider == "maildrop":
                    await self._poll_maildrop(gen)
                else:
                    await self._poll_mailtm(gen)
                self.updated_at = time.time()
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                raise

    async def _gql(self, query, variables):
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(
                MAILDROP_URL,
                json={"query": query, "variables": variables},
                headers={"Origin": "https://maildrop.cc", "Content-Type": "application/json"},
            )
            r.raise_for_status()
            data = r.json()
        if data.get("errors"):
            raise RuntimeError(f"MAILDROP_ERROR: {str(data['errors'])[:200]}")
        return data.get("data") or {}

    async def _poll_maildrop(self, gen):
        local = self.local
        data = await self._gql(
            'query($m:String!){ inbox(mailbox:$m){ id date headerfrom subject } }', {"m": local}
        )
        for m in data.get("inbox") or []:
            if gen != self._gen:
                return
            mid = m.get("id")
            if not mid or mid in self._seen:
                continue
            self._seen.add(mid)
            full = {}
            with contextlib.suppress(Exception):
                d2 = await self._gql(
                    'query($m:String!,$id:String!){ message(mailbox:$m,id:$id){ id date headerfrom subject data html } }',
                    {"m": local, "id": mid},
                )
                full = d2.get("message") or {}
            entry, link = _msg_entry(
                mid,
                full.get("headerfrom") or m.get("headerfrom"),
                full.get("subject") or m.get("subject"),
                full.get("date") or m.get("date"),
                full.get("data"),
                full.get("html"),
            )
            self.messages.insert(0, entry)
            if link:
                self.link = link

    async def _poll_mailtm(self, gen):
        token = self.token
        if not token:
            return
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{MAILTM_BASE}/messages?page=1", headers={"Authorization": f"Bearer {token}"})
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
                    f"{MAILTM_BASE}/messages/{m['id']}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                full = r2.json() if r2.status_code == 200 else m
                sender = full.get("from") or m.get("from") or {}
                entry, link = _msg_entry(
                    m["id"],
                    sender.get("address") or sender.get("name"),
                    full.get("subject") or m.get("subject"),
                    full.get("createdAt") or m.get("createdAt"),
                    full.get("text"),
                    full.get("html"),
                )
                self.messages.insert(0, entry)
                if link:
                    self.link = link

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
