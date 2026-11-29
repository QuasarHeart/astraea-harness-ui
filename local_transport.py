"""Local sandbox transport: maps PLE protocol requests to a host directory.

Only for local harness development. Not part of the harness codebase.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_OUTPUT = 16 * 1024 * 1024
MAX_READ_BYTES = 10 * 1024 * 1024

# Virtual container roots -> host directories inside the sandbox.  The three
# world-facing aliases intentionally share one canonical tree so writes through
# /app/files, /filesystem, and /workspace cannot diverge.
ROOTS = ("/app/files", "/app", "/filesystem", "/workspace", "/.apps_data", "/tmp", "/logs")
_ROOT_TARGETS = {
    "/app/files": "app/files",
    "/app": "app",
    "/filesystem": "app/files",
    "/workspace": "app/files",
    "/.apps_data": ".apps_data",
    "/tmp": "tmp",
    "/logs": "logs",
}
_CANONICAL_ROOTS = (
    ("/app/files", "app/files"),
    ("/app", "app"),
    ("/.apps_data", ".apps_data"),
    ("/tmp", "tmp"),
    ("/logs", "logs"),
)


def sandbox_host_path(sandbox: Path, virtual: str) -> Path:
    """Map a virtual absolute path without following links during export."""
    if not virtual.startswith("/") or "\x00" in virtual:
        raise ValueError(f"unsafe container path: {virtual!r}")
    if ".." in virtual.split("/"):
        raise ValueError(f"unsafe container path: {virtual!r}")
    best = None
    for root in ROOTS:
        if (virtual == root or virtual.startswith(root + "/")) and (
            best is None or len(root) > len(best)
        ):
            best = root
    if best is None:
        raise ValueError(f"path outside sandbox roots: {virtual}")
    sandbox_root = Path(sandbox).resolve()
    remainder = virtual[len(best) :].lstrip("/")
    candidate = sandbox_root / _ROOT_TARGETS[best] / remainder
    if not candidate.resolve().is_relative_to(sandbox_root):
        raise ValueError(f"path escapes sandbox: {virtual}")
    return candidate


class LocalSandboxTransport:
    """Implements the PLETransport surface against local files/subprocesses."""

    def __init__(self, sandbox: Path, observer=None) -> None:
        self.sandbox = Path(sandbox)
        self.observer = observer
        self.cancelled = asyncio.Event()
        self.cancel_reason: str | None = None
        self.requests: list[dict] = []

    def host_path(self, virtual: str) -> Path:
        return sandbox_host_path(self.sandbox, virtual)

    _ROOT_RE = re.compile(
        r"(?<![A-Za-z0-9_:/])(/.apps_data|/app/files|/filesystem|/workspace|/app|/tmp|/logs)"
        r"(?=/|$|[^A-Za-z0-9_/.])"
    )

    def _translate_command(self, command: str) -> str:
        # Single pass so inserted host paths are never re-scanned.
        def repl(match: re.Match) -> str:
            root = match.group(1)
            return str(self.sandbox / _ROOT_TARGETS[root])

        return self._ROOT_RE.sub(repl, command)

    @staticmethod
    def _python_script_path(command: str) -> str | None:
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        if len(tokens) < 2 or Path(tokens[0]).name not in {"python", "python3"}:
            return None
        script = tokens[1]
        return script if script.endswith(".py") else None

    def _prepare_python_script(
        self, command: str, translated: str
    ) -> tuple[str, Path | None]:
        script = self._python_script_path(command)
        if script is None:
            return translated, None
        try:
            source = (
                self.host_path(script)
                if script.startswith("/")
                else self.host_path("/app") / script
            )
        except ValueError:
            return translated, None
        if not source.is_file():
            return translated, None
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            suffix=".py",
            prefix=".astraea-",
            dir=source.parent,
            delete=False,
        ) as handle:
            handle.write(self._translate_command(source.read_text(encoding="utf-8")))
            temporary = Path(handle.name)
        if script.startswith("/"):
            translated = translated.replace(str(source), str(temporary), 1)
        else:
            translated = translated.replace(script, shlex.quote(str(temporary)), 1)
        return translated, temporary

    async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
        if self.cancelled.is_set():
            raise RuntimeError(f"cancelled: {self.cancel_reason}")
        self.requests.append(payload)
        kind = payload.get("type")
        if kind == "exec":
            return await self._exec(payload.get("command", ""), float(payload.get("timeout_sec") or 60))
        if kind == "read_file":
            return await asyncio.to_thread(self._read, payload["path"])
        if kind == "write_file":
            return await asyncio.to_thread(
                self._write, payload["path"], payload.get("content_b64", ""), bool(payload.get("append", False))
            )
        if kind == "http":
            return {"ok": False, "error": "MCP not available in local sandbox mode"}
        return {"ok": False, "error": f"unsupported request type: {kind}"}

    def _read(self, path: str) -> dict:
        try:
            host = self.host_path(path)
            data = host.read_bytes()
        except FileNotFoundError:
            return {"ok": False, "error": f"No such file: {path}"}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        size = len(data)
        truncated = size > MAX_READ_BYTES
        if truncated:
            data = data[:MAX_READ_BYTES]
        return {
            "ok": True,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "size": size,
            "truncated": truncated,
        }

    def _write(self, path: str, content_b64: str, append: bool) -> dict:
        try:
            host = self.host_path(path)
            host.parent.mkdir(parents=True, exist_ok=True)
            data = base64.b64decode(content_b64 or "")
            with host.open("ab" if append else "wb") as handle:
                handle.write(data)
            return {"ok": True, "size": len(data)}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def _back(self, out: str) -> str:
        # Map host paths in command output back to canonical virtual container
        # paths, so the model never sees sandbox host paths.
        mappings = [
            (str(self.sandbox / name), root) for root, name in _CANONICAL_ROOTS
        ]
        for host, root in sorted(mappings, key=lambda item: len(item[0]), reverse=True):
            out = out.replace(host + "/", root + "/")
            out = out.replace(host, root)
        return out

    @staticmethod
    def _is_sensitive_env(key: str) -> bool:
        upper = key.upper()
        return upper.startswith("ASTRAEA_") or any(
            marker in upper for marker in ("API_KEY", "TOKEN", "SECRET", "PASSWORD")
        )

    async def _exec(self, command: str, timeout: float) -> dict:
        translated = self._translate_command(command)
        translated, temporary_script = self._prepare_python_script(command, translated)
        loop = asyncio.get_running_loop()
        cwd = self.host_path("/app")
        if not cwd.is_dir():
            cwd = self.sandbox

        def run() -> dict:
            try:
                proc = subprocess.run(
                    ["bash", "-c", translated],
                    cwd=str(cwd),
                    capture_output=True,
                    check=False,
                    timeout=timeout,
                    env={
                        **{
                            key: value
                            for key, value in os.environ.items()
                            if not self._is_sensitive_env(key)
                        },
                        "PYTHONUNBUFFERED": "1",
                        # Use the same Python environment as the UI server so
                        # sandbox commands see its installed engineering stack.
                        "PATH": os.pathsep.join(
                            [
                                str(Path(sys.executable).resolve().parent),
                                os.environ.get("PATH", ""),
                            ]
                        ),
                    },
                )
                out = proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode(
                    "utf-8", errors="replace"
                )
                out = self._back(out)
                truncated = len(out) > MAX_OUTPUT
                return {
                    "exit_code": proc.returncode,
                    "output": out[:MAX_OUTPUT],
                    "truncated": truncated,
                    "timed_out": False,
                }
            except subprocess.TimeoutExpired as exc:
                output = (exc.output or b"").decode("utf-8", errors="replace") if exc.output else ""
                return {
                    "exit_code": None,
                    "output": self._back(output),
                    "truncated": False,
                    "timed_out": True,
                }

        try:
            return await loop.run_in_executor(None, run)
        finally:
            if temporary_script is not None:
                temporary_script.unlink(missing_ok=True)

    async def usage(self, model: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0) -> None:
        pass

    async def log(self, text: str) -> None:
        pass

    async def done(self, final_message: str) -> None:
        pass

    async def error(self, message: str) -> None:
        pass

    async def close(self) -> None:
        pass
