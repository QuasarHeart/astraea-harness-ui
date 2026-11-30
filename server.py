"""Astraea harness local test server (no Docker).

Serves a browser UI that runs the real harness + real model against a
per-task local sandbox directory. Lives outside the harness codebase.

Usage:
    python server.py [--host 0.0.0.0] [--port 8765]
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parent
HARNESS_SRC = ROOT.parent / "astraea-agent" / "src"
TASKS_DIR = ROOT.parent / "ple-dev-tasks" / "tasks"
RUNS_DIR = ROOT / "runs"
STATIC = ROOT / "static" / "index.html"

sys.path.insert(0, str(HARNESS_SRC))

from astraea_agent import __version__ as agent_version
from astraea_agent.agent.loop import AgentRunner
from astraea_agent.config import (
    PHASE_REASONING_EFFORT_FIELDS,
    REASONING_EFFORT_LEVELS,
    load_settings,
)
from astraea_agent.contracts import TaskEnvelope, TaskLimits
from astraea_agent.observability import Observer
from astraea_agent.ple import PLETransport
from local_transport import LocalSandboxTransport
from official_grading import GradingError, grade_run, write_deliverable_baseline

RUNS: dict[str, dict] = {}
LOCK = threading.Lock()


def safe_task_id(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and Path(value).name == value
    )


def git_commit(repo: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unknown"


def collect_run_metadata(cfg: dict, settings: object) -> dict:
    """Collect non-secret provenance for the run and its audit log."""
    agent_root = ROOT.parent / "astraea-agent"
    return {
        "schema_version": 1,
        "started_at": time.time(),
        "agent_version": agent_version,
        "agent_commit": git_commit(agent_root),
        "harness_commit": git_commit(ROOT),
        "agent_config_sha256": file_sha256(agent_root / "config" / "default.toml"),
        "python_version": sys.version.split()[0],
        "model": cfg["model"],
        "task_id": cfg["task_id"],
        "reasoning_effort": cfg.get("reasoning_effort", ""),
        "phase_reasoning_efforts": cfg.get("phase_reasoning_efforts", {}),
        "structured_output_mode": cfg.get("structured_output_mode", "auto"),
        "verify": bool(cfg.get("verify", True)),
        "official_grade": bool(cfg.get("official_grade", True)),
        "grade_timeout_sec": cfg.get("grade_timeout_sec", 3600),
        "max_model_calls": getattr(settings, "max_model_calls", None),
        "max_tool_calls": getattr(settings, "max_tool_calls", None),
        "max_optimize_turns": getattr(settings, "max_optimize_turns", None),
        "model_call_timeout_sec": getattr(settings, "model_call_timeout_sec", None),
        "reasoning_time_cap_sec": getattr(settings, "reasoning_time_cap_sec", None),
        "reasoning_char_cap": getattr(settings, "reasoning_char_cap", None),
    }


def discover_tasks() -> list[dict]:
    tasks = []
    for d in sorted(TASKS_DIR.iterdir()):
        if not d.is_dir():
            continue
        cfg: dict = {}
        toml_path = d / "task.toml"
        if toml_path.exists():
            with toml_path.open("rb") as handle:
                cfg = tomllib.load(handle)
        tasks.append({
            "id": d.name,
            "grading": cfg.get("metadata", {}).get("grading", "?"),
            "artifacts": cfg.get("artifacts", []),
        })
    return tasks


def stage_sandbox(task_id: str, run_dir: Path) -> Path:
    if not safe_task_id(task_id):
        raise ValueError(f"unsafe task id: {task_id!r}")
    import os as _os

    def _copy_tree(src: Path, dst: Path) -> None:
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            if item.is_dir() and not item.is_symlink():
                _copy_tree(item, dst / item.name)
            elif item.is_symlink():
                (dst / item.name).symlink_to(_os.readlink(item))
            else:
                # Never hard-link task inputs: append writes and in-place shell
                # edits would otherwise mutate the original task world.
                shutil.copy2(item, dst / item.name)

    sandbox = run_dir / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    world = TASKS_DIR / task_id / "environment" / "filesystem"
    app_files = sandbox / "app" / "files"
    if world.exists():
        _copy_tree(world, app_files)
    else:
        app_files.mkdir(parents=True, exist_ok=True)
    (sandbox / "app" / "output").mkdir(exist_ok=True)
    (sandbox / "app" / "tools" / ".apps_data").mkdir(parents=True, exist_ok=True)
    (sandbox / ".apps_data").mkdir(exist_ok=True)
    (sandbox / "tmp").mkdir(exist_ok=True)
    (sandbox / "logs" / "agent").mkdir(parents=True, exist_ok=True)
    (sandbox / "logs" / "verifier").mkdir(parents=True, exist_ok=True)
    # Keep one canonical world tree.  These host-side compatibility links are
    # not used by transport or grading, which map all three virtual aliases to
    # app/files directly.
    for alias in ("filesystem", "workspace"):
        link = sandbox / alias
        if not link.exists() and not link.is_symlink():
            link.symlink_to("app/files", target_is_directory=True)
    return sandbox


def make_envelope(task_id: str, timeout_sec: int) -> TaskEnvelope:
    instruction = (TASKS_DIR / task_id / "instruction.md").read_text(encoding="utf-8", errors="replace")
    return TaskEnvelope(
        session=f"ui-{uuid.uuid4().hex[:8]}",
        instruction=instruction,
        workdir="/app",
        limits=TaskLimits(
            agent_timeout_sec=timeout_sec,
            exec_timeout_sec=600,
            max_output_bytes=100_000,
            max_write_bytes=10_000_000,
        ),
        mcp_servers=[],
    )


def _push(entry: dict, item: dict) -> None:
    try:
        entry["queue"].put_nowait(item)
    except queue.Full:
        pass


def terminal_status(outcome: str) -> tuple[str, str]:
    if outcome == "completed":
        return "completed", "task.completed"
    if outcome == "error":
        return "error", "task.error"
    return outcome or "failed", "task.failed"


def run_grading_stage(run_id: str, cfg: dict) -> dict:
    """Runs after the Agent, outside its process and verifier visibility."""
    entry = RUNS[run_id]
    with LOCK:
        previous_status = entry.get("agent_status") or entry.get("status", "completed")
        entry["status"] = "grading"
        entry["grader_status"] = "running"
        entry["score"] = None
        entry["grade_error"] = ""

    def emit(name: str, data: dict) -> None:
        _push(entry, {"source": "emit", "name": name, "data": data, "ts": time.time()})

    try:
        summary = grade_run(
            Path(entry["run_dir"]),
            cfg["task_id"],
            entry.get("final_message", ""),
            previous_status,
            cfg,
            emit=emit,
        )
    except Exception as exc:  # noqa: BLE001 - never change the Agent outcome
        summary = {
            "task_id": cfg["task_id"],
            "status": "failed",
            "grader_status": "failed",
            "score": None,
            "reward": None,
            "measured": False,
            "error": f"{type(exc).__name__}: {exc}"[:4000],
        }
        emit("grader.failed", {"task_id": cfg["task_id"], "error": summary["error"]})
    with LOCK:
        entry["status"] = previous_status
        entry["grader_status"] = summary.get("status", "failed")
        entry["score"] = summary.get("score")
        entry["grader_result"] = summary
        entry["grade_error"] = summary.get("error", "")
    return summary


def tail_audit(run_id: str, audit_path: Path, queue_out: queue.Queue, stop: threading.Event) -> None:
    pos = 0
    current_inode = None
    while not stop.is_set():
        try:
            if audit_path.exists():
                stat = audit_path.stat()
                inode = (stat.st_dev, stat.st_ino)
                if current_inode is not None and (inode != current_inode or stat.st_size < pos):
                    pos = 0
                current_inode = inode
                with audit_path.open("r", encoding="utf-8") as handle:
                    handle.seek(pos)
                    while True:
                        line_start = handle.tell()
                        line = handle.readline()
                        if not line:
                            break
                        if not line.endswith("\n"):
                            # The writer may still be appending this record.
                            # Re-read it on the next poll instead of parsing a
                            # partial JSON line.
                            handle.seek(line_start)
                            break
                        pos = handle.tell()
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        # Non-blocking: never stall the agent if the page is closed/slow.
                        # Under backpressure, drop low-value stream chunks first so
                        # critical events (tool.call/result, phases, verdicts) survive.
                        try:
                            if rec.get("event") == "model.stream_chunk" and queue_out.qsize() > 5000:
                                continue
                            queue_out.put_nowait({"source": "audit", "name": rec.get("event", ""),
                                       "data": rec.get("data", {}), "ts": rec.get("ts", time.time())})
                        except queue.Full:
                            pass
        except OSError:
            pass
        stop.wait(0.3)


def run_task(run_id: str, cfg: dict) -> None:
    entry = RUNS[run_id]
    q: queue.Queue = entry["queue"]
    run_dir = entry["run_dir"]
    audit_path = run_dir / "audit.jsonl"
    stop_tail = threading.Event()
    tail = threading.Thread(target=tail_audit, args=(run_id, audit_path, q, stop_tail), daemon=True)
    observer = Observer(run_id=run_id, audit_enabled=True, audit_path=audit_path)
    observer.set_sink(
        lambda ev: None
        if ev.name == "phase.changed"
        else _push(
            entry,
            {"source": "emit", "name": ev.name, "data": ev.data, "ts": ev.timestamp},
        )
    )
    transport = cast(
        PLETransport,
        LocalSandboxTransport(entry["sandbox"], observer=observer),
    )

    os_env_backup = {
        k: __import__("os").environ.get(k)
        for k in ("ASTRAEA_MODEL_NAME", "MODEL_NAME", "MODEL_BASE_URL", "OPENAI_BASE_URL",
                  "MODEL_API_KEY", "OPENAI_API_KEY", "ASTRAEA_REASONING_EFFORT",
                  "ASTRAEA_STRUCTURED_OUTPUT_MODE")
    }
    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(base_url=cfg["base_url"], api_key=cfg["api_key"])
        import os
        os.environ["ASTRAEA_MODEL_NAME"] = cfg["model"]
        # Internal skill reviewer builds its own gateway from env; give it
        # the same (memory-only) endpoint/key so it doesn't fail with
        # missing credentials. Still never written to disk or shown.
        os.environ["MODEL_BASE_URL"] = cfg["base_url"]
        os.environ["OPENAI_BASE_URL"] = cfg["base_url"]
        os.environ["MODEL_API_KEY"] = cfg["api_key"]
        os.environ["OPENAI_API_KEY"] = cfg["api_key"]
        settings = load_settings(ROOT.parent / "astraea-agent" / "config" / "default.toml")
        if not cfg.get("verify", True):
            object.__setattr__(settings, "verification_enabled", False)
        effort = cfg.get("reasoning_effort", "")
        # The UI is authoritative even when it selects the empty option;
        # clear any inherited shell override instead of silently using it.
        object.__setattr__(settings, "reasoning_effort", effort)
        phase_efforts = cfg.get("phase_reasoning_efforts", {})
        for phase, field in PHASE_REASONING_EFFORT_FIELDS.items():
            object.__setattr__(settings, field, phase_efforts.get(phase, ""))
        if effort:
            os.environ["ASTRAEA_REASONING_EFFORT"] = effort
        else:
            os.environ.pop("ASTRAEA_REASONING_EFFORT", None)
        structured_mode = cfg.get("structured_output_mode", "auto")
        object.__setattr__(settings, "structured_output_mode", structured_mode)
        if structured_mode == "auto":
            os.environ.pop("ASTRAEA_STRUCTURED_OUTPUT_MODE", None)
        else:
            os.environ["ASTRAEA_STRUCTURED_OUTPUT_MODE"] = structured_mode
        # Surface streaming chunks to the UI (audit log -> SSE).
        object.__setattr__(settings, "audit_raw_stream", True)
        envelope = make_envelope(cfg["task_id"], cfg["timeout_sec"])
        metadata = collect_run_metadata(cfg, settings)
        entry["metadata"] = metadata
        try:
            (run_dir / "run.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            observer.audit_event("run.metadata_write_failed", error=str(exc))
        observer.audit_event("run.metadata", **metadata)

        # Budget binds the running loop at construction, so AgentRunner must
        # be created inside the coroutine (not in the worker thread).
        async def amain() -> tuple[str, str, str]:
            from astraea_agent.models import ModelGateway, profile_for
            profile = profile_for(cfg["model"], settings)
            if cfg.get("reasoning_effort") or any(
                cfg.get("phase_reasoning_efforts", {}).values()
            ):
                # The UI values are the single source of truth. profile_for()
                # already copied them from Settings; only capability is forced
                # here so an explicit UI choice is actually sent to the model.
                object.__setattr__(profile, "supports_reasoning_effort", True)
            gateway = ModelGateway(settings, profile, observer, client=client)
            runner = AgentRunner(envelope, transport, settings, observer, gateway=gateway)
            final = await runner.run()
            return final, runner.outcome, runner.state.current_phase

        tail.start()
        final, outcome, phase = asyncio.run(amain())
        status, event_name = terminal_status(outcome)
        entry["status"] = status
        entry["agent_status"] = outcome
        entry["phase"] = phase
        entry["final_message"] = final
        event_data = {
            "final_message": final[:4000],
            "outcome": outcome,
            "phase": phase,
            "grader_status": "queued" if cfg.get("official_grade", True) else "not_run",
            "score": None,
        }
        if event_name == "task.error":
            event_data["error"] = final[:4000]
        _push(entry, {"source": "emit", "name": event_name,
                     "data": event_data, "ts": time.time()})
    except Exception as exc:  # noqa: BLE001
        entry["status"] = "error"
        entry["agent_status"] = "error"
        entry["error"] = f"{type(exc).__name__}: {exc}"[:2000]
        _push(entry, {"source": "emit", "name": "task.error",
                     "data": {"error": entry["error"]}, "ts": time.time()})
    finally:
        import os
        for key, value in os_env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        observer.close()
        stop_tail.set()
        if cfg.get("official_grade", True):
            run_grading_stage(run_id, cfg)
        q.put({"source": "emit", "name": "__end__", "data": {}, "ts": time.time()})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _send(self, code: int, body: str, ctype: str = "application/json") -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(200, STATIC.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/tasks":
            self._send(200, json.dumps({"tasks": discover_tasks()}, ensure_ascii=False))
        elif self.path.startswith("/api/result/"):
            run_id = self.path.rsplit("/", 1)[-1]
            entry = RUNS.get(run_id)
            if not entry:
                self._send(404, json.dumps({"error": "run not found"}))
                return
            self._send(200, json.dumps({
                "run_id": run_id, "status": entry.get("status", "running"),
                "phase": entry.get("phase", ""),
                "outcome": entry.get("agent_status", entry.get("status", "running")),
                "sandbox": str(entry["sandbox"]),
                "final_message": entry.get("final_message", ""),
                "error": entry.get("error", ""),
                "grader_status": entry.get("grader_status", "not_run"),
                "score": entry.get("score"),
                "grader_result": entry.get("grader_result", {}),
                "grade_error": entry.get("grade_error", ""),
                "baseline_error": entry.get("baseline_error", ""),
                "agent_status": entry.get("agent_status", entry.get("status", "running")),
                "official_grade": entry.get("official_grade", False),
                "grade_timeout_sec": entry.get("grade_timeout_sec", 3600),
                "reasoning_effort": entry.get("reasoning_effort", ""),
                "phase_reasoning_efforts": entry.get("phase_reasoning_efforts", {}),
                "structured_output_mode": entry.get("structured_output_mode", "auto"),
                "metadata": entry.get("metadata", {}),
            }, ensure_ascii=False))
        elif self.path.startswith("/api/events/"):
            self._events(self.path.rsplit("/", 1)[-1])
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def _events(self, run_id: str) -> None:
        entry = RUNS.get(run_id)
        if not entry:
            self._send(404, json.dumps({"error": "run not found"}))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q: queue.Queue = entry["queue"]
        while True:
            try:
                item = q.get(timeout=15)
            except queue.Empty:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                continue
            if item.get("name") == "__end__":
                self.wfile.write(b"event: done\ndata: {}\n\n")
                self.wfile.flush()
                break
            self.wfile.write(("data: " + json.dumps(item, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

    def do_POST(self) -> None:
        if self.path != "/api/run":
            self._send(404, json.dumps({"error": "not found"}))
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, json.dumps({"error": "bad json"}))
            return
        for key in ("base_url", "api_key", "model", "task_id"):
            if not str(body.get(key, "")).strip():
                self._send(400, json.dumps({"error": f"missing {key}"}))
                return
        task_id = str(body["task_id"]).strip()
        if not safe_task_id(task_id):
            self._send(400, json.dumps({"error": "unsafe task_id"}))
            return
        body["task_id"] = task_id
        if not (TASKS_DIR / task_id).is_dir():
            self._send(400, json.dumps({"error": f"unknown task {body['task_id']}"}))
            return
        effort = str(body.get("reasoning_effort", "") or "").strip()
        if effort not in REASONING_EFFORT_LEVELS:
            self._send(400, json.dumps({"error": "unsupported reasoning_effort"}))
            return
        raw_phase_efforts = body.get("phase_reasoning_efforts", {})
        if not isinstance(raw_phase_efforts, dict):
            self._send(400, json.dumps({"error": "phase_reasoning_efforts must be an object"}))
            return
        unknown_phases = set(raw_phase_efforts) - set(PHASE_REASONING_EFFORT_FIELDS)
        if unknown_phases:
            self._send(400, json.dumps({"error": "unsupported phase reasoning effort"}))
            return
        phase_efforts = {
            phase: str(raw_phase_efforts.get(phase, "") or "").strip()
            for phase in PHASE_REASONING_EFFORT_FIELDS
        }
        if any(value not in REASONING_EFFORT_LEVELS for value in phase_efforts.values()):
            self._send(400, json.dumps({"error": "unsupported phase reasoning_effort"}))
            return
        structured_mode = str(body.get("structured_output_mode", "auto") or "auto").strip()
        if structured_mode not in {"auto", "strict", "off"}:
            self._send(400, json.dumps({"error": "unsupported structured_output_mode"}))
            return
        official_grade = body.get("official_grade", True)
        if not isinstance(official_grade, bool):
            self._send(400, json.dumps({"error": "official_grade must be a boolean"}))
            return
        try:
            grade_timeout_sec = int(body.get("grade_timeout_sec", 3600))
        except (TypeError, ValueError):
            self._send(400, json.dumps({"error": "grade_timeout_sec must be an integer"}))
            return
        if not 60 <= grade_timeout_sec <= 7200:
            self._send(400, json.dumps({"error": "grade_timeout_sec must be between 60 and 7200"}))
            return
        with LOCK:
            if any(e.get("status") in {"running", "grading"} for e in RUNS.values()):
                self._send(409, json.dumps({"error": "a run is already in progress"}))
                return
            run_id = uuid.uuid4().hex[:12]
            run_dir = RUNS_DIR / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            sandbox = stage_sandbox(body["task_id"], run_dir)
            baseline_error = ""
            if official_grade:
                try:
                    write_deliverable_baseline(body["task_id"], sandbox, run_dir)
                except GradingError as exc:
                    baseline_error = str(exc)
            RUNS[run_id] = {
                "queue": queue.Queue(maxsize=100000),
                "run_dir": run_dir,
                "sandbox": sandbox,
                "status": "running",
                "agent_status": "running",
                "task_id": body["task_id"],
                "grader_status": "not_run",
                "score": None,
                "grader_result": {},
                "grade_error": "",
                "official_grade": official_grade,
                "grade_timeout_sec": grade_timeout_sec,
                "baseline_error": baseline_error,
                "reasoning_effort": effort,
                "phase_reasoning_efforts": phase_efforts,
                "structured_output_mode": structured_mode,
            }
        cfg = {
            "base_url": body["base_url"], "api_key": body["api_key"],
            "model": body["model"], "task_id": body["task_id"],
            "timeout_sec": int(body.get("timeout_sec", 1800)),
            "verify": bool(body.get("verify", True)),
            "official_grade": official_grade,
            "grade_timeout_sec": grade_timeout_sec,
            "reasoning_effort": effort,
            "phase_reasoning_efforts": phase_efforts,
            "structured_output_mode": structured_mode,
        }
        threading.Thread(target=run_task, args=(run_id, cfg), daemon=True).start()
        self._send(200, json.dumps({"run_id": run_id, "sandbox": str(sandbox)}))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    RUNS_DIR.mkdir(exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"serving on http://{args.host}:{args.port} (WSL: open same port in Windows browser)")
    server.serve_forever()


if __name__ == "__main__":
    main()
