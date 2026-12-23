"""Puts what sync read into a vault's YAML file. Every other line stays as it is."""

import json
import re
from typing import Any

import yaml  # type: ignore[import-untyped]

from allocations.config import Vault
from sync.chain import Snapshot

Path = tuple[str, ...]  # e.g. ("tranches", "senior") or ("strategies", "morpho_og", "amount")
Value = int | float | str | None

LINE = re.compile(r"(?P<head>\s*(?:- )?(?P<key>\w+):) *(?P<value>[^#]*?) *(?P<note>#.*)?")
GUESS = re.compile(r"todo|placeholder", re.I)  # how the file marks a value that's still a guess


class WriteError(Exception):
    pass


def values(vault: Vault, read: Snapshot) -> dict[Path, Value]:
    """Every value sync fills in, by where it goes in the file."""
    digits = 0 if read.decimals <= 8 else 4  # whole units for USD-sized assets, decimals for ETH

    def units(raw: int) -> int | float:
        value = round(raw / 10**read.decimals, digits)
        return value if digits else int(value)

    out: dict[Path, Value] = {
        ("as_of", "block"): read.block,
        ("as_of", "time"): f"{read.time:%Y-%m-%dT%H:%M:%SZ}",
        ("idle",): units(read.idle),
        ("tranches", "senior"): units(read.senior),
        ("tranches", "junior"): units(read.junior),
        ("tranches", "equity"): units(read.equity),
        ("junior_withdrawals_in_cooldown",): units(read.cooling),
        ("withdrawals_due_7d",): units(read.due),
        ("top_instant_holders",): units(read.top_holders),
    }
    if read.locked is not None:
        out[("locked_outside_tranches",)] = units(read.locked)
    for s in vault.strategies:
        on_chain = read.strategies[s.id]
        out["strategies", s.id, "amount"] = units(on_chain.amount)
        if on_chain.leverage is not None:
            out["strategies", s.id, "leverage"] = round(on_chain.leverage, 2)
        if s.cash == "lending":  # on another chain it would need that chain, so it's left alone
            withdrawable = on_chain.withdrawable
            out["strategies", s.id, "withdrawable_now"] = None if withdrawable is None else units(withdrawable)
    return out


def apply(text: str, wanted: dict[Path, Value], where: str) -> str:
    """The file's text with the wanted values in place."""
    lines = text.split("\n")
    index = _index(lines)
    for path, value in wanted.items():
        if path not in index:
            raise WriteError(
                f"{where}: no line for {'.'.join(path)} (sync fills in lines that are there, one value each)"
            )
        lines[index[path]] = _set(lines[index[path]], value)
    return "\n".join(lines)


def check(old: str, new: str, wanted: dict[Path, Value], where: str) -> None:
    """Makes sure the new text is the old one with only the wanted values changed."""
    expected = yaml.safe_load(old)
    for path, value in wanted.items():
        _parent(expected, path)[path[-1]] = value
    if yaml.safe_load(new) != expected:
        raise WriteError(f"{where}: the edit didn't come out as intended, so nothing was written")


def changes(old: str, wanted: dict[Path, Value]) -> list[str]:
    """One line for each value that changes, old → new."""
    before = yaml.safe_load(old)
    found = [(path, _parent(before, path).get(path[-1]), value) for path, value in wanted.items()]
    return [f"{'.'.join(path)}: {_text(was)} → {_text(value)}" for path, was, value in found if was != value]


def _index(lines: list[str]) -> dict[Path, int]:
    """Which line holds each value: top-level keys, keys one level down, and each strategy's fields by its id."""
    found: dict[Path, int] = {}
    strategies: list[dict[str, tuple[int, str]]] = []  # each strategy's fields: the line and the value on it
    top = ""
    for i, line in enumerate(lines):
        m = LINE.fullmatch(line)
        if m is None:
            continue
        indent, item = len(line) - len(line.lstrip(" ")), line.startswith("  - ")
        if indent == 0:
            top = m["key"]
            found[(top,)] = i
        elif top == "strategies":
            if item:
                strategies.append({m["key"]: (i, m["value"])})
            elif indent == 4 and strategies:
                strategies[-1][m["key"]] = (i, m["value"])
        elif indent == 2 and not item:
            found[top, m["key"]] = i
    for fields in strategies:
        if "id" in fields:
            sid = fields["id"][1].strip("\"'")
            found.update({("strategies", sid, key): i for key, (i, _) in fields.items()})
    return found


def _set(line: str, value: Value) -> str:
    m = LINE.fullmatch(line)
    assert m  # _index only points at lines that match
    filled = f"{m['head']} {_text(value)}"
    note = m["note"]
    if note is None or (value is not None and GUESS.search(note)):  # a value read from the chain isn't a guess
        return filled
    return filled.ljust(max(m.start("note"), len(filled) + 2)) + note


def _text(value: Value) -> str:
    if value is None:
        return "null"
    return json.dumps(value) if isinstance(value, str) else repr(value)


def _parent(data: Any, path: Path) -> Any:
    """The mapping in the parsed file that holds the path's value."""
    if len(path) == 1:
        return data
    if path[0] != "strategies":
        return data[path[0]]
    return next(s for s in data["strategies"] if str(s["id"]) == path[1])
