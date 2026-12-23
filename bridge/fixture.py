"""Loopback HTTP fixture with independent, synthetic provider contracts."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from queue import Queue
from socketserver import ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any

from .client import Endpoint, sync
from .model import Problem, require
from .store import database, report

GH = "/repos/sample/bench/actions/runs?per_page=1&page="
GL = "/api/v4/projects/7/pipelines?per_page=1&page="
FIRST = {
    "id": 42,
    "repository": {"id": 7},
    "run_attempt": 1,
    "status": "completed",
    "conclusion": "failure",
    "created_at": "2026-03-01T10:00:00Z",
    "updated_at": "2026-03-01T10:01:00Z",
}
RETRY = {
    **FIRST,
    "run_attempt": 2,
    "conclusion": "success",
    "updated_at": "2026-03-01T10:03:00Z",
}
CANCEL = {
    **FIRST,
    "id": 43,
    "conclusion": "cancelled",
    "created_at": "2026-03-01T11:00:00Z",
    "updated_at": "2026-03-01T11:05:00Z",
}
PIPELINE = {
    "id": 42,
    "project_id": 7,
    "status": "failed",
    "created_at": "2026-03-01T10:00:00.000+01:00",
    "updated_at": "2026-03-01T10:10:00.000+01:00",
}


@dataclass
class Reply:
    """One expected request and its response, including optional malformed bytes."""

    path: str
    body: Any
    headers: dict[str, str] = field(default_factory=dict)
    code: int = 200


class Fixture:
    """Queue scripted replies and count requests without recording request data."""

    def __init__(self) -> None:
        """Bind only the IPv4 loopback on a system-selected port."""
        self.queue: Queue[Reply] = Queue()
        self.requests = 0
        self.invalid = False
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self.connection.settimeout(3)
                fixture.requests += 1
                if fixture.queue.empty() or any(
                    key in self.headers for key in ("Authorization", "PRIVATE-TOKEN", "Cookie")
                ):
                    fixture.invalid = True
                    self.send_error(400)
                    return
                reply = fixture.queue.get_nowait()
                if self.path != reply.path:
                    fixture.invalid = True
                    self.send_error(404)
                    return
                raw = (
                    reply.body
                    if isinstance(reply.body, bytes)
                    else json.dumps(reply.body).encode()
                )
                self.send_response(reply.code)
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]

    def add(self, *replies: Reply) -> None:
        """Enqueue replies in strict request order."""
        for reply in replies:
            self.queue.put(reply)


@contextmanager
def serve() -> Iterator[Fixture]:
    """Run an isolated server and release its socket even after a failed test."""
    fixture = Fixture()
    with fixture.server:
        worker = Thread(target=fixture.server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            yield fixture
        finally:
            fixture.server.shutdown()
            worker.join()
    require(not fixture.invalid and fixture.queue.empty(), "Fixture contract mismatch")


def _scenario(root: Path, drill: bool, events: list[str]) -> dict[str, Any]:
    with serve() as f:
        github = Endpoint("github", 7, "sample/bench", f.port, 1)
        gitlab = Endpoint("gitlab", 7, fixture_port=f.port, size=2)
        f.add(Reply(GH + "1", {"total_count": 1, "workflow_runs": [FIRST]}))
        with database(root) as db:
            require(sync(db, github))
        link = f'<http://127.0.0.1:{f.port}{GH}2>; rel="next"'
        one = Reply(GH + "1", {"total_count": 2, "workflow_runs": [CANCEL]}, {"Link": link})
        two = Reply(GH + "2", {"total_count": 2, "workflow_runs": [RETRY]})
        lab = Reply("/api/v4/projects/7/pipelines?per_page=2&page=1", [PIPELINE])
        if drill:
            f.add(one)
            with database(root) as db:
                require(not sync(db, github, limit=1))
                previous = report(db, True)
                events.append(f"Stopped after page 1 with {previous['attempts']} attempts.")
            f.add(one, Reply(GH + "2", b'{"total_count":2,"workflow_runs":[{"id":42,'))
            with database(root) as db:
                require(report(db, True) == previous)
                try:
                    sync(db, github)
                except Problem as exc:
                    require(str(exc) == "Malformed page or response headers")
                else:
                    raise Problem("Expected interrupted response")
                require(previous == report(db, True))
                events.append(
                    "Replayed page 1. Truncated page 2 left records and checkpoint unchanged."
                )
        f.add(one, two, lab)
        with database(root) as db:
            require(sync(db, github) and sync(db, gitlab))
            snapshot = report(db, True)
            if drill:
                f.add(one, two, lab)
                require(sync(db, github) and sync(db, gitlab))
                require(report(db, True) == snapshot)
                events.append("Restarted and replayed both projects. No duplicate attempts.")
            return snapshot


def demo() -> tuple[list[str], dict[str, Any]]:
    """Compare interrupted and clean imports, then remove both databases."""
    events: list[str] = []
    with TemporaryDirectory(prefix="bridge demo ") as directory:
        root = Path(directory)
        recovered = _scenario(root / "interrupted", True, events)
        require(recovered == _scenario(root / "fresh", False, events), "Recovery mismatch")
        events.append("Report and records match an uninterrupted import.")
        return events, recovered
