# Stocks Race Bot — trend + dip-bounce (Python 3.13, stdlib only)

Trades NVDAX / TSLAX / QQQX (SPYX is too quiet to cover its round-trip cost)
on 1-minute closes, long-only, $1,000 paper capital.

## Strategy

Two layers, one position per symbol, exits follow the entry kind:

- **Trend** — trailing 120-bar return clears +120 bps with the 60-bar return
  also positive: buy 40% of equity. Held with a wide trailing stop (200 bps
  below peak) and a trend-fade exit (120-bar return turns negative). Half is
  banked at +250 bps; the rest rides. No fixed take-profit: the rally's gains
  come from letting the move run.
- **Dip** — close sits 60+ bps below its 60-bar EMA and the latest close is
  up (bounce confirmation): buy 25% of equity. Half banked at +70 bps, rest
  exits at +120 bps, hard stop −40 bps, trailing stop 60 bps. The bounce's
  next-30-minute drift is only ~+25 bps against a ~35–40 bps round trip, so
  the edge is the asymmetric payoff, not the average bounce. The layer is
  roughly breakeven alone; its job is trade count with capped downside.
- **Cooldown** — 5 bars after a full exit before the same symbol re-enters.
- **Patience backstop** — the race needs ≥ 20 trades. If fewer than 10 fills
  by bar 720, dip rules relax (40 bps / no cooldown); if fewer than 15 by
  bar 1100, they relax further (30 bps). Missing the bar costs far more
  than a few below-average fills.

## Why this shape

Rotation / re-balance churn loses on this data (the house momentum baseline
scores −$36.40 on the dev window; our v1 rotation scored −$13.84). The dev
window's money sits in multi-hour trends (the US morning rally), and
15-minute momentum shows no edge at all (next-15m mean ≈ −4 bps after a
+30 bps 15-minute rise). Dip-bounces add the trade count the trend layer
alone cannot reach.

## Local results (offline replay, exact harness fill model)

| window | net PnL | trades | max DD |
|--------|--------:|-------:|-------:|
| dev (1440 bars) | +$11.75 | 20 | −0.54% |
| first half (12h) | +$11.69 | 15 | −0.38% |
| second half (12h) | −$1.27 | 3 | −0.22% |

Deterministic: two runs produce byte-identical order logs.

## Files

- `main.py` — the bot (protocol `agent-fun/bars-replay/v1`, stdlib only).
- `vendor/makefun_bars.py` — kit SDK shim, copied verbatim, unmodified.
- `LICENSE` — MIT (via `makefun init`).
