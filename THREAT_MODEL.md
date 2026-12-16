# Threat model

**Asset:** the owner's Dot, a privileged assistant with memory, connected apps and the ability to email and browse. **Goal:** only the owner can make it act, and nothing it produces becomes public without the owner's approval.

## Trust boundaries

| Input | Trust | Handling |
| --- | --- | --- |
| Matrix message from an owner MXID, in a room whose joined members (asked from the homeserver) are exactly {bot, owner} | Owner authority | Can create jobs, subject to rate, size and open-job limits and the kill switch |
| Matrix message from anyone else, or in any other room | None | Ignored silently; invites rejected |
| ActivityPub activity with a valid signature | Authenticated **third party** | Stored as an untrusted item; never a task without `!approve`; never published without `!publish` |
| Dot reply (email/Slack) | Authenticated Dot | Accepted only if provenance passes and it belongs to an open job; routed only to that job's origin |
| Everything else (unsigned, forged, stale, replayed) | Hostile | Rejected and audited |

## Threats and mitigations

- **Impersonating the owner.** Owner identity is the homeserver-asserted full MXID; there is no display-name matching. Group rooms are refused because another member could read replies. → `test_owner_in_group_room_is_refused`, Synapse tests.
- **Prompt injection through third-party content.** The real boundary is structural: external text can only become a job after the owner's `!approve`, and the Dot's output for it is shown to the owner, not posted, until a separate `!publish`. The quoting and "untrusted" framing help the Dot but are **not** a security boundary. → `test_approved_content_is_framed_and_publication_needs_second_approval`.
- **Forged Dot replies.** Gmail: From must equal the Dot address exactly, Gmail's own `Authentication-Results` must show DKIM and DMARC pass for the Dot domain, the reply must reference our outgoing message, and it must be in a thread the bridge created. Slack: the author must be the Dot as asserted by Slack, in the owner's 1:1 DM. Replies for unknown, cancelled or finished jobs are dropped. → `test_forged_*`.
- **Inbox exfiltration.** The bridge reads only threads it created; it never lists or forwards the inbox. *Residual risk:* the `gmail.readonly` scope technically allows reading the whole mailbox; the Gmail API has no narrower read scope that includes bodies. Use a dedicated Google Cloud project and revoke the grant when it is not needed.
- **Spoofing, rate-limit bypass and private endpoints.** None of these are used. All sending goes through the owner's authenticated official APIs, and per-sender rate and open-job limits stay below the Dot's own limits.
- **ActivityPub forgery and replay.** Signatures must cover `(request-target) host date digest`; the key must be owned by the activity's actor; the Date window is ±5 min; signatures and activity IDs are deduplicated; activity and note IDs must be on the actor's origin; `attributedTo` must equal the actor. → `test_activitypub.py`.
- **SSRF.** Remote fetches are https only, a public-IP check runs inside the connection resolver (which also defeats DNS rebinding), redirects are not followed, and size and time are bounded.
- **Loops and amplification.** The bridge ignores its own events and all `m.notice` messages, sends only notices, and keeps one reply per job. Retries are bounded, and there are per-sender limits and a cap on untrusted items.
- **Secrets.** Config refuses inline secret keys; secrets come only from environment variables or `_FILE` paths (Docker secrets); keys are written with mode 0600; `.gitignore` covers `config.toml`, `.env`, `data/` and `*.pem`; a test scans the repository for token patterns. Use encrypted storage such as sops, a vault or Docker secrets for `.env` in production.
- **Data retention.** Message bodies are purged after `retention_hours`; the audit log never contains bodies; live-test evidence is redacted by construction.
- **Compromised bridge host.** This is the worst case: an attacker on the host gets the owner's tokens. Run the container read-only, without privileges and with no extra capabilities; keep OAuth scopes minimal; revoke tokens to recover. A kill switch (`!pause`, `data/KILL`, `dotsbridge kill on`) stops all sending and publishing.

## Out of scope / known limits

- No attachments.
- Matrix E2EE uses libolm (deprecated upstream) through matrix-nio, with trust on first use for owner devices only. Cross-signing verification is not implemented.
- A message the Dot has already received cannot be recalled by `!cancel`.
