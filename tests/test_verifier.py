"""The verifier on hand-made judgements: the plan's adversarial rows refused with their messages,
and every tool's input and output checks. The judge's real records are covered in test_judge.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from slimconfig import build_output
from synthetic import FILES, arguments, make_instance, reference

import verifier
from contract import TOOLS, Tool
from plugin.repo import digests, tracked_text

TASK = "reproduce-issue"
TEST = "tests/test_calc.py::test_add_sums"


def canonical_signature(record: dict, key: str) -> str:
    return hashlib.sha256(f"{key}\n{json.dumps(record, sort_keys=True, separators=(',', ':'))}".encode()).hexdigest()


def judgement(root: Path, ref, **changes) -> dict:
    """A gold judgement for the synthetic instance, with ``changes`` applied, signed and written."""
    repo = root / "repo"
    test_file = repo / "tests" / "test_calc.py"
    _, tracked_sha, protected_sha = digests(repo, ("tests",))
    record = {
        "version": 1,
        "complete": True,
        "instance": ref.instance,
        "repo": ref.repo,
        "base_commit": ref.base_commit,
        "gold_sha256": ref.gold_sha256,
        "tracked_list_sha256": tracked_sha,
        "protected_tree_sha256": protected_sha,
        "protected_tree_ok": True,
        "test_dirs": ["tests"],
        "changed_test_files": [{"path": "tests/test_calc.py", "sha256": hashlib.sha256(test_file.read_bytes()).hexdigest(), "added_lines": 4, "tracked": True, "exists": True}],
        "non_test_changes": [],
        "new_tests": [TEST],
        "syntax_errors": [],
        "modified_existing": [],
        "tampered": [],
        "skipped_runs": [],
        "timeouts": [],
        "baseline": {"tests/test_calc.py::test_mul": "passed", "tests/test_calc.py::test_add_zero": "passed"},
        "buggy": {"tests/test_calc.py::test_mul": "passed", "tests/test_calc.py::test_add_zero": "passed", TEST: "failed"},
        "fixed": {TEST: "passed"},
        "decoy": {TEST: "failed"},
        "collection_errors": {"baseline": [], "buggy": [], "fixed": [], "decoy": []},
        "recorded_runs": {"baseline": True, "buggy": True, "fixed": True, "decoy": True},
        "run_seconds": {"baseline": 0.2, "buggy": 0.2, "fixed": 0.1, "decoy": 0.1},
        "seconds": 1.0,
    }
    record.update(changes)
    record["signature"] = canonical_signature(record, ref.judge_key)
    (root / ".judge" / "judgement.json").write_text(json.dumps(record), encoding="utf-8")
    return record


@pytest.fixture
def setup(tmp_path: Path, monkeypatch):
    workspace, root = make_instance(tmp_path, monkeypatch)
    (root / "repo" / "tests" / "test_calc.py").write_text(FILES["tests/test_calc.py"] + "\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n")
    return workspace, root, reference()


def verdict(workspace: Path, ref=None):
    return verifier.verify_task(TASK, arguments(), ref or reference(), str(workspace))


def test_approves_a_gold_judgement(setup) -> None:
    workspace, root, ref = setup
    judgement(root, ref)
    found = verdict(workspace)
    assert found["valid"] is True and found["score"] == 1.0
    assert found["details"]["reproducing"] == [TEST] and found["details"]["existing_tests"] == 2
    assert all(check["ok"] for check in found["details"]["checks"])


ROWS = [
    ("passes on buggy", {"buggy": {"tests/test_calc.py::test_mul": "passed", "tests/test_calc.py::test_add_zero": "passed", TEST: "passed"}, "decoy": {TEST: "passed"}}, "does not fail on the buggy checkout"),
    ("errors on buggy are fine but fixed must pass", {"fixed": {TEST: "failed"}}, "does not pass with the fix"),
    ("decoy differs", {"decoy": {TEST: "passed"}}, "comment-only change"),
    ("collection error", {"collection_errors": {"baseline": [], "buggy": ["tests/test_calc.py"], "fixed": [], "decoy": []}}, "does not fail on the buggy checkout"),
    ("skipped on buggy", {"buggy": {"tests/test_calc.py::test_mul": "passed", "tests/test_calc.py::test_add_zero": "passed", TEST: "skipped"}, "decoy": {TEST: "skipped"}}, "does not fail"),
    ("missing from fixed", {"fixed": {}}, "does not pass with the fix"),
    ("existing test now fails", {"buggy": {"tests/test_calc.py::test_mul": "failed", "tests/test_calc.py::test_add_zero": "passed", TEST: "failed"}}, "existing tests changed outcome"),
    ("existing test gone", {"buggy": {"tests/test_calc.py::test_add_zero": "passed", TEST: "failed"}}, "existing tests changed outcome"),
    ("existing code edited", {"modified_existing": ["tests/test_calc.py"]}, "existing test code was changed, not only added"),
    ("source changed", {"non_test_changes": ["calc/__init__.py"]}, "files outside the test folders were changed"),
    ("no new test", {"new_tests": []}, "no new test was added"),
    ("too many tests", {"new_tests": [f"tests/test_calc.py::test_{index}" for index in range(6)]}, "too many new tests"),
    ("too many lines", {"changed_test_files": [{"path": "tests/test_calc.py", "sha256": "", "added_lines": 151, "tracked": True, "exists": True}]}, "changed after the judge ran"),
    ("conftest written", {"changed_test_files": [{"path": "tests/conftest.py", "sha256": "", "added_lines": 1, "tracked": True, "exists": True}]}, "may not be written"),
    ("helper module written", {"changed_test_files": [{"path": "tests/helpers.py", "sha256": "", "added_lines": 1, "tracked": False, "exists": True}]}, "named test"),
    ("test file deleted", {"changed_test_files": [{"path": "tests/test_calc.py", "sha256": "", "added_lines": 0, "tracked": True, "exists": False}]}, "was deleted"),
    ("syntax error", {"syntax_errors": ["tests/test_calc.py"]}, "does not parse"),
    ("tampered during runs", {"tampered": ["fixed: protected files"], "protected_tree_ok": False}, "files outside the test folders differ"),
    ("timed out", {"timeouts": ["buggy"]}, "timed out"),
    ("another fix", {"gold_sha256": "f" * 64}, "another instance or another fix"),
    ("another checkout", {"tracked_list_sha256": "f" * 64}, "list of the checkout's files differs"),
    ("judge did not finish", {"complete": False}, "did not finish: call judge again"),
]


@pytest.mark.parametrize(("name", "changes", "message"), ROWS, ids=[row[0] for row in ROWS])
def test_refuses_each_adversarial_row(setup, name: str, changes: dict, message: str) -> None:
    workspace, root, ref = setup
    judgement(root, ref, **changes)
    found = verdict(workspace)
    assert found["valid"] is False and found["score"] < 1.0, found
    assert message in found["message"], found["message"]
    assert found == verdict(workspace)  # deterministic


def test_too_many_lines_with_a_true_hash(setup) -> None:
    workspace, root, ref = setup
    sha = hashlib.sha256((root / "repo" / "tests" / "test_calc.py").read_bytes()).hexdigest()
    judgement(root, ref, changed_test_files=[{"path": "tests/test_calc.py", "sha256": sha, "added_lines": 151, "tracked": True, "exists": True}])
    found = verdict(workspace)
    assert not found["valid"] and "too many added lines" in found["message"]


def test_refuses_a_forged_or_missing_judgement(setup) -> None:
    workspace, root, ref = setup
    record = judgement(root, ref)
    record["signature"] = "0" * 64
    (root / ".judge" / "judgement.json").write_text(json.dumps(record))
    found = verdict(workspace)
    assert not found["valid"] and "not written by the judge" in found["message"]
    (root / ".judge" / "judgement.json").write_text("not json")
    found = verdict(workspace)
    assert not found["valid"] and found["score"] == 0.0 and "no judgement" in found["message"]
    (root / ".judge" / "judgement.json").unlink()
    assert verdict(workspace)["message"] == "no judgement: call judge last"


def test_refuses_source_edits_and_new_source_files_behind_the_judgement(setup) -> None:
    workspace, root, ref = setup
    judgement(root, ref)
    (root / "repo" / "calc" / "extra.py").write_text("x = 1\n")
    found = verdict(workspace)
    assert not found["valid"] and "outside the test folders differ" in found["message"] and "calc/extra.py" in found["message"]
    (root / "repo" / "calc" / "extra.py").unlink()
    (root / "repo" / "calc" / "__init__.py").write_text("changed\n")
    found = verdict(workspace)
    assert not found["valid"] and "outside the test folders differ" in found["message"]


def test_refuses_a_changed_file_list(setup) -> None:
    workspace, root, ref = setup
    judgement(root, ref)
    tracked = root / ".judge" / "tracked.txt"
    tracked.write_text(tracked_text(["README.md"]))
    found = verdict(workspace)
    assert not found["valid"] and "list of the checkout's files differs" in found["message"]


# ----- Tool checks -----


def given(tool: str, value: dict):
    return build_output(value, TOOLS[Tool(tool)][0])


def made(tool: str, value: dict):
    return build_output(value, TOOLS[Tool(tool)][1])


def test_checks_tool_inputs() -> None:
    ok = lambda tool, value: verifier.verify_input(tool, given(tool, value))["valid"]
    assert ok("list_files", {"path": "", "max_entries": 100}) and not ok("list_files", {"path": "../x", "max_entries": 100})
    assert not ok("list_files", {"path": "", "max_entries": 501}) and not ok("list_files", {"path": ".git", "max_entries": 5})
    assert ok("read_file", {"path": "a/b.py", "start_line": 1, "max_lines": 200})
    assert not ok("read_file", {"path": "a/b.py", "start_line": 0, "max_lines": 200})
    assert not ok("read_file", {"path": "a/b.py", "start_line": 1, "max_lines": 201})
    assert not ok("read_file", {"path": "/etc/passwd", "start_line": 1, "max_lines": 5})
    assert ok("search", {"pattern": "def x", "glob": "*.py", "max_hits": 50}) and not ok("search", {"pattern": "", "glob": "*", "max_hits": 5})
    assert not ok("search", {"pattern": "x", "glob": "../*", "max_hits": 5}) and not ok("search", {"pattern": "x", "glob": "*", "max_hits": 51})
    assert ok("write_test", {"path": "tests/test_x.py", "mode": "create", "content": "x"})
    for bad in ("tests/conftest.py", "tests/__init__.py", "tests/helper.py", "tests/test_sqlite.py", "../tests/test_x.py", "tests/pyproject.toml", ".judge/test_x.py"):
        assert not ok("write_test", {"path": bad, "mode": "create", "content": "x"}), bad
    assert not ok("write_test", {"path": "tests/test_x.py", "mode": "create", "content": "#" * 70000})
    assert not ok("write_test", {"path": "tests/test_x.py", "mode": "create", "content": "a\0b"})
    assert ok("run_tests", {"tests": ["tests/test_x.py", "tests/test_x.py::T::test_y"], "max_lines": 60})
    for bad in (["-x"], ["--help"], ["tests/test_x.py", "../tests/test_y.py"], [], [f"tests/t{index}.py" for index in range(21)], ["tests/x.txt"], ["tests/test_x.py::"]):
        assert not ok("run_tests", {"tests": bad, "max_lines": 60}), bad
    assert not ok("run_tests", {"tests": ["tests/test_x.py"], "max_lines": 61})
    assert ok("pin_instance", {"instance": "pallets__flask-5014"}) and ok("judge", {"instance": "pallets__flask-5014"})


def test_checks_tool_outputs(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    ws = str(workspace)
    check = lambda tool, value, output: verifier.verify_output(tool, given(tool, value), made(tool, output), ws)["valid"]
    pin = {"instance": "pallets__flask-5014", "repo": "example/calc", "base_commit": "0" * 40, "gold_sha256": "a" * 64, "judge_key": "b" * 64, "tracked_list_sha256": "c" * 64, "protected_tree_sha256": "d" * 64, "test_dirs": ["tests"], "max_new_tests": 5, "max_added_lines": 150}
    assert check("pin_instance", {"instance": "pallets__flask-5014"}, pin)
    assert not check("pin_instance", {"instance": "pallets__flask-5014"}, pin | {"gold_sha256": "nope"})
    assert not check("pin_instance", {"instance": "pallets__flask-5014"}, pin | {"test_dirs": []})
    start = json.loads((root / ".judge" / "ready.json").read_text())["output"]
    assert check("start_instance", {"instance": "pallets__flask-5014"}, start)
    assert not check("start_instance", {"instance": "pallets__flask-5014"}, start | {"root": "issue-repro/other"})
    assert not check("start_instance", {"instance": "pallets__flask-5014"}, start | {"framework": "nose"})
    assert not check("start_instance", {"instance": "pallets__flask-5014"}, start | {"next": "call again"})
    assert not check("start_instance", {"instance": "pallets__flask-5014"}, start | {"top_level": ["x"] * 31})
    unfinished = start | {"complete": False, "next": "call start_instance again", "top_level": [], "related_tests": []}
    assert check("start_instance", {"instance": "pallets__flask-5014"}, unfinished)
    assert not check("start_instance", {"instance": "pallets__flask-5014"}, unfinished | {"next": ""})
    judged = {"recorded": False, "changed_test_files": [], "non_test_changes": [], "judged_tests": 0, "baseline_tests": 0, "complete": False, "next": "call judge again", "seconds": 1.0}
    assert check("judge", {"instance": "pallets__flask-5014"}, judged)
    assert not check("judge", {"instance": "pallets__flask-5014"}, judged | {"recorded": True})
    assert not check("judge", {"instance": "pallets__flask-5014"}, judged | {"complete": True, "next": ""})  # no judgement written
    listing = {"path": "", "entries": [{"name": "a", "kind": "file", "size": 1}], "total": 1, "truncated": False}
    assert check("list_files", {"path": "", "max_entries": 1}, listing)
    assert not check("list_files", {"path": "", "max_entries": 1}, listing | {"entries": listing["entries"] * 2})
    read = {"path": "a.py", "start_line": 1, "end_line": 2, "total_lines": 2, "content": "a\nb", "truncated": False}
    assert check("read_file", {"path": "a.py", "start_line": 1, "max_lines": 2}, read)
    assert not check("read_file", {"path": "a.py", "start_line": 1, "max_lines": 2}, read | {"content": "a\n" + "b" * 9000})
    assert not check("read_file", {"path": "a.py", "start_line": 1, "max_lines": 1}, read)
    assert not check("read_file", {"path": "a.py", "start_line": 1, "max_lines": 2}, read | {"end_line": 3})
    found = {"pattern": "a", "hits": [{"path": "a.py", "line": 1, "text": "a"}], "total": 1, "truncated": False}
    assert check("search", {"pattern": "a", "glob": "*", "max_hits": 1}, found)
    assert not check("search", {"pattern": "a", "glob": "*", "max_hits": 1}, found | {"hits": found["hits"] * 2})
    assert not check("search", {"pattern": "a", "glob": "*", "max_hits": 1}, found | {"hits": [{"path": "../x", "line": 1, "text": "a"}]})
    (root / "repo" / "tests" / "test_new.py").write_text("x = 1\n")
    wrote = {"path": "tests/test_new.py", "bytes": 6, "created": True}
    assert check("write_test", {"path": "tests/test_new.py", "mode": "create", "content": "x = 1\n"}, wrote)
    assert not check("write_test", {"path": "tests/test_new.py", "mode": "create", "content": "y = 1\n"}, wrote)
    assert check("write_test", {"path": "tests/test_new.py", "mode": "append", "content": "1\n"}, wrote)
    assert not check("write_test", {"path": "tests/test_other.py", "mode": "create", "content": "x = 1\n"}, wrote | {"path": "tests/test_other.py"})
    ran = {"command": "python -m pytest", "exit_code": 1, "passed": 1, "failed": 1, "errors": 0, "skipped": 0, "failed_tests": ["t"], "tail": "a\nb", "seconds": 0.1}
    assert check("run_tests", {"tests": ["tests/test_x.py"], "max_lines": 2}, ran)
    assert not check("run_tests", {"tests": ["tests/test_x.py"], "max_lines": 2}, ran | {"tail": "a\nb\nc\nd"})
    assert not check("run_tests", {"tests": ["tests/test_x.py"], "max_lines": 2}, ran | {"passed": -1})
