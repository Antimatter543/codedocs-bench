"""AGENTbench (eth-sri/agentbench on Hugging Face; harness github.com/eth-sri/agentbench, MIT).

From "Evaluating AGENTS.md" (arXiv 2602.11988). 138 tasks from 12 Python repositories. Each row carries the
base commit, a problem statement, the reference change (``clean_pr_patch``), generated test files that must
pass after the change (``test_file_names`` / ``test_file_contents``, run by ``test_file_runner`` which writes
``pr_test_results.json``), and the repository's own suite (``repo_test_runner`` writing ``test_results.json``)
with the results it gave after the reference change (``repo_test_after_pr_patch``).

How their harness grades (src/agentbench/benchmarks/agentbench.py at da299c4, read 3 Dec 2026): start the
image, ``git checkout <base>; git reset --hard``, run ``setup_commands`` (each in its own ``bash -lc``, as root,
with the host network), apply the patch with ``git apply``, write ``run_tests.py`` and run the repository suite,
then write the test files and ``run_pr_tests.py`` and run them. Resolved = every entry of
``pr_test_results.json`` is true, and no repository test that was true after the reference change is false now
(a test missing from the new run counts as passing there). We grade natively with the same files and commands;
differences are listed in docs/REPOTASKS.md.

The dataset is fetched at run time into the cache at a pinned revision and converted once to JSON lines.
Converting needs ``pyarrow`` (``pip install -e '.[repotasks]'``); reading the converted file does not.

Licence: the dataset card carries no licence (checked at the pinned revision). The harness is MIT. Tasks are
derived from public repositories under their own licences. Nothing from the dataset is committed here.
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

from . import RepoTask, RepoTaskError, TestSpec, cache_root

DATASET = "eth-sri/agentbench"
REVISION = "82c4b95db706965e82736ef5fe8404be3c0f79ba"     # main on 3 Dec 2026 (last modified 24 Feb 2026)
PARQUET = "data/train-00000-of-00001.parquet"
REPO_PATH = "/testbed"
LICENCE_NOTE = ("eth-sri/agentbench: no licence on the dataset card (checked at revision "
                f"{REVISION[:12]}); harness MIT; task content derives from each repository's own licence.")


def _url(revision: str) -> str:
    return f"https://huggingface.co/datasets/{DATASET}/resolve/{revision}/{PARQUET}"


def _json_dict(value) -> dict[str, bool]:
    """repo_test_after_pr_patch is stored as a JSON string (sometimes a Python repr)."""
    if isinstance(value, dict):
        return {str(k): bool(v) for k, v in value.items() if v is not None}
    if not value:
        return {}
    try:
        data = json.loads(value)
    except json.JSONDecodeError:
        import ast
        try:
            data = ast.literal_eval(value)
        except (ValueError, SyntaxError) as exc:
            raise RepoTaskError(f"unreadable repo_test_after_pr_patch: {exc}") from exc
    return {str(k): bool(v) for k, v in data.items() if v is not None}


def task_from_row(row: dict, index: int) -> RepoTask:
    names = list(row.get("test_file_names") or [])
    contents = list(row.get("test_file_contents") or [])
    if len(names) != len(contents):
        raise RepoTaskError(f"{row.get('instance_id')}: test_file_names and test_file_contents differ in length")
    hidden_files = dict(zip(names, contents))
    # The runner is written last, as their harness does: one task lists run_pr_tests.py among its test files.
    hidden_files["run_pr_tests.py"] = row["test_file_runner"]
    return RepoTask(
        id=row["instance_id"], source="agentbench", repository=row["repo"], index=index,
        image=row["docker_image"], repo_path=REPO_PATH, base_commit=row["base_sha"],
        problem_statement=row["problem_description"],
        hidden=TestSpec(files=hidden_files, commands=tuple(row.get("test_commands") or ()),
                        results_path="pr_test_results.json"),
        regression=TestSpec(files={"run_tests.py": row["repo_test_runner"]},
                            commands=tuple(row.get("repo_test_commands") or ()), results_path="test_results.json"),
        keep_passing=_json_dict(row.get("repo_test_after_pr_patch")),
        gold_patch=row["clean_pr_patch"], setup_commands=tuple(row.get("setup_commands") or ()),
        date=row.get("merged_at") or row.get("created_at") or "", url=row.get("url") or "",
        extra={"title": row.get("title"), "is_suitable": row.get("is_suitable"),
               "needs_manual_review": row.get("needs_manual_review"), "key_files": row.get("key_files")},
    )


def index_rows(rows: list[dict]) -> list[RepoTask]:
    """1-based index per repository, ordered by merge date then id: stable for a pinned revision."""
    out: list[RepoTask] = []
    by_repo: dict[str, list[dict]] = {}
    for row in rows:
        by_repo.setdefault(row["repo"], []).append(row)
    for repo in sorted(by_repo):
        ordered = sorted(by_repo[repo], key=lambda r: (r.get("merged_at") or r.get("created_at") or "", r["instance_id"]))
        out += [task_from_row(row, i) for i, row in enumerate(ordered, start=1)]
    return out


class AgentBenchSource:
    name = "agentbench"

    def __init__(self, revision: str | None = None, cache: Path | None = None):
        self.revision = revision or os.environ.get("CDB_AGENTBENCH_REVISION", REVISION)
        self.dir = Path(cache or cache_root() / "agentbench" / self.revision)
        self._tasks: list[RepoTask] | None = None

    @property
    def jsonl(self) -> Path:
        return self.dir / "tasks.jsonl"

    def licence_note(self) -> str:
        return LICENCE_NOTE

    def fetch(self) -> Path:
        """Download the parquet file at the pinned revision and convert it to JSON lines (once)."""
        if self.jsonl.is_file():
            return self.jsonl
        self.dir.mkdir(parents=True, exist_ok=True)
        parquet = self.dir / "train.parquet"
        if not parquet.is_file():
            tmp = parquet.with_suffix(".part")
            try:
                with urllib.request.urlopen(_url(self.revision), timeout=120) as resp, open(tmp, "wb") as out:
                    while chunk := resp.read(1 << 20):
                        out.write(chunk)
            except OSError as exc:
                raise RepoTaskError(f"could not download {DATASET}@{self.revision[:12]}: {exc}") from exc
            tmp.replace(parquet)
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RepoTaskError("converting the AGENTbench parquet file needs pyarrow: "
                                "pip install -e '.[repotasks]'") from exc
        rows = pq.read_table(parquet).to_pylist()
        tmp = self.jsonl.with_suffix(".part")
        with open(tmp, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        tmp.replace(self.jsonl)
        return self.jsonl

    def rows(self) -> list[dict]:
        path = self.fetch()
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def tasks(self) -> list[RepoTask]:
        if self._tasks is None:
            self._tasks = index_rows(self.rows())
        return self._tasks
