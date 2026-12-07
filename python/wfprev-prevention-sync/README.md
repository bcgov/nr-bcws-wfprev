# WFPREV Prevention Layer Load Job

`prevention_sync.py` loads the WFPREV (ReMi) prevention activity layer into the Wildfire SDE (`sde.FMLOADER.FM_REMI_WRR`).

- **Maintained by:** WFPREV team
- **Run by:** WFSS team, via task scheduler on their GIS job servers (same pattern as the other Wildfire GIS load jobs)

---

## How it works

Each run performs a **full replacement** of the target feature class:

1. **Validate the target** — Confirms the feature class exists, is a non-versioned polygon layer, and has all 20 expected attribute fields with compatible types.
2. **Authenticate** — Requests an OAuth2 bearer token from WebADE using the `WFPREV-SPATIAL-JOB` service client.
3. **Fetch the layer** — Calls `GET <API>/spatial-export/changes?since=1970-01-01T00:00:00Z` page by page until all projects are retrieved.
4. **Run safety checks** — Stops before touching the SDE if the API returns no features or shows an unexpected drop for the current fiscal year onward.
5. **Stage & validate geometry** — Writes all features (projected from WGS 84 / EPSG:4326 to BC Albers / EPSG:3005) into a temporary File Geodatabase (`prevention_sync_<timestamp>_<id>.gdb` in `TEMP_DIR`) created from the target's schema, then runs `CheckGeometry` to filter out invalid shapes.
6. **Replace the target** — Runs `TruncateTable` on the SDE feature class, runs `Append` (`NO_TEST`) from staging, verifies the final row count, and cleans up staging geodatabases.

### What data is included

The layer comes from the WFPREV view `wfprev.project_activity_svw`:

- **Included:**
  - In Progress (`ACTIVE`) activities in the **current or a future fiscal year**
  - Completed (`COMPLETED`) activities from **any fiscal year**
- **Excluded:** `PLANNED`, `CANCELLED`, and `DEFERRED` activities, plus any activity without a spatial boundary.
- **Fiscal year rollover:** Switches at **00:00 UTC on April 1** (5:00 PM Pacific on March 31). The first run after that drops the previous fiscal year's `ACTIVE` activities; `COMPLETED` activities stay.

**Field conversions applied by the script** (column names match the view):

| Field / type | Conversion |
|---|---|
| GUID fields | Formatted as `{UPPER-CASE}` |
| `OUTSTANDING_OBLIGATIONS_IND` | Converted to `1` (`true`) or `0` (`false`) |
| Date fields | Stored as the UTC date at midnight (no time zone conversion) |
| Text fields | Truncated to the target field's length if too long (logged as a warning) |

### Safety checks & failure handling

- **Empty result guard:** Stops the run if the API returns 0 features.
- **Large drop guard:** Stops the run if features for the current fiscal year (or later) would fall below **50%** (`MIN_KEEP_RATIO`) of what the target currently holds.
  - Only applies once the target has at least **10** such features (`MIN_GUARD_COUNT`), so cancelling one of a handful early in a fiscal year does not halt updates.
  - Earlier fiscal years are ignored so the April 1 rollover does not trip the guard.
- **Spatial reference guard:** Stops before truncating if `arcpy.AsShape` drops the WGS 84 spatial reference (preventing unprojected lat/lon coordinates from being loaded as BC Albers metres).
- **Invalid geometry handling (`CheckGeometry`):** WFPREV can store shapes that SQL Server SDE may reject (such as self-intersecting rings). Before truncating the target:
  - Invalid features are **skipped** (deleted from staging) rather than auto-repaired, so a bad auto-repair never displays a distorted polygon.
  - Each skipped feature is logged as a warning with its activity GUID, project number, and problem (`invalid_geometry=N` in the summary). It reappears automatically once fixed in ReMi.
  - Safety checks re-run after skipping so widespread bad geometry cannot empty the layer.
- **Staging cleanup & post-truncate recovery:**
  - Any failure *before* `TruncateTable` leaves the SDE unchanged and deletes that run's staging GDB (so an ongoing outage does not fill disk).
  - If `Append` fails *after* `TruncateTable`, the layer may be **empty** until the next successful run. The failure email flags this (`layer may be EMPTY`) and includes the staging path. That staging GDB is kept across subsequent failed runs so you can manually append it to restore the layer immediately, and is deleted automatically after the next successful load. (If ArcMap still holds a lock on a staging GDB at exit, it is deleted after the next successful load.)

### Concurrency & ArcMap settings

- **Single-instance lock:** Both normal loads and `--check` acquire an OS-level lock on `TEMP_DIR\prevention_sync.lock`. A second overlapping run exits immediately with code `1` without touching the SDE. The OS releases the lock automatically when the process exits or is killed, so crashes never leave a stale lock.
- **Geoprocessing history disabled:** Calls `arcpy.SetLogHistory(False)` (falling back to `arcpy.gp.logHistory = False`) on every run so repeated scheduled runs do not bloat SDE feature class metadata or the account's history folder.

---

## Requirements

- **Python / ArcMap:** ArcMap's Python 2.7 with `arcpy` (standard library only). Requires **Python 2.7.9+ (ArcMap 10.4+)** for SNI and TLS certificate validation against the API's HTTPS endpoints.
- **Network:** Outbound HTTPS from the job server to the environment's WFPREV API and WebADE token endpoint (configure `PROXY_URL` if a proxy is required):

  | Environment | WFPREV API | WebADE Token Endpoint |
  |---|---|---|
  | **INT** | `https://remiplanner-int.nrs.gov.bc.ca/wfprev-api` | `https://wfappsi.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |
  | **TST** | `https://remiplanner-tst.nrs.gov.bc.ca/wfprev-api` | `https://wfappst.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |
  | **PRD** | `https://remiplanner.nrs.gov.bc.ca/wfprev-api` | `https://wfapps.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |

- **Secret:** Client secret for `WFPREV-SPATIAL-JOB` in that environment (provided by the WFPREV team).
- **SDE permissions:** An `.sde` connection file whose account can `TruncateTable` and `Append` to `sde.FMLOADER.FM_REMI_WRR`. The feature class must **not** be versioned.
- **Local scratch folder:** Write access to `TEMP_DIR` for temporary staging geodatabases and the lock file (defaults to the task account's temp folder).

---

## Setup

1. **Copy the script:** Place `prevention_sync.py` in a folder on the GIS job server.
2. **Select the environment:** Open the `CONFIGURATION` block at the top of `prevention_sync.py`:
   - Uncomment the block for your environment (`INT`, `TST`, or `PRD`) and ensure the others are commented out.
   - The feature class name (`sde.FMLOADER.FM_REMI_WRR`) is already set. For **INT** and **TST**, replace `<INT connection>.sde` / `<TST connection>.sde` in `SDE_FEATURE_CLASS` with your `.sde` connection filename (PRD is prefilled with `WMBSDEP1.nrs.bcgov - FMLOADER.sde`).
3. **Review shared settings:** Check `EMAIL_TO`, `TEMP_DIR`, `LOG_DIR`, `PROXY_URL`, and `GEOGRAPHIC_TRANSFORMATION` (default: `NAD_1983_To_WGS_1984_1`).
4. **Set the client secret:** Set the environment variable `WFPREV_SPATIAL_JOB_CLIENT_SECRET` for the account that runs the scheduled task.
   - Verify the task scheduler can read it (a missing secret fails with exit code `2` and emails an alert).
   - The script never logs the secret.

---

## First-run verification

Run these steps in order from the script's folder using **ArcMap's Python** under the **scheduled job account**:

| Step | Command | What it verifies |
|---|---|---|
| **1. API & Auth** | `python prevention_sync.py --dry-run` | Network, proxy, WebADE token, and API response work. Writes `prevention_sync_dry_run.geojson` (EPSG:4326) for visual inspection. Does not touch SDE. |
| **2. Target & ArcPy** | `python prevention_sync.py --check` | Target opens, all 20 fields/types match, and layer is non-versioned. Verifies projection accuracy (Victoria sample point within 100 m in EPSG:3005) and tests creating a staging GDB + `CheckGeometry` with 1 sample feature. Does not touch SDE. |
| **3. Scratch load** | `python prevention_sync.py --target <scratch.gdb>\FM_REMI_WRR` | Runs a full end-to-end load (stage, `CheckGeometry`, `TruncateTable`, `Append`) against a scratch copy of the feature class. |
| **4. Live SDE load** | `python prevention_sync.py` | Performs the real load into the configured SDE feature class. |

---

## Scheduling

Configure the job in the GIS job server's task scheduler the same way as the other Wildfire GIS load jobs:

- **Command:** ArcMap's Python running `prevention_sync.py`, with working directory set to the script's folder.
- **Run account:** Must have `WFPREV_SPATIAL_JOB_CLIENT_SECRET`, access to the `.sde` connection file, write access to `TEMP_DIR` (and `LOG_DIR` if set), and run whether or not a user is logged on.
- **Schedule:** Every **few hours**, or **once a day**. The layer does not need to be more current than that; pick the times that suit the job server.
- **Overlap policy:** **Do not start a new instance** if a previous run is still active. (The script's own lock also prevents overlaps, but failing on the lock sends an alert email, so letting the scheduler skip is quieter.)
- **Execution time limit:** **1 hour** (normal runs take seconds).

---

## Monitoring, exit codes & alerts

| Exit code | Meaning | Target state | Action |
|---|---|---|---|
| `0` | Success | Updated | None. |
| `1` | Run failed (API/network error, safety guard, staging/`AsShape` error, `TruncateTable` lock, or another run already active) | **Unchanged** | Check the email or log. Transient issues clear on the next run. If you see `"AsShape did not keep the WGS 84 spatial reference"`, contact the WFPREV team. |
| `1` *(subject ends `layer may be EMPTY`)* | `Append` failed after `TruncateTable` | **May be empty** | The next scheduled run will reload it automatically, but that may be hours away. To restore sooner, manually append the staging feature class named in the email, or re-run the script by hand. |
| `2` | Configuration or schema mismatch (missing secret, leftover placeholder, or target fields/versioning mismatch) | **Unchanged** | Fix the configuration or target schema, then re-run `--check`. |

### Summary line

Every run ends with a single structured summary line:

```text
SUMMARY result=OK env=PRD mode=load pages=2 projects=180 features=420 skipped=0 newest_last_updated=2026-12-03T18:10:00Z truncated=0 invalid_geometry=0 deleted=418 inserted=420 duration=21.4s
```

- **`skipped`** — Activities that could not be converted from API JSON (logged individually with their GUID).
- **`invalid_geometry`** — Activities removed by `CheckGeometry` before loading (logged individually with activity GUID, project number, and geometry issue).
- **`newest_last_updated`** — Timestamp of the latest WFPREV edit returned by the API. If this stops advancing for days, check both the job and the WFPREV API.

### Logs & emails

- **Console & files:** Logs always go to stdout (captured by the scheduler). Set `LOG_DIR` to also write one timestamped UTF-8 log file per run (files older than 30 days are cleaned up automatically).
- **Failure emails:** Normal load runs send email alerts to `EMAIL_TO` on every failure—including configuration errors (`exit 2`). `--dry-run` and `--check` never send email.

---

## Common operational tasks

- **Override a safety check:** If a large feature drop is expected (e.g., bulk deletes in ReMi), run once with `python prevention_sync.py --force`.
- **Pause updates:** Disable the job in the task scheduler; the SDE layer keeps its last successful load.
- **Rotate the client secret:** Update `WFPREV_SPATIAL_JOB_CLIENT_SECRET` for the job account, then verify with `python prevention_sync.py --dry-run`.
- **Change datum transformation:** Edit `GEOGRAPHIC_TRANSFORMATION` in the config block; the next run reloads every feature with the new transformation.
- **Switch environments:** Uncomment the target environment block at the top of the script and re-run the **First-run verification** checklist.

---

## Contacts

- **WFPREV team:** `prevention_sync.py`, the WFPREV API, WebADE client/secrets, and HTTP 401/403/5xx errors.
- **WFSS team:** GIS job servers, task scheduler configuration, `.sde` connections, SDE feature class, and GeoServer publishing.

---

## For developers

- **Unit tests:** Tests use `unittest` and a fake `arcpy` ([tests/fake_arcpy.py](tests/fake_arcpy.py)) so they run without ArcGIS. No CI runs them, so run them on Python 2.7 (matching ArcMap) before every change you hand over:

  ```bash
  docker run --rm -v "$PWD:/w" -w /w/tests python:2.7 python -m unittest discover -s . -p "test_*.py"
  ```

  - On Windows Git Bash, prefix with `MSYS_NO_PATHCONV=1` and replace `$PWD` with `$(pwd -W)`.
  - The test suite also passes on Python 3 (`python -m unittest discover -s tests -p "test_*.py"`).
- **Testing against the local WFPREV stack:**
  1. Re-run the change-log backfill (`db/scripts/01_05_00/01/dml/…backfill.sql`), since the local seed restore disables triggers and skips it.
  2. Uncomment the `LOCAL` block in `prevention_sync.py`, set `WFPREV_ACCESS_TOKEN=mock_token`, and run `python prevention_sync.py --dry-run`.
- **Fake `arcpy`:** Only `run_load` and `run_check` touch `arcpy`. `tests/fake_arcpy.py` records tool call order, simulates failures across staging, `CheckGeometry`, `TruncateTable`, `Append`, `Delete`, and `AsShape` dropping the spatial reference, and implements the real BC Albers formula in `projectAs` to verify `--check`. Update the fake whenever a new `arcpy` call is added.
- **Versioning & handover:** This script is not auto-deployed—the WFSS team copies it onto their job servers manually. Bump `SCRIPT_VERSION` for each handover and tag the merge commit `prevention-sync-vX.Y.Z`. Every run logs `SCRIPT_VERSION` on its first line so both teams can confirm what is running on each server.
