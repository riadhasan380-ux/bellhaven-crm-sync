"""Thin client for the CRM sandbox API.

Safety features:
* read_only=True (used by the daily pipeline) makes any write raise immediately, so the
  scheduled job physically cannot change the CRM. Only the review app, after a human
  approves a proposal, uses a writable client.
* GET/PATCH are retried on 429/5xx (both are idempotent). POST is never auto-retried;
  the executor instead searches for an already-created account before creating one.
* The token is sent as a header and never logged.
"""

from __future__ import annotations

import logging
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

MUTABLE_FIELDS = {
    "name", "parent_id", "status", "note", "care_type", "phone", "billing_street",
    "billing_city", "billing_state", "billing_zip", "chow_current_account", "duplicate_of_account",
}
VALID_STATUSES = {"Active", "Inactive", "Needs Review"}


class CRMError(Exception):
    def __init__(self, status: int, detail: str, method: str = "", path: str = ""):
        super().__init__(f"{method} {path} -> HTTP {status}: {detail}")
        self.status, self.detail = status, detail


class ReadOnlyViolation(RuntimeError):
    """Raised when something tries to write through a read-only client."""


class CRMClient:
    def __init__(self, api_base: str, token: str, read_only: bool = False,
                 timeout: int = 20, session: requests.Session | None = None):
        self.api_base = api_base.rstrip("/")
        self.read_only = read_only
        self.timeout = timeout
        self.session = session or requests.Session()
        retry = Retry(total=4, backoff_factor=0.6, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset({"GET", "PATCH"}), raise_on_status=False)
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    # ------------------------------------------------------------------ plumbing
    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.api_base}{path}"
        resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
        log.debug("%s %s -> %s", method, path, resp.status_code)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise CRMError(resp.status_code, str(detail), method, path)
        return resp.json() if resp.content else None

    def _guard_write(self, what: str) -> None:
        if self.read_only:
            raise ReadOnlyViolation(f"Blocked {what}: this client is read-only")

    def _paginate(self, path: str, params: dict | None = None, page_size: int = 200) -> list[dict]:
        params = dict(params or {})
        items: list[dict] = []
        page = 1
        while True:
            data = self._request("GET", path, params={**params, "page": page, "page_size": page_size})
            batch = data.get("data", [])
            items.extend(batch)
            total = data.get("total", len(items))
            if not batch or len(items) >= total:
                break
            page += 1
            if page > 500:  # defensive stop
                raise CRMError(0, "pagination did not terminate", "GET", path)
        return items

    # ------------------------------------------------------------------ reads
    def me(self) -> dict:
        return self._request("GET", "/me")

    def list_accounts(self, **filters) -> list[dict]:
        return self._paginate("/accounts", filters)

    def get_account(self, account_id: str) -> dict:
        return self._request("GET", f"/accounts/{account_id}")

    def list_contacts(self, **filters) -> list[dict]:
        return self._paginate("/contacts", filters)

    # ------------------------------------------------------------------ writes
    def create_account(self, fields: dict) -> dict:
        self._guard_write("create_account")
        if not fields.get("name"):
            raise ValueError("name is required")
        return self._request("POST", "/accounts", json=fields)

    def update_account(self, account_id: str, fields: dict) -> dict:
        self._guard_write(f"update_account({account_id})")
        unknown = set(fields) - MUTABLE_FIELDS
        if unknown:
            raise ValueError(f"Not mutable via API: {sorted(unknown)}")
        if "status" in fields and fields["status"] not in VALID_STATUSES:
            raise ValueError(f"Invalid status {fields['status']!r}")
        return self._request("PATCH", f"/accounts/{account_id}", json=fields)
