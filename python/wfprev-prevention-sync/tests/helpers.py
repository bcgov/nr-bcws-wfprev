# -*- coding: utf-8 -*-
"""Shared test helpers: API response builders and a fake urllib opener.

The response shape follows SpatialExportModel / ProjectActivityModel in the
WFPREV API. Replace or extend with a response captured from INT once the
WFPREV-SPATIAL-JOB client can get a real token there."""
import gzip
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prevention_sync as ps  # noqa: E402
import logging  # noqa: E402

ps.LOG.addHandler(logging.NullHandler())  # tests log warnings; keep the output quiet

# A ~1 km square near Victoria, exterior counter-clockwise (RFC 7946), with a
# clockwise hole.
SQUARE_WITH_HOLE = {
    "type": "MultiPolygon",
    "coordinates": [[
        [[-123.37, 48.42], [-123.36, 48.42], [-123.36, 48.43], [-123.37, 48.43], [-123.37, 48.42]],
        [[-123.368, 48.422], [-123.368, 48.428], [-123.362, 48.428], [-123.362, 48.422], [-123.368, 48.422]],
    ]],
}

_counter = [0]


def guid():
    _counter[0] += 1
    return "00000000-0000-4000-8000-%012x" % _counter[0]


def activity(fiscal_year=2026, status="ACTIVE", geometry=SQUARE_WITH_HOLE, **overrides):
    data = {
        "projectPlanFiscalGuid": guid(),
        "fiscalYear": fiscal_year,
        "projectFiscalName": "Fuel break phase 1",
        "activityGuid": guid(),
        "activityName": u"Brûlage dirigé – Unit 3",
        "activityStatusCode": status,
        "activityStatusDesc": "In Progress" if status == "ACTIVE" else "Completed",
        "activityStartDate": "2026-04-01T00:00:00.000Z",
        "activityEndDate": "2027-03-31T00:00:00.000Z",
        "completedAreaHa": 12.5,
        "outstandingObligationsInd": False,
        "geometry": geometry,
    }
    data.update(overrides)
    return dict((k, v) for k, v in data.items() if v is not None)


def project(activities, last_updated="2026-11-20T18:01:02.345Z", **overrides):
    data = {
        "projectGuid": guid(),
        "projectNumber": 1234,
        "projectTypeCode": "FUEL_MGMT",
        "projectTypeDesc": "Fuel Management",
        "primaryObjectiveTypeCode": "WRR",
        "primaryObjectiveTypeDesc": "Wildfire Risk Reduction",
        "resultsProjectCode": "RES-1",
        "lastUpdated": last_updated,
        "activities": activities,
    }
    data.update(overrides)
    return dict((k, v) for k, v in data.items() if v is not None)


def page(projects, since="2026-11-30T17:00:00.123456Z", after=None):
    body = {"projectActivities": projects, "since": since}
    if after:
        body["afterProjectGuid"] = after
    return body


class FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class FakeResponse(object):
    def __init__(self, body, headers=None, gzipped=False):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        headers = FakeHeaders(headers or {})
        if gzipped:
            buffer = io.BytesIO()
            with gzip.GzipFile(fileobj=buffer, mode="wb") as handle:
                handle.write(body)
            body = buffer.getvalue()
            headers["Content-Encoding"] = "gzip"
        self._body = body
        self._headers = headers

    def read(self):
        return self._body

    def info(self):
        return self._headers

    def close(self):
        pass


def http_error(code, body=b"", headers=None):
    return ps.urllib_request.HTTPError("http://test", code, "error", FakeHeaders(headers or {}), io.BytesIO(body))


class FakeOpener(object):
    """Returns (or raises) the queued results in order and records requests."""

    def __init__(self, results):
        self.results = list(results)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if not self.results:
            raise AssertionError("unexpected request to %s" % request.get_full_url())
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def http_client(results, retries=2):
    opener = FakeOpener(results)
    sleeps = []
    client = ps.HttpClient(timeout=1, retries=retries, backoff_seconds=1, opener=opener, sleep=sleeps.append)
    return client, opener, sleeps


def config(**overrides):
    values = dict(env_name="TEST", api_base_url="https://api.example/wfprev-api",
                  token_url="https://token.example/pub/oauth2/v1/oauth/token",
                  target="Database Connections\\TEST.sde\\sde.FMLOADER.TEST_FC",
                  client_secret="s3cret", send_email=False)
    values.update(overrides)
    return ps.Config(**values)
