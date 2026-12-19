"""Trading keys for the Windows real-money mode, kept in Windows'
own protected storage and nowhere else.

Design rules, all enforced here:

* Windows only. The vault refuses to operate anywhere else --
  real-money mode is a Windows-build feature, and a key must never
  land in a store this module cannot vouch for.
* Secrets are encrypted with DPAPI (CryptProtectData) under the
  current Windows user, with an app-specific entropy, so a blob is
  useless copied to another machine, another user, or another
  program that does not know the entropy.
* The vault file (``key-vault.json`` in the data folder) holds only
  DPAPI ciphertext plus harmless metadata (which venue, when it was
  saved, a short fingerprint of the public key id). Secrets are
  never in the SQLite databases, never in a log, never in a backup
  this app makes.
* Nothing here ever prints, returns in an error, or logs a secret.

The DPAPI calls sit behind two small functions so the vault logic
itself is testable; the encryption itself is the operating system's.
"""
import base64
import hashlib
import json
import os
import time
from pathlib import Path

from . import platform_layer

_ENTROPY = b"DUBHUB.keyvault.v1"
_FILE = "key-vault.json"


class VaultUnavailable(RuntimeError):
    """The vault cannot run here (not Windows / DPAPI missing)."""


def available():
    return bool(platform_layer.IS_WINDOWS)


def _require():
    if not platform_layer.IS_WINDOWS:
        raise VaultUnavailable(
            "Trading keys live in Windows protected storage (DPAPI); "
            "this is not Windows, so no key can be saved or read here.")


# -- DPAPI, behind two small functions ---------------------------------------

def _blob(data):
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob = DATA_BLOB(len(data), ctypes.cast(
        buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def _protect(data: bytes) -> bytes:
    _require()
    import ctypes
    blob_in, _keep_in = _blob(data)
    blob_ent, _keep_ent = _blob(_ENTROPY)
    blob_out, _ = _blob(b"")
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), "DUBHUB trading key",
        ctypes.byref(blob_ent), None, None, 0x1,
        ctypes.byref(blob_out))
    if not ok:
        raise VaultUnavailable("Windows protected storage refused "
                               "the key (DPAPI protect failed).")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _unprotect(blob: bytes) -> bytes:
    _require()
    import ctypes
    blob_in, _keep_in = _blob(blob)
    blob_ent, _keep_ent = _blob(_ENTROPY)
    blob_out, _ = _blob(b"")
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
        None, None, 0x1, ctypes.byref(blob_out))
    if not ok:
        raise VaultUnavailable("Windows protected storage could not "
                               "read the key back (DPAPI unprotect "
                               "failed).")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


# -- the vault file: ciphertext and metadata only ------------------------------

def _path(data_dir):
    return Path(data_dir) / _FILE


def _load(data_dir):
    try:
        out = json.loads(_path(data_dir).read_text(encoding="utf-8"))
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def _save(data_dir, whole):
    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(whole, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fingerprint(public_id):
    """A short non-secret fingerprint of a public key id, safe to
    show on screen and in records."""
    return hashlib.sha256(str(public_id).encode()).hexdigest()[:10]


def put(data_dir, venue, public_id, secret: bytes, extra_public=None):
    """Save one venue's secret. ``public_id`` is the non-secret half
    (API key id / key name); ``secret`` is the secret bytes (private
    key PEM, API secret, wallet key) and is never stored raw."""
    _require()
    if not secret:
        raise ValueError("Nothing to save: the secret is empty.")
    whole = _load(data_dir)
    whole[str(venue)] = {
        "public_id": str(public_id),
        "fingerprint": fingerprint(public_id),
        "saved_ts": time.time(),
        "cipher": base64.b64encode(_protect(bytes(secret))).decode(),
        "extra_public": dict(extra_public or {}),
    }
    _save(data_dir, whole)
    return whole[str(venue)]["fingerprint"]


def get(data_dir, venue):
    """(public_id, secret_bytes) or None. The secret exists in
    memory only for the caller's immediate use."""
    _require()
    row = _load(data_dir).get(str(venue))
    if not row:
        return None
    secret = _unprotect(base64.b64decode(row["cipher"]))
    return row.get("public_id", ""), secret


def has(data_dir, venue):
    if not platform_layer.IS_WINDOWS:
        return False
    return str(venue) in _load(data_dir)


def venues_saved(data_dir):
    """Metadata only -- safe for screens and records."""
    return {name: {"public_id": row.get("public_id", ""),
                   "fingerprint": row.get("fingerprint", ""),
                   "saved_ts": row.get("saved_ts")}
            for name, row in _load(data_dir).items()}


def public_meta(data_dir, venue):
    """The non-secret metadata saved with a key (public id,
    fingerprint, extra public fields like a Polymarket funder
    address), or None. Never returns the cipher."""
    row = _load(data_dir).get(str(venue))
    if not row:
        return None
    return {k: v for k, v in row.items() if k != "cipher"}


def delete(data_dir, venue):
    whole = _load(data_dir)
    whole.pop(str(venue), None)
    _save(data_dir, whole)


def secret_values(data_dir):
    """Every saved secret, for redaction of logs and errors only.
    Callers must never print or store the result."""
    _require()
    out = []
    for venue in _load(data_dir):
        got = get(data_dir, venue)
        if got:
            out.append(got[1])
    return out
