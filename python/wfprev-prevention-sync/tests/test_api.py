# -*- coding: utf-8 -*-
import base64
import socket
import unittest

import helpers
from helpers import FakeResponse, http_client, http_error, ps


def token_response(token="tok-1"):
    return FakeResponse({"access_token": token, "token_type": "bearer", "expires_in": 43199})


def query(request):
    url = request.get_full_url()
    return url.split("?", 1)[1] if "?" in url else ""


class HttpClientTest(unittest.TestCase):
    def test_gzip_body_is_decompressed(self):
        client, opener, _ = http_client([FakeResponse({"a": 1}, gzipped=True)])
        self.assertEqual(client.get_json("http://x"), {"a": 1})
        self.assertEqual(opener.requests[0].get_header("Accept-encoding"), "gzip")

    def test_retries_5xx_then_succeeds(self):
        client, opener, sleeps = http_client([http_error(503), FakeResponse({"ok": True})])
        self.assertEqual(client.get_json("http://x"), {"ok": True})
        self.assertEqual(sleeps, [1])

    def test_retries_timeouts_with_backoff_then_gives_up(self):
        client, _, sleeps = http_client([socket.timeout("t")] * 3, retries=2)
        self.assertRaises(ps.ApiError, client.get_json, "http://x")
        self.assertEqual(sleeps, [1, 2])

    def test_html_error_page_from_the_gateway_fails_after_retries(self):
        page = b"<html><body>502 Bad Gateway</body></html>"
        client, _, _ = http_client([http_error(502, page)] * 3, retries=2)
        try:
            client.get_json("http://x", description="API page 1")
            self.fail("expected ApiError")
        except ps.ApiError as e:
            self.assertIn("502", str(e))

    def test_non_json_200_is_not_retried(self):
        client, opener, _ = http_client([FakeResponse(b"<html>login</html>")])
        self.assertRaises(ps.ApiError, client.get_json, "http://x")
        self.assertEqual(len(opener.requests), 1)

    def test_4xx_is_not_retried(self):
        client, opener, _ = http_client([http_error(400, b'{"message":"bad since"}')])
        self.assertRaises(ps.ApiError, client.get_json, "http://x")
        self.assertEqual(len(opener.requests), 1)

    def test_401_raises_auth_error(self):
        client, _, _ = http_client([http_error(401)])
        self.assertRaises(ps.AuthError, client.get_json, "http://x")

    def test_non_ascii_error_body_is_safe_to_log(self):
        client, _, _ = http_client([http_error(400, u"Erreur: données invalides".encode("utf-8"))])
        try:
            client.get_json("http://x")
        except ps.ApiError as e:
            str(e)  # must not raise UnicodeEncodeError on Python 2


class TokenTest(unittest.TestCase):
    def test_client_credentials_request(self):
        client, opener, _ = http_client([token_response("abc")])
        token = ps.fetch_access_token(client, "https://token.example/oauth/token", "WFPREV-SPATIAL-JOB", "s3cret")
        self.assertEqual(token, "abc")
        request = opener.requests[0]
        self.assertIn("grant_type=client_credentials", query(request))
        self.assertIn("response_type=token", query(request))
        self.assertIn("disableDeveloperFilter=true", query(request))
        expected = base64.b64encode(b"WFPREV-SPATIAL-JOB:s3cret").decode("ascii")
        self.assertEqual(request.get_header("Authorization"), "Basic " + expected)

    def test_rejected_credentials(self):
        client, _, _ = http_client([http_error(401)])
        self.assertRaises(ps.ApiError, ps.fetch_access_token, client, "https://t", "id", "bad")

    def test_missing_access_token(self):
        client, _, _ = http_client([FakeResponse({"error": "x"})])
        self.assertRaises(ps.ApiError, ps.fetch_access_token, client, "https://t", "id", "s")


class FetchAllProjectsTest(unittest.TestCase):
    def fetch(self, results, cfg=None):
        client, opener, _ = http_client(results)
        cfg = cfg or helpers.config()
        projects, pages = ps.fetch_all_projects(client, cfg.api_base_url, ps.TokenProvider(client, cfg))
        return projects, pages, opener

    def test_pages_until_after_project_guid_is_absent(self):
        p1 = helpers.project([helpers.activity()], last_updated="2026-01-01T00:00:00Z")
        p2 = helpers.project([helpers.activity()], last_updated="2026-02-01T00:00:00Z")
        projects, pages, opener = self.fetch([
            token_response(),
            FakeResponse(helpers.page([p1], since="2026-01-01T00:00:00Z", after=p1["projectGuid"])),
            FakeResponse(helpers.page([p2])),
        ])
        self.assertEqual(pages, 2)
        self.assertEqual([p["projectGuid"] for p in projects], [p1["projectGuid"], p2["projectGuid"]])
        first, second = opener.requests[1], opener.requests[2]
        self.assertEqual(query(first), "since=1970-01-01T00%3A00%3A00Z")
        self.assertIn("since=2026-01-01T00%3A00%3A00Z", query(second))
        self.assertIn("afterProjectGuid=" + p1["projectGuid"], query(second))
        self.assertTrue(first.get_full_url().startswith("https://api.example/wfprev-api/spatial-export/changes?"))
        self.assertEqual(first.get_header("Authorization"), "Bearer tok-1")

    def test_project_returned_twice_keeps_the_later_copy(self):
        old = helpers.project([helpers.activity()], last_updated="2026-01-01T00:00:00Z")
        new = dict(old, lastUpdated="2026-03-01T00:00:00Z", activities=[])
        other = helpers.project([helpers.activity()], last_updated="2026-02-01T00:00:00Z")
        projects, _, _ = self.fetch([
            token_response(),
            FakeResponse(helpers.page([old, other], since="2026-02-01T00:00:00Z", after=other["projectGuid"])),
            FakeResponse(helpers.page([new])),
        ])
        self.assertEqual(len(projects), 2)
        self.assertEqual(projects[-1]["lastUpdated"], "2026-03-01T00:00:00Z")
        self.assertEqual(projects[-1]["activities"], [])

    def test_empty_layer(self):
        projects, pages, _ = self.fetch([token_response(), FakeResponse({"since": "2026-11-30T00:00:00Z"})])
        self.assertEqual((projects, pages), ([], 1))

    def test_paging_that_does_not_advance_is_an_error(self):
        p1 = helpers.project([helpers.activity()])
        stuck = helpers.page([p1], since="2026-01-01T00:00:00Z", after=p1["projectGuid"])
        self.assertRaises(ps.ApiError, self.fetch,
                          [token_response(), FakeResponse(stuck), FakeResponse(stuck)])

    def test_single_project_at_the_row_limit_is_an_error(self):
        big = helpers.project([{"activityGuid": helpers.guid()}] * ps.API_PAGE_ROW_LIMIT)
        self.assertRaises(ps.ApiError, self.fetch,
                          [token_response(), FakeResponse(helpers.page([big], after=big["projectGuid"]))])

    def test_expired_token_is_refreshed_once(self):
        projects, _, opener = self.fetch([
            token_response("old"), http_error(401), token_response("new"),
            FakeResponse(helpers.page([helpers.project([])])),
        ])
        self.assertEqual(len(projects), 1)
        self.assertEqual(opener.requests[3].get_header("Authorization"), "Bearer new")

    def test_401_with_a_fresh_token_is_an_error(self):
        self.assertRaises(ps.ApiError, self.fetch,
                          [token_response(), http_error(401), token_response(), http_error(401)])

    def test_static_access_token_skips_the_token_endpoint(self):
        cfg = helpers.config(access_token="mock_token", client_secret=None)
        _, _, opener = self.fetch([FakeResponse(helpers.page([]))], cfg=cfg)
        self.assertEqual(opener.requests[0].get_header("Authorization"), "Bearer mock_token")


if __name__ == "__main__":
    unittest.main()
