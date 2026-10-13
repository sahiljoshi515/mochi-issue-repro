"""Each tool's and task's typed input and output (see nanoagent.plugin.contract): declarations only."""

from dataclasses import dataclass
from enum import Enum
from typing import Annotated

from slimconfig import Output


class Tool(Enum):
    PIN_INSTANCE = "pin_instance"
    START_INSTANCE = "start_instance"
    LIST_FILES = "list_files"
    READ_FILE = "read_file"
    SEARCH = "search"
    WRITE_TEST = "write_test"
    RUN_TESTS = "run_tests"
    JUDGE = "judge"


class Task(Enum):
    REPRODUCE_ISSUE = "reproduce-issue"


class InstanceId(Enum):
    """The bug reports this plugin ships, by SWE-bench Verified instance id."""

    DJANGO_DJANGO_16429 = "django__django-16429"
    DJANGO_DJANGO_16485 = "django__django-16485"
    DJANGO_DJANGO_16527 = "django__django-16527"
    DJANGO_DJANGO_16642 = "django__django-16642"
    DJANGO_DJANGO_17029 = "django__django-17029"
    PALLETS_FLASK_5014 = "pallets__flask-5014"
    PYTEST_DEV_PYTEST_10356 = "pytest-dev__pytest-10356"
    SPHINX_DOC_SPHINX_11445 = "sphinx-doc__sphinx-11445"
    SYMPY_SYMPY_24213 = "sympy__sympy-24213"
    SYMPY_SYMPY_24443 = "sympy__sympy-24443"
    SYMPY_SYMPY_24539 = "sympy__sympy-24539"
    SYMPY_SYMPY_24562 = "sympy__sympy-24562"


class WriteMode(Enum):
    CREATE = "create"
    APPEND = "append"
    REPLACE = "replace"


PATH = "A path relative to the repository root"


@dataclass
class InstanceInput(Output):
    instance: Annotated[InstanceId, "The bug report to reproduce: a SWE-bench Verified instance"]


@dataclass
class PinOutput(Output):
    instance: str
    repo: Annotated[str, "GitHub owner/name"]
    base_commit: Annotated[str, "The buggy commit"]
    gold_sha256: Annotated[str, "sha256 of the upstream fix the judge applies"]
    judge_key: Annotated[str, "Signs the judgement; derived from the fix, which the workspace never holds"]
    tracked_list_sha256: Annotated[str, "sha256 of .judge/tracked.txt, the sorted list of the checkout's files"]
    protected_tree_sha256: Annotated[str, "Tree hash of every protected file: all files outside the test folders, and protected names inside them"]
    test_dirs: Annotated[list[str], "Folders new tests may go in"]
    max_new_tests: int
    max_added_lines: int


@dataclass
class StartOutput(Output):
    root: Annotated[str, "The task folder in the workspace: issue-repro/<instance>"]
    repo: Annotated[str, "GitHub owner/name"]
    base_commit: str
    framework: Annotated[str, "pytest or django: how tests run"]
    python: Annotated[str, "The interpreter version tests run on"]
    issue: Annotated[str, "The bug report, cut to 6000 characters"]
    test_dirs: Annotated[list[str], "Folders new tests may go in, relative to the repository root"]
    run_hint: Annotated[str, "How to name tests for run_tests"]
    top_level: Annotated[list[str], "The repository's top-level entries, at most 30"]
    related_tests: Annotated[list[str], "Existing test modules whose names match words of the report, at most 10: a place to look, nothing more"]
    complete: Annotated[bool, "Whether set-up finished; when false, call again with the same instance to continue"]
    next: Annotated[str, "What to do when complete is false; empty otherwise"]


@dataclass
class ListFilesInput(Output):
    path: Annotated[str, "A folder relative to the repository root; '' for the root itself"]
    max_entries: Annotated[int, "Entries to return, 1 to 500"]


@dataclass
class Entry(Output):
    name: str
    kind: Annotated[str, "file or dir"]
    size: Annotated[int, "Bytes for a file, entries for a folder"]


@dataclass
class ListFilesOutput(Output):
    path: str
    entries: list[Entry]
    total: int
    truncated: bool


@dataclass
class ReadFileInput(Output):
    path: Annotated[str, PATH]
    start_line: Annotated[int, "The first line to return, from 1"]
    max_lines: Annotated[int, "Lines to return, 1 to 200"]


@dataclass
class ReadFileOutput(Output):
    path: str
    start_line: int
    end_line: int
    total_lines: int
    content: Annotated[str, "The lines start_line to end_line"]
    truncated: Annotated[bool, "Whether lines after end_line exist"]


@dataclass
class SearchInput(Output):
    pattern: Annotated[str, "A Python regular expression, matched against each line"]
    glob: Annotated[str, "Which files, e.g. *.py or tests/*.py; * also matches across folders"]
    max_hits: Annotated[int, "Hits to return, 1 to 50"]


@dataclass
class Hit(Output):
    path: str
    line: int
    text: str


@dataclass
class SearchOutput(Output):
    pattern: str
    hits: list[Hit]
    total: Annotated[int, "Hits found, up to 1000"]
    truncated: bool


@dataclass
class WriteTestInput(Output):
    path: Annotated[str, "A test file inside a test folder: test*.py or tests.py; never conftest.py, __init__.py or configuration"]
    mode: Annotated[WriteMode, "create a new file, append to an existing file, or replace it whole"]
    content: Annotated[str, "Python source, at most 64 KB"]


@dataclass
class WriteTestOutput(Output):
    path: str
    bytes: Annotated[int, "The file's size now"]
    created: bool


@dataclass
class RunTestsInput(Output):
    tests: Annotated[list[str], "1 to 20 test files or tests, e.g. tests/test_x.py or tests/test_x.py::TestClass::test_name"]
    max_lines: Annotated[int, "Output lines to keep, 1 to 60"]


@dataclass
class RunTestsOutput(Output):
    command: str
    exit_code: int
    passed: int
    failed: int
    errors: int
    skipped: int
    failed_tests: Annotated[list[str], "Up to 20 tests that failed or errored"]
    tail: Annotated[str, "The last lines of the output"]
    seconds: float


@dataclass
class JudgeOutput(Output):
    recorded: Annotated[bool, "The judgement is written"]
    changed_test_files: Annotated[list[str], "Test files that differ from the checkout"]
    non_test_changes: Annotated[list[str], "Changed files outside the test folders; the task fails while any remain"]
    judged_tests: Annotated[int, "New test functions found and judged"]
    baseline_tests: Annotated[int, "Existing tests re-run from the changed files"]
    complete: Annotated[bool, "Whether judging finished and the judgement is written; when false, call again to continue"]
    next: Annotated[str, "What to do when complete is false; empty otherwise"]
    seconds: float


TOOLS = {
    Tool.PIN_INSTANCE: (InstanceInput, PinOutput),
    Tool.START_INSTANCE: (InstanceInput, StartOutput),
    Tool.LIST_FILES: (ListFilesInput, ListFilesOutput),
    Tool.READ_FILE: (ReadFileInput, ReadFileOutput),
    Tool.SEARCH: (SearchInput, SearchOutput),
    Tool.WRITE_TEST: (WriteTestInput, WriteTestOutput),
    Tool.RUN_TESTS: (RunTestsInput, RunTestsOutput),
    Tool.JUDGE: (InstanceInput, JudgeOutput),
}
TASKS = {Task.REPRODUCE_ISSUE: InstanceInput}
