from bellhaven_sync.matcher import billing_path, match
from conftest import NEWCO, OLDCO, TARGET, acct, loc, parents

PARENT = "Acme Senior Living"


def run(locations, accounts, contacts=(), complete=True):
    return match(locations, parents() + accounts, list(contacts), PARENT, scrape_complete=complete)


def kinds(result):
    return sorted(p.kind for p in result.proposals)


def test_exact_match_produces_no_proposal():
    r = run([loc("a", "Acme of Alpha", "100 Main St", "Alpha", "OH", "44001")],
            [acct("A1", "Acme of Alpha", "100 Main Street", "Alpha", "OH", "44001")])
    assert r.proposals == []
    assert r.location_rows[0]["classification"] == "confident_match"


def test_outdated_name_is_renamed_and_address_variants_do_not_trigger_changes():
    r = run([loc("a", "Acme of Alpha", "199 Barks Rd W", "Alpha", "OH", "44001")],
            [acct("A1", "Sunny Acres", "199 Barks Road West", "Alpha", "OH", "44001")])
    (p,) = r.proposals
    assert p.kind == "update" and p.ops[0]["set"] == {"name": "Acme of Alpha"}


def test_zip_typo_still_matches_on_street_and_city():
    r = run([loc("a", "Acme of Alpha", "2222 Gallia St", "Alpha", "OH", "45662")],
            [acct("A1", "Acme of Alpha", "2222 Gallia St", "Alpha", "OH", "45626")])
    (p,) = r.proposals
    assert p.ops[0]["set"] == {"billing_zip": "45662"}


def test_reparent_directly_when_revenue_but_no_ar():
    r = run([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
            [acct("A1", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001", parent=OLDCO, rev=47000, ar=0)])
    (p,) = r.proposals
    assert p.kind == "reparent" and p.ops[0]["set"]["parent_id"] == TARGET


def test_reparent_directly_when_ar_but_no_revenue():
    r = run([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
            [acct("A1", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001", parent=OLDCO, rev=0, ar=500)])
    assert kinds(r) == ["reparent"]


def test_chow_when_revenue_and_ar_leaves_old_account_untouched():
    r = run([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
            [acct("A1", "Old Name", "1 A St", "Alpha", "OH", "44001", parent=OLDCO, rev=51250, ar=3800)])
    (p,) = r.proposals
    assert p.kind == "chow_new"
    create, link = p.ops
    assert create["type"] == "create" and create["fields"]["parent_id"] == TARGET
    assert create["fields"]["name"] == "Acme of Alpha"
    # the old account only gets chow_current_account; no parent, name or status change
    assert link == {"type": "update", "account_id": "A1", "set": {"chow_current_account": {"$ref": "new_account"}},
                    "expect": {"chow_current_account": ""}}


def test_missing_billing_values_go_to_manual_review():
    assert billing_path({"lifetime_revenue": None, "outstanding_ar": 10}) == "unknown"
    assert billing_path({"lifetime_revenue": "abc", "outstanding_ar": 10}) == "unknown"
    r = run([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
            [acct("A1", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001", parent=OLDCO, rev=None, ar=5)])
    (p,) = r.proposals
    assert p.kind == "manual_review" and p.ops[0]["set"] == {"status": "Needs Review"}


def test_same_name_in_another_state_is_not_a_match():
    r = run([loc("m", "Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236")],
            [acct("J1", "Amberly Manor", "918 S Nevada Ave", "Colorado Springs", "CO", "80903", parent=NEWCO)])
    (p,) = r.proposals
    assert p.kind == "create" and p.confidence == "Medium"
    assert any("Not matched: Amberly Manor" in e for e in p.evidence)


def test_similar_name_same_city_without_address_or_contact_evidence_is_not_matched():
    r = run([loc("u", "Acme at Union Square", "118 Union Square Dr", "New Albany", "OH", "43054",
                 admin="Phil Holloway", phone="(330) 519-9639")],
            [acct("J2", "Union Square Senior Living", "240 Market St", "New Albany", "OH", "43054",
                  parent=NEWCO, phone="(260) 782-4620")],
            contacts=[{"account_id": "J2", "name": "Dale Croft", "title": "Administrator", "is_active": True}])
    assert kinds(r) == ["create"]


def test_po_box_account_matched_by_name_phone_and_administrator():
    r = run([loc("t", "Acme of Ashtabula", "3156 W Prospect Rd", "Ashtabula", "OH", "44004",
                 admin="Ned Green", phone="(260) 440-4975")],
            [acct("A1", "Acme of Ashtabula", "PO Box 517", "Ashtabula", "OH", "44004", phone="(260) 440-4975")],
            contacts=[{"account_id": "A1", "name": "Ned Green", "title": "Administrator", "is_active": True}])
    (p,) = r.proposals
    assert p.kind == "update" and p.ops[0]["set"] == {"billing_street": "3156 W Prospect Rd"}
    assert p.confidence == "High" and any("PO Box" in w for w in p.warnings)


def test_duplicates_keep_the_account_whose_administrator_matches():
    contacts = [{"account_id": "B1", "name": "Gloria Lambert", "title": "Administrator", "is_active": True}]
    r = run([loc("o", "Acme of Owosso", "1120 W Main St", "Owosso", "MI", "48867", admin="Gloria Lambert")],
            [acct("B2", "Acme of Owosso", "1120 West Main Street", "Owosso", "MI", "48867"),
             acct("B1", "Acme of Owosso", "1120 W Main St", "Owosso", "MI", "48867")], contacts)
    (p,) = r.proposals
    assert p.kind == "duplicate"
    assert p.ops[0]["account_id"] == "B2"
    assert p.ops[0]["set"] == {"status": "Inactive", "duplicate_of_account": "B1"}
    assert any("administrator contact matches" in e for e in p.evidence)


def test_cluster_across_parents_survivor_is_the_one_already_under_target():
    r = run([loc("m", "Acme Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")],
            [acct("C1", "OldCo of Monroe", "750 Stewart Road", "Monroe", "MI", "48162", parent=OLDCO),
             acct("C2", "Acme Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")])
    (p,) = r.proposals
    assert p.kind == "duplicate" and p.ops[0]["account_id"] == "C1"
    assert p.ops[0]["set"]["duplicate_of_account"] == "C2"


def test_cluster_with_no_target_account_reparents_survivor_and_retires_others():
    r = run([loc("k", "Acme of Kettering", "3313 Wilmington Pike", "Kettering", "OH", "45429")],
            [acct("K2", "Kettering Care", "3313 Wilmington Pike", "Kettering", "OH", "45429", parent=OLDCO),
             acct("K1", "Kettering Campus", "3313 Wilmington Pk", "Kettering", "OH", "45429", parent=NEWCO),
             acct("K3", "Kettering Nursing", "3313 Wilmington Pike", "Kettering", "OH", "45429", parent="")])
    assert kinds(r) == ["duplicate", "duplicate", "reparent"]
    survivor = next(p for p in r.proposals if p.kind == "reparent").ops[0]["account_id"]
    for p in r.proposals:
        if p.kind == "duplicate":
            assert p.ops[0]["set"]["duplicate_of_account"] == survivor
            assert any(e.startswith("Survivor rule") for e in p.evidence)


def test_parent_owned_account_missing_from_website_is_flagged_not_deactivated():
    r = run([], [acct("Z1", "Acme of Coldwater", "90 N Michigan Ave", "Coldwater", "MI", "49036")])
    (p,) = r.proposals
    assert p.kind == "not_listed" and p.ops[0]["set"] == {"status": "Needs Review"}
    assert "parent_id" not in p.ops[0]["set"]


def test_sold_facility_with_billing_is_chow_linked_to_existing_new_owner_account():
    r = run([], [acct("S1", "Acme of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", rev=130000, ar=5200),
                 acct("S2", "NewOwner of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", parent=NEWCO)])
    (p,) = r.proposals
    assert p.kind == "chow_link"
    assert p.ops == [{"type": "update", "account_id": "S1", "set": {"chow_current_account": "S2"},
                      "expect": {"chow_current_account": ""}}]


def test_not_listed_check_is_skipped_when_scrape_is_incomplete():
    r = run([], [acct("Z1", "Acme of Coldwater", "90 N Michigan Ave", "Coldwater", "MI", "49036")], complete=False)
    assert r.proposals == [] and r.warnings


def test_already_resolved_accounts_are_ignored_so_reruns_converge():
    r = run([loc("a", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001")],
            [acct("NEW", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001"),
             acct("OLD", "Acme of Alpha", "1 A St", "Alpha", "OH", "44001", parent=OLDCO, rev=9, ar=9,
                  chow_current_account="NEW"),
             acct("DUP", "Acme Alpha", "1 A St", "Alpha", "OH", "44001", status="Inactive",
                  duplicate_of_account="NEW"),
             acct("FLAG", "Acme of Gone", "9 Z St", "Zed", "OH", "44009", status="Needs Review")])
    assert r.proposals == []
