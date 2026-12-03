"""Prompt assembly. The exact prompt of every episode is saved as prompt.md beside its record.

Author / probe:  preamble [+ maintained sentence] [+ reader block] + task spec + environment [+ writer block]
Scribe:          scribe preamble + writer block

The reader block (scheme reader prompt and, for inject delivery, the docs) appears only when the starting
tree has doc files. The writer block appears only for roles that finish a stage (author, scribe).
"""

from __future__ import annotations

from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent


def _part(name: str) -> str:
    return (PROMPT_DIR / name).read_text(encoding="utf-8").strip()


def assemble(*, role: str, spec: str | None, entry_file: str, prompt_variant: str, reader_block: str,
             writer_prompt: str, environment: str | None = None) -> str:
    if role == "scribe":
        if not writer_prompt.strip():
            raise ValueError("a scribe prompt needs the scheme's writer prompt")
        return _part("scribe.md") + "\n\n" + writer_prompt.strip() + "\n"
    parts = [_part("preamble.md")]
    if prompt_variant == "maintained":
        parts.append(_part("maintained.md"))
    if reader_block.strip():
        parts.append(reader_block.strip())
    parts.append("## Task\n\n" + (spec or "").strip())
    parts.append(environment.strip() if environment else
                 _part("environment.md").format(entry_file=entry_file, entry_command=f"python3 {entry_file}"))
    if role == "author" and writer_prompt.strip():
        parts.append(writer_prompt.strip())
    return "\n\n".join(parts) + "\n"
