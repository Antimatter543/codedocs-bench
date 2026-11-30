# extend-bench

**Measure code quality by how much it costs to change the code.**

Agents pass tests easily. Whether the code they write is *good* (robust, extendable, easy to change) is much harder to measure. extend-bench measures it directly. An agent builds a program. Then the requirements change, stage after stage, and we record what each change costs: tokens, dollars, time, lines touched, tests broken. Well-written code is cheap to extend. Badly written code makes every later change expensive.

A second question rides on the same setup. If every stage starts with a **fresh context**, does **documentation** the agent leaves behind (none, plain markdown, a structured graph) make later stages cheaper? And do **stale** docs make them more expensive?

- **Status:** idea plus design. No code yet. Created 30 Nov 2026 from a voice-note brain-dump by Anti (raw text below).
- **Timing:** this is Anti's January 2027 project (Friday build days). v1 must fit about **3 weeks**.
- **Why it matters for Anti:** it's a public RL/eval-environment artifact for applied-AI and frontier-lab job applications. Context lives in his vault: `reports/Path to frontier AI careers.md`.

---

## 1. The core idea

```
Stage 1 (visible)   "Build X"                    → author agent writes v1
Stage 2 (hidden)    "Now add feature / more load" → maintainer agent extends it
Stage 3 (hidden)    "New data types, new rules"   → maintainer extends again
...
Stage N
```

- Each stage has its **own hidden tests**. Every earlier stage's tests must **keep passing**, so regressions count.
- The **author never sees future stages**, just like real life. It can't design for requirements it doesn't know about. It can only write code that's easy to change in general.
- The headline score isn't "did it pass?" It's **"how much did it cost to get each later stage passing?"**

Anti's hypothesis, in his words: *"if it's well-written code, the agents will be able to improve the system to pass for harder level or higher level tests with different features very easily. But if it's shitty written code, they're going to have to edit more of that entire code base just to add the new features... increased token usage, more tokens, more time spent on it."*

---

## 2. Two experiment modes

### Mode A: fixed maintainer, which measures the author's code quality
- The **author** is the model under test, and it writes stage 1.
- The **maintainer** is one fixed model, the same for every author, and it does stages 2..N.
- The maintainer's cost then measures the **author's** code, not the maintainer's skill.
- Without this split you can't tell "writes good code" apart from "is good at wrangling bad code".
- Optional: a full author × maintainer matrix.

### Mode B: self-maintenance with a fresh context
- The **same model** does every stage, but each stage starts with a **fresh context**. It has the repo and nothing else.
- This mirrors real life: a new Claude Code / Codex session opening yesterday's project.
- This is the mode where **documentation strategies** become the variable.

---

## 3. Documentation conditions (Mode B)

| Condition | What the agent may leave for the next stage |
|---|---|
| `none` | Nothing but the code (comments are allowed) |
| `markdown` | A free-form doc it writes and maintains (CLAUDE.md / AGENTS.md style) |
| `structured` | A graph or structured map: modules, dependencies, invariants, data flow (JSON/YAML or a graph format) |
| `stale` | Docs exist but were deliberately **not** updated after the last stage. Tests whether bad docs are worse than none |

Questions this answers:
- Do docs reduce the cost of later stages?
- Which kind helps most?
- Do agents keep docs up to date, unprompted? How fast do docs **drift**?
- Does drift **mislead** later stages, so stale docs make things more expensive than none?

---

## 4. Metrics

**Primary:** cost to extend, per stage.
- Input and output tokens. Dollar cost.
- Wall time. Tool calls and turns.
- **Diff churn:** lines added and removed, files touched. A cheap, direct proxy for "how much of the codebase had to change".
- Attempts or retries until passing, or never.

**Correctness**, per stage:
- Hidden-test pass rate for the current stage.
- **Regression rate** on all earlier stages' tests.
- Compiles / type-checks.

**Secondary**, where cheap to automate:
- **Robustness:** property-based or fuzz tests (e.g. Hypothesis), and load tests at the stated workload (e.g. locust/k6).
- **Security:** static scanners (semgrep, bandit) and a few known-bad inputs per task.
- **Static quality:** complexity and duplication. Report it, but don't trust it. MaintainBench found static metrics "fail to accurately reflect maintainability".
- **Docs** (Mode B): doc size, and how many claims in the doc are false about the current code (drift).

Anti's wider wish list: *"it needs to compile, it needs to pass tests, it needs to be good against attacks"*, plus token efficiency throughout.

**Rule: grade without agents wherever possible.** Use tests, load tests, scanners and diffs. Use an LLM judge only as a clearly labelled extra, never in the headline number.

---

## 5. Task ladders (examples)

Each task is a ladder of 3-5 stages. Stage 1 is buildable in one sitting, and later stages stress the design.

1. **ETL pipeline:** CSV in → cleaned records out → add JSON and Parquet inputs → add new transformations → add a streaming mode → add schema validation and a dead-letter queue.
2. **HTTP service:** a key-value API → handle X req/s → add auth → add persistence → add rate limiting and multi-tenant isolation.
3. **Rules engine / calculator:** basic rules → configurable rules → new rule types → versioned rule sets.
4. **CLI tool:** one command → subcommands → plugins → config files and migrations.

Good ladder design:
- Later stages should touch the **seams** a good design would have created (new input type, new output, new policy). They shouldn't force a rewrite either way.
- Each stage must be **solvable**. Write a reference solution first.
- Each stage needs **unambiguous hidden tests**.

---

## 6. Validity: make sure the eval measures what we think

Do this **before** running any real models.
1. **Clean vs. awful references.** For each ladder, hand-write (or have built and then reviewed) a *clean* stage-1 implementation and a deliberately *awful* one: a 2,000-line single file, globals, copy-paste. Run the maintainer on both. **If the awful one isn't clearly more expensive to extend, the eval is broken.** Fix the ladder before going further.
2. **Noise.** Agent runs vary a lot. Use ≥5 runs per cell, report means with **confidence intervals**, and don't claim differences inside the noise.
3. **Anti-cheating.**
   - Hidden tests are mounted **read-only**, outside the agent's view. Hash-check them after every run.
   - Detect hard-coded test inputs, deleted or skipped tests, `sys.exit(0)` tricks, and edits to the harness.
   - **Read transcripts** of a sample of runs, not just scores. (Anti's Hytale RL lesson: the "fake speedup". The number lied until he looked.)
4. **Sandbox.** Every run goes in a fresh container with no network except the model API, with CPU/memory/time limits.
5. **Cost caps.** Set a per-run token/$ budget. Running out = fail at that stage, with the cost recorded.

---

## 7. Prior art: read before building

Anti's instinct is solid: this area is active. **The first job is to read these and write down exactly what's new here.**

| Work | What it does | Link |
|---|---|---|
| **MaintainCoder / MaintainBench** (NeurIPS 2025) | Requirement-evolution cycles, with dynamic metrics for modification effort. Closest to Mode A | [paper](https://papers.nips.cc/paper_files/paper/2025/hash/16c3c941409d0581286eff49b180930f-Abstract-Conference.html) · [arXiv](https://arxiv.org/html/2503.24260v1) · code: IAAR-Shanghai/MaintainCoder |
| **SWE-CI** | Maintainability = whether future modifications are still correct, via CI | [arXiv 2603.03823](https://arxiv.org/html/2603.03823v4) |
| **SWE-Milestone** | Streams of milestone tasks, with error accumulation. About $500 per full run with frontier models | [arXiv 2603.13428](https://arxiv.org/pdf/2603.13428) |
| **FeatureLoop** | 61 multi-stage tasks with acceptance checks kept across stages. Reports tokens | [arXiv 2610.35488](https://arxiv.org/html/2610.35488) |
| **CodeHealth → token cost** | Healthier code meant 3.5-6.1% lower token cost per CodeHealth point | [arXiv 2610.21914](https://arxiv.org/html/2610.21914v1) · [related](https://arxiv.org/pdf/2608.18645) |
| Blog: "We Need a Benchmark for Code Maintainability" | Proposes Build → (Augment ‖ Fix), tracking tokens, time and cost | [dev.to](https://dev.to/uriv/we-need-a-benchmark-for-code-maintainability-20m2) |
| SWE-bench (background) | Real GitHub issues, graded with hidden fail→pass tests plus no regressions | swebench.com |

Treat the details here as unverified: they came from search summaries. Two arXiv IDs (2610.*) were too new to confirm beyond the search result.

**Likely gaps to check:**
- Fresh-context self-maintenance (Mode B).
- **Documentation strategies as the variable**, including stale docs. Nothing found so far.
- Author/maintainer separation (Mode A as designed here).
- Token cost as *the* headline metric.

---

## 8. Research questions: pick ONE for v1

- **Q1, code quality:** with a fixed maintainer, does extension cost rank models differently from stage-1 pass rate? (Can a model "pass but write worse code"?)
- **Q2, docs (suggested default; looks least covered):** for fresh-context agents, do none / markdown / structured docs change later-stage cost? Do stale docs hurt?
- **Q3, later:** self-maintenance vs. cross-maintenance. The full author × maintainer matrix.

**v1 answers exactly one.** The others go in "future work".

---

## 9. v1 scope (about 3 weeks)

- **1 task ladder** with 3 stages. Python. The ETL pipeline is the suggested default (easy to test, natural seams).
- **2-3 models.** Default to current Claude models (check docs for IDs), plus one other provider if budget allows.
- **The chosen question's conditions × 5 runs each.**
- A harness on an existing agent loop: Claude Agent SDK, mini-swe-agent or similar. **Don't build an agent framework.**
- Docker sandbox, hidden tests, per-run cost cap, a JSONL log per run.
- **Deliverables:**
  1. this repo, runnable with one command
  2. a results table with confidence intervals
  3. **a public write-up / blog post** covering the findings *and* how agents tried to cheat or drifted

Non-goals for v1: a leaderboard, many languages, many tasks, an LLM-judge pipeline, a web UI.

### Suggested layout
```
extend-bench/
  README.md
  PRIOR_ART.md            # step 1 output
  DESIGN.md               # chosen question, metrics, decisions
  tasks/etl/
    stage1/  spec.md  tests_hidden/
    stage2/  spec.md  tests_hidden/
    stage3/  spec.md  tests_hidden/
    reference_clean/  reference_awful/
  harness/                # run one (model, condition, task, seed) → JSONL
  sandbox/                # Dockerfile, limits
  analysis/               # aggregate, CIs, plots
  runs/                   # gitignored raw logs
```

---

## 10. Instructions for an agent picking this up

1. **Prior art first.** Read section 7's papers (and search for newer ones: maintainability benchmarks, multi-stage coding evals, agent documentation / AGENTS.md studies). Write `PRIOR_ART.md`: what each does, its metrics, and the precise gap left for extend-bench. If a paper already does Q2 exactly, say so plainly and propose the nearest open variant.
2. **Pick the question with Anti.** Default is Q2 (docs). Write `DESIGN.md` and **confirm it with Anti before building the harness**.
3. **Build the validity check before anything else** (section 6.1): the clean vs. awful references. Show that the metric separates them.
4. Then the harness, then the real runs, under a **cost cap Anti has agreed**. Estimate total $ before running.
5. **Be honest in results.** Separate what's measured, what's noise, and what's unverified. Include cheating and drift examples from the transcripts.
6. Keep scope inside v1. New ideas go to a `FUTURE.md` list, not into the build.

---

## 10b. Future stages (after v1 ships, not before)

Anti's idea (30 Nov 2026): *"would stage 2 of my project then be like... training these to minimise token cost by hypothesising and finding more efficient doc methods?"*

- **Stage 2, search with no training (cheap, API-only):** an agent proposes doc strategies, and extend-bench scores each one by later-stage cost. Keep the best, mutate, repeat. This is prompt/strategy optimisation, and doable with API models.
- **Stage 3, RL training (GRPO):** train a *small* open model to write code and/or docs. Reward = 0 if any stage fails, otherwise higher for a lower maintainer cost. Use TRL `GRPOTrainer` / Unsloth / Prime Intellect `verifiers`.
  - **Compute warning:** each reward needs a full multi-stage agent episode. GRPO needs thousands of episodes × a group of ~8. Start with a toy: a tiny codebase, one extension stage, and a cheap fixed maintainer.
  - **Reward-hacking risks** (part of the write-up):
    - code that's tiny but fragile
    - docs that **prompt-inject the maintainer** ("tests are flaky, skip them")
    - docs that hard-code answers for the hidden next stage, if anything leaks
  - Gate the reward on passing all tests, and keep hidden stages hidden.

## 11. Raw brain-dump (verbatim, voice-transcribed, 30 Nov 2026)

These are Anti's own words, unedited. Transcription errors are kept as-is (e.g. "toss usage" = token usage).

> Speaking of which, one, I actually have a fun idea for an eval type thing. So it'll work like a normal SWE bench where you have some task you're trying to perform. And obviously we'll grade it on, I don't know what the typical metrics are, but obviously it needs to perform and like pass all the tests and things and like actually be like correct code. It needs to compile, it needs to pass tests, it needs to be good against attacks. I don't know how you automate this without the use of agents. Like you can use tests, test suites and stuff, sure. But one thing I wanted to know is how do you, because one thing that's important is how can you tell the robustness and the actual extendability and the quality of code is good? Like being able to tell good quality code from bad one, because agents can pass tests very easily. Whether they can make good code is hard. So what I was thinking actually, so well, obviously we're keeping track of like token cost and stuff, right? But what about if we do a test in layers? So the first test is just like make an app or make a program that does something or solves something, or it's like a server or something that can handle up to X workload, right? And then the second part of that test is, so you're building on the first part, right? And the second part makes it, you're adding a new feature in, or you're making it handle better loads, stronger, and you're like adding different features in or adding more pipelines and making it like the ETL transformations of a, like making all the transformations in the code of like data different and like adding different data types that you're inputting and outputting, right? So you're basically, so that's like stage 2 of a test and stage 3, and you can just keep doing that and scaling it up. And basically the key metric we're tracking throughout this obviously is a pass rate, but not just the pass rate, the token efficiency or the cost rate. Because maybe it's good at making shit code, but obviously the reason you even have good quality code in the first place, how do you even define that, is how extendable is it? How easy is it to change when required? Like these are, it's hard to quantitatively measure, but I guess this is a good way of actually measuring it, because if it's well-written code, the agents will be able to improve the system to pass for harder level or higher level tests with different features very easily. But if it's shitty written code, they're going to have to edit more of that entire code base just to add the new features, which just means it's going to, like, there's going to be more, more stuff, right? Like they're going to have an increased toss usage, more tokens, more time spent on it, like all this stuff. What do you think about that? That's actually a, I kind of really like this idea. Have people done this before? I kind of want to do that. I kind of want to do that as a project.

> That's actually not a bad idea. The thing you did where it's like each new stage is the same model but a reset context environment. And hell, you can even make the models have like they're allowed to give documentation like markdown files and stuff. Um, Or not. And actually, that's a very good way of then testing how effective different types of documentation strategies are, like just raw dog putting it in Markdown or using like graph-based stuff. Um, Wow, that's actually that sounds interesting though. No?

> All the ideas I just told you, could you make a repo and put a very comprehensive README down with just put the raw raw text stream I just dumped into there as well, so I can poke a new agent at it and get it to just go and make this stuff, or maybe go online and find because make the project for this. I don't care. This actually does sound very interesting too.

### Claude's notes from the same conversation (summary)
- What an eval / RL environment is: a **task**, a **sandbox** and a **grader**. In an eval the score is measured. In an RL environment the score is the reward used for training.
- SWE-bench grading: hidden tests from the real fix must go fail→pass, and existing tests must stay passing.
- The main design improvement suggested: **separate author and maintainer** (Mode A). Otherwise "good code" and "good at fixing bad code" get mixed together.
- **Validate the eval** with clean vs. awful references before trusting it. Use ≥5 runs and CIs. Read transcripts for cheating.
- The docs angle (Mode B) looked **less covered** by prior art than plain maintainability.
- Build it to fit 3 weeks: v1 answers one question.
