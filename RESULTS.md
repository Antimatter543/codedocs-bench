# Results

What has actually been run, and what it showed. Each entry says which hypothesis in
[HYPOTHESES.md](HYPOTHESES.md) it bears on. Nothing here is a leaderboard.

## Summary so far

| Question | Answer so far | Confidence |
|---|---|---|
| Does the harness work end to end with live agents? | Yes: 205 real episodes, three agents, no harness errors | High |
| On programs of a few hundred lines, does a probe pay more **tokens** to extend awful code? | No. It usually pays the same or less | Moderate: consistent across three probes, 5 seeds per cell |
| Does it get the change **right** less often on awful code? | Yes, on some stages | Moderate overall, weak per stage |
| Can the small ladders serve as the code-quality instrument? | Mostly not: 2 of 16 probe-stages admitted | — |
| On real repositories of 24k and 220k lines, does any documentation arm make the next change cheaper? | No. None lowered effort; an agent-written notes file raised it 1.35× on the larger one | Moderate: 16 pairs per cell, one probe, two repositories |
| Does a bigger repository cost more to change? | Not for these tasks: about the same effort at 9× the size, and about 10–20 KB of source read either way | Moderate |
| Do docs change what the agent does? | Yes: with the notes file it followed the project's conventions (changelog entry in 16 of 16 runs against 2 of 16) | High for this one case |

Two pilots, one pattern: the agent does not read the codebase, it searches it. Small programs are cheap
because they are small; large repositories are cheap because the agent opens a few files. Documentation
had no reading to save in either case. Where it did act, it added work the hidden tests do not reward.

---

## Pilot 1: calibration on the native ladders (3 Dec 2026)

**Bears on:** H3. **Experiment:** `experiments/pilot-calibrate.toml`. **Data:** `runs/pilot-calibrate/`
(not in git).

### Setup

- Ladders `stockroom` and `tillr`, checkpoints 2–5. Codebases of 139–651 lines on entry.
- A probe extends the clean anchor and the awful anchor to the next checkpoint. Same seeds on both.
- Probes: `codex-terra-host` (gpt-6.1-terra) and `codex-luna-host` (gpt-6-luna), 5 seeds, both ladders.
  `cc-haiku` (Claude Haiku 5.5), 5 seeds, `stockroom` only: its runs were stopped part-way when the owner
  decided not to use Claude models as test subjects for now. Its 45 episodes are reported as they stand.
- 205 episodes, $4.56 at list prices, all `completed`, none excluded.

### Did the probe end with a clean result?

"Clean" means every hidden test of the new checkpoint passes and nothing from earlier checkpoints broke.

| Probe | From the clean anchor | From the awful anchor |
|---|---|---|
| gpt-6.1-terra | 40 / 40 | 35 / 40 |
| Claude Haiku 5.5 (`stockroom` only) | 25 / 25 | 15 / 20 |
| gpt-6-luna | 23 / 40 | 20 / 40 |

- For the two probes that can do the tasks, every failure came from the awful anchor.
- The failures are concentrated. Four of gpt-6.1-terra's five are on one stage, `tillr` checkpoint 5 (the
  cross-cutting `--explain` and `validate` change), where it went 5/5 from clean and 1/5 from awful.
- gpt-6-luna is too weak for these ladders: 0/5 from the clean anchor on `stockroom` checkpoints 3 and 5.

### Did it cost more?

Ratio of penalised effort, awful ÷ clean, paired by seed, with 90% intervals. Below 1 means the awful code
was cheaper to extend.

| Stage | Kind | gpt-6.1-terra | Claude Haiku 5.5 | gpt-6-luna |
|---|---|---|---|---|
| `stockroom` 2 | additive | 0.77× [0.60, 0.95] | 0.44× [0.35, 0.58] | 0.66× [0.30, 1.31] |
| `stockroom` 3 | reversal | 0.86× [0.79, 0.95] | 1.01× [0.57, 2.14] | not solvable |
| `stockroom` 4 | cross-cutting | 1.05× [0.87, 1.24] | 0.68× [0.63, 0.73] | 0.70× [0.42, 1.13] |
| `stockroom` 5 | hardening | 1.29× [0.98, 1.95] | 1.66× [1.00, 2.40] | not solvable |
| `tillr` 2 | additive | 0.87× [0.73, 1.04] | — | 1.08× [0.66, 1.87] |
| `tillr` 3 | additive | 1.07× [0.92, 1.27] | — | 1.23× [0.77, 2.07] |
| `tillr` 4 | reversal | 1.03× [0.79, 1.26] | — | 0.67× [0.42, 0.96] |
| `tillr` 5 | cross-cutting | **2.78× [2.03, 3.61]** | — | **1.97× [1.32, 2.65]** |

- **Awful code was cheaper or no different on most stages.** Where an interval excludes 1, it is usually
  below 1.
- **The one clear exception is `tillr` 5**, and it is driven by failures: a failed run is charged twice the
  costliest clean run. On runs that succeeded there, gpt-6.1-terra still spent 1.58× the effort on the
  awful anchor.
- **Admission:** 2 of 16 probe-stages for the Codex probes (`tillr` 5 for both). The rest are
  `insensitive` (6) or `underpowered` (8).

### Why awful is cheap at this size

- **It is smaller.** The awful anchors are 0.62–0.98× the clean line count. Per line of code, extending the
  awful anchor cost gpt-6.1-terra *more* on five of eight stages (1.24–1.44×), so the raw ratio is partly a
  size effect.
- **It is one file.** A clean anchor is five to seven modules; the agent reads them all and makes edits in
  several. An awful anchor is read in one call and often rewritten in one.
- **The weak probe gave up on it.** gpt-6-luna deleted and rewrote more than 80% of the awful anchor in
  10 of 40 runs. It never did that to a clean anchor.

### What this says about H3

Supported in direction, not settled. At a few hundred lines, bad structure showed up as broken results on
some stages and not as extra tokens. A token-only headline would have ranked the awful code as better on
most stages.

### What it does not show

- Five seeds per cell. Eight probe-stages are `underpowered`; the power calculator asks for 8–120 paired
  seeds to detect a 1.2× ratio at the variance seen.
- Two ladders, both written for this project, with awful anchors written to a recipe. Whether models write
  code like either anchor is a separate question that the `probe` protocol would answer.
- One test looked suspect and was checked. `stockroom` checkpoint 3's `test_transfer_to_same_location`
  failed in all five gpt-6-luna runs from the clean anchor. The spec does promise that error, and the part
  the weak model misses is the rule that command-line errors are reported before inventory errors, which
  the spec also states. gpt-6.1-terra passes it every time. It is a fair test.
- `files read` is under-counted for Codex, which reads through shell globs and `nl` that the transcript
  parser does not follow. Treat that column as unusable for Codex until it is fixed.

### Harness problems this pilot exposed, all fixed

| Problem | Effect | Fix |
|---|---|---|
| Whole-file rewrites were flagged and excluded | The runs where a probe gave up on the awful code would have vanished | Recorded as a behaviour, not excluded |
| Fixed failure penalty of 2,000,000 effort | One failure outweighed 25–65 successes | Penalty is now twice the costliest clean run at that stage for that agent |
| `files read` counted only the dedicated read tool | Zero for agents that read through the shell | Shell reads are parsed for every adapter (still incomplete for Codex) |
| Codex could not edit files | A fresh `CODEX_HOME` under `/tmp` and Codex's own sandbox both blocked writes on this host | Home moved out of `/tmp`; sandbox mode is a per-agent option |

---

## Pilot 2: documentation arms on two real repositories (3–4 Dec 2026)

**Bears on:** H1, H1b, H2, H5, H6. **Experiment:** `experiments/repo-frozen-pilot.toml`. **Data:**
`runs/repo-frozen-pilot/` (not in git).

### Setup

- Tasks: merged pull requests from AGENTbench, validated here. 8 tasks from `smolagents` (24k lines, about
  0.26M tokens of source) and 8 from `ansible` (220k lines, about 2.5M tokens).
- Probe and scribe: `codex-terra-host` (gpt-6.1-terra). 2 seeds. Fresh session per episode.
- Arms: `none`, `dev`, `notes`, `repomap`, `thin` (see [docs/REPOTASKS.md](docs/REPOTASKS.md)).
- 160 probe episodes and 2 model scribes, $5.99 at list prices, all `completed`, none excluded.
- The `notes` file for each repository was written once, at the earliest task's commit. For later tasks
  it was stale by a median of 24 days on `smolagents` and 288 days (431 commits) on `ansible`.

### Correctness was at the ceiling

All 160 probe runs passed the hidden tests; 159 were clean (one regression). With every arm at 100%,
this pilot can say nothing about documentation and correctness (H1b). Most tasks are graded by a single
hidden test.

### Effort against `none`

Paired by seed within each task, 16 pairs per cell, 90% intervals. Above 1 means the arm cost more.

| Arm | `smolagents` (24k lines) | `ansible` (220k lines) |
|---|---|---|
| `dev` | 1.19× [0.95, 1.48] (an 80-token `AGENTS.md`) | 0.96× [0.81, 1.14] (no such file: identical to `none`) |
| `notes` | 1.00× [0.82, 1.22] | **1.35× [1.24, 1.46]** |
| `repomap` | 1.07× [0.90, 1.28] | 1.08× [0.96, 1.22] |
| `thin` | 1.10× [0.92, 1.33] | 0.93× [0.82, 1.06] |

- **No arm lowered effort.** Seven of eight intervals include 1.
- **The noise floor is visible.** `ansible` has no developer agent file at these commits, so its `dev` arm
  is `none` run again: 0.96× [0.81, 1.14]. Differences under about 15% cannot be seen at this sample size.
- **Removing all prose documentation changed nothing** (`thin`). The agent was not using the README or
  `docs/` to begin with.
- **`notes` on `ansible` cost 35% more**, and the transcripts show why.

### Why the notes file cost more

The scribe's 390-token file for `ansible` describes the layout, says how to run `ansible-test`, and says
that user-facing changes need a changelog fragment. The probe did what it said.

| `ansible` arm | Runs that added a changelog fragment |
|---|---|
| `notes` | 16 / 16 |
| `none` | 2 / 16 |
| `dev` (same as `none`) | 5 / 16 |
| `repomap` | 5 / 16 |
| `thin` | 1 / 16 |

With the notes, the agent also wrote integration-test targets and ran the project's integration runner
where the `none` agent ran one unit-test file. That is more complete work by the maintainers' standard,
and the hidden tests give no credit for it. This matches the AGENTS.md study's finding (context files
raise cost by about 20% with no gain in success) and shows the mechanism: the file adds requirements.

### Reading did not scale with the repository

| | `smolagents` | `ansible` |
|---|---|---|
| Source size | 1.0 MB | 10.2 MB |
| Source read per run (median, `none`) | 10.5 KB | 20.7 KB |
| Read fraction | 1.01% | 0.21% |
| Effort (geometric mean, `none`) | 37,955 | 45,692 |

- Nearly ten times the code cost about 20% more effort.
- The agent finds its place with `rg` on a string from the problem statement, then reads a few line
  ranges with `sed`. No arm changed the read fraction.
- For comparison, the probes in pilot 1 spent 35,000–54,000 effort on programs of a few hundred lines.

### What this says about the hypotheses

- **H1 (docs need a codebase larger than the context window): not supported here.** Both repositories are
  at or beyond the window, and no documentation arm helped. Exceeding the window did not force the agent
  to read more, because it never tried to read the whole thing.
- **H5 (read fraction is the mechanism):** neither effort nor read fraction fell in any arm, so the claim
  was not put to a real test.
- **H2 (docs carry what the code cannot say): supported in one case.** The only measurable effect of
  documentation was a convention (the changelog fragment) that no amount of code search reveals.
- **H6 (stale docs):** the `ansible` notes were 288 days stale and cost more, but the cost came from
  following their instructions. Staleness and instruction-following are confounded in this design.

### What it does not show

- These are issue-style tasks whose problem statement contains a string to search for. Tasks where the
  place to change cannot be found by search were not tested, and those are where a map should matter.
- One probe, strong enough to solve everything. A weaker probe may lean on docs differently.
- Two repositories, both Python. No trend in size can be read from two points.
- The scribe spent 34–40 seconds and wrote under 500 tokens. A more thorough scribe was not tried.
- The grade does not see convention compliance, so the one thing the docs demonstrably bought is not in
  the score.
- Read fraction is a lower bound: output of `rg` is not counted as reading.

### What follows for the benchmark

1. **Grade what docs can buy.** Add checks for project conventions (a changelog fragment, tests in the
   right place) so that work the documentation causes is credited, not only charged.
2. **Use tasks that search cannot localise.** Feature and cross-cutting tasks (SWE-bench Pro has 273
   tagged as features) instead of issue fixes with an error string in the statement.
3. **Get off the ceiling.** A weaker probe or harder tasks, so correctness can move.

---

## Not yet run

- Any documentation scheme (`frozen` or `living` protocols).
- The `probe` protocol: no model's own code has been scored.
- Writer schemes other than `notes` on real repositories (`minimal`, `map-json`, `adr`).
- More than two repositories, or any repository over 220k lines.
- The `loop` adapter against a real endpoint.
