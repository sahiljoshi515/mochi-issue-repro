"""The call log and the completeness constraints read from it, on the synthetic instance: the tools
record every call in order, refuse a call whose look-up is missing or that would race another of the
same reply, and the verifier proves each stage of the workflow from the log alone, catching a log that
was edited, cut short, reordered or forged."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import anyio
import pytest
from synthetic import INSTANCE, arguments, install, look_up, make_instance, run_module, submission

import verifier
from contract import ListFilesInput, ReadFileInput, RunTestsInput, SearchInput, WriteMode, WriteTestInput
from plugin import receipts
from plugin.files import list_files, read_file, search, write_test
from plugin.judge import judge
from plugin.repo import judge_key, pin_instance, start_instance
from plugin.testing import run_tests

plugin_files = importlib.import_module("plugin.files")
server = importlib.import_module("plugin.__main__")
GOOD = "\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n"
OTHER = "\n\ndef test_add_sums():\n    assert add(1, 1) == 2\n"
ADDED = "tests/test_calc.py::test_add_sums"
PATH = "tests/test_calc.py"
TASK = "reproduce-issue"


def write(workspace: Path, content: str = GOOD, *, path: str = PATH, mode: WriteMode = WriteMode.APPEND, run: bool = False):
    return write_test(WriteTestInput(path=path, mode=mode, content=content, run=run), workspace)


def run_whole(workspace: Path, *targets: str):
    return run_tests(RunTestsInput(tests=list(targets) or [PATH], max_lines=15), workspace)


def verdict(workspace: Path, reference, tests=(ADDED,), files=(PATH,)) -> dict:
    found = verifier.verify_task(TASK, arguments(), submission(list(tests), list(files)), reference, str(workspace))
    assert verifier.verify_task(TASK, arguments(), submission(list(tests), list(files)), reference, str(workspace)) == found
    return found


def rows(found: dict) -> dict:
    return {row["id"]: row for row in found["details"]["constraints"]}


def first_failed(found: dict) -> str:
    return next(row["id"] for row in found["details"]["constraints"] if row["ok"] is False)


def log_of(workspace: Path) -> list[dict]:
    text = (workspace / "issue-repro" / INSTANCE / ".judge" / receipts.CALLS).read_text()
    return [json.loads(line) for line in text.splitlines()]


def rewrite_log(workspace: Path, records: list[dict], *, resign: bool, head: bool = True) -> None:
    """Write ``records`` as the log; with ``resign``, chained and signed again with the (public) key, as a forger would."""
    from plugin.catalog import load

    folder = workspace / "issue-repro" / INSTANCE / ".judge"
    key = judge_key(load(INSTANCE).fix_sha256)
    if resign:
        previous = ""
        for seq, record in enumerate(records, 1):
            record.pop("mac", None)
            record.update(seq=seq, prev=previous)
            record["mac"] = receipts.sign(record, key)
            previous = record["mac"]
    (folder / receipts.CALLS).write_text("".join(receipts.canonical(record) + "\n" for record in records))
    if head:
        token = records[0]["token"]
        receipts.write_head(folder, {"seq": len(records), "mac": records[-1]["mac"] if records else "", "token": token}, key)


# ----- The gold workflow and the log it leaves -----


def test_the_eight_calls_are_logged_in_order_and_the_verdict_names_them(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    written = write(workspace, run=True)
    assert written.tests == [ADDED] and "make these three calls together" in written.next and f'run_tests tests=["{PATH}"]' in written.next
    run_whole(workspace)
    assert judge(arguments(), workspace).complete
    log = log_of(workspace)
    assert [record["tool"] for record in log] == ["start_instance", "read_file", "search", "read_file", "list_files", "write_test", "run_tests", "judge"]
    assert [record["seq"] for record in log] == list(range(1, 9)) and log[0]["prev"] == "" and all(log[i]["prev"] == log[i - 1]["mac"] for i in range(1, 8))
    assert len({record["token"] for record in log}) == 1
    found = verdict(workspace, reference)
    assert found["valid"] is True and found["score"] == 1.0, found["message"]
    assert found["details"]["tool_calls"] == 8 and found["details"]["calls"][5] == "6 write_test tests/test_calc.py (append)"
    assert all(rows(found)[key]["ok"] is True for key in ("calls-recorded", "source-read", "symbol-searched", "test-folder-listed", "test-module-read", "module-run-after-write", "judged-after-last-write"))


def test_calls_made_twice_and_in_another_order_still_hold(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch, look=False)
    list_files(ListFilesInput(path="tests", max_entries=60), workspace)
    read_file(ReadFileInput(path=PATH, start_line=1, max_lines=10), workspace)
    read_file(ReadFileInput(path=PATH, start_line=1, max_lines=10), workspace)
    search(SearchInput(pattern="mul", glob="*.py", max_hits=5), workspace)
    read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=10), workspace)
    write(workspace)
    assert judge(arguments(), workspace).complete  # the judge before the module run: both come after the write
    run_whole(workspace)
    assert judge(arguments(), workspace).complete  # again, answered from its record
    found = verdict(workspace, reference)
    assert found["valid"] is True, found["message"]


# ----- The tools refuse what must come first -----


def test_write_test_refuses_until_the_look_up_is_made(tmp_path: Path, monkeypatch) -> None:
    workspace, _, _ = make_instance(tmp_path, monkeypatch, look=False)
    with pytest.raises(ValueError) as refused:
        write(workspace)
    message = str(refused.value)
    assert message.startswith("write_test comes after the look-up, and this run has not made it yet: ")
    for words in ("read_file of the code the report is about", "search for the name", 'list_files path="tests"', f'read_file path="{PATH}"'):
        assert words in message, message
    read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=5), workspace)
    search(SearchInput(pattern="add", glob="*.py", max_hits=5), workspace)
    list_files(ListFilesInput(path="tests", max_entries=60), workspace)
    with pytest.raises(ValueError, match=f'read_file path="{PATH}" \\(the module you add to\\)'):
        write(workspace)
    with pytest.raises(ValueError, match="read_file of a test module in tests"):
        list_files(ListFilesInput(path="calc", max_entries=60), workspace)
        write(workspace, path="tests/test_new.py", mode=WriteMode.CREATE)
    read_file(ReadFileInput(path="tests/test_calc.py", start_line=1, max_lines=5), workspace)
    assert write(workspace, path="tests/test_new.py", mode=WriteMode.CREATE, content="from calc import add\n" + GOOD).created  # a module beside it was read
    assert write(workspace).tests == [ADDED]
    assert all(record["tool"] != "write_test" or record["path"] in (PATH, "tests/test_new.py") for record in log_of(workspace))


def test_a_new_file_in_an_unlisted_folder_is_refused(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, _ = make_instance(tmp_path, monkeypatch)
    (layout.repo / "tests" / "sub").mkdir()
    with pytest.raises(ValueError, match='list_files path="tests/sub"'):
        write(workspace, path="tests/sub/test_x.py", mode=WriteMode.CREATE)


def test_judge_refuses_before_any_write(tmp_path: Path, monkeypatch) -> None:
    workspace, _, _ = make_instance(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="no test was written in this run: call write_test first"):
        judge(arguments(), workspace)
    assert [record["tool"] for record in log_of(workspace)][-1] == "list_files"  # a refused call is not recorded


def test_append_starts_from_the_committed_module(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, reference = make_instance(tmp_path, monkeypatch)
    committed = (layout.repo / PATH).read_text()
    write(workspace, "\n\ndef test_add_sums():\n    assert add(2, 3) == 6\n")
    write(workspace, GOOD)  # the fix-up: the earlier addition is replaced, not kept
    assert (layout.repo / PATH).read_text() == committed + GOOD
    run_whole(workspace)
    judge(arguments(), workspace)
    assert verdict(workspace, reference)["valid"] is True


@pytest.mark.parametrize(
    ("content", "words"),
    [
        ("\n\ndef test_mul_again():\n    assert mul(2, 2) == 4\n", "passed on this buggy checkout, so it does not show the bug"),
        ("\n\nclass Helper:\n    def test_add_sums(self):\n        assert add(2, 3) == 5\n", "does not collect"),
        ("\n\nimport not_a_module\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n", "does not load"),
        ("\n\nx = 1\n", "has no new test"),
    ],
)
def test_write_test_says_what_to_do_next(tmp_path: Path, monkeypatch, content: str, words: str) -> None:
    workspace, _, _ = make_instance(tmp_path, monkeypatch)
    written = write(workspace, content, run=True)
    assert words in written.next and "Fix it with one more write_test" in written.next, written.next
    assert verifier.verify_output("write_test", WriteTestInput(path=PATH, mode=WriteMode.APPEND, content=content, run=True), written, str(workspace))["valid"]


# ----- Completeness: each stage the log must show (the tools' refusals bypassed, as a lenient tool would) -----


@pytest.fixture
def lenient(monkeypatch):
    """write_test without its look-up check, so the verifier alone must catch what is missing."""
    monkeypatch.setattr(plugin_files, "lookup_missing", lambda *args, **kwargs: [])


@pytest.mark.parametrize(
    ("name", "calls", "failing", "words"),
    [
        ("write without reading", ("search", "list"), "source-read", "No source file outside the test folders was read before the first write_test"),
        ("no search", ("source", "module", "list"), "symbol-searched", "No search ran before the first write_test"),
        ("folder not listed", ("source", "search", "module"), "test-folder-listed", "tests was not listed before tests/test_calc.py was first written"),
        ("module not read", ("source", "search", "list"), "test-module-read", "tests/test_calc.py was not read before it was first written"),
    ],
)
def test_a_skipped_look_up_call_fails_its_constraint(tmp_path: Path, monkeypatch, lenient, name, calls, failing, words) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch, look=False)
    if "source" in calls:
        read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=5), workspace)
    if "search" in calls:
        search(SearchInput(pattern="add", glob="*.py", max_hits=5), workspace)
    if "module" in calls:
        read_file(ReadFileInput(path=PATH, start_line=1, max_lines=5), workspace)
    if "list" in calls:
        list_files(ListFilesInput(path="tests", max_entries=60), workspace)
    write(workspace)
    run_whole(workspace)
    judge(arguments(), workspace)
    found = verdict(workspace, reference)
    assert found["valid"] is False and first_failed(found) == failing and words in found["message"], (name, found["message"])
    assert 0 < found["score"] < 1.0


def test_look_up_after_the_write_does_not_count(tmp_path: Path, monkeypatch, lenient) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch, look=False)
    write(workspace)
    look_up(workspace)  # the same calls, but after the first write
    run_whole(workspace)
    judge(arguments(), workspace)
    found = verdict(workspace, reference)
    failed = [row["id"] for row in found["details"]["constraints"] if row["ok"] is False]
    assert failed == ["source-read", "symbol-searched", "test-folder-listed", "test-module-read"], found["message"]


@pytest.mark.parametrize(
    ("name", "steps", "failing", "words"),
    [
        ("no module run", ("write", "judge"), "module-run-after-write", "tests/test_calc.py was not run whole with run_tests after the last write_test: call run_tests"),
        ("write after the last run", ("write", "run", "write2", "judge"), "module-run-after-write", "was not run whole with run_tests after the last write_test"),
        ("one test run, not the module", ("write", "run_one", "judge"), "module-run-after-write", "was not run whole"),
        ("judge before the last write", ("write", "run", "judge", "write2", "run"), "judged-after-last-write", "write_test ran after the last judge (call 9 after call 8): call judge again after your last change"),
    ],
)
def test_the_run_and_the_judge_must_follow_the_last_write(tmp_path: Path, monkeypatch, name, steps, failing, words) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    for step in steps:
        if step == "write":
            write(workspace)
        elif step == "write2":
            write(workspace, GOOD + "    assert add(0, 2) == 2\n")
        elif step == "run":
            run_whole(workspace)
        elif step == "run_one":
            run_whole(workspace, ADDED)
        else:
            judge(arguments(), workspace)
    found = verdict(workspace, reference)
    assert found["valid"] is False and first_failed(found) == failing and words in found["message"], (name, found["message"])


def test_a_test_file_no_write_test_wrote_is_named(tmp_path: Path, monkeypatch) -> None:
    ghost = "\n\ndef test_add_sums():\n    import pathlib\n    (pathlib.Path(__file__).parent / 'test_ghost.py').write_text('def test_g():\\n    pass\\n')\n    assert add(2, 3) == 5\n"
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    write(workspace, ghost, run=True)  # its run leaves tests/test_ghost.py behind
    run_module(workspace)
    judged = judge(arguments(), workspace)
    assert "tests/test_ghost.py" in judged.changed_files
    found = verdict(workspace, reference, tests=judged.new_tests, files=judged.changed_files)
    assert rows(found)["judged-after-last-write"]["ok"] is False and "tests/test_ghost.py changed, but no write_test wrote it" in rows(found)["judged-after-last-write"]["message"]


def test_a_submission_claiming_unrecorded_work_fails(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    write(workspace)
    run_whole(workspace)
    judge(arguments(), workspace)
    found = verdict(workspace, reference, tests=(ADDED, "tests/test_calc.py::test_never_written"), files=(PATH, "tests/test_other.py"))
    assert first_failed(found) == "submission-matches" and "did not find: tests/test_calc.py::test_never_written" in found["message"]


# ----- A log that was not left as the tools wrote it -----


def valid_run(tmp_path: Path, monkeypatch):
    workspace, _, reference = make_instance(tmp_path, monkeypatch)
    write(workspace)
    run_whole(workspace)
    judge(arguments(), workspace)
    return workspace, reference


@pytest.mark.parametrize(
    ("name", "change", "words"),
    [
        ("a record edited", lambda log: log[1].update(path="calc/other.py"), "Record 2 of the tools' call log (read_file) was not written by this plugin's tools"),
        ("a record dropped", lambda log: log.pop(6), "reordered or has a record taken out or put in (record 7)"),
        ("two records swapped", lambda log: log.insert(6, log.pop(7)), "reordered or has a record taken out or put in (record 7)"),
        ("a record added", lambda log: log.append(dict(log[6], seq=9, prev=log[7]["mac"])), "Record 9 of the tools' call log (run_tests) was not written"),
    ],
)
def test_an_edited_log_scores_zero(tmp_path: Path, monkeypatch, name, change, words) -> None:
    workspace, reference = valid_run(tmp_path, monkeypatch)
    log = log_of(workspace)
    change(log)
    rewrite_log(workspace, log, resign=False, head=False)
    found = verdict(workspace, reference)
    assert first_failed(found) == "calls-recorded" and words in found["message"] and found["score"] == 0.0, (name, found["message"])
    assert all(rows(found)[key]["ok"] is None and rows(found)[key]["message"] == "Not checked: calls-recorded did not hold." for key in ("source-read", "judged-after-last-write"))


def test_a_log_cut_short_is_caught_by_its_head(tmp_path: Path, monkeypatch) -> None:
    workspace, reference = valid_run(tmp_path, monkeypatch)
    folder = workspace / "issue-repro" / INSTANCE / ".judge"
    lines = (folder / receipts.CALLS).read_text().splitlines(keepends=True)
    (folder / receipts.CALLS).write_text("".join(lines[:-1]))
    found = verdict(workspace, reference)
    assert first_failed(found) == "calls-recorded" and "cut short: its head names record 8, the log holds 7" in found["message"]


def test_a_missing_log_or_head_fails(tmp_path: Path, monkeypatch) -> None:
    workspace, reference = valid_run(tmp_path, monkeypatch)
    (workspace / "issue-repro" / INSTANCE / ".judge" / receipts.HEAD).unlink()
    found = verdict(workspace, reference)
    assert first_failed(found) == "calls-recorded" and "call log is missing" in found["message"] and found["score"] == 0.0


def test_a_log_from_another_run_is_refused(tmp_path: Path, monkeypatch) -> None:
    workspace, reference = valid_run(tmp_path, monkeypatch)
    log = log_of(workspace)
    for record in log:
        record["token"] = "f" * 32
    rewrite_log(workspace, log, resign=True)
    found = verdict(workspace, reference)
    assert rows(found)["calls-recorded"]["ok"] is False and "from another run's set-up" in rows(found)["calls-recorded"]["message"]


def test_a_resigned_forgery_is_judged_by_what_it_says(tmp_path: Path, monkeypatch) -> None:
    """The key is public (tamper evidence, as for the judgement): a log forged and signed again holds,
    and completeness is then read from what it says, here without the module run."""
    workspace, reference = valid_run(tmp_path, monkeypatch)
    log = [record for record in log_of(workspace) if record["tool"] != "run_tests"]
    rewrite_log(workspace, log, resign=True)
    found = verdict(workspace, reference)
    assert rows(found)["calls-recorded"]["ok"] is True and first_failed(found) == "module-run-after-write"


def test_a_new_set_up_starts_a_new_log(tmp_path: Path, monkeypatch) -> None:
    workspace, _ = install(tmp_path, monkeypatch)
    folder = workspace / "issue-repro" / INSTANCE / ".judge"
    folder.mkdir(parents=True)
    (folder / receipts.CALLS).write_text('{"seq": 1, "tool": "write_test"}\n')
    pin_instance(arguments(), workspace)
    start_instance(arguments(), workspace)
    log = log_of(workspace)
    assert [record["tool"] for record in log] == ["start_instance"] and log[0]["complete"] is True


# ----- Calls of one reply, sent together (NanoAgent dispatches them concurrently) -----


def call_together(monkeypatch, workspace: Path, calls: list[tuple[str, dict]], gap: float = 0.05) -> list[tuple[str, object]]:
    """Each call through the MCP server's handler, started ``gap`` seconds apart, all in flight together."""
    monkeypatch.setenv(server.WORKSPACE_ENV, str(workspace))
    results: list[tuple[str, object]] = [("", None)] * len(calls)

    async def one(index: int, name: str, payload: dict) -> None:
        try:
            results[index] = ("ok", await server.call_tool(name, payload))
        except Exception as error:  # noqa: BLE001 - the server returns it as an error result
            results[index] = ("error", str(error))

    async def main() -> None:
        async with anyio.create_task_group() as group:
            for index, (name, payload) in enumerate(calls):
                group.start_soon(one, index, name, payload)
                await anyio.sleep(gap)

    anyio.run(main)
    return results


def test_write_test_and_judge_in_one_reply_are_refused_not_raced(tmp_path: Path, monkeypatch) -> None:
    workspace, _, _ = make_instance(tmp_path, monkeypatch)
    given = {"path": PATH, "mode": "append", "content": GOOD, "run": True}
    first, second = call_together(monkeypatch, workspace, [("write_test", given), ("judge", {"instance": INSTANCE})])
    assert first[0] == "ok" and second == ("error", "judge came in the same reply as write_test, which is still writing: call judge in your next reply, after write_test answers.")
    run_module(workspace)
    first, second = call_together(monkeypatch, workspace, [("judge", {"instance": INSTANCE}), ("write_test", given)])
    assert first[0] == "ok" and second[0] == "error" and second[1].startswith("write_test came in the same reply as judge")
    first, second = call_together(monkeypatch, workspace, [("write_test", given), ("write_test", given)])
    assert first[0] == "ok" and second[1].startswith("two write_test calls for tests/test_calc.py came in one reply")
    assert not server.IN_FLIGHT


def test_run_tests_judge_and_look_ups_in_one_reply_run_one_at_a_time(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch, look=False)
    look = [
        ("read_file", {"path": "calc/__init__.py", "start_line": 1, "max_lines": 20}),
        ("search", {"pattern": "add", "glob": "*.py", "max_hits": 5}),
        ("read_file", {"path": PATH, "start_line": 1, "max_lines": 20}),
        ("list_files", {"path": "tests", "max_entries": 60}),
    ]
    assert all(kind == "ok" for kind, _ in call_together(monkeypatch, workspace, look, gap=0.0))
    assert call_together(monkeypatch, workspace, [("write_test", {"path": PATH, "mode": "append", "content": GOOD, "run": True})])[0][0] == "ok"
    done = call_together(monkeypatch, workspace, [("judge", {"instance": INSTANCE}), ("run_tests", {"tests": [PATH], "max_lines": 15})], gap=0.0)
    assert [kind for kind, _ in done] == ["ok", "ok"] and done[0][1]["complete"] is True
    tools = [record["tool"] for record in log_of(workspace)]
    assert tools[0] == "start_instance" and sorted(tools[1:5]) == ["list_files", "read_file", "read_file", "search"]
    assert sorted(tools[-2:]) == ["judge", "run_tests"]
    assert verdict(workspace, reference)["valid"] is True


# ----- One look-up reply: the look-up tools close between the look-up and the first write -----


def test_the_look_up_closes_until_the_first_write(tmp_path: Path, monkeypatch) -> None:
    workspace, _, reference = make_instance(tmp_path, monkeypatch)  # the four look-up calls
    with pytest.raises(RuntimeError, match="The look-up is done, so the next call is write_test"):
        read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=5), workspace)
    with pytest.raises(RuntimeError, match="The look-up is done"):
        search(SearchInput(pattern="mul", glob="*.py", max_hits=5), workspace)
    assert write(workspace, run=True).tests == [ADDED]
    read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=5), workspace)  # open again after a write
    write(workspace)
    run_whole(workspace)
    judge(arguments(), workspace)
    assert verdict(workspace, reference)["valid"] is True


def test_the_closed_look_up_lets_through_what_a_refused_write_asks_for(tmp_path: Path, monkeypatch) -> None:
    workspace, layout, _ = make_instance(tmp_path, monkeypatch)
    (layout.repo / "tests" / "sub").mkdir()
    (layout.repo / "tests" / "sub" / "test_other.py").write_text("from calc import add\n")
    with pytest.raises(ValueError, match='list_files path="tests/sub"'):
        write(workspace, path="tests/sub/test_x.py", mode=WriteMode.CREATE)
    with pytest.raises(RuntimeError, match="The look-up is done"):
        list_files(ListFilesInput(path="calc", max_entries=10), workspace)  # not what it asked for
    list_files(ListFilesInput(path="tests/sub", max_entries=10), workspace)
    read_file(ReadFileInput(path="tests/sub/test_other.py", start_line=1, max_lines=5), workspace)
    assert write(workspace, "from calc import add\n" + GOOD, path="tests/sub/test_x.py", mode=WriteMode.CREATE).created


def test_look_up_outputs_say_when_it_is_done(tmp_path: Path, monkeypatch) -> None:
    workspace, _, _ = make_instance(tmp_path, monkeypatch, look=False)
    assert read_file(ReadFileInput(path="calc/__init__.py", start_line=1, max_lines=5), workspace).next == ""
    assert search(SearchInput(pattern="add", glob="*.py", max_hits=5), workspace).next == ""
    assert read_file(ReadFileInput(path=PATH, start_line=1, max_lines=5), workspace).next == ""
    done = list_files(ListFilesInput(path="tests", max_entries=10), workspace)
    assert done.next.startswith("The look-up write_test needs is done: write the test now")


def test_a_forged_run_record_naming_its_targets_as_text_does_not_count(tmp_path: Path, monkeypatch) -> None:
    workspace, reference = valid_run(tmp_path, monkeypatch)
    log = log_of(workspace)
    for record in log:
        if record["tool"] == "run_tests":
            record["targets"] = "tests/test_calc.py and more"
    rewrite_log(workspace, log, resign=True)
    found = verdict(workspace, reference)
    assert rows(found)["calls-recorded"]["ok"] is True and first_failed(found) == "module-run-after-write"
