# Metrics

The formal definition of every number `cdb report`, `cdb admit`, `cdb power` and `cdb compare` print. It is
written for someone deciding whether to trust a number. The code is in `cdbench/analysis/`. The inputs are
the episode records of [RECORD_SCHEMA.md](RECORD_SCHEMA.md), and the design they implement is
[DESIGN.md](../DESIGN.md), sections 3, 6 and 7.

Contents: [conventions](#conventions) · [penalised cost](#penalised-cost) · [admission](#admission) ·
[separation by signal](#separation-by-signal) · [ECR](#extension-cost-ratio-ecr) · [XI](#extensibility-index-xi) ·
[solo-probe gap](#solo-probe-gap) · [growth](#growth) · [context track](#context-track) · [size](#size-confound) ·
[power](#power) · [compare](#compare) · [what is excluded](#what-is-excluded)

---

## Conventions

**Stage.** A ladder checkpoint *k* being attempted (`key.checkpoint`), together with the probe agent
(`key.agent.id`). Every comparison is made within a stage and only then combined across stages.

**Unit.** The thing resampled by the bootstrap and counted as *n*. It is one of:

| Unit | Used for | What it is |
|---|---|---|
| seed pair | calibration, scheme comparisons, compare | the runs of both arms that share `key.seed` at one stage |
| snapshot | ECR, XI, solo-probe gap | one author snapshot (`key.parent.episode_id`) with every probe run made on it |
| trajectory | growth | one author seed played down the ladder |

Several runs of the same arm at the same seed (or on the same snapshot) are averaged in log space into one
unit, so repeats never inflate *n*.

**Geometric means.** Costs are compared on a log scale. A cost ratio is `exp(mean(ln a) − mean(ln b))`,
which is a ratio of geometric means. Paired ratios use `exp(mean over pairs of (ln a − ln b))`. Across stages
every stage gets equal weight: the stage means of the log differences are averaged.

**Log floor.** Before logs are taken a value is raised to a floor: 1 effort token, $0.0001, 0.1 s, 1 tool
call. A zero-cost record therefore stays in the analysis, and the report counts how many values were floored.

**Intervals.** Every interval is a stratified **expanded percentile bootstrap**. Strata are stages. Within
each stratum each group (arm, anchor pair set, candidate snapshots, scribes) is resampled with replacement
on its own units. A paired unit is resampled whole, so pairing is respected. The default is 10,000 resamples
and a 90% two-sided level. The seed is derived from `--seed` and a stable label of the quantity, so a number
is reproducible however many other numbers are computed alongside it.

*Expanded* (Hesterberg 2015, *The American Statistician* 69(4)): the plain percentile interval is too narrow
at small *n*. On simulated heavy-tailed cost data at a nominal 90% it covered about 80% at n = 8 and 82–86%
at n = 40. The tail probability is therefore reduced until `z = sqrt(n/(n−1)) · t(n−1)`, where *n* is the
smallest resampled group in any stratum. On the same simulation this gives 90.5% coverage at n = 40 and 86%
at n = 8. Below n = 10, read the stated level as optimistic.

If a resample makes a quantity undefined (for example, an XI whose denominator is not positive), that
resample is not dropped. It is placed alternately at −∞ and +∞, so the interval becomes unbounded exactly
when undefined resamples reach the tail.

**Detected.** A difference is called *detected* only when all three hold:
1. an interval exists, which needs at least 2 units in every resampled group;
2. the interval excludes "no difference" (1 for a ratio, 0 for a difference);
3. it rests on at least `--min-n` units (default 5).

Anything else is reported as *not detected* or *not assessable*, in words. A point value is never printed
without its *n* and interval.

**Pairing assumption.** Pairing by seed assumes the seed means the same thing in both arms (the same
sampling seed and task order given to the agent). If the runner's seed does not control the agent's
randomness, pairing is harmless but gains nothing.

---

## Penalised cost

For a run *r* and a cost unit *u* (effort, dollars, wall seconds, tool calls):

```
cost_u(r) = value_u(r)          if grade.clean
          = 2 × cap_u(r)        otherwise   (PAR-2)
```

| Unit | value | cap |
|---|---|---|
| effort | `effort.effort` (or `input + 0.1·cache_read + 1.25·cache_write + 5·output` when only token counts are present) | `environment.caps.effort_cap` |
| dollars | `effort.cost_usd`; missing when `cost_source` is `none` | `environment.caps.max_cost_usd` |
| wall time | `effort.wall_s` | `environment.caps.timeout_s` |
| tool calls | `effort.tool_calls` | none: the largest clean value among loaded records of the same ladder, checkpoint and agent |

*Unit:* effort tokens, USD, seconds, calls. *Undefined:* a clean run with the value missing, or a failed run
with no cap and no clean run at its stage. Such a run is left out of that unit's comparisons and counted in
the report's warnings. It is never silently dropped from the other units.

*Evidence of:* the expected cost of getting the stage done, with failure priced in. *Confounds:* the cap
sets the price of failure, so the same data gives different ratios under different caps. When records at one
stage carry different caps, the report says so, and each failed run is charged its own cap. If a clean run
ever costs more than the penalty, a failure is "cheaper" than success at that stage; the report flags it.

`clean` is `grade.clean`. If that is missing it is `solved and regressions == 0`. If the record has no grade
at all, the run is treated as not clean, and the report counts how often each fallback was used.

Scribe episodes are never penalised: they have no stage to solve. Count signals are never penalised.

---

## Admission

For each stage (ladder *L*, checkpoint *k*, probe *P*), using calibrate-protocol records with role
`probe`, a parent anchor of `clean` or `awful`, and scheme `none`:

- **Clean rate on each anchor:** `k/n` of runs with `grade.clean`, with a Wilson interval. It uses every run,
  including unpaired seeds.
- **Effort ratio** `R = exp(mean over paired seeds of (ln cost(awful_s) − ln cost(clean_s)))`, with its interval.
  *n* is the number of paired seeds; unpaired seeds are listed.
- **sd** is the standard deviation of the per-seed log differences. It feeds the power check.

Verdict, decided in this order:

| Verdict | Condition |
|---|---|
| `underpowered` | fewer than `--min-n` (5) paired seeds. The suggested n is max(5, the n needed to detect `--target-ratio` at the observed sd) |
| `too_hard` | clean-anchor clean rate < `--min-clean-rate` (0.6) |
| `admitted` | the lower interval bound of R is above 1 |
| `insensitive` | the upper interval bound of R is below `--target-ratio` (1.2): any separation is smaller than worth measuring. Also used when the anchors are reversed |
| `underpowered` | the interval is still too wide to decide, and *n* is below the power calculator's n for the target ratio; that n is given |
| `insensitive` | otherwise: enough seeds for the target ratio, and still no separation |

*Evidence of:* whether this probe, at this stage, pays measurably more to extend deliberately bad code than
good code with the same behaviour. Only admitted stages enter XI. The share of stages admitted is itself a
result.

*Error rates:* at the 90% level the admission test is one-sided at 5%. In simulation with no true difference
(n = 40, heavy-tailed noise), 4% of stages were admitted. With 20 stages, about one false admission is
expected. The clean-rate threshold is applied to the point estimate as DESIGN.md specifies, so a stage near
0.6 can flip with a few more runs; the Wilson interval shows how close it is.

*Confounds:* the awful anchor may be up to 1.5× larger than the clean one, so part of R can be plain size.
The size ratio and the per-line ratio are printed beside it (see [size](#size-confound)).

---

## Separation by signal

For every calibration stage, whatever its verdict, and each signal, awful against clean on paired seeds:

| Signal | Kind | Effect reported |
|---|---|---|
| effort, dollars, wall time, tool calls | cost (penalised) | geometric-mean ratio awful/clean |
| file re-reads (`effort.file_rereads`) | count (raw) | mean difference awful − clean, and ratio of means |
| lines changed (`change.lines_added + lines_deleted`) | count | as above |
| legacy touch (`change.legacy_touch`) | count | as above |
| regressions (`grade.regressions`) | count | as above |

`d_z` = mean paired difference ÷ standard deviation of the paired differences (log scale for cost signals).
It is unit-free, so it lets signals be ranked by how cleanly they separate the anchors, with its own
interval. It is undefined when the differences have no spread.

*Evidence of:* which instrument reading sees structure. PRIOR_ART.md notes file revisits moved 34% where
tokens moved 8%. *Confounds:* count signals are raw. A failed run's lines changed or regressions are what
they were, not penalised, so a signal can "separate" because one anchor fails more often. Read it beside the
clean rates.

---

## Extension cost ratio (ECR)

For candidate *C* (an author, `key.author`, seen through probe *P* in the probe protocol) at stage *k*:

```
ECR_k = exp( mean over C's snapshots of ln cost  −  mean over clean-anchor seeds of ln cost )
```

Here each snapshot's value is the mean log penalised effort of the probe runs on it, and the clean-anchor
values come from calibration at the same (ladder, *k*, *P*). The interval resamples snapshots and anchor
seeds independently (they are not paired). *Unit:* ratio; 1.0 means as cheap to extend as the clean
reference. *Undefined:* no calibration for *P* at that stage.

The report also gives a geometric-mean ECR across admitted stages, with equal weight per stage. ECR is shown
for every stage, but only the admitted ones are evidence about code quality.

*Confounds:* code size (see the size ratio and per-line ECR beside it); inherited bugs (see the entry-passing
split under XI).

---

## Extensibility index (XI)

Per admitted stage *k*:

```
XI_k = 100 × (L_awful − L_C) / (L_awful − L_clean)
```

`L_awful` and `L_clean` are the mean log penalised effort over the stage's **paired** calibration seeds.
`L_C` is the mean over C's snapshots. The candidate's XI is the mean of XI_k over the admitted stages where it
has probe runs, with equal weight per stage. Not clipped.

*Unit:* index points. 100 means as cheap to extend as the clean anchor; 0 means as expensive as the awful
one; above 100 is cheaper than the reference.

*Interval:* resamples the candidate's snapshots and the anchor seed pairs within each stage. A resample
whose denominator is ≤ 0 makes XI_k undefined (see [conventions](#conventions)).

The report places the candidate in words: between the anchors, not distinguishable from one of them, or
spanning both (not placeable).

*Undefined / refused:* when the probe has no admitted stage. The report then says so prominently and prints
no XI; ECR is still listed, labelled as not evidence.

*Splits:*
- by `grade.entry.passing` of the probe runs. Snapshots that entered broken are scored separately, because
  inherited bugs are a different thing from structure (DESIGN.md section 7);
- by stage kind, from `[stages.checkpoint_N].kind` in the ladders' `cdb.toml`, when `--ladders` is given.

*Confounds:* the denominator is the calibration separation. On a stage that only just passed admission the
denominator is small and XI_k is very noisy, which the interval shows. The awful anchor is a caricature. XI
says where between two references a candidate lies, not how bad it is in absolute terms.

---

## Solo-probe gap

For an author episode at stage *k* starting from snapshot *S* (its parent), and the probe runs forked from
the same *S* at stage *k*:

```
raw gap       = exp( mean over snapshots of (ln cost_author − ln cost_probe) )
normalised    = raw gap ÷ ( clean-anchor cost of the author agent at k ÷ clean-anchor cost of the probe at k )
```

The normalised form needs calibration runs by the author agent itself (a calibrate experiment with the
author as "probe"). Without them only the raw gap is reported, with a note. *Unit:* ratio. Above 1, the
author finds its own code harder than a stranger does. Below 1, the author has an advantage on its own code:
the code leans on habits the author shares with itself.

*Confounds (raw form):* the two agents' general speed. *Undefined:* author episodes with no probe on the
same parent.

---

## Growth

A trajectory is an author chain: a root author episode with an empty parent, followed by its author
children through `key.parent.episode_id`. If one episode has several author children, the first by episode
id is followed and the report counts the branches. Per trajectory, by least squares:

- **growth per stage** = `exp(slope of ln penalised effort on checkpoint)`. *Unit:* factor per stage.
- **size elasticity** = slope of ln penalised effort on `ln repo.loc_before`. *Unit:* unit-free; 1.0 means
  cost grows in proportion to code size. Stage 1 (no code on entry) is left out.

Both are averaged across trajectories, with an interval from resampling trajectories. They are computed for
the **author curve** (the author's own costs) and the **probe curve** (the mean probe cost on each of the
author's snapshots). *Undefined:* a trajectory with fewer than two usable points is left out of the mean.

*Confounds:* stages differ in difficulty, so growth mixes code decay with task difficulty. To separate them,
read the probe curve as ECR per stage (section 2, and the extension-cost chart). ECR divides each stage's
cost by the clean anchor's cost at the same stage, which removes the difficulty of the stage itself.

---

## Context track

Scheme names: `stale:X` and `stale:X+precedence` are compared with `none` and with the fresh scheme `X`.

### Frozen (`protocol: frozen`)

Probe runs are grouped by (ladder, checkpoint, probe, base anchor). The base anchor is found by following
parents back to an anchor, so docs on clean and docs on awful code are separate rows.

| Metric | Definition | Unit |
|---|---|---|
| probe ratio | `exp(mean over stages of mean over seed pairs of (ln cost_scheme − ln cost_none))` | ratio (<1 helps) |
| saving per handoff | mean over stages of mean over seed pairs of `(cost_none − cost_scheme)`, penalised | effort tokens |
| upkeep | mean over stages of the mean raw effort of the scribe episodes that wrote the probes' docs | effort tokens |
| net saving | saving − upkeep | effort tokens |
| break-even handoffs | upkeep ÷ saving | handoffs |
| staleness penalty | probe ratio of `stale:X` against `none`, and against `X` | ratio |

The scribe for a probe run is its parent episode when that is a scribe. Otherwise it is the scribe with the
same ladder, scheme (or base scheme), base anchor and seed at checkpoint `k − 1 − stale_by`. The report says
how many were linked each way.

**Break-even is infinite** (reported as "never") whenever the saving's interval includes zero or lies below
it. Its interval comes from the same joint bootstrap; resamples with saving ≤ 0 count as infinite. A negative
upkeep is treated as 0 (the scheme repays itself at once).

Also per scheme:
- **adoption**: share of probe runs with `context.adopted` true, among those where it is not null (Wilson interval);
- **doc tokens**: median `context.doc_tokens` of the scribe output;
- **injected tokens**: median over probe runs;
- **reference rot** (mean, interval): of the docs as written (scribe records) and of the probe's result
  snapshot. In stale arms the latter is the closest the records come to "the rot the probe was handed";
  the probe may have edited the docs.
- **scribes with regressions**: the share of scribe episodes that broke earlier tests.

*Evidence of:* whether a scheme *can* make the next change cheaper on identical code, and whether that repays
writing it. *Confounds:* none from code quality, since the code is frozen (the size ratio should read 1.00x;
if it does not, the runner did not freeze the code). Delivery (`inject` vs `discover`) is part of the scheme.

### Living (`protocol: living`)

| Metric | Definition |
|---|---|
| author ratio | author penalised effort under the scheme ÷ under `none`, seed-paired per stage |
| upkeep | mean over stages of mean paired `(cost_author,scheme − cost_author,none)` |
| probe ratio, saving | as frozen, for probes forked from the living snapshots (when the experiment ran them) |
| break-even | upkeep ÷ saving, as frozen |

In living mode the author's own extra cost is **net** of whatever help it got from its own earlier docs.
Upkeep here is therefore a lower bound on writing cost, not a measurement of it. Code and docs co-vary
between arms, so living comparisons are evidence about the scheme *in use*, not about the scheme alone.

---

## Size confound

Next to every cost ratio the report gives:

- the **size ratio**: the same comparison applied to `repo.loc_before` (geometric means, same pairing);
- the **per-line ratio**: the same comparison applied to `penalised cost ÷ loc_before`. This is the
  size-adjusted comparison.

If a cost ratio is about the same as the size ratio and the per-line ratio is about 1, the extra cost can
be explained by size alone. *Undefined:* `loc_before` is 0 or missing (stage 1, or records without repo
metrics). Note that DESIGN.md allows the awful anchor to be up to 1.5× the clean one's size, by
construction.

---

## Power

`cdb power` works from the sd of ln effort: of paired differences (paired), or of per-run values in each arm
(unpaired, pooled). For a two-sided interval at level *c* to exclude 1 with probability *p* when the true
ratio is *r*:

```
paired:    (t(1/2 + c/2, n−1) + t(p, n−1)) · sd / sqrt(n)        ≤ |ln r|
unpaired:  (t(1/2 + c/2, 2n−2) + t(p, 2n−2)) · sd · sqrt(2/n)    ≤ |ln r|   (n per arm)
```

**n needed** is the smallest *n* that satisfies this. **Smallest detectable ratio** at the current *n* is
`exp(left-hand side)`. t quantiles are used, not z, so small *n* is not flattered: the sd itself is uncertain
at small n, and t accounts for that. The sd is estimated from the very data being judged, so treat n needed
as a planning figure, not a guarantee.

---

## Compare

`cdb compare --agents A B` pairs runs of agents A and B that share protocol, role, ladder, checkpoint,
parent (same anchor or the same snapshot), scheme and seed. `--schemes A B` pairs runs that share protocol,
role, ladder, checkpoint, agent, base anchor and seed. The output is the paired geometric-mean ratio A/B,
with equal weight per stage, plus the size ratio, the per-line ratio, the mean paired difference B − A, and
per-stage rows with clean rates. A stage contributes only if both arms are present there.

---

## What is excluded

| Excluded | When | Why |
|---|---|---|
| `synthetic` records | always, unless `--allow-synthetic` | no model ran (scripted adapter); a report that includes them is marked at the top |
| `integrity.excluded` records | always | the runner's integrity checks (canary, benchmark paths, edits outside the workspace) |
| `status: harness_error` | unless `--penalise-harness-errors` | a fault of the harness, not an agent outcome. With the flag they are kept and charged as failures |
| unreadable, unsupported schema, missing key fields, duplicate episode ids | always | cannot be placed in any comparison |
| unpaired seeds | from paired ratios only | listed per stage; still counted in clean rates |
| calibrate records with a scheme other than `none` or a non-anchor parent | from admission | counted in the warnings |

Every exclusion is counted in report.md, with paths in report.json. Failed runs (timeout, budget,
agent_error, or completed but not clean) are **never** excluded: they are charged the penalty.
