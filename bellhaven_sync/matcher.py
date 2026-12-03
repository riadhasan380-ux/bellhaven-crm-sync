"""Match website locations to CRM accounts and turn every difference into a proposal.

Matching rules (in order):
1. Address match: same normalized street AND (same ZIP or same city/state). A physical
   address is the most reliable key; names change on rebrands, addresses don't.
2. Fallback only when no address match: same city/state AND either a near-identical name
   plus a matching phone/administrator, or a matching phone AND administrator.
   (Catches accounts with a PO Box or a typo in the street.)
A similar name on its own never creates a match. It is only shown as a "near miss" so
the reviewer can see what was considered and rejected.

Each matched cluster of CRM accounts has one survivor (Rule: active > already under the
right parent > has billing history > administrator matches > phone matches > more
contacts > closer name > lowest id). Other accounts in the cluster become duplicates.

The CHOW billing SOP is applied whenever an account would move to a different parent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import (CLASS_CONFIDENT, CLASS_NEEDS_FIX, CLASS_NEW, CLASS_NOT_LISTED, Proposal)
from .normalize import (city_key, is_po_box, name_similarity, person_key, phone_key, state_key,
                        street_key, zip5)
from .scraper import Location

ADMIN_TITLES = ("administrator", "executive director")
SYNC_TAG = "bellhaven-sync"


class MatchError(RuntimeError):
    pass


@dataclass
class Signals:
    street: bool
    zip: bool
    city_state: bool
    name_sim: float
    phone: bool
    admin: bool
    care_type: bool

    def describe(self) -> list[str]:
        mark = lambda ok: "✔" if ok else "✘"  # noqa: E731
        return [
            f"{mark(self.street)} Street address {'matches' if self.street else 'differs'}",
            f"{mark(self.zip)} ZIP {'matches' if self.zip else 'differs'}",
            f"{mark(self.city_state)} City/state {'match' if self.city_state else 'differ'}",
            f"{mark(self.name_sim >= 0.75)} Name similarity {self.name_sim:.2f}",
            f"{mark(self.phone)} Phone {'matches' if self.phone else 'differs'}",
            f"{mark(self.admin)} Administrator contact {'matches the website' if self.admin else 'does not match / none on file'}",
            f"{mark(self.care_type)} Care type {'consistent' if self.care_type else 'differs'}",
        ]


@dataclass
class MatchResult:
    proposals: list[Proposal]
    location_rows: list[dict]  # one row per website location with its classification
    account_rows: list[dict]  # parent-owned CRM accounts with no website location
    warnings: list[str] = field(default_factory=list)
    target_parent_id: str = ""

    @property
    def stats(self) -> dict:
        counts: dict[str, int] = {}
        for row in self.location_rows + self.account_rows:
            counts[row["classification"]] = counts.get(row["classification"], 0) + 1
        return counts


def billing_path(acct: dict) -> str:
    """Apply the CHOW SOP's test. 'chow' = revenue history AND AR > 0; 'direct' = re-parent ok."""
    try:
        rev = float(acct.get("lifetime_revenue"))
        ar = float(acct.get("outstanding_ar"))
    except (TypeError, ValueError):
        return "unknown"
    if math.isnan(rev) or math.isnan(ar) or rev < 0 or ar < 0:
        return "unknown"
    return "chow" if rev > 0 and ar > 0 else "direct"


def _num(v) -> float:
    try:
        f = float(v)
        return 0.0 if math.isnan(f) else f
    except (TypeError, ValueError):
        return 0.0


def _has_billing(a: dict) -> bool:
    return _num(a.get("lifetime_revenue")) > 0 or _num(a.get("outstanding_ar")) > 0


def _money(v) -> str:
    try:
        return f"${float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def _crm_line(a: dict, parent_names: dict) -> str:
    parent = parent_names.get(a.get("parent_id") or "", "no parent")
    return (f"CRM: {a['name']} ({a['account_id']}) — {a.get('billing_street')}, {a.get('billing_city')}, "
            f"{a.get('billing_state')} {a.get('billing_zip')} · {a.get('care_type')} · {a.get('status')} · "
            f"parent: {parent}")


def _web_line(loc: Location) -> str:
    return (f"Website: {loc.name} — {loc.address_line} · {', '.join(loc.care_offerings)} · "
            f"administrator {loc.administrator or 'n/a'} · [website listing]({loc.url})")


def _billing_line(a: dict) -> str:
    path = billing_path(a)
    rule = {
        "chow": "revenue history AND outstanding AR > 0 → SOP: preserve this account, create a new one (CHOW)",
        "direct": "no revenue history or no outstanding AR → SOP: re-parent this account directly",
        "unknown": "billing values missing/invalid → SOP cannot be evaluated; manual review",
    }[path]
    return (f"Billing: lifetime revenue {_money(a.get('lifetime_revenue'))}, outstanding AR "
            f"{_money(a.get('outstanding_ar'))} — {rule}")


class _Ctx:
    """Indexes shared by all matching steps."""

    def __init__(self, accounts: list[dict], contacts: list[dict], parent_account_name: str):
        referenced_parents = {a.get("parent_id") for a in accounts if a.get("parent_id")}
        self.parent_ids = {a["account_id"] for a in accounts
                           if a["account_id"] in referenced_parents or a["name"].endswith("(Parent Account)")}
        self.parent_names = {a["account_id"]: a["name"].replace(" (Parent Account)", "")
                             for a in accounts if a["account_id"] in self.parent_ids}
        wanted = parent_account_name.strip().lower()
        targets = [pid for pid, nm in self.parent_names.items() if nm.strip().lower() == wanted]
        if len(targets) != 1:
            raise MatchError(f"Expected exactly one parent account named '{parent_account_name}', found {len(targets)}")
        self.target = targets[0]
        self.target_name = self.parent_names[self.target]
        self.by_id = {a["account_id"]: a for a in accounts}
        facilities = [a for a in accounts if a["account_id"] not in self.parent_ids]
        # Accounts already resolved by an earlier decision are historical records:
        # a losing duplicate, or a billing-preserved pre-CHOW account. They are not
        # candidates for matching (this is what makes re-runs converge).
        self.resolved = [a for a in facilities if a.get("duplicate_of_account") or a.get("chow_current_account")]
        resolved_ids = {a["account_id"] for a in self.resolved}
        self.live = [a for a in facilities if a["account_id"] not in resolved_ids]
        self.admins: dict[str, set[str]] = {}
        self.contact_count: dict[str, int] = {}
        for c in contacts:
            if not c.get("is_active", True):
                continue
            aid = c.get("account_id")
            self.contact_count[aid] = self.contact_count.get(aid, 0) + 1
            if any(t in (c.get("title") or "").lower() for t in ADMIN_TITLES):
                self.admins.setdefault(aid, set()).add(person_key(c.get("name", "")))

    def signals(self, loc: Location, a: dict) -> Signals:
        sk = street_key(loc.street)
        return Signals(
            street=bool(sk) and sk == street_key(a.get("billing_street", "")),
            zip=bool(loc.zip) and zip5(a.get("billing_zip", "")) == loc.zip,
            city_state=city_key(a.get("billing_city", "")) == city_key(loc.city)
            and state_key(a.get("billing_state", "")) == state_key(loc.state),
            name_sim=name_similarity(loc.name, a.get("name", "")),
            phone=bool(phone_key(loc.phone)) and phone_key(loc.phone) == phone_key(a.get("phone", "")),
            admin=bool(loc.administrator) and person_key(loc.administrator) in self.admins.get(a["account_id"], set()),
            care_type=bool(loc.care_types) and a.get("care_type") in loc.care_types,
        )


def _confidence(sig: Signals, via: str) -> str:
    if via == "address":
        support = sum([sig.name_sim >= 0.75, sig.phone, sig.admin])
        return "High" if support >= 1 else "Medium"
    # fallback (name + contact) matches
    return "High" if (sig.phone and sig.admin) else "Medium"


def _note_for(kind: str, **kw) -> str:
    return {
        "rename": "Renamed from '{old}' to match the Bellhaven website.",
        "fix": "Updated {fields} to match the Bellhaven website listing.",
        "reparent": "Re-parented from {old_parent} to {new_parent}: listed on the Bellhaven website.",
        "duplicate": "Duplicate of {survivor_name} ({survivor_id}) at the same address; marked Inactive.",
        "not_listed": "No longer listed on the Bellhaven website and no other CRM account found at this "
                      "address. Needs review: confirm whether the facility closed or was sold, and to whom.",
        "created": "Created from the Bellhaven website listing ({url}).",
        "chow_created": "Created under the CHOW SOP. Prior-owner account {old_id} ({old_parent}) is kept "
                        "unchanged for billing (revenue {rev}, AR {ar}).",
        "manual": "Flagged for manual review: {reason}",
    }[kind].format(**kw)


def match(locations: list[Location], accounts: list[dict], contacts: list[dict],
          parent_account_name: str, scrape_complete: bool = True) -> MatchResult:
    ctx = _Ctx(accounts, contacts, parent_account_name)
    proposals: list[Proposal] = []
    location_rows: list[dict] = []
    account_rows: list[dict] = []
    warnings: list[str] = []
    claimed: dict[str, str] = {}  # account_id -> slug that claimed it

    for loc in sorted(locations, key=lambda x: x.slug):
        sigs = {a["account_id"]: ctx.signals(loc, a) for a in ctx.live}
        cluster = [a for a in ctx.live if sigs[a["account_id"]].street
                   and (sigs[a["account_id"]].zip or sigs[a["account_id"]].city_state)]
        via = "address"
        if not cluster:
            via = "name+contact"
            cluster = [a for a in ctx.live if sigs[a["account_id"]].city_state and (
                (sigs[a["account_id"]].name_sim >= 0.9 and (sigs[a["account_id"]].phone or sigs[a["account_id"]].admin))
                or (sigs[a["account_id"]].phone and sigs[a["account_id"]].admin))]

        clash = [a for a in cluster if a["account_id"] in claimed]
        if clash:
            ids = ", ".join(a["account_id"] for a in clash)
            proposals.append(_manual(ctx, loc, cluster, f"account(s) {ids} also match another website location"))
            location_rows.append(_row(loc, None, CLASS_NEEDS_FIX, "Low", "conflicting match → manual review"))
            continue
        for a in cluster:
            claimed[a["account_id"]] = loc.slug

        if not cluster:
            proposals.append(_create(ctx, loc, sigs))
            location_rows.append(_row(loc, None, CLASS_NEW, proposals[-1].confidence, "no CRM account"))
            continue

        # Survivor selection (stable sort: ties fall back to lowest account_id).
        ordered = sorted(cluster, key=lambda a: a["account_id"])
        ordered.sort(key=lambda a: _survivor_key(ctx, sigs, a), reverse=True)
        survivor, losers = ordered[0], ordered[1:]
        sig = sigs[survivor["account_id"]]
        conf = _confidence(sig, via)
        new_props = _survivor_proposals(ctx, loc, survivor, sig, conf, via, has_losers=bool(losers))
        if losers:
            rule = _survivor_reason(ctx, sigs, survivor, losers[0])
            for p in new_props:
                p.evidence.append(rule)
        survivor_goes_chow = any(p.kind == "chow_new" for p in new_props)
        for loser in losers:
            if survivor_goes_chow:
                new_props.append(_manual(ctx, loc, [loser],
                                         "duplicate of an account that is going through CHOW; choose the surviving record manually"))
            else:
                new_props.append(_duplicate_or_link(ctx, loc, loser, survivor, sigs[loser["account_id"]]))
                new_props[-1].evidence.append(_survivor_reason(ctx, sigs, survivor, loser))
        proposals.extend(new_props)
        cls = CLASS_NEEDS_FIX if new_props else CLASS_CONFIDENT
        detail = "; ".join(p.title for p in new_props) if new_props else "matches CRM exactly"
        location_rows.append(_row(loc, survivor, cls, conf, detail, via=via))

    # CRM accounts owned by the target parent that no website location claimed.
    for a in sorted(ctx.live, key=lambda x: x["name"]):
        if a.get("parent_id") != ctx.target or a["account_id"] in claimed:
            continue
        if a.get("status") == "Inactive":
            account_rows.append(_acct_row(a, "already Inactive — no action"))
            continue
        if a.get("status") == "Needs Review":
            account_rows.append(_acct_row(a, "already flagged Needs Review — no action"))
            continue
        if not scrape_complete:
            warnings.append(f"Skipped not-on-website check for {a['name']}: scrape was incomplete")
            account_rows.append(_acct_row(a, "not evaluated (incomplete scrape)"))
            continue
        prop = _not_listed(ctx, a)
        proposals.append(prop)
        account_rows.append(_acct_row(a, prop.title))

    return MatchResult(proposals=proposals, location_rows=location_rows, account_rows=account_rows,
                       warnings=warnings, target_parent_id=ctx.target)


# ---------------------------------------------------------------------------- builders

SURVIVOR_CRITERIA = ["is Active", "is already under the target parent", "has billing history",
                     "administrator contact matches the website", "phone matches the website",
                     "has more contacts", "has the closer name"]


def _survivor_key(ctx: _Ctx, sigs: dict, a: dict) -> tuple:
    s = sigs[a["account_id"]]
    return (a.get("status") == "Active", a.get("parent_id") == ctx.target, _has_billing(a),
            s.admin, s.phone, ctx.contact_count.get(a["account_id"], 0), s.name_sim)


def _survivor_reason(ctx: _Ctx, sigs: dict, survivor: dict, other: dict) -> str:
    ks, ko = _survivor_key(ctx, sigs, survivor), _survivor_key(ctx, sigs, other)
    decided = "tie on all criteria → lowest account id (deterministic)"
    for crit, a, b in zip(SURVIVOR_CRITERIA, ks, ko):
        if a != b:
            decided = f"survivor {crit}"
            break
    return (f"Survivor rule (active → already under {ctx.target_name} → billing history → administrator match → "
            f"phone match → contacts → name similarity → lowest id): '{survivor['name']}' "
            f"({survivor['account_id']}) kept over '{other['name']}' ({other['account_id']}) because: {decided}.")


def _row(loc: Location, acct: dict | None, cls: str, conf: str, detail: str, via: str = "") -> dict:
    return {"slug": loc.slug, "website_name": loc.name, "city": loc.city, "state": loc.state,
            "account_id": acct["account_id"] if acct else "", "crm_name": acct["name"] if acct else "",
            "classification": cls, "confidence": conf, "matched_via": via, "detail": detail}


def _acct_row(a: dict, detail: str) -> dict:
    return {"slug": "", "website_name": "", "city": a.get("billing_city"), "state": a.get("billing_state"),
            "account_id": a["account_id"], "crm_name": a["name"], "classification": CLASS_NOT_LISTED,
            "confidence": "", "matched_via": "", "detail": detail}


def _field_changes(a: dict, loc: Location) -> dict:
    ch: dict[str, str] = {}
    if (a.get("name") or "").strip() != loc.name.strip():
        ch["name"] = loc.name
    if street_key(a.get("billing_street", "")) != street_key(loc.street):
        ch["billing_street"] = loc.street
    if city_key(a.get("billing_city", "")) != city_key(loc.city):
        ch["billing_city"] = loc.city
    if state_key(a.get("billing_state", "")) != state_key(loc.state):
        ch["billing_state"] = loc.state
    if zip5(a.get("billing_zip", "")) != loc.zip:
        ch["billing_zip"] = loc.zip
    if loc.care_types and a.get("care_type") not in loc.care_types:
        ch["care_type"] = loc.primary_care_type
    if a.get("status") != "Active":
        ch["status"] = "Active"
    return ch


def _change_rows(a: dict, changes: dict) -> list[dict]:
    label = f"{a['name']} ({a['account_id']})"
    return [{"account": label, "field": f, "current": a.get(f, ""), "proposed": v} for f, v in changes.items()]


def _new_account_rows(ctx: _Ctx, fields: dict) -> list[dict]:
    rows = []
    for f, v in fields.items():
        shown = f"{ctx.target_name} ({v})" if f == "parent_id" else v
        rows.append({"account": "NEW account", "field": f, "current": "—", "proposed": shown})
    return rows


def _new_account_fields(ctx: _Ctx, loc: Location) -> dict:
    return {"name": loc.name, "parent_id": ctx.target, "billing_street": loc.street,
            "billing_city": loc.city, "billing_state": loc.state, "billing_zip": loc.zip,
            "care_type": loc.primary_care_type, "phone": loc.phone, "status": "Active"}


def _survivor_proposals(ctx: _Ctx, loc: Location, a: dict, sig: Signals, conf: str, via: str,
                        has_losers: bool) -> list[Proposal]:
    changes = _field_changes(a, loc)
    needs_reparent = a.get("parent_id") != ctx.target
    old_parent = ctx.parent_names.get(a.get("parent_id") or "", "no parent")
    evidence = [_web_line(loc), _crm_line(a, ctx.parent_names), f"Matched on: {via}"] + sig.describe()
    warnings: list[str] = []
    if is_po_box(a.get("billing_street", "")):
        warnings.append("CRM street is a PO Box. If billing mail really goes to this PO Box, reject the "
                        "street change and keep the PO Box.")
    if conf != "High":
        warnings.append("Medium confidence: the match rests on the physical address alone. Check the evidence before approving.")

    if not needs_reparent:
        if not changes:
            return []
        what = []
        if "name" in changes:
            what.append(f"rename '{a['name']}' → '{loc.name}'")
        other = [f for f in changes if f != "name"]
        if other:
            what.append("update " + ", ".join(other))
        note = (_note_for("rename", old=a["name"]) if list(changes) == ["name"]
                else _note_for("fix", fields=", ".join(changes)) + (f" Formerly '{a['name']}'." if "name" in changes else ""))
        return [Proposal(
            kind="update", title=f"{loc.name}: " + "; ".join(what), confidence=conf,
            recommendation=(f"The CRM account is already under {ctx.target_name} and is the same facility as "
                            f"the website listing, but its details are out of date. Update it to match the website."),
            account_ids=[a["account_id"]], changes=_change_rows(a, changes),
            ops=[{"type": "update", "account_id": a["account_id"], "set": changes,
                  "expect": {f: a.get(f, "") for f in changes}, "note": note}],
            evidence=evidence, warnings=warnings, location=loc.to_dict(), crm_records=[a])]

    path = billing_path(a)
    evidence.append(_billing_line(a))
    if path == "direct":
        set_fields = {"parent_id": ctx.target, **changes}
        rows = _change_rows(a, set_fields)
        for r in rows:
            if r["field"] == "parent_id":
                r["current"] = f"{old_parent} ({a.get('parent_id') or '—'})"
                r["proposed"] = f"{ctx.target_name} ({ctx.target})"
        note = _note_for("reparent", old_parent=old_parent, new_parent=ctx.target_name)
        if "name" in changes:
            note += f" Formerly '{a['name']}'."
        return [Proposal(
            kind="reparent", title=f"{loc.name}: re-parent from {old_parent} to {ctx.target_name}"
            + (f" and rename from '{a['name']}'" if "name" in changes else ""),
            confidence=conf,
            recommendation=(f"The website lists this facility as a Bellhaven community, but the CRM has it under "
                            f"{old_parent}. The billing SOP allows a direct re-parent (no revenue history or no "
                            f"outstanding AR), so update the existing account."),
            account_ids=[a["account_id"]], changes=rows,
            ops=[{"type": "update", "account_id": a["account_id"], "set": set_fields,
                  "expect": {f: a.get(f, "") for f in set_fields}, "note": note}],
            evidence=evidence, warnings=warnings, location=loc.to_dict(), crm_records=[a])]

    if path == "chow":
        fields = _new_account_fields(ctx, loc)
        rows = _new_account_rows(ctx, fields)
        rows.append({"account": f"{a['name']} ({a['account_id']})", "field": "chow_current_account",
                     "current": a.get("chow_current_account") or "—", "proposed": "<id of the NEW account>"})
        warnings.insert(0, (f"CHOW SOP: this account has revenue history ({_money(a.get('lifetime_revenue'))}) AND "
                            f"outstanding AR ({_money(a.get('outstanding_ar'))}). Its parent and all other fields "
                            f"stay exactly as they are so billing can collect."))
        note = _note_for("chow_created", old_id=a["account_id"], old_parent=old_parent,
                         rev=_money(a.get("lifetime_revenue")), ar=_money(a.get("outstanding_ar")))
        return [Proposal(
            kind="chow_new", title=f"{loc.name}: change of ownership from {old_parent} (new account + CHOW link)",
            confidence=conf,
            recommendation=(f"The facility now belongs to {ctx.target_name}, but the existing {old_parent} account "
                            f"has billing history and open AR. Per the SOP: leave it untouched, create a new "
                            f"account under {ctx.target_name}, and point the old account's chow_current_account "
                            f"at the new one."),
            account_ids=[a["account_id"]], changes=rows,
            ops=[{"type": "create", "key": "new_account", "fields": fields, "note": note,
                  "dedupe": {"parent_id": ctx.target, "street_key": street_key(loc.street),
                             "city": loc.city, "state": loc.state, "exclude": [a["account_id"]]}},
                 {"type": "update", "account_id": a["account_id"],
                  "set": {"chow_current_account": {"$ref": "new_account"}},
                  "expect": {"chow_current_account": a.get("chow_current_account", "")}}],
            evidence=evidence, warnings=warnings, location=loc.to_dict(), crm_records=[a])]

    return [_manual(ctx, loc, [a], "billing values are missing or invalid, so the CHOW SOP cannot be applied")]


def _duplicate_or_link(ctx: _Ctx, loc: Location, loser: dict, survivor: dict, sig: Signals) -> Proposal:
    evidence = [_web_line(loc), "Survivor → " + _crm_line(survivor, ctx.parent_names),
                "Duplicate → " + _crm_line(loser, ctx.parent_names)] + sig.describe()
    conf = "High" if sig.street and (sig.zip or sig.city_state) and sig.care_type else "Medium"
    loser_parent = ctx.parent_names.get(loser.get("parent_id") or "", "no parent")
    if loser.get("parent_id") != ctx.target and billing_path(loser) == "chow":
        evidence.append(_billing_line(loser))
        return Proposal(
            kind="chow_link", title=f"{loc.name}: link prior-owner account '{loser['name']}' to current account",
            confidence=conf,
            recommendation=(f"'{loser['name']}' ({loser_parent}) is the same facility as the surviving account but "
                            f"has revenue history and open AR, so it is preserved for billing: only "
                            f"chow_current_account is set."),
            account_ids=[loser["account_id"], survivor["account_id"]],
            changes=_change_rows(loser, {"chow_current_account": survivor["account_id"]}),
            ops=[{"type": "update", "account_id": loser["account_id"],
                  "set": {"chow_current_account": survivor["account_id"]},
                  "expect": {"chow_current_account": loser.get("chow_current_account", "")}}],
            evidence=evidence, warnings=["Billing-preserved account: no other field is changed."],
            location=loc.to_dict(), crm_records=[loser, survivor])
    warnings = []
    if _num(loser.get("lifetime_revenue")) > 0:
        warnings.append(f"This duplicate has revenue history ({_money(loser.get('lifetime_revenue'))}); "
                        f"it stays on the record, which is only marked Inactive.")
    if ctx.contact_count.get(loser["account_id"]):
        warnings.append(f"This duplicate has {ctx.contact_count[loser['account_id']]} active contact(s); "
                        f"consider moving them to the survivor (out of scope for this tool).")
    changes = {"status": "Inactive", "duplicate_of_account": survivor["account_id"]}
    return Proposal(
        kind="duplicate", title=f"{loc.name}: mark '{loser['name']}' ({loser_parent}) as a duplicate",
        confidence=conf,
        recommendation=(f"Two or more CRM accounts describe the same facility. Keep '{survivor['name']}' "
                        f"({survivor['account_id']}) as the surviving record and retire this copy: set "
                        f"duplicate_of_account and mark it Inactive (the API has no merge or delete)."),
        account_ids=[loser["account_id"], survivor["account_id"]],
        changes=[{**r, "proposed": f"{r['proposed']} ({survivor['name']})"} if r["field"] == "duplicate_of_account"
                 else r for r in _change_rows(loser, changes)],
        ops=[{"type": "update", "account_id": loser["account_id"], "set": changes,
              "expect": {f: loser.get(f, "") for f in changes},
              "note": _note_for("duplicate", survivor_name=survivor["name"], survivor_id=survivor["account_id"])}],
        evidence=evidence, warnings=warnings, location=loc.to_dict(), crm_records=[loser, survivor])


def _near_misses(ctx: _Ctx, loc: Location, sigs: dict) -> list[str]:
    out = []
    for a in ctx.live:
        s = sigs[a["account_id"]]
        if s.name_sim >= 0.9 or (s.city_state and s.name_sim >= 0.3):
            why = []
            if not s.city_state:
                why.append(f"different city/state ({a.get('billing_city')}, {a.get('billing_state')})")
            if not s.street:
                why.append(f"different street ({a.get('billing_street')})")
            if not s.phone:
                why.append("different phone")
            if loc.administrator and not s.admin:
                why.append("administrator does not match")
            parent = ctx.parent_names.get(a.get("parent_id") or "", "no parent")
            out.append(f"Not matched: {a['name']} ({a['account_id']}, {parent}), name similarity "
                       f"{s.name_sim:.2f}, {'; '.join(why) or 'insufficient evidence'}")
    return out


def _create(ctx: _Ctx, loc: Location, sigs: dict) -> Proposal:
    near = _near_misses(ctx, loc, sigs)
    fields = _new_account_fields(ctx, loc)
    conf = "Medium" if near else "High"
    warnings = (["Similar-looking CRM accounts exist (see evidence). They were not matched because the address "
                 "and contacts do not support it. Confirm before approving."] if near else [])
    return Proposal(
        kind="create", title=f"{loc.name}: create account for new location ({loc.city}, {loc.state})",
        confidence=conf,
        recommendation=(f"The website lists this community but no CRM account matches its address or contacts. "
                        f"Create it under {ctx.target_name} so sales can work it."),
        account_ids=[], changes=_new_account_rows(ctx, fields),
        ops=[{"type": "create", "key": "new_account", "fields": fields,
              "note": _note_for("created", url=loc.url),
              "dedupe": {"parent_id": ctx.target, "street_key": street_key(loc.street),
                         "city": loc.city, "state": loc.state, "exclude": []}}],
        evidence=[_web_line(loc), "No CRM account at this street address, and none in the same city with a "
                                  "matching name plus phone/administrator."] + (near or ["No similar accounts found."]),
        warnings=warnings, location=loc.to_dict(), crm_records=[])


def _not_listed(ctx: _Ctx, a: dict) -> Proposal:
    sk = street_key(a.get("billing_street", ""))
    successors = [b for b in ctx.live if b["account_id"] != a["account_id"] and b.get("parent_id") != ctx.target
                  and sk and street_key(b.get("billing_street", "")) == sk
                  and city_key(b.get("billing_city", "")) == city_key(a.get("billing_city", ""))
                  and state_key(b.get("billing_state", "")) == state_key(a.get("billing_state", ""))]
    evidence = [_crm_line(a, ctx.parent_names),
                f"Not found among the website's communities (searched by address, name, phone and administrator).",
                _billing_line(a)]
    if len(successors) == 1:
        succ = successors[0]
        succ_parent = ctx.parent_names.get(succ.get("parent_id") or "", "no parent")
        evidence.append("Successor at the same address → " + _crm_line(succ, ctx.parent_names))
        if billing_path(a) == "chow":
            return Proposal(
                kind="chow_link", title=f"{a['name']}: sold to {succ_parent}; link to its account (CHOW)",
                confidence="High",
                recommendation=(f"Bellhaven no longer lists this facility, and the CRM already has an account for "
                                f"the same address under {succ_parent}. This account has revenue history and open "
                                f"AR, so per the SOP it is left exactly as it is and chow_current_account points to "
                                f"the {succ_parent} account. No new account is needed because one already exists."),
                account_ids=[a["account_id"], succ["account_id"]],
                changes=_change_rows(a, {"chow_current_account": succ["account_id"]}),
                ops=[{"type": "update", "account_id": a["account_id"],
                      "set": {"chow_current_account": succ["account_id"]},
                      "expect": {"chow_current_account": a.get("chow_current_account", "")}}],
                evidence=evidence,
                warnings=[f"CHOW SOP: revenue {_money(a.get('lifetime_revenue'))} and AR "
                          f"{_money(a.get('outstanding_ar'))} > 0. The parent and every other field stay unchanged."],
                crm_records=[a, succ])
        if billing_path(a) == "direct":
            changes = {"status": "Inactive", "duplicate_of_account": succ["account_id"]}
            return Proposal(
                kind="duplicate", title=f"{a['name']}: now owned by {succ_parent}; retire the Bellhaven copy",
                confidence="Medium",
                recommendation=(f"Bellhaven no longer lists this facility and {succ_parent} already has an "
                                f"account for it. No billing exposure, so retire this copy as a duplicate."),
                account_ids=[a["account_id"], succ["account_id"]], changes=_change_rows(a, changes),
                ops=[{"type": "update", "account_id": a["account_id"], "set": changes,
                      "expect": {f: a.get(f, "") for f in changes},
                      "note": _note_for("duplicate", survivor_name=succ["name"], survivor_id=succ["account_id"])}],
                evidence=evidence, crm_records=[a, succ])
    if len(successors) > 1:
        evidence.append(f"{len(successors)} other accounts share this address; cannot pick a successor automatically.")
    changes = {"status": "Needs Review"}
    return Proposal(
        kind="not_listed", title=f"{a['name']}: no longer on the Bellhaven website; flag for review",
        confidence="High",
        recommendation=("This account is under Bellhaven in the CRM but the facility is no longer listed on the "
                        "website, and nothing in the CRM shows who owns it now. Don't guess a new parent or "
                        "deactivate it: set status to Needs Review with an explanatory note."),
        account_ids=[a["account_id"]], changes=_change_rows(a, changes),
        ops=[{"type": "update", "account_id": a["account_id"], "set": changes,
              "expect": {"status": a.get("status", "")}, "note": _note_for("not_listed")}],
        evidence=evidence,
        warnings=(["Has billing history; the billing team may want to know about this."]
                  if _num(a.get("lifetime_revenue")) > 0 else []),
        crm_records=[a])


def _manual(ctx: _Ctx, loc: Location | None, accts: list[dict], reason: str) -> Proposal:
    ops = [{"type": "update", "account_id": a["account_id"], "set": {"status": "Needs Review"},
            "expect": {"status": a.get("status", "")}, "note": _note_for("manual", reason=reason)}
           for a in accts if a.get("status") != "Needs Review"]
    return Proposal(
        kind="manual_review", title=f"{loc.name if loc else accts[0]['name']}: needs a human decision",
        confidence="Low",
        recommendation=f"Automatic handling is unsafe: {reason}. Approving only sets status to Needs Review with a note.",
        account_ids=[a["account_id"] for a in accts],
        changes=[row for a in accts for row in _change_rows(a, {"status": "Needs Review"})],
        ops=ops, evidence=([_web_line(loc)] if loc else []) + [_crm_line(a, ctx.parent_names) for a in accts]
        + [_billing_line(a) for a in accts],
        warnings=[reason], location=loc.to_dict() if loc else None, crm_records=accts)
