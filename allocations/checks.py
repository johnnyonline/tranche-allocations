"""The allocation rules. All the math lives here; every number comes from config."""

import copy
import datetime as dt
import math
from dataclasses import dataclass, field

from allocations.config import DEFAULT_EXIT_DAYS, Dependency, Rules, Scenario, Strategy, Use, Vault

OK, WARNING, NEEDS_DATA, BREACH, NA = "OK", "Warning", "Needs data", "Breach", "n/a"
SEVERITY = {NA: 0, OK: 1, WARNING: 2, NEEDS_DATA: 3, BREACH: 4}
TRANCHE_TOLERANCE = 0.01  # how far the tranche sizes can be from TVL and still count as the whole vault


class MoveError(Exception):
    pass


@dataclass
class Missing:
    """A null input that went into a rule, counted as 0."""

    owner: str  # strategy id, or "vault"
    field: str
    gain: float = 0.0  # the most a real value could add to the rule's value (0: it could only make things worse)


@dataclass
class Rule:
    number: int
    description: str
    unit: str  # how value and limit read: junior | tvl | instant | amount | share | days
    sign: str  # what OK means: value ≤, ≥ or > limit
    value: float | None = None
    limit: float | None = None
    status: str = NA
    worst: list[str] = field(default_factory=list)  # rules 1 to 4 and 9: the worst item they check
    missing: list[Missing] = field(default_factory=list)


@dataclass
class Link:
    """One strategy's exposure to one of its dependencies."""

    strategy: Strategy
    use: Use
    exposure: float
    loss_rate: float
    loss: float


@dataclass
class DependencyRow:
    name: str
    exposure: float
    loss: float
    loss_rates: list[float]
    rule_1: str
    rule_2: str


@dataclass
class GroupRow:
    """Rule 4: everything at risk score `score` or riskier."""

    score: int
    shares: dict[str, float]  # strategy id -> how much of it counts toward the group
    exposure: float
    limit: float
    status: str


@dataclass
class ScenarioRow:
    name: str
    loss: float
    picked: dict[str, str]  # dependency type -> the dependency biggest_<type> picked


@dataclass
class CapRow:
    strategy: Strategy
    cap: float
    rule: int | None  # what sets the cap
    dependency: str | None  # or the risk group, for rule 4


@dataclass
class Move:
    amount: float
    source: str  # strategy id or idle
    target: str


@dataclass
class Report:
    numbers: Rules
    vault: Vault
    today: dt.date
    tvl: float
    leaving: float  # junior capital in cooldown, which isn't counted
    tranched: float  # tranche money, without what is leaving
    junior_capital: float
    junior: float  # the vault loss that would use up all junior capital
    instant: float  # what can leave the vault without a cooldown
    rules: list[Rule]
    dependencies: list[DependencyRow]
    groups: list[GroupRow]
    scenarios: list[ScenarioRow]
    caps: list[CapRow]

    @property
    def partly_tranched(self) -> bool:
        """Whether the vault also has money outside the tranches."""
        return self.tranched < (1 - TRANCHE_TOLERANCE) * (self.tvl - self.leaving)

    @property
    def overbooked(self) -> bool:
        """Whether the tranches and the locked money outside them add up to more than the vault holds."""
        booked = self.tranched + self.leaving + self.vault.locked_outside_tranches
        return booked > (1 + TRANCHE_TOLERANCE) * self.tvl


def run(numbers: Rules, dependencies: dict[str, Dependency], vault: Vault, today: dt.date) -> Report:
    """Runs every rule on the vault's book."""
    strategies, margin = vault.strategies, numbers.warning_margin
    tvl = vault.idle + sum(s.amount for s in strategies)
    leaving = vault.junior_withdrawals_in_cooldown or 0
    junior_capital = vault.junior + vault.equity - leaving
    tranched = vault.senior + junior_capital
    # The tranches only take their share of a vault loss, so `junior` is the vault loss that uses up junior capital
    junior = junior_capital * (tvl - leaving) / tranched if tranched > 0 else 0.0
    instant = max(tvl - vault.junior - vault.equity - vault.locked_outside_tranches, 0.0)
    junior_missing = []  # counting it as 0 can only make junior capital look bigger
    if vault.junior_withdrawals_in_cooldown is None:
        junior_missing.append(Missing("vault", "junior_withdrawals_in_cooldown"))

    # Rules 1 and 2: one dependency breaking
    links = [_link(s, use, numbers, dependencies) for s in strategies for use in s.dependencies]
    limit_1 = numbers.one_dependency_max_loss * junior
    limit_2 = numbers.one_dependency_max_share * tvl
    rows = _dependency_rows(links, dependencies, limit_1, limit_2, margin)
    rule_1 = _worst(
        Rule(1, "Loss if one dependency breaks", "junior", "≤", missing=list(junior_missing)),
        [(row.name, row.loss, limit_1, row.rule_1) for row in rows],
    )
    rule_2 = _worst(
        Rule(2, "TVL in one dependency", "tvl", "≤"),
        [(row.name, row.exposure, limit_2, row.rule_2) for row in rows],
    )

    # Rule 3: worst-case scenarios
    limit_3 = numbers.worst_case_max_loss * junior
    scenarios = [_scenario_loss(scenario, strategies, links, rows, dependencies) for scenario in vault.scenarios]
    rule_3 = _worst(
        Rule(3, "Worst-case scenario loss", "junior", "≤", missing=list(junior_missing)),
        [(row.name, row.loss, limit_3, _at_most(row.loss, limit_3, margin)) for row in scenarios],
    )

    # Rule 4: TVL at each risk score or riskier
    groups = _group_rows(strategies, dependencies, numbers.risk_group_max_share, tvl, margin)
    rule_4 = _worst(
        Rule(4, "TVL at a risk score or riskier", "tvl", "≤"),
        [(f"risk {g.score}+", g.exposure, g.limit, g.status) for g in groups],
    )

    # Rules 5 and 6: cash for withdrawals
    cash_now, missing_5 = _cash(strategies, vault.idle, numbers.lending_haircut, within_24h=False)
    rule_5 = _check(
        Rule(5, "Cash in one transaction", "instant", "≥", missing=missing_5),
        cash_now,
        numbers.cash_one_tx_min * instant,
        margin,
    )
    cash_24h, missing_6 = _cash(strategies, vault.idle, numbers.lending_haircut, within_24h=True)
    if vault.top_instant_holders is None:  # only the share part is used
        missing_6.append(Missing("vault", "top_instant_holders"))
    if vault.withdrawals_due_7d is None:
        missing_6.append(Missing("vault", "withdrawals_due_7d"))
    instant_exits = max(vault.top_instant_holders or 0, numbers.cash_24h_min * instant)
    rule_6 = _check(
        Rule(6, "Cash within 24h", "amount", "≥", missing=missing_6),
        cash_24h,
        instant_exits + (vault.withdrawals_due_7d or 0),
        margin,
    )

    # Rule 7: junior capital's share of the tranches
    rule_7 = Rule(7, "Junior capital as % of tranche money", "share", "≥")
    if tranched > 0:
        rule_7.missing = list(junior_missing)
        rule_7 = _check(rule_7, junior_capital / tranched, numbers.junior_min_share, margin)

    # Rule 8: junior cooldown
    rule_8 = _cooldown(vault, margin)

    # Rule 9: new strategies start small
    new = [s for s in strategies if s.added is not None and (today - s.added).days < 7 * numbers.new_strategy_weeks]
    new_limits = [numbers.new_strategy_share * _cap(s, links, rows, limit_1, None)[0] for s in new]
    rule_9 = _worst(
        Rule(
            9,
            f"New strategies vs {pct(numbers.new_strategy_share)} of their rule 1 cap",
            "amount",
            "≤",
            missing=list(junior_missing) if new else [],
        ),
        [(s.id, s.amount, limit, _at_most(s.amount, limit, margin)) for s, limit in zip(new, new_limits)],
    )

    return Report(
        numbers=numbers,
        vault=vault,
        today=today,
        tvl=tvl,
        leaving=leaving,
        tranched=tranched,
        junior_capital=junior_capital,
        junior=junior,
        instant=instant,
        rules=[rule_1, rule_2, rule_3, rule_4, rule_5, rule_6, rule_7, rule_8, rule_9],
        dependencies=rows,
        groups=groups,
        scenarios=scenarios,
        caps=[CapRow(s, *_cap(s, links, rows, limit_1, limit_2, groups)) for s in strategies],
    )


def move(vault: Vault, moves: list[Move]) -> Vault:
    """A copy of the vault with the moves applied, in order."""
    after = copy.deepcopy(vault)
    by_id = {s.id: s for s in after.strategies}
    for m in moves:
        for end in (m.source, m.target):
            if end != "idle" and end not in by_id:
                raise MoveError(f"unknown strategy id '{end}' (known: idle, {', '.join(by_id)})")
        if m.source == m.target:
            raise MoveError(f"can't move from {m.source} to itself")
        held = after.idle if m.source == "idle" else by_id[m.source].amount
        if m.amount > held and not math.isclose(m.amount, held, rel_tol=1e-9):
            raise MoveError(f"{m.source} holds {_plain(held)}, can't move {_plain(m.amount)} out of it")
        amount = min(m.amount, held)  # moving "all of it" leaves exactly 0
        if m.source == "idle":
            after.idle -= amount
        else:
            by_id[m.source].amount -= amount
        if m.target == "idle":
            after.idle += amount
        else:
            by_id[m.target].amount += amount
    return after


def _link(s: Strategy, use: Use, numbers: Rules, dependencies: dict[str, Dependency]) -> Link:
    rate = use.loss if use.loss is not None else numbers.loss_if_it_breaks[dependencies[use.name].risk_score]
    rate = min(rate + s.exit_discount, 1.0)
    exposure = s.amount * s.leverage * use.weight
    loss = min(exposure * rate, s.amount * use.weight)  # a loop can't lose more than we put in
    return Link(s, use, exposure, rate, loss)


def _dependency_rows(
    links: list[Link], dependencies: dict[str, Dependency], limit_1: float, limit_2: float, margin: float
) -> list[DependencyRow]:
    rows = []
    for name in dependencies:
        mine = [link for link in links if link.use.name == name]
        if mine:
            exposure, loss = sum(link.exposure for link in mine), sum(link.loss for link in mine)
            rates = sorted({link.loss_rate for link in mine})
            rows.append(
                DependencyRow(
                    name, exposure, loss, rates, _at_most(loss, limit_1, margin), _at_most(exposure, limit_2, margin)
                )
            )
    return rows


def _group_rows(
    strategies: list[Strategy],
    dependencies: dict[str, Dependency],
    caps: dict[int, float | None],
    tvl: float,
    margin: float,
) -> list[GroupRow]:
    """Rule 4. A strategy counts toward "risk N or riskier" by the weights of its dependencies scored N or more."""
    rows = []
    for score, cap in caps.items():
        if cap is None:  # no cap
            continue
        shares: dict[str, float] = {}
        for s in strategies:
            share = min(sum(use.weight for use in s.dependencies if dependencies[use.name].risk_score >= score), 1.0)
            if share > 0:
                shares[s.id] = share
        if shares:
            exposure = sum(s.amount * s.leverage * shares[s.id] for s in strategies if s.id in shares)
            limit = cap * tvl
            rows.append(GroupRow(score, shares, exposure, limit, _at_most(exposure, limit, margin)))
    return rows


def _scenario_loss(
    scenario: Scenario,
    strategies: list[Strategy],
    links: list[Link],
    rows: list[DependencyRow],
    dependencies: dict[str, Dependency],
) -> ScenarioRow:
    hits = {s.id: 0.0 for s in strategies}
    picked = {}
    for shock in scenario.shocks:
        if shock.dependency is None:
            for s in strategies:
                if shock.tag in s.tags:
                    hits[s.id] += shock.loss * s.amount * s.leverage
            continue
        name = shock.dependency
        if name.startswith("biggest_"):
            kind = name.removeprefix("biggest_")
            candidates = [row for row in rows if dependencies[row.name].type == kind]
            if not candidates:
                picked[kind] = "none"
                continue
            name = picked[kind] = max(candidates, key=lambda row: row.exposure).name
        for link in links:
            if link.use.name == name:
                rate = shock.loss
                if link.use.role == "collateral" and shock.collateral_loss is not None:
                    rate = shock.collateral_loss
                hits[link.strategy.id] += rate * link.exposure
    return ScenarioRow(scenario.name, sum(min(hits[s.id], s.amount) for s in strategies), picked)


def _cash(strategies: list[Strategy], idle: float, haircut: float, within_24h: bool) -> tuple[float, list[Missing]]:
    """Cash we could pay out in one transaction (rule 5) or within 24h (rule 6)."""
    total = idle
    missing: list[Missing] = []
    for s in strategies:
        if s.amount <= 0:
            continue
        kind = s.cash
        if within_24h and kind == "other_chain":
            kind = s.after_bridge or kind
        if kind == "instant":
            total += s.amount
        elif kind == "lending":
            if s.withdrawable_now is None:
                missing.append(Missing(s.id, "withdrawable_now", haircut * s.amount))
            total += haircut * min(s.withdrawable_now or 0, s.amount)
        elif kind == "dex" and within_24h:
            if s.sellable_24h is None:
                missing.append(Missing(s.id, "sellable_24h", s.amount))
            total += min(s.sellable_24h or 0, s.amount)
    return total, missing


def _cooldown(vault: Vault, margin: float) -> Rule:
    """Rule 8: the junior cooldown must be longer than the slowest exit and the time a loss takes to show up."""
    rule = Rule(8, "Junior cooldown vs slowest exit and loss reporting", "days", ">")
    if vault.loss_report_days is None:
        rule.missing.append(Missing("vault", "loss_report_days"))
    days = [vault.loss_report_days or 0.0]
    for s in vault.strategies:
        if s.amount <= 0:  # nothing to exit
            continue
        if s.exit_days is None and s.cash == "locked":
            rule.missing.append(Missing(s.id, "exit_days"))
        days.append(s.exit_days if s.exit_days is not None else DEFAULT_EXIT_DAYS.get(s.cash, 0.0))
    if vault.junior_cooldown_days is None:
        rule.missing.append(Missing("vault", "junior_cooldown_days", math.inf))
    return _check(rule, vault.junior_cooldown_days or 0.0, max(days), margin)


def _cap(
    s: Strategy,
    links: list[Link],
    rows: list[DependencyRow],
    limit_1: float,
    limit_2: float | None,
    groups: list[GroupRow] | None = None,
) -> tuple[float, int | None, str | None]:
    """The most the strategy could hold under rule 1 (and rules 2 and 4 if given) if everything else stays the same."""
    totals = {row.name: row for row in rows}
    options: list[tuple[int, float, float, str]] = []  # (rule, room left, room used per unit held, what sets it)
    for link in links:
        if link.strategy is not s:
            continue
        row, weight = totals[link.use.name], link.use.weight
        options.append(
            (1, limit_1 - (row.loss - link.loss), min(s.leverage * weight * link.loss_rate, weight), link.use.name)
        )
        if limit_2 is not None:
            options.append((2, limit_2 - (row.exposure - link.exposure), s.leverage * weight, link.use.name))
    for group in groups or []:
        share = group.shares.get(s.id, 0.0)
        room = group.limit - (group.exposure - s.amount * s.leverage * share)
        options.append((4, room, s.leverage * share, f"risk {group.score}+"))
    best: tuple[float, int | None, str | None] = (math.inf, None, None)
    for rule, room, per_unit, by in options:
        if per_unit > 0 and room / per_unit < best[0]:
            best = (room / per_unit, rule, by)
    return max(best[0], 0.0), best[1], best[2]


def _at_most(value: float, limit: float, margin: float) -> str:
    if value > limit:
        return BREACH
    return WARNING if value > (1 - margin) * limit else OK


def _check(rule: Rule, value: float, limit: float, margin: float) -> Rule:
    """Sets the rule's value, limit and status."""
    rule.value, rule.limit = value, limit
    if rule.sign == "≤":
        rule.status = _at_most(value, limit, margin)
    else:  # ≥, or > for strictly more
        short = value <= limit if rule.sign == ">" else value < limit
        rule.status = BREACH if short else WARNING if value < (1 + margin) * limit else OK
    return _needs_data(rule)


def _worst(rule: Rule, items: list[tuple[str, float, float, str]]) -> Rule:
    """For rules checked per dependency, scenario, strategy or risk group: (label, value, limit, status) of each."""
    if not items:
        return rule

    def badness(item: tuple[str, float, float, str]) -> tuple[int, float, float]:
        _, value, limit, status = item
        share = value / limit if limit > 0 else math.inf if value > 0 else 0.0  # 0 of a 0 limit is nothing used
        return SEVERITY[status], share, value

    top = max(items, key=badness)
    _, rule.value, rule.limit, rule.status = top
    rule.worst = [item[0] for item in items if item[1:] == top[1:]]
    return _needs_data(rule)


def _needs_data(rule: Rule) -> Rule:
    """A failing rule is Needs data if its missing inputs, filled in, could fix it.

    Only minimum rules (≥, >) have inputs like that: a missing input in rules 1 to 4 and 9 could only make them worse.
    """
    if rule.status != BREACH or rule.sign == "≤" or rule.value is None or rule.limit is None:
        return rule
    best = rule.value + sum(m.gain for m in rule.missing)
    if best > rule.limit or (rule.sign == "≥" and best == rule.limit):
        rule.status = NEEDS_DATA
    return rule


def pct(x: float) -> str:
    """A config share as a percentage: 0.25 -> 25%, 0.005 -> 0.5%."""
    return f"{x * 100:g}%"


def _plain(x: float) -> str:
    return f"{x:,.2f}".removesuffix(".00")
