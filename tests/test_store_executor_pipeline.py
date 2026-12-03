import pytest

from bellhaven_sync import executor, pipeline
from bellhaven_sync.crm_client import CRMError, ReadOnlyViolation
from bellhaven_sync.fake_crm import FakeCRM
from bellhaven_sync.matcher import match
from bellhaven_sync.store import Store
from conftest import OLDCO, SITE, TARGET, FakeSession, acct, build_site, loc, parents

PARENT = "Acme Senior Living"


def queue(store, locations, accounts, contacts=()):
    result = match(locations, accounts, list(contacts), PARENT)
    run_id = store.start_run()
    return store.upsert_proposals(run_id, result.proposals)


def only_pending(store):
    (p,) = store.list_proposals(("pending",))
    return p


# ----------------------------------------------------------------------------- store
def test_rerun_refreshes_pending_instead_of_duplicating():
    store = Store(":memory:")
    accounts = parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")]
    locations = [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")]
    assert queue(store, locations, accounts)["proposals_new"] == 1
    stats = queue(store, locations, accounts)
    assert stats["proposals_new"] == 0 and stats["proposals_refreshed"] == 1
    assert len(store.list_proposals()) == 1


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_decided_proposals_never_come_back_unchanged(decision):
    store = Store(":memory:")
    accounts = parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")]
    locations = [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")]
    queue(store, locations, accounts)
    store.record_decision(only_pending(store)["id"], decision, "tester")
    stats = queue(store, locations, accounts)
    assert stats["already_decided"] == 1 and stats["proposals_new"] == 0
    assert store.list_proposals(("pending",)) == []


def test_changed_target_value_is_a_new_proposal_and_old_pending_goes_stale():
    store = Store(":memory:")
    accounts = parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")]
    queue(store, [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")], accounts)
    stats = queue(store, [loc("a", "Acme Alpha Commons", "1 A St", "Alpha", "OH", "44001")], accounts)
    assert stats["proposals_new"] == 1 and stats["marked_stale"] == 1


def test_cannot_decide_twice():
    store = Store(":memory:")
    queue(store, [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
          parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")])
    pid = only_pending(store)["id"]
    store.record_decision(pid, "rejected", "tester")
    with pytest.raises(ValueError):
        store.record_decision(pid, "approved", "tester")


# ----------------------------------------------------------------------------- executor
def test_only_approved_proposals_execute_and_update_is_verified():
    accounts = parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")]
    crm, store = FakeCRM(accounts), Store(":memory:")
    queue(store, [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")], accounts)
    pid = only_pending(store)["id"]
    with pytest.raises(executor.ExecutionFailed):
        executor.execute(store, crm, pid)  # still pending -> refused
    assert not any(c[0] == "update_account" for c in crm.calls)
    store.record_decision(pid, "approved", "tester")
    res = executor.execute(store, crm, pid, today="2026-12-02")
    assert res["ok"]
    a = crm.accounts["A1"]
    assert a["name"] == "Acme of Alpha"
    assert a["note"].startswith("[2026-12-02 bellhaven-sync] Renamed from 'Old'")
    assert store.get_proposal(pid)["status"] == "applied"


def test_chow_creates_new_account_links_old_and_preserves_billing():
    old = acct("OLD", "Acme of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883", parent=OLDCO,
               rev=84000, ar=12400, care="Skilled Nursing")
    crm, store = FakeCRM(parents() + [old]), Store(":memory:")
    queue(store, [loc("t", "Acme of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883",
                      offerings=("Short-Term Rehabilitation & Nursing",))], crm.list_accounts())
    pid = only_pending(store)["id"]
    store.record_decision(pid, "approved", "tester")
    res = executor.execute(store, crm, pid)
    assert res["ok"], res
    new = [a for a in crm.accounts.values() if a["created_by_candidate"]]
    assert len(new) == 1 and new[0]["parent_id"] == TARGET and new[0]["care_type"] == "Skilled Nursing"
    o = crm.accounts["OLD"]
    assert o["chow_current_account"] == new[0]["account_id"]
    assert (o["parent_id"], o["lifetime_revenue"], o["outstanding_ar"], o["name"], o["status"], o["note"]) == \
           (OLDCO, 84000, 12400, "Acme of Tiffin", "Active", "")
    assert res["verification"]["preserved_parent"] == OLDCO


def _chow_setup():
    old = acct("OLD", "Acme of Marietta", "805 Colegate Dr", "Marietta", "OH", "45750", parent=OLDCO,
               rev=51250, ar=3800)
    crm, store = FakeCRM(parents() + [old]), Store(":memory:")
    queue(store, [loc("m", "Acme of Marietta", "805 Colegate Dr", "Marietta", "OH", "45750")], crm.list_accounts())
    pid = only_pending(store)["id"]
    store.record_decision(pid, "approved", "tester")
    return crm, store, pid


def _new_accounts_at_address(crm):
    return [a for a in crm.accounts.values() if a["parent_id"] == TARGET and a["billing_street"] == "805 Colegate Dr"]


def test_crash_after_server_created_account_does_not_create_a_second_one_on_retry():
    crm, store, pid = _chow_setup()
    crm.fail_once[("after_create", None)] = CRMError(504, "gateway timeout")  # server created it, client lost reply
    first = executor.execute(store, crm, pid)
    assert not first["ok"] and store.get_proposal(pid)["status"] == "failed"
    assert len(_new_accounts_at_address(crm)) == 1
    second = executor.execute(store, crm, pid)  # reviewer clicks "retry"
    assert second["ok"], second
    assert len(_new_accounts_at_address(crm)) == 1
    assert crm.accounts["OLD"]["chow_current_account"] == _new_accounts_at_address(crm)[0]["account_id"]
    assert any("reused" in s.get("result", "") for s in second["steps"])


def test_crash_between_create_and_link_resumes_without_recreating():
    crm, store, pid = _chow_setup()
    crm.fail_once[("update", "OLD")] = CRMError(503, "unavailable")
    first = executor.execute(store, crm, pid)
    assert not first["ok"]
    assert crm.accounts["OLD"]["chow_current_account"] == ""
    second = executor.execute(store, crm, pid)
    assert second["ok"], second
    assert len(_new_accounts_at_address(crm)) == 1
    assert second["steps"][0]["result"] == "already done"


def test_stale_proposal_is_not_applied_over_someone_elses_edit():
    accounts = parents() + [acct("A1", "Old", "1 A St", "Alpha", "OH", "44001")]
    crm, store = FakeCRM(accounts), Store(":memory:")
    queue(store, [loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")], accounts)
    pid = only_pending(store)["id"]
    store.record_decision(pid, "approved", "tester")
    crm.accounts["A1"]["name"] = "Renamed By A Sales Rep"
    res = executor.execute(store, crm, pid)
    assert not res["ok"] and res["error_type"] == "StaleProposal"
    assert crm.accounts["A1"]["name"] == "Renamed By A Sales Rep"


def test_read_only_client_cannot_write():
    crm = FakeCRM(parents(), read_only=True)
    with pytest.raises(ReadOnlyViolation):
        crm.update_account(TARGET, {"note": "x"})


# ----------------------------------------------------------------------------- end to end
def _site_accounts():
    return parents() + [
        acct("A1", "Acme Alpha (old name)", "100 Main St", "Alpha", "OH", "44001"),
        acct("B1", "Acme of Beta", "200 Oak Avenue", "Beta", "MI", "48001", parent=OLDCO, rev=10, ar=10,
             care="Skilled Nursing"),
        acct("D1", "Acme of Delta", "300 Pine Road West", "Delta", "PA", "16001", care="Memory Care"),
        acct("D2", "Delta copy", "300 Pine Rd W", "Delta", "PA", "16001", parent=OLDCO, care="Memory Care"),
        acct("Z1", "Acme of Zed", "9 Z St", "Zed", "OH", "44009"),
    ]


def test_pipeline_refuses_writable_client(settings):
    with pytest.raises(pipeline.PipelineAbort):
        pipeline.run(settings, Store(":memory:"), client=FakeCRM(_site_accounts()),
                     session=FakeSession(build_site()))


def test_end_to_end_daily_reruns_are_safe(settings):
    crm, store = FakeCRM(_site_accounts()), Store(":memory:")
    session = FakeSession(build_site())
    first = pipeline.run(settings, store, client=crm.view(read_only=True), session=session)
    pending = store.list_proposals(("pending",))
    assert sorted(p["kind"] for p in pending) == ["chow_new", "create", "duplicate", "not_listed", "update"]
    assert first["website_locations"] == 4 and first["scrape_complete"]

    reject = next(p for p in pending if p["kind"] == "not_listed")
    store.record_decision(reject["id"], "rejected", "tester", "Zed is being sold; leave for now")
    for p in pending:
        if p["id"] != reject["id"]:
            store.record_decision(p["id"], "approved", "tester")
            assert executor.execute(store, crm, p["id"])["ok"]

    second = pipeline.run(settings, store, client=crm.view(read_only=True), session=session)
    assert second["proposals_new"] == 0
    assert second["already_decided"] == 1  # the rejected one is recognised, not re-queued
    assert store.list_proposals(("pending",)) == []

    # Judged on CRM state alone, only the rejected item would still be proposed.
    fresh = pipeline.run(settings, Store(":memory:"), client=crm.view(read_only=True), session=session)
    assert fresh["proposals_generated"] == 1
    assert len([a for a in crm.accounts.values() if a["created_by_candidate"]]) == 2


def test_circuit_breaker_aborts_when_most_accounts_look_unlisted(settings):
    accounts = parents() + [acct(f"Z{i}", f"Acme {i}", f"{i} Z St", "Zed", "OH", "44009") for i in range(6)]
    store = Store(":memory:")
    with pytest.raises(pipeline.PipelineAbort, match="aborting"):
        pipeline.run(settings, store, client=FakeCRM(accounts, read_only=True), session=FakeSession(build_site()))
    assert store.list_proposals() == []
