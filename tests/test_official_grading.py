from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import official_grading as og
from local_transport import LocalSandboxTransport


def _directory_task() -> og.TaskSpec:
    return next(spec for spec in og.load_task_specs().values() if "/app/files/" in spec.deliverables)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_export_uses_official_baseline_diff_and_layout(tmp_path: Path) -> None:
    spec = _directory_task()
    run_dir = tmp_path / "run"
    sandbox = run_dir / "sandbox"
    world = sandbox / "app" / "files"
    _write(world / "changed.txt", "before")
    _write(world / "unchanged.txt", "same")
    _write(world / "deleted.txt", "remove me")
    og.write_deliverable_baseline(spec.id, sandbox, run_dir)

    _write(world / "changed.txt", "after")
    _write(world / "new.txt", "new")
    (world / "deleted.txt").unlink()
    outside = tmp_path / "outside.txt"
    _write(outside, "must not be exported")
    (world / "linked.txt").symlink_to(outside)

    exported = og.export_artifacts(run_dir, spec.id, "official smoke", "completed")

    assert exported.changed_files == ["app/files/changed.txt", "app/files/new.txt"]
    assert exported.deleted_files == ["/app/files/deleted.txt"]
    assert any(row["path"] == "/app/files/linked.txt" for row in exported.skipped)
    task_root = exported.artifacts / spec.id
    assert (task_root / "files/app/files/changed.txt").read_text() == "after"
    assert (task_root / "files/app/files/new.txt").read_text() == "new"
    assert not (task_root / "files/app/files/unchanged.txt").exists()
    assert not (task_root / "files/app/files/deleted.txt").exists()
    assert not (task_root / "files/app/files/linked.txt").exists()
    assert (task_root / "deleted.txt").read_text() == "/app/files/deleted.txt\n"
    assert (task_root / "final_message.md").read_text() == "official smoke"

    manifest = json.loads((exported.artifacts / "manifest.json").read_text())
    row = manifest["tasks"][spec.id]
    assert set(row["files"]) == {"app/files/changed.txt", "app/files/new.txt"}
    assert row["deleted"] == ["/app/files/deleted.txt"]
    assert manifest["format"] == 1
    assert manifest["dev_set"]
    assert any(spec.id in line and "ok" in line.lower() for line in exported.review_lines)


def test_missing_baseline_exports_current_declared_files(tmp_path: Path) -> None:
    spec = _directory_task()
    run_dir = tmp_path / "run"
    world = run_dir / "sandbox" / "app" / "files"
    _write(world / "only.txt", "content")
    exported = og.export_artifacts(run_dir, spec.id, "", "error")
    assert exported.changed_files == ["app/files/only.txt"]
    assert any("baseline" in warning.lower() for warning in exported.warnings)


def test_export_from_ignored_runs_reviews_repository_independent_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _directory_task()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _write(repo / ".gitignore", "runs/\n")
    run_dir = repo / "runs" / "ignored-run"
    world = run_dir / "sandbox" / "app" / "files"
    _write(world / "model.ifc", "complete model")

    exported = og.export_artifacts(run_dir, spec.id, "done", "completed")
    try:
        staging = exported.staging_dir
        assert staging is not None
        assert not staging.is_relative_to(repo)
        assert exported.entry == run_dir / "grading/entry"
        assert (exported.artifacts / spec.id / "files/app/files/model.ifc").read_text() == (
            "complete model"
        )
        assert any(spec.id in line and "ok" in line.lower() for line in exported.review_lines)

        artifacts, _, _ = og._ple_modules()
        replay_review = artifacts.review_directory(
            staging / "entry", artifacts.load_dev_set(og.DEV_SET_FILE)
        )
        assert replay_review.accepted

        monkeypatch.setattr(og.shutil, "which", lambda name: f"/tools/{name}")
        command = og.build_official_command(exported)
        assert str(staging / "entry") in command
        assert str(staging / "official") in command
        assert str(exported.entry) not in command
    finally:
        exported.cleanup_staging()


def test_path_mapping_rejects_escape_and_outside_roots(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsafe"):
        og._virtual_host_path(tmp_path, "/app/../../etc/passwd")
    transport = LocalSandboxTransport(tmp_path)
    assert transport.host_path("/logs/agent/run.log") == tmp_path / "logs" / "agent" / "run.log"
    assert og._virtual_host_path(tmp_path, "/filesystem/report.txt") == (
        tmp_path / "app" / "files" / "report.txt"
    )
    with pytest.raises(ValueError, match="outside sandbox roots"):
        transport.host_path("/etc/passwd")


def test_grader_environment_removes_agent_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTRAEA_MODEL_NAME", "agent-model")
    monkeypatch.setenv("OPENAI_API_KEY", "agent-openai-secret")
    monkeypatch.setenv("MODEL_API_KEY", "agent-model-secret")
    monkeypatch.setenv("SOME_TOKEN", "agent-token")
    monkeypatch.setattr(og.shutil, "which", lambda name: f"/tools/{name}")

    checks_env = og.grading_environment({}, False)
    assert "ASTRAEA_MODEL_NAME" not in checks_env
    assert "OPENAI_API_KEY" not in checks_env
    assert "MODEL_API_KEY" not in checks_env
    assert "SOME_TOKEN" not in checks_env
    assert checks_env["HARBOR"] == "/tools/harbor"

    judge_env = og.grading_environment(
        {"base_url": "https://judge.invalid/v1", "api_key": "judge-secret", "model": "judge-model"},
        True,
    )
    assert judge_env["JUDGE_API_KEY"] == "judge-secret"
    assert judge_env["JUDGE_MODEL"] == "judge-model"
    assert "OPENAI_API_KEY" not in judge_env
    assert "MODEL_API_KEY" not in judge_env


def test_official_command_uses_artifacts_replay_without_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = og.load_task_spec("data-center-site-model")
    exported = og.ExportResult(
        task=spec,
        entry=tmp_path / "entry",
        artifacts=tmp_path / "entry/artifacts",
        official_out=tmp_path / "official",
        changed_files=[],
        deleted_files=[],
        skipped=[],
        collect_hooks=[],
        review_lines=[],
        warnings=[],
    )
    monkeypatch.setattr(og.shutil, "which", lambda name: f"/tools/{name}")
    command = og.build_official_command(exported)
    assert command[0:4] == ["/tools/uv", "run", "--project", str(og.PLE_ROOT)]
    assert "--artifacts" in command
    assert str(exported.entry) in command
    assert "--tasks" in command and spec.id in command
    assert "--tasks-dir" in command and str(og.TASKS_DIR) in command
    assert "--out" in command and str(exported.official_out) in command
    assert "shell=True" not in command


def test_parse_official_results_distinguishes_zero_from_failure(tmp_path: Path) -> None:
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {
                "score": 0,
                "complete": True,
                "judge_model": "judge",
                "tasks": [
                    {
                        "id": "data-center-site-model",
                        "score": 0,
                        "reward": 0,
                        "measured": True,
                        "status": "ok",
                        "kind": "ok",
                    }
                ],
            }
        )
    )
    parsed = og.parse_official_results(path, "data-center-site-model")
    assert parsed["score"] == 0.0
    assert parsed["reward"] == 0.0
    assert parsed["measured"] is True

    data = json.loads(path.read_text())
    data["tasks"][0]["measured"] = False
    data["tasks"][0]["status"] = "grader failed"
    path.write_text(json.dumps(data))
    with pytest.raises(og.GradingError, match="did not measure"):
        og.parse_official_results(path, "data-center-site-model")


@pytest.mark.parametrize("score", [None, True, float("nan"), -0.1, 1.1])
def test_parse_official_results_rejects_invalid_scores(tmp_path: Path, score: object) -> None:
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "data-center-site-model",
                        "score": score,
                        "measured": True,
                    }
                ]
            }
        )
    )
    with pytest.raises(og.GradingError):
        og.parse_official_results(path, "data-center-site-model")


def test_grade_run_failure_is_isolated_and_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict]] = []

    def fail_export(*args, **kwargs):
        raise og.GradingError("artifact review failed")

    monkeypatch.setattr(og, "export_artifacts", fail_export)
    summary = og.grade_run(
        tmp_path,
        "data-center-site-model",
        "done",
        "completed",
        {},
        emit=lambda name, data: events.append((name, data)),
    )
    assert summary["status"] == "failed"
    assert summary["score"] is None
    assert summary["measured"] is False
    assert "artifact review failed" in summary["error"]
    assert [name for name, _ in events] == ["grader.started", "grader.failed"]
    persisted = json.loads((tmp_path / og.SUMMARY_FILE).read_text())
    assert persisted["status"] == "failed"


def test_grade_run_official_success_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = og.load_task_spec("data-center-site-model")
    staging = tempfile.TemporaryDirectory(prefix="grade-success-", dir=tmp_path)
    exported = og.ExportResult(
        task=spec,
        entry=tmp_path / "grading/entry",
        artifacts=tmp_path / "grading/entry/artifacts",
        official_out=tmp_path / "grading/official",
        changed_files=["app/files/model.ifc"],
        deleted_files=[],
        skipped=[],
        collect_hooks=[],
        review_lines=["data-center-site-model: ok"],
        warnings=[],
        _staging=staging,
    )
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(og, "export_artifacts", lambda *args, **kwargs: exported)
    monkeypatch.setattr(og, "_require_official_tools", lambda: None)
    monkeypatch.setattr(og, "build_official_command", lambda value: ["official-eval"])
    monkeypatch.setattr(og, "grading_environment", lambda cfg, needs: {})

    def fake_run(command, env, log_path, timeout):
        assert command == ["official-eval"]
        assert timeout == 900
        assert log_path == Path(staging.name) / "grader.log"
        assert not (Path(staging.name) / "official").exists()
        log_path.write_text("official verifier log\n")
        official = Path(staging.name) / "official"
        official.mkdir()
        (official / "results.json").write_text(
            json.dumps(
                {
                    "score": 0.42,
                    "judge_model": "not-a-judge-task",
                    "tasks": [
                        {
                            "id": spec.id,
                            "score": 0.42,
                            "reward": 0.84,
                            "measured": True,
                            "status": "ok",
                            "kind": "ok",
                        }
                    ],
                }
            )
        )
        return 0

    monkeypatch.setattr(og, "_run_official", fake_run)
    summary = og.grade_run(
        tmp_path,
        spec.id,
        "done",
        "completed",
        {"grade_timeout_sec": 900},
        emit=lambda name, data: events.append((name, data)),
    )
    assert summary["status"] == "completed"
    assert summary["score"] == 0.42
    assert summary["reward"] == 0.84
    assert summary["measured"] is True
    assert [name for name, _ in events] == [
        "grader.started",
        "grader.artifacts_exported",
        "grader.verifier_started",
        "grader.completed",
    ]
    assert json.loads((tmp_path / og.SUMMARY_FILE).read_text())["score"] == 0.42
    assert json.loads((tmp_path / "grading/official/results.json").read_text())["score"] == 0.42
    assert (tmp_path / "grading/official/grader.log").read_text() == "official verifier log\n"
    assert not Path(staging.name).exists()


def test_grade_run_surfaces_official_log_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = og.load_task_spec("data-center-site-model")
    staging = tempfile.TemporaryDirectory(prefix="grade-failure-", dir=tmp_path)
    exported = og.ExportResult(
        task=spec,
        entry=tmp_path / "grading/entry",
        artifacts=tmp_path / "grading/entry/artifacts",
        official_out=tmp_path / "grading/official",
        changed_files=[],
        deleted_files=[],
        skipped=[],
        collect_hooks=[],
        review_lines=[],
        warnings=[],
        _staging=staging,
    )
    monkeypatch.setattr(og, "export_artifacts", lambda *args, **kwargs: exported)
    monkeypatch.setattr(og, "_require_official_tools", lambda: None)
    monkeypatch.setattr(og, "build_official_command", lambda value: ["official-eval"])
    monkeypatch.setattr(og, "grading_environment", lambda cfg, needs: {})

    def fake_run(command, env, log_path, timeout):
        assert log_path == Path(staging.name) / "grader.log"
        assert not (Path(staging.name) / "official").exists()
        log_path.write_text("REFUSED: --out is not empty\n")
        return 1

    monkeypatch.setattr(og, "_run_official", fake_run)
    summary = og.grade_run(tmp_path, spec.id, "done", "completed", {})

    assert summary["status"] == "failed"
    assert summary["returncode"] == 1
    assert "official evaluator exited 1" in summary["error"]
    assert "REFUSED: --out is not empty" in summary["error"]
    assert (tmp_path / "grading/official/grader.log").read_text() == (
        "REFUSED: --out is not empty\n"
    )
    assert not Path(staging.name).exists()


def test_server_terminal_status_distinguishes_incomplete_outcomes() -> None:
    import server

    assert server.terminal_status("completed") == ("completed", "task.completed")
    assert server.terminal_status("error") == ("error", "task.error")
    assert server.terminal_status("budget_exceeded") == (
        "budget_exceeded",
        "task.failed",
    )
    assert server.terminal_status("blocked") == ("blocked", "task.failed")
    assert server.terminal_status("cancelled") == ("cancelled", "task.failed")


def test_server_grading_state_preserves_agent_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import server

    run_id = "grade-state"
    entry = {
        "queue": queue.Queue(),
        "run_dir": tmp_path,
        "final_message": "done",
        "agent_status": "completed",
        "status": "completed",
    }
    server.RUNS[run_id] = entry
    try:
        def fake_grade(run_dir, task_id, final_message, agent_status, cfg, emit=None):
            emit("grader.completed", {"task_id": task_id, "score": 0.75})
            return {
                "task_id": task_id,
                "status": "completed",
                "score": 0.75,
                "reward": 3.0,
                "measured": True,
            }

        monkeypatch.setattr(server, "grade_run", fake_grade)
        summary = server.run_grading_stage(run_id, {"task_id": "data-center-site-model"})
        assert summary["score"] == 0.75
        assert entry["status"] == "completed"
        assert entry["agent_status"] == "completed"
        assert entry["grader_status"] == "completed"
        assert entry["score"] == 0.75
        assert entry["grader_result"]["reward"] == 3.0
        event = entry["queue"].get_nowait()
        assert event["name"] == "grader.completed"
        assert event["data"]["score"] == 0.75
    finally:
        server.RUNS.pop(run_id, None)


def test_collect_run_metadata_records_versions_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server

    monkeypatch.setattr(server, "git_commit", lambda _repo: "test-commit")
    monkeypatch.setattr(server, "file_sha256", lambda _path: "config-hash")
    settings = SimpleNamespace(
        max_model_calls=10,
        max_tool_calls=20,
        max_optimize_turns=3,
        model_call_timeout_sec=2700,
        reasoning_time_cap_sec=1800,
        reasoning_char_cap=360000,
    )
    cfg = {
        "model": "test-model",
        "task_id": "generic-task",
        "api_key": "secret-api-key",
        "base_url": "https://secret.invalid/v1",
        "reasoning_effort": "max",
        "phase_reasoning_efforts": {"execute": "high"},
        "structured_output_mode": "auto",
        "verify": True,
        "official_grade": True,
        "grade_timeout_sec": 3600,
    }

    metadata = server.collect_run_metadata(cfg, settings)
    serialized = json.dumps(metadata)

    assert metadata["agent_commit"] == "test-commit"
    assert metadata["harness_commit"] == "test-commit"
    assert metadata["agent_config_sha256"] == "config-hash"
    assert metadata["max_optimize_turns"] == 3
    assert "secret-api-key" not in serialized
    assert "secret.invalid" not in serialized


def test_agent_subprocess_environment_excludes_grader_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import local_transport

    transport = LocalSandboxTransport(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("MODEL_BASE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.invalid/v1")
    monkeypatch.setenv("ASTRAEA_MODEL_NAME", "agent-model")
    captured: dict[str, str] = {}

    class Process:
        returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            return b"ok", b""

    def fake_popen(command, *, stdout, stderr, start_new_session, env, cwd):
        assert cwd == str(tmp_path)
        assert start_new_session is True
        captured.update(env)
        return Process()

    monkeypatch.setattr(local_transport.subprocess, "Popen", fake_popen)
    result = asyncio.run(transport.request({"type": "exec", "command": "echo ok"}))
    assert result["exit_code"] == 0
    assert "OPENAI_API_KEY" not in captured
    assert "MODEL_BASE_URL" not in captured
    assert "OPENAI_BASE_URL" not in captured
    assert "ASTRAEA_MODEL_NAME" not in captured
    path_parts = captured["PATH"].split(os.pathsep)
    assert path_parts[1] == str(Path(sys.executable).resolve().parent)
    assert captured["ASTRAEA_PYTHON_SHIM"] == str(Path(path_parts[0]) / "python3")
