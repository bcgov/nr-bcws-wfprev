# WFPREV prevention layer load job

`prevention_sync.py` loads the WFPREV (ReMi) prevention activity layer into the Wildfire SDE.
The WFSS team runs it from a task scheduler on their GIS job servers (one for test, one for production), the same way as their other GIS jobs. The WFPREV team maintains it.

## What it does

Each run replaces the whole layer:

1. Checks the target feature class: all 20 attribute fields are present with compatible types, the shape type is polygon, and it isn't versioned.
2. Gets a token for the WebADE service client `WFPREV-SPATIAL-JOB`.
3. Fetches the whole layer from the WFPREV API: `GET <API>/spatial-export/changes?since=1970-01-01T00:00:00Z`, page by page.
4. Runs two safety checks:
   - **Empty result:** if the API returns no features, the run stops.
   - **Large drop:** if the number of features for the current fiscal year (or later) would fall below half of what the target holds now, the run stops.

   Either way the target is left alone and an email is sent. Earlier fiscal years are ignored by the second check, so the April 1 rollover doesn't trip it.
5. Writes every feature into a **staging feature class**, projected from WGS 84 (EPSG:4326) to the target's spatial reference (BC Albers, EPSG:3005) with `GEOGRAPHIC_TRANSFORMATION`.
   The staging feature class lives in a temporary file geodatabase (`prevention_sync_<timestamp>_<id>.gdb` in `TEMP_DIR`) created from the target's schema.
   Bad values or geometry fail here, before the target is touched. So does a geometry that arcpy reads without its WGS 84 spatial reference, which would otherwise be loaded unprojected.
6. **Truncates** the target (`TruncateTable`) and **appends** the staging features (`Append`, `NO_TEST`), the same pattern as the other Wildfire GIS load jobs.
   It then checks the target holds the expected number of features and deletes every staging geodatabase in `TEMP_DIR`. One that arcpy still has locked is deleted after the next successful load.

If the append fails after the truncate, the layer may be **empty** until the next successful run.
The email says so and names the staging feature class. Staging is only deleted after a successful load, so it's still there even if the next runs also fail: appending it to the target restores the layer by hand. The next successful run also fixes it.

**The layer** holds In Progress (`ACTIVE`) activities in the current or a future fiscal year, and `COMPLETED` activities from any fiscal year.
It comes from the WFPREV view `wfprev.project_activity_svw`.
The fiscal year changes at 00:00 UTC on April 1. The first run after that drops the previous fiscal year's In Progress activities; completed ones stay.

**Field mapping:** field names match the view's columns. The script converts some values:
- GUIDs are written as `{UPPER-CASE}`.
- `OUTSTANDING_OBLIGATIONS_IND` is written as 1 or 0.
- Dates are written as the date at midnight, with no time zone conversion.
- Text longer than the target field is cut to fit, and a warning is logged.

## Requirements

- **Python:** ArcMap's Python 2.7 with `arcpy`, the same Python as the other Wildfire GIS jobs. The script uses only the standard library.
  It needs Python 2.7.9 or later (ArcMap 10.4 or later): older versions can't open the API's HTTPS connections, because they don't send the server name (SNI) or check certificates.
- **Network:** outbound HTTPS from the job host to the WFPREV API and the WebADE token endpoint for the environment. `PROXY_URL` is in the configuration if a proxy is needed.

  | Environment | API | Token endpoint |
  |---|---|---|
  | INT | `https://remiplanner-int.nrs.gov.bc.ca/wfprev-api` | `https://wfappsi.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |
  | TST | `https://remiplanner-tst.nrs.gov.bc.ca/wfprev-api` | `https://wfappst.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |
  | PRD | `https://remiplanner.nrs.gov.bc.ca/wfprev-api` | `https://wfapps.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token` |

- **Secret:** the client secret for `WFPREV-SPATIAL-JOB` in that environment, from the WFPREV team.
- **SDE access:** an `.sde` connection file whose user can truncate and append to the target feature class. The feature class must not be versioned, because `TruncateTable` doesn't support versioned data.
- **A local folder** for the staging file geodatabase (`TEMP_DIR`; defaults to the temp folder of the account running the job).

## Setup

1. **Copy the script.** Copy `prevention_sync.py` to a folder on the GIS job server.
2. **Choose the environment.** Edit the CONFIGURATION block at the top: uncomment the environment's block (INT, TST or PRD), make sure the others are commented out, and set `SDE_FEATURE_CLASS` to the feature class path through your `.sde` connection.
3. **Review the shared settings** below the environment blocks: `EMAIL_TO`, `TEMP_DIR`, `LOG_DIR`, `PROXY_URL`, and `GEOGRAPHIC_TRANSFORMATION` (default `NAD_1983_To_WGS_1984_1`).
4. **Set the client secret** as the environment variable `WFPREV_SPATIAL_JOB_CLIENT_SECRET` for the account that runs the job, the same way environment variables are set for your other scheduled jobs.
   Check that a run started by the scheduler can see it: the first scheduled run fails with exit code 2 and "environment variable … is not set" if it can't.
   The script never logs the secret.

## First run, in this order

Run each command as the account that will run the job, from the script's folder, with ArcMap's Python:

| Step | Command | What it proves |
|---|---|---|
| 1 | `python prevention_sync.py --dry-run` | Network, proxy and the secret work, and the API returns data. Writes `prevention_sync_dry_run.geojson` (EPSG:4326) for a look in ArcMap or QGIS. Doesn't touch SDE |
| 2 | `python prevention_sync.py --check` | The target opens, the fields and types match, and it isn't versioned. It reports the feature counts. **Projection:** a sample point near Victoria is projected with the chosen transformation, and the check fails if it lands more than 100 m from where it belongs in BC Albers. **Staging:** a staging geodatabase is created from the target's schema, one sample feature is written to it, and it is deleted. Writes nothing to SDE |
| 3 | `python prevention_sync.py --target <scratch.gdb>\<fc>` | A full load (staging, truncate, append) into a scratch copy of the feature class (same schema, e.g. from an XML workspace document) |
| 4 | `python prevention_sync.py` | The real load into SDE |

## Scheduling

Set the job up in your task scheduler the same way as your other GIS jobs. What the script needs from it:

- **Command:** ArcMap's Python running `prevention_sync.py`, started in the script's folder.
- **Account:** one that has the environment variable, the `.sde` connection, and write access to `TEMP_DIR`. The job must run without anyone logged on.
- **Interval:** every 15 minutes.
- **No overlapping runs:** if a run is still going when the next one is due, the next one should be skipped. Two runs truncating and appending the same feature class at once would interfere.
- **Time limit:** a normal run takes seconds. Stop a run that is still going after an hour.

## Exit codes, logs and emails

| Exit code | Meaning | What to do |
|---|---|---|
| 0 | OK | nothing |
| 1 | The run failed: API, network, safety check, staging (including a geometry without its spatial reference), or `TruncateTable` itself (e.g. a schema lock). **The layer is unchanged** | read the email or log. A temporary problem clears on the next run. An "AsShape did not keep the WGS 84 spatial reference" error won't clear by itself: contact the WFPREV team |
| 1, email subject ends "layer may be EMPTY" | The target was truncated but `Append` failed | the next scheduled run reloads it. To restore it sooner, append the staging feature class named in the email to the target, or run the script by hand |
| 2 | Configuration or schema problem: the secret is missing, a placeholder is still in the config, or the target doesn't match | fix the configuration or the target, then run `--check`. Load runs email these too, so a scheduled run that can't see the environment variable still alerts |

- **Summary line:** every run ends with a line like
  `SUMMARY result=OK env=PRD mode=load pages=2 projects=180 features=420 skipped=0 newest_last_updated=… truncated=0 deleted=418 inserted=420 duration=21.4s`.
  - `skipped` counts activities the script couldn't convert. Each one is logged with its GUID.
  - `newest_last_updated` is the time of the most recent WFPREV edit. If it stops moving for days, check the job and the API.
- **Logs:** the script logs to the console, which ends up wherever your scheduler keeps job output. Set `LOG_DIR` to also keep one file per run. Files older than 30 days are deleted.
- **Emails:** load runs that fail email `EMAIL_TO`, configuration problems included. `--dry-run` and `--check` don't send email.

## Common tasks

- **Load even though a safety check stopped it:** if you know the drop is real, for example after bulk deletes in ReMi, run `python prevention_sync.py --force`.
- **Pause the job:** disable it in the scheduler. The layer keeps its last load.
- **Rotate the secret:** the WFPREV team issues the new secret. Update the environment variable for the job's account, then run `--dry-run`.
- **Change the datum transformation:** edit `GEOGRAPHIC_TRANSFORMATION`. The next run reloads every feature with it.
- **Move to another environment:** switch the uncommented block at the top, then repeat "First run".

## Contacts

The script, the WFPREV API, and API or token errors (HTTP 401/403/5xx in the log): the WFPREV team. The task, the host and SDE: the WFSS team.

## For developers

- **Tests:** unit tests use `unittest` on Python 2.7 and a fake `arcpy` (`tests/fake_arcpy.py`), so they don't need ArcGIS:

  ```bash
  docker run --rm -v "$PWD:/w" -w /w/tests python:2.7 python -m unittest discover -s . -p "test_*.py"
  ```

  On Git Bash, prefix the command with `MSYS_NO_PATHCONV=1` and use `$(pwd -W)`.
- **Against the local WFPREV stack:** uncomment the LOCAL block, set `WFPREV_ACCESS_TOKEN=mock_token`, and run `--dry-run`.
  Re-run the change-log backfill (`db/scripts/01_05_00/01/dml/…backfill.sql`) first. The local seed restore skips it, so most projects would be missing from the export.
- **arcpy:** only `run_load` and `run_check` use it. Everything they call is in the fake, which records the order of tool calls and can simulate failures at the staging, truncate and append steps, and `AsShape` dropping the spatial reference. Its `projectAs` uses the real BC Albers formula, so the `--check` position test is checked against independent maths. A change that needs a new arcpy call needs the fake updated too.
- **Releases:** releases are tagged `prevention-sync-vX.Y.Z`. Bump `SCRIPT_VERSION` with each one.
