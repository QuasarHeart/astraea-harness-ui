"""Local sandbox transport: maps PLE protocol requests to a host directory.

Only for local harness development. Not part of the harness codebase.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path
from typing import Any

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


_ROOT_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])(/.apps_data|/app/files|/filesystem|/workspace|/app|/tmp|/logs)"
    r"(?=/|$|[^A-Za-z0-9_/.])"
)


def translate_virtual_paths(text: str, sandbox: Path) -> str:
    """Translate virtual container roots in arbitrary text to host paths."""
    root = Path(sandbox).resolve()
    root_text = str(root)

    def repl(match: re.Match) -> str:
        return str(root / _ROOT_TARGETS[match.group(1)])

    # Preserve already-translated host paths so command translation followed
    # by Python shim translation cannot rewrite the sandbox root twice.
    parts = re.split(
        re.escape(root_text) + r"(?=/|$|[^A-Za-z0-9_.-])",
        text,
    )
    for index in range(0, len(parts), 2):
        parts[index] = _ROOT_RE.sub(repl, parts[index])
    return root_text.join(parts)


def _python_shim_bootstrap(shim: Path, temporary: Path | None = None) -> str:
    lines = [
        "import atexit as _astraea_atexit",
        "import os as _astraea_os",
        "import sys as _astraea_sys",
        f"_astraea_sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})",
        "from local_transport import install_python_import_hook as _astraea_install",
        "_astraea_install()",
    ]
    if temporary is not None:
        lines.append(f"_astraea_temp = {str(temporary)!r}")
        lines.append(
            "_astraea_atexit.register("
            "lambda: _astraea_os.path.exists(_astraea_temp) "
            "and _astraea_os.unlink(_astraea_temp))"
        )
    lines.append(f"_astraea_sys.executable = {str(shim)!r}")
    return "\n".join(lines) + "\n"


def install_python_import_hook() -> None:
    """Translate Python source loaded from inside the local sandbox."""
    sandbox_raw = os.environ.get("ASTRAEA_SANDBOX_ROOT")
    shim_raw = os.environ.get("ASTRAEA_PYTHON_SHIM")
    if not sandbox_raw:
        return
    if shim_raw:
        sys.executable = shim_raw
    if getattr(install_python_import_hook, "_installed", False):
        return
    from importlib.machinery import SourceFileLoader

    original = SourceFileLoader.get_data
    sandbox = Path(sandbox_raw).resolve()

    def get_data(loader: Any, path: str) -> bytes:
        data = original(loader, path)
        if not str(path).endswith(".py"):
            return data
        try:
            Path(path).resolve().relative_to(sandbox)
        except ValueError:
            return data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data
        return translate_virtual_paths(text, sandbox).encode("utf-8")

    SourceFileLoader.get_data = get_data
    install_python_import_hook._installed = True


def python_shim_main() -> int:
    """Python executable shim used by every sandbox subprocess."""
    real = os.environ.get("ASTRAEA_REAL_PYTHON") or sys.executable
    shim = Path(os.environ.get("ASTRAEA_PYTHON_SHIM") or sys.argv[0]).resolve()
    sandbox = Path(os.environ["ASTRAEA_SANDBOX_ROOT"]).resolve()
    args = sys.argv[1:]
    if not args:
        if sys.stdin.isatty():
            os.execv(real, [real])
        source = sys.stdin.read()
        code = _python_shim_bootstrap(shim) + translate_virtual_paths(source, sandbox)
        os.execv(real, [real, "-c", code])

    options: list[str] = []
    index = 0
    mode = "script"
    target: str | None = None
    rest: list[str] = []
    value_options = {"-W", "-X", "--check-hash-based-pycs"}
    while index < len(args):
        arg = args[index]
        if arg == "--":
            options.append(arg)
            index += 1
            break
        if arg == "-c":
            mode = "code"
            target = args[index + 1] if index + 1 < len(args) else ""
            rest = args[index + 2 :]
            break
        if arg == "-m":
            mode = "module"
            target = args[index + 1] if index + 1 < len(args) else ""
            rest = args[index + 2 :]
            break
        if arg.startswith("-"):
            options.append(arg)
            index += 1
            if arg in value_options and index < len(args):
                options.append(args[index])
                index += 1
            continue
        break

    if mode == "script":
        if index >= len(args):
            os.execv(real, [real, *options])
        raw = args[index]
        rest = args[index + 1 :]
        if raw == "-":
            source = sys.stdin.read()
            code = _python_shim_bootstrap(shim) + translate_virtual_paths(source, sandbox)
            exec_options = [option for option in options if option != "--"]
            os.execv(real, [real, *exec_options, "-c", code, *rest])
        script = Path(raw)
        if script.is_absolute():
            try:
                script.resolve().relative_to(sandbox)
            except ValueError:
                try:
                    script = sandbox_host_path(sandbox, raw)
                except ValueError:
                    pass
        else:
            script = Path.cwd() / script
        if not script.is_file():
            os.execv(real, [real, *options, raw, *rest])
        with tokenize.open(script) as handle:
            source = handle.read()
        translated = translate_virtual_paths(source, sandbox)
        fd, temporary = tempfile.mkstemp(
            prefix=".astraea-", suffix=".py", dir=script.parent
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_python_shim_bootstrap(shim, Path(temporary)) + translated)
        os.execv(real, [real, *options, temporary, *rest])

    if mode == "code":
        code = _python_shim_bootstrap(shim) + translate_virtual_paths(
            target or "", sandbox
        )
        os.execv(real, [real, *options, "-c", code, *rest])

    module_code = _python_shim_bootstrap(shim) + (
        "import runpy as _astraea_runpy\n"
        f"_astraea_sys.argv = [{(target or '')!r}, *{rest!r}]\n"
        f"_astraea_runpy.run_module({(target or '')!r}, run_name='__main__', alter_sys=True)\n"
    )
    os.execv(real, [real, *options, "-c", module_code])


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

    def _translate_command(self, command: str) -> str:
        return translate_virtual_paths(command, self.sandbox)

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
            out = re.sub(
                re.escape(host) + r"(?=/|$|[^A-Za-z0-9_.-])",
                root,
                out,
            )
        return out

    @staticmethod
    def _is_sensitive_env(key: str) -> bool:
        upper = key.upper()
        return upper.startswith(
            (
                "ASTRAEA_",
                "MODEL_",
                "OPENAI_",
                "ANTHROPIC_",
                "GEMINI_",
                "GOOGLE_",
                "AZURE_OPENAI_",
            )
        ) or any(marker in upper for marker in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))

    def _write_python_shim(self, directory: Path) -> dict[str, str]:
        real = Path(sys.executable).resolve()
        shim = directory / "python3"
        source = (
            f"#!{real}\n"
            "from local_transport import python_shim_main\n"
            "raise SystemExit(python_shim_main())\n"
        )
        for name in ("python3", "python"):
            target = directory / name
            target.write_text(source, encoding="utf-8")
            target.chmod(0o755)
        (directory / "sitecustomize.py").write_text(
            "from local_transport import install_python_import_hook\n"
            "install_python_import_hook()\n",
            encoding="utf-8",
        )
        return {
            "ASTRAEA_SANDBOX_ROOT": str(self.sandbox.resolve()),
            "ASTRAEA_PYTHON_SHIM": str(shim),
            "ASTRAEA_REAL_PYTHON": str(real),
            "PATH": os.pathsep.join(
                [
                    str(directory),
                    str(real.parent),
                    os.environ.get("PATH", ""),
                ]
            ),
            "PYTHONPATH": os.pathsep.join(
                [
                    str(directory),
                    str(Path(__file__).resolve().parent),
                    os.environ.get("PYTHONPATH", ""),
                ]
            ),
        }

    async def _exec(self, command: str, timeout: float) -> dict:
        translated = self._translate_command(command)
        loop = asyncio.get_running_loop()
        cwd = self.host_path("/app")
        if not cwd.is_dir():
            cwd = self.sandbox
        shim_dir = Path(tempfile.mkdtemp(prefix="astraea-python-"))

        def run() -> dict:
            try:
                proc = subprocess.Popen(
                    ["bash", "-c", translated],
                    cwd=str(cwd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    env={
                        **{
                            key: value
                            for key, value in os.environ.items()
                            if not self._is_sensitive_env(key)
                        },
                        **shim_env,
                        "PYTHONUNBUFFERED": "1",
                    },
                )
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    stdout, stderr = proc.communicate()
                    out = stdout.decode("utf-8", errors="replace") + stderr.decode(
                        "utf-8", errors="replace"
                    )
                    return {
                        "ok": False,
                        "exit_code": None,
                        "output": self._back(out),
                        "truncated": False,
                        "timed_out": True,
                    }
                out = stdout.decode("utf-8", errors="replace") + stderr.decode(
                    "utf-8", errors="replace"
                )
                out = self._back(out)
                truncated = len(out) > MAX_OUTPUT
                return {
                    "ok": proc.returncode == 0,
                    "exit_code": proc.returncode,
                    "output": out[:MAX_OUTPUT],
                    "truncated": truncated,
                    "timed_out": False,
                }
            except subprocess.TimeoutExpired as exc:
                output = (exc.output or b"").decode("utf-8", errors="replace") if exc.output else ""
                return {
                    "ok": False,
                    "exit_code": None,
                    "output": self._back(output),
                    "truncated": False,
                    "timed_out": True,
                }

        try:
            shim_env = self._write_python_shim(shim_dir)
            return await loop.run_in_executor(None, run)
        finally:
            shutil.rmtree(shim_dir, ignore_errors=True)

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
