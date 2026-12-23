"""Loads the YAML config into plain dataclasses.

This is the only place the checker reads data. Numbers from the chain get into the YAML through `sync`.
"""

import datetime as dt
import math
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

CASH_TYPES = ("instant", "lending", "dex", "other_chain", "locked")
BRIDGED_CASH_TYPES = ("instant", "lending", "dex")
DEPENDENCY_TYPES = ("protocol", "stablecoin", "chain", "collateral")
BIGGEST = tuple(f"biggest_{kind}" for kind in DEPENDENCY_TYPES)  # scenario shorthands, e.g. biggest_stablecoin
DEFAULT_EXIT_DAYS = {"instant": 0.0, "lending": 1.0, "dex": 1.0, "other_chain": 2.0}

STRATEGY_FIELDS = (
    "id",
    "name",
    "address",
    "amount",
    "leverage",
    "exit_discount",
    "cash",
    "withdrawable_now",
    "sellable_24h",
    "after_bridge",
    "exit_days",
    "added",
    "tags",
    "dependencies",
)
VAULT_FIELDS = (
    "name",
    "asset",
    "as_of",
    "contracts",
    "idle",
    "tranches",
    "locked_outside_tranches",
    "junior_withdrawals_in_cooldown",
    "withdrawals_due_7d",
    "top_instant_holders",
    "junior_cooldown_days",
    "loss_report_days",
    "strategies",
    "scenarios",
)

REQUIRED: Any = object()


class ConfigError(Exception):
    pass


@dataclass
class Rules:
    one_dependency_max_loss: float
    one_dependency_max_share: float
    worst_case_max_loss: float
    cash_one_tx_min: float
    cash_24h_min: float
    junior_min_share: float
    new_strategy_share: float
    new_strategy_weeks: float
    warning_margin: float
    lending_haircut: float
    dex_max_loss: float
    loss_if_it_breaks: dict[int, float]
    risk_group_max_share: dict[int, float | None]  # None: no cap


@dataclass
class Dependency:
    name: str
    risk_score: int
    type: str
    note: str | None


@dataclass
class Use:
    """One entry in a strategy's dependencies."""

    name: str
    weight: float
    loss: float | None  # overrides the risk score's loss if it breaks
    role: str | None  # "collateral": a collateral we lend against


@dataclass
class Strategy:
    id: str
    name: str
    address: str | None  # where sync reads it
    amount: float
    leverage: float
    exit_discount: float
    cash: str
    withdrawable_now: float | None
    sellable_24h: float | None
    after_bridge: str | None
    exit_days: float | None
    added: dt.date | None
    tags: list[str]
    dependencies: list[Use]


@dataclass
class Shock:
    dependency: str | None  # a dependency name or one of BIGGEST
    tag: str | None
    loss: float
    collateral_loss: float | None


@dataclass
class Scenario:
    name: str
    shocks: list[Shock]


@dataclass
class AsOf:
    """When sync read the numbers from the chain."""

    block: int
    time: dt.datetime  # UTC


@dataclass
class Contracts:
    """Where sync reads the numbers from."""

    vault: str
    senior: str
    junior: str
    equity: str
    locked: str | None  # the vault's locked variant, e.g. Locked yvUSD
    since_block: int  # the vault's first block: logs are read from here


@dataclass
class Vault:
    name: str
    asset: str
    as_of: AsOf | None
    contracts: Contracts | None
    idle: float
    senior: float  # tranche sizes
    junior: float
    equity: float
    locked_outside_tranches: float  # in the vault with a cooldown, but not in a tranche
    junior_withdrawals_in_cooldown: float | None
    withdrawals_due_7d: float | None
    top_instant_holders: float | None
    junior_cooldown_days: float | None
    loss_report_days: float | None
    strategies: list[Strategy]
    scenarios: list[Scenario]


@dataclass
class Config:
    rules: Rules
    dependencies: dict[str, Dependency]
    vault: Vault


def load(vault: str) -> Config:
    """Reads rules.yaml, dependencies.yaml and vaults/<vault>.yaml."""
    path = CONFIG_DIR / "vaults" / f"{vault.lower()}.yaml"
    if not path.is_file():
        known = ", ".join(sorted(p.stem for p in path.parent.glob("*.yaml")))
        raise ConfigError(f"unknown vault '{vault}' (known: {known})")
    rules = _rules(_read(CONFIG_DIR / "rules.yaml"))
    dependencies = _dependencies(_read(CONFIG_DIR / "dependencies.yaml"))
    return Config(rules, dependencies, _vault(_read(path), path.name, dependencies))


def _read(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text())
    except OSError as e:
        raise ConfigError(f"can't read {path}: {e.strerror}") from None
    except (yaml.YAMLError, ValueError) as e:  # ValueError: a date like 2026-02-30
        raise ConfigError(f"{path.name}: {e}") from None


def _rules(data: Any) -> Rules:
    names = tuple(f.name for f in fields(Rules))
    f = _Fields(data, "rules.yaml", names)
    losses = {
        score: _not_negative(loss, f"rules.yaml: loss_if_it_breaks {score}")
        for score, loss in _by_score(f, "loss_if_it_breaks").items()
    }
    group_caps = {
        score: None if cap is None else _not_negative(cap, f"rules.yaml: risk_group_max_share {score}")
        for score, cap in _by_score(f, "risk_group_max_share").items()
    }
    numbers = {name: f.number(name) for name in names if name not in ("loss_if_it_breaks", "risk_group_max_share")}
    for name, value in numbers.items():
        if value < 0:
            raise ConfigError(f"rules.yaml: {name} can't be {value:g}")
    return Rules(**numbers, loss_if_it_breaks=losses, risk_group_max_share=group_caps)


def _by_score(f: "_Fields", key: str) -> dict[int, Any]:
    """A rules.yaml table with one entry for each risk score 1 to 5, in order."""
    table = f.get(key)
    if not isinstance(table, dict) or set(table) != {1, 2, 3, 4, 5}:
        raise ConfigError(f"rules.yaml: {key} needs one entry for each risk score 1 to 5")
    return {score: table[score] for score in sorted(table)}


def _dependencies(data: Any) -> dict[str, Dependency]:
    if not isinstance(data, dict):
        raise ConfigError("dependencies.yaml: expected one entry per dependency")
    dependencies = {}
    for key, entry in data.items():
        name = str(key)
        f = _Fields(entry, f"dependencies.yaml '{name}'", ("risk_score", "type", "note"))
        score = f.number("risk_score")
        if score not in (1, 2, 3, 4, 5):
            raise ConfigError(f"{f.where}: risk_score must be 1 to 5, got {score:g}")
        if name.startswith("biggest_"):
            raise ConfigError(f"{f.where}: names starting with biggest_ are kept for scenarios")
        note = f.get("note", None)
        dependencies[name] = Dependency(name, int(score), f.choice("type", DEPENDENCY_TYPES), note and str(note))
    return dependencies


def _vault(data: Any, where: str, dependencies: dict[str, Dependency]) -> Vault:
    f = _Fields(data, where, VAULT_FIELDS)
    tranches = _Fields(f.get("tranches"), f"{where} tranches", ("senior", "junior", "equity"))
    strategies = [_strategy(s, where, dependencies) for s in f.items("strategies")]
    ids = [s.id for s in strategies]
    for sid in ids:
        if sid == "idle" or ids.count(sid) > 1:
            raise ConfigError(f"{where}: strategy id '{sid}' is {'kept for idle' if sid == 'idle' else 'used twice'}")
    return Vault(
        name=f.text("name"),
        asset=f.text("asset"),
        as_of=_as_of(f.get("as_of", None), where),
        contracts=_contracts(f.get("contracts", None), where),
        idle=f.number("idle"),
        senior=tranches.number("senior"),
        junior=tranches.number("junior"),
        equity=tranches.number("equity"),
        locked_outside_tranches=f.number("locked_outside_tranches", 0.0),
        junior_withdrawals_in_cooldown=f.maybe("junior_withdrawals_in_cooldown"),
        withdrawals_due_7d=f.maybe("withdrawals_due_7d"),
        top_instant_holders=f.maybe("top_instant_holders"),
        junior_cooldown_days=f.maybe("junior_cooldown_days"),
        loss_report_days=f.maybe("loss_report_days"),
        strategies=strategies,
        scenarios=[_scenario(s, where, dependencies) for s in f.items("scenarios")],
    )


def _as_of(data: Any, where: str) -> AsOf | None:
    if data is None:
        return None
    f = _Fields(data, f"{where} as_of", ("block", "time"))
    block, time = f.get("block"), f.get("time")
    if block is None or time is None:  # not synced yet
        return None
    try:
        read = time if isinstance(time, dt.datetime) else dt.datetime.fromisoformat(str(time))
    except ValueError:
        raise ConfigError(f"{f.where}: 'time' must be a time like 2026-01-31T12:00:00Z, got {time!r}") from None
    utc = read.replace(tzinfo=dt.UTC) if read.tzinfo is None else read.astimezone(dt.UTC)
    return AsOf(f.whole("block"), utc)


def _contracts(data: Any, where: str) -> Contracts | None:
    if data is None:
        return None
    f = _Fields(data, f"{where} contracts", tuple(field.name for field in fields(Contracts)))
    return Contracts(
        vault=f.address("vault"),
        senior=f.address("senior"),
        junior=f.address("junior"),
        equity=f.address("equity"),
        locked=f.maybe_address("locked"),
        since_block=f.whole("since_block"),
    )


def _strategy(data: Any, where: str, dependencies: dict[str, Dependency]) -> Strategy:
    f = _Fields(data, _named(f"{where} strategy", data, "id"), STRATEGY_FIELDS)
    cash = f.choice("cash", CASH_TYPES)
    after_bridge = f.choice("after_bridge", BRIDGED_CASH_TYPES) if cash == "other_chain" else None
    counts_as = after_bridge or cash
    uses = [_use(entry, f.where, dependencies) for entry in f.items("dependencies")]
    names = [use.name for use in uses]
    for name in names:
        if names.count(name) > 1:
            raise ConfigError(f"{f.where}: dependency '{name}' is listed twice")
    return Strategy(
        id=f.text("id"),
        name=f.text("name"),
        address=f.maybe_address("address"),
        amount=f.number("amount"),
        leverage=f.number("leverage", 1.0),
        exit_discount=f.number("exit_discount", 0.0),
        cash=cash,
        withdrawable_now=f.maybe("withdrawable_now", REQUIRED if counts_as == "lending" else None),
        sellable_24h=f.maybe("sellable_24h", REQUIRED if counts_as == "dex" else None),
        after_bridge=after_bridge,
        exit_days=f.maybe("exit_days", REQUIRED if cash == "locked" else None),
        added=f.date("added", None),
        tags=[str(tag) for tag in f.items("tags", [])],
        dependencies=uses,
    )


def _use(data: Any, where: str, dependencies: dict[str, Dependency]) -> Use:
    entry = {"name": data} if isinstance(data, str) else data  # a plain name is short for {name: ...}
    f = _Fields(entry, f"{where} dependency", ("name", "weight", "loss", "role"))
    name = f.text("name")
    if name not in dependencies:
        raise ConfigError(f"{where}: unknown dependency '{name}' (add it to dependencies.yaml)")
    role = f.get("role", None)
    if role not in (None, "collateral"):
        raise ConfigError(f"{where}: dependency '{name}' role must be collateral, got {role!r}")
    return Use(name, f.number("weight", 1.0), f.maybe("loss", None), role)


def _scenario(data: Any, where: str, dependencies: dict[str, Dependency]) -> Scenario:
    f = _Fields(data, _named(f"{where} scenario", data, "name"), ("name", "shocks"))
    shocks = []
    for entry in f.items("shocks"):
        shock = _Fields(entry, f"{f.where} shock", ("dependency", "tag", "loss", "collateral_loss"))
        dependency, tag = shock.get("dependency", None), shock.get("tag", None)
        if (dependency is None) == (tag is None):
            raise ConfigError(f"{shock.where}: needs either a dependency or a tag")
        if not isinstance(dependency or tag, str):
            raise ConfigError(f"{shock.where}: dependency or tag must be a name, got {dependency or tag!r}")
        if "collateral_loss" in shock.data and shock.data["collateral_loss"] is None:
            raise ConfigError(f"{shock.where}: collateral_loss can't be null (leave it out to use loss)")
        if dependency is not None and dependency not in dependencies and dependency not in BIGGEST:
            raise ConfigError(
                f"{shock.where}: unknown dependency '{dependency}' (use one from dependencies.yaml or {', '.join(BIGGEST)})"
            )
        shocks.append(Shock(dependency, tag and str(tag), shock.number("loss"), shock.maybe("collateral_loss", None)))
    return Scenario(f.text("name"), shocks)


def _named(where: str, data: Any, key: str) -> str:
    """Where an entry is, by its id or name when it has one: for error messages."""
    return f"{where} '{data[key]}'" if isinstance(data, dict) and data.get(key) else where


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConfigError(f"{where} must be a number, got {value!r}")
    return float(value)


def _not_negative(value: Any, where: str) -> float:
    number = _number(value, where)
    if number < 0:
        raise ConfigError(f"{where} can't be {number:g}")
    return number


class _Fields:
    """One YAML mapping. Errors say where the problem is."""

    def __init__(self, data: Any, where: str, known: tuple[str, ...]) -> None:
        if not isinstance(data, dict):
            raise ConfigError(f"{where}: expected a mapping, got {data!r}")
        unknown = [str(key) for key in data if key not in known]
        if unknown:
            raise ConfigError(f"{where}: unknown field {', '.join(unknown)}")
        self.data = data
        self.where = where

    def get(self, key: str, default: Any = REQUIRED) -> Any:
        if key in self.data:
            return self.data[key]
        if default is REQUIRED:
            raise ConfigError(f"{self.where}: missing required field '{key}'")
        return default

    def maybe(self, key: str, default: Any = REQUIRED) -> float | None:
        """A number, or None when it's null (unknown)."""
        value = self.get(key, default)
        return None if value is None else _number(value, f"{self.where}: '{key}'")

    def number(self, key: str, default: Any = REQUIRED) -> float:
        value = self.maybe(key, default)
        if value is None:
            raise ConfigError(f"{self.where}: '{key}' can't be null")
        return value

    def whole(self, key: str) -> int:
        """A whole number that isn't negative, like a block number."""
        value = self.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(f"{self.where}: '{key}' must be a whole number, got {value!r}")
        return int(value)

    def text(self, key: str) -> str:
        value = self.get(key)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{self.where}: '{key}' must be text, got {value!r}")
        return value

    def address(self, key: str) -> str:
        """A contract address. It has to be in quotes, since YAML reads a bare 0x... as a number."""
        value = self.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
            raise ConfigError(f"{self.where}: '{key}' must be an address in quotes, like \"0x…\", got {value!r}")
        return value

    def maybe_address(self, key: str) -> str | None:
        return None if self.get(key, None) is None else self.address(key)

    def choice(self, key: str, options: tuple[str, ...]) -> str:
        value = self.get(key)
        if value not in options:
            raise ConfigError(f"{self.where}: '{key}' must be one of {' | '.join(options)}, got {value!r}")
        return str(value)

    def date(self, key: str, default: Any = REQUIRED) -> dt.date | None:
        value = self.get(key, default)
        if isinstance(value, dt.datetime):
            return value.date()
        if value is None or isinstance(value, dt.date):
            return value
        try:
            return dt.date.fromisoformat(str(value))
        except ValueError:
            raise ConfigError(f"{self.where}: '{key}' must be a date (YYYY-MM-DD), got {value!r}") from None

    def items(self, key: str, default: Any = REQUIRED) -> list[Any]:
        value = self.get(key, default)
        if not isinstance(value, list):
            raise ConfigError(f"{self.where}: '{key}' must be a list, got {value!r}")
        return value
