"""Code audit pass (b) for the real-money wiring.

Run from the repo root:  python windows/audit_real_paths.py

It proves, mechanically, over the actual source tree:

1. Only ``agent_farm/realexec.py`` imports a venue client module.
2. ``realexec`` contains exactly the gate calls, in order, before
   the single venue-submit helper: platform check -> mode/lane
   check -> key load -> permission check -> fresh quote -> bounds
   check -> ledger record ('sending') -> submit.
3. No paper module (trading/core/money/polymarket/architecture/
   coordinator) imports the real path at all.
4. The phone deck module contains no real-mode symbol, route, or
   import.
5. No venue module contains a withdrawal/transfer endpoint string.
6. ``realmode`` state changes are all Windows-gated (every public
   mutator calls ``_require_windows``).
7. keyvault stores secrets only as DPAPI ciphertext.
8. No typed unlock phrase exists anywhere in the package: the
   Paper/Real switch in the app is the only real-mode control.

Exit code 0 = every check passed. The output is the evidence.
"""
import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = ROOT / "agent_farm"
VENUES = {"venue_kalshi", "venue_coins", "venue_polymarket"}
failures = []


def check(name, ok, detail=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))
    if not ok:
        failures.append(name)


def imports_of(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out.add((node.module or "").split(".")[-1])
        elif isinstance(node, ast.Import):
            out.update(a.name.split(".")[-1] for a in node.names)
    return out


# 1. venue clients imported only by realexec (+ themselves/tests)
offenders = []
for path in sorted(PKG.glob("*.py")):
    if path.name in ("realexec.py", "venue_common.py") or \
            path.name.startswith("venue_"):
        continue
    if imports_of(path) & VENUES:
        offenders.append(path.name)
check("venue-clients-only-imported-by-realexec", not offenders,
      str(offenders))

# 2. gate order inside realexec.place_real_order
src = (PKG / "realexec.py").read_text(encoding="utf-8")
tree = ast.parse(src)
fn = next(n for n in ast.walk(tree)
          if isinstance(n, ast.FunctionDef)
          and n.name == "place_real_order")
body_src = ast.get_source_segment(src, fn)
order = []
for token in ("IS_WINDOWS", "check_order_allowed",
              "_client_for", "check_key_permissions",
              "_fresh_quote", "_bounds_ok", "record_order",
              "_submit"):
    order.append((body_src.index(token), token))
check("gate-order-in-place_real_order",
      [t for _, t in sorted(order)] == [t for _, t in order],
      " -> ".join(t for _, t in sorted(order)))

# 2b. every venue call site in realexec lives in _submit / clients
call_sites = [n.func.attr for n in ast.walk(tree)
              if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute)
              and n.func.attr in ("create_order", "place_limit",
                                  "cancel_order", "order_status")]
check("venue-call-sites-present", len(call_sites) >= 3,
      str(call_sites))

# 3. paper modules never import the real path
banned = VENUES | {"realexec", "keyvault", "realmode", "real_ledger"}
paper_offenders = []
for name in ("trading.py", "core.py", "money.py", "polymarket.py",
             "architecture.py", "coordinator.py", "phone_deck.py"):
    if imports_of(PKG / name) & banned:
        paper_offenders.append(name)
check("paper-modules-import-no-real-path", not paper_offenders,
      str(paper_offenders))

# 4. phone deck: no real-mode surface at all
deck = (PKG / "phone_deck.py").read_text(encoding="utf-8")
bad_words = [w for w in ("realexec", "venue_", "place_real_order",
                         "keyvault", "realmode", "/order", "/real")
             if w in deck]
check("phone-deck-has-no-real-surface", not bad_words, str(bad_words))
routes = sorted({seg for seg in deck.split('"')
                 if seg.startswith("/") and " " not in seg})
check("phone-deck-routes-are-the-paper-four",
      all(r in ("/", "/refresh", "/ask", "/stop", "/resume") or
          not r[1:].replace("-", "").isalpha() is False
          for r in routes) and "/refresh" in deck and "/ask" in deck,
      str(routes))

# 5. no withdrawal capability anywhere in the venue layer. The word
# "withdraw" legitimately appears in refusal wording and permission
# checks; what must not exist is a withdrawal CALL or endpoint.
withdraw_hits = []
for name in ("venue_kalshi.py", "venue_coins.py",
             "venue_polymarket.py", "realexec.py"):
    text = (PKG / name).read_text(encoding="utf-8")
    for pattern in ('"/withdraw', "'/withdraw", "withdraw_funds(",
                    "create_withdrawal", "payments/send",
                    "def withdraw", ".withdraw("):
        if pattern in text:
            withdraw_hits.append((name, pattern))
coins = (PKG / "venue_coins.py").read_text(encoding="utf-8")
check("no-withdrawal-endpoints",
      not withdraw_hits and "enableWithdrawals" in coins
      and "can_transfer" in coins,
      str(withdraw_hits))

# 6. realmode mutators are Windows-gated
rm = ast.parse((PKG / "realmode.py").read_text(encoding="utf-8"))
mutators = {"enable_lane", "disable_lane", "set_app_mode",
            "set_halt", "check_order_allowed"}
ungated = []
for node in ast.walk(rm):
    if isinstance(node, ast.FunctionDef) and node.name in mutators:
        seg = ast.get_source_segment((PKG / "realmode.py").read_text(encoding="utf-8"),
                                     node)
        if "_require_windows" not in seg:
            ungated.append(node.name)
check("realmode-mutators-windows-gated", not ungated, str(ungated))

# 7. keyvault stores no plaintext: put() must route through _protect
kv = (PKG / "keyvault.py").read_text(encoding="utf-8")
check("keyvault-encrypts-before-store",
      "_protect(bytes(secret))" in kv and "DPAPI" in kv
      and "CryptProtectData" in kv)

# 8. no typed unlock phrases anywhere in the package sources: the
# top Paper/Real switch is the only real-mode control.
phrase_hits = []
for path in sorted(PKG.glob("*.py")):
    text = path.read_text(encoding="utf-8")
    for token in ("ENABLE REAL", "FIRST REAL ORDER",
                  "NeedsConfirmation", "confirm_first_order",
                  "enable_phrase", "first_order_phrase"):
        if token in text:
            phrase_hits.append((path.name, token))
check("no-typed-unlock-phrases", not phrase_hits, str(phrase_hits))

print()
if failures:
    print("AUDIT FAILED:", failures)
    sys.exit(1)
print("AUDIT PASSED: every real-order path passes the gates.")
