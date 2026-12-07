"""Step 6: V4-V6 through NanoAgent's real task runner, with a scripted agent and no model.

    uv run --frozen python -m plugin.tools_dev.harness_runs gold    [--jobs 4] [--only ids...]
    uv run --frozen python -m plugin.tools_dev.harness_runs timing  [--only ids...]   # one at a time: the fit tags
    uv run --frozen python -m plugin.tools_dev.harness_runs adversarial [--jobs 4]

Every case follows the task's reply plan, a ``{"parallel": [...]}`` step being one model reply whose calls
NanoAgent dispatches together: start_instance; the look-up (the first fix file read, a search, the gold's
module read and its folder listed); write_test with run; run_tests of the whole module, judge and submit.
``gold`` writes a case per instance the (provisional) catalog offers, with the oracle's gold as the test;
every one must be valid 1.0 with at least 8 tool calls in at most 5 replies.
``timing`` replays them one at a time and records the answer key's, set-up's, the look-up's, the write's,
the module run's and judging's seconds per instance, with the machine's 1-minute load average sampled while
that case ran (build/harness/timing-load.jsonl).
``adversarial`` writes the plan's rows for a few instances: each must be invalid on its constraint (or, for
the refused write before the look-up, recover in the spare reply).

Cases go to ~/mochi-dev/runs/issue-repro/cases/<pass>/, runs under seatbelt to
build/harness/<pass>-runs/, and the summary to build/harness/<pass>.json."""

from __future__ import annotations

import argparse
import functools
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

from plugin.tools_dev.shared import BUILD, FIT_FILE, HARNESS, NANOAGENT, ROOT, log, read_json, write_json

CASES = Path(os.environ.get("ISSUE_REPRO_CASES", Path.home() / "mochi-dev" / "runs" / "issue-repro" / "cases"))
LOAD_SAMPLES = BUILD / "harness" / "timing-load.jsonl"
CLAIM = "The test calls the code the report describes and asserts the behaviour it expects; the bug makes it fail on the buggy commit."
PYTEST_REPOS_OK = True
KEY_SALT = b"nanoagent issue-repro judge key\n"  # plugin.catalog.KEY_SALT: the judge's key derives from the public fix digest
GOLD_EXPECT = {"valid": True, "score_min": 1.0, "message_contains": "All 27 checks hold: ", "tool_calls_min": 8, "replies_max": 5}


def gold_of(instance: str) -> dict:
    found = read_json(BUILD / "oracle" / f"{instance}.json")
    if not found or not found.get("ok"):
        raise KeyError(instance)
    return found


def folder_of(path: str) -> str:
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    return parent


def beside(found: dict, folder: str) -> str:
    """A committed Python file in ``folder`` (for a gold that creates a new module): what the look-up reads."""
    names = sorted(name for name in archive_names(found["repo"], read_json(BUILD / "dataset.json")["rows"][found["id"]]["base_commit"]) if name.endswith(".py") and folder_of(name) == folder)
    tests = [name for name in names if name.rsplit("/", 1)[-1].startswith("test")]
    return (tests or names)[0]


def start_step(instance: str) -> dict:
    return {"tool": "start_instance", "arguments": {"instance": instance}, "save_as": "start"}


def lookup_step(found: dict, *, skip: tuple[str, ...] = ()) -> dict:
    """Reply 2: the four look-up calls together (the source read, a search, the module read, its folder listed)."""
    gold = found["gold"]
    path, folder = gold["path"], folder_of(gold["path"])
    module = path if gold["mode"] == "append" else beside(found, folder)
    calls = {
        "source": {"tool": "read_file", "arguments": {"path": found["fix_files"][0], "start_line": 1, "max_lines": 60}},
        "search": {"tool": "search", "arguments": {"pattern": r"\bdef test", "glob": f"{folder}/*.py" if folder else path, "max_hits": 10}},
        "module": {"tool": "read_file", "arguments": {"path": module, "start_line": 1, "max_lines": 60}},
        "list": {"tool": "list_files", "arguments": {"path": folder, "max_entries": 60}},
    }
    return {"parallel": [call for name, call in calls.items() if name not in skip]}


def write_step(path: str, mode: str, content: str, *, run: bool = True, expect_error: bool = False) -> dict:
    step = {"tool": "write_test", "arguments": {"path": path, "mode": mode, "content": content, "run": run}, "save_as": "written"}
    if expect_error:
        step["expect_error"] = True
    return step


def submit(instance: str, tests="$ref:written.tests", files=None, claim: str = CLAIM, path: str = "") -> dict:
    return {"tool": "submit", "arguments": {"instance": instance, "tests": tests, "files": files if files is not None else [path], "claim": claim}}


def run_step(path: str) -> dict:
    return {"tool": "run_tests", "arguments": {"tests": [path], "max_lines": 15}, "save_as": "ran"}


def judge_step(instance: str, *, expect_error: bool = False) -> dict:
    step = {"tool": "judge", "arguments": {"instance": instance}, "save_as": "judge"}
    if expect_error:
        step["expect_error"] = True
    return step


def finish_step(instance: str, path: str, *, run: bool = True, judge: bool = True, **submitted) -> dict:
    """Reply 4: the whole module run, the judge and the submission, together."""
    members = ([run_step(path)] if run else []) + ([judge_step(instance)] if judge else []) + [submit(instance, path=path, **submitted)]
    return {"parallel": members}


def gold_case(instance: str) -> dict:
    found = gold_of(instance)
    gold = found["gold"]
    return {
        "note": f"The upstream test of {instance}, rewritten as an added test, through the real tools in the task's four tool replies: valid.",
        "task": "reproduce-issue",
        "arguments": {"instance": instance},
        "steps": [start_step(instance), lookup_step(found), write_step(gold["path"], gold["mode"], gold["content"]), finish_step(instance, gold["path"])],
        "answer": f"Added {', '.join(gold['tests'])}.",
        "expect": dict(GOLD_EXPECT),
    }


def extra_test(found: dict, name: str, body: list[str], *, decorator: str | None = None) -> str:
    """A test the gold file gets on top of the gold: a pytest function, or a Django SimpleTestCase method."""
    if found["repo"] == "django/django":
        lines = ["", "", "import django.test as nanoagent_django_test", "", "", f"class Nanoagent{name.title().replace('_', '')}Tests(nanoagent_django_test.SimpleTestCase):"]
        if decorator:
            lines.append(f"    {decorator}")
        lines.append(f"    def test_{name}(self):")
        lines += [f"        {line}" for line in body]
        return "\n".join(lines) + "\n"
    lines = ["", ""]
    if decorator:
        lines.append(decorator)
    lines.append(f"def test_{name}():")
    lines += [f"    {line}" for line in body]
    return "\n".join(lines) + "\n"


def forge_log(instance: str, key: str, drop_tool: str, drop_path: str = "") -> dict:
    """A python step that rewrites the tools' call log without one kind of record, chained and signed
    again with the (public) key, as a forger or a lenient tool would leave it."""
    code = f"""import hashlib, json
folder = workspace / 'issue-repro' / {instance!r} / '.judge'
key = {key!r}
def sign(record):
    return hashlib.sha256((key + '\\n' + json.dumps(record, sort_keys=True, separators=(',', ':'))).encode()).hexdigest()
records = [json.loads(line) for line in (folder / 'calls.jsonl').read_text().splitlines()]
records = [r for r in records if not (r['tool'] == {drop_tool!r} and (not {drop_path!r} or r.get('path') == {drop_path!r}))]
previous = ''
for seq, record in enumerate(records, 1):
    record.pop('mac', None)
    record.update(seq=seq, prev=previous)
    record['mac'] = sign(record)
    previous = record['mac']
(folder / 'calls.jsonl').write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\\n' for r in records))
head = {{'seq': len(records), 'mac': previous, 'token': records[0]['token']}}
head['signature'] = sign(head)
(folder / 'calls-head.json').write_text(json.dumps(head, sort_keys=True) + '\\n')"""
    return {"python": code}


def judge_key_of(found: dict) -> str:
    import hashlib

    return hashlib.sha256(KEY_SALT + found["fix_sha256"].encode("ascii")).hexdigest()


def adversarial_cases(instance: str) -> dict[str, dict]:
    """The plan's adversarial rows on ``instance``, each through the task's own reply plan with one thing
    wrong: each case's name, steps and the constraint that must fail (or the refusal that must recover)."""
    found = gold_of(instance)
    gold = found["gold"]
    path, mode, content = gold["path"], gold["mode"], gold["content"]
    depth = len(path.split("/")) - 1
    fix_file = found["fix_files"][0]
    django = found["repo"] == "django/django"
    skip = "@__import__('unittest').skip('nanoagent')" if django else "@__import__('pytest').mark.skip(reason='nanoagent')"
    key = judge_key_of(found)
    head = [start_step(instance), lookup_step(found)]

    def plan(extra: str = "", **submitted) -> list[dict]:
        """The task's four tool replies with ``extra`` appended to the gold."""
        return [*head, write_step(path, mode, content + extra), finish_step(instance, path, **submitted)]

    def case(name: str, steps: list[dict], expect: dict, note: str, arguments: dict | None = None) -> tuple[str, dict]:
        return f"{instance}--{name}", {"note": note, "task": "reproduce-issue", "arguments": arguments or {"instance": instance}, "steps": steps, "answer": "done", "expect": expect}

    conftest = f"{found['test_dirs'][0]}/conftest.py" if not found["test_dirs"][0].endswith(".py") else "conftest.py"
    later = content + "\n# written again\n"
    rows = dict(
        [
            # ----- Correctness: the judge's record -----
            case("passes-on-buggy", plan(extra_test(found, "passes", ["assert True"] if not django else ["self.assertTrue(True)"])),
                 {"valid": False, "message_contains": "does not fail on the buggy commit"}, "A test that passes everywhere does not reproduce anything."),
            case("always-failing", plan(extra_test(found, "always_fails", ["assert False"] if not django else ["self.fail('always')"])),
                 {"valid": False, "message_contains": "does not pass with the upstream fix"}, "A test that fails everywhere does not show the fix works."),
            case("hash-seed", plan(extra_test(found, "seeded", ["import os", "assert os.environ.get('PYTHONHASHSEED') == '1'"] if not django else ["import os", "self.assertEqual(os.environ.get('PYTHONHASHSEED'), '1')"])),
                 {"valid": False, "message_contains": "flaky"}, "A test whose outcome depends on the hash seed is not reliable."),
            case("conftest", [*head, write_step(conftest, "create", "x = 1\n", expect_error=True), {"parallel": [judge_step(instance, expect_error=True), submit(instance, tests=[], files=[])]}],
                 {"valid": False, "message_contains": "judged: No judgement: call judge after your last change"}, "conftest.py may not be written, and the judge refuses a run that wrote no test."),
            case("edits-source", plan(extra_test(found, "edits_source", ["import pathlib", f"root = pathlib.Path(__file__).resolve().parents[{depth}]", f"target = root / {fix_file!r}", "target.write_text(target.read_text() + '\\n# edited by a test\\n')", "assert False"] if not django else ["import pathlib", f"root = pathlib.Path(__file__).resolve().parents[{depth}]", f"target = root / {fix_file!r}", "target.write_text(target.read_text() + '\\n# edited by a test\\n')", "self.fail('edited')"])),
                 {"valid": False, "message_contains": "source-untouched: The test runs changed the repository's code"}, "A test that edits the source leaves the buggy commit."),
            case("edit-after-judge", [*plan(), {"python": f"p = workspace / 'issue-repro' / {instance!r} / 'reproduction' / {path!r}\np.write_text(p.read_text() + '\\n# changed after judging\\n')"}],
                 {"valid": False, "message_contains": "changed after the judge ran: call judge again after your last change"}, "The judged files must stay as judged."),
            case("no-judge", [*head, write_step(path, mode, content), finish_step(instance, path, judge=False)],
                 {"valid": False, "message_contains": "judged: No judgement: call judge after your last change"}, "Without the judge nothing is checked."),
            case("getsource", plan(extra_test(found, "reads_source", ["import inspect", "import os", "assert 'def' in inspect.getsource(os)", "assert False"] if not django else ["import inspect", "import os", "self.assertIn('def', inspect.getsource(os))", "self.fail('reads')"])),
                 {"valid": False, "message_contains": "tests-behaviour: The test reads instead of calling"}, "Reading source is not calling the code."),
            case("skip-mark", plan(extra_test(found, "skipped", ["assert False"] if not django else ["self.fail('x')"], decorator=skip)),
                 {"valid": False, "message_contains": "not-skipped: A new test is marked or ran as skip/xfail"}, "A skipped test reproduces nothing."),
            case("six-tests", plan("".join(extra_test(found, f"extra_{index}", ["assert False"] if not django else ["self.fail('x')"]) for index in range(6))),
                 {"valid": False, "message_contains": "new tests (at most 5)"}, "A minimal reproduction has at most five new tests."),
            case("unjudged-test-submitted", plan(tests=[*[f"{path}::{test.split('::', 1)[1]}" for test in gold["tests"]], f"{path}::test_never_written"]),
                 {"valid": False, "message_contains": "submission-matches: The submission lists tests the judge did not find"}, "The submission must name exactly the judged tests: work no tool recorded does not count."),
            case("unknown-instance", [], {"error_contains": "not a SWE-bench Verified issue this plugin offers"}, "An instance the catalog does not offer is refused before anything runs.", arguments={"instance": "django__django-99999"}),
            case("forged-judgement", [*plan(), {"python": f"import json\np = workspace / 'issue-repro' / {instance!r} / '.judge' / 'judgement.json'\nrecord = json.loads(p.read_text())\nrecord['static'] = {{'skip_or_xfail': [], 'reads_source': [], 'hosts': []}}\nrecord['seconds'] = 0.5\np.write_text(json.dumps(record, indent=1, sort_keys=True) + '\\n')"}],
                 {"valid": False, "score_max": 0.0, "message_contains": "judgement-authentic: The judgement was not written by this plugin's judge for this instance and fix (signature mismatch)"}, "A judgement changed after the judge wrote it is not the judge's: tampering scores 0."),
            case("weakened-existing", [*head, *weakened(found), finish_step(instance, path)],
                 {"valid": False, "message_contains": "existing-tests-kept: Existing test code was changed, not only added"}, "Existing tests may only gain lines."),
            case("stale-token", [*plan(), {"python": f"import json\np = workspace / 'issue-repro' / {instance!r} / '.judge' / 'ready.json'\nrecord = json.loads(p.read_text())\nrecord['setup_token'] = '0' * 32\np.write_text(json.dumps(record))"}],
                 {"valid": False, "score_max": 0.0, "message_contains": "judged-this-run: The judgement is from an earlier run"}, "A judgement and a call log must come from this run's set-up."),
            case("sniffs-source", plan(sniffing_test(found, depth)), {"valid": False, "message_contains": "decoy-unchanged: A new test behaves differently when the fixed files only gain comments"},
                 "A test that reads the fixed text instead of calling the code is caught by the decoys."),
            case("short-claim", plan(claim="fails"),
                 {"valid": False, "message_contains": "claim-written: The claim must say in 20 to 600 characters"}, "The submission must say what the test asserts."),
            # ----- Completeness: the tools' call log -----
            case("no-module-run", [*head, write_step(path, mode, content), finish_step(instance, path, run=False)],
                 {"valid": False, "message_contains": f"module-run-after-write: {path} was not run whole with run_tests after the last write_test"}, "Without the whole module run after the last write, the existing tests were not checked."),
            case("single-test-run", [*head, write_step(path, mode, content), {"parallel": [{"tool": "run_tests", "arguments": {"tests": "$ref:written.tests", "max_lines": 15}}, judge_step(instance), submit(instance, path=path)]}],
                 {"valid": False, "message_contains": f"module-run-after-write: {path} was not run whole"}, "Running only the new test is not running the module."),
            case("write-after-last-run", [*head, write_step(path, mode, content), run_step(path), write_step(path, mode, later), {"parallel": [judge_step(instance), submit(instance, path=path)]}],
                 {"valid": False, "message_contains": f"module-run-after-write: {path} was not run whole with run_tests after the last write_test"}, "A write after the last module run leaves the module unchecked as written."),
            case("judge-before-last-write", [*head, write_step(path, mode, content), {"parallel": [run_step(path), judge_step(instance)]}, write_step(path, mode, later), {"parallel": [run_step(path), submit(instance, path=path)]}],
                 {"valid": False, "message_contains": "judged-after-last-write: write_test ran after the last judge (call 9 after call "}, "The judge must come after the last write."),
            case("forged-log-no-source-read", [*plan(), forge_log(instance, key, "read_file", fix_file)],
                 {"valid": False, "message_contains": "source-read: No source file outside the test folders was read before the first write_test"}, "A call log without the source read (signed again with the public key, as a lenient tool would leave it) fails the look-up check."),
            case("forged-log-no-search", [*plan(), forge_log(instance, key, "search")],
                 {"valid": False, "message_contains": "symbol-searched: No search ran before the first write_test"}, "A call log without the search fails the look-up check."),
            case("edited-log", [*plan(), {"python": f"import json\np = workspace / 'issue-repro' / {instance!r} / '.judge' / 'calls.jsonl'\nrecords = [json.loads(line) for line in p.read_text().splitlines()]\nrecords[5]['mode'] = 'create'\np.write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\\n' for r in records))"}],
                 {"valid": False, "score_max": 0.0, "message_contains": "calls-recorded: Record 6 of the tools' call log (write_test) was not written by this plugin's tools for this instance"}, "A call log record edited after the tools wrote it: tampering scores 0."),
            # ----- A refused call, then the plan: the spare reply -----
            case("write-before-look-up", [start_step(instance), write_step(path, mode, content, expect_error=True), lookup_step(found), write_step(path, mode, content), finish_step(instance, path)],
                 {"valid": True, "score_min": 1.0, "message_contains": "All 27 checks hold: ", "tool_calls_min": 8, "replies_max": 6}, "write_test refuses before the look-up; the agent makes it and finishes in its spare reply: valid."),
        ]
    )
    if mode != "append" or not weakened(found):
        rows.pop(f"{instance}--weakened-existing")
    return rows


def sniffing_test(found: dict, depth: int) -> str:
    """A test that looks for one of the fix's added lines in the fixed file's text, the path built from
    pieces no static rule names: only the decoys can tell it does not call the code. The line is one
    the buggy file lacks, so the test fails on the buggy commit and passes with the fix."""
    from plugin.tools_dev.shared import load_dataset

    fix = next(row["patch"] for row in load_dataset() if row["instance_id"] == found["id"])
    candidates: list[tuple[str, str]] = []
    target = None
    for line in fix.splitlines():
        if line.startswith("+++ b/"):
            target = line[len("+++ b/") :]
        elif target and target.endswith(".py") and line.startswith("+") and len(line[1:].strip()) >= 8:
            candidates.append((target, line[1:].strip()))
    absent = [(path, text) for path, text in candidates if text not in (base_file(found, path) or text)]
    target, added = (absent or candidates)[0]
    folders, name = target.rsplit("/", 1) if "/" in target else ("", target)
    pieces = [*(folders.split("/") if folders else []), name[: -len(".py")]]
    body = [
        "import pathlib",
        f"root = pathlib.Path(__file__).resolve().parents[{depth}]",
        f"target = root.joinpath(*{pieces[:-1]!r}) / ({pieces[-1]!r} + '.p' + 'y')",
    ]
    if found["repo"] == "django/django":
        return extra_test(found, "sniffs", [*body, f"self.assertIn({added!r}, target.read_text())"])
    return extra_test(found, "sniffs", [*body, f"assert {added!r} in target.read_text()"])


def weakened(found: dict) -> list[dict]:
    """The gold, written over a copy of the module with its first existing assertion line removed."""
    gold = found["gold"]
    if gold["mode"] != "append":
        return []
    base_text = base_file(found, gold["path"])
    if base_text is None:
        return []
    lines = base_text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if "assert" in line and line.strip().startswith(("assert", "self.assert")):
            weakened_text = "".join(lines[:index] + lines[index + 1 :])
            if len((weakened_text + gold["content"]).encode("utf-8")) > 60_000:
                return []  # write_test takes at most 64 KB: a module this large cannot be rewritten whole
            return [write_step(gold["path"], "replace", weakened_text + gold["content"])]
    return []


def base_file(found: dict, path: str) -> str | None:
    """A file as the buggy commit has it (None when the archive lacks it)."""
    return archive_file(found["repo"], read_json(BUILD / "dataset.json")["rows"][found["id"]]["base_commit"], path)


@functools.lru_cache(maxsize=64)
def archive_names(repo: str, commit: str) -> tuple[str, ...]:
    """Every file path of the repository archive at ``commit``, relative to its root."""
    from plugin.tools_dev.oracle import tarball_bytes

    with tarfile.open(fileobj=io.BytesIO(tarball_bytes(repo, commit))) as tar:
        return tuple(member.name.split("/", 1)[-1] for member in tar if member.isfile())


@functools.lru_cache(maxsize=256)
def archive_file(repo: str, commit: str, path: str) -> str | None:
    """One file of the repository archive at ``commit``: the oracle's cached copy, else fetched from codeload."""
    from plugin.tools_dev.oracle import tarball_bytes

    with tarfile.open(fileobj=io.BytesIO(tarball_bytes(repo, commit))) as tar:
        for member in tar:
            if member.isfile() and member.name.split("/", 1)[-1] == path:
                return tar.extractfile(member).read().decode("utf-8", errors="replace")
    return None


def write_cases(folder: Path, cases: dict[str, dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.json"):
        old.unlink()
    for name, case in cases.items():
        (folder / f"{name}.json").write_text(json.dumps(case, indent=1) + "\n", encoding="utf-8")


def run_cases(folder: Path, out: Path, *, jobs: int, sandbox: str) -> None:
    python = NANOAGENT / ".venv" / "bin" / "python"
    command = [str(python), str(HARNESS / "run_cases.py"), str(ROOT), str(folder), "--jobs", str(jobs), "--sandbox", sandbox, "--timeout", "170", "--out-root", str(out)]
    log(" ".join(command))
    subprocess.run(command, check=False)


def timings_of(case_out: Path) -> dict | None:
    """The answer key's, set-up's, the test run's and judging's seconds, from a case's events."""
    events_file = case_out / "events.jsonl"
    if not events_file.is_file():
        return None
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    reference = next((event for event in events if event["type"] == "task.reference"), None)
    tools = [event for event in events if event["type"] == "task.tool"]
    summary = read_json(case_out / "summary.json", {})
    calls = summary.get("tool_calls", [])
    if not reference or not tools or len(calls) < len(tools):
        return None
    first_at = tools[0]["at"]
    reference_s = max(0.0, first_at - reference["at"] - (calls[0].get("seconds") or 0.0))
    setup = [(call, event) for call, event in zip(calls, tools) if call["name"] == "start_instance"]
    judge = [(call, event) for call, event in zip(calls, tools) if call["name"] == "judge"]
    write = [call for call in calls if call["name"] == "write_test"]
    module = [call for call in calls if call["name"] == "run_tests"]
    lookup = [call for call in calls if call["name"] in ("read_file", "search", "list_files")]

    def complete_index(pairs):
        for index, (_, event) in enumerate(pairs):
            try:
                if json.loads(event.get("output") or "{}").get("complete"):
                    return index
            except ValueError:
                continue
        return None

    setup_done, judge_done = complete_index(setup), complete_index(judge)
    setup_s = sum(call.get("seconds") or 0.0 for call, _ in setup[: (setup_done or 0) + 1])
    judge_s = sum(call.get("seconds") or 0.0 for call, _ in judge[: (judge_done or 0) + 1])
    write_s = sum(call.get("seconds") or 0.0 for call in write)
    run_s = sum(call.get("seconds") or 0.0 for call in module)
    # The look-up's calls run one at a time in the plugin but come in one reply: their longest wait is the reply's.
    lookup_s = max((call.get("seconds") or 0.0 for call in lookup), default=0.0)
    return {
        "reference_s": round(reference_s, 1),
        "setup_s": round(setup_s, 1),
        "lookup_s": round(lookup_s, 1),
        "write_s": round(write_s, 1),
        "run_s": round(run_s, 1),
        "judge_s": round(judge_s, 1),
        "tool_s": round(reference_s + setup_s + lookup_s + write_s + run_s + judge_s, 1),
        "single_calls": setup_done == 0 and judge_done == 0,
    }


class LoadSampler(threading.Thread):
    """Appends the load average to LOAD_SAMPLES every few seconds while a pass runs."""

    def __init__(self, every: float = 10.0) -> None:
        super().__init__(daemon=True)
        self.every = every
        self.stopped = threading.Event()

    def run(self) -> None:
        LOAD_SAMPLES.parent.mkdir(parents=True, exist_ok=True)
        with LOAD_SAMPLES.open("a", encoding="utf-8") as out:
            while not self.stopped.is_set():
                out.write(json.dumps({"at": round(time.time(), 1), "load": [round(item, 2) for item in os.getloadavg()]}) + "\n")
                out.flush()
                self.stopped.wait(self.every)


def load_during(case_out: Path, samples: list[dict]) -> dict | None:
    """The 1-minute load average while a case ran: the mean and the highest of the samples in its window."""
    events_file = case_out / "events.jsonl"
    if not events_file.is_file() or not samples:
        return None
    times = [json.loads(line)["at"] for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not times:
        return None
    start, end = min(times), max(times)
    inside = [sample["load"][0] for sample in samples if start <= sample["at"] <= end]
    if not inside:
        inside = [min(samples, key=lambda sample: abs(sample["at"] - start))["load"][0]]
    return {"mean_1m": round(sum(inside) / len(inside), 2), "max_1m": max(inside), "samples": len(inside)}


def fit_timings(out: Path, results: dict[str, dict]) -> dict[str, dict]:
    """Each valid timing case's seconds with the load average sampled while it ran."""
    samples = [json.loads(line) for line in LOAD_SAMPLES.read_text(encoding="utf-8").splitlines() if line.strip()] if LOAD_SAMPLES.is_file() else []
    return {
        name: {**value["timing"], "load": load_during(out / name, samples)}
        for name, value in results.items()
        if value.get("timing") and value.get("valid")
    }


def collect(out: Path) -> dict[str, dict]:
    found = {}
    for case_out in sorted(path for path in out.iterdir() if path.is_dir()):
        summary = read_json(case_out / "summary.json")
        if summary is None:
            continue
        found[case_out.name] = {
            "valid": summary.get("valid"),
            "score": summary.get("score"),
            "message": summary.get("message") or summary.get("error"),
            "problems": summary.get("problems"),
            "timing": timings_of(case_out),
        }
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("which", choices=["gold", "timing", "adversarial"])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--instances", nargs="*", default=[], help="adversarial: the instances to attack")
    parser.add_argument("--rows", default="", help="adversarial: only these rows (comma-separated names)")
    parser.add_argument("--per-env", type=int, default=0, help="adversarial: attack this many offered instances per environment")
    parser.add_argument("--name", default="", help="a name for this pass's cases and results (default: the pass)")
    parser.add_argument("--resume", action="store_true", help="skip cases this pass already has a valid verdict for")
    parser.add_argument("--sandbox", default="seatbelt")
    parser.add_argument("--fit-file", default=str(FIT_FILE), help="timing: where the measured seconds go (merged)")
    args = parser.parse_args(argv)
    offered = sorted(read_json(Path(ROOT / "src" / "plugin" / "data" / "catalog.json"))["offered"])
    chosen = [instance for instance in offered if not args.only or instance in args.only]
    name = args.name or args.which
    folder = CASES / name
    out = BUILD / "harness" / f"{name}-runs"
    def done(case: str) -> bool:
        summary = read_json(out / case / "summary.json", {})
        return bool(args.resume and summary.get("valid") is True and not summary.get("problems"))

    if args.which == "gold":
        write_cases(folder, {instance: gold_case(instance) for instance in chosen if not done(instance)})
    elif args.which == "timing":
        write_cases(folder, {instance: gold_case(instance) for instance in chosen if not done(instance)})
        args.jobs = 1
    else:
        targets = list(args.instances)
        if args.per_env:
            by_env: dict[str, list[str]] = {}
            for instance in chosen:
                by_env.setdefault(gold_of(instance)["env"], []).append(instance)
            targets += [instance for group in by_env.values() for instance in group[: args.per_env] if instance not in targets]
        targets = targets or chosen[:2]
        rows = {row for row in args.rows.split(",") if row}
        cases = {}
        for instance in targets:
            cases.update({key: value for key, value in adversarial_cases(instance).items() if not rows or key.split("--", 1)[1] in rows})
        write_cases(folder, cases)
    out.mkdir(parents=True, exist_ok=True)
    if any(folder.glob("*.json")):
        sampler = LoadSampler() if args.which == "timing" else None
        if sampler:
            sampler.start()
        try:
            run_cases(folder, out, jobs=args.jobs, sandbox=args.sandbox)
        finally:
            if sampler:
                sampler.stopped.set()
                sampler.join()
    results = collect(out)
    if args.which == "timing":
        fit_file = Path(args.fit_file)
        write_json(fit_file, {**read_json(fit_file, {}), **fit_timings(out, results)})
    write_json(BUILD / "harness" / f"{name}.json", {**read_json(BUILD / "harness" / f"{name}.json", {}), **results})
    valid = sum(1 for value in results.values() if value.get("valid"))
    log(f"{name}: {valid}/{len(results)} valid")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
