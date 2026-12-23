import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.client import Endpoint, sync
from bridge.fixture import FIRST, GH, GL, PIPELINE, RETRY, Reply, demo, serve
from bridge.model import Problem, parse_page
from bridge.store import begin, commit_page, database, report


class Recovery(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="replay test "))
        self.root = Path(directory) / "state"
        self.db = self.enterContext(database(self.root))

    def test_interruption_matches_clean_import(self):
        with patch.dict(
            os.environ, {"BRIDGE_GITHUB_TOKEN": "unused", "BRIDGE_GITLAB_TOKEN": "unused"}
        ):
            events, result = demo()
        self.assertEqual(len(events), 4)
        self.assertEqual(result["attempts"], 4)
        self.assertEqual(result["logical_runs"], 3)
        self.assertEqual(result["outcomes"], {"success": 1, "failure": 1, "canceled": 1})
        self.assertEqual(result["success_fraction"], "1/2")
        self.assertEqual(
            [
                (r["source"], r["run_id"], r["attempt"], r["conclusion"])
                for r in result["records"]
            ],
            [
                ("github@fixture", 42, 1, "failure"),
                ("github@fixture", 42, 2, "success"),
                ("github@fixture", 43, 1, "canceled"),
                ("gitlab@fixture", 42, 0, "failure"),
            ],
        )
        self.assertEqual(result["records"][-1]["created"], "2026-03-01T09:00:00.000000+00:00")
        self.assertEqual([s["coverage"] for s in result["sources"]], ["complete", "complete"])

    def test_checkpoint_error_rolls_back_page(self):
        begin(self.db, "github", 7)
        self.db.execute("""CREATE TRIGGER stop BEFORE UPDATE ON progress
         BEGIN SELECT RAISE(ABORT, 'control'); END""")
        rows = parse_page("github", 7, {"workflow_runs": [FIRST, RETRY]}, 2)
        with self.assertRaises(sqlite3.IntegrityError):
            commit_page(self.db, "github", 7, 1, rows, "complete")
        self.assertEqual(report(self.db)["attempts"], 0)
        self.assertEqual(report(self.db)["sources"][0]["page"], 0)

    def test_invalid_second_row_rejects_entire_page(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=2)
            for bad in [
                {"id": True},
                {"project_id": 9},
                {"updated_at": "bad"},
                {"id": 2**63},
                {"status": []},
            ]:
                f.add(
                    Reply(
                        "/api/v4/projects/7/pipelines?per_page=2&page=1",
                        [PIPELINE, PIPELINE | bad],
                    )
                )
                with self.assertRaises(Problem):
                    sync(self.db, endpoint)
                result = report(self.db)
                self.assertEqual(result["attempts"], 0)
                self.assertEqual(result["sources"][0]["page"], 0)
                self.assertEqual(result["sources"][0]["coverage"], "partial")

    def test_stale_equal_then_newer_gitlab_retry(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=2)
            for minute, state, expected in [
                (15, "failed", "failure"),
                (10, "running", "failure"),
                (15, "pending", "failure"),
                (16, "running", "pending"),
                (16, "success", "success"),
            ]:
                row = PIPELINE | {"updated_at": f"2026-03-01T09:{minute}:00Z", "status": state}
                f.add(Reply("/api/v4/projects/7/pipelines?per_page=2&page=1", [row]))
                self.assertTrue(sync(self.db, endpoint))
                self.assertEqual(report(self.db)["outcomes"], {expected: 1})
                self.assertEqual(report(self.db)["attempts"], 1)

    def test_no_invented_history(self):
        with serve() as f:
            f.add(Reply(GH + "1", {"total_count": 1, "workflow_runs": [RETRY]}))
            self.assertTrue(sync(self.db, Endpoint("github", 7, "sample/bench", f.port, 1)))
            self.assertEqual(report(self.db)["attempts"], 1)
            self.assertEqual(report(self.db, True)["records"][0]["attempt"], 2)

    def test_unresolved_outcomes_stay_visible(self):
        states = ["manual", "scheduled", "future", "skipped", "canceled"]
        rows = parse_page(
            "gitlab", 7, [PIPELINE | {"id": i, "status": s} for i, s in enumerate(states, 1)], 5
        )
        begin(self.db, "gitlab", 7)
        commit_page(self.db, "gitlab", 7, 1, rows, "complete")
        result = report(self.db)
        self.assertEqual(result["logical_runs"], 5)
        self.assertIsNone(result["success_fraction"])
        self.assertEqual(
            result["outcomes"],
            dict.fromkeys(["manual", "pending", "unknown", "skipped", "canceled"], 1),
        )

    def test_reconcile_insert_before_checkpoint(self):
        with serve() as f:
            endpoint = Endpoint("gitlab", 7, fixture_port=f.port, size=1)
            f.add(Reply(GL + "1", [PIPELINE], {"X-Next-Page": "2"}))
            self.assertFalse(sync(self.db, endpoint, limit=1))
            self.assertEqual(report(self.db)["sources"][0]["page"], 1)
            f.add(
                Reply(GL + "1", [PIPELINE | {"id": 43}], {"X-Next-Page": "2"}),
                Reply(GL + "2", [PIPELINE], {"X-Next-Page": "3"}),
                Reply(GL + "3", []),
            )
            self.assertTrue(sync(self.db, endpoint))
            self.assertEqual(report(self.db)["attempts"], 2)

    def test_missing_continuation_is_partial(self):
        with serve() as f:
            f.add(
                Reply(GH + "1", {"total_count": 1001, "workflow_runs": [FIRST]}),
                Reply(GL + "1", [PIPELINE]),
            )
            self.assertFalse(sync(self.db, Endpoint("github", 7, "sample/bench", f.port, 1)))
            self.assertFalse(sync(self.db, Endpoint("gitlab", 7, fixture_port=f.port, size=1)))
            self.assertEqual(
                [s["coverage"] for s in report(self.db)["sources"]], ["partial", "partial"]
            )

    def test_private_permissions_and_concurrency(self):
        self.assertEqual((self.root / "runs.sqlite").stat().st_mode & 0o077, 0)
        self.assertEqual(self.root.stat().st_mode & 0o077, 0)
        with self.assertRaises(BlockingIOError), database(self.root):
            self.fail("Second session was admitted")

    def test_reject_symlink_and_public_directory(self):
        link = self.root / "link"
        link.symlink_to(self.root)
        with self.assertRaises(Problem), database(link):
            self.fail("Opened linked database")
        public = self.root / "public"
        public.mkdir()
        public.chmod(0o755)
        with self.assertRaises(Problem), database(public):
            self.fail("Opened exposed database")
