# Changelog

## 2.2.0
- Home is a wallet: the big number is the total balance now (cash free, in trades at current value, set aside from wins), with your trade history newest first on the same screen.
- Every trade shows its chances in plain words — the model's, the corrected one, and the market price — plus why it was bought, the contract math, and what it wins or loses after fees.
- Set aside tells the truth: sweeps on or off and where the percent came from, and the coordinator carries out set-aside commands ("pause set aside", "set aside 10%") and answers set-aside questions from the real record.
- The coordinator now compiles everything — all platforms, all trades, the money, each lane's record — and distributes it to each platform's analyzer team and pickers before any pick is judged. Analyzers only analyze, pickers only pick, the records crew only works the history, and every open pick has its own team watching it.
- Historical data packets are loaded as per-platform reference tables (settled Kalshi windows, resolved Polymarket markets, coin history). Measured before and after: the recalibrated chances do not beat the market price out of sample, so the packets stand as reference and do not steer picks.
- Maker quotes and complete-set (Yes+No under $1) checks run as their own paper lanes, in their own ledger. Cross-platform gaps are watched only.
- Sizing runs through one governor: calibrated fractional Kelly with a per-trade cap, drawdown taper and loss-streak cooldown. There is no daily-loss stop.
- Accounts screen added. Work leads with the newest analysis or decision job; grading finished trades is one counted bookkeeping line.
- Fake money only. No real orders, no keys, no deposits. No profit or trading edge is proven.

## 2.1.0
- Home is one living screen: Bitcoin price and countdown, one money bar where every dollar is, open and finished trades, price chart, hive, past markets, Refresh now and automatic updates.
- Worth uses real buyers through the whole trade size with exit fees out. Waiting to buy is separate from bought, old or unknown prices say so, and closed trades wait plainly for the result.
- Trades filters count only what they show. Actual trades are visual tiles; passed-on checks are one plain breakdown. Open a trade for its plan, win and lose amounts, separate chance numbers, record, plan changes and Stop this trade.
- Work is a clickable hive map with real saved crew work and plain file jobs. Settings shows what is on and today.
- Sizing has no arbitrary dollar floor. Caps and test sizes are shown and changeable. Fake money only; no profit or trading edge is proven.

## 2.0.0
- Four screens: Home, Trades, Work, Settings. The old tabs, tree, empty bases, forms before trades and duplicate status are gone from the window.
- One fake allowance for Kalshi, coins, Polymarket and price gaps. Old separate cash is retired by a migration that keeps every trade and record row; cash plus open trades plus set-aside wins equals worth.
- A pick that passes every gate gets a real size or is refused plainly. The hidden small binary budget is gone. Learning runs with code-set defaults, no settings to type, and history has a reserved share of requests.
- One visible coordinator and hive: trading, coins, price gaps, work, templates, records and learning leads, each with its core crew. File jobs are real jobs with real files; questions never trade.
- DUBHUB everywhere you can see. Fake money only. No profit or trading edge is proven.


## 1.9.0
- First run is one plain choice: how much fake money. That one click starts Kalshi, coins, Polymarket, price gaps, records and the background watcher (with a plain on-screen note if the watcher could not turn on). Nothing is picked until you click.
- Kalshi Yes+No price gaps really trade on fake money: when both real asks, both exact fees, slippage and margin stay under the $1 a pair settles for, both legs are bought together from the same recorded book in one transaction, or neither. Separate price-gap money, settled at $1 a pair, graded, with the vault share swept. No profit promised; most checks will not clear the fees.

## 1.8.0
- Money already waiting or working is checked first, every minute. A waiting or open fake trade no longer waits for its lane's slower scout: its own market is asked for by name and meets a fresh real book that minute, waiting trades before open ones, inside a plain time budget so the minute still finishes. If that fresh book cancels a waiting pick because the price or chance moved, the same book is judged again at once as a brand-new pick by the full crew — no extra request and no scout wait — and it only queues if it truly passes, linked to the cancelled pick on the record.
- The real order book is the truth. A shown quote lagging behind the book is named on the record and never kills a pick by itself; stale or mismatched real prices still stop it. The longer scout now looks at several real markets a turn and rotates, so one ticker cannot stand in front of every length.
- A check cut off half way can no longer leave half-judged picks: a whole batch is saved together or put back together, older interrupted work is cleaned up plainly, and a coin scan a spent minute could not judge is judged next minute with its real age on it, with no prices asked for again. Coin sizing was corrected so a qualifying coin is funded whole at a size its own lots really need, or refused in plain words — never thinned into a grid that could not exist.
- A trade that needs you says so fast: one alert per waiting exit, a red NEEDS YOU NOW banner in the app and one desktop notification where the computer has one, app open or closed, never a repeat every minute. Nothing is sold for you.
- Fast and longer history downloads by itself in small paced slices in light minutes between checks, never inside one, and each length's future chances are corrected by its own real record together with your settled live one. Another length never borrows it, and a missing minute is a gap, never a guess.
- Every trade has its own Records Keeper from birth, holding its whole story in order — data, every check, plan, fills, fees, alerts, result and lesson — under the main coordinator's Records Keeper, who indexes them all and removes exact copies only with a backup first. The background watcher keeps the record in order with the window closed too. Today's report says the day in plain words: money by lane, finished and skipped, what was learned, and any gaps. Fake money only. No profit promised, and no trading edge is proven by any of this.

## 1.7.0
- STOP EVERYTHING stops only new trades and new work. Trades you already have stay watched and protected, even with recording off, and nothing is dumped. You pick per trade or per lane: auto-kill OK, or ask me first. Nothing is picked for you, and not chosen means ask me first — adding pauses, one approval waits, and only your Kill button ends that trade. Your button reads fresh real prices, sells only what buyers are really bidding for with fees counted, and says plainly when it sold part or none.
- One coordinator, a lead for each base and process, and every lead always has its core crew. Bigger work adds helpers in different places; core roles are never removed. Routine work runs by itself, sized for your computer. A Records Keeper checks the saved record once a day in a quiet background thread, removes exact copies only with a backup first, and never runs inside the minute price check.
- Each pick now works out its own latest safe time to enter and its own size from the time left, how fast prices are moving, the real buyers and sellers, fees, accuracy and past similar picks. A pick with no time left to be watched and got out does not enter, and a waiting pick is checked all over again on fresh prices before it can buy. Your own settled live record corrects the chance for that market length and time left when there is enough of it; another length never borrows it.
- Questions in the main chat are answered from the saved record and start nothing. Backups, Emergency Stop and resume need no work folder. There is a checked backup and restore, a background watcher you can turn on and off by clicking, money shown lane by lane and never mixed, and the heavy price checks take turns so the minute check finishes. Fake money only. No profit promised.

## 1.6.0
- Each fake trade now has its own loss, pause, hold and profit plan, checked again while it is in; there is no daily-loss stop. Prices are judged from the same real prices for sale, every check, with a bar set for that pick. Skipped picks are graded with no money and past taken and skipped results change future checks. Coins can keep watching themselves at fast and longer speeds, and longer real Bitcoin markets are scouted when the saved Kalshi list has them. The first screen now says the important things in big plain words: whether it is running, fake money started with, now and free, made or lost, trades taken and skipped, what it is doing right now, and whether you need to do anything. Checks and full numbers are still there behind Show details. Trading screens use shorter ordinary words. Fake money only.

## 1.5.0
- Dynamic budget and a hierarchy of roles for every pick. Type one total fake allowance and caps; named setups are rule variants, not fixed pots or a limit of four. Every candidate flows Coordinator, Eyes/Data, Scanner, Market State, Fair Value, Strategy, Fees/Liquidity, Accuracy/History, Risk, Sizing/Allocator, Paper Execution, Grader and Memory/Dreaming, with each pass or refusal and its numbers saved. Sizing is quarter Kelly on a conservative calibrated chance, shrunk for sample and uncertainty and bound by per-trade, depth, shared-bet, exposure, daily-loss and cash caps; $0 when edge or accuracy does not justify size. It cannot ensure profit and says so. Kalshi uses the recorder's same snapshot and book with no extra requests; coins join after a scan when their numbers and loss rule are typed. Paper only.

## 1.4.3
- A Kalshi slow-down can never leave recording off. Recording intent is saved separately from the 429 pause: while paused no Kalshi requests are made, the first scheduled check after the pause expires resumes by itself at the same fixed pacing, a new 429 only opens a longer pause and again auto-resumes, and restart or crash during a pause keeps both the intent and the pause. Only you explicitly turning recording off keeps it off. Paper only; no profit promised.

## 1.4.2
- Kalshi recorder pacing fix. One live check a minute, normally two Kalshi requests (open market and order book); settled markets only when a saved window has closed without a result. Every Kalshi call in the process shares one slow client, duplicate checks make no requests, and a 429 is never retried inline: recording pauses with a saved resume time, longer if the feed headers say so, and pending fake orders stay pending. Paper only; no profit promised.

## 1.4.1
- Kalshi fake fills meet the real book. Every live check records the current public order book (best 50 bid levels a side, real quantities, actual receipt time). A paper order decided now waits for the next check, takes only contracts really there at prices that still pass the rule (or, for your button, the asking price you saw), may fill partly or not at all, and cancels the rest. Levels, average and worst price, per-level fees and the reason are recorded; grading uses the actual filled size. History is plainly a price screen, not fill proof: only the exact decision+60s price before close counts, otherwise no trade, and no past depth is invented. Paper only; no profit promised.

## 1.4.0
- Joshua's crypto master specification, working as paper lanes inside the Trading Base. Coins: type your own numbers and pick hold-for-profit or cut-losses (nothing pre-picked), scan 10 real coins on public prices with a market-state supervisor (range, uptrend, downtrend, unclear; cash is valid), start limited campaigns with their own money, goal, drawdown, time and invalidation, a fee-aware cycle grid or trend pullback, buy-back only below the actual sale after a fresh scan, and an untouched vault. Test 30 Days replays the same engine over real hourly history with no lookahead and fees counted. Arbitrage is separate fake money: both real order books walked for depth, both fees plus your margin, detection only. Formulas are the specification's own tested reference. Spot only, no account, no key, no order code; the four validation gates are shown and live stays disabled with its reason. A provider that asks us to slow down is stopped at once. No profit promised.

## 1.3.1
- Much simpler screens. Start Here now says the actual question (will Bitcoin finish at or above the target, Yes or No pays $1), one next step that says how to do it and what it gets you, and one line of real state. The walkthrough panels, repeated next-step text, and page essays are gone; every remaining line is short and concrete, and "edge" is explained where it sits. Same features, data and paper-only rules.

## 1.3.0
- History that works on day one: real settled windows with 1-minute in-window Yes and No prices lined up with BTC closes, batched and paced under two public requests a second, backoff when the feed asks us to slow down, and resume that never re-downloads a saved window. Named one-click paper setups with evidence tested on your own history and nothing pre-picked, explained manual numbers, a fee-aware no-lookahead backtest that fills a minute after deciding, and a 20-row timing and edge comparison with earlier and later halves. The live edge rule now waits for the setup's entry timing.
- The whole UI is assistive: Start Here always shows the one next click, and the main chat, hive, every base, Creep Board, Money Board, Approvals, trading screens, Search, Settings, dialogs, empty states and errors say what they are, what to do, and the fix in plain words. A new feature slice, not a patch, so 1.3.0. Paper only; no profit promised.

## 1.2.0
- Trading base inside the hive, first slice and paper only: Eyes record public 15-minute BTC windows and three public feeds, live window and price line, torus and spiral from real windows, 15-Minute Edge proposer, Risk drone that can refuse, paper entries with numbers Joshua types, fee-aware Grader and untouched vault, hash-chained audit, memory files, deterministic Dreaming proposals in Approvals. Kalshi paper books stay separate from production money. No live orders, keys or accounts; spot campaigns and arbitrage are not in this slice.

## 1.1.1
- One restrained polish pass, same look and layout: readable chat (who spoke in colour, quiet times, spacing, opens at the newest message), the same status light everywhere, Approvals tab shows how many wait for your click, tables pick whole rows and one long column no longer squeezes the files out, hive tree fits without a stray scrollbar, visible keyboard focus, plain empty states. See ENHANCEMENTS.md for what was deliberately left alone.

## 1.1.0
- Glass, vision blur and 3D look: baked blurred hive glow behind frosted glass panels, a painted 3D core with production spots, drone orbs and creep tendrils driven by the real bases and status, beveled buttons. Same features, pipelines, gates and data as 1.0.0. Blur is cached and nothing repaints at rest, so it stays cheap on 8 GB.

## 1.0.0
- Main coordinator chat, bases, drones, creep board, money board, approvals, local models, real file work.
