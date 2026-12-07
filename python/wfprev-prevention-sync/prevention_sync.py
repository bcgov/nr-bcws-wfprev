# -*- coding: utf-8 -*-
# ---------------------------------------------------------------------------
# prevention_sync.py
#
# Loads the WFPREV (ReMi) prevention activity layer into the Wildfire SDE
# (sde.FMLOADER.FM_REMI_WRR).
#
# Each run replaces the full layer:
#   1. Validates the target feature class (fields, types, polygon, non-versioned).
#   2. Requests a bearer token for the WFPREV-SPATIAL-JOB WebADE client.
#   3. Fetches all projects from GET /spatial-export/changes?since=1970-01-01T00:00:00Z.
#   4. Runs safety checks (non-empty result, no sudden large drop).
#   5. Stages projected features (EPSG:4326 -> target SR) in a temp File GDB and
#      runs CheckGeometry to skip invalid shapes (e.g. self-intersecting rings).
#   6. Truncates the target (TruncateTable) and appends staging (Append, NO_TEST),
#      matching the other Wildfire GIS load jobs. Any bad data fails before truncate.
#
# Published data (wfprev.project_activity_svw):
#   ACTIVE activities in the current or future fiscal year, plus COMPLETED
#   activities from any fiscal year.
#
# Runtime: ArcMap Python 2.7 (arcpy), standard library only.
# Locking: One load or --check runs at a time via TEMP_DIR\prevention_sync.lock.
#          Geoprocessing history is disabled (SetLogHistory(False)) each run.
#
# Usage:
#   python prevention_sync.py               load the target (scheduled run)
#   python prevention_sync.py --dry-run     fetch from API only, write GeoJSON
#   python prevention_sync.py --check       verify target, projection & staging (read-only)
#   python prevention_sync.py --target X    load feature class X instead (e.g. scratch GDB)
#   python prevention_sync.py --force       load even if a safety check fails
#
# Exit codes:
#   0 = ok
#   1 = run failed (target unchanged unless Append fails after truncate; email warns)
#   2 = configuration or target schema problem
#
# Maintained in the WFPREV repo: python/wfprev-prevention-sync (see README.md).
# ---------------------------------------------------------------------------
from __future__ import absolute_import, division, print_function

# ===========================================================================
# CONFIGURATION
# ===========================================================================

# ---------------------------------------------------------------------------
# Environment: uncomment exactly ONE block.
# SDE_FEATURE_CLASS is the full path to the feature class, through the .sde
# connection file used for this environment.
# ---------------------------------------------------------------------------

# --- INT: WFPREV DEV/INT -> Wildfire SDE INT -------------------------------
ENV_NAME = "INT"
API_BASE_URL = "https://remiplanner-int.nrs.gov.bc.ca/wfprev-api"
TOKEN_URL = "https://wfappsi.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token"
SDE_FEATURE_CLASS = "Database Connections\\<INT connection>.sde\\sde.FMLOADER.FM_REMI_WRR"

# --- TST: WFPREV TEST -> Wildfire SDE TST ----------------------------------
# ENV_NAME = "TST"
# API_BASE_URL = "https://remiplanner-tst.nrs.gov.bc.ca/wfprev-api"
# TOKEN_URL = "https://wfappst.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token"
# SDE_FEATURE_CLASS = "Database Connections\\<TST connection>.sde\\sde.FMLOADER.FM_REMI_WRR"

# --- PRD: WFPREV PROD -> Wildfire SDE PRD ----------------------------------
# ENV_NAME = "PRD"
# API_BASE_URL = "https://remiplanner.nrs.gov.bc.ca/wfprev-api"
# TOKEN_URL = "https://wfapps.nrs.gov.bc.ca/pub/oauth2/v1/oauth/token"
# SDE_FEATURE_CLASS = "Database Connections\\WMBSDEP1.nrs.bcgov - FMLOADER.sde\\sde.FMLOADER.FM_REMI_WRR"

# --- LOCAL: developer machine, WFPREV API in docker (mock auth) ------------
# Set WFPREV_ACCESS_TOKEN=mock_token; TOKEN_URL is then not used.
# ENV_NAME = "LOCAL"
# API_BASE_URL = "http://localhost:8080/wfprev-api"
# TOKEN_URL = ""
# SDE_FEATURE_CLASS = "C:\\Temp\\prevention_test.gdb\\FM_REMI_WRR"

# ---------------------------------------------------------------------------
# Settings shared by every environment.
# ---------------------------------------------------------------------------

# WebADE service client. The secret is read from this environment variable,
# which must be set for the account that runs the scheduled job.
CLIENT_ID = "WFPREV-SPATIAL-JOB"
CLIENT_SECRET_ENV_VAR = "WFPREV_SPATIAL_JOB_CLIENT_SECRET"

# Optional: a ready-made bearer token, used instead of the client secret
# (local testing against the mock API, or troubleshooting).
ACCESS_TOKEN_ENV_VAR = "WFPREV_ACCESS_TOKEN"

# Datum transformation used when projecting WGS 84 (4326) to the target's
# spatial reference (NAD83 BC Albers, 3005). None = no datum transformation.
GEOGRAPHIC_TRANSFORMATION = "NAD_1983_To_WGS_1984_1"

# HTTP
HTTP_TIMEOUT_SECONDS = 35          # API Gateway gives up after 30 s
HTTP_RETRIES = 3                   # extra attempts on timeouts, 429 and 5xx
HTTP_RETRY_BACKOFF_SECONDS = 5     # 5, 10, 20 ...
PROXY_URL = None                   # e.g. "http://proxy.example:8080"; None = system settings

# Safety check: do not load if the new number of features for the current
# fiscal year (or later) is below this share of what the target holds now.
# Previous fiscal years are ignored, so the April 1 rollover does not trip it.
# The check only applies once the target holds at least MIN_GUARD_COUNT such
# features, so cancelling one of a handful does not stop the load.
MIN_KEEP_RATIO = 0.5
MIN_GUARD_COUNT = 10

# Failure email (same SMTP relay as the other Wildfire GIS jobs)
SEND_EMAIL = True
SMTP_HOST = "apps.smtp.gov.bc.ca"
EMAIL_FROM = "HPRARC@gov.bc.ca"
EMAIL_TO = "BCWILDFIREGEO@gov.bc.ca"   # comma-separated for several

# Folder for the staging file geodatabases (prevention_sync_<timestamp>_<id>.gdb)
# and the lock file (prevention_sync.lock) that stops two runs overlapping.
# A run deletes its staging geodatabase when it ends, except after a failed
# Append: that one is kept, so the layer can be restored by appending it by hand,
# and is deleted after the next successful load. None = the temp folder of the
# account running the job.
TEMP_DIR = None                    # e.g. "E:\\Temp\\PreventionSync"

# Log files. None = log to the console only (wherever the scheduler keeps job output).
LOG_DIR = None                     # e.g. "E:\\Logs\\PreventionSync"
LOG_RETENTION_DAYS = 30

# ===========================================================================
# END OF CONFIGURATION
# ===========================================================================

import argparse
import base64
import datetime
import gzip
import io
import json
import logging
import os
import re
import smtplib
import socket
import sys
import tempfile
import time
import uuid
from collections import OrderedDict
from email.mime.text import MIMEText

try:  # Python 2.7 (ArcMap)
    import httplib as http_client
    import urllib2 as urllib_request
    from urllib import urlencode
    text_type = unicode  # noqa: F821
    PY2 = True
except ImportError:  # Python 3: not a supported runtime, but keeps tooling working
    import http.client as http_client
    import urllib.request as urllib_request
    from urllib.parse import urlencode
    text_type = str
    PY2 = False

SCRIPT_VERSION = "1.0.0"
LOG = logging.getLogger("prevention_sync")

CHANGES_PATH = "/spatial-export/changes"
FULL_EXPORT_SINCE = "1970-01-01T00:00:00Z"
# Mirrors SpatialExportService.PAGE_SIZE in the WFPREV API.
API_PAGE_ROW_LIMIT = 1000
MAX_PAGES = 10000

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

# (SDE field, level in the API response, API key, kind)
LAYER_FIELDS = (
    ("PROJECT_GUID", "project", "projectGuid", "guid"),
    ("PROJECT_NUMBER", "project", "projectNumber", "int"),
    ("PROJECT_TYPE_CODE", "project", "projectTypeCode", "text"),
    ("PROJECT_TYPE_DESC", "project", "projectTypeDesc", "text"),
    ("PRIMARY_OBJECTIVE_TYPE_CODE", "project", "primaryObjectiveTypeCode", "text"),
    ("PRIMARY_OBJECTIVE_TYPE_DESC", "project", "primaryObjectiveTypeDesc", "text"),
    ("SECONDARY_OBJECTIVE_TYPE_CODE", "project", "secondaryObjectiveTypeCode", "text"),
    ("SECONDARY_OBJECTIVE_TYPE_DESC", "project", "secondaryObjectiveTypeDesc", "text"),
    ("RESULTS_PROJECT_CODE", "project", "resultsProjectCode", "text"),
    ("PROJECT_PLAN_FISCAL_GUID", "activity", "projectPlanFiscalGuid", "guid"),
    ("FISCAL_YEAR", "activity", "fiscalYear", "int"),
    ("PROJECT_FISCAL_NAME", "activity", "projectFiscalName", "text"),
    ("ACTIVITY_GUID", "activity", "activityGuid", "guid"),
    ("ACTIVITY_NAME", "activity", "activityName", "text"),
    ("ACTIVITY_STATUS_CODE", "activity", "activityStatusCode", "text"),
    ("ACTIVITY_STATUS_DESC", "activity", "activityStatusDesc", "text"),
    ("ACTIVITY_START_DATE", "activity", "activityStartDate", "date"),
    ("ACTIVITY_END_DATE", "activity", "activityEndDate", "date"),
    ("COMPLETED_AREA_HA", "activity", "completedAreaHa", "float"),
    ("OUTSTANDING_OBLIGATIONS_IND", "activity", "outstandingObligationsInd", "ind"),
)
FIELD_NAMES = tuple(f[0] for f in LAYER_FIELDS)
FISCAL_YEAR_FIELD = "FISCAL_YEAR"

# Esri field types accepted for each kind (arcpy Field.type values).
ALLOWED_FIELD_TYPES = {
    "guid": ("Guid", "String"),
    "int": ("SmallInteger", "Integer"),
    "ind": ("SmallInteger", "Integer"),
    "float": ("Double", "Single"),
    "text": ("String",),
    "date": ("Date",),
}

GEOMETRY_KEY = "_geometry"
SOURCE_WKID = 4326
EXPECTED_WKID = 3005

# --check projects this point near Victoria and compares it with where it must
# land in BC Albers (EPSG:3005; computed with pyproj). The datum transformations
# between WGS 84 and NAD83 move it by a metre or two; a missing or wrong
# projection moves it by kilometres.
SAMPLE_LON_LAT = (-123.37, 48.42)
SAMPLE_EXPECTED_3005 = (1195036.4, 381868.5)
SAMPLE_TOLERANCE_METRES = 100.0


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class SyncError(Exception):
    """The run failed; the target was not changed. Exit code 1."""


class ConfigError(SyncError):
    """Configuration or target schema problem. Exit code 2."""


class ApiError(SyncError):
    """The WFPREV API or the token endpoint failed."""


class AuthError(ApiError):
    """HTTP 401."""


class GuardError(SyncError):
    """A safety check stopped the load."""


class LoadError(SyncError):
    """The target was truncated but the append failed: the layer may be empty."""


class LockError(SyncError):
    """Another load or check is still running."""


class _RetryableError(Exception):
    pass


# ---------------------------------------------------------------------------
# Configuration object
# ---------------------------------------------------------------------------
class Config(object):
    def __init__(self, env_name, api_base_url, token_url, target, client_id=CLIENT_ID,
                 client_secret=None, access_token=None,
                 transformation=GEOGRAPHIC_TRANSFORMATION,
                 http_timeout=HTTP_TIMEOUT_SECONDS, http_retries=HTTP_RETRIES,
                 http_backoff=HTTP_RETRY_BACKOFF_SECONDS, proxy_url=PROXY_URL,
                 min_keep_ratio=MIN_KEEP_RATIO, min_guard_count=MIN_GUARD_COUNT,
                 send_email=SEND_EMAIL, smtp_host=SMTP_HOST,
                 email_from=EMAIL_FROM, email_to=EMAIL_TO, temp_dir=None):
        self.env_name = env_name
        self.temp_dir = temp_dir or TEMP_DIR or tempfile.gettempdir()
        self.api_base_url = (api_base_url or "").rstrip("/")
        self.token_url = token_url
        self.target = target
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.transformation = transformation
        self.http_timeout = http_timeout
        self.http_retries = http_retries
        self.http_backoff = http_backoff
        self.proxy_url = proxy_url
        self.min_keep_ratio = min_keep_ratio
        self.min_guard_count = min_guard_count
        self.send_email = send_email
        self.smtp_host = smtp_host
        self.email_from = email_from
        self.email_to = email_to


def load_config(target_override=None, needs_api=True, needs_target=True, environ=None):
    """Builds a Config from the CONFIGURATION block and the environment."""
    environ = os.environ if environ is None else environ
    target = target_override or SDE_FEATURE_CLASS
    cfg = Config(ENV_NAME, API_BASE_URL, TOKEN_URL, target,
                 client_secret=environ.get(CLIENT_SECRET_ENV_VAR) or None,
                 access_token=environ.get(ACCESS_TOKEN_ENV_VAR) or None)
    validate_config(cfg, needs_api, needs_target)
    return cfg


def validate_config(cfg, needs_api=True, needs_target=True):
    problems = []
    if needs_api:
        if not cfg.api_base_url:
            problems.append("API_BASE_URL is empty")
        if not cfg.access_token:
            if not cfg.token_url:
                problems.append("TOKEN_URL is empty")
            if not cfg.client_secret:
                problems.append("environment variable %s is not set for this account" % CLIENT_SECRET_ENV_VAR)
    if needs_target:
        if not cfg.target or "<" in cfg.target:
            problems.append("SDE_FEATURE_CLASS still has a placeholder: %s" % cfg.target)
    if not 0 <= cfg.min_keep_ratio <= 1:
        problems.append("MIN_KEEP_RATIO must be between 0 and 1")
    if cfg.min_guard_count < 0:
        problems.append("MIN_GUARD_COUNT must not be negative")
    if problems:
        raise ConfigError("; ".join(problems))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _to_bytes(value):
    if isinstance(value, bytes):
        return value
    return value.encode("utf-8")


def _snippet(data, limit=200):
    """Start of a response body for error messages. ASCII only, because Python 2
    raises UnicodeEncodeError when an exception message with non-ASCII text is logged."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    data = re.sub(r"\s+", " ", data or "").strip()[:limit]
    return data.encode("ascii", "replace").decode("ascii")


def _error_text(error):
    """An exception's message as ASCII, safe to format into a log line or email.
    On Python 2, str() raises UnicodeEncodeError for a message holding non-ASCII
    text (arcpy errors can quote paths or values), and unicode() raises
    UnicodeDecodeError for a byte-string message with non-ASCII bytes."""
    try:
        text = text_type(error)
    except UnicodeError:
        text = str(error).decode("utf-8", "replace")  # only reached on Python 2
    return text.encode("ascii", "replace").decode("ascii")


def _read_body(response):
    data = response.read()
    encoding = (response.info().get("Content-Encoding") or "").lower()
    if "gzip" in encoding:
        data = gzip.GzipFile(fileobj=io.BytesIO(data)).read()
    return data


class HttpClient(object):
    """GET + JSON with timeouts, retries, gzip and an optional proxy."""

    def __init__(self, timeout, retries, backoff_seconds, proxy_url=None, opener=None, sleep=time.sleep):
        if opener is None:
            handlers = []
            if proxy_url:
                handlers.append(urllib_request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
            opener = urllib_request.build_opener(*handlers)
        self.opener = opener
        self.timeout = timeout
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self.sleep = sleep

    def get_json(self, url, headers=None, description="request"):
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._get_json_once(url, headers or {}, description)
            except _RetryableError as e:
                if attempt > self.retries:
                    raise ApiError("%s failed after %d attempts: %s" % (description, attempt, e))
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                LOG.warning("%s failed (%s); retrying in %d s", description, e, delay)
                self.sleep(delay)

    def _get_json_once(self, url, headers, description):
        request = urllib_request.Request(url)
        request.add_header("Accept", "application/json")
        request.add_header("Accept-Encoding", "gzip")
        request.add_header("User-Agent", "wfprev-prevention-sync/%s" % SCRIPT_VERSION)
        for name, value in headers.items():
            request.add_header(name, value)
        try:
            response = self.opener.open(request, timeout=self.timeout)
            try:
                data = _read_body(response)
            finally:
                response.close()
        except urllib_request.HTTPError as e:
            try:
                body = _read_body(e)
            except Exception:
                body = b""
            if e.code == 401:
                raise AuthError("%s: HTTP 401 Unauthorized" % description)
            if e.code == 429 or e.code >= 500:
                raise _RetryableError("HTTP %d %s" % (e.code, _snippet(body)))
            raise ApiError("%s: HTTP %d %s" % (description, e.code, _snippet(body)))
        except (urllib_request.URLError, socket.timeout, socket.error, http_client.HTTPException) as e:
            try:
                detail = text_type(e)
            except UnicodeError:
                detail = repr(e)
            raise _RetryableError("%s: %s" % (type(e).__name__, _snippet(detail)))
        try:
            return json.loads(data.decode("utf-8"))
        except ValueError:
            raise ApiError("%s: expected JSON but got: %s" % (description, _snippet(data)))


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------
def fetch_access_token(http, token_url, client_id, client_secret):
    # The same parameters as the documented WebADE token call (server/wfprev-api/README.md).
    query = urlencode([("grant_type", "client_credentials"), ("response_type", "token"),
                       ("disableDeveloperFilter", "true")])
    url = token_url + ("&" if "?" in token_url else "?") + query
    credentials = base64.b64encode(_to_bytes(client_id) + b":" + _to_bytes(client_secret)).decode("ascii")
    try:
        body = http.get_json(url, {"Authorization": "Basic " + credentials}, "token request")
    except AuthError:
        raise ApiError("token endpoint rejected the %s client credentials (check %s)" % (client_id, CLIENT_SECRET_ENV_VAR))
    token = body.get("access_token") if isinstance(body, dict) else None
    if not token:
        raise ApiError("token endpoint response has no access_token")
    return token


class TokenProvider(object):
    def __init__(self, http, cfg):
        self.http = http
        self.cfg = cfg
        self._token = cfg.access_token

    @property
    def can_refresh(self):
        return not self.cfg.access_token

    def get(self):
        if not self._token:
            self._token = fetch_access_token(self.http, self.cfg.token_url, self.cfg.client_id, self.cfg.client_secret)
        return self._token

    def refresh(self):
        self._token = None
        return self.get()


# ---------------------------------------------------------------------------
# WFPREV API
# ---------------------------------------------------------------------------
def _get_with_token(http, url, tokens, description):
    try:
        return http.get_json(url, {"Authorization": "Bearer " + tokens.get()}, description)
    except AuthError:
        if not tokens.can_refresh:
            raise ApiError("%s: HTTP 401 with the token from %s" % (description, ACCESS_TOKEN_ENV_VAR))
        LOG.info("Token rejected; getting a new one")
        try:
            return http.get_json(url, {"Authorization": "Bearer " + tokens.refresh()}, description)
        except AuthError:
            raise ApiError("%s: HTTP 401 with a fresh token. Does %s have WFPREV.GET_SPATIAL_EXPORT?"
                           % (description, CLIENT_ID))


def fetch_all_projects(http, api_base_url, tokens):
    """Fetches the whole layer. Returns (projects in API order, page count)."""
    base = api_base_url.rstrip("/") + CHANGES_PATH
    since, after = FULL_EXPORT_SINCE, None
    projects = OrderedDict()
    pages = 0
    while True:
        params = [("since", str(since))]
        if after:
            params.append(("afterProjectGuid", str(after)))
        pages += 1
        if pages > MAX_PAGES:
            raise ApiError("more than %d pages; stopping" % MAX_PAGES)
        body = _get_with_token(http, base + "?" + urlencode(params), tokens, "API page %d" % pages)
        if not isinstance(body, dict):
            raise ApiError("API page %d: unexpected response" % pages)
        page_projects = body.get("projectActivities") or []
        if not isinstance(page_projects, list):
            raise ApiError("API page %d: projectActivities is not a list" % pages)
        if len(page_projects) == 1 and len(page_projects[0].get("activities") or []) >= API_PAGE_ROW_LIMIT:
            raise ApiError("project %s has %d or more activities and may have been cut off by the API's page limit"
                           % (page_projects[0].get("projectGuid"), API_PAGE_ROW_LIMIT))
        for project in page_projects:
            guid = project.get("projectGuid") if isinstance(project, dict) else None
            if not guid:
                raise ApiError("API page %d: a project has no projectGuid" % pages)
            # A project edited while we page comes back again later; keep the newest copy.
            projects.pop(guid, None)
            projects[guid] = project
        next_after = body.get("afterProjectGuid")
        if not next_after:
            break
        next_since = body.get("since")
        if not next_since:
            raise ApiError("API page %d: afterProjectGuid without since" % pages)
        if next_since == since and next_after == after:
            raise ApiError("API paging is not advancing (since=%s, afterProjectGuid=%s)" % (since, after))
        since, after = next_since, next_after
    return list(projects.values()), pages


# ---------------------------------------------------------------------------
# Transform: API JSON -> rows for the target
# ---------------------------------------------------------------------------
def to_esri_guid(value):
    if value is None:
        return None
    parsed = uuid.UUID(text_type(value).strip().strip("{}"))
    return "{%s}" % str(parsed).upper()


def to_int(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean where a number was expected")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("%r is not a whole number" % value)
        return int(value)
    return int(value)


def to_float(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean where a number was expected")
    return float(value)


def to_text(value):
    if value is None:
        return None
    return text_type(value)


_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def to_date(value):
    """'2026-04-01T00:00:00.000Z' -> datetime(2026, 4, 1). DATE columns arrive as
    midnight UTC, so the date part is the date; no time zone conversion."""
    if value is None:
        return None
    match = _DATE_RE.match(text_type(value))
    if not match:
        raise ValueError("unrecognised date %r" % value)
    return datetime.datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def to_indicator(value):
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError("%r is not true/false" % value)
    return 1 if value else 0


CONVERTERS = {
    "guid": to_esri_guid,
    "int": to_int,
    "float": to_float,
    "text": to_text,
    "date": to_date,
    "ind": to_indicator,
}


def _signed_area(ring):
    area = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[i + 1][0], ring[i + 1][1]
        area += x1 * y2 - x2 * y1
    return area / 2.0


def _clean_ring(ring):
    points = [[float(p[0]), float(p[1])] for p in ring]
    if points and points[0] != points[-1]:
        points.append(list(points[0]))
    return points


def geojson_to_esri_json(geometry):
    """GeoJSON (Multi)Polygon in 4326 -> Esri JSON polygon with SR 4326.

    Esri reads ring roles from their orientation: exterior rings clockwise,
    holes counter-clockwise. GeoJSON orientation is not guaranteed, so every
    ring is oriented explicitly."""
    if not isinstance(geometry, dict):
        raise ValueError("no geometry")
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if geometry_type == "Polygon":
        polygons = [coordinates]
    elif geometry_type == "MultiPolygon":
        polygons = coordinates
    else:
        raise ValueError("unsupported geometry type %r" % geometry_type)
    rings = []
    for polygon in polygons or []:
        for index, ring in enumerate(polygon or []):
            points = _clean_ring(ring)
            if len(points) < 4:
                if index == 0:
                    break  # an exterior ring this small means no polygon at all
                continue
            area = _signed_area(points)
            is_exterior = index == 0
            # Exterior must be clockwise (area < 0); holes counter-clockwise (area > 0).
            if (is_exterior and area > 0) or (not is_exterior and area < 0):
                points.reverse()
            rings.append(points)
    if not rings:
        raise ValueError("empty geometry")
    return {"rings": rings, "spatialReference": {"wkid": 4326}}


def build_rows(projects):
    """Returns (rows, skipped). Each row maps SDE field -> value, plus the
    Esri JSON geometry under GEOMETRY_KEY."""
    rows = []
    skipped = 0
    for project in projects:
        for activity in project.get("activities") or []:
            sources = {"project": project, "activity": activity}
            row = OrderedDict()
            try:
                for field, level, key, kind in LAYER_FIELDS:
                    try:
                        row[field] = CONVERTERS[kind](sources[level].get(key))
                    except (ValueError, TypeError) as e:
                        raise ValueError("%s: %s" % (field, e))
                row[GEOMETRY_KEY] = geojson_to_esri_json(activity.get("geometry"))
            except ValueError as e:
                skipped += 1
                LOG.warning("Skipping activity %s of project %s: %s",
                            activity.get("activityGuid"), project.get("projectGuid"), e)
                continue
            rows.append(row)
    return rows, skipped


def apply_text_lengths(rows, lengths):
    """Truncates text values to the target's field lengths. Returns {field: count}."""
    truncated = {}
    for row in rows:
        for field, length in lengths.items():
            value = row.get(field)
            if length and isinstance(value, text_type) and len(value) > length:
                row[field] = value[:length]
                truncated[field] = truncated.get(field, 0) + 1
    for field, count in truncated.items():
        LOG.warning("Truncated %d value(s) of %s to %d characters", count, field, lengths[field])
    return truncated


def current_fiscal_year(now_utc):
    """Same rule as the WFPREV view: EXTRACT(YEAR FROM CURRENT_DATE - INTERVAL '3 months').
    The fiscal year starting April 1 2026 is 2026."""
    return now_utc.year if now_utc.month >= 4 else now_utc.year - 1


def check_guards(new_rows, existing_current_count, fiscal_year, min_keep_ratio, force,
                 min_guard_count=MIN_GUARD_COUNT):
    """Raises GuardError when a load looks unsafe. Returns a list of warnings.
    The drop check is skipped while the target holds fewer than min_guard_count
    features for the current fiscal year onward: with a handful of features, one
    cancellation can halve the count."""
    warnings = []
    if not new_rows:
        message = "the API returned no features; the layer would be emptied"
        if not force:
            raise GuardError(message)
        warnings.append(message + " (--force)")
    new_current = sum(1 for r in new_rows
                      if r.get(FISCAL_YEAR_FIELD) is not None and r[FISCAL_YEAR_FIELD] >= fiscal_year)
    if (existing_current_count and existing_current_count >= min_guard_count
            and new_current < existing_current_count * min_keep_ratio):
        message = ("features for fiscal year %d onward would drop from %d to %d (below %d%%)"
                   % (fiscal_year, existing_current_count, new_current, int(min_keep_ratio * 100)))
        if not force:
            raise GuardError(message)
        warnings.append(message + " (--force)")
    return warnings


# ---------------------------------------------------------------------------
# arcpy: target checks and load
# ---------------------------------------------------------------------------
def import_arcpy():
    try:
        import arcpy  # noqa
    except ImportError:
        raise ConfigError("arcpy is not available; run this script with ArcMap's Python")
    return arcpy


def disable_log_history(arcpy):
    """Stops arcpy recording every tool run in the target's metadata and in the
    account's geoprocessing history files. Over years of scheduled loads both
    would grow without limit. The other Wildfire GIS load jobs do the same
    (arcpy.gp.logHistory = False)."""
    if hasattr(arcpy, "SetLogHistory"):
        arcpy.SetLogHistory(False)
    else:
        arcpy.gp.logHistory = False


LOCK_FILE = "prevention_sync.lock"


class RunLock(object):
    """Stops a second load or check starting while one is still running, e.g. a
    run started by hand during a scheduled one. The lock is an operating-system
    lock on a file in TEMP_DIR, so it is released when the process ends, even if
    the process is killed: a crashed run never leaves a stale lock. The file
    itself stays in TEMP_DIR."""

    def __init__(self, folder):
        self.path = os.path.join(folder, LOCK_FILE)
        self.handle = None

    def __enter__(self):
        folder = os.path.dirname(self.path)
        if not os.path.isdir(folder):
            os.makedirs(folder)
        handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError):
            handle.close()
            raise LockError("another prevention_sync load or check is still running "
                            "(it holds the lock on %s); this run did nothing" % self.path)
        self.handle = handle
        return self

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        except (IOError, OSError):
            pass  # closing the file releases the lock anyway
        finally:
            self.handle.close()  # also releases the POSIX flock
        return False


class TargetInfo(object):
    def __init__(self, path, field_types, field_lengths, actual_names, shape_type, spatial_reference):
        self.path = path
        self.field_types = field_types
        self.field_lengths = field_lengths
        self.actual_names = actual_names
        self.shape_type = shape_type
        self.spatial_reference = spatial_reference


def describe_target(arcpy, target):
    """Checks the target against LAYER_FIELDS. Raises ConfigError listing every problem."""
    if not arcpy.Exists(target):
        raise ConfigError("target does not exist or cannot be opened: %s" % target)
    desc = arcpy.Describe(target)
    by_upper = {}
    for field in arcpy.ListFields(target):
        by_upper[field.name.upper()] = field
    problems = []
    field_types, field_lengths, actual_names = {}, {}, {}
    for name, _level, _key, kind in LAYER_FIELDS:
        field = by_upper.get(name)
        if field is None:
            problems.append("missing field %s" % name)
            continue
        if field.type not in ALLOWED_FIELD_TYPES[kind]:
            problems.append("field %s is %s, expected %s" % (name, field.type, " or ".join(ALLOWED_FIELD_TYPES[kind])))
            continue
        actual_names[name] = field.name
        field_types[name] = field.type
        if field.type == "String" and kind == "text":  # never truncate GUIDs
            field_lengths[name] = field.length
    shape_type = getattr(desc, "shapeType", None)
    if shape_type != "Polygon":
        problems.append("target shape type is %s, expected Polygon" % shape_type)
    if getattr(desc, "isVersioned", False):
        problems.append("target is versioned; TruncateTable only works on non-versioned data")
    if problems:
        raise ConfigError("target %s does not match the layer: %s" % (target, "; ".join(problems)))
    spatial_reference = desc.spatialReference
    if getattr(spatial_reference, "factoryCode", None) != EXPECTED_WKID:
        LOG.warning("Target spatial reference is %s (%s), expected %d",
                    getattr(spatial_reference, "name", "?"), getattr(spatial_reference, "factoryCode", "?"),
                    EXPECTED_WKID)
    return TargetInfo(target, field_types, field_lengths, actual_names, shape_type, spatial_reference)


def count_rows_from_fiscal_year(arcpy, info, fiscal_year):
    field = arcpy.AddFieldDelimiters(info.path, info.actual_names[FISCAL_YEAR_FIELD])
    count = 0
    with arcpy.da.SearchCursor(info.path, [info.actual_names[FISCAL_YEAR_FIELD]],
                               where_clause="%s >= %d" % (field, fiscal_year)) as cursor:
        for _ in cursor:
            count += 1
    return count


def count_rows(arcpy, path):
    return int(arcpy.GetCount_management(path).getOutput(0))


def to_target_geometry(arcpy, esri_json, spatial_reference, transformation):
    geometry = arcpy.AsShape(esri_json, True)
    source_wkid = getattr(getattr(geometry, "spatialReference", None), "factoryCode", None)
    if source_wkid != SOURCE_WKID:
        # Without it, projectAs can return the coordinates unchanged, and longitude
        # and latitude would be loaded as if they were BC Albers metres.
        raise SyncError("arcpy.AsShape did not keep the WGS 84 spatial reference (WKID %d) of the "
                        "API geometry (got %s); nothing was projected or loaded" % (SOURCE_WKID, source_wkid))
    if transformation:
        return geometry.projectAs(spatial_reference, transformation)
    return geometry.projectAs(spatial_reference)


STAGING_PREFIX = "prevention_sync_"
STAGING_FC = "staging"


def delete_gdb(arcpy, path):
    """arcpy can hold a lock on a geodatabase the run just wrote; a staging
    geodatabase that can't be deleted now goes after the next successful load."""
    try:
        arcpy.Delete_management(path)
    except Exception as e:
        LOG.info("Staging geodatabase %s will be deleted after the next successful load (%s)",
                 path, _error_text(e))


def delete_staging(arcpy, temp_dir):
    """Deletes every staging geodatabase in temp_dir. Called only after a
    successful load, so the staging data kept after a failed Append survives
    until the layer has been reloaded. (Every other run deletes its own staging
    when it ends.)"""
    if not os.path.isdir(temp_dir):
        return
    for name in sorted(os.listdir(temp_dir)):
        if name.startswith(STAGING_PREFIX) and name.endswith(".gdb"):
            delete_gdb(arcpy, os.path.join(temp_dir, name))


def build_staging(arcpy, info, rows, temp_dir, transformation):
    """Writes rows into a new staging feature class (a file geodatabase created
    from the target's schema, in the target's spatial reference). Bad values or
    geometry fail here, before the target is touched, and the half-built
    geodatabase is deleted. Returns (gdb, staging)."""
    if not os.path.isdir(temp_dir):
        os.makedirs(temp_dir)
    # Unique even within a second: earlier staging can still be there (see delete_staging).
    gdb_name = "%s%s_%s.gdb" % (STAGING_PREFIX, time.strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:6])
    gdb = os.path.join(temp_dir, gdb_name)
    arcpy.CreateFileGDB_management(temp_dir, gdb_name)
    built = False
    try:
        arcpy.CreateFeatureclass_management(gdb, STAGING_FC, "POLYGON", info.path, "DISABLED", "DISABLED",
                                            info.spatial_reference)
        staging = os.path.join(gdb, STAGING_FC)
        field_list = [info.actual_names[name] for name in FIELD_NAMES] + ["SHAPE@"]
        with arcpy.da.InsertCursor(staging, field_list) as cursor:
            for row in rows:
                geometry = to_target_geometry(arcpy, row[GEOMETRY_KEY], info.spatial_reference, transformation)
                cursor.insertRow([row[name] for name in FIELD_NAMES] + [geometry])
        staged = count_rows(arcpy, staging)
        if staged != len(rows):
            raise SyncError("staging holds %d feature(s), expected %d" % (staged, len(rows)))
        built = True
    finally:
        if not built:
            # Otherwise a fault that lasts (a bad feature, say) leaves one per run.
            delete_gdb(arcpy, gdb)
    return gdb, staging


GEOMETRY_PROBLEMS_TABLE = "geometry_problems"


def skip_invalid_geometry(arcpy, info, gdb, staging):
    """Finds geometry problems in staging with CheckGeometry (e.g. self-intersecting
    rings, which WFPREV accepts) and deletes those features from staging, logging
    each one with its activity. They are skipped, not repaired: an activity
    missing from the layer gets noticed and looked into, while a repair that
    guessed wrong would show the wrong shape. This runs before the target is
    touched, so a shape the SDE might reject can't fail the Append after the
    truncate. Returns the ACTIVITY_GUID values of the skipped features."""
    table = os.path.join(gdb, GEOMETRY_PROBLEMS_TABLE)
    arcpy.CheckGeometry_management(staging, table)
    problems = OrderedDict()
    with arcpy.da.SearchCursor(table, ["FEATURE_ID", "PROBLEM"]) as cursor:
        for feature_id, problem in cursor:
            problems.setdefault(feature_id, []).append(problem)
    skipped = set()
    if not problems:
        return skipped
    fields = ["OID@", info.actual_names["ACTIVITY_GUID"], info.actual_names["PROJECT_NUMBER"]]
    with arcpy.da.UpdateCursor(staging, fields) as cursor:
        for oid, activity_guid, project_number in cursor:
            if oid in problems:
                LOG.warning("Skipping activity %s in project %s: invalid geometry (%s). It is left off the "
                            "layer until its shape is fixed in ReMi",
                            activity_guid, project_number, ", ".join(problems[oid]))
                cursor.deleteRow()
                skipped.add(to_esri_guid(activity_guid) if activity_guid is not None else None)
    return skipped


def truncate_and_append(arcpy, info, staging, expected):
    """TruncateTable + Append(NO_TEST), as in the other Wildfire GIS load jobs.
    Returns the number of features in the target afterwards."""
    try:
        arcpy.TruncateTable_management(info.path)
    except Exception as e:
        raise SyncError("TruncateTable failed, so the target is unchanged: %s" % _error_text(e))
    try:
        arcpy.Append_management([staging], info.path, "NO_TEST")
        loaded = count_rows(arcpy, info.path)
    except Exception as e:
        raise LoadError("the target was truncated but Append failed: %s" % _error_text(e))
    if loaded != expected:
        raise LoadError("the target holds %d feature(s) after Append, expected %d" % (loaded, expected))
    return loaded


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------
class RunSummary(object):
    def __init__(self, mode, env_name):
        self.mode = mode
        self.env_name = env_name
        self.started = time.time()
        self.values = OrderedDict()

    def set(self, *pairs):
        """set(("pages", 2), ("features", 10)); pairs keep their order on Python 2."""
        for key, value in pairs:
            self.values[key] = value

    def line(self, result):
        parts = ["result=%s" % result, "env=%s" % self.env_name, "mode=%s" % self.mode]
        parts += ["%s=%s" % (k, v) for k, v in self.values.items()]
        parts.append("duration=%.1fs" % (time.time() - self.started))
        return "SUMMARY " + " ".join(parts)


def _make_http(cfg):
    return HttpClient(cfg.http_timeout, cfg.http_retries, cfg.http_backoff, cfg.proxy_url)


def fetch_rows(cfg, http, summary):
    tokens = TokenProvider(http, cfg)
    LOG.info("Fetching the layer from %s", cfg.api_base_url)
    projects, pages = fetch_all_projects(http, cfg.api_base_url, tokens)
    rows, skipped = build_rows(projects)
    newest = projects[-1].get("lastUpdated") if projects else None
    summary.set(("pages", pages), ("projects", len(projects)), ("features", len(rows)), ("skipped", skipped),
                ("newest_last_updated", newest))
    LOG.info("Fetched %d page(s), %d project(s), %d feature(s), %d skipped", pages, len(projects), len(rows), skipped)
    return rows


def run_load(cfg, summary, force=False, http=None, arcpy=None, now_utc=None):
    arcpy = arcpy or import_arcpy()
    disable_log_history(arcpy)
    with RunLock(cfg.temp_dir):
        _load(cfg, summary, force, http or _make_http(cfg), arcpy, now_utc or datetime.datetime.utcnow())


def _load(cfg, summary, force, http, arcpy, now_utc):
    info = describe_target(arcpy, cfg.target)
    LOG.info("Target %s", info.path)

    rows = fetch_rows(cfg, http, summary)
    truncated = apply_text_lengths(rows, info.field_lengths)
    summary.set(("truncated", sum(truncated.values())))

    fiscal_year = current_fiscal_year(now_utc)
    existing_current = count_rows_from_fiscal_year(arcpy, info, fiscal_year)
    for warning in check_guards(rows, existing_current, fiscal_year, cfg.min_keep_ratio, force,
                                cfg.min_guard_count):
        LOG.warning(warning)

    LOG.info("Writing %d feature(s) to staging in %s (transformation=%s)", len(rows), cfg.temp_dir, cfg.transformation)
    gdb, staging = build_staging(arcpy, info, rows, cfg.temp_dir, cfg.transformation)
    keep_staging = False
    succeeded = False
    try:
        skipped = skip_invalid_geometry(arcpy, info, gdb, staging)
        summary.set(("invalid_geometry", len(skipped)))
        if skipped:
            rows = [r for r in rows if r["ACTIVITY_GUID"] not in skipped]
            # Check again without them: if most features had bad shapes, don't empty the layer.
            for warning in check_guards(rows, existing_current, fiscal_year, cfg.min_keep_ratio, force,
                                        cfg.min_guard_count):
                LOG.warning(warning)
            staged = count_rows(arcpy, staging)
            if staged != len(rows):
                raise SyncError("staging holds %d feature(s) after skipping invalid geometry, expected %d"
                                % (staged, len(rows)))
        existing = count_rows(arcpy, info.path)
        LOG.info("Truncating the target (%d feature(s)) and appending %d", existing, len(rows))
        try:
            loaded = truncate_and_append(arcpy, info, staging, len(rows))
        except LoadError as e:
            # Keep the staging data: appending it restores the layer by hand.
            keep_staging = True
            raise LoadError("%s. The layer may be EMPTY until the next successful run. "
                            "The staging data is kept at %s" % (_error_text(e), staging))
        succeeded = True
    finally:
        if not succeeded and not keep_staging:
            # The target is unchanged, so this staging isn't needed to restore it.
            delete_gdb(arcpy, gdb)
    summary.set(("deleted", existing), ("inserted", loaded))
    LOG.info("Deleted %d and inserted %d feature(s)", existing, loaded)
    delete_staging(arcpy, cfg.temp_dir)  # this staging and any restore copies kept by earlier failed runs


def run_dry_run(cfg, summary, output_path, http=None):
    http = http or _make_http(cfg)
    rows = fetch_rows(cfg, http, summary)
    features = []
    for row in rows:
        properties = OrderedDict()
        for name in FIELD_NAMES:
            value = row[name]
            properties[name] = value.strftime("%Y-%m-%d") if isinstance(value, datetime.datetime) else value
        features.append(OrderedDict([("type", "Feature"), ("properties", properties),
                                     ("geometry", _esri_rings_to_geojson(row[GEOMETRY_KEY]))]))
    collection = OrderedDict([("type", "FeatureCollection"), ("features", features)])
    with io.open(output_path, "w", encoding="utf-8") as handle:
        handle.write(text_type(json.dumps(collection, ensure_ascii=False, indent=1)))
    summary.set(("output", output_path))
    LOG.info("Wrote %d feature(s) to %s (EPSG:4326, nothing loaded)", len(features), output_path)


def _esri_rings_to_geojson(esri_json):
    # For viewing only: one polygon per ring set, rings kept in Esri orientation.
    polygons, current = [], None
    for ring in esri_json["rings"]:
        if _signed_area(ring) < 0 or current is None:  # clockwise = exterior
            current = [ring]
            polygons.append(current)
        else:
            current.append(ring)
    return {"type": "MultiPolygon", "coordinates": polygons}


def run_check(cfg, summary, arcpy=None, now_utc=None):
    arcpy = arcpy or import_arcpy()
    disable_log_history(arcpy)
    with RunLock(cfg.temp_dir):
        _check(cfg, summary, arcpy, now_utc or datetime.datetime.utcnow())


def _check(cfg, summary, arcpy, now_utc):
    info = describe_target(arcpy, cfg.target)
    fiscal_year = current_fiscal_year(now_utc)
    total = count_rows(arcpy, info.path)
    current = count_rows_from_fiscal_year(arcpy, info, fiscal_year)
    LOG.info("Target: %s", info.path)
    LOG.info("Fields: all %d mapped fields present with compatible types", len(FIELD_NAMES))
    LOG.info("Text field lengths: %s", ", ".join("%s=%s" % kv for kv in sorted(info.field_lengths.items())))
    LOG.info("Versioned: no (TruncateTable can be used)")
    LOG.info("Spatial reference: %s (%s)", getattr(info.spatial_reference, "name", "?"),
             getattr(info.spatial_reference, "factoryCode", "?"))
    LOG.info("Features: %d total, %d for fiscal year %d onward", total, current, fiscal_year)

    sample = sample_rows(fiscal_year)
    check_projection(arcpy, info, sample[0][GEOMETRY_KEY], cfg.transformation)

    # The same staging steps as a load, with one sample feature; the target is not touched.
    apply_text_lengths(sample, info.field_lengths)
    gdb, staging = build_staging(arcpy, info, sample, cfg.temp_dir, cfg.transformation)
    try:
        if skip_invalid_geometry(arcpy, info, gdb, staging):
            raise SyncError("CheckGeometry flagged the sample feature as invalid")
        LOG.info("Staging works: created %s from the target's schema, wrote 1 sample feature "
                 "and checked its geometry", staging)
    finally:
        delete_gdb(arcpy, gdb)
    summary.set(("features", total))


def sample_rows(fiscal_year):
    """One feature with a value in every field (the target's fields may not
    allow nulls) and a small square whose first point is SAMPLE_LON_LAT."""
    lon, lat = SAMPLE_LON_LAT
    activity = {
        "projectPlanFiscalGuid": "00000000-0000-4000-8000-000000000002", "fiscalYear": fiscal_year,
        "projectFiscalName": "CHECK", "activityGuid": "00000000-0000-4000-8000-000000000003",
        "activityName": "CHECK", "activityStatusCode": "ACTIVE", "activityStatusDesc": "CHECK",
        "activityStartDate": "%d-04-01T00:00:00.000Z" % fiscal_year,
        "activityEndDate": "%d-03-31T00:00:00.000Z" % (fiscal_year + 1),
        "completedAreaHa": 0.0, "outstandingObligationsInd": False,
        "geometry": {"type": "Polygon", "coordinates": [[
            [lon, lat], [lon + 0.01, lat], [lon + 0.01, lat + 0.01], [lon, lat + 0.01], [lon, lat]]]},
    }
    project = {
        "projectGuid": "00000000-0000-4000-8000-000000000001", "projectNumber": 0,
        "projectTypeCode": "CHECK", "projectTypeDesc": "CHECK",
        "primaryObjectiveTypeCode": "CHECK", "primaryObjectiveTypeDesc": "CHECK",
        "secondaryObjectiveTypeCode": "CHECK", "secondaryObjectiveTypeDesc": "CHECK",
        "resultsProjectCode": "CHECK", "activities": [activity],
    }
    rows, _skipped = build_rows([project])
    return rows


def check_projection(arcpy, info, esri_json, transformation):
    """Projects the sample and, for an EPSG:3005 target, fails unless its first
    point lands where SAMPLE_LON_LAT belongs."""
    point = to_target_geometry(arcpy, esri_json, info.spatial_reference, transformation).firstPoint
    LOG.info("Sample point %s projected with %s: (%.1f, %.1f)", SAMPLE_LON_LAT, transformation, point.X, point.Y)
    if getattr(info.spatial_reference, "factoryCode", None) != EXPECTED_WKID:
        LOG.warning("The target is not EPSG:%d, so the projected sample point can't be checked", EXPECTED_WKID)
        return
    expected_x, expected_y = SAMPLE_EXPECTED_3005
    distance = ((point.X - expected_x) ** 2 + (point.Y - expected_y) ** 2) ** 0.5
    if distance > SAMPLE_TOLERANCE_METRES:
        raise SyncError("the sample point %s projected to (%.1f, %.1f), %.0f m from where it belongs in "
                        "EPSG:%d (%.1f, %.1f). Check GEOGRAPHIC_TRANSFORMATION and arcpy's projection "
                        "before loading" % (SAMPLE_LON_LAT, point.X, point.Y, distance, EXPECTED_WKID,
                                            expected_x, expected_y))
    LOG.info("Projection OK: %.1f m from the expected position", distance)


# ---------------------------------------------------------------------------
# Logging and email
# ---------------------------------------------------------------------------
class _SafeStreamHandler(logging.StreamHandler):
    """Printing non-ASCII text to a cp1252 console raises UnicodeEncodeError;
    replace what the console cannot show instead."""

    def emit(self, record):
        try:
            message = self.format(record)
            encoding = getattr(self.stream, "encoding", None) or "ascii"
            if PY2:
                if isinstance(message, text_type):
                    message = message.encode(encoding, "replace")
            else:
                message = message.encode(encoding, "replace").decode(encoding)
            self.stream.write(message + "\n")
            self.flush()
        except Exception:
            self.handleError(record)


def setup_logging(log_dir=LOG_DIR, retention_days=LOG_RETENTION_DAYS):
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    LOG.setLevel(logging.INFO)
    LOG.handlers = []
    console = _SafeStreamHandler(sys.stdout)
    console.setFormatter(formatter)
    LOG.addHandler(console)
    log_path = None
    if log_dir:
        if not os.path.isdir(log_dir):
            os.makedirs(log_dir)
        log_path = os.path.join(log_dir, "prevention_sync_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        LOG.addHandler(file_handler)
        _delete_old_logs(log_dir, retention_days)
    return log_path


def _delete_old_logs(log_dir, retention_days):
    cutoff = time.time() - retention_days * 86400
    for name in os.listdir(log_dir):
        path = os.path.join(log_dir, name)
        if name.startswith("prevention_sync_") and name.endswith(".log") and os.path.getmtime(path) < cutoff:
            try:
                os.remove(path)
            except OSError:
                pass


def send_failure_email(cfg, subject, body):
    if not cfg.send_email:
        return
    recipients = [r.strip() for r in cfg.email_to.split(",") if r.strip()]
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = cfg.email_from
    message["To"] = ", ".join(recipients)
    try:
        server = smtplib.SMTP(cfg.smtp_host, timeout=30)
        try:
            server.sendmail(cfg.email_from, recipients, message.as_string())
        finally:
            server.quit()
    except Exception as e:  # never hide the original failure
        LOG.warning("Could not send the failure email: %s", _error_text(e))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def parse_args(argv):
    parser = argparse.ArgumentParser(description="Load the WFPREV prevention layer into the Wildfire SDE.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="fetch from the API and write GeoJSON; does not need arcpy and loads nothing")
    mode.add_argument("--check", action="store_true",
                      help="check the target, the projection and staging; writes nothing to the target")
    parser.add_argument("--target", help="feature class to use instead of SDE_FEATURE_CLASS (e.g. a file GDB)")
    parser.add_argument("--force", action="store_true", help="load even if a safety check fails")
    parser.add_argument("--output", default="prevention_sync_dry_run.geojson",
                        help="GeoJSON file written by --dry-run")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    mode = "check" if args.check else ("dry-run" if args.dry_run else "load")
    log_path = setup_logging()
    summary = RunSummary(mode, ENV_NAME)
    LOG.info("prevention_sync %s, env=%s, mode=%s, host=%s", SCRIPT_VERSION, ENV_NAME, mode, socket.gethostname())
    cfg = None
    try:
        cfg = load_config(target_override=args.target, needs_api=not args.check, needs_target=not args.dry_run)
        if args.check:
            run_check(cfg, summary)
        elif args.dry_run:
            run_dry_run(cfg, summary, args.output)
        else:
            run_load(cfg, summary, force=args.force)
        LOG.info(summary.line("OK"))
        return EXIT_OK
    except Exception as e:
        exit_code = EXIT_CONFIG if isinstance(e, ConfigError) else EXIT_FAILED
        error_text = _error_text(e)
        if isinstance(e, SyncError):
            LOG.error("%s: %s", type(e).__name__, error_text)
        else:
            LOG.exception("Unexpected error")
        LOG.error(summary.line("FAILED"))
        if mode == "load":
            if cfg is None:
                # load_config failed (e.g. the secret's environment variable is missing for
                # the job's account); the email settings don't depend on what it checks.
                cfg = Config(ENV_NAME, API_BASE_URL, TOKEN_URL, SDE_FEATURE_CLASS)
            body = "%s\n\n%s\n\nHost: %s\nLog: %s\n" % (error_text, summary.line("FAILED"), socket.gethostname(),
                                                        log_path or "console only (LOG_DIR not set)")
            subject = "WFPREV prevention layer load FAILED (%s)" % ENV_NAME
            if isinstance(e, LoadError):
                subject += ": layer may be EMPTY"
            send_failure_email(cfg, subject, body)
        return exit_code


if __name__ == "__main__":
    sys.exit(main())
