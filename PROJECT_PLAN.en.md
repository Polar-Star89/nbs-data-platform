# NBS Macro-Economic Data Platform Design & Plan

[中文](项目设计与计划.md) · [Back to README](./README.en.md) · [Status Overview](#workflow) · [Phased Plan](#roadmap) · [Global Rules](#rules) · [Historical rules and evidence](TASK_ACCEPTANCE_HISTORY.en.md)

<a id="current-plan"></a>

## 1. Overall Design

### Current implementation and acceptance scope

The local bilingual UI supports table selection, manual and scheduled collection, resuming tasks and previewing source data. Each fetch covers all available periods, regions and indicators. Preview filters affect only the display.

The current release archives raw JSON under `data/archive/` and uses SQLite for tasks, indexes and imported data. The CLI archives by default. Add `--import` to clean and import.

As of 2026-12-30, Stage A passed for samples only and N01 passed backup and restore checks. N07 verification takes priority. New work on N02 is paused. N03–N05 and N08 need changes, N06 has yet to start and N09 is deferred.

### Target architecture with four layers

Develop and verify the system locally first. The same system will then run in the cloud, collect directly from NBS and serve authorized queries and CSV exports through the same Web interface. PostgreSQL will handle all runtime database storage. Raw JSON files stay in a separate archive.

![Four-layer target architecture. Blue arrows show calls and green arrows show data flow.](docs/architecture.en.svg)

Blue arrows show calls and green arrows show data flow. The Web API authenticates users and checks permissions for each action in the unified UI. Python handles scheduling and collection, cleaning and governance, and data services. After migration, SQLite serves only as a historical reference. The design requires no administrator uploads, read-only cloud replica or second UI.

### Target workflow

```mermaid
flowchart TD
  web["Unified Web UI"] --> api["Web API authentication and authorization"]
  api --> selectTables["Select tables and save plans"]
  selectTables --> start["Manual or scheduled collection"]
  start --> visit["Visit the NBS website"]
  visit --> save["Save raw JSON"]
  save --> complete{"Collection complete?"}
  complete -->|No| retry["Retry missing parts"]
  retry --> visit
  complete -->|Yes| clean["Clean and standardize"]
  clean --> units{"Units clear?"}
  units -->|No| review["Authorized issue review and unit evidence"]
  review -->|Recheck| units
  units -->|Yes| convert["Convert to common units"]
  convert --> verify{"All four accuracy checks passed?"}
  verify -->|No| fail["Log the reason and retain previous data"]
  verify -->|Yes| merge["Merge data"]
  merge --> add["Insert new values"]
  merge --> update["Apply official revisions automatically"]
  merge --> keep["Keep historical values when absent"]
  add --> db[("PostgreSQL")]
  update --> db
  keep --> db
  fail --> issues["Review issues and record actions"]
  api -->|Review permission| issues
  api -->|Query permission| query["Data services"]
  db -->|Read| query
  query --> view["Filter, view details and export CSV with permission"]
```

<a id="workflow"></a>

### Status Overview

The ten-category snapshot lists 665 tables. Of 101 archived tables, Stage A accepted and imported 82 with 296,194 numbers. Another 19 annual population tables await import. Offline sample checks do not establish site-wide accuracy. [Inventory and tests](TASK_ACCEPTANCE_HISTORY.en.md#snapshot)

| Scope | Overall Progress (as of 2026-12-30) |
|---|---|
| Phases 0–4 (38 feature rows) | **Complete 4** · **Implemented, verification pending 3** · **Needs changes 13** · **Not started 4** · **Deferred 14** (Phase 1 is current priority; Phase 1 covers full-site catalog and small-sample data verification only, while full-site data collection runs in Phase 4. Note: `N02`–`N05` and `N07` consolidate `A02`/`A06`/`A10`/`A14` and `B01`–`B04`/`B08`–`B09`; `B01`–`B03` passed earlier baseline checks and require retesting in the new DB) |

**Unified status labels** (any change requires fresh acceptance; click IDs for task details or historical evidence):

- **Complete**: Development and acceptance passed for the stated scope; changes require fresh acceptance.
- **Implemented, verification pending**: Implemented and exercised in simulated tests; real-browser, real wall-clock, or live-environment checks remain.
- **Needs changes**: Existing capability requires updates or new additions under the redesign (some additions have not started).
- **Not started**: Development has not begun.
- **Deferred**: Scheduled for a later phase or after core indicators are selected.

<a id="roadmap"></a>

## 2. Phased Development Plan

Phases follow the system architecture and business workflow order: **Phase 0 (Foundation) → Phase 1 (Current Priority: Full-Site Catalog & Collection) → Phase 2 (Cleaning, Conversion & Import) → Phase 3 (Local Viewing, Issue Management & Export) → Phase 4 (Full-Site Collection & Cloud Service, Later / Deferred)**.

---

### Phase 0: Foundation & Safety Baseline (Backup, Runtime, Task System)

#### ① Phase Goal

Solidify local backups, runtime environment, task controls, shared APIs, and settings so subsequent phases build on a recoverable baseline and stable task infrastructure.

#### ② Mapped Workflow Nodes

The Web UI and API use shared Python task controls. N01 acceptance covers legacy files only. Before N02 cutover, back up and restore PostgreSQL and the JSON archive together. Retest task resumption, logs, indexes and source links.

#### ③ Feature Table

| ID | Status | Existing Capability | Changes / Work Required | Acceptance Criteria |
|---|---|---|---|---|
| <a id="n01"></a>N01 Backup and restore | Complete | On 2026-12-30, full backup was restored to a separate directory; original, backup, and restored copy each contained 930 files with identical relative paths, sizes, and SHA-256 checksums; all 4 restored databases passed integrity checks with 0 foreign key violations; original directory unchanged | Retain accepted baseline. **Risk note**: same-disk backup cannot protect against whole-disk failure; add off-disk or off-site backups as needed | All three file sets match with zero diffs; all 4 DBs pass integrity checks with 0 foreign key violations; changing backup media or target requires fresh acceptance |
| <a id="a01"></a>[A01](TASK_ACCEPTANCE_HISTORY.en.md#a01) Runtime and CLI | Complete | Help text, argument validation, and dependency installation accepted | Retain | No arguments show help; invalid arguments exit 2 without writes |
| <a id="a07"></a>[A07](TASK_ACCEPTANCE_HISTORY.en.md#a07) Task management | Complete | Persistent tasks, queue, logs, pause/resume, stop, and failed-table retry accepted | Retain | History survives restart; no new requests while paused; retrying failed tables does not double count |
| <a id="a08"></a>[A08](TASK_ACCEPTANCE_HISTORY.en.md#a08) Shared API | Needs changes | Preflight, async task IDs, query/controls, and single-task fetch lock implemented | Wire all four automated accuracy checks uniformly across CLI, web UI, and scheduled entry points during Phases 1–2 | Identical inputs return identical scope and decisions; errors pinpoint invalid fields; re-verify after changes |
| <a id="a09"></a>[A09](TASK_ACCEPTANCE_HISTORY.en.md#a09) Six bilingual pages | Implemented, verification pending | All six pages connected to backend and exercised in a simulated browser | Complete real-browser end-to-end verification per the [six-page workflow](TASK_ACCEPTANCE_HISTORY.en.md#web-flow) | Run all six pages in a real browser; language switches preserve selections, drafts, and tasks without resubmission |
| <a id="a12"></a>[A12](TASK_ACCEPTANCE_HISTORY.en.md#a12) Task monitor | Implemented, verification pending | Auto-refresh, controls, and logs passed simulated UI tests | Reload and exercise controls in a real browser | After real-browser reload, target task, status totals, failure reasons, and control outcomes match |
| <a id="a15"></a>[A15](TASK_ACCEPTANCE_HISTORY.en.md#a15) Settings | Implemented, verification pending | Storage paths, language, fill or refresh, pacing, retries, logging, and reset implemented | Real-browser sign-off: test invalid inputs, restarts, and folder changes; access-limit stops (401/403/429) remain simulated only | Old files and running tasks stay intact; invalid inputs blocked; access-limit stops cannot be disabled |

#### ④ Phase Exit Criteria

- `N01`, `A01`, and `A07` remain accepted with intact backups, CLI, and task control.
- `A09`, `A12`, and `A15` pass real-browser verification rather than relying only on simulated tests.
- `A08` foundation stays available; unified integration of the four accuracy checks completes and is re-verified with Phases 1–2.

---

### Phase 1: Full-Site Catalog & Collection (Current Priority)

#### ① Phase Goal

Verify full-site catalog discovery, hierarchical display, table selection, online read-only update checks, whole-table fetching, raw archiving, and completeness checks. **The catalog must cover the full site in this phase; table data uses small samples only for verification (full-site data collection runs in Phase 4).**

#### ② Mapped Workflow Nodes

Business workflow: `Select tables → Manual or scheduled collection → Visit the NBS website → Save raw JSON → Collection complete? → Retry missing parts`.

#### ③ Feature Table

| ID | Status | Existing Capability | Changes / Work Required | Acceptance Criteria |
|---|---|---|---|---|
| <a id="n07"></a>N07 Full-site catalog (revising <a id="a02"></a>[A02](TASK_ACCEPTANCE_HISTORY.en.md#a02), <a id="a10"></a>[A10](TASK_ACCEPTANCE_HISTORY.en.md#a10)) | Needs changes | Automatic discovery (default `CATALOG_CATEGORIES = None`), resumable batches (`--resume`) and stale catalog warnings have landed. Tree search, select all, invert, clear, deduplication and saved plans exist | Estimate requests with Industry first. Obtain approval before site-wide verification. Check hierarchy, coverage, latest periods, unread folders and change notices. Never auto-expand saved plans | Locate cigarette and related tables; parent paths, deduplication, unread folders, and change notices are accurate; selections match actual whole-table lists; preview filters never shrink fetch scope; plans persist after restart and deleting a plan keeps data; small-sample test passes |
| <a id="a03"></a>[A03](TASK_ACCEPTANCE_HISTORY.en.md#a03) Whole tables | Complete | Six-database samples covered available indicators, regions, and periods with save-only support | Retain (note: 401/403/429 access-limit stops have only been simulated; verify if encountered live) | Fetch selected whole tables only, respect pacing and retry limits, stop on access limits, and preserve raw archives on import failure |
| <a id="a04"></a>[A04](TASK_ACCEPTANCE_HISTORY.en.md#a04) Raw archive | Needs changes | Responses, request parameters, timestamps, versions, response digests, and rebuildable index exist | Add checksum for the version file itself and per-cell source locations (coordinated with `N02`) | File tampering or swapped sources are detected; offline index rebuild still traces back to source cells |
| <a id="a05"></a>[A05](TASK_ACCEPTANCE_HISTORY.en.md#a05) Completeness | Needs changes | Batch, corruption, dimension gap, and unknown checks exist | Add expected-cell inventory and gap classification (coordinated with `N02` and `N07`) | Missing regions or periods are pinpointed and rejected; old values never mask current missing cells |
| <a id="a11"></a>[A11](TASK_ACCEPTANCE_HISTORY.en.md#a11) Preflight confirmation | Needs changes | Reuse, fetch, and unknown counts exist; force refresh requires confirmation | Simplify preview summary and integrate with `N08` update checks | Cancellation creates no task; double confirmation starts only once; previews and checks never write to the DB |
| <a id="a16"></a>[A16](TASK_ACCEPTANCE_HISTORY.en.md#a16) Schedules and versions | Needs changes | Weekly/monthly rules, overlap guards, catalog changes, and version diffs implemented (simulated-clock verified only) | Share checks with `N04` and `N08`, and verify at least one real wall-clock scheduled run | Reconcile before/after sources, retain old data on failure, prevent overlapping runs; real scheduled trigger passes |
| <a id="n08"></a>N08 Online read-only check & summary | Needs changes | Local preflight distinguishes reuse, fetch, and unknown, with no online read-only update check yet | Extend local preflight to read-only online checks with simplified summary of additions, revisions, backfill, and quality; state clearly when unchanged | Preview matches actual fetch for the same source version without DB writes; consistent decisions across entry points; simulated unreachable pages mark pending and mismatches stop the batch |

#### ④ Phase Exit Criteria

- Default discovery covers all categories and the full-site catalog reads cleanly with resume support, full hierarchical display, and no auto-expansion of saved plans.
- Small-sample whole-table collection passes version-file checksums, cell locations, and completeness verification.
- `N08` performs read-only checks without writes and stops/flags simulated faults; `A16` completes at least one real wall-clock run.

---

### Phase 2: Cleaning, Conversion & Import

#### ① Phase Goal

Build one cleaned dataset per source table in PostgreSQL, implement traceable period-based unit conversion per official notes, replace whole-table shrinkage blocking with cell-level merging and revision logs, wire all four automated accuracy checks into every entry point, and migrate/verify the 82 historical sample tables plus 19 annual population tables.

#### ② Mapped Workflow Nodes

Read archived JSON and review ambiguous units with supporting evidence. After conversion, merge into PostgreSQL only when all four checks pass. Otherwise record the cause, retain previous data and flag the issue for review.

#### ③ Feature Table

| ID | Status | Existing Capability | Changes / Work Required | Acceptance Criteria |
|---|---|---|---|---|
| <a id="n02"></a>N02 Unified PostgreSQL storage (revising <a id="b09"></a>[B09](TASK_ACCEPTANCE_HISTORY.en.md#b09)) | Needs changes | SQLite import, provenance tracking, and `T06` baseline exist; **new development has not started and is currently paused** | Record request parameters, timestamps, and file checksums per batch; stage and verify in PostgreSQL with one cleaned dataset per table containing `value`, `unit`, `raw_value`, `raw_unit`, `formula`, `status`, `note`, and source cell locations (retest `B01`–`B03` baseline in new DB) | All entry points work with legacy databases disabled. Reimports produce no duplicates; file tampering or swapped sources are detected; bidirectional traceability to raw cells |
| <a id="n03"></a>N03 Historical unit conversion (revising <a id="b01"></a>[B01](TASK_ACCEPTANCE_HISTORY.en.md#b01), <a id="b02"></a>[B02](TASK_ACCEPTANCE_HISTORY.en.md#b02), <a id="b03"></a>[B03](TASK_ACCEPTANCE_HISTORY.en.md#b03), <a id="b04"></a>[B04](TASK_ACCEPTANCE_HISTORY.en.md#b04), <a id="b08"></a>[B08](TASK_ACCEPTANCE_HISTORY.en.md#b08)) | Needs changes | `B01` (periods, T03), `B02` (regions, T04), and `B03` (values, T05) passed earlier baseline and need retesting in new DB; `B04`/`B08` have basic unit detection | Convert by period per official notes: do not convert index bases or automatically convert weight to volume. Pilot Industrial Product Output first: **cigarettes 2003 `3,580.86` 万箱 × `5` = `17,904.30` 亿支; keep original from 2004 onward**. Flag all 217 unit conflicts as `needs_review` | Test zero, negatives, decimals, wrong factors, and effective years; repeat runs agree; independent `Decimal` recalculation shows zero diff; never guess undocumented factors |
| <a id="n04"></a>N04 Cell-level merge (revising <a id="a06"></a>[A06](TASK_ACCEPTANCE_HISTORY.en.md#a06)) | Needs changes | `A06` reuses verified batches, refetches damaged batches in unfinished versions, and preserves old data on failure; **existing shrinkage guard is still active** | Replace shrinkage guard with staged per-table transactional commit: insert new values, auto-apply official revisions that pass all four checks with old/new value and source logs, and retain previous values on absence; never merge distinct IDs automatically | Test additions, unchanged values, large-scale revisions, absences, and interrupted writes; roll back on failure; resumed and uninterrupted runs match; UI separates batch completeness from merged coverage |
| <a id="n06"></a>N06 Migration and verification | Not started | 82 tables with 296,194 values accepted in old DB; 19 annual population tables await import | Rebuild new DB from raw JSON while preserving old DB and flagged list; migrate 82 tables and verify/include 19 separately; inject shifted, duplicate, missing, extra, blank-to-zero, and altered cells | Zero diff across all 296,194 raw values in 82 tables; all 19 tables verified before inclusion; all 6 injected fault classes are pinpointed and blocked |

**N02 migration scope.** [tasks.py](tasks.py), [index.py](index.py) and [database.py](database.py) currently use `tasks.db`, `index.db` and `nbs_v2.db` respectively. PostgreSQL will store the catalog, indexes, tasks and logs, plans and schedules, staged and cleaned data, provenance and revisions, issue reviews, accounts and permissions. N06 rebuilds data from JSON and uses legacy SQLite only for migration comparisons.

#### ④ Phase Exit Criteria

- `N02` schema and provenance tracking are complete; `B01`–`B03` are re-verified in the new DB.
- `N03` cigarette pilot and boundary tests pass; all 217 unit conflicts remain flagged `needs_review`.
- `N04` replaces shrinkage blocking and passes insert/revision/absence/rollback tests.
- All four automated accuracy checks below run across every entry point; `N06` migration and all 6 fault-injection tests pass.

<a id="accuracy-check"></a>

#### Four Automated Accuracy Checks (Required for Every Batch)

The web UI, CLI, scheduled jobs, resumes, retries, imports, and migrations run the same automated checks. All four must pass for a batch to count as complete. **They verify fidelity to NBS data and cannot guarantee that NBS source data itself is error-free.**

1. **Coverage (N02, N07).** Derive expected indicator, region, and period combinations from the official catalog and dimension ranges for each selected whole table. Distinguish numbers (including zero), source blanks or placeholders, data unavailable from NBS, fetch gaps, processing omissions, and unknowns. Record evidence. Missing required cells or unexplained gaps block acceptance even if old values exist.
2. **Import reconciliation (N02, N06).** Parse raw JSON independently of the importer. Match each source cell in both directions against staged `raw_value`, source version, and location in the response, keyed by source database, table, indicator, region, and period. Allow zero duplicate keys, misaligned, missing, or extra cells, value discrepancies, or source mismatches.
3. **NBS page sampling (N07, N08).** Randomly sample at least 20 numbers per batch across available tables, regions, and periods. Check all if fewer than 20. Record the page URL, filters, time, displayed value, and raw value for each cell. An API recheck cannot replace the page. Mark unverifiable checks as pending and withhold approval. Stop the batch and investigate the first discrepancy.
4. **Unit conversion (N03).** Use NBS indicator notes to identify historical units and applicable periods. Independently recompute each result with `Decimal` from the raw value and documented formula. Check `value`, unit, and status. If evidence is insufficient or conflicting, retain the raw value and mark `needs_review` without guessing a factor.

**Automated report requirements.** Each batch reports scope, sources, expected and actual counts, gap categories, differences, page samples, conversions, pending items, and reasons for applying or blocking.

---

### Phase 3: Local Viewing, Issue Management & Export

#### ① Phase Goal

Provide multi-dimensional querying over the cleaned PostgreSQL DB, Chinese-readable CSV exports matching the UI, separated overview metrics, batch reports with four-check evidence, unified issue/pending-review management, and a 30-day recycle bin.

#### ② Mapped Workflow Nodes

The unified UI calls data services through the Web API with permission checks. Services read PostgreSQL and return details or CSV. Reviewers resolve issues and record evidence in the same UI.

#### ③ Feature Table

| ID | Status | Existing Capability | Changes / Work Required | Acceptance Criteria |
|---|---|---|---|---|
| <a id="n05"></a>N05 Data viewer & export (revising <a id="a14"></a>[A14](TASK_ACCEPTANCE_HISTORY.en.md#a14)) | Needs changes | `A14` restores versioned headers, raw values, units, notes, and sources with local filters and paging | Query cleaned PostgreSQL data through data services: filter by table, indicator, region, and period, and export CSV; clearing filters restores full table without contacting NBS or shrinking scope | CSV preserves readable Chinese text; row counts, values, units, and status match the web UI exactly |
| <a id="a13"></a>[A13](TASK_ACCEPTANCE_HISTORY.en.md#a13) Overview | Needs changes | Index-based deduplicated coverage, exceptions, and task links | Separate archived, imported, and quality-passed counts; verify denominators and last success times; distinguish empty state from zero | Counts match underlying index/new DB, denominators are explicit, and empty never renders as 0 |
| <a id="a17"></a>[A17](TASK_ACCEPTANCE_HISTORY.en.md#a17) Batch reports | Needs changes | 8, 30, and 82 tables accepted with version, request, and diff reports (failed-table retries simulated only) | Add evidence for all four accuracy checks with `N06` and `N08`; run live test of failed-table retry | Reconcile selected tables, estimated requests, and four-check evidence; stale reports cannot replace current batch |
| Issue & pending-review management | Not started | Only scattered logs and flagged lists exist; no unified UI yet | Centralize unit conflicts (e.g., 217 items), missing cells, and page-verification anomalies with resolution notes and review status | Filterable by issue type and traceable to table/cell; audit trail preserved without altering raw drafts |
| Recycle bin | Not started | No recycle bin yet (legacy flow moved abandoned versions to `abandoned/`) | Move deleted tables to recycle bin, auto-purge after 30 days, support restore and recollection, and purge corresponding raw drafts upon expiry | Verify delete, recovery within 30 days, expiry purging both data and raw drafts, and recollection using test data only |

#### ④ Phase Exit Criteria

- Multi-dimensional viewing and Chinese-readable CSV export match the UI without contacting NBS or narrowing collection scope.
- Overview separates archived, imported, and quality-passed counts; batch reports contain complete four-check evidence and live failed-table retry passes.
- Issue management is usable; recycle bin passes the full test-data lifecycle (`delete → restore → expire & purge raw drafts → recollect`).

---

### Phase 4: Full-Site Collection & Cloud Service (Later / Deferred)

#### ① Phase Goal

Start full-site collection only after Phases 1–3 pass. For N09, deploy the locally verified system to the cloud once collection is stable, costs are approved, regional connectivity is confirmed and the go-ahead is given.

#### ② Mapped Workflow Nodes

Python in the cloud collects directly from NBS, archives responses and merges validated data into PostgreSQL. The unified UI reuses N05 queries and CSV exports.

#### ③ Feature Table

| ID | Status | Existing Capability | Changes / Work Required | Acceptance Criteria |
|---|---|---|---|---|
| Formal full-site data collection | Not started | 665-table ten-category snapshot, 101 archived (82 imported, 19 awaiting import); Phase 1 uses small samples for table data | **Start only after Phases 1–3 all pass acceptance**; run full-site collection and import using the approved full catalog and all four automated accuracy checks | Full batch completes and passes all four checks with complete batch report; exceptions tracked separately |
| <a id="n09"></a>N09 Deploy the same system in the cloud | Deferred | [server.py](server.py) listens locally only. Cloud account authorization is pending | Run manual and scheduled collection, archiving, review and import in the cloud. The Web API authenticates and authorizes each request. Only administrators can manage accounts and delete data. Staff can only query, see update times and download CSV in the bilingual UI | Test collection through export from both locations. Revocation takes effect immediately. Direct requests cannot bypass collection, review, edit or delete restrictions. Preserve prior data on failure and verify database and archive recovery |
| <a id="governance"></a><a id="b05"></a>[B05](TASK_ACCEPTANCE_HISTORY.en.md#b05) Indicator dictionary | Deferred | Not started | Build after core indicators are selected | Trace definitions and source by ID |
| <a id="b06"></a>[B06](TASK_ACCEPTANCE_HISTORY.en.md#b06) Classification | Deferred | Not started | Build after core indicators are selected | No cycles or orphans; list unclassified items |
| <a id="b07"></a>[B07](TASK_ACCEPTANCE_HISTORY.en.md#b07) Cross-table mapping | Deferred | Not started | Build after core indicators are selected | Keep distinct IDs separate and record comparability |
| <a id="b10"></a>[B10](TASK_ACCEPTANCE_HISTORY.en.md#b10) Combined queries | Deferred | Not started | Build after core indicators are selected | No page gaps or duplicates; distinguish frequency and definition |
| <a id="c01"></a>[C01](TASK_ACCEPTANCE_HISTORY.en.md#c01) Quality rules | Deferred | Not started | Build after core indicators are selected | Record versions, scope, and reasons |
| <a id="c02"></a>[C02](TASK_ACCEPTANCE_HISTORY.en.md#c02) Completeness & gaps | Deferred | Not started | Build after core indicators are selected | Distinguish source and processing gaps by cell |
| <a id="c03"></a>[C03](TASK_ACCEPTANCE_HISTORY.en.md#c03) Cross-table checks | Deferred | Examples exist in `review.py`; indicator logic checks excluded this cycle | Revisit when core indicators require it | Not a prerequisite for current phases |
| <a id="c04"></a>[C04](TASK_ACCEPTANCE_HISTORY.en.md#c04) Definitions | Deferred | Not started | Build after core indicators are selected | Record effective periods and prevent unapproved joins |
| <a id="c05"></a>[C05](TASK_ACCEPTANCE_HISTORY.en.md#c05) Lineage | Deferred | Not started | Build after core indicators are selected | Trace between source and result both ways |
| <a id="c06"></a>[C06](TASK_ACCEPTANCE_HISTORY.en.md#c06) Version differences | Deferred | `A16` compares versions | Later distinguish source revisions from rule changes | Clear attribution of diff sources |
| <a id="c07"></a>[C07](TASK_ACCEPTANCE_HISTORY.en.md#c07) Issue tracking | Deferred | Phase 3 covers basic local issue handling | Expand to full workflow later | Record issues, actions, and reviews |
| <a id="c08"></a>[C08](TASK_ACCEPTANCE_HISTORY.en.md#c08) Quality UI | Deferred | Not started | Build after core indicators are selected | Match bilingual details to reports |
| <a id="c09"></a>[C09](TASK_ACCEPTANCE_HISTORY.en.md#c09) Data service | Deferred | Not started | Build after core indicators are selected | Match API pages, versions, and results to storage |

#### ④ Phase Exit Criteria

- Formal full-site data collection completes and passes all four accuracy checks and batch report verification.
- If `N09` starts, verify direct cloud collection, issue review, retention on failure, authorized access from both locations, account revocation, blocked unauthorized actions and UI/CSV parity.
- `B05`–`B07`, `B10`, and `C01`–`C09` are scoped and accepted separately once core indicators are selected.

<a id="rules"></a>

## 3. Global Core Rules

| Item | Rule |
|---|---|
| Raw drafts | Downloaded NBS JSON files remain unchanged forever for verification and re-cleaning. They are only purged together when a deleted table expires |
| Single-table DB schema | Each table has only one copy of cleaned data. Each row records `value` (for analysis), `unit`, `raw_value` (official NBS value), `raw_unit`, `formula`, `status` (`original` / `unit_converted` / `needs_review`), and `note` |
| Early data | If the official NBS site does not return it this time, keep and use it as usual, noting which fetch it came from. Only deactivate data confirmed to be withdrawn by the official site |
| Numeric updates | During an actual update, use the latest explicit number published by NBS for the same source database, table, indicator, region and period. After cleaning and all four checks pass, apply it automatically and log the previous value. Changes to zero, sign changes, changes by any factor and large-scale revisions require no manual approval |
| No new number | For absent results, blanks, "--", text or fetch failures, keep the previous value and source and record the reason. Revision and missing rates never freeze a table. Completeness checks still apply |
| Units | Automatically convert to the indicator's latest unit. For conflicting units, do not convert yet; store the official raw value in `value`, mark `needs_review`, and wait for Project Lead confirmation |
| Scope / Caliber | Calculate only when an official formula or coefficient exists. Otherwise, leave numbers unchanged and record in `note` from which year the scope differs |

## 4. Out of Scope for Now & Historical References

### Out of Scope for Now

- Cross-checks against statistical bulletins, cross-checks against statistical yearbooks and logical consistency checks between indicators are out of scope. None is a prerequisite for development or acceptance.
- Collection and queuing across devices and recording collectors.
- B05–B07, B10, and C01–C09 from the original plan (indicator dictionary, quality checks, data retrieval API, etc.), deferred until the Project Lead selects core indicators.
- Cigarette market analysis, forecasting, and business models; mobile apps.

### Historical References

<a id="stage-a"></a>[Stage A](TASK_ACCEPTANCE_HISTORY.en.md#stage-a) · <a id="stage-a-check"></a>[Verification](TASK_ACCEPTANCE_HISTORY.en.md#stage-a-check) · <a id="web-flow"></a>[UI workflow](TASK_ACCEPTANCE_HISTORY.en.md#web-flow) · <a id="mapping"></a>[Mapping](TASK_ACCEPTANCE_HISTORY.en.md#mapping) · <a id="history"></a>[Acceptance](TASK_ACCEPTANCE_HISTORY.en.md#history) · <a id="t01"></a>[T01](TASK_ACCEPTANCE_HISTORY.en.md#t01) · <a id="t02"></a>[T02](TASK_ACCEPTANCE_HISTORY.en.md#t02) · <a id="t03"></a>[T03](TASK_ACCEPTANCE_HISTORY.en.md#t03) · <a id="t04"></a>[T04](TASK_ACCEPTANCE_HISTORY.en.md#t04) · <a id="t05"></a>[T05](TASK_ACCEPTANCE_HISTORY.en.md#t05) · <a id="t06"></a>[T06](TASK_ACCEPTANCE_HISTORY.en.md#t06)
