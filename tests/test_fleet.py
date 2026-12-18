"""Disposable cloud browsers: sealing, the relay's storage, and routing calls to a worker when the
user's computer is offline."""

import asyncio
import base64
import json
import sqlite3
import threading

import httpx2
import pytest
import websockets
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_cloud import _sign_in, assert_ok, server  # noqa: F401  (fixture)
from test_e2e import COOKIE, _ref, _text, site  # noqa: F401  (fixture)

from assertify import connect, fleet, sealed
from assertify.vault import Vault

PRIV, PUB = sealed.keygen()


@pytest.fixture(autouse=True)
def fleet_env(monkeypatch):
    monkeypatch.setenv("ASSERTIFY_WORKER_PUBKEY", PUB)
    monkeypatch.setenv("ASSERTIFY_FLEET", "local")


def test_seal_round_trip_and_binding():
    blob = sealed.seal(PUB, b"cookies", sealed.aad("d_1", "a" * 32))
    assert sealed.open_(PRIV, blob, sealed.aad("d_1", "a" * 32)) == b"cookies"
    with pytest.raises(sealed.SealError):  # moved to another account
        sealed.open_(PRIV, blob, sealed.aad("d_2", "a" * 32))
    with pytest.raises(sealed.SealError):  # someone else's key
        sealed.open_(sealed.keygen()[0], blob, sealed.aad("d_1", "a" * 32))
    assert sealed.public_of(PRIV) == PUB
    assert len(sealed.fingerprint(PUB)) == 24


def _db(tmp_path):
    return sqlite3.connect(tmp_path / "cloud.db")


def test_push_stores_only_sealed_blobs(server, tmp_path):  # noqa: F811
    _sign_in(server, lambda code, _req: assert_ok(connect.link(code, yes=True)))
    # A long secret: a two-byte value like "ok" can turn up in random ciphertext by chance.
    secret = {**COOKIE, "value": "secret-session-value-0123456789"}
    Vault().save("me@example.com", {"cookies": [secret], "origins": []}, {"start_url": "https://example.com/"})

    assert connect.cloud_push(["me@example.com"]) == 0
    rows = _db(tmp_path).execute("SELECT device_id, slot, blob FROM sealed").fetchall()
    assert len(rows) == 1
    did, slot, blob = rows[0]
    assert slot == connect.slot_of("me@example.com") and "example" not in slot
    assert b"me@example.com" not in blob and secret["value"].encode() not in blob
    data = json.loads(sealed.open_(PRIV, blob, sealed.aad(did, slot)))
    assert data["name"] == "me@example.com" and data["state"]["cookies"][0]["value"] == secret["value"]

    assert connect.cloud_push(["me@example.com"]) == 0  # pushing again replaces, not duplicates
    assert _db(tmp_path).execute("SELECT COUNT(*) FROM sealed").fetchone()[0] == 1
    assert connect.cloud_list() == 0

    assert connect.cloud_forget(["me@example.com"]) == 0
    assert _db(tmp_path).execute("SELECT COUNT(*) FROM sealed").fetchone()[0] == 0


def test_changed_fleet_key_is_refused(server, monkeypatch):  # noqa: F811
    _sign_in(server, lambda code, _req: assert_ok(connect.link(code, yes=True)))
    Vault().save("site", {"cookies": [], "origins": []}, {})
    assert connect.cloud_push(["site"]) == 0
    monkeypatch.setenv("ASSERTIFY_WORKER_PUBKEY", sealed.keygen()[1])
    assert connect.cloud_push(["site"]) == 1  # pinned key changed
    assert connect.cloud_push(["site"], trust_new=True) == 0


def test_garbage_is_not_stored(server):  # noqa: F811
    _sign_in(server, lambda code, _req: assert_ok(connect.link(code, yes=True)))
    dev = connect.load_device()
    bad = [
        {"slot": "nope", "blob": base64.b64encode(b"AS2" + b"x" * 80).decode()},
        {"slot": "a" * 32, "blob": base64.b64encode(b"plain cookies").decode()},
    ]
    for body in bad:
        status, _ = connect._http("PUT", "/device/sealed", body, dev=dev)
        assert status == 400


class FakeLauncher(fleet.Launcher):
    """Starts a worker that speaks the protocol without a browser."""

    def __init__(self):
        self.started, self.stopped, self.seen = [], [], []

    async def start(self, env):
        self.started.append(env)
        threading.Thread(target=lambda: asyncio.run(self.worker(env)), daemon=True).start()
        return len(self.started)

    async def stop(self, handle):
        self.stopped.append(handle)

    async def worker(self, env):
        url = env["ASSERTIFY_CLOUD_URL"].replace("http", "ws") + "/worker"
        async with websockets.connect(url) as ws:
            tools = [{"name": "list_profiles", "inputSchema": {"type": "object"}}]
            await ws.send(
                json.dumps({"type": "worker-hello", "ticket": env["ASSERTIFY_WORKER_TICKET"], "tools": tools})
            )
            welcome = json.loads(await ws.recv())
            for item in welcome["sealed"]:
                data = sealed.open_(PRIV, base64.b64decode(item["blob"]), sealed.aad(welcome["account"], item["slot"]))
                self.seen.append(json.loads(data)["name"])
            msg = json.loads(await ws.recv())
            rows = [{"name": n, "where": "cloud"} for n in self.seen]
            result = {"content": [{"type": "text", "text": json.dumps(rows)}], "structuredContent": {"result": rows}}
            await ws.send(json.dumps({"id": msg["id"], "ok": True, "result": result}))
            await ws.close()


def test_offline_computer_gets_a_cloud_browser(server, monkeypatch):  # noqa: F811
    tokens = _sign_in(server, lambda code, _req: assert_ok(connect.link(code, yes=True)))
    fake = FakeLauncher()
    monkeypatch.setattr(fleet, "launcher", lambda: fake)

    async def call():
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {tokens['access_token']}"}, timeout=60) as h,
            streamable_http_client(f"{server}/mcp", http_client=h) as (r, w),
            ClientSession(r, w) as s,
        ):
            await s.initialize()
            return await s.call_tool("list_profiles", {})

    res = asyncio.run(call())  # nothing sealed yet: plain offline message, no machine started
    assert res.is_error and "cloud-push" in _text(res) and not fake.started

    Vault().save("me@example.com", {"cookies": [], "origins": []}, {})
    assert connect.cloud_push(["me@example.com"]) == 0
    res = asyncio.run(call())
    assert not res.is_error and json.loads(_text(res)) == [{"name": "me@example.com", "where": "cloud"}]
    assert len(fake.started) == 1 and "ASSERTIFY_WORKER_KEY" not in fake.started[0]

    # a ticket works once
    async def reuse():
        url = server.replace("http", "ws") + "/worker"
        async with websockets.connect(url) as ws:
            ticket = fake.started[0]["ASSERTIFY_WORKER_TICKET"]
            await ws.send(json.dumps({"type": "worker-hello", "ticket": ticket, "tools": []}))
            with pytest.raises(websockets.ConnectionClosed) as e:
                await ws.recv()
            assert e.value.rcvd.code == 4401

    asyncio.run(reuse())


def test_cloud_browser_end_to_end(server, site, monkeypatch):  # noqa: F811
    """The real worker as a subprocess: opens the sealed login and drives a real headless browser."""
    monkeypatch.setenv("ASSERTIFY_WORKER_KEY", PRIV)  # LocalLauncher passes it to the child
    monkeypatch.setenv("ASSERTIFY_FLEET_IDLE", "20")
    tokens = _sign_in(server, lambda code, _req: assert_ok(connect.link(code, yes=True)))
    Vault().save(
        "demo", {"cookies": [COOKIE], "origins": []}, {"start_url": site + "inbox", "allowed_domains": ["127.0.0.1"]}
    )
    assert connect.cloud_push(["demo"]) == 0
    Vault().delete("demo")  # the worker must use the sealed copy, not this computer's vault

    async def go():
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {tokens['access_token']}"}, timeout=120) as h,
            streamable_http_client(f"{server}/mcp", http_client=h) as (r, w),
            ClientSession(r, w) as s,
        ):
            await s.initialize()
            assert "demo" in _text(await s.call_tool("list_profiles", {}))
            snap = _text(await s.call_tool("open_session", {"profile": "demo"}))
            assert "Title: Inbox" in snap, snap
            sid = snap.split("session_id: ")[1].split()[0]
            await s.call_tool("type_text", {"session_id": sid, "ref": _ref(snap, "Search"), "text": "invoices"})
            await s.call_tool("click", {"session_id": sid, "ref": _ref(snap, 'button "Go"')})
            assert "Searched: invoices" in _text(await s.call_tool("read_text", {"session_id": sid}))
            login = await s.call_tool("start_login", {"url": site})
            assert login.is_error and "disposable cloud browser" in _text(login)
            await s.call_tool("close_session", {"session_id": sid})

    asyncio.run(asyncio.wait_for(go(), 180))


def test_cloud_setup_on_your_own_fly_account(server, monkeypatch, capsys):  # noqa: F811
    """`assertify cloud-setup` with flyctl faked: what it runs, where each secret goes, and that this
    computer ends up pointed at the new relay with its logins sealed for it."""
    from assertify import selfhost

    calls = []

    def fake_run(self, *args, stdin=None, cwd=None, capture=True):
        calls.append((args, stdin, cwd))
        if args[0] == "deploy":
            assert (selfhost.Path(cwd) / args[args.index("-c") + 1]).exists()
        return "FlyV1 scoped-token" if args[:2] == ("tokens", "create") else ""

    monkeypatch.setattr(selfhost.Fly, "run", fake_run)
    monkeypatch.setattr(selfhost, "find_flyctl", lambda: "fly")
    monkeypatch.setattr(selfhost, "relay_url", lambda app: server)  # the local relay stands in for Fly
    monkeypatch.setattr(selfhost, "wait_healthy", lambda url: None)
    monkeypatch.setattr(sealed, "keygen", lambda: (PRIV, PUB))
    monkeypatch.delenv("ASSERTIFY_CLOUD_URL")
    Vault().save("me@example.com", {"cookies": [COOKIE], "origins": []}, {})

    assert selfhost.setup(yes=True) == 0

    cfg = selfhost.load_config()
    relay, browsers = cfg["relay_app"], cfg["browsers_app"]
    assert browsers == relay + "-browsers" and connect.cloud_url() == server
    secrets_for = {c[0][3]: c[1] for c in calls if c[0][:2] == ("secrets", "import")}
    assert secrets_for[browsers] == f"ASSERTIFY_WORKER_KEY={PRIV}\n"
    assert PRIV not in secrets_for[relay] and f"ASSERTIFY_WORKER_PUBKEY={PUB}" in secrets_for[relay]
    assert "FLY_API_TOKEN=FlyV1 scoped-token" in secrets_for[relay]
    assert all(PRIV not in " ".join(c[0]) for c in calls)  # never on a command line
    assert ("tokens", "create", "deploy", "-a", browsers) == calls[[c[0][0] for c in calls].index("tokens")][0][:5]
    assert connect.cloud_list() == 0 and "me@example.com" in capsys.readouterr().out

    monkeypatch.setattr(selfhost.Fly, "run", fake_run)
    calls.clear()
    assert selfhost.teardown(yes=True) == 0
    assert {c[0][2] for c in calls} == {relay, browsers} and not selfhost.load_config()


def test_setup_outside_a_checkout_installs_the_released_package(monkeypatch):
    from assertify import __version__, selfhost

    monkeypatch.setattr(selfhost, "_source_checkout", lambda: None)
    ctx = selfhost.build_context("assertify-abc123", "assertify-abc123-browsers", "ams", "https://x.fly.dev")
    try:
        assert f"assertify-mcp=={__version__}" in (ctx / "worker.Dockerfile").read_text()
        assert 'ASSERTIFY_CLOUD_URL = "https://x.fly.dev"' in (ctx / "relay.toml").read_text()
        assert 'app = "assertify-abc123-browsers"' in (ctx / "worker.toml").read_text()
    finally:
        selfhost.shutil.rmtree(ctx)


def test_cloud_setup_explains_billing_and_resumes(monkeypatch):
    """Fly refuses to create apps until the account has a card: say so plainly, keep the chosen names,
    and on the next run skip whatever already exists instead of clashing with it."""
    from assertify import selfhost

    made: set[str] = set()
    calls = []

    def fake_run(self, *args, stdin=None, cwd=None, capture=True):
        calls.append(args)
        if args[:2] == ("apps", "list"):
            return json.dumps([{"Name": a} for a in sorted(made)])
        if args[:2] == ("volumes", "list"):
            return "[]"
        if args[:2] == ("apps", "create"):
            if billing:
                raise selfhost.SetupError(selfhost.BILLING_FIX.format(me="assertify"))
            made.add(args[2])
        if args[:1] == ("deploy",) and "--build-only" not in args:
            raise selfhost.SetupError("stop here")  # end the run after the apps exist
        return "FlyV1 t" if args[:2] == ("tokens", "create") else ""

    monkeypatch.setattr(selfhost.Fly, "run", fake_run)
    monkeypatch.setattr(selfhost, "find_flyctl", lambda: "fly")

    billing = True
    with pytest.raises(selfhost.SetupError, match="payment card"):
        selfhost.setup(yes=True)
    first = selfhost.load_config()
    assert first["relay_app"] and not first.get("done") and not made
    assert connect.cloud_url() != first["url"]  # not pointed at a relay that doesn't exist

    billing = False
    with pytest.raises(selfhost.SetupError, match="stop here"):
        selfhost.setup(yes=True)
    assert made == {first["relay_app"], first["browsers_app"]}  # same names, no clash

    calls.clear()
    with pytest.raises(selfhost.SetupError, match="stop here"):
        selfhost.setup(yes=True)
    assert not [c for c in calls if c[:2] == ("apps", "create")]  # nothing created twice


def test_billing_error_from_flyctl_reads_plainly(monkeypatch):
    from assertify import selfhost

    class Done:
        returncode, stdout = 1, ""
        stderr = "Error: trial has ended, please add a credit card by visiting https://fly.io/trial"

    seen = {}

    def fake(cmd, **kw):
        seen.update(kw["env"])
        return Done()

    monkeypatch.setattr(selfhost.subprocess, "run", fake)
    with pytest.raises(selfhost.SetupError) as e:
        selfhost.Fly("fly").run("apps", "create", "x")
    assert (
        "https://fly.io/trial" in str(e.value)
        and "cloud-setup` again" in str(e.value)
        and seen["FLY_NO_UPDATE_CHECK"] == "1"
    )


def test_hints_name_the_command_that_launched_this_tool(monkeypatch, tmp_path):
    import importlib.metadata as md

    from assertify import selfhost

    class Dist:
        def read_text(self, name):
            return json.dumps(
                {
                    "url": "https://github.com/romaklym/assertify",
                    "vcs_info": {"vcs": "git", "requested_revision": "cloud-browsers"},
                }
            )

    monkeypatch.setattr(md, "distribution", lambda name: Dist())
    monkeypatch.setattr(selfhost.sys, "prefix", "/Users/x/.cache/uv/archive-v0/abc")
    assert selfhost.own_command() == "uvx --from git+https://github.com/romaklym/assertify@cloud-browsers assertify"

    monkeypatch.setattr(md, "distribution", lambda name: (_ for _ in ()).throw(md.PackageNotFoundError()))
    assert selfhost.own_command() == "uvx assertify-mcp"

    # an `assertify` on PATH that is some other program: hints fall back to this Python, with a warning
    other = tmp_path / "assertify"
    other.write_text('#!/bin/bash\nexec "$HOME/.assertify/runner/assertify-runner" "$@"\n')
    other.chmod(0o755)
    monkeypatch.setattr(selfhost.sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(selfhost.shutil, "which", lambda name: str(other) if name == "assertify" else None)
    monkeypatch.chdir(tmp_path)
    assert selfhost.own_command().endswith("-m assertify.cli")
    assert "uv tool install --force assertify-mcp" in selfhost.path_conflict()


def test_agent_can_set_up_the_cloud_step_by_step(monkeypatch, tmp_path):
    """The cloud_setup tool: each step says what to do next, nothing paid starts without confirm=true,
    and it's never offered to relayed apps or cloud browsers."""
    from assertify import selfhost
    from assertify import server as local_server

    monkeypatch.setenv("ASSERTIFY_HOME", str(tmp_path))
    monkeypatch.setattr(selfhost, "find_flyctl", lambda: None)
    assert "action='install_fly', confirm=true" in selfhost.agent_step("check")
    assert "user's yes" in selfhost.agent_step("install_fly")  # no confirm: nothing installed

    signed_in = {"v": False}

    def fake_run(self, *args, stdin=None, cwd=None, capture=True):
        if args[:2] == ("auth", "whoami"):
            if not signed_in["v"]:
                raise selfhost.SetupError("not signed in")
            return "me@example.com\n"
        return ""

    monkeypatch.setattr(selfhost, "find_flyctl", lambda: "fly")
    monkeypatch.setattr(selfhost.Fly, "run", fake_run)
    assert "action='sign_in'" in selfhost.agent_step("check")
    signed_in["v"] = True
    check = selfhost.agent_step("check")
    assert "me@example.com" in check and selfhost.COST in check

    spawned = []
    monkeypatch.setattr(selfhost, "_spawn", spawned.append)
    assert "yes" in selfhost.agent_step("start") and not spawned  # costs money: needs confirm
    assert "Started" in selfhost.agent_step("start", confirm=True, region="ams")
    assert spawned == [["cloud-setup", "--yes", "--region", "ams", "--no-push"]]

    selfhost.save_config(
        {"url": "https://assertify-abc123.fly.dev", "relay_app": "a", "browsers_app": "b", "done": True}
    )
    done = selfhost.agent_step("status")
    assert "claude mcp add -s user --transport http assertify-cloud https://assertify-abc123.fly.dev/mcp" in done
    assert "link CODE" in done
    assert "Get the user's yes" in selfhost.agent_step("teardown")

    names = {t["name"] for t in asyncio.run(connect._tools(local_server.mcp))}
    assert "cloud_setup" not in names and "open_session" in names
    assert "cloud_setup" in {t.name for t in asyncio.run(local_server.mcp.list_tools())}
