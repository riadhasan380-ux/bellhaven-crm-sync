# Writeup: Bellhaven → CRM ownership sync

*Riad Hasan · Clipboard Health, Sales Operations Analyst take-home · December 2, 2026*

## Results

| | |
|---|---|
| Website communities scraped | **35**: the 34 in the directory, plus Bellhaven Meadows of Findlay, which only the homepage links to |
| CRM accounts | **121** before → **127** after (4 new locations + 2 CHOW accounts) |
| Proposals generated | **29** |
| My review decisions | **28 approved and applied**, **1 rejected** (Ashtabula's billing address) |
| Final reconciliation | **35 of 35** locations map to exactly one active Bellhaven account with the website's name, ZIP and care type |
| Billing history | Lifetime revenue and outstanding AR unchanged on all 121 original accounts |
| Re-run after review | 0 new proposals, 1 already decided; the rejected item was not re-queued |
| Tests | 44 passing, on my Windows laptop (Python 3.12) and on Linux |

What changed in the CRM:
- **Renames to the website's current name (7):** Chesterton, Chagrin Falls, Willow Creek, Ashland, Grove City, Dayton, Sycamore Ridge.
- **ZIP fix (1):** Portsmouth, 45626 → 45662.
- **Re-parents (4):** Lima and Kettering from Harborview, Zanesville from Cedar Trail (each re-parented directly because it had no open AR), and Findlay, which had no parent. Zanesville and Kettering were also renamed.
- **CHOW (3):**
  - Marietta and Tiffin: new Bellhaven accounts. The Cedar Trail accounts were left untouched and point to the new ones.
  - Sandusky: the Bellhaven account points to the existing Millstone Health Partners account.
- **Duplicates retired (7):** two each in Monroe and Kettering, plus Owosso, Port Clinton and Erie.
- **New accounts (4):** Amberly Manor (Hudson, OH), Bellhaven at Union Square, Batavia and Carlisle.
- **Flagged Needs Review (2):** Alliance and Coldwater are no longer on the website, and nothing shows a new owner.

## Matching approach

- **Address first.** The primary key is the normalized street (suffixes and directions collapsed,
  so `1250 Northwest Franklin St` = `1250 NW Franklin Street`) plus ZIP, or plus city/state so a ZIP
  typo still matches. Facilities get rebranded and resold, but their street address doesn't change.
- **Fallback.** When no account sits at the address, a same-city account matches only if a
  near-identical name is backed by a matching phone or administrator contact. That's how Ashtabula
  is still recognized even though its CRM street is a PO Box.
- **A similar name alone never matches.** Near misses are shown to the reviewer as evidence
  instead. Examples:
  - a Juniper Point "Amberly Manor" in Colorado;
  - "Union Square Senior Living" at a different street, with a different administrator;
  - "Bellhaven of New Carlisle", OH, versus Bellhaven of Carlisle, PA.
- **Duplicate clusters** keep one survivor by a fixed rule: active → already under Bellhaven →
  billing history → administrator match → phone match → contacts → name similarity → lowest id.
  The evidence states which criterion decided it. Kettering was decided on name similarity alone,
  because no billing, contact or phone data distinguished its three records.
- **Confidence** is High when an address match is corroborated by name, phone or administrator,
  and Medium otherwise. The review app opens the evidence automatically for anything below High.

## Scraping

The directory lists 34 communities, but the homepage says "35 communities" and announces Findlay,
which isn't in the directory. So the scraper:
- crawls every internal page instead of only paging through the directory;
- follows the pagination links themselves (requesting page 4 silently returns page 3);
- checks its count against both of the site's own claims.

If the scrape is incomplete, the "no longer on the website" check is skipped. A circuit breaker
also aborts any run that would flag more than 30% of the portfolio, since a broken scraper looks
like mass closures.

## CRM integration and approval workflow

- **The daily job is read-only.** Its API client raises an error on any write, and it only queues
  proposals in SQLite.
- **The review app** (Streamlit, bound to localhost) shows, for each proposal:
  - current versus proposed values;
  - the evidence, the confidence and any billing warnings;
  - Approve and Reject buttons;
  - links to the CRM browser.
- **"Approve & apply" is the only path that writes.** Each write is:
  - conditional on the reviewed value still being there; otherwise it stops as "stale";
  - read back and checked for unintended changes;
  - journaled step by step.
- **Audit trail.** Applied changes append a dated `[bellhaven-sync]` line to the account note.
  Billing-preserved accounts are the exception and stay completely untouched.

## CHOW billing SOP

Before any parent change, the pipeline checks lifetime revenue and outstanding AR.

- **Both > 0 (Marietta, Tiffin):** the old account stays exactly as it is. A new account is created
  under Bellhaven, and only `chow_current_account` is set on the old one. A post-check confirms the
  old account's parent, name, status, revenue and AR are unchanged.
- **Either is 0 (Lima, Findlay, Zanesville, Kettering):** the existing account is re-parented
  directly.
- **Missing or invalid values:** manual review instead of a guess.
- **Sandusky** has revenue and open AR, and Bellhaven no longer lists it. Millstone Health Partners
  already has an account at the same address, so the pipeline proposed linking the two instead of
  creating a duplicate, and I approved it.
- **Crash safety.** Created ids are journaled immediately, and a create first checks whether the
  account already exists. A retry after a timeout therefore reuses the account instead of creating
  a second one, and the tests cover this.

## Judgment calls I made in review

- **Rejected: Ashtabula, PO Box → physical street.** The account was already correctly matched and
  owned. The field is the *billing* address, and a PO Box there may be where invoices go, so I
  didn't overwrite billing data from a marketing website. The rejection is remembered, so the daily
  run won't propose it again unless the data changes.
- **Approved: two new accounts despite similar names in the CRM.**
  - Union Square: the similar account is at a different street, with a different administrator
    and phone.
  - Amberly Manor: the similar account is in a different state.
- **Approved: Needs Review rather than deactivation** for Alliance and Coldwater. Their absence
  from the website alone doesn't tell us whether they closed or were sold.

## Daily schedule and re-runs

- **Schedule.** `deploy/crontab.txt` runs the job daily at 06:15 under `flock`. Windows has
  one-click scripts.
- **Fingerprints.** Each proposal carries a fingerprint: a hash of exactly what it would change.
  - Decided fingerprints are never re-queued.
  - Pending ones are refreshed rather than duplicated.
  - Pending ones that are no longer produced are marked stale.
- **Convergence without the store.** The matcher ignores historical records (losing duplicates,
  billing-preserved CHOW accounts) and accounts already flagged. So a run with an empty decision
  store proposes only the one change I rejected.

## Testing and validation

- **44 automated tests** (pytest, no network) cover the scraper, normalization, every matching
  scenario, each SOP branch, re-run rules, crash and retry, stale edits, end-to-end re-runs, and a
  headless UI test showing that Approve writes and Reject doesn't.
- **Hand classification.** The 35 locations were classified by hand from the raw data before any
  code was written. The pipeline's 29 proposals matched that list exactly.
- **Simulation.** `python -m bellhaven_sync simulate` applied every proposal to an in-memory copy of
  the CRM and re-ran: zero new proposals, with no writes to the real CRM.
- **After my review,** a read-only reconciliation of the live CRM confirmed:
  - 35/35 locations correct;
  - the 7 duplicates pointing to active survivors;
  - the 3 CHOW accounts preserved and linked;
  - the 2 flags in place;
  - no billing value changed;
  - no field changed outside the approved proposals.

## How I used AI tools

I used AI the way the brief encourages, and I stayed responsible for the decisions.

- **Claude (Anthropic) was my coding agent.** I gave it the brief and my constraints: keep the API
  token out of code and logs, write nothing to the CRM without my approval, follow the CHOW SOP
  exactly, and make re-runs safe. It explored the website and API, proposed the matching design,
  wrote the code, tests and documentation, set the project up on my Windows laptop, and applied the
  decisions I approved through the review app.
- **I checked the work and made the calls.** I reviewed the recommendations and the evidence behind
  the judgment calls (Kettering, Ashtabula, Marietta and Tiffin, Sandusky, the near-miss names),
  made each approve/reject decision (28 approved, 1 rejected), recorded the demo, and reviewed the
  final reconciliation and re-run results.
- **ChatGPT** helped me plan the workflow and phrase my instructions.

## Limitations

- Kettering's survivor was chosen by a tiebreak, not by hard evidence.
- Contacts on retired duplicates aren't moved to the survivor.
- Administrator and phone differences are used only as evidence, not synced.
- SQLite ties the job and the review app to one machine.
- The scraper is tailored to this site's HTML, with completeness checks as the safety net.

## What I'd build next

- Postgres plus a hosted review app with sign-in, so the job can run on any scheduler.
- Slack or email alerts for failed runs, circuit-breaker trips and CHOW items.
- Moving contacts off retired duplicates and syncing administrator names.
- Ownership-change signals beyond the website: state licensing and CMS data, press releases.
- Guarded batch actions for reviewers, such as bulk-approving High-confidence renames.

## Time spent

About 3.5 hours end to end: I registered at 7:42 PM and submitted at about 11:15 PM. That covers
the build, laptop setup, review, the demo recording and submission, working with AI assistance
throughout.
