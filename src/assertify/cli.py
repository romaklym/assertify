"""Command line: `assertify serve | login | list | delete`."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading

from .vault import Vault, VaultError


async def _login(profile: str | None, url: str, domains: list[str], read_only: bool) -> None:
    from .browser import BrowserManager

    m = BrowserManager()
    try:
        await m.start_login(profile, url, domains, read_only=read_only)
        profile = next(iter(m.logins))
        print(f"A browser window is open at {url}. Log in there (including any 2FA).")
        print("When you're done, close the browser window or press Enter here.")
        closed = asyncio.create_task(m.logins[profile].done.wait())
        enter = asyncio.create_task(_wait_for_enter())
        await asyncio.wait({closed, enter}, return_when=asyncio.FIRST_COMPLETED)
        enter.cancel()
        print(await m.wait_login(profile) if closed.done() else await m.complete_login(profile))
    finally:
        await m.shutdown()


async def _wait_for_enter() -> None:
    """Wait for Enter while still letting a closed window end the command."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def done() -> None:
        if not fut.done():
            fut.set_result(None)

    try:
        loop.add_reader(sys.stdin, lambda: (sys.stdin.readline(), done()))
    except (NotImplementedError, ValueError, OSError):
        # Windows has no add_reader: read in a daemon thread, which can't keep the process alive.
        def read() -> None:
            try:
                sys.stdin.readline()
            except Exception:
                return
            loop.call_soon_threadsafe(done)

        threading.Thread(target=read, daemon=True).start()
        return await fut
    try:
        await fut
    finally:
        loop.remove_reader(sys.stdin)


def main() -> None:
    p = argparse.ArgumentParser(prog="assertify")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="One-time setup: install the browser, check encryption, show how to connect")
    sub.add_parser("serve", help="Run the MCP server over stdio (default)")
    lg = sub.add_parser("login", help="Log in to a site in a visible browser and save the session")
    lg.add_argument("args", nargs="+", metavar="[name] url", help="Name is optional: defaults to the account's email")
    lg.add_argument("--domain", action="append", default=[], help="Allowed domain (repeatable)")
    lg.add_argument(
        "--read-only", action="store_true", help="Agents may browse and read, but never type, submit, send or buy"
    )
    ls = sub.add_parser("list", help="List saved sessions")
    ls.add_argument("site", nargs="?", help="Only this site's logins")
    rn = sub.add_parser("rename", help="Rename a saved session")
    rn.add_argument("profile")
    rn.add_argument("new_name")
    dl = sub.add_parser("delete", help="Delete a saved session")
    dl.add_argument("profile")
    sub.add_parser("connect", help="Let AI apps linked through mcp.assertify.co use this computer's browser")
    lk = sub.add_parser("link", help="Approve an AI app with the code from its Assertify sign-in page")
    lk.add_argument("code")
    lk.add_argument("--yes", action="store_true", help="Don't ask to confirm")
    sub.add_parser("unlink", help="Revoke every AI app's access to this computer through mcp.assertify.co")
    cp = sub.add_parser("cloud-push", help="Seal saved logins so disposable cloud browsers can use them")
    cp.add_argument("profiles", nargs="+", metavar="name")
    cp.add_argument("--trust-new-key", action="store_true", help="Accept a changed cloud-browser key")
    sub.add_parser("cloud-list", help="List the logins sealed for cloud browsers")
    cf = sub.add_parser("cloud-forget", help="Remove sealed logins from the server (all, if none named)")
    cf.add_argument("profiles", nargs="*", metavar="name")
    cs = sub.add_parser(
        "cloud-setup", help="Run your own Assertify Cloud with disposable browsers on your Fly.io account"
    )
    cs.add_argument("--region", default="iad", help="Fly.io region for the relay and browsers (default iad)")
    cs.add_argument("--org", default="personal", help="Fly.io organization (default personal)")
    cs.add_argument("-y", "--yes", action="store_true", help="Don't ask to confirm")
    cs.add_argument("--no-push", action="store_true", help="Don't offer to seal saved logins for the cloud")
    ct = sub.add_parser("cloud-teardown", help="Delete the Fly.io apps made by cloud-setup")
    ct.add_argument("-y", "--yes", action="store_true", help="Don't ask to confirm")
    sub.add_parser("worker", help="Run inside a disposable cloud browser machine (started by the server)")
    sub.add_parser("fleet-keygen", help="Make the key pair for a cloud-browser fleet (server operators)")
    dm = sub.add_parser("demo", help="Run a reviewer demo computer: a fake mail site plus `connect`")
    dm.add_argument("--port", type=int, default=8090, help="Port for the demo site on 127.0.0.1")
    cl = sub.add_parser("cloud", help="Run the public Assertify Cloud server (for hosting mcp.assertify.co)")
    cl.add_argument("--host", default="0.0.0.0")
    cl.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = p.parse_args()
    if args.cmd not in (None, "serve"):
        # Windows consoles may not be UTF-8; never crash on a ✓ or an emoji in a page title.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="replace")

    try:
        if args.cmd in (None, "serve"):
            from .server import run

            run()
        elif args.cmd == "setup":
            from .install import setup

            sys.exit(setup())
        elif args.cmd == "login":
            if len(args.args) > 2:
                p.error("login takes [name] url")
            name, url = (None, args.args[0]) if len(args.args) == 1 else args.args
            asyncio.run(_login(name, url, args.domain, args.read_only))
        elif args.cmd == "list":
            print(json.dumps(Vault().list(args.site), indent=2, default=str))
        elif args.cmd == "rename":
            Vault().rename(args.profile, args.new_name)
            print(f"Renamed to {args.new_name!r}.")
        elif args.cmd == "demo":
            from .demo import demo

            sys.exit(demo(args.port))
        elif args.cmd == "connect":
            from .connect import connect

            sys.exit(connect())
        elif args.cmd == "link":
            from .connect import link

            sys.exit(link(args.code, args.yes))
        elif args.cmd == "unlink":
            from .connect import unlink

            sys.exit(unlink())
        elif args.cmd == "cloud-push":
            from .connect import cloud_push

            sys.exit(cloud_push(args.profiles, args.trust_new_key))
        elif args.cmd == "cloud-list":
            from .connect import cloud_list

            sys.exit(cloud_list())
        elif args.cmd == "cloud-forget":
            from .connect import cloud_forget

            sys.exit(cloud_forget(args.profiles))
        elif args.cmd == "worker":
            from .worker import run_worker

            sys.exit(run_worker())
        elif args.cmd in ("cloud-setup", "cloud-teardown"):
            from .selfhost import SetupError, own_command, setup, teardown

            try:
                if args.cmd == "cloud-setup":
                    sys.exit(setup(args.region, args.org, args.yes, False if args.no_push else None))
                sys.exit(teardown(args.yes))
            except SetupError as e:
                print(e, file=sys.stderr)
                if args.cmd == "cloud-setup":
                    print(
                        f"To remove what was made: `{own_command()} cloud-teardown`. "
                        "To finish instead, fix the above and run cloud-setup again.",
                        file=sys.stderr,
                    )
                sys.exit(1)
        elif args.cmd == "fleet-keygen":
            from .sealed import fingerprint, keygen

            priv, pub = keygen()
            print("Set on the fleet app only (never on the relay):")
            print(f"  ASSERTIFY_WORKER_KEY={priv}")
            print("Set on the relay:")
            print(f"  ASSERTIFY_WORKER_PUBKEY={pub}")
            print(f"Fingerprint: {fingerprint(pub)}")
        elif args.cmd == "cloud":
            from .cloud import serve as serve_cloud

            serve_cloud(args.host, args.port)
        elif args.cmd == "delete":
            print("Deleted." if Vault().delete(args.profile) else "No such profile.")
    except VaultError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
