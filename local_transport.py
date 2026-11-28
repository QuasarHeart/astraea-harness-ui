"""Local sandbox transport: maps PLE protocol requests to a host directory.

Only for local harness development. Not part of the harness codebase.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
from pathlib import Path

MAX_OUTPUT = 16 * 1024 * 1024

# Virtual container roots -> host directory names inside the sandbox.
ROOTS = ("/app", "/filesystem", "/workspace", "/.apps_data", "/tmp", "/logs")


class LocalSandboxTransport:
    """Implements the PLETransport surface against local files/subprocesses."""

    def __init__(self, sandbox: Path, observer=None) -> None:
        self.sandbox = Path(sandbox)
        self.observer = observer
        self.cancelled = asyncio.Event()
        self.cancel_reason: str | None = None
        self.requests: list[dict] = []

    def host_path(self, virtual: str) -> Path:
        if not virtual.startswith("/"):
            raise ValueError(f"relative path not supported: {virtual}")
        best = None
        for root in ROOTS:
            if (virtual == root or virtual.startswith(root + "/")) and (
                best is None or len(root) > len(best)
            ):
                best = root
        if best is None:
            raise ValueError(f"path outside sandbox roots: {virtual}")
        sandbox_root = self.sandbox.resolve()
        candidate = (sandbox_root / best.lstrip("/") / virtual[len(best):].lstrip("/")).resolve()
        if not candidate.is_relative_to(sandbox_root):
            raise ValueError(f"path escapes sandbox: {virtual}")
        return candidate

    _ROOT_RE = re.compile(r"(/.apps_data|/filesystem|/workspace|/app|/tmp|/logs)(?=/|$|[^A-Za-z0-9_/.])")

    def _translate_command(self, command: str) -> str:
        # Single pass so inserted host paths are never re-scanned.
        def repl(match: re.Match) -> str:
            root = match.group(1)
            return str(self.sandbox / root.lstrip("/"))
        return self._ROOT_RE.sub(repl, command)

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
        truncated = len(data) > 4 * 1024 * 1024
        if truncated:
            data = data[: 4 * 1024 * 1024]
        return {
            "ok": True,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "size": len(data),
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
        # Map host paths in command output back to virtual container paths,
        # so the model never sees (or acts on) sandbox host paths.
        for root, name in (("/app", "app"), ("/filesystem", "filesystem"),
                           ("/workspace", "workspace"), ("/.apps_data", ".apps_data"),
                           ("/tmp", "tmp"), ("/logs", "logs")):
            host = str(self.sandbox / name)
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
        loop = asyncio.get_running_loop()
        def run() -> dict:
            try:
                proc = subprocess.run(
                    ["bash", "-c", translated],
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
                        # The sandbox's python3 must be the Kaggle conda env
                        # (rich stack: pandas/openpyxl/scipy/ifcopenshell),
                        # not the conda base that happens to be first on PATH.
                        "PATH": os.pathsep.join(
                            [
                                "/home/yys/miniconda3/envs/kaggle/bin",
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
                return {
                    "exit_code": None,
                    "output": (exc.output or b"").decode("utf-8", errors="replace") if exc.output else "",
                    "truncated": False,
                    "timed_out": True,
                }
        return await loop.run_in_executor(None, run)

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
