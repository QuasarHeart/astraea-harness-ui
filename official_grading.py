"""Official PLE artifact export and isolated verifier grading for the local UI.

The Agent never imports this module.  After a local run, the UI snapshots the
task's declared deliverables, exports only new/modified files in the official
artifacts layout, and invokes ``ple/eval/run.py --artifacts``.  The official
runner replays those files into a fresh task container and runs the original
verifier; no score is computed in this module.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parent
PLE_ROOT = WORKSPACE / "ple"
TASKS_DIR = WORKSPACE / "ple-dev-tasks" / "tasks"
DEV_SET_FILE = PLE_ROOT / "eval" / "dev_set.yaml"
LOCAL_ENV_FILE = WORKSPACE / "local.env"
BASELINE_FILE = "deliverable-baseline.json"
GRADING_DIRNAME = "grading"
SUMMARY_FILE = "official-grade.json"

# Virtual container roots supported by LocalSandboxTransport.  Grading keeps
# these in sync so collect hooks and deliverable snapshots use the same map.
SANDBOX_ROOTS = ("/app", "/filesystem", "/workspace", "/.apps_data", "/tmp", "/logs")
JUDGE_GRADING = frozenset({"rubric", "checks-judge"})


class GradingError(RuntimeError):
    """A local artifact/export/verifier failure, never an Agent failure."""


@dataclasses.dataclass(frozen=True)
class TaskSpec:
    id: str
    grading: str
    deliverables: tuple[str, ...]
    final_message: bool

    @property
    def needs_judge(self) -> bool:
        return self.grading in JUDGE_GRADING


@dataclasses.dataclass
class ExportResult:
    task: TaskSpec
    entry: Path
    artifacts: Path
    official_out: Path
    changed_files: list[str]
    deleted_files: list[str]
    skipped: list[dict[str, str]]
    collect_hooks: list[dict[str, Any]]
    review_lines: list[str]
    warnings: list[str]
    _staging: tempfile.TemporaryDirectory[str] | None = dataclasses.field(
        default=None, repr=False
    )

    @property
    def staging_dir(self) -> Path | None:
        return Path(self._staging.name) if self._staging is not None else None

    @property
    def evaluator_entry(self) -> Path:
        staging = self.staging_dir
        return staging / "entry" if staging is not None else self.entry

    @property
    def evaluator_out(self) -> Path:
        staging = self.staging_dir
        return staging / "official" if staging is not None else self.official_out

    @property
    def evaluator_log(self) -> Path:
        staging = self.staging_dir
        return staging / "grader.log" if staging is not None else self.official_out / "grader.log"

    def cleanup_staging(self) -> None:
        if self._staging is not None:
            self._staging.cleanup()
            self._staging = None


def _ple_modules() -> tuple[Any, Any, Any]:
    """Loads the official kit modules only in the post-Agent grading stage."""
    if not (PLE_ROOT / "kit" / "capture.py").is_file():
        raise GradingError(f"official PLE kit not found: {PLE_ROOT}")
    if str(PLE_ROOT) not in sys.path:
        sys.path.insert(0, str(PLE_ROOT))
    try:
        from kit import artifacts, capture, export  # type: ignore[import-not-found]
    except ImportError as exc:
        raise GradingError(f"official PLE kit could not be loaded: {exc}") from exc
    return artifacts, capture, export


def load_task_specs() -> dict[str, TaskSpec]:
    """Reads the official dev-set contract, not task-specific UI metadata."""
    try:
        data = yaml.safe_load(DEV_SET_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise GradingError(f"cannot read official dev set {DEV_SET_FILE}: {exc}") from exc
    specs: dict[str, TaskSpec] = {}
    for row in data.get("tasks") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        task_id = str(row["id"])
        grading = str(row.get("grading", "checks"))
        specs[task_id] = TaskSpec(
            id=task_id,
            grading=grading,
            deliverables=tuple(str(p) for p in row.get("deliverables") or []),
            final_message=bool(row.get("final_message", grading == "rubric")),
        )
    return specs


def load_task_spec(task_id: str) -> TaskSpec:
    try:
        return load_task_specs()[task_id]
    except KeyError as exc:
        raise GradingError(
            f"task {task_id!r} is not in the official dev set; offline official "
            "grading is unavailable"
        ) from exc


def _virtual_host_path(sandbox: Path, virtual: str) -> Path:
    """Maps a virtual absolute path using the local transport's canonical layout."""
    from local_transport import sandbox_host_path

    return sandbox_host_path(sandbox, virtual)


def _listing_entry(path: Path) -> list[Any]:
    info = os.lstat(path)
    mode = info.st_mode
    kind = "f" if stat.S_ISREG(mode) else "l" if stat.S_ISLNK(mode) else "o"
    return [
        kind,
        info.st_size,
        mode & 0o7777,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_ino,
    ]


def list_deliverables(sandbox: Path, deliverables: Iterable[str]) -> dict[str, Any]:
    """Mirrors the official capture listing for a local sandbox."""
    _, capture, _ = _ple_modules()
    files: dict[str, list[Any]] = {}
    notes: list[list[str]] = []
    for root_path in capture.roots(list(deliverables)):
        try:
            host = _virtual_host_path(sandbox, root_path)
        except ValueError as exc:
            notes.append([root_path, str(exc)])
            continue
        if not os.path.lexists(host):
            continue
        # A deliverable root reached through a symlink is noted, not followed,
        # exactly as in the official container capture.
        if os.path.realpath(host) != os.path.abspath(host):
            notes.append([root_path, "reached through a symbolic link"])
            continue
        if not stat.S_ISDIR(os.lstat(host).st_mode):
            files[root_path] = _listing_entry(host)
            continue
        for folder, dirs, names in os.walk(host, followlinks=False):
            for name in dirs + names:
                path = Path(folder) / name
                try:
                    if stat.S_ISDIR(os.lstat(path).st_mode):
                        continue
                    rel = path.relative_to(sandbox).as_posix()
                    files["/" + rel] = _listing_entry(path)
                except OSError:
                    continue
    return {"files": files, "notes": notes, "tool": "python3"}


def write_deliverable_baseline(task_id: str, sandbox: Path, run_dir: Path) -> dict[str, Any]:
    """Captures the pre-Agent listing used by the official changed-file diff."""
    spec = load_task_spec(task_id)
    baseline = {
        "task_id": task_id,
        "deliverables": list(spec.deliverables),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "listing": list_deliverables(sandbox, spec.deliverables),
    }
    path = run_dir / BASELINE_FILE
    path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    return baseline


def load_deliverable_baseline(run_dir: Path, task_id: str) -> dict[str, Any] | None:
    path = run_dir / BASELINE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("task_id") != task_id:
        return None
    listing = data.get("listing")
    if not isinstance(listing, dict) or not isinstance(listing.get("files"), dict):
        return None
    return listing


def _task_collect_hooks(task_id: str) -> list[dict[str, Any]]:
    import tomllib

    path = TASKS_DIR / task_id / "task.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GradingError(f"cannot read {path}: {exc}") from exc
    hooks = (data.get("verifier") or {}).get("collect") or []
    return [
        {
            "command": str(h["command"]),
            "timeout_sec": float(h.get("timeout_sec", 60.0)),
            "user": h.get("user"),
        }
        for h in hooks
        if isinstance(h, dict)
        and h.get("command")
        and h.get("service", "main") == "main"
    ]


def run_collect_hooks(task_id: str, sandbox: Path) -> list[dict[str, Any]]:
    """Runs official main-service collect hooks best-effort in the local sandbox.

    The local UI does not start the task's MCP services or install its private
    tool tree.  Hook failures are therefore surfaced as fidelity warnings while
    the official verifier still grades the files that were exported.
    """
    import asyncio

    from local_transport import LocalSandboxTransport

    results: list[dict[str, Any]] = []
    for index, hook in enumerate(_task_collect_hooks(task_id), 1):
        transport = LocalSandboxTransport(sandbox)
        try:
            result = asyncio.run(
                transport.request(
                    {
                        "type": "exec",
                        "command": hook["command"],
                        "timeout_sec": hook["timeout_sec"],
                    }
                )
            )
            results.append(
                {
                    "index": index,
                    "exit_code": result.get("exit_code"),
                    "timed_out": bool(result.get("timed_out")),
                    "output_tail": str(result.get("output") or "")[-2000:],
                }
            )
        except Exception as exc:  # noqa: BLE001 - a hook must not stop grading
            results.append(
                {"index": index, "exit_code": None, "timed_out": False, "error": str(exc)[:500]}
            )
    return results


def _copy_regular(source: Path, target: Path, sandbox: Path) -> None:
    """Copies one regular file without following a source or target symlink."""
    info = os.lstat(source)
    if not stat.S_ISREG(info.st_mode):
        raise GradingError(f"deliverable is no longer a regular file: {source}")
    if not source.resolve().is_relative_to(sandbox.resolve()):
        raise GradingError(f"deliverable resolves outside the sandbox: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(target, flags, 0o755 if info.st_mode & 0o111 else 0o644)
    src_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "wb") as sink, os.fdopen(src_fd, "rb") as src:
        shutil.copyfileobj(src, sink, 1 << 20)
    os.chmod(target, 0o755 if info.st_mode & 0o111 else 0o644)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
        handle.write(text)


def _has_git_ancestor(path: Path) -> bool:
    return any((parent / ".git").exists() for parent in (path, *path.parents))


def _new_staging() -> tempfile.TemporaryDirectory[str]:
    """Creates a private grading workspace outside every Git work tree."""
    seen: set[Path] = set()
    for raw_base in (tempfile.gettempdir(), "/tmp"):
        base = Path(raw_base)
        if not base.is_dir():
            continue
        resolved = base.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        staging = tempfile.TemporaryDirectory(prefix="astraea-grade-", dir=resolved)
        if not _has_git_ancestor(Path(staging.name).resolve()):
            return staging
        staging.cleanup()
    raise GradingError("no temporary directory outside a Git work tree is available")


def _replace_tree(source: Path, target: Path) -> None:
    if not source.is_dir():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copytree(source, pending)
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
        os.replace(pending, target)
    finally:
        if pending.is_symlink() or pending.is_file():
            pending.unlink(missing_ok=True)
        elif pending.exists():
            shutil.rmtree(pending)


def _sync_grading_outputs(exported: ExportResult) -> None:
    staging = exported.staging_dir
    if staging is None:
        return
    _replace_tree(staging / "entry", exported.entry)
    _replace_tree(staging / "official", exported.official_out)
    log_path = staging / "grader.log"
    if log_path.is_file():
        exported.official_out.mkdir(parents=True, exist_ok=True)
        shutil.copy2(log_path, exported.official_out / "grader.log")


def export_artifacts(
    run_dir: Path,
    task_id: str,
    final_message: str,
    agent_status: str,
) -> ExportResult:
    """Exports a local run in the official dev-artifacts layout."""
    artifacts, capture, export = _ple_modules()
    spec = load_task_spec(task_id)
    sandbox = run_dir / "sandbox"
    if not sandbox.is_dir():
        raise GradingError(f"local sandbox not found: {sandbox}")

    grading_dir = run_dir / GRADING_DIRNAME
    if grading_dir.exists():
        shutil.rmtree(grading_dir)
    staging = _new_staging()
    staging_entry = Path(staging.name) / "entry"
    staged_artifact_root = staging_entry / "artifacts"
    task_root = staged_artifact_root / task_id
    files_root = task_root / "files"
    files_root.mkdir(parents=True)
    entry = grading_dir / "entry"
    artifact_root = entry / "artifacts"
    official_out = grading_dir / "official"

    warnings = [
        (
            "The Agent ran in the local sandbox; the official verifier grades only "
            "the exported artifacts, not the local MCP/services environment."
        )
    ]
    baseline = load_deliverable_baseline(run_dir, task_id)
    if baseline is None:
        warnings.append(
            "No pre-Agent deliverable baseline exists for this run; every current "
            "declared deliverable is exported as changed."
        )
    hooks = run_collect_hooks(task_id, sandbox)
    failed_hooks = [
        h for h in hooks if h.get("timed_out") or h.get("error") or h.get("exit_code") not in (0, None)
    ]
    if failed_hooks:
        warnings.append(
            f"{len(failed_hooks)} official collect hook(s) failed in the local "
            "sandbox; MCP services/private tools are not staged by the local UI."
        )

    after = list_deliverables(sandbox, spec.deliverables)
    changed, deleted, skipped = capture.compare(baseline, after, spec.deliverables)
    if baseline is None:
        skipped.append(
            {"path": "(baseline)", "reason": "no local pre-Agent baseline; all files exported"}
        )
    message_bytes = export.cut_message(final_message.encode("utf-8", errors="replace"))
    message = message_bytes.decode("utf-8", errors="replace")
    deleted_text = "".join(f"{path}\n" for path in deleted)
    deleted_bytes = deleted_text.encode("utf-8")
    if len(deleted_bytes) > artifacts.MAX_DELETED_BYTES:
        skipped.append(
            {
                "path": "(deleted files)",
                "reason": f"more than {artifacts.MAX_DELETED_BYTES >> 10} KiB",
            }
        )
        deleted, deleted_bytes, deleted_text = [], b"", ""
    wanted = capture.within_limits(
        changed,
        skipped,
        room=artifacts.MAX_TASK_BYTES - len(message_bytes) - len(deleted_bytes),
    )

    written: dict[str, str] = {}
    for virtual, meta in sorted(wanted.items()):
        source = _virtual_host_path(sandbox, virtual)
        rel = virtual.lstrip("/")
        target = files_root / rel
        try:
            _copy_regular(source, target, sandbox)
        except GradingError as exc:
            skipped.append({"path": virtual, "reason": str(exc)})
            continue
        if int(meta[1]) != target.stat().st_size:
            target.unlink(missing_ok=True)
            skipped.append({"path": virtual, "reason": "changed while it was exported"})
            continue
        written[rel] = artifacts.file_blob_id(target)

    _write_text(task_root / artifacts.FINAL_MESSAGE, message)
    if deleted_text:
        _write_text(task_root / artifacts.DELETED, deleted_text)
    _write_text(staged_artifact_root / artifacts.ATTRIBUTES, artifacts.ATTRIBUTES_TEXT)
    _write_text(staged_artifact_root / artifacts.IGNORE, artifacts.IGNORE_TEXT)
    _write_text(
        staging_entry / "submission.yaml",
        "name: astraea-local-grade\n"
        "model_api: openai-compatible/local-placeholder\n"
        "model_base_url: https://example.invalid/v1\n"
        "serve: \"true\"\n",
    )

    dev_digest = artifacts.dev_set_digest(DEV_SET_FILE)
    manifest = {
        "format": artifacts.FORMAT,
        "dev_set": dev_digest,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "harness": {
            "name": "astraea-local-ui",
            "model_api": "local-sandbox",
            "tree": None,
            "files": None,
            "commit": None,
            "dirty": False,
        },
        "tasks": {
            task_id: {
                "run": run_dir.name,
                "trial": "local-sandbox",
                "ended": agent_status,
                "reward": None,
                "tree": None,
                "dev_set": dev_digest,
                "final_message": artifacts.blob_id(message_bytes),
                "files": written,
                "deleted": deleted,
                "skipped": export.capped(skipped),
            }
        },
    }
    export.write_manifest(staged_artifact_root, manifest)

    # Keep a UI-visible copy, but review only the repository-independent staging
    # tree: runs/ is intentionally ignored by the harness repository.
    _replace_tree(staging_entry, entry)
    dev = artifacts.load_dev_set(DEV_SET_FILE)
    review = artifacts.review_directory(staging_entry, dev, harness=False)
    review_lines = review.lines()
    if review.unreadable or not review.accepted:
        raise GradingError("official artifact review refused the export:\n" + "\n".join(review_lines))
    task_review = review.tasks.get(task_id)
    if task_review is None or task_review.status != artifacts.OK:
        problems = task_review.problems if task_review else ["task missing from review"]
        raise GradingError(
            f"official artifact review found no usable {task_id} artifacts: "
            + "; ".join(problems)
        )

    return ExportResult(
        task=spec,
        entry=entry,
        artifacts=artifact_root,
        official_out=official_out,
        changed_files=sorted(written),
        deleted_files=deleted,
        skipped=skipped,
        collect_hooks=hooks,
        review_lines=review_lines,
        warnings=warnings,
        _staging=staging,
    )


def _sensitive_env(key: str) -> bool:
    upper = key.upper()
    if upper.startswith("ASTRAEA_"):
        return True
    if upper.startswith(("JUDGE_", "MODEL_PROXY_")):
        return False
    if upper in {"MODEL_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"}:
        return True
    return any(marker in upper for marker in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))


def grading_environment(cfg: dict[str, Any], needs_judge: bool) -> dict[str, str]:
    """Builds a secret-minimal environment for the official grader process."""
    env = {key: value for key, value in os.environ.items() if not _sensitive_env(key)}
    harbor = shutil.which("harbor")
    if harbor:
        env["HARBOR"] = harbor
    env["PYTHONUNBUFFERED"] = "1"
    if needs_judge:
        # local.env, when present, is read by the official runner after the
        # process environment and therefore takes precedence over this fallback.
        env["JUDGE_BASE_URL"] = str(cfg.get("base_url") or "")
        env["JUDGE_API_KEY"] = str(cfg.get("api_key") or "")
        env["JUDGE_MODEL"] = str(cfg.get("model") or "")
    return env


def build_official_command(exported: ExportResult) -> list[str]:
    uv = shutil.which("uv")
    if not uv:
        raise GradingError("uv is not installed; the official evaluator requires it")
    command = [
        uv,
        "run",
        "--project",
        str(PLE_ROOT),
        "python",
        str(PLE_ROOT / "eval" / "run.py"),
        "--artifacts",
        str(exported.evaluator_entry),
        "--tasks",
        exported.task.id,
        "--tasks-dir",
        str(TASKS_DIR),
        "--out",
        str(exported.evaluator_out),
        "--trials",
        "1",
        "--attempts",
        "1",
    ]
    if LOCAL_ENV_FILE.is_file():
        command.extend(["--env-file", str(LOCAL_ENV_FILE)])
    return command


def _require_official_tools() -> None:
    missing = [name for name in ("uv", "harbor", "docker") if not shutil.which(name)]
    if missing:
        raise GradingError("official grader prerequisites missing: " + ", ".join(missing))
    try:
        probe = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GradingError(f"Docker daemon is not available: {exc}") from exc
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "docker info failed").strip()[-500:]
        raise GradingError(f"Docker daemon is not available: {detail}")


def _log_tail(path: Path, limit: int = 4000) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _run_official(command: list[str], env: dict[str, str], log_path: Path, timeout: int) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8", errors="replace") as log:
        log.write("command: " + shlex.join(command) + "\n\n")
        log.flush()
        try:
            proc = subprocess.Popen(
                command,
                cwd=PLE_ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise GradingError(f"could not start official evaluator: {exc}") from exc
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            log.write(f"\nofficial evaluator timed out after {timeout}s\n")
            log.flush()
            raise GradingError(f"official evaluator timed out after {timeout}s") from None


def parse_official_results(path: Path, task_id: str) -> dict[str, Any]:
    """Parses the official normalized score; it never derives a score itself."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GradingError(f"official evaluator wrote no readable results.json: {exc}") from exc
    rows = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise GradingError("official results.json has no task rows")
    row = next((r for r in rows if isinstance(r, dict) and r.get("id") == task_id), None)
    if row is None:
        raise GradingError(f"official results.json has no row for {task_id}")
    if not row.get("measured"):
        raise GradingError(
            f"official verifier did not measure the task: {row.get('status') or row.get('kind') or 'unknown'}"
        )
    score = row.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        raise GradingError("official verifier returned no finite normalized score")
    if not 0.0 <= float(score) <= 1.0:
        raise GradingError(f"official verifier returned an out-of-range score: {score}")
    reward = row.get("reward")
    if reward is not None and (
        isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward)
    ):
        reward = None
    return {
        "score": float(score),
        "reward": None if reward is None else float(reward),
        "measured": True,
        "task_result": row,
        "judge_model": data.get("judge_model"),
    }


def _relative(run_dir: Path, path: Path) -> str:
    return os.path.relpath(path, run_dir)


def _emit(callback: Callable[[str, dict[str, Any]], None] | None, name: str, data: dict[str, Any]) -> None:
    if callback is None:
        return
    try:
        callback(name, data)
    except Exception:  # noqa: BLE001 - telemetry must not change grading
        return


def grade_run(
    run_dir: Path,
    task_id: str,
    final_message: str,
    agent_status: str,
    cfg: dict[str, Any],
    emit: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Runs the independent official grading stage and persists its summary."""
    started = time.monotonic()
    summary: dict[str, Any] = {
        "task_id": task_id,
        "status": "failed",
        "grader_status": "failed",
        "score": None,
        "reward": None,
        "measured": False,
        "error": "",
    }
    _emit(emit, "grader.started", {"task_id": task_id})
    exported: ExportResult | None = None
    try:
        exported = export_artifacts(run_dir, task_id, final_message, agent_status)
        summary.update(
            {
                "grading": exported.task.grading,
                "changed_files": exported.changed_files,
                "deleted_files": exported.deleted_files,
                "skipped": exported.skipped,
                "collect_hooks": exported.collect_hooks,
                "review_lines": exported.review_lines,
                "warnings": exported.warnings,
                "artifacts_path": _relative(run_dir, exported.artifacts),
                "entry_path": _relative(run_dir, exported.entry),
                "results_path": _relative(run_dir, exported.official_out / "results.json"),
                "log_path": _relative(run_dir, exported.official_out / "grader.log"),
            }
        )
        _emit(
            emit,
            "grader.artifacts_exported",
            {
                "task_id": task_id,
                "changed_files": len(exported.changed_files),
                "deleted_files": len(exported.deleted_files),
                "skipped": len(exported.skipped),
                "warnings": exported.warnings,
                "artifacts_path": summary["artifacts_path"],
            },
        )
        _require_official_tools()
        command = build_official_command(exported)
        env = grading_environment(cfg, exported.task.needs_judge)
        summary["command"] = command
        _emit(emit, "grader.verifier_started", {"task_id": task_id, "grading": exported.task.grading})
        returncode = _run_official(
            command,
            env,
            exported.evaluator_log,
            int(cfg.get("grade_timeout_sec", 3600)),
        )
        summary["returncode"] = returncode
        try:
            parsed = parse_official_results(exported.evaluator_out / "results.json", task_id)
        except GradingError as exc:
            if returncode != 0:
                detail = _log_tail(exported.evaluator_log)[-4000:].strip() or str(exc)
                raise GradingError(
                    f"official evaluator exited {returncode}: {detail}"
                ) from exc
            raise
        summary.update(parsed)
        summary["status"] = "completed"
        summary["grader_status"] = "completed"
        if returncode != 0:
            summary.setdefault("warnings", []).append(
                f"official evaluator exited {returncode} but returned a measured result"
            )
        if exported.task.needs_judge and parsed.get("judge_model") == cfg.get("model"):
            summary.setdefault("warnings", []).append(
                "The local run model was used as the LLM judge; this is not the "
                "leaderboard judge unless JUDGE_* configured it explicitly."
            )
        _emit(
            emit,
            "grader.completed",
            {
                "task_id": task_id,
                "score": summary["score"],
                "reward": summary["reward"],
                "grading": summary["grading"],
                "judge_model": summary.get("judge_model"),
                "results_path": summary["results_path"],
            },
        )
    except Exception as exc:  # noqa: BLE001 - grading is isolated from the Agent
        summary["status"] = "failed"
        summary["grader_status"] = "failed"
        summary["score"] = None
        summary["reward"] = None
        summary["measured"] = False
        summary["error"] = f"{type(exc).__name__}: {exc}"[:4000]
        log_path = (
            exported.evaluator_log
            if exported is not None
            else run_dir / str(summary.get("log_path") or "")
        )
        if log_path.is_file():
            summary["log_tail"] = _log_tail(log_path)[-4000:]
        _emit(
            emit,
            "grader.failed",
            {"task_id": task_id, "error": summary["error"], "log_path": summary.get("log_path")},
        )
    finally:
        if exported is not None:
            try:
                _sync_grading_outputs(exported)
            except OSError as exc:
                summary.setdefault("warnings", []).append(
                    f"could not mirror grading outputs into the run directory: {exc}"
                )
            finally:
                exported.cleanup_staging()
        summary["duration_sec"] = round(time.monotonic() - started, 3)
        path = run_dir / SUMMARY_FILE
        tmp = run_dir / f".{SUMMARY_FILE}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return summary
