# Bellhaven → CRM ownership sync

My solution to Clipboard Health's Sales Operations Analyst take-home. It keeps the CRM's record
of which parent company owns each long-term care facility in line with what Bellhaven Senior
Living publishes on its website.

**Result on my sandbox CRM (Dec 2, 2026):**
- **Scrape:** 35 website communities against 121 CRM accounts.
- **Review:** 29 proposals; I approved and applied 28 and rejected 1.
- **Final CRM:** 35/35 locations reconciled, with billing history untouched on every original account.
- **Re-run:** nothing new proposed afterwards.

Details are in [WRITEUP.md](WRITEUP.md).

Each daily run:
1. **Scrapes** every community the website publishes (name, address, city, state, ZIP, care
   offerings, plus administrator and phone used as matching evidence).
2. **Matches** each location to CRM accounts by normalized address first, falling back to
   name + phone/administrator, and classifies it as one of: confident match, match that needs
   a fix, no CRM account yet, or CRM account under Bellhaven that is no longer on the website.
3. **Proposes** each fix (rename, address/ZIP fix, re-parent, CHOW, new account, duplicate,
   flag for review) with its evidence and a confidence level.
4. **Waits for a human.** A reviewer approves or rejects each proposal in a small Streamlit
   app. Only approved proposals are written to the CRM, through the API, and every write is
   read back and verified.

Re-runs are safe: decided proposals never come back unchanged, and an interrupted write
resumes without creating duplicate accounts.

## Quick start

Requires Python 3.10+.

```bash
git clone <this repo> && cd bellhaven-crm-sync
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # Windows: copy .env.example .env
# edit .env and set CRM_API_TOKEN=<your token>

python -m bellhaven_sync run  # scrape + match + queue proposals (read-only)
streamlit run app.py          # review queue at http://localhost:8501
```

### Windows: one-click scripts

Double-click these in File Explorer, in this order:

| Script | What it does |
|---|---|
| `setup_windows.bat` | Creates `.venv` (uses Anaconda's Python if present), installs requirements, runs the tests, asks you to paste the token into `.env`, then checks the token with a read-only API call. Log: `data\logs\setup.log` |
| `run_pipeline.bat` | The daily job (read-only). Output: `data\logs\last_run.txt` |
| `start_review_app.bat` | Starts the review app and opens http://localhost:8501 |
| `run_tests.bat` | Runs the test suite verbosely |

### Commands

| Command | What it does | Writes to CRM? |
|---|---|---|
| `python -m bellhaven_sync run` | Daily job: scrape, read CRM, match, queue proposals | No |
| `python -m bellhaven_sync check` | Dry run: print what would be proposed, store nothing | No |
| `python -m bellhaven_sync simulate` | Copies the CRM into memory, approves every proposal **on the copy**, re-runs, and reports whether it converges | No |
| `python -m bellhaven_sync status` | Queue counts and last run | No |
| `streamlit run app.py` | Review app; **Approve & apply** is the only path that writes | Only on approval |
| `pytest` | 44 tests, no network | No |

## Schedule

`deploy/crontab.txt` runs the job at 06:15 daily, wrapped in `flock` so two runs can't overlap.
The job only queues proposals; reviewers work the queue in the app. Cron fits better than
GitHub Actions here because the job and the review app share one SQLite decision store. Running on
Actions would first need that store moved to a hosted database (see *What I'd build next* in
WRITEUP.md).

## How the matching works

| Situation | Rule | Action |
|---|---|---|
| Same normalized street + (ZIP or city/state) | Strong match (addresses don't change on rebrands) | Compare fields |
| No address match, same city/state, near-identical name + phone or administrator, or phone + administrator | Fallback match (catches PO boxes, typos) | Compare fields |
| Similar name only | **Never a match**; shown as a "near miss" in the evidence | Create new account if nothing else matches |
| Several accounts at one address | Survivor rule: active → already under Bellhaven → billing history → administrator match → phone match → contacts → name similarity → lowest id | Losers: `duplicate_of_account` + Inactive |
| Matched, under the wrong parent | CHOW SOP (below) | Re-parent, or CHOW |
| Matched, wrong name/address/ZIP/care type/status | Website is the source of truth | Update fields |
| On the website, no CRM account | n/a | Create under Bellhaven |
| Under Bellhaven in CRM, not on the website | If another account at that address belongs to a new owner: CHOW link (billing history) or duplicate; otherwise | Status **Needs Review** + note (never guess a new owner) |

Normalization makes `1250 Northwest Franklin St` = `1250 NW Franklin Street`, `Rd W` = `Road West`,
`Pk` = `Pike`; care offerings map to the CRM picklist (`Short-Term Rehabilitation & Nursing` →
`Skilled Nursing`, `Memory Support` → `Memory Care`). Confidence is **High** when an address match
is corroborated by name, phone or administrator; otherwise it is **Medium**, and the app opens
the evidence automatically.

### CHOW billing SOP

Before any account changes parent:
- **Lifetime revenue > 0 AND outstanding AR > 0:** the account is left exactly as it is. A new
  account is created under the correct parent, and only `chow_current_account` is set on the old
  one. If the new owner's account already exists, it is linked instead of creating another.
- **Either value is 0:** the existing account is re-parented directly.
- **Missing or invalid values:** manual review (status Needs Review + note). The SOP is never
  guessed.

After a CHOW the executor re-reads both accounts and checks that the old account's parent,
name, status, revenue and AR are unchanged and that the new account sits under the right parent.

## Safety guarantees

- **Read-only pipeline.** The scheduled job uses a CRM client that raises on any write.
- **Human approval required.** Writes happen only in the executor, which refuses anything not
  approved.
- **Optimistic concurrency.** If a field changed since the reviewer saw it, the write stops
  ("stale") rather than overwrite someone else's edit.
- **Read-back verification.** Each write is re-read; any unexpected change to another field fails
  the step.
- **Crash-safe CHOW.** Steps are journaled, a created account's id is stored immediately, and a
  create first checks whether the account already exists. A retry never creates a second account.
- **Circuit breaker.** If more than 3 accounts *and* more than 30% of the portfolio would be flagged
  "not on website", the run aborts (a broken scrape looks like mass closures).
- **Completeness check.** The scraper crawls every internal page, so it also finds communities
  linked only from the homepage, and checks its count against the counts the site states. The
  "not on website" check is skipped when the scrape is incomplete.
- **Audit trail.** Every applied change appends a dated `[bellhaven-sync]` line to the account
  note (except billing-preserved CHOW accounts, which stay untouched). Decisions and API steps
  are kept in `data/state.db`.
- **Secrets.** The token lives only in `.env` (git-ignored) and is never logged.
- **Local-only review app.** Streamlit is bound to `localhost`, so other machines on the network
  can't reach an app that writes to the CRM.

## Project layout

```
app.py                      Streamlit review app (approve / reject / history / reconciliation)
bellhaven_sync/
  scraper.py                Crawl + parse the website; completeness checks
  normalize.py              Address / name / phone / care-type normalization
  matcher.py                Matching, classification, survivor rule, CHOW SOP, proposals + evidence
  models.py                 Proposal model + fingerprint (identity for re-run safety)
  store.py                  SQLite: runs, proposals, decisions, execution journal
  executor.py               Applies one approved proposal: idempotent, verified, resumable
  crm_client.py             API client (pagination, retries, read-only mode)
  pipeline.py               Daily job (read-only) + circuit breaker + logging
  fake_crm.py               In-memory CRM used by tests and `simulate`
  __main__.py               CLI
deploy/crontab.txt          Daily schedule
*.bat                       Windows one-click setup / run / review / test scripts
docs/ARCHITECTURE.md        Design notes and diagrams
tests/                      44 tests (scraper, matcher, store, executor, end-to-end, UI)
```

## Screenshots

Review queue: each proposal shows the current CRM value next to the proposed value, plus the evidence and warnings.
![Review queue](docs/screenshots/review-queue.png)

Reconciliation before review: every website location and its classification.
![Reconciliation](docs/screenshots/reconciliation.png)

After review: the queue is empty, and the reconciliation shows 34 confident matches. The one
remaining fix is the Ashtabula billing-address change I rejected, and the 2 accounts no longer on
the website are flagged.
![After review](docs/screenshots/after-review.png)

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design, and [WRITEUP.md](WRITEUP.md) for
results and decisions.
