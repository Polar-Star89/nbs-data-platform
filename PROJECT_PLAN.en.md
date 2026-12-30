# NBS Macro-Economic Data Platform Design & Plan

[中文](项目设计与计划.md) · [Back to README](./README.en.md) · [Current Plan (N01–N09)](#current-plan) · [Stage A (Completed Baseline)](#stage-a) · [Stage B](#b01) · [Stage C](#c01) · [Legacy Task Mapping](#mapping) · [Historical Acceptance](#history)

<a id="current-plan"></a>

## Current Plan: Macro-Economic Data Platform (Check Details Pending Review)

The original plan was approved on 2026-12-29. The check details added on 2026-12-30 await review. N01–N08 have not started. N09 is deferred. Development awaits approval and notice from the Project Lead. Stage A remains the foundation.

### 1. Overall Design
Fetching, cleaning, and merging all run on the Project Lead's computer. After verification, the cleaned database will later be uploaded to the cloud; staff log into the web UI to view, filter, and download CSVs, with no permission to modify data. The cloud holds only a read-only copy—if anything breaks, simply re-upload; the cloud server never accesses the NBS website.

**Current Priority**: Focus first on local collection and data accuracy; cloud upload and the staff web UI ([N09](#n09)) are deferred until collection is stable and the Project Lead gives notice to proceed.

#### Architecture

```mermaid
flowchart TB
  NBS["NBS Website"]
  subgraph L["Admin Computer"]
    UI["Local Web UI: Overview, Catalog, Tasks, Pending Review, Data Viewer, Schedules, Settings"]
    C["Fetcher: Python + requests"] --> J[("Raw JSON Drafts (Immutable)")]
    J --> X["Cleaning & Conversion"] --> M["Merge"] --> DB[("Local SQLite")]
    M <--> R["Pending Review"]
    DB --> U["Uploader: Compress, Verify, SSH (Later)"]
    UI -.Control & View.-> C
    UI -.-> R
    UI -.-> DB
  end
  subgraph S["Cloud Server: Lightsail (Later)"]
    COPY[("Read-Only DB Copy")]
    F["Flask: Login, Query, CSV"]
    ACC[("Account DB (Separate File)")]
    H["Caddy: HTTPS"]
    F <--> COPY
    F <--> ACC
    H <--> F
  end
  NBS --> C
  U -->|"Encrypted Upload (Later)"| COPY
  E["Staff or Admin Browser (Later)"] <--> H
```

#### Flowchart

```mermaid
flowchart TD
  A["Select tables to fetch"] --> B["Fetch & save JSON"] --> C{"Fetch complete?"}
  C -->|No| B1["Continue or retry"] --> B
  C -->|Yes| D["Read indicator descriptions & identify actual unit per year"] --> E{"Unit clear?"}
  E -->|Yes| G["Convert to latest unit, keep raw value & formula"] --> H["Compare with existing data"]
  E -->|No| E1["Mark needs_review, put raw value in value"] --> H
  H --> I{"Anomalous revision or uncertain unit?"}
  I -->|No| T{"Did staged data pass all four checks?"}
  I -->|Yes| I1["Isolate for review and retain old values"] -->|Recheck after decision| T
  T -->|Yes| K["Commit to local DB in a transaction"]
  T -->|No| X["Hold update, retain old data and log reason"]
  K --> L["Local view & CSV download"]
  L --> N["Admin verifies & clicks Upload (Later)"] --> O{"File intact?"}
  O -->|No| O1["Re-upload; staff still see old data (Later)"] --> N
  O -->|Yes| P["Replace cloud data (Later)"] --> Q["Staff login, view, filter & download CSV (Later)"]
```

#### Tech Stack

| Phase | Components / Choices | Notes |
|---|---|---|
| **Current** | Python + `requests`, SQLite, existing `server.py` and native `web/` pages | Local fetching, cleaning, merging, and data viewing all run on the local machine with no separate database server |
| **Later** | Flask, Caddy (HTTPS), full-file SSH upload, AWS Lightsail | Account DB and statistics DB are kept in separate files; upload replaces only the statistics DB; the "Data Viewer" page and query/CSV logic are shared between local and cloud |
| **Switch to PostgreSQL when** | PostgreSQL | Switch only if any of these apply: staff also write data, multiple computers fetch concurrently, or multiple cloud servers are needed |

### 2. Agreed Rules

| Item | Rule |
|---|---|
| Raw drafts | Downloaded NBS JSON files remain unchanged forever for verification and re-cleaning. They are only purged together when a deleted table expires |
| Database | Each table has only one copy of cleaned data. Each row records `value` (for analysis), `unit`, `raw_value` (official NBS value), `raw_unit`, `formula`, `status` (`original` / `unit_converted` / `needs_review`), and `note` |
| Early data | If the official NBS site does not return it this time, keep and use it as usual, noting which fetch it came from. Only deactivate data confirmed to be withdrawn by the official site |
| Normal revisions | Automatically apply the new value and keep a modification log of the old value |
| Anomalous revisions | Do not take effect yet; keep using the old value and wait for the Project Lead's decision |
| Blanks, "--", text | When a value already exists in the database, keep the existing value and mark it |
| Units | Automatically convert to the indicator's latest unit. For conflicting units, do not convert yet; store the official raw value in `value`, mark `needs_review`, and wait for Project Lead confirmation |
| Scope / Caliber | Calculate only when an official formula or coefficient exists. Otherwise, leave numbers unchanged and record in `note` from which year the scope differs |
| Deletion | Delete unwanted tables directly into the recycle bin; restorable within 30 days, automatically purged upon expiration, and can be re-fetched |
| Permissions | One account per staff member, with view and download access only. Only the administrator (Project Lead) can delete data, upload data, and manage accounts |

#### Anomaly Revision Criteria (Tunable After Launch)
- Single value: non-zero becomes 0; sign flips (+/-); differs by roughly a factor of 10, 100, 10,000, or 100,000,000. Hold only this value; update all others as normal.
- Whole table: more than 20% of existing values changed, or (excluding early data) more than 10% of existing values were not returned this time. Hold the entire table.

<a id="accuracy-check"></a>

#### Collection Accuracy Checks (Required for Every Batch)
The web UI, CLI, scheduled jobs, resumes, retries, imports and migrations will run the same automated checks. All four must pass for a batch to count as complete. They verify fidelity to NBS data. The source itself may contain errors.

1. **Coverage (N02, N07).** Derive expected indicator, region and period combinations from the official catalog and dimension ranges for each selected whole table. Distinguish numbers (including zero), source blanks or placeholders, data unavailable from NBS, fetch gaps, processing omissions and unknowns. Record evidence. Missing required cells or unexplained gaps block acceptance even if old values exist.
2. **Import (N02, N06).** Parse raw JSON independently of the importer. Match each source cell in both directions against staged `raw_value`, source version and location in the response, keyed by source database, table, indicator, region and period. Allow zero duplicate keys, misaligned, missing or extra cells, value discrepancies or source mismatches.
3. **NBS pages (N07, N08).** Randomly sample at least 20 numbers per batch across available tables, regions and periods. Check all if fewer than 20. Record the page URL, filters, time, displayed value and raw value for each cell. An API recheck cannot replace the page. Mark unverifiable checks as pending and withhold approval. Stop the batch and investigate the first discrepancy.
4. **Conversion (N03).** Use NBS indicator notes to identify historical units and applicable periods. Independently recompute each result with `Decimal` from the raw value and documented formula. Check `value`, unit and status. If evidence is insufficient or conflicting, retain the raw value and mark `needs_review` without guessing a factor.

### 3. Tasks (N01–N08 Not Started, N09 Deferred)

Prioritize **N01–N08** after review. Begin **N09** only once collection is stable and the Project Lead gives notice.

#### Step 1: Organize Local Data

<a id="n01"></a>

**N01 Backup** (Not Started)
- Do: Make a full backup of `data/` and perform a real restore into another folder.
- Don't: Do not modify or delete existing data.
- Acceptance criteria: Every restored file matches the original file-by-file.

<a id="n02"></a>

**N02 Single-Table Database Schema** (Not Started, depends on N01)
- Do: Build a new local database with one dataset per table, containing all columns specified above plus source table and fetch timestamp; store repeated text such as indicator names and units only once to keep the database size compact.
- Don't: Do not modify the old database; do not switch to a database service that requires separate installation.
- Acceptance criteria: Any value can be traced back to which fetch collected it and its corresponding JSON file; importing the same data twice produces no duplicates.
- Preserve raw responses by batch with request parameters, fetch time and file checksum. Acceptance tests must locate and block a modified file or swapped cell sources.

<a id="n03"></a>

**N03 Cleaning & Unit Conversion** (Not Started, depends on N02)
- Do: Read indicator descriptions to identify the actual unit for each year, convert to the latest unit, and record the formula and basis; test with the single "Industrial Product Output" (`工业产品产量`) table first; always compute from raw JSON values.
- Don't: Do not invent coefficients; do not treat price-index base periods as unit conversions; do not auto-convert weight to volume (e.g., beer changing from 10,000 tons `万吨` to 10,000 kiloliters `万千升`); when a unit phrasing in the description cannot be recognized, mark `needs_review` and do not guess.
- Must read the official indicator description (`指标说明`), not just the unit column. Example: the official site lists the unit column for cigarette production (`卷烟产量`) from 1998 to 2003 as `亿支` (100 million cigarettes), whereas the description states it was `万箱` (10,000 cases) in 2003 and earlier.
- Cigarette formula: `亿支 = 万箱 × 5` (100 million cigarettes = 10,000 cases × 5). Basis: Caishui [2001] No. 91 (`财税〔2001〕91 号`) "per standard case (50,000 cigarettes, same below)" (`每标准箱（50000支，下同）`).
- Example:

| Year | value | unit | raw_value | raw_unit | formula | status |
|---|---:|---|---:|---|---|---|
| 2003 | 17,904.30 | 亿支 | 3,580.86 | 万箱 | 万箱 × 5 | unit_converted |
| 2004 | 18,736.35 | 亿支 | 18,736.35 | 亿支 | None | original |

- Acceptance criteria: JSON files are byte-identical before and after cleaning; the 2003 cigarette production row has `raw_value` `3,580.86` (`万箱`), `value` `17,904.30` (`亿支`), and the formula recorded; from 2004 onward, `value` equals `raw_value`; re-cleaning produces the exact same result; all `217` conflicting `亿元/元` (100 million yuan / yuan) values are marked `needs_review` without conversion.
- Independent recalculation must cover the 2003/2004 boundary above, zero, negative numbers and decimals. Inject an incorrect factor or effective year and require detection.

<a id="n04"></a>

**N04 Old & New Data Merge** (Not Started, depends on N03)
- Do: Stage first, convert units and apply the thresholds above. Isolate anomalous revisions and unit issues by cell or table. Let the Project Lead choose “use new” or “keep old” in the local web UI. Once all four checks pass, commit only approved data in a transaction per table. Roll back on failure to retain old data.
- Don't: Do not automatically decide whether two indicator codes represent the same indicator.
- Acceptance criteria: Tests cover all six cases—early data, addition, unchanged, revision, empty/placeholder, and anomaly; old values remain in use until a decision is made; every decision is logged; the UI separately displays "was this fetch complete?" and "are there values after merge?".
- Test individual anomalies and rates at and above 20% changed and 10% missing (excluding early data from the missing test). Retire early values only after confirmed withdrawal. Interrupt a write and verify old values and sources remain intact and pending items stay inactive.

<a id="n05"></a>

**N05 Data Viewer, Delete & Recycle Bin** (Not Started, depends on N04)
- Do: Replace the existing "Original Data" page with a local "Data Viewer" page supporting filtering by table, indicator, region, and period, plus CSV download; delete selected tables into a recycle bin; restorable within 30 days, automatically purged upon expiration.
- Don't: No complex deletion rules; test deletion only on test data during development.
- Acceptance criteria: CSVs open in Excel without garbled Chinese characters, with row counts and values matching the web UI plus units and status; deleted tables no longer appear in the UI; restorable within 30 days; upon expiration, both the database data and corresponding JSON files are purged; tables can be re-fetched after deletion.

<a id="n06"></a>

**N06 Migrate Existing Data** (Not Started, depends on N01–N04)
- Do: Regenerate the new database from JSON files; verify the extra `19` annual population tables before including them; carry over the suspicious-data list.
- Don't: Do not directly copy the old database; do not delete the old database.
- Acceptance criteria: Zero difference across all `82` tables and `296,194` `raw_value` entries compared to the old database; separate verification report produced for the `19` extra tables; passes all four checks in [Collection Accuracy Checks](#accuracy-check).
- Inject duplicate keys, shifted, missing and extra cells, blanks turned into zeros and altered raw values in a test copy. Each fault must be located and block activation.

#### Step 2: Select Data to Fetch

<a id="n07"></a>

**N07 Full-Site Catalog & Selection** (Not Started, depends on N02)
- Do: Read the entire official NBS catalog, removing the "10 categories only" limit; display in the official hierarchy with search, checkboxes, whether collected, and the latest period available. Checking an item fetches the whole table. Test with "Industry" (`工业`) first to estimate request count, then request Project Lead approval to read the full site.
- Don't: No single-indicator fetching.
- Acceptance criteria: Hierarchy matches the official site; any unread folders are listed; checked count matches actual fetched count; able to locate the table containing cigarette production (`卷烟产量`); renamed, moved, or disappeared tables are flagged; fetched batches pass all four checks in [Collection Accuracy Checks](#accuracy-check).
- Generate a full-table cell inventory and page sampling records. Simulate a missing region or period, an unreachable page and a page mismatch. Verify rejection, pending status and a batch halt respectively.

<a id="n08"></a>

**N08 Check for New Data** (Not Started, depends on N04, N07)
- Do: Check selected tables online, list additions and revisions, and prompt if backfilling is needed; simplify the pre-fetch confirmation modal to keep only three items: new data, whether existing data is affected, and data quality.
- Don't: Do not modify the database during checking.
- Acceptance criteria: Explicitly state "None" when there is no new data; listed changes match actual fetch results.
- Run the same test batch through each entry point and require consistent decisions. Automatically report each batch’s ID and sources, expected and actual counts, missing categories, cell differences, page samples, conversion results, pending items and reasons for applying or blocking changes. Read-only previews cannot replace acceptance.

#### Step 3: Share with Staff

<a id="n09"></a>

**N09 Cloud Upload & Staff Web UI** (Deferred for Later, depends on N05, N06)
- Do:
  - Admin clicks "Upload" to upload the verified database in full to the cloud. Replace the old copy only after upload completes and passes verification; if upload fails, staff continue seeing the old data.
  - Staff log in with their own accounts, reusing the [N05](#n05) "Data Viewer" page and CSV download logic to view and filter by table, indicator, region, and period, and download CSVs. The web UI displays the data update timestamp. Works in both Chinese and English.
  - Admin can create/disable accounts and reset passwords.
  - Deletions are performed on the admin's local computer, then re-uploaded to remove the data from the cloud.
- Don't: Staff cannot fetch, modify, delete, or upload; no Excel format export.
- Prerequisites: Project Lead has approved cloud server costs, and connectivity tests have been run from China and other regions.
- Acceptance criteria: Staff accounts cannot delete, upload, or manage accounts even when bypassing the UI via direct requests; disabled accounts stop working immediately; CSVs open in Excel without garbled Chinese characters, with row counts and values matching the web UI plus units and status; old data remains viewable if an upload is interrupted; accessible and usable from two different locations.

### 4. Out of Scope for Now
- Cross-checks against statistical bulletins, cross-checks against statistical yearbooks and logical consistency checks between indicators are out of scope. None is a prerequisite for development or acceptance.
- Multi-device fetching, queuing, staff uploads, and recording collectors.
- B05–B07, B10, and C01–C09 from the original plan (indicator dictionary, quality checks, data retrieval API, etc.), deferred until the Project Lead selects core indicators.
- Cigarette market analysis, forecasting, and business models; mobile apps.

### 5. How Old Acceptance Counts
Stage A conclusions are preserved as historical records, and archived official NBS raw responses remain valid. "Block on shrinking data" is replaced by N04. Affected parts are re-verified with their corresponding new tasks and do not count as passed under the new plan until re-verified.

Stage A offline checks confirmed a match between 296,194 sample values across 82 tables and archived responses. The unified automation and per-batch page checks still await implementation and acceptance.

---

## 1. Project Boundaries & Status (Stage A Historical Baseline)

> Note: Sections 1 through 8 and the historical acceptance records below represent the **completed Stage A historical baseline** and original design archive, preserved in full. The active development plan is the [Current Plan (N01–N09)](#current-plan) at the top of this document.

**Layer 1 is the Macro-Economic Data Platform, originally planned as 36 tasks (Stage A is completed as the historical baseline; the active development order is now N01–N09, while B05–B07, B10, and C01–C09 are deferred until core indicators are selected).** Stage A (17 tasks) covers whole-table collection and raw data management; Stage B (10 tasks) covers standardization and querying; Stage C (9 tasks) covers quality governance and standard data services. Layer 2 (industry data collision analysis and business models) is a separate project connected via the C09 standard data API and is not part of these 36 tasks.

**Plan C uses whole tables as the selection unit.** It preserves the full catalogs of all 6 databases (national and provincial; annual, quarterly, monthly). The 665 tables are a snapshot of the 10 enabled categories in Stage A and must not be treated as the full-site total or a fixed acceptance threshold (**the "10 categories / 665 tables" scope limit is superseded by [N07](#n07)**). Users can select and save plans by database, category, or whole table, fetching all available periods, regions, and indicators per table. Background batching is allowed. T07a is paused; no dimension-sliced fetching by period, region, or single indicator is offered, while local preview supports filtering.

**Current Status (as of 2026-12-28).** Legacy T01–T06 passed under the original criteria. All 17 Stage A programs are implemented: A01–A08 and A17 acceptance checkboxes are all checked; A09–A16 backend APIs, stop rules, mock-browser (JavaScriptCore + mock DOM) UI flows, and time-shifted scheduled plans were independently verified in v2/v3, and v4 completed core re-checks for full-disk stop and process force-kill (v4 did not re-walk all 6 pages end-to-end). With Project Lead approval, Stage A was accepted on the scoped sample baseline and merged into `main`:

- **Independently verified**: v2/v3 independently verified all items of A01–A08 and A17, plus A09–A16 backend/mock-browser flows and time-shifted schedules; v4 independently verified on a real mounted disk image that full disk triggers an immediate stop, half-fetched tables are not marked complete, pre-full files remain intact, freeing space does not auto-resume (requires clicking Resume or creating a new task), and the UI does not show "Running" when stopped (evidence: `/private/tmp/a17v4_recheck_fe17_17369/report.md` and `/Users/pengju_tao/Library/Application Support/orca/agy-sessions/686e29796d68d1284be720eb8b56e584/brain/f74101fa-4260-4476-85fc-08ef1c0b8a20/disk_fill_report.md`); after force-killing the process, the UI does not simultaneously display "All Stopped" and "Running"; Chinese/English buttons and narrow-screen clicks were re-checked without blockers; automated tests (Python 3.14.7) collected 592 tests: 567 passed, 25 skipped (no local samples in test copy), 0 failed.
- **Unverified (recorded truthfully)**: v4 did not re-walk all 6 pages end-to-end in a real browser; wall-clock schedule triggers waiting for real time have not been tested (v2/v3 used programmatic time-shifting); real HTTP 401/403/429 responses from the live NBS site have not been encountered (stop rules were verified against a local mock server).
- **Non-blocking / subject to future design adjustments (waived as Stage A blockers)**: sudden power loss (untested); edge cases when storing `data/` on an external/other disk (full disk causes due schedules to skip; disconnected disk shows no explanation and may create empty files); restarting the service after full disk auto-starts queued unstarted tasks; while another process is running, the web UI once showed "Completed" (v4 re-run showed "Running"); narrow-screen toast overlapping buttons (390px width), empty queue still saying "will continue running", and modal reopening at previous scroll position.

`main.py` is the unified CLI entry point: by default it only fetches and saves whole tables without opening the database; `--import` enables cleaning, importing, and reconciliation. All 6 web pages are wired to the real backend. `sample.py` is for testing only. See [Stage A Verification Conclusions](#stage-a-check) for item-by-item details.

**Existing Data (as of 2026-12-28).** The test/current stage uses the scoped sample baseline (82 collected and accepted tables, 296,194 values); the 665 tables in the 10-category catalog (remaining 583 uncollected) were deferred until full platform completion. The formal new database `data/nbs_v2.db` contains 82 tables and 296,194 values, independently verified with zero difference against archived NBS raw responses. A17 collected in three batches: 8, 30, and 82 tables (each batch includes the previous). Batch 3 sent 332 requests in total: 321 for formal fetching and 11 for pre-fetch request estimation (the formal report recorded 321). Data files are gitignored and not included in fresh clones.

**Suspicious Data.** The principle is **never alter a single official NBS raw value**. Questionable values are recorded separately in `data/reports/可疑数据清单.csv` (explained in `可疑数据清单.md` in the same folder, 4,119 rows total, detailing why each value is suspicious and how to handle it—e.g., price index of 0 or wrong unit). Inferences in this list have not been confirmed with NBS. Both files stay local and are not uploaded.

The earliest 3 sample tables are Total Population (`总人口`, 385 rows), Birth Rate, Death Rate and Natural Growth Rate (`人口出生率、死亡率和自然增长率`, 231 rows), and Population Age Structure and Dependency Ratio (`人口年龄结构和抚养比`, 305 rows), totaling 921 rows, matching the old database row-by-row.

## 2. Development Order & Delivery Boundaries

First verify fidelity of the existing 8 tables (A04 pre-check), review environment and catalog (A01, A02), then decouple collection/storage from cleaning/import (A03, A04), followed by completeness checks, resumable fetching, task management, shared backend & web UI, updates & version history, and finally batch acceptance (8 → 30 → target scope).

The Stage A web UI has 6 pages: Overview, Catalog, Tasks, Original Data, Schedules, and Settings, with top-bar Chinese/English switching that preserves state. Manual runs require preflight confirmation; scheduled runs start automatically per saved plan.

Task IDs are for tracking. The initial A04 check precedes development; subsequent storage refactoring depends on A03. Stage A delivers restorable, verifiable raw table versions. Failures in cleaning or the standard database must not affect collection results. Stage B and C acceptance rely on raw archives and standard data respectively. Plan C is the table-selection strategy, distinct from Stage C.

Prior to refactoring, `storage.py` packed `database`, `table`, `fetched_at`, `indicators`, and `results` into compressed files. It needed verification on whether outer response envelopes, dimension hierarchies, notes, request parameters, and batch versions could be restored—existing cleaning reconciliation alone could not prove completeness.

## 3. Current Catalog Snapshot

Source: National Bureau of Statistics of China "National Data" (`国家数据`) <https://data.stats.gov.cn>

| Database | Tables | Current Code Request Range |
|---|---:|---|
| Annual (`年度数据`) | 356 | 1948–present |
| Quarterly (`季度数据`) | 13 | 1949–present |
| Monthly (`月度数据`) | 203 | 1949–present |
| Provincial Annual (`分省年度数据`) | 65 | 1948–present |
| Provincial Quarterly (`分省季度数据`) | 6 | 1949–present |
| Provincial Monthly (`分省月度数据`) | 22 | 1949–present |
| **Total** | **665** | |

The earliest year with actual data per indicator depends on the website. Provincial data covers 31 provincial-level regions.

Categories in the snapshot (Stage A scope; **the "10 categories only" limit is superseded by [N07](#n07)**): Population (`人口`), Employment & Wages (`就业人员和工资`), Urban Surveyed Unemployment Rate (`城镇调查失业率`), People's Living Conditions (`人民生活`), Price Indices (`价格指数`), Domestic Trade (`国内贸易`), Total Retail Sales of Consumer Goods (`社会消费品零售总额`), Wholesale & Retail (`批发和零售业`), Accommodation & Catering (`住宿和餐饮业`), and Tourism (`旅游业`).

## 4. System Design

### 4.1 Current Pipeline

```mermaid
flowchart LR
  A[NBS JSON API] --> B[Fetch]
  B --> C[(Raw JSON Files)]
  C --> D[Clean]
  D --> E[(SQLite Database)]
  E --> G[Row-by-Row Reconciliation]
  G --> F[SQL Query]
```

`main.py` by default only fetches and saves via `tasks.run_task()` (shared by A08 and A16) without opening the standard database. With `--import`, each saved table is cleaned, imported, and reconciled; reconciliation failure rolls back that table's DB import while leaving raw files intact. Fetched data is saved to files first so cleaning rules can be re-run offline without re-fetching from the website.

### 4.2 Program Structure

| File | Purpose | Key Functions |
|---|---|---|
| `config.py` | Configuration: URLs, categories, date ranges, rate limits | None |
| `client.py` | HTTP requests to NBS: rate limiting, retries, stop on block | `ask()` |
| `catalog.py` | Fetch/save catalog tree, diff old/new catalogs, resolve target tables | `crawl_tree()`, `compare()`, `get_tables()`, `saved_tables()` |
| `fetcher.py` | Fetch table indicators & values, validate responses, detect missing parts | `fetch_table()`, `check_table()` |
| `storage.py` | File storage: save raw responses batch-by-batch, finalize version after checks, keep bad responses | `save_batch()`, `finish_version()`, `load_checked()` |
| `completeness.py` | Verify saved table completeness, list bad responses and unverified cells | `check_version()`, `check_cells()` |
| `replacing.py` | Sole decision point for active version and version replacement; blocks shrinking or unreadable versions until user confirms (**Note: the "block on shrinking data" rule is superseded by [N04](#n04)**) | `load_in_use()`, `take_into_use()`, `accept()` |
| `resume.py` | Resumable fetch: identify reusable responses, rename and keep bad files | `choose_folder()`, `read_good()` |
| `index.py` | Index of versions and indicator-to-file mappings; rebuildable from saved files | `index_version()`, `rebuild()`, `find_batch()` |
| `fields.py` | List present, missing, and unverifiable fields in saved responses | `count_fields()` |
| `original.py` | Reconstruct original tables offline from saved files without cleaning | `build_table()`, `show()` |
| `tasks.py` | Task lifecycle: register, run, pause, stop, retry, and logging (used by CLI, web UI, and scheduler) | `create_task()`, `run_task()`, `ask_to()`, `retry_failed()` |
| `lock.py` | Single-writer request lock and global stop guard: logs before each request; halts on block, consecutive failures, crash, or unwritable log until user resumes | `online()`, `asking()`, `read_block()` |
| `service.py` | Shared backend API for CLI, web UI, and scheduler: catalog, selection, preflight, submit, task control, raw table read | `resolve()`, `make_preview()`, `submit()`, `control()` |
| `server.py` | Local web server routing HTTP requests to `service.py` | `make_server()` |
| `web/` | Bilingual 6-page frontend displaying real backend data | None |
| `settings.py` | Validation and persistence for system settings | `SettingsStore` |
| `plans.py` | Validation and persistence for saved selection plans | `PlanStore` |
| `schedules.py` | Schedule timing, persistence, and catalog-change impact | `ScheduleStore` |
| `progress.py` | Task logging and pre-request continuation checks | `log()`, `wait()` |
| `main.py` | CLI entry point: select, fetch, save, and optional import | `collect()`, `collect_and_import()`, `go_on()` |
| `clean.py` | Normalize a table into one-value-per-row and isolate bad values | `clean_table()` |
| `database.py` | Schema creation, DB import, row-by-row reconciliation, status tagging; runnable standalone offline | `import_table()`, `save_table()` |
| `query.py` | Query examples | `get_rows()` |
| `sample.py` | Testing only: 8-table sample list and offline checks (no fetching) | `check_samples()` |
| `review.py` | Flag source values that fail recalculation without modifying raw values | `find_differences()` |
| `test_*.py` | Offline unit and integration tests | None |

All data resides in `data/` (excluded from GitHub). The earliest prototype lives in a separate folder and is kept untouched:

```
data/
├─ catalog_1.json … catalog_6.json    Old 6-DB catalogs (tables only, kept untouched)
├─ catalog/<db>_<time>.json.gz        Catalog trees, one file per update (_again suffix on same timestamp)
├─ archive/<db>/<table>/<version>/    Raw responses: one version per fetch, one file per response
├─ index.db                           Raw data index (rebuildable)
├─ history/<db>/<table>.json.gz       Completed version history (detects missing folders)
├─ abandoned/<db>/<table>/<version>/  Versions retired by user (moved manually by user)
├─ accepted/<db>/                     Records of user-accepted shrinking versions (time, old/new versions, diff list)
├─ blocked.json                       Global stop reason & timestamp (deleted on user resume; also transient during requests)
├─ failures.json                      Consecutive failed table count
├─ tasks.lock                         Lock preventing concurrent fetchers
├─ tasks.db                           Task records and logs
├─ reports/                           Batch acceptance reports and suspicious-data list
├─ evidence/                          Verification evidence: early-period responses, Stage A independent reports
├─ raw/<db>/<table>.json.gz           Legacy raw data (read-only, kept untouched)
├─ rejected/                          Failed/conflicting responses kept as evidence
├─ nbs.db                             Legacy database (kept untouched)
└─ nbs_v2.db                          New database (created on first main.py --import or database.py run)
```

When switching the data folder, `blocked.json`, `failures.json`, `tasks.lock`, and settings remain in the project's `data/` directory while other data moves to the new folder.

### 4.3 Website API

The NBS web pages load data from JSON endpoints, so requests hit the API directly without HTML scraping or browser emulation.

Common prefix: `https://data.stats.gov.cn/dg/website/publicrelease/web/external/`

| Endpoint | Method | Purpose |
|---|---|---|
| `new/queryIndexTreeAsync` | GET | List contents of a catalog folder |
| `new/queryIndicatorsByCid` | GET | List indicators of a table |
| `stream/esData` | POST | Fetch indicator values |

- National data: up to 50 indicators per request (self-imposed limit).
- Provincial data: 1 indicator per request, fetching all 31 provinces at once.
- Period code suffixes indicate frequency: `2025YY` (annual), `202603SS` (Q3), `202611MM` (November).

### 4.4 Access Control (Current Code Settings; Not Stress-Tested Online)

Designed to avoid overloading the NBS site and prevent rate-limiting/blocking.

| Rule | Setting |
|---|---|
| Concurrency | Sequential only; one request at a time |
| Interval | Random 2–5 seconds between requests |
| Transient errors | Retry after 10s, 30s, 60s; skip table if still failing |
| 5 consecutive table failures | Same as below: stop all fetching until user explicitly resumes. Counter persists across tasks, pauses, and restarts; resets only on a successful online table fetch |
| HTTP 401/403/429, redirect, non-JSON, or malformed headers | Check status code before reading body; no retry on incomplete body. Stop all fetching immediately, keep queued tasks, do not auto-resume on restart until user explicitly resumes |
| Unexpected crash during request | Unknown whether site blocked us; treat as stopped |
| Unwritable/corrupted stop log | Do not send requests |
| Per-run request cap | 3,000 requests; pauses when reached and resumes on next run |
| Interruption | Saved tables and verified responses are not re-requested; with `--import`, unimported saved files are imported offline without network requests |

## 5. Database Design

### 5.1 Legacy & Current Schema

```mermaid
erDiagram
  indicators ||--o{ data_values : has
  indicators {
    TEXT indicator_id PK
    TEXT name
    TEXT unit
  }
  data_values {
    TEXT indicator_id PK, FK
    TEXT area PK
    TEXT period PK
    REAL value
  }
```

The legacy database keyed `data_values` on `(indicator_id, area, period)` with `INSERT OR REPLACE`, which lacked source database ID and risked cross-database overwrites.

Above is the legacy `nbs.db` schema. The new `nbs_v2.db` keys on `(database, table, indicator, area, period)`, storing name, unit, status, and update timestamp per value, alongside tables for areas, sources, change history, issue list, and missing cells. Status meanings are in [README.en.md](./README.en.md).

### 5.2 Planned Additions

| Table | Purpose |
|---|---|
| Unit conversion table | Fixed conversion rules from old units to latest units, originally planned for B08 (**superseded by [N03](#n03)**). Standard units are already auto-detected in T05 without a manual lookup table |
| Indicator mapping table | Records which indicator IDs refer to the same concept, start/end dates per scope, and whether directly comparable |

## 6. Data Governance Design

### 6.1 Cleaning

| Item | Status |
|---|---|
| Strip blanks/whitespace, parse numbers, normalize to one value per row | Verified on 8 tables across 6 DBs |
| Standardize period/area formats and recognize standard units | Verified on 8 tables across 6 DBs (T03–T05) |
| Convert units to latest unit when units change | Originally planned B08 (**superseded by [N03](#n03)**) |
| Map multiple indicator IDs representing the same concept | Planned; merging requires manual confirmation |
| Check duplicates, ranges, and anomalous swings | Planned |

Scope examples from the original plan (only the first was re-checked on local samples):

- "Year-end total population" (`年末总人口`) has separate IDs in two tables with identical values.
- Price index units are written as `%`, while actually representing an index ("prior year = 100").
- Both `公斤` and `千克` (kilogram) appear.
- Cigarette production (`卷烟产量`) was in `万箱` (10,000 cases) in 2003 and earlier, and `亿支` (100 million cigarettes) afterward (under "Industry", outside the Stage A 10-category snapshot).

### 6.2 Scope / Caliber Changes

Principle: **Keep raw numbers, segment by scope with notes, and leave cross-segment comparability to business confirmation.** Where only the unit changed, the original plan had B08 store a converted value (**superseded by [N03](#n03)**).

| Detection Rule | Example | Status |
|---|---|---|
| Year ranges in table names | Price indices split into `(2021-2025)`, `(2026-)`, etc. | Tested: 361 tables |
| Keywords like "口径" (scope), "修订" (revision), "不可比" (incomparable) in notes | Accommodation turnover in 2007 and earlier covered only star-rated hotels | Tested: 230 tables |
| Different units for the same indicator | `万箱` vs. `亿支` | Check after catalog expansion |
| Historical values differ on re-fetch | Census-revised population figures | Handle alongside incremental updates |

These counts come from exploratory notes in the original plan and are not yet implemented in code (unverified in Stage A). The first two rules flagged 467 tables in total (with overlap), including potential false positives and omissions; most occur in groups and can be reviewed by group.

## 7. Running & Limitations

Installation, startup, and query steps are in [README.en.md](./README.en.md). Existing catalog caches do not auto-refresh when category config changes, and file existence does not imply completeness. File contents are verified; if the active version is corrupted, it is not auto-re-fetched and awaits user inspection. Run `python -m unittest` for offline tests. On re-fetch failure, old values keep their status (check update timestamps). Back up samples and databases before scaling up.

## 8. Task Acceptance Rules (Historical Rules)

The 36 original items below followed Stage A evidence-backed checkoff rules; legacy passed items were archived separately and did not count toward new tasks. Acceptance transitions for the active plan (N01–N09) are defined in [Section 5: How Old Acceptance Counts](#current-plan).

<a id="stage-a"></a>

## Stage A · Whole-Table Collection & Raw Data Management (17 Tasks, Completed Historical Baseline)

<a id="stage-a-check"></a>

### Stage A Verification Conclusions & Evidence (2026-12-28)

Checkoff rule: checkboxes are ticked only with independent verification evidence. The following items **were not fully tested live or had their scope adjusted**, recorded truthfully without marking unverified items as passed:

1. **Real-browser end-to-end 6-page walkthrough (not re-walked in v4)**: Web flows for A09–A16 passed independent verification in v2/v3 via backend APIs and a mock browser (macOS JavaScriptCore + mock DOM; evidence 04 also inspected appearance and zero console errors in Orca's embedded browser). v4 verified Chinese/English button and narrow-screen clicks without blockers, **but v4 did not re-walk all 6 pages end-to-end**; manual clicking through all 6 pages with real IME input in a real browser remains untested.
2. **Wall-clock scheduled trigger (verified only via time-shifting)**: A16 schedules passed v2/v3 independent verification using programmatic time-shifting (not re-tested in v4); waiting for real wall-clock time to trigger has not been tested.
3. **Live NBS HTTP 401/403/429 not yet encountered**: Stop rules passed v2/v3 (and v4 full-disk) against a local mock server; the live NBS site has not returned 401/403/429.
4. **Non-blocking / subject to future design adjustments (approved by Project Lead as non-blocking for Stage A)**:
   - Sudden power loss (untested);
   - Edge cases with `data/` on an external/other disk (full disk skips due schedules; disconnected disk shows no explanation and may create empty files);
   - Restarting the server after full disk auto-starts queued unstarted tasks;
   - While another process is running, the web UI once showed "Completed" (v4 re-run showed "Running");
   - UI details: narrow-screen toast overlapping buttons (390px), empty queue still saying "will continue running", and modal reopening at last scroll position.

v4 independently passed verification on a real mounted disk image: stops immediately when full, partial tables are not marked complete, pre-full files remain intact, freeing space does not auto-resume (requires clicking Resume or creating a new task), stopped state does not display "Running", and force-killing the process does not simultaneously show "All Stopped" and "Running". With Project Lead approval, Stage A was accepted on the scoped sample baseline (82 collected and accepted tables, 296,194 values) and merged to `main`, deferring the 665-table catalog until full platform completion.

| Task | Status | Verification & Unverified Notes |
|---|---|---|
| A01–A08 | All criteria checked | Live 401/403/429 not encountered; stop rules verified with local mock server. Interruptions tested via force-kill; sudden power loss untested (waived as non-blocking) |
| A09 Bilingual 6-Page Shell | Backend & mock browser passed in v2/v3 (0/2 checked) | v2/v3 (evidence 01, 04, 08) verified all 6 pages, complete i18n, and state preservation (04 also checked appearance in embedded browser); v4 checked CN/EN & narrow-screen clicks without blockers, **v4 did not re-walk all pages**. Untested: real-browser end-to-end clicks, refresh, all modals, real IME input; 390px toast overlap waived |
| A10 Catalog Selection & Saved Plans | 1/2 checked; #1 passed in v2/v3 mock browser | #2 checked (evidence 01, 03). #1 selection/search/select-all/invert/dedup/live counts passed in v2/v3 (01, 03) via backend & mock browser, **v4 did not re-walk**. Untested: clicking tree items in a real browser |
| A11 Preflight Confirmation | Backend & mock browser passed in v2/v3 (0/2 checked) | v2/v3 (evidence 01, 03, 05, 08) verified 3-bucket table counts, concurrent click creating only 1 task, and preflight invalidation on file changes; **v4 did not re-walk**. Untested: real-browser preflight modal Cancel/Confirm |
| A12 Real-Time Task Monitoring | Backend & mock browser passed in v2/v3; v4 checked status (0/2 checked) | v2/v3 (evidence 01, 04) verified status totals, 4-button target isolation, and log lookup; v4 verified accurate status after force-kill and full disk, **v4 did not re-walk 4 buttons**. Untested: real-browser auto-refresh and clicking all 4 buttons |
| A13 Overview Coverage Stats | 1/2 checked; #2 passed in v2/v3 | #1 checked (82/665 = 12.3%, evidence 01, 04, 12). #2 running/anomaly counts & recent tasks passed in v2/v3 (01, 04) via backend & mock browser; v4 verified running count = 0, **v4 did not re-walk**. Untested: clicking from recent tasks to details in a real browser |
| A14 Original Table Preview | Backend & mock browser passed in v2/v3 (0/2 checked) | v2/v3 (evidence 01, 04, 08) verified cell-by-cell restoration of 8 tables, filtering, pagination, and zero network/file mutation; **v4 did not re-walk**. Untested: real-browser version switch, filter, pagination, clear; indicator hierarchy unavailable from NBS |
| A15 System Settings | 2/3 checked; #2 passed backend/mock-site in v2/v3 & full-disk in v4 | #1, #3 checked (evidence 01, 03). #2 invalid input errors, log settings, and mock-site stop rules passed in v2/v3 (01, 03, 05, 08); v4 verified full-disk stop, partial-table handling, intact old files, no auto-resume, no "Running" when stopped, no coexisting stop/running on force-kill, and CN/EN/narrow clicks (**v4 did not re-walk Settings page**). Untested: live 401/403/429, real-browser Settings clicks; power loss, external disk, restart auto-start, transient "Completed", UI details waived |
| A16 Updates & Version History | 2/3 checked; #1 time-shifted schedule passed in v2/v3 | #2, #3 checked (evidence 01, 06, 10). #1 weekly/monthly persistence, single due task, overlap skip passed in v2/v3 (01, 03) via time-shifting, **v4 not re-tested**. Untested: wall-clock trigger and real-browser Schedules page |
| A17 Batch Acceptance Report | All criteria checked | Stage A scoped to 82 collected & accepted tables (296,194 values); 665-table full catalog deferred until platform completion. Approved by Project Lead for merge to `main` |

Evidence is stored locally in `data/evidence/stage_a/` (not uploaded), with `SHA256SUMS` checksums:

| ID | Content |
|---|---|
| 01 | First independent verification of A09–A17 |
| 02 | Independent verification of A03–A06 |
| 03 | Independent verification of A07, A08, A10, A11, A15, A16 |
| 04 | Independent verification of A09, A12, A13, A14, A17 |
| 05 | Stop rules, tasks, and import interruption (after 5th merge) |
| 06 | Version protection, index, and original table restoration (after 5th merge) |
| 07 | Acceptance runner and version switching (after 5th merge) |
| 08, 09 | End-date and web-hint fixes; final run passed all 568 tests |
| v4 | Real disk-image full stop, force-kill status, CN/EN & narrow-screen clicks (cleared for `stage-a` push on 2026-12-28). Python 3.14.7 tests: 592 collected, 567 passed, 25 skipped, 0 failed. Evidence: `/private/tmp/a17v4_recheck_fe17_17369/report.md` and `/Users/pengju_tao/Library/Application Support/orca/agy-sessions/686e29796d68d1284be720eb8b56e584/brain/f74101fa-4260-4476-85fc-08ef1c0b8a20/disk_fill_report.md` |
| 10, 11, 12 | Independent verification of A17 Batch 1 (8 tables), Batch 2 (30 tables), Batch 3 (82 tables); #12 records 321 + 11 requests |
| 13 | Independent verification of formal `nbs_v2.db` and suspicious-data list |

All blocking issues from earlier verifications were fixed and confirmed in subsequent runs. Earlier "Progress" notes below reflect their point in time; "Verification Conclusion" is authoritative.

<a id="a01"></a>

### A01 Runtime Environment

Reuse current Python environment and dependency list with reproducible commands. No prerequisites.

- [x] In a fresh environment, install per README, import, and run help; record Python and requests versions.
- [x] No-arg prints usage only; invalid args return exit code 2 without network access or data writes.

Acceptance record (2026-12-27): macOS, Python 3.14.7, requests 2.34.2. Fresh venv install, 8-module import, and help succeeded; 7 invalid arg cases returned 2 offline without creating `data/`. Independently verified.

<a id="a02"></a>

### A02 Six-Database Catalog Hierarchy

Verify full 6-DB catalogs and store database, category, subcategory, and table hierarchy. Depends on A01.

- [x] Compare source catalog vs. local tree for node IDs, names, parent-child links, and paths; list omissions and diffs.
- [x] Deduplicate by `(db, table_id)`, reproduce the 665-table snapshot, accept catalog count changes, and never prune catalog by collection plan.

Progress (2026-12-27): Offline code and tests completed. Each opened folder saves raw response (with envelope) and timestamp. Project Lead decided to open the 10 existing categories first and list remaining categories unopened for later expansion.

Acceptance record (2026-12-28): Fetched 6-DB catalogs after Project Lead approval (78 requests). Independent verification parsed saved raw responses directly: 665 tables matched old catalog, all 794 child-node parent IDs matched source, 0 blockers. Limitation: only the 10 categories selected by the Project Lead were opened (**the "10 categories only" limit is superseded by [N07](#n07)**).

<a id="a03"></a>

### A03 Whole-Table Collection

Keep `main.py` as unified entry, separate collection/storage from cleaning/import, allow background batching. Depends on A01, A02.

- [x] Select real tables across all 6 DBs, verify all available periods, areas, and indicators batch-by-batch; no requests for unselected tables; reject dimension-slicing args.
- [x] Standalone collection/storage does not open standard DB or depend on `sample.py`; raw archives remain readable and offline-reimportable on cleaning/DB failure.
- [x] Regression-test request interval, bounded retries, request cap, and immediate stop on access block.

Progress (2026-12-27): Collection/storage decoupled from cleaning/import; offline verification passed (131 tests, 0 blockers).

Progress (2026-12-28): Re-fetched 8 sample tables across all 6 DBs after Project Lead approval (28 requests, all succeeded); cell-by-cell identical to old samples.

Verification result (2026-12-28): Passed with 1 minor issue; later fixed and re-verified: verify indicator total against site metadata, and request annual tables from 1948 per Project Lead decision (4 annual sample tables re-fetched in A17 Batch 1).

Verification conclusion (2026-12-28): All 3 items checked.
- #1: 82 tables across 3 batches covering all 6 DBs; periods/areas/indicators verified per table; no unrequested tables; dimension-slicing args exit with error without requests (evidence 02, 10, 11, 12).
- #2: DB not opened during fetch; simulated import failure left raw responses readable and offline re-import succeeded (evidence 02, 05, 08).
- #3: Batch 3 request intervals ≥ 3.1s with 0 retries; retries, request cap, and HTTP 401/403/429 immediate stop verified via local mock server (evidence 05, 12).

<a id="a04"></a>

### A04 Raw Response & Index Storage

Audit fidelity of existing 8 tables first, then store batch raw responses and rebuildable index. Initial audit has no dependencies; storage refactor depends on A02, A03.

- [x] List present, missing, and unverifiable fields per table without fabricating missing info; record DB/table IDs, names, catalog path, URL, request params, timestamp, batch, and version.
- [x] Preserve dimension codes, names, hierarchy, order, raw values, empty slots, units, notes, and headers verbatim.
- [x] Reconstruct table structure and cells offline from archives alone; spot-check against raw responses; delete and rebuild test index to locate original batches.

Initial audit (2026-12-27, 8 old sample files only; independently verified, not a pass for A04):

| Finding | Details |
|---|---|
| Present in files | 32 fields across 55 indicators; 173,112 values as raw text; usable indicator/value/period order; complete slots (including blanks) from first non-empty period; decimal precision preserved; `explain`, `i_annotation`, `i_mark` saved |
| Missing | Outer response & status, source URL, request params, per-batch timestamp & batch ID; version history (re-fetch overwrote old file); intermediate folder IDs, explicit hierarchy/order, trimmed whitespace on names; provincial tables had English area names only (Chinese from `config.py`) |
| Unverifiable offline | Whether all response fields/formats survived parse-and-rewrite; web headers, indentation, indicator hierarchy; why pre-1949, quarterly pre-1986, monthly pre-1983 were missing; non-31 areas; exact match with web UI values |

Provincial monthly table also had 66,191 empty cells without area codes from 1987-01 to 2025-12 (earlier than declared start 2026-01), preventing area deduplication. Missing info was not fabricated; resolved only after re-fetching with the new storage format.

Progress (2026-12-27): Storage refactor, index, and offline restoration completed; offline verification passed (141 tests, 0 blockers, mock responses).

Progress (2026-12-28): 8 sample tables saved in new format with real responses; index rebuild verified; legacy indexes auto-rebuild.

Verification result (2026-12-28): Passed with 2 minor issues, both fixed and re-verified: duplicate cell responses (including empty) are rejected to `data/rejected/` instead of saved as a version; per-table field inventory added below.

Per-table field inventory in new format (2026-12-28, `python fields.py` offline on 8 sample tables). 39 fields checked per table; 28 present in all 8 tables (table ID, name, path, root ID, version start/end, response URL, request params, status, timestamp, raw text, checksum, indicator ID/name/order/unit, period ID/name). Remaining fields below (`Yes` = all rows, `No` = not provided by NBS, `x/y` = populated/total; missing fields not fabricated):

| Field | Nat. Annual · Age & Dependency | Nat. Annual · Birth/Death/Growth | Nat. Annual · Total Pop. | Nat. Quarterly · Per Capita Income | Nat. Monthly · CPI | Prov. Annual · Total Pop. | Prov. Quarterly · Disposable Income | Prov. Monthly · CPI |
|---|---|---|---|---|---|---|---|---|
| Table note `explain` | Yes | Yes | Yes | Yes | No | Yes | No | No |
| Scope note 1 `kj1_name` | 3/7 | No | 4/5 | 8/12 | Yes | 2/3 | 2/3 | Yes |
| Scope note 2 `kj2_name` | No | No | No | No | 12/13 | No | No | 8/9 |
| Scope note 3 `kj3_name` | No | No | No | No | No | No | No | No |
| Indicator note `i_mark` | 4/7 | Yes | 3/5 | No | No | Yes | No | No |
| Indicator annotation `i_annotation` | Yes | Yes | 1/5 | Yes | No | Yes | No | No |
| Start date `daterange_sdate` | No | No | No | No | Yes | Yes | No | Yes |
| End date `daterange_edate` | No | No | No | No | No | No | No | No |
| Cell has area code | Yes | Yes | Yes | Yes | Yes | Yes | Yes | 81,121/147,312 |
| Cell has area name | Yes | Yes | Yes | Yes | Yes | Yes | Yes | 81,121/147,312 |
| Cell has `value` | 305/546 | 231/234 | 385/390 | 636/1,968 | 143/156 | 2,108/7,254 | 5,115/15,252 | 3,069/147,312 |

Unverifiable from archives: HTTP headers, request-sent timestamp (only received timestamp saved), web layout/indentation, indicator parent-child hierarchy, areas outside 31 provinces, and exact web UI display match.

Verification conclusion (2026-12-28): All 3 items checked.
- #1: Field inventory above recomputed from raw responses by independent program with 0 diffs across 88 cells (evidence 02); scoped to 8 sample tables as planned.
- #2: Every response saved verbatim without fabricating missing fields (evidence 02, 06).
- #3: 8 sample tables restored cell-by-cell; index rebuild locates all 55 indicators; 296,194 imported values across 82 tables match raw responses (evidence 02, 06, 13).

<a id="a05"></a>

### A05 Completeness Check

Judge raw table completeness against expected manifest, actual batches, and file contents. Depends on A03, A04.

- [x] Simulate missing batches, truncation, corruption, empty responses, duplicate batches, and dimension gaps; report down to table and batch; never judge success by file existence.
- [x] Separately label source-confirmed missing, uncollected, and unverifiable, keeping decision basis; only verified full coverage is marked complete (unknown ≠ complete).

Acceptance record (2026-12-27): 160 offline tests passed; 2nd independent verification passed with 0 blockers (4 false-positive issues from 1st run fixed). 8 old samples marked unverifiable due to missing request metadata; 2 quarterly tables lacked start dates and pre-1986 data was unverifiable.

Rule addition (2026-12-28, re-verified): Project Lead decided that if NBS only has post-1986 data, it is not a failure. Verified quarterly tables start at 1986Q1 (two sample quarterly tables have first values at 2013Q1 with explicit NBS blanks in between). Earlier slots are labeled "not provided by website"; mid-range missing periods remain unverifiable. Evidence in `data/evidence/early_periods/`.

Rule addition (2026-12-28, re-verified): NBS end dates represent years only (all 19 saved indicators with end dates used Jan 1 while values continued through Dec or Q4, matching table names like `(-201012)` and `(2021-2025)`). Missing cells in the end year are now marked unverifiable, and discontinued status starts the following year. Recomputed on 30 tables with no count changes. Missing cells are categorized via unified `completeness.explain_cells()` into "not provided by website", "discontinued / out of declared range", and "expected but missing".

Rule addition (2026-12-28, re-verified): Unparseable start/end dates (invalid text, `2020/01/01`, `2020-13-01`, numbers, pre-1900 dates) do not raise errors or serve as basis; the table is marked unverifiable with raw date logged, without affecting other tables or aborting the task.

Verification result (2026-12-28): 1986 rule passed (0 blockers). Project Lead decided annual tables start at 1948: old versions without 1948 requests became incomplete ("re-fetch required") without changing values. Evidence 030–033 confirmed 4 annual sample tables start at 1948 (all blank); re-verified.

Verification conclusion (2026-12-28): All added rules (early periods, 1948, end dates, unparseable dates) passed independent verification; 82-table cell counts matched (evidence 02, 08, 09, 12).

<a id="a06"></a>

### A06 Resumable Fetch

Implement T07b early: resume missing batches/tables or force-refresh. Depends on A05.

- [x] Restarting after interruption skips verified batches and fills missing/corrupted parts of incomplete versions with identical result to a single run; handle corrupted active versions per protection rules.
- [x] Force-refresh applies only to selected whole tables; switch active version only after new version passes verification; old version remains readable on refresh failure.

Acceptance record (2026-12-27): 168 offline tests passed; independently verified with 0 blockers (mock responses; only reuses responses < 1 day old).

Addition (2026-12-28, re-verified; **Note: the "block on shrinking data" rule is superseded by [N04](#n04), and moving abandoned versions to `abandoned/` is superseded by [N05](#n05)**): Regardless of whether the active version is complete, if a new version has fewer periods/cells or degrades numbers to empty/`--`/text, do not switch; mark table failed with diff details, keep old version, and re-request on next resume. Same if old is complete and new has unexplained cells. Number-to-number changes switch normally. Deleted or re-coded indicators also require manual user acceptance.

Product decision (2026-12-28): Placeholder text (`--`, `…`, `暂无`, etc.) turning into empty or disappearing still blocks switching until user reviews the diff list (classified as "originally empty cell", not value loss).

Version switching rules (2026-12-28, re-verified), centralized in `replacing.py`:
- First saved version is used directly.
- If active version is unreadable/missing, do not request, switch, allow manual accept, or fall back to an older version; log version and file for user inspection (not counted as network failure).
- If only `version.json.gz` is corrupted while responses pass checksum, recover offline from local responses before checking if periods are missing.
- Unswitched versions record their status in their own folder and are never auto-used.
- Completed versions are recorded in `data/history/` to distinguish "never completed" from "corrupted after completion"; missing history is backfilled on startup, before tasks, and before index rebuild; missing folders referenced in index/tasks/DB are treated as missing. Refusal to write history halts collection and index rebuild.
- Versions with no records anywhere cannot be detected (known limitation).
- Legacy folders lacking `version.json.gz` and any record are treated as unreadable and manually moved by user per README.
- User-abandoned versions move to `data/abandoned/` (not deleted) and still participate in comparisons (unreadable abandoned versions block batch acceptance).

Offline tests on 8 real sample copies confirmed no false positives, unchanged values, recovery on deleted `version.json.gz`, rejection on corrupted responses, and halt on missing version folders.

Manual acceptance (2026-12-28, re-verified): Users can switch to a shrinking version after reviewing the diff list on the Original Data page and confirming twice (re-validated at confirm time; logged in `data/accepted/`). Cannot be cancelled once confirmed; never auto-accepted or batch-accepted. Tested on all 8 real samples by removing one period.

Verification conclusion (2026-12-28): Version protection, recovery, abandonment, and manual acceptance passed independent verification; interruptions simulated via force-kill (evidence 05, 06, 07, 08). Sudden power loss untested.

<a id="a07"></a>

### A07 Task Management

Persist task IDs, table-level status, duration, retry reasons, and logs. Depends on A06.

- [x] Pause halts new requests; resume continues from checkpoint; stop halts dispatch; logs remain queryable by task ID after restart.
- [x] Bounded retries for failed tables and standalone retry without blocking other tables; clear success-rate denominator without double-counting retries.

Acceptance record (2026-12-28): 2nd independent verification passed (0 blockers, 364 tests; 367 after 2 minor fixes). Interruptions/failures tested with mocks.

Verification conclusion (2026-12-28): Fixed a bug where resuming after an interruption during DB import skipped import; all 12 interruption points now complete import (evidence 03, 05, 08).

<a id="a08"></a>

### A08 Shared Backend API

Share execution logic across CLI, web UI, and scheduler; provide catalog, plan, preflight, task control, status, and raw table APIs. Depends on A07.

- [x] Identical selections yield identical table lists across entry points; invalid params return field names and stable error codes.
- [x] Async submission returns unique task ID; long tasks do not block queries/controls; duplicate submissions create only one task; only one fetch task sends requests at a time.

Acceptance record (2026-12-28): 2nd independent verification passed (0 blockers). Tasks with `--import` can only be resumed/retried via CLI (web UI rejects with explanation).

Verification conclusion (2026-12-28): Fixed a bug where changing the data folder while running allowed two processes to send requests concurrently (evidence 03, 05).

<a id="a09"></a>

### A09 Bilingual 6-Page Shell

Build local web navigation and empty states; subsequent tasks fill in page features. Depends on A08.

- [ ] All 6 pages accessible; top CN/EN toggle covers nav, forms, buttons, modals, statuses, and errors while preserving raw table and indicator names.
- [ ] Language switch preserves current page, selections, filters, drafts, modals, and tasks; browser refresh preserves language and task ID without re-submitting.

Progress (2026-12-28): All 6 pages wired to real backend with all demo data removed; i18n tested in JS engine.

Verification fixes (2026-12-28, re-verified): Localized task, completeness, and schedule error messages; added top banner with "Resume Collection" button on all pages when stopped by consecutive failures or site blocks.

Verification conclusion (2026-12-28): 2 items left unchecked; backend & mock browser passed in v2/v3.
- **v2/v3 passed**: 6 pages accessible, complete CN/EN texts, state preserved across switch (evidence 01, 04, 08; 04 checked appearance and zero console errors in embedded browser).
- **v4 status**: Verified CN/EN buttons & narrow-screen clicks without blockers; **v4 did not re-walk all 6 pages**.
- **Untested**: Full real-browser 6-page walkthrough, refresh, all modals, real IME input. 390px toast overlap waived.

<a id="a10"></a>

### A10 Catalog Selection & Saved Plans

Select by database, category, or whole table; separate plans from catalog and history. Depends on A02, A09.

- [ ] 6-DB tree supports multi-level check, search, select-all, invert, clear, overlap deduplication, live counts, and blocks empty runs.
- [x] Plans can be created, edited, and deleted consistently across restarts; deleting a plan does not delete raw tables; no period/area/indicator slicing.

Progress (2026-12-28): Tree controls and plan CRUD wired; plans used by schedules cannot be deleted; concurrent plan saves do not overwrite each other.

Verification conclusion (2026-12-28): #2 checked; #1 passed backend & mock browser in v2/v3.
- #1 unchecked: Selection/search/select-all/invert/dedup/counts verified in v2/v3 (evidence 01, 03); **v4 did not re-walk**; real-browser tree clicking untested.
- #2 checked (evidence 01, 03).

<a id="a11"></a>

### A11 Preflight Confirmation

Show new-fetch, resume/reuse, and unverified table counts before execution; explicit user confirmation required. Depends on A05, A08, A10.

- [ ] Preflight sums match total selected tables and actual requests; Cancel sends zero requests and keeps selections.
- [ ] Concurrent Confirm clicks create at most one task; stale preflight is invalidated on state changes.

Progress (2026-12-28): Preflight wired for new runs, retries, and updates; conflicting files match execution decisions; preflight invalidates if underlying files change.

Verification conclusion (2026-12-28): 2 items left unchecked; backend & mock browser passed in v2/v3 (evidence 01, 03, 05, 08: 3-bucket sums, 25 concurrent confirms creating 1 task, file-change invalidation); **v4 did not re-walk**; real-browser preflight modal untested.

<a id="a12"></a>

### A12 Real-Time Task Monitoring

Tasks page displays live progress, control buttons, and execution logs. Depends on A07, A09, A11.

- [ ] Auto-refresh status counts sum to task total, match backend records, and survive page refresh.
- [ ] Pause, Resume, Stop, and Retry Failed act only on the target task; logs locate table, timestamp, reason, and result.

Progress (2026-12-28): Polls every 2s; all 4 control buttons wired; independently verified.

Verification conclusion (2026-12-28): 2 items left unchecked; v2/v3 passed (evidence 01, 04); v4 verified accurate status after force-kill and full disk, **v4 did not re-walk 4 buttons**; real-browser auto-refresh and button clicks untested.

<a id="a13"></a>

### A13 Overview Coverage Stats

Compute coverage from catalog and raw versions; show recent tasks and update timestamps. Depends on A05, A12.

- [x] Catalog total, collected, complete, and coverage rate match local index, deduplicated across versions, separating unknown and incomplete with explicit denominator.
- [ ] Running count, anomaly count, and latest save time are verifiable; recent tasks link to details; distinguish empty state from zero without using sample counts.

Verification conclusion (2026-12-28): #1 checked (82/665 = 12.3%, evidence 01, 04, 12); #2 passed v2/v3 (01, 04) and v4 verified running count = 0, **v4 did not re-walk**; real-browser click-through from recent tasks untested.

<a id="a14"></a>

### A14 Original Table Preview

Original Data page restores raw tables offline without depending on cleaning or standard DB. Depends on A04, A09, A12.

- [ ] Inspect headers, hierarchy, raw values, units, notes, and source per version; spot-check against raw responses.
- [ ] Filter locally by period, area, and indicator with pagination; Clear restores full table; row counts verifiable; zero network requests or file mutations.

Verification conclusion (2026-12-28): 2 items left unchecked; v2/v3 passed cell-by-cell against 8 real tables (evidence 01, 04, 08); **v4 did not re-walk**; real-browser preview interaction untested, and indicator hierarchy is unavailable from NBS responses.

<a id="a15"></a>

### A15 System Settings

Configure language, default fetch mode, storage path, request interval, retries, and logging. Depends on A09, A11.

- [x] Defaults to Chinese and resume-missing, persists across restarts, supports reset to defaults, and requires explicit confirmation for default force-refresh.
- [ ] Invalid paths, intervals, and retry params error clearly; log settings verifiable; access-limit stop rules cannot be disabled.
- [x] Settings affect subsequent operations only without altering history, running tasks, or saved plans; changing storage path does not delete old files.

Progress (2026-12-28): Stop rules consolidated in `lock.py`: unwritable stop log blocks requests, failure count persists across tasks/restarts, lock/stop logs stay in project `data/`, 401/403/429/redirect/non-JSON/bad headers stop on 1st request, normal timeouts/disconnects still retry, corrupted `settings.json` leaves tasks queued with reason.

Verification conclusion (2026-12-28): #1 and #3 checked (evidence 01, 03); #2 passed v2/v3 mock-site rules (01, 03, 05, 08) and v4 real disk-image full-disk stop & force-kill checks (**v4 did not re-walk Settings page**). Untested: live 401/403/429, real-browser Settings clicks; power loss, external disk, restart auto-start, transient "Completed", UI details waived.

<a id="a16"></a>

### A16 Updates & Version History

Manual and weekly/monthly scheduled whole-table updates; track catalog changes and version history. Depends on A10, A11, A12, A14, A15.

- [ ] Weekly/monthly plans persist across restarts, run without modal when due, skip overlapping manual/scheduled runs, and log failures.
- [x] Simulate catalog additions, removals, renames, and path moves; show affected plans; keep old catalogs and raw versions queryable.
- [x] Preserve pre/post-update responses, sources, and timestamps for new periods and historical revisions; failures do not overwrite old versions; reruns do not double-count.

Project Lead decision (2026-12-28): New plans default to re-fetching selected whole tables (showing table count on save); "resume missing" remains optional with a warning that new periods won't be fetched.

Verification conclusion (2026-12-28): #2 and #3 checked (evidence 01, 06, 10); #1 passed v2/v3 via time-shifting (01, 03), **v4 not re-tested**. Untested: wall-clock trigger, real-browser Schedules page, and real NBS value revisions (verified with mocks).

<a id="a17"></a>

### A17 Batch Acceptance Report

Scale in order: 8 → 30 → target scope, passing each batch before expanding. Depends on A01–A16.

- [x] Batch 1 covers all 6 DBs and passes new fidelity/completeness checks; all 3 batches list version, reuse, requests, completeness, and failure reasons per table; unselected tables excluded from denominator.
- [x] Standalone retry of failed tables recorded; every target table has a verifiable conclusion (unknown ≠ pass); deliver coverage, progress, completeness, and diff reports with no unexplained diffs.

Verification conclusion (2026-12-28): Both items checked.

| Batch | Tables | Values | Requests | Result |
|---|---:|---:|---:|---|
| Batch 1 | 8 | 11,992 | 10 (4 reused) | All complete, independently verified |
| Batch 2 | 30 | 116,291 | 112 (8 reused) | All complete, independently verified |
| Batch 3 | 82 | 296,194 | 332 (30 reused) | All complete, independently verified |

- #1 & #2: Verified in evidence 04, 07, 10, 11, 12 (failed-table retry verified with mocks as all 3 batches had 0 failures).
- Batch 2 (112) and Batch 3 (332) include 10 and 11 pre-task estimation requests; formal reports recorded 102 and 321.
- Batch 3 target scope was 82 tables (`296,194` values) selected by Project Lead; 665-table full catalog (remaining 583) deferred until platform completion.
- All 82 tables imported into `nbs_v2.db` with zero diffs (evidence 13); suspicious values logged in `data/reports/可疑数据清单.csv`.

### Stage A Deferred Suggestions

Suggestions raised during independent verification that do not block Stage A acceptance:

| Task | Suggestion |
|---|---|
| A03, A08 | Preflight API ignores extra filter params (period/area) without error; still fetches whole table |
| A04 | `version.json.gz` records checksums of each response but has no checksum for itself |
| A04 | When `index.db` is valid but missing a whole table, `python index.py` must be run manually to rebuild |
| A05, A06 | Unswitched new versions stay in `data/archive/` rather than `data/rejected/`; killing right after version write but before task record causes re-fetch on resume |
| A05 | Monthly "not provided by website" rule not exercised on real data; late-starting areas or declared start earlier than first period still judged at table level |
| A05 | Overview, CLI summary, and preflight do not separately list "not provided by website"; complete tables in acceptance reports also write notes in the failure-reason column |
| A05 | Add a manifest to `data/evidence/` and later test other categories' quarterly tables, monthly boundaries, and 1940–1947 annual requests |
| A07 | Running CLI while a web task is active leaves a waiting task that can be manually stopped |
| A07 | Tables interrupted after receiving all responses but before finalizing show "reused" on resume with non-zero request count |
| A09 | Two screen-reader labels are fixed bilingual; rare unreachable errors (e.g., corrupted plan file) lack Chinese; schedule validation errors show internal field names |
| A10 | Re-saving a loaded plan containing a removed catalog table drops that table (notified only on the plan card) |
| A11 | Direct retry API bypasses preflight (web retry uses preflight); modal Cancel remains clickable briefly before submit response |
| A13 | Databases whose catalog was never fetched do not appear in the Overview per-DB table |
| A12, A13 | Site-block stops mark the task as "unexpectedly interrupted" and count toward anomalies; reason is in the top banner |
| A14 | Original table view without area selected shows only the first area; keyword search misses other areas; area names are Chinese only |
| A14 | JSON `null` displays identically to "not provided by website" (no `null` in current samples) |
| A15, A16 | Switching data folder restarts task IDs at 1; plan cards may treat an unrelated task as the previous run |
| A16 | Deleting a plan while creating a schedule from it can leave a dangling schedule reference |
| A16 | If any table in a scheduled plan is busy in another task, the entire schedule skips to next run |
| A16 | If NBS renames a 10-category folder, its tables disappear from the catalog (visible in Catalog Changes) |
| A15 | Force-killing during connection setup before noting "not sent" stops on restart (click Resume to proceed) |
| A15 | If server sends `103 Early Hints`, current HTTP library yields `103` and halts as non-data without inferring final status |
| A15 | Exiting before recording the 5th failed table allows 1 more fetch on resume; catalog fetch failures do not count toward consecutive failures (72 failed catalog requests in mock test did not stop) |
| A11 | High-concurrency Confirm clicks may drop some connections while still creating only one task |
| A07 | Legacy "fetched, unimported" tasks do not prompt to use `main.py --continue` |
| A17 | Final batch did not verify full plan coverage; after successful retry, report drops the first failure reason |
| A17 | Unit changes without value changes and newly added cells are not listed as diffs |
| A06 | Corrupted/missing rejection decision files require manual inspection; provincial new indicators covering partial provinces may prompt manual confirmation; range-text to single-number is not treated as value loss |
| A17 | Re-running an old target batch can pass without proving current version completeness; swapping prior-batch tables, reusing task IDs after deleting `tasks.db`, or hand-crafted reports missing `gate` can affect gating |
| A17 | Multiple missing-cell confirmations accumulate in reports (history count may exceed current missing cells, and restored cells may remain listed) |
| A17 | Manually deleting the latest failed report falls back to an earlier report |

## Stage B · Data Standardization & Query (10 Tasks; B05–B07, B10 Deferred Until Core Indicators Are Selected; B08 Superseded by N03; B09 Superseded by N02, N03, N06)

<a id="b01"></a>

### B01 Period Standardization

Preserve raw codes and normalize periods by frequency. Depends on A17.

- [ ] Output `YYYY`, `YYYYQn`, `YYYY-MM` for annual, quarterly, monthly; match source period names row-by-row.
- [ ] Isolate out-of-range months/quarters without mixing frequencies.

<a id="b02"></a>

### B02 Area Standardization

Maintain national and provincial area dictionary. Depends on B01.

- [ ] Separate national; unique mapping for 31 provinces; spot-check 3 provinces each for annual/quarterly/monthly.
- [ ] Log unknown codes without mapping to national; never zero-fill missing.

<a id="b03"></a>

### B03 Value Cleaning

Distinguish valid, missing, and anomalous values while preserving raw text. Depends on B01, B02.

- [ ] Keep 0 and negatives; count empty/`None` as missing; mark `--`/`…` as special missing; isolate invalid values without aborting.
- [ ] Raw slots = valid + missing + anomalous; regression on 3 tables (921 rows) and 8 tables (11,992 valid values).

<a id="b04"></a>

### B04 Unit Recognition

Preserve raw units; identify standard units from name, note, and base period. Depends on B03.

- [ ] Verify 55 sample indicators; keep price-index base periods without misclassifying as growth rates.
- [ ] Mark conflicting/insufficient info for review; never convert values during recognition.

<a id="b05"></a>

### B05 Indicator Dictionary

Register source DB/table, indicator ID, name, definition, and unit. Depends on B04.

- [ ] Query dictionary and raw text by table + indicator ID; keep distinct IDs with identical names separate.
- [ ] Idempotent reload; version definition changes.

<a id="b06"></a>

### B06 Indicator Classification

Maintain standard classification tree and source category mappings. Depends on B05.

- [ ] Traversable parent-child tree with no cycles or orphans.
- [ ] Reverse-lookup indicators/sources by category; list unclassified items separately.

<a id="b07"></a>

### B07 Cross-Table Same-Scope Mapping

Review comparability by definition, scope, frequency, base period, and unit. Depends on B05, B06.

- [ ] Treat the two year-end total population IDs as candidates; never auto-merge without confirmation.
- [ ] Confirmed mappings are bidirectionally traceable; incomparable items record reason and effective periods.

<a id="b08"></a>

### B08 Traceable Conversion (Superseded by [N03](#n03))

Convert confirmed same-scope data to latest units by rule. Depends on B04, B07.

- [ ] Verify 10k-yuan/yuan and kg/kg; store converted value, target unit, rule version, and factor; raw value unchanged; idempotent.
- [ ] Industry conversions require business confirmation; base-period/scope changes only warn; isolate unknown relations.

<a id="b09"></a>

### B09 Standardized Database (Superseded by [N02](#n02), [N03](#n03), [N06](#n06))

Build standard DB independently from raw versions with full lineage. Depends on B01–B08.

- [ ] Key by `(db, table, indicator, area, period, version)` without cross-DB overwrites; idempotent on double import.
- [ ] Roll back per table on reconciliation failure without touching raw files; rebuildable offline.

<a id="b10"></a>

### B10 Combined Query

Query by indicator, category, area, period, frequency, and unit. Depends on B09.

- [ ] Combined filters and pagination match DB directly with no omissions or duplicates.
- [ ] Distinguish raw vs. converted values; label unit, scope, and source; never mix frequencies.

## Stage C · Data Quality & Standard Service (9 Tasks, Deferred Until Core Indicators Are Selected)

<a id="c01"></a>

### C01 Quality Rules

Define versioned quality check rules. Depends on B10.

- [ ] Positive/negative test cases for duplicate keys, missingness, out-of-range, and anomalous swings.
- [ ] Log rule version, scope, hit count, and reason per run.

<a id="c02"></a>

### C02 Completeness & Gaps

Detect missing periods, missing areas, and processing omissions in standard series. Depends on C01, A05.

- [ ] Detect expected periods by frequency; distinguish source missing, uncollected, processing omission, and N/A.
- [ ] Report down to table, indicator, area, and period; never auto-fill unknowns with zero.

<a id="c03"></a>

### C03 Cross-Table Reconciliation

Reconcile same-scope duplicate indicators and verifiable totals. Depends on C01, B07.

- [ ] Expand `review.py` cases without depending on `sample.py`; check by comparable periods and units.
- [ ] Record both sources, diff, and tolerance; skip incomparable items with reason.

<a id="c04"></a>

### C04 Scope Management

Segment series by scope, definition, and base-period changes. Depends on C03.

- [ ] Generate candidates from table-name year ranges and note keywords; record confirmed start/end dates and basis.
- [ ] Warn on cross-segment queries; never splice unconfirmed segments.

<a id="c05"></a>

### C05 Data Lineage

Link raw responses, standard values, rules, and quality results. Depends on B09, C04.

- [ ] Trace backward from result to source version, batch, cell, and conversion rule.
- [ ] Trace forward from source value to affected records; sample recomputation matches.

<a id="c06"></a>

### C06 Revision Diff

Identify additions, deletions, and value changes across versions. Depends on A16, C05.

- [ ] List before/after values, versions, and timestamps per key; distinguish source revisions from rule changes.
- [ ] Same-version diff yields zero changes; uncollected data is not marked deleted.

<a id="c07"></a>

### C07 Exception Handling

Establish pending-review, handling, and re-verification workflow. Depends on C02, C03, C06.

- [ ] Log reason, owner, resolution, and status transitions without altering raw values.
- [ ] Close on re-verification pass; reopen on recurrence; retain history.

<a id="c08"></a>

### C08 Quality Page

Provide bilingual quality page separate from Stage A's 6 pages. Depends on C07, A09.

- [ ] Missing/anomaly/duplicate stats and filtered details match reports and trace to raw values.
- [ ] Trigger confirmed re-fetch for anomalous tables without re-running normal tables; compare old/new reports.

<a id="c09"></a>

### C09 Standard Data Service

Publish versioned standard data API as the sole integration point for Layer 2. Depends on B10, C05, C08.

- [ ] Document parameters, fields, frequency, area, unit, scope, version, quality flags, and errors.
- [ ] Reconcile sample calls against standard DB; pagination without gaps/duplicates; invalid params error; callers never read internal DB or raw files directly.

<a id="web-flow"></a>

## Stage A Web End-to-End Acceptance (Pending)

Walk through both Chinese and English, verifying state preservation on language switch across all pages and modals:

- [ ] Verify empty state and real coverage on Overview; navigate Catalog → Provincial Monthly → Price Indices → CPI, select whole table `上年同月=100 (2026-)`, and save plan.
- [ ] Preflight shows 1 DB, 1 table, and reuse/fetch/unknown counts; Cancel sends no requests and keeps selection; Confirm twice concurrently creates 1 task.
- [ ] Verify progress/logs and Pause/Resume/Stop/Retry on Tasks page; verify background batches cover all available areas, periods, and indicators.
- [ ] Restore headers, raw values, and notes on Original Data page; filter locally by Beijing, Shanghai, Guangdong and Jan–Mar 2026; Clear restores full table with zero re-fetches.
- [ ] Save and restart Settings; verify defaults and request controls; explicit confirm for force-refresh; reset to defaults preserves plans and raw tables.
- [ ] Save weekly/monthly schedules; trigger on time after restart without modal; compare catalog changes and version history; open task details from Overview.

<a id="mapping"></a>

## Legacy Task Mapping

Legacy T01–T06 acceptance conclusions are preserved. Remaining items migrate or pause as below; parts of T07b are implemented and return in A05, A06, and B09.

| Legacy ID | New Task & Disposition |
|---|---|
| T01 | [A01](#a01) Reuse environment acceptance |
| T02 | [A02](#a02), [A03](#a03), [A04](#a04), [A17](#a17) Reuse 6-DB samples |
| T03 | [B01](#b01) Period standardization |
| T04 | [B02](#b02) Area mapping |
| T05 | [B03](#b03), [B04](#b04) Value cleaning & unit recognition |
| T06 | [A03](#a03), [A04](#a04) Unified entry & decoupled fetch/save; [B09](#b09) DB import & reconciliation |
| T07 | T07a paused; T07b moved earlier to [A05](#a05), [A06](#a06) |
| T08 | [A07](#a07), [A12](#a12) Task logging & control |
| T09 | [A05](#a05) Raw completeness; [C01](#c01)–[C03](#c03), [C07](#c07) Standard quality & reconciliation |
| T10 | [A17](#a17) Batch acceptance |
| T11 | [A02](#a02), [A10](#a10) Catalog & plans |
| T12 | [A08](#a08) Shared API |
| T13 | [A09](#a09) Bilingual 6-page shell |
| T14 | [A10](#a10) Whole-table selection; dimension filtering moved to [A14](#a14) |
| T15 | [A03](#a03), [A08](#a08), [A11](#a11) Confirmed fetch & save |
| T16 | [A07](#a07), [A12](#a12) Monitoring & control |
| T17 | [A14](#a14) Raw preview, [A16](#a16) Manual update, [B10](#b10) Standard query |
| T18 | [C08](#c08) Quality page |
| T19 | [A16](#a16) Weekly/monthly updates & history, [C06](#c06) Revision diff |
| T20 | [B08](#b08) Traceable conversion |
| T21 | [A13](#a13) Overview raw coverage stats |
| T22 | [A11](#a11) Whole-table preflight confirmation |
| T23 | [A15](#a15) Extended system settings |

<a id="history"></a>

## Historical Acceptance Records (Legacy, 2026-12-27)

Preserves original acceptance criteria, commands, and limitations. Current usage follows [README.en.md](./README.en.md); legacy T08 corresponds to A07. Historical priorities do not affect the new stage order.

<a id="t01"></a>

#### T01 Runtime Environment (P0)

Define supported Python version, maintain `requirements.txt` and README. Local only. No prerequisites.

- [x] Specify minimum/tested versions; clean venv install succeeds per README.
- [x] Import core modules, start, and exit cleanly; record commands and versions.

Acceptance record (2026-12-27): macOS, Python 3.14.7, requests 2.34.2. Clean venv ran all 3 commands in README Step 2 and exited cleanly.

<a id="t02"></a>

#### T02 Six-Database Real Samples (P0)

Build offline reusable real samples for testing/acceptance only (not formal collection). Mock responses test error branches only. Depends on T01.

- [x] Keep original 3 tables plus ≥1 from each of the other 5 DBs (≥8 tables total).
- [x] Decompress and parse each file; verify source, timestamp, DB/table IDs, and payload.
- [x] Empty responses, bad structures, or failed requests never count as success.

Acceptance record (2026-12-27): `python sample.py --check` passed all 8 files (34 requests, no rate limits). 66 offline tests passed; independently verified. Not compared cell-by-cell against web UI.

<a id="t03"></a>

#### T03 Period Standardization (P0)

Parse source period codes and preserve frequency without cross-frequency aggregation. Depends on T02.

- [x] Raw codes preserved; `2025YY`, `202503SS`, `202511MM` yield `2025`, `2025Q3`, `2025-11`.
- [x] Distinct frequencies in the same year do not collide; out-of-range/unknown formats logged.

Acceptance record (2026-12-27): 71 offline tests passed; 11,992 rows across 8 tables matched source Chinese period names row-by-row; independently verified. Bad period codes fail the table fetch to `data/rejected/` and are re-checked on clean.

<a id="t04"></a>

#### T04 Area Mapping (P0)

Build area table separating national and provincial codes without inferring missing areas. Depends on T02.

- [x] 1-to-1 mapping for 31 provincial codes/names; national listed separately.
- [x] Spot-check 3 provinces each for provincial annual/quarterly/monthly against source.
- [x] Unknown areas error and keep raw code without mapping to national or zero-filling.

Acceptance record (2026-12-27): 78 offline tests passed. `areas` table has 32 rows; 31 provinces match source English names. Beijing, Guangdong, and Xinjiang matched raw files row-by-row across 3 provincial tables; independently verified. Not compared against web UI.

<a id="t05"></a>

#### T05 Units & Anomalies (P0)

Clean names and units while preserving raw values/units. Auto-detect standard units from NBS name, unit, and notes; leave conflicting/insufficient cases blank for review. Depends on T02.

- [x] Keep 0 and negatives; count empty/`None` as missing; preserve `--`/`——`/`…`/`...` as special missing.
- [x] Isolate invalid values with reason and continue; leave unknown units for review without guessing conversions.
- [x] Raw slots = valid + missing + anomalous per table; special missing counted once; original 3 tables have 385, 231, 305 valid rows.

Acceptance record (2026-12-27): 86 offline tests passed; 11,992 valid values across 8 tables reconciled; all 55 indicator units auto-detected (3,212 price-index rows tagged `指数（上年同月=100）`); original 3 tables matched old DB (385, 231, 305). Passed 3rd independent verification.

Known limitations: standalone `元` in notes or units outside parentheses are not recognized; long notes are skipped; remaining 657 tables lack real samples.

<a id="t06"></a>

#### T06 Single-Command Import (P0)

`main.py` as sole formal entry: fetch, save, clean, import, and reconcile per table as a transaction unit, shared by web UI and scheduler. Whole tables only; 8 samples for acceptance only. Depends on T01–T05.

- [x] No-arg or `--help` prints usage only; invalid, missing, ambiguous, or conflicting args error without network or file writes.
- [x] `--table` processes specified tables (deduplicated); `N` processes at most `N` unfinished tables; formal flow never uses `sample.py`.
- [x] 8 sample tables complete end-to-end in one command with row-by-row value/unit verification; cross-DB keys stay independent.
- [x] Re-importing twice leaves keys, counts, and values identical; DB recoverable offline from files alone.
- [x] Simulated write failure or reconciliation mismatch rolls back that table without affecting other tables.

Acceptance record (2026-12-27): 106 offline tests passed. One command processed 8 sample tables in a test copy (11,992 rows matching raw files; idempotent on 2x re-import); errors, mismatches, interruptions, and blocks tested with mocks; independently verified. Live NBS fetch had not yet run with the new entry; formal DB not yet created.

Known limitation: persistently failing tables remained unfinished and consumed `N` slots (handled by T08).

## Risks & Open Items

API changes may break requests (check `catalog.py` and `fetcher.py` first). Stop immediately on access blocks. Keep local backups of raw files and databases. Before formal deployment, confirm automated collection and data usage requirements, unit/scope approvers, weekly/monthly schedules and release calendars, and server/login requirements. Evaluate PostgreSQL and Docker for multi-user deployment.
