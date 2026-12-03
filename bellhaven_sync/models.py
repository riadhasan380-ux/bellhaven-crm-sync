"""Proposal model shared by the matcher, the state store, the executor and the app."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

# Proposal kinds -> human label shown in the review app.
KIND_LABELS = {
    "update": "Fix details",
    "reparent": "Re-parent",
    "chow_new": "CHOW: new account",
    "chow_link": "CHOW: link to new owner",
    "create": "New location",
    "duplicate": "Duplicate",
    "not_listed": "No longer on website",
    "manual_review": "Manual review",
}

# Classification of each website location, mirroring the brief's four cases.
CLASS_CONFIDENT = "confident_match"
CLASS_NEEDS_FIX = "match_needs_fix"
CLASS_NEW = "no_crm_account"
CLASS_NOT_LISTED = "crm_account_not_on_website"


@dataclass
class Proposal:
    kind: str
    title: str
    confidence: str  # High / Medium / Low
    recommendation: str  # plain-English reason
    account_ids: list[str]
    changes: list[dict]  # display rows: account, field, current, proposed
    ops: list[dict]  # executable operations (see executor.py)
    evidence: list[str]
    warnings: list[str] = field(default_factory=list)
    location: dict | None = None  # website record, if any
    crm_records: list[dict] = field(default_factory=list)  # CRM rows at proposal time

    @property
    def location_slug(self) -> str | None:
        return (self.location or {}).get("slug")

    @property
    def fingerprint(self) -> str:
        """Stable identity of *what* the proposal would change.

        Notes and the "expected current value" guards are excluded so that cosmetic
        differences don't create a "new" proposal. If the website or CRM changes in a
        way that changes the target values, the fingerprint changes and the item is
        proposed again; otherwise a decided item never comes back.
        """
        core_ops = [{k: v for k, v in op.items() if k not in ("note", "expect")} for op in self.ops]
        payload = {"kind": self.kind, "slug": self.location_slug, "ops": core_ops}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["fingerprint"] = self.fingerprint
        return d
