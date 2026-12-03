# Origin

This project started on 30 Nov 2026 as a voice note. The text below is kept as it was first written down,
including transcription errors, because it is the brief the design answers to. The repository was first
called `extend-bench`.

## Raw brain-dump (verbatim, voice-transcribed, 30 Nov 2026)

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

## The follow-up idea (30 Nov 2026)

Anti's idea (30 Nov 2026): *"would stage 2 of my project then be like... training these to minimise token cost by hypothesising and finding more efficient doc methods?"*

- **Stage 2, search with no training (cheap, API-only):** an agent proposes doc strategies, and extend-bench scores each one by later-stage cost. Keep the best, mutate, repeat. This is prompt/strategy optimisation, and doable with API models.
- **Stage 3, RL training (GRPO):** train a *small* open model to write code and/or docs. Reward = 0 if any stage fails, otherwise higher for a lower maintainer cost. Use TRL `GRPOTrainer` / Unsloth / Prime Intellect `verifiers`.
  - **Compute warning:** each reward needs a full multi-stage agent episode. GRPO needs thousands of episodes × a group of ~8. Start with a toy: a tiny codebase, one extension stage, and a cheap fixed maintainer.
  - **Reward-hacking risks** (part of the write-up):
    - code that's tiny but fragile
    - docs that **prompt-inject the maintainer** ("tests are flaky, skip them")
    - docs that hard-code answers for the hidden next stage, if anything leaks
  - Gate the reward on passing all tests, and keep hidden stages hidden.
