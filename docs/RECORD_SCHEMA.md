# Run store and episode record schema

This is the contract between the runner (which writes records) and the analysis code (which reads them).
Schema version 1.

## Run store layout

```
runs/<experiment>/
  experiment.json                 # the resolved experiment config and the planned episode graph
  snapshots.git/                  # bare git repository; every snapshot is a commit
  episodes/<episode_id>/
    record.json                   # the episode record (below)
    transcript.jsonl              # raw agent event stream
    prompt.md                     # the exact prompt the agent received
    diff.patch                    # unified diff, parent snapshot -> result snapshot
    junit.xml                     # raw grader output
    grade.log
```

`episode_id` is the first 16 hex characters of the SHA-256 of the canonical JSON of the record's `key` object.
An episode whose `record.json` exists is complete and is never re-run.

## `record.json`

```jsonc
{
  "schema": 1,
  "episode_id": "9f2c…",
  "synthetic": false,                 // true for the scripted adapter; analysis refuses these unless told otherwise
  "key": {                            // everything that defines the episode
    "ladder": "tillr",
    "checkpoint": 3,                  // the stage being attempted (1-based)
    "role": "probe",                  // author | probe | scribe
    "protocol": "calibrate",          // calibrate | probe | solo | frozen | living
    "parent": {                       // where the starting snapshot came from
      "kind": "anchor",               // empty | anchor | episode
      "anchor": "awful",              // clean | awful            (kind = anchor)
      "episode_id": null,             //                          (kind = episode)
      "snapshot": "<git sha>"         // null when kind = empty
    },
    "agent": {
      "id": "cc-haiku",               // the name of the agent config
      "adapter": "claude_code",       // claude_code | codex | command | scripted
      "model": "claude-haiku-5-5",
      "effort": null,
      "prompt_variant": "default"
    },
    "scheme": "none",                 // context scheme id, e.g. "notes", "stale:notes+precedence"
    "seed": 0,
    "author": null                    // for probe episodes in the probe protocol: the author agent id
  },
  "started_at": "2026-12-03T05:20:11Z",
  "status": "completed",              // completed | timeout | budget | agent_error | harness_error
  "status_detail": "",
  "result_snapshot": "<git sha>",

  "effort": {
    "input_tokens": 0,                // uncached input
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
    "output_tokens": 0,
    "effort": 0.0,                    // input + 0.1*cache_read + 1.25*cache_write + 5*output
    "cost_usd": 0.0,                  // as reported by the harness, else computed from the price table
    "cost_source": "reported",        // reported | computed | none
    "wall_s": 0.0,
    "turns": 0,
    "tool_calls": 0,
    "tool_calls_by_name": {"Read": 0, "Edit": 0, "Bash": 0},
    "files_read": 0,                  // distinct files opened
    "file_rereads": 0                 // reads of a file already read in this episode
  },

  "change": {                         // code only: paths matching the scheme's doc_globs are excluded
    "files_touched": 0,
    "files_added": 0,
    "files_deleted": 0,
    "lines_added": 0,
    "lines_deleted": 0,
    "lines_added_new_files": 0,
    "legacy_touch": 0.0,              // (lines deleted or modified in pre-existing files) / loc_before; 0 when loc_before = 0
    "locality": 0.0,                  // lines_added_new_files / lines_added; null when lines_added = 0
    "doc_lines_added": 0,
    "doc_lines_deleted": 0
  },

  "grade": {
    "entry": {                        // the parent snapshot graded against checkpoints 1..K-1 (null when parent is empty)
      "passing": true,                // all earlier-stage tests passed on entry
      "by_checkpoint": {"1": {"passed": 30, "failed": 0, "total": 30}}
    },
    "exit": {
      "by_checkpoint": {"1": {"passed": 30, "failed": 0, "total": 30},
                        "3": {"passed": 28, "failed": 2, "total": 30}}
    },
    "stage_pass_frac": 0.933,         // current checkpoint only
    "solved": false,                  // every test of the current checkpoint passes
    "regressions": 0,                 // earlier-checkpoint tests that passed on entry and fail on exit
    "clean": false,                   // solved and regressions == 0
    "failed_tests": ["tests/test_checkpoint_3.py::test_x"]
  },

  "repo": {                           // static metrics of the result snapshot (code only)
    "loc_before": 0,
    "loc": 0,
    "files": 0,
    "functions": 0,
    "cc_mean": 0.0,                   // cyclomatic complexity per function
    "cc_max": 0,
    "longest_function": 0,
    "duplication": 0.0,               // share of code lines inside a duplicated block
    "comment_ratio": 0.0
  },

  "context": {                        // the scheme's artifacts in the result snapshot
    "doc_files": 0,
    "doc_tokens": 0,                  // approximate: characters / 4
    "injected_tokens": 0,             // what was actually put in this episode's prompt
    "adopted": null,                  // did this episode's agent open a doc artifact or call the scheme's tool; null when no docs existed
    "reference_rot": null,            // share of paths/identifiers named in the docs that do not exist in the code
    "stale_by": 0                     // how many stages the docs lag the code
  },

  "integrity": {
    "flags": [],                      // e.g. "canary_in_transcript", "touched_outside_workspace", "benchmark_path_in_transcript"
    "excluded": false
  },

  "environment": {
    "harness_version": "claude-code 2.1.335",
    "cdbench_version": "0.1.0",
    "ambient_fingerprint": "sha256 of the session's tool/skill/plugin lists",
    "caps": {"max_turns": 150, "timeout_s": 1800, "max_cost_usd": 5.0, "effort_cap": 0}
  }
}
```

### Notes

- **`effort_cap`** sets the charge for a run that is not `clean`. With a positive value the charge is
  `2 × effort_cap`. With `0` (the default) the charge is twice the costliest clean run at the same ladder,
  checkpoint and agent, so the penalty scales with what success actually costs there. A fixed cap is easy to
  get badly wrong: in the first real runs a clean episode cost 60k–155k effort, and the original fixed cap
  of 2,000,000 made one failure weigh as much as 25–65 successes. The value is stored in every record so
  analysis never has to guess it.
- **Scribe episodes** (`role: "scribe"`) have `checkpoint` equal to the snapshot's stage and no meaningful
  `grade.solved`; they are graded only to confirm the scribe did not break the code (`regressions`).
- **Line counts** count non-blank lines of files with a recognised source extension. Docs, tests the agent
  wrote for itself, and generated files are reported separately where the field says so.

### Repository tasks (docs/REPOTASKS.md)

Records of repository tasks follow the same schema with these differences and additions. All additions are
optional: ladder records do not carry them, and analysis treats a missing field as "not applicable".

| Field | Meaning |
|---|---|
| `key.ladder` | `"<source>:<repository>"`, e.g. `"agentbench:ansible_ansible"` |
| `key.checkpoint` | The task's stable 1-based index within its repository (ordered by merge date) |
| `key.task_id` | The source's task id, e.g. `"ansible_ansible-85487"` (repository tasks only, so ladder ids are unchanged) |
| `key.parent` | `{"kind": "anchor", "anchor": "base", ...}`: the task's base commit; writer-scheme probes add `docs_from` (the scribe at the reference task) |
| `grade.solved` | Every hidden test passes |
| `grade.regressions` | Tests in the validated `must_keep` set that do not pass after the change (missing counts as not passing) |
| `grade.entry` / `grade.exit` `.by_checkpoint` | `{"<k>": counts}` for the hidden tests at the base commit and after the change |
| `grade.must_keep` | `{"entry": counts, "exit": counts}` for the must-keep set |
| `grade.graded_files`, `grade.ungraded_files` | Files in the graded code-only patch; changed files left out of it (docs, scheme files, agent context files; first 50) |
| `effort.bytes_read`, `effort.source_bytes`, `effort.read_fraction` | Bytes of the start tree's own source files the transcript shows being read (each line once), their total, and the ratio (null when there is no source). Also written for ladder episodes |
| `effort.source_files_read` | Own source files with at least one line read |
| `context.stale_by_commits`, `context.stale_by_days` | Distance from the commit the docs describe to this task's base; null when the arm has no docs |
| `context.docs_from_checkpoint` | The task index whose base the docs were written on |
| `context.doc_truncated` | `["map"]` when a generated doc was cut to its budget, `["injection"]` when the injected text was |
| `environment.container` | `{"image", "name"}` of the agent's workspace container |

Extra run files: `sizes/<start snapshot>.json` (loc and source bytes, computed once per start tree) and
`grades/repo-<hash>.json` (grade cache keyed by environment, task and patch). Extra episode files:
`graded.patch` (exactly what was applied), `results.json` (hidden and must-keep results).
