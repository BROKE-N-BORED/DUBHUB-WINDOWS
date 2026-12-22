DUBHUB for Windows v2.4.10

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.10.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut. Your existing paper accounts and records carry over.

## What's in this version

New in v2.4.10 (the exact same program as the Linux edition):
- The records keeper can catch up again. The keeper is the worker that tidies the program's own record — archiving finished work logs, sweeping out exact duplicate copies, and keeping the record's size under control. Two measured defects are fixed. First, the size of each cleanup slice is set from the crew's own measured record of how long a row takes on this computer's disk, but the size only ever shrank: fitted down small while the disk was busy, it never grew back when the disk went idle, and each pass ran just one slice per family, so finished work logs piled up faster than the passes could ever drain them. The size is now fitted in both directions from the same measured record, and a cleanup pass keeps slicing in rounds while the last round still moved rows and the pass's own time budget has room — the round that moves nothing is the caught-up round. No fixed row limit was substituted: the slice size is still the measured fit, and a pass still can never stall a trading cycle. Second, the sweep that removes exact duplicate copies first demanded a full-database integrity check plus a full foreign-key check; on a large record (2.3 GB on the Linux PC) that check read over 14 GB without finishing in twenty minutes, so the sweep never ran at all. The sweep now checks the way the daily pass already does: on a small record the full check stays; on a large one it reads the rotating verification's verdicts for just the tables the sweep can touch — each of those tables was already read end to end, row by row, with its counts reconciled and its own foreign keys checked. The sweep still verifies before it removes, still takes its verified backup first, still re-hashes every row inside the removal, and still removes exact copies only — and if the check fails, the sweep stands down and the refusal is now written into the audit record instead of just being returned to whoever asked. Retention windows, the archive format, rollup counts, money paths, the trading lanes and the pick-sizing worker are untouched. Proof: four new tests fail on v2.4.9 and pass here, and the full suite shows no new failures against the v2.4.9 baseline.

New in v2.4.9:
- A figure in the program's built-in changelog was corrected: the sizing worker's labelled proven-positive fixture record sizes $3.57, not $9.31 as the v2.4.8 notes said. No program code changed in v2.4.9.

From v2.4.8:
- One sizing worker now decides how much every binary pick is worth, from that pick family's own settled record and nothing else. The size trusts the pick's edge only up to the record's own lower bound — a thin or losing record earns a size of $0, and the pick is refused with the record's numbers written on it. A proven record earns real size the same way. The three old sizing routes are gone: no more sizing against a $1,000 account allowance instead of the platform's own cash, no flat fractions, no fixed "evidence factors." On the program's own history this matters: one pick that was sized at $91.43 under the old math (and lost all of it) sizes to $0 under the new math, and a replay of all 36 settled binary picks moves the book from −$57.19 to −$14.64.
- Families whose own graded record is negative stand down through the sizing math itself — they stop risking money until new measured evidence earns size back. Nothing fakes activity.

From v2.4.5–v2.4.7:
- The architecture picker's takes now reach the lanes: each lane re-judges a nominated market on its own live path, after fees, at its own worker-set bar — a take becomes a trade, or a refusal with the reason recorded. Before this, thousands of recorded takes went nowhere.
- Coin families with proven-loser records stand down by their own evidence, and the coin packet record was rebuilt (packets v3) with a regime worker reading the market's actual state.

Everything from v2.4.2 and earlier still stands:
- Set-aside is 75% on every install, automatically. Home always shows SET ASIDE.
- Every governing number is a worker's decision set from the record — no fixed bars, caps, or steps; only arithmetic and physical bounds stand.
- Money lives per platform: Kalshi, Polymarket and Coins each have their own paper balance and set-aside.
- The Accounts tab shows accounts and their balances only, at a readable size.
- The same program as the Linux edition: one shared codebase — wallet Home, Trades, Accounts, Learning, Work, Settings, the phone deck with QR, and the coordinator → platform teams → per-pick teams architecture.
- The background watcher runs through Windows Task Scheduler, created by the installer.

Paper money only. No real orders, no keys, no deposits. No profit or trading edge is proven.
