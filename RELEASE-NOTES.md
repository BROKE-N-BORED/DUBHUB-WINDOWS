DUBHUB for Windows v2.4.4

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.4.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut. Your existing paper accounts and records carry over.

Installer SHA-256: a43dda01f2ded8ca397c23f937d2c91fea0ce400fa3bbc007c14ec642ec4f043

## What's in this version

New in v2.4.4 (the exact same program as the Linux edition):
- The core job, measured honestly: every dataset on hand was mined for setups with a genuine out-of-sample, after-fee positive edge, with the train/test split declared before fitting. The result: no lane has a proven positive edge on the data on hand. Polymarket taker flow loses on the held-out slice of the full record, maker-style entries lose once a fill requires the price to actually trade down to the limit, Kalshi's 15-minute model does not beat the ask out-of-sample, and coin trend/momentum and regime-conditioned entries lose after fees on all ten coins. Nothing in this version dresses any of that up as an edge.
- What the evidence did earn, wired in: a third packet file (packets v3) imports over v1+v2, with cells re-measured on the fitting slice of the real records — Polymarket's full row-level record and the Kalshi 15-minute band cells from the Linux PC's own settled windows. Where those cells measured prices running ahead of outcomes, chances now correct down by the measured bias through the existing packet worker, and counters must still prove themselves on held-out rows before they steer: the 0.10–0.20 Polymarket band's counter proved as a stand-down, while the 0.00–0.05 band's negative record did not hold out-of-sample and correctly shipped no counter. Positive cells are never touched by this mechanism. No new Polymarket fit was issued — it did not beat the price on the held-out slice.
- The coin regime consumer now exists: campaign judging reads the regime packets by the packets' own basis, and where a coin's regime fit never beat its own base rate out-of-sample and the matching cell's measured forward return is negative, that measured headwind joins the costs a campaign's move must clear, recorded on the campaign. A proven or neutral cell changes nothing. The regime packets still do not steer entries — their own evidence says they do not deserve to.
- Two audit fixes from the unshipped v2.4.6 line are included: Polymarket discovery now resumes its rotation where the last check stopped instead of restarting at the first page every check, and the edge analyst's review records its own errors instead of swallowing them.
- This build also carries the v2.4.3 fixes (Polymarket request pacing and Kalshi longer-judging slices) — there was no standalone v2.4.3 build; its fixes live inside this one.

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
