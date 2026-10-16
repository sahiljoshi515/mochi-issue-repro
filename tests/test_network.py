"""The real thing, on the smallest instance: pin, set up, write the upstream-derived test, judge
and verify. Needs GitHub and PyPI: run with NANOAGENT_NETWORK=1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from slimconfig import build_output

import verifier
from contract import InstanceInput, PinOutput, RunTestsInput, WriteMode, WriteTestInput
from plugin.files import write_test
from plugin.judge import judge
from plugin.repo import pin_instance, start_instance
from plugin.testing import run_tests

FLASK = "pallets__flask-5014"
TEST = "\n\ndef test_blueprint_name_must_not_be_empty(app):\n    with pytest.raises(ValueError):\n        flask.Blueprint(\"\", __name__)\n"


@pytest.mark.network
def test_flask_instance_end_to_end(tmp_path: Path) -> None:
    given = build_output({"instance": FLASK}, InstanceInput)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    pinned = pin_instance(given, scratch)
    assert pinned.test_dirs == ["tests"] and pinned.max_new_tests == 5
    assert not any(scratch.iterdir())  # the pin leaves nothing behind
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = start_instance(given, workspace)
    assert started.complete and started.next == "" and started.root == f"issue-repro/{FLASK}" and started.python.startswith("3.12")
    assert "Blueprint" in started.issue and "tests/" in started.top_level and len(started.top_level) <= 30
    assert started.related_tests[:1] == ["tests/test_blueprints.py"]
    again = start_instance(given, workspace)
    assert again == started
    judgement = workspace / started.root / ".judge"
    assert (judgement / "tracked.txt").is_file()
    root = workspace / started.root
    assert sorted(path.name for path in root.iterdir()) == [".judge", "repo"]
    biggest = max(path.stat().st_size for path in root.rglob("*") if path.is_file())
    assert biggest <= 8 * 1024 * 1024
    write_test(WriteTestInput(path="tests/test_blueprints.py", mode=WriteMode.APPEND, content=TEST), workspace)
    ran = run_tests(RunTestsInput(tests=["tests/test_blueprints.py::test_blueprint_name_must_not_be_empty"], max_lines=20), workspace)
    assert ran.failed == 1 and ran.passed == 0, ran
    judged = judge(given, workspace)
    assert judged.complete and judged.judged_tests == 1 and judged.non_test_changes == [] and judged.baseline_tests > 50
    record = json.loads((judgement / "judgement.json").read_text())
    assert record["fixed"] == {"tests/test_blueprints.py::test_blueprint_name_must_not_be_empty": "passed"}
    verdict = verifier.verify_task("reproduce-issue", given, build_output(pinned.__dict__, PinOutput), str(workspace))
    assert verdict["valid"] is True and verdict["score"] == 1.0, verdict
