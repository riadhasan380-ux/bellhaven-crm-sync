"""Headless UI test of the review app against the in-memory FakeCRM (no network)."""

from pathlib import Path

import streamlit as st
from streamlit.testing.v1 import AppTest

import bellhaven_sync.crm_client as crm_client
from bellhaven_sync.fake_crm import FakeCRM
from bellhaven_sync.matcher import match
from bellhaven_sync.store import Store
from conftest import OLDCO, acct, loc, parents

APP = str(Path(__file__).resolve().parents[1] / "app.py")


def test_approve_writes_and_reject_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("CRM_API_TOKEN", "fake-token")
    monkeypatch.setenv("SYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REVIEWER_NAME", "Test Reviewer")
    accounts = parents() + [acct("A1", "Old Alpha", "1 A St", "Alpha", "OH", "44001"),
                            acct("B1", "Acme of Beta", "2 B St", "Beta", "OH", "44002", parent=OLDCO)]
    crm = FakeCRM(accounts)
    monkeypatch.setattr(crm_client, "CRMClient", lambda *a, **k: crm)

    store = Store(tmp_path / "state.db")
    run_id = store.start_run()
    result = match([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001"),
                    loc("b", "Acme of Beta", "2 B St", "Beta", "OH", "44002")], accounts, [], "Acme Senior Living")
    store.upsert_proposals(run_id, result.proposals)
    store.finish_run(run_id, "ok", {"website_locations": 2, "crm_accounts": len(accounts)})
    ids = {p["kind"]: p["id"] for p in store.list_proposals(("pending",))}
    assert set(ids) == {"update", "reparent"}

    st.cache_resource.clear()
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert any("Review queue (2)" in t.label for t in at.tabs)

    at.button(key=f"no-{ids['reparent']}").click().run()  # reject: no write
    assert crm.accounts["B1"]["parent_id"] == OLDCO
    assert not any(c[0] == "update_account" for c in crm.calls)

    at.button(key=f"ok-{ids['update']}").click().run()  # approve: write + verify
    assert not at.exception
    assert crm.accounts["A1"]["name"] == "Acme of Alpha"
    assert any("Applied" in s.value for s in at.success)

    fresh = Store(tmp_path / "state.db")
    assert fresh.counts() == {"applied": 1, "rejected": 1}
    assert {h["reviewer"] for h in fresh.decision_history()} == {"Test Reviewer"}
