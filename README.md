# pipeline-bridge

A failed GitHub Actions run succeeded on retry. Counting every attempt would give a different reliability estimate than counting each run once. In the offline replay, interrupting a two-provider import and repeating it preserved all four observations and produced **one success in two decided runs**.

| Project 7 | Native ID | Observed history | Latest outcome |
| --- | ---: | --- | --- |
| GitHub Actions | 42 | Failed, then succeeded | Success |
| GitHub Actions | 43 | Canceled | Canceled |
| GitLab CI | 42 | Failed | Failure |

## Run the recovery drill

Use CPython 3.12–3.15 with SQLite on macOS or Linux. No packages, credentials or external services are needed. From the repository root run

```sh
python3 -m bridge demo
python3 -m unittest discover -v
```

The demo binds a temporary loopback HTTP server, imports an earlier GitHub observation, then stops after page one of the next pass. It closes the database, reopens it and encounters truncated JSON on page two. After a successful restart and another full replay, it compares every record and checkpoint against a separate uninterrupted import. Both databases are removed automatically.

```text
Report and records match an uninterrupted import.
4 attempts | 3 logical runs | canceled=1 failure=1 success=1
Decided success fraction 1/2
```

Read the [transcript](evidence/replay.txt), [full JSON report](evidence/report.json) or [recovery test](tests/test_recovery.py). These results use synthetic HTTP fixtures. Live API smoke tests are separate and optional.

## How a page becomes a report

```text
GitHub workflow runs ─┐
                      ├─ read-only GET → validate page → SQLite → latest attempts → report
GitLab pipelines ─────┘                                  └─ checkpoint in same transaction
```

A saved page number makes progress inspectable. Resuming at the following offset could miss a run inserted near the top while the importer was down. Each pass revisits page one and merges observations by source instance, project, native ID and attempt. A newer provider timestamp wins. At equal timestamps a finished observation takes precedence over a pending one.

This trades additional reads for safer recovery. Moving pages can still hide changes during a pass. The report covers retained observations, including runs later deleted upstream. It cannot reconstruct attempts no longer present in a list response.

## Operating the importer

See the [provider mapping and operations guide](OPERATIONS.md) for cloud reads, coverage limits, token handling, Docker, the Kubernetes Job and local checks.

- **Partial coverage** — Inspect the source and page in the JSON report. Repeat the sync with a larger page budget if needed.
- **Access denied** — Verify the numeric project ID, current GitHub repository name and read permissions. Redirects are rejected.
- **Busy database** — Wait for the active importer to finish. Use a private local filesystem with advisory locking.
- **Cleanup** — The demo cleans up itself. To discard live history, stop all commands and remove only the dedicated `.bridge` directory in the working directory.

[GitHub Actions, GitLab CI and local security checks](CI.md)
