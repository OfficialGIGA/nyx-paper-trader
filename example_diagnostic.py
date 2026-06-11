#!/usr/bin/env python3
"""
example_diagnostic.py — Break down paper trading performance.

Loads a paper_positions database and reports performance by exit reason,
signal kind, and symbol. This is the analysis used to evaluate whether a
strategy has edge.

Usage:
    python example_diagnostic.py path/to/paper.db
"""
import sqlite3
import sys


def diagnose(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    # Exclude housekeeping rows (cleanup/orphan) from performance stats
    where = ("is_open=0 AND exit_reason NOT LIKE 'cleanup_%' "
             "AND exit_reason NOT LIKE 'orphan_%'")

    # Overall
    row = conn.execute(f"""
        SELECT COUNT(*),
               SUM(CASE WHEN pnl_lamports > 0 THEN 1 ELSE 0 END),
               SUM(pnl_lamports)
        FROM paper_positions WHERE {where}
    """).fetchone()
    n, wins, pnl = row[0] or 0, row[1] or 0, row[2] or 0
    print("=" * 60)
    print("OVERALL")
    print("=" * 60)
    print(f"  Closed trades: {n}")
    print(f"  Win rate:      {wins/n*100:.1f}%" if n else "  Win rate: n/a")
    print(f"  Net PnL:       {pnl:+.0f} lamports")
    print()

    # By exit reason
    print("=" * 60)
    print("BY EXIT REASON")
    print("=" * 60)
    for r in conn.execute(f"""
        SELECT exit_reason, COUNT(*),
               SUM(CASE WHEN pnl_lamports > 0 THEN 1 ELSE 0 END),
               ROUND(SUM(pnl_lamports), 0)
        FROM paper_positions WHERE {where}
        GROUP BY exit_reason ORDER BY COUNT(*) DESC
    """):
        reason, count, w, p = r
        print(f"  {reason:<14} n={count:<4} wins={w:<4} pnl={p:+.0f}")
    print()

    # By signal kind
    print("=" * 60)
    print("BY SIGNAL KIND")
    print("=" * 60)
    for r in conn.execute(f"""
        SELECT signal_kind, COUNT(*),
               SUM(CASE WHEN pnl_lamports > 0 THEN 1 ELSE 0 END),
               ROUND(SUM(pnl_lamports), 0)
        FROM paper_positions WHERE {where}
        GROUP BY signal_kind ORDER BY COUNT(*) DESC
    """):
        kind, count, w, p = r
        wr = w / count * 100 if count else 0
        print(f"  {kind:<14} n={count:<4} win%={wr:>5.1f} pnl={p:+.0f}")
    print()

    # By symbol
    print("=" * 60)
    print("BY SYMBOL")
    print("=" * 60)
    for r in conn.execute(f"""
        SELECT symbol, COUNT(*),
               SUM(CASE WHEN pnl_lamports > 0 THEN 1 ELSE 0 END),
               ROUND(SUM(pnl_lamports), 0)
        FROM paper_positions WHERE {where}
        GROUP BY symbol ORDER BY SUM(pnl_lamports)
    """):
        sym, count, w, p = r
        wr = w / count * 100 if count else 0
        print(f"  {sym:<12} n={count:<4} win%={wr:>5.1f} pnl={p:+.0f}")

    conn.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python example_diagnostic.py path/to/paper.db")
        sys.exit(1)
    diagnose(sys.argv[1])
