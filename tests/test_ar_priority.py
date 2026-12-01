"""Collections priority scoring (dashboard/ar_priority.py). Synthetic data only."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from dashboard import ar_priority as ap

W1, W2 = dt.date(2026, 10, 19), dt.date(2026, 10, 26)


def row(date, client, matter="M1", cur=0, b31=0, b61=0, b91=0, b120=0, entity="Somos Group LLC"):
    return dict(entity=entity, client_name=client, matter_name=matter, as_of_date=date,
                current_0_30=cur, days_31_60=b31, days_61_90=b61, days_91_120=b91, over_120=b120,
                balance=cur + b31 + b61 + b91 + b120)


def clients(result):
    return result["clients"].set_index("client_name")


def test_single_snapshot_ranks_old_big_balances_first():
    hist = [
        row(W2, "Big Old", b120=200_000),
        row(W2, "Small Old", b120=5_000),
        row(W2, "Big Young", cur=300_000, b31=20_000),
        row(W2, "All Current", cur=50_000),
    ]
    c = clients(ap.prioritize(hist))
    assert c.loc["Big Old", "rank"] == 1
    assert c.loc["Big Old", "tier"] == "Call this week"
    assert c.loc["All Current", "tier"] == "Current"
    assert c.loc["Big Old", "score"] > c.loc["Small Old", "score"]
    # one snapshot: no momentum or silence points
    assert (c["pts_momentum"] == 0).all() and (c["pts_silence"] == 0).all()


def test_red_threshold_forces_call_tier():
    c = clients(ap.prioritize([row(W2, "Red", b91=30_000)], settings={"tier_call": 101}))
    assert c.loc["Red", "tier"] == "Call this week"


def test_tiny_old_residue_does_not_count_as_oldest():
    c = clients(ap.prioritize([row(W2, "Residue", cur=40_000, b120=120)]))
    assert c.loc["Residue", "oldest_bucket"] == "current_0_30"


def test_payment_detected_from_aged_balance_drop_and_momentum():
    hist = [
        row(W1, "Payer", b61=30_000, b91=10_000),
        row(W2, "Payer", b61=10_000, b91=10_000, cur=25_000),  # new billing masks the total, aged fell 20K
        row(W1, "Roller", b61=40_000),
        row(W2, "Roller", b91=40_000),
    ]
    res = ap.prioritize(hist)
    c = clients(res)
    assert c.loc["Payer", "paid_since_prior"] == 20_000
    assert c.loc["Payer", "last_payment_date"] == W2
    assert c.loc["Roller", "paid_since_prior"] == 0
    assert "crossed 90 days this week" in c.loc["Roller", "why"]
    assert c.loc["Roller", "pts_momentum"] >= 10
    events = res["movement"].set_index("client_name")["event"]
    assert events["Roller"] == "Crossed 90"
    assert events["Payer"] == "Paid down"


def test_movement_new_and_cleared():
    hist = [row(W1, "Gone", b31=1_000), row(W2, "Fresh", b31=2_000), row(W2, "Stay", cur=10)]
    hist.append(row(W1, "Stay", cur=10))
    mv = ap.prioritize(hist)["movement"].set_index("client_name")["event"]
    assert mv["Gone"] == "Cleared" and mv["Fresh"] == "New" and "Stay" not in mv


def test_silence_from_receipts_window():
    receipts = pd.DataFrame([
        dict(client_name="paid recently ", receipt_date=W2 - dt.timedelta(days=3), amount=-1000),
        dict(client_name="Other", receipt_date=W2 - dt.timedelta(days=60), amount=-500),
    ])
    hist = [row(W2, "Paid Recently", b91=50_000), row(W2, "Silent", b91=50_000)]
    c = clients(ap.prioritize(hist, receipts=receipts))
    assert c.loc["Paid Recently", "pts_silence"] == 0
    assert c.loc["Silent", "pts_silence"] == 15  # receipts cover 60 days, none from this client
    assert c.loc["Silent", "score"] > c.loc["Paid Recently", "score"]


def test_notes_promise_plan_broken_and_parked():
    hist = [row(W2, n, b120=80_000) for n in ("Promised", "Broken", "Parked", "Plain")]
    notes = pd.DataFrame([
        dict(client_name="promised", status="Promise to pay", promise_date=W2 + dt.timedelta(days=5)),
        dict(client_name="Broken", status="Promise to pay", promise_date=W2 - dt.timedelta(days=3)),
        dict(client_name="Parked", status="Hold"),
    ]).reindex(columns=ap.NOTE_COLUMNS)
    c = clients(ap.prioritize(hist, notes=notes))
    assert c.loc["Promised", "score"] == c.loc["Plain", "score"] / 2
    assert c.loc["Promised", "tier"] == "Follow up"  # red, but in good standing
    assert c.loc["Broken", "score"] > c.loc["Plain", "score"]
    assert c.loc["Broken", "next_action"].startswith("Broken promise")
    assert c.loc["Parked", "tier"] == "Parked"
    assert c.loc["Broken", "rank"] == 1


def test_notes_roundtrip(tmp_path):
    p = tmp_path / "notes.csv"
    ap.save_notes(pd.DataFrame([dict(client_name="A", status="Disputed", promise_amount="$1,500")]), p)
    n = ap.load_notes(p)
    assert list(n.columns) == ap.NOTE_COLUMNS and n.loc[0, "promise_amount"] == 1500
    assert ap.load_notes(tmp_path / "missing.csv").empty


def test_excel_export_has_all_sheets():
    import io

    import openpyxl

    hist = [row(W1, "A", b61=10_000), row(W2, "A", b91=10_000), row(W2, "B", cur=5)]
    wb = openpyxl.load_workbook(io.BytesIO(ap.to_excel(ap.prioritize(hist))))
    assert wb.sheetnames == ["Summary", "Call List", "Client Ranking", "Matters", "Week over Week", "How Scored"]
    assert wb["Call List"]["D2"].value == "A"
