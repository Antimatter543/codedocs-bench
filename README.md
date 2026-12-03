# codedocs-bench

**Measure code quality by what the next change costs.**

Coding agents pass tests easily. Whether the code they leave behind is any *good* is much harder to see, and
a test suite cannot tell you. This benchmark measures it by behaviour: a fresh agent, holding nothing but the
repository, is asked to extend the code. What that costs in tokens, time, edits and broken tests is the score.

The same instrument answers a second question. When an agent leaves **documentation** for the next one
(notes, a module map, a decision log, a generated symbol map), does the next change get cheaper, once you
have paid for writing the docs? And do out-of-date docs make it worse than none?

```
           author's code + docs                    hidden tests
                    │                                   │
                    ▼                                   ▼
  ┌──────────────────────────────────────┐   ┌──────────────────────┐
  │ fresh agent, new session, no memory  │──▶│ solved? regressions? │
  │ "extend this for the next stage"     │   └──────────────────────┘
  └──────────────────────────────────────┘
                    │
                    ▼
     tokens · dollars · time · tool calls · lines touched
```

> **Status (3 Dec 2026).** The harness, the statistics, two native task ladders and the SlopCodeBench
> import are built and tested. Model runs so far are a small pilot only. See [RESULTS.md](RESULTS.md) for
> exactly what has and has not been measured. No leaderboard is claimed.

## What is different here

Multi-stage coding benchmarks exist; [PRIOR_ART.md](PRIOR_ART.md) covers them, and this project imports the
problems of the closest one (SlopCodeBench) instead of competing with it. Four things are new:

1. **It checks itself first.** Every stage ships a clean and a deliberately awful implementation with
   identical behaviour. If a probe agent does not pay more to extend the awful one, that stage cannot
   measure code quality and is not scored. Earlier studies suggest this gap may be small, so the benchmark
   measures it instead of assuming it.
2. **Fork-and-probe.** The model under test writes the code. A *different, fixed* agent is forked off at
   each checkpoint to attempt the next stage, and its work is discarded. So the cost belongs to the author's
   code, not to the maintainer's skill, and never to a blend of two authors.
3. **Documentation is a pluggable variable.** A context scheme is a small TOML file. The code is frozen at a
   reference snapshot, a scribe writes the scheme's docs, and a fresh probe extends it. Nine schemes are
   built in; adding your own is how you benchmark a documentation idea or tool.
4. **An anchored score.** The extensibility index puts a model's code on a scale where 100 is as cheap to
   extend as the clean reference and 0 is as expensive as the awful one.

## Quick start

Requirements: Python 3.11+, Docker (used for grading; agent-written code only ever runs in a container with
no network), and at least one agent to drive.

```bash
pip install -e ".[dev]"
cdb grader build                 # one small image, built once
cdb scb fetch                    # optional: the 36 SlopCodeBench problems, pinned by commit
cdb ladder list

# Free, no model calls: a scripted agent replays reference solutions through the whole pipeline.
cdb run experiments/smoke-mini.toml
cdb report runs/smoke-mini --allow-synthetic

# A real experiment. Always look at the plan first.
cdb run experiments/pilot-calibrate.toml --dry-run
cdb run experiments/pilot-calibrate.toml --jobs 3
cdb report runs/pilot-calibrate
```

Runs are resumable: an episode that finished is never paid for twice.

### Agents

| Adapter | Drives | Notes |
|---|---|---|
| `claude_code` | Claude Code, headless | Uses your existing login. `cc-haiku`, `cc-sonnet` ship as configs |
| `codex` | OpenAI Codex CLI | Checked against a real run. See the sandbox note in [docs/RUNNER.md](docs/RUNNER.md) |
| `loop` | Any OpenAI-compatible endpoint (Ollama, OpenRouter, vLLM, llama.cpp) | A small built-in agent loop. The model's commands run in a no-network container. Not yet tried on a real endpoint |
| `command` | Anything with a command line | A shell template; this is how you plug in another agent |
| `scripted` | Nothing | Replays an anchor. For testing the pipeline; its records are marked synthetic |

Agents carry a tier. `cdb run` **refuses frontier-tier agents** unless you pass `--allow-frontier`, so an
expensive run cannot start by accident. Routine testing is meant for cheap and open models.

## The experiments

| Protocol | Question | Shape |
|---|---|---|
| `calibrate` | Can this stage see code quality at all? | Probe extends the clean and the awful anchor, paired by seed |
| `probe` | Does this model write extendable code? | Author plays the ladder; a fixed probe is forked at each checkpoint |
| `solo` | How does a model's own cost grow as its codebase grows? | One model, fresh session per stage |
| `frozen` | Does this documentation scheme help? | Scribe documents a frozen snapshot; a probe extends it |
| `living` | Does it still help when the agent must keep the docs alive? | One model plays the ladder while maintaining docs |

Each has a commented example in [`experiments/`](experiments/).

## Ladders

A ladder is one program growing over several checkpoints. Tests are black-box: they run the program's
command line and never import it, so the internal design is entirely the author's choice.

| Ladder | What it is | Checkpoints | Anchors |
|---|---|---|---|
| `tillr` | Checkout pricing engine: promotions, tax models, an explain trace | 5 | clean + awful |
| `stockroom` | Stateful inventory ledger: transaction types, locations, undo and audit, costing methods | 5 | clean + awful |
| SlopCodeBench (imported) | 36 problems, 196 checkpoints; 9 run in the stock grader image | 3–8 | reference only |

Each later checkpoint is tagged by the kind of change it makes (`additive`, `cross-cutting`, `reversal`,
`scale`, `hardening`), so results can be read by change type. To write a ladder see
[docs/LADDER_FORMAT.md](docs/LADDER_FORMAT.md); `cdb ladder validate <id>` checks it.

## Real repositories

The same pipeline runs on production-scale code. A repository task is a merged pull request from a real
project: the commit it was based on, a problem statement, hidden tests that the reference change makes
pass, and the project's own test suite, which must keep passing. The agent edits the repository on the
host and runs the project's tests inside a no-network container through a wrapper command.

| Source | Tasks | Repositories | Checked so far |
|---|---|---|---|
| AGENTbench (from "Evaluating AGENTS.md", arXiv 2602.11988) | 138, Python | 12 | smolagents (24,506 lines): 16 of 16 tasks valid; ansible (220,052 lines): 9 of 11 |

```bash
cdb repotask list                              # repositories, sizes, validation state
cdb repotask pull huggingface_smolagents       # image + one-off dependency install
cdb repotask validate --repo huggingface_smolagents
cdb run experiments/repo-frozen-pilot.toml --dry-run
```

A task is used only after validation: the reference change passes the hidden tests twice, and no change
fails them. Repository tasks run under the `frozen` protocol, with two extra arms: `dev` (the developers'
own `AGENTS.md` or `CLAUDE.md`) and `thin` (all prose documentation removed). Every record carries the
repository's size and the **read fraction**, the share of the code the agent read before its change. See
[docs/REPOTASKS.md](docs/REPOTASKS.md).

## Context schemes

| Scheme | What is left for the next agent |
|---|---|
| `none` | The code as written (control) |
| `bare` | The code with comments and docstrings stripped (the floor) |
| `notes` | A free-form `AGENTS.md`, placed in the next agent's prompt |
| `notes-discover` | The same file, on disk only |
| `minimal` | At most 30 lines: commands and non-obvious constraints |
| `map-json` | A structured module map: responsibilities, dependencies, extension points, invariants |
| `adr` | An append-only decision log with reasons |
| `repomap` | A symbol map regenerated from the code by a tool at every stage |
| `stale:<scheme>` | Any scheme's docs, one stage behind the code |
| `dev` | Repository tasks: the developers' own agent file, kept and placed in the prompt |
| `thin` | Repository tasks: every `.md`/`.rst` file and `docs/` removed |

`cdb schemes` lists them. A scheme is a TOML file with the prompts for the writer and the reader, the paths
that count as docs, and optional tool hooks; point an experiment at your own file to test it.

## What gets measured

Per episode: tokens by type, a price-independent **effort** figure, dollars, wall time, turns, tool calls,
files read and re-read; lines and files changed, how much *existing* code had to be touched, and how much of
the change landed in new files; hidden-test results including regressions; static metrics of the result.

Across episodes, with bootstrap intervals and the number of runs on every figure:

- **Admission** per stage: admitted, insensitive, too hard, or underpowered.
- **Extension cost ratio** and **extensibility index** per author.
- **Growth** of cost with stage and with codebase size.
- **Context saving**, **upkeep**, **break-even handoffs** and **staleness penalty** per scheme.

Failed runs are charged a penalty and kept in every average. A difference whose interval includes "no
difference" is reported as not detected. Definitions: [docs/METRICS.md](docs/METRICS.md).

## Repository map

```
DESIGN.md            what is measured, how, and why each choice was made
PRIOR_ART.md         what exists already, verified, and what it means for this design
RESULTS.md           what has actually been run, and what it showed
HYPOTHESES.md        claims written down before the data that would settle them
FUTURE.md            what was left out, and why
docs/
  LADDER_FORMAT.md   the task format and authoring rules
  RECORD_SCHEMA.md   the run store and the per-episode record
  METRICS.md         formal definition of every metric
  RUNNER.md          the command line, adapters, schemes and known limits
  REPOTASKS.md       real-repository tasks: how they are set up, validated and graded
  ORIGIN.md          the original voice-note brief
cdbench/             the harness (runner, schemes, grading, analysis)
ladders/             native ladders
experiments/         example experiment files, one per protocol
configs/             agents and prices
sandbox/             the grader image
tests/               the harness's own tests; no model calls
```

## Honest limits

- The clean-versus-awful gap has to be shown per stage before the code-quality score means anything.
- The ladders are small (hundreds of lines), and the first pilot found they mostly cannot see code quality
  in token cost ([RESULTS.md](RESULTS.md)). Questions about scale need the repository tasks.
- Repository tasks have no clean and awful anchors, so they test documentation schemes, not the
  code-quality index. Two repositories are validated so far; a trend in size needs at least three.
- Agent runs are noisy. Small experiments are labelled underpowered instead of being given a verdict.
- Hidden tests are hidden from the agent at run time, but they are in this repository. Each file carries a
  canary string so that leakage into training data can be detected.
- With the Claude Code and Codex adapters the agent runs on the host, in a temporary directory outside this
  repository. Only the `loop` adapter runs the model's commands in a container.

## Licence and credits

SlopCodeBench problems are © their authors, Apache-2.0, fetched at a pinned commit and not redistributed
here. The fixed-probe idea is MaintainBench's; clean/messy minimal pairs are from the Sonar study. Full
references are in [PRIOR_ART.md](PRIOR_ART.md).
