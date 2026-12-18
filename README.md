# DUBHUB for Windows

One coordinator with a hive under it, on your own Windows computer.
It checks Kalshi, coins, Polymarket and price gaps by itself, tests
trades with fake money, records and grades everything, and does real
file work you give it.

This is the Windows edition. It is the same program as the Linux
edition — same screens, same crews, same records — built to install
and run on Windows.

## Paper first

DUBHUB starts in paper mode: fake money only, no account, no keys.
Nothing real is traded until real-money mode is deliberately turned
on, lane by lane, inside the app. No profit is proven.

## Install

Download **DUBHUB-Setup-v2.2.0.exe** from the Releases page and
double-click it. No terminal. It installs the program, its icon, and
the background watcher setup (the watcher starts turned off — the
Settings switch turns it on). Then open **DUBHUB** from the Start
menu or the desktop shortcut.

An uninstaller is included in the install folder and in Windows
Settings → Apps. Nothing is ticked for you.

## Real-money mode (off by default)

Real-money mode is built in but stays off. Turning it on is a
deliberate step, per lane, inside the app, with a typed confirmation
before the first real order on each lane. While any real lane is on,
a red REAL MONEY MODE banner shows on every screen. Real records are
kept in a separate ledger from the paper records. Keys are entered on
that computer only and stored in Windows' own encrypted storage —
never in the database, never in logs, never uploaded. Trade-only keys
only; where a venue lets the app check, a key that can withdraw is
refused. The phone deck can never place a real order.

## The six screens

- **Home** — a wallet: the total balance, cash free, what is in
  trades at its current value, what is set aside from wins, and your
  trade history newest first. Plus whether it is running and the box
  where you tell it what to do. Questions never trade and never
  start work.
- **Trades** — open trades with their own plans, what each one costs,
  what it pays if right, and why it was bought; price gaps, finished
  trades, and the latest refusals with the reason.
- **Accounts** — every platform and wallet in one place: balances,
  open positions, each lane's own record, and what is set aside.
- **Learning** — what the record shows, per platform: its accuracy,
  what it changed, and a map of what feeds what. Nothing is blended
  across platforms.
- **Work** — the hive's leads and crews, jobs you gave the
  coordinator, what finished, and the files it made. Originals are
  copied, never moved.
- **Settings** — the paper amount, background watcher, the local
  model in use, real-money controls (Windows), backup and restore,
  Emergency Stop, and one details button.

## How the money works

Pick one fake amount once. That one click starts everything. There
is one allowance for Kalshi, coins, Polymarket and price gaps — no
separate books to add up. Cash plus waiting to buy plus open trades
at proven sell prices plus anything set aside from wins equals what
it is worth. Old or unknown prices say so plainly.

Each pick is judged on real saved prices, fees and depth. A pick
that passes gets a real size from the allowance or is refused
plainly; there are no token trades and no fixed pots. Approved
trades buy at the real price or are refused and the money freed.
Planned sells are automatic. Kill is emergency and manual only.
Emergency Stop blocks new trades and new work; it never dumps a
trade you already have.

A market that finished up half the time is the market, not a win
rate. Refusing a bad trade is not a loss. Nothing here promises
income.

## Learning and records

Every check, pick, skip, win and loss is recorded and graded, and
graded results move future size, bars and timing by themselves — no
settings form. Dreaming reviews the record in the background,
outside the minute price check, and only proposes; it never places,
sizes or approves a trade, and never edits live rules by itself.

## File work

Give the coordinator a job in plain words: summarise or search a
folder, organise copies, find duplicates, make a clean checked
pack, a document, a checklist or a trading report. Nothing is sent,
posted or listed. Delete, send and publish requests stop and ask
you.

## About this repository

This repo is the Windows edition's home: the shared DUBHUB source,
the Windows platform layer, the real-money modules and their tests,
and the Windows packaging under `windows/` (installer script,
build script, and the real-mode audit). The Linux edition lives in
the DUBHUB repo.
