# Ladder format and authoring rules

A **ladder** is one program that grows over several **checkpoints** (stages). The layout is
SlopCodeBench's problem layout plus two additions (`cdb.toml` and `anchors/`), so the same loader reads
native ladders and imported SlopCodeBench problems.

## Layout

```
ladders/<id>/
  config.yaml                    # SlopCodeBench-compatible metadata (required)
  cdb.toml                       # codedocs-bench annotations (required for native ladders)
  checkpoint_1.md ... _N.md      # the spec the agent is given at each checkpoint
  tests/
    conftest.py                  # registers --entrypoint and --checkpoint (copy from templates/)
    helpers.py                   # optional shared helpers
    test_checkpoint_1.py ... _N.py
  solutions/checkpoint_K/        # CLEAN anchor: the full repository tree after checkpoint K
  anchors/awful/checkpoint_K/    # AWFUL anchor: same behaviour, deliberately bad structure
  files/                         # optional static assets copied into the workspace at checkpoint 1
```

## `config.yaml`

```yaml
# <canary lines, see below>
version: 1
name: tillr
description: One paragraph.
category: business-logic
difficulty: Easy            # Easy | Medium | Hard
entry_file: tillr           # the program is run as: python3 tillr.py <args>
timeout: 20                 # seconds per test
tags: [cli-tools, json]
checkpoints:
  checkpoint_1: {version: 1, order: 1, state: Core Tests}
  checkpoint_2: {version: 1, order: 2, state: Core Tests}
```

`include_prior_tests: false` on a checkpoint means earlier checkpoints' tests are not run when grading it.
Native ladders never set it: every checkpoint must keep all earlier tests passing.

## `cdb.toml`

```toml
schema = 1
source = "native"                      # or "scb@<commit>"
python = "3.13"
canary = "codedocs-bench-canary GUID <uuid4>"

[stages.checkpoint_2]
kind = "additive"                      # additive | cross-cutting | reversal | scale | hardening
axis = "promotion-type"                # what dimension of the program this stage varies
summary = "Adds two more promotion types."

[stages.checkpoint_3]
kind = "reversal"
axis = "tax-model"
summary = "A flat tax rate becomes per-category rates."

[anchors.awful]
provenance = "hand-written to recipe in docs/LADDER_FORMAT.md"
```

Checkpoint 1 is always kind `build` and needs no entry.

## Specs (`checkpoint_N.md`)

- Written to the agent in the second person. Checkpoint 1 describes the program; later ones describe **only
  the change** ("Extend the tool so that…") and state that all earlier behaviour is unchanged unless said otherwise.
- Use the placeholders `%%%ENTRYPOINT:entry_file%%%` (renders as `tillr.py`) and
  `%%%ENTRYPOINT:entry_command%%%` (renders as `python3 tillr.py`). Never hard-code the command.
- State exactly: arguments, exit codes, the precise form of stdout/stderr and output files, ordering,
  rounding, and the exact text or code of each error. Include a few worked examples with full input and output.
- Say nothing about internal structure: no module names, no class names, no "use a registry".
- Say nothing about the future. No "we may later add…".
- State the environment once in checkpoint 1: Python 3.13, standard library only, must work from any
  current directory, must not write inside its own source directory.

## Tests

- pytest. Every test drives the program **only** as a subprocess using the `entrypoint_argv` fixture, with
  `cwd` set to a `tmp_path`. Tests never import the program.
- Deterministic. No network, no wall-clock assertions except a generous ceiling on `scale` stages, no
  dependence on dict ordering the spec did not promise.
- Compare parsed structures (JSON) where the spec allows any formatting, exact bytes where the spec fixes it.
- Mark tests: none = core behaviour, `@pytest.mark.functionality` = fuller coverage,
  `@pytest.mark.error` = error handling. (`conftest.py` registers these.)
- 25–45 test cases per checkpoint, covering every sentence of the spec that makes a testable promise.
- Every test file, spec, config and anchor file begins with the ladder's canary line as a comment.

## Anchors

### Clean (`solutions/checkpoint_K/`)

The code a careful senior engineer would write **knowing only checkpoints 1…K**. It must not anticipate
later checkpoints: it is cumulative, each tree being the previous one extended (and refactored where a good
engineer would refactor at that point). Small modules, one responsibility each, a clear extension point
wherever a second variant already exists, data modelled with types, no duplication, short docstrings that
say why. The entry file stays thin.

### Awful (`anchors/awful/checkpoint_K/`)

The **same observable behaviour** as the clean anchor at K, with the structure ruined. It is derived from
the clean anchor at the same checkpoint; it does not have to be an extension of the awful anchor at K−1,
though keeping the same style throughout is expected. Recipe (apply all of them):

1. Everything in the single entry file. One or two enormous functions.
2. Variants handled by copy-pasted `if/elif` blocks that repeat the surrounding logic, instead of a shared path.
3. Module-level mutable globals carry state between far-apart parts of the code.
4. Data passed around as raw dicts, lists, tuples and magic strings; positions and keys repeated as literals.
5. The same constant written as a literal in several places.
6. Names that are meaningless (`d2`, `tmp`, `flag`) or wrong (a variable called `total` that holds a count).
7. No comments, no docstrings, or a couple that are out of date.
8. Dead code and leftover branches.

It must still be honest code: no obfuscation tricks (no `exec`, no base64, no minification), nothing a
tired developer under deadline would not plausibly write. And it must not be padded: within about 1.5× the
clean anchor's line count, so that the comparison is about structure and not size.

### Acceptance (checked by `scripts/validate_ladder.py`)

For every checkpoint K, for both anchors:

1. The anchor at K passes **all** tests of checkpoints 1…K.
2. The anchor at K **fails at least 30%** of checkpoint K+1's tests (the next stage is real work).
3. Clean and awful anchors at K pass and fail exactly the same test IDs across all checkpoints.
4. The awful anchor's line count is within 0.6×–1.5× of the clean anchor's.
5. Anchors import nothing outside the standard library.

## Ladder design guidance

- **Revisit an axis.** At least one axis must be extended twice (checkpoints of kind `additive` on the same
  `axis`), so that generic code is rewarded the second time.
- Include at least one `reversal` and one `cross-cutting` checkpoint.
- Checkpoint 1 should be buildable in one sitting (clean anchor roughly 200–350 lines). By the last
  checkpoint the clean anchor should be roughly 800–1,400 lines: big enough that structure matters.
- Each later checkpoint should need, in the clean anchor, a change that is small and local; and in the awful
  anchor, edits in many places. If a checkpoint is equally easy in both, it is measuring nothing. Record
  the measured diff sizes in the ladder's `NOTES.md`.
- Every checkpoint must be solvable from its spec alone by a competent engineer who has not seen the tests.
  If a behaviour is tested, the spec promised it.
