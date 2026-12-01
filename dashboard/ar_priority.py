"""
Collections prioritization: turns weekly "All AR Report" snapshots into a
ranked call list.

Pure pandas, no Streamlit -- used by the Collections page
(dashboard/report_pages/collections_priority.py) and by the command-line tool
(tools/ar_collections.py), which can read the report files directly
without building the warehouse.

Input is the ar_aging_detail grain (one row per entity / client / matter
per "Aged as of" date, see etl/parse_ar_detail.py). One snapshot is
enough to rank; two or more weekly snapshots add momentum (money rolling
into 90+) and payment detection.

Scoring (per client, 0-100; weights in config.AR_COLLECTIONS):

  Dollars   up to 50  at-risk dollars = each bucket x its risk weight,
                      log scaled up to dollar_cap.
  Age       up to 20  oldest bucket that holds a balance.
  Momentum  up to 15  vs the prior snapshot: first money crossed 90 days,
                      more money rolled into 90+, aged balance grew.
  Silence   up to 15  no payment seen for 14 / 28+ days.

Then the follow-up log (reference/collections_notes.csv) adjusts it: a
promise to pay or payment plan in good standing halves the score, a
broken promise adds points, and Hold / Write-off review / Sent to counsel
park the client off the call list.

Payment detection without a receipts file: aging only ever moves money
*into* the 31+ buckets, never out. So if a client's 31+ balance is lower
than it was in the prior snapshot, at least that much was paid, credited
or written off on old invoices. A drop in total balance is the same kind
of lower bound. Neither can see a payment that new billing masked, so a
receipts export, when loaded, is used as well.
"""
from __future__ import annotations

import datetime as dt
import io
import math
from pathlib import Path

import pandas as pd

import config

BUCKETS = ["current_0_30", "days_31_60", "days_61_90", "days_91_120", "over_120"]
BUCKET_LABELS = {
    "current_0_30": "Current",
    "days_31_60": "31-60",
    "days_61_90": "61-90",
    "days_91_120": "91-120",
    "over_120": "Over 120",
}
TIERS = ["Call this week", "Follow up", "Monitor", "Current", "Parked"]
NOTE_COLUMNS = ["client_name", "status", "owner", "promise_date", "promise_amount", "next_follow_up", "note"]
NOTE_STATUSES = ["", "Contacted", "Promise to pay", "Payment plan", "Disputed", "Hold", "Write-off review", "Sent to counsel"]

_KEY = ["entity", "client_name", "matter_name"]


def _norm(name) -> str:
    return " ".join(str(name or "").lower().split())


def _settings(overrides: dict | None = None) -> dict:
    s = dict(config.AR_COLLECTIONS)
    s.setdefault("red_threshold", config.AR_RED_THRESHOLD)
    if overrides:
        s.update(overrides)
    return s


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------
def prepare_history(rows) -> pd.DataFrame:
    """ar_aging_detail rows (list of dicts or DataFrame) -> clean frame with
    as_of_date as a date and every bucket numeric."""
    df = pd.DataFrame(rows).copy()
    if df.empty:
        return pd.DataFrame(columns=_KEY + BUCKETS + ["balance", "as_of_date"])
    df["as_of_date"] = pd.to_datetime(df["as_of_date"]).dt.date
    for c in BUCKETS + ["balance"]:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    for c in _KEY:
        df[c] = df[c].astype("string").fillna("").str.strip()
    return df


def load_notes(path: Path | None = None) -> pd.DataFrame:
    """The hand-maintained follow-up log. Missing file -> empty frame."""
    path = Path(path) if path else config.COLLECTIONS_NOTES_PATH
    if not path or not path.exists():
        return pd.DataFrame(columns=NOTE_COLUMNS)
    notes = pd.read_csv(path, dtype=str, keep_default_na=False)
    for c in NOTE_COLUMNS:
        if c not in notes.columns:
            notes[c] = ""
    notes = notes[NOTE_COLUMNS]
    notes = notes[notes["client_name"].str.strip() != ""]
    for c in ["promise_date", "next_follow_up"]:
        notes[c] = pd.to_datetime(notes[c], errors="coerce").dt.date
    notes["promise_amount"] = pd.to_numeric(
        notes["promise_amount"].str.replace(r"[$,]", "", regex=True), errors="coerce"
    )
    # One row per client -- the last one wins if someone added duplicates.
    notes["_k"] = notes["client_name"].map(_norm)
    return notes.drop_duplicates("_k", keep="last").drop(columns="_k").reset_index(drop=True)


def save_notes(notes: pd.DataFrame, path: Path | None = None) -> Path:
    path = Path(path) if path else config.COLLECTIONS_NOTES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    out = notes.copy()
    for c in NOTE_COLUMNS:
        if c not in out.columns:
            out[c] = ""
    out = out[NOTE_COLUMNS]
    out = out[out["client_name"].fillna("").astype(str).str.strip() != ""]
    out.to_csv(path, index=False)
    return path


# ---------------------------------------------------------------------------
# Payment signals
# ---------------------------------------------------------------------------
def _client_buckets(history: pd.DataFrame) -> pd.DataFrame:
    g = history.groupby(["as_of_date", "client_name"], as_index=False)[BUCKETS + ["balance"]].sum()
    g["aged_31_plus"] = g[["days_31_60", "days_61_90", "days_91_120", "over_120"]].sum(axis=1)
    g["over_90"] = g["days_91_120"] + g["over_120"]
    return g


def snapshot_payments(history: pd.DataFrame, tolerance: float = 1.0) -> pd.DataFrame:
    """For every client and every consecutive pair of snapshots, the
    minimum amount that must have been paid/credited between them.
    Returns as_of_date (the later snapshot), client_name, paid_at_least."""
    g = _client_buckets(history)
    dates = sorted(g["as_of_date"].unique())
    if len(dates) < 2:
        return pd.DataFrame(columns=["as_of_date", "client_name", "paid_at_least"])
    out = []
    for prev, cur in zip(dates[:-1], dates[1:]):
        a = g[g["as_of_date"] == prev].set_index("client_name")
        b = g[g["as_of_date"] == cur].set_index("client_name")
        clients = a.index.union(b.index)
        a = a.reindex(clients).fillna({c: 0.0 for c in ["balance", "aged_31_plus"]})
        b = b.reindex(clients).fillna({c: 0.0 for c in ["balance", "aged_31_plus"]})
        paid = pd.concat(
            [(a["balance"] - b["balance"]).clip(lower=0), (a["aged_31_plus"] - b["aged_31_plus"]).clip(lower=0)],
            axis=1,
        ).max(axis=1)
        paid = paid[paid > tolerance]
        out.extend({"as_of_date": cur, "client_name": c, "paid_at_least": v} for c, v in paid.items())
    return pd.DataFrame(out, columns=["as_of_date", "client_name", "paid_at_least"])


def receipts_by_client(receipts, as_of: dt.date, ar_clients) -> pd.DataFrame:
    """Last receipt date and 90-day receipts per AR client, matched on
    client name (case/whitespace-insensitive). receipts: client_name,
    receipt_date, amount (Vantagepoint stores receipts as negatives)."""
    cols = ["client_name", "last_receipt_date", "receipts_90d"]
    if receipts is None or len(receipts) == 0:
        return pd.DataFrame(columns=cols)
    r = pd.DataFrame(receipts).copy()
    r["receipt_date"] = pd.to_datetime(r["receipt_date"], errors="coerce").dt.date
    r = r[r["receipt_date"].notna() & (r["receipt_date"] <= as_of)]
    r["amount"] = pd.to_numeric(r["amount"], errors="coerce").fillna(0).abs()
    r["_k"] = r["client_name"].map(_norm)
    keymap = {_norm(c): c for c in ar_clients}
    r["client_name"] = r["_k"].map(keymap)
    r = r[r["client_name"].notna()]
    if r.empty:
        return pd.DataFrame(columns=cols)
    cutoff = as_of - dt.timedelta(days=90)
    return (
        r.groupby("client_name")
        .agg(
            last_receipt_date=("receipt_date", "max"),
            receipts_90d=("amount", lambda s: s[r.loc[s.index, "receipt_date"] >= cutoff].sum()),
        )
        .reset_index()
    )


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def _oldest_bucket(row, min_balance: float = 0.005) -> str:
    for b in reversed(BUCKETS):
        if row[b] >= min_balance:
            return b
    return "current_0_30"


def prioritize(
    history,
    as_of: dt.date | None = None,
    prior: dt.date | None = None,
    receipts=None,
    notes: pd.DataFrame | None = None,
    settings: dict | None = None,
) -> dict[str, pd.DataFrame]:
    """Score every client with an open balance on `as_of` (default: the
    newest snapshot) against `prior` (default: the snapshot before it).

    Returns {"clients": ranked call list, "matters": matter detail with
    each matter's client rank, "movement": matter-level week-over-week
    changes (empty with one snapshot), "summary": one-row KPIs}."""
    s = _settings(settings)
    history = prepare_history(history)
    if history.empty:
        raise ValueError("No AR rows to prioritize.")
    dates = sorted(history["as_of_date"].unique())
    as_of = as_of or dates[-1]
    if prior is None:
        earlier = [d for d in dates if d < as_of]
        prior = earlier[-1] if earlier else None
    history = history[history["as_of_date"] <= as_of]

    cur_m = history[history["as_of_date"] == as_of].copy()
    cur_m = cur_m[cur_m["balance"].abs() > 0.005]
    cur = _client_buckets(cur_m).drop(columns="as_of_date")
    weights = s["bucket_risk_weights"]
    cur["at_risk"] = sum(cur[b].clip(lower=0) * weights[b] for b in BUCKETS)
    cur["oldest_bucket"] = cur.apply(_oldest_bucket, axis=1, min_balance=s["age_min_balance"])
    meta = cur_m.groupby("client_name").agg(
        entities=("entity", lambda x: " / ".join(sorted({e for e in x if e}))),
        matters=("matter_name", "count"),
    )
    cur = cur.join(meta, on="client_name")

    # --- prior snapshot ------------------------------------------------
    if prior is not None:
        pri = _client_buckets(history[history["as_of_date"] == prior]).drop(columns="as_of_date")
        pri = pri.set_index("client_name")[["balance", "aged_31_plus", "over_90"]].add_prefix("prior_")
        cur = cur.join(pri, on="client_name")
        cur["in_prior"] = cur["prior_balance"].notna()
        for c in ["prior_balance", "prior_aged_31_plus", "prior_over_90"]:
            cur[c] = cur[c].fillna(0.0)
    else:
        for c in ["prior_balance", "prior_aged_31_plus", "prior_over_90"]:
            cur[c] = float("nan")
        cur["in_prior"] = False

    # --- last payment seen ---------------------------------------------
    pays = snapshot_payments(history, s["payment_tolerance"])
    last_snap_pay = pays.groupby("client_name").agg(
        last_paid_snapshot=("as_of_date", "max")
    )
    paid_this_week = (
        pays[pays["as_of_date"] == as_of].set_index("client_name")["paid_at_least"]
        if prior is not None
        else pd.Series(dtype=float)
    )
    cur = cur.join(last_snap_pay, on="client_name")
    cur["paid_since_prior"] = cur["client_name"].map(paid_this_week).fillna(0.0)
    rec = receipts_by_client(receipts, as_of, cur["client_name"])
    cur = cur.merge(rec, on="client_name", how="left")
    cur["last_payment_date"] = cur[["last_paid_snapshot", "last_receipt_date"]].apply(
        lambda r: max([d for d in r if isinstance(d, dt.date)], default=None), axis=1
    )
    first_snapshot = dates[0]
    # How far back a payment could have been seen: the snapshot history,
    # or the date range the receipts export covers, whichever is longer.
    observable_days = (as_of - first_snapshot).days
    if receipts is not None and len(receipts) > 0:
        rd = pd.to_datetime(pd.DataFrame(receipts)["receipt_date"], errors="coerce").dropna()
        if not rd.empty:
            observable_days = max(observable_days, (as_of - rd.min().date()).days)

    # --- notes -----------------------------------------------------------
    notes = notes if notes is not None else pd.DataFrame(columns=NOTE_COLUMNS)
    if not notes.empty:
        n = notes.copy()
        n["_k"] = n["client_name"].map(_norm)
        n = n.drop(columns="client_name").drop_duplicates("_k", keep="last")
        cur["_k"] = cur["client_name"].map(_norm)
        cur = cur.merge(n, on="_k", how="left").drop(columns="_k")
    for c in NOTE_COLUMNS[1:]:
        if c not in cur.columns:
            cur[c] = None
    cur["status"] = cur["status"].fillna("").astype(str)

    # --- score -----------------------------------------------------------
    scores, tiers, actions, reasons_out, parts = [], [], [], [], []
    for _, r in cur.iterrows():
        reasons = []
        dollars = s["dollar_points"] * min(
            1.0, math.log10(1 + max(r["at_risk"], 0) / 1000) / math.log10(1 + s["dollar_cap"] / 1000)
        )
        if r["at_risk"] >= 1:
            reasons.append(f"${r['at_risk']:,.0f} at risk")
        age = s["age_points"][r["oldest_bucket"]]
        if r["oldest_bucket"] != "current_0_30":
            reasons.append(f"oldest balance {BUCKET_LABELS[r['oldest_bucket']]} days")

        momentum = 0.0
        if prior is not None:
            if r["over_90"] > 0.5 and r["prior_over_90"] <= 0.5:
                momentum += s["momentum_points_newly_90"]
                reasons.append("crossed 90 days this week")
            elif r["over_90"] - r["prior_over_90"] > s["payment_tolerance"]:
                momentum += s["momentum_points_rolled"]
                reasons.append(f"${r['over_90'] - r['prior_over_90']:,.0f} more rolled into 90+")
            if r["aged_31_plus"] - r["prior_aged_31_plus"] > s["payment_tolerance"] and r["paid_since_prior"] <= 0:
                momentum += s["momentum_points_aged_grew"]
            momentum = min(momentum, s["momentum_max"])

        silence = 0.0
        days_since = (as_of - r["last_payment_date"]).days if isinstance(r["last_payment_date"], dt.date) else None
        if r["aged_31_plus"] > 0.5:
            if days_since is not None:
                if days_since >= s["silence_days_full"]:
                    silence = s["silence_points"]
                    reasons.append(f"no payment in {days_since} days")
                elif days_since >= s["silence_days_half"]:
                    silence = s["silence_points"] / 2
                    reasons.append(f"no payment in {days_since} days")
                elif r["paid_since_prior"] > 0:
                    reasons.append(f"paid at least ${r['paid_since_prior']:,.0f} since last week")
                else:
                    reasons.append(f"last payment {r['last_payment_date']:%m/%d}")
            elif observable_days >= s["silence_days_half"]:
                span = observable_days
                silence = s["silence_points"] if span >= s["silence_days_full"] else s["silence_points"] / 2
                reasons.append(f"no payment seen in {span} days of history")

        score = dollars + age + momentum + silence
        status = r["status"]
        promise = r.get("promise_date")
        good_standing = False
        if status in ("Promise to pay", "Payment plan"):
            paid_after_promise = False
            if isinstance(promise, dt.date) and isinstance(r["last_payment_date"], dt.date):
                paid_after_promise = r["last_payment_date"] >= promise
            if status == "Promise to pay" and isinstance(promise, dt.date) and promise < as_of and not paid_after_promise:
                score += s["broken_promise_points"]
                reasons.insert(0, f"broken promise (due {promise:%m/%d})")
            else:
                good_standing = True
                score *= s["in_good_standing_multiplier"]
                reasons.insert(0, status.lower() + (f" by {promise:%m/%d}" if isinstance(promise, dt.date) else ""))
        elif status == "Disputed":
            reasons.insert(0, "disputed")
        score = round(min(100.0, score), 1)

        red = r["over_90"] >= s["red_threshold"]
        if status in s["parked_statuses"]:
            tier = "Parked"
        elif r["aged_31_plus"] <= 0.5:
            tier = "Current"
        elif (score >= s["tier_call"] or red) and not good_standing:
            tier = "Call this week"
        elif score >= s["tier_follow_up"] or red:
            tier = "Follow up"
        else:
            tier = "Monitor"

        scores.append(score)
        tiers.append(tier)
        parts.append((round(dollars, 1), age, momentum, silence))
        actions.append(_next_action(r, tier, status, reasons, s))
        reasons_out.append("; ".join(reasons))

    cur["score"] = scores
    cur["tier"] = pd.Categorical(tiers, categories=TIERS, ordered=True)
    cur["next_action"] = actions
    cur["why"] = reasons_out
    cur[["pts_dollars", "pts_age", "pts_momentum", "pts_silence"]] = pd.DataFrame(parts, index=cur.index)
    cur["days_since_payment"] = cur["last_payment_date"].map(
        lambda d: (as_of - d).days if isinstance(d, dt.date) else None
    )
    cur["red"] = cur["over_90"] >= s["red_threshold"]
    cur = cur.sort_values(["tier", "score", "at_risk"], ascending=[True, False, False]).reset_index(drop=True)
    cur.insert(0, "rank", range(1, len(cur) + 1))
    cur["as_of_date"] = as_of
    cur["prior_date"] = prior

    matters = cur_m.merge(cur[["client_name", "rank", "tier", "score"]], on="client_name", how="left")
    matters["over_90"] = matters["days_91_120"] + matters["over_120"]
    matters["oldest_bucket"] = matters.apply(_oldest_bucket, axis=1).map(BUCKET_LABELS)
    matters = matters.sort_values(["rank", "balance"], ascending=[True, False]).reset_index(drop=True)

    movement = matter_movement(history, prior, as_of) if prior is not None else pd.DataFrame()
    summary = _summary(cur, as_of, prior, movement)
    return {"clients": cur, "matters": matters, "movement": movement, "summary": summary}


def _next_action(r, tier: str, status: str, reasons: list[str], s: dict) -> str:
    if tier == "Parked":
        return f"Parked ({status}) -- no outreach"
    if tier == "Current":
        return "None -- nothing past 30 days"
    if reasons and reasons[0].startswith("broken promise"):
        return "Broken promise: principal call, confirm a new date in writing"
    if status == "Disputed":
        return "Resolve the dispute with the billing attorney before collecting"
    if status in ("Promise to pay", "Payment plan"):
        return "Confirm the payment arrives on schedule"
    ob = r["oldest_bucket"]
    if ob == "over_120":
        if r["over_90"] >= s["red_threshold"]:
            return "Partner call; demand letter / stop-work review"
        return "Principal call; send final notice with statement"
    if ob == "days_91_120":
        return "Principal call this week; statement with invoice copies"
    if ob == "days_61_90":
        return "Call billing contact; second reminder with statement"
    return "Courtesy reminder email with statement"


def matter_movement(history: pd.DataFrame, prior: dt.date, current: dt.date) -> pd.DataFrame:
    """Matter-level changes between two snapshots: New, Cleared, Crossed
    90, Crossed 120, Paid down (aged balance fell), Grew (aged balance
    rose). Only matters with one of those changes are returned."""
    history = prepare_history(history)
    a = history[history["as_of_date"] == prior].set_index(_KEY)
    b = history[history["as_of_date"] == current].set_index(_KEY)
    a = a.groupby(level=_KEY)[BUCKETS + ["balance"]].sum()
    b = b.groupby(level=_KEY)[BUCKETS + ["balance"]].sum()
    idx = a.index.union(b.index)
    in_a, in_b = idx.isin(a.index), idx.isin(b.index)
    a, b = a.reindex(idx).fillna(0.0), b.reindex(idx).fillna(0.0)
    aged = lambda d: d[["days_31_60", "days_61_90", "days_91_120", "over_120"]].sum(axis=1)
    o90 = lambda d: d["days_91_120"] + d["over_120"]
    df = pd.DataFrame(
        {
            "prior_balance": a["balance"],
            "balance": b["balance"],
            "change": b["balance"] - a["balance"],
            "prior_aged_31_plus": aged(a),
            "aged_31_plus": aged(b),
            "prior_over_90": o90(a),
            "over_90": o90(b),
            "over_120": b["over_120"],
            "prior_over_120": a["over_120"],
        }
    )
    tol = config.AR_COLLECTIONS["payment_tolerance"]
    events = []
    for i, (k, r) in enumerate(df.iterrows()):
        if not in_a[i] or (abs(r["prior_balance"]) <= tol < abs(r["balance"])):
            events.append("New")
        elif abs(r["balance"]) <= tol < abs(r["prior_balance"]) or not in_b[i]:
            events.append("Cleared")
        elif r["over_120"] > tol and r["prior_over_120"] <= tol:
            events.append("Crossed 120")
        elif r["over_90"] > tol and r["prior_over_90"] <= tol:
            events.append("Crossed 90")
        elif r["prior_aged_31_plus"] - r["aged_31_plus"] > tol:
            events.append("Paid down")
        elif r["aged_31_plus"] - r["prior_aged_31_plus"] > tol:
            events.append("Grew")
        else:
            events.append(None)
    df["event"] = events
    df = df[df["event"].notna()].reset_index()
    order = {"Crossed 120": 0, "Crossed 90": 1, "Grew": 2, "New": 3, "Paid down": 4, "Cleared": 5}
    df["_o"] = df["event"].map(order)
    return df.sort_values(["_o", "change"], key=lambda c: c if c.name == "_o" else -c.abs()).drop(columns="_o").reset_index(drop=True)


def _summary(clients: pd.DataFrame, as_of, prior, movement: pd.DataFrame) -> pd.DataFrame:
    call = clients[clients["tier"] == "Call this week"]
    row = {
        "as_of_date": as_of,
        "prior_date": prior,
        "total_ar": clients["balance"].sum(),
        "aged_31_plus": clients["aged_31_plus"].sum(),
        "over_90": clients["over_90"].sum(),
        "at_risk": clients["at_risk"].sum(),
        "clients": len(clients),
        "call_this_week_clients": len(call),
        "call_this_week_balance": call["balance"].sum(),
        "call_this_week_over_90": call["over_90"].sum(),
        "follow_up_clients": int((clients["tier"] == "Follow up").sum()),
        "paid_since_prior": clients["paid_since_prior"].sum() if prior is not None else None,
        "newly_over_90_matters": int(movement["event"].isin(["Crossed 90", "Crossed 120"]).sum()) if not movement.empty else None,
    }
    return pd.DataFrame([row])


# ---------------------------------------------------------------------------
# Excel export
# ---------------------------------------------------------------------------
_CALL_COLS = {
    "rank": "Rank",
    "tier": "Tier",
    "score": "Score",
    "client_name": "Client",
    "entities": "Entity",
    "matters": "Matters",
    "next_action": "Next Action",
    "why": "Why",
    "balance": "Balance",
    "current_0_30": "Current",
    "days_31_60": "31-60",
    "days_61_90": "61-90",
    "days_91_120": "91-120",
    "over_120": "Over 120",
    "over_90": "Over 90",
    "at_risk": "At-Risk $",
    "prior_over_90": "Over 90 Last Week",
    "paid_since_prior": "Paid Since Last Week (min)",
    "last_payment_date": "Last Payment Seen",
    "days_since_payment": "Days Since Payment",
    "status": "Status",
    "owner": "Owner",
    "promise_date": "Promise Date",
    "promise_amount": "Promise $",
    "next_follow_up": "Next Follow-up",
    "note": "Note",
    "pts_dollars": "Pts: Dollars",
    "pts_age": "Pts: Age",
    "pts_momentum": "Pts: Momentum",
    "pts_silence": "Pts: Silence",
}
_MONEY = {"Balance", "Current", "31-60", "61-90", "91-120", "Over 120", "Over 90", "At-Risk $",
          "Over 90 Last Week", "Paid Since Last Week (min)", "Promise $", "Prior Balance", "Change",
          "Aged 31+", "Prior Aged 31+", "Prior Over 90", "Value"}
_TIER_FILL = {"Call this week": "F8D7DA", "Follow up": "FFF3CD", "Monitor": "E2EFDA", "Parked": "E7E6E6"}


def call_list_frame(clients: pd.DataFrame) -> pd.DataFrame:
    cols = [c for c in _CALL_COLS if c in clients.columns]
    out = clients[cols].rename(columns=_CALL_COLS)
    out["Tier"] = out["Tier"].astype(str)
    return out


def to_excel(result: dict[str, pd.DataFrame]) -> bytes:
    """Workbook: Summary / Call List / Client Ranking / Matters / Week over
    Week / How Scored. Call List is only clients with something to do."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    clients = result["clients"]
    summary = result["summary"].iloc[0]
    as_of = summary["as_of_date"]
    calls = call_list_frame(clients[clients["tier"].isin(["Call this week", "Follow up"])])
    ranking = call_list_frame(clients)
    matters = result["matters"][
        ["rank", "tier", "entity", "client_name", "matter_name", "oldest_bucket"] + BUCKETS + ["balance", "over_90"]
    ].rename(columns={"rank": "Client Rank", "tier": "Tier", "entity": "Entity", "client_name": "Client",
                      "matter_name": "Matter", "oldest_bucket": "Oldest Bucket", "balance": "Balance",
                      "over_90": "Over 90", **BUCKET_LABELS})
    matters["Tier"] = matters["Tier"].astype(str)
    mv = result["movement"]
    if not mv.empty:
        mv = mv[["event", "entity", "client_name", "matter_name", "prior_balance", "balance", "change",
                 "prior_aged_31_plus", "aged_31_plus", "prior_over_90", "over_90"]].rename(columns={
            "event": "Event", "entity": "Entity", "client_name": "Client", "matter_name": "Matter",
            "prior_balance": "Prior Balance", "balance": "Balance", "change": "Change",
            "prior_aged_31_plus": "Prior Aged 31+", "aged_31_plus": "Aged 31+",
            "prior_over_90": "Prior Over 90", "over_90": "Over 90"})
    else:
        mv = pd.DataFrame({"Note": ["Only one weekly snapshot was loaded. Run the tool with last week's "
                                    "report too (or keep loading weekly) to see matter movement."]})

    s = summary
    tier_counts = clients.groupby("tier", observed=False).agg(clients=("client_name", "count"), balance=("balance", "sum"), over_90=("over_90", "sum"))
    summ_rows = [
        ("Aged as of", str(as_of)),
        ("Compared against", str(s["prior_date"]) if s["prior_date"] is not None else "-- (one snapshot)"),
        ("Total AR", s["total_ar"]),
        ("Past 30 days (31+)", s["aged_31_plus"]),
        ("Over 90 days", s["over_90"]),
        ("At-risk dollars (risk-weighted)", s["at_risk"]),
        ("Clients with a balance", s["clients"]),
    ]
    if s["paid_since_prior"] is not None:
        summ_rows.append(("Paid since prior snapshot (at least)", s["paid_since_prior"]))
    if s["newly_over_90_matters"] is not None:
        summ_rows.append(("Matters that crossed 90/120 this week", s["newly_over_90_matters"]))
    summ_rows.append(("", ""))
    summ = pd.DataFrame(summ_rows, columns=["Metric", "Value"])
    tiers = tier_counts.reset_index().rename(columns={"tier": "Tier", "clients": "Clients", "balance": "Balance", "over_90": "Over 90"})
    tiers["Tier"] = tiers["Tier"].astype(str)
    top = calls.head(10)[["Rank", "Client", "Score", "Over 90", "Next Action"]]

    method = pd.DataFrame(
        [
            ("Score", "0-100 per client = Dollars + Age + Momentum + Silence, then adjusted by the follow-up log."),
            ("Dollars (max %d)" % config.AR_COLLECTIONS["dollar_points"],
             "At-risk $ = buckets x risk weights (%s), log scaled; full points at $%s (about $10K = 22, $50K = 36)."
             % (", ".join(f"{BUCKET_LABELS[b]} {w:.0%}" for b, w in config.AR_COLLECTIONS["bucket_risk_weights"].items()),
                f"{config.AR_COLLECTIONS['dollar_cap']:,.0f}")),
            ("Age (max 20)", "Oldest bucket holding at least $%s: 31-60 = 5, 61-90 = 10, 91-120 = 15, Over 120 = 20." % f"{config.AR_COLLECTIONS['age_min_balance']:,.0f}"),
            ("Momentum (max 15)", "Needs last week's report: first money crossed 90 days (+10), more rolled into 90+ (+5), aged balance grew with no payment (+5)."),
            ("Silence (max 15)", "No payment seen for 14+ days (+7.5) or 28+ days (+15). A payment is seen in a receipts export, or when a client's 31+ balance or total balance falls between weekly snapshots."),
            ("Follow-up log", "Promise to pay / payment plan in good standing halves the score; a broken promise adds 15; Hold, Write-off review and Sent to counsel are Parked."),
            ("Tiers", "Call this week: score >= %d or over-90 >= $%s (Red). Follow up: score >= %d. Monitor: anything else past 30 days. Current: nothing past 30 days."
             % (config.AR_COLLECTIONS["tier_call"], f"{config.AR_RED_THRESHOLD:,.0f}", config.AR_COLLECTIONS["tier_follow_up"])),
            ("Settings", "config.py: AR_COLLECTIONS and AR_RED_THRESHOLD."),
        ],
        columns=["Part", "How it works"],
    )

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        summ.to_excel(xw, sheet_name="Summary", index=False)
        tiers.to_excel(xw, sheet_name="Summary", index=False, startrow=len(summ) + 2)
        top.to_excel(xw, sheet_name="Summary", index=False, startrow=len(summ) + len(tiers) + 5)
        calls.to_excel(xw, sheet_name="Call List", index=False)
        ranking.to_excel(xw, sheet_name="Client Ranking", index=False)
        matters.to_excel(xw, sheet_name="Matters", index=False)
        mv.to_excel(xw, sheet_name="Week over Week", index=False)
        method.to_excel(xw, sheet_name="How Scored", index=False)

        wb = xw.book
        ws = wb["Summary"]
        ws.cell(row=len(summ) + 2, column=1, value="By tier").font = Font(bold=True)
        ws.cell(row=len(summ) + len(tiers) + 5, column=1, value="Top 10 calls this week").font = Font(bold=True)
        for r in range(2, len(summ) + 2):
            label = ws.cell(row=r, column=1).value or ""
            if any(w in label for w in ("AR", "days", "dollars", "Paid")) and "Matters" not in label:
                ws.cell(row=r, column=2).number_format = '"$"#,##0'
        for name in wb.sheetnames:
            sh = wb[name]
            headers = {c.column: c.value for c in sh[1]}
            header_rows = [1]
            if name == "Summary":
                header_rows += [len(summ) + 3, len(summ) + len(tiers) + 6]
            for hr in header_rows:
                for c in sh[hr]:
                    if c.value:
                        c.font = Font(bold=True, color="FFFFFF")
                        c.fill = PatternFill("solid", fgColor="1F3864")
            for col in range(1, sh.max_column + 1):
                letter = get_column_letter(col)
                header = headers.get(col)
                values = [sh.cell(row=r, column=col).value for r in range(1, min(sh.max_row, 300) + 1)]
                width = max((len(str(v)) for v in values if v is not None), default=8)
                cap = 70 if header in ("Why", "Next Action", "How it works", "Note") else 40
                sh.column_dimensions[letter].width = min(max(width + 2, 9), cap)
            if name != "Summary":
                sh.freeze_panes = "A2" if name in ("How Scored", "Week over Week") else "E2"
                sh.auto_filter.ref = sh.dimensions
            for r in range(2, sh.max_row + 1):
                for col, header in headers.items():
                    cell = sh.cell(row=r, column=col)
                    if header in _MONEY or (name == "Summary" and header in ("Balance", "Over 90")):
                        cell.number_format = '"$"#,##0;[Red]-"$"#,##0'
                    if header in ("Why", "Next Action", "How it works", "Note"):
                        cell.alignment = Alignment(wrap_text=True, vertical="top")
                    if header == "Tier" and cell.value in _TIER_FILL:
                        cell.fill = PatternFill("solid", fgColor=_TIER_FILL[cell.value])
                    if header in ("Last Payment Seen", "Promise Date", "Next Follow-up"):
                        cell.number_format = "mm/dd/yyyy"
        for name in ("Summary", "Call List"):
            wb[name].sheet_properties.tabColor = "C00000" if name == "Call List" else "1F3864"
        wb["Call List"].page_setup.orientation = "landscape"
        wb["Call List"].page_setup.fitToWidth = 1
    return buf.getvalue()
