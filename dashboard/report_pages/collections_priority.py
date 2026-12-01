"""
Collections page -- ranked call list built from the weekly "All AR
Report" snapshots (dashboard/ar_priority.py does the scoring).

Data comes from the warehouse (every weekly snapshot loaded so far, plus
cash receipts if loaded), or from report files uploaded right on the
page for a quick one-off ranking. The follow-up log
(reference/collections_notes.csv) is editable here and feeds the score.
"""
from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import config
from dashboard import ar_priority as coll
from dashboard.charts.kpi_cards import kpi_row
from dashboard.charts.theme import apply_layout, fmt_currency
from dashboard.data import query, table_exists

_MONEY = st.column_config.NumberColumn(format="$%,.0f")


@st.cache_data(show_spinner="Reading uploaded reports...")
def _parse_uploads(files: tuple[tuple[str, bytes], ...]) -> pd.DataFrame:
    from tools.ar_collections import load_reports

    with tempfile.TemporaryDirectory() as d:
        paths = []
        for name, data in files:
            p = Path(d) / Path(name).name
            p.write_bytes(data)
            paths.append(p)
        return load_reports(paths)


def _load_source() -> tuple[pd.DataFrame | None, pd.DataFrame | None, str]:
    uploads = st.file_uploader(
        "Score uploaded reports instead (optional)",
        type=["pdf", "xlsx"],
        accept_multiple_files=True,
        help="One or more weekly 'All AR Report' exports (.pdf or .xlsx) or Somos_AR_Aging workbooks. "
        "Upload last week's too for momentum and payment detection. Nothing is saved to the warehouse.",
    )
    if uploads:
        try:
            history = _parse_uploads(tuple((f.name, f.getvalue()) for f in uploads))
        except SystemExit as e:  # load_reports' "no rows" message
            st.error(str(e))
            return None, None, ""
        return history, None, f"{len(uploads)} uploaded file(s)"
    if not table_exists("ar_aging_detail"):
        return None, None, ""
    history = query("SELECT * FROM ar_aging_detail")
    receipts = None
    if table_exists("cash_receipts"):
        receipts = query(
            "SELECT client_name, receipt_date, amount FROM cash_receipts "
            "WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM cash_receipts)"
        )
    return history, receipts, "the warehouse"


def render():
    st.title("Collections Priority")
    st.caption(
        "Who to call this week, and why. Every client with an open balance is scored 0-100 from "
        "at-risk dollars, age, week-over-week momentum and how long since a payment was seen, then "
        "adjusted by the follow-up log below."
    )

    try:
        history, receipts, source = _load_source()
    except FileNotFoundError:
        history, receipts, source = None, None, ""
    if history is None or len(history) == 0:
        st.info(
            "No AR snapshots yet. Upload a weekly 'All AR Report' above, or drop it into the raw "
            "data folder and click Refresh data in the sidebar.",
            icon="⚠️",
        )
        return

    history = coll.prepare_history(history)
    dates = sorted(history["as_of_date"].unique(), reverse=True)
    c1, c2, _ = st.columns([1, 1, 2])
    as_of = c1.selectbox("Aged as of", dates, format_func=lambda d: f"{d:%m/%d/%Y}")
    earlier = [d for d in dates if d < as_of]
    prior = c2.selectbox(
        "Compare with",
        earlier or [None],
        format_func=lambda d: f"{d:%m/%d/%Y}" if d else "-- (one snapshot)",
        disabled=not earlier,
    )

    notes = coll.load_notes()
    result = coll.prioritize(history, as_of=as_of, prior=prior, receipts=receipts, notes=notes)
    clients, s = result["clients"], result["summary"].iloc[0]

    st.caption(
        f"Source: {source} · {len(dates)} snapshot(s) loaded"
        + ("" if receipts is not None and len(receipts) else " · no receipts export, so payments are inferred from snapshot changes")
    )
    kpi_row(
        [
            {"label": "Total AR", "value": fmt_currency(s["total_ar"], short=True), "help": fmt_currency(s["total_ar"])},
            {"label": "Past 30 Days", "value": fmt_currency(s["aged_31_plus"], short=True), "help": fmt_currency(s["aged_31_plus"])},
            {"label": "Over 90 Days", "value": fmt_currency(s["over_90"], short=True), "help": fmt_currency(s["over_90"])},
            {
                "label": "Call This Week",
                "value": f"{s['call_this_week_clients']} clients",
                "help": f"{fmt_currency(s['call_this_week_balance'])} balance, {fmt_currency(s['call_this_week_over_90'])} over 90",
            },
            {"label": "Follow Up", "value": f"{s['follow_up_clients']} clients"},
            {
                "label": "Paid Since Prior (min)",
                "value": fmt_currency(s["paid_since_prior"], short=True) if prior else "--",
                "help": "At least this much was paid or credited on balances between the two snapshots."
                if prior
                else "Needs a prior snapshot.",
            },
        ]
    )

    st.download_button(
        "⬇️ Download call list (Excel)",
        data=coll.to_excel(result),
        file_name=f"AR_Collections_Priority_{as_of:%Y-%m-%d}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
    )

    # --- call list ------------------------------------------------------
    st.subheader("Call List")
    f1, f2, f3 = st.columns([2, 2, 1])
    tiers = f1.multiselect("Tier", coll.TIERS, default=["Call this week", "Follow up"])
    entities = sorted({e for es in clients["entities"].dropna() for e in es.split(" / ")})
    ent = f2.multiselect("Entity", entities)
    owners = sorted({o for o in clients["owner"].dropna() if str(o).strip()})
    owner = f3.selectbox("Owner", ["All"] + owners)
    view = clients[clients["tier"].isin(tiers)] if tiers else clients
    if ent:
        view = view[view["entities"].fillna("").map(lambda x: any(e in x for e in ent))]
    if owner != "All":
        view = view[view["owner"] == owner]
    table = coll.call_list_frame(view)
    show = ["Rank", "Tier", "Score", "Client", "Entity", "Next Action", "Why", "Balance", "Over 90", "61-90",
            "At-Risk $", "Last Payment Seen", "Status", "Owner"]
    st.dataframe(
        table[[c for c in show if c in table.columns]],
        use_container_width=True,
        hide_index=True,
        height=min(38 + 35 * len(table), 640),
        column_config={
            "Score": st.column_config.ProgressColumn(min_value=0, max_value=100, format="%.0f"),
            "Balance": _MONEY, "Over 90": _MONEY, "61-90": _MONEY, "At-Risk $": _MONEY,
            "Why": st.column_config.TextColumn(width="large"),
            "Next Action": st.column_config.TextColumn(width="medium"),
            "Last Payment Seen": st.column_config.DateColumn(format="MM/DD/YYYY"),
        },
    )
    st.caption(f"{len(table)} of {len(clients)} clients shown. Full ranking, matter detail and scoring notes are in the Excel download.")

    # --- drill-in ---------------------------------------------------------
    st.subheader("Client Detail")
    pick = st.selectbox("Client", clients["client_name"], format_func=lambda c: f"#{int(clients.loc[clients.client_name == c, 'rank'].iloc[0])}  {c}")
    row = clients[clients["client_name"] == pick].iloc[0]
    st.markdown(
        f"**{row['tier']}** · score {row['score']:.0f} "
        f"(dollars {row['pts_dollars']:.0f}, age {row['pts_age']:.0f}, momentum {row['pts_momentum']:.0f}, silence {row['pts_silence']:.0f})  \n"
        f"**Next action:** {row['next_action']}  \n**Why:** {row['why'] or '--'}"
    )
    m = result["matters"][result["matters"]["client_name"] == pick]
    st.dataframe(
        m[["entity", "matter_name", "oldest_bucket"] + coll.BUCKETS + ["balance"]].rename(
            columns={"entity": "Entity", "matter_name": "Matter", "oldest_bucket": "Oldest", "balance": "Balance", **coll.BUCKET_LABELS}
        ),
        use_container_width=True,
        hide_index=True,
        column_config={c: _MONEY for c in list(coll.BUCKET_LABELS.values()) + ["Balance"]},
    )
    trend = (
        history[(history["client_name"] == pick) & (history["as_of_date"] <= as_of)]
        .groupby("as_of_date")[coll.BUCKETS + ["balance"]]
        .sum()
        .reset_index()
    )
    if len(trend) > 1:
        trend["Over 90"] = trend["days_91_120"] + trend["over_120"]
        trend["Past 30"] = trend[["days_31_60", "days_61_90", "days_91_120", "over_120"]].sum(axis=1)
        fig = go.Figure()
        for col in ["balance", "Past 30", "Over 90"]:
            fig.add_trace(go.Scatter(x=trend["as_of_date"], y=trend[col], mode="lines+markers", name="Balance" if col == "balance" else col))
        fig = apply_layout(fig, height=300)
        fig.update_xaxes(tickvals=trend["as_of_date"], tickformat="%m/%d")
        st.markdown("**Balance by week**")
        st.plotly_chart(fig, use_container_width=True)

    # --- movement ---------------------------------------------------------
    st.subheader("Week over Week")
    mv = result["movement"]
    if prior is None:
        st.info("Only one snapshot -- load last week's report to see which matters crossed 90/120, were paid down or cleared.")
    elif mv.empty:
        st.info(f"No matter-level changes between {prior:%m/%d} and {as_of:%m/%d}.")
    else:
        counts = mv.groupby("event").agg(matters=("matter_name", "count"), change=("change", "sum"))
        st.caption(" · ".join(f"**{e}**: {int(r.matters)}" for e, r in counts.iterrows()))
        st.dataframe(
            mv[["event", "client_name", "matter_name", "prior_balance", "balance", "change", "prior_over_90", "over_90"]].rename(
                columns={"event": "Event", "client_name": "Client", "matter_name": "Matter", "prior_balance": f"Balance {prior:%m/%d}",
                         "balance": f"Balance {as_of:%m/%d}", "change": "Change", "prior_over_90": f"Over 90 {prior:%m/%d}", "over_90": f"Over 90 {as_of:%m/%d}"}
            ),
            use_container_width=True,
            hide_index=True,
            column_config={c: _MONEY for c in [f"Balance {prior:%m/%d}", f"Balance {as_of:%m/%d}", "Change", f"Over 90 {prior:%m/%d}", f"Over 90 {as_of:%m/%d}"]},
        )

    # --- follow-up log ----------------------------------------------------
    st.subheader("Follow-up Log")
    st.caption(
        "Record calls and promises here; they feed next week's score. A promise to pay or payment plan in "
        "good standing halves the score, a promise date that passes with no payment seen adds "
        f"{config.AR_COLLECTIONS['broken_promise_points']} points, and "
        + ", ".join(config.AR_COLLECTIONS["parked_statuses"])
        + f" take the client off the call list. Saved to `{config.COLLECTIONS_NOTES_PATH}`."
    )
    active = clients[clients["tier"].isin(["Call this week", "Follow up"]) | (clients["status"].fillna("") != "")]
    log = active[["client_name"] + coll.NOTE_COLUMNS[1:]].copy()
    others = notes[~notes["client_name"].map(coll._norm).isin(log["client_name"].map(coll._norm))]
    log = pd.concat([log, others], ignore_index=True)
    log["status"] = log["status"].fillna("").astype(str)
    for c in ("owner", "note"):
        log[c] = log[c].fillna("").astype(str)
    for c in ("promise_date", "next_follow_up"):
        log[c] = pd.to_datetime(log[c], errors="coerce").dt.date
    log["promise_amount"] = pd.to_numeric(log["promise_amount"], errors="coerce")
    edited = st.data_editor(
        log,
        use_container_width=True,
        hide_index=True,
        num_rows="dynamic",
        key=f"notes_{as_of}",
        column_config={
            "client_name": st.column_config.TextColumn("Client", required=True),
            "status": st.column_config.SelectboxColumn("Status", options=coll.NOTE_STATUSES),
            "owner": st.column_config.TextColumn("Owner"),
            "promise_date": st.column_config.DateColumn("Promise Date", format="MM/DD/YYYY"),
            "promise_amount": st.column_config.NumberColumn("Promise $", format="$%,.0f"),
            "next_follow_up": st.column_config.DateColumn("Next Follow-up", format="MM/DD/YYYY"),
            "note": st.column_config.TextColumn("Note", width="large"),
        },
    )
    if st.button("Save follow-up log"):
        keep = edited[
            (edited["status"].fillna("") != "")
            | (edited["owner"].fillna("") != "")
            | (edited["note"].fillna("") != "")
            | edited["promise_date"].notna()
            | edited["next_follow_up"].notna()
            | edited["promise_amount"].notna()
        ]
        path = coll.save_notes(keep)
        st.success(f"Saved {len(keep)} client note(s) to {path}.")
        st.rerun()

    with st.expander("How the score works"):
        w = config.AR_COLLECTIONS
        st.markdown(
            f"""
| Part | Max | How |
|---|---|---|
| Dollars | {w['dollar_points']} | At-risk $ = each aging bucket × its risk weight ({', '.join(f"{coll.BUCKET_LABELS[b]} {v:.0%}" for b, v in w['bucket_risk_weights'].items())}), log scaled; full points at {fmt_currency(w['dollar_cap'])} |
| Age | 20 | Oldest bucket holding at least {fmt_currency(w['age_min_balance'])}: 31-60 = 5, 61-90 = 10, 91-120 = 15, Over 120 = 20 |
| Momentum | {w['momentum_max']} | vs the prior snapshot: first money crossed 90 days (+{w['momentum_points_newly_90']}), more rolled into 90+ (+{w['momentum_points_rolled']}), aged balance grew with no payment (+{w['momentum_points_aged_grew']}) |
| Silence | {w['silence_points']} | No payment seen for {w['silence_days_half']}+ days (half) or {w['silence_days_full']}+ days (full) |

**Payments without a receipts file.** Aging only moves money *into* the 31+ buckets, so a drop in a
client's 31+ balance (or total balance) between two snapshots means at least that much was paid,
credited or written off. Payments masked by new billing aren't visible this way; loading a cash
receipts export fills that gap.

**Tiers.** Call this week: score ≥ {w['tier_call']} or over-90 ≥ {fmt_currency(config.AR_RED_THRESHOLD)} (the Weekly
page's Red). Follow up: score ≥ {w['tier_follow_up']}. Monitor: anything else past 30 days. Current: nothing past 30.
Clients in good standing on a promise or plan are never above Follow up.

All weights live in `config.AR_COLLECTIONS`. The same ranking runs from the command line:
`python -m tools.ar_collections <weekly report files>`.
"""
        )
