# nyx-paper-trader

A forward-walk paper trading simulator for crypto trading bots. Replaces naive
"coin-flip" paper PnL with real entry/exit price tracking, ATR-based stops,
time stops, a realistic cost model, and SQLite persistence that survives restarts.

Extracted from a live Solana/Jupiter trading engine (Nyx). Standalone, no
trading-engine dependencies — drop it into any bot that produces signals.

## Why this exists

Most hobby trading bots "paper trade" by assuming a fixed win rate or flipping
a coin on each signal. That produces numbers that look like trading but measure
nothing. This module does the opposite: it opens a real paper position at the
signal price, then walks it forward tick by tick until it hits a stop loss,
take profit, or time stop — exactly as a live position would behave. The PnL it
produces is an honest forward-test, not a fantasy.

## What it does

- **Real exit simulation** — every position runs until SL / TP / time stop
- **ATR-scaled stops** — stop loss at 1.5x ATR, take profit at 3.0x ATR (configurable)
- **Realistic cost model** — slippage + fees + latency decay subtracted at exit
- **Anti-stacking** — one open paper position per symbol, enforced by a unique index
- **Restart-safe** — open positions persist to SQLite and reload on startup
- **Orphan cleanup** — stale positions from a crashed run are auto-closed on init
- **ML-ready** — the full signal feature snapshot is stored per trade for later training

## What it does NOT do

- Place real orders. Touch keys. Move money. It observes and records.

## Quick start

```python
from paper_tracker import PaperPositionTracker
import sqlite3

db = sqlite3.connect("paper.db")
tracker = PaperPositionTracker(db)

# When your strategy fires a signal:
tracker.open_position(
    symbol="SOL",
    signal_kind="arb",
    path=["USDC", "SOL"],
    entry_price=145.20,
    size_lamports=1_000_000,
    atr=2.10,
    cost_lamports=1500,
    regime="ranging",
    edge=0.0042,
    features={"momentum_5": 0.12, "rsi": 58.0},
)

# On each market update, check for exits:
closed = tracker.check_exits(current_market_prices)
for trade in closed:
    print(trade["symbol"], trade["exit_reason"], trade["pnl_lamports"])
```

## Configuration

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `atr_stop_mult` | 1.5 | Stop loss distance in ATR multiples |
| `atr_tp_mult` | 3.0 | Take profit distance in ATR multiples |
| `time_stop_sec` | 3600 | Max position hold time (seconds) |

The 1.5 / 3.0 split gives a 1:2 risk:reward target. Tune to your strategy.

## Schema

See [SCHEMA.md](SCHEMA.md) for the full table design and field documentation.

## Example analysis

[example_diagnostic.py](example_diagnostic.py) loads a populated database and
breaks down performance by exit reason, signal kind, and symbol — the same
analysis used to evaluate the parent strategy.

## License

MIT — see [LICENSE](LICENSE).
