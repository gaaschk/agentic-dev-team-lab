"""Synthetic briefs and host-owned checkers for the composed SDLC.

Each checker parses one declarative JSON file from a proposal and computes the
result in host code over synthetic data. None of them runs proposed code,
shell commands, or migrations; a proposal can only supply data."""

import json
from decimal import Decimal, InvalidOperation

from workflows.managed import Checker

BUG = ("Checkout charges the $5.00 shipping fee on an order of exactly $50.00. Orders of "
       "$50.00 or more should ship free. Nothing else about shipping should change.")
FEATURE = ("Customers keep asking for 'better saved carts'. We don't know whether they mean "
           "sharing a cart, reminders, or keeping it across devices. Work out what to build first.")
MIGRATION = ("Rename the customer field fullname to name and store balance as integer cents instead "
             "of a dollar string. Rehearse it, with a way back, before anyone touches real data.")


def _load(proposal, path):
    """The named file's JSON, or a failure message. Never imports or runs it."""
    files = [f for f in proposal.get("files", ()) if f.get("path") == path]
    if len(files) != 1:
        return None, [f"{path}: expected exactly one file with this path in the proposal"]
    try:
        return json.loads(files[0]["content"]), []
    except ValueError as exc:
        return None, [f"{path}: not valid JSON ({exc})"]


SHIPPING = "shipping_rules.json"
ORDERS = ((1999, 500), (4999, 500), (5000, 0), (12000, 0))  # (total, expected fee) in cents


def check_shipping(proposal):
    rules, failures = _load(proposal, SHIPPING)
    if failures:
        return failures
    if (not isinstance(rules, dict) or set(rules) != {"fee_cents", "free_from_cents"}
            or any(type(v) is not int or v < 0 for v in rules.values())):
        return [f"{SHIPPING}: expected exactly fee_cents and free_from_cents as nonnegative integers"]
    out = []
    for total, expected in ORDERS:
        fee = 0 if total >= rules["free_from_cents"] else rules["fee_cents"]
        if fee != expected:
            out.append(f"order of {total} cents: fee {fee}, expected {expected}")
    return out


SHIPPING_CHECKER = Checker(
    "shipping rules check",
    f"Parses {SHIPPING} as data and computes the fee for synthetic orders of 1999, 4999, 5000, "
    "and 12000 cents in host code. Static data check: no proposed code runs.",
    check_shipping,
    baseline={"files": [{"path": SHIPPING,
                         "content": json.dumps({"fee_cents": 500, "free_from_cents": 5001})}]},
)


MAPPING = "migration.json"
ROWS = ({"id": 1, "fullname": "Ada Example", "balance": "12.50"},
        {"id": 2, "fullname": "Bo Sample", "balance": "0.05"},
        {"id": 3, "fullname": "Cy Test", "balance": "100.00"})
MIGRATED = ({"id": 1, "name": "Ada Example", "balance": 1250},
            {"id": 2, "name": "Bo Sample", "balance": 5},
            {"id": 3, "name": "Cy Test", "balance": 10000})


def _apply(mapping, rows, back=False):
    """The host's two operations, forward or rolled back. Raises ValueError on bad data."""
    rename = {v: k for k, v in mapping["rename"].items()} if back else mapping["rename"]
    result = []
    for row in rows:
        row = dict(row)
        for old, new in rename.items():
            if old not in row or new in row:
                raise ValueError(f"row {row.get('id')}: cannot rename {old} to {new}")
            row[new] = row.pop(old)
        for field in mapping["dollars_to_cents"]:
            if back:
                row[field] = f"{Decimal(row[field]) / 100:.2f}"
            else:
                cents = Decimal(row[field]) * 100
                if cents != cents.to_integral_value():
                    raise ValueError(f"row {row['id']}: {field} has fractions of a cent")
                row[field] = int(cents)
        result.append(row)
    return result


def check_migration(proposal):
    mapping, failures = _load(proposal, MAPPING)
    if failures:
        return failures
    if (not isinstance(mapping, dict) or set(mapping) != {"rename", "dollars_to_cents"}
            or not isinstance(mapping["rename"], dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in mapping["rename"].items())
            or not isinstance(mapping["dollars_to_cents"], list)
            or not all(isinstance(f, str) for f in mapping["dollars_to_cents"])):
        return [f"{MAPPING}: expected rename (object of strings) and dollars_to_cents (list of strings)"]
    try:
        forward = _apply(mapping, ROWS)
        if forward != list(MIGRATED):
            return [f"rehearsal on synthetic rows: got {forward}, expected {list(MIGRATED)}"]
        if _apply(mapping, forward, back=True) != list(ROWS):
            return ["rollback rehearsal did not restore the synthetic rows exactly"]
    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
        return [f"rehearsal on synthetic rows failed: {exc}"]
    return []


MIGRATION_CHECKER = Checker(
    "migration rehearsal",
    f"Parses {MAPPING} (rename and dollars_to_cents only) and applies it, then its rollback, to "
    "three synthetic rows in host code. Rehearsal only: no real data, no proposed code runs.",
    check_migration,
)
