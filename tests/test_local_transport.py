from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from local_transport import MAX_READ_BYTES, LocalSandboxTransport, sandbox_host_path


def _write(sandbox: Path, data: bytes) -> Path:
    target = sandbox / "app" / "large.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    return target


def test_read_returns_complete_file_up_to_protocol_limit(tmp_path: Path) -> None:
    data = b"x" * (5 * 1024 * 1024)
    _write(tmp_path, data)
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(transport.request({"type": "read_file", "path": "/app/large.bin"}))

    assert result["ok"] is True
    assert result["truncated"] is False
    assert result["size"] == len(data)
    assert base64.b64decode(result["content_b64"]) == data


def test_read_reports_original_size_when_protocol_limit_is_exceeded(tmp_path: Path) -> None:
    data = b"x" * (MAX_READ_BYTES + 1)
    _write(tmp_path, data)
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(transport.request({"type": "read_file", "path": "/app/large.bin"}))

    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["size"] == len(data)
    assert len(base64.b64decode(result["content_b64"])) == MAX_READ_BYTES


def test_world_aliases_share_one_canonical_tree(tmp_path: Path) -> None:
    transport = LocalSandboxTransport(tmp_path)
    payload = {
        "type": "write_file",
        "path": "/filesystem/report.txt",
        "content_b64": base64.b64encode(b"shared").decode("ascii"),
    }

    assert asyncio.run(transport.request(payload))["ok"] is True
    for path in ("/app/files/report.txt", "/workspace/report.txt"):
        result = asyncio.run(transport.request({"type": "read_file", "path": path}))
        assert base64.b64decode(result["content_b64"]) == b"shared"
    assert transport.host_path("/filesystem/report.txt") == (
        tmp_path / "app" / "files" / "report.txt"
    )


def test_exec_uses_app_cwd_and_translates_python_source_paths(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    (tmp_path / "tmp").mkdir()
    script = tmp_path / "tmp" / "generate.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('/app/files/generated.txt').write_text('ok')\n"
        "print(Path.cwd())\n"
        "print(Path('/filesystem/generated.txt').read_text())\n",
        encoding="utf-8",
    )
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request({"type": "exec", "command": "python3 /tmp/generate.py"})
    )

    assert result["exit_code"] == 0
    assert result["output"].splitlines() == ["/app", "ok"]
    assert (tmp_path / "app" / "files" / "generated.txt").read_text() == "ok"
    assert not list((tmp_path / "tmp").glob(".astraea-*.py"))


def test_stage_sandbox_keeps_one_writable_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server

    tasks = tmp_path / "tasks"
    world = tasks / "generic" / "environment" / "filesystem"
    world.mkdir(parents=True)
    (world / "input.txt").write_text("input", encoding="utf-8")
    monkeypatch.setattr(server, "TASKS_DIR", tasks)

    sandbox = server.stage_sandbox("generic", tmp_path / "run")

    assert (sandbox / "app" / "files" / "input.txt").read_text() == "input"
    assert (sandbox / "filesystem").is_symlink()
    assert (sandbox / "workspace").is_symlink()
    assert sandbox_host_path(sandbox, "/filesystem/input.txt") == (
        sandbox / "app" / "files" / "input.txt"
    )
