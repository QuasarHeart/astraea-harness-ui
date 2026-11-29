from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from local_transport import MAX_READ_BYTES, LocalSandboxTransport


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
