# Hypotheses

Claims this benchmark exists to test, written down **before** the data that would settle them. Each has a
prediction that could turn out false and the experiment that would show it. Nothing here is a result; results
go in [RESULTS.md](RESULTS.md), which links back to the hypothesis it bears on.

Status values: `untested`, `interim` (some data, not enough), `supported`, `refuted`.

---

## The underlying idea

> Documentation is a compression of how information is processed within a system. That is its whole purpose.
> — Anti, 3 Dec 2026

A compression is only worth having when the reader cannot afford the original. An agent that can read the
whole codebase cheaply has no use for a summary of it. The same is true of good structure: modularity is a
way of not having to read most of the code, and it buys nothing if everything gets read anyway.

So both things this benchmark measures, code structure and documentation, should pay off through one
mechanism: **they let the next agent skip reading.** The directly observable quantity is the **read
fraction**: the share of the codebase an agent reads before it makes its change.

---

## H1. Documentation needs a codebase larger than the context window

**Stated by:** Anti, 3 Dec 2026. **Status:** interim, not supported so far.

For documentation to be effective, the codebase has to exceed the model's context length. Below that, the
agent can hold the whole system at once and a compressed description adds nothing.

- **Predicts:** on codebases that fit in the probe's context window, no documentation scheme lowers the
  probe's penalised effort relative to `none`, beyond noise. Above it, at least one scheme does, and the
  saving grows with size.
- **Would refute it:** a scheme that reliably saves effort on a codebase well inside the context window; or
  no scheme helping even when the codebase is several times the window.
- **Test:** the `frozen` protocol at several codebase sizes on the same task (the size dial in
  [FUTURE.md](FUTURE.md)), with one probe. Plot saving against size ÷ context window.
- **Interim evidence** ([RESULTS.md](RESULTS.md), pilot 2): on repositories of about 0.26M and 2.5M tokens
  of source, no documentation arm lowered effort, and one raised it. The premise failed before the
  prediction could: exceeding the window did not make the agent read more. It read 10–20 KB of source on
  both, located by search. The hypothesis may still hold for tasks that search cannot localise; those
  have not been tried.

### H1a. The threshold is economic, and sits below the context window

**Stated by:** Claude, 3 Dec 2026, as a competing version of H1. **Status:** untested.

The crossover is not where the code stops fitting but where reading it stops being cheap. Context windows
are now very large and cached re-reads cost about a tenth of fresh input, so "fits" and "cheap to read" have
come apart. The threshold is where the cost of reading everything exceeds the cost of reading the docs plus
the part the docs point to.

- **Predicts:** the saving turns positive at a size that depends on the price ratio between fresh and cached
  input, and is the same in lines of code for two probes with very different context windows but similar
  prices.
- **Distinguishes it from H1:** run two probes whose context windows differ by a large factor. H1 predicts
  the crossover moves with the window. H1a predicts it barely moves.

### H1b. Below the threshold, documentation shows up as fewer mistakes before it shows up as fewer tokens

**Stated by:** Claude, 3 Dec 2026. **Status:** untested.

Reading everything is not the same as attending to everything. A long context dilutes attention before it
overflows.

- **Predicts:** there is a range of sizes where a scheme does not lower effort on runs that succeed but does
  raise the clean rate (fewer failed tests, fewer regressions).
- **Would refute it:** clean rate and effort cross over at the same size.

---

## H2. Documentation carries two kinds of information, and only one of them depends on size

**Stated by:** Claude, 3 Dec 2026. **Status:** interim (one supporting case).

| Kind | Example | Predicted to help |
|---|---|---|
| Compression of what the code says | "Pricing lives in `engine/`; promotions register in `rules.py`" | Only above the H1 threshold |
| What the code cannot say | "Old data files have no location field and must load as `main`" | At any size, when the next change depends on it |

- **Predicts:** on small codebases, schemes that record intent and constraints (`adr`, `minimal`) help on
  stages whose difficulty is a hidden constraint (`reversal`, `hardening`), while schemes that describe
  structure (`map-json`, `repomap`) do not help at all.
- **Would refute it:** structural schemes help on small codebases, or intent schemes help no more on
  `reversal` stages than on `additive` ones.
- **Test:** `frozen` protocol on the native ladders, results split by stage kind.
- **Interim evidence** (pilot 2): the one measurable effect of a notes file on `ansible` was a convention
  the code does not state. Agents added a changelog fragment in 16 of 16 runs with the notes and 2 of 16
  without. The hidden tests do not grade it, so it appeared only as extra cost.

---

## H3. At small scale, bad structure costs correctness, not tokens

**Stated by:** Claude, from the first pilot data, 3 Dec 2026. **Status:** interim.

Anti's original hypothesis (30 Nov 2026) was that badly written code makes agents "edit more of that entire
code base… increased token usage, more tokens, more time". The first pilot data points the other way on
tokens and the same way on outcome.

- **Predicts:** on codebases of a few hundred lines, a probe spends *less* effort extending the awful anchor
  than the clean one (one file to read, rewritten wholesale), and ends clean *less* often.
- **Would refute it:** with enough seeds the effort gap closes or reverses, or the clean rates turn out equal.
- **Interim evidence** ([RESULTS.md](RESULTS.md), pilot 1; 205 episodes, 5 seeds per cell, two ladders):
  clean results from the clean anchor against the awful one were 40/40 against 35/40 for gpt-6.1-terra and
  25/25 against 15/20 for Claude Haiku 5.5. Penalised effort on the awful anchor was at or below the clean
  anchor on most stages (0.44–1.07×), and clearly above it on one (2.78×, driven by failures). Part of the
  token gap is size: the awful anchors are 0.62–0.98× as long.
- **Consequence if it holds:** raw token cost must not be the headline number. It would rank the awful code
  as better. The headline has to be cost per clean result.

## H4. Structure starts to save tokens at the same scale documentation does

**Stated by:** Claude, 3 Dec 2026. **Status:** untested.

If structure and documentation both work by letting the agent skip reading, they should cross over together.

- **Predicts:** the size at which the clean anchor becomes cheaper in effort than the awful one is close to
  the size at which the best documentation scheme becomes cheaper than `none`.
- **Would refute it:** structure pays off at a much smaller size than documentation, or the reverse.
- **Test:** `calibrate` and `frozen` across the size dial, same probe.

## H5. Read fraction is the mechanism

**Stated by:** Claude, 3 Dec 2026. **Status:** untested.

- **Predicts:** across all arms, the effort saved by a scheme or by better structure is explained by the drop
  in read fraction. Where read fraction does not fall, effort does not fall.
- **Would refute it:** a scheme that saves effort without reducing how much is read (it would be helping in
  some other way, for example by preventing wrong turns).
- **Pilot 2:** no arm changed effort downward or read fraction at all, so this was not tested. The
  baseline read fraction was already 0.2–1%, which leaves little for any scheme to remove.

## H6. Stale documentation is worse than none, and more so as the codebase grows

**Stated by:** Anti's original brief (30 Nov 2026), size clause added 3 Dec 2026. **Status:** untested.

- **Predicts:** `stale:X` costs more than `none`. The penalty grows with size, because a larger codebase
  makes the agent lean on the docs instead of checking the code.
- **Prior evidence:** agents followed a stale instruction file 90% of the time in one study, but on small
  one-shot tasks that showed up as a couple of extra tool calls and no failures.
- **Would refute it:** stale docs are no worse than none at every size, or the penalty shrinks with size.

## H7. A model's code is cheaper for itself than for another model

**Stated by:** Claude, 3 Dec 2026. **Status:** untested.

- **Predicts:** the solo–probe gap is below 1 for most authors: extending your own code costs less than a
  different model extending it, after normalising for each agent's general speed.
- **Would refute it:** no gap, or a gap that disappears once the author leaves documentation.
- **Test:** `probe` protocol, comparing the author's own cost at each stage with the fixed probe's.

---

## What the current ladders can and cannot test

| Hypothesis | Native ladders (≤ 750 lines) | Imported problems (≤ 6,600 lines) | Needs the size dial or real repositories |
|---|---|---|---|
| H1, H1a | No | Probably below the crossover | Yes |
| H1b | No | Possibly | Yes |
| H2 | Yes | Yes | — |
| H3 | Yes | Yes | — |
| H4, H5 | No | Partly | Yes |
| H6 | First half only | First half only | Yes for the size clause |
| H7 | Yes | Yes | — |
