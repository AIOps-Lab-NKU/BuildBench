# Build-Bench competition evaluation

This directory publishes the key implementation used to evaluate submitted
Build-Bench repair agents: source preparation, controlled agent execution,
platform-generated patches, clean-source replay, offline builds, package
verification, and result aggregation.

The Python modules were collected from the deployed formal worker and its
controlled-model runtime on **6 December 2026**. `build_case/` comes from the
frozen validator image used by that worker. `backend/llvm_artifacts.py` is the
LLVM-aware inspector used for the later artifact review. The new
`evaluation_tools.py` exposes existing patch and artifact functions and extracts
the published final scoring rule into a standalone command.

The website's older `../backend/` remains separate. Run the commands below
**from this directory**, so Python imports the evaluator rather than the
website backend. Historical words such as `proposal` and case-set identifiers
containing `150` or `300` remain in the deployed source; the loaded case registry
and per-case resource settings determine the actual run, not those identifiers.

## Evaluation workflow and code

| Step | Implementation | What determines the result |
| --- | --- | --- |
| Load the frozen submission and case registry | [`formal_worker_main.py`](backend/formal_worker_main.py), [`formal_runtime.py`](backend/formal_runtime.py) | Explicit archive, image, case, environment and protocol bindings; no automatic retries |
| Prepare the source workspace | [`formal_source.py`](backend/formal_source.py), [`formal_source_tool.py`](backend/formal_source_tool.py), [`source_projection.py`](backend/source_projection.py) | Reconstruct Debian source, preserve its packaging context, expose the failure log and read-only dependencies |
| Run the agent | [`formal_model.py`](backend/formal_model.py), [`formal_model_process.py`](backend/formal_model_process.py), [`bb_gateway/`](bb_gateway/) | The agent edits its working copy; supplier credentials stay on the host; formal target-build feedback is disabled |
| Extract the repair | [`canonical_patch.py`](backend/canonical_patch.py), [`evaluation_runner.py`](backend/evaluation_runner.py) | Compare original and final files, preserve supported mode changes, and reject edits outside the allowed source view; an agent's own success claim is insufficient |
| Reconstruct and replay | [`formal_source.py`](backend/formal_source.py), [`build_case/patching.py`](build_case/patching.py), [`build_case/workspace.py`](build_case/workspace.py) | Apply the saved patch to a clean copy and reconstruct the source package |
| Build offline on the target architecture | [`runtime_validator.py`](backend/runtime_validator.py), [`single_host_validator.py`](backend/single_host_validator.py), [`build_case/cli.py`](build_case/cli.py), [`build_case/runner.py`](build_case/runner.py) | Frozen dependencies and environment, target-architecture execution, exit status, build completion and expected artifacts |
| Check package identity and machine code | [`development_validation_artifacts.py`](backend/development_validation_artifacts.py), [`formal_artifacts.py`](backend/formal_artifacts.py) | Package name, version and architecture, plus ELF headers and objects inside static archives; filename matching alone is insufficient |
| Review LLVM-bearing artifacts | [`llvm_artifacts.py`](backend/llvm_artifacts.py) | Inspect LLVM target triples and data layout using LLVM 18; this is an explicit review path, not a silent fallback |
| Classify and aggregate | [`build_case/statuses.py`](build_case/statuses.py), [`evaluation_models.py`](backend/evaluation_models.py), [`evaluation_tools.py`](evaluation_tools.py) | Successful repairs receive difficulty points; unresolved platform faults require review; equal scores share a rank |

`formal_runtime.py` connects these stages. In particular, it instantiates
`FormalCaseRunner` with `build_attempt_limit=0` and uses the controlled-model
executor without passing a target-build socket to the agent. Some shared
runner/gateway modules also support development feedback; their presence does
not enable it in formal evaluation.

## Protocol settings

The final benchmark contains **200 cases**: 74 easy, 111 medium and 15 hard.
Successful repairs receive **1, 3 and 5 points**, respectively, for a maximum of
**482 points**. Rank is `1 + number of teams with a strictly greater score`.
Time and token use support efficiency analysis and do not break ties.

The formal agent profile is one CPU, 1 GiB memory and a 1,200-second execution
limit. General Internet access and the Docker socket are unavailable inside the
agent container. The independent validator uses four CPUs and a baseline
12 GiB memory allocation; memory-related reviews also used 24 GiB. Normal
development/formal build windows and subsequent timeout reviews had different
limits: the normal four-hour window was extended to twelve hours for the final
timeout review. Each run must be interpreted using its saved configuration.
Dataclass defaults in reusable modules are not a substitute for those per-case
settings.

The source supports several historical model policies. The formal
`formal-observe-only-v1` path records actual model use without turning a zero-call
repair into an automatic failure. Its repair verdict still comes from patch and
build verification. No new model call is needed to review an existing patch or
inspect already-produced packages.

Platform recovery follows two paths: rerun the same frozen agent only when a
confirmed platform fault prevented a valid agent run, or rebuild the already
saved patch when the validator failed. Each team-case pair contributes one
adjudicated result. A retry is not a search for a more favorable agent output.

## Local checks

Use Python **3.11 or newer**. Run the full test suite on Linux with libarchive.
The offline patch/scoring commands use the standard
library. The database adapter supports SQLite without extra Python packages;
the optional PostgreSQL deployment requires `psycopg` and `psycopg_pool`.

```bash
cd evaluation
python -m evaluation_tools --help
python -m unittest discover -s backend/tests -q
```

The tests use temporary or synthetic source/package fixtures and mocked
agent/model/container boundaries. They do not submit paid model requests or run
competitor agents. Linux-specific checks require Linux and the tools below;
tests with unavailable source-packaging tools are skipped explicitly.

For actual source preparation and artifact inspection, use Linux with
`dpkg-source`, `dpkg-deb`, GNU patch, `libarchive`, and the packaging/build tools
needed by the case. LLVM-aware review additionally requires **libLLVM 18**.
Formal container execution also requires Docker, the accepted AppArmor and
seccomp configuration, frozen images/dependencies, and QEMU/binfmt when the
host and target architectures differ. Keep host credentials outside the source
tree. The controlled-model credential helper uses the current user's config
directory instead of the production service account's absolute path.

## Extract a patch

For two **already-prepared** worktrees containing `input/`:

```bash
python -m evaluation_tools patch \
  --original /path/to/original \
  --modified /path/to/modified \
  --output /path/to/repair.diff
```

For normalized Debian source views, add `--normalized` to permit unchanged
source symlinks, as in the deployed source adapter. The command uses the real
canonical patch function. Full Debian source reconstruction and projection
remain in `DVSourceAdapter`; this command takes its prepared file views rather
than unpacking a `.dsc` itself.

## Replay a patch and verify saved artifacts

The validator's CLI is run **inside an appropriately prepared, network-disabled
validator container** with a case mounted at `/case`, a saved patch at
`/repair.diff`, and a writable result directory:

```bash
python -m build_case --input /case --output /result/output --patch /repair.diff
```

Its manifest selects the recipe, backend, architecture, dependency directories,
patch policy and expected package outputs. The host-side `SandboxValidator`
controls container resources and writes a separate boundary receipt.
`FrozenEnvironmentValidator` then performs the package acceptance checks.

To inspect saved outputs without another agent or build invocation:

```bash
python -m evaluation_tools verify-artifacts \
  --baseline /path/to/frozen-case \
  --output /path/to/result/output \
  --result /path/to/result/output/build-result.json \
  --boundary /path/to/result/output.boundary.json
```

Use `--llvm-review` only for the explicit LLVM-aware review path. The inspector
requires the real saved build diagnostics, source identity and host boundary
receipt in addition to the packages; it does not infer a successful build from
the presence of a `.deb` file.

## Aggregate finalized results

The scoring command accepts a JSON array of normalized team reports:

```json
[
  {
    "team_name": "Example team",
    "cases": [
      {"case_id": "example-001", "difficulty": "easy", "status": "succeeded"},
      {"case_id": "example-002", "difficulty": "hard", "status": "failed"}
    ]
  }
]
```

The two records above illustrate the input format, not competition data. A real
final report must supply all 200 cases for every team with matching case IDs and
difficulty labels. Normalize report-specific failure labels to the terminal
statuses in `evaluation_models.py`; `infrastructure_error` must be adjudicated
before a final score is computed.

```bash
python -m evaluation_tools score --reports finalized-reports.json
```

The output gives repaired counts, pass rate, difficulty-weighted score, maximum
score and shared rank. `--expected-cases` supports other explicitly chosen case
sets, including small offline unit fixtures; the competition default is 200.

## Release contents

This release provides evaluator source and regression tests. It excludes
production credentials/configuration, account databases, private team agents
and logs, hidden case materials, and the production images themselves. Running
the complete historical evaluation therefore additionally requires the
organizer's frozen materials and environment acceptance records. Participant
downloads and public development instructions remain available through the
[competition website](https://aiops-lab-nku.github.io/BuildBench/).

Upstream package source retains its original licensing. This code release does
not assign a new license to the benchmark's underlying software packages.
