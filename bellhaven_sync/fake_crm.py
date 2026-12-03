"""In-memory stand-in for the CRM API with the same validation rules.

Used by the test-suite and by `python -m bellhaven_sync simulate`, which copies the live
CRM (read-only), applies every proposal to the copy, and re-runs matching to prove the
pipeline converges, all without touching the real CRM.
"""

from __future__ import annotations

import copy
import itertools

from .crm_client import MUTABLE_FIELDS, VALID_STATUSES, CRMError, ReadOnlyViolation


class FakeCRM:
    def __init__(self, accounts: list[dict], contacts: list[dict] | None = None, read_only: bool = False):
        self.accounts = {a["account_id"]: copy.deepcopy(a) for a in accounts}
        self.contacts = copy.deepcopy(contacts or [])
        self.read_only = read_only
        self.calls: list[tuple] = []
        self.fail_once: dict[tuple, Exception] = {}  # (method, account_id|None) -> exception to raise once
        self._ids = itertools.count(1)

    def view(self, read_only: bool) -> "FakeCRM":
        """Another handle on the SAME data (e.g. a read-only one for the pipeline)."""
        other = FakeCRM.__new__(FakeCRM)
        other.__dict__.update(self.__dict__)
        other.read_only = read_only
        return other

    def _maybe_fail(self, method: str, account_id: str | None = None) -> None:
        exc = self.fail_once.pop((method, account_id), None) or self.fail_once.pop((method, None), None)
        if exc:
            raise exc

    def _parent_name(self, parent_id: str) -> str:
        return self.accounts.get(parent_id, {}).get("name", "") if parent_id else ""

    def list_accounts(self, **filters) -> list[dict]:
        self.calls.append(("list_accounts", filters))
        out = list(self.accounts.values())
        if "parent_id" in filters:
            out = [a for a in out if a.get("parent_id") == filters["parent_id"]]
        return copy.deepcopy(out)

    def list_contacts(self, **filters) -> list[dict]:
        return copy.deepcopy(self.contacts)

    def get_account(self, account_id: str) -> dict:
        self.calls.append(("get_account", account_id))
        self._maybe_fail("get", account_id)
        if account_id not in self.accounts:
            raise CRMError(404, "Account not found", "GET", f"/accounts/{account_id}")
        return copy.deepcopy(self.accounts[account_id])

    def create_account(self, fields: dict) -> dict:
        if self.read_only:
            raise ReadOnlyViolation("Blocked create_account: read-only")
        self.calls.append(("create_account", fields.get("name")))
        if not fields.get("name"):
            raise CRMError(422, "name is required", "POST", "/accounts")
        if fields.get("status", "Active") not in VALID_STATUSES:
            raise CRMError(422, "bad status", "POST", "/accounts")
        new_id = f"001FAKE{next(self._ids):011d}"
        acct = {"account_id": new_id, "name": "", "parent_id": "", "billing_street": "", "billing_city": "",
                "billing_state": "", "billing_zip": "", "care_type": "", "status": "Active", "phone": "",
                "lifetime_revenue": 0, "outstanding_ar": 0, "chow_current_account": "", "duplicate_of_account": "",
                "note": "", "created_by_candidate": True}
        acct.update({k: v for k, v in fields.items() if k in MUTABLE_FIELDS})
        acct["parent_name"] = self._parent_name(acct["parent_id"])
        self.accounts[new_id] = acct
        self._maybe_fail("after_create")  # simulates a crash/timeout AFTER the server created it
        return copy.deepcopy(acct)

    def update_account(self, account_id: str, fields: dict) -> dict:
        if self.read_only:
            raise ReadOnlyViolation("Blocked update_account: read-only")
        self.calls.append(("update_account", account_id, dict(fields)))
        bad = set(fields) - MUTABLE_FIELDS
        if bad or not fields:
            raise CRMError(422, f"No mutable fields provided: {sorted(bad)}", "PATCH", account_id)
        if "status" in fields and fields["status"] not in VALID_STATUSES:
            raise CRMError(422, "bad status", "PATCH", account_id)
        if account_id not in self.accounts:
            raise CRMError(404, "Account not found", "PATCH", account_id)
        self._maybe_fail("update", account_id)
        self.accounts[account_id].update(fields)
        self.accounts[account_id]["parent_name"] = self._parent_name(self.accounts[account_id].get("parent_id", ""))
        return copy.deepcopy(self.accounts[account_id])
