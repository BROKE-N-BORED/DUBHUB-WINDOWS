# Coordinator / hive API (for the window and trading backend)

One visible hive only. The window must not show old bases/drones/chats,
the swarm registry, the hidden hive, or pick-role labels.

```python
from agent_farm.coordinator import coordinator
c = coordinator(farm)          # made once per farm
```

## Calls

- `c.hive()` -> `{"coordinator": {name, does, stopped}, "leads": [...]}`
  Leads, in order: `trading, coins, price_gaps, work, templates,
  records, learning`. Each lead: `{key, name, does, status
  (working|ready|stopped|waiting), status_text, working_now,
  last_activity (epoch|None), last_activity_text, last_activity_when,
  crew: [{role, name, does, copies_used, last_did}], evidence}`.
  Core crew always: intake, worker, checker, records_keeper, reporter.
  `evidence` says plainly where the activity came from; trading-side
  leads are read from the backend's own check/trade rows, crew stages
  run inside that code, not as separate agents.
- `c.submit_job(text, folder=None, output_dir=None, background=False)`
  - Question -> `{"kind":"answer","text":...}` (never trades, never
    starts work, writes no job).
  - Emergency Stop -> `{"kind":"blocked","status":"stopped","text":...}`.
  - Real job -> job dict. `background=True` runs on a thread; poll
    `c.job(id)`.
  Real jobs: folder summary/report+inventory, search, organise copies
  (originals untouched), duplicates by content, clean template pack
  (checked zip + manifest checksums + README), checklist, document
  (picked local model, else the user's own words cleaned up), trading
  report, records pass. Unknown with a folder: real folder report with
  a note saying the exact job was not known. Unknown without folder or
  model: `needs_you`, never fake done. Delete/send/publish/upload:
  `needs_you`, nothing changed.
- Job dict: `{id, kind, lead, lead_name, title, request, folder,
  status (queued|running|done|needs_you|failed), result, needs,
  output_dir, outputs [paths], created, finished, when, workers:
  [{role, copy, part, status, detail, name}], worker_copies}`.
  Worker rows are written before the work; duplicate workers (copy 2+)
  appear when a job splits (past 8 files per worker, at most 4 at once).
- `c.jobs(limit=30)`, `c.job(id)`.
- `c.answer_question(text)` -> plain read-only text (trading, records,
  learning, jobs, model).
- `c.activity(limit=40)` -> one feed, newest first:
  `[{ts, when, lead, lead_name, kind (job|check|trade), text, job_id}]`.
  Backend checks and trades plus coordinator jobs. No raw ids/codes in
  `text`.
- `c.records_health()` -> `{entries, trades, keepers, duplicate_sets,
  trades_with_gaps, trades_without_keeper, text}`. Evidence never
  deleted.
- `c.trade_stories(limit=50)` -> `[{pick_id, name, state, when, text}]`
  (pick_id is for the click, not display).
- `c.trade_story(pick_id)` -> `{pick_id, name, state, text, entries:
  [{when, kind, text}], keeper}` or None.
- `c.model_status()` -> `{available, chosen, proposed, text}`.
  Nothing preselected: `proposed` only when exactly one model is
  installed and none chosen; offer one plain click, then
  `c.choose_model(name)` remembers it. Deterministic jobs finish with
  no model.

## Trading backend contract

To make a real cycle a coordinator job (workers do the work, same hive
and feed), the backend may call:

```python
c.run_backend_job("coins", "Coin check", work_callable)
c.run_backend_job("trading", "Kalshi check", None,
                  parts=[("15-minute", fn1), ("Longer", fn2)])
```

Returns the callable's result, or `{part: result}`. Raises
RuntimeError under Emergency Stop (backend keeps its own rules for
existing trades). Until the backend calls this, trading activity here
is honestly labelled as read from its check/trade rows.

Money figures in answers come from `farm.trading.picks.money_truth()`
when available; the trading lane owns money truth.

## Limits, plainly

- No autonomous productivity schedule: work jobs run when given. No
  income is claimed or invented; packs/documents are files for the
  user to check, nothing is sent or listed.
- Trading crew stages are not separate agents (see evidence).
- Text reading is capped at 256 KB per file; hidden, secret-named,
  cache and linked files are left alone.
- Existing databases keep old base/funding rows; this API never shows
  them, and fresh farms no longer seed them.
