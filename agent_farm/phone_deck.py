"""DUBHUB on the phone, over the home network only.

The deck is a window, never a second brain. It reads no database,
calls no market, and invents no number: the PC window pushes the
exact snapshot it just painted (``Window._apply_state``) and this
module serves a whitelist projection of that snapshot -- the same
money, trades, lanes and words, phone-simple. Raw tickers, file
paths, approval payloads, database ids and provider payloads are
not on the whitelist, and allowed text is scrubbed again here so a
canary in an allowed field still cannot leave the PC.

Access is a fresh 128-bit token for every deck session, shown only
in the PC window (QR + plain link), compared in constant time and
never logged. The server is OFF until the Phone button turns it on,
binds the LAN address (never every interface), answers private /
loopback clients only, and dies with its token when turned off.

Controls are deliberately few: Refresh (re-read saved PC state, no
market request), questions-only Ask, and a confirmed Emergency
Stop / Resume on the phone Settings screen only. Every control runs
through a callback the PC window supplies, on the window's own
thread; this module never touches the farm itself. Paper only.
"""
from __future__ import annotations

import ipaddress
import os
import json
import math
import re
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

__all__ = ["PhoneDeck", "DeckError", "project_state", "lan_ip", "PAGE"]

class _DeckServer(ThreadingHTTPServer):
    # ThreadingHTTPServer sets SO_REUSEADDR.  On POSIX that only
    # rebinds a port in TIME_WAIT; on Windows it lets a second
    # server bind a port that is already live, which would defeat
    # the port-retry loop below (two decks, unpredictable
    # delivery).  Windows therefore binds without reuse.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


DEFAULT_PORT = 8766
PORT_TRIES = 10            # 8766, then the next few if one is held
POST_BODY_MAX = 4096
ASK_MAX = 500
POLL_SECONDS = 3
_AUTH_FAIL_MAX = 20        # bad tokens per client per minute
_POST_MAX = 60             # controls per client per minute

# List caps: the phone gets the newest useful slice, never a dump.
CAPS = {"open_trades": 20, "finished_trades": 30, "refused": 10,
        "lanes": 8, "leads": 8, "activity": 7, "choices": 8,
        "crews": 10, "logged": 8, "jobs": 8, "learning": 10,
        "cards": 6, "workers": 12}


class DeckError(RuntimeError):
    """The deck could not start; the message is plain words."""


def lan_ip() -> str:
    """This computer's home-network address, or loopback if there
    is no network to be on. Probed per start, never cached: a cached
    address goes stale exactly when the machine changes networks."""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))   # routing lookup; nothing sent
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _client_allowed(raw) -> bool:
    """Home network only: private, loopback or link-local clients."""
    try:
        addr = ipaddress.ip_address(str(raw))
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback
                or addr.is_link_local)


# -- the whitelist projection -------------------------------------------

_TICKER = re.compile(r"\bKX[A-Z0-9]{2,}(?:-[A-Z0-9.]+)*\b")
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:/[\w.\-~]+){2,}/?|~(?:/[\w.\-]+)+")
_URL = re.compile(r"https?://\S+")
_LONG_ID = re.compile(r"\b\d{7,}\b")
_HEX_ID = re.compile(r"\b[0-9a-fA-F]{24,}\b")


def _text(value, limit=240):
    """Allowed text, scrubbed again: no ticker, path, link or raw id
    leaves the PC even if one rides inside an allowed field."""
    out = str(value or "")
    out = _URL.sub("a link", out)
    out = _TICKER.sub("a Bitcoin market", out)
    out = _PATH.sub(" a folder on the PC ", out)
    out = _HEX_ID.sub("", out)
    out = _LONG_ID.sub("", out)
    out = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", out)
    out = re.sub(r"[ \t]+", " ", out).strip(" ·,;")
    if limit and len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(" ·,;") + "…"
    return out


def _num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value):
    out = _num(value)
    return int(out) if out is not None else 0


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value, cap):
    return list(value)[:cap] if isinstance(value, (list, tuple)) else []


def _trade(item):
    t = _dict(item)
    return {
        "label": _text(t.get("label"), 140) or "Trade",
        "lane": _text(t.get("lane"), 20),
        "lane_label": _text(t.get("lane_label"), 30),
        "side": _text(t.get("side"), 20),
        "state": _text(t.get("state"), 20),
        "cost": _num(t.get("cost")), "worth": _num(t.get("worth")),
        "worth_note": _text(t.get("worth_note"), 160),
        "pnl": _num(t.get("pnl")), "ts": _num(t.get("ts")),
        "ends": _num(t.get("ends")), "fees": _num(t.get("fees")),
        "got_back": _num(t.get("got_back")),
        "waiting": _num(t.get("waiting")),
        "bought": _num(t.get("bought")),
        "why": _text(t.get("why"), 300),
        "plan": _text(t.get("plan"), 700),
        "stale": bool(t.get("stale")),
        "chance_line": _text(t.get("chance_line"), 220),
        "why_lines": [_text(x, 220) for x in (t.get("why_lines") or [])][:4],
        "contract_line": _text(t.get("contract_line"), 400),
        "accuracy_line": _text(t.get("accuracy_line"), 220),
    }


def _lead(item):
    d = _dict(item)
    counts = _dict(d.get("counts"))
    return {
        "key": _text(d.get("key"), 20), "name": _text(d.get("name"), 40),
        "state": _text(d.get("state"), 20),
        "doing": _text(d.get("doing"), 200),
        "detail": _text(d.get("detail"), 200),
        "last_check": _num(d.get("last_check")),
        "next_due": _num(d.get("next_due")),
        "paused_until": _num(d.get("paused_until")),
        "counts": {k: _int(counts.get(k)) for k in
                   ("judged", "refused", "no_fill", "open", "finished")},
    }


def project_state(state):
    """The phone's whole world: named fields only, capped lists.

    Anything not written here -- symbols, ids, paths, payloads,
    raw reasons, settings rows -- cannot reach the phone, whatever
    the PC snapshot grows later."""
    s = _dict(state)
    if not s:
        return {"ready": False,
                "words": "The PC window has not pushed a screen yet."}
    visual = _dict(s.get("visual"))
    live = _dict(s.get("live_work"))
    view = _dict(live.get("view"))
    learn = _dict(s.get("learning_view"))
    counts = _dict(s.get("counts"))
    summary = _dict(s.get("finished_summary"))
    lane_counts = {}
    for key in ("all", "kalshi", "coins", "polymarket", "gaps"):
        c = _dict(_dict(visual.get("lane_counts")).get(key))
        lane_counts[key] = {
            k: (_num(c.get(k)) if k == "finished_result"
                else _int(c.get(k)))
            for k in ("judged", "refused", "no_fill", "open", "pending",
                      "finished", "finished_result", "markets", "checks",
                      "candidate_refused", "candidate_markets",
                      "latest_markets", "latest_clean", "latest_skipped")}
    review = _dict(learn.get("review"))
    since = _dict(learn.get("since"))
    return {
        "ready": True,
        "snapshot_ts": _num(s.get("snapshot_ts")),
        "last_check_ts": _num(s.get("last_check_ts")),
        "setup": bool(s.get("setup")), "running": bool(s.get("running")),
        "stopped": bool(s.get("stopped")),
        "running_text": _text(s.get("running_text"), 280),
        "watching": _text(s.get("watching"), 340),
        "learning": _text(s.get("learning"), 300),
        "needs_you": _text(s.get("needs_you"), 160),
        "approvals_waiting": len(_list(s.get("approvals"), 999)),
        "money": dict(
            {k: _num(s.get(k)) for k in
             ("started", "worth", "cash", "waiting", "in_trades",
              "vault", "finished", "open_result", "partial_result",
              "fees", "price_age_seconds")},
            vault_sweeps_on=bool(s.get("vault_sweeps_on")),
            vault_pct=_num(summary.get("vault_pct")),
            vault_pct_origin=("joshua" if s.get("vault_pct_origin")
                              == "joshua" else "default")),
        "finished_summary": {
            k: (_int(summary.get(k)) if k in ("wins", "losses", "even")
                else _num(summary.get(k)))
            for k in ("wins", "losses", "even", "win_total",
                      "loss_total", "net", "vault_pct")},
        "reconciliation_problem": _text(
            s.get("reconciliation_problem"), 300),
        "prices_stale": bool(s.get("prices_stale")),
        "valuation_complete": s.get("valuation_complete") is not False,
        "closed_waiting_count": _int(s.get("closed_waiting_count")),
        "counts": {k: _int(counts.get(k)) for k in
                   ("judged", "refused", "finished", "could_not_buy",
                    "gap_scans", "gap_trades", "jobs")},
        "lane_counts": lane_counts,
        "lanes": [{"key": _text(_dict(l).get("key"), 20),
                   "label": _text(_dict(l).get("label"), 40),
                   "ok": bool(_dict(l).get("ok")),
                   "when": _text(_dict(l).get("when"), 60),
                   "line": _text(_dict(l).get("line"), 200),
                   "last_ts": _num(_dict(l).get("last_ts"))}
                  for l in _list(s.get("lanes"), CAPS["lanes"])],
        "leads": [_lead(l) for l in _list(visual.get("leads"),
                                          CAPS["leads"])],
        "open_trades": [_trade(t) for t in
                        _list(s.get("open_trades"), CAPS["open_trades"])],
        "finished_trades": [_trade(t) for t in _list(
            s.get("finished_trades"), CAPS["finished_trades"])],
        "refused": [_trade(t) for t in
                    _list(s.get("refused"), CAPS["refused"])],
        "activity": [_text(a, 220) for a in
                     _list(s.get("activity"), CAPS["activity"])
                     if _text(a, 220)],
        "work": {
            "running": [{"lead": _text(_dict(r).get("lead"), 40),
                         "job": _text(_dict(r).get("job"), 120),
                         "ts": _num(_dict(r).get("ts")),
                         "copies": _int(_dict(r).get("copies"))}
                        for r in _list(view.get("running"), 6)],
            "choices": [{"ts": _num(_dict(c).get("ts")),
                         "lane": _text(_dict(c).get("lane"), 30),
                         "title": _text(_dict(c).get("title"), 100),
                         "state": _text(_dict(c).get("state"), 30),
                         "price": _text(_dict(c).get("price"), 30),
                         "side": _text(_dict(c).get("side"), 20),
                         "why": _text(_dict(c).get("why"), 340),
                         "role": _text(_dict(c).get("role"), 40),
                         "dollars": _num(_dict(c).get("dollars")),
                         "pnl": _num(_dict(c).get("pnl"))}
                        for c in _list(view.get("choices"),
                                       CAPS["choices"])],
            "crews": [{"lead": _text(_dict(c).get("lead"), 40),
                       "job": _text(_dict(c).get("job"), 120),
                       "state": _text(_dict(c).get("state"), 30),
                       "ts": _num(_dict(c).get("ts")),
                       "workers": [
                           {"name": _text(_dict(w).get("name"), 50),
                            "copies": _int(_dict(w).get("copies")),
                            "state": _text(_dict(w).get("state"), 30)}
                           for w in _list(_dict(c).get("workers"),
                                          CAPS["workers"])]}
                      for c in _list(view.get("crews"), CAPS["crews"])],
            "logged": [{"ts": _num(_dict(r).get("ts")),
                        "text": _text(_dict(r).get("text"), 240)}
                       for r in _list(view.get("logged"), CAPS["logged"])],
            "learning": [_text(x, 340) for x in
                         _list(live.get("learning"), CAPS["learning"])
                         if _text(x, 340)],
            "jobs": [{"title": _text(_dict(j).get("title"), 140),
                      "status": _text(_dict(j).get("status"), 40),
                      "summary": _text(_dict(j).get("summary"), 240)}
                     for j in _list(s.get("jobs"), CAPS["jobs"])],
        },
        "learning_view": {
            "review_total": _int(review.get("total")),
            "review_ts": _num(review.get("ts")),
            "sources": [{"name": _text(_dict(x).get("name"), 60),
                         "count": _int(_dict(x).get("count"))}
                        for x in _list(review.get("sources"), 5)],
            "source_kinds": len(_list(review.get("sources"), 99)),
            "cards": [{"name": _text(_dict(c).get("name"), 80),
                       "pattern_lines": [_text(x, 220) for x in
                                         _list(_dict(c).get("pattern_lines"), 5)],
                       "change_lines": [_text(x, 160) for x in
                                        _list(_dict(c).get("change_lines"), 4)]}
                      for c in _list(learn.get("cards"), CAPS["cards"])],
            "affected": [{"name": _text(_dict(r).get("name"), 100),
                          "state": _text(_dict(r).get("state"), 30),
                          "effect": _text(_dict(r).get("effect_short"), 120)}
                         for r in _list(since.get("affected_rows"), 6)],
            "lane_rows": [_text(x, 220)
                          for x in _list(learn.get("lane_rows"), 6)],
            "latest_trade": (lambda t: {
                "ts": _num(t.get("ts")), "lane": _text(t.get("lane"), 30),
                "title": _text(t.get("title"), 100),
                "pnl": _num(t.get("pnl")), "cost": _num(t.get("cost")),
                "next": _text(t.get("next_text"), 300),
                "why": [_text(x, 300) for x in _list(t.get("why_lines"), 8)]}
                if t else {})(
                    _dict(_list(learn.get("trades"), 1)[0])
                    if _list(learn.get("trades"), 1) else {}),
            "since": {k: (_num(since.get(k))
                          if k == "finished_result"
                          else _int(since.get(k)))
                      for k in ("checked", "applied", "decisive",
                                "finished", "finished_result", "open",
                                "waiting")},
            "lanes": [_text(x, 300) for x in _list(learn.get("lanes"), 6)
                      if _text(x, 300)],
            "loss_plain": _text(learn.get("loss_plain"), 300),
            "accuracy_lines": [_text(x, 300) for x in
                               _list(learn.get("accuracy_lines"), 4)],
            # Plain per-platform cards, short lines: the old
            # 4-line x 300-char cut hid most of the accuracy
            # record on the phone.  Cards carry it whole.
            "accuracy_cards": [
                {"lane": _text(_dict(c).get("lane"), 20),
                 "label": _text(_dict(c).get("label"), 40),
                 "verdict": _text(_dict(c).get("verdict"), 120),
                 "lines": [_text(x, 220) for x in
                           _list(_dict(c).get("lines"), 5)]}
                for c in _list(learn.get("accuracy_cards"), 4)],
            # Own-past tracking cards, same plain lines as the
            # PC: each platform against its own earlier self.
            "tracking_cards": [
                {"lane": _text(_dict(c).get("lane"), 20),
                 "label": _text(_dict(c).get("label"), 40),
                 "verdict": _text(_dict(c).get("verdict"), 120),
                 "lines": [_text(x, 220) for x in
                           _list(_dict(c).get("lines"), 5)]}
                for c in _list(learn.get("tracking_cards"), 3)],
            "cause_lines": [_text(x, 200) for x in
                            _list(learn.get("cause_lines"), 4)],
            # The learning map as a phone list: same nodes, same
            # record, stacked for a small screen.
            "map": {
                "sources": [{"name": _text(_dict(x).get("name"), 60),
                             "count": _int(_dict(x).get("count")),
                             "lane": _text(_dict(x).get("lane"), 20)}
                            for x in _list(_dict(learn.get("map")).get("sources"), 8)],
                "patterns": [{"name": _text(_dict(x).get("name"), 80),
                              "lane": _text(_dict(x).get("lane"), 20),
                              "found": [_text(y, 200) for y in _list(_dict(x).get("found"), 3)],
                              "changed": [_text(y, 160) for y in _list(_dict(x).get("changed"), 3)],
                              "results_since": _text(_dict(x).get("results_since"), 300)}
                             for x in _list(_dict(learn.get("map")).get("patterns"), 6)],
                "touched": [{"title": _text(_dict(x).get("title"), 90),
                             "lane": _text(_dict(x).get("lane"), 20),
                             "pnl": _num(_dict(x).get("pnl")),
                             "next_short": _text(_dict(x).get("next_short"), 160)}
                            for x in _list(_dict(learn.get("map")).get("touched"), 6)],
            },
            # The v2.4.0 learning graph: the same per-platform
            # nodes and recorded-influence edges the PC map
            # draws, with each node's full detail so a tap on
            # the phone shows the same plain words.  Capped per
            # platform; edges to dropped nodes are dropped too.
            "map_graph": _project_map_graph(learn.get("map_graph")),
        },
    }


def _project_map_graph(graph):
    graph = _dict(graph)
    platforms = {}
    for name in ("kalshi", "polymarket", "coins"):
        slot = _dict(_dict(graph.get("platforms")).get(name))
        nodes = [{"id": _text(_dict(x).get("id"), 60),
                  "kind": _text(_dict(x).get("kind"), 20),
                  "title": _text(_dict(x).get("title"), 80),
                  "sub": _text(_dict(x).get("sub"), 120),
                  "detail": _text(_dict(x).get("detail"), 900),
                  "ts": _num(_dict(x).get("ts"))}
                 for x in _list(slot.get("nodes"), 22)]
        keep = {n["id"] for n in nodes}
        edges = [[_text(e[0], 60), _text(e[1], 60)]
                 for e in _list(slot.get("edges"), 40)
                 if isinstance(e, (list, tuple)) and len(e) == 2
                 and _text(e[0], 60) in keep
                 and _text(e[1], 60) in keep]
        platforms[name] = {"nodes": nodes, "edges": edges}
    events = [{"ts": _num(_dict(x).get("ts")),
               "kind": _text(_dict(x).get("kind"), 20),
               "platform": _text(_dict(x).get("platform"), 20),
               "node_id": _text(_dict(x).get("node_id"), 60),
               "label": _text(_dict(x).get("label"), 160)}
              for x in _list(graph.get("events"), 10)]
    return {"platforms": platforms, "events": events}


# -- the phone page -------------------------------------------------------
# One self-contained page, no outside file of any kind. Every value
# from the PC lands through textContent, never as markup.

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>DUBHUB</title>
<style>
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; overflow-x: hidden; color: #eef4e7; font: 16px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
  background: radial-gradient(120% 70% at 80% -10%, rgba(34,188,172,.28), rgba(34,188,172,0) 60%),
    radial-gradient(100% 60% at 0% 110%, rgba(255,190,84,.14), rgba(255,190,84,0) 55%),
    linear-gradient(160deg, #0d211d, #071312 55%, #050c0e); min-height: 100vh; }
header { position: sticky; top: 0; z-index: 5; padding: 12px 16px 9px;
  background: linear-gradient(180deg, rgba(10,28,26,.96), rgba(8,20,20,.88));
  border-bottom: 1px solid rgba(150,240,218,.22); backdrop-filter: blur(10px); }
.brand { display: flex; align-items: baseline; gap: 10px; max-width: 560px; margin: 0 auto; }
.brand b { font-size: 22px; letter-spacing: .14em; }
.brand span { color: #9fd8c8; font-size: 13px; }
.brand button { margin-left: auto; }
#status { max-width: 560px; margin: 3px auto 0; color: #c4d6c2; font-size: 13.5px; }
#banner { display: none; max-width: 560px; margin: 8px auto 0; padding: 10px 13px; border-radius: 12px;
  background: rgba(90,58,8,.92); color: #ffe1a8; border: 1px solid #ffcf7d; font-size: 14.5px; }
#banner.bad { background: rgba(96,26,20,.94); color: #ffd2c9; border-color: #ff9d8a; }
main { max-width: 560px; margin: 0 auto; padding: 12px 12px 104px; }
section { display: none; } section.on { display: block; }
.card { margin: 0 0 11px; padding: 14px 15px; border-radius: 17px;
  background: linear-gradient(180deg, rgba(190,240,224,.13), rgba(16,40,40,.62) 45%, rgba(8,22,24,.78));
  border: 1px solid rgba(150,240,218,.26); border-top-color: rgba(235,255,248,.45);
  box-shadow: 0 10px 26px rgba(0,0,0,.35); }
.card h2 { margin: 0 0 8px; font-size: 13px; letter-spacing: .13em; color: #9fd8c8; }
.big { font-size: 38px; font-weight: 750; letter-spacing: -.01em; margin: 2px 0; }
.row { display: flex; justify-content: space-between; gap: 14px; padding: 5px 0;
  border-top: 1px solid rgba(150,240,218,.12); }
.row:first-of-type { border-top: 0; }
.row .k { color: #c4d6c2; min-width: 0; } .row .v { font-weight: 650; text-align: right; white-space: nowrap; }
.note { color: #b9ccb6; font-size: 14px; margin: 7px 0 0; }
.sub { font-size: 17px; font-weight: 750; color: #a9e8cf; margin: 16px 0 2px; }
.warn { color: #ffcf7d; } .bad { color: #ff9d8a; } .good { color: #8fd14f; }
.trade { padding: 10px 0; border-top: 1px solid rgba(150,240,218,.14); }
.trade:first-of-type { border-top: 0; padding-top: 2px; }
.tag { font-size: 11.5px; letter-spacing: .12em; color: #ffbe54; font-weight: 700; }
.name { font-weight: 700; font-size: 17px; margin: 1px 0; overflow-wrap: anywhere; }
.amt { font-weight: 750; }
p { margin: 5px 0; overflow-wrap: anywhere; }
button { font: inherit; color: #eafff3; cursor: pointer; border-radius: 11px; padding: 9px 15px;
  border: 1px solid rgba(170,250,228,.5);
  background: linear-gradient(180deg, rgba(225,255,244,.30), rgba(22,58,56,.9)); }
button:active { transform: translateY(1px); }
button:disabled { opacity: .55; }
.mapnode { display: block; width: 100%; text-align: left; margin: 6px 0 0;
  padding: 9px 12px; font-size: 14.5px; }
.mapdetail { white-space: pre-wrap; overflow-wrap: anywhere; margin: 12px 0 2px;
  padding: 11px 12px; border-radius: 11px; font-size: 14.5px; color: #eef4e7;
  border: 1px solid rgba(150,240,218,.35); background: rgba(4,12,13,.8); }
#ask-row { display: flex; gap: 8px; }
#ask-text { flex: 1; min-width: 0; font: inherit; color: #eef4e7; padding: 10px 12px; border-radius: 11px;
  border: 1px solid rgba(150,240,218,.35); background: rgba(4,12,13,.8); }
#ask-go { background: linear-gradient(180deg, #ffe3a3, #e88f22); color: #2a1602; font-weight: 750; border-color: #ffcf7d; }
#ask-answer { white-space: pre-wrap; }
#stop-go { width: 100%; padding: 14px; font-weight: 800; font-size: 17px;
  background: linear-gradient(180deg, rgba(255,150,135,.35), rgba(110,28,20,.92));
  border-color: rgba(255,157,138,.75); }
#stop-go.resume { background: linear-gradient(180deg, rgba(160,240,180,.35), rgba(18,80,52,.92));
  border-color: rgba(143,209,79,.75); }
#stop-cancel { width: 100%; margin-top: 8px; display: none; }
nav { position: fixed; left: 0; right: 0; bottom: 0; z-index: 5; display: flex; gap: 6px;
  padding: 8px 10px calc(8px + env(safe-area-inset-bottom));
  background: linear-gradient(180deg, rgba(10,26,25,.88), rgba(6,15,16,.98));
  border-top: 1px solid rgba(150,240,218,.25); backdrop-filter: blur(10px); }
nav button { flex: 1; min-width: 0; padding: 12px 2px; font-size: 15px; border-color: rgba(150,240,218,.2);
  background: rgba(16,40,40,.55); color: #c4d6c2; }
nav button.on { color: #eafff4; font-weight: 800; border-color: rgba(150,255,226,.8);
  background: linear-gradient(180deg, rgba(52,150,132,.75), rgba(10,52,50,.95)); }
.dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; background: #8aa393; }
.dot.alive { background: #58d06c; } .dot.problem { background: #ff6e60; }
.dot.paused, .dot.stale { background: #ffbe54; } .dot.stopped { background: #ff6e60; }
</style>
</head>
<body>
<header>
  <div class="brand"><b>DUBHUB</b><span>fake money only</span>
    <button id="refresh" type="button">Refresh</button></div>
  <div id="status">Connecting to the PC…</div>
  <div id="banner"></div>
</header>
<main>
  <section id="tab-home">
    <div id="home-top"></div>
    <div class="card">
      <h2>ASK DUBHUB</h2>
      <div id="ask-row">
        <input id="ask-text" type="text" maxlength="500" autocomplete="off"
               placeholder="How is the fake money doing?">
        <button id="ask-go" type="button">Ask</button>
      </div>
      <p class="note">Questions only on the phone. Asking never trades and never starts work.</p>
      <p id="ask-answer"></p>
    </div>
    <div id="home-rest"></div>
  </section>
  <section id="tab-trades"><div id="trades-data"></div></section>
  <section id="tab-work"><div id="work-data"></div></section>
  <section id="tab-settings">
    <div id="settings-data"></div>
    <div class="card">
      <h2>STOP</h2>
      <p id="stop-words"></p>
      <button id="stop-go" type="button">Emergency Stop</button>
      <button id="stop-cancel" type="button">Keep things as they are</button>
      <p class="note" id="stop-note"></p>
    </div>
  </section>
</main>
<nav id="tabs">
  <button type="button" data-tab="home">Home</button>
  <button type="button" data-tab="trades">Trades</button>
  <button type="button" data-tab="work">Work</button>
  <button type="button" data-tab="settings">Settings</button>
</nav>
<script>
"use strict";
var K = new URLSearchParams(location.search).get("k") || "";
var S = null, lastOk = 0, polling = false, armed = null, armTimer = 0;

function $(id) { return document.getElementById(id); }
function el(tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null && text !== "") n.textContent = String(text);
  return n;
}
function card(title) { var c = el("div", "card"); if (title) c.appendChild(el("h2", "", title)); return c; }
function row(k, v, cls) {
  var r = el("div", "row");
  r.appendChild(el("span", "k", k));
  r.appendChild(el("span", "v " + (cls || ""), v));
  return r;
}
function para(parent, text, cls) { if (text) parent.appendChild(el("p", cls || "", text)); }
function money(v) {
  if (v === null || v === undefined || isNaN(v)) return "—";
  var n = Math.abs(Number(v)).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  return (Number(v) < 0 ? "-$" : "$") + n;
}
function signed(v) { return Number(v) > 0 ? "+" + money(v) : money(v); }
function count(v) { return Number(v || 0).toLocaleString("en-US"); }
function ref() { return (S && (S.served_ts || S.snapshot_ts)) || (Date.now() / 1000); }
function ago(ts) {
  if (!ts) return "never";
  var d = Math.max(0, Math.round(ref() - ts));
  if (d < 60) return d + "s ago";
  if (d < 3600) return Math.round(d / 60) + "m ago";
  if (d < 86400) return (Math.round(d / 360) / 10) + "h ago";
  return (Math.round(d / 8640) / 10) + "d ago";
}
function when(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString([], {month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short"});
}
function banner(text, bad) {
  var b = $("banner");
  b.style.display = text ? "block" : "none";
  b.className = bad ? "bad" : "";
  b.textContent = text || "";
}
function finishedWords() {
  var d = S.finished_summary || {}, bits = [];
  if (d.wins) bits.push(d.wins + (d.wins === 1 ? " win " : " wins ") + signed(d.win_total));
  if (d.losses) bits.push(d.losses + (d.losses === 1 ? " loss " : " losses ") + signed(d.loss_total));
  if (d.even) bits.push(d.even + " even");
  if (!bits.length) return "No trade has finished yet.";
  return bits.join(" · ") + " · finished net " + signed(S.money.finished) + ".";
}
function priceWords() {
  if (S.reconciliation_problem) return "Broken: " + S.reconciliation_problem;
  if (!Number(S.money.in_trades || 0)) return "No open trade needs a market price.";
  var bits = [];
  if (S.closed_waiting_count) bits.push(S.closed_waiting_count + " closed, waiting for the result");
  if (S.valuation_complete === false) bits.push("current sell price unknown");
  if (S.prices_stale) bits.push("OLD PRICE — not live");
  return "Estimate until sold: saved real buyers, exit fees out" +
    (bits.length ? " · " + bits.join(" · ") : "") + ".";
}
function tradeNode(t, done) {
  var n = el("div", "trade");
  n.appendChild(el("div", "tag", String(t.lane_label || "").toUpperCase() +
    (t.side ? " · " + t.side : "") + (done ? "" :
      t.state === "pending" ? " · WAITING TO BUY" : " · OPEN")));
  n.appendChild(el("div", "name", t.label));
  if (done) {
    var a = el("p", "amt " + (Number(t.pnl) > 0 ? "good" : Number(t.pnl) < 0 ? "bad" : ""),
      signed(t.pnl));
    n.appendChild(a);
    para(n, money(t.cost) + " in" +
      (t.got_back !== null && t.got_back !== undefined ? " · " + money(t.got_back) + " back" : "") +
      (t.fees ? " · " + money(t.fees) + " fees" : "") +
      (t.ts ? " · " + when(t.ts) : ""), "note");
  } else if (t.state === "pending") {
    para(n, "$0 bought yet · " + money(t.waiting !== null && t.waiting !== undefined ? t.waiting : t.cost) +
      " set aside for it.", "amt");
  } else {
    para(n, money(t.cost) + " in · worth " +
      (t.worth === null || t.worth === undefined ? "not priced yet" : money(t.worth)) +
      (t.stale ? " · OLD PRICE — not live" : ""), "amt");
    para(n, t.worth_note, "note");
  }
  if (t.chance_line) para(n, t.chance_line, "note");
  (t.why_lines || []).forEach(function (line) { para(n, line, "note"); });
  if (t.contract_line) para(n, t.contract_line, "note");
  para(n, t.why, "note");
  if (t.accuracy_line) para(n, t.accuracy_line, "note");
  if (!done) para(n, t.plan, "note");
  if (!done && t.ends) para(n, "Ends " + when(t.ends) + ".", "note");
  return n;
}
function lanesCard(title) {
  var c = card(title || "LANES"), words = {alive: "checked", paused: "paused",
    problem: "problem", stale: "behind", stopped: "stopped", waiting: "waiting"};
  if (!(S.leads || []).length) { para(c, "No lane has checked yet.", "note"); return c; }
  S.leads.forEach(function (l) {
    var r = el("div", "row"), k = el("span", "k");
    k.appendChild(el("span", "dot " + (l.state || "")));
    k.appendChild(document.createTextNode(l.name));
    r.appendChild(k);
    r.appendChild(el("span", "v", (words[l.state] || l.state || "") +
      (l.last_check ? ", " + ago(l.last_check) : "")));
    c.appendChild(r);
    if (l.state === "problem" || l.state === "paused" || l.state === "stale")
      para(c, l.doing + (l.paused_until ? " Resumes " + when(l.paused_until) + "." : ""), "note warn");
  });
  return c;
}
function learningCard() {
  var c = card("LEARNING — DUBHUB SETS THIS ITSELF"), d = S.learning_view || {};
  para(c, "No sliders, nothing to tune.", "note");
  if (!d.review_ts) { para(c, S.learning || "No learning review saved yet."); return c; }
  var s = d.since || {};
  function sub(t) { c.appendChild(el("div", "sub", t)); }
  sub("1 · What it reviewed");
  para(c, count(d.review_total) + " saved records · " + ago(d.review_ts) +
    " · " + when(d.review_ts));
  (d.sources || []).forEach(function (x) { para(c, count(x.count) + "  " + x.name, "note"); });
  if (d.source_kinds > (d.sources || []).length)
    para(c, "+ " + (d.source_kinds - d.sources.length) + " more kinds of saved records", "note");
  sub("2 · What it found");
  (d.cards || []).forEach(function (x) {
    para(c, x.name);
    (x.pattern_lines || []).forEach(function (l) { para(c, "• " + l, "note"); });
  });
  sub("3 · What changed");
  (d.cards || []).forEach(function (x) {
    para(c, x.name);
    (x.change_lines || []).forEach(function (l) { para(c, l, "note"); });
  });
  para(c, "Examples only: each real pick is set again for its own price and time.", "note");
  if (!(d.accuracy_cards || []).length)
    (d.lane_rows || []).forEach(function (l) { para(c, l, "note"); });
  sub("4 · Picks affected");
  para(c, count(s.checked) + " checks · learning applied to " + count(s.applied) +
    " · kept out " + count(s.decisive) + " by itself", "note");
  (d.affected || []).forEach(function (r) {
    para(c, "• " + r.name + " — " + r.state + " · " + r.effect, "note");
  });
  if (!(d.affected || []).length) para(c, "No later pick has a saved learning change yet.", "note");
  sub("5 · Results since");
  para(c, count(s.finished) + " finished · " + signed(s.finished_result || 0) +
    " · " + count(s.open) + " open · " + count(s.waiting) + " waiting");
  para(c, "Too few to prove learning works. No guarantee.", "note");
  if (d.loss_plain) para(c, d.loss_plain, "note");
  if ((d.accuracy_cards || []).length) {
    sub("6 · Accuracy — said vs actually won");
    para(c, "Each platform separate, never blended.", "note");
    d.accuracy_cards.forEach(function (card) {
      if (card.lane === "errors") return;
      para(c, card.label + (card.verdict ? " — " + card.verdict : ""));
      (card.lines || []).forEach(function (l) { para(c, l, "note"); });
    });
    var err = (d.accuracy_cards || []).filter(function (card) {
      return card.lane === "errors"; })[0];
    if (err && (err.lines || []).length) {
      sub("7 · What finished trades did");
      err.lines.forEach(function (l) { para(c, l, "note"); });
    }
  } else if ((d.accuracy_lines || []).length) {
    sub("6 · Accuracy — said vs actually won");
    d.accuracy_lines.forEach(function (l) { para(c, l, "note"); });
    if ((d.cause_lines || []).length) {
      sub("7 · What trades did wrong");
      d.cause_lines.forEach(function (l) { para(c, "• " + l, "note"); });
    }
  }
  if ((d.tracking_cards || []).length) {
    sub("8 · Beating its own past");
    para(c, "Each platform against its own earlier self; the market price is only the honesty check underneath.", "note");
    d.tracking_cards.forEach(function (card) {
      para(c, card.label + (card.verdict ? " — " + card.verdict : ""));
      (card.lines || []).forEach(function (l) { para(c, l, "note"); });
    });
  }
  var mg = d.map_graph || {};
  var mgp = mg.platforms || {};
  var mgNames = {kalshi: "Kalshi", polymarket: "Polymarket", coins: "Coins"};
  var mgKinds = {source: "Data", analyst: "Analyst",
                 adjustment: "Change", pick: "Pick touched"};
  var mgAny = ["kalshi", "polymarket", "coins"].some(function (k) {
    return ((mgp[k] || {}).nodes || []).length; });
  if (mgAny) {
    sub("Learning map — tap any box");
    para(c, "One band per platform. A line exists only where a recorded change actually touched a pick. Tap a box for what it reviewed, what it found, what changed, and the results since.", "note");
    var mgDetail = el("div", "mapdetail");
    mgDetail.textContent = "Tap any box below.";
    ["kalshi", "polymarket", "coins"].forEach(function (k) {
      var slot = mgp[k] || {}, nodes = slot.nodes || [];
      if (!nodes.length) return;
      para(c, mgNames[k]);
      var byId = {};
      nodes.forEach(function (n) { byId[n.id] = n; });
      var linked = {};
      (slot.edges || []).forEach(function (e) {
        (linked[e[0]] = linked[e[0]] || []).push(e[1]);
        (linked[e[1]] = linked[e[1]] || []).push(e[0]);
      });
      ["source", "analyst", "adjustment", "pick"].forEach(function (kind) {
        nodes.filter(function (n) { return n.kind === kind; })
          .forEach(function (n) {
            var b = el("button", "mapnode", (mgKinds[kind] || kind) +
              " · " + n.title + (n.sub ? " — " + n.sub : ""));
            b.addEventListener("click", function () {
              var txt = n.detail || n.title;
              var links = (linked[n.id] || []).map(function (id) {
                return byId[id] ? byId[id].title : id; });
              if (links.length)
                txt += "\nLinked by a recorded influence to: " +
                  links.join("; ") + ".";
              else if (n.kind === "adjustment")
                txt += "\nNo recorded line: nothing has carried " +
                  "this change yet.";
              mgDetail.textContent = txt;
            });
            c.appendChild(b);
          });
      });
    });
    c.appendChild(mgDetail);
    if ((mg.events || []).length) {
      sub("Newest learning events");
      (mg.events || []).slice(0, 5).forEach(function (e) {
        para(c, "• " + e.label, "note");
      });
    }
  }
  var t = d.latest_trade || {};
  if (t.ts) {
    sub("Latest finished trade → next pick");
    para(c, when(t.ts) + " · " + t.lane, "note");
    para(c, t.title + " — " + signed(t.pnl || 0) + " on " + money(t.cost) + " in");
    para(c, t.next, "note");
    (t.why || []).forEach(function (l) { para(c, "• " + l, "note"); });
  }
  return c;
}
function renderHome() {
  var top = $("home-top"), rest = $("home-rest");
  top.textContent = ""; rest.textContent = "";
  if (!S.setup) {
    var c0 = card("NOT STARTED YET");
    para(c0, "Fake money is not started yet — pick an amount once on the PC Home screen and everything starts itself. Nothing can be started from the phone.");
    top.appendChild(c0); return;
  }
  var c = card(S.stopped ? "EMERGENCY STOP IS ON" : "RIGHT NOW");
  para(c, S.running_text);
  para(c, S.watching, "note");
  if (S.approvals_waiting) para(c, "Needs you on the PC: " + S.approvals_waiting +
    (S.approvals_waiting === 1 ? " decision." : " decisions."), "warn");
  else para(c, S.needs_you, "note");
  top.appendChild(c);
  var m = S.money, mc = card("YOUR BALANCE");
  mc.appendChild(el("div", "big", money(m.worth)));
  para(mc, "Your total balance right now — cash, open trades at what they are worth, and set aside.", "note");
  mc.appendChild(row("Cash free", money(m.cash)));
  mc.appendChild(row("Waiting to buy — $0 bought yet", money(m.waiting)));
  mc.appendChild(row("In trades — worth now", money(m.in_trades)));
  mc.appendChild(row("Set aside", money(m.vault)));
  para(mc, finishedWords(), "note");
  if (Number(m.vault)) para(mc, "Set aside " + money(m.vault) +
    (m.vault_sweeps_on ? " — sweeps on: " + (m.vault_pct || 25) +
     "% of each win's profit" + (m.vault_pct_origin === "joshua" ?
     " (Joshua set that percent)." :
     " (the percent was the assistant's default).")
     : " — sweeps off right now."), "note");
  para(mc, priceWords(), S.reconciliation_problem ? "note bad" : "note");
  para(mc, "No profit is proven.", "note");
  top.appendChild(mc);
  var oc = card("OPEN TRADES");
  if (!(S.open_trades || []).length) {
    var a = (S.lane_counts || {}).all || {};
    para(oc, "No open trades — the hive is looking.");
    para(oc, "Lifetime possible-trade checks: " + count(a.refused) + " passed on, " +
      count(a.no_fill) + " could not buy, " + count((S.counts || {}).finished) +
      " finished. Same market can be checked more than once.", "note");
  } else S.open_trades.forEach(function (t) { oc.appendChild(tradeNode(t, false)); });
  rest.appendChild(oc);
  rest.appendChild(lanesCard());
  rest.appendChild(learningCard());
  if ((S.activity || []).length) {
    var ac = card("LATEST");
    S.activity.forEach(function (x) { para(ac, x, "note"); });
    rest.appendChild(ac);
  }
}
function renderTrades() {
  var host = $("trades-data"); host.textContent = "";
  var a = (S.lane_counts || {}).all || {}, p = (S.lane_counts || {}).polymarket || {},
      g = (S.lane_counts || {}).gaps || {};
  var c = card("TRADES — ALL LANES");
  para(c, "Lifetime possible-trade checks: " + count(a.refused) + " passed on · " +
    count(a.no_fill) + " could not buy · " + count(a.open) + " open · " +
    count(a.pending) + " waiting · " + count((S.counts || {}).finished) +
    " finished (" + signed(S.money.finished) + ").");
  para(c, "Same market can be checked more than once. Polymarket: " + count(p.markets) +
    " markets, " + count(p.checks) + " checks, " + count(p.candidate_refused) +
    " candidate refusals. Price gaps: " + count(g.judged) + " checks.", "note");
  para(c, "Coin and Kalshi Yes+No gap checks stay separate on the PC Trades screen.", "note");
  host.appendChild(c);
  var oc = card("OPEN AND WAITING");
  if (!(S.open_trades || []).length) para(oc, "No open trades — the hive is looking.");
  else S.open_trades.forEach(function (t) { oc.appendChild(tradeNode(t, false)); });
  host.appendChild(oc);
  var fc = card("FINISHED — NEWEST FIRST");
  para(fc, finishedWords(), "note");
  if (!(S.finished_trades || []).length) para(fc, "No trade has finished yet.");
  else S.finished_trades.forEach(function (t) { fc.appendChild(tradeNode(t, true)); });
  host.appendChild(fc);
  if ((S.refused || []).length) {
    var rc = card("PASSED ON — NEWEST");
    para(rc, "Passing on a bad trade is the hive doing its job. It is not a trade and not a loss.", "note");
    S.refused.forEach(function (t) {
      var n = el("div", "trade");
      n.appendChild(el("div", "tag", String(t.lane_label || "").toUpperCase()));
      n.appendChild(el("div", "name", t.label));
      para(n, t.why, "note");
      rc.appendChild(n);
    });
    host.appendChild(rc);
  }
}
function renderWork() {
  var host = $("work-data"); host.textContent = "";
  var w = S.work || {};
  var c = card("WORKING NOW");
  if ((w.running || []).length) w.running.forEach(function (r) {
    para(c, r.lead + ": " + r.job + " (" + ago(r.ts) +
      (r.copies > 1 ? ", " + r.copies + " copies" : "") + ")");
  }); else para(c, S.stopped ? "Emergency Stop is on — no new trades or work. Open trades stay watched."
    : "Between checks. The lanes keep their own paced checks; nothing is waiting on a click.");
  host.appendChild(c);
  host.appendChild(lanesCard("LEADS"));
  if ((w.choices || []).length) {
    var cc = card("LATEST CHOICES");
    w.choices.forEach(function (x) {
      var n = el("div", "trade");
      n.appendChild(el("div", "tag", String(x.lane || "").toUpperCase() + " · " + x.state +
        (x.ts ? " · " + ago(x.ts) : "")));
      n.appendChild(el("div", "name", x.title + (x.side ? " · " + x.side : "") +
        (x.price ? " · " + x.price : "")));
      para(n, (x.role ? x.role + ": " : "") + (x.why || ""), "note");
      cc.appendChild(n);
    });
    host.appendChild(cc);
  }
  host.appendChild(learningCard());
  if ((w.learning || []).length) {
    var lc = card("LEARNING RECORD");
    w.learning.forEach(function (x) { para(lc, x, "note"); });
    host.appendChild(lc);
  }
  if ((w.crews || []).length) {
    var kc = card("CREWS");
    w.crews.forEach(function (x) {
      var n = el("div", "trade");
      n.appendChild(el("div", "name", x.lead + " lead"));
      para(n, x.job + " (" + x.state + (x.ts ? ", " + ago(x.ts) : "") + ")", "note");
      para(n, (x.workers || []).map(function (v) {
        return v.name + (v.copies > 1 ? " x" + v.copies : "") + " " + v.state;
      }).join(" · "), "note");
      kc.appendChild(n);
    });
    host.appendChild(kc);
  }
  var jc = card("FILE JOBS");
  if ((w.jobs || []).length) w.jobs.forEach(function (j) {
    var n = el("div", "trade");
    n.appendChild(el("div", "name", j.title));
    para(n, j.summary || j.status, "note");
    jc.appendChild(n);
  }); else para(jc, "The Files crew is waiting — the trading crews keep working by themselves. File jobs start on the PC.", "note");
  host.appendChild(jc);
  if ((w.logged || []).length) {
    var gc = card("RECORDS");
    w.logged.forEach(function (r) { para(gc, ago(r.ts) + " — " + r.text, "note"); });
    host.appendChild(gc);
  }
}
function renderSettings() {
  var host = $("settings-data"); host.textContent = "";
  var c = card("SETTINGS");
  para(c, "DUBHUB and learning set trade size and plans automatically. No strategy sliders or tuning.");
  if (S.setup) para(c, "Fake money: started with " + money(S.money.started) +
    ", worth " + money(S.money.worth) + " now.", "note");
  else para(c, "Fake money is not started yet — pick an amount on the PC Home screen.", "note");
  para(c, "The fake amount, lane on/off, background watcher, local model and backup stay on the PC Settings screen. The phone can refresh, answer questions, and stop or resume.", "note");
  host.appendChild(c);
  host.appendChild(lanesCard("WHAT IS ON"));
  var pc = card("THIS PHONE LINK");
  para(pc, "Home network only, one link for this session. Turning Phone off on the PC kills this link; the next link is a new one. Fake money only — no real orders anywhere.", "note");
  host.appendChild(pc);
  $("stop-words").textContent = S.stopped ?
    "Emergency Stop is ON. No new trades or work; open trades stay watched and sell by their own plan." :
    "Emergency Stop is off. It blocks new trades and new work only — it never dumps a trade you already have.";
  if (!armed) paintStop();
}
function paintStop() {
  var b = $("stop-go");
  b.textContent = S && S.stopped ? "Resume" : "Emergency Stop";
  b.className = S && S.stopped ? "resume" : "";
  $("stop-cancel").style.display = "none";
}
function disarm() { armed = null; clearTimeout(armTimer); paintStop(); }
function render() {
  if (!S) return;
  if (!S.ready) {
    $("status").textContent = S.words || "Waiting for the PC screen…";
    return;
  }
  var screenOld = S.snapshot_ts && ref() - S.snapshot_ts > 45;
  $("status").textContent = (screenOld ? "PC screen is old" :
    S.stopped ? "Emergency Stop is on" :
    S.running ? "Running" : "Not running") +
    (S.last_check_ts ? " · last real check " + ago(S.last_check_ts) : "") +
    " · PC screen " + ago(S.snapshot_ts) + " · updates every 3 seconds";
  if (S.snapshot_ts && ref() - S.snapshot_ts > 45)
    banner("The PC window has not pushed a fresh screen since " + when(S.snapshot_ts) +
      ". This is that saved screen, not live. DUBHUB's watcher may still be checking on the PC.", false);
  else banner("");
  renderHome(); renderTrades(); renderWork(); renderSettings();
}
function api(path, opts) {
  return fetch(path + "?k=" + encodeURIComponent(K), opts || {cache: "no-store"});
}
function poll() {
  if (polling) return;
  polling = true;
  api("/state").then(function (r) {
    if (r.status === 403) {
      banner("This link is old or wrong. Open Phone on the PC and scan the new code.", true);
      throw new Error("old link");
    }
    if (!r.ok) throw new Error("PC answered " + r.status);
    return r.json();
  }).then(function (data) {
    S = data; lastOk = Date.now(); render();
  }).catch(function (e) {
    if (String(e.message) === "old link") return;
    banner("Disconnected from the PC" + (S && S.snapshot_ts ?
      " — showing the last PC screen from " + when(S.snapshot_ts) + ", not live." :
      " — no PC screen has loaded yet.") +
      " DUBHUB may still be running on the PC. Same Wi-Fi, PC window open, Phone on.", true);
  }).then(function () { polling = false; });
}
function post(path, body) {
  return api(path, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body || {})}).then(function (r) {
    return r.json().catch(function () { return {ok: false, message: "The PC did not answer plainly."}; });
  });
}
$("refresh").addEventListener("click", function () {
  var b = $("refresh"); b.disabled = true; b.textContent = "Refreshing…";
  post("/refresh", {}).then(function (r) {
    if (!r.ok) banner(r.message || "Refresh did not work.", true);
    poll();
  }).catch(function () { poll(); }).then(function () {
    b.disabled = false; b.textContent = "Refresh";
  });
});
function ask() {
  var text = $("ask-text").value.trim();
  if (!text) { $("ask-answer").textContent = "Type a question first."; return; }
  $("ask-go").disabled = true;
  post("/ask", {text: text}).then(function (r) {
    $("ask-answer").textContent = r.message || "No answer came back.";
  }).catch(function () {
    $("ask-answer").textContent = "Disconnected — the question never reached the PC.";
  }).then(function () { $("ask-go").disabled = false; });
}
$("ask-go").addEventListener("click", ask);
$("ask-text").addEventListener("keydown", function (e) { if (e.key === "Enter") ask(); });
$("stop-go").addEventListener("click", function () {
  if (!S || !S.ready) return;
  var want = S.stopped ? "resume" : "stop";
  if (armed !== want) {
    armed = want;
    $("stop-go").textContent = want === "stop" ?
      "Tap again to confirm Emergency Stop" : "Tap again to confirm Resume";
    $("stop-cancel").style.display = "block";
    $("stop-note").textContent = want === "stop" ?
      "No new trades or work. Open trades stay watched and sell by their own plan — nothing is dumped." :
      "New trades and new work may start again. Cancelled entries stay cancelled.";
    clearTimeout(armTimer);
    armTimer = setTimeout(function () { disarm(); $("stop-note").textContent = ""; }, 12000);
    return;
  }
  disarm();
  $("stop-go").disabled = true;
  post(want === "stop" ? "/stop" : "/resume", {confirm: true}).then(function (r) {
    $("stop-note").textContent = r.message || "";
    poll();
  }).catch(function () {
    $("stop-note").textContent = "Disconnected — nothing was changed from the phone.";
  }).then(function () { $("stop-go").disabled = false; });
});
$("stop-cancel").addEventListener("click", function () {
  disarm(); $("stop-note").textContent = "Nothing changed.";
});
function show(name) {
  ["home", "trades", "work", "settings"].forEach(function (t) {
    $("tab-" + t).className = t === name ? "on" : "";
  });
  Array.prototype.forEach.call($("tabs").children, function (b) {
    b.className = b.getAttribute("data-tab") === name ? "on" : "";
  });
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  window.scrollTo(0, 0);
}
Array.prototype.forEach.call($("tabs").children, function (b) {
  b.addEventListener("click", function () { show(b.getAttribute("data-tab")); });
});
var start = (location.hash || "#home").slice(1);
show(["home", "trades", "work", "settings"].indexOf(start) >= 0 ? start : "home");
poll();
setInterval(poll, 3000);
</script>
</body>
</html>
"""


# -- the server -----------------------------------------------------------

_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy",
     "default-src 'none'; style-src 'unsafe-inline'; "
     "script-src 'unsafe-inline'; connect-src 'self'; "
     "img-src data:; base-uri 'none'; form-action 'none'; "
     "frame-ancestors 'none'"),
)


class PhoneDeck:
    """One LAN server, one pushed snapshot, four small controls.

    ``controls`` maps "refresh" / "ask" / "stop" / "resume" to
    callables the PC window supplies; each returns a dict with
    ``ok`` and ``message`` (ask takes the question text). The deck
    itself holds no farm, no database and no market client."""

    def __init__(self, controls=None):
        self.controls = dict(controls or {})
        self.token = secrets.token_urlsafe(16)
        self.host = "127.0.0.1"
        self.port = DEFAULT_PORT
        self._server = None
        self._lock = threading.Lock()
        self._snapshot = {"ready": False,
                          "words": "The PC window has not pushed "
                                   "a screen yet."}
        self._last_seen = None
        self._clients = set()
        self._auth_failures = {}
        self._auth_failure_total = 0
        self._posts = {}

    # snapshot in, snapshot out -- projection happens on the way in,
    # so what the server holds is already only what may leave.
    def set_snapshot(self, state):
        projected = project_state(state)
        with self._lock:
            self._snapshot = projected
        return projected

    def snapshot(self):
        with self._lock:
            out = json.loads(json.dumps(self._snapshot))
        out["served_ts"] = time.time()
        return out

    @property
    def running(self):
        return self._server is not None

    @property
    def url(self):
        return "http://%s:%d/?k=%s" % (self.host, self.port, self.token)

    def status(self):
        with self._lock:
            return {"running": self.running, "host": self.host,
                    "port": self.port,
                    "lan": self.host != "127.0.0.1",
                    "last_seen": self._last_seen,
                    "phones": len(self._clients),
                    "auth_failures": self._auth_failure_total,
                    "snapshot_ts": self._snapshot.get("snapshot_ts")}

    def _note_client(self, ip):
        with self._lock:
            self._last_seen = time.time()
            self._clients.add(ip)

    def _rate_ok(self, table, ip, limit):
        now = time.time()
        with self._lock:
            hits = [t for t in table.get(ip, []) if now - t < 60]
            table[ip] = hits
            return len(hits) < limit

    def _rate_hit(self, table, ip):
        with self._lock:
            table.setdefault(ip, []).append(time.time())

    def _control(self, name, *args):
        fn = self.controls.get(name)
        if not callable(fn):
            return {"ok": False,
                    "message": "That control is not wired up on the "
                               "PC. Nothing changed."}
        try:
            result = fn(*args)
        except Exception as exc:
            return {"ok": False,
                    "message": "That did not work on the PC: %s. "
                               "Nothing else changed."
                               % _text(exc, 160)}
        if isinstance(result, dict):
            return {"ok": bool(result.get("ok", True)),
                    "message": _text(result.get("message")
                                     or result.get("text"), 900)}
        if isinstance(result, (tuple, list)) and len(result) == 2:
            return {"ok": bool(result[0]),
                    "message": _text(result[1], 900)}
        return {"ok": result is not False,
                "message": _text(result, 900) if isinstance(result, str)
                           else "Done."}

    def start(self, host=None, port=DEFAULT_PORT):
        if self._server is not None:
            return self.status()
        # A fresh token for every session, minted before the server
        # accepts a single request: an old bookmark or QR photo
        # carries a dead key.
        self.token = secrets.token_urlsafe(16)
        with self._lock:
            self._auth_failures, self._posts = {}, {}
            self._auth_failure_total = 0
            self._clients, self._last_seen = set(), None
        self.host = host or lan_ip()
        deck = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 10
            server_version = "DUBHUB"
            sys_version = ""

            def log_message(self, *args):
                pass        # the token rides the URL; never log it

            def _send(self, code, body=b"", kind="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                for key, value in _HEADERS:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)

            def _json(self, code, payload):
                self._send(code, json.dumps(
                    payload, ensure_ascii=False).encode("utf-8"))

            def _authed(self):
                ip = self.client_address[0]
                if len(self.path) > 2048:
                    self._json(414, {"ok": False, "message": "Too long."})
                    return False
                if not _client_allowed(ip):
                    self._json(403, {"ok": False,
                                     "message": "Home network only."})
                    return False
                given = (parse_qs(urlparse(self.path).query)
                         .get("k") or [""])[0]
                if secrets.compare_digest(
                        given.encode("utf-8"),
                        str(deck.token).encode("utf-8")):
                    deck._note_client(ip)
                    return True
                with deck._lock:
                    deck._auth_failure_total += 1
                deck._rate_hit(deck._auth_failures, ip)
                if not deck._rate_ok(deck._auth_failures, ip,
                                     _AUTH_FAIL_MAX + 1):
                    self._json(429, {"ok": False,
                                     "message": "Too many wrong links. "
                                                "Wait a minute."})
                else:
                    self._json(403, {"ok": False,
                                     "message": "This link is old or "
                                                "wrong."})
                return False

            def do_GET(self):
                if not self._authed():
                    return
                path = urlparse(self.path).path
                if path == "/":
                    self._send(200, PAGE.encode("utf-8"),
                               "text/html; charset=utf-8")
                elif path == "/state":
                    self._json(200, deck.snapshot())
                else:
                    self._json(404, {"ok": False,
                                     "message": "Nothing is here."})

            def do_POST(self):
                if not self._authed():
                    return
                ip = self.client_address[0]
                if not deck._rate_ok(deck._posts, ip, _POST_MAX):
                    self._json(429, {"ok": False,
                                     "message": "Too many taps in a "
                                                "minute. Wait a little."})
                    return
                deck._rate_hit(deck._posts, ip)
                path = urlparse(self.path).path
                if path not in ("/refresh", "/ask", "/stop", "/resume"):
                    self._json(404, {"ok": False,
                                     "message": "Nothing is here."})
                    return
                if not str(self.headers.get("Content-Type") or "") \
                        .startswith("application/json"):
                    self._json(415, {"ok": False,
                                     "message": "JSON only."})
                    return
                try:
                    length = int(self.headers.get("Content-Length"))
                    if length < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self._json(400, {"ok": False,
                                     "message": "Bad request."})
                    return
                if length > POST_BODY_MAX:   # refused before reading
                    self._json(413, {"ok": False,
                                     "message": "Too big."})
                    return
                try:
                    body = json.loads(
                        self.rfile.read(length).decode("utf-8") or "{}")
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"ok": False,
                                     "message": "Bad request."})
                    return
                if path == "/refresh":
                    self._json(200, deck._control("refresh"))
                elif path == "/ask":
                    text = str(body.get("text") or "").strip()
                    if not text or len(text) > ASK_MAX:
                        self._json(400, {
                            "ok": False,
                            "message": "Type a question of %d "
                                       "characters or fewer." % ASK_MAX})
                        return
                    self._json(200, deck._control("ask", text))
                else:
                    if body.get("confirm") is not True:
                        self._json(400, {
                            "ok": False,
                            "message": "Not confirmed, so nothing "
                                       "changed."})
                        return
                    self._json(200, deck._control(path[1:]))

            def _refuse(self):
                self._json(405, {"ok": False,
                                 "message": "Not allowed here."})

            do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _refuse

        tries = [port] if port == 0 else \
            [port + i for i in range(PORT_TRIES)]
        last = None
        for candidate in tries:
            try:
                server = _DeckServer((self.host, candidate),
                                             Handler)
                break
            except OSError as exc:
                last, server = exc, None
        if server is None:
            raise DeckError(
                "The phone deck could not start on %s ports %d-%d (%s). "
                "Close whatever holds them, then press Phone again."
                % (self.host, tries[0], tries[-1], last))
        server.daemon_threads = True
        self._server = server
        self.port = int(server.server_address[1])
        threading.Thread(target=server.serve_forever,
                         kwargs={"poll_interval": 0.2},
                         daemon=True).start()
        return self.status()

    def stop(self):
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        # The session's token dies with the session, even for a
        # request already in flight.
        self.token = secrets.token_urlsafe(16)
        with self._lock:
            self._clients, self._last_seen = set(), None
        return self.status()
