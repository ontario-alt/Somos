"""
Parse the Vantagepoint "Cash Receipts (Accrual Basis)" export (.xlsx) --
a per-entity, per-period report of cash receipt lines grouped under a
"Reference No:" deposit header, each line carrying a real MATTER CODE
directly (e.g. "LLC25-002") -- no client/matter-name fuzzy matching
needed to use this for collected-amount lookups, unlike the older flat
cash_receipts export etl/parse_receipts.py handles (that one has
client_name/matter_name, no code).

Source shape: one "Bank: ..." line, then one or more "Reference No:
NNNNNNN" groups, each followed by its detail lines (Matter/Phase/Task/
Amount) and closed by a "Total for NNNNNNN" subtotal; the sheet ends
with "Total for <ENTITY>" and "Final Totals" lines. This parser only
keeps the detail lines (identified by having a Matter code and no label
in column A) and uses the "Total for <ENTITY>"/"Final Totals" lines to
verify they reconcile, the same spirit as the other nested-tree parsers
in this package (see etl/common.py's reconstruct_hierarchy(), not reused
here since the grouping is only one level deep and simpler to walk
directly).

Output grain: one row per receipt line:
    entity, matter_code, phase, invoice_number, receipt_date,
    description, amount, source_file
"""
from __future__ import annotations

import datetime
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from etl.common import find_all_files

logger = logging.getLogger("somos.etl.cash_receipts_by_matter")

_COL_LABEL, _COL_INVOICE, _COL_MATTER, _COL_PHASE, _COL_DATE = 1, 3, 8, 9, 6
_COL_DESC, _COL_AMOUNT = 11, 15


def _parse_one(path: Path) -> list[dict]:
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active

    entity = None
    for r in range(1, min(ws.max_row, 10) + 1):
        for c in range(1, ws.max_column + 1):
            v = ws.cell(r, c).value
            if isinstance(v, str) and v.strip() in config.ENTITIES:
                entity = v.strip()
                break
        if entity:
            break
    if entity is None:
        logger.warning("Could not find an entity header in %s -- skipping", path.name)
        return []

    rows = []
    final_total = None
    for r in range(1, ws.max_row + 1):
        label = ws.cell(r, _COL_LABEL).value
        matter = ws.cell(r, _COL_MATTER).value
        if isinstance(label, str) and label.strip() == "Final Totals":
            final_total = ws.cell(r, _COL_AMOUNT).value
            continue
        if label:
            continue  # a "Bank:" / "Reference No:" / "Total for ..." header/subtotal line
        if not matter or not str(matter).strip():
            continue
        date_val = ws.cell(r, _COL_DATE).value
        if not isinstance(date_val, datetime.datetime):
            continue  # the column-header row itself (col1 is "" there, not None, so `if label:` above misses it)
        receipt_date = date_val.date()
        rows.append(
            {
                "entity": entity,
                "matter_code": str(matter).strip(),
                "phase": (str(ws.cell(r, _COL_PHASE).value).strip() or None) if ws.cell(r, _COL_PHASE).value else None,
                "invoice_number": str(ws.cell(r, _COL_INVOICE).value).strip() if ws.cell(r, _COL_INVOICE).value else None,
                "receipt_date": receipt_date,
                "description": ws.cell(r, _COL_DESC).value,
                "amount": float(ws.cell(r, _COL_AMOUNT).value or 0),
                "source_file": path.name,
            }
        )

    if final_total is not None:
        computed = round(sum(r["amount"] for r in rows), 2)
        if abs(computed - float(final_total)) > 0.02:
            logger.warning(
                "%s: detail lines sum to %.2f but Final Totals says %.2f -- check for a parsing gap",
                path.name, computed, float(final_total),
            )
        else:
            logger.info("%s reconciles exactly to its own Final Totals (%.2f)", path.name, computed)

    logger.info("Parsed %d receipt lines from %s (entity=%s)", len(rows), path.name, entity)
    return rows


def parse(paths: list[Path] | None = None) -> list[dict]:
    paths = paths or find_all_files(config.RAW_DATA_DIR, config.SOURCE_FILE_PATTERNS["cash_receipts_by_matter"])
    if not paths:
        logger.warning(
            "No 'Cash Receipts (Accrual Basis)' export found in %s -- skipping. Matter-code-keyed collected "
            "amounts will be unavailable (the older client/matter-name cash_receipts source may still cover "
            "this, see etl/parse_receipts.py).",
            config.RAW_DATA_DIR,
        )
        return []

    rows = []
    for path in paths:
        rows.extend(_parse_one(path))
    return rows


def write_processed(rows: list[dict], out_path: Path | None = None) -> Path | None:
    if not rows:
        logger.info("No cash-receipts-by-matter rows to write (source not available)")
        return None
    out_path = out_path or (config.PROCESSED_DATA_DIR / "cash_receipts_by_matter.csv")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    import csv

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Wrote %d rows -> %s", len(rows), out_path)
    return out_path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    rows = parse()
    write_processed(rows)
    print(f"{len(rows)} receipt lines")
    total = sum(r["amount"] for r in rows)
    print(f"total ${total:,.2f}")
    matters = {r["matter_code"] for r in rows}
    print(f"{len(matters)} distinct matters")
