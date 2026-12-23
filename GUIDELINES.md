# Allocation Guidelines: tranched vaults

## Principle
Junior capital is the risk budget.

The product breaks in two ways:
- a loss event (hack, depeg, bad debt)
- a forced sale (withdrawals are bigger than our cash, so we sell something at a loss)

Junior capital pays for both. So the loss limits below are a % of junior capital, and when it gets smaller, the limits get smaller too.

## Terms
- **Tranches**: senior (yvUSDs, no cooldown), junior (yvUSDj, 14-day cooldown) and equity (yvUSDe, 30-day cooldown). All three hold the same vault. Nobody is promised a rate: each tranche passes part of its yield down to the one below. Losses are taken by equity first, then junior, then senior.
- **Junior capital**: the junior and equity tranches together. Don't count shares already in cooldown, since that money is leaving.
- **Junior share**: junior capital as a % of all tranche money. The vault also has holders outside the tranches, and a loss hits everyone in the vault in proportion. So junior capital runs out when the vault loses more than the junior share (20% of the vault at an 80/15/5 split).
- **Instant money**: everything in the vault that can leave without a cooldown: the senior tranche, and vault shares held outside the tranches. Locked yvUSD has a cooldown, so it doesn't count.
- **Dependency**: anything that can break and hit our money: a protocol, a collateral or its issuer, an oracle, a curator, a chain or bridge. The vault's own asset (USDC or ETH) and Ethereum mainnet don't count. A strategy counts toward every dependency it uses (e.g. PT-siUSD looped on Morpho counts toward Pendle, infiniFi, Morpho and the oracle).
- **Loops**: count the full looped position, not just what we put in (e.g. 10M looped 3x counts as 30M). The loss can't be more than what we put in.
- **Loss if it breaks**: the % of our money in a dependency we'd lose if it fails. Comes from the risk score (table below). If we can't get out within 24h, add the discount we'd take selling in a hurry.

## Rules

**Losses**

1. If any one dependency breaks, it costs at most 25% of junior capital.
2. No more than 30% of TVL in any one dependency, no matter how good its risk score is.
3. Our worst-case scenario (see below) costs at most 75% of junior capital.
4. No more than a set share of TVL at each risk score or riskier (table below). So everything scored 3, 4 or 5 together stays under the risk 3 cap.

**Cash for withdrawals**

5. At least 10% of instant money can be withdrawn in a single transaction.
6. Within 24h we can pay out the bigger of: our 3 biggest holders of instant money, or 25% of instant money. Plus all withdrawals from the junior tranche, the equity tranche and Locked yvUSD that are due in the next 7 days.

**Junior size and cooldown**

7. Junior capital is at least 15% of all tranche money.
8. The shortest cooldown below the senior (14 days) is longer than the time we need to exit our least liquid positions, and longer than the time it takes for a loss to show up in the tranches' reports.

**Process**

9. New strategies start at 25% of what rule 1 allows, for the first 4 weeks.

**Rule 1 example:** the junior share is 20%, so any one dependency breaking can cost the vault at most 5% of its TVL (25% of 20%). If it would lose 100% when it breaks, we can put at most 5% of TVL in it. If it would lose 20%, at most 25% of TVL. If the junior share drops to 10%, all these limits halve.

### Risk score → loss if it breaks
| Risk score | Loss if it breaks |
|---|---|
| [1] | [10%] |
| [2] | [25%] |
| [3] | [50%] |
| [4] | [75%] |
| [5] | [100%] |

### Risk groups (rule 4)
| Risk score | Max share of TVL at this score or riskier |
|---|---|
| [1] | [no cap] |
| [2] | [50%] |
| [3] | [30%] |
| [4] | [10%] |
| [5] | [5%] |

Risk 1 has no cap, since capping the safest group would only push money into riskier ones. A strategy counts toward a group by how much of it depends on something at that score or riskier. For example, a lending strategy with 5% of its loans against a risk-4 collateral counts 5% of its size toward risk 4 or riskier.

### What counts as cash (rules 5 and 6)
| Position | In one transaction | Within 24h |
|---|---|---|
| Idle, or instantly redeemable 1:1 on the same chain (USDC, WETH, sUSDS) | 100% | 100% |
| Lending on the same chain (Aave, Morpho) | 50% of what we could withdraw right now | same |
| Anything on another chain | 0% | counted like the other rows, after bridging |
| Things we'd have to sell on a DEX (LSTs/LRTs, PTs, other stables) | 0% | only what we could sell losing at most 0.5% |
| Anything with a cooldown, queue or lock | 0% | 0% |

### Worst-case scenarios (rule 3)
- **USD:** the biggest stablecoin we're exposed to drops 20% + bad debt in the lending markets that use it + PT prices drop 3% while we're selling
- **ETH:** the biggest LST/LRT we hold drops 10% vs ETH + validator exit queue longer than 30 days + WETH borrow rate above staking yield for 30 days

## Before any allocation change
1. Get the risk score and list every dependency the strategy uses.
2. Check rules 1 to 4 with the change included.
3. Check rules 5 and 6. If it's a new strategy, size it with rule 9.

## When we break a limit
| Level | When | What we do |
|---|---|---|
| Warning | we're close to a limit (within 10% of it) | no new moves that get us closer; mention it in the weekly check |
| Breach | a limit is broken | fix it within 7 days (48 hours for rules 5 and 6) |
| Breach of rule 7 | junior capital is below its minimum | also close senior deposits until it's fixed (`setOpen(false)` on yvUSDs) |

A breach is fixed either by reducing the position or by junior capital growing back.

## Weekly check
1. Junior capital as % of all tranche money
2. Biggest single-dependency loss as % of junior capital
3. Worst-case scenario loss as % of junior capital
4. TVL at each risk score or riskier vs rule 4
5. Cash available (one transaction and 24h) vs what rules 5 and 6 need

Plus a table with every dependency: how much we have in it, its loss if it breaks, and that loss as % of junior capital.

Limits are recalculated whenever the junior share changes by more than 5%.
