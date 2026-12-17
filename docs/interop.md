# Interoperability status: tested vs planned

Updated 2026-12-16. "Tested" means a real counterpart was exercised. "Static" means only code or documentation was compared.

## Dot (OpenAI)

| Channel | Status | Notes |
| --- | --- | --- |
| Slack DM (owner's user token) | **Tested live 2026-12-17: does not work** | The message was posted as the owner through the owner's Slack app, and no reply came within 10 minutes. A message the owner typed by hand in the same DM got threaded replies after 12 s. The only difference is the app attribution (`app_id`/`bot_id`), which the official API always adds, so the Dot evidently ignores app-posted messages. [Evidence](../evidence/live-slack-2026-12-17.json). |
| Dotmail via Gmail API (send) | **Tested live 2026-12-16** | API-sent mail from the owner's Gmail was accepted. The Dot answered in the same thread after 49 s, with In-Reply-To set to our message. Gmail reported DKIM pass for `@dotmail.com` and DMARC pass (p=REJECT); the Dot sends through Cloudflare Email. The bridge's verification code accepted the real reply and rejected forged variants. [Evidence](../evidence/live-gmail-2026-12-16-db-live0001.json). |
| Dotmail via Gmail draft | **Fallback** | The owner presses Send. This works whenever manual email works. |

The Slack path does not work (see above); Dotmail is the working channel. The full chain from Matrix to the Dot and back in one process, using the owner's own OAuth client, is the next step for the owner ([#4](https://github.com/Jtensetti/DotsBridge/issues/4)).

## Matrix

| Counterpart | Status |
| --- | --- |
| Synapse 1.167 (local, CI) | **Tested**: DM round trip, E2EE round trip, invite rejection, group-room refusal, restart without replay, fail-closed |
| matrix.nolto.social | **Static**: discovery answers; spec ≤ v1.17; `io.element.e2ee_forced.private`. Needs federation from the bot's homeserver and a Nolto account. |

## ActivityPub

| Counterpart | Status |
| --- | --- |
| Second DotsBridge instance over HTTP | **Tested**: Follow/Accept/Undo, mention → approve → publish → delivery, rejection cases |
| bovine 0.5 (independent implementation) | **Tested**: HTTP signatures verified in both directions |
| Mastodon, GoToSocial or another live server | **Blocked here**: the build environment has no public HTTPS domain, and Docker Hub and Codeberg are unreachable. Reproduce: deploy behind TLS, follow `@dot@your.domain` from Mastodon, mention it, then `!approve` and `!publish`. Record the result here. |

## Nolto.social

Investigated against `Jtensetti/fediverse-career-nexus` @ `b019967` and live discovery endpoints.

- **ActivityPub (static: compatible).** Nolto signs and requires `(request-target) host date digest` with `rsa-sha256`, a SHA-256 Digest and a ±5 min Date window, which is exactly what DotsBridge sends and accepts. Its key IDs are `…/functions/v1/actor/<user>#main-key`, which DotsBridge resolves. Nolto accepts `Service` actors. Nolto's own docs record signed exchanges with an independent server as **unverified**.
- **Matrix (static).** `@name:nolto.social` accounts exist with forced E2EE, which DotsBridge supports. Federation with an outside homeserver is not yet verified by Nolto.
- **Mastodon client API subset.** Public posts and replies only; no DMs or notifications. Not needed as long as ActivityPub or Matrix works.
- **Policy.** No published bot or automation policy. The operator has to decide (#6).

**Blocker for claiming support:** a real Nolto profile must follow, mention and receive an approved reply from a publicly reachable DotsBridge actor, or exchange a Matrix DM with the bridge. That needs a deployed bridge and a consenting Nolto account.
