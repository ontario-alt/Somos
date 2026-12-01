"""
Collections priority from weekly AR reports -- command line.

Reads one or more weekly Vantagepoint "All AR Report" exports (.pdf or
.xlsx) or the hand-built Somos_AR_Aging_*.xlsx workbook, scores every
client (dashboard/ar_priority.py) and writes an Excel call list.

    # One week's report -> ranked call list
    python -m tools.ar_collections "All_AR_Report_10.26.2026.pdf"

    # This week + last week -> adds momentum and payment detection
    python -m tools.ar_collections reports/All_AR_Report_10.19.2026.pdf reports/All_AR_Report_10.26.2026.pdf

    # A whole folder of weekly reports, plus a receipts export
    python -m tools.ar_collections ~/OneDrive/AR/ --receipts Cash_Receipts.csv -o call_list.xlsx

    # No files: read the warehouse built by etl/build_warehouse.py
    python -m tools.ar_collections

The newest "Aged as of" date is scored against the one before it (pick
others with --as-of / --prior). The follow-up log in
reference/collections_notes.csv is applied when present (--notes to use
another file, --no-notes to ignore it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

import config
from dashboard import ar_priority as coll

logger = logging.getLogger("somos.collections")


def _expand(paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in map(lambda s: Path(s).expanduser(), paths):
        if p.is_dir():
            out += sorted(q for q in p.iterdir() if q.suffix.lower() in (".pdf", ".xlsx") and not q.name.startswith("~$"))
        elif p.exists():
            out.append(p)
        else:
            raise SystemExit(f"Not found: {p}")
    return out


def load_reports(paths: list[Path]) -> pd.DataFrame:
    from etl import parse_ar_aging_workbook, parse_ar_detail

    workbooks = [p for p in paths if "somos" in p.name.lower() and "aging" in p.name.lower() and p.suffix.lower() == ".xlsx"]
    exports = [p for p in paths if p not in workbooks]
    rows, _ = parse_ar_detail.parse(exports) if exports else ([], None)
    covered = {r["as_of_date"] for r in rows}
    if workbooks:
        rows += [r for r in parse_ar_aging_workbook.parse(workbooks) if r.get("as_of_date") not in covered]
    if not rows:
        raise SystemExit("No AR rows found in: " + ", ".join(p.name for p in paths))
    return pd.DataFrame(rows)


def load_warehouse() -> tuple[pd.DataFrame, pd.DataFrame | None]:
    import duckdb

    if not config.WAREHOUSE_PATH.exists():
        raise SystemExit(
            f"No report files given and no warehouse at {config.WAREHOUSE_PATH}. "
            "Pass the weekly 'All AR Report' file(s), or run python etl/build_warehouse.py first."
        )
    con = duckdb.connect(str(config.WAREHOUSE_PATH), read_only=True)
    try:
        tables = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        if "ar_aging_detail" not in tables:
            raise SystemExit("The warehouse has no ar_aging_detail table -- load an 'All AR Report' export first.")
        history = con.execute("SELECT * FROM ar_aging_detail").fetchdf()
        receipts = None
        if "cash_receipts" in tables:
            receipts = con.execute(
                "SELECT client_name, receipt_date, amount FROM cash_receipts "
                "WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM cash_receipts)"
            ).fetchdf()
        return history, receipts
    finally:
        con.close()


def _date(s: str | None) -> dt.date | None:
    return pd.to_datetime(s).date() if s else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rank clients for collections from weekly AR reports.")
    ap.add_argument("reports", nargs="*", help="All AR Report .pdf/.xlsx files or folders (omit to use the warehouse)")
    ap.add_argument("-o", "--output", help="Excel file to write (default: AR_Collections_Priority_<date>.xlsx next to the newest report)")
    ap.add_argument("--receipts", help="Cash receipts export (.csv) -- improves payment detection")
    ap.add_argument("--notes", help=f"Follow-up log CSV (default: {config.COLLECTIONS_NOTES_PATH})")
    ap.add_argument("--no-notes", action="store_true", help="Ignore the follow-up log")
    ap.add_argument("--as-of", help="Score this 'Aged as of' date (default: newest)")
    ap.add_argument("--prior", help="Compare against this date (default: the snapshot before --as-of)")
    ap.add_argument("--top", type=int, default=15, help="Rows of the call list to print (default 15)")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO, format="%(message)s")

    receipts = None
    if args.reports:
        paths = _expand(args.reports)
        history = load_reports(paths)
        out_dir = max(paths, key=lambda p: p.stat().st_mtime).parent
    else:
        history, receipts = load_warehouse()
        out_dir = config.PROCESSED_DATA_DIR
    if args.receipts:
        from etl import parse_receipts

        receipts = pd.DataFrame(parse_receipts.parse(Path(args.receipts).expanduser()))

    notes = None if args.no_notes else coll.load_notes(Path(args.notes).expanduser() if args.notes else None)
    result = coll.prioritize(history, as_of=_date(args.as_of), prior=_date(args.prior), receipts=receipts, notes=notes)
    s = result["summary"].iloc[0]

    out = Path(args.output).expanduser() if args.output else out_dir / f"AR_Collections_Priority_{s['as_of_date']:%Y-%m-%d}.xlsx"
    out.write_bytes(coll.to_excel(result))

    clients = result["clients"]
    print()
    print(f"AR aged as of {s['as_of_date']}" + (f", compared with {s['prior_date']}" if s["prior_date"] else " (one snapshot -- add last week's report for momentum and payment detection)"))
    print(f"  Total AR ${s['total_ar']:,.0f} | past 30 days ${s['aged_31_plus']:,.0f} | over 90 ${s['over_90']:,.0f}")
    print(f"  Call this week: {s['call_this_week_clients']} clients, ${s['call_this_week_balance']:,.0f} balance, ${s['call_this_week_over_90']:,.0f} over 90")
    print(f"  Follow up: {s['follow_up_clients']} clients")
    if s["paid_since_prior"] is not None:
        print(f"  Paid since {s['prior_date']} (at least): ${s['paid_since_prior']:,.0f}")
    print()
    top = clients[clients["tier"].isin(["Call this week", "Follow up"])].head(args.top)
    with pd.option_context("display.width", 200, "display.max_colwidth", 60):
        view = top[["rank", "tier", "score", "client_name", "over_90", "balance", "next_action"]].copy()
        view["tier"] = view["tier"].astype(str)
        for c in ("over_90", "balance"):
            view[c] = view[c].map(lambda v: f"${v:,.0f}")
        view["client_name"] = view["client_name"].str.slice(0, 40)
        print(view.to_string(index=False))
    print(f"\nWrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
