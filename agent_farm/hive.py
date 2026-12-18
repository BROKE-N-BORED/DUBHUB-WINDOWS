"""The real hive: coordinator, lead per process, permanent core crew.

This replaces paperwork-after-the-work for the lanes wired through
it (shadow Kalshi, shadow coins, grading, risk/allocation in this
slice). The crew is not labels around a finished result: intake,
data-check, safety, work, verify, records and reporter are the
actual functions that run, in that order, and each crew row in
``hive_workers`` is written from that function's own inputs,
verdict and measured seconds. A data-check or safety refusal
removes the item (a job-level safety refusal stops the whole job)
before any worker sees it; a failed verify means records never
runs. Stages that never ran get no row -- nothing is templated.

Duplicates: per-item work is partitioned round-robin across
duplicate copies of the work role in a ThreadPool, inside a CPU
cap. Workers receive plain item dicts and return typed
``WorkerResult`` values; they never touch the database (a work
function that captures the farm or a SQLite connection is refused
before the job starts). The main thread is the single SQLite
writer for the job, the crew rows and whatever the records
function writes, and every row names the thread that wrote it.

Honest limits: threads share the GIL, so pure-Python math splits
the work but does not multiply CPU speed; network work stays
paced through the lanes' own getters and is never duplicated
here. Leads named in the registry but not wired in this slice
(learning, records, history, execution) claim no activity --
their only truth is the jobs table, which stays empty for them
until a later slice routes real work through them.
"""
import json
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

CORE_CREW = ("intake", "data-check", "safety", "work", "verify",
             "records", "reporter")

# One lead per process. Bases are the audit blueprint's four.
LEADS = {
    "shadow-kalshi": ("Trading", "Kalshi shadow decisions from "
                      "recorded books"),
    "shadow-coins": ("Trading", "daily coin shadow lanes from "
                     "saved closed bars"),
    "grading": ("Memory", "shadow fills and settled grading"),
    "learning": ("Memory", "grading inputs, recalibration and "
                 "variant promotion or benching proposals"),
    "records": ("Memory", "per-trade and main Records Keeper work"),
    "history": ("Eyes", "bounded history downloads and replay data"),
    "risk": ("Trading", "independent risk verdicts and the one "
             "cross-lane capital allocator"),
    "execution": ("Trading", "approved orders and fills, when a "
                  "proven variant ever earns paper capital"),
    "recording": ("Eyes", "live recording and freshness"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS hive_leads(
 lead TEXT PRIMARY KEY, base TEXT, process TEXT, core_crew TEXT);
CREATE TABLE IF NOT EXISTS hive_jobs(
 id INTEGER PRIMARY KEY, lead TEXT, job TEXT, state TEXT,
 started REAL, finished REAL, seconds REAL, items INTEGER,
 accepted INTEGER, copies INTEGER, cpu_cap INTEGER,
 reason TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS hive_workers(
 id INTEGER PRIMARY KEY, job_id INTEGER, lead TEXT, role TEXT,
 copy_index INTEGER, item_key TEXT, state TEXT, reason TEXT,
 seconds REAL, thread_name TEXT, written_by TEXT,
 inputs TEXT, output TEXT);
CREATE INDEX IF NOT EXISTS hive_workers_job ON hive_workers(job_id);
CREATE INDEX IF NOT EXISTS hive_jobs_lead ON hive_jobs(lead, id);
"""


@dataclass
class Verdict:
    """One crew function's own answer, with its numbers."""
    ok: bool
    reason: str = ""
    numbers: dict = field(default_factory=dict)


@dataclass
class WorkerResult:
    """What one duplicate worker returns. No database in here."""
    key: str
    copy_index: int
    ok: bool
    value: object = None
    reason: str = ""
    seconds: float = 0.0
    thread_name: str = ""
    inputs: dict = field(default_factory=dict)


def ensure_schema(farm):
    with farm.lock:
        have = farm.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('hive_leads','hive_jobs','hive_workers')"
        ).fetchone()[0]
        if have < 3:
            was = farm.db.in_transaction
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    farm.db.execute(statement)
            if not was:
                farm.db.commit()
        rows = {r[0] for r in farm.db.execute(
            "SELECT lead FROM hive_leads")}
        missing = [(name, base, process, ",".join(CORE_CREW))
                   for name, (base, process) in LEADS.items()
                   if name not in rows]
        if missing:
            farm.db.executemany(
                "INSERT OR IGNORE INTO hive_leads VALUES(?,?,?,?)",
                missing)
            farm.db.commit()


def leads(farm=None):
    """The lead registry; with a farm, each lead's real job count
    and last job, read from the jobs table -- never claimed."""
    out = {name: {"base": base, "process": process,
                  "core_crew": list(CORE_CREW)}
           for name, (base, process) in LEADS.items()}
    if farm is not None:
        ensure_schema(farm)
        for name in out:
            row = farm.one(
                "SELECT COUNT(*) jobs, MAX(id) last_job_id, "
                "MAX(copies) most_copies FROM hive_jobs "
                "WHERE lead=?", (name,))
            out[name].update(row or {})
    return out


def _verdict(value):
    if isinstance(value, Verdict):
        return value
    if isinstance(value, bool):
        return Verdict(value, "" if value else "refused")
    if isinstance(value, (tuple, list)):
        return Verdict(bool(value[0]),
                       value[1] if len(value) > 1 else "",
                       value[2] if len(value) > 2 else {})
    if isinstance(value, dict):
        return Verdict(bool(value.get("ok")), value.get("reason", ""),
                       value.get("numbers", {}))
    raise TypeError("Crew check returned %r, not a Verdict." % (value,))


def _summary(item):
    """Actual inputs, small enough to store: scalars as they are,
    collections by their real size."""
    out = {}
    for key, value in item.items():
        if value is None or isinstance(value, (str, int, float, bool)):
            out[key] = value
        elif isinstance(value, (list, tuple, dict)):
            out[key + "_count"] = len(value)
        else:
            out[key] = str(value)
    return out


def _refuse_database_work(work, farm):
    """Workers return typed results; the main thread writes. A
    work function holding the farm or a connection would break
    that, so it is refused before anything runs."""
    seen = list(getattr(work, "__defaults__", None) or ())
    seen += [c.cell_contents for c in
             (getattr(work, "__closure__", None) or ())]
    if getattr(work, "__self__", None) is not None:
        seen.append(work.__self__)
    for value in seen:
        if value is farm or isinstance(value, sqlite3.Connection) \
                or getattr(value, "farm", None) is farm:
            raise ValueError(
                "Hive work functions may not hold the farm or its "
                "database: load in the main thread, compute in "
                "workers, write in the main thread.")


class Coordinator:
    """Owns job dispatch, the CPU cap and the single writer."""

    def __init__(self, farm, cpu_cap=None):
        self.farm = farm
        ensure_schema(farm)
        typed = farm.get_setting("hive_cpu_cap", "")
        try:
            typed = int(float(typed)) if typed else None
        except ValueError:
            typed = None
        self.cpu_cap = max(1, min(
            cpu_cap or typed or 4, os.cpu_count() or 1))

    # -- the permanent core crew, as real functions -----------------

    def intake(self, lead, job, items):
        if lead not in LEADS:
            return Verdict(False, "No lead %r in the registry." % lead)
        if not job:
            return Verdict(False, "A job needs a name.")
        keys = [i.get("key") for i in items]
        if any(not isinstance(k, str) or not k for k in keys):
            return Verdict(False, "Every item needs a text key.",
                           {"keys": [str(k) for k in keys]})
        if len(set(keys)) != len(keys):
            return Verdict(False, "Duplicate item keys: one item "
                           "would be worked or recorded twice.",
                           {"keys": keys})
        return Verdict(True, "%d item(s) for %s/%s."
                       % (len(items), lead, job), {"keys": keys})

    def data_check_item(self, item):
        """Default structural check; lanes pass their own."""
        bad = [k for k, v in item.items()
               if isinstance(v, float) and not math.isfinite(v)]
        if bad:
            return Verdict(False, "Not finite: %s." % ", ".join(bad))
        return Verdict(True, "Item %s is well formed." % item["key"])

    def safety_item(self, item):
        return Verdict(True, "No lane safety rule was given for %s; "
                       "the job's own rules still applied."
                       % item["key"])

    def verify_results(self, results, accepted):
        keys = [r.key for r in results]
        errors = {r.key: r.reason for r in results if not r.ok}
        if sorted(keys) != sorted(accepted):
            return Verdict(False, "Workers returned %s for accepted "
                           "%s." % (keys, accepted))
        if errors:
            return Verdict(False, "Worker error(s): %s." % errors,
                           {"errors": errors})
        return Verdict(True, "All %d accepted item(s) returned a "
                       "typed result, no worker errors."
                       % len(results), {"keys": keys})

    def reporter(self, job):
        text = ("%s %s: %s, %d of %d item(s) accepted, %d work "
                "copy(ies), %.3f seconds.%s"
                % (job["lead"], job["job"], job["state"],
                   job["accepted"], job["items"], job["copies"],
                   job["seconds"],
                   (" " + job["reason"]) if job["reason"] else ""))
        return {"text": text}

    # -- single writer ------------------------------------------------

    def _row(self, job_id, lead, role, state, reason, seconds,
             inputs, output, copy_index=None, item_key=None,
             thread_name=None):
        self.farm.ex(
            "INSERT INTO hive_workers(job_id,lead,role,copy_index,"
            "item_key,state,reason,seconds,thread_name,written_by,"
            "inputs,output) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, lead, role, copy_index, item_key, state, reason,
             seconds, thread_name or threading.current_thread().name,
             threading.current_thread().name,
             json.dumps(inputs, default=str),
             json.dumps(output, default=str)))

    def _stage(self, job_id, lead, role, fn, inputs):
        started = time.perf_counter()
        verdict = _verdict(fn())
        seconds = time.perf_counter() - started
        self._row(job_id, lead, role,
                  "pass" if verdict.ok else "refuse", verdict.reason,
                  seconds, inputs, verdict.numbers)
        return verdict

    def _check_items(self, job_id, lead, role, fn, items, summarize):
        started = time.perf_counter()
        kept, refused, notes = [], {}, {}
        for item in items:
            verdict = _verdict(fn(item))
            notes[item["key"]] = {"reason": verdict.reason,
                                  "numbers": verdict.numbers}
            if verdict.ok:
                kept.append(item)
            else:
                refused[item["key"]] = verdict.reason
        state = ("pass" if not refused else
                 "partial" if kept else "refuse")
        self._row(job_id, lead, role, state,
                  "%d kept, %d refused%s" % (
                      len(kept), len(refused),
                      (": " + "; ".join("%s (%s)" % kv
                                         for kv in refused.items()))
                      if refused else ""),
                  time.perf_counter() - started,
                  {"items": [summarize(i) for i in items]},
                  {"kept": [i["key"] for i in kept],
                   "refused": refused, "verdicts": notes})
        return kept, refused

    # -- one job, crew in order ---------------------------------------

    def run_job(self, lead, job, items, work, *, now=None,
                data_check=None, safety=None, job_safety=None,
                verify=None, record=None, report=None, context=None,
                copies=None, summarize=None):
        """Run one lead's job through its permanent core crew.

        items: list of plain dicts, each with a unique text "key",
        loaded by the caller in the main thread. work(item) is
        pure compute in duplicate workers and returns the item's
        value. data_check(item)/safety(item) return a Verdict and
        a refusal stops that item; job_safety(context, items) can
        stop the whole job. verify(results) defaults to the
        coordinator's own check. record(results) runs in the main
        thread -- the single writer -- and returns a dict.
        """
        _refuse_database_work(work, self.farm)
        now = time.time() if now is None else now
        items = list(items)
        summarize = summarize or _summary
        started = time.perf_counter()
        job_id = self.farm.ex(
            "INSERT INTO hive_jobs(lead,job,state,started,items,"
            "accepted,copies,cpu_cap,reason,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (lead, job, "running", now, len(items), 0, 0,
             self.cpu_cap, "", json.dumps(context or {},
                                           default=str)))
        out = {"job_id": job_id, "lead": lead, "job": job,
               "state": "running", "items": len(items), "accepted": 0,
               "copies": 0, "cpu_cap": self.cpu_cap, "results": [],
               "refused": {}, "record": None, "reason": "",
               "seconds": 0.0, "report": None}
        try:
            verdict = self._stage(
                job_id, lead, "intake",
                lambda: self.intake(lead, job, items),
                {"lead": lead, "job": job,
                 "items": [summarize(i) for i in items]})
            if not verdict.ok:
                return self._finish(out, "refused", verdict.reason,
                                    started, report)
            kept, refused = self._check_items(
                job_id, lead, "data-check",
                data_check or self.data_check_item, items, summarize)
            out["refused"].update(refused)
            if job_safety is not None and kept:
                verdict = self._stage(
                    job_id, lead, "safety",
                    lambda: job_safety(context or {}, kept),
                    {"context": context or {},
                     "keys": [i["key"] for i in kept]})
                if not verdict.ok:
                    out["refused"].update(
                        {i["key"]: verdict.reason for i in kept})
                    return self._finish(out, "refused",
                                        verdict.reason, started, report)
                kept_safety = True
            else:
                kept_safety = False
            if kept and (safety is not None or not kept_safety):
                kept, refused = self._check_items(
                    job_id, lead, "safety",
                    safety or self.safety_item, kept, summarize)
                out["refused"].update(refused)
            out["accepted"] = len(kept)
            if not kept:
                return self._finish(
                    out, "refused",
                    "No item passed data-check and safety; no "
                    "worker ran.", started, report)
            out["copies"] = max(1, min(copies or self.cpu_cap,
                                       self.cpu_cap, len(kept)))
            results = self._work(lead, kept, work, out["copies"],
                                 summarize)
            order = {i["key"]: n for n, i in enumerate(kept)}
            results.sort(key=lambda r: order[r.key])
            out["results"] = results
            with self.farm.lock:
                self.farm.db.executemany(
                    "INSERT INTO hive_workers(job_id,lead,role,"
                    "copy_index,item_key,state,reason,seconds,"
                    "thread_name,written_by,inputs,output) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(job_id, lead, "work", r.copy_index, r.key,
                      "done" if r.ok else "error", r.reason,
                      r.seconds, r.thread_name,
                      threading.current_thread().name,
                      json.dumps(r.inputs, default=str),
                      json.dumps(_summary(r.value)
                                 if isinstance(r.value, dict)
                                 else {"value": r.value},
                                 default=str))
                     for r in results])
                self.farm.db.commit()
            verdict = self._stage(
                job_id, lead, "verify",
                lambda: (verify(results) if verify else
                         self.verify_results(
                             results, [i["key"] for i in kept])),
                {"keys": [r.key for r in results],
                 "copies": out["copies"]})
            if not verdict.ok:
                return self._finish(out, "failed", verdict.reason,
                                    started, report)
            mark = time.perf_counter()
            out["record"] = (record(results) if record else
                             {"rows": 0, "keys":
                              [r.key for r in results]}) or {}
            self._row(job_id, lead, "records", "done",
                      "Main thread wrote the results; workers "
                      "touched no database." if record else
                      "The job gave no records function, so the "
                      "main thread wrote only the hive rows.",
                      time.perf_counter() - mark,
                      {"keys": [r.key for r in results]},
                      out["record"])
            return self._finish(out, "done", "", started, report)
        except Exception as e:
            self.farm.ex("UPDATE hive_jobs SET state='error',"
                         "reason=?,finished=?,seconds=? WHERE id=?",
                         ("%s: %s" % (type(e).__name__, e),
                          time.time(), time.perf_counter() - started,
                          job_id))
            raise

    def _work(self, lead, kept, work, copies, summarize):
        partitions = [kept[i::copies] for i in range(copies)]

        def copy(index, mine):
            done = []
            for item in mine:
                mark = time.perf_counter()
                try:
                    value, ok, reason = work(item), True, ""
                except Exception as e:
                    value, ok = None, False
                    reason = "%s: %s" % (type(e).__name__, e)
                done.append(WorkerResult(
                    item["key"], index, ok, value, reason,
                    time.perf_counter() - mark,
                    threading.current_thread().name, summarize(item)))
            return done
        if copies == 1:
            # Still a worker thread, so the writer/worker split is
            # the same shape at every size.
            with ThreadPoolExecutor(
                    1, thread_name_prefix="hive-" + lead) as pool:
                return pool.submit(copy, 0, partitions[0]).result()
        with ThreadPoolExecutor(
                copies, thread_name_prefix="hive-" + lead) as pool:
            futures = [pool.submit(copy, i, mine)
                       for i, mine in enumerate(partitions)]
            return [r for f in futures for r in f.result()]

    def _finish(self, out, state, reason, started, report):
        out["state"], out["reason"] = state, reason
        out["seconds"] = time.perf_counter() - started
        mark = time.perf_counter()
        out["report"] = (report(out) if report
                         else self.reporter(out)) or {}
        self._row(out["job_id"], out["lead"], "reporter", "done",
                  out["report"].get("text", ""),
                  time.perf_counter() - mark,
                  {"state": state, "accepted": out["accepted"],
                   "copies": out["copies"],
                   "refused": out["refused"]}, out["report"])
        out["seconds"] = time.perf_counter() - started
        self.farm.ex(
            "UPDATE hive_jobs SET state=?,finished=?,seconds=?,"
            "accepted=?,copies=?,reason=? WHERE id=?",
            (state, time.time(), out["seconds"], out["accepted"],
             out["copies"], reason, out["job_id"]))
        return out


def run_job(farm, lead, job, items, work, **kwargs):
    return Coordinator(farm).run_job(lead, job, items, work, **kwargs)


def job_summary(out):
    """The small, storable shape of a job for cycle reports."""
    return {k: out.get(k) for k in
            ("job_id", "lead", "job", "state", "items", "accepted",
             "copies", "cpu_cap", "seconds", "reason", "refused")}
