DUBHUB for Windows v2.4.2

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.2.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut.

## What's in this version

New in v2.4.2 (the fix-everything merge — the exact same program as the Linux edition):
- Polymarket timing is measured, not guessed: every request is timed, and the lane's call budget, pacing and page size are derived from its own recorded timings. A stalled reply body is now cut at the request's budget, so one slow answer can no longer hold the lane for minutes.
- The records pass is time-bounded from its own measured cost, and the window is a viewer while the watcher works — the two no longer claim the same minute-cycles from each other on one disk.
- Packet learning from the real record: negative packet cells correct chances down and can earn proven counters (extra demand, or standing the cell down) on a held-out slice; positive data is never inverted. The Polymarket/coins packet file (8,321 cells, 37.7M samples) ships in the program, with a worker that verifies the shipped data against its sources.
- Workers run on events, not timers: settlements and gradings fire the analysts, history crew and Librarian in the same pass; database maintenance runs on measured size thresholds; lane errors and pause expiries alert at the moment they happen. The old 10-minute cadences remain only as named backstops.
- Database growth is handled: evidence is kept, rollup rows are archived compressed beside the database with counts and hashes verified, and free pages are reclaimed in bounded slices.
- The legacy exit-approval apparatus is removed entirely — planned sells follow the trade's own plan and read no permission table — and the governor's invented $1,000 allowance fallback is gone: a missing allowance now alerts and skips instead of inventing a number.
- The Learning screen is redesigned: three large per-platform cards first (plain words), the detailed scores behind a Details button, and the map opens as one box per platform.

From v2.4.1:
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

The test suite for this version runs 900+ tests; the set-aside fix, the edge analyst, the governor worker, and the Accounts rework each carry their own passing tests, including a simulation proving a $2.00 win at 75% sets exactly $1.50 aside and a later loss cannot touch it. No real order has been placed with this build; live-fire verification on a real account is a separate, deliberate step.

SHA-256 (DUBHUB-Setup-v2.4.2.exe): 44b1b9cc4389b47dbdc5d92e681ff97343834dcf92492778ed0a36b343b5e11c
