"""Context schemes (DESIGN.md section 5): what is left for the next agent and how it is delivered.

A scheme is a TOML file. Built-ins live in ``cdbench/schemes/builtin/``; more can be loaded from
directories given in an experiment (``scheme_paths``), on the command line, or in $CDB_SCHEMES_PATH.
Earlier paths win, so a user scheme can shadow a built-in of the same id.

    id = "notes"
    description = "..."
    doc_globs = ["AGENTS.md"]      # the scheme's artifacts: measured as docs, excluded from code churn
    delivery = "inject"            # inject: put them in the reader's prompt | discover: on disk, say nothing
    max_inject_tokens = 8000
    writer_prompt = "..."          # appended for the agent that finishes a stage (author, scribe)
    reader_prompt = "..."          # appended for the agent that starts the next one (when docs exist)
    tool = "..."                   # optional: a command substring that counts as using the scheme's tool
    [hooks]                        # argv lists; placeholders {repo} {python} {scheme_dir}; run from an empty dir
    post_stage = [...]             # run in the workspace after the writing agent finishes
    transform = [...]              # run on the tree the reader starts from, before the agent sees it
    [validate]                     # optional mechanical check of what the writer left
    kind = "json-map" | "max-lines" | "append-only"
    path = "MODULE_MAP.json"
    max_lines = 30
    repo_context = "remove"       # repository tasks only: "keep" leaves the developers' own agent context files

``stale:<id>`` (optionally ``stale:<id>+precedence``) is the same scheme with the reader seeing docs from
one stage earlier than the code; ``+precedence`` adds one sentence saying the code wins.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from ..util import PACKAGE_DIR, HarnessError, approx_tokens, canonical_json, matches_any, sha256_text

BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"
PRECEDENCE_SENTENCE = ("These notes may be out of date. Where they disagree with the code, the code is "
                       "correct.")
HOOK_TIMEOUT_S = 300
VALIDATE_KINDS = ("json-map", "max-lines", "append-only")


class SchemeError(HarnessError):
    pass


@dataclass(frozen=True)
class Scheme:
    id: str
    description: str = ""
    doc_globs: tuple[str, ...] = ()
    delivery: str = "discover"
    writer_prompt: str = ""
    reader_prompt: str = ""
    max_inject_tokens: int = 8000
    tool: str | None = None
    post_stage: tuple[str, ...] | None = None
    transform: tuple[str, ...] | None = None
    validate: dict | None = field(default=None, hash=False, compare=False)
    stale_by: int = 0
    precedence: bool = False
    base_id: str = ""
    source: str = ""
    repo_context: str = "remove"          # repository tasks: "keep" leaves the developers' AGENTS.md etc. (dev)

    @property
    def has_writer(self) -> bool:
        return bool(self.writer_prompt.strip()) or self.post_stage is not None

    @property
    def hook_only_writer(self) -> bool:
        return not self.writer_prompt.strip() and self.post_stage is not None

    def is_doc(self, path: str) -> bool:
        return matches_any(path, self.doc_globs)

    def sha(self) -> str:
        data = asdict(self)
        data.pop("source", None)
        if data.get("repo_context") == "remove":      # the default: keeps hashes of older schemes unchanged
            data.pop("repo_context")
        return sha256_text(canonical_json(data))[:16]


def scheme_search_path(extra: list[str | Path] | None = None) -> list[Path]:
    paths = [Path(p).expanduser().resolve() for p in (extra or [])]
    for entry in os.environ.get("CDB_SCHEMES_PATH", "").split(os.pathsep):
        if entry.strip():
            paths.append(Path(entry).expanduser().resolve())
    paths.append(BUILTIN_DIR)
    return paths


def _scheme_files(paths: list[Path]):
    for base in paths:
        if base.is_file() and base.suffix == ".toml":
            yield base
        elif base.is_dir():
            yield from sorted(base.glob("*.toml"))


def parse_scheme_file(path: Path) -> Scheme:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SchemeError(f"{path}: {exc}") from exc
    return scheme_from_dict(raw, source=str(path))


def scheme_from_dict(raw: dict, source: str = "") -> Scheme:
    allowed = {"id", "description", "doc_globs", "delivery", "writer_prompt", "reader_prompt",
               "max_inject_tokens", "tool", "hooks", "validate", "repo_context"}
    unknown = set(raw) - allowed
    if unknown:
        raise SchemeError(f"{source}: unknown scheme fields {sorted(unknown)}")
    sid = raw.get("id")
    if not sid or not isinstance(sid, str) or ":" in sid or "+" in sid:
        raise SchemeError(f"{source}: scheme needs a plain string id (no ':' or '+')")
    delivery = raw.get("delivery", "discover")
    if delivery not in ("inject", "discover"):
        raise SchemeError(f"{source}: delivery must be 'inject' or 'discover'")
    hooks = raw.get("hooks") or {}
    for name, argv in hooks.items():
        if name not in ("post_stage", "transform"):
            raise SchemeError(f"{source}: unknown hook {name!r}")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise SchemeError(f"{source}: hook {name} must be a non-empty list of strings")
    validate = raw.get("validate")
    if validate is not None:
        if validate.get("kind") not in VALIDATE_KINDS or not validate.get("path"):
            raise SchemeError(f"{source}: validate needs kind in {VALIDATE_KINDS} and a path")
    repo_context = raw.get("repo_context", "remove")
    if repo_context not in ("remove", "keep"):
        raise SchemeError(f"{source}: repo_context must be 'remove' or 'keep'")
    globs = raw.get("doc_globs") or []
    if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
        raise SchemeError(f"{source}: doc_globs must be a list of strings")
    return Scheme(
        id=sid, description=str(raw.get("description", "")), doc_globs=tuple(globs), delivery=delivery,
        writer_prompt=str(raw.get("writer_prompt", "")).strip(),
        reader_prompt=str(raw.get("reader_prompt", "")).strip(),
        max_inject_tokens=int(raw.get("max_inject_tokens", 8000)), tool=raw.get("tool") or None,
        post_stage=tuple(hooks["post_stage"]) if "post_stage" in hooks else None,
        transform=tuple(hooks["transform"]) if "transform" in hooks else None,
        validate=dict(validate) if validate else None, base_id=sid, source=source, repo_context=repo_context,
    )


def available_schemes(extra: list[str | Path] | None = None) -> dict[str, Scheme]:
    found: dict[str, Scheme] = {}
    for path in _scheme_files(scheme_search_path(extra)):
        scheme = parse_scheme_file(path)
        found.setdefault(scheme.id, scheme)
    return found


def resolve_scheme(name: str, extra: list[str | Path] | None = None) -> Scheme:
    """Resolve a scheme id, including the ``stale:<id>[+precedence]`` modifier."""
    if name.startswith("stale:"):
        rest = name[len("stale:"):]
        precedence = False
        if rest.endswith("+precedence"):
            rest, precedence = rest[: -len("+precedence")], True
        base = resolve_scheme(rest, extra)
        if base.stale_by:
            raise SchemeError(f"{name}: stale: cannot be nested")
        if not base.doc_globs:
            raise SchemeError(f"{name}: scheme {base.id!r} leaves no docs, so it cannot be stale")
        reader = base.reader_prompt
        if precedence:
            reader = (reader + "\n\n" + PRECEDENCE_SENTENCE).strip()
        return replace(base, id=name, stale_by=1, precedence=precedence, reader_prompt=reader, base_id=base.id)
    if "+" in name:
        raise SchemeError(f"{name}: '+precedence' is only valid with stale:")
    schemes = available_schemes(extra)
    if name not in schemes:
        raise SchemeError(f"unknown scheme {name!r}; available: {', '.join(sorted(schemes))}")
    return schemes[name]


# ---------------------------------------------------------------------- reader and writer sides

def doc_files(scheme: Scheme, files: dict[str, str]) -> dict[str, str]:
    return {path: text for path, text in sorted(files.items()) if scheme.is_doc(path)}


def injection_text(scheme: Scheme, files: dict[str, str]) -> str:
    """The block appended to the reader's prompt: reader prompt plus, for inject delivery, the docs."""
    docs = doc_files(scheme, files)
    if not docs or not (scheme.reader_prompt or scheme.delivery == "inject"):
        return ""
    parts = [scheme.reader_prompt] if scheme.reader_prompt else []
    if scheme.delivery == "inject":
        budget_chars = max(scheme.max_inject_tokens, 0) * 4
        for path, text in docs.items():
            if budget_chars <= 0:
                parts.append(f"[{path} not shown: injection budget exhausted; the file is on disk]")
                continue
            shown = text if len(text) <= budget_chars else text[:budget_chars]
            budget_chars -= len(shown)
            block = f"--- {path} ---\n{shown.rstrip()}\n"
            if len(shown) < len(text):
                block += f"[... truncated: {len(text) - len(shown)} more characters; the full file is on disk]\n"
            block += f"--- end of {path} ---"
            parts.append(block)
    return "\n\n".join(p for p in parts if p).strip()


def run_hook(scheme: Scheme, which: str, repo: Path) -> str:
    """Run a scheme hook on the repo; returns its output. Raises SchemeError on failure.

    Hooks run on the host, on agent-written code, so they never run *in* the repo: ``python -m`` would put
    the cwd first on sys.path and a ``json.py`` left by the agent would execute here. The cwd is an empty
    private directory and the repo is passed only as ``{repo}``; ``{python}`` hooks also get ``-P``.
    """
    argv = scheme.post_stage if which == "post_stage" else scheme.transform
    if argv is None:
        return ""
    scheme_dir = str(Path(scheme.source).parent) if scheme.source else ""
    values = {"repo": str(repo), "python": sys.executable, "scheme_dir": scheme_dir}
    try:
        command = [arg.format(**values) for arg in argv]
    except (KeyError, IndexError, ValueError) as exc:
        raise SchemeError(f"scheme {scheme.id}: bad {which} hook placeholder: {exc}") from exc
    if argv[0] == "{python}":
        command.insert(1, "-P")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(PACKAGE_DIR.parent), env.get("PYTHONPATH", "")]))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        with tempfile.TemporaryDirectory(prefix="cdb-hook-") as neutral:
            proc = subprocess.run(command, cwd=neutral, env=env, capture_output=True, text=True,
                                  timeout=HOOK_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise SchemeError(f"scheme {scheme.id}: {which} hook timed out after {HOOK_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise SchemeError(f"scheme {scheme.id}: {which} hook could not start: {exc}") from exc
    if proc.returncode != 0:
        raise SchemeError(f"scheme {scheme.id}: {which} hook exited {proc.returncode}: {proc.stderr.strip()[-400:]}")
    return proc.stdout + proc.stderr


def validate_docs(scheme: Scheme, start: dict[str, str], result: dict[str, str]) -> tuple[bool | None, list[str]]:
    """Mechanical check of the writer's artifact. (None, []) when the scheme defines no check."""
    rule = scheme.validate
    if not rule:
        return None, []
    path = rule["path"]
    if path not in result:
        return False, [f"{path} is missing"]
    text = result[path]
    kind = rule["kind"]
    if kind == "max-lines":
        limit = int(rule.get("max_lines", 30))
        count = sum(1 for line in text.splitlines() if line.strip())
        return (count <= limit), ([] if count <= limit else [f"{path} has {count} non-blank lines, limit {limit}"])
    if kind == "append-only":
        before = [line for line in start.get(path, "").splitlines() if line.strip()]
        after = iter(line for line in text.splitlines() if line.strip())
        missing = [line for line in before if not any(line == candidate for candidate in after)]
        return (not missing), ([f"{path}: {len(missing)} earlier lines were edited or removed"] if missing else [])
    if kind == "json-map":
        problems = check_module_map(text)
        return (not problems), problems
    return None, []


def check_module_map(text: str) -> list[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"not valid JSON: {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        return ["top level must be an object with a 'modules' list"]
    problems = []
    for i, mod in enumerate(data["modules"]):
        where = f"modules[{i}]"
        if not isinstance(mod, dict):
            problems.append(f"{where} is not an object")
            continue
        if not isinstance(mod.get("path"), str) or not mod.get("path"):
            problems.append(f"{where}.path must be a non-empty string")
        if not isinstance(mod.get("responsibility"), str):
            problems.append(f"{where}.responsibility must be a string")
        deps = mod.get("depends_on")
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            problems.append(f"{where}.depends_on must be a list of strings")
        points = mod.get("extension_points")
        if not isinstance(points, list) or not all(
                isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("how"), str)
                for p in points):
            problems.append(f"{where}.extension_points must be a list of {{name, how}} objects")
        inv = mod.get("invariants")
        if not isinstance(inv, list) or not all(isinstance(x, str) for x in inv):
            problems.append(f"{where}.invariants must be a list of strings")
    return problems[:20]


def inject_tokens(text: str) -> int:
    return approx_tokens(text) if text else 0
