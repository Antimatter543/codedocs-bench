# Prior art

Survey date: 3 Dec 2026. Every arXiv ID below was opened and checked against its abstract or HTML page.
Numbers come from those pages, not from PDFs read end to end, so treat a figure as "what the abstract
says". Anything that could not be confirmed is listed in [Unverified](#unverified).

The short version:

- **The staged skeleton is taken.** SlopCodeBench already runs agents over multi-checkpoint problems with a
  fresh context per checkpoint and hidden black-box tests. We import its problems instead of competing with it.
- **Each of our other ideas has a small precedent, and none has been combined.** A fixed probe maintainer
  exists at function level (MaintainBench). Clean/messy minimal pairs exist as a one-off study (Sonar). Token
  cost as the outcome was proposed in a blog post six days before this survey, with no code.
- **Documentation scheme as the manipulated variable over a growing, multi-stage codebase has not been done.**
- **The cost signal may be small.** Three studies found that cleaner code saves little when the task succeeds
  either way. That is the main risk to this benchmark, and the design is built around testing it first.

---

## 1. Multi-stage and maintainability benchmarks

| Work | Date | What it does | Metrics | Fresh context per stage | Author ≠ maintainer | Code |
|---|---|---|---|---|---|---|
| **SlopCodeBench** ([2603.24755](https://arxiv.org/abs/2603.24755), NeurIPS 2026) | Mar 2026 | 36 problems, 196 checkpoints (3–8 each). The agent extends its own code as the spec grows. Tests drive the program as a subprocess and are never shown to the agent | Strict / isolated / core pass, structural erosion, verbosity, $ and minutes per checkpoint | Yes: only the working directory persists | No | [runner](https://github.com/SprocketLab/slop-code-bench) MIT · [problems](https://github.com/gabeorlanski/scb-problems) Apache-2.0 |
| **MaintainCoder / MaintainBench** ([2503.24260](https://arxiv.org/abs/2503.24260)) | Mar 2025 | 500+ function-level Python problems, four requirement-change types, one change round | Post-change Pass@5, AST similarity, diff lines, MI/CC | n/a (single LLM call) | **Yes**: a fixed generator (GPT-4o-mini) modifies every method's code | [repo](https://github.com/IAAR-Shanghai/MaintainCoder) |
| **CodeThread** ([2606.21804](https://arxiv.org/abs/2606.21804)) | Jun 2026 | Two-PR chains on SWE-bench-family tasks. PR1 by agent or human, PR2 by an agent | PR2 resolve rate (agent-written base is up to 13.1 points worse). No cost | Not stated | Partial | [repo](https://github.com/shaswatpatel123/CodeThread), no licence |
| **SWE-Maintain** ([2610.14768](https://arxiv.org/abs/2610.14768)) | Oct 2026 | 100 three-event episodes over 50 Python repos. Each later event is run on the agent's own history and on the developers' history | Resolve rates; tokens and requests as secondary | Yes | Partial: own vs human history | Not found |
| **Sonar minimal-pair study** ([2605.20049](https://arxiv.org/abs/2605.20049)) | May 2026 | 6 clean/messy repo pairs produced by agent pipelines, 33 tasks, hidden tests, 660 trials | Pass rate (unchanged), tokens (7–8% lower on clean), file revisits (34% lower) | Per task | Fixed probe (Claude Code); the "authors" are pipelines | None found |
| **CodeHealth and token cost** ([2610.21914](https://arxiv.org/abs/2610.21914)) | Oct 2026 | Pre-registered observational study: 465 agent PRs through a frozen review-and-fix pipeline | 3.5–6.1% lower token cost per CodeHealth point, mediated by file size | n/a | Fixed pipeline | Zenodo data |
| **FeatureLoop** ([2610.35488](https://arxiv.org/abs/2610.35488)) | Oct 2026 | 61 tasks on 34 existing repos, 2–8 stages | StrictPass, recovery/retention, tokens | **No**: workspace and conversation are both kept | No | Not found |
| **FeatureArc** ([2610.37434](https://arxiv.org/abs/2610.37434)) | Oct 2026 | 73 tasks, 2–10 stages, one persistent session | Pass rate falls 62.7% → 28.5%; inherited defects in 72.9% of failed later stages | No | No | — |
| **SWE-CI** ([2603.03823](https://arxiv.org/abs/2603.03823)) | Mar 2026 | 100 tasks from real commit histories, architect/programmer loop, up to 20 rounds | EvoScore, zero-regression rate | Not stated | No | [repo](https://github.com/SKYLENAGE-AI/SWE-CI) Apache-2.0 |
| **SWE-Milestone** ([2603.13428](https://arxiv.org/abs/2603.13428), ICML 2026) | Mar 2026 | 98 milestones, 7 repos, 5 languages | Recall / precision / resolve; $, tokens, hours | Not stated | No | [repo](https://github.com/DeepCommit-ai/SWE-Milestone) MIT |
| **SWE-Chain** ([2605.14415](https://arxiv.org/abs/2605.14415)) | May 2026 | 12 chains, 155 version transitions on the agent's own codebase | Resolving, precision, F1, cost per chain | Yes | No | [repo](https://github.com/CUHK-ARISE/SWE-Chain) Apache-2.0 |
| **Multi-step SWE** ([2611.07166](https://arxiv.org/abs/2611.07166)) | Nov 2026 | 69 tasks, 574 steps | Solve rate only (best 18.5%) | Not stated | No | [repo](https://github.com/Klavis-AI/Multi-step-SWE) |
| **"We Need a Benchmark for Code Maintainability"** ([dev.to](https://dev.to/uriv/we-need-a-benchmark-for-code-maintainability-20m2)) | 27 Nov 2026 | **Proposal only.** Build v1 against hidden tests, then a fresh session adds features and fixes planted bugs. Suggests "build with model A, extend with model B" | Tokens, time, cost | Proposed | Proposed | None |
| **Echoes of AI** ([2507.00788](https://arxiv.org/abs/2507.00788)) | Jul 2025 | Human RCT, 151 developers. Phase 1 adds a feature with or without AI; phase 2 has new developers evolve it | Completion time, CodeHealth. No significant difference | n/a | Yes (humans) | None |

### What each of our features has already had done to it

| Feature | Status | Who got there first |
|---|---|---|
| Hidden staged requirements, fresh context per stage | **Done** | SlopCodeBench, SWE-Chain, SWE-Maintain |
| Fixed probe maintainer extends the code of the model under test | Done at function level with single LLM calls and no cost metric. **Not done** with an agentic probe ranking author models | MaintainBench (function level); CodeThread and SWE-Maintain vary authorship but score resolve rate |
| Planted clean vs awful anchors used to *validate the benchmark itself* | **Not done.** The nearest is Sonar's six pairs, which are the experiment and not a calibration step | — |
| Cost to extend as the headline number | **Not done** as a running benchmark. Proposed in the dev.to post; used as the outcome in the Sonar and CodeHealth studies | — |
| Cost growth as the codebase grows | Partial. SlopCodeBench reports 2.2× mean cost growth from first to last checkpoint for self-extension | SlopCodeBench |
| Fork-and-probe (probe work discarded, so each checkpoint measures the author alone) | **Not found anywhere** | — |

### The uncomfortable results

These three say the effect we want to measure could be small:

- **Sonar:** cleaner code cut tokens by only 7–8%. Pass rate did not move. Trial-to-trial variance was 2.5×.
- **SWE-Maintain:** when both arms succeed, effort "barely changes" (median log token ratio +0.03). The damage
  came from inherited failing tests, not from structure.
- **SlopCodeBench:** plain lines of code predict next-checkpoint cost (r = 0.50) better than its erosion
  metric does (r = 0.17).

What we take from this:

1. The clean-vs-awful calibration is not a formality. It is the experiment that decides whether the headline
   metric works at all, and it runs before any model comparison.
2. Token count alone is too narrow. Sonar's file revisits moved 34% while tokens moved 8%. We record several
   effort and damage signals and report which ones separate the anchors.
3. Size is a confound. A bloated codebase costs more to read whatever its structure. We report size
   alongside cost and offer a size-matched comparison.
4. Agent runs are noisy. One study found up to 30× token spread on the same task
   ([2604.22750](https://arxiv.org/abs/2604.22750)). Designs are paired, repeated, and summarised with
   medians and bootstrap intervals.

---

## 2. Documentation and context for coding agents

| Work | Date | Setup | Finding |
|---|---|---|---|
| Gloaguen et al., "Evaluating AGENTS.md" ([2602.11988](https://arxiv.org/abs/2602.11988)) | Feb 2026 | SWE-bench Lite plus 138 new issues; Claude Code, Codex, Qwen Code; no file vs LLM-written vs developer-written | LLM-written files: no significant change in success, cost up 20–23%. With all other docs deleted, the same files help by 2.7% |
| Lulla et al. ([2601.20404](https://arxiv.org/abs/2601.20404)) | Jan 2026 | 124 small PRs, file kept vs removed | Median runtime −28.6%, output tokens −16.6%. No correctness metric |
| Khatri ([2607.27250](https://arxiv.org/abs/2607.27250)) | Jul 2026 | 17 tasks, 288 runs | No measurable correctness effect; could only bound it to 10–15 points |
| Xu & Wu, "Stale Instruction Files Override the Code" ([2610.30571](https://arxiv.org/abs/2610.30571)) | Oct 2026 | 40 synthetic projects, 320 runs | Agents follow the stale file 90.1% of the time. One sentence saying the code takes precedence flips it to 91.4% following the code |
| Mehtiyev et al., "When Instruction Files Go Stale" ([2611.09802](https://arxiv.org/abs/2611.09802)) | Nov 2026 | 3 real stale lines, 22 tasks, 732 runs | Success unchanged; a couple of extra tool calls |
| Ghimire & Damian ([2611.29916](https://arxiv.org/abs/2611.29916)) | Nov 2026 | 41,090 path claims in real context files | 2.2% of paths wrong; 18% of dependency rules already broken when written |
| Treude & Baltes, "Context Rot" ([2606.09090](https://arxiv.org/abs/2606.09090)) | Jun 2026 | 356 repos | Stale code references in 23% of repos |
| Jin, "Formal Architecture Descriptors" ([2604.13108](https://arxiv.org/abs/2604.13108)) | Apr 2026 | 24 localisation tasks | Navigation steps down 33–44%. No difference between S-expression, JSON, YAML and Markdown for the reader. YAML silently absorbs half of injected errors |
| Arman & Molybog ([2609.31587](https://arxiv.org/abs/2609.31587)) | Sep 2026 | Doc fidelity plus downstream issue fixing | With the source present, docs do not beat the issue text alone |
| MemDev-Bench ([2610.27524](https://arxiv.org/abs/2610.27524)) | Oct 2026 | 555 tasks; none vs raw trajectories vs five memory systems | Resolve rate 35.3% → up to 42.6%; memory also harms 4.8–9.9% of tasks |
| Stratum ([2610.36153](https://arxiv.org/abs/2610.36153)) | Oct 2026 | 8 bugs; fresh agent inherits notes vs retrieval only | 21/24 vs 6/24 root-cause hits; 4.5× lower median tokens |
| Codebase-Memory ([2603.27277](https://arxiv.org/abs/2603.27277)) | Mar 2026 | 31 repos, graph tool vs file exploration, question answering | 83% vs 92% quality at about 10× fewer tokens |
| CodeCompass ([2602.20048](https://arxiv.org/abs/2602.20048)) | Feb 2026 | 30 tasks, 258 trials | 58% of trials with the graph tool available never called it |
| Xu, "Does a Language Server Save Tokens?" ([2608.13568](https://arxiv.org/abs/2608.13568)) | Jun 2026 | Five-arm ablation | The language server cost 6–118% *more* tokens on localisation |

### What is known

- On single tasks, context files look weak: about 20% more cost for no reliable gain in success.
- Docs help when they carry what the code cannot show. The ETH result flips sign once other docs are removed.
- Stale instructions are obeyed, but on small tasks that shows up as extra tool calls, not failures.
- Format barely matters to the reader. It matters to the writer: YAML corrupts quietly.
- Navigation tools trade quality for tokens, and agents often ignore them.

### What nobody has measured

- **The crossed design:** fresh context per stage, repo-only memory, the doc scheme as the manipulated
  variable, many stages.
- **Schemes side by side** on downstream extension cost: free-form notes, structured maps, decision records,
  generated maps. No decision-record experiment for agents was found at all.
- **Natural staleness** that accumulates from the agent's own earlier stages. Existing studies inject one
  stale line into a one-shot task.
- **A scaling curve per scheme:** cost against repo size or stage index.
- **Amortisation:** what the docs cost to write and keep current, against what they save, with a break-even
  point.
- **A plug-in scoreboard for doc tools.** MemDev-Bench does this for memory systems over real histories, not
  for documents that live in the repo.

### Design lessons taken

| Lesson | Source | Where it lands in this repo |
|---|---|---|
| The delivery channel changes the result. Auto-loaded files are adopted silently | Gloaguen; Mehtiyev | Each scheme declares `delivery`: `inject` (in the prompt) or `discover` (on disk only) |
| Record whether the agent used the doc or tool at all | CodeCompass | `adoption` field: did the transcript read or call it |
| Charge the scheme for its own upkeep | — | Scribe and upkeep cost are recorded and enter the amortisation figures |
| Separate inherited defects from doc effects | SWE-Maintain; FeatureArc | The frozen-code protocol starts every probe from a passing reference snapshot |
| Too-hard tasks drown the effect (14.8% checkpoint pass rate) | SlopCodeBench | Stages are admitted only if the probe solves the clean anchor most of the time |
| Pair cost with correctness; report harm as well as help | MemDev-Bench | Every cost figure is reported next to solve and regression rates |
| Test commands piped through `tail` reported success without running | Mehtiyev | Grading never trusts the agent's own test output |

---

## 3. What we build on

**Imported: SlopCodeBench problems.** `gabeorlanski/scb-problems`, Apache-2.0, pinned by commit. Each problem
is `config.yaml`, `checkpoint_N.md`, `tests/test_checkpoint_N.py` and `solutions/checkpoint_N/`. Our native
ladders use the same layout, so one loader reads both and a native ladder could be contributed upstream.
Nine of the 36 problems run in the stock grader image (standard library only, for the solution and its
tests): `cfgpipe`, `circuit_eval`, `dag_execution`, `database_migration`, `eve_jump_planner`, `forge`, `l2m`,
`log_query` and `sith`. The other 27 need third-party packages and are refused until a grader image with
those packages exists. Canary strings are kept.

**Not reused: the SlopCodeBench runner.** It drives one agent down one chain. Our unit is an episode in a
graph: forked probes, foreign starting snapshots, scheme hooks between stages. That is the part that is new,
so it is the part we write. See [DESIGN.md](DESIGN.md).

**Borrowed as ideas:** the fixed probe (MaintainBench), minimal pairs (Sonar), certified-history control arm
(SWE-Maintain), penalised-cost scoring for failed runs (PAR-k, from SAT solver competitions).

---

## 4. Real-repository task sources (surveyed 3 Dec 2026)

The native ladders and the SlopCodeBench problems are too small to test whether documentation pays at
scale (see [HYPOTHESES.md](HYPOTHESES.md)). These are the candidates for production-scale tasks. Sizes are
estimates from GitHub language statistics; image sizes are compressed, from registry manifests.

| Source | Tasks | Type | Repositories | Images | Cheap-model resolve rate |
|---|---|---|---|---|---|
| **AGENTbench** (from arXiv 2602.11988; HF `eth-sri/agentbench`, harness MIT, no licence on the data card) | 138, Python | Issue-linked PRs | 12, about 10–14 tasks each, each with a developer-written `AGENTS.md` or `CLAUDE.md`; roughly 27k to 300k+ lines | One per repository, 0.2–0.5 GB; about 4 GB in all | About half (GPT-5.1 mini 54.3%, Qwen3-30B 45.7%) |
| **SWE-bench Pro V2** (HF `ScaleAI/SWE-bench_Pro`; tooling MIT) | 642; Go, Python, JS, TS | 273 feature, 246 bug, 119 refactor | 11, 38–82 tasks each, 2019–2025; roughly 65k to 2.2M lines | One per task, 0.7–5.4 GB | 16–40% on v1 (Haiku 4.5 39.5%, qwen3-coder-480b 38.7%) |
| SWE-rebench | 860, Python, refreshed monthly | Issue fixes | About 65 repositories per window, so docs cannot be reused across tasks | One per task | 31–44% |
| FeatureBench (arXiv 2602.10975) | 200, Python | Feature implementation | 24 | One per repository, 10–14 GB each | Too hard: 3–17% for small models |
| SWE-Milestone (arXiv 2603.13428) | 98 milestones, 7 repositories | Multi-step evolution | navidrome, element-web, scikit-learn and others | About 115 images | 1–13% |
| SWE-bench Verified | 500, Python | Bug fixes | 12 | One per task | Heavily exposed to training; skipped |
| CodeScaleBench (Sourcegraph) | 370, 9 languages | Mixed, plus question answering | 40+, bucketed by size | Harbor | Reports aggregates only |

**Choice.** AGENTbench first: it is small on disk, cheap models solve about half, the tasks are recent, and
the developers' own context files give an extra arm for free. SWE-bench Pro next: it is the one with
repositories that all exceed a 200k-token window and many feature tasks per repository.

**Codebase size as the independent variable has not been done.** No agent benchmark was found that poses
the same kind of task across sizes, and no published curve of agent cost or success against repository
size. The nearest are CodeScaleBench (size buckets, aggregate results only), LongCodeBench (arXiv
2505.07897; context varied from 32K to 1M tokens without an agent, where one model fell from 29% to 3%
between 32K and 256K) and LoCoBench (synthetic code).

**A result that bears on H1.** In the AGENTS.md study, LLM-written context files gave no gain on full
repositories. With every `.md` file, the examples and `docs/` deleted, the same files helped by 2.7%.
Documentation helped where the baseline was thin.

---

## Unverified

- Whether the SlopCodeBench runner can start a checkpoint from a foreign workspace. Its docs do not say.
- The scb-problems licence is stated inconsistently: the LICENSE file is Apache-2.0, the README badge and
  the Hugging Face card say MIT. Both are permissive.
- The year of the dev.to post; the page shows "Nov 27".
- Whether CodeThread's PR2 agent is one fixed model across all PR1 authors.
- Fresh versus persistent context in SWE-CI, SWE-Milestone and Multi-step SWE.
- Figures seen only in search snippets and therefore left out of the tables: RepoGraph, LocAgent,
  TokenEconomizer, the aider repo map.
- Not opened at a primary source: HackerRank ASTRA, RefactorBench, Commit0, NL2Repo-Bench, EvoCodeBench,
  DevBench, SWE-EVO, CodeFlowBench, FEA-Bench, FeatBench.
