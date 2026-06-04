"""Apex Retail — Store Intelligence dashboard.

Five tabs backed by the FastAPI analytics endpoints:

* Overview   — KPI cards from /metrics
* Funnel     — Plotly funnel chart from /funnel
* Heatmap    — per-zone bar chart from /heatmap
* Anomalies  — severity-coloured inbox from /anomalies
* Raw        — /health + raw JSON for debugging

The sample dataset is from 2026-04-10, so the sidebar exposes a date picker
that maps to the API's `?on=YYYY-MM-DD` parameter.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timezone

import httpx
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

API_BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000")
DEFAULT_STORE = "ST1008"
DEFAULT_DATE = date(2026, 4, 10)
SEVERITY_COLOUR = {"INFO": "#3498db", "WARN": "#f39c12", "CRITICAL": "#e74c3c"}

st.set_page_config(
    page_title="Apex Retail — Store Intelligence",
    page_icon="🛍️",
    layout="wide",
)


# ---------------------------------------------------------------------------
# HTTP helpers (cached for snappy tab switching).
# ---------------------------------------------------------------------------
@st.cache_data(ttl=10, show_spinner=False)
def api_get(path: str, params: dict | None = None) -> dict | None:
    try:
        r = httpx.get(f"{API_BASE}{path}", params=params or {}, timeout=5.0)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPError as exc:
        st.error(f"GET {path} failed: {exc}")
        return None


def kpi(col, label: str, value, help_: str | None = None) -> None:
    col.metric(label, value if value is not None else "—", help=help_)


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    st.title("🛍️ Apex Retail")
    st.caption("Store Intelligence")

    health = api_get("/health")
    if health:
        status_icon = "🟢" if not health.get("stale_feed") else "🟠"
        st.markdown(f"{status_icon} **API** · `{API_BASE}`")
        st.caption(f"now: {health.get('now', '—')}")
        st.caption(f"last event: {health.get('last_event_ts') or '—'}")
        if health.get("stale_feed"):
            st.warning(f"STALE_FEED · lag={health.get('lag_seconds', 0):.0f}s")
    else:
        st.error("API unreachable")

    st.divider()
    store_id = st.text_input("Store ID", value=DEFAULT_STORE)
    on_date = st.date_input("Date (UTC)", value=DEFAULT_DATE)
    st.caption("Sample data spans 2026-04-10.")
    if st.button("🔄 Refresh", use_container_width=True):
        st.cache_data.clear()
        st.rerun()


st.title("Apex Retail — Store Intelligence")
st.caption(f"Store `{store_id}` · {on_date.isoformat()}")

params = {"on": on_date.isoformat()}
tabs = st.tabs(["📊 Overview", "🪜 Funnel", "🔥 Heatmap", "⚠️ Anomalies", "🎥 Live Feeds", "🛠 Raw"])


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------
with tabs[0]:
    m = api_get(f"/stores/{store_id}/metrics", params)
    if m:
        c1, c2, c3, c4 = st.columns(4)
        kpi(c1, "Unique Visitors", m["unique_visitors"])
        cr = m["conversion_rate"]
        kpi(c2, "Conversion Rate", f"{cr:.1%}" if cr is not None else None,
            help_="POS 5-min correlation window")
        ad = m["avg_dwell_ms"]
        kpi(c3, "Avg Dwell", f"{ad/1000:.1f}s" if ad is not None else None)
        kpi(c4, "Queue Depth (last)", m["current_queue_depth"])

        c5, c6, c7, c8 = st.columns(4)
        kpi(c5, "Converted Visitors", m["converted_visitors"])
        kpi(c6, "Billing Joins", m["billing_joins"])
        kpi(c7, "Billing Abandons", m["billing_abandons"])
        ar = m["abandonment_rate"]
        kpi(c8, "Abandonment Rate", f"{ar:.1%}" if ar is not None else None)

        with st.expander("Raw /metrics payload"):
            st.json(m)


# ---------------------------------------------------------------------------
# Funnel
# ---------------------------------------------------------------------------
with tabs[1]:
    f = api_get(f"/stores/{store_id}/funnel", params)
    if f and f["stages"]:
        df = pd.DataFrame(f["stages"])
        fig = go.Figure(go.Funnel(
            y=df["stage"],
            x=df["visitors"],
            textinfo="value+percent previous",
            marker={"color": ["#1abc9c", "#3498db", "#9b59b6", "#e67e22"]},
        ))
        fig.update_layout(height=420, margin=dict(l=10, r=10, t=20, b=10))
        st.plotly_chart(fig, use_container_width=True)

        # Drop-off table
        df["drop_off_%"] = df["drop_off"].apply(
            lambda v: f"{v:.1%}" if v is not None else "—"
        )
        st.dataframe(
            df[["stage", "visitors", "drop_off_%"]],
            use_container_width=True, hide_index=True,
        )


# ---------------------------------------------------------------------------
# Heatmap
# ---------------------------------------------------------------------------
with tabs[2]:
    h = api_get(f"/stores/{store_id}/heatmap", params)
    if h and h["zones"]:
        df = pd.DataFrame(h["zones"])
        c1, c2 = st.columns(2)
        with c1:
            st.subheader("Visit Score (0–100)")
            fig = px.bar(
                df, x="visit_score", y="zone_id", orientation="h",
                color="visit_score", color_continuous_scale="YlOrRd",
                text="visitors",
            )
            fig.update_layout(height=400, yaxis={"categoryorder": "total ascending"})
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            st.subheader("Avg Dwell Score (0–100)")
            fig = px.bar(
                df, x="dwell_score", y="zone_id", orientation="h",
                color="dwell_score", color_continuous_scale="Blues",
                text=df["avg_dwell_ms"].apply(
                    lambda v: f"{v/1000:.1f}s" if v else "—"
                ),
            )
            fig.update_layout(height=400, yaxis={"categoryorder": "total ascending"})
            st.plotly_chart(fig, use_container_width=True)

        st.dataframe(df, use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# Anomalies
# ---------------------------------------------------------------------------
with tabs[3]:
    a = api_get(f"/stores/{store_id}/anomalies", params)
    if a is not None:
        st.metric("Active anomalies", a["count"])
        if not a["active"]:
            st.success("No active anomalies in this window.")
        for anom in a["active"]:
            sev = anom["severity"]
            colour = SEVERITY_COLOUR.get(sev, "#888")
            st.markdown(
                f"""
                <div style="border-left:6px solid {colour};
                            padding:12px 16px;margin:8px 0;
                            background:rgba(255,255,255,0.03);border-radius:4px">
                    <div style="color:{colour};font-weight:600">
                        {sev} · {anom['kind']}
                    </div>
                    <div style="margin-top:4px">{anom['message']}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            with st.expander("Details"):
                st.json(anom["details"])


# ---------------------------------------------------------------------------
# Live Feeds
# ---------------------------------------------------------------------------
with tabs[4]:
    from pathlib import Path
    
    st.subheader("Store Camera Feeds & Layout")
    video_dir = Path("/data/Store 1")
    
    if video_dir.exists():
        # Layout map
        layout_map = video_dir / "Store 1 - layout.png"
        if layout_map.exists():
            st.image(str(layout_map), caption="Store Camera Layout Map", use_container_width=True)
            st.divider()
            
        # 2x2 grid of cameras
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("### 📥 Entry Feed")
            entry_cam = video_dir / "CAM 3 - entry.mp4"
            if entry_cam.exists():
                st.video(str(entry_cam))
            else:
                st.info("Entry video feed not found.")
                
            st.markdown("### 💄 Makeup Zone")
            zone_cam_2 = video_dir / "CAM 2 - zone.mp4"
            if zone_cam_2.exists():
                st.video(str(zone_cam_2))
            else:
                st.info("Zone 2 video feed not found.")
                
        with c2:
            st.markdown("### 🧴 Skincare Zone")
            zone_cam_1 = video_dir / "CAM 1 - zone.mp4"
            if zone_cam_1.exists():
                st.video(str(zone_cam_1))
            else:
                st.info("Zone 1 video feed not found.")
                
            st.markdown("### 💳 Billing Queue")
            billing_cam = video_dir / "CAM 5 - billing.mp4"
            if billing_cam.exists():
                st.video(str(billing_cam))
            else:
                st.info("Billing video feed not found.")
    else:
        st.warning("Video folder `/data/Store 1` not found. Please ensure it is mounted into the dashboard container.")


# ---------------------------------------------------------------------------
# Raw
# ---------------------------------------------------------------------------
with tabs[5]:
    st.subheader("/health")
    st.json(health or {})
    st.subheader("Endpoints")
    st.code(
        f"GET {API_BASE}/stores/{store_id}/metrics?on={on_date}\n"
        f"GET {API_BASE}/stores/{store_id}/funnel?on={on_date}\n"
        f"GET {API_BASE}/stores/{store_id}/heatmap?on={on_date}\n"
        f"GET {API_BASE}/stores/{store_id}/anomalies?on={on_date}\n"
        f"POST {API_BASE}/events/ingest\n"
        f"POST {API_BASE}/admin/load-pos",
        language="text",
    )
    st.caption(f"Loaded at {datetime.now(timezone.utc).isoformat()}")

