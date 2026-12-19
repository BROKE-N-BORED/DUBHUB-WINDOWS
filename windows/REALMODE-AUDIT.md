# Real-money mode — audit and verification record (Windows build)

Scope: the real-money mode added to the Windows build only, per
Joshua's Dec 18, 11:03 AM EST order. The Linux build and shipped
v2.2.0 are unchanged in behavior: every real-mode state change is
gated on `platform_layer.IS_WINDOWS`, checked dynamically at call
time, and the paper modules never import the real path.

NO real order was placed during this build. No funded account
exists. Live-fire verification is a later, separate step requiring
Joshua's go-ahead on the actual Windows machine.

**Dec 18, 4:46 PM EST correction (Joshua):** the typed unlock
phrases in the first build (`ENABLE REAL <LANE>`, `FIRST REAL
ORDER <LANE>`) were friction he never asked for. Real mode now
works exactly like paper mode, only with real money: ONE Paper /
Real switch at the top of the app is the only control. Flipping it
to Real turns every lane on at once, shifts the whole app theme
red, and puts the words REAL MONEY on screen; flipping it back
restores paper. No typed commands or special phrases exist
anywhere in the flow — the audit script proves it mechanically
(check 8 below). Everything else in this record — the gates inside
the execution path, the ledger, the vault — is unchanged.

## Pass (a) — unit/integration tests, mocked venues

`tests/test_realmode.py` (27 tests, all passing; the window switch
test runs under `AGENT_FARM_QT_TESTS=1` like the other window
tests) with injectable transports and a fake DPAPI transform:

- Mode gates: fresh install is paper; the top switch
  (`set_app_mode`) flips every lane real at once and back; the
  first real order after a flip needs nothing typed; flipping a
  lane off stops only its orders; a dedicated test proves no
  typed-phrase API or phrase text survives in any package source;
  halt blocks and persists; every mutator refuses off Windows.
- Theme: the paper and real stylesheets differ (real = paper plus
  a full red override layer), the painted backdrop differs
  between modes, and a window test clicks the actual top switch
  and proves mode, switch text (PAPER / REAL MONEY), banner,
  stylesheet, and backdrop all flip together and back.
- Vault: secrets never stored in plaintext (vault file contains
  only DPAPI ciphertext + public metadata); redaction scrubs secret
  values and their base64 forms out of error text.
- Signing known-answer vectors: Kraken (Kraken's own published docs
  example, byte-exact), Binance.US (Binance's published docs
  example, byte-exact), Kalshi RSA-PSS signature verified against
  the generated key's public half; Coinbase JWT has an ES256
  hand-rolled path with a PyJWT fast path.
- Execution through every gate in order, with a recording fake
  transport: stale price refused after the book read and before any
  POST; unknown outcome marks the order 'unknown' AND halts real
  mode; idempotent retry with the same client_order_id sends one
  POST; Binance.US key with withdrawals enabled is refused;
  Kraken order construction carries ordertype=limit + userref;
  Polymarket order construction proven against an injected fake
  SDK; stop-all-real cancels open orders.
- Ledger separation: real orders land only in
  `agent-farm-real.db`; the paper `agent-farm.db` is not created
  or touched by the real path.

## Pass (b) — code audit of every path to a real venue call

`windows/audit_real_paths.py`, run against the tree: **AUDIT
PASSED** (all 10 checks). It proves mechanically:

1. Only `agent_farm/realexec.py` imports a venue client module.
2. Gate order inside `place_real_order`: IS_WINDOWS ->
   check_order_allowed -> _client_for -> check_key_permissions ->
   _fresh_quote -> _bounds_ok -> record_order ('sending') ->
   _submit.
3. Paper modules (trading/core/money/polymarket/architecture/
   coordinator/phone_deck) import no real-path module.
4. The phone deck contains no real-mode symbol, route, or import;
   its POST routes remain exactly /refresh, /ask, /stop, /resume.
5. No withdrawal endpoint or withdrawal function exists anywhere
   in the venue layer (the word "withdraw" appears only in refusal
   wording and the permission reads: Binance.US
   `enableWithdrawals`, Coinbase `can_transfer`).
6. Every realmode mutator calls `_require_windows`.
7. keyvault stores only `CryptProtectData` output.
8. No typed unlock phrase exists anywhere in the package sources
   (the phrase functions, the confirmation exception, and both
   phrase texts are gone); the top Paper/Real switch is the only
   real-mode control.

## Pass (c) — paper↔real parity

The decision layer is literally shared: paper and real consume the
same pick intent produced by the same coordinator -> platform
teams -> per-pick teams. `ParitySeamTests` proves the seam: for a
recorded intent, the venue receives exactly the intent's symbol /
side / qty / price, and the real-ledger row mirrors the intent
field-for-field (symbol, side, qty, price, dollars, pick_ref). The
only added field is the venue's own order id. Sizes and records
cannot diverge between modes except in execution, by construction:
there is one intent format and one choke point.

## U42 applicability (Joshua's 20-attack list, Dec 16)

| # | Attack | Applies? | Handling |
|---|--------|----------|----------|
| 1 | Auth checks at the action, not just middleware | Yes | Gates live inside `realexec.place_real_order`, not only in the GUI; the watcher shim re-enters through the same function |
| 2 | Exposed .git / source control in package | No | Package ships the built app tree only; no .git present (verified in staging listing) |
| 3 | Public storage buckets | No | No buckets anywhere in the design |
| 4 | Trusting client-supplied prices | Yes | Fresh venue book re-fetched at order time and checked against the plan's max/min bounds; stale = refused, recorded |
| 5 | Credential stuffing / login surface | No | No login surface; venue-side concern only |
| 6 | Database exposed publicly | Yes | Both DBs are local files; the phone deck never serves DB content and binds LAN-only |
| 7 | Third-party script/CDN integrity | Yes | No remote scripts; the deck page is self-contained; all wheels pinned by version in the build script |
| 8 | SMS pumping | No | No SMS anywhere |
| 9 | Prompt injection (untrusted content is data) | Yes | Market/model content never becomes a command; real mode is controlled only by the app's own top Paper/Real switch, on the machine itself, in the GUI — no message, command, or market content can flip it; execution still passes the same gate functions inside `place_real_order` |
| 10 | Token/secret strength, secrets out of code | Yes | Deck token is 128-bit per session; keys live only in DPAPI; secret scan of the package found no key material |
| 11 | Race conditions / idempotency | Yes | File locks via the platform layer; client_order_id idempotency at the venues + a 'sending' ledger row written before the call; transactional SQLite writes |
| 12 | Account pre-hijacking | No | No account creation |
| 13 | Subdomain takeover | No | No DNS surface |
| 14 | SSRF | Yes | Venue hosts are a hardcoded allowlist inside the clients; Ollama base is the user's own local config |
| 15 | Path traversal | Yes | Vault/ledger paths are fixed names inside the data dir; backup/restore keeps its existing validation |
| 16 | Password-reset poisoning | No | No password reset flow |
| 17 | Production source maps | No | No web bundle; note: the portable build ships readable .py source (it is the user's own machine and the Linux build ships the same way) |
| 18 | Clickjacking | Yes | The deck already sends X-Frame-Options: DENY and CSP frame-ancestors 'none' |
| 19 | Open redirects | No | The deck serves fixed routes only |
| 20 | User enumeration | No | No login; deck auth failures are generic and rate-limited |

## Per-platform wiring status

- **Kalshi — wired.** API key id + RSA-PSS signing per official
  docs; balance/book/orders/cancel implemented. Kalshi's API has
  no withdrawal endpoint at all (trade-only by platform design).
- **Polymarket — wired through the live SDK.** Adapter targets
  `py-clob-client-v2` 1.2.3 (bundled in the package); the archived
  py-clob-client is NOT used. If the SDK fails to import on the
  target machine, the lane reports unavailable with the reason and
  stays paper — never a fake path.
- **Kraken — wired.** HMAC-SHA512 signing (known-answer verified);
  spot limit orders with userref; setup instructions require a
  trade-only key (Kraken exposes no permissions read, so the check
  there is instructional — stated honestly).
- **Binance.US — wired, with a hard check.** The app reads the
  key's own API restrictions and REFUSES a key with withdrawals
  enabled.
- **Bitstamp — wired.** v2 HMAC-SHA256 auth; Bitstamp exposes no
  permissions endpoint, so trade-only is enforced by setup
  instruction; no withdrawal call exists in the client.
- **Gemini — wired.** Base64 payload + HMAC-SHA384; setup requires
  the Trader role (which cannot withdraw); no permissions endpoint
  is exposed, noted honestly.
- **Coinbase Advanced Trade — wired, with a hard check.** ES256
  JWT per request; the app reads key_permissions and REFUSES a key
  that can transfer.

## Key storage design

Keys are entered in the app (Settings -> Real money, Windows only)
and stored only in `key-vault.json` inside the data dir, as DPAPI
ciphertext (`CryptProtectData`, app-specific entropy, UI
forbidden) plus non-secret metadata (public id, SHA-256
fingerprint, timestamp). Secrets never enter SQLite (either
ledger), never enter a log (all realexec errors pass through
`redact()`, which scrubs every stored secret value and its base64
form), and are never transmitted anywhere except as request
signatures to the venue itself.

## Phone-deck restriction proof

`phone_deck.py` is untouched by the real-mode work. Its POST route
set is exactly {/refresh, /ask, /stop, /resume}; the audit script
and `PhoneDeckRestrictionTests` both grep the module and prove no
real-mode symbol or import exists there. Real order placement from
the phone is impossible; the deck's confirmed Emergency Stop
pattern is unchanged (and on Windows the app's stop also halts
real lanes, which is a stop, not an order).
