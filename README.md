# tranche-allocations

Allocation guidelines for tranched Yearn V3 vaults.

Checks a tranched vault (yvUSD, yvETH) against the [allocation guidelines](GUIDELINES.md). It runs the 9 rules on the vault's strategies, answers "what if I move X from A to B?", and shows how much each strategy can hold. The loss limits are a % of junior capital (the junior and equity tranches together).

The checker reads everything from the YAML files in [`config/`](config/). [`sync`](#sync) keeps the numbers in [`config/vaults/yvusd.yaml`](config/vaults/yvusd.yaml) current from the chain.

When a rule changes in [`GUIDELINES.md`](GUIDELINES.md), update [`config/rules.yaml`](config/rules.yaml) to match.

## Installation

Only Docker is needed.

```bash
git clone https://github.com/johnnyonline/tranche-allocations.git
cd tranche-allocations
docker build -t tranche-allocations .   # again after changing dependencies
```

## Usage

```shell
# Full report: rules, dependencies, details and missing data.
# The -v mount runs it on your working copy, so config and code edits need no rebuild.
docker run --rm -v "$PWD:/app" tranche-allocations yvusd

# Shorter: alias it once
alias allocations='docker run --rm -v "$PWD:/app" tranche-allocations'

# How much each strategy can hold
allocations yvusd --caps

# What if we move 1M from morpho_og to pt_susds? Shows every rule before -> after
allocations yvusd --move 1M morpho_og pt_susds

# Moves can be chained, and idle works as FROM or TO
allocations yvusd --move 500K susds idle --move 400K idle pt_usd3

# Markdown tables, for pasting into HackMD or chat (works with every command)
allocations yvusd --markdown

# Pretend today is another date (affects rule 9)
allocations yvusd --date 2026-11-01
```

- `--move AMOUNT FROM TO` takes amounts like `500K`, `1.5M`, `2B` or plain numbers, in the vault's asset. FROM and TO are strategy ids or `idle`. It never edits the config.
- `--caps` with `--move` shows the caps after the moves.
- Exit code is 1 if any rule is a Breach (after the moves, with `--move`), 0 otherwise, and 2 for a bad config or bad arguments.

Statuses:
- **OK**
- **Warning**: within `warning_margin` (10%) of the limit.
- **Breach**: over the limit.
- **Needs data**: the rule fails with missing inputs counted as 0, but it could pass once they're filled in.
- **n/a**: nothing to check, e.g. no new strategies for rule 9.

## Sync

`sync` reads a vault's live numbers from the chain and writes them into its file in `config/vaults/`.

A [GitHub Action](.github/workflows/sync.yml) runs it every hour and commits the result to `main`. "Run workflow" on the Actions tab runs it right away. It needs the repo secret `ETH_RPC_URL`.

```shell
# Run it yourself, with a mainnet RPC in ETH_RPC_URL
alias allocations-sync='docker run --rm -e ETH_RPC_URL -v "$PWD:/app" --entrypoint python tranche-allocations -m sync'
allocations-sync yvusd

# Show what would change and write nothing
allocations-sync yvusd --dry-run

# Read at a given block instead of the latest
allocations-sync yvusd --block 26671190
```

What it fills in, all read at one block:

| Field | Read as |
|---|---|
| `as_of` | the block and its time |
| `idle` | the vault's `totalIdle()` |
| strategy `amount` | the vault's debt in the strategy |
| strategy `leverage` | `getCurrentLeverageRatio()`, for loopers that hold debt |
| strategy `withdrawable_now` | `maxWithdraw(vault)`, for `cash: lending` |
| `tranches` | what the vault shares each tranche holds are worth |
| `locked_outside_tranches` | what the vault shares the locked variant holds are worth |
| `junior_withdrawals_in_cooldown` | junior and equity shares cooling down or in their withdrawal window |
| `withdrawals_due_7d` | those shares, plus the locked variant's, that can leave within 7 days |
| `top_instant_holders` | the 3 biggest holders of the vault's shares and the senior tranche's |

- It doesn't measure `sellable_24h`, or `withdrawable_now` on another chain. Those stay as they are in the file.
- It only replaces values on lines that are already there, so every value it fills needs its own line. Everything else in the file stays as it is.
- If anything fails, it writes nothing. A strategy that holds debt but isn't in the file is a failure, so add a strategy to the file before it gets debt.
- A line it fills in loses its `TODO` or `placeholder` comment.

## Config

```
config/
  rules.yaml          # every number from GUIDELINES.md
  dependencies.yaml   # risk score and type of each dependency, shared by all vaults
  vaults/yvusd.yaml   # one file per vault: tranches, strategies and scenarios
```

Use `null` for inputs we don't know yet. The report lists every null that affected a result under "Missing data". Unknown fields are an error, so a typo like `leverge: 4` fails loudly instead of being ignored.

Mark a value that's still a guess with a `# TODO` or `# placeholder` comment on its line, and remove the comment once the value is real.

### Change a rule number

Edit [`config/rules.yaml`](config/rules.yaml). No rule number is hard-coded.

### Add a dependency

Add a line to [`config/dependencies.yaml`](config/dependencies.yaml):

```yaml
ethena: {risk_score: 3, type: stablecoin, note: USDe / sUSDe}
```

- `risk_score` is 1 to 5. It picks the loss if it breaks from `loss_if_it_breaks` in `rules.yaml`.
- `type` is `protocol`, `stablecoin`, `chain` or `collateral`.

### Add a strategy

Add an entry under `strategies:` in the vault's file:

```yaml
  - id: pt_susde                 # used by --move; must be unique, and not "idle"
    name: sUSDe Pendle PT Maxi
    address: "0x…"               # where sync reads it; in quotes, since YAML reads a bare 0x… as a number
    amount: 500000               # what the vault has in it; sync keeps it current
    cash: dex                    # instant | lending | dex | other_chain | locked
    sellable_24h: null           # dex only: what we'd get back within 24h losing at most dex_max_loss
    added: 2026-10-20            # optional: rule 9 applies for new_strategy_weeks after this
    tags: [pt]
    dependencies:
      - pendle                                   # just a name: weight 1, the risk score's loss rate
      - {name: ethena, weight: 1, loss: 0.6}     # loss overrides the risk score's rate for this strategy
```

`weight` is the share of the strategy exposed to the dependency. For a collateral we lend against (rather than hold or sit in), add `role: collateral`, e.g. `{name: ethena, weight: 0.4, role: collateral}` on a lending strategy.

| Field | Needed | Notes |
|---|---|---|
| `id`, `name`, `amount`, `cash`, `dependencies` | always | |
| `address` | for sync | Sync fails while a strategy in the file has none. |
| `withdrawable_now` | `cash: lending` | |
| `sellable_24h` | `cash: dex` | |
| `after_bridge` | `cash: other_chain` | `instant`, `lending` or `dex`. Then give that type's field (`withdrawable_now` or `sellable_24h`). |
| `exit_days` | `cash: locked` | Optional otherwise. Defaults: instant 0, lending 1, dex 1, other_chain 2. |
| `leverage`, `exit_discount` | optional | Defaults 1 and 0. A looper needs a `leverage` line, which sync fills in. |
| `added`, `tags` | optional | |

A field marked "needed" must be there. If it's a number, it can be `null` while unknown. `after_bridge` always needs a value.

### Add a scenario

Add an entry under `scenarios:` in the vault's file. Each shock hits either a dependency or a tag:

```yaml
  - name: USDe drops 15%
    shocks:
      - {dependency: ethena, loss: 0.15, collateral_loss: 0.03}  # collateral_loss: for role: collateral entries; leave it out to use loss
      - {dependency: biggest_collateral, loss: 0.10}             # biggest_<type>: the dependency of that type with the most exposure
      - {tag: pt, loss: 0.03}
```

### Add a vault

Copy `config/vaults/yvusd.yaml` to e.g. `config/vaults/yveth.yaml`, fill it in, and run `python -m allocations yveth`. Amounts are in the vault's own asset.

`as_of`, `contracts` and each strategy's `address` are only there for sync, so leave them out for a vault that's filled in by hand. To have a vault synced, give it a `contracts` block (the vault, its three tranches, its locked variant if it has one, and the vault's first block) and add it to [the workflow](.github/workflows/sync.yml). A vault without tranches can't be synced yet.

## Code

- [`allocations/config.py`](allocations/config.py): loads and validates the config. It's the only place the checker reads data.
- [`allocations/checks.py`](allocations/checks.py): the math (rules 1 to 9, caps, `--move`).
- [`allocations/report.py`](allocations/report.py): plain-text and markdown output.
- [`allocations/main.py`](allocations/main.py): the command line.
- [`sync/chain.py`](sync/chain.py): reads the chain. [`sync/write.py`](sync/write.py): puts the numbers into the YAML. [`sync/main.py`](sync/main.py): its command line.

## Assumptions

These are decisions [the guidelines](GUIDELINES.md) don't spell out.

**Config and missing data**
- A field marked "needed" in the strategy table must be present, so a forgotten field is an error, not a silent 0. Write `null` when the value is unknown.
- Needs data only replaces a Breach, and only when the missing inputs could close the gap. `withdrawable_now` and `sellable_24h` count at most the strategy's amount, so a large enough gap stays a Breach. A Warning stays a Warning even if inputs are missing.
- Missing inputs on a strategy holding 0 aren't reported, since they can't change anything.

**Tranches and junior capital**
- Junior capital is the junior and equity tranches minus `junior_withdrawals_in_cooldown`. That money is also left out of the tranche total, and out of the TVL the tranches are compared with.
- The vault can hold money outside the tranches, so the tranche sizes don't have to add up to the TVL. A vault loss is shared by everyone in the vault, so rules 1, 3 and 9 measure losses against the vault loss that would use up junior capital: junior capital ÷ the tranches' share of the vault. When the whole vault is tranched, that's junior capital itself.
- Instant money (rules 5 and 6) is the TVL minus the junior tranche, the equity tranche and `locked_outside_tranches`.
- With no tranche money at all, junior capital counts as 0. Rules 1 and 3 then fail on any loss, and rule 7 is n/a.

**How rules are reported**
- Rules 1 to 4 and 9 are checked per dependency, scenario, risk group or strategy. Each shows its worst one: the worst status first, then the highest value ÷ limit. Ties are listed together.
- Statuses rank n/a < OK < Warning < Needs data < Breach. `--move` uses this order to say "better" or "worse".

**Specific rules**
- Rule 3:
  - A dependency shock with no `collateral_loss` hits `role: collateral` entries at `loss`, which is the cautious choice. Scenario numbers are assumptions rather than inputs, so `null` isn't allowed in a shock.
  - `biggest_<type>` works for any dependency type, not just stablecoin (e.g. `biggest_collateral` for yvETH's biggest LST/LRT). On a tie it takes the first dependency in `dependencies.yaml`. If nothing of that type is held, the shock hits nothing.
- Rule 4:
  - How much of a strategy counts toward "risk N or riskier" is the sum of the weights of its dependencies scored N or more, capped at 100%. With the default weight of 1, the strategy's riskiest dependency decides.
  - Loops count at full size (amount × leverage), like rule 2, so a group can be over 100% of TVL.
  - Idle and strategies with no dependencies aren't in any group. `null` in `risk_group_max_share` means no cap.
- Rule 6: `sellable_24h` counts at most the strategy's amount, just as `withdrawable_now` does.
- Rule 8:
  - `junior_cooldown_days` is the shortest cooldown below the senior.
  - "Longer than" is strict: a cooldown equal to the longest exit is a Breach.
  - Strategies holding 0 have nothing to exit, so they're skipped.
  - A missing `exit_days` on a locked strategy counts as 0 and is listed as missing.
- Rule 9: "less than 4 weeks ago" means fewer than 28 days before `--date`. A strategy's rule 1 cap is the smallest across its dependencies, the same as in `--caps`.

**Moves, caps and display**
- `--move`:
  - It keeps `withdrawable_now` and `sellable_24h` as they are, because they're market conditions, but caps them at the new amount.
  - Moves run in order, and each one checks that FROM holds enough at that point.
- Caps hold TVL and junior capital fixed. In other words, the extra money is assumed to come from somewhere that doesn't share the strategy's dependencies or risk groups. A strategy with no dependencies shows "no limit".
- A cap is the lowest that rules 1, 2 and 4 allow. For rule 4, the group's room is divided by leverage × the strategy's share of the group.
- In the dependency table, the loss rate is the rate used: the risk score's rate (or an entry's `loss` override) plus the strategy's `exit_discount`. A range is shown when strategies differ. The status is the worse of rules 1 and 2.
- The 1% tolerance for "the tranches are the whole vault" is a constant in `checks.py`. It isn't one of the guidelines' numbers, so it's not in `rules.yaml`.
- Amounts print as whole numbers when TVL is 100,000 or more, and with 2 decimals below that (for ETH-sized books).

**Sync**
- Everything is read at one block, 3 behind the latest, so the numbers fit together.
- A strategy's amount is the vault's debt in it, which is what the vault's own TVL counts. Profit or loss the strategy hasn't reported yet isn't in it.
- A tranche's size is what the vault shares it holds are worth now, not its `totalAssets()`, which only moves at a report.
- A cooldown counts from when it starts until its withdrawal window closes. "Due within 7 days" means the shares can leave now or will be able to within 7 days.
- For the 3 biggest holders, a contract counts as one holder. The tranches, the locked variant and the vault itself are left out, and a holder's vault shares and senior shares are added together.
- `leverage` is only read while the looper holds debt. An empty looper keeps the number in the file.
- Strategies that aren't in the file are ignored while together they hold less than a millionth of the vault.
- Holders, strategies and cooldowns are found in the logs since `since_block`. If the logs don't add up to the vault's debt or to the supply of its shares, sync fails.
- Amounts are written in whole units for assets with up to 8 decimals, and with 4 decimals otherwise.

## Code Style

Format and lint code with ruff:
```bash
# Format code
docker run --rm -v "$PWD:/app" --entrypoint ruff tranche-allocations format .

# Lint code (also fixes what it can, since pyproject.toml sets fix = true)
docker run --rm -v "$PWD:/app" --entrypoint ruff tranche-allocations check .
```

Type checking with mypy:
```bash
docker run --rm -v "$PWD:/app" --entrypoint mypy tranche-allocations allocations sync
```
