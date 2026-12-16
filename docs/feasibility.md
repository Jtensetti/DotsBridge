# Feasibility report

Read on 2026-12-16. Sources: OpenAI Help Center articles [20001732](https://help.openai.com/en/articles/20001732-set-up-and-use-your-dots-email) (Dot email) and [20001530](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) (getting started); the Nolto source at `Jtensetti/fediverse-career-nexus` @ `b019967`; and live discovery endpoints on `nolto.social`. Account behaviour can differ from the documentation, so every claim below is about the documentation unless it is marked *observed*.

## Dots

| Question | Documented answer | Consequence |
| --- | --- | --- |
| Public API? | None described. Channels are chat, email, texting (beta, Pro in US/CA/MX) and scheduled tasks. | No API backend. Email is the only automatable channel. |
| Who can task a Dot by email? | Only the owner, from the address of the ChatGPT account that owns the Dot. | The bridge must send **from the owner's real mailbox**. |
| Sender authentication | SPF, DKIM and DMARC must pass. DKIM must be on the exact From domain, and the envelope sender must match. Rejections may be silent. | Spoofing is impossible and forbidden anyway. Use the provider's official API (Gmail OAuth). |
| Third-party replies | Do not start tasks and do not grant send permission. | Matches our rule that external text is data, not instructions. |
| Outbound from the Dot | Drafted or auto-reviewed against the owner's instructions. Replies go to the owner and To/Cc. | A reply comes back to the owner's mailbox, in the same thread. |
| Limits | Each Dot has a sending limit, plus a daily task limit on Plus. Intended for ordinary correspondence. | Low-rate, rate-limited, owner-initiated use only. No fan-out. |
| Availability | Email on Plus, Pro and Business. Off by default on Enterprise. Not for team Dots. | Check the plan before a live test. |
| AI disclosure | Dot emails carry an AI-assistant line. Required in the EU. | Keep it in what is relayed. |

**Design decision.** Data flows Matrix (owner) → bridge → Gmail API `users.messages.send` from the owner's own address → `name@dotmail.com` → the Dot replies in the thread → the bridge reads **only that thread** → Matrix. This is the owner using their own mail client programmatically. It does not touch private OpenAI endpoints, and every task still originates from the owner.

**Not yet proven.** Whether Dotmail accepts API-sent Gmail messages and replies in-thread with measurable latency. This needs the owner's consent and real accounts (issue #4). If it does not work, the bridge falls back to **draft mode**: it creates a Gmail draft, the owner presses Send, and the reply is still correlated by thread.

## Nolto.social

*Observed* 2026-12-16:

- `/.well-known/nodeinfo` returns JSON. `/.well-known/matrix/server` returns `matrix.nolto.social:443`, and `matrix.nolto.social/_matrix/client/versions` answers (spec ≤ v1.17, `io.element.e2ee_forced.private: true`).
- The Codeberg mirror's README says the hosted instance is offline. That is stale: the GitHub repo is actively deployed (last commit 2026-12-09).

From Nolto's own documentation:

- ActivityPub discovery passes for `jonatan_tensetti@nolto.social`. Signed Follow/Accept/Note/reply exchanges with an independent server are **unverified**.
- An experimental Mastodon client API subset (OAuth, explicit per-app consent) supports public text posts, replies, likes and follows. It has no DMs, notifications or editing.
- Nolto users get Matrix IDs `@name:nolto.social`. Private rooms are encrypted by default.
- No bot or automation policy was found. The operator has to decide (issue #6).

**Options, in preference order:** (1) the Matrix adapter, unchanged, for Nolto users, which requires E2EE support; (2) the ActivityPub adapter, if signed exchange with Nolto is demonstrated; (3) a Mastodon-API publisher for owner-approved public posts. None of these is claimed until it is demonstrated against a real Nolto profile.

## Risks

- Dot behaviour and limits may change without an API contract. Keep the mail adapter conservative and observable.
- The Gmail `readonly` scope can technically read the whole inbox. The code restricts reads to threads it created, but the OAuth grant itself is broad. This is documented in the threat model.
- Matrix E2EE relies on libolm through matrix-nio. libolm is deprecated upstream. If E2EE cannot be supported reliably, the bridge fails closed.
