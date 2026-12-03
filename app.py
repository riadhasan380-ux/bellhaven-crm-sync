"""Review app: a reviewer approves or rejects each proposed CRM change.

Run with:  streamlit run app.py
Nothing is written to the CRM unless the reviewer clicks "Approve & apply" on a proposal.
"""

from __future__ import annotations

import os

import pandas as pd
import streamlit as st

from bellhaven_sync import executor, pipeline
from bellhaven_sync.config import load_settings
from bellhaven_sync.crm_client import CRMClient
from bellhaven_sync.models import KIND_LABELS
from bellhaven_sync.store import Store

st.set_page_config(page_title="Bellhaven CRM Sync · Review", page_icon="🏥", layout="wide")

KIND_ORDER = ["chow_new", "chow_link", "reparent", "duplicate", "update", "create", "not_listed", "manual_review"]
CONF_ICON = {"High": "🟢", "Medium": "🟡", "Low": "🔴"}
CLASS_LABELS = {
    "confident_match": "Confident match",
    "match_needs_fix": "Match needs a fix",
    "no_crm_account": "No CRM account yet",
    "crm_account_not_on_website": "CRM account not on website",
}


@st.cache_resource
def resources():
    settings = load_settings()
    pipeline.setup_logging(settings)
    store = Store(settings.db_path)
    writer = CRMClient(settings.api_base, settings.api_token, read_only=False)
    return settings, store, writer


try:
    settings, store, writer = resources()
except SystemExit as exc:  # missing token
    st.error(str(exc))
    st.stop()


def crm_link(account_id: str, label: str | None = None) -> str:
    return f"[{label or account_id}]({settings.crm_browser_url(account_id)})"


def as_text(v) -> str:
    return "" if v is None else str(v)


# ----------------------------------------------------------------------------- actions
def approve(pid: int, reviewer: str, comment: str) -> None:
    store.record_decision(pid, "approved", reviewer, comment)
    result = executor.execute(store, writer, pid)
    st.session_state["flash"] = (pid, result)


def reject(pid: int, reviewer: str, comment: str) -> None:
    store.record_decision(pid, "rejected", reviewer, comment)
    st.session_state["flash"] = (pid, {"ok": True, "rejected": True, "steps": []})


# ----------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("Bellhaven → CRM sync")
    reviewer = st.text_input("Reviewer name", value=os.getenv("REVIEWER_NAME", ""), placeholder="Your name")
    st.caption("Recorded with every decision.")
    if st.button("🔄 Run pipeline now (read-only)", width="stretch"):
        with st.spinner("Scraping website and comparing with CRM…"):
            try:
                summary = pipeline.run(settings, store)
                st.success(f"Run {summary['run_id']}: {summary['proposals_new']} new, "
                           f"{summary['proposals_refreshed']} still pending, "
                           f"{summary['already_decided']} already decided")
            except Exception as exc:  # noqa: BLE001
                st.error(f"Run failed, nothing was queued: {exc}")
    st.divider()
    kind_filter = st.multiselect("Proposal types", KIND_ORDER, default=KIND_ORDER,
                                 format_func=lambda k: KIND_LABELS.get(k, k))
    conf_filter = st.multiselect("Confidence", ["High", "Medium", "Low"], default=["High", "Medium", "Low"])
    st.divider()
    st.markdown(f"[Open CRM browser ↗]({settings.crm_browser_url()})")
    last = store.last_run()
    if last:
        st.caption(f"Last successful run #{last['id']} · {last['finished_at']} UTC")

# ----------------------------------------------------------------------------- header + metrics
st.title("CRM ownership review queue")
st.caption("Each card is one proposed change, with its evidence. **Nothing is written to the CRM until you "
           "click Approve & apply.** Rejected items won't be proposed again unless the underlying data changes.")

counts = store.counts()
last = store.last_run()
summary = last["summary"] if last else {}
m = st.columns(6)
m[0].metric("Website locations", summary.get("website_locations", "—"))
m[1].metric("CRM accounts read", summary.get("crm_accounts", "—"))
m[2].metric("Pending review", counts.get("pending", 0))
m[3].metric("Approved & applied", counts.get("applied", 0))
m[4].metric("Rejected", counts.get("rejected", 0))
m[5].metric("Failed", counts.get("failed", 0))

if not last:
    st.info("No pipeline run yet. Click **Run pipeline now** in the sidebar (or run "
            "`python -m bellhaven_sync run`).")

# Result of the last click
flash = st.session_state.pop("flash", None)
if flash:
    pid, result = flash
    title = store.get_proposal(pid)["title"]
    if result.get("rejected"):
        st.info(f"Rejected #{pid}: {title}. No CRM change was made.")
    elif result["ok"]:
        ids = sorted({s.get("account_id") for s in result["steps"] if s.get("account_id")})
        st.success(f"Applied #{pid}: {title}  \nVerify in CRM: " + " · ".join(crm_link(i) for i in ids))
        with st.expander("API results"):
            st.json(result)
    else:
        st.error(f"#{pid} failed: {result.get('error')}  \nNothing after the failing step was attempted; "
                 f"use Retry once the cause is fixed (finished steps are not repeated).")
        with st.expander("Details"):
            st.json(result)

tab_queue, tab_recon, tab_history, tab_runs = st.tabs(
    [f"Review queue ({counts.get('pending', 0) + counts.get('failed', 0)})", "Reconciliation",
     "Decision history", "Runs & log"])

# ----------------------------------------------------------------------------- queue
with tab_queue:
    items = [p for p in store.list_proposals(("pending", "failed"))
             if p["kind"] in kind_filter and p["confidence"] in conf_filter]
    items.sort(key=lambda p: (KIND_ORDER.index(p["kind"]) if p["kind"] in KIND_ORDER else 99, p["id"]))
    if not items:
        st.success("Queue is empty. Every proposal has been decided.")
    current_kind = None
    for p in items:
        payload = p["payload"]
        if p["kind"] != current_kind:
            current_kind = p["kind"]
            n = sum(1 for x in items if x["kind"] == current_kind)
            st.subheader(f"{KIND_LABELS.get(current_kind, current_kind)} ({n})")
        with st.container(border=True):
            head, conf = st.columns([6, 1])
            head.markdown(f"**#{p['id']} · {payload['title']}**")
            conf.markdown(f"{CONF_ICON.get(p['confidence'], '')} **{p['confidence']}** confidence")
            if p["status"] == "failed":
                errs = [e for e in store.executions(p["id"]) if e["action"] == "error"]
                st.error("Last attempt failed: " + (errs[-1]["detail"].get("error", "") if errs else "unknown"))
            st.markdown(payload["recommendation"])
            for w in payload.get("warnings", []):
                st.warning(w)
            st.markdown("**Proposed change** (current CRM value → proposed value)")
            df = pd.DataFrame(payload["changes"])
            if not df.empty:
                df = df.astype(str).rename(columns={"account": "Account", "field": "Field",
                                                    "current": "Current CRM value", "proposed": "Proposed value"})
                st.dataframe(df, hide_index=True, width="stretch")
            links = " · ".join(crm_link(a) for a in payload.get("account_ids", []))
            if links:
                st.caption("Open in CRM browser: " + links)
            # Evidence opens automatically for anything that is not High confidence.
            with st.expander(f"Evidence ({len(payload['evidence'])} items)", expanded=p["confidence"] != "High"):
                for e in payload["evidence"]:
                    st.markdown(f"- {e}")
            with st.expander("Raw website / CRM records"):
                if payload.get("location"):
                    st.markdown("Website listing")
                    st.json(payload["location"], expanded=False)
                if payload.get("crm_records"):
                    st.markdown("CRM record(s) at proposal time")
                    st.dataframe(pd.DataFrame(payload["crm_records"]).astype(str), hide_index=True)
            comment = st.text_input("Reviewer note (optional)", key=f"note-{p['id']}")
            b1, b2, _ = st.columns([1, 1, 3])
            label = "🔁 Retry" if p["status"] == "failed" else "✅ Approve & apply"
            if b1.button(label, key=f"ok-{p['id']}", type="primary", disabled=not reviewer.strip(),
                         help=None if reviewer.strip() else "Enter your name in the sidebar first"):
                with st.spinner("Writing to CRM and verifying…"):
                    approve(p["id"], reviewer.strip(), comment)
                st.rerun()
            if b2.button("✖ Reject", key=f"no-{p['id']}", disabled=not reviewer.strip()):
                reject(p["id"], reviewer.strip(), comment)
                st.rerun()

# ----------------------------------------------------------------------------- reconciliation
with tab_recon:
    if not last:
        st.info("Run the pipeline to see the reconciliation.")
    else:
        st.markdown(f"Website: **{summary.get('website_locations')}** locations parsed "
                    f"(homepage claims {summary.get('website_claimed_total')}, directory lists "
                    f"{summary.get('website_directory_count')}). Scrape complete: "
                    f"**{'yes' if summary.get('scrape_complete') else 'NO'}**.")
        for w in summary.get("scrape_warnings", []):
            st.caption(f"⚠️ {w}")
        cls = summary.get("classification", {})
        cols = st.columns(4)
        for col, key in zip(cols, CLASS_LABELS):
            col.metric(CLASS_LABELS[key], cls.get(key, 0))
        rows = pd.DataFrame(summary.get("location_rows", []) + summary.get("account_rows", []))
        if not rows.empty:
            rows["classification"] = rows["classification"].map(CLASS_LABELS).fillna(rows["classification"])
            rows = rows[["website_name", "crm_name", "account_id", "city", "state", "classification",
                         "confidence", "matched_via", "detail"]].rename(columns={
                "website_name": "Website location", "crm_name": "CRM account", "account_id": "Account id",
                "city": "City", "state": "State", "classification": "Classification", "confidence": "Confidence",
                "matched_via": "Matched via", "detail": "Outcome"})
            st.dataframe(rows, hide_index=True, width="stretch")

# ----------------------------------------------------------------------------- history
with tab_history:
    hist = store.decision_history()
    if not hist:
        st.info("No decisions yet.")
    else:
        st.dataframe(pd.DataFrame(hist)[["decided_at", "decision", "reviewer", "proposal_id", "kind", "title",
                                         "current_status", "comment"]], hide_index=True, width="stretch")
    st.markdown("**API execution journal**")
    ex = store.executions()
    if ex:
        st.dataframe(pd.DataFrame([{"at": e["at"], "proposal": e["proposal_id"], "step": e["step"],
                                    "action": e["action"], "ok": bool(e["ok"]),
                                    "account": e["detail"].get("account_id", ""),
                                    "result": e["detail"].get("result") or e["detail"].get("error", "")}
                                   for e in ex]), hide_index=True, width="stretch")
    else:
        st.caption("No CRM writes yet.")

# ----------------------------------------------------------------------------- runs
with tab_runs:
    runs = store.list_runs()
    if runs:
        st.dataframe(pd.DataFrame(runs), hide_index=True, width="stretch")
    log_path = settings.log_dir / "sync.log"
    if log_path.exists():
        st.markdown("**Recent log lines**")
        st.code("".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines(True)[-40:]) or "(empty)")
