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
| Does documentation help? | Not tested yet | — |

The practical conclusion is the one in [HYPOTHESES.md](HYPOTHESES.md): programs this small can be read whole
for a few cents, so neither structure nor documentation has anything to save. The next experiments are on
real repositories.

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

## Not yet run

- Any documentation scheme (`frozen` or `living` protocols).
- The `probe` protocol: no model's own code has been scored.
- A documentation experiment on real repositories. The pipeline is built and validated
  ([docs/REPOTASKS.md](docs/REPOTASKS.md)) and `experiments/repo-frozen-pilot.toml` was started on
  3 Dec 2026; results will be added here.
- The `loop` adapter against a real endpoint.
