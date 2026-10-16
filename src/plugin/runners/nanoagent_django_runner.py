"""Run Django's own test suite (``tests/runtests.py``) for a few labels, recording every test's
outcome in a JSON file.

    python nanoagent_django_runner.py <repo root> <json file> <label>...

Labels are test files or tests inside them, written like pytest node ids relative to the repository
root: ``tests/utils_tests/test_timesince.py`` or
``tests/utils_tests/test_timesince.py::TimesinceTests::test_depth``. They are turned into the dotted
labels ``runtests.py`` takes and run with ``--settings=test_sqlite``, one process, no database
reuse. Outcomes use the same node-id form, from a ``TextTestResult`` subclass: ``passed``,
``failed``, ``error``, ``skipped``, ``xfailed`` (an expected failure) and ``xpassed`` (an
unexpected success), with the exception type of each failure or error under ``crash``; a module
that cannot be imported is a collection error. With ``NANOAGENT_REVERSE=1`` the tests run in
reverse order.

Pure standard library besides Django itself, which it imports from the repository.
"""

import inspect
import json
import os
import sys
import unittest

SETTINGS = "test_sqlite"
REVERSE = "NANOAGENT_REVERSE"


def label_from_nodeid(nodeid):
    """``tests/a/test_b.py::C::test_d`` -> ``a.test_b.C.test_d``; a label must lie under ``tests/``."""
    path, _, rest = nodeid.partition("::")
    if "::" in nodeid and (not rest or "" in rest.split("::")):
        raise ValueError(f"empty test id part: {nodeid}")
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != "tests" or not parts[-1].endswith(".py"):
        raise ValueError(f"not a test file under tests/: {nodeid}")
    module = ".".join(parts[1:-1] + [parts[-1][: -len(".py")]])
    return ".".join([module, *rest.split("::")]) if rest else module


def nodeid_of(test, repo):
    """The node id of a unittest test: its module's file relative to ``repo``, class and method."""
    module = sys.modules.get(type(test).__module__)
    file = getattr(module, "__file__", None)
    if not file:
        return None
    path = os.path.relpath(os.path.abspath(file), repo).replace(os.sep, "/")
    return f"{path}::{type(test).__qualname__}::{test._testMethodName}"


class Recording:
    """What the result records: outcomes by node id, and modules that failed to load."""

    def __init__(self, repo):
        self.repo = repo
        self.outcomes = {}
        self.crash = {}
        self.collection_errors = []

    def record(self, test, outcome, err=None):
        if type(test).__name__ in ("_FailedTest", "ModuleImportFailure", "LoadTestsFailure"):
            self.collection_errors.append(test.id())
            return
        nodeid = nodeid_of(test, self.repo)
        if nodeid is not None:
            # A failing subtest marks its test as failed, whatever its other subtests do.
            if outcome == "passed" and self.outcomes.get(nodeid) in ("failed", "error"):
                return
            self.outcomes[nodeid] = outcome
            if outcome in ("failed", "error") and err is not None and nodeid not in self.crash:
                self.crash[nodeid] = getattr(err[0], "__name__", "")


def result_class(recording):
    class Result(unittest.TextTestResult):
        def addSuccess(self, test):
            super().addSuccess(test)
            recording.record(test, "passed")

        def addFailure(self, test, err):
            super().addFailure(test, err)
            recording.record(test, "failed", err)

        def addError(self, test, err):
            super().addError(test, err)
            recording.record(test, "error", err)

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            recording.record(test, "skipped")

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            recording.record(test, "xfailed")

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            recording.record(test, "xpassed")

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err is not None:
                failed = issubclass(err[0], test.failureException)
                recording.record(test, "failed" if failed else "error", err)

    return Result


def main(argv):
    repo, out, nodeids = os.path.abspath(argv[0]), argv[1], argv[2:]
    labels = [label_from_nodeid(nodeid) for nodeid in nodeids]
    tests_dir = os.path.join(repo, "tests")
    sys.path.insert(0, tests_dir)
    os.chdir(tests_dir)
    os.environ["DJANGO_SETTINGS_MODULE"] = SETTINGS
    recording = Recording(repo)
    exit_status = 1
    try:
        import runtests
        from django.test.runner import DiscoverRunner

        class Runner(DiscoverRunner):
            def get_resultclass(self):
                return result_class(recording)

        runtests.get_runner = lambda settings: Runner
        wanted = {
            "verbosity": 1, "interactive": False, "failfast": False, "keepdb": False, "reverse": os.environ.get(REVERSE) == "1",
            "test_labels": labels, "debug_sql": False, "parallel": 1, "tags": None, "exclude_tags": None,
            "test_name_patterns": None, "start_at": None, "start_after": None, "pdb": False,
            "buffer": False, "timing": False, "shuffle": False, "durations": None,
        }  # fmt: skip
        accepted = inspect.signature(runtests.django_tests).parameters
        failures = runtests.django_tests(**{name: value for name, value in wanted.items() if name in accepted})
        exit_status = 1 if failures else 0
    finally:
        with open(out, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "outcomes": recording.outcomes,
                    "crash": recording.crash,
                    "collection_errors": recording.collection_errors,
                    "exit_status": exit_status,
                },
                stream,
                indent=1,
                sort_keys=True,
            )
    return exit_status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
