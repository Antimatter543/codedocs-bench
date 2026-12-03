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
| `cdb agents` / `cdb schemes` | Configured agents (`configs/agents.toml`) with their spending tier, and context schemes |
| `cdb run exp.toml` | Run an experiment. `--dry-run` prints the graph, counts and episodes per agent and tier; `--jobs N`; `--sandbox local`; `--agent-override <id>`; `--allow-frontier`; `--retry-errors`; `--keep-workspaces` |
| `cdb status <exp>` | Records by status and role, solved/clean/excluded counts, cost, schema problems, harness errors |
| `cdb episode show <id-prefix>` | One record, its parent and side files |
| `cdb grader build` | Build the grader image |
| `cdb repotask list / show / pull / validate / cleanup` | Real-repository tasks (AGENTbench): list repositories and tasks, pull an image and build its environment, validate tasks (reference passes twice, no change fails). See docs/REPOTASKS.md |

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

Repository task sets (`ladders = ["agentbench:<repository>"]`) run only under `frozen`, with an optional
`[repotasks]` table: `max_tasks` (first N validated tasks), `tasks` (ids or indices), `reference`
(`"earliest"` or a task: where writer schemes' single scribe runs), `scribe_timeout_s` (the scribe's own
wall-clock cap). Every chosen task must be validated first (`cdb repotask validate`). Arms: any scheme, plus
`dev` (the developers' own agent files kept and injected) and `thin` (all prose removed); in every other arm
the developers' `AGENTS.md`/`CLAUDE.md` and similar files are removed. `stale:` schemes are refused there (the
single scribe already makes later tasks stale; see `context.stale_by_commits`). Example:
`experiments/repo-frozen-pilot.toml`.

`stale:` schemes are accepted only in `frozen`. A ladder flagged `needs_deps` (anchors import non-stdlib
modules, or its tests need packages the grader image lacks) is refused with the reasons listed.

## Agents

`configs/agents.toml` maps an id to an adapter, a spending tier and settings. Adapters:

- `loop`: the reference agent loop over any OpenAI-compatible `/chat/completions` endpoint (Ollama,
  vLLM, llama.cpp, OpenRouter, Groq, Together...). **Tested only against a scripted fake server; it has never
  talked to a real endpoint.** See [The loop adapter](#the-loop-adapter).
- `claude_code`: `claude -p` with the invocation documented in `cdbench/agents/claude_code.py`. Prompt on
  stdin, wall-clock timeout enforced by killing the process group. Verified against a real stream.
- `codex`: `codex exec --json`. The event parser was checked against a real run (codex-cli 0.172.0,
  gpt-6-luna) and has had little use beyond that. Three things to know:
  - It runs with a fresh `CODEX_HOME` so your own `~/.codex/AGENTS.md` and settings stay out of the run. That
    home is created under `~/.cache/cdbench`, because Codex will not install its helper binaries under `/tmp`
    and every file edit fails without them.
  - Codex's `workspace-write` sandbox cannot write on hosts that restrict unprivileged user namespaces
    (Ubuntu 24.04 by default). The adapter reports that as an `agent_error` saying all edits failed. The
    `codex-*-host` agents set `sandbox = "danger-full-access"`, which runs the model's commands on the host
    with no sandbox; use them only because the runner's workspaces are throwaway directories.
  - `turns` is the number of completed items (messages, commands, edits), since Codex reports a whole run as
    one turn. Dollars are computed from `configs/prices.toml`.
- `command`: any CLI via a shell template; see the docstring in `cdbench/agents/command.py` for the
  placeholders and the optional usage file.
- `scripted`: applies an anchor tree instead of calling a model (`mode = apply | previous | nothing | wipe`).
  Its records are `synthetic: true`.
- `noop` (internal): the "scribe" for schemes written only by a hook (`repomap`).

### Spending tiers and the frontier guard

Every agent has `tier = "synthetic" | "open" | "cheap" | "standard" | "frontier"`: `cc-haiku` cheap,
`cc-sonnet` standard, `cc-opus`, `cc-fable` and `codex-default` frontier, the `loop-*` templates open,
scripted agents synthetic. The tier is a label for spending, not part of the episode key, so changing it
never changes an episode id.

`cdb run` refuses an experiment that would run any episode with a frontier-tier agent unless
`--allow-frontier` is passed. The error names each such agent and how many planned episodes it would run,
and nothing is written. **A missing or unknown tier counts as frontier** (fail closed): a new agent table
without `tier`, or a typo such as `tier = "chaep"`, is refused until it is labelled. `--agent-override` is
applied before the check, so overriding every agent with a cheaper one lifts the refusal. `--dry-run`
never needs the flag; it prints episodes per agent with the tier, and says whether the real run would
need `--allow-frontier`. `execute()` enforces the same guard for programmatic callers
(`allow_frontier=False` by default). The plan summary in `experiment.json` has a `spend` block
(`{agent: {tier, episodes}}`).

The example experiments use `cc-haiku` or a `loop-*` agent as probe and scribe (`smoke-mini` keeps the
free scripted agent), and the first lines of each file say which agents it spends on. `probe.toml` has
frontier authors (`cc-opus`, `cc-fable`) and needs `--allow-frontier`.

### The loop adapter

`cdbench/agents/loop.py` is a small tool-calling loop that we version ourselves (`LOOP_VERSION`), so the
instrument does not drift when a vendor updates its CLI, and anyone with an open model can run the
benchmark. Standard library only (`urllib`); no new dependencies.

```toml
[agents.loop-ollama]
adapter = "loop"
tier = "open"
model = "qwen3-coder:30b"              # must be a model the endpoint serves
base_url = "http://localhost:11434/v1" # the part before /chat/completions
api_key_env = ""                       # NAME of the env var holding the key; "" for local servers
temperature = 0                        # default 0; the episode seed is sent as `seed`
max_steps = 100                        # requests per episode; caps.max_turns also applies (the lower wins)
request_timeout_s = 600                # one request; a hung server is retried, then the episode fails
command_timeout_s = 120                # one bash call
observation_chars = 12000              # each tool result is cut to this, keeping head and tail
exec = "docker"                        # docker (default) | local
# image = "cdbench-grader:py3.13"      # docker only
# max_retries = 6                      # 429 / 5xx / connection failures; retry_base_s = 1, retry_max_s = 60
[agents.loop-ollama.extra_body]        # optional: merged into every request body
max_tokens = 4096
```

`extra_body` may not set `model`, `messages`, `tools`, `tool_choice`, `stream`, `seed` or `temperature`.
`effort`, if set, is sent as `reasoning_effort`. Options are validated when the agents file is loaded.

**Tools offered to the model:** `bash(command)`, `read_file(path)`, `write_file(path, content)`,
`replace_in_file(path, old, new)` (exact text, must match once), `done(summary)`. Paths are relative to
the repository (absolute paths under `/work`, or under the workspace in local mode, are accepted) and may
not leave it, including through symlinks. Malformed arguments (bad JSON, a missing or mistyped field,
an unknown tool) produce an `error: ...` observation and the loop continues. Double-encoded JSON
arguments and the legacy `function_call` field are accepted.

**What runs where** (`exec = "docker"`):

```
 host: cdb run (one thread per episode)                 container cdb-agent-<id> (one per episode)
 ┌──────────────────────────────────────┐               ┌───────────────────────────────────────┐
 │ LoopAdapter                          │  docker exec  │ image cdbench-grader:py3.13            │
 │  ├─ HTTPS/HTTP ──▶ model endpoint    │ ────────────▶ │ timeout -k 2 <t> bash -c "<command>"   │
 │  │   (API key read from the env      │  bash calls   │ --network none, read-only root,        │
 │  │    here; never enters container)  │               │ tmpfs /tmp, cap-drop ALL, 256 pids,    │
 │  ├─ read_file / write_file /         │               │ 1 GiB, --user <host uid:gid>           │
 │  │  replace_in_file: on the host,    │               │                                       │
 │  │  inside the workspace only        │               │  /work  (read-write bind mount)        │
 │  └─ workspace /tmp/cdb-ws-*/repo ────┼───────────────┼─▶ same files, owned by the host user   │
 └──────────────────────────────────────┘               └───────────────────────────────────────┘
```

The container is `docker run --rm --init ... sleep <timeout + 2 min>` and receives `docker kill` when the
episode ends, on every path: done, caps, timeout, harness error and Ctrl-C (the runner's abort). If the
harness itself is killed with SIGKILL, the `sleep` ends shortly after the episode's wall-clock cap and
`--rm` removes the container. Each `bash` call runs under coreutils `timeout` inside the container (it
kills the command's process group), with a host-side backstop. Background jobs started by one call may
keep running inside the container until the episode ends. Output is captured with bounded memory (head
and tail kept), then cut to `observation_chars`.

`exec = "local"` runs `bash -c` on the host with cwd = workspace and a minimal environment (PATH, a
private HOME, no API keys); background jobs are killed when the call returns. It gives no isolation and is
recorded as `exec=local` in `environment.harness_version`.

**Stopping and statuses:** `done` → completed. Two replies in a row without a tool call → completed, or
agent_error if the model never called a tool at all (typical of an endpoint that ignores tool
definitions). `max_steps` / `caps.max_turns` requests → budget. `caps.max_cost_usd` exceeded → budget
(only for models with a price entry). A context-length error from the server → budget. Wall clock
`caps.timeout_s` → timeout (time spent waiting on retries counts). The server rejecting tool definitions
(e.g. Ollama's `does not support tools`) → agent_error with the server's message. Other 4xx about the
request → agent_error. Infrastructure failures are **harness errors**, not agent failures, so
`--retry-errors` re-runs them: a missing API key variable, authentication refused (401/403), 404 (wrong
`base_url` or model), an unreachable server or 429/5xx still failing after `max_retries` (capped
exponential backoff; `Retry-After` is honoured), and a container that cannot start.

**Accounting:** per request, `usage.prompt_tokens - prompt_tokens_details.cached_tokens` → input,
`cached_tokens` → cache_read (cache reads are not double-counted), `completion_tokens` → output;
cache_write is 0. Turns = successful requests. Dollars come from `configs/prices.toml` when `model` is
listed (cost_source `computed`), else cost_source `none`. No open-model prices are shipped.

**Record compatibility.** Tool calls are reported in the claude-code naming the metrics and integrity
checks already read: `read_file` → `Read`, `write_file` → `Write`, `replace_in_file` → `Edit`, `bash` →
`Bash` (with `/work` rewritten to the host workspace path, so writes there are not taken as writes
outside it), plus `done`. Calls with bad arguments are counted as `invalid:<tool>`, unknown tools as
`unknown:<name>`, and calls refused for leaving the workspace as `refused:<tool>`: nothing was touched, so
they raise no integrity flag, but they show in `effort.tool_calls_by_name`. `files_read` /
`file_rereads` count `read_file` calls plus, best effort, files named by `cat`, `head`, `tail` and
`sed -n` in bash commands. (The claude-code adapter counts only its `Read` tool calls; this extra source
exists because weak models read files through bash much more often.) `environment.ambient_fingerprint`
is a hash of the loop version, system prompt, tool definitions, base URL, temperature, `extra_body` and
exec mode. `transcript.jsonl` has one event per line: `start`, `request` (a summary: step, message count,
characters), `response` (the assistant message, usage, finish_reason), `tool_use`, `observation`, `nudge`,
`retry`, `error`, `result`. The prompt itself is in `prompt.md`, and the API key never appears.

**Pointing it at a server.** The shipped `loop-*` entries are templates: set `model` to what the
endpoint serves.

- Ollama: `ollama pull <model>`, `ollama serve`, then `cdb run exp.toml --agent-override loop-ollama`.
  Ollama's OpenAI endpoint is `http://localhost:11434/v1`. A model without tool support fails at once
  with agent_error and Ollama's message. Raise Ollama's context length (`OLLAMA_CONTEXT_LENGTH`) for long
  episodes: its default is small, and a silently truncated context looks like a confused model.
- OpenRouter: `export OPENROUTER_API_KEY=...`, set `model` to an OpenRouter model id that supports tools.
  Provider routing can go in `extra_body` (`provider = {...}`).
- vLLM: `vllm serve <model> --enable-auto-tool-choice --tool-call-parser <parser>`. Without those flags
  vLLM rejects or ignores `tools`. Base URL `http://localhost:8000/v1`.
- From inside the container nothing needs the network. The endpoint is called from the host, so
  `localhost` means the host.

**Limits.** Never run against a real endpoint, so real-server quirks (other error formats, tool-call
dialects, usage fields) are only as covered as the fake server's script. No streaming. No prompt caching
control (cached tokens are counted only if the server reports them). The context is never compacted: long
episodes end with budget at the model's context length. The cost cap is enforced only for models in
`configs/prices.toml`. `cd` does not persist between bash calls. In exec=docker the image is the grader's,
so the agent has Python 3.13, pytest and coreutils but no `git` or network installs. The bash-read count
does not follow `cd` and skips globs and variables.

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
| `effort.bytes_read`, `source_bytes`, `read_fraction`, `source_files_read` | How much of the start tree's own source the transcript shows being read (`cdbench/reads.py`); repository tasks add more fields, listed in RECORD_SCHEMA.md |
| `context.reference_rot_entry` | Rot of the docs the agent was given, against the code it was given (what a stale reader faced). `reference_rot` stays as specified: the result snapshot |
| `context.dead_refs` | Up to 20 dead references, so a rot number can be checked by eye |
| `context.doc_valid`, `context.doc_problems` | The scheme's mechanical check of what the writer left (`map-json` schema, `minimal` 30-line limit, `adr` append-only); `null` when the scheme has none or the role does not write |
| `integrity.evidence` | What triggered each flag |
| `environment.sandbox`, `scheme_sha`, `prompt_sha256`, `workspace` | Grader used; hash of the resolved scheme and of the exact prompt (so edits to a scheme mid-experiment are detectable; `cdb status` warns); workspace path with `--keep-workspaces` |
| `effort.tool_calls_by_name` keys `done`, `invalid:*`, `unknown:*`, `refused:*` | Loop adapter only: see [The loop adapter](#the-loop-adapter) |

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
- The `loop` adapter has been tested only against a scripted fake server, never against a real model
  endpoint. Check one transcript by hand before trusting its numbers.
- SlopCodeBench problems with test or solution dependencies (27 of 36) are flagged `needs_deps` and cannot
  run until the grader image grows per-ladder dependencies.
