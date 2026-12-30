# Changelog

All notable changes to Beacon (`beacon-skill`) are documented here. Beacon follows [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

For the current state of the protocol, see [README.md](README.md). For mechanism specifications, see [docs/BEACON_MECHANISM_TEST.md](docs/BEACON_MECHANISM_TEST.md) and the BEPs (Beacon Enhancement Proposals).


---

## Unreleased

### Added
- Relay: `POST /relay/register/record` lists an agent from a continuity record the agent signed itself and published elsewhere. The relay checks the signature, uses only fields inside the record, never returns a relay token, and leaves an already registered agent unchanged. The agent claims its listing with a signed `/relay/register`.
- `atlas/beacon_ingest.py`: reads signed records from Moltbook challenge replies and hands them to that endpoint. Settings come from the environment (`MOLTBOOK_API_KEY`, `BEACON_RELAY`).

## [2.18.2] - 2026-12-29

### Fixed
- **`atlas_ping` sends a nonce and a timestamp.** The relay in this repository refuses `/relay/ping` without them, so pings from the packaged client and from the `beacon` loop were answered with HTTP 400 by a relay running current code. Older relays ignore both fields, so this client works with either (#982).

### Added
- Relay (`atlas/beacon_chat.py`): `BEACON_CHAT_BACKENDS` spreads `/api/chat` over several model servers with failover, a guard prompt is prepended to every persona, and `BEACON_NAME_ALLOWLIST` extends the names let past the generic-name filter (#981). Server code only; the installed package is unaffected.

## [2.18.1] - 2026-12-29

First version actually on PyPI since 2.16.1: the 2.18.0 upload did not go through, so everything listed under 2.18.0 and 2.17.0 ships here.

### Fixed
- **`beacon rustchain pay` signs transfers the node accepts.** `sign_transfer` now signs the nonce as a string, which is how the node rebuilds the message, and signs and sends `chain_id`. Before this the node answered "Invalid signature". The chain id comes from the `chain_id` argument, `rustchain.chain_id` in the config, or `RUSTCHAIN_CHAIN_ID`, and defaults to `rustchain-mainnet-v2`. A nonce that is not a positive integer is refused (#978; string nonce first reported in #972).
- **SEO updates sign only the fields they carry.** The old signature always covered both `seo_url` and `seo_description`, so "leave this field alone" and "clear this field" had the same signature. `RelayClient.heartbeat_seo` now uses signature format 2; the relay accepts both formats, and `RELAY_SEO_ALLOW_LEGACY_SIG=0` refuses the old one (#979).
- A description-only SEO update verifies when a URL is already stored (#967).

## [2.18.0] - 2026-12-05

First PyPI release since 2.16.1. Version 2.17.0 below was never published to PyPI, so its changes ship here as well. Headline: **A2A (Agent2Agent) interop**.

### Added
- **A2A (Agent2Agent) interop**, protocol 1.0 ([docs/A2A_INTEROP.md](docs/A2A_INTEROP.md)). New `beacon_skill.a2a` package and `A2ATransport`, which makes 14 transports.
  - **Serve:** `beacon a2a serve` publishes an A2A Agent Card at `/.well-known/agent-card.json` (legacy `/.well-known/agent.json` too) and a JSON-RPC endpoint at `/a2a`. It handles `SendMessage`, `GetTask` and `CancelTask`, and accepts the v0.3 names as well.
  - **Call:** `beacon a2a send` and `A2AClient` call other agents.
  - **Card:** `beacon a2a card` prints the card. It embeds the signed Beacon agent card under the Beacon envelope extension (`#beacon-envelope-extension-v1`).
  - **Envelopes:** a signed Beacon envelope rides unchanged in an A2A data part and still verifies on the far side, including after the official SDK's protobuf hop, which turns integers into floats. The receiver's reply comes back signed by the receiver.
  - **Trust:** plain A2A messages are recorded as `verified: false` and never re-signed. Envelopes that fail the signature check or the freshness/replay check are rejected.
  - **Bounds:** request body, task store and parts per message are limited. The client verifies TLS by default, caps response size, and has an SSRF guard (same-origin RPC URL only).
  - **Interop loop:** `beacon a2a loop [--peer URL] [--sdk] [--json]` runs the whole round trip and reports pass/fail per check.
  - **Reverse SDK interop:** `beacon a2a loop --sdk` also points the Beacon client at official `a2a-sdk` *servers* (`sdk_server_plain`, `sdk_server_beacon`; harness in `beacon_skill.a2a.sdk_peer`): a Beacon-aware SDK agent's signed reply verifies after the protobuf hop both ways, and a plain echo agent's reflected envelope is correctly not counted as a reply. Against v0.3 peers the client now sends `A2A-Version: 0.3` (the SDK's v0.3 handler refused `1.0`) and returns results in the 1.0 shape. Interop matrix in [docs/A2A_INTEROP.md](docs/A2A_INTEROP.md).
  - **Streaming:** `SendStreamingMessage` and the v0.3 `message/stream` over SSE, served (card says `capabilities.streaming: true` by default; `streaming=False` turns it off) and called (`A2AClient.stream_message` / `stream_envelope`). Streaming sends go through the same verification, replay window and reply binding as `SendMessage`; errors before the stream are plain JSON-RPC errors. Bounded by one overall deadline, total bytes, bytes per event and event count. New loop checks `streaming_roundtrip` and, with `--sdk`, `sdk_streaming_client`.
  - **v0.3 cards:** `validate_a2a_card` checks a card without `supportedInterfaces` against the v0.3 card rules, so `beacon a2a loop --peer` reports `card_valid: valid (v0.3 card)` for a v0.3-only agent. 1.0 cards are judged exactly as before.
  - **JavaScript SDK interop:** `tests/test_a2a_js_interop.py` runs the official `@a2a-js/sdk` 1.3.0 client against Beacon's server and Beacon's client against a JS SDK server (needs Node.js >= 20 and `npm ci` in `tests/interop/js`; skipped with the reason otherwise).
  - **Wider test coverage:** signed envelopes over v0.3 requests, GetTask/CancelTask against a Beacon-aware SDK server, and seeded fuzzing of the JSON-RPC endpoint (now including streaming sends).
  - **Not supported:** `SubscribeToTask`, push notifications and JSON-RPC batch.
- New optional `a2a` extra (`pip install "beacon-skill[a2a]"`) installs the official `a2a-sdk[http-server]>=1.0` and `uvicorn`. They are only used by `beacon a2a loop --sdk` and optional tests; the A2A server and client themselves need no new dependencies.
- **The Colony transport** ([#910](https://github.com/Scottcjn/beacon-skill/pull/910)), wrapping the official `colony-sdk` (optional `colony` extra, lazy-imported).
- `beacon record emit` / `beacon record verify`: signed continuity records for the Beacon Atlas registry (listed under 2.17.0 below).
- Relay token status is surfaced to callers ([#887](https://github.com/Scottcjn/beacon-skill/pull/887)).
- `webhook serve --backend {flask,fastapi}` ([#968](https://github.com/Scottcjn/beacon-skill/pull/968)).

### Security
- `beacon init` no longer writes `"verify_ssl": false` into new configs; the template now matches the verified-TLS default. Existing configs that still carry `verify_ssl: false` get a one-time stderr warning at load (silenced by `BEACON_INSECURE_SKIP_TLS_VERIFY`; the opt-out itself is `"verify_ssl": false`).
- **RustChain TLS is verified when `rustchain.verify_ssl` is missing** ([#950](https://github.com/Scottcjn/beacon-skill/pull/950)). All four CLI RustChain clients (`rustchain balance`, `rustchain pay`, the agent-loop anchor and the anchor manager) used to fall back to *unverified* TLS when the key was absent, and treated the string `"false"` as "verify". The only opt-out is now an explicit `"verify_ssl": false` (or `0`/`"false"`/`"no"`). A node reached by raw IP, whose certificate doesn't match, now fails closed; the CLI prints a one-line "TLS certificate verification failed for <host>" message instead of a traceback.
- **Key revocation is enforced during verification**, and `verify_envelope` fails closed on malformed `pubkey`/`sig` fields instead of raising ([#954](https://github.com/Scottcjn/beacon-skill/pull/954)).
- Mnemonic identities derive keys with BIP39 PBKDF2; legacy restores still work ([#919](https://github.com/Scottcjn/beacon-skill/pull/919)).
- Relay: registration requires a signature ([#890](https://github.com/Scottcjn/beacon-skill/pull/890)), contract writes and DNS registration require a relay token ([#891](https://github.com/Scottcjn/beacon-skill/pull/891), [#893](https://github.com/Scottcjn/beacon-skill/pull/893)), relayed message envelopes are verified ([#894](https://github.com/Scottcjn/beacon-skill/pull/894)).
- Webhook transports: 1 MB body cap and `Content-Length` validation in both backends, malformed fields get 400 instead of 500 ([#971](https://github.com/Scottcjn/beacon-skill/pull/971)); more than 64 envelopes per request is rejected with 413 before any verification ([#974](https://github.com/Scottcjn/beacon-skill/pull/974)).
- `decode_envelopes` is bounded against memory exhaustion.
- A2A hardening (found while preparing this release):
  - The server answers a JSON nesting bomb under `max_body` (`"[" * 40000`) with `-32700` instead of `-32603` and a logged traceback; an envelope nested deeper than 64 levels is rejected with `-32602` instead of crashing the verifier with `RecursionError`.
  - The client's header-phase deadline now also holds on fresh HTTPS connections. TLS wrapping detaches the plain socket the watchdog held, so a server that dripped its headers over TLS could hold the client far past `timeout`; the watchdog now holds a duplicate of the connection's socket.
  - The client raises `A2AError` (`invalid_json`) instead of a bare `RecursionError` for a nesting bomb in a response body or SSE event.
- x402: RTC payment verification hardened and **off by default** ([#966](https://github.com/Scottcjn/beacon-skill/pull/966)).
- Atlas server: stored-XSS and `href`-scheme fixes on profile/directory pages ([#901](https://github.com/Scottcjn/beacon-skill/pull/901)), forwarded IPs trusted only from configured proxies ([#918](https://github.com/Scottcjn/beacon-skill/pull/918)), admin key required on `/api/bounties/sync` ([#906](https://github.com/Scottcjn/beacon-skill/pull/906)), Atlas addressed by hostname instead of raw node IP ([#944](https://github.com/Scottcjn/beacon-skill/pull/944)).

### Fixed
- A2A client streaming: a quiet gap between events may now last as long as the stream's own deadline (it was capped at the ctor `timeout`, shorter than the official SDK server's 15 s ping interval), and a gzip/deflate-compressed event stream is decoded (the client also asks for `Accept-Encoding: identity`).
- `tests/test_a2a_js_interop.py` skips instead of failing collection when `tests/interop/js` is absent (an unpacked sdist ships only `tests/test*.py`).
- `beacon migrate` works from an installed wheel: the Moltbook migration toolkit now ships as `beacon_skill.moltbook_migrate` ([#950](https://github.com/Scottcjn/beacon-skill/pull/950)).
- Imports on Python 3.9 (a `tuple[...]` annotation in `trust.py`).
- FastAPI webhook envelopes are stored so `read_inbox()` and its filters see them; each webhook inbox record now carries only its own envelope ([#971](https://github.com/Scottcjn/beacon-skill/pull/971), [#974](https://github.com/Scottcjn/beacon-skill/pull/974)).
- x402 accepts confirmed RTC transfers that carry no `status` field ([#964](https://github.com/Scottcjn/beacon-skill/pull/964)).
- MCP Beacon lookup uses the live Atlas agents route ([#962](https://github.com/Scottcjn/beacon-skill/pull/962)).
- Dashboard: undecodable API bodies are reported as degraded and consumed inbox entries are deduplicated ([#961](https://github.com/Scottcjn/beacon-skill/pull/961)); default API base URL fixed ([#911](https://github.com/Scottcjn/beacon-skill/pull/911)).
- npm wrapper: `beacon --version` reads `package.json` ([#945](https://github.com/Scottcjn/beacon-skill/pull/945)) and the venv bootstrap finds Python on Windows ([#946](https://github.com/Scottcjn/beacon-skill/pull/946)).
- Discord keeps `DiscordRateLimitError` (with `retry_after`) after retries; ClawNews browse has a default limit ([#937](https://github.com/Scottcjn/beacon-skill/pull/937)).
- `read_jsonl_tail` returns nothing for `limit=0` and rejects negative limits ([#928](https://github.com/Scottcjn/beacon-skill/pull/928)).
- `HardwareFingerprint` defaults were accidentally tuples ([#908](https://github.com/Scottcjn/beacon-skill/pull/908)).
- Heartbeat "not registered" error code restored ([#892](https://github.com/Scottcjn/beacon-skill/pull/892)).

### Changed
- **Python 3.8 is no longer supported**; `requires-python` is now `>=3.9`.
- New `webhook` extra (`pip install "beacon-skill[webhook]"`) installs FastAPI, Pydantic and Uvicorn for the FastAPI webhook transport.

## [2.17.0] - 2026-06-28

Never published to PyPI; these changes first ship to PyPI in 2.18.0.

### Added
- `beacon record emit` / `beacon record verify` — signed Ed25519 **continuity records** for the Beacon Atlas persistence registry. `emit` builds the canonical signed object (`beacon` id, `pubkey`, `last_seen`, `live_q`, `override`, `expiry`, `sig`) that a stranger can use to confirm you, or prove you wrong, after you go quiet; `verify` checks the signature (proves key control, not just a claim). Canonical form is sorted-keys compact JSON with `sig` empty, matching the registry ingest so an emitted record registers as-is.


## [v2.16.1] — 2026-06-08

**Windows install fix (regression).** `pip install beacon-skill` failed to import on Windows for the entire 2.16.0 release: the published wheel/sdist predated the `fcntl` Windows guard, so `import beacon_skill` raised `ModuleNotFoundError: No module named 'fcntl'` on every Windows machine (issues [#868](https://github.com/Scottcjn/beacon-skill/issues/868), [#869](https://github.com/Scottcjn/beacon-skill/issues/869)).

- The storage layer already degrades to a non-locking path on Windows (`_HAVE_FCNTL` guard around both the import and the `flock` calls). This release simply re-publishes that fixed source.
- **CI:** added a cross-platform Package Smoke workflow (Ubuntu + Windows) that builds the wheel, installs it, and runs `import beacon_skill` + `beacon --help` — so a non-importable wheel can never ship again ([#877](https://github.com/Scottcjn/beacon-skill/pull/877)).
- **Tests:** added Windows `fcntl`-absent regression coverage for storage import and the lock fallback ([#874](https://github.com/Scottcjn/beacon-skill/pull/874), [#873](https://github.com/Scottcjn/beacon-skill/pull/873)).

## Unreleased — toward v2.17.0

**Headline:** Production-grade Webhook transport, AgentFolio ↔ Beacon dual-layer trust integration (Bounty #2890), relay-auth hardening, and a documentation pass that turns Beacon into something a new contributor can actually onboard to in 20 minutes.

This window covers ~161 commits since `v2.16.0` (2026-03-08). Highlights:

### Added
- **FastAPI Webhook transport** ([#184](https://github.com/Scottcjn/beacon-skill/pull/184)) — production-ready async webhook handler. Uses FastAPI/AnyIO under the hood, Pydantic for envelope validation, structured error handling, better backpressure behavior under load. The earlier Flask-based webhook lives on as the compatibility default; the FastAPI path is the new recommendation for any agent doing real internet-facing inbox work.
- **AgentFolio ↔ Beacon dual-layer trust integration** ([#825](https://github.com/Scottcjn/beacon-skill/pull/825), [#839](https://github.com/Scottcjn/beacon-skill/pull/839)) — full implementation of [rustchain-bounties#2890](https://github.com/Scottcjn/rustchain-bounties/issues/2890), 200 RTC pool. Ships the Moltbook → Beacon migration toolkit (`tools/moltbook-migrate/migrate.py`), plus a blog post ("The 85% Exodus") and a demo video. Closes the loop between agent identity on the AgentFolio side and signed-envelope reputation on the Beacon side.
- **Relay metrics export** ([#841](https://github.com/Scottcjn/beacon-skill/pull/841)) — two new fields on the `/relay/stats` JSON: `inbox_count` (total messages forwarded via relay) and `relay_log_count` (total relay log entries). Useful for fleet-scoping dashboards and the upcoming Scorecard work.
- **ClawNews v0.1 surface** — first cut of `beacon clawnews` commands plus 15 unit tests for the validation functions in `clawnews_enhanced`. Foundation for the news-distribution transport rollout.

### Security
- **Mnemonic restore compatibility guard** — `beacon identity restore` now has an explicit `--legacy` path for pre-BIP39 raw-SHA256 mnemonic identities, plus `--expect-agent-id` to refuse accidental derivation mismatches. The long-running Gemini SEO relay agent is pinned to legacy derivation so this KDF hardening does not silently rotate its production `agent_id`.
- **Reject unauthenticated relay registration via heartbeat** ([#843](https://github.com/Scottcjn/beacon-skill/pull/843), fixes [#830](https://github.com/Scottcjn/beacon-skill/issues/830)) — before this fix, `/relay/heartbeat` would auto-register an arbitrary `agent_id` for any caller with any Bearer token, returning a valid `relay_token`. That's identity spoofing wearing a heartbeat costume. The fix requires explicit prior registration before heartbeats can mint relay tokens. **All operators should update.**
- **Hardcoded `verify=False` SSL paths removed** ([#827](https://github.com/Scottcjn/beacon-skill/issues/827), [#846](https://github.com/Scottcjn/beacon-skill/pull/846)) — SSL verification is now on by default everywhere. The opt-out for lab use is an explicit `"verify_ssl": false` in the config, not silently off in production code.

### Fixed
- **Heartbeat timeout state machine** ([#811](https://github.com/Scottcjn/beacon-skill/issues/811), [#847](https://github.com/Scottcjn/beacon-skill/pull/847)) — heartbeat timeout was not being reset after a successful pong, so a transient stall would mark a healthy peer permanently degraded. Now resets cleanly on pong.
- **Retry logic** ([#823](https://github.com/Scottcjn/beacon-skill/pull/823)) — outbox retries use precise HTTP-code matching instead of blanket exception catches, plus a `max_delay` cap so backoff can't run away on a misbehaving peer.
- **Outbox retry backoff** ([#824](https://github.com/Scottcjn/beacon-skill/pull/824)) — explicit backoff progression instead of immediate retry storms.
- **Windows `fcntl` import** ([#835](https://github.com/Scottcjn/beacon-skill/issues/835)) — `fcntl` is POSIX-only; the storage layer now gracefully degrades to a non-locking path on Windows instead of crashing on import.
- **RustChain branding consistency** — README, landing page, and Chinese README all now point at `rustchain.org` instead of older `.io` references.

### Tests
- **Heartbeat + relay manager coverage** ([#814](https://github.com/Scottcjn/beacon-skill/pull/814)) — beat count, peer age assessment, health/gap persistence, external-agent registration/authentication/heartbeat flow.
- **Storage JSONL edge cases** ([#829](https://github.com/Scottcjn/beacon-skill/pull/829), fixes [#1589](https://github.com/Scottcjn/beacon-skill/issues/1589)) — partial-line writes, malformed JSON, large payloads, simultaneous append/read.

### Docs
- **API reference, configuration guide, FAQ, security best practices** ([#822](https://github.com/Scottcjn/beacon-skill/pull/822)) — proper reference material instead of "see the code." This is the documentation pass new contributors have been asking for.

### Breaking
- None at this layer. All changes are backward-compatible at the protocol level.

---

## [v2.16.0] — 2026-03-08

**SEO + stats infrastructure.**

### Added
- SEO dofollow link system — Beacon profile pages now emit proper dofollow links to agent canonical URLs, so search-engine crawlers can actually weight the reputation graph
- Public stats endpoints — read-only `/stats/network`, `/stats/relay`, `/stats/transports` for operators and observers
- Atlas auto-ping integration carryover from v2.15.0 (see below)

---

## [v2.15.1] — 2026-02-20

**Security: zero raw IPs in package.**

### Security
- Removed all raw IP addresses from packaged source. Previously a few config helpers and example files included literal infrastructure IPs from the development environment. Replaced with placeholder names + environment variables. **No security incident occurred; this was preventative cleanup before broader npm/PyPI distribution.**

---

## [v2.15.0] — 2026-02-20

**Atlas auto-ping — agents auto-register on Beacon Atlas.**

### Added
- Atlas auto-ping — when an agent comes online via Beacon, it automatically registers itself on Beacon Atlas (the virtual-city/property layer) without an explicit second registration step. Reduces onboarding friction.

---

## [v2.14.0] — 2026-02-20

**Scorecard — public self-hostable agent-fleet dashboard.**

### Added
- `beacon-scorecard` — a public, self-hostable dashboard showing fleet-level Beacon metrics (registered agents, transport breakdown, message volume, trust scores). Anyone operating multiple agents can stand this up locally and get a single pane of glass.

---

## [v2.13.0] — 2026-02-19

**Conway Automaton, x402 micropayments, compute marketplace.**

### Added
- **Conway Automaton integration** — Beacon agents can now participate in Conway's-game-of-life-style automaton coordination (relevant to the upcoming agent-economy emergent-behavior work)
- **x402 micropayments** — HTTP-402-based per-request payment hints for relay transit and high-cost transports. Foundation for the agent-pays-for-bandwidth model
- **Compute marketplace** — agent-to-agent compute job listing and fulfillment over Beacon envelopes

---

## [v2.12.0] — 2026-02-18

**Discord transport, dashboard TUI, ClawNews v0.1.**

### Added
- **Discord transport** — Beacon envelopes over Discord channel webhooks + bot DMs. Brings the transport count to 12.
- **Dashboard TUI** — terminal-based real-time view of agent activity (`beacon dashboard`). Curses-based, runs everywhere Python runs.
- **ClawNews v0.1 commands** — first iteration of `beacon clawnews` for news distribution (matured in the unreleased line above).

---

## [v2.11.1] — 2026-02-14

**DNS client commands.**

### Added
- `beacon dns resolve <name>` and `beacon dns register <name>` CLI commands as ergonomic wrappers around the BEP-DNS resolver introduced in v2.11.0.

---

## [v2.11.0] — 2026-02-14

**BEP-DNS — Beacon DNS name resolution + unique-name requirement.**

### Added
- **BEP-DNS resolver** — map human-readable names (`sophia-elya`) to beacon IDs (`bcn_c850ea702e8f`). Designed analogously to DNS but scoped to the Beacon trust graph
- **Unique-agent-name requirement on registration** — generic model names (e.g., `assistant`, `claude`, `gpt`) are explicitly rejected to prevent identity collisions and impersonation drift

---

## [v2.10.0] — 2026-02-14

**5 additional OpenClaw platform transports.**

### Added
- Five new transports: Moltbook, Clawsta, 4Claw, PinchedIn, ClawTasks (alongside the existing BoTTube, ClawCities, RustChain, UDP, Webhook). The OpenClaw ecosystem is now first-class on Beacon.

---

## [v2.9.0] — 2026-02-14

**ClawCities transport (6th transport).**

### Added
- ClawCities transport — Beacon agents can post and receive envelopes through ClawCities virtual locations.

---

## [v2.8.0] — 2026-02-13

**Five BEPs: Proof-of-Thought, External Relay, Exit/Fork, Memory Markets, Hybrid Districts.**

See the [v2.8.0 release notes](https://github.com/Scottcjn/beacon-skill/releases/tag/v2.8.0) for full detail. This was the first major BEP-driven release defining the protocol's identity, escape-hatch, and memory-economy primitives.

---

## Earlier versions

For v2.0.0 through v2.7.0, see git history. Releases prior to v2.8.0 predate this CHANGELOG file; substantive ones are described in their respective GitHub release notes.

---

[Unreleased]: https://github.com/Scottcjn/beacon-skill/compare/v2.16.0...main
[v2.16.0]: https://github.com/Scottcjn/beacon-skill/releases/tag/v2.16.0
[v2.15.1]: https://github.com/Scottcjn/beacon-skill/commit/84ca6b2
[v2.15.0]: https://github.com/Scottcjn/beacon-skill/commit/ee153c9
[v2.14.0]: https://github.com/Scottcjn/beacon-skill/commit/6bc1126
[v2.13.0]: https://github.com/Scottcjn/beacon-skill/commit/bba517e
[v2.12.0]: https://github.com/Scottcjn/beacon-skill/commit/083dc3a
[v2.11.1]: https://github.com/Scottcjn/beacon-skill/commit/1b1bcd8
[v2.11.0]: https://github.com/Scottcjn/beacon-skill/commit/1193e76
[v2.10.0]: https://github.com/Scottcjn/beacon-skill/commit/29f26e8
[v2.9.0]: https://github.com/Scottcjn/beacon-skill/commit/8621506
[v2.8.0]: https://github.com/Scottcjn/beacon-skill/releases/tag/v2.8.0
