# NBS Macro-Economic Data Platform Design & Plan

[中文](项目设计与计划.md) · [Back to README](./README.en.md) · [Platform status](#workflow) · [Roadmap](#roadmap) · [Historical rules and evidence](TASK_ACCEPTANCE_HISTORY.en.md)

<a id="current-plan"></a>

## Current Plan: Platform Status and Scope

As of 2026-12-30, Stage A passed within its sample scope and N01 backup and restore passed acceptance. N02 needs changes and is paused before new development begins. N03–N05 and N07–N08 require changes to existing features. Their additions have not started. N06 has not started. N09 cloud services remain deferred.

### 1. Overall Design

The local UI manages whole-table collection, archiving and preview. The CLI saves by default and cleans and imports with `--import`. The redesign will verify, convert and merge locally. Only a verified read-only copy will later be uploaded. The cloud will not contact NBS.

Keep Python, SQLite and the local UI. Deferred hosting would use Lightsail, Flask, Caddy and SSH. Consider PostgreSQL only for multiple writers, collection machines or cloud servers.

#### System Architecture

```mermaid
flowchart TD
  source["National Bureau of Statistics website"]
  subgraph localPC["Local computer"]
    fetch["Collection module"] --> raw[("Raw JSON")]
    raw --> clean["Cleaning and validation"]
    clean --> db[("SQLite")]
    db --> view["View and export"]
    admin["Local admin interface"] --> fetch
    admin --> view
    admin --> issues["Issue management"]
    issues <--> clean
  end
  subgraph cloud["AWS cloud server"]
    copyDB[("Read-only SQLite copy")] --> portal["Staff portal"]
    accounts["Accounts and permissions"] --> portal
  end
  source --> fetch
  db -->|Administrator upload| copyDB
  portal --> staff["Staff view, filter and download CSV"]
```

#### Business Workflow

```mermaid
flowchart TD
  selectTables["Select tables"] --> start["Manual or scheduled collection"]
  start --> visit["Visit the NBS website"]
  visit --> save["Save raw JSON"]
  save --> complete{"Collection complete?"}
  complete -->|No| retry["Retry missing parts"]
  retry --> visit
  complete -->|Yes| clean["Clean and standardize"]
  clean --> units{"Units clear?"}
  units -->|No| review["Confirm units manually"]
  review -->|Recheck| units
  units -->|Yes| convert["Convert to common units"]
  convert --> verify{"Accuracy checks passed?"}
  verify -->|No| fail["Log the reason and retain previous data"]
  verify -->|Yes| merge["Merge data"]
  merge --> add["Insert new values"]
  merge --> update["Apply official revisions automatically"]
  merge --> keep["Keep historical values when absent"]
  add --> localDB[("Local SQLite")]
  update --> localDB
  keep --> localDB
  localDB --> view["View, filter and download CSV locally"]
  localDB --> upload["Administrator confirms and uploads"]
  upload --> cloudDB[("Cloud database")]
  cloudDB --> login["Staff sign in"]
  login --> exportCSV["View, filter and download CSV"]
```

<a id="workflow"></a>

#### From Settings to Viewing Results

The ten-category snapshot lists 665 tables. Of 101 archived tables, Stage A accepted and imported 82 with 296,194 numbers. Another 19 annual population tables await import. Offline sample checks do not establish site-wide accuracy. [Inventory and tests](TASK_ACCEPTANCE_HISTORY.en.md#snapshot)

Completion applies only to the accepted scope. Changes require fresh acceptance. IDs link to task details or historical evidence.

| Step | Status | Existing capability | Change or retain and verify |
|---|---|---|---|
| [N01](#n01) Backup and restore | Complete | Full backup restored to a separate directory | All three file sets matched and all four restored databases passed checks |
| [N02](#n02) New local database | Needs changes | SQLite import and provenance tracking exist | New development has not started. Work is paused |
| <a id="a01"></a>[A01](TASK_ACCEPTANCE_HISTORY.en.md#a01) Runtime and CLI | Complete | Help, argument validation and installation passed | Retain. No arguments show help. Invalid arguments exit 2 without writes |
| <a id="a09"></a>[A09](TASK_ACCEPTANCE_HISTORY.en.md#a09) Six bilingual pages | Implemented, verification pending | Six pages connected to backend and exercised in a simulated browser | Run all six in a real browser. Language changes preserve selections, drafts and tasks without resubmission |
| <a id="a15"></a>[A15](TASK_ACCEPTANCE_HISTORY.en.md#a15) Settings | Implemented, verification pending | Storage, language, fill or refresh, pacing, retries, logging and reset implemented | Verify invalid input, restart and folder changes. Preserve old files and running tasks. Access-limit stops remain mandatory |
| <a id="a13"></a>[A13](TASK_ACCEPTANCE_HISTORY.en.md#a13) Overview | Needs changes | Index-based coverage, exceptions and task links | Separate archived, imported and verified counts. Check denominators and last success. Distinguish empty from zero |
| <a id="a02"></a>[A02](TASK_ACCEPTANCE_HISTORY.en.md#a02) Six catalogs | Needs changes | Hierarchy, IDs and versions saved for ten categories | [N07](#n07) expands coverage. Check parent paths, deduplication and unread folders |
| <a id="a10"></a>[A10](TASK_ACCEPTANCE_HISTORY.en.md#a10) Selection and plans | Needs changes | Tree search, select all, invert, clear, deduplicate and manage saved plans | [N07](#n07) adds coverage and latest periods. Persist plans across restarts, flag catalog changes and keep data on plan deletion |
| <a id="a11"></a>[A11](TASK_ACCEPTANCE_HISTORY.en.md#a11) Preflight | Needs changes | Reuse, fetch and unknown counts available. Refresh requires confirmation | [N08](#n08) simplifies preview. Cancellation creates no task, double confirmation starts one and previews never write to the DB |
| <a id="a16"></a>[A16](TASK_ACCEPTANCE_HISTORY.en.md#a16) Schedules and versions | Needs changes | Weekly and monthly rules, overlap guards, catalog changes and version diffs implemented | Share checks with [N04](#n04) and [N08](#n08). Verify source history, retention on failure and no duplicate runs |
| <a id="a08"></a>[A08](TASK_ACCEPTANCE_HISTORY.en.md#a08) Shared API | Needs changes | Preflight, async IDs, query, controls and exclusive fetch lock implemented | Run all four checks across entry points. Match scope and decisions for identical inputs and identify invalid fields |
| <a id="a07"></a>[A07](TASK_ACCEPTANCE_HISTORY.en.md#a07) Task management | Complete | Tasks, queue, logs, pause, resume, stop and retry accepted | Retain. Recover history after restart, send no new requests while paused and count retried failures once |
| <a id="a12"></a>[A12](TASK_ACCEPTANCE_HISTORY.en.md#a12) Task monitor | Implemented, verification pending | Refresh, controls and logs passed simulated UI tests | After a real browser reload verify target task, status totals, failure reasons and controls |
| <a id="a03"></a>[A03](TASK_ACCEPTANCE_HISTORY.en.md#a03) Whole tables | Complete | Six-database samples covered available dimensions and save-only mode | Retain. Fetch selected whole tables only, limit pace and retries, stop on access restrictions and preserve originals on import failure |
| <a id="a04"></a>[A04](TASK_ACCEPTANCE_HISTORY.en.md#a04) Raw archive | Needs changes | Responses, parameters, times, versions, response digests and rebuildable index exist | [N02](#n02) adds a checksum for the version file itself and cell locations. Detect tampering and trace after offline rebuild |
| <a id="a05"></a>[A05](TASK_ACCEPTANCE_HISTORY.en.md#a05) Completeness | Needs changes | Batch, corruption, dimension gap and unknown checks exist | [N02](#n02) and [N07](#n07) add expected cells and gap categories. Locate and reject omitted regions or periods |
| <a id="a06"></a>[A06](TASK_ACCEPTANCE_HISTORY.en.md#a06) Resume and replacement | Needs changes | Verified batches can be reused and damaged batches in unfinished versions refetched. Failures retain old data. Shrinkage guard still exists | [N04](#n04) updates by cell. Resumed and uninterrupted results match. Retain absent values and apply verified revisions |
| <a id="a17"></a>[A17](TASK_ACCEPTANCE_HISTORY.en.md#a17) Batch reports | Needs changes | 8, 30 and 82 tables accepted in successive batches with version, request and difference reports | [N06](#n06) and [N08](#n08) add evidence for all four checks. Reconcile selection and estimation requests. Reject stale reports |
| <a id="a14"></a>[A14](TASK_ACCEPTANCE_HISTORY.en.md#a14) Raw preview | Needs changes | Versioned headers, raw values, units, notes, sources, local filters and paging implemented | [N05](#n05) adds cleaned results and export. Clearing filters restores the table without fetching or changing scope |

**Implemented scenarios awaiting verification.** Run the [six-page workflow](TASK_ACCEPTANCE_HISTORY.en.md#web-flow) in a real browser for A09–A16. A16 has simulated-clock coverage but still needs a real scheduled run. Access stops on 401/403/429 for A03 and A15 and failed-table retries for A17 have only been simulated.

### 2. Rules and Acceptance Targets for the Redesign

| Item | Rule |
|---|---|
| Raw drafts | Downloaded NBS JSON files remain unchanged forever for verification and re-cleaning. They are only purged together when a deleted table expires |
| Database | Each table has only one copy of cleaned data. Each row records `value` (for analysis), `unit`, `raw_value` (official NBS value), `raw_unit`, `formula`, `status` (`original` / `unit_converted` / `needs_review`), and `note` |
| Early data | If the official NBS site does not return it this time, keep and use it as usual, noting which fetch it came from. Only deactivate data confirmed to be withdrawn by the official site |
| Numeric updates | During an actual update, use the latest explicit number published by NBS for the same source database, table, indicator, region and period. After cleaning and all four checks pass, apply it automatically and log the previous value. Changes to zero, sign changes, changes by any factor and large-scale revisions require no manual approval |
| No new number | For absent results, blanks, "--", text or fetch failures, keep the previous value and source and record the reason. Revision and missing rates never freeze a table. Completeness checks still apply |
| Units | Automatically convert to the indicator's latest unit. For conflicting units, do not convert yet; store the official raw value in `value`, mark `needs_review`, and wait for Project Lead confirmation |
| Scope / Caliber | Calculate only when an official formula or coefficient exists. Otherwise, leave numbers unchanged and record in `note` from which year the scope differs |

<a id="accuracy-check"></a>

#### Collection Accuracy Checks (Required for Every Batch)
The web UI, CLI, scheduled jobs, resumes, retries, imports and migrations will run the same automated checks. All four must pass for a batch to count as complete. They verify fidelity to NBS data. The source itself may contain errors.

1. **Coverage (N02, N07).** Derive expected indicator, region and period combinations from the official catalog and dimension ranges for each selected whole table. Distinguish numbers (including zero), source blanks or placeholders, data unavailable from NBS, fetch gaps, processing omissions and unknowns. Record evidence. Missing required cells or unexplained gaps block acceptance even if old values exist.
2. **Import (N02, N06).** Parse raw JSON independently of the importer. Match each source cell in both directions against staged `raw_value`, source version and location in the response, keyed by source database, table, indicator, region and period. Allow zero duplicate keys, misaligned, missing or extra cells, value discrepancies or source mismatches.
3. **NBS pages (N07, N08).** Randomly sample at least 20 numbers per batch across available tables, regions and periods. Check all if fewer than 20. Record the page URL, filters, time, displayed value and raw value for each cell. An API recheck cannot replace the page. Mark unverifiable checks as pending and withhold approval. Stop the batch and investigate the first discrepancy.
4. **Conversion (N03).** Use NBS indicator notes to identify historical units and applicable periods. Independently recompute each result with `Decimal` from the raw value and documented formula. Check `value`, unit and status. If evidence is insufficient or conflicting, retain the raw value and mark `needs_review` without guessing a factor.

Report scope, sources, expected and actual counts, gap categories, differences, page samples, conversions, pending items and reasons for applying or blocking each batch.

<a id="roadmap"></a>

### 3. Changes and New Deliverables

N01 passed acceptance. Once work resumes on N02, revise storage, conversion and merging, then extend the viewer, migrate, expand catalogs and add online previews. Actual N06–N08 batches must pass all four checks.

<a id="n01"></a>

**N01 Backup and restore** (Complete, accepted on 2026-12-30)

The full backup was restored to a separate directory. The original, backup and restored copy each contained 930 files with identical relative paths, sizes and SHA-256 checksums. All 4 restored databases passed integrity checks with 0 foreign key violations. The original directory was unchanged. A backup on the same disk cannot protect against whole-disk failure.

<a id="n02"></a>

**N02 New local database** (Needs changes, depends on N01. Work is paused before new development begins.)

Save request parameters, timestamps and file checksums per batch. Extend SQLite imports and provenance in a separate database. Keep one cleaned dataset per table with raw values, units, formulas, status and notes. Trace to source cells, deduplicate reimports and detect tampering or swapped sources.

<a id="n03"></a>

**N03 Historical units** (Needs changes, depends on N02)

Do not convert index bases or automatically convert weight to volume. Extend unit detection using Industrial Product Output first. For cigarettes in 2003, 3,580.86 万箱 × 5 gives 17,904.30 亿支. From 2004 keep the original. Flag all 217 unit conflicts. Test zero, negatives, decimals, wrong factors and start years. Repeat runs must agree.

<a id="n04"></a>

**N04 Cell updates** (Needs changes, depends on N03)

Replace the shrinkage guard. Stage and commit per table, logging both values and sources. Test additions, unchanged values, large revisions, gaps and interrupted writes. Roll back on failure. Separate batch completeness from merged coverage. Never merge distinct IDs automatically.

<a id="n05"></a>

**N05 Viewer and recycle bin** (Needs changes, depends on N04)

Extend raw preview to filter by table, indicator, region and period. CSV must preserve Chinese text and match displayed counts, values, units and status. Use test data to verify deletion, recovery within 30 days, expiry of data and archives, and recollection.

<a id="n06"></a>

**N06 Migration and verification** (Not started, depends on N01–N04)

Rebuild from JSON, preserving the old DB and flagged list. Match all 296,194 raw values in 82 tables and verify 19 separately before inclusion. Inject shifted, duplicate, missing, extra, blank-to-zero and altered cells. Locate and block every fault.

<a id="n07"></a>

**N07 Full catalog** (Needs changes, depends on N02)

Expand beyond ten categories. Estimate requests using Industry and obtain approval before reading the full catalog. Locate cigarettes, show coverage, latest periods, unread folders and changes. Fetch exactly the selected whole tables regardless of preview filters.

<a id="n08"></a>

**N08 Update preview and reports** (Needs changes, depends on N04, N07)

Extend local preflight to read-only online checks for additions, revisions, backfill and quality. State when nothing changed. Match actual fetches for the same version without preview writes. Verify consistent batch decisions across entry points. Simulate unreachable pages and mismatches to verify pending and stop outcomes.

<a id="n09"></a>

**N09 Read-only cloud service** (Deferred for Later, depends on N05, N06)

Only local administration exists. Restrict deletion, uploads and account management to admins. Wait for stable collection, cost approval, regional connectivity and authorization. Admins upload a full verified copy and preserve the previous one on failure. Separate accounts from data. Test bilingual staff queries, CSV and timestamps from two locations. Disable access immediately and deny direct writes.

<a id="governance"></a>

#### Governance and Later Services

B01–B03 cover the earlier baseline and require retesting in the new database. N tasks supersede B08 and B09.

| Feature | Status | Basis and acceptance |
|---|---|---|
| <a id="b01"></a>[B01](TASK_ACCEPTANCE_HISTORY.en.md#b01) Periods | Complete | T03 passed. Match source codes by frequency and isolate invalid periods |
| <a id="b02"></a>[B02](TASK_ACCEPTANCE_HISTORY.en.md#b02) Regions | Complete | T04 passed. Separate national and provincial data, never fill unknowns with zero |
| <a id="b03"></a>[B03](TASK_ACCEPTANCE_HISTORY.en.md#b03) Values | Complete | T05 passed. Reconcile valid, missing and invalid totals |
| <a id="b04"></a>[B04](TASK_ACCEPTANCE_HISTORY.en.md#b04) Units | Needs changes | Extend T05 under N03. Resolve units by period and flag conflicts |
| <a id="b05"></a>[B05](TASK_ACCEPTANCE_HISTORY.en.md#b05) Dictionary | Deferred | Trace definitions and source by ID |
| <a id="b06"></a>[B06](TASK_ACCEPTANCE_HISTORY.en.md#b06) Classification | Deferred | No cycles or orphans. List unclassified items |
| <a id="b07"></a>[B07](TASK_ACCEPTANCE_HISTORY.en.md#b07) Mapping | Deferred | Keep distinct IDs separate and record comparability |
| <a id="b08"></a>[B08](TASK_ACCEPTANCE_HISTORY.en.md#b08) Traceable conversion | Needs changes | T05 identifies units. N03 adds recalculation from originals |
| <a id="b09"></a>[B09](TASK_ACCEPTANCE_HISTORY.en.md#b09) Standard database | Needs changes | T06 imports data. N02, N03 and N06 rebuild and reconcile both ways |
| <a id="b10"></a>[B10](TASK_ACCEPTANCE_HISTORY.en.md#b10) Combined queries | Deferred | No page gaps or duplicates. Distinguish frequency and definition |
| <a id="c01"></a>[C01](TASK_ACCEPTANCE_HISTORY.en.md#c01) Quality rules | Deferred | Record versions, scope and reasons |
| <a id="c02"></a>[C02](TASK_ACCEPTANCE_HISTORY.en.md#c02) Gaps | Deferred | Distinguish source and processing gaps by cell |
| <a id="c03"></a>[C03](TASK_ACCEPTANCE_HISTORY.en.md#c03) Cross-table checks | Deferred | Examples exist in `review.py`. Indicator logic checks excluded this cycle |
| <a id="c04"></a>[C04](TASK_ACCEPTANCE_HISTORY.en.md#c04) Definitions | Deferred | Record effective periods and prevent unapproved joins |
| <a id="c05"></a>[C05](TASK_ACCEPTANCE_HISTORY.en.md#c05) Lineage | Deferred | Trace between source and result both ways |
| <a id="c06"></a>[C06](TASK_ACCEPTANCE_HISTORY.en.md#c06) Version differences | Deferred | A16 compares versions. Later distinguish source revisions from rule changes |
| <a id="c07"></a>[C07](TASK_ACCEPTANCE_HISTORY.en.md#c07) Issue tracking | Deferred | Record issues, actions and reviews |
| <a id="c08"></a>[C08](TASK_ACCEPTANCE_HISTORY.en.md#c08) Quality UI | Deferred | Match bilingual details to reports |
| <a id="c09"></a>[C09](TASK_ACCEPTANCE_HISTORY.en.md#c09) Data service | Deferred | Match API pages, versions and results to storage |

### 4. Out of Scope for Now
- Cross-checks against statistical bulletins, cross-checks against statistical yearbooks and logical consistency checks between indicators are out of scope. None is a prerequisite for development or acceptance.
- Collection and queuing across devices, staff uploads, and recording collectors.
- B05–B07, B10, and C01–C09 from the original plan (indicator dictionary, quality checks, data retrieval API, etc.), deferred until the Project Lead selects core indicators.
- Cigarette market analysis, forecasting, and business models; mobile apps.

#### Historical references

<a id="stage-a"></a>[Stage A](TASK_ACCEPTANCE_HISTORY.en.md#stage-a) · <a id="stage-a-check"></a>[Verification](TASK_ACCEPTANCE_HISTORY.en.md#stage-a-check) · <a id="web-flow"></a>[UI workflow](TASK_ACCEPTANCE_HISTORY.en.md#web-flow) · <a id="mapping"></a>[Mapping](TASK_ACCEPTANCE_HISTORY.en.md#mapping) · <a id="history"></a>[Acceptance](TASK_ACCEPTANCE_HISTORY.en.md#history) · <a id="t01"></a>[T01](TASK_ACCEPTANCE_HISTORY.en.md#t01) · <a id="t02"></a>[T02](TASK_ACCEPTANCE_HISTORY.en.md#t02) · <a id="t03"></a>[T03](TASK_ACCEPTANCE_HISTORY.en.md#t03) · <a id="t04"></a>[T04](TASK_ACCEPTANCE_HISTORY.en.md#t04) · <a id="t05"></a>[T05](TASK_ACCEPTANCE_HISTORY.en.md#t05) · <a id="t06"></a>[T06](TASK_ACCEPTANCE_HISTORY.en.md#t06)
