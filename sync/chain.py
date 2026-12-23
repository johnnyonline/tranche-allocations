"""Reads a vault's numbers from the chain, all at one block."""

import datetime as dt
from dataclasses import dataclass
from typing import Any

from eth_abi.abi import decode, encode
from eth_abi.exceptions import DecodingError
from web3 import Web3
from web3.types import LogReceipt

from allocations.config import Strategy, Vault

MULTICALL3 = Web3.to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")
AGGREGATE3 = Web3.keccak(text="aggregate3((address,bool,bytes)[])")[:4]
BATCH = 150  # calls per multicall
BEHIND_TIP = 3  # blocks, so every node behind the RPC already has the block
LOG_RANGES = (None, 500_000, 100_000, 10_000, 2_000)  # blocks per request, widest first (None: all at once)
DUE_WITHIN = 7 * 86_400  # seconds: what counts for withdrawals_due_7d
CANDIDATES = 10  # the biggest holders by the logs, read again with balanceOf
DUST = 1e-6  # debt in strategies missing from the file that's ignored, as a share of the vault
UNBURNED = 0.01  # how far the logs can be above totalSupply: shares that unlocked but aren't burned yet
ZERO = "0x" + "0" * 40

TRANSFER = "Transfer(address,address,uint256)"
STRATEGY_CHANGED = "StrategyChanged(address,uint256)"
COOLDOWN_STARTED = (
    "CooldownStarted(address,uint256,uint256,uint256)",  # a tranche
    "CooldownStarted(address,uint256,uint256)",  # the locked variant
)

UINT = ("uint256",)
Key = tuple[str, ...]


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class Call:
    target: str
    function: str  # e.g. balanceOf(address)
    returns: tuple[str, ...] = UINT
    args: tuple[Any, ...] = ()


@dataclass
class StrategyRead:
    amount: int
    leverage: float | None  # None: not a looper, or it holds nothing
    withdrawable: int | None  # None: maxWithdraw didn't answer


@dataclass
class Snapshot:
    """What sync read. Amounts are in the asset's smallest unit."""

    block: int
    time: dt.datetime
    decimals: int
    idle: int
    senior: int
    junior: int
    equity: int
    locked: int | None  # None: the vault has no locked variant
    cooling: int  # junior and equity shares cooling down or in their window
    due: int  # what can leave the junior tranche, the equity tranche and the locked variant within 7 days
    top_holders: int  # the 3 biggest holders of instant money
    strategies: dict[str, StrategyRead]  # by strategy id


def read(w3: Web3, vault: Vault, at_block: int | None = None) -> Snapshot:
    """Reads everything sync fills in, at `at_block` or a few blocks behind the tip."""
    c = vault.contracts
    if c is None:
        raise SyncError("the file has no 'contracts', so sync doesn't know where to read")
    listed: dict[str, Strategy] = {}  # by address
    for s in vault.strategies:
        if s.address is None:
            raise SyncError(f"strategy '{s.id}' has no address")
        if s.address.lower() in listed:
            raise SyncError(f"strategies '{listed[s.address.lower()].id}' and '{s.id}' have the same address")
        listed[s.address.lower()] = s

    block = w3.eth.block_number - BEHIND_TIP if at_block is None else at_block
    now = int(w3.eth.get_block(block)["timestamp"])
    v, locked = c.vault.lower(), c.locked.lower() if c.locked else None
    tranches = {"senior": c.senior.lower(), "junior": c.junior.lower(), "equity": c.equity.lower()}
    name_of = {address: name for name, address in tranches.items()}

    # Logs: every strategy the vault ever added, every share that moved, every cooldown ever started
    added = {_address(log, 1) for log in _logs(w3, [v], [STRATEGY_CHANGED], c.since_block, block)}
    transfers = _logs(w3, [v, tranches["senior"]], [TRANSFER], c.since_block, block)
    cooled = [tranches["junior"], tranches["equity"]] + ([locked] if locked else [])
    cooldowns = _logs(w3, cooled, list(COOLDOWN_STARTED), c.since_block, block)

    everything = sorted(added | set(listed))
    calls: dict[Key, Call] = {
        ("vault", "decimals"): Call(v, "decimals()", ("uint8",)),
        ("vault", "assets"): Call(v, "totalAssets()"),
        ("vault", "supply"): Call(v, "totalSupply()"),
        ("vault", "idle"): Call(v, "totalIdle()"),
        ("vault", "debt"): Call(v, "totalDebt()"),
    }
    for name, tranche in tranches.items():
        calls["vault of", name] = Call(tranche, "VAULT()", ("address",))
        calls["held", name] = Call(v, "balanceOf(address)", args=(tranche,))
        calls["supply", name] = Call(tranche, "totalSupply()")
    if locked:
        calls["held", "locked"] = Call(v, "balanceOf(address)", args=(locked,))
        calls["assets", "locked"] = Call(locked, "totalAssets()")
        calls["supply", "locked"] = Call(locked, "totalSupply()")
    for address in everything:
        calls["strategy", address] = Call(v, "strategies(address)", UINT * 4, (address,))
    for address in listed:
        calls["leverage", address] = Call(address, "getCurrentLeverageRatio()")
        calls["withdrawable", address] = Call(address, "maxWithdraw(address)", args=(v,))
    r = _read(w3, block, calls, optional=("leverage", "withdrawable"))

    decimals, assets, supply = r["vault", "decimals"], r["vault", "assets"], r["vault", "supply"]

    def worth(shares: int) -> int:
        """What vault shares are worth, rounded the way the vault's convertToAssets rounds."""
        return _part(assets, shares, supply) if supply else shares

    for name, tranche in tranches.items():
        if r["vault of", name].lower() != v:
            raise SyncError(f"the {name} tranche at {tranche} isn't on this vault")
    size = {name: worth(r["held", name]) for name in tranches}

    debt = {address: r["strategy", address][2] for address in everything}
    if sum(debt.values()) != r["vault", "debt"]:
        raise SyncError("the strategies in the vault's logs don't add up to its total debt, so some logs are missing")
    unlisted = {address: owed for address, owed in debt.items() if address not in listed and owed}
    if sum(unlisted.values()) > DUST * assets:
        names = _read(w3, block, {("name", a): Call(a, "name()", ("string",)) for a in unlisted}, optional=("name",))
        missing = [f"{names['name', a] or '?'} at {a} ({owed / 10**decimals:,.0f})" for a, owed in unlisted.items()]
        raise SyncError("these strategies hold debt but aren't in the file: " + ", ".join(missing))

    strategies = {}
    for address, s in listed.items():
        leverage, withdrawable = r["leverage", address], r["withdrawable", address]
        strategies[s.id] = StrategyRead(
            amount=debt[address],
            leverage=leverage / 1e18 if leverage and debt[address] else None,
            withdrawable=None if withdrawable is None else min(withdrawable, debt[address]),
        )

    # Who holds the vault's shares and the senior tranche's, by the logs
    balances: dict[str, dict[str, int]] = {v: {}, tranches["senior"]: {}}
    for log in transfers:
        by_holder = balances[log["address"].lower()]
        value = int.from_bytes(log["data"], "big")
        for holder, sign in ((_address(log, 1), -1), (_address(log, 2), 1)):
            by_holder[holder] = by_holder.get(holder, 0) + sign * value
    for token, token_supply in ((v, supply), (tranches["senior"], r["supply", "senior"])):
        total = sum(shares for holder, shares in balances[token].items() if holder != ZERO)
        if not token_supply <= total <= token_supply * (1 + UNBURNED):
            raise SyncError(f"the Transfer logs of {token} don't add up to its supply, so some logs are missing")

    # Not holders of instant money: the tranches and the locked variant are counted on their own
    outside = {ZERO, v, locked, *tranches.values()}
    users: dict[str, set[str]] = {}  # per contract, everyone who ever started a cooldown there
    for log in cooldowns:
        users.setdefault(log["address"].lower(), set()).add(_address(log, 1))
    calls = {}
    for token, by_holder in balances.items():
        biggest = sorted((h for h in by_holder if h not in outside), key=lambda h: -by_holder[h])[:CANDIDATES]
        for holder in biggest:
            calls["balance", token, holder] = Call(token, "balanceOf(address)", args=(holder,))
    for contract, who in users.items():
        for user in sorted(who):
            calls["cooldown", contract, user] = (
                Call(contract, "getCooldownStatus(address)", UINT * 3, (user,))
                if contract == locked
                else Call(contract, "cooldowns(address)", ("uint64", "uint64", "uint128"), (user,))
            )
    r2 = _read(w3, block, calls)

    held: dict[str, int] = {}  # per holder, their vault shares and senior shares together
    cooling = due = 0
    for key, answer in r2.items():
        if key[0] == "balance":
            _, token, holder = key
            value = worth(answer) if token == v else _part(size["senior"], answer, r["supply", "senior"])
            held[holder] = held.get(holder, 0) + value
            continue
        _, contract, _ = key
        end, window, shares = answer
        if not shares or now > window:  # no cooldown, or its window has closed
            continue
        if contract == locked:
            value = worth(_part(r["assets", "locked"], shares, r["supply", "locked"]))
        else:
            value = _part(size[name_of[contract]], shares, r["supply", name_of[contract]])
            cooling += value
        if end <= now + DUE_WITHIN:
            due += value

    return Snapshot(
        block=block,
        time=dt.datetime.fromtimestamp(now, dt.UTC),
        decimals=decimals,
        idle=r["vault", "idle"],
        senior=size["senior"],
        junior=size["junior"],
        equity=size["equity"],
        locked=worth(r["held", "locked"]) if locked else None,
        cooling=cooling,
        due=due,
        top_holders=sum(sorted(held.values(), reverse=True)[:3]),
        strategies=strategies,
    )


def _part(whole: int, shares: int, supply: int) -> int:
    """`shares` out of `supply` of `whole`, rounded down."""
    return whole * shares // supply if supply else 0


def _address(log: LogReceipt, topic: int) -> str:
    """The address in one of a log's indexed fields."""
    return "0x" + log["topics"][topic].hex()[-40:]


def _logs(w3: Web3, contracts: list[str], events: list[str], start: int, end: int) -> list[LogReceipt]:
    """Every log of `events` from `contracts`. Asks for narrower block ranges when the RPC refuses a wide one."""
    addresses = [Web3.to_checksum_address(a) for a in contracts]
    topics = [Web3.keccak(text=event) for event in events]
    error: Exception = SyncError("no logs read")
    for blocks in LOG_RANGES:
        step = blocks or max(end - start + 1, 1)
        try:
            return [
                log
                for lo in range(start, end + 1, step)
                for log in w3.eth.get_logs(
                    {"address": addresses, "topics": [topics], "fromBlock": lo, "toBlock": min(lo + step - 1, end)}
                )
            ]
        except Exception as e:  # RPCs cap the block range or the number of logs, each with its own error
            error = e
    raise error


def _read(w3: Web3, block: int, calls: dict[Key, Call], optional: tuple[str, ...] = ()) -> dict[Key, Any]:
    """Every call's answer by its key. A call that fails is an error, unless its key starts with one of `optional`."""
    answers = dict(zip(calls, _multicall(w3, block, list(calls.values()))))
    for key, answer in answers.items():
        if answer is None and key[0] not in optional:
            raise SyncError(f"{calls[key].function} on {calls[key].target} didn't answer")
    return answers


def _multicall(w3: Web3, block: int, calls: list[Call]) -> list[Any]:
    """Each call's result at `block`: one value or a tuple, or None if it failed."""
    out: list[Any] = []
    for i in range(0, len(calls), BATCH):
        batch = calls[i : i + BATCH]
        payload = [(Web3.to_checksum_address(call.target), True, _data(call)) for call in batch]
        data = AGGREGATE3 + encode(["(address,bool,bytes)[]"], [payload])
        results = decode(["(bool,bytes)[]"], w3.eth.call({"to": MULTICALL3, "data": data}, block))[0]
        for call, (ok, returned) in zip(batch, results):
            try:
                values = decode(list(call.returns), returned) if ok else None
            except DecodingError:  # nothing to decode: no such function, or no contract there
                values = None
            out.append(None if values is None else values[0] if len(values) == 1 else values)
    return out


def _data(call: Call) -> bytes:
    types = call.function[call.function.index("(") + 1 : -1]
    return Web3.keccak(text=call.function)[:4] + encode(types.split(",") if types else [], call.args)
