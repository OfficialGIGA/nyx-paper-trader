"""
paper_tracker.py — Real forward-walk paper trading simulator.

Replaces the coin-flip paper PnL in nyx_final_engine.execute_signal with
actual entry/exit price tracking, ATR-based stops, time stops, and a
full cost model applied at exit time.

DESIGN DECISIONS (locked):
- One open paper position per symbol max (anti-stacking).
- Exit triggers: stop_loss / take_profit / time_stop (1 hour default).
- ATR-scaled stops: SL at 1.5x ATR, TP at 3.0x ATR (matches code defaults).
- Realistic cost model subtracted at exit (slippage + fees + latency decay).
- Persists open positions to SQLite so they survive engine restarts.
- Brain features captured at signal time, stored for ML training later.

USAGE in NyxFinalEngine:
    from paper_tracker import PaperPositionTracker
    self.paper_tracker = PaperPositionTracker(self.db, oracle=self.oracle,
                                              latency=self.latency)

    # In execute_signal, replace the coin-flip block with:
    if is_paper:
        if not self.paper_tracker.is_open(sym):
            self.paper_tracker.open_position(
                symbol=sym,
                signal_kind=signal["kind"].value,
                path=path,
                entry_price=signal_price,
                size_lamports=quotes[0].in_amount,
                atr=state.atr() or signal_price * 0.01,
                cost_lamports=costs.get("cost_lamports", 0),
                regime=regime.value,
                edge=signal["edge"],
                features=feats,
            )
        return None

    # In run_loop, after update_market(), add:
    closed = self.paper_tracker.check_exits(self.market)
    for tr in closed:
        print(f"[PAPER-CLOSED] {tr['symbol']} | {tr['exit_reason']} | "
              f"pnl={tr['pnl_lamports']:+.0f} ({tr['pnl_pct']:+.2f}%) | "
              f"held={tr['duration_sec']}s")
"""

import json
import math
import time
import sqlite3
from typing import Dict, Any, List, Optional


# Mirror the env-driven defaults so we don't have to re-import them.
# These can be overridden by the engine if it wants to pass in its own values.
DEFAULT_ATR_STOP_MULT = 1.5
DEFAULT_ATR_TP_MULT   = 3.0
DEFAULT_TIME_STOP_SEC = 3600  # 1 hour


class PaperPositionTracker:
    """
    Tracks paper positions with real forward-walk price evolution.

    One position per symbol at a time (anti-stacking). When a signal fires
    on a symbol that already has an open paper position, the new signal is
    skipped — not stacked.

    Exits trigger on: stop loss, take profit, or time stop.
    PnL is computed from actual price change at exit, minus the cost model
    captured at signal time (since costs were already computed there).
    """

    def __init__(
        self,
        db,
        oracle=None,
        latency=None,
        atr_stop_mult: float = DEFAULT_ATR_STOP_MULT,
        atr_tp_mult:   float = DEFAULT_ATR_TP_MULT,
        time_stop_sec: int   = DEFAULT_TIME_STOP_SEC,
    ):
        """
        db:      NyxDB instance (must have .conn for raw SQLite access)
        oracle:  PriceOracle instance (optional, used for USD conversions)
        latency: LatencyEngine instance (optional, used for execution latency at exit)
        """
        self.db            = db
        self.oracle        = oracle
        self.latency       = latency
        self.atr_stop_mult = atr_stop_mult
        self.atr_tp_mult   = atr_tp_mult
        self.time_stop_sec = time_stop_sec

        # In-memory mirror of open positions for fast lookup.
        # Keyed by symbol. Each value is the row as a dict.
        self.open_positions: Dict[str, Dict[str, Any]] = {}

        self._init_table()
        self._load_open_from_db()

    # ── Schema ────────────────────────────────────────────────────────────
    def _init_table(self):
        """Create the paper_positions table if it doesn't already exist."""
        self.db.conn.executescript("""
            CREATE TABLE IF NOT EXISTS paper_positions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_at       REAL    NOT NULL,
                closed_at       REAL,
                symbol          TEXT    NOT NULL,
                signal_kind     TEXT    NOT NULL,
                path            TEXT    NOT NULL,
                direction       INTEGER NOT NULL,
                entry_price     REAL    NOT NULL,
                exit_price      REAL,
                size_lamports   INTEGER NOT NULL,
                stop_loss       REAL    NOT NULL,
                take_profit     REAL    NOT NULL,
                time_stop       REAL    NOT NULL,
                exit_reason     TEXT,
                pnl_lamports    REAL,
                pnl_pct         REAL,
                duration_sec    INTEGER,
                cost_lamports   INTEGER NOT NULL,
                regime          TEXT,
                edge_at_signal  REAL,
                features        TEXT,
                is_open         INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_paper_pos_open
                ON paper_positions (is_open, symbol);
            CREATE INDEX IF NOT EXISTS idx_paper_pos_closed
                ON paper_positions (closed_at);
            CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_pos_one_open_per_symbol
                ON paper_positions (symbol) WHERE is_open = 1;
        """)
        self.db.conn.commit()

    def _load_open_from_db(self):
        """Reload any positions that were open at last shutdown.

        If the DB has multiple is_open=1 rows for the same symbol (legacy bug
        before the partial unique index was added), keep the most recent and
        auto-close the orphans so they don't dangle forever.
        """
        try:
            # First, detect and close any orphans (duplicates from before constraint)
            import time as _time
            cur = self.db.conn.execute("""
                SELECT symbol, COUNT(*) FROM paper_positions
                WHERE is_open = 1 GROUP BY symbol HAVING COUNT(*) > 1
            """)
            duplicates = cur.fetchall()
            for sym, n in duplicates:
                # Keep the newest (highest id), close older ones as orphans
                cur2 = self.db.conn.execute("""
                    UPDATE paper_positions
                    SET is_open = 0,
                        closed_at = ?,
                        exit_reason = 'orphan_auto_close',
                        exit_price = entry_price,
                        pnl_lamports = 0,
                        pnl_pct = 0,
                        duration_sec = CAST(? - opened_at AS INTEGER)
                    WHERE is_open = 1 AND symbol = ?
                      AND id NOT IN (
                        SELECT id FROM paper_positions
                        WHERE is_open = 1 AND symbol = ?
                        ORDER BY id DESC LIMIT 1
                      )
                """, (_time.time(), _time.time(), sym, sym))
                print(f"[PAPER-TRACKER] Auto-closed {cur2.rowcount} orphan(s) for {sym}")
            if duplicates:
                self.db.conn.commit()

            # Now load the remaining open positions (one per symbol, guaranteed)
            cur  = self.db.conn.execute(
                "SELECT * FROM paper_positions WHERE is_open = 1"
            )
            cols = [d[0] for d in cur.description]
            for row in cur.fetchall():
                rec = dict(zip(cols, row))
                self.open_positions[rec["symbol"]] = rec
            if self.open_positions:
                print(f"[PAPER-TRACKER] Restored {len(self.open_positions)} open paper positions")
        except Exception as exc:
            print(f"[PAPER-TRACKER] Load failed: {exc}")

    # ── Direction inference ───────────────────────────────────────────────
    @staticmethod
    def _infer_direction(path: List[str]) -> int:
        """
        Direction = +1 (long) if we're buying the target token with stable/SOL.
        Direction = -1 (short) if we're selling the token for stable.

        Path conventions in the existing scanners:
          ['SOL', 'TOKEN', 'USDC', 'SOL']  → arb (round-trip, treat as long on TOKEN)
          ['SOL', 'TOKEN', 'USDC']         → momentum long
          ['TOKEN', 'USDC']                → momentum/MR short / exit
          ['USDC', 'TOKEN']                → mean revert long
        """
        if len(path) >= 2:
            first  = path[0].upper()
            second = path[1].upper()
            stables = {"USDC", "USDT", "SOL"}
            if first in stables and second not in stables:
                return 1   # buying the token
            if first not in stables and second in stables:
                return -1  # selling the token
        return 1  # default to long if path is unusual

    # ── Public API: open a position ───────────────────────────────────────
    def is_open(self, symbol: str) -> bool:
        """True if there's already an open paper position on this symbol."""
        return symbol in self.open_positions

    def open_position(
        self,
        symbol:        str,
        signal_kind:   str,
        path:          List[str],
        entry_price:   float,
        size_lamports: int,
        atr:           float,
        cost_lamports: int,
        regime:        str,
        edge:          float,
        features:      Dict[str, float],
    ) -> Optional[Dict[str, Any]]:
        """
        Open a new paper position. Returns the record dict if opened,
        or None if a position already exists for this symbol.
        """
        # Defensive normalization (added 2026-06-07).
        # Upstream callers SHOULD pass clean symbols, but trade id=147 in the DB
        # had symbol='Fartcoin ' (trailing space) which caused 'time_stop_no_price'
        # because the oracle couldn't match the keyed price. Catch at DB boundary.
        symbol = symbol.strip() if isinstance(symbol, str) else symbol
        if path:
            path = [s.strip() if isinstance(s, str) else s for s in path]

        if self.is_open(symbol):
            return None
        if entry_price <= 0 or atr <= 0:
            return None

        direction   = self._infer_direction(path)
        opened_at   = time.time()
        time_stop   = opened_at + self.time_stop_sec

        if direction == 1:  # long
            stop_loss   = entry_price - self.atr_stop_mult * atr
            take_profit = entry_price + self.atr_tp_mult   * atr
        else:               # short
            stop_loss   = entry_price + self.atr_stop_mult * atr
            take_profit = entry_price - self.atr_tp_mult   * atr

        # TP/cost sanity: skip if TP gain < 2x estimated round-trip cost.
        # cost_lamports is the lamport-denominated cost for size_lamports.
        # TP gain in lamports = size_lamports * (|TP - entry| / entry).
        if entry_price > 0 and size_lamports > 0:
            tp_gain_pct      = abs(take_profit - entry_price) / entry_price
            tp_gain_lamports = size_lamports * tp_gain_pct
            if cost_lamports > 0 and tp_gain_lamports < 2 * cost_lamports:
                print(f"[PAPER-SKIP-COST] {symbol} TP gain ({tp_gain_lamports:.0f}) < 2x cost ({2*cost_lamports:.0f}) — not worth taking")
                return None

        # Persist to DB — the unique index guarantees only one is_open=1 per symbol
        try:
            cur = self.db.conn.execute(
                """INSERT INTO paper_positions
                   (opened_at, symbol, signal_kind, path, direction,
                    entry_price, size_lamports, stop_loss, take_profit, time_stop,
                    cost_lamports, regime, edge_at_signal, features, is_open)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (opened_at, symbol, signal_kind, json.dumps(path), direction,
                 entry_price, size_lamports, stop_loss, take_profit, time_stop,
                 int(cost_lamports), regime, edge, json.dumps(features))
            )
            self.db.conn.commit()
        except sqlite3.IntegrityError:
            # Race condition: another path opened this symbol in the same cycle.
            # Sync our in-memory state with the DB and skip.
            self.db.conn.rollback()
            cur = self.db.conn.execute(
                "SELECT * FROM paper_positions WHERE symbol = ? AND is_open = 1",
                (symbol,)
            )
            cols = [d[0] for d in cur.description]
            row = cur.fetchone()
            if row:
                self.open_positions[symbol] = dict(zip(cols, row))
            print(f"[PAPER-SKIP] {symbol} race condition — another path opened it first")
            return None

        rec = {
            "id":              cur.lastrowid,
            "opened_at":       opened_at,
            "symbol":          symbol,
            "signal_kind":     signal_kind,
            "path":            path,
            "direction":       direction,
            "entry_price":     entry_price,
            "size_lamports":   size_lamports,
            "stop_loss":       stop_loss,
            "take_profit":     take_profit,
            "time_stop":       time_stop,
            "cost_lamports":   int(cost_lamports),
            "regime":          regime,
            "edge_at_signal":  edge,
            "features":        features,
            "is_open":         1,
        }
        self.open_positions[symbol] = rec

        print(f"[PAPER-OPEN] {symbol} | {signal_kind} | dir={'long' if direction==1 else 'short'} | "
              f"entry={entry_price:.6g} | SL={stop_loss:.6g} | TP={take_profit:.6g} | "
              f"edge={edge:.4f}%")
        return rec

    # ── Public API: check exits ──────────────────────────────────────────
    def check_exits(self, market: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Check all open positions against current market prices.
        Returns a list of closed-trade records for any positions that exited.
        """
        if not self.open_positions:
            return []

        closed: List[Dict[str, Any]] = []
        now = time.time()

        for symbol in list(self.open_positions.keys()):
            rec   = self.open_positions[symbol]
            state = market.get(symbol)

            if not state or not getattr(state, "prices", None) or len(state.prices) == 0:
                # No fresh price → check time stop only
                if now >= rec["time_stop"]:
                    closed_rec = self._close_position(rec, exit_price=rec["entry_price"],
                                                     exit_reason="time_stop_no_price")
                    closed.append(closed_rec)
                continue

            current_price = state.prices[-1]
            direction     = rec["direction"]

            exit_reason: Optional[str] = None
            if direction == 1:  # long
                if current_price <= rec["stop_loss"]:
                    exit_reason = "stop_loss"
                elif current_price >= rec["take_profit"]:
                    exit_reason = "take_profit"
            else:               # short
                if current_price >= rec["stop_loss"]:
                    exit_reason = "stop_loss"
                elif current_price <= rec["take_profit"]:
                    exit_reason = "take_profit"

            if exit_reason is None and now >= rec["time_stop"]:
                exit_reason = "time_stop"

            if exit_reason is not None:
                closed_rec = self._close_position(rec, exit_price=current_price,
                                                 exit_reason=exit_reason)
                closed.append(closed_rec)

        return closed

    # ── Internals: closing logic ─────────────────────────────────────────
    def _close_position(
        self,
        rec:         Dict[str, Any],
        exit_price:  float,
        exit_reason: str,
    ) -> Dict[str, Any]:
        """
        Close a position: compute real PnL, update DB, remove from open set.
        Returns the closed record with PnL fields populated.
        """
        now           = time.time()
        opened_at     = rec["opened_at"]
        duration_sec  = int(now - opened_at)
        entry_price   = rec["entry_price"]
        direction     = rec["direction"]
        size_lamports = rec["size_lamports"]
        cost_lamports = rec["cost_lamports"]

        # Compute gross PnL from real price move
        if entry_price > 0:
            raw_pnl_pct = direction * (exit_price - entry_price) / entry_price
        else:
            raw_pnl_pct = 0.0

        gross_pnl_lamports = size_lamports * raw_pnl_pct

        # Subtract realistic costs (already computed at signal time)
        # These include slippage + LOB walk + fees + latency decay
        net_pnl_lamports = gross_pnl_lamports - cost_lamports

        # Net PnL percent (relative to position size)
        net_pnl_pct = (net_pnl_lamports / size_lamports * 100) if size_lamports > 0 else 0.0

        # Persist exit to DB
        self.db.conn.execute(
            """UPDATE paper_positions
               SET closed_at    = ?,
                   exit_price   = ?,
                   exit_reason  = ?,
                   pnl_lamports = ?,
                   pnl_pct      = ?,
                   duration_sec = ?,
                   is_open      = 0
               WHERE id = ?""",
            (now, exit_price, exit_reason, net_pnl_lamports, net_pnl_pct,
             duration_sec, rec["id"])
        )
        self.db.conn.commit()

        # Remove from open set
        self.open_positions.pop(rec["symbol"], None)

        # Build closed record for caller
        closed = dict(rec)
        closed.update({
            "closed_at":    now,
            "exit_price":   exit_price,
            "exit_reason":  exit_reason,
            "pnl_lamports": net_pnl_lamports,
            "pnl_pct":      net_pnl_pct,
            "duration_sec": duration_sec,
            "is_open":      0,
        })
        return closed

    # ── Stats helpers ────────────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        """Return summary statistics across all closed paper positions."""
        try:
            cur = self.db.conn.execute(
                """SELECT COUNT(*),
                          SUM(CASE WHEN pnl_lamports > 0 THEN 1 ELSE 0 END),
                          SUM(pnl_lamports),
                          AVG(pnl_lamports),
                          AVG(duration_sec),
                          AVG(CASE WHEN pnl_lamports > 0 THEN pnl_lamports END),
                          AVG(CASE WHEN pnl_lamports < 0 THEN pnl_lamports END)
                   FROM paper_positions
                   WHERE is_open = 0"""
            )
            row = cur.fetchone()
            n_total, n_wins, total_pnl, avg_pnl, avg_dur, avg_win, avg_loss = row
            n_total  = n_total  or 0
            n_wins   = n_wins   or 0
            total_pnl= total_pnl or 0.0
            avg_pnl  = avg_pnl  or 0.0
            avg_dur  = avg_dur  or 0
            avg_win  = avg_win  or 0.0
            avg_loss = avg_loss or 0.0

            return {
                "n_closed":      n_total,
                "n_wins":        n_wins,
                "win_rate":      (n_wins / n_total) if n_total else 0.0,
                "total_pnl":     total_pnl,
                "avg_pnl":       avg_pnl,
                "avg_duration":  avg_dur,
                "avg_win":       avg_win,
                "avg_loss":      avg_loss,
                "n_open":        len(self.open_positions),
                "open_symbols":  list(self.open_positions.keys()),
            }
        except Exception as exc:
            return {"error": str(exc)}

    def exit_reason_breakdown(self) -> Dict[str, int]:
        """Count of closed positions by exit reason."""
        try:
            cur = self.db.conn.execute(
                """SELECT exit_reason, COUNT(*)
                   FROM paper_positions
                   WHERE is_open = 0
                   GROUP BY exit_reason"""
            )
            return {row[0]: row[1] for row in cur.fetchall()}
        except Exception:
            return {}
