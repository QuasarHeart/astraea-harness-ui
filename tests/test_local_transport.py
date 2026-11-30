from __future__ import annotations

import asyncio
import base64
import sys
import time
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


def test_exec_translates_python_source_in_compound_command(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    output = tmp_path / "app" / "output"
    output.mkdir()
    (output / "build.py").write_text(
        "from pathlib import Path\n"
        "Path('/app/files/compound.txt').write_text('ok')\n"
        "print('compound-ok')\n",
        encoding="utf-8",
    )
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {
                "type": "exec",
                "command": "cd /app && python3 output/build.py | tail -1",
            }
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "compound-ok"
    assert (tmp_path / "app" / "files" / "compound.txt").read_text() == "ok"


def test_exec_translates_nested_python_subprocess(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    output = tmp_path / "app" / "output"
    output.mkdir()
    (output / "inner.py").write_text(
        "from pathlib import Path\n"
        "Path('/app/files/nested.txt').write_text('nested')\n",
        encoding="utf-8",
    )
    (output / "outer.py").write_text(
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '/app/output/inner.py'], check=True)\n"
        "print('nested-ok')\n",
        encoding="utf-8",
    )
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {"type": "exec", "command": "cd /app && python3 output/outer.py"}
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "nested-ok"
    assert (tmp_path / "app" / "files" / "nested.txt").read_text() == "nested"


def test_exec_translates_python_inline_code(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {
                "type": "exec",
                "command": (
                    "python3 -c \"from pathlib import Path; "
                    "Path('/app/files/inline.txt').write_text('ok'); print('inline-ok')\""
                ),
            }
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "inline-ok"
    assert (tmp_path / "app" / "files" / "inline.txt").read_text() == "ok"


def test_exec_translates_imported_local_module(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    output = tmp_path / "app" / "output"
    output.mkdir()
    (output / "helper.py").write_text(
        "from pathlib import Path\n"
        "Path('/app/files/imported.txt').write_text('imported')\n",
        encoding="utf-8",
    )
    (output / "main.py").write_text(
        "import helper\nprint('import-ok')\n", encoding="utf-8"
    )
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {"type": "exec", "command": "cd /app && python3 output/main.py"}
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "import-ok"
    assert (tmp_path / "app" / "files" / "imported.txt").read_text() == "imported"


def test_exec_translates_python_module(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    (tmp_path / "app" / "mymodule.py").write_text(
        "from pathlib import Path\n"
        "Path('/app/files/module.txt').write_text('module')\n"
        "print('module-ok')\n",
        encoding="utf-8",
    )
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {"type": "exec", "command": "cd /app && python3 -m mymodule"}
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "module-ok"
    assert (tmp_path / "app" / "files" / "module.txt").read_text() == "module"


def test_output_path_restoration_does_not_rewrite_host_prefixes(tmp_path: Path) -> None:
    transport = LocalSandboxTransport(tmp_path)

    restored = transport._back(
        f"{tmp_path}/app2/keep.txt {tmp_path}/app/files/report.txt"
    )

    assert restored == f"{tmp_path}/app2/keep.txt /app/files/report.txt"


def test_exec_translates_python_stdin_source(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {
                "type": "exec",
                "command": (
                    "python3 - <<'PY'\n"
                    "from pathlib import Path\n"
                    "Path('/app/files/stdin.txt').write_text('stdin')\n"
                    "print('stdin-ok')\n"
                    "PY"
                ),
            }
        )
    )

    assert result["exit_code"] == 0
    assert result["output"].strip() == "stdin-ok"
    assert (tmp_path / "app" / "files" / "stdin.txt").read_text() == "stdin"


def test_exec_timeout_kills_child_process_group(tmp_path: Path) -> None:
    (tmp_path / "app" / "files").mkdir(parents=True)
    transport = LocalSandboxTransport(tmp_path)

    result = asyncio.run(
        transport.request(
            {
                "type": "exec",
                "command": (
                    "(sleep 1; echo leaked > /app/files/leak.txt) & "
                    "sleep 10"
                ),
                "timeout_sec": 0.2,
            }
        )
    )
    time.sleep(1.2)

    assert result["timed_out"] is True
    assert result["ok"] is False
    assert not (tmp_path / "app" / "files" / "leak.txt").exists()


def test_file_tools_reject_symlink_escape(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    world = sandbox / "app" / "files"
    world.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (world / "link.txt").symlink_to(outside)
    transport = LocalSandboxTransport(sandbox)

    read_result = asyncio.run(
        transport.request({"type": "read_file", "path": "/app/files/link.txt"})
    )
    write_result = asyncio.run(
        transport.request(
            {
                "type": "write_file",
                "path": "/app/files/link.txt",
                "content_b64": base64.b64encode(b"changed").decode("ascii"),
            }
        )
    )

    assert read_result["ok"] is False
    assert write_result["ok"] is False
    assert outside.read_text(encoding="utf-8") == "secret"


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


def test_stage_sandbox_rejects_task_id_path_traversal(tmp_path: Path) -> None:
    import server

    with pytest.raises(ValueError, match="unsafe task id"):
        server.stage_sandbox("../outside", tmp_path / "run")
    assert server.safe_task_id("data-center-site-model") is True
    assert server.safe_task_id("../outside") is False
    assert server.safe_task_id("a/b") is False
