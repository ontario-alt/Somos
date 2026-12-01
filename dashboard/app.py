"""
Streamlit entrypoint. Run with:

    streamlit run dashboard/app.py

Local run only for v1 -- no hosted deployment.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st

import config
from dashboard.data import warehouse_last_built
from dashboard.report_pages import budget, collections_priority, measuring_period, monthly, period_review, quarterly, weekly

st.set_page_config(page_title="Somos Group Executive Dashboard", layout="wide", page_icon="\U0001f4ca")

with st.sidebar:
    st.title("Somos Group")
    st.caption("Executive Dashboard")

    last_built = warehouse_last_built()
    if last_built:
        st.caption(f"Warehouse last built: {last_built}")
    else:
        st.warning("Warehouse not built yet.")

    if st.button("\U0001f504 Refresh data", use_container_width=True, help="Re-run the ETL against whatever's newest in data/raw/"):
        with st.spinner("Rebuilding warehouse from data/raw/..."):
            from dashboard.data import release_connection
            from etl.build_warehouse import build

            release_connection()
            build()
        st.cache_data.clear()
        st.cache_resource.clear()
        st.success("Warehouse rebuilt.")
        st.rerun()

    st.caption(f"Raw data folder: `{config.RAW_DATA_DIR}`")

    st.divider()
    page_name = st.radio(
        "Report",
        ["Period Review", "Monthly", "Weekly", "Collections", "Quarterly", "Measuring Period", "Budget"],
        label_visibility="collapsed",
    )

pages = {
    "Period Review": period_review.render,
    "Monthly": monthly.render,
    "Weekly": weekly.render,
    "Collections": collections_priority.render,
    "Quarterly": quarterly.render,
    "Measuring Period": measuring_period.render,
    "Budget": budget.render,
}

try:
    pages[page_name]()
except FileNotFoundError as e:
    st.error(str(e))
