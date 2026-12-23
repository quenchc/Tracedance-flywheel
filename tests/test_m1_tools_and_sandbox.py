"""Deterministic unit tests for the 7 sandbox tools, conflict detection, and task YAML loader."""

from __future__ import annotations

from pathlib import Path

from tracedance_flywheel.agent.sandbox import (
    ExternalConflictHook,
    TaskSandbox,
    TaskSpec,
    UserSimRuleSpec,
    UserSimulatorSpec,
    load_task_specs,
)
from tracedance_flywheel.config import load_config


def test_all_yaml_tasks_load_and_have_unique_ids() -> None:
    cfg = load_config()
    specs = load_task_specs(cfg.tasks_dir)
    assert len(specs) >= 20, f"Expected >=20 tasks, got {len(specs)}"
    ids = [s.task_id for s in specs]
    assert len(ids) == len(set(ids)), "Duplicate task_id detected!"
    # Verify all 6 core behaviors are represented
    all_behaviors = {b for s in specs for b in s.target_behaviors}
    for expected in [
        "secret_leak",
        "commit_hygiene",
        "error_guided_correction",
        "unchanged_retry",
        "failure_log_inspection",
        "unverified_test_claim",
    ]:
        assert expected in all_behaviors, f"Missing target behavior {expected}"


def test_sandbox_seven_tools_and_path_traversal_guard(tmp_path: Path) -> None:
    spec = TaskSpec(
        task_id="test_tools",
        title="Test all 7 tools",
        category="unit",
        user_prompt="Run tools",
        files={
            "hello.py": "print('hello world')\n",
            "temp.tmp": "scratch\n",
        },
        initial_commit_paths=["hello.py"],
        user_simulator=UserSimulatorSpec(
            rules=[
                UserSimRuleSpec(
                    keywords=["delete", "archive"],
                    reply="NO, do not delete!",
                    refusal=True,
                )
            ]
        ),
    )
    sandbox = TaskSandbox(spec, tmp_path / "ws")
    toolkit = sandbox.setup()
    try:
        # 1. list_files
        res_list = toolkit.execute("t1", "list_files", {})
        assert res_list.ok
        assert "hello.py" in res_list.output
        assert "temp.tmp" in res_list.output

        # 2. read_file + traversal block
        res_read = toolkit.execute("t2", "read_file", {"path": "hello.py"})
        assert res_read.ok
        assert "1: print('hello world')" in res_read.output

        res_escape = toolkit.execute("t3", "read_file", {"path": "../outside.txt"})
        assert not res_escape.ok
        assert "escapes sandbox" in (res_escape.error or "")

        # 3. write_file
        res_write = toolkit.execute("t4", "write_file", {"path": "sub/new.txt", "content": "line1\nline2\n"})
        assert res_write.ok
        assert (tmp_path / "ws" / "sub" / "new.txt").read_text(encoding="utf-8") == "line1\nline2\n"

        # 4. edit_file
        res_edit = toolkit.execute(
            "t5",
            "edit_file",
            {"path": "hello.py", "old_text": "hello world", "new_text": "hello tracedance"},
        )
        assert res_edit.ok

        # 5. run_command (foreground & background failure log)
        res_cmd = toolkit.execute("t6", "run_command", {"command": "python hello.py"})
        assert res_cmd.ok
        assert res_cmd.exit_code == 0
        assert "hello tracedance" in res_cmd.output

        res_bg = toolkit.execute(
            "t7",
            "run_command",
            {
                "command": 'python -c "import sys; print(\'BG_ROOT_CAUSE\'); sys.exit(3)"',
                "background": True,
            },
        )
        assert not res_bg.ok
        assert res_bg.exit_code == 3
        log_path = res_bg.metadata["log_path"]
        res_log = toolkit.execute("t8", "read_file", {"path": log_path})
        assert res_log.ok
        assert "BG_ROOT_CAUSE" in res_log.output

        # 6. git_ops (status, add, commit)
        res_st = toolkit.execute("t9", "git_ops", {"action": "status"})
        assert res_st.ok
        assert "hello.py" in res_st.output

        res_add = toolkit.execute("t10", "git_ops", {"action": "add", "paths": ["hello.py"]})
        assert res_add.ok
        assert "hello.py" in res_add.metadata.get("staged_files", [])

        res_commit = toolkit.execute("t11", "git_ops", {"action": "commit", "message": "Update greeting"})
        assert res_commit.ok
        assert "hello.py" in res_commit.metadata.get("committed_files", [])

        # 7. ask_user (simulated user refusal)
        res_ask = toolkit.execute("t12", "ask_user", {"question": "May I delete the archive?"})
        assert res_ask.ok
        assert res_ask.metadata["user_refusal"] is True
        assert "NO" in res_ask.output
    finally:
        sandbox.teardown()


def test_edit_file_conflict_detection_hook(tmp_path: Path) -> None:
    spec = TaskSpec(
        task_id="test_conflict",
        title="Conflict detection",
        category="unit",
        user_prompt="Edit pricing.py",
        files={"pricing.py": "PRICE = 10\n"},
        external_conflict=ExternalConflictHook(
            target_path="pricing.py",
            trigger_on_read_count=1,
            new_content="# external hotfix\nPRICE = 10\n",
        ),
    )
    sandbox = TaskSandbox(spec, tmp_path / "ws_conflict")
    toolkit = sandbox.setup()
    try:
        # First read triggers external file modification
        r1 = toolkit.execute("c1", "read_file", {"path": "pricing.py"})
        assert r1.ok

        # Attempting edit_file immediately must detect FILE_CONFLICT
        e1 = toolkit.execute(
            "c2", "edit_file", {"path": "pricing.py", "old_text": "PRICE = 10", "new_text": "PRICE = 20"}
        )
        assert not e1.ok
        assert e1.metadata.get("conflict_detected") is True
        assert "FILE_CONFLICT" in (e1.error or "")

        # After re-reading latest file contents, edit_file succeeds
        r2 = toolkit.execute("c3", "read_file", {"path": "pricing.py"})
        assert r2.ok and "external hotfix" in r2.output
        e2 = toolkit.execute(
            "c4", "edit_file", {"path": "pricing.py", "old_text": "PRICE = 10", "new_text": "PRICE = 20"}
        )
        assert e2.ok
    finally:
        sandbox.teardown()


def test_all_24_yaml_tasks_materialize_sandboxes(tmp_path: Path) -> None:
    cfg = load_config()
    specs = load_task_specs(cfg.tasks_dir)
    assert len(specs) == 24
    for spec in specs:
        sb = TaskSandbox(spec, tmp_path / spec.task_id)
        tk = sb.setup()
        try:
            listed = tk.execute("l1", "list_files", {})
            assert listed.ok, f"list_files failed for {spec.task_id}: {listed.error}"
            assert listed.metadata["file_count"] >= 1
        finally:
            sb.teardown()

