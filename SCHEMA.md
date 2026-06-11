# Database Schema

A single SQLite table, `paper_positions`, holds every paper trade — open and
closed. One row per position. Open positions are reloaded on startup so the
tracker survives restarts.

## Table: `paper_positions`

| Column | Type | Notes |
|--------|------|-------|
| `id` | INTEGER PK | Auto-increment |
| `opened_at` | REAL | Unix timestamp of entry |
| `closed_at` | REAL | Unix timestamp of exit (NULL while open) |
| `symbol` | TEXT | Asset symbol (the non-stable leg of the path) |
| `signal_kind` | TEXT | Strategy that fired (e.g. arb, momentum, mean_revert) |
| `path` | TEXT | JSON-encoded swap path |
| `direction` | INTEGER | 1 = long, -1 = short |
| `entry_price` | REAL | Fill price at entry |
| `exit_price` | REAL | Fill price at exit (NULL while open) |
| `size_lamports` | INTEGER | Position size in lamports |
| `stop_loss` | REAL | Computed SL price (entry -/+ stop_mult x ATR) |
| `take_profit` | REAL | Computed TP price (entry +/- tp_mult x ATR) |
| `time_stop` | REAL | Unix timestamp after which position force-closes |
| `exit_reason` | TEXT | stop_loss / take_profit / time_stop |
| `pnl_lamports` | REAL | Realized PnL in lamports (net of cost) |
| `pnl_pct` | REAL | Realized PnL as percent of entry |
| `duration_sec` | INTEGER | Hold time in seconds |
| `cost_lamports` | INTEGER | Total cost model applied at exit |
| `regime` | TEXT | Market regime at signal time |
| `edge_at_signal` | REAL | Expected edge when signal fired |
| `features` | TEXT | JSON snapshot of all signal features (for ML) |
| `is_open` | INTEGER | 1 = open, 0 = closed |

## Indexes

```sql
-- Fast lookup of open positions
CREATE INDEX idx_paper_open ON paper_positions (is_open, symbol);

-- Anti-stacking: at most ONE open position per symbol.
-- This is a hard database constraint, not application logic.
CREATE UNIQUE INDEX uq_paper_pos_one_open_per_symbol
    ON paper_positions (symbol) WHERE is_open = 1;
```

The partial unique index is the key design choice: it makes "one open position
per symbol" a guarantee enforced by the database, not a check that application
code might forget. A second `open_position` call on an already-open symbol
fails at the DB layer and is caught, rather than silently stacking positions.

## Why features are stored per trade

The `features` column captures the full signal snapshot at decision time.
When enough trades have closed, every row becomes a labeled training sample:
the features that produced the trade, paired with the realized outcome
(`pnl_pct`). That is the dataset needed to later train a model on which
signals actually worked — without it, you are trading without keeping the
evidence of why.
