# Operations

## Provider mapping

| Field | [GitHub workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) | [GitLab pipelines](https://docs.gitlab.com/api/pipelines/) |
| --- | --- | --- |
| HTTPS host | api.github.com | gitlab.com |
| List route | `/repos/{owner}/{repo}/actions/runs` | `/api/v4/projects/{id}/pipelines` |
| Collection | `workflow_runs` | Top-level array |
| Stable project | `repository.id` | `project_id` |
| Logical run | `id` | `id`, independent of GitHub IDs |
| Attempt | `run_attempt` when present | Unversioned. Retrying jobs can update the same pipeline |
| UTC times | `created_at`, `updated_at` | `created_at`, `updated_at` |
| Success | Completed with `success` | `success` |
| Failure | Completed with `failure`, `timed_out` or `startup_failure` | `failed` |
| Canceled | `cancelled` | `canceled` |
| Manual | `action_required` | `manual` |
| Pending | Queued, requested, waiting, pending or in progress | Created, waiting for resource, preparing, scheduled, pending, running or canceling |

The JSON report uses zero for an unversioned observation. Numbered GitHub attempts sort ahead of this sentinel. Observing only attempt two yields one record. The largest observed attempt for each logical run contributes to the outcome counts. Only successes and failures enter the fraction. Canceled, manual, pending, skipped, neutral, stale and unknown outcomes stay visible. A zero denominator yields JSON null. Unknown strings are reduced to the category `unknown`.

## Explicit cloud reads

Only `sync` contacts a provider. Set the appropriate variable using a trusted secret manager for private access. Use `BRIDGE_GITHUB_TOKEN` with repository Actions read permission or `BRIDGE_GITLAB_TOKEN` with project read API access. Anonymous public reads work where allowed. Run from a trusted checkout and keep tracing off. Use the same working directory to combine sources.

```sh
python3 -m bridge sync github "$REPOSITORY_ID" --repo "$OWNER_NAME/$REPOSITORY_NAME"
python3 -m bridge sync gitlab "$PROJECT_ID" --pages 10
python3 -m bridge report --json
```

The operator supplies numeric IDs and, for GitHub, the current owner and repository name. Every returned row must match that ID. An empty response cannot establish project identity. Run `python3 -m bridge sync --help` for options. Exit codes are 0 for complete coverage, 1 for a failed operation, 2 for invalid CLI syntax, 3 for any retained partial source and 130 for keyboard interruption.

### Boundaries and recovery

- Credentials go only to their fixed HTTPS origin. The importer issues GET requests, declines redirects and accepts only consecutive page numbers on the expected route. It validates links before rebuilding the request locally. It ignores proxy and netrc settings. The offline fixture accepts no credentials.
- Each request has a ten-second socket timeout and at most two retries with jitter. Rate-limit responses honor retry delays or reset times. Delays over 60 seconds stop the import for a later manual retry. Authentication failures stop immediately. Both wire and expanded response bodies are limited to 8 MiB.
- Cloud requests use 100 rows per page and a default budget of 20 pages, configurable up to 100. GitHub's 1,000-result filtered search cap is avoided by using the unfiltered endpoint. A shortfall against `total_count` at the end stays partial. A full GitLab page without a continuation stays partial because [pagination headers can be missing](https://docs.gitlab.com/api/rest/). This conservative rule can flag an exact multiple of 100. Provider errors, including offset limits, leave the prior committed records available.
- Each pass marks coverage partial before network I/O. Only a validated page can change the last committed page number. Repeat the same command after interruption. A complete pass means the visible list ended within budget. There is no snapshot guarantee and no purge of previously observed rows.
- The invoking user controls local changes. SQLite stores only the mapped fields and progress in `.bridge/runs.sqlite` with owner-only permissions. No raw payloads, headers, messages or names enter reports. The database is unencrypted. Keep it on a trusted local volume. After an abrupt system kill, discard only confirmed orphaned temporary directories belonging to the drill (prefix `bridge demo `).

## Offline container

The image build needs registry and Alpine package access. Once built, the default command only uses loopback. The image contains the Python package and runs as UID 10001.

```sh
docker build -t pipeline-bridge:demo .
docker run --rm --network none --read-only --tmpfs /tmp:mode=1777,size=32m pipeline-bridge:demo
```

### Kubernetes

Use a disposable local kind cluster. Set `LAB` to that cluster's name and `KUBECONFIG` to its dedicated kubeconfig. Confirm its identity before creating the Job. The Job uses the locally loaded image, requires no service account token, has a 60-second deadline and expires five minutes after completion.

```sh
set -eu
: "${KUBECONFIG:?Select the lab kubeconfig}" "${LAB:?Select the lab cluster}"
test "$(kubectl config current-context)" = "kind-$LAB"
kind load docker-image pipeline-bridge:demo --name "$LAB"
job=$(kubectl --context "kind-$LAB" create -f k8s/job.yaml -o name)
trap 'kubectl --context "kind-$LAB" delete "$job" --ignore-not-found' EXIT
kubectl --context "kind-$LAB" wait --for=condition=complete "$job" --timeout=90s
kubectl --context "kind-$LAB" logs "$job"
```

If the pod reports ErrImageNeverPull, load the local tag into every node of the selected cluster. The Job mounts disposable scratch space only. Use the native CLI for persistent cloud imports.

## Development checks

Use a dedicated virtual environment outside the checkout. The runtime has no third-party dependencies. Development tools are pinned with hashes.

```sh
python3 -m pip install --require-hashes -r requirements-dev.txt
sh check.sh
```

The checks compile all modules, run Black, Flake8, Ruff with docstring checks and strict mypy on the package, exercise the HTTP and recovery suites and compare both demo outputs byte for byte with the evidence.
