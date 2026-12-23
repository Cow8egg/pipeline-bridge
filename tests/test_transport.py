import gzip
import json
import unittest
from unittest.mock import patch

from bridge.client import Endpoint, fetch
from bridge.fixture import FIRST, GH, GL, Reply, serve
from bridge.model import Problem


class Transport(unittest.TestCase):
    def test_retry_after_and_transient_errors(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=1)
            for code, headers, minimum in [
                (429, {"Retry-After": "7"}, 7),
                (503, {}, 0.5),
                (403, {"X-RateLimit-Reset": "123", "X-RateLimit-Remaining": "0"}, 23),
                (429, {"Retry-After": "Thu, 01 Jan 1970 00:01:47 GMT"}, 7),
            ]:
                f.add(Reply(GL + "1", {}, headers, code), Reply(GL + "1", []))
                delays = []
                self.assertEqual(
                    fetch(endpoint, 1, None, sleep=delays.append, clock=lambda: 100),
                    ([], False),
                )
                self.assertEqual(len(delays), 1)
                self.assertGreater(delays[0], minimum)
                self.assertLessEqual(delays[0], minimum + 0.25)

    def test_bounded_retries(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=1)
            f.add(*[Reply(GL + "1", {}, code=503)] * 3)
            delays = []
            with self.assertRaises(Problem):
                fetch(endpoint, 1, None, sleep=delays.append)
            self.assertEqual(len(delays), 2)
            self.assertEqual(f.requests, 3)
            f.add(Reply(GL + "1", {}, {"Retry-After": "3600"}, 429))
            with self.assertRaises(Problem):
                fetch(endpoint, 1, None, sleep=self.fail)

    def test_auth_failures_are_final_and_sanitized(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=1)
            for code in (401, 403):
                f.add(Reply(GL + "1", {"message": "private response"}, code=code))
                with self.assertRaises(Problem) as failure:
                    fetch(endpoint, 1, None, sleep=self.fail)
                self.assertNotIn("private", str(failure.exception))
            self.assertEqual(f.requests, 2)

    def test_foreign_pagination_and_redirect_receive_zero_requests(self):
        with serve() as f, serve() as stranger:
            endpoint = Endpoint("github", 7, "sample/bench", f.port, 1)
            target = f"http://127.0.0.1:{stranger.port}{GH}2"
            f.add(
                Reply(GH + "1", {}, {"Link": f'<{target}>; rel="next"'}),
                Reply(GH + "1", {}, {"Location": target}, 302),
            )
            for _ in range(2):
                with self.assertRaises(Problem):
                    fetch(endpoint, 1, None, sleep=self.fail)
            self.assertEqual(stranger.requests, 0)

    def test_repeated_cursor_and_route_changes(self):
        with serve() as f:
            endpoint = Endpoint("github", 7, "sample/bench", f.port, 1)
            for path in [GH + "1", GH + "3", GH + "2&extra=a", "/other?per_page=1&page=2"]:
                link = f'<http://127.0.0.1:{f.port}{path}>; rel="next"'
                f.add(Reply(GH + "1", {}, {"Link": link}))
                with self.assertRaises(Problem):
                    fetch(endpoint, 1, None)
            f.add(Reply(GL + "1", [], {"X-Next-Page": "1"}))
            with self.assertRaises(Problem):
                fetch(Endpoint("gitlab", 7, fixture_port=f.port, size=1), 1, None)

    def test_accept_canonical_github_link(self):
        endpoint = Endpoint("github", 7, "sample/bench")
        self.assertTrue(
            endpoint.pagination(
                "<https://api.github.com/repositories/7/actions/runs"
                '?page=2&per_page=100>; rel="next"',
                "",
                1,
            )
        )

    def test_no_credentials_for_loopback(self):
        with serve() as f:
            with self.assertRaises(Problem):
                fetch(Endpoint("gitlab", 7, fixture_port=f.port), 1, "unused")
            self.assertEqual(f.requests, 0)

    def test_expanded_size_cap(self):
        with serve() as f, patch("bridge.client._LIMIT", 512):
            endpoint = Endpoint("github", 7, "sample/bench", f.port, 1)
            raw = json.dumps(FIRST).encode()
            for payload in [raw, raw + b" " * 512]:
                f.add(Reply(GH + "1", gzip.compress(payload), {"Content-Encoding": "gzip"}))
            self.assertEqual(fetch(endpoint, 1, None), (FIRST, False))
            with self.assertRaisesRegex(Problem, "Expanded"):
                fetch(endpoint, 1, None)

    def test_strict_json(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=1)
            for raw in [b'[{"id":1,"id":2}]', b"[NaN]", b'[{"id":1},']:
                f.add(Reply(GL + "1", raw))
                with self.assertRaises(Problem):
                    fetch(endpoint, 1, None)

    def test_cloud_gets_use_separate_credentials(self):
        cases = [
            (
                Endpoint("github", 7, "sample/bench"),
                "api.github.com",
                "Authorization",
                "/repos/sample/bench/actions/runs?per_page=100&page=1",
            ),
            (
                Endpoint("gitlab", 7),
                "gitlab.com",
                "PRIVATE-TOKEN",
                "/api/v4/projects/7/pipelines?per_page=100&page=1",
            ),
        ]
        for endpoint, host, key, route in cases:
            with patch("bridge.client.HTTPSConnection") as https:
                response = https.return_value.getresponse.return_value.__enter__.return_value
                response.status = 401
                with self.assertRaises(Problem):
                    fetch(endpoint, 1, "unused", sleep=self.fail)
                https.assert_called_once_with(host, timeout=10)
                request = https.return_value.request.call_args
                self.assertEqual(request.args, ("GET", route))
                headers = request.kwargs["headers"]
                self.assertEqual(
                    {"PRIVATE-TOKEN", "Authorization"}.intersection(headers), {key}
                )
                self.assertTrue(headers[key].endswith("unused"))
