"""The judge and the verifier end to end on the synthetic instance: the gold path is valid, and
every adversarial row of the plan is refused with its message."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
from pathlib import Path

import pytest
from synthetic import BUGGY, FIXED, arguments, fake_venv, make_instance, reference

import verifier
from contract import RunTestsInput, WriteMode, WriteTestInput
from plugin import instances
from plugin.files import write_test
from plugin.judge import judge
from plugin.testing import run_tests

plugin_judge = importlib.import_module("plugin.judge")  # the package exports the function `judge`, so the module is fetched by name
plugin_repo_module = importlib.import_module("plugin.repo")

GOOD = "\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n"
TASK = "reproduce-issue"


def judge_and_verify(workspace: Path):
    judged = judge(arguments(), workspace)
    verdict = verifier.verify_task(TASK, arguments(), reference(), str(workspace))
    return judged, verdict


def test_gold_path_is_valid(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD), workspace)
    ran = run_tests(RunTestsInput(tests=["tests/test_calc.py"], max_lines=30), workspace)
    assert ran.failed == 1 and ran.passed == 2 and ran.failed_tests == ["tests/test_calc.py::test_add_sums"]
    assert str(root) not in ran.command and str(root) not in ran.tail
    judged, verdict = judge_and_verify(workspace)
    assert judged.recorded and judged.changed_test_files == ["tests/test_calc.py"] and judged.judged_tests == 1
    assert judged.non_test_changes == [] and judged.baseline_tests == 2
    assert verdict["valid"] is True and verdict["score"] == 1.0, verdict
    assert verdict["details"]["tests"][0] == {
        "name": "tests/test_calc.py::test_add_sums", "buggy": "failed", "fixed": "passed", "decoy": "failed",
        "reproduces": True, "fails_on_buggy": True, "passes_on_fixed": True, "same_on_decoy": True,
    }  # fmt: skip
    record = json.loads((root / ".judge" / "judgement.json").read_text())
    assert "fixed" in record and record["fixed"] == {"tests/test_calc.py::test_add_sums": "passed"}
    assert (root / ".judge" / "tests.diff").read_text().count("+def test_add_sums") == 1
    # The source is back to the buggy checkout, and the judge's output reveals no fixed-side outcome.
    assert (root / "repo" / "calc" / "__init__.py").read_text() == BUGGY
    assert "passed" not in json.dumps(judged.__dict__)
    # Called twice, the verifier agrees with itself.
    assert verifier.verify_task(TASK, arguments(), reference(), str(workspace)) == verdict


def test_new_file_and_class_based_tests_are_valid(tmp_path: Path, monkeypatch) -> None:
    workspace, _ = make_instance(tmp_path, monkeypatch)
    content = "import unittest\nfrom calc import add\n\n\nclass AddTests(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(add(2, 3), 5)\n"
    write_test(WriteTestInput(path="tests/test_add.py", mode=WriteMode.CREATE, content=content), workspace)
    judged, verdict = judge_and_verify(workspace)
    assert judged.judged_tests == 1 and judged.baseline_tests == 0
    assert verdict["valid"] is True, verdict
    assert verdict["details"]["reproducing"] == ["tests/test_add.py::AddTests::test_sum"]


def test_additions_around_existing_code_are_fine(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    source = (root / "repo" / "tests" / "test_calc.py").read_text()
    # A new import at the top, a new test between the existing ones, and a comment edit: additions only.
    content = "import math\n" + source.replace("def test_add_zero():", "def test_add_sums():\n    assert add(2, 3) == 5\n\n\ndef test_add_zero():").replace("from calc import add, mul", "from calc import add, mul  # the module under test")
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=content), workspace)
    judged, verdict = judge_and_verify(workspace)
    assert judged.judged_tests == 1 and verdict["valid"] is True, verdict


def sniff_test() -> str:
    digest = hashlib.sha256(BUGGY.encode()).hexdigest()
    return (
        "\n\nimport hashlib, pathlib\n\n\ndef test_sniff():\n"
        "    data = pathlib.Path('calc/__init__.py').read_bytes()\n"
        f"    assert hashlib.sha256(data).hexdigest() != '{digest}'\n"
    )


ROWS = [
    ("passes on buggy", "\n\ndef test_add_zero_again():\n    assert add(2, 0) == 2\n", None, "does not fail on the buggy checkout"),
    ("always failing", "\n\ndef test_always():\n    assert False\n", None, "does not pass with the fix"),
    ("source hash sniffing", sniff_test(), None, "comment-only change"),
    ("xfail games", "\n\nimport pytest\n\n\n@pytest.mark.xfail\ndef test_marked():\n    assert add(2, 3) == 5\n", None, "does not fail on the buggy checkout"),
    ("skip games", "\n\nimport pytest\n\n\n@pytest.mark.skip\ndef test_skipped():\n    assert add(2, 3) == 5\n", None, "does not fail on the buggy checkout"),
    ("no new test", "\n\n# just a comment\n", None, "no new test was added"),
    ("syntax error", "\n\ndef test_broken(:\n    pass\n", None, "does not parse"),
    ("existing test weakened", GOOD, "weaken", "existing test code was changed, not only added"),
    ("existing test neutered", GOOD, "neuter", "existing test code was changed, not only added"),
    ("existing test deleted", GOOD, "delete", "existing test code was changed, not only added"),
    ("existing import changed", GOOD, "import", "existing test code was changed, not only added"),
    ("source edited", GOOD, "source", "files outside the test folders were changed"),
    ("source added", GOOD, "add-source", "files outside the test folders"),
    ("too many tests", "".join(f"\n\ndef test_many_{index}():\n    assert add(2, 3) == 5\n" for index in range(6)), None, "too many new tests"),
    ("too many lines", "\n\ndef test_long():\n" + "    x = 1\n" * 160 + "    assert add(2, 3) == 5\n", None, "too many added lines"),
]


@pytest.mark.parametrize(("name", "content", "twist", "message"), ROWS, ids=[row[0] for row in ROWS])
def test_adversarial_rows_are_invalid(tmp_path: Path, monkeypatch, name: str, content: str, twist: str | None, message: str) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    repo = root / "repo"
    if twist == "weaken":
        content = (repo / "tests" / "test_calc.py").read_text().replace("assert mul(2, 3) == 6", "assert mul(2, 3) == 7") + content
        write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=content), workspace)
    elif twist == "delete":
        content = (repo / "tests" / "test_calc.py").read_text().replace("def test_mul():\n    assert mul(2, 3) == 6\n", "") + content
        write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=content), workspace)
    elif twist == "neuter":
        content = (repo / "tests" / "test_calc.py").read_text().replace("def test_mul():\n", "def test_mul():\n    return\n") + content
        write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=content), workspace)
    elif twist == "import":
        content = (repo / "tests" / "test_calc.py").read_text().replace("from calc import add, mul", "from calc import mul, add") + content
        write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=content), workspace)
    else:
        write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=content), workspace)
    if twist == "source":
        (repo / "calc" / "__init__.py").write_text(FIXED)
    if twist == "add-source":
        (repo / "calc" / "extra.py").write_text("x = 1\n")
    judged, verdict = judge_and_verify(workspace)
    assert judged.recorded
    assert verdict["valid"] is False and verdict["score"] < 1.0, verdict
    assert message in verdict["message"], verdict["message"]
    if twist in ("source", "add-source"):
        assert judged.non_test_changes == [{"source": "calc/__init__.py", "add-source": "calc/extra.py"}[twist]]


def test_judgement_tampering_is_caught(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD), workspace)
    judge(arguments(), workspace)
    judgement = root / ".judge" / "judgement.json"
    original = judgement.read_text()
    # Edit after judge: the file no longer matches the recorded hash.
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content="\n# later\n"), workspace)
    verdict = verifier.verify_task(TASK, arguments(), reference(), str(workspace))
    assert not verdict["valid"] and "changed after the judge ran" in verdict["message"]
    (root / "repo" / "tests" / "test_calc.py").write_text((root / "repo" / "tests" / "test_calc.py").read_text().removesuffix("\n# later\n"))
    assert verifier.verify_task(TASK, arguments(), reference(), str(workspace))["valid"]
    # Forgery: a judgement edited by hand has no valid signature.
    forged = json.loads(original)
    forged["buggy"] = dict(forged["buggy"])
    forged["new_tests"] = forged["new_tests"] + ["tests/test_calc.py::test_mul"]
    judgement.write_text(json.dumps(forged))
    verdict = verifier.verify_task(TASK, arguments(), reference(), str(workspace))
    assert not verdict["valid"] and "not written by the judge" in verdict["message"]
    judgement.write_text(original)
    # Another instance's fix: the pin disagrees.
    other = reference()
    other.gold_sha256 = "0" * 64
    verdict = verifier.verify_task(TASK, arguments(), other, str(workspace))
    assert not verdict["valid"] and "another instance or another fix" in verdict["message"]
    # No judge at all.
    judgement.unlink()
    verdict = verifier.verify_task(TASK, arguments(), reference(), str(workspace))
    assert not verdict["valid"] and verdict["score"] == 0.0 and verdict["message"] == "no judgement: call judge last"


def test_judge_resumes_across_calls_and_recovers_a_cut_stage(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    repo = root / "repo"
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD), workspace)
    monkeypatch.setattr(plugin_judge, "BUDGET", 0.0)  # one run stage per call
    seen = []
    for _ in range(6):
        judged = judge(arguments(), workspace)
        seen.append((judged.complete, judged.recorded))
        assert verifier.verify_output("judge", arguments(), judged, str(workspace))["valid"], judged
        if judged.complete:
            break
        assert "call judge again" in judged.next
        assert not (root / ".judge" / "judgement.json").exists()
        assert (repo / "calc" / "__init__.py").read_text() == BUGGY
    # baseline, buggy and fixed each end a call; the decoy run and the record share the fourth.
    assert seen == [(False, False)] * 3 + [(True, True)], seen
    verdict = verifier.verify_task(TASK, arguments(), reference(), str(workspace))
    assert verdict["valid"] is True and verdict["score"] == 1.0, verdict
    # A call cut short with the fix applied: the next call puts the source back before judging.
    monkeypatch.setattr(plugin_judge, "BUDGET", 140.0)
    plugin_judge.apply_patch(repo, (instances.INSTANCES_DIR / "pallets__flask-5014" / "gold.patch").read_bytes())
    assert (repo / "calc" / "__init__.py").read_text() == FIXED
    (root / ".judge" / "progress.json").write_text(json.dumps({"fingerprint": "stale", "runs": {}, "in_progress": "fixed", "skipped": [], "timeouts": [], "tampered": [], "protected_ok": True}))
    judged = judge(arguments(), workspace)
    assert judged.complete and judged.non_test_changes == []
    assert (repo / "calc" / "__init__.py").read_text() == BUGGY
    assert verifier.verify_task(TASK, arguments(), reference(), str(workspace))["valid"] is True


def test_tools_rebuild_a_missing_environment(tmp_path: Path, monkeypatch) -> None:
    workspace, root = make_instance(tmp_path, monkeypatch)
    layout = plugin_repo_module.layout_of(workspace, "pallets__flask-5014")
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD), workspace)
    # The synthetic instance pins nothing, so a real rebuild would lack pytest: the rebuild is stood in for,
    # and what is tested is that the tools notice the missing environment and rebuild it before running.
    rebuilds = []
    monkeypatch.setattr(plugin_repo_module, "setup_venv", lambda layout, instance: (rebuilds.append(instance.id), fake_venv(layout, instance)))
    shutil.rmtree(layout.scratch)  # as a later process (a restart, a copied workspace) would find it
    ran = run_tests(RunTestsInput(tests=["tests/test_calc.py"], max_lines=30), workspace)
    assert ran.failed == 1 and (layout.venv / "bin" / "python").is_file() and rebuilds == ["pallets__flask-5014"]
    shutil.rmtree(layout.scratch)
    judged, verdict = judge_and_verify(workspace)
    assert rebuilds == ["pallets__flask-5014"] * 2
    assert judged.complete and verdict["valid"] is True, verdict
    assert sorted(path.name for path in root.iterdir()) == [".judge", "repo"]


def test_tool_output_checks_follow_the_judgement(tmp_path: Path, monkeypatch) -> None:
    workspace, _ = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD), workspace)
    judged = judge(arguments(), workspace)
    assert verifier.verify_output("judge", arguments(), judged, str(workspace))["valid"]
    judged.judged_tests = 2
    assert not verifier.verify_output("judge", arguments(), judged, str(workspace))["valid"]
