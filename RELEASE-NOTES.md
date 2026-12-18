DUBHUB for Windows v2.2.0

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.2.0.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut.

## What's in this version

- The same program as the Linux edition: one shared codebase, with every platform difference in a single platform layer — wallet Home, Trades, Accounts, Learning, Work, Settings, the phone deck with QR, and the coordinator → platform teams → per-pick teams architecture.
- The background watcher runs through Windows Task Scheduler, created by the installer.
- A Linux DUBHUB database file opens in the Windows build as-is; no conversion needed.
- Real-money mode (Windows): per-lane typed unlock, a second typed confirmation before a lane's first real order, a red REAL MONEY MODE banner on every screen while any real lane is on, and a separate real ledger — paper and real records never mix. Keys are entered on that computer only and stored in Windows' own encrypted storage (DPAPI), never in the database and never in logs. Where a venue lets the app check (Binance.US, Coinbase), a key with withdrawals enabled is refused.
- Wired venues for real mode: Kalshi, Polymarket (the current live SDK), Kraken, Binance.US, Bitstamp, Gemini, Coinbase. Signing was verified against the venues' own published test vectors, and every real-order path passed a code audit plus mocked-venue tests. The phone deck has no code path to a real order.
- Security: the applicable items from the project's security checklist were applied and documented in windows/REALMODE-AUDIT.md.

Tested before release: 761 tests ran, all passed (19 skipped). No real order has been placed with this build; live-fire verification on a real account is a separate, deliberate step.

SHA-256: 444112ed624da916098b5fdedab880a3f4164f1e00c0382e4dcf8c4e22578e5b
