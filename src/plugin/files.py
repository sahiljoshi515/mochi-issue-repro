"""Looking at the repository and writing tests into it: list_files, read_file, search, write_test.
Every path is relative to the repository root of the instance set up in this run.

Each call that does its job is recorded in the run's call log. write_test refuses until the look-up
it rests on is in that log (the process's own copy of it): a read of the source outside the test
folders, a search, a listing of the folder it writes in, and a read of the module it appends to (or,
for a new file, of a Python file beside it)."""

from __future__ import annotations

import fnmatch
import os
import re
import time
from pathlib import Path

from contract import (
    ListFilesInput,
    ListFilesOutput,
    ReadFileInput,
    ReadFileOutput,
    RunSummary,
    SearchInput,
    SearchOutput,
    WriteMode,
    WriteTestInput,
    WriteTestOutput,
)
from plugin.catalog import Instance
from plugin.common import (
    ARTIFACT_PARTS,
    PROTECTED_BASENAMES,
    confine,
    is_protected,
    is_test_file,
    is_under,
    sha256_file,
)
from plugin.pyast import collect_test_ids
from plugin.receipts import folder_of
from plugin.repo import current, git_status, log_call, pristine_bytes, repo_path, restore_protected
from plugin.testing import RUN_TIMEOUT, run_suite, summarize, uncollected

MAX_ENTRIES = 200
MAX_LINES = 120
MAX_HITS = 30
MAX_TOTAL_HITS = 1000
MAX_READ_BYTES = 4 << 20
MAX_SEARCH_FILE = 1 << 20
MAX_SEARCH_FILES = 30000
SEARCH_SECONDS = 20.0
MAX_TEST_BYTES = 64 * 1024
MAX_READ_OUTPUT = 6 * 1024  # bytes of content one read returns
LINE_WIDTH = 200
HIT_WIDTH = 160  # characters of a hit's line


def list_files(given: ListFilesInput, workspace: Path) -> ListFilesOutput:
    instance, layout, job = current(workspace)
    repo = layout.repo
    if not 1 <= given.max_entries <= MAX_ENTRIES:
        raise ValueError(f"max_entries must be 1 to {MAX_ENTRIES}")
    rel = given.path.strip().strip("/")
    folder = confine(repo, rel) if rel else repo.resolve()
    if not folder.is_dir():
        raise FileNotFoundError(f"no such folder: {given.path!r}")
    gate(job, instance.test_dirs, "list_files", repo_path(repo, folder))
    entries = []
    for path in sorted(folder.iterdir(), key=lambda item: (not item.is_dir(), item.name)):
        if path.name in ARTIFACT_PARTS:
            continue
        if path.is_dir():
            entries.append(path.name + "/")
        elif path.is_file():
            entries.append(path.name)
    where = repo_path(repo, folder)
    log_call(job, "list_files", {"path": where, "total": len(entries)})
    return ListFilesOutput(
        path=where,
        entries=entries[: given.max_entries],
        total=len(entries),
        truncated=len(entries) > given.max_entries,
        next=lookup_note(job.calls, instance.test_dirs),
    )


def read_file(given: ReadFileInput, workspace: Path) -> ReadFileOutput:
    instance, layout, job = current(workspace)
    path = confine(layout.repo, given.path.strip())
    if not path.is_file():
        raise FileNotFoundError(f"no such file: {given.path!r}")
    gate(job, instance.test_dirs, "read_file", repo_path(layout.repo, path))
    if given.start_line < 1:
        raise ValueError("start_line counts from 1")
    if not 1 <= given.max_lines <= MAX_LINES:
        raise ValueError(f"max_lines must be 1 to {MAX_LINES}")
    if path.stat().st_size > MAX_READ_BYTES:
        raise ValueError("the file is larger than 4 MB; search it instead")
    lines = path.read_bytes().decode("utf-8", errors="replace").splitlines()
    start = given.start_line
    chosen: list[str] = []
    size = 0
    for line in lines[start - 1 : start - 1 + given.max_lines]:
        cut = line[:LINE_WIDTH]
        size += len(cut.encode("utf-8")) + 1
        if size > MAX_READ_OUTPUT and chosen:
            break
        chosen.append(cut)
    end = start - 1 + len(chosen)
    log_call(job, "read_file", {"path": repo_path(layout.repo, path), "start": start, "end": end})
    return ReadFileOutput(
        path=given.path,
        start_line=start,
        end_line=end,
        total_lines=len(lines),
        content="\n".join(chosen),
        truncated=end < len(lines),
        next=lookup_note(job.calls, instance.test_dirs),
    )


def search(given: SearchInput, workspace: Path) -> SearchOutput:
    instance, layout, job = current(workspace)
    repo = layout.repo
    if not given.pattern or len(given.pattern) > 300:
        raise ValueError("pattern must be 1 to 300 characters")
    if not 1 <= given.max_hits <= MAX_HITS:
        raise ValueError(f"max_hits must be 1 to {MAX_HITS}")
    try:
        regex = re.compile(given.pattern)
    except re.error as error:
        raise ValueError(f"pattern is not a valid regular expression: {error}") from None
    glob = given.glob.strip().strip("/") or "*"
    if ".." in glob.split("/") or "\0" in glob:
        raise ValueError("glob may not use '..'")
    gate(job, instance.test_dirs, "search", "")
    hits: list[str] = []
    total = 0
    scanned = 0
    started = time.perf_counter()
    truncated = False
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(name for name in dirnames if name not in ARTIFACT_PARTS)
        folder = Path(dirpath)
        for name in sorted(filenames):
            rel = (folder / name).relative_to(repo).as_posix()
            if name in ARTIFACT_PARTS or not fnmatch.fnmatchcase(rel, glob):
                continue
            scanned += 1
            if scanned > MAX_SEARCH_FILES or time.perf_counter() - started > SEARCH_SECONDS:
                truncated = True
                break
            path = folder / name
            try:
                if path.stat().st_size > MAX_SEARCH_FILE:
                    continue
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    total += 1
                    if len(hits) < given.max_hits:
                        hits.append(f"{rel}:{number}: {line.strip()[:HIT_WIDTH]}")
                    if total >= MAX_TOTAL_HITS:
                        truncated = True
                        break
            if truncated:
                break
        if truncated:
            break
    log_call(job, "search", {"pattern": given.pattern, "glob": glob, "hits": total})
    return SearchOutput(
        pattern=given.pattern, hits=hits, total=total, truncated=truncated or total > len(hits), next=lookup_note(job.calls, instance.test_dirs)
    )


def test_path_problem(path: str, test_dirs: tuple[str, ...], globs: tuple[str, ...] = ()) -> str | None:
    """Why ``path`` may not be written as a test, or None."""
    name = path.rsplit("/", 1)[-1]
    if not path.endswith(".py"):
        return "a test file is a .py file"
    if name in PROTECTED_BASENAMES:
        return f"{name} may not be written: only test modules may change"
    if not is_test_file(path, globs):
        return "a test file is named test*.py or tests.py" + (f" or matches {', '.join(globs)}" if globs else "")
    if not is_under(path, test_dirs):
        return f"tests go inside the test folders: {', '.join(test_dirs)}"
    return None


def new_tests_in(repo: Path, rel: str) -> list[str]:
    """The test ids ``rel`` has now and its committed version lacked."""
    now = collect_test_ids(rel, (repo / rel).read_bytes().decode("utf-8", errors="replace")) if (repo / rel).is_file() else set()
    old = pristine_bytes(repo, rel)
    before = collect_test_ids(rel, old.decode("utf-8", errors="replace")) if old is not None else set()
    return sorted(now - before)


LOOKUP_DONE = (
    "The look-up write_test needs is done: write the test now, with write_test (run true) in your next reply. "
    "Another look-up reply leaves you no reply to fix the test."
)


def lookup_note(calls: list[dict], test_dirs: tuple[str, ...]) -> str:
    """LOOKUP_DONE once this run read a source file, searched, and read a test module whose folder it listed."""
    reads = [call["path"] for call in calls if call["tool"] == "read_file"]
    listed = {call["path"] for call in calls if call["tool"] == "list_files"}
    source = any(path.endswith(".py") and not is_under(path, test_dirs) for path in reads)
    searched = any(call["tool"] == "search" for call in calls)
    module = any(path.endswith(".py") and is_under(path, test_dirs) and folder_of(path) in listed for path in reads)
    return LOOKUP_DONE if source and searched and module else ""


LOOKUP_CLOSED = (
    "The look-up is done, so the next call is write_test: write the test now (run true), from what the look-up showed. "
    "Reading more before the first write leaves you no reply to fix the test; once write_test has run, you may read again."
)


def gate(job, test_dirs: tuple[str, ...], tool: str, path: str) -> None:
    """Refuse a look-up call made after the look-up is done and before the first write_test (unless a refused
    write_test asked for it): the task's replies leave no room for a second look-up reply."""
    calls = job.calls
    if any(call["tool"] == "write_test" for call in calls) or not lookup_note(calls, test_dirs):
        return
    if (tool, path) in job.asked or (tool == "read_file" and ("read_in", folder_of(path)) in job.asked):
        return
    raise RuntimeError(LOOKUP_CLOSED)


def lookup_missing(calls: list[dict], rel: str, test_dirs: tuple[str, ...], *, committed: bool) -> list[str]:
    """What this run has not looked up yet before writing ``rel``: the calls write_test rests on."""
    reads = [call["path"] for call in calls if call["tool"] == "read_file"]
    folder = folder_of(rel)
    missing = []
    if not any(path.endswith(".py") and not is_under(path, test_dirs) for path in reads):
        missing.append("read_file of the code the report is about (a .py file outside the test folders)")
    if not any(call["tool"] == "search" for call in calls):
        missing.append("search for the name the report is about")
    if not any(call["tool"] == "list_files" and call["path"] == folder for call in calls):
        missing.append(f'list_files path="{folder}" (the folder you write in)')
    if committed and rel not in reads:
        missing.append(f'read_file path="{rel}" (the module you add to)')
    if not committed and not any(path.endswith(".py") and folder_of(path) == folder for path in reads):
        missing.append(f"read_file of a test module in {folder or 'the repository root'} (to write a new one beside it)")
    return missing


def asked_for(missing: list[str], rel: str, committed: bool) -> set:
    """The look-up calls a refused write_test of ``rel`` asks for, which the gate lets through: the listing of
    its folder, and the module itself (or, for a new file, any module beside it)."""
    asked: set = set()
    if any(item.startswith("list_files") for item in missing):
        asked.add(("list_files", folder_of(rel)))
    if any(item.startswith("read_file of a test module in") for item in missing) or (committed and f'read_file path="{rel}" (the module you add to)' in missing):
        asked.add(("read_file", rel) if committed else ("read_in", folder_of(rel)))
    return asked


def changed_tests(repo: Path, test_dirs: tuple[str, ...]) -> list[str]:
    """The test files this run changed so far, as the submission lists them."""
    return sorted(path for code, path in git_status(repo) if not is_protected(path, test_dirs) and (repo / path).is_file())


def next_step(instance: Instance, tests: list[str], ran: RunSummary | None, not_collected: list[str], files: list[str]) -> str:
    """What to do after this write, from what its run showed (the run is on the buggy checkout only)."""
    fix = (
        "Fix it with one more write_test in your next reply, without reading more (append replaces what you appended before): "
        "the reply after it is the last for run_tests, judge and submit."
    )
    if not tests:
        return "The file has no new test: write one (a test_* function, or a test_* method of a test class). " + fix
    if ran is None:
        return "Call write_test again with run true to see how the new test behaves on this checkout."
    if not_collected:
        how = (
            "under Django's runner a test is a test_* method of a django.test SimpleTestCase or TestCase class, and append adds "
            "at the module's end, outside any class: append a whole new class holding the method"
            if instance.framework == "django"
            else "pytest collects test_* functions and test_* methods of Test* classes that have no __init__"
        )
        return f"The test runner does not collect {', '.join(not_collected)}, so it is not a test there: {how}. " + fix
    if any(item.startswith("collection error") for item in ran.failed_tests):
        return "The test module does not load (see the tail). " + fix
    failing = [test for test in tests if any(item == test or item.startswith(test + "[") for item in ran.failed_tests)]
    if not failing:
        return "Your new test passed on this buggy checkout, so it does not show the bug: make it fail because of the reported bug. " + fix
    quoted = ", ".join(f'"{item}"' for item in files)
    return (
        "Your new test fails on this buggy checkout. If the tail shows it fails because of the reported bug (not a typo, an "
        "import or a fixture), make these three calls together in your next reply: "
        f"run_tests tests=[{quoted}] max_lines=15 (the whole module: its other tests must still pass); "
        f'judge instance="{instance.id}"; '
        f'submit with instance "{instance.id}", tests [{", ".join(chr(34) + test + chr(34) for test in tests)}], files [{quoted}] '
        "and claim (20 to 600 characters: what the test asserts and how the bug makes it fail). Otherwise " + fix[0].lower() + fix[1:]
    )


def write_test(given: WriteTestInput, workspace: Path) -> WriteTestOutput:
    started = time.perf_counter()
    instance, layout, job = current(workspace)
    repo = layout.repo
    path = confine(repo, given.path.strip().strip("/"))
    rel = repo_path(repo, path)
    problem = test_path_problem(rel, instance.test_dirs, instance.env.test_globs)
    if problem:
        raise ValueError(problem)
    data = given.content.encode("utf-8")
    if "\0" in given.content:
        raise ValueError("content may not hold a NUL byte")
    if len(data) > MAX_TEST_BYTES:
        raise ValueError("content is over 64 KB: keep the test small")
    if not path.parent.is_dir():
        raise ValueError("the folder does not exist: tests go in an existing test folder")
    exists = path.exists()
    if exists and not path.is_file():
        raise ValueError(f"{rel!r} is not a file")
    committed = pristine_bytes(repo, rel)
    missing = lookup_missing(job.calls, rel, instance.test_dirs, committed=committed is not None)
    job.asked = asked_for(missing, rel, committed is not None)
    if missing:
        raise ValueError(
            "write_test comes after the look-up, and this run has not made it yet: "
            + "; ".join(missing)
            + ". Make those calls together, then call write_test in the reply after."
        )
    if given.mode is WriteMode.CREATE:
        if exists:
            raise FileExistsError(f"{rel!r} exists: append to it, or replace it if you created it")
        path.write_bytes(data)
    elif given.mode is WriteMode.APPEND:
        if committed is None:
            raise FileNotFoundError(f"{rel!r} is not a module of the repository: create it, or replace a file you created")
        # The module as committed with the content at its end: a later append replaces an earlier one.
        joint = b"" if not committed or committed.endswith(b"\n") else b"\n"
        path.write_bytes(committed + joint + data)
    else:
        path.write_bytes(data)
    tests = new_tests_in(repo, rel)
    ran, missing_tests = None, []
    if given.run:
        targets = tests or [rel]
        timeout = max(10.0, min(RUN_TIMEOUT, 140.0 - (time.perf_counter() - started)))
        found = run_suite(instance, layout, targets, timeout=timeout, tail=30, label="write")
        # A test may not change the code: what the run changed outside the test folders goes back now.
        ran = summarize(instance, layout, targets, found, restore_protected(repo, instance.test_dirs))
        record = {"outcomes": found.outcomes, "collection_errors": found.collection_errors, "recorded": found.recorded, "timed_out": found.timed_out}
        missing_tests = uncollected(tests, record)
    files = changed_tests(repo, instance.test_dirs)
    log_call(
        job,
        "write_test",
        {
            "path": rel,
            "mode": given.mode.value,
            "sha256": sha256_file(path),
            "tests": tests,
            "run": None if ran is None else {"passed": ran.passed, "failed": ran.failed, "errors": ran.errors, "skipped": ran.skipped},
        },
    )
    return WriteTestOutput(
        path=rel,
        bytes=path.stat().st_size,
        created=not exists,
        tests=tests,
        run=ran,
        not_collected=missing_tests,
        next=next_step(instance, tests, ran, missing_tests, files),
    )
