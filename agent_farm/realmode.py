"""Real-money mode: the state and the marker.

The rules Joshua set, implemented as the only way in:

* Paper is the default and the starting state. A fresh install, a
  missing real ledger, a crash, an update -- all of them mean
  paper. Nothing turns real mode on except the person, in the app,
  on purpose.
* The control is ONE switch at the top of the app: Paper / Real.
  Flipping it to Real turns real money on for the app's lanes;
  flipping it back turns them off. One click each way, exactly
  like the paper lanes' own controls -- no typed commands, no
  special phrases, anywhere in the flow. Real mode then works
  exactly like paper mode, only the orders are real.
* The mode the person left is the mode that persists -- an update
  or a restart never changes it either way.
* While real mode is on, the whole app shows it: the theme shifts
  color and the REAL MONEY banner is on every screen, driven by
  :func:`marker` here, from the real ledger's own state.
* A real halt (``stop_all_real``) blocks every real order and is
  separate from the paper Emergency Stop; the paper stop never
  touches real positions and the real halt never touches paper.

Lane state is still recorded per lane in the real ledger (the
switch sets every lane together), because orders, exits and the
audit trail are per lane -- but no screen offers a per-lane real
switch. The top switch is the control.

This module is Windows-gated: every state-changing function refuses
to run anywhere else, so the Linux build can contain the code and
still have no real mode in it at all.
"""
import time

from . import platform_layer
from .real_ledger import RealLedger, exists as _real_exists

LANES = ("kalshi", "polymarket", "coins")


class RealModeError(RuntimeError):
    pass


def _require_windows():
    if not platform_layer.IS_WINDOWS:
        raise RealModeError(
            "Real-money mode is part of the Windows build only; "
            "this build stays paper.")


def _ledger(data_dir):
    return RealLedger(data_dir)


def _lane_key(lane, what):
    return "lane.%s.%s" % (lane, what)


def mode_state(data_dir):
    """The whole truth about real mode, from the real ledger only.
    No ledger file = paper, everywhere."""
    state = {"mode": "paper", "halted": False, "lanes": {
        lane: {"enabled": False, "enabled_ts": None}
        for lane in LANES}}
    if not _real_exists(data_dir):
        return state
    led = _ledger(data_dir)
    try:
        state["halted"] = led.get_meta("halted", "0") == "1"
        for lane in LANES:
            row = state["lanes"][lane]
            row["enabled"] = led.get_meta(
                _lane_key(lane, "enabled"), "0") == "1"
            ts = led.get_meta(_lane_key(lane, "enabled_ts"))
            row["enabled_ts"] = float(ts) if ts else None
        if any(r["enabled"] for r in state["lanes"].values()):
            state["mode"] = "real"
        return state
    finally:
        led.close()


def any_real(data_dir):
    return mode_state(data_dir)["mode"] == "real"


def marker(data_dir):
    """What the banner shows, or None in paper mode. The Windows
    app renders this on every screen while it is not None (and
    shifts the whole theme with it), so the mode can never be
    mistaken."""
    state = mode_state(data_dir)
    if state["mode"] != "real":
        return None
    on = [lane for lane in LANES if state["lanes"][lane]["enabled"]]
    text = "REAL MONEY MODE"
    if state["halted"]:
        text += " -- HALTED"
    return {"text": text, "lanes": on, "halted": state["halted"],
            "detail": "Real orders can be placed on: %s. "
                      "Everything else stays paper."
                      % (", ".join(on) if on else "nothing")}


def _set_lane(led, lane, on):
    led.set_meta(_lane_key(lane, "enabled"), "1" if on else "0")
    if on:
        led.set_meta(_lane_key(lane, "enabled_ts"),
                     repr(time.time()))


def set_app_mode(data_dir, on):
    """THE control: the top Paper/Real switch, flipped by the
    person in the app. On turns real money on for every lane at
    once; off turns every lane back to paper. One click, recorded
    in the real ledger's audit trail."""
    _require_windows()
    led = _ledger(data_dir)
    try:
        for lane in LANES:
            _set_lane(led, lane, bool(on))
        led.event("mode_on" if on else "mode_off",
                  "Real money turned %s for the whole app by the "
                  "Paper/Real switch." % ("ON" if on else "OFF"))
    finally:
        led.close()
    return mode_state(data_dir)


def enable_lane(data_dir, lane):
    """Turn one lane on in the ledger. The app's switch works
    through :func:`set_app_mode`; this per-lane primitive is what
    it is built from (and what a lane's own records key off)."""
    _require_windows()
    lane = str(lane).lower()
    if lane not in LANES:
        raise RealModeError("No such lane: %s" % lane)
    led = _ledger(data_dir)
    try:
        _set_lane(led, lane, True)
        led.event("lane_enabled",
                  "Real money turned ON for %s." % lane, lane=lane)
    finally:
        led.close()
    return mode_state(data_dir)


def disable_lane(data_dir, lane):
    _require_windows()
    lane = str(lane).lower()
    if lane not in LANES:
        raise RealModeError("No such lane: %s" % lane)
    led = _ledger(data_dir)
    try:
        _set_lane(led, lane, False)
        led.event("lane_disabled",
                  "Real money turned OFF for %s." % lane, lane=lane)
    finally:
        led.close()
    return mode_state(data_dir)


def set_halt(data_dir, on, reason=""):
    """The real-money halt: blocks every new real order. Existing
    real positions are managed by the real cycle (which cancels
    open orders when told to); the halt itself never dumps a
    position, the same rule as the paper Emergency Stop."""
    _require_windows()
    led = _ledger(data_dir)
    try:
        led.set_meta("halted", "1" if on else "0")
        led.event("halt_on" if on else "halt_off",
                  "Real-money halt %s. %s"
                  % ("ON" if on else "OFF", reason))
    finally:
        led.close()


def check_order_allowed(data_dir, lane):
    """Every gate a real order must pass, in one place, checked by
    the execution choke point -- never only by a screen. The lane
    must be on (the app's Paper/Real switch) and the halt must be
    off. Raises RealModeError; returns the lane state."""
    _require_windows()
    lane = str(lane).lower()
    if lane not in LANES:
        raise RealModeError("No such lane: %s" % lane)
    state = mode_state(data_dir)
    if state["halted"]:
        raise RealModeError(
            "Real money is halted. No real order can be placed "
            "until the halt is lifted in the app.")
    row = state["lanes"][lane]
    if not row["enabled"]:
        raise RealModeError(
            "Real money is not on for %s. Paper only there." % lane)
    return row
