# NBS Data Platform

[中文](README.md)

Automatically collects whole macro-economic tables from the National Bureau of Statistics of China (NBS), preserves historical versions, cleans and imports data into SQLite, and provides a local bilingual management web UI.

## Features

- **Whole-Table Collection & Versioning**: Fetches full available periods, regions, and indicators per table across 6 national/provincial databases (annual, quarterly, monthly). Every fetch is archived as an immutable version (`data/archive/`) with offline completeness checks and version history.
- **Resumable Fetch & Offline Import**: Separates raw fetching from cleaning/importing. Supports resuming paused/interrupted tasks or retrying failed tables; `--import` or `database.py` cleans and imports data into SQLite (`data/nbs_v2.db`) without altering original NBS values.
- **Local Bilingual 6-Page Web UI**: Includes Overview, Catalog, Tasks, Original Data, Schedules, and Settings pages with live Chinese/English switching while preserving current UI state.
- **Scheduled Updates**: Configure weekly or monthly schedules for saved collection plans in the web UI; due schedules automatically launch tasks and validate new versions.
- **Multi-Layer Safety Guards**:
  - **Auto-Stop on Access Limits**: Immediately halts all fetching on HTTP 401/403/429, non-JSON responses, unexpected redirects, malformed headers, or 5 consecutive table failures; requires explicit user resume.
  - **Auto-Stop on Full Disk**: Halts immediately when disk space runs out without marking partial tables as complete or corrupting existing versions, and never auto-resumes after freeing space.
  - **Shrinking-Version Guard**: Blocks new versions that lose periods/cells or degrade numeric values to empty/placeholders; keeps the old version until the user inspects the diff list and confirms twice.

## Quick Start

> Requirements: Python >= 3.14 (tested on 3.14.7). Dependencies are listed in `requirements.txt` (`requests==2.34.2` only).

### 1. Install Dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 2. Start the Local Web UI

```bash
python server.py
```

Open `http://127.0.0.1:8000` in your browser (binds to localhost only; press `Ctrl+C` to stop and pause running tasks).

### 3. Common CLI Commands

```bash
# Update the 6-database catalog (run before first use; accesses network)
python catalog.py --update

# Fetch up to 3 unfinished tables in catalog order (raw archive only)
python main.py 3

# Fetch a specific table and clean/import into SQLite (format: db_code:table_id)
python main.py --table 3:6331ad868e8b4f55b8e9b6e765609ce1 --import

# Continue or retry an existing task
python main.py --continue 12
python main.py --retry 12

# Inspect and control tasks
python tasks.py
python tasks.py pause 12
python tasks.py resume

# Run automated tests (real-sample tests are skipped when local samples are absent)
python -m unittest
```

## Roadmap

| Stage | Status | Scope & Baseline |
|---|---|---|
| **Stage A · Whole-Table Collection & Raw Management** | Completed & merged to `main` | Delivered A01–A17; accepted on a scoped sample of 82 tables / 296,194 values |
| **Stage B · Standardization & Query** | Planned | B01–B10: period/region/unit standardization, indicator dictionary, cross-table mapping & query |
| **Stage C · Data Quality & Standard Service** | Planned | C01–C09: quality rules, gap/revision tracking, lineage, quality UI & standard data API |
| **Full Catalog Collection** | Pending | 665 tables across 10 enabled categories (remaining 583 tables deferred until full platform completion) |

## Project Structure

- `main.py` — Unified CLI entry point (whole-table fetch, resume, retry, and `--import`)
- `server.py` — Local HTTP server (`127.0.0.1:8000`) serving web APIs and static assets
- `service.py` — Shared backend interface used by CLI, web UI, and scheduler
- `storage.py` / `completeness.py` — Raw response archiving, version history, and completeness verification
- `clean.py` / `database.py` — Offline cleaning, unit/period standardization, and SQLite import
- `tasks.py` / `updates.py` — Persistent task control (pause/stop/resume) and schedule execution
- `web/` — Zero-dependency HTML/CSS/JS bilingual 6-page frontend (see [web/README.md](web/README.md))
- `项目设计与计划.md` — Detailed architecture, 36-task plan, and acceptance records (in Chinese)

## Notes

1. **Back up `data/` regularly**: `data/` stores all raw versions, version history, indexes, `tasks.db`, and `nbs_v2.db`. Damaged or missing version files/records require backup restoration.
2. **`data/` is excluded from Git**: `.gitignore` ignores `data/` and generated data/report/lock files; fresh clones do not include collected data or local suspicious-value reports.
3. **Known boundaries & untested cases**: HTTP 401/403/429 stop rules were verified against a local mock server and have not been encountered on the live NBS site. Sudden power loss, wall-clock schedule triggers, external disk edge cases, and minor UI details are documented in the detailed design doc.

## Documentation

For full system design, database schema, completeness rules, 36-task acceptance evidence, and known limitations, see [项目设计与计划.md](项目设计与计划.md).
