# Future work

Ideas that are deliberately not in this version. Each has a reason it was left out.

## Measurement

- **Continuous-context control arm.** The same session carried through every stage, as an upper bound on what
  memory is worth. Left out because it needs session resume in each adapter and is not comparable across harnesses.
- **Mechanical degradation levels.** Semantics-preserving transforms applied to the clean anchor in doses
  (strip comments → meaningless names → inline everything into one file) to draw a dose–response curve
  instead of a two-point contrast. Stripping is implemented (the `bare` scheme); renaming and inlining are
  hard to make safe for arbitrary Python.
- **Size-matched awful anchors.** An awful anchor constrained to the clean one's line count within 5%, to
  separate structure from size completely. The current rule allows 0.6–1.5×.
- **A second probe from another model family** as a standing robustness column.
- **Awful anchors for SlopCodeBench problems.** Imported problems have a reference solution only, so they
  support the context track and the cost ratio but not the 0–100 index. Awful anchors could be produced by
  an agent and accepted by the hidden tests, the way the Sonar study built its pairs.
- **Feedback mode.** Let the agent see a pass/fail count (never test names) and retry, recording attempts
  to pass. Left out because any feedback from hidden tests is a leak that needs care.
- **Human anchor.** A handful of human-timed extensions on the same anchors, to tie agent cost to developer time.

## Context schemes

- **Git history as a scheme.** Expose the real commit log and messages to the next agent.
- **Queryable code graph over MCP.** On demand instead of preloaded. One study found agents ignored such a
  tool in 58% of trials, so adoption is the interesting number.
- **Tests as documentation.** Have the author leave its own test suite and count it as context.
- **Injected staleness.** Wrong path, wrong command, violated rule, placed by hand; to compare with the
  natural one-stage lag already supported.
- **Scheme search.** An agent proposes a scheme, the frozen-code protocol scores it, the best are kept and
  varied. This needs no training, only API calls.

## Scale and scope

- **Production-scale repositories.** The native ladders top out near 750 lines and the imported problems
  near 6,600. The hypotheses in [HYPOTHESES.md](HYPOTHESES.md) about documentation need codebases of tens
  to hundreds of thousands of lines. The plan is to take tasks from a SWE-bench-style source (a real
  repository at a commit, a task, hidden tests) and run the `frozen` protocol on them. Many tasks share one
  repository, so one set of docs is amortised across them, and docs written at an older commit are naturally
  stale at a newer one.
- **The size dial.** The same task at several codebase sizes, so that size is a controlled variable and not
  a property of whichever repository a task happens to come from. Two ways to build it:
  - *Dial down a real repository:* remove packages the task and its tests do not depend on, and accept a
    reduced version only if the hidden tests behave exactly as before with the reference fix. The filler
    that remains is real code from the same project.
  - *Dial up by composition:* place the task's program among other programs in one repository. Cheap, but
    unrelated filler is easy for an agent to ignore, so it understates the effect.

- **Longer ladders** (10–20 checkpoints) to fit a growth exponent with a usable interval.
- **Other languages.** The test contract is already language-neutral (a command line); the static metrics
  and the `bare`/`repomap` tools are Python-only.
- **Harbor export.** Emit linear chains as Harbor multi-step tasks so other labs can run them in their own
  infrastructure. The formats map one to one; forks do not.
- **Containerised agents.** Run the agent itself in a container with only the workspace mounted. Needs a
  long-lived token (`claude setup-token`) or an API key instead of the interactive login.

## Training

- **Cost-to-extend as a reward.** Train a small open model to write code or docs, rewarded by a low probe
  cost and zero if any stage fails. Every reward needs a full multi-stage episode, so start with one tiny
  ladder and a cheap fixed probe.
- **Reward hacking to watch for:** code that is tiny and fragile; docs that instruct the next agent to skip
  tests; docs that carry answers for a leaked next stage. The gate is passing all hidden tests, and stages
  must stay hidden.
