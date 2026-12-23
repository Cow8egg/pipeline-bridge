"""Command line entry point for the read-only importer."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Never

from .client import Endpoint, sync
from .fixture import demo
from .model import Problem
from .store import database, report


class Parser(argparse.ArgumentParser):
    """Keep accidental argument values out of error output."""

    def error(self, message: str) -> Never:
        """Exit with usage status without echoing invalid input."""
        self.exit(2, "Invalid arguments. Run python3 -m bridge --help\n")


def _arguments() -> argparse.Namespace:
    parser = Parser(
        description="Compare latest observed CI outcomes. Exits 0 complete, 1 failed, "
        "2 usage, 3 partial, 130 interrupted.",
        epilog="Example: python3 -m bridge demo --json",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("demo", "Run the offline recovery drill"),
        ("report", "Inspect .bridge/runs.sqlite"),
        ("sync", "Import a cloud project by HTTPS GET"),
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument(
            "--json", action="store_true", help="Include every observation as JSON"
        )
        if name == "sync":
            command.add_argument(
                "provider",
                choices=["github", "gitlab"],
                help="Reads BRIDGE_GITHUB_TOKEN or BRIDGE_GITLAB_TOKEN if set",
            )
            command.add_argument("project", type=int, help="Stable numeric ID")
            command.add_argument(
                "--repo", default="", help="Required only for GitHub, as owner/name"
            )
            command.add_argument(
                "--pages",
                type=int,
                default=20,
                help="1 to 100 pages of 100 results (default 20)",
            )
    return parser.parse_args()


def main() -> int:
    """Run a local report, fixture demo or explicit cloud import and return exit status."""
    args = _arguments()
    result: dict[str, Any]
    try:
        if args.command == "demo":
            events, result = demo()
            if not args.json:
                print(*events, sep="\n")
        else:
            with database(Path(".bridge")) as db:
                if args.command == "sync":
                    endpoint = Endpoint(args.provider, args.project, args.repo)
                    sync(
                        db,
                        endpoint,
                        os.getenv(f"BRIDGE_{args.provider.upper()}_TOKEN"),
                        args.pages,
                    )
                result = report(db, args.json)
        partial = any(s["coverage"] != "complete" for s in result["sources"])
        if args.json:
            print(json.dumps(result, sort_keys=True, indent=2))
        else:
            outcomes = " ".join(f"{key}={value}" for key, value in result["outcomes"].items())
            print(
                f"{result['attempts']} attempts | {result['logical_runs']} logical runs | "
                f"{outcomes}"
            )
            print(f"Decided success fraction {result['success_fraction'] or 'n/a'}")
            if partial:
                print("PARTIAL coverage. Repeat sync for incomplete sources.")
        return 3 if partial else 0
    except Problem as exc:
        print(str(exc), file=sys.stderr)
    except BlockingIOError:
        print("Database busy. Retry after the other command finishes.", file=sys.stderr)
    except (OSError, sqlite3.Error):
        print(
            "Local I/O failed. Check permissions, free space and loopback access.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
