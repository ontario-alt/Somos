"""
Parse the Vantagepoint "<Entity> Invoiced <month range> <year>" export
(.xlsx) -- a client-level, real CALENDAR-YEAR billed total, one column
per month plus a year-to-date total. One file per entity (filename
carries "LLC" or "LLP"; the sheet itself has no entity column).

This is different from, and a useful complement to, matter_earnings'
invoiced_to_date: that figure is life-to-date (JTD) and only covers
matters an NTE Tracking Report or Matter Earnings pull has data for.
This report is real ANNUAL billed $ (the thing OUTSTANDING_DATA_NEEDS
item 2 in build_originations_model.py calls out as missing), but only
at CLIENT grain, not matter grain -- Vantagepoint's "Invoiced" report
family doesn't break a client down by matter in the exports seen so
far. build_originations_model.py can only safely attribute a client's
annual total to a specific matter when that client has exactly one
matter in matter_list -- see attribute_annual_billed_to_single_matter()
there; for a multi-matter client this file alone can't say which
matter earned which share, so it's left unattributed rather than
split evenly or guessed.

Source shape: one header row (Client, month names in order, a running
"Year to Date" / "<range> <year>" total column), one data row per
client, no further nesting. Money cells are strings like "1,540.00 USD"
or "' -18.00 USD" (etl.common.parse_money handles both).

Output grain: one row per (entity, client, year):
    entity, client_name, year, month_amounts (dict of month name -> $),
    year_total, source_file
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from etl.common import find_all_files, parse_money

logger = logging.getLogger("somos.etl.client_invoiced_annual")

_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
_YEAR_RE = re.compile(r"(20\d{2})")


def _entity_from_filename(path: Path) -> str | None:
    name = path.name.upper()
    if "LLC" in name:
        return "Somos Group LLC"
    if "LLP" in name:
        return "Somos Law Group LLP"
    return None


def _year_from_filename(path: Path) -> int | None:
    m = _YEAR_RE.search(path.name)
    return int(m.group(1)) if m else None


def _parse_one(path: Path) -> list[dict]:
    import openpyxl

    entity = _entity_from_filename(path)
    year = _year_from_filename(path)
    if entity is None or year is None:
        logger.warning("Could not tell entity/year from filename %s -- skipping", path.name)
        return []

    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active

    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    month_cols = {}
    for c, h in enumerate(header, start=1):
        if isinstance(h, str):
            for month in _MONTH_NAMES:
                if h.strip().lower() == month.lower():
                    month_cols[month] = c
                    break
    if not month_cols:
        logger.warning("Could not find month columns in %s -- skipping", path.name)
        return []
    total_col = len(header)
    while total_col > 0 and header[total_col - 1] is None:
        total_col -= 1

    rows = []
    for r in range(2, ws.max_row + 1):
        client = ws.cell(r, 1).value
        if not client or not str(client).strip():
            continue
        months = {m: parse_money(str(ws.cell(r, c).value)) or 0.0 for m, c in month_cols.items()}
        year_total = parse_money(str(ws.cell(r, total_col).value))
        if year_total is None:
            year_total = round(sum(months.values()), 2)
        rows.append(
            {
                "entity": entity,
                "client_name": str(client).strip(),
                "year": year,
                **{f"month_{m.lower()}": v for m, v in months.items()},
                "year_total": year_total,
                "source_file": path.name,
            }
        )
    logger.info("Parsed %d clients from %s (entity=%s, year=%s)", len(rows), path.name, entity, year)
    return rows


def parse(paths: list[Path] | None = None) -> list[dict]:
    paths = paths or find_all_files(config.RAW_DATA_DIR, config.SOURCE_FILE_PATTERNS["client_invoiced_annual"])
    if not paths:
        logger.warning(
            "No '<Entity> Invoiced ...' export found in %s -- skipping. Annual (not life-to-date) billed-by-"
            "client data will be unavailable.",
            config.RAW_DATA_DIR,
        )
        return []

    rows = []
    for path in paths:
        rows.extend(_parse_one(path))
    logger.info("Parsed %d total (entity, client, year) rows across %d file(s)", len(rows), len(paths))
    return rows


def write_processed(rows: list[dict], out_path: Path | None = None) -> Path | None:
    if not rows:
        logger.info("No client-invoiced-annual rows to write (source not available)")
        return None
    out_path = out_path or (config.PROCESSED_DATA_DIR / "client_invoiced_annual.csv")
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
    print(f"{len(rows)} (entity, client, year) rows")
    by_entity: dict[str, float] = {}
    for r in rows:
        by_entity.setdefault(r["entity"], 0.0)
        by_entity[r["entity"]] += r["year_total"]
    for e, total in by_entity.items():
        print(f"  {e}: ${total:,.2f}")
