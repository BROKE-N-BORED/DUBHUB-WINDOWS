"""Real-money mode: the state, the gates, and the marker.

The rules Joshua set, implemented as the only way in:

* Paper is the default and the starting state. A fresh install, a
  missing real ledger, a crash, an update -- all of them mean
  paper. Nothing turns real mode on except the person, in the app,
  on purpose.
* Real mode is per lane (kalshi / polymarket / coins). Turning one
  lane on never turns another on.
* Enabling a lane takes a typed phrase, not a click: the person
  types ``ENABLE REAL KALSHI`` (the lane's own phrase). The first
  real order on a lane takes a second typed phrase at order time
  (``FIRST REAL ORDER KALSHI``). Both facts are recorded in the
  real ledger's audit trail.
* The mode the person left is the mode that persists -- an update
  or a restart never changes it either way.
* While any lane is on, the marker exists: every screen of the
  Windows build carries an unmistakable REAL MONEY banner, driven
  by :func:`marker` here, from the real ledger's own state.
* A real halt (``stop_all_real``) blocks every real order and is
  separate from the paper Emergency Stop; the paper stop never
  touches real positions and the real halt never touches paper.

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


class NeedsConfirmation(RealModeError):
    """A typed confirmation is missing; the caller shows the phrase
    to type. Raised before any venue is contacted."""


def _require_windows():
    if not platform_layer.IS_WINDOWS:
        raise RealModeError(
            "Real-money mode is part of the Windows build only; "
            "this build stays paper.")


def _ledger(data_dir):
    return RealLedger(data_dir)


def enable_phrase(lane):
    return "ENABLE REAL %s" % lane.upper()


def first_order_phrase(lane):
    return "FIRST REAL ORDER %s" % lane.upper()


def _lane_key(lane, what):
    return "lane.%s.%s" % (lane, what)


def mode_state(data_dir):
    """The whole truth about real mode, from the real ledger only.
    No ledger file = paper, everywhere."""
    state = {"mode": "paper", "halted": False, "lanes": {
        lane: {"enabled": False, "first_order_confirmed": False,
               "enabled_ts": None} for lane in LANES}}
    if not _real_exists(data_dir):
        return state
    led = _ledger(data_dir)
    try:
        state["halted"] = led.get_meta("halted", "0") == "1"
        for lane in LANES:
            row = state["lanes"][lane]
            row["enabled"] = led.get_meta(
                _lane_key(lane, "enabled"), "0") == "1"
            row["first_order_confirmed"] = led.get_meta(
                _lane_key(lane, "first_confirmed"), "0") == "1"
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
    app renders this on every screen while it is not None, so the
    mode can never be mistaken."""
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


def enable_lane(data_dir, lane, typed):
    """Turn one lane on. Requires the exact typed phrase."""
    _require_windows()
    lane = str(lane).lower()
    if lane not in LANES:
        raise RealModeError("No such lane: %s" % lane)
    if (typed or "").strip() != enable_phrase(lane):
        raise NeedsConfirmation(
            "To turn on real money for %s, type exactly: %s"
            % (lane, enable_phrase(lane)))
    led = _ledger(data_dir)
    try:
        led.set_meta(_lane_key(lane, "enabled"), "1")
        led.set_meta(_lane_key(lane, "enabled_ts"),
                     repr(time.time()))
        led.event("lane_enabled",
                  "Real money turned ON for %s by typed confirmation."
                  % lane, lane=lane)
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
        led.set_meta(_lane_key(lane, "enabled"), "0")
        led.event("lane_disabled",
                  "Real money turned OFF for %s." % lane, lane=lane)
    finally:
        led.close()
    return mode_state(data_dir)


def confirm_first_order(data_dir, lane, typed):
    """The second typed gate, passed once per lane, at the person's
    own pace -- the first real order cannot slip through on the
    enable click alone."""
    _require_windows()
    lane = str(lane).lower()
    if (typed or "").strip() != first_order_phrase(lane):
        raise NeedsConfirmation(
            "Before the first real order on %s, type exactly: %s"
            % (lane, first_order_phrase(lane)))
    led = _ledger(data_dir)
    try:
        led.set_meta(_lane_key(lane, "first_confirmed"), "1")
        led.event("first_order_confirmed",
                  "First real order on %s confirmed by typed phrase."
                  % lane, lane=lane)
    finally:
        led.close()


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
    the execution choke point -- never only by a screen. Raises
    RealModeError / NeedsConfirmation; returns the lane state."""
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
    if not row["first_order_confirmed"]:
        raise NeedsConfirmation(
            "The first real order on %s still needs its typed "
            "confirmation: %s" % (lane, first_order_phrase(lane)))
    return row
