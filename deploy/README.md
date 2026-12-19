# Hosting Assertify Cloud

Assertify Cloud is the public MCP server at `https://mcp.assertify.co/mcp` that the Claude and OpenAI
plugin directories point to. It relays tool calls to `assertify connect` on each user's computer;
no browser runs on the server. Code: [`src/assertify/cloud.py`](../src/assertify/cloud.py).

It runs as **one** machine: connected computers hold WebSockets to it and that state is in memory.
The SQLite database (app registrations, computer IDs, hashed tokens) lives on a volume.

## First deploy (Fly.io)

```
fly apps create assertify
fly volumes create assertify_data --size 1 --region iad
fly deploy
fly certs add mcp.assertify.co
```

`fly certs add` prints the DNS records to add at your domain registrar (a `CNAME` record for `mcp`). Once the certificate is issued, check:

```
curl https://mcp.assertify.co/healthz
curl https://mcp.assertify.co/.well-known/oauth-authorization-server
```

## OpenAI domain verification

The OpenAI portal gives you a token to serve at `/.well-known/openai-apps-challenge`:

```
fly secrets set OPENAI_APPS_CHALLENGE=<token from the portal>
```

## Updates

`fly deploy` from the repo root. Connected computers reconnect by themselves within a minute.

## Running it locally

```
ASSERTIFY_CLOUD_URL=http://127.0.0.1:8080 ASSERTIFY_CLOUD_DB=./cloud.db assertify cloud --host 127.0.0.1
ASSERTIFY_CLOUD_URL=http://127.0.0.1:8080 assertify connect
```

## Reviewer demo (for directory review)

App reviewers can't run `assertify connect`, so a second Fly app runs a demo computer: a made-up mail
site, "Northwind Mail" (only on that machine's 127.0.0.1), with a saved login as the profile
`northwind-mail`, plus `assertify connect` (`assertify demo`, code in
[`src/assertify/demo.py`](../src/assertify/demo.py)). The sign-in page then shows a "Reviewing this
app?" box: the right passphrase links the reviewer to that demo computer instead of their own.

```
fly apps create assertify-demo
fly volumes create assertify_demo_data --size 1 --region iad -c fly.demo.toml
fly secrets set -c fly.demo.toml ASSERTIFY_PASSPHRASE=$(openssl rand -hex 24)
fly deploy -c fly.demo.toml
fly logs -c fly.demo.toml        # shows "Demo device ID: ..."
```

Then turn on the reviewer box on the main app (pick a passphrase to give the reviewers):

```
fly secrets set ASSERTIFY_REVIEW_DEVICE=<demo device ID> ASSERTIFY_REVIEW_PASSPHRASE=<passphrase>
```

The demo profile only allows 127.0.0.1, so the passphrase gives no way to browse other sites. Ten
wrong passphrases from one address block it for an hour. Turn the box off after review with
`fly secrets unset ASSERTIFY_REVIEW_PASSPHRASE`, and stop the demo with `fly scale count 0 -c fly.demo.toml`.

## Disposable cloud browsers

> For your own account, `assertify cloud-setup` does every step in this section for you (see the
> main README, "Run it on your own Fly.io account"). The manual steps are below.

When a user's computer isn't connected, the relay can start a throwaway browser for them in a fresh
Fly Machine (a Firecracker microVM), run the session there, and destroy the machine afterwards. Code:
[`fleet.py`](../src/assertify/fleet.py) (starting and tracking machines),
[`worker.py`](../src/assertify/worker.py) (what runs on the machine),
[`sealed.py`](../src/assertify/sealed.py) (the encryption).

How the logins get there without the relay being able to read them:

1. On their computer the user runs `assertify cloud-push NAME`. It seals that login to the fleet's
   public key (X25519 + AES-256-GCM, bound to their computer's ID) and uploads it. The server stores it
   under an HMAC of the name, so it never sees names or emails, and it has no private key.
2. A tool call arrives while the computer is offline. The relay starts one machine for that user with a
   one-time ticket (valid 2 minutes, single use).
3. The machine dials back to `/worker`, gets the sealed logins, and opens them with the fleet private
   key, which is a secret of the fleet app only. They go into a vault in `/dev/shm` under a random key
   that never leaves the process.
4. After each call, refreshed cookies are sealed again and sent back. After 10 idle minutes (or 1 hour
   in all) the worker exits, wipes its folder, and Fly destroys the machine (`auto_destroy`).

Trust: whoever holds the fleet private key (the operator) could open the logins, and so could anyone
who controls a running machine. The relay database alone, or a copy of it, can't. `assertify
cloud-forget` deletes a user's sealed logins; `assertify unlink` deletes them too.

Logging in, hand-offs, browser settings and uploads still need the user's computer; the worker says so.

### Setup

```
assertify fleet-keygen                              # prints a key pair and its fingerprint
fly apps create assertify-browsers
fly secrets set -a assertify-browsers ASSERTIFY_WORKER_KEY=<private key> --stage
fly deploy --build-only --push -c fly.fleet.toml --image-label latest
fly tokens create deploy -a assertify-browsers      # a token for this app only

fly secrets set ASSERTIFY_FLEET=fly ASSERTIFY_FLEET_APP=assertify-browsers \
  ASSERTIFY_WORKER_PUBKEY=<public key> FLY_API_TOKEN=<that token>
```

Each browser runs as `shared-cpu-2x` with 2 GB, about $0.016 an hour while running at Fly's listed
prices, and costs nothing once destroyed. Optional: `ASSERTIFY_FLEET_IDLE` (seconds, default 600),
`ASSERTIFY_FLEET_MAX_LIFE` (default 3600), `ASSERTIFY_FLEET_REGION`.

For local development, `ASSERTIFY_FLEET=local` runs the worker as a subprocess; set both
`ASSERTIFY_WORKER_PUBKEY` and `ASSERTIFY_WORKER_KEY` in the relay's environment for that.

### Testing cloud browsers on Fly

This uses a test copy of the relay (`assertify-staging`, from `fly.staging.toml`) so `mcp.assertify.co`
and your own computer's link stay as they are. Expect about $3/month for the test relay while it exists,
plus about $0.016 an hour for each cloud browser, which deletes itself after 10 idle minutes.

```bash
git checkout cloud-browsers
uv run assertify fleet-keygen                       # note the private key, public key and fingerprint

# 1. The cloud browser app: holds the image and the private key, nothing else
fly apps create assertify-browsers
fly secrets set -a assertify-browsers ASSERTIFY_WORKER_KEY=<private key> --stage
fly deploy --build-only --push -c fly.fleet.toml --image-label latest
fly tokens create deploy -a assertify-browsers      # token for this app only

# 2. The test relay
fly apps create assertify-staging
fly volumes create assertify_staging_data --size 1 --region iad -c fly.staging.toml
fly secrets set -c fly.staging.toml --stage ASSERTIFY_FLEET=fly ASSERTIFY_FLEET_APP=assertify-browsers \
  ASSERTIFY_WORKER_PUBKEY=<public key> FLY_API_TOKEN=<that token>
fly deploy -c fly.staging.toml
curl https://assertify-staging.fly.dev/healthz

# 3. A separate local home, so your real logins and link aren't touched
export ASSERTIFY_HOME=~/.assertify-staging ASSERTIFY_PASSPHRASE=<any test passphrase> \
  ASSERTIFY_CLOUD_URL=https://assertify-staging.fly.dev
uv run assertify login test https://<a site with a throwaway account>
uv run assertify connect      # leave running; add https://assertify-staging.fly.dev/mcp as a connector and approve
uv run assertify cloud-push test   # in a second terminal with the same exports; check the fingerprint matches
```

Then stop `connect` (Ctrl+C) and ask the AI app to list logins and open the `test` login. The first call
takes up to a minute while a machine boots; `fly machines list -a assertify-browsers` shows it, and it is
gone 10 minutes after the last call. Start `connect` again and calls go back to your computer.

Clean up: `uv run assertify cloud-forget`, `fly apps destroy assertify-staging`, `fly apps destroy
assertify-browsers` (or keep it for production), and `rm -rf ~/.assertify-staging`.
