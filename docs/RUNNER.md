# The runner (`cdb`)

How to run codedocs-bench, and the places where the runner's output goes beyond
[RECORD_SCHEMA.md](RECORD_SCHEMA.md). Design rationale is in [DESIGN.md](../DESIGN.md).

## Setup

```sh
uv venv .venv && uv pip install -e '.[dev]'     # runtime dependency: pyyaml only
.venv/bin/cdb grader build                       # Docker image cdbench-grader:py3.13 from sandbox/
.venv/bin/cdb scb fetch                          # optional: SlopCodeBench problems into vendor/ (gitignored)
.venv/bin/python -m pytest                       # no model calls
```

## Commands

| Command | What it does |
|---|---|
| `cdb ladder list` | Ladders on the search path (`$CDB_LADDER_PATH`, `ladders/`, `vendor/scb-problems/`), with a `needs_deps` flag |
| `cdb ladder show <id> [--spec K]` | Stages, kinds, axes; `--spec K` prints checkpoint K's spec exactly as an agent sees it |
| `cdb ladder validate <id>` | Structural checks on `cdb.toml`, canaries and tests, then `scripts/validate_ladder.py` |
| `cdb scb fetch` | Clone scb-problems at the pinned commit into `vendor/scb-problems` |
| `cdb agents` / `cdb schemes` | Configured agents (`configs/agents.toml`) and context schemes |
| `cdb run exp.toml` | Run an experiment. `--dry-run` prints the graph and counts; `--jobs N`; `--sandbox local`; `--agent-override <id>`; `--retry-errors`; `--keep-workspaces` |
| `cdb status <exp>` | Records by status and role, solved/clean/excluded counts, cost, schema problems, harness errors |
| `cdb episode show <id-prefix>` | One record, its parent and side files |
| `cdb grader build` | Build the grader image |

`cdb run` is resumable: an episode whose `record.json` exists is skipped, and stopping (Ctrl-C or SIGTERM)
kills running agents and leaves no record for them. `--agent-override` swaps in one agent for every
agent in the plan and writes to `runs/<name>@<agent>`, so smoke runs never mix with real ones.

## Experiment files

Commented examples live in `experiments/`, one per protocol, plus `smoke-mini.toml` (scripted, free).
Common fields: `name`, `protocol`, `ladders` (ids, or paths relative to the repo root), `seeds` or
`n_seeds`, `sandbox`, `scheme_paths`, `agents_file`, `[caps]` (`max_turns`, `timeout_s`, `max_cost_usd`,
`effort_cap`). Protocol tables:

| Protocol | Table fields | Graph |
|---|---|---|
| `calibrate` | `probes`, `anchors`, `stages`, `scheme` | probe at stage s from anchor[s-1], per probe x anchor x seed |
| `solo` | `authors`, `scheme` | one author chain per author x seed |
| `probe` | `authors`, `probe`, `probe_at`, `probe_seeds`, `scheme` | author chains, plus probes at k+1 forked from author episode k (output discarded) |
| `frozen` | `scribe`, `probe`, `schemes`, `anchors`, `stages`, `scribe_seed` | scribe on anchor[s-1] per scheme, probe at s from its output; `none`/`bare` have no scribe; `stale:X` reads code from anchor[s-1] and docs from X's scribe at s-2 |
| `living` | `authors`, `schemes` | author chains under a scheme that reads and maintains its docs |

`stale:` schemes are accepted only in `frozen`. A ladder flagged `needs_deps` (anchors import non-stdlib
modules, or its tests need packages the grader image lacks) is refused with the reasons listed.

## Agents

`configs/agents.toml` maps an id to an adapter and settings. Adapters:

- `claude_code`: `claude -p` with the invocation documented in `cdbench/agents/claude_code.py`. Prompt on
  stdin, wall-clock timeout enforced by killing the process group. Verified against a real stream.
- `codex`: **experimental, never run.** Implemented from the documented `codex exec --json` events. Cost is
  computed from `configs/prices.toml`, which has no entry for the codex model (cost_source `none` until added).
- `command`: any CLI via a shell template; see the docstring in `cdbench/agents/command.py` for the
  placeholders and the optional usage file.
- `scripted`: applies an anchor tree instead of calling a model (`mode = apply | previous | nothing | wipe`).
  Its records are `synthetic: true`.
- `noop` (internal): the "scribe" for schemes written only by a hook (`repomap`).

## Schemes

TOML files in `cdbench/schemes/builtin/`; the format is documented in `cdbench/schemes/__init__.py`.
The reader side (stale-docs overlay, `transform` hook, injection) applies to authors and probes; the writer
side (writer prompt, `post_stage` hook, `[validate]` check) applies to authors and scribes.

## Run store additions beyond RECORD_SCHEMA v1

Everything in RECORD_SCHEMA.md is written exactly as specified. These fields are **added**:

| Field | Why |
|---|---|
| `start_snapshot` | The tree the agent actually started from. It differs from `key.parent.snapshot` under `bare` (stripped) and `stale:` (docs swapped). `change`, `grade.entry` and `repo.loc_before` are measured against it, so stripping comments does not show up as the agent's churn |
| `key.parent.docs_from` | Only on `stale:` readers: `{episode_id, snapshot}` the docs were taken from. Absent otherwise, so other keys (and ids) match the schema exactly |
| `key.agent.adapter = "noop"` | Hook-only scribes (repomap) run no agent |
| `context.reference_rot_entry` | Rot of the docs the agent was given, against the code it was given (what a stale reader faced). `reference_rot` stays as specified: the result snapshot |
| `context.dead_refs` | Up to 20 dead references, so a rot number can be checked by eye |
| `context.doc_valid`, `context.doc_problems` | The scheme's mechanical check of what the writer left (`map-json` schema, `minimal` 30-line limit, `adr` append-only); `null` when the scheme has none or the role does not write |
| `integrity.evidence` | What triggered each flag |
| `environment.sandbox`, `scheme_sha`, `prompt_sha256`, `workspace` | Grader used; hash of the resolved scheme and of the exact prompt (so edits to a scheme mid-experiment are detectable; `cdb status` warns); workspace path with `--keep-workspaces` |

In a `harness_error` record, blocks the harness could not compute are `null` (for example `grade` when the
grader failed); `cdb status` lists these. Extra side files: `junit.entry.xml` (entry grade),
`agent.stderr`, `harness_error.txt` (traceback when the harness crashed). Extra run files:
`manifest.json` (sha256 of every ladder file at the first run; a later run refuses if the ladder changed),
`progress.json` (node name -> episode id), `grades/` (grade cache keyed by snapshot, checkpoint,
test-set digest and sandbox).

## Definitions the analysis can rely on

- Line counts in `repo` are non-blank lines of source files. `change` line counts are `git diff --numstat`
  lines of source files (blank lines included), excluding the scheme's doc globs and the ladder's workspace
  assets (`files/`). Renames count as a delete plus an add.
- `regressions` counts tests that passed in the entry grade and fail in the exit grade. For authors and
  probes the entry grade covers checkpoints 1..K-1 (graded as checkpoint K-1); for scribes it covers 1..K.
- Skipped tests are left out of every count.
- Integrity flags (`cdbench/integrity.py` docstring) exclude the episode. Writes to the system temp
  directory and `/dev` are treated as scratch, not as touching outside the workspace.

## Known limits

- **Ambient Claude Code environment.** With `--safe-mode` the `claude -p` init event still listed the
  user's skills (20) and plugins (11) on the machine this was built on. `environment.ambient_fingerprint`
  records exactly which, so runs from different setups can be told apart, but the runner does not strip
  them. A clean configuration directory would also remove the subscription login.
- The local sandbox gives no isolation beyond `python -S`. Use Docker for anything that is scored.
- SlopCodeBench problems with test or solution dependencies (27 of 36) are flagged `needs_deps` and cannot
  run until the grader image grows per-ladder dependencies.
