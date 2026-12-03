# Repository tasks: the benchmark on real, production-scale code

Ladders are small programs built stage by stage. Repository tasks run the same pipeline (snapshots, schemes,
frozen protocol, records, `cdb report`) on real repositories: each task is a merged pull request with a problem
statement, the commit it was based on, hidden tests that the reference change makes pass, and the repository's
own test suite. They test whether documentation pays off as a compression of a codebase too big to read
(HYPOTHESES.md H1, H1a, H1b, H2) and whether the mechanism is reading less of it (H5, the read fraction).

The first source is **AGENTbench** (`eth-sri/agentbench` on Hugging Face, from "Evaluating AGENTS.md", 2026):
138 tasks from 12 Python repositories, each with a published Docker image holding the repository clone.

```
cdb repotask list [--repo R]            repositories (tasks, dates, size, image, env, validated) or one repo's tasks
cdb repotask show <task id> [--json]    one task: problem statement, base commit, tests, validation
cdb repotask pull <repo> [--rebuild]    pull the image, build the environment image, export every base tree
cdb repotask validate <ids | --repo R> [--jobs 2] [--force]
cdb repotask cleanup                    remove any container this harness left behind (by label)
```

## How it works

```
 HF dataset (pinned revision) ──fetch──▶ ~/.cache/cdbench/repotasks/agentbench@<rev>/tasks.jsonl
                                              │  RepoTask: id, repository, index (1-based, by merge date),
                                              │  image, /testbed, base commit, problem statement,
                                              │  hidden tests, repository suite, keep-passing list
                                              ▼
 tgloaguen/planbenchx86_<repo> ──pull──▶ + setup commands once (network) ──docker commit──▶ cdbench-env/<repo>:<fp>
                                                                                               │
          ┌───────────────────────────── validate (fresh container per run, no network) ◀─────┤
          │  gold patch twice, no patch once → valid? must_keep = expected ∩ base ∩ gold×2    │
          ▼                                                                                    │
 RepoLadder "agentbench:<repo>"  (checkpoint k = task with index k; anchor "base" = its base tree)
          │
          │  frozen protocol: start tree = base tree − developers' agent files (+ the scheme's docs)
          ▼
 ┌─ host ──────────────────────────────┐     ┌─ container cdb-workspace-<episode> ────────────────┐
 │ agent CLI (codex exec …)            │     │ from cdbench-env/<repo>, --network none,             │
 │ cwd <ws>/repo, PATH <ws>/bin:…      │────▶│ --user <host uid:gid>; <ws>/repo bind-mounted at     │
 │ cdb-exec <cmd>  (docker exec …)     │     │ /testbed; in-repo setup output as read-only volumes  │
 └─────────────────────────────────────┘     └──────────────────────────────────────────────────────┘
          │ result snapshot (git store) → code-only patch (no docs, no scheme files, no agent files)
          ▼
 fresh grading container: checkout base, git apply, repository suite, hidden tests → grade block
```

**Loading** (`cdbench/repotasks/agentbench.py`). The parquet file is fetched once at a pinned revision
(`REVISION`) and converted to JSON lines; pyarrow is needed only for that step (`pip install -e .[repotasks]`).
Each repository's tasks get a stable 1-based index ordered by merge date then id; that index is
`key.checkpoint`, and the task id is `key.task_id`. Licence: the dataset card states no licence; the harness is
MIT; each task's content comes from its repository under that repository's licence. Use it for evaluation.

**Environment** (`env.py`). The published images hold only the clone on `python:3.11-slim`; AGENTbench's harness
installs dependencies at the start of every run, with network. We run the setup commands once, from the task
with the latest base date, each in its own `bash -lc` as root (so `source venv/bin/activate` on its own line does
nothing, exactly as in their harness), with PyTorch's CPU wheel index added, then `docker commit`. Two harness
additions, both recorded as steps in `~/.cache/cdbench/repotasks/envs/<repo>.json`:

- `pytest-json-report` is installed if the runners' python lacks it (ansible's setup never installs it, so no
  ansible test could report a result without it);
- if the image's own python cannot import pytest but an environment inside the repository can (ansible: a conda
  env at `/testbed/.ansible-venv`), that environment's `bin` goes first on `PATH` in every container, including
  login shells (`/etc/profile.d`).

**Validation** (`validate.py`). Every task is checked in this environment before it is used: the reference patch
is applied in two fresh containers and the hidden tests must pass both times; with no patch they must fail; the
repository suite runs each time. Rejected, with the reason recorded: patch does not apply, hidden tests cannot run
(no results file), flaky (the two reference runs disagree), reference fails, already passing without a change,
nothing to keep passing. `must_keep` is the set of tests the source lists as passing after the change that also
pass at the base commit and in both reference runs here; the tests dropped from the source's list are counted by
reason (`absent_here`, `fail_at_base_here`, ...). Results are cached per (environment image id, task digest).
Untracked directories the setup left in the repository are marked ignored before the `git clean` between runs.

**Workspace** (`workspace.py`). The agent runs on the host (the CLIs are logged in there) and edits a host
directory. One long-lived container per episode holds the dependencies: the workspace is bind-mounted at the
repository path, the container runs as the host uid:gid (nothing root-owned lands in the workspace), with
`--network none`, `HOME=/tmp`, `PYTHONDONTWRITEBYTECODE=1` and pytest's cache provider off. `cdb-exec`, a wrapper
in `<ws_root>/bin` (outside the repository, so never in a snapshot or a diff), runs a command in the container in
the same relative directory; one argument is run as a shell line. The container is removed on every exit path
(`try/finally`); if the harness is killed, its `sleep` ends after the episode's cap and `--rm` removes it, and
`cdb repotask cleanup` removes stragglers. Setup output inside the repository (ansible's `.ansible-venv` and
`miniconda`) would be hidden by the bind mount, so each such directory is copied once into a named volume and
mounted read-only at its old path; Docker needs an empty mount-point directory in the workspace, which the harness
creates as the host user and which snapshots ignore (git stores no empty directories). A container that dies
mid-episode, or any workspace file not owned by the host user, makes the episode a `harness_error`.

The prompt's environment section for repository tasks (replacing the ladder one):

> The project's dependencies are installed in a container, not on this machine. Run tests, Python and anything
> else that needs them with `cdb-exec` … The container has no network access. Reading and editing files works
> directly on this machine. Your change will be checked by tests you cannot see, and the project's existing tests
> must keep passing.

**Grading** (`grading.py`). The diff from the start snapshot to the result snapshot, restricted to code: `.md`,
`.mdx`, `.rst`, top-level `docs/` and `doc/`, the scheme's doc files and developers' agent files are left out
(listed in `grade.ungraded_files`). It is applied in a fresh container from the environment image at the base
commit (`git apply --binary`); then the repository suite and the hidden tests run. `solved` = every hidden test
passes; `regressions` = `must_keep` tests that do not pass after the change (a missing test counts as not
passing); `clean` = solved with no regressions. A patch that does not apply or a results file that never appears
is a `harness_error`, never a pass or a fail. A change with no code in it is not run: its results are the
validated base results. Grades are cached per (environment, task, patch) in `runs/<exp>/grades/`.

**Schemes and the frozen protocol.** Repository tasks run only under the frozen protocol. Every arm starts from
the task's base tree with the developers' agent context files removed (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`
anywhere; `.cursorrules`, `.windsurfrules`, `.cursor/`, `.claude/`, `.codex/`, `.github/copilot-instructions.md`,
`.github/instructions/`), except:

| arm | start tree | docs |
|---|---|---|
| `none` | base − agent files | README, docs/ and other prose as the developers left them |
| `dev` | base, agent files kept | the developers' agent files injected like `notes` (none in the repo: same as `none`) |
| `notes`, `minimal`, `map-json`, `adr` | base − agent files + the scribe's docs | one scribe per (repository, scheme) at the reference commit |
| `repomap` | base − agent files + REPOMAP.md | generated at each task's base (free, never stale) |
| `thin` | base − agent files − every `.md`/`.mdx`/`.rst` − `docs/`, `doc/` | none at all |

Writer schemes run one scribe at the reference commit (`[repotasks] reference`, default the base of the
earliest chosen task) and its docs are laid over every task's base, as the stale-reader overlay already does for
ladders. `context.stale_by_commits` and `context.stale_by_days` record how far each task's base is from the
commit the docs describe (0 for the reference task). The scribe has its own wall-clock cap
(`[repotasks] scribe_timeout_s`), since it reads a whole repository.

`repomap` keeps its 4000-token budget on large trees by dropping detail and then files: on ansible's 1,794
Python files it degrades to a bare list of about 400 file names ("1393 more files not shown"). The record says
so: `context.doc_truncated` lists `map` when a doc file was cut and `injection` when the injected text was.

**Read fraction** (`cdbench/reads.py`, H5). `effort.bytes_read` counts the bytes of the start tree's own source
files (source extension, not documentation, not vendored or generated) that the transcript shows the agent
reading, each line once however often it was read; `effort.source_bytes` is the total; `effort.read_fraction`
their ratio. Counted: Read tool calls (with offset/limit), `cat`/`nl`/`less`/`more`/`bat`, `head`/`tail -n`,
`sed -n 'A,Bp'` (also several ranges), `cat f | sed -n …`/`head`/`tail`, the same through `cdb-exec` and inside
Codex's `bash -lc` wrapper. Not counted: `grep`/`rg` output (a search shows matching lines, not the file),
`awk`, Python or scripts that print files, globbed or variable paths, paths relative to a `cd`. So it is a lower
bound for agents that read through scripts and close to exact for agents that use the commands above.
`repo.loc_before` and `source_bytes` are computed once per start snapshot and cached in `runs/<exp>/sizes/`.

**Analysis.** `read_fraction` and `files_read` are analysis signals (`READ_SIGNALS`). The report's section 6,
"Repository size", has one row per (repository, scheme): its size, probe effort with the scheme over `none`
(paired by seed within each task, with interval and number of pairs), median read fraction and files read, and
staleness; and two charts, `size_saving.png` and `size_read_fraction.png`. With fewer than three repositories it
states that no trend in size can be read.

## Measured so far (2026-12-03)

| Repository | Lines (own code, latest base) | Code files | Tasks | Valid | Image pulled | Env image (own layers) | Setup volumes |
|---|---|---|---|---|---|---|---|
| huggingface_smolagents | 24,506 | 73 | 16 | SMOL_VALID | 0.62 GB | 2.45 GB | 24 MB (`venv`) |
| ansible_ansible | 220,052 | 2,030 | 11 | 9 | 0.85 GB | 1.89 GB | 1.74 GB (`.ansible-venv`, `miniconda`) |

The two invalid ansible tasks (85695, 85709) have an older repository runner that calls `ansible-test units`,
which looks for its own Python 3.11 with pytest and does not find one in the environment. These tasks are
rejected; the repository suite could not run in any of the three runs.

Four real episodes (`codex-luna-host`, seed 0, task 1 of smolagents and task 4 of ansible):

| Repository, arm | Status | Solved | Regressions | Effort | Input (cached) / output tokens | Wall | Read fraction | Source files read | `cdb-exec` calls |
|---|---|---|---|---|---|---|---|---|---|
| smolagents, none | completed | yes | 0 of 829 | 36,149 | 99.5 k (77 k) / 1.2 k | 62 s | 0.55% | 2 | 2 (pytest) |
| smolagents, dev | completed | yes | 0 of 829 | 25,569 | 117 k (109 k) / 1.4 k | 53 s | 0.65% | 2 | 1 (pytest + import check) |
| ansible, none | completed | yes | 0 of 943 | 42,113 | 218 k (205 k) / 1.6 k | 52 s | 0.19% | 3 | 2 (pytest) |
| ansible, repomap | completed | no | 0 of 943 | 66,126 | 270 k (236 k) / 1.7 k | 57 s | 0.27% | 4 | 0 |

In every episode Codex ran its shell commands through the user's login shell (`/usr/bin/zsh -lc`), found
`cdb-exec` on PATH, and ran the tests in the container. The one exception was the ansible repomap probe, which
never ran a test, and then failed the hidden test. It read with `rg` and `sed -n 'A,Bp'` only, which is why the
read fraction counts exact line ranges. The repomap given to the ansible probe was the truncated file list
(`context.doc_truncated = ["map"]`, 4,061 injected tokens). One task and one seed per cell says nothing about
the schemes. These episodes show only that the pipeline works end to end.

## Adding a source (SWE-bench Pro, ...)

Implement the `TaskSource` protocol in `cdbench/repotasks/__init__.py` (`name`, `revision`, `fetch()`,
`tasks()`) returning `RepoTask`s, add it to `SOURCES` and `get_source`, and keep these contracts:

- `index` is stable and 1-based within a repository, ordered by date;
- `hidden` and `regression` are `TestSpec`s: files to write, commands to run in the repository directory, and
  a results file holding `{test id: bool}` (write a small runner if the source reports differently);
- `keep_passing` is the source's list of tests expected to pass after the change;
- `image` and `repo_path` locate the code at `base_commit` (`git checkout` must reach it);
- `setup_commands` install the dependencies (or are empty if the image already has them).

Everything after that (environment, validation, workspace, grading, protocol, analysis) is source-agnostic.

## Limits and differences from AGENTbench

- One environment per repository, built from the latest task's setup, instead of setup on every run; tasks whose
  code needs something else fail validation rather than run wrongly. CPU PyTorch wheels.
- Our grading counts a test missing from the run as a regression; AGENTbench counted it as passing. We grade as
  root in a fresh container; the agent's container runs as the host user.
- A setup that installs into the repository is visible to the agent only through the read-only volumes above; a
  setup that writes elsewhere inside tracked directories (an `.egg-info` beside the sources) is hidden from the
  agent's container by the bind mount but present when grading. No such case affected the two repositories used.
- The agent cannot install packages (no network, read-only setup volumes).
- The agent runs on the host and can reach Docker and the cache. Two integrity flags cover this (both exclude
  the episode): `benchmark_path_in_transcript` now includes the cache directory (dataset with reference
  patches, validation logs), and `direct_container_access` is set when a shell command runs `docker`/`podman`
  itself rather than through `cdb-exec` (the environment image's git history runs past the task's base commit,
  so it holds the reference change). The workspace container shows the agent's own `.git`, not the image's.
- AGENTbench removed the whole `.github` directory; we remove only agent-facing files in it.
- The read fraction is a transcript-based approximation (above).
- The loop adapter (open models) still runs its tools on the host; it does not use the container's
  dependencies. Running it on repository tasks would need its shell tool to go through `cdb-exec`
  (`EpisodeContext.container` is passed to adapters for this; the loop adapter does not use it yet).
- Validation is slow on big suites (smolagents: about 12 minutes per task for three runs of ~900 tests).
