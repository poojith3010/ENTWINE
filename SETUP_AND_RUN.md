# ENTWINE Setup and Run Guide

This guide covers a fresh Windows/PowerShell setup, historical ingestion,
Digital Twin bootstrap, dashboard/API launch, optional live demonstrations,
validation, and safe shutdown. Run commands from the repository root.

The project has two related workflows:

1. **Historical ingestion and Digital Twin** — TimescaleDB, the Module 1/2
   schema and data, twin models/state, FastAPI, and Gradio.
2. **Optional demonstrations** — simulated live-meter data, local Ollama chat,
   and real telemetry connectors. These are not required to use the core API
   and dashboard.

See [README.md](README.md) for the architecture overview and
[Running Instructions.md](Running%20Instructions.md) for additional
demonstration details.

## 1. Prerequisites

- Windows 10/11, PowerShell, and Python 3.10 or later. Python 3.11 x64 is the
  version currently installed in this workspace.
- Docker Desktop for Windows with its Linux container engine running. The
  repository includes a TimescaleDB service in [docker-compose.yml](docker-compose.yml).
- The repository's `real time energy data/` directory for historical
  ingestion. Keep this data in place.
- Optional: Ollama, for the local AI assistant only.

### Current workspace status

At the time this guide was prepared, `.venv` and `.env` already exist, all
dependencies listed in `requirements.txt` are installed in `.venv`, and
`pip check` reports no broken requirements. Historical source data is present.
Docker Desktop is installed and running, and the TimescaleDB container is
healthy. The database has 281,987 historical telemetry rows; the Twin bootstrap
completed with readiness status `ready`, all five migrations applied, nine
Twin-state rows, nine active CAFA models, and eight active GrCF models. Ollama
is optional and is not installed here. The bootstrap has queued 40 async
explanation jobs; the job worker in Section 6 processes them when started. On a
fresh checkout, follow all setup steps below rather than relying on this
workspace state.

## 2. Prepare Python and environment settings

Open PowerShell in the repository root:

```powershell
Set-Location "E:\Final Year Project\ENTWINE"
```

For a new checkout, create and populate the virtual environment:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip check
```

If PowerShell blocks activation, allow it for the current terminal only:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Do not install packages with a different Python interpreter. Verify the active
one with:

```powershell
python --version
python -c "import sys; print(sys.executable)"
```

The repository-root `.env` is ignored by Git and must not be committed. Keep
its database settings consistent with the TimescaleDB container:

```dotenv
DB_HOST=localhost
DB_PORT=5432
DB_NAME=entwine_twin
DB_USER=entwine_admin
DB_PASSWORD=replace_with_a_local_password
DB_SSLMODE=prefer
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=10
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE=1800
```

`docker-compose.yml` reads `DB_PASSWORD` from the root `.env` when it first
initializes the database volume. Choose the password before the first
initialization and use the same value in `.env` and the container. Changing
this setting later does **not** change the password stored in an existing
database volume. Do not print or share `.env` contents.

## 3. Start TimescaleDB

Install/start Docker Desktop, wait until its engine is ready, then verify the
Docker server responds:

```powershell
docker info
```

Start the database from the repository root and wait for `healthy`:

```powershell
docker compose up -d
docker compose ps
docker compose exec timescaledb pg_isready -U entwine_admin -d entwine_twin
```

If the database is still starting, check its logs:

```powershell
docker compose logs --tail 100 timescaledb
```

The named `timescaledb_data` volume preserves database contents when the
container stops. **Do not use `docker compose down -v`** unless you deliberately
intend to erase the database.

## 4. Initialize schema and ingest historical data

Run these commands once the database reports ready. They are safe to rerun:

```powershell
$env:PYTHONUTF8 = "1"
python registry/init_registry.py
python -m ingestion.run --migrate --register-assets
```

Optionally check the file parsers without writing telemetry:

```powershell
python -m ingestion.run --dry-run
```

Load the historical sources, then run the data-quality checks and reconciliation:

```powershell
python -m ingestion.run --ingest
python -m ingestion.run --validate
python -m ingestion.run --reconcile
```

The input files are read from `real time energy data/`. Review command output
for failed or unresolved sources before continuing. The ingestion `--rerun`
option is idempotent and can be used after new source files are added:

```powershell
python -m ingestion.run --rerun
```

## 5. Bootstrap and verify the Digital Twin

Once all nine in-scope Powerhouse 1 sources have been registered and ingested,
let the readiness bootstrap apply missing Twin migrations, derive baselines,
train missing per-asset models, and initialize twin state:

```powershell
python -m twin.ready --bootstrap --check
```

The command prints a JSON readiness report. Continue when `"status"` is
`"ready"` and `"blockers"` is empty. Bootstrap/model training may take several
minutes. If blockers remain, resolve the reported prerequisite first; do not
start the dashboard against an uninitialized database.

Optional parity verification and queued explanation processing:

```powershell
python -m twin.parity
python -m twin.worker jobs --once
```

## 6. Run the API and dashboard

### Recommended: separate terminals

Open two PowerShell terminals in the repository root and activate `.venv` in
each.

**Terminal 1 — FastAPI:**

```powershell
$env:PYTHONUTF8 = "1"
python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

**Terminal 2 — Gradio dashboard:**

```powershell
$env:PYTHONUTF8 = "1"
python dashboard/app.py
```

**Terminal 3 — async GrCF/GridReason job worker:**

```powershell
$env:PYTHONUTF8 = "1"
python -m twin.worker jobs
```

The worker processes queued anomaly explanations. Without it, explanation
requests remain queued; the one-command launcher below starts this worker for
you.

Open:

- Dashboard: <http://127.0.0.1:7860>
- API documentation: <http://127.0.0.1:8000/docs>
- API health: <http://127.0.0.1:8000/health>
- Twin readiness: <http://127.0.0.1:8000/api/v2/twin/readiness>
- Twin state: <http://127.0.0.1:8000/api/v2/twin/state>

PowerShell smoke checks:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/api/v2/twin/readiness
```

### One-command launcher

After bootstrap, the readiness launcher can start the API, async GrCF worker,
and dashboard together:

```powershell
python -m twin.ready --bootstrap --serve
```

Add `--live` only when you want the synthetic continuous Twin feed:

```powershell
python -m twin.ready --bootstrap --serve --live
```

This feed is simulated telemetry, not a connection to physical equipment.
Press `Ctrl+C` to stop the services started by the launcher.

## 7. Optional workflows

### Local AI assistant

The dashboard works without Ollama; only the assistant needs it. Install/start
Ollama separately, then fetch the default model:

```powershell
ollama pull qwen2.5:3b
```

The defaults are `OLLAMA_BASE_URL=http://127.0.0.1:11434` and
`OLLAMA_MODEL=qwen2.5:3b`. Override them in the shell before launching the
dashboard if needed:

```powershell
$env:OLLAMA_BASE_URL = "http://127.0.0.1:11434"
$env:OLLAMA_MODEL = "qwen2.5:3b"
python dashboard/app.py
```

### Historical replay and operator actions

With the API running, use the Digital Twin dashboard controls for replay,
forecasting, anomaly inspection/triage, and PF what-if analysis. The replay
worker can also be run from a separate terminal:

```powershell
python -m twin.worker replay --speed 0
```

### External telemetry connector

The example [SCADA connector configuration](config/scada_sources.example.json)
is a CSV-drop example. Set `drop_dir` to the actual folder receiving telemetry,
then run one poll:

```powershell
python -m twin.worker connector --config config\scada_sources.example.json --once
```

For continuous polling, omit `--once`. Configure HTTP or Modbus endpoints and
register mappings for the actual device before using those connector types.
Do not put real credentials in a committed config file.

### Simulated one-minute meter demonstration

The simulator writes synthetic data separately from historical telemetry. With
the API running, start and inspect a short demo:

```powershell
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/v1/simulator/start `
  -ContentType "application/json" `
  -Body '{"simulation_id":"demo-ph-a","duration_minutes":15,"interval_seconds":60,"abnormal_start_minute":5,"abnormal_duration_minutes":4,"random_seed":20261030}'

Invoke-RestMethod http://127.0.0.1:8000/api/v1/simulator/status
```

Stop it when finished:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/v1/simulator/stop
```

The separate 15-minute-cadence CAFA/GrCF validation experiment can be run with:

```powershell
python -m validation.live_meter_simulation
```

### Optional legacy Block A pipeline

For the legacy single-meter pipeline, use the idempotent verification workflow:

```powershell
python run_block_a_pipeline.py --verify
```

It may rerun ingestion/model work and is not required for the nine-source
Digital Twin workflow above. Avoid `--reset` unless you explicitly intend to
clear the Block A tables and rebuild them.

## 8. Tests

Run unit tests from the project root:

```powershell
python -m pytest tests -q
```

Some tests require the local database, migrations, historical data, or model
artifacts. Run database-backed tests only against a development database, not
a production database. To run the older unittest-compatible tests:

```powershell
python -m unittest discover tests -v
```

## 9. Shutdown and troubleshooting

- Stop API/dashboard terminals with `Ctrl+C`.
- Stop the database while retaining its data:

  ```powershell
  docker compose down
  ```

- **Docker pipe/daemon error:** Docker Desktop is not running or its engine has
  not finished starting. Start Docker Desktop and confirm `docker info` works.
- **Database connection/authentication error:** confirm `.env` host, port,
  database, user, and password. For an existing volume, the container's initial
  password may differ from the current `.env`; do not delete the volume to
  bypass this.
- **Port already in use:** check ports `5432`, `8000`, and `7860`, then stop the
  conflicting service or deliberately configure a different port.
- **Readiness blockers:** run historical registration/ingestion first, then
  rerun `python -m twin.ready --bootstrap --check` and follow its reported
  blockers.
- **Assistant unavailable:** the core API/dashboard still run; start Ollama and
  install the selected model only if you need chat.
