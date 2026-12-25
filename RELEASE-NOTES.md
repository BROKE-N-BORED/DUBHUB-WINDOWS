DUBHUB for Windows v2.4.5

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.5.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut. Your existing paper accounts and records carry over.

Installer SHA-256: e885c394b65325efe6ff65c8a488902b0ab1c2dc1d95d8916de6aace9f8f3dfd

## What's in this version

New in v2.4.5 (the exact same program as the Linux edition):
- The architecture picker's takes now reach the lanes. The picker layer picks only, by design, and records its decisions — but the lane execution step that turns a recorded "take" into a trade was never built, so thousands of recorded takes went nowhere. That step now exists: a worker fired from the coordinator cycle reads every recorded take with no execution row yet and hands each to its platform lane's own existing execution path — Kalshi through its one-market pass, Polymarket through its lane execution, Coins through the same saved-scan judging the lane itself uses. The pick is a candidate, not an order: the lane re-judges it on the current real book, after fees, at the edge analyst's current worker-set bar — the same gates a direct lane pick must pass. Every outcome is recorded, one row per decision: executed (with the pick recorded), refused (with the lane's own reason), or closed (market gone, take stale, or the step failed — the failure is recorded too, never silently dropped). The picker's old hard-coded 1% gross bar is gone; judging is after fees at the analyst's bar, like everything else.

New in v2.4.4:
- The core job, measured honestly: every dataset on hand was mined for setups with a genuine out-of-sample, after-fee positive edge, split declared before fitting. No lane has a proven positive edge on the data on hand — Polymarket taker flow, maker-style entries, Kalshi's 15-minute model, and coin trend/momentum and regime entries all lose after fees on held-out data. Nothing dresses that up as an edge.
- A third packet file (packets v3) imports over v1+v2 with cells re-measured on the real records; where cells measured prices running ahead of outcomes, chances correct down by the measured bias, and counters must prove themselves on held-out rows before they steer (the 0.10–0.20 Polymarket band's counter proved as a stand-down; the 0.00–0.05 band's did not hold and shipped no counter). Positive cells are never touched. No new Polymarket fit was issued — it did not beat the price held-out.
- The coin regime consumer now exists: where a coin's regime fit never beat its base rate and the cell's measured forward return is negative, that headwind joins the costs a campaign must clear, recorded on the campaign. Regime packets still do not steer entries.
- Two audit fixes from the unshipped v2.4.6 line are included (Polymarket discovery resumes its rotation instead of restarting at page one; the edge analyst records its own errors), and this build carries the v2.4.3 fixes (Polymarket pacing, Kalshi longer-judging slices) — there was no standalone v2.4.3 build.

Everything from v2.4.2 and earlier still stands:
- Polymarket timing is measured, not guessed: the lane times every request it already makes, and a worker derives its call budget, pacing and page size from that record.
- Negative packet evidence is learned from and countered, one direction only; positive evidence is never inverted.
- Alerts and workers run on events, not fixed waits; the old waits remain only as named backstops.
- Set-aside is 75% on every install, automatically. Home always shows SET ASIDE.
- Every governing number is a worker's decision set from the record — no fixed bars, caps, or steps; only arithmetic and physical bounds stand.
- Money lives per platform: Kalshi, Polymarket and Coins each have their own paper balance and set-aside.
- The Accounts tab shows accounts and their balances only, at a readable size.
- The same program as the Linux edition: one shared codebase — wallet Home, Trades, Accounts, Learning, Work, Settings, the phone deck with QR, and the coordinator → platform teams → per-pick teams architecture.
- The background watcher runs through Windows Task Scheduler, created by the installer.

Paper money only. No real orders, no keys, no deposits. No profit or trading edge is proven.
