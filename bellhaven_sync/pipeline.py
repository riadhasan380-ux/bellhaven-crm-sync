"""The daily job: scrape -> read CRM -> match -> queue proposals. Strictly read-only."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from . import matcher, scraper
from .config import Settings
from .crm_client import CRMClient
from .store import Store

log = logging.getLogger("bellhaven_sync")


class PipelineAbort(RuntimeError):
    """Raised when a safety check fails; nothing is queued for that run."""


def setup_logging(settings: Settings, verbose: bool = False) -> None:
    root = logging.getLogger("bellhaven_sync")
    if root.handlers:
        return
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(settings.log_dir / "sync.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


def run(settings: Settings, store: Store | None = None, client=None, session=None) -> dict:
    store = store or Store(settings.db_path)
    client = client or CRMClient(settings.api_base, settings.api_token, read_only=True)
    if not getattr(client, "read_only", False):
        raise PipelineAbort("The pipeline must run with a read-only CRM client")

    run_id = store.start_run()
    log.info("Run %s started", run_id)
    try:
        scraped = scraper.scrape(settings.site_url, session)
        for w in scraped.warnings:
            log.warning("scrape: %s", w)
        if not scraped.locations:
            raise PipelineAbort("Scrape returned no locations; refusing to compare against the CRM")

        accounts = client.list_accounts()
        contacts = client.list_contacts()
        result = matcher.match(scraped.locations, accounts, contacts, settings.parent_account_name,
                               scrape_complete=scraped.complete)

        parent_owned = [a for a in accounts if a.get("parent_id") == result.target_parent_id]
        not_listed = [p for p in result.proposals if p.kind == "not_listed"]
        # Circuit breaker: a broken scrape looks like "everything closed". Abort when more than
        # 3 accounts AND more than 30% of the portfolio would be flagged at once.
        limit = max(3, settings.max_not_on_website_ratio * len(parent_owned))
        if len(not_listed) > limit:
            raise PipelineAbort(
                f"{len(not_listed)} of {len(parent_owned)} parent-owned accounts would be flagged as not on the "
                f"website (limit {limit:.0f}). The website or scraper probably changed; aborting without "
                f"queuing anything.")

        queue_stats = store.upsert_proposals(run_id, result.proposals)
        summary = {
            "website_locations": len(scraped.locations),
            "website_claimed_total": scraped.claimed_total,
            "website_directory_count": scraped.claimed_directory,
            "scrape_complete": scraped.complete,
            "scrape_warnings": scraped.warnings,
            "crm_accounts": len(accounts),
            "parent_owned_accounts": len(parent_owned),
            "classification": result.stats,
            "proposals_generated": len(result.proposals),
            **queue_stats,
            "match_warnings": result.warnings,
            "location_rows": result.location_rows,
            "account_rows": result.account_rows,
            "locations": [loc.to_dict() for loc in scraped.locations],
        }
        store.finish_run(run_id, "ok", summary)
        log.info("Run %s ok: %s locations, %s proposals generated (%s new, %s refreshed, %s already decided, "
                 "%s stale)", run_id, len(scraped.locations), len(result.proposals), queue_stats["proposals_new"],
                 queue_stats["proposals_refreshed"], queue_stats["already_decided"], queue_stats["marked_stale"])
        return {"run_id": run_id, **summary}
    except Exception as exc:
        store.finish_run(run_id, "failed", {"error": str(exc)})
        log.exception("Run %s failed: %s", run_id, exc)
        raise
