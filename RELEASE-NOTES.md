DUBHUB for Windows v2.4.1

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.1.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut.

## What's in this version

New in v2.4.1:
- Set-aside is 75% on every install, automatically — the percent Joshua set on the Linux edition, applied at setup and to older installs on next open (no prompt; money and trades untouched). Before this fix a fresh install swept $0.00 from every win and showed no set-aside at all. Home always shows SET ASIDE now, even at $0.00.
- Every governing number is a worker's decision set directly from the record: the edge analyst owns the pick gates' edge demand, a governor analyst owns each lane's risk values, and the allocation analyst sets sizing directly — no fixed bars, caps, steps, or ranges; only arithmetic and physical bounds stand. Every change is recorded with before/after and evidence.
- Polymarket keeps its turn: a long one-minute check no longer starves the Polymarket lane, and one failed request no longer freezes it.
- The Accounts tab shows accounts and their balances only, at a larger readable size.
- Money now lives per platform (from v2.4.0): Kalshi, Polymarket and Coins each have their own paper balance and set-aside; the Learning screen is an interactive map.

- The same program as the Linux edition: one shared codebase, with every platform difference in a single platform layer — wallet Home, Trades, Accounts, Learning, Work, Settings, the phone deck with QR, and the coordinator → platform teams → per-pick teams architecture.
- The background watcher runs through Windows Task Scheduler, created by the installer.
- A Linux DUBHUB database file opens in the Windows build as-is; no conversion needed.
- Real-money mode (Windows): per-lane typed unlock, a second typed confirmation before a lane's first real order, a red REAL MONEY MODE banner on every screen while any real lane is on, and a separate real ledger — paper and real records never mix. Keys are entered on that computer only and stored in Windows' own encrypted storage (DPAPI), never in the database and never in logs. Where a venue lets the app check (Binance.US, Coinbase), a key with withdrawals enabled is refused.
- Wired venues for real mode: Kalshi, Polymarket (the current live SDK), Kraken, Binance.US, Bitstamp, Gemini, Coinbase. Signing was verified against the venues' own published test vectors, and every real-order path passed a code audit plus mocked-venue tests. The phone deck has no code path to a real order.
- Security: the applicable items from the project's security checklist were applied and documented in windows/REALMODE-AUDIT.md.

The test suite for this version runs 871 tests; the set-aside fix, the edge analyst, the governor worker, and the Accounts rework each carry their own passing tests, including a simulation proving a $2.00 win at 75% sets exactly $1.50 aside and a later loss cannot touch it. No real order has been placed with this build; live-fire verification on a real account is a separate, deliberate step.

SHA-256 (DUBHUB-Setup-v2.4.1.exe): 9478b3827c1bf442d89ef6ed66b827ad8da9ddf0fb4661078d860359aa6f6b50
