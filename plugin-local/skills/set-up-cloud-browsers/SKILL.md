---
name: set-up-cloud-browsers
description: Set up, check or remove Assertify's disposable cloud browsers on the user's own Fly.io account. Use when the user asks to set up Assertify, cloud browsers, or a browser that works while their computer is off, or asks what their Assertify cloud costs.
---

# Setting up cloud browsers

Assertify can run each session in a throwaway browser on the user's own Fly.io account, so it works
without this computer's browser. The `cloud_setup` tool does all of it; you guide the user.

1. Call `cloud_setup(action="check")` and do what it says.
2. If Fly's `fly` tool is missing, ask the user before `cloud_setup(action="install_fly", confirm=true)`.
3. If they aren't signed in, call `cloud_setup(action="sign_in")`. It opens Fly's page in their browser,
   where they sign in or sign up. Fly needs a payment card on the account. Wait for them, then check again.
4. Tell them the cost that `check` gives, in plain words, and ask for their yes. Only then call
   `cloud_setup(action="start", confirm=true)`. Ask separately before adding `seal_logins=true`.
5. Call `cloud_setup(action="status")` about once a minute until it finishes, and tell them where it is.
6. When it's done, pass on what `status` says: the command or URL that adds their cloud as a
   connector, and that they approve it with the `link CODE` command it names. That approval is theirs.
7. To remove it, ask first, then `cloud_setup(action="teardown", confirm=true)`.

Never pass `confirm=true` without the user's yes to that exact step. If a step fails with a billing
message, tell them to add a card at https://fly.io/trial and run `start` again: it resumes.
