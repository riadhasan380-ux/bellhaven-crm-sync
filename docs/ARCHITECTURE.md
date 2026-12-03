# Architecture

## Flow

```mermaid
flowchart LR
    subgraph Daily job (read-only, cron)
        W[Bellhaven website] -->|crawl all pages| S[scraper.py]
        C[(CRM API)] -->|GET accounts + contacts| M
        S -->|35 locations + completeness check| M[matcher.py]
        M -->|proposals + evidence + fingerprint| Q[(state.db)]
    end
    subgraph Review (human in the loop)
        Q --> A[app.py: Streamlit]
        A -->|Reject| Q
        A -->|Approve| E[executor.py]
        E -->|POST / PATCH + read-back| C
        E -->|journal each step| Q
    end
```

The two halves share nothing but `state.db`. The job can't write to the CRM (its client is
read-only), and the app writes only through the executor, after an explicit approval.

## Components

| Module | Responsibility | Key decisions |
|---|---|---|
| `scraper.py` | Find and parse every community | BFS over all internal pages, not just `/communities?page=N`: the homepage links a community the directory omits. Pagination follows links, so there's no page-number guessing (page 4 silently returns page 3). Counts are checked against "we serve N communities" and "N communities listed". |
| `normalize.py` | Comparable forms | Street suffixes and directions collapse to one token. Names compare loosely (`&`→and, centre→center) for *similarity only*; renames are detected on the raw name. |
| `matcher.py` | Decide what's true and what to change | Address is the primary key, name is supporting evidence. Survivor rule for duplicate clusters. Applies the CHOW SOP. Every proposal carries evidence, confidence and the exact ops to run. |
| `models.py` | Proposal + fingerprint | Fingerprint = hash of kind + location + target operations (excluding notes and the "expected current value" guards). |
| `store.py` | State | SQLite with a UNIQUE fingerprint. Tables: runs, proposals, decisions, executions. |
| `executor.py` | Apply one approved proposal | Journaled, resumable, conditional on expected values, read-back verified, CHOW post-checks. |
| `crm_client.py` | API access | Pagination; retries on 429/5xx for GET/PATCH only; `read_only` mode. |
| `app.py` | Reviewer UI | Grouped queue, change table (current → proposed), evidence, warnings, approve/reject, history, journal, reconciliation. |

## Proposal lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending: first produced by a run
    pending --> pending: produced again (evidence refreshed)
    pending --> stale: no longer produced (CRM or website changed)
    stale --> pending: produced again
    pending --> rejected: reviewer rejects (no CRM write)
    pending --> approved: reviewer approves
    approved --> applied: all steps + verification ok
    approved --> failed: a step failed (journal kept)
    failed --> approved: reviewer clicks Retry (finished steps are skipped)
    rejected --> [*]
    applied --> [*]
```

A run that produces a fingerprint already **approved/applied/rejected** doesn't re-queue it.
That's what "re-runs must not re-propose decided items" means in practice. If the website or
CRM changes so that the *target* values differ, the fingerprint changes too, and the item comes
back as a genuinely new proposal.

Applied changes also make the CRM agree with the website, so the next run produces nothing for
them. This doesn't rely on the store: `python -m bellhaven_sync simulate` shows that a run with an
empty store after applying everything produces zero proposals. Two things make that hold:
- the matcher ignores historical records (accounts with `duplicate_of_account` or
  `chow_current_account` set);
- accounts already flagged *Needs Review* aren't flagged again.

## CHOW execution (crash-safe)

```mermaid
sequenceDiagram
    participant R as Reviewer
    participant E as Executor
    participant J as Journal (state.db)
    participant C as CRM API
    R->>E: Approve CHOW proposal
    E->>J: completed steps? (resume point)
    E->>C: GET accounts under target parent at this address
    alt already exists (earlier attempt created it)
        E->>J: step 0 = reuse <id>
    else
        E->>C: POST new account (parent = Bellhaven)
        E->>J: step 0 = created <id>  (journaled immediately)
    end
    E->>C: GET old account, check chow_current_account still as reviewed
    E->>C: PATCH old.chow_current_account = <id>  (nothing else)
    E->>C: GET old + new, verify parent/name/status/revenue/AR untouched
    E->>J: verify ok, status = applied
```

Failure points and what happens on retry:
- **POST times out after the server created the account:** the retry finds it at step 0 and
  reuses it.
- **PATCH fails:** step 0 is already journaled, so the retry skips the create.
- **Someone edits the old account in between:** the expected-value guard stops the write (stale).

## Data model (state.db)

- `runs(id, started_at, finished_at, status, summary_json)`. The summary holds counts, scrape
  warnings and the per-location reconciliation table shown in the app.
- `proposals(id, fingerprint UNIQUE, kind, title, confidence, payload_json, status, first_run_id,
  last_run_id, …)`.
- `decisions(id, proposal_id, decision, reviewer, comment, decided_at)`.
- `executions(id, proposal_id, step, action, detail_json, ok, at)`. This is the API journal: the
  ids created, before/after values, and errors.

## What production would add

- Postgres instead of SQLite, so the job can run on GitHub Actions or any scheduler while
  reviewers use a hosted app with sign-in.
- Alerts (Slack or email) when a run fails, trips the circuit breaker, or queues High-risk items
  (CHOW, mass flags).
- Contact clean-up: move contacts off retired duplicates and sync administrator names.
- Website change detection (ETag or hash) to skip unchanged pages, and retries with jitter for
  larger portfolios.
