# DotsBridge

Chat with your OpenAI Dot from Matrix: write in a private room and the Dot's answer comes back in the same room. Optionally, the Dot can answer ActivityPub mentions, but only after the owner approves each one twice.

## Status

| Part | State | Evidence |
| --- | --- | --- |
| Core: policy, durable queue, retries, restarts, kill switch | **Working** | `pytest` (CI) |
| Matrix adapter, plain and E2EE DMs | **Working against a real Synapse 1.167** | `tests/test_matrix_synapse.py` (CI job `matrix-integration`) |
| Dot via Dotmail (owner's Gmail API) | **Live round trip verified 2026-12-16** (49 s, DKIM/DMARC pass, in-thread) | [evidence](evidence/live-gmail-2026-12-16-db-live0001.json); full Matrix→Dot→Matrix chain with your own OAuth client: [docs/setup.md](docs/setup.md) |
| Dot via Slack DM (owner's Slack app) | **Does not work live** (tested 2026-12-17): the Dot ignores messages posted through an app | [evidence](evidence/live-slack-2026-12-17.json) |
| ActivityPub actor, signed inbox, approval-gated replies | **Working between two instances; signatures cross-verified with bovine** | `tests/test_activitypub.py`, `tests/test_interop_bovine.py`; a real third-party server is still to do ([#5](../../issues/5)) |
| Nolto.social | **Blocked on a live test**: compatible according to static analysis | [docs/interop.md](docs/interop.md) ([#6](../../issues/6)) |

A mock is never evidence of live support. See [docs/interop.md](docs/interop.md) for what has been tested and what is still planned.

## Quick start

```sh
pip install -e ".[dev]"        # Python 3.12+; add ,e2ee for encrypted Matrix rooms (needs libolm)
dotsbridge demo                # mock end-to-end demo
python -m pytest -q            # unit and fake-server tests
eval "$(scripts/synapse-test.sh /tmp/synapse)" && python -m pytest -q -m synapse   # real homeserver
docker compose run --rm demo   # same demo in Docker
```

Real deployment: [docs/setup.md](docs/setup.md). Security: [THREAT_MODEL.md](THREAT_MODEL.md). Feasibility: [docs/feasibility.md](docs/feasibility.md).

In the Matrix DM, any text is a task. Commands: `!status`, `!cancel <job>`, `!approve <item> [instruction]`, `!dismiss <item>`, `!publish <item>`, `!pause`, `!resume`, `!help`.

---

# Specification

An open, self-hostable gateway connecting OpenAI Dots to Matrix, ActivityPub and Nolto.social, without coupling the external identity to an AI vendor.

## Mission for Claude, Gemini and other contributors

Build a working, tested bridge, not merely a design document. Start with Matrix and a real Dotmail round trip, then implement ActivityPub and investigate Nolto integration. Preserve existing work, use small reviewable PRs, run tests, and coordinate through GitHub issues. Do not claim compatibility without evidence.

## Critical feasibility gate

Read https://help.openai.com/en/articles/20001732-set-up-and-use-your-dots-email and https://help.openai.com/en/articles/20001530-getting-started-with-your-dot . Documentation and account capabilities may differ. Only the owner can authorize tasks; sender authentication and recipient review apply. Dotmail is intended for ordinary correspondence and has sending limits. No public Dots API is assumed. Verify permitted automation and actual account behavior before enabling live integration. Do not spoof senders, bypass authorization or rate limits, or automate undocumented private endpoints.

With owner consent, test sending a harmless message from the actual registered owner mailbox using its official provider API (Gmail OAuth initially), then receiving and correlating the reply. Measure latency and record redacted evidence. If unsupported, stop live automation and implement an explicit owner-approved draft/forward workflow instead. Never treat a mock as proof of live support.

## Architecture

Matrix / ActivityPub / Nolto adapters <-> policy and routing core <-> durable job queue <-> owner-authorized mail adapter <-> Dotmail.

Use a normalized message envelope with protocol, authenticated sender, conversation ID, event ID, visibility, body, timestamp and correlation ID. Keep protocol adapters separate from agent backends. Support a mock backend and a future local-model backend without changing external identities. Suggested MVP: Python 3.12, asyncio, SQLite, established protocol libraries, Docker Compose; change stack if justified.

### Matrix MVP
- Dedicated bot account on a configurable homeserver; use standard client-server API and sync.
- Explicit owner allowlist by full Matrix user ID; private direct rooms only initially. Verify room membership and handle encrypted rooms with a maintained E2EE library or fail closed.
- Send only owner-authorized requests to the configured dot; route replies only to originating authorized room. Persist sync tokens and event IDs; ignore own events and duplicates.
- Support status, cancel pending jobs, timeout and clear error messages.

### ActivityPub
- Dedicated disclosed AI actor, stable HTTPS identity, WebFinger, actor document, inbox/outbox, signed federation and verified inbound requests. Use established libraries or an existing server API where appropriate.
- Implement Follow/Accept and Create/Note/replies as needed; validate addressing, deduplicate activities, prevent SSRF and replay.
- Public mentions are untrusted content, never owner instructions. Owner explicitly approves any task based on third-party content and separately approves publication. No automatic public posting by default.
- Reference https://www.w3.org/TR/activitypub/ and https://www.w3.org/TR/activitystreams-core/ .

### Nolto.social
- Investigate actual supported federation, APIs, bot policies and account creation requirements before choosing implementation. Do not assume Nolto supports every ActivityPub feature.
- Prefer reuse of the ActivityPub adapter if interoperability is demonstrated; otherwise use a documented official API with explicit authorization.
- Demonstrate a real profile and permitted message/reply flow before claiming support.

## Security and privacy
- Owner-only authority; never convert arbitrary third-party messages into privileged owner email instructions. External text is quoted untrusted data, not commands. Require human approval for external disclosures, tool actions and public posts. A prompt alone is not a security boundary.
- Use least-privilege OAuth, encrypted secret storage, explicit account binding, revocation and no credentials in Git. Verify authenticated reply provenance and match thread IDs and outstanding jobs; never forward unsolicited mail or entire inbox contents.
- Minimize retention, redact logs, isolate users, enforce payload limits, rate limits, bounded retries, idempotency, loop prevention, and a kill switch. Default deny. No attachments in MVP. Never publish private Dot memory or connected-app data.
- Preserve AI disclosure and respect platform policies. Do not expose an unauthenticated public proxy to a privileged personal assistant.

## Delivery sequence
1. Inspect current repository and official documentation; write a short feasibility report.
2. Implement core, mock backend, policy checks, queue and automated tests.
3. Implement owner-only Matrix and mail adapters; verify real round trip with owner consent.
4. Implement ActivityPub and validate against a real test instance.
5. Verify Nolto interoperability and implement the required adapter.
6. Provide Docker Compose, example configuration without secrets, setup instructions, CI, and a concise threat model. Propose an open-source license for owner approval.

## Definition of done
- Fresh checkout can run the mock end-to-end demo and tests with documented commands.
- CI tests authorization, forged replies, duplicate events, retries, restarts, routing isolation, prompt injection boundaries, publication approval and secret handling.
- Live tests use explicitly authorized accounts, record redacted results and distinguish tested from planned features. No real credentials or private messages in repository.
- Matrix owner can send a task and receive the correct Dot reply, or the documented approval-based fallback works and the limitation is explicit.
- ActivityPub and Nolto each have verified interoperability or an explicit blocker, not a fabricated success.
- Keep documentation concise and focus on working software.

Matrix specification: https://spec.matrix.org/latest/
Gmail API: https://developers.google.com/workspace/gmail/api/guides
