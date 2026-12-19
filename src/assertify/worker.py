"""`assertify worker`: the program inside one disposable cloud browser machine.

The relay starts the machine with a one-time ticket. The worker:
  1. makes a throwaway vault in memory-backed storage (/dev/shm) with a random key that never leaves
     this process,
  2. dials the relay at /worker with the ticket (no open ports),
  3. opens the user's sealed logins with the fleet private key (ASSERTIFY_WORKER_KEY, a secret of the
     fleet app only) and puts them in the throwaway vault,
  4. runs tool calls in a headless browser exactly like `assertify connect` does,
  5. seals refreshed logins back to the relay after each call,
  6. exits after ASSERTIFY_FLEET_IDLE seconds idle or ASSERTIFY_FLEET_MAX_LIFE seconds in all, wiping the
     vault. The machine is created with auto_destroy, so it is deleted when this process exits.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

import websockets

# Tools that need a screen, the user's own files, or would only change this throwaway copy.
NEEDS_COMPUTER = {
    "start_login": "Logging in needs a visible browser",
    "complete_login": "Logging in needs a visible browser",
    "browser_settings": "Browser settings need a visible browser",
    "handoff": "Handing over to the user needs a visible browser",
    "upload_files": "Uploads read files from the user's own computer",
    "rename_profile": "Renaming changes the saved logins on the user's computer",
    "delete_profile": "Deleting changes the saved logins on the user's computer",
}
CLOUD_NOTE = (
    " This session runs in a disposable cloud browser because the user's computer isn't connected. "
    "Ask the user to start `uvx assertify-mcp connect` on their computer for this step."
)


def _scratch_home() -> str:
    shm = Path("/dev/shm")
    return tempfile.mkdtemp(prefix="assertify-", dir=str(shm) if shm.is_dir() else None)


class Worker:
    def __init__(self, ticket: str, private_key: str, url: str) -> None:
        from .sealed import public_of

        self.ticket = ticket
        self.private_key = private_key
        self.public_key = public_of(private_key)
        self.url = url.rstrip("/")
        self.account = ""
        self.slots: dict[str, str] = {}  # login name -> server slot
        self.seen: dict[str, int] = {}  # login name -> vault file mtime when last sealed
        self.idle = int(os.environ.get("ASSERTIFY_FLEET_IDLE", "600"))
        self.max_life = int(os.environ.get("ASSERTIFY_FLEET_MAX_LIFE", "3600"))
        self.started = time.monotonic()
        self.last = time.monotonic()
        self.busy = 0

    def _file(self, name: str) -> Path:
        from .vault import vault_home

        return vault_home() / "profiles" / f"{name}.enc"

    def unseal_all(self, sealed: list[dict]) -> None:
        from .sealed import SealError, aad, open_
        from .vault import Vault, VaultError

        vault = Vault()
        for item in sealed:
            slot = str(item.get("slot") or "")
            try:
                data = json.loads(open_(self.private_key, base64.b64decode(item["blob"]), aad(self.account, slot)))
                vault.save(data["name"], data["state"], data["meta"])
            except (SealError, VaultError, ValueError, KeyError) as e:
                print(f"Skipped a login that couldn't be opened: {e}", file=sys.stderr, flush=True)
                continue
            self.slots[data["name"]] = slot
            self.seen[data["name"]] = self._file(data["name"]).stat().st_mtime_ns

    def changed(self) -> list[dict]:
        """Seal every login whose throwaway copy changed (refreshed cookies) for the relay to keep."""
        from .sealed import aad, seal
        from .vault import Vault, VaultError

        out = []
        vault = Vault()
        for name, slot in self.slots.items():
            f = self._file(name)
            if not f.exists() or f.stat().st_mtime_ns == self.seen.get(name):
                continue
            try:
                state, meta = vault.load(name)
            except VaultError:
                continue
            self.seen[name] = f.stat().st_mtime_ns
            plain = json.dumps({"name": name, "state": state, "meta": meta}).encode()
            blob = base64.b64encode(seal(self.public_key, plain, aad(self.account, slot))).decode()
            out.append({"type": "sealed", "slot": slot, "blob": blob})
        return out

    async def _call(self, mcp, ws, lock: asyncio.Lock, msg: dict) -> None:
        from mcp.types import CallToolResult, TextContent

        self.busy += 1
        try:
            name = msg.get("name")
            from .server import LOCAL_ONLY

            if name in LOCAL_ONLY:
                result = CallToolResult(
                    content=[TextContent(type="text", text=f"{name} isn't available in a cloud browser.")],
                    is_error=True,
                )
            elif name in NEEDS_COMPUTER:
                text = NEEDS_COMPUTER[name] + "." + CLOUD_NOTE
                result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
            else:
                try:
                    result = await mcp.call_tool(name, msg.get("arguments") or {})
                except Exception as e:
                    text = str(e) or type(e).__name__
                    result = CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
            reply = {
                "id": msg["id"],
                "ok": True,
                "result": result.model_dump(mode="json", by_alias=True, exclude_none=True),
            }
            async with lock:
                await ws.send(json.dumps(reply))
                for frame in self.changed():
                    await ws.send(json.dumps(frame))
        finally:
            self.busy -= 1
            self.last = time.monotonic()

    def expired(self) -> bool:
        now = time.monotonic()
        if now - self.started > self.max_life:
            return True
        return self.busy == 0 and now - self.last > self.idle

    async def run(self) -> int:
        from .connect import MAX_FRAME, _tools
        from .server import manager, mcp

        ws_url = self.url.replace("https://", "wss://").replace("http://", "ws://") + "/worker"
        async with websockets.connect(ws_url, max_size=MAX_FRAME, ping_interval=20) as ws:
            await ws.send(json.dumps({"type": "worker-hello", "ticket": self.ticket, "tools": await _tools(mcp)}))
            self.ticket = ""
            welcome = json.loads(await ws.recv())
            if welcome.get("type") != "welcome":
                print("The relay didn't accept this browser.", file=sys.stderr)
                return 1
            self.account = welcome["account"]
            self.unseal_all(welcome.get("sealed") or [])
            print(f"Cloud browser ready with {len(self.slots)} login(s).", flush=True)
            lock, tasks = asyncio.Lock(), set()
            try:
                while not self.expired():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), 15)
                    except asyncio.TimeoutError:
                        continue
                    msg = json.loads(raw)
                    if msg.get("op") == "call":
                        t = asyncio.create_task(self._call(mcp, ws, lock, msg))
                        tasks.add(t)
                        t.add_done_callback(tasks.discard)
            except websockets.ConnectionClosed:
                return 0
            finally:
                for t in tasks:
                    t.cancel()
                await manager.shutdown()  # saves open sessions into the throwaway vault
                try:
                    async with lock:
                        for frame in self.changed():
                            await ws.send(json.dumps(frame))
                except websockets.ConnectionClosed:
                    pass
        return 0


def run_worker() -> int:
    ticket = os.environ.pop("ASSERTIFY_WORKER_TICKET", "")
    key = os.environ.pop("ASSERTIFY_WORKER_KEY", "")
    url = os.environ.get("ASSERTIFY_CLOUD_URL", "")
    if not (ticket and key and url):
        print("assertify worker is started by the relay; it needs its ticket, key and URL.", file=sys.stderr)
        return 2
    # A throwaway vault: memory-backed folder, random key that exists only in this process.
    home = _scratch_home()
    os.environ["ASSERTIFY_HOME"] = home
    os.environ["ASSERTIFY_PASSPHRASE"] = secrets.token_hex(32)
    os.environ["ASSERTIFY_DOWNLOAD_DIR"] = str(Path(home) / "downloads")
    os.environ.pop("ASSERTIFY_HEADED", None)
    try:
        return asyncio.run(Worker(ticket, key, url).run())
    except (OSError, websockets.InvalidStatus) as e:
        print(f"Couldn't reach the relay: {e}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(home, ignore_errors=True)
