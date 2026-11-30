# Shock Bots

Three standalone NIFTY options strategies for offline synthetic replay. Use Python 3.10 or later. The runner uses the standard library and requires no broker account or market-data connection.

| Bot | CLI name | Strategy |
|---|---|---|
| Shock Adaptive | `adaptive` | Trend, momentum, and range entries with separate exit rules |
| Shock Adaptive Lock | `adaptive_lock` | Adds a ₹400 session profit lock when momentum weakens across up to 90 completed minute changes |
| Shock Adaptive Focused | `adaptive_focused` | Experimental expiry-specific contract selection, selective profit exits, and one defined-risk credit condor when quoted volatility is high |

From the repository root, generate a synthetic session for each of the 22 scenarios and replay all three bots:

```shell
python -m shock_bots generate --output work/scenarios
python -m shock_bots replay --source work/scenarios --output work/results --wallet 25000
```

Use a new output directory each time. Repeat `--scenario` on `generate` to choose the scenarios and their order. Repeat `--bot` on `replay` to run a subset. The replay writes an overall summary, session ledger, scenario breakdown, and individual fill records.

Each bot carries its own balance forward. The model uses one 65-unit lot, fresh sized quotes, two ticks of slippage per fill, and ₹60 in round-trip costs per option. If an open position cannot be priced at the end of a session, that account stops and later sessions are marked as not reached. Session win rates use all scheduled sessions as the denominator.

To reproduce the 150-session confirmation study:

```shell
python -m shock_bots generate --confirmation --output work/confirmation
python -m shock_bots replay --source work/confirmation --output work/confirmation-results --wallet 25000
```

| Bot | Profitable sessions | Net simulated P&L |
|---|---:|---:|
| Shock Adaptive | 82/150 (54.67%) | ₹386,443.25 |
| Shock Adaptive Lock | 109/150 (72.67%) | ₹365,141.25 |
| Shock Adaptive Focused | 126/150 (84.00%) | ₹108,380.75 |

Focused reached 85% on expiry, 90% on false breakouts, 85% on disappearing liquidity, 95% on normal days, and 75% on IV crush. Each scenario had 20 synthetic sessions. These are simulated results with fictional quotes, costs, and liquidity.

Run the checks with `python -m unittest discover -s tests`.
