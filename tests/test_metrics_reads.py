from cdbench.agents.base import ToolCall
from cdbench.metrics import file_reads


def test_shell_reads_are_counted_for_every_adapter():
    calls = [
        ToolCall("Bash", {"command": "cat stockroom.py store/ledger.py"}, "1"),
        ToolCall("Bash", {"command": "/usr/bin/zsh -lc 'cat stockroom.py'"}, "2"),          # codex wrapping
        ToolCall("Bash", {"command": "/bin/sh -lc \"sed -n '1,40p' store/ledger.py && ls\""}, "3"),
        ToolCall("Bash", {"command": "python3 stockroom.py report && grep -n foo stockroom.py"}, "4"),
        ToolCall("Read", {"file_path": "/ws/stockroom.py"}, "5"),
        ToolCall("Bash", {"command": "cat <<'EOF' > new.py\nx = 1\nEOF"}, "6"),             # a write, not a read
    ]
    distinct, rereads, per_file = file_reads(calls, "/ws")
    assert per_file == {"stockroom.py": 3, "store/ledger.py": 2}
    assert (distinct, rereads) == (2, 3)
