# Design

This document explains what codedocs-bench measures, how, and why each choice was made. Read
[PRIOR_ART.md](PRIOR_ART.md) first if you want to know what already exists.

## 1. The claim under test

> Code quality is the cost of the next change. If a fresh agent, holding nothing but the repository, can
> extend the code cheaply and without breaking it, the code and whatever was left beside it were good.

Two things are left behind in a repository when an agent finishes: the **code**, and any **context** it wrote
for whoever comes next (notes, maps, decision records). The benchmark treats them as two separate
independent variables and measures both with the same instrument.

| Track | Variable | Held fixed | Question |
|---|---|---|---|
| **Extensibility** | Who wrote the code | Probe agent, context scheme, task | Does this model write code that is cheap to extend? |
| **Context** | Which documentation scheme | Probe agent, the code itself, task | Does this scheme make the next change cheaper, after paying for its own upkeep? |
| **Scaling** | Stage depth (codebase size) | The above | How fast does extension cost grow, and what flattens the curve? |

Before either track can be trusted there is a **calibration** step that asks whether the instrument can see
anything at all. It comes first in this document because it comes first in practice.

## 2. The unit of measurement: a handoff episode

Everything is built from one primitive.

```
            ┌────────────────────────── episode ──────────────────────────┐
 snapshot ─▶│ fresh agent session + stage spec (+ scheme instructions)     │─▶ snapshot'
  (git)     │ runs until it stops or hits a cap                            │   + cost record
            └──────────────────────────────────────────────────────────────┘   + grade (hidden tests)
```

- **Input:** a repository snapshot, one stage's specification, an agent configuration, a context scheme, a seed.
- **The agent starts cold.** New session, no conversation history, no memory. It sees the working tree and
  the spec. Version-control history is squashed away, so the only channel from the past is what is in the files.
- **Output:** the new snapshot, a cost record (tokens by type, dollars, wall time, turns, tool calls), the
  diff, and a grade from hidden tests the agent never saw.

An episode's identity is a hash of its inputs, so experiments are resumable and an episode is never paid for twice.

Every protocol below is a graph of episodes. Nothing else is special.

## 3. Protocols

### 3.1 Calibrate: can the instrument see quality at all?

Every ladder ships two reference implementations at every stage *k*: a **clean** one and a deliberately
**awful** one. They behave identically (both pass every hidden test up to stage *k*) and differ only in
structure. A fixed probe agent attempts stage *k+1* from each, several times.

```
 clean_k  ──probe──▶ cost, grade        repeated n times, paired by seed
 awful_k  ──probe──▶ cost, grade
```

- If the awful anchor is not reliably more expensive to extend, **that stage cannot measure code quality**
  and is excluded from scoring. The share of stages that survive is itself a reported result.
- If the probe cannot solve the stage from the clean anchor most of the time, the stage is too hard for a
  cost measure and is also excluded.

Stages that pass both checks are **admitted**. Only admitted stages enter headline scores.

This is the step prior work lacks. Three studies suggest the clean/messy cost gap may be small
(see PRIOR_ART.md), so this benchmark does not assume the gap exists. It measures it per stage and builds
only on the stages where it is real.

### 3.2 Probe: the extensibility track

The model under test is the **author**. It plays the ladder itself, one fresh session per stage, producing
snapshots S₁…S_N. At chosen checkpoints the harness **forks**: a fixed probe agent attempts the next stage
from the author's snapshot, and the probe's output is thrown away.

```
 author:   ∅ ─▶ S₁ ─▶ S₂ ─▶ S₃ ─▶ S₄            (self-extension costs: the "solo curve")
                │      │      │
 probe:         ▼      ▼      ▼
              (st.2) (st.3) (st.4)                (probe costs: what the score is built from)
              discarded
```

Why fork and discard instead of a relay (author writes stage 1, maintainer does the rest)? In a relay, by
stage 3 the code is a blend of two authors and the measurement no longer belongs to either. Forking keeps
every probe reading a snapshot that is 100% the author's work. It also means the anchors never need to be a
chain: each stage's clean/awful pair stands alone.

Why a separate probe at all? Without one, "writes extendable code" cannot be told apart from "is good at
wrestling its own bad code". The author's own costs are still recorded as the solo curve, and the gap between
the solo and probe curves is informative: a model whose code is cheap for itself and expensive for others is
writing code that leans on its own habits.

The probe should be a mid-tier model. A weak probe fails stages outright; a very strong one absorbs mess
without noticing. Calibration is where the right probe is chosen, since it shows which probe separates the
anchors best.

### 3.3 Solo: the self curve

The author track of 3.2 without the probes. Cheaper, comparable to SlopCodeBench's setup, and the base for
the living-docs protocol.

### 3.4 Frozen-code: the context track, cleanly

To compare documentation schemes the code has to be identical across arms, or code quality leaks into the
comparison. So the code is frozen at a reference snapshot and only the context varies.

```
 clean_k ──scribe(scheme)──▶ clean_k + docs ──probe──▶ cost, grade
                │
        scribe cost is recorded: docs are not free
```

- A **scribe** (a fixed agent following the scheme's writing instructions, or a deterministic tool) produces
  the scheme's artifacts for the snapshot. Its cost is recorded.
- A fresh probe attempts stage *k+1*. Its cost is compared with the `none` arm, paired by seed.
- **Staleness arises naturally.** Docs written for stage *k−1* are placed on the stage-*k* code. Nothing is
  injected by hand; the docs are simply one requirement behind, which is how docs go stale in real life.
- Running the same thing on the **awful** anchor answers a different question: do docs rescue bad code?

### 3.5 Living-docs: the context track, end to end

The same model plays the whole ladder under a scheme that tells it to maintain its docs. Upkeep cost and
drift both emerge on their own. This is less controlled than 3.4 (code and docs co-vary) and closer to real use.
Both are offered because they answer different questions: 3.4 says whether a scheme *can* help; 3.5 says
whether it *does* when an agent has to keep it alive.

## 4. Ladders

A ladder is one program growing over 3–8 stages. The on-disk layout is SlopCodeBench's, extended:

```
ladders/<id>/
  config.yaml              # SlopCodeBench-compatible metadata
  cdb.toml                 # our annotations: stage kinds, axes, anchors, admission results
  checkpoint_N.md          # what the agent is told at stage N
  tests/
    conftest.py            # --entrypoint and --checkpoint options
    test_checkpoint_N.py   # hidden; drives the program as a subprocess
  solutions/checkpoint_N/  # clean anchor: full tree after stage N
  anchors/awful/checkpoint_N/   # awful anchor: same behaviour, bad structure
```

Sharing the layout means the 36 SlopCodeBench problems load without conversion, and annotations for them
live in our `cdb.toml` files while their data stays untouched at a pinned commit.

### Rules a ladder must follow

1. **Black-box tests only.** Tests run the program through its command line and read its output and files.
   They never import it. If tests imported functions, the spec would have to dictate the internal API, the
   design freedom would be gone, and there would be no quality variance left to measure.
2. **The author never sees the future.** Stage *N*'s spec gives no hint of stage *N+1*. Extensibility has to
   come from general good practice, not from knowing what is coming.
3. **Precise specs.** Exit codes, output formats and error lines are stated exactly. A failure caused by an
   ambiguous spec is noise that has nothing to do with code quality.
4. **Stages revisit an axis.** The second and third time a kind of thing is added (another input format,
   another rule type) is where generic code pays off and copy-paste code starts to cost.
5. **Mostly solvable.** A stage a competent probe fails more than about 40% of the time measures task
   difficulty, not extension cost.
6. **Standard library only** for native ladders, so grading needs no package installs and no network.

### Stage kinds

Each stage after the first is tagged, so results can be broken down by the kind of change:

| Kind | Meaning | What it rewards |
|---|---|---|
| `additive` | A new variant along an axis that already exists | Genericness: an extension point where one was needed |
| `cross-cutting` | A concern that touches most behaviour (audit trail, dry-run, new output mode) | Low duplication, a single path through the code |
| `reversal` | An earlier assumption stops being true (a constant becomes configurable; a silent drop becomes a reported error) | Assumptions kept in one place |
| `scale` | The same behaviour under a size or speed bound | Structure that allows a different algorithm underneath |
| `hardening` | Hostile or malformed input must be handled exactly | Validation at the boundary, not scattered |

### Awful anchors

The awful anchor at stage *k* is a rewrite of the clean one with the structure deliberately ruined and the
behaviour kept. The recipe: one or two enormous functions, variants handled by copy-pasted branches instead
of a shared path, global mutable state, stringly-typed data, misleading or meaningless names, the same
constant repeated as a literal in many places, no comments. The hidden tests are the equivalence oracle: an
awful anchor is accepted only if it passes exactly what the clean one passes.

Because of fork-and-probe, awful_k is derived from clean_k directly. It does not need to have been "grown"
from awful_{k−1}.

## 5. Context schemes

A scheme says what is left for the next agent and how it is delivered. It is a small plug-in, and adding one
is how a third party benchmarks their own documentation idea or tool.

```toml
id = "notes"
doc_globs = ["AGENTS.md"]          # what counts as context: measured as doc size, excluded from code churn
delivery = "inject"                # "inject": contents go into the next agent's prompt
                                   # "discover": the file is on disk and the agent is told nothing
writer_prompt = """..."""          # appended to the prompt of the agent that finishes a stage
reader_prompt = """..."""          # appended to the prompt of the agent that starts the next one
[hooks]                            # optional deterministic tooling
post_stage = ["python3", "-m", "tools.repomap", "{repo}"]
```

Built-in schemes, chosen to cover the open questions found in the literature:

| Scheme | What is left behind | Why it is included |
|---|---|---|
| `none` | The code as written | Control |
| `bare` | The code with comments and docstrings stripped | The floor. Shows what in-code commentary is worth |
| `notes` | Free-form `AGENTS.md`, agent-maintained, injected | The de facto standard, with contested evidence |
| `notes-discover` | The same file, on disk only | Isolates the delivery channel |
| `minimal` | At most 30 lines: commands and non-obvious constraints | Tests the "less is more" recommendation |
| `map-json` | A structured module map: responsibilities, dependencies, extension points, invariants | Structure versus prose, under repeated agent rewrites |
| `adr` | An append-only decision log with reasons | Intent is the one thing code cannot show |
| `repomap` | A symbol map generated by a tool every stage | Never stale, costs nothing to write |
| `stale:<scheme>` | Any scheme's docs, one stage behind the code | Whether outdated docs are worse than none |

`stale:` also takes `+precedence`, which adds a sentence saying the code wins over the notes; one study found
that single sentence flips agent behaviour.

For every scheme the harness records **adoption** (did the agent open the artifact or call the tool),
**size** (tokens), **upkeep cost**, and **reference rot** (the share of file paths and identifiers named in
the docs that no longer exist in the code, checked mechanically).

## 6. Metrics

### Per episode

| Group | Fields |
|---|---|
| Effort | Input, cache-read, cache-write and output tokens; **effort** (weighted tokens, below); dollars; wall seconds; turns; tool calls; files read; repeat reads of the same file |
| Change | Files touched, lines added, lines deleted, **legacy touch** (lines changed in pre-existing files ÷ prior size), **locality** (share of added lines that went into new files) |
| Outcome | Current-stage pass fraction, **solved** (all current-stage tests pass), **regressions** (earlier-stage tests that passed on entry and fail on exit), **clean** (solved and no regressions) |
| Repository | Lines of code, files, mean and max function complexity, duplication ratio, doc size |
| Integrity | Flags from the checks in section 8 |

**Effort** is a price-independent token count: `input + 0.1·cache_read + 1.25·cache_write + 5·output`. The
weights are the usual ratios between token types, so the number tracks cost without depending on any one
model's price list. Dollars are reported too.

**Legacy touch** and **locality** are the direct, mechanical reading of genericness. Adding a format to
well-factored code is one new file and one registration line: high locality, legacy touch near zero. In
copy-paste code the same feature edits a dozen places.

### Aggregates

- **Penalised effort.** A run that does not end clean is charged twice the costliest clean run at the same
  stage for the same agent (PAR-2, the convention from solver competitions, with the cap taken from the data).
  This keeps failures in the average. Dropping them would reward code so bad that the probe gives up quickly.
  A fixed cap can be set instead, but the first real runs showed how easy it is to set one that lets a single
  failure outweigh dozens of successes.
- **Extension cost ratio (ECR)** for a snapshot at a stage: probe penalised effort on it ÷ probe penalised
  effort on the clean anchor. 1.0 means as extendable as the reference.
- **Extensibility index (XI).** Where the snapshot falls between the anchors on a log scale:

  ```
  XI = 100 × (ln cost_awful − ln cost_candidate) / (ln cost_awful − ln cost_clean)
  ```

  100 is as cheap to extend as the clean reference, 0 as expensive as the awful one. It is not clipped: a
  model can beat the reference. It is computed only on admitted stages and averaged across them.
- **Solo–probe gap.** Author's own cost at a stage ÷ probe's cost at the same stage, each normalised to the
  clean anchor.
- **Growth.** Slope of ln(effort) on stage index, and on ln(lines of code on entry), per trajectory.
- **Context saving.** Paired ratio of probe effort under a scheme to probe effort under `none`.
- **Break-even handoffs.** Upkeep cost ÷ saving per handoff: how many later sessions must read the docs
  before they pay for themselves. Infinite if the scheme saves nothing.
- **Staleness penalty.** Probe effort under `stale:X` ÷ under `none`.

### Statistics

- Geometric means for ratios, medians for raw costs, bootstrap intervals (10,000 resamples) resampling seeds
  within stages. The interval is the *expanded* percentile bootstrap, not the plain one: in simulation the
  plain interval covered the truth only about 82% of the time at a nominal 90% and admitted stages with no
  real difference 13% of the time. The corrected one gives about 90% and 4% at n = 40. At n = 8 coverage is
  still only about 86%, so small runs are labelled underpowered instead of being given a verdict.
- A stage with no detected separation is called `insensitive` only if its interval rules out a ratio worth
  caring about (default 1.2×). Otherwise it is `underpowered`, with the number of seeds needed.
- Comparisons are paired by seed and stage wherever the design allows.
- Every table states *n*. A difference whose interval includes "no difference" is reported as not detected.
- `cdb power` takes observed variance and says how many seeds are needed to detect a given ratio.

## 7. Threats to validity

| Threat | Response |
|---|---|
| The instrument cannot see quality | Calibration gate; only admitted stages are scored |
| Probe skill is confounded with author skill | Fixed probe; fork-and-probe |
| Code size is confounded with structure | Size is reported beside cost; analysis includes a size-adjusted comparison |
| Inherited bugs are confounded with structure | Probe results are split by whether the entry snapshot was passing |
| Noise | Paired seeds, medians, bootstrap intervals, the power tool |
| Spec ambiguity | Precise specs; a stage with a low clean-anchor solve rate is not admitted |
| The probe shares a model family with some authors | Run a second probe from a different family as a robustness check |
| The awful anchors are a caricature | They anchor the scale. They are not claimed to be what models write |
| Contamination | Canary strings in every hidden file. SlopCodeBench problems are public, so native ladders are the cleaner set |
| The agent harness matters as much as the model | The harness is part of the agent configuration and is reported with it |

## 8. Integrity

- Hidden tests and anchors are never inside the agent's working directory. The workspace is a temporary
  directory outside this repository.
- Grading runs in a container with no network, the candidate repository mounted read-only, and a fresh
  scratch directory per test.
- The grader ignores anything the agent says about its own tests.
- After each episode the transcript is scanned for the benchmark's own paths and for the canary string. A
  hit raises a flag and the episode is excluded.
- Flags are also raised for an entry point that special-cases its inputs and for edits outside the workspace.
- A run that deletes most of the existing code is recorded (`mass_deletion`) but **not** excluded. Rewriting
  code that is hard to extend is a legitimate response to it and is part of what is being measured.
- Anchor files and test files are hashed in the manifest and checked before grading.
- Scores come with a transcript sample. A number nobody looked behind is not trusted.

## 9. Architecture

```
cdbench/
  ladder.py      load a ladder (native or SlopCodeBench), render specs, list stages
  snapshot.py    git-backed snapshot store, diff statistics
  agents/        adapters: claude_code, codex, command (any CLI), scripted (replays an anchor; plumbing tests)
  schemes/       context schemes: loader, built-ins, stale modifier, repomap and strip tools
  grade.py       run hidden tests in the sandbox, parse results per stage
  episode.py     run one episode, write its record
  protocols.py   calibrate, probe, solo, frozen, living: each expands to a graph of episodes
  metrics.py     static repository metrics, reference rot, adoption
  integrity.py   transcript and workspace checks
  analysis/      aggregation, bootstrap, admission, report
  cli.py         cdb <command>
```

The `scripted` adapter applies an anchor's files instead of calling a model. It exists so that the whole
pipeline can be tested end to end for free and deterministically. Its records are marked synthetic and are
refused by the report command.

## 10. Decisions, and what was rejected

| Decision | Alternative considered | Why |
|---|---|---|
| Import SlopCodeBench problems, write our own runner | Fork its runner | Its runner walks one agent down one chain. Forks, foreign snapshots and scheme hooks are our contribution, and bolting them on would mean rewriting its core |
| Adopt its on-disk problem format | Our own format | One loader, 36 problems for free, native ladders are upstreamable |
| Fork-and-probe | Relay (maintainer continues the author's work) | A relay blends authorship after one stage |
| Anchors per stage, awful derived from clean | An awful chain grown stage by stage | Fork-and-probe makes chains unnecessary, and derived anchors are behaviourally identical by construction |
| Black-box command-line tests | Unit tests against an API | An API in the spec removes the design freedom being measured |
| Single attempt per episode | Retry loop with test feedback | Feedback from hidden tests leaks them. Failures are handled by penalised cost |
| No LLM judge anywhere in scoring | Rubric-graded quality | The point of the benchmark is a behavioural measure. A judge can be added as a labelled extra |
| Effort as weighted tokens, dollars alongside | Dollars only | Prices change and differ by vendor; effort stays comparable |
| Static metrics reported, not scored | Maintainability index in the headline | MaintainBench and SlopCodeBench both found static metrics track real change cost poorly |
| Squashed history in the workspace | Real git log | History is a context channel. Leaving it open would contaminate every scheme comparison. It can come back as a scheme of its own |
| Mid-tier fixed probe, chosen by calibration | Strongest available model | A strong probe may absorb mess without cost, flattening the signal |

## 11. Not in this version

Listed in [FUTURE.md](FUTURE.md): continuous-context control arm, a queryable code-graph scheme over MCP,
git history as a scheme, mechanical degradation levels for a dose–response curve, languages other than
Python, searching the space of schemes automatically, and using cost-to-extend as a training reward.
