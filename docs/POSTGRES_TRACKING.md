# Site registration and PostgreSQL track storage — 2026-11-06

The dashboard and API now register sites/cameras, select the active camera, and persist live road-user tracks to PostgreSQL. Capture remains CPU-only and opt-in. The current site is **Local USB test site**, with **Razer Kiyo X - USB test** registered against `alain-camera-01`. Registration/activation did not open the USB camera. Real capture stays stopped until Start.

## Use the feature

Open `http://127.0.0.1:5173/`. The Sites and cameras panel lets you create a site (IANA timezone, default `Asia/Dubai`), register its camera, and explicitly activate a camera. Activation is available only while capture and analysis are stopped. The current installation captures one USB source; its media path must match `alain-camera-01`. Other camera metadata can be registered, but this batch does not implement multiple simultaneous physical feeds or source switching.

Start is enabled after valid activation. On explicit Start the API verifies the registered source, hashes the local model, registers its configuration/version, binds the capture context and starts the existing camera/CPU worker. Missing registration returns 409; unavailable storage returns a safe 503 before capture starts. API/health polling never starts the camera.

The saved-track panel shows actual PostgreSQL record totals/by-label, recent tracks for the active camera, first/last sightings, latest confidence, session-qualified source IDs and closure status. These are track records, not traffic-volume or movement counts. Track IDs can change after occlusion/reconnection. The observed generic label is shown separately from the unvalidated study class.

## Data path

```mermaid
flowchart LR
    V["CPU OTVision worker"] -->|"validated frame metadata"| A["Analysis supervisor"]
    A --> Q["Bounded ingress queue"]
    Q --> O["Local SQLite metadata outbox"]
    O -->|"background retry / replay"| P[("PostgreSQL")]
    P --> R["Registry / saved-track API"]
    R --> D["Dashboard"]
```

The supervisor enqueues each accepted advancing frame once, independently of browser requests. It sends only session ID, frame ID, timestamp, objects and optional tracker lifecycle metadata; JPEG/base64 and raw images are excluded. The [motion tracking update](TRACKING_IMPROVEMENTS.md) changes association and confirmation while retaining model inference, detector thresholds, precision and CPU thread settings. The callback performs no SQL or disk I/O.

The background writer journals normalized metadata to `data/persistence/tracks.sqlite3` using SQLite WAL, then applies it to PostgreSQL. PostgreSQL outages trigger bounded retry backoff from 0.5 to 30 seconds. Already journaled records survive writer restart. A session's last committed frame ID makes replay after PostgreSQL commit/local-delete interruption idempotent; repeated frames do not increase observation counts.

Ingress is bounded to 2,048 events; the disk outbox has a 250,000-event safety limit. Overflow or local storage failures produce an error and a rejected-event counter. The dashboard keeps that counter visible after a transient error clears. Counters are for the current API process, not a permanent audit log. Metadata waiting only in the RAM queue can be lost on a hard process/system crash before its SQLite commit. Normal API shutdown drains accepted work to the local outbox; unresolved PostgreSQL writes replay at the next startup. This is a single local writer design, not a distributed durable ingest service.

An explicit Stop or worker failure queues session closure before the supervisor releases the worker. The default motion tracker saves only confirmed tracks (three real observations), backfilling their first sighting and absolute observation count. Its explicit expiry events close a row after the 1.5-second recovery window. A short gap and successful reassociation update the same row; predictions do not count as observations. Legacy IoU mode retains closure after 11 missed analyzed frames. Empty frames therefore also matter. Track `ended_at` records the last actual sighting, not the later Stop time. A forcibly interrupted API may leave an open historical record; the UI calls it an open record rather than claiming it is currently active.

## Schema and classification

Migration `a4b7c8d91e20` adds:

- `cameras.is_active`, with a partial unique index allowing one active source.
- `analysis_sessions`, linking the real worker session UUID to camera/model provenance and its replay checkpoint.
- Track session/source identity, observed label, last sighting, observation/miss counts, first/last frame IDs, last normalized box and closure reason.
- A unique `(camera_id, session_id, source_track_id)` identity and relevant integrity constraints/indexes.
- Generic class codes `PERSON`, `BICYCLE`, `CAR`, `BUS`, `TRUCK`, reusing existing `MOTORCYCLE`.

All six requested labels are saved: person, bicycle, car, motorcycle, bus and truck. Existing `LV`, `MV`, `HV` definitions remain separate. No car/bus/truck-to-LV/MV/HV translation is inferred. Added identity fields are nullable for legacy rows; new writer records always provide them. Confidence is the latest accepted observation, and the saved box is the latest normalized box; this batch does not store full trajectories or per-frame imagery.

Model-version records contain the actual ONNX SHA-256, weight reference, license identifier and relevant CPU/detector/tracker settings. They are created idempotently when capture is prepared. Site and camera metadata survive API restarts; camera start intent does not.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET/POST /api/sites` | List/register sites |
| `GET/POST /api/cameras` | List/register cameras |
| `POST /api/cameras/{camera_id}/activate` | Explicitly select the stopped source; JSON `{}` |
| `GET /api/registry/status` | Active source, eligibility, persisted counts and saving health |
| `GET /api/tracks?camera_id=...&limit=25&cursor=...` | Bounded cursor-paginated saved tracks |
| `GET /api/system/status` | Existing operational status plus persistence snapshot |

Writes use the same local-client, allowed-origin and JSON-content controls as camera operations. Registration and camera Start share the lifecycle lock, preventing a source switch during Start. DB/API errors are sanitized; connection strings and credentials are not returned. This remains a local development installation, not an authenticated multi-user deployment.

## Migration and runtime

A verified custom-format database backup was created at `data/backups/before-track-persistence-20261106-122740.dump` before the additive public migration. The migration was applied and `alembic check` found no model/schema difference. The upgrade/downgrade/upgrade path was additionally tested in a temporary isolated PostgreSQL schema. No public downgrade was run. Downgrade deliberately retains generic class seed rows to avoid breaking references in populated databases.

Windows Application Control currently blocks the generated venv redirect executables. The pinned CPython 3.12.13 runtime itself is permitted. `scripts/run-python.py` starts with that interpreter's `-I -S` isolation, loads only the selected locked environment's packages and editable sources, and retains that environment's prefix. API/worker launchers use this path; no OS security settings, packages or CPU/GPU selection were changed.

Example checks from the project root:

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/run-python.py --venv backend/.venv -- -m unittest discover -s backend/tests -v
& $python -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p 'test_*.py' -v
```

PostgreSQL integration tests require explicit `TEST_DATABASE_URL`. They create and remove only random `test_traffic_*` schemas; they do not place test traffic in public tables. For the local app database, supply its URL inside the test process without printing it:

```powershell
@'
import os, unittest
from traffic_api.settings import settings
os.environ['TEST_DATABASE_URL'] = settings.database_url
result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('backend/tests'))
raise SystemExit(not result.wasSuccessful())
'@ | & $python -I -S scripts/run-python.py --venv backend/.venv -- -
```

## Validation and limits

- **55 backend tests passed with PostgreSQL integration enabled**, plus **25 vision tests**. Frontend TypeScript/Vite production build passed.
- Actual CPU OpenVINO detection processed 24 frames of the bundled local traffic fixture through the real supervisor callback and outbox into an isolated PostgreSQL schema: **8 tracks / 153 observations**, correct labels, identities, observation counts and closure; zero rejected events and zero pending writes at completion. The test schema was removed afterward.
- PostgreSQL tests cover all six labels, prefixed OTVision IDs, duplicate replay, session closure, missing-track closure and outage/restart replay.
- The real dashboard created and activated the local test site/camera. Start became enabled, while both camera and analysis stayed stopped and no camera-start request was made.
- Local evidence is under ignored `output/vision/postgres/`, including `integration.json`, `registry-ui.json`, test logs and the fixture-only diagnostic scripts. Production saved-track count remains zero until real capture is started; fixture data was not inserted into the study's public tables.

A subsequent [actual USB/PostgreSQL acceptance test](USB_POSTGRES_LIVE_TEST.md) measured 27.7 analyzed fps over 59.5 seconds with persistence enabled and directly matched live person track IDs to saved rows. It also verified session closure/restart and retained earlier records. The camera was left running after that test. Movement counting, validated LV/MV/HV classes, calibrated speeds, trajectory retention, study reports and long-duration production validation remain future work.
