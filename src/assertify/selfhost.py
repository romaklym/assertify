"""`assertify cloud-setup`: run your own Assertify Cloud with disposable browsers on your Fly.io account.

One command does the rest of the setup that deploy/README.md describes by hand:

  1. checks for flyctl (offers Fly's own installer) and signs you in or up;
  2. creates two apps with a random suffix, `assertify-xxxxxx` (the relay) and `assertify-xxxxxx-browsers`;
  3. makes the fleet key pair on this computer: the private key goes only to the browsers app, the
     public key and a deploy token scoped to the browsers app go to the relay;
  4. builds both images on Fly's remote builders (no Docker needed here) and deploys the relay;
  5. points this computer at the new relay, checks the relay serves the key made in step 3, and offers
     to seal your saved logins for it;
  6. prints the connector URL to add in Claude, ChatGPT or any MCP client.

Every step that creates something on Fly is listed, with its cost, before you confirm.
`assertify cloud-teardown` deletes both apps again.
"""

from __future__ import annotations

import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from . import __version__
from .vault import vault_home

CONFIG = "cloud.json"
COST = (
    "about $3/month for the relay (one small always-on machine and a 1 GB volume), plus about "
    "$0.016 an hour for each cloud browser while it runs; they delete themselves after 10 idle minutes"
)

RELAY_DOCKERFILE = """FROM python:3.13-slim
RUN pip install --no-cache-dir {spec}
ENV PYTHONUNBUFFERED=1
RUN useradd -r -u 10001 assertify && mkdir -p /data && chown assertify /data
USER assertify
EXPOSE 8080
CMD ["assertify", "cloud", "--port", "8080"]
"""

WORKER_DOCKERFILE = """FROM python:3.13-slim
RUN pip install --no-cache-dir {spec}
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \\
    ASSERTIFY_BROWSER=chromium ASSERTIFY_NO_AUTO_INSTALL=1
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/* /root/.cache
RUN useradd -r -m -u 10001 assertify
USER assertify
CMD ["assertify", "worker"]
"""

RELAY_TOML = """app = "{app}"
primary_region = "{region}"

[build]
  dockerfile = "{dockerfile}"

[env]
  ASSERTIFY_CLOUD_URL = "{url}"
  ASSERTIFY_CLOUD_DB = "/data/assertify-cloud.db"

[mounts]
  source = "assertify_data"
  destination = "/data"

[http_service]
  internal_port = 8080
  force_https = true
  auto_stop_machines = "off"
  auto_start_machines = true
  min_machines_running = 1

  [[http_service.checks]]
    grace_period = "10s"
    interval = "30s"
    method = "GET"
    path = "/healthz"
    timeout = "5s"

[[vm]]
  size = "shared-cpu-1x"
  memory = "512mb"
"""

WORKER_TOML = """app = "{app}"
primary_region = "{region}"

[build]
  dockerfile = "{dockerfile}"
"""


class SetupError(RuntimeError):
    pass


BILLING_HINTS = ("trial has ended", "credit card", "payment method", "add a card", "billing")
BILLING_FIX = (
    "Fly.io needs a payment card on your account before it can create apps. Add one at "
    "https://fly.io/trial, then run `{me} cloud-setup` again; it picks up where it stopped."
)


# --- how to run this tool again --------------------------------------------------------------------


def own_command() -> str:
    """The command that runs this same Assertify again, for hints like "run `X cloud-teardown`".

    A plain `assertify` isn't always it: under `uvx` nothing is installed, and an `assertify` on PATH
    can belong to an older install (or another tool) entirely."""
    import importlib.metadata

    try:
        direct = json.loads(importlib.metadata.distribution("assertify-mcp").read_text("direct_url.json") or "{}")
    except (importlib.metadata.PackageNotFoundError, ValueError):
        direct = {}
    prefix = sys.prefix.replace("\\", "/")
    if "/archive-v" in prefix or "/uv/cache/" in prefix or "/.cache/uv/" in prefix:  # run by uvx
        url, vcs = direct.get("url", ""), direct.get("vcs_info") or {}
        if vcs and url:
            rev = vcs.get("requested_revision")
            return f"uvx --from git+{url}{'@' + rev if rev else ''} assertify"
        return "uvx assertify-mcp"
    if _source_checkout() and (Path.cwd() / "pyproject.toml").exists() and "/.venv" in prefix:
        return "uv run assertify"
    found = shutil.which("assertify")
    script = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    if found and script and Path(found).resolve() == script:
        return "assertify"
    return f"{sys.executable} -m assertify.cli"


def path_conflict() -> str | None:
    """A warning when the `assertify` on PATH isn't this Assertify (for example an old wrapper)."""
    found = shutil.which("assertify")
    if not found or own_command() == "assertify":
        return None
    try:
        head = Path(found).read_bytes()[:2000]
    except OSError:
        return None
    if b"assertify.cli" in head or b"assertify-mcp" in head:
        return None
    return (
        f"Note: the `assertify` command on your PATH ({found}) is a different or older install, so use "
        f"`{own_command()}` for the commands below. To replace it: `uv tool install --force assertify-mcp`."
    )


# --- saved settings -------------------------------------------------------------------------------


def config_path() -> Path:
    return vault_home() / CONFIG


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text())
    except (OSError, ValueError):
        return {}


def save_config(data: dict) -> None:
    f = config_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)


# --- flyctl ---------------------------------------------------------------------------------------


def find_flyctl() -> str | None:
    for name in ("fly", "flyctl"):
        found = shutil.which(name)
        if found:
            return found
    home = Path.home() / ".fly" / "bin"
    for name in ("flyctl", "flyctl.exe", "fly"):
        if (home / name).exists():
            return str(home / name)
    return None


def install_flyctl() -> None:
    """Run Fly's own installer (the same command fly.io/docs gives)."""
    if platform.system() == "Windows":
        cmd = ["powershell", "-Command", "iwr https://fly.io/install.ps1 -useb | iex"]
    else:
        cmd = ["sh", "-c", "curl -L https://fly.io/install.sh | sh"]
    if subprocess.run(cmd).returncode != 0:
        raise SetupError("Installing flyctl failed. Install it from https://fly.io/docs/flyctl/install/ and retry.")


class Fly:
    """Thin wrapper over flyctl. Secrets go through stdin, never the command line."""

    def __init__(self, exe: str):
        self.exe = exe

    def run(self, *args: str, stdin: str | None = None, cwd: str | None = None, capture: bool = True) -> str:
        # No self-upgrade in the middle of setup (on Homebrew that runs `brew upgrade` with all its output).
        env = {**os.environ, "FLY_NO_UPDATE_CHECK": "1"}
        p = subprocess.run(
            [self.exe, *args],
            input=stdin,
            cwd=cwd,
            env=env,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
        if p.returncode != 0:
            detail = (p.stderr or p.stdout or "").strip() if capture else ""
            if any(h in detail.lower() for h in BILLING_HINTS):
                raise SetupError(BILLING_FIX.format(me=own_command()))
            raise SetupError(f"`fly {' '.join(args[:3])}` failed" + (f": {detail}" if detail else "."))
        return (p.stdout or "").strip() if capture else ""

    def _names(self, *args: str) -> set[str]:
        try:
            rows = json.loads(self.run(*args, "--json") or "[]")
        except (SetupError, ValueError):
            return set()
        return {r.get("Name") or r.get("name") or "" for r in rows if isinstance(r, dict)}

    def apps(self) -> set[str]:
        return self._names("apps", "list")

    def volumes(self, app: str) -> set[str]:
        return self._names("volumes", "list", "-a", app)

    def signed_in(self) -> bool:
        try:
            self.run("auth", "whoami")
            return True
        except SetupError:
            return False


# --- what gets built ------------------------------------------------------------------------------


def _source_checkout() -> Path | None:
    """The repository root when running from a git checkout (then the images are built from it)."""
    root = Path(__file__).resolve().parent.parent.parent
    if (root / "pyproject.toml").exists() and (root / "uv.lock").exists() and (root / "deploy").is_dir():
        return root
    return None


def build_context(relay_app: str, browsers_app: str, region: str, url: str) -> Path:
    """A temporary folder holding both Dockerfiles and fly.toml files, ready for `fly deploy`."""
    ctx = Path(tempfile.mkdtemp(prefix="assertify-setup-"))
    src = _source_checkout()
    if src:
        for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE"):
            shutil.copy(src / name, ctx / name)
        shutil.copytree(src / "src", ctx / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(src / "deploy" / "Dockerfile", ctx / "relay.Dockerfile")
        shutil.copy(src / "deploy" / "worker.Dockerfile", ctx / "worker.Dockerfile")
    else:
        spec = f"assertify-mcp=={__version__}"
        (ctx / "relay.Dockerfile").write_text(RELAY_DOCKERFILE.format(spec=spec))
        (ctx / "worker.Dockerfile").write_text(WORKER_DOCKERFILE.format(spec=spec))
    (ctx / "relay.toml").write_text(
        RELAY_TOML.format(app=relay_app, region=region, url=url, dockerfile="relay.Dockerfile")
    )
    (ctx / "worker.toml").write_text(
        WORKER_TOML.format(app=browsers_app, region=region, dockerfile="worker.Dockerfile")
    )
    return ctx


def relay_url(app: str) -> str:
    return f"https://{app}.fly.dev"


def wait_healthy(url: str, timeout: float = 180) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/healthz", timeout=10) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(3)
    raise SetupError(f"{url} didn't come up within {int(timeout)} seconds. Check `fly logs`.")


# --- the commands ---------------------------------------------------------------------------------


def _ask(question: str, yes: bool, default: bool = True) -> bool:
    if yes:
        return True
    hint = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{question} {hint} ").strip().lower()
    except EOFError:
        return False
    return default if not answer else answer in ("y", "yes")


def setup(region: str = "iad", org: str = "personal", yes: bool = False, push: bool | None = None) -> int:
    from . import connect
    from .sealed import fingerprint, keygen
    from .vault import Vault

    existing = load_config()
    if existing.get("done"):
        print(
            f"This computer already uses your cloud at {existing['url']}. Run `{own_command()} cloud-teardown` first."
        )
        return 1

    exe = find_flyctl()
    if not exe:
        if not _ask("Assertify runs your cloud on Fly.io, which needs its `fly` tool. Install it now?", yes):
            print("Install flyctl from https://fly.io/docs/flyctl/install/ and run this again.")
            return 1
        install_flyctl()
        exe = find_flyctl()
        if not exe:
            raise SetupError("flyctl installed, but it isn't on PATH yet. Open a new terminal and run this again.")
    fly = Fly(exe)

    if not fly.signed_in():
        new = not _ask("Do you already have a Fly.io account?", False) if not yes else False
        print("Opening Fly.io in your browser...")
        fly.run("auth", "signup" if new else "login", capture=False)
        if not fly.signed_in():
            raise SetupError("Not signed in to Fly.io.")

    if existing.get("relay_app"):  # an earlier run stopped part-way: finish it with the same names
        relay_app, browsers_app = existing["relay_app"], existing["browsers_app"]
        region, org = existing.get("region", region), existing.get("org", org)
        print(f"Picking up the earlier setup of {relay_app} where it stopped.")
    else:
        suffix = secrets.token_hex(3)
        relay_app, browsers_app = f"assertify-{suffix}", f"assertify-{suffix}-browsers"
    url = relay_url(relay_app)
    print(
        f"\nThis creates two apps in your Fly.io organization '{org}' ({region}):\n"
        f"  {relay_app}           your private relay, {url}\n"
        f"  {browsers_app}  disposable browsers, one per session\n"
        f"Cost: {COST}.\n"
        "Your saved logins never leave this computer unless you choose to seal them for the cloud.\n"
    )
    if not _ask("Go ahead?", yes):
        return 1

    priv, pub = keygen()
    ctx = build_context(relay_app, browsers_app, region, url)
    try:
        print("1/5 Creating the apps...")
        config = {"url": url, "relay_app": relay_app, "browsers_app": browsers_app, "region": region, "org": org}
        save_config(config)  # before anything is made, so a re-run resumes and teardown finds it
        have = fly.apps()
        for app in (browsers_app, relay_app):
            if app not in have:
                fly.run("apps", "create", app, "--org", org)

        print("2/5 Storing the browsers' private key (only on the browsers app)...")
        fly.run("secrets", "import", "-a", browsers_app, "--stage", stdin=f"ASSERTIFY_WORKER_KEY={priv}\n")
        priv = ""

        print("3/5 Building the browser image on Fly (a few minutes the first time)...")
        fly.run(
            "deploy", "--build-only", "--push", "--remote-only", "--image-label", "latest",
            "-c", "worker.toml", cwd=str(ctx), capture=False,
        )  # fmt: skip
        token = fly.run("tokens", "create", "deploy", "-a", browsers_app, "-n", f"{relay_app} fleet")
        token = token.splitlines()[-1].strip()

        print("4/5 Deploying your relay...")
        if "assertify_data" not in fly.volumes(relay_app):
            fly.run("volumes", "create", "assertify_data", "--size", "1", "--region", region, "-a", relay_app, "--yes")
        fly.run(
            "secrets", "import", "-a", relay_app, "--stage",
            stdin=(
                f"ASSERTIFY_FLEET=fly\nASSERTIFY_FLEET_APP={browsers_app}\nASSERTIFY_FLEET_REGION={region}\n"
                f"ASSERTIFY_WORKER_PUBKEY={pub}\nFLY_API_TOKEN={token}\n"
            ),
        )  # fmt: skip
        token = ""
        fly.run("deploy", "--remote-only", "--ha=false", "--yes", "-c", "relay.toml", cwd=str(ctx), capture=False)
        wait_healthy(url)
    finally:
        shutil.rmtree(ctx, ignore_errors=True)

    save_config({**config, "done": True})
    print("5/5 Linking this computer to your relay...")
    os.environ["ASSERTIFY_CLOUD_URL"] = url
    dev = connect.ensure_device()
    served = connect.fleet_key(dev)
    if served != pub:
        raise SetupError("Your relay serves a different browser key than the one made here. Stopping.")
    print(f"Browser key fingerprint: {fingerprint(pub)}")

    names = [p["name"] for p in Vault().list()]
    if names and (
        push if push is not None else _ask(f"Seal your {len(names)} saved login(s) for cloud browsers?", yes)
    ):
        connect.cloud_push(names)

    me = own_command()
    print(
        f"\nDone. Add this as a custom connector in Claude, ChatGPT or any MCP client:\n\n    {url}/mcp\n\n"
        f"When it shows a code, run `{me} link CODE` here. Run `{me} connect` to use this\n"
        "computer's browser; when it isn't running, sessions open in a disposable cloud browser.\n"
        f"`{me} cloud-push NAME` seals more logins later; `{me} cloud-teardown` removes everything."
    )
    warning = path_conflict()
    if warning:
        print("\n" + warning)
    return 0


def teardown(yes: bool = False) -> int:
    cfg = load_config()
    if not cfg.get("relay_app"):
        print("No cloud set up from this computer.")
        return 1
    apps = [cfg["relay_app"], cfg["browsers_app"]]
    if not _ask(f"Delete {' and '.join(apps)} from Fly.io, with every sealed login on them?", yes, default=False):
        return 1
    exe = find_flyctl()
    if not exe:
        raise SetupError("flyctl isn't installed, so the apps can't be deleted from here.")
    fly = Fly(exe)
    for app in apps:
        try:
            fly.run("apps", "destroy", app, "--yes")
            print(f"Deleted {app}.")
        except SetupError as e:
            print(e, file=sys.stderr)
    config_path().unlink(missing_ok=True)
    print("This computer uses https://mcp.assertify.co again.")
    return 0
