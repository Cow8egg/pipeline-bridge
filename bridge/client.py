"""Fixed-origin, GET-only adapters with bounded reads, retries and pagination."""

import gzip
import io
import json
import random
import re
import sqlite3
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from ssl import SSLError
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .model import Problem, Provider, number, parse_page, require
from .store import begin, commit_page

_LIMIT = 8 * 1024 * 1024
_HOST = {"github": "api.github.com", "gitlab": "gitlab.com"}


@dataclass(frozen=True)
class Endpoint:
    """A cloud project or isolated test port, never a caller-supplied host."""

    provider: Provider
    project: int
    repo: str = ""
    fixture_port: int | None = None
    size: int = 100

    def __post_init__(self) -> None:
        """Validate path fields before constructing any request."""
        require(self.provider in _HOST and 1 <= self.size <= 100, "Invalid endpoint")
        number(self.project)
        if self.provider == "github":
            require(
                re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", self.repo) is not None
                and self.repo.split("/")[1] not in {".", ".."},
                "Expected owner/repository",
            )
        else:
            require(not self.repo, "GitLab needs only a numeric project ID")
        if self.fixture_port is not None:
            require(1 <= self.fixture_port <= 65535)

    @property
    def origin(self) -> str:
        """Return the sole permitted network origin."""
        if self.fixture_port:
            return f"http://127.0.0.1:{self.fixture_port}"
        return "https://" + _HOST[self.provider]

    @property
    def route(self) -> str:
        """Return a path generated exclusively from validated fields."""
        if self.provider == "github":
            return f"/repos/{self.repo}/actions/runs"
        return f"/api/v4/projects/{self.project}/pipelines"

    @property
    def source(self) -> str:
        """Keep loopback tests separate from persistent cloud identities."""
        return self.provider + "@" + ("fixture" if self.fixture_port else _HOST[self.provider])

    def pagination(self, link: str, cursor: str, page: int) -> bool:
        """Validate all links and require the next page to be consecutive."""
        expected = page + 1
        found = False
        for part in link.split(",") if link else []:
            match = re.fullmatch(r'\s*<([^<>\s]+)>;\s*rel="(prev|next|first|last)"\s*', part)
            require(match is not None, "Invalid pagination header")
            assert match
            target, relation = match.groups()
            parsed = urlsplit(target)
            routes = {self.route}
            if self.provider == "github":
                routes.add(f"/repositories/{self.project}/actions/runs")
            require(
                f"{parsed.scheme}://{parsed.netloc}" == self.origin
                and parsed.path in routes
                and not parsed.fragment,
                "Untrusted pagination target",
            )
            pairs = parse_qsl(
                parsed.query, strict_parsing=True, max_num_fields=2, keep_blank_values=True
            )
            params = dict(pairs)
            require(
                len(pairs) == len(params)
                and set(params) <= {"per_page", "page"}
                and params.get("per_page") == str(self.size),
                "Unexpected page parameters",
            )
            index = params.get("page", "1")
            require(re.fullmatch("[1-9][0-9]{0,9}", index) is not None)
            if relation == "next":
                require(not found and index == str(expected), "Repeated or nonconsecutive page")
                found = True
        if cursor:
            require(self.provider == "gitlab" and cursor == str(expected), "Invalid next page")
            found = True
        return found


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    require(len(pairs) == len(result), "Ambiguous JSON fields")
    return result


def _invalid_constant(_: str) -> None:
    raise Problem("Invalid JSON number")


def _read(response: HTTPResponse) -> Any:
    encoding = response.getheader("Content-Encoding", "identity")
    require(encoding in {"identity", "gzip"}, "Unsupported encoding")
    raw = response.read(_LIMIT + 1)
    require(len(raw) <= _LIMIT and response.length in (None, 0), "Oversized or incomplete page")
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(_LIMIT + 1)
        require(len(raw) <= _LIMIT, "Expanded page too large")
    return json.loads(
        raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant
    )


def _delay(response: HTTPResponse, now: float, attempt: int) -> float:
    after = response.getheader("Retry-After")
    reset = response.getheader("X-RateLimit-Reset")
    exhausted = response.getheader("X-RateLimit-Remaining") == "0"
    if response.status not in {429, 500, 502, 503, 504} and not (
        response.status == 403 and (after or exhausted)
    ):
        raise Problem(f"HTTP {response.status} declined. Check read access and project.")
    delay = 0.5 * 2**attempt
    if after:
        seconds = (
            float(int(after))
            if after.isdecimal()
            else parsedate_to_datetime(after).timestamp() - now
        )
        delay = max(delay, seconds)
    if exhausted and reset:
        delay = max(delay, int(reset) - now)
    if response.status in {429, 403} and not after and not (exhausted and reset):
        delay = max(delay, 60)
    return float(delay)


def fetch(
    endpoint: Endpoint,
    page: int,
    token: str | None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> tuple[Any, bool]:
    """Fetch one page with up to two retries. Never follow a server URL."""
    headers = {
        "Accept": "application/json",
        "User-Agent": "pipeline-bridge",
        "Accept-Encoding": "gzip",
    }
    if token is not None:
        require(
            not endpoint.fixture_port and re.fullmatch(r"[!-~]{1,2048}", token) is not None,
            "Invalid credential configuration",
        )
        if endpoint.provider == "github":
            headers["Authorization"] = "Bearer " + token
        else:
            headers["PRIVATE-TOKEN"] = token
    for attempt in range(3):
        connection: HTTPConnection
        if endpoint.fixture_port:
            connection = HTTPConnection("127.0.0.1", endpoint.fixture_port, timeout=10)
        else:
            connection = HTTPSConnection(_HOST[endpoint.provider], timeout=10)
        try:
            connection.request(
                "GET", f"{endpoint.route}?per_page={endpoint.size}&page={page}", headers=headers
            )
            with connection.getresponse() as response:
                if response.status == 200:
                    more = endpoint.pagination(
                        response.getheader("Link", ""),
                        response.getheader("X-Next-Page", ""),
                        page,
                    )
                    return _read(response), more
                delay = _delay(response, clock(), attempt)
        except (
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
            EOFError,
            zlib.error,
            gzip.BadGzipFile,
            IndexError,
        ):
            raise Problem("Malformed page or response headers") from None
        except SSLError:
            raise Problem("TLS failed. Check certificate trust.") from None
        except (OSError, HTTPException):
            delay = 0.5 * 2**attempt
        finally:
            connection.close()
        if attempt == 2 or delay > 60:
            raise Problem("Retry budget exhausted. Check provider limits before resuming.")
        sleep(delay + random.uniform(0.01, 0.25))
    raise AssertionError("unreachable")


def sync(
    db: sqlite3.Connection, endpoint: Endpoint, token: str | None = None, limit: int = 20
) -> bool:
    """Reconcile from page one. Return false on truncation. Failures leave partial coverage."""
    require(1 <= limit <= 100, "Page limit must be 1 through 100")
    source, project = endpoint.source, endpoint.project
    begin(db, source, project)
    for page in range(1, limit + 1):
        data, more = fetch(endpoint, page, token)
        rows = parse_page(endpoint.provider, project, data, endpoint.size)
        if endpoint.provider == "github":
            total = data.get("total_count")
            require(type(total) is int and total >= len(rows))
            truncated = total > (page - 1) * endpoint.size + len(rows)
        else:
            # GitLab installations can omit pagination metadata on large sets.
            truncated = len(rows) == endpoint.size
        complete = not more and not truncated
        commit_page(db, source, project, page, rows, "complete" if complete else "partial")
        if not more:
            return complete
    return False
