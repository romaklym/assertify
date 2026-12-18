"""Disposable cloud browsers: start one short-lived machine per account when no computer is connected.

The relay (cloud.py) calls `Fleet.ensure(account)` when a tool call arrives and the user's own computer
isn't connected but they have pushed sealed logins. The fleet starts a fresh machine with a one-time
ticket; the machine runs `assertify worker`, dials back to the relay, opens the sealed logins in memory
and runs the tool calls. When it has been idle for a while (or hits its maximum lifetime) it seals any
refreshed logins back to the relay and exits, and the machine is destroyed. Nothing is kept on it.

Launchers:
  fly    - Fly.io Machines (each is a Firecracker microVM). Needs ASSERTIFY_FLEET_APP, ASSERTIFY_FLEET_IMAGE
           and FLY_API_TOKEN (a deploy token for the fleet app only).
  local  - a subprocess on the relay's own host; for development and tests.

Settings (environment of the relay):
  ASSERTIFY_FLEET            fly | local | off (default off)
  ASSERTIFY_WORKER_PUBKEY    the fleet public key (`assertify fleet-keygen`); the private half is set only
                             on the fleet machines, never on the relay
  ASSERTIFY_FLEET_IDLE       seconds a browser may sit idle before it shuts down (default 600)
  ASSERTIFY_FLEET_MAX_LIFE   hard cap on a browser's lifetime in seconds (default 3600)
  ASSERTIFY_FLEET_REGION     Fly region for new machines (default: the relay's own, else iad)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

BOOT_TIMEOUT = 90  # pulling the image and starting Chromium on a cold machine
TICKET_TTL = 120


class FleetError(Exception):
    pass


def enabled() -> bool:
    return os.environ.get("ASSERTIFY_FLEET", "off").lower() in ("fly", "local") and bool(public_key())


def public_key() -> str:
    return os.environ.get("ASSERTIFY_WORKER_PUBKEY", "").strip()


def idle_seconds() -> int:
    return int(os.environ.get("ASSERTIFY_FLEET_IDLE", "600"))


def max_life() -> int:
    return int(os.environ.get("ASSERTIFY_FLEET_MAX_LIFE", "3600"))


# ---------- launchers ----------


class Launcher:
    async def start(self, env: dict[str, str]) -> Any:
        raise NotImplementedError

    async def stop(self, handle: Any) -> None:
        raise NotImplementedError


class LocalLauncher(Launcher):
    """Runs `assertify worker` as a subprocess. Gives the child the fleet private key from
    ASSERTIFY_WORKER_KEY in this process's environment (only ever set in development)."""

    async def start(self, env: dict[str, str]) -> subprocess.Popen:
        child = {k: v for k, v in os.environ.items() if not k.startswith(("ASSERTIFY_FLEET", "FLY_"))}
        child.pop("ASSERTIFY_PASSPHRASE", None)
        child.pop("ASSERTIFY_HOME", None)
        child.update(env)
        return subprocess.Popen([sys.executable, "-m", "assertify.cli", "worker"], env=child)

    async def stop(self, handle: subprocess.Popen) -> None:
        if handle.poll() is None:
            handle.terminate()
            try:
                await asyncio.to_thread(handle.wait, 20)
            except subprocess.TimeoutExpired:
                handle.kill()


class FlyLauncher(Launcher):
    """One Fly Machine per browser: auto-destroyed when the worker exits, never restarted."""

    API = "https://api.machines.dev/v1"

    def __init__(self) -> None:
        self.app = os.environ.get("ASSERTIFY_FLEET_APP", "")
        self.image = os.environ.get("ASSERTIFY_FLEET_IMAGE", f"registry.fly.io/{self.app}:latest")
        self.token = os.environ.get("FLY_API_TOKEN", "")
        self.region = os.environ.get("ASSERTIFY_FLEET_REGION") or os.environ.get("FLY_REGION") or "iad"
        if not (self.app and self.token):
            raise FleetError("ASSERTIFY_FLEET=fly needs ASSERTIFY_FLEET_APP and FLY_API_TOKEN.")

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"{self.API}/apps/{self.app}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise FleetError(f"Fly Machines API answered {e.code} for {method} {path}") from None

    def config(self, env: dict[str, str]) -> dict:
        return {
            "region": self.region,
            "skip_service_registration": True,  # no inbound traffic: the worker only dials out
            "config": {
                "image": self.image,
                "env": env,
                "auto_destroy": True,
                "restart": {"policy": "no"},
                "guest": {"cpu_kind": "shared", "cpus": 2, "memory_mb": 2048},
                "metadata": {"assertify": "browser"},  # no user details in machine metadata
            },
        }

    async def start(self, env: dict[str, str]) -> str:
        data = await asyncio.to_thread(self._call, "POST", "/machines", self.config(env))
        return data["id"]

    async def stop(self, machine_id: str) -> None:
        try:
            await asyncio.to_thread(self._call, "DELETE", f"/machines/{machine_id}?force=true")
        except FleetError:
            pass  # already gone


def launcher() -> Launcher:
    kind = os.environ.get("ASSERTIFY_FLEET", "off").lower()
    if kind == "fly":
        return FlyLauncher()
    if kind == "local":
        return LocalLauncher()
    raise FleetError("Disposable cloud browsers are turned off on this server.")


# ---------- the relay's view of running browsers ----------


@dataclass
class Booting:
    account: str
    handle: Any = None
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    started: float = field(default_factory=time.time)


class Fleet:
    """Tracks at most one disposable browser per account and the one-time tickets they boot with."""

    def __init__(self, base_url: str, launch: Launcher | None = None) -> None:
        self.base = base_url.rstrip("/")
        self._launcher = launch
        self.tickets: dict[str, tuple[str, float]] = {}  # sha256(ticket) -> (account, expires)
        self.booting: dict[str, Booting] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.reaper: asyncio.Task | None = None

    @property
    def launch(self) -> Launcher:
        if self._launcher is None:
            self._launcher = launcher()
        return self._launcher

    def claim(self, ticket: str) -> str | None:
        """The account a worker's ticket was issued for; each ticket works once."""
        h = hashlib.sha256(ticket.encode()).hexdigest()
        account, expires = self.tickets.pop(h, (None, 0.0))
        return account if account and expires >= time.time() else None

    async def ensure(self, account: str, is_up) -> None:
        """Start a browser for this account unless one is up; wait until it has dialed back."""
        lock = self.locks.setdefault(account, asyncio.Lock())
        async with lock:
            if is_up():
                return
            boot = self.booting.get(account)
            if boot is None:
                ticket = secrets.token_urlsafe(32)
                self.tickets[hashlib.sha256(ticket.encode()).hexdigest()] = (account, time.time() + TICKET_TTL)
                boot = Booting(account)
                self.booting[account] = boot
                env = {
                    "ASSERTIFY_CLOUD_URL": self.base,
                    "ASSERTIFY_WORKER_TICKET": ticket,
                    "ASSERTIFY_FLEET_IDLE": str(idle_seconds()),
                    "ASSERTIFY_FLEET_MAX_LIFE": str(max_life()),
                }
                try:
                    boot.handle = await self.launch.start(env)
                except Exception:
                    self.booting.pop(account, None)
                    raise
                self._start_reaper()
        try:
            await asyncio.wait_for(boot.connected.wait(), BOOT_TIMEOUT)
        except asyncio.TimeoutError:
            await self.discard(account)
            raise FleetError("The cloud browser didn't start in time. Try again in a minute.") from None

    def connected(self, account: str) -> None:
        boot = self.booting.get(account)
        if boot:
            boot.connected.set()

    async def discard(self, account: str) -> None:
        boot = self.booting.pop(account, None)
        if boot and boot.handle is not None:
            await self.launch.stop(boot.handle)

    def _start_reaper(self) -> None:
        if self.reaper is None or self.reaper.done():
            self.reaper = asyncio.get_running_loop().create_task(self._reap())

    async def _reap(self) -> None:
        """Backstop for a worker that hangs: destroy any machine past its maximum lifetime."""
        while self.booting:
            await asyncio.sleep(30)
            limit = max_life() + 120
            for account, boot in list(self.booting.items()):
                if time.time() - boot.started > limit:
                    await self.discard(account)
            now = time.time()
            self.tickets = {h: v for h, v in self.tickets.items() if v[1] >= now}
