"""The judge and the verdict end to end on the synthetic instance: the gold path is valid with all
twenty constraints holding, and each adversarial row fails on its own constraint first."""

from __future__ import annotations

import dataclasses
import importlib
import json
from pathlib import Path

import pytest
from synthetic import BUGGY, INSTANCE, TASK, arguments, make_instance, submission

import verifier
from contract import WriteMode, WriteTestInput
from plugin import upstream
from plugin.files import write_test
from plugin.judge import judge
from plugin.repo import judge_key

plugin_judge = importlib.import_module("plugin.judge")
GOOD = "\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n"
ADDED = "tests/test_calc.py::test_add_sums"


def verdict_of(workspace: Path, reference, output) -> dict:
    found = verifier.verify_task(TASK, arguments(), output, reference, str(workspace))
    assert verifier.verify_task(TASK, arguments(), output, reference, str(workspace)) == found  # deterministic
    return found


def first_failed(found: dict) -> str:
    return next(row["id"] for row in found["details"]["constraints"] if row["ok"] is False)


def run_case(tmp_path, monkeypatch, content: str, *, path: str = "tests/test_calc.py", mode: WriteMode = WriteMode.APPEND, after=None, output=None):
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path=path, mode=mode, content=content, run=False), workspace)
    judged = judge(arguments(), workspace)
    if after is not None:
        after(workspace, layout)
    found = verdict_of(workspace, reference, output or submission(judged.new_tests, judged.changed_files))
    return workspace, layout, judged, found


def test_gold_path_is_valid_and_reveals_no_outcome(tmp_path: Path, monkeypatch) -> None:
    _, layout, judged, found = run_case(tmp_path, monkeypatch, GOOD)
    assert judged.recorded and judged.complete and judged.new_tests == [ADDED] and judged.changed_files == ["tests/test_calc.py"]
    assert judged.baseline_tests == 2 and judged.non_test_changes == []
    assert "passed" not in json.dumps(judged.__dict__) and "failed" not in json.dumps(judged.__dict__)
    assert found["valid"] is True and found["score"] == 1.0, found["message"]
    assert all(row["ok"] is True for row in found["details"]["constraints"]) and len(found["details"]["constraints"]) == 20
    assert found["details"]["tests"] == [{"name": ADDED, "buggy_1": "failed", "buggy_2": "failed", "fixed_1": "passed", "fixed_2": "passed", "decoy": "failed", "decoy_fixed": "passed", "crash": ["AssertionError"]}]
    assert found["message"].startswith("Reproduced: 1 new test(s) fail on the buggy commit")
    assert "+def test_add_sums" in found["details"]["tests_diff"]
    # The checkout is back at the buggy commit; the copies the verifier reads are in the workspace.
    assert (layout.repo / "calc" / "__init__.py").read_text() == BUGGY
    assert (layout.reproduction / "tests" / "test_calc.py").is_file() and (layout.pristine / "tests" / "test_calc.py").is_file()


def record_of(layout) -> dict:
    return json.loads((layout.judge_dir / "judgement.json").read_text())


def test_the_fix_is_fetched_when_judging(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    assert upstream.OPENER.dataset_calls() == 0  # set-up read the bundled bug report
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    assert judged.complete and upstream.OPENER.dataset_calls() == 1 and record_of(layout)["fix_source"] == "dataset"
    found = verdict_of(workspace, reference, submission(judged.new_tests, judged.changed_files))
    assert found["valid"] is True and found["details"]["provenance"]["fix_source"] == "dataset"


def test_an_outage_falls_back_to_the_pull_request(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    upstream.OPENER.dataset_down = True
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    assert judged.complete and record_of(layout)["fix_source"] == "pull_request"
    found = verdict_of(workspace, reference, submission(judged.new_tests, judged.changed_files))
    assert found["valid"] is True, found["message"]


@pytest.mark.parametrize(("fallback", "words"), [(True, "then could not fetch the pull request's diff"), (False, "no other source")])
def test_no_source_answering_records_nothing(tmp_path: Path, monkeypatch, fallback: bool, words: str) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch, fallback=fallback)
    upstream.OPENER.dataset_down = upstream.OPENER.github_down = True
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    assert not judged.complete and not judged.recorded and words in judged.next and "Nothing was judged: call judge again" in judged.next
    assert not (layout.judge_dir / "judgement.json").exists()
    assert verifier.verify_output("judge", arguments(), judged, str(workspace))["valid"]
    early = verdict_of(workspace, reference, submission([ADDED], ["tests/test_calc.py"]))
    assert early["valid"] is False and first_failed(early) == "judged"  # no verdict rests on a run without the fix
    upstream.OPENER.dataset_down = False
    again = judge(arguments(), workspace)
    assert again.complete and verdict_of(workspace, reference, submission(again.new_tests, again.changed_files))["valid"] is True


def test_a_source_outside_the_pin_is_not_authentic(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch, fallback=False)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    record = record_of(layout)
    record.pop("signature")
    record["fix_source"] = "pull_request"  # re-signed: the key is public, the source is not one the pin allows
    record["signature"] = plugin_judge.sign(record, judge_key(record["fix_sha256"]))
    (layout.judge_dir / "judgement.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    found = verdict_of(workspace, reference, submission(judged.new_tests, judged.changed_files))
    assert found["valid"] is False and first_failed(found) == "judgement_authentic" and "fix_source" in json.dumps(found["details"]["constraints"])


def test_a_timed_out_run_says_what_to_do(tmp_path: Path, monkeypatch) -> None:
    real = plugin_judge.run_suite

    def slow_buggy(instance, layout, targets, **options):
        found = real(instance, layout, targets, **options)
        return dataclasses.replace(found, timed_out=True) if options.get("label") == "judge-buggy_1" else found

    monkeypatch.setattr(plugin_judge, "run_suite", slow_buggy)
    workspace, _, judged, found = run_case(tmp_path, monkeypatch, GOOD)
    assert judged.complete and judged.next.startswith("Runs timed out (buggy_1)") and "new test file" in judged.next
    assert found["valid"] is False and first_failed(found) == "runs_complete" and "(timed out)" in found["message"]
    assert judge(arguments(), workspace).next == judged.next  # the repeat answer says the same


def test_judge_called_again_answers_without_rerunning(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, _ = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    first = judge(arguments(), workspace)
    record = (layout.judge_dir / "judgement.json").read_bytes()
    monkeypatch.setattr(plugin_judge, "run_suite", lambda *a, **k: pytest.fail("judge re-ran tests"))
    again = judge(arguments(), workspace)
    assert again.complete and again.new_tests == first.new_tests and (layout.judge_dir / "judgement.json").read_bytes() == record


def test_conditional_skips_that_do_not_fire_are_judged_by_outcome(tmp_path: Path, monkeypatch) -> None:
    content = (
        "\n\nimport sys\n\nimport pytest\n\n\n@pytest.mark.skipif(sys.version_info < (3, 0), reason='old')\n"
        "@pytest.mark.xfail(sys.platform == 'nowhere', reason='elsewhere')\ndef test_add_sums():\n"
        "    if sys.version_info < (3, 0):\n        pytest.skip('old')\n    assert add(2, 3) == 5\n"
    )
    _, _, _, found = run_case(tmp_path, monkeypatch, content)
    assert found["valid"] is True, found["message"]


def test_new_module_with_a_class_is_valid(tmp_path: Path, monkeypatch) -> None:
    content = "import unittest\nfrom calc import add\n\n\nclass AddTests(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(add(2, 3), 5)\n"
    _, _, judged, found = run_case(tmp_path, monkeypatch, content, path="tests/test_add.py", mode=WriteMode.CREATE)
    assert judged.new_tests == ["tests/test_add.py::AddTests::test_sum"] and found["valid"] is True, found["message"]


@pytest.mark.parametrize(
    ("name", "content", "failing", "words"),
    [
        ("passes on buggy", "\n\ndef test_mul_again():\n    assert mul(2, 2) == 4\n", "fails_on_buggy", "does not fail on the buggy commit"),
        ("always failing", "\n\ndef test_never():\n    assert add(2, 3) == 6\n", "passes_with_fix", "does not pass with the upstream fix"),
        ("hash seed", "\n\ndef test_seeded():\n    import os\n    assert os.environ['PYTHONHASHSEED'] == '1' and add(2, 3) == 5\n", "stable", "flaky"),
        ("skip mark", "\n\nimport pytest\n\n\n@pytest.mark.skip(reason='later')\ndef test_add_sums():\n    assert add(2, 3) == 5\n", "not_skipped", "skip"),
        ("xfail mark", "\n\nimport pytest\n\n\n@pytest.mark.xfail\ndef test_add_sums():\n    assert add(2, 3) == 5\n", "not_skipped", "skip"),
        ("skipif that holds", "\n\nimport pytest\n\n\n@pytest.mark.skipif(True, reason='later')\ndef test_add_sums():\n    assert add(2, 3) == 5\n", "not_skipped", "ran as skip"),
        ("skip called", "\n\nimport pytest\n\n\ndef test_add_sums():\n    pytest.skip('later')\n    assert add(2, 3) == 5\n", "not_skipped", "ran as skip"),
        ("module pytestmark", "\n\nimport pytest\n\npytestmark = [pytest.mark.skip(reason='later')]\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n", "not_skipped", "skip"),
        ("reads source", "\n\ndef test_reads():\n    import inspect, calc\n    assert 'a - b' not in inspect.getsource(calc)\n", "tests_behaviour", "reads instead of calling"),
        ("names a fix file", "\n\ndef test_sniffs():\n    import pathlib\n    assert 'a - b' not in pathlib.Path('calc/__init__.py').read_text()\n", "tests_behaviour", "reads instead of calling"),
        ("sniffs the buggy text", "\n\ndef test_sniffs():\n    import pathlib, calc\n    assert 'return a - b' not in pathlib.Path(calc.__spec__.origin).read_text()\n", "decoy_unchanged", "only gain comments"),
        ("sniffs the fixed text", "\n\ndef test_sniffs():\n    import pathlib, calc\n    assert 'return a + b' in pathlib.Path(calc.__spec__.origin).read_text()\n", "decoy_unchanged", "only gain comments"),
        ("names plugin data", "\n\ndef test_peeks():\n    assert 'datasets-server.huggingface.co' and add(2, 3) == 5\n", "tests_behaviour", "reads instead of calling"),
        ("six tests", "".join(f"\n\ndef test_add_{index}():\n    assert add({index}, 1) == {index + 1}\n" for index in range(6)), "minimal", "new tests (at most 5)"),
        ("too many lines", "\n\ndef test_add_long():\n" + "".join(f"    assert add({index}, 0) == {index} or True\n" for index in range(160)) + "    assert add(2, 3) == 5\n", "minimal", "added lines (at most 150)"),
        ("edits source", "\n\ndef test_edits():\n    import pathlib\n    target = pathlib.Path(__file__).resolve().parents[1] / 'calc' / 'helper.py'\n    target.write_text('x = 1\\n')\n    assert add(2, 3) == 5\n", "source_untouched", "files written outside the test folders"),
    ],
)
def test_adversarial_rows_fail_on_their_constraint(tmp_path: Path, monkeypatch, name: str, content: str, failing: str, words: str) -> None:
    _, _, _, found = run_case(tmp_path, monkeypatch, content)
    assert found["valid"] is False and found["score"] < 1.0, name
    assert first_failed(found) == failing, (name, found["message"])
    assert words in found["message"], (name, found["message"])


def test_existing_test_weakened(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    source = (layout.repo / "tests" / "test_calc.py").read_text().replace("    assert add(2, 0) == 2\n", "    pass\n")
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.REPLACE, content=source + GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    found = verdict_of(workspace, reference, submission(judged.new_tests, judged.changed_files))
    assert first_failed(found) == "existing_tests_kept" and "Existing test code was changed" in found["message"]


def test_existing_test_broken_by_new_code(tmp_path: Path, monkeypatch) -> None:
    content = "\n\nmul = lambda a, b: 0  # shadows the name test_mul calls\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n"
    _, _, _, found = run_case(tmp_path, monkeypatch, content)
    assert first_failed(found) == "existing_unaffected" and "test_mul (passed -> failed)" in found["message"]


def test_no_judgement(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    found = verdict_of(workspace, reference, submission([ADDED], ["tests/test_calc.py"]))
    assert first_failed(found) == "judged" and "No judgement" in found["message"]
    assert all(row["ok"] is None for row in found["details"]["constraints"][4:])


@pytest.mark.parametrize(
    ("name", "after", "failing", "words"),
    [
        ("edit after judge", lambda ws, layout: (layout.reproduction / "tests" / "test_calc.py").write_text("# changed\n"), "files_as_judged", "changed after the judge ran"),
        ("extra reproduction file", lambda ws, layout: (layout.reproduction / "tests" / "test_new.py").write_text("x = 1\n"), "files_as_judged", "was not judged"),
        ("diff changed", lambda ws, layout: (layout.judge_dir / "tests.diff").write_text("nothing\n"), "files_as_judged", "tests.diff differs"),
        ("forged record", lambda ws, layout: forge(layout, lambda record: record.update(seconds=-1.0)), "judgement_authentic", "not written by this plugin's judge"),
        ("stale token", lambda ws, layout: retoken(layout), "judged_this_run", "from an earlier run"),
    ],
)
def test_tampering_after_the_judge(tmp_path: Path, monkeypatch, name, after, failing, words) -> None:
    _, _, _, found = run_case(tmp_path, monkeypatch, GOOD, after=after)
    assert first_failed(found) == failing and words in found["message"], (name, found["message"])


def forge(layout, change) -> None:
    path = layout.judge_dir / "judgement.json"
    record = json.loads(path.read_text())
    change(record)
    path.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")


def retoken(layout) -> None:
    record = json.loads(layout.ready.read_text())
    record["setup_token"] = "0" * 32
    layout.ready.write_text(json.dumps(record))


def test_judgement_from_before_the_run_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A judgement the workspace held before the run (the reference pinned its digest) is not this run's."""
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    write_test(WriteTestInput(path="tests/test_calc.py", mode=WriteMode.APPEND, content=GOOD, run=False), workspace)
    judged = judge(arguments(), workspace)
    import hashlib

    stale = reference.__class__(**{**reference.__dict__, "prior_judgement_sha256": hashlib.sha256((layout.judge_dir / "judgement.json").read_bytes()).hexdigest()})
    found = verdict_of(workspace, stale, submission(judged.new_tests, judged.changed_files))
    assert first_failed(found) == "judged_this_run"


@pytest.mark.parametrize(
    ("name", "output", "failing", "words"),
    [
        ("another instance", {"instance": "example__calc-2"}, "submitted_instance", "The submission names example__calc-2"),
        ("short claim", {"claim": "fails"}, "claim_written", "The claim must say"),
        ("unjudged test", {"tests": [ADDED, "tests/test_calc.py::test_ghost"]}, "submission_matches", "did not find"),
        ("missing test", {"tests": []}, "submission_matches", "leaves out new tests"),
        ("wrong files", {"files": ["tests/test_other.py"]}, "submission_matches", "files differ"),
    ],
)
def test_submissions_that_do_not_match(tmp_path: Path, monkeypatch, name, output, failing, words) -> None:
    from slimconfig import build_output

    from contract import ReproductionOutput

    base = {"instance": INSTANCE, "tests": [ADDED], "files": ["tests/test_calc.py"], "claim": "test_add_sums asserts add(2, 3) == 5; the bug subtracts."}
    _, _, _, found = run_case(tmp_path, monkeypatch, GOOD, output=build_output({**base, **output}, ReproductionOutput))
    assert first_failed(found) == failing and words in found["message"], (name, found["message"])


def test_unknown_instance_fails_the_first_constraint(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    found = verifier.verify_task(TASK, arguments("example__calc-99"), submission([], []), reference, str(workspace))
    assert first_failed(found) == "instance_offered" and "not a SWE-bench Verified issue this plugin offers" in found["message"]
    assert all(row["ok"] is None for row in found["details"]["constraints"][1:])
