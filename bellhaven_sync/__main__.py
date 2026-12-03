"""Command line entry point.

    python -m bellhaven_sync run        # daily job: scrape + match + queue proposals (read-only)
    python -m bellhaven_sync status     # queue counts and the last run
    python -m bellhaven_sync check      # dry run: print what would be proposed, store nothing
    python -m bellhaven_sync simulate   # copy the CRM in memory, approve everything, re-run (no CRM writes)
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter

from . import executor, pipeline
from .config import load_settings
from .crm_client import CRMClient
from .fake_crm import FakeCRM
from .models import KIND_LABELS
from .store import Store


def _print_proposals(proposals: list[dict]) -> None:
    for p in proposals:
        payload = p["payload"] if "payload" in p else p
        print(f"  [{KIND_LABELS.get(payload['kind'], payload['kind']):<24}] {payload['confidence']:<6} {payload['title']}")


def cmd_run(settings, args) -> int:
    summary = pipeline.run(settings)
    print(f"Run {summary['run_id']}: {summary['website_locations']} website locations "
          f"(site claims {summary['website_claimed_total']}), {summary['crm_accounts']} CRM accounts")
    print(f"Classification: {summary['classification']}")
    print(f"Proposals generated: {summary['proposals_generated']} -> new {summary['proposals_new']}, "
          f"refreshed {summary['proposals_refreshed']}, already decided {summary['already_decided']}, "
          f"marked stale {summary['marked_stale']}")
    return 0


def cmd_status(settings, args) -> int:
    store = Store(settings.db_path)
    print("Queue:", store.counts() or "empty")
    last = store.last_run(status=None)
    if last:
        s = last["summary"]
        print(f"Last run {last['id']} ({last['status']}) at {last['finished_at']}: "
              f"{s.get('proposals_generated', '?')} proposals generated, {s.get('proposals_new', '?')} new")
    return 0


def cmd_check(settings, args) -> int:
    store = Store(":memory:")
    summary = pipeline.run(settings, store=store)
    print(f"Dry run: {summary['proposals_generated']} proposals would be queued; classification "
          f"{summary['classification']}")
    _print_proposals(store.list_proposals(("pending",)))
    return 0


def cmd_simulate(settings, args) -> int:
    live = CRMClient(settings.api_base, settings.api_token, read_only=True)
    fake = FakeCRM(live.list_accounts(), live.list_contacts())
    store = Store(":memory:")
    first = pipeline.run(settings, store=store, client=fake.view(read_only=True))
    print(f"Run 1 on an in-memory copy of the CRM: {first['proposals_generated']} proposals")
    results = Counter()
    for p in store.list_proposals(("pending",)):
        store.record_decision(p["id"], "approved", reviewer="simulation")
        res = executor.execute(store, fake, p["id"])
        results["applied" if res["ok"] else "failed"] += 1
        if not res["ok"]:
            print(f"  FAILED: {p['title']}: {res['error']}")
    print(f"Approved + executed on the copy: {dict(results)}")
    second = pipeline.run(settings, store=store, client=fake.view(read_only=True))
    print(f"Run 2 (same decision store): {second['proposals_new']} new proposals, "
          f"{second['already_decided']} already decided")
    third = pipeline.run(settings, store=Store(":memory:"), client=fake.view(read_only=True))
    print(f"Run 3 (fresh store, i.e. judged purely on CRM state): {third['proposals_generated']} proposals; "
          f"classification {third['classification']}")
    created = [a for a in fake.accounts.values() if a.get("created_by_candidate") and a["account_id"].startswith("001FAKE")]
    print(f"Accounts that would be created: {len(created)}")
    ok = results.get("failed", 0) == 0 and second["proposals_new"] == 0 and third["proposals_generated"] == 0
    print("CONVERGED: re-runs propose nothing new" if ok else "NOT CONVERGED: see output above")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles/redirects default to cp1252
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="bellhaven_sync", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run", "status", "check", "simulate"])
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    settings = load_settings()
    pipeline.setup_logging(settings, args.verbose)
    return {"run": cmd_run, "status": cmd_status, "check": cmd_check, "simulate": cmd_simulate}[args.command](settings, args)


if __name__ == "__main__":
    sys.exit(main())
