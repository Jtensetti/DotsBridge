# Setup

Everything runs under the owner's own accounts. Copy `config.example.toml` to `config.toml` and `.env.example` to `.env` (both git-ignored), then follow the sections you need.

## 1. Matrix bot

1. Create a dedicated account for the bridge on your homeserver, e.g. `@dotsbridge:example.org`. Log it in once to get an access token and device ID, for example with `curl -XPOST https://HS/_matrix/client/v3/login -d '{"type":"m.login.password","identifier":{"type":"m.id.user","user":"dotsbridge"},"password":"…","device_id":"DOTSBRIDGE"}'`.
2. Put the token in `.env` as `DOTSBRIDGE_MATRIX_TOKEN` and set `[matrix]` in `config.toml`. Add your own full MXID to `owner.matrix_ids`.
3. Encrypted rooms: install the `e2ee` extra (the Docker image includes it), set `matrix.e2ee = true` and a random `DOTSBRIDGE_MATRIX_STORE_KEY`. Keep `data/matrix-store` on a persistent volume, because losing it loses the bot's device keys. Your own devices are trusted on first use. Without E2EE, the bot leaves encrypted rooms.
4. From your account, start a **direct chat** with the bot. Nobody else may be in the room.

Nolto users have Matrix IDs like `@name:nolto.social`, and Nolto forces encryption in private rooms, so enable E2EE.

## 2. Choose how the bridge reaches the Dot

There is no public Dots API. Pick one of the channels the Dot already supports, and the bridge posts **as you** through that service's official API.

### Slack (closest to a chat)
1. In the Dot's profile, connect Slack, and check that you can DM the Dot there.
2. Create a Slack app in *your* workspace. Under **User Token Scopes**, add `chat:write`, `im:write` and `im:history`. Install it to the workspace yourself and copy the `xoxp-` token to `DOTSBRIDGE_SLACK_USER_TOKEN`.
3. Set `bridge.backend = "slack"`, your member ID as `slack.owner_user_id`, and the Dot's member ID as `slack.dot_user_id` (Profile → ⋯ → Copy member ID).

### Dotmail via Gmail
1. Set up the Dot's email address in the Dot's profile. The Gmail address must be **your ChatGPT sign-in address**, because Dots only accept email tasks from the owner.
2. In Google Cloud, create an OAuth client of type *Desktop app* and enable the Gmail API. Put its ID and secret in `.env`.
3. Run `dotsbridge gmail-auth -c config.toml` and approve as yourself. It requests `gmail.compose` and `gmail.readonly`, and writes the refresh token to `data/gmail-refresh-token` (mode 0600). Set `DOTSBRIDGE_GMAIL_REFRESH_TOKEN_FILE` to that path.
4. Keep `gmail.mode = "draft"` (you press Send in Gmail for each task) until the live test passes. After that, `send` is reasonable.

## 3. Live test (owner consent required)

```sh
dotsbridge live-test -c config.toml --yes-i-consent
```

This sends one harmless probe asking the Dot to reply "PONG", waits for a reply whose provenance is verified, and writes redacted evidence (latency, verdicts, sizes, domains) to `evidence/`. Review the file before committing it.

## 4. ActivityPub (optional)

Set `[activitypub] enabled = true` and `domain`, and put a TLS reverse proxy in front of port 8080. The actor is `@<username>@<domain>`. Mentions show up in your Matrix DM as untrusted items; use `!approve`, then `!publish`.

## 5. Run

```sh
docker compose up -d bridge        # or: dotsbridge run -c config.toml
dotsbridge kill on -c config.toml  # emergency stop (or create data/KILL, or send !pause)
```
