# app.py
import os
import pandas as pd
import streamlit as st

from ebay_moto_core import (
    POPULAR_BIKES, COMPONENTS, value_components,
    apply_calibration, format_bike_key
)

st.set_page_config(page_title="Moto Sums – eBay Parts Valuator", layout="wide")

st.title("🏍️ Moto Sums — Component Valuation from eBay Browse")

with st.sidebar:
    st.header("eBay API")
    st.write("Set environment variables before running:")
    st.code('''export EBAY_CLIENT_ID="your-id"
export EBAY_CLIENT_SECRET="your-secret"
export EBAY_MARKETPLACE="EBAY_US"
export EBAY_BUYER_ZIP="94105"  # optional''', language="bash")
    st.divider()
    st.caption("Tip: Use your own ZIP to improve shipping estimates in totals.")

# -------- Bike Picker --------
st.subheader("1) Pick a bike")
colA, colB, colC, colD = st.columns([1,1,1,1])

with colA:
    preset = st.selectbox("Popular bikes", ["(choose)"] + [f"{m} {mdl}" for m, mdl in POPULAR_BIKES])
with colB:
    year = st.number_input("Year", min_value=1990, max_value=2026, value=2017, step=1)
with colC:
    make = st.text_input("Make", value="Yamaha")
with colD:
    model = st.text_input("Model", value="YZF-R6")

if preset != "(choose)":
    pm, pmd = preset.split(" ", 1)
    # Some Harley models have a space in Make; basic heuristic:
    if pm == "Harley-Davidson":
        make, model = "Harley-Davidson", pmd
    else:
        make, model = pm, pmd

# -------- Components & Options --------
st.subheader("2) Components & options")

all_components = list(COMPONENTS.keys())
default_components = [
    "engine_assembly","transmission_clutch","frame_subframe_swingarm",
    "front_end_forks_triples","rear_shock","wheels_hubs","brakes_core",
    "exhaust_system","fuel_system","electrical_major","body_panels_fairings",
    "instruments_cluster","seat_seat_cowl","lighting"
]
selected = st.multiselect("Which components to value?",
                          options=all_components,
                          default=[c for c in default_components if c in all_components])

col1, col2, col3, col4 = st.columns(4)
with col1:
    used_only = st.checkbox("Used only", value=True)
with col2:
    per_kw_pages = st.slider("Pages per keyword (x 200)", 1, 3, 1, help="Each page ~200 items; more pages = more coverage & API calls.")
with col3:
    sort = st.selectbox("Sort", options=["newlyListed","-price","price","endingSoonest"], index=0)
with col4:
    exclude_service = st.checkbox("Hide service parts (seals/pads/filters)", value=True)

st.caption("We query each component with multiple **include** keywords and minus out the **exclude** terms (and optional service parts).")

# -------- Calibration (optional) --------
with st.expander("Calibration (optional, per-component factors)"):
    st.caption("If you know your median sold ÷ median active ratios, add them here (e.g., engine 0.9, exhaust 0.85).")
    calib = {}
    for c in selected:
        calib[c] = st.number_input(f"{c} factor", min_value=0.1, max_value=1.2, value=1.0, step=0.05, key=f"cal_{c}")

# -------- Run --------
if st.button("Run valuation", type="primary"):
    # Browse 'conditions' filter only accepts NEW, USED, UNSPECIFIED.
    # If "Used only" is checked, filter by USED; otherwise send no conditions filter.
    conditions = ("USED",) if used_only else None


    with st.spinner("Fetching eBay data and computing stats…"):
        sop, results = value_components(
            year=int(year), make=make.strip(), model=model.strip(),
            components=selected, conditions=conditions, per_kw_pages=int(per_kw_pages),
            exclude_service_parts=exclude_service, sort=sort
        )
        if any(v != 1.0 for v in calib.values()):
            sop, results = apply_calibration(results, calib)

    # -------- Summary KPIs --------
    st.subheader("3) Sum‑of‑parts & key stats")
    kpi_cols = st.columns(4)
    kpi_cols[0].metric("Sum‑of‑parts (medians)", f"${sop:,.0f}")
    total_listings = sum((res["stats"].get("count") or 0) for res in results.values())
    kpi_cols[1].metric("Listings analyzed", f"{total_listings:,}")
    med_age_vals = [res["stats"].get("median_listing_age_days") for res in results.values() if res["stats"].get("median_listing_age_days") is not None]
    overall_age = round(sum(med_age_vals)/len(med_age_vals),1) if med_age_vals else None
    if overall_age is not None:
        kpi_cols[2].metric("Median listing age (days)", f"{overall_age}")
    kpi_cols[3].metric("Components", f"{len(results)}")

    # -------- Per‑component table --------
    rows = []
    for comp, res in results.items():
        s = res["stats"]
        rows.append({
            "component": comp,
            "count": s.get("count", 0),
            "min": s.get("min"),
            "p25": s.get("p25"),
            "median": s.get("median_calibrated", s.get("median")),
            "p75": s.get("p75"),
            "max": s.get("max"),
            "median_listing_age_d": s.get("median_listing_age_days"),
            "used_new_mix": s.get("condition_mix", {}),
        })
    df_summary = pd.DataFrame(rows).sort_values("median", ascending=False, na_position="last")
    st.dataframe(df_summary, use_container_width=True)

    # -------- Details per component --------
    st.subheader("4) Drill‑downs")
    for comp, res in results.items():
        s = res["stats"]
        with st.expander(f"{comp} — n={s.get('count',0)}  median=${(s.get('median_calibrated', s.get('median')) or 0):,.0f}"):
            # Seller hotspots
            left, right = st.columns([1, 2])
            with left:
                st.markdown("**Seller hotspots (state)**")
                st.json(s.get("seller_state_top10", {}))
                st.markdown("**Seller hotspots (city)**")
                st.json(s.get("seller_city_top10", {}))
            with right:
                df = res["df"].copy()
                if not df.empty:
                    # light view
                    show_cols = ["title","total_price","condition","seller","seller_city","seller_state","itemCreationDate","url"]
                    st.dataframe(df[show_cols].sort_values("total_price", ascending=False), use_container_width=True)
                    csv = df.to_csv(index=False).encode("utf-8")
                    st.download_button("Download CSV", csv, file_name=f"{comp}.csv", mime="text/csv")

    # -------- Footer context --------
    st.caption(f"Bike: {format_bike_key(int(year), make, model)} • Marketplace: {os.getenv('EBAY_MARKETPLACE','EBAY_US')}")
else:
    st.info("Set your Year / Make / Model and click **Run valuation**.")

# -------- Helper: show component keyword policy --------
with st.expander("What do we include/exclude for each component?"):
    rows = []
    for k, v in COMPONENTS.items():
        rows.append({
            "component": k,
            "include_keywords": ", ".join(v["include"]),
            "exclude_keywords": ", ".join(v.get("exclude", [])),
            "service_exclude": ", ".join(v.get("service_exclude", [])),
        })
    st.dataframe(pd.DataFrame(rows))
