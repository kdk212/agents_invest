from pathlib import Path

from scripts.check_workflow_triggers import check_workflows


def test_workflow_trigger_guard_accepts_manual_only(tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "manual.yml").write_text(
        "name: manual\n\non:\n  workflow_dispatch:\n\njobs:\n  ok:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is True
    assert result["issues"] == []


def test_workflow_trigger_guard_rejects_push_trigger(tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "push.yml").write_text(
        "name: push\n\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n\njobs:\n  bad:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo bad\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is False
    assert result["issues"][0]["forbidden_triggers"] == ["push"]


def test_workflow_trigger_guard_rejects_missing_manual_trigger(tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "schedule.yml").write_text(
        "name: scheduled\n\non:\n  schedule:\n    - cron: '0 0 * * *'\n\njobs:\n  bad:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo bad\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is False
    assert result["issues"][0]["forbidden_triggers"] == ["schedule"]
    assert result["issues"][0]["missing_workflow_dispatch"] is True


def test_scheduled_workflow_on_the_allowlist_is_accepted(tmp_path: Path) -> None:
    """의도적인 cron 은 허용한다. 가드의 목적은 커밋마다 CI가 터지는 것을 막는 것이다."""

    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "surge-daily-0800-kst.yml").write_text(
        "name: scheduled\n\non:\n  schedule:\n    - cron: '0 23 * * 0-4'\n  workflow_dispatch:\n\n"
        "jobs:\n  ok:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is True


def test_allowlisted_workflow_still_needs_manual_trigger(tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "surge-mine-rules.yml").write_text(
        "name: scheduled\n\non:\n  schedule:\n    - cron: '0 20 1 * *'\n\n"
        "jobs:\n  bad:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo bad\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is False
    assert result["issues"][0]["missing_workflow_dispatch"] is True


def test_push_trigger_is_still_rejected_on_allowlisted_file(tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "surge-daily-0800-kst.yml").write_text(
        "name: scheduled\n\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n\n"
        "jobs:\n  bad:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo bad\n",
        encoding="utf-8",
    )

    result = check_workflows(workflow_dir)

    assert result["ok"] is False
    assert result["issues"][0]["forbidden_triggers"] == ["push"]
