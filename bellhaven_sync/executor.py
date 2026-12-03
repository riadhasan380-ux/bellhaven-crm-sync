"""Apply ONE approved proposal to the CRM: safely, verifiably and idempotently.

Guarantees:
* Only proposals whose status is 'approved' (or 'failed', for a retry) can run.
* Every step is journaled the moment it succeeds; a created account's id is stored
  before anything else happens. A retry skips finished steps, and a 'create' step first
  looks for an account that already exists at that address under the target parent,
  so an interrupted CHOW can never produce a second new account.
* Updates are conditional: if a field no longer holds the value the reviewer saw, the
  step stops with a "stale" error instead of overwriting someone else's edit.
* After each write the account is read back and compared; CHOW proposals also get a
  post-check that the preserved account's parent and billing values are untouched.
"""

from __future__ import annotations

import logging
from datetime import date

from .normalize import city_key, state_key, street_key

log = logging.getLogger(__name__)
SYNC_TAG = "bellhaven-sync"


class StaleProposal(RuntimeError):
    pass


class ExecutionFailed(RuntimeError):
    pass


def _same(a, b) -> bool:
    return (a if a is not None else "") == (b if b is not None else "")


def _append_note(existing: str, text: str, today: str) -> str | None:
    """Append an audit line; None if the same text is already in the note (idempotent)."""
    existing = existing or ""
    if text in existing:
        return None
    line = f"[{today} {SYNC_TAG}] {text}"
    return f"{existing}\n{line}" if existing else line


def _resolve(value, refs: dict):
    if isinstance(value, dict) and "$ref" in value:
        key = value["$ref"]
        if key not in refs:
            raise ExecutionFailed(f"reference '{key}' has not been created yet")
        return refs[key]
    return value


def _find_existing(client, dedupe: dict) -> dict | None:
    for a in client.list_accounts(parent_id=dedupe["parent_id"]):
        if a["account_id"] in dedupe.get("exclude", []):
            continue
        if a.get("parent_id") != dedupe["parent_id"]:
            continue
        if a.get("status") == "Inactive" or a.get("duplicate_of_account"):
            continue
        if (street_key(a.get("billing_street", "")) == dedupe["street_key"]
                and city_key(a.get("billing_city", "")) == city_key(dedupe["city"])
                and state_key(a.get("billing_state", "")) == state_key(dedupe["state"])):
            return a
    return None


IGNORED_ON_COMPARE = {"updated_at", "parent_name", "note"}


def _post_checks(client, payload: dict, refs: dict, snapshots: dict) -> dict:
    """Extra invariants for SOP-sensitive kinds. Raises ExecutionFailed on violation."""
    kind = payload["kind"]
    checks: dict[str, object] = {}
    if kind in ("chow_new", "chow_link"):
        reviewed = payload["crm_records"][0]
        # Compare with the snapshot taken just before our write (falls back to the reviewed copy).
        before = snapshots.get(reviewed["account_id"], reviewed)
        old = client.get_account(before["account_id"])
        expected_link = refs.get("new_account") if kind == "chow_new" else payload["ops"][0]["set"]["chow_current_account"]
        problems = []
        for f in ("parent_id", "lifetime_revenue", "outstanding_ar", "name", "status"):
            if not _same(old.get(f), before.get(f)):
                problems.append(f"{f} changed from {before.get(f)!r} to {old.get(f)!r}")
        if old.get("chow_current_account") != expected_link:
            problems.append(f"chow_current_account is {old.get('chow_current_account')!r}, expected {expected_link!r}")
        new = client.get_account(expected_link)  # raises if it does not exist
        checks.update({"preserved_account": old["account_id"], "preserved_parent": old.get("parent_id"),
                       "preserved_revenue": old.get("lifetime_revenue"), "preserved_ar": old.get("outstanding_ar"),
                       "current_account": new["account_id"], "current_parent": new.get("parent_id")})
        if kind == "chow_new" and new.get("parent_id") != payload["ops"][0]["fields"]["parent_id"]:
            problems.append("new account is not under the target parent")
        if problems:
            raise ExecutionFailed("CHOW post-check failed: " + "; ".join(problems))
    elif kind == "duplicate":
        op = payload["ops"][0]
        loser = client.get_account(op["account_id"])
        survivor = client.get_account(op["set"]["duplicate_of_account"])
        checks.update({"loser_status": loser.get("status"), "survivor": survivor["account_id"],
                       "survivor_status": survivor.get("status")})
        if loser.get("status") != "Inactive" or loser.get("duplicate_of_account") != survivor["account_id"]:
            raise ExecutionFailed("duplicate post-check failed")
    checks["ok"] = True
    return checks


def execute(store, client, proposal_id: int, today: str | None = None) -> dict:
    """Run an approved proposal. Returns {'ok': bool, 'steps': [...], 'error'|'verification': ...}."""
    if getattr(client, "read_only", False):
        raise ExecutionFailed("executor needs a writable client")
    prop = store.get_proposal(proposal_id)
    if prop["status"] not in ("approved", "failed"):
        raise ExecutionFailed(f"proposal {proposal_id} is '{prop['status']}'; only approved proposals run")
    payload = prop["payload"]
    today = today or date.today().isoformat()
    done = store.completed_steps(proposal_id)
    refs = {d["ref_key"]: d["account_id"] for d in done.values() if "ref_key" in d}
    snapshots = {d["account_id"]: d["snapshot_before"] for d in done.values() if "snapshot_before" in d}
    steps: list[dict] = []
    step = -1
    try:
        for step, op in enumerate(payload["ops"]):
            if step in done:
                steps.append({"step": step, **{k: v for k, v in done[step].items() if k != "snapshot_before"},
                              "result": "already done"})
                continue
            if op["type"] == "create":
                existing = _find_existing(client, op["dedupe"])
                if existing:
                    detail = {"ref_key": op["key"], "account_id": existing["account_id"], "name": existing["name"],
                              "result": "reused existing account (no duplicate created)"}
                    store.log_step(proposal_id, step, "reuse", detail, True)
                else:
                    fields = dict(op["fields"])
                    if op.get("note"):
                        fields["note"] = f"[{today} {SYNC_TAG}] {op['note']}"
                    created = client.create_account(fields)
                    new_id = (created or {}).get("account_id")
                    if not new_id:
                        raise ExecutionFailed("create_account returned no account_id")
                    detail = {"ref_key": op["key"], "account_id": new_id, "name": created.get("name"),
                              "result": "created"}
                    store.log_step(proposal_id, step, "create", detail, True)  # journal before anything else
                refs[op["key"]] = detail["account_id"]
                steps.append({"step": step, **detail})

            elif op["type"] == "update":
                aid = op["account_id"]
                target = {f: _resolve(v, refs) for f, v in op["set"].items()}
                current = client.get_account(aid)
                pending = {f: v for f, v in target.items() if not _same(current.get(f), v)}
                if not pending:
                    detail = {"account_id": aid, "result": "no-op: already has the approved values"}
                    store.log_step(proposal_id, step, "noop", detail, True)
                    steps.append({"step": step, **detail})
                    continue
                for f in pending:
                    expected = (op.get("expect") or {}).get(f)
                    if expected is not None and not _same(current.get(f), expected):
                        raise StaleProposal(
                            f"{aid}.{f} is now {current.get(f)!r} but the reviewer saw {expected!r}. "
                            f"Re-run the pipeline to refresh this proposal.")
                body = dict(pending)
                if op.get("note"):
                    note = _append_note(current.get("note", ""), op["note"], today)
                    if note is not None:
                        body["note"] = note
                client.update_account(aid, body)
                fresh = client.get_account(aid)
                wrong = {f: fresh.get(f) for f, v in target.items() if not _same(fresh.get(f), v)}
                collateral = {f: (current.get(f), fresh.get(f)) for f in current
                              if f not in body and f not in IGNORED_ON_COMPARE and not _same(current.get(f), fresh.get(f))}
                if wrong or collateral:
                    raise ExecutionFailed(f"read-back verification failed for {aid}: wrong={wrong} "
                                          f"unexpected_changes={collateral}")
                snapshots[aid] = current
                detail = {"account_id": aid, "result": "updated", "changed": pending,
                          "before": {f: current.get(f) for f in pending}, "snapshot_before": current}
                store.log_step(proposal_id, step, "update", detail, True)
                steps.append({"step": step, **{k: v for k, v in detail.items() if k != "snapshot_before"}})
            else:
                raise ExecutionFailed(f"unknown op type {op['type']!r}")

        verification = _post_checks(client, payload, refs, snapshots)
        store.log_step(proposal_id, len(payload["ops"]), "verify", verification, True)
        store.set_status(proposal_id, "applied")
        log.info("Applied proposal %s (%s)", proposal_id, prop["title"])
        return {"ok": True, "steps": steps, "verification": verification}
    except Exception as exc:  # noqa: BLE001 - every failure is journaled and surfaced
        store.log_step(proposal_id, step, "error", {"error": str(exc), "type": type(exc).__name__}, False)
        store.set_status(proposal_id, "failed")
        log.error("Proposal %s failed at step %s: %s", proposal_id, step, exc)
        return {"ok": False, "steps": steps, "error": str(exc), "error_type": type(exc).__name__}
