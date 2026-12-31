# NBS Macro Data Platform

[中文](README.md) · [Design and plan](PROJECT_PLAN.en.md) · [Acceptance history](TASK_ACCEPTANCE_HISTORY.en.md)

The local bilingual UI supports table selection, manual and scheduled collection, resuming tasks and previewing source data. Each fetch covers all available periods, regions and indicators. Preview filters affect only the display.

The current release archives raw JSON under `data/archive/` and uses SQLite for tasks, indexes and imported data. The CLI archives by default. Add `--import` to clean and import.

## Run locally

Use Python 3.14 (tested with 3.14.7).

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python server.py
```

Open the [local UI](http://127.0.0.1:8000). Back up `data/` separately. It is excluded from Git. Run `python catalog.py` to inspect saved catalogs offline.

## Target architecture (planned)

Develop and verify the system locally first. The same system will then run in the cloud, collect directly from NBS and serve authorized queries and CSV exports through the same Web interface. PostgreSQL will handle all runtime database storage. Raw JSON files stay in a separate archive.

![Four-layer target architecture. Blue arrows show calls and green arrows show data flow.](docs/architecture.en.svg)

The current priority is [catalog coverage and sample collection](PROJECT_PLAN.en.md#n07). [PostgreSQL migration](PROJECT_PLAN.en.md#n02) has yet to start. [Cloud deployment](PROJECT_PLAN.en.md#n09) is deferred.
