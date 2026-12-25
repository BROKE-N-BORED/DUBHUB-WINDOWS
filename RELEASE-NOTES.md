DUBHUB for Windows v2.4.15

One coordinator with a hive under it, on your own Windows computer. It checks Kalshi, coins, Polymarket and price gaps by itself, tests trades with fake money, records and grades everything, and does real file work you give it.

Paper by default. Real-money mode is built in and stays off until it is deliberately turned on, lane by lane, inside the app. No profit is proven.

## Install

Download DUBHUB-Setup-v2.4.15.exe and double-click it. No terminal. It installs the program, its icon, and the background watcher setup (the watcher starts turned off — the Settings switch turns it on). Then open DUBHUB from the Start menu or the desktop shortcut. Your existing paper accounts and records carry over.

Installer SHA-256: 6d53ca53774da4bc0046c0e676596b1dd434d0a7f4ecd69cd4209a5a23b14865

## What's in this version

New in v2.4.15 (the exact same program as the Linux edition) — the hard reset, and fresh builds start fresh (Joshua's order, 2026-12-24):
- What was missing: the program had no way to reset everything and start over, and a new build installed over an old one carried the old book across — trades, proof records, learned parameters and all — so "starting over" was never actually available. Two doors, one machinery. (1) A Hard Reset control in Settings, beside the Emergency Stop card: one plain-words confirm ("Wipe the whole book and start again with $1,000 fake money?"), the window stops the background watcher first and puts it back the way it was afterwards. (2) A version stamp: a book now carries the version of the build that created it, and when the program first runs under a different version — the watcher's start and the window's start both check, before any cycle or screen touches the book — the book starts fresh on its own, no confirm. A downgrade is a change too and is treated the same. The check fires once per change; a same-version restart never wipes; a book with no started money is only stamped.
- Either way, the wipe is never first: the current database is archived with the SQLite backup API into the backups folder, and the archive must open, pass its integrity check and read back the same money as the live book before a single row is deleted; if the archive cannot be proven, nothing is wiped, and on the version-change path the program stops itself and records the refusal instead of trading on the wrong book. The wipe deletes every row of every table, then rebuilds the farm and runs the first-install one-click setup itself — $1,000 fake money — so a fresh book is exactly the book the first day produced: one $1,000 allowance, 0 finished, $0 set-aside, no proof records, no learned parameters, the set-aside at 75%. Every reset is on the record three ways: a process event, a last-reset note in the new book, and the archived database itself. One consequence stated plainly: restoring a backup made by an older build brings back a book stamped by that build, so the next program start after a restore starts fresh from it the same way, with the restored book archived first.

New in v2.4.14 — the registered Kalshi lanes are judged by their whole record again:
- What was wrong, measured on the Linux PC: the T-12m lane evaluated every BTC 15-minute window put in front of it (170 decisions with edges recorded between 2026-12-21 and 2026-12-24) and produced no signal after 2026-12-21 06:33, because the edge analyst had moved the lanes' shared edge bar from 3.9 cents to 16.8 cents that morning and no evaluated window afterwards offered more than 14.7 cents. The move itself was the analyst working as designed; the defect is what it was allowed to see — nothing in the program ever graded a refused shadow decision, so the analyst's record held taken trades only, and a taken-only record seals: once raised, the bar could never come back down, whatever the refused windows went on to do.
- Two repairs, both in the learning ledger; no analyst criterion, bar, sizing rule or number changed. (1) A refused Kalshi decision is now graded counterfactually once its window's settled result is recorded — the same would-be arithmetic the program already grades Polymarket candidates with, at the decision's own recorded terms. Unsettled windows and no-model decisions stay ungraded; no grade is invented. (2) The ledger stamps each decision with the bar recorded on the decision itself — the analyst's value in force when it judged — instead of the registry's static 3-cent parameter.
- Replaying the analyst's unchanged computation over the completed record (all 749 refusals graded, 100% covered by a settled window): the record totals best at a 4.1-cent bar, +2.1991 per contract over 180 admitted, against +1.6146 over 5 admitted at the current 16.8 cents — so at its next review the analyst will set the bar where the completed record indicates; this build does not set it. The honest counterweight, measured the same way: the refused windows since 2026-12-21 would have LOST in total at the registered 3-cent bar, and the completed record at exactly 3.0 cents totals -3.6743 over 265 admitted. Unsealing the evidence path is not a claim the strategy is good; it restores the forward paper test the lane exists to run. T-12m's size stays governed by its per-$ proof record (v2.4.12) and T-10m still stands down in sizing on its own record.

New in v2.4.13 — fetch robustness: one transient network failure no longer ends a whole check on the Kalshi and Polymarket lanes:
- Measured on the program's own record for 2026-12-24: the longer Kalshi lane's single markets page is about 596 KB and failed 10 of 278 completed attempts that day; Polymarket's discovery pages failed 23 of 122. The network path itself was flaky — no build can repair that. What the build owned was the amplification: one attempt per check, no retry, and on the Kalshi path no whole-request budget at all.
- The Kalshi getter now reads its body in chunks against a hard 30-second whole-request budget (the socket inactivity bound stays 15 seconds), and a body ending short of its stated length is raised as the incomplete-read error it is.
- A transient transport failure — a reset, a read timeout, a reply cut short — is retried inside the call, at most 3 attempts in all, on both lanes. Every attempt is counted in the same persisted budget as any other request, and a retry starts only when that machinery grants it. A 429 is never retried (it opens the timed pause at once, as before), an HTTP answer is never retried, and a budget refusal is never retried.
- Incomplete reads are now classified as the transient network failures they are in all three fetch handlers, so the failure is recorded on its ledger row with its cause instead of escaping raw and leaving the row "attempted" forever. No trading logic, sizing, governor, strategy or money code touched.

New in v2.4.12 — the binary lanes can earn their way back in:
- The sizing worker's family record let a family's settled live record govern whenever any live sample existed, so a family whose record's lower bound sat at or below zero stood down, placed nothing, and its record could never change — a permanent $0 by construction. The escape hatch was dead twice over: the per-dollar proof branch fired only for a family with no live samples at all, and the marker a proof record needs was written by no writer in the program. Both halves are fixed: the proof book now has its per-dollar writer (a genuine replay or live-forward test recorded as the per-dollar sample it actually measured, with the bound computed by the sizing worker's own estimator), and the hand-off now works — while a family's live bound is not positive, a per-dollar proof record with a positive lower bound governs at proof size so the family rebuilds a live record; the live record takes over again the moment its own bound turns positive. No edge is invented: a family with no positive per-dollar proof record stands down exactly as before, and on the current book that is still every binary family.

Carried in from v2.4.10 and v2.4.11 (no standalone Windows builds of those two; their changes live inside this one):
- v2.4.11: the coordinator stopped dying on a stale snapshot — when a records-keeper commit lands mid-compile, the coordinator now rolls back and runs the pass once more from the fresh snapshot, with the recovery written to the record.
- v2.4.10: the records keeper's storage slices can catch up again — slice sizes now fit in both directions from the measured record and a pass keeps slicing while a backlog remains; the duplicate sweep's gate no longer demands a full-database check that could never finish on a large record.

New in v2.4.9 — a documentation-only release:
- The built-in changelog shipped inside the v2.4.8 package carried a wrong figure in its proof notes: it said the sizing worker's proven-positive fixture record sized $9.31, where the shipped test actually asserts $3.57 (7 contracts) on $94.185 of platform cash. This release corrects that figure. No program code changed from v2.4.8 — only the version strings and this changelog correction.

Carried in from v2.4.8 (there was no standalone Windows v2.4.8 build; its changes live inside this one):
- One sizing worker now decides the size of every binary pick, and the three old sizing routes are gone from the live paths. The worker sizes from the family's own measured record and nothing else — the settled per-dollar returns after fees, trusted only up to the record's own lower bound. A stand-down is a sizing outcome, not a gate: where a family's measured record earns no size, the pick is refused with the record's numbers written on it. Every sized or refused pick carries the full sizing record on it.

New in v2.4.7 — the fixes from the 2026-12-20 debug/bottleneck audit:
- Gate collapse repaired: learned edge settings on the Linux PC had run to a one-point ATR band, 0.0 spread ceilings, a $244M coin volume floor and a $31k Polymarket liquidity floor — gates so tight nothing could pass. Sane bounds now bind every read and every set of those learned values, and stored values are repaired on first read.
- Learning dead ends opened: the learning adjustment could never qualify capital (hard-coded off) and the picks consecutive-loss brake was computed and then hard-coded off. Both now work as designed.
- Polymarket HTTP errors are diagnosable from the program's own logs: a non-429/403 error was logged as a bare status, so the HTTP 422 loop could not be diagnosed. The endpoint, status and a bounded response-body snippet are now recorded.
- Watcher failures are written down: a coordinator failure was swallowed silently, and a stalled cycle left no record of where it stopped. Both are now recorded.
- Database indexes added: the aggregate queries the audit/monitor run had no indexes; the ensure-schema paths now create them on existing databases too.
- This version also folds in the two audit fixes from the unshipped v2.4.6 line — most importantly Polymarket discovery now pages through Gamma's keyset endpoint (plain offset paging is rejected past a window with HTTP 422, which had deadlocked discovery on the Linux PC): the cursor persists across checks, and a validation error on a resumed page resets the position and refetches the top page in the same check. There was no standalone v2.4.6 build; its fixes live inside this one (and two of them already rode in v2.4.4).

New in v2.4.5:
- The architecture picker's takes now reach the lanes: the lane execution step that was never built now exists — each recorded take is handed to its platform lane's own execution path and re-judged on the current book, after fees, at the analyst's worker-set bar. Every outcome is recorded: executed, refused with the lane's reason, or closed — never silently dropped. The picker's old hard-coded 1% gross bar is gone.

New in v2.4.4:
- The core job, measured honestly: no lane has a proven positive edge on the data on hand — every family loses after fees on held-out data, and nothing dresses that up as an edge.
- Packets v3 imports over v1+v2 with cells re-measured on the real records; chances correct down by measured bias where prices ran ahead of outcomes, and counters must prove themselves held-out before they steer (one Polymarket band proved a stand-down; another's negative record did not hold and shipped no counter). Positive cells are never touched.
- The coin regime consumer now exists (measured headwinds join campaign costs; regime packets still do not steer entries), and this build carries the v2.4.3 fixes — there was no standalone v2.4.3 build.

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
