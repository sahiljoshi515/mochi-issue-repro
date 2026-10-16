"""Running tests in an instance's environment: the runners record every outcome in JSON, and
``run_tests`` is the agent's view of one run on the buggy checkout."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from contract import RunTestsInput, RunTestsOutput
from plugin import instances
from plugin.common import LINE_WIDTH, clean_env, confine, run, scrub, venv_python
from plugin.repo import Layout, current, ensure_venv

MAX_TARGETS = 20
MAX_TAIL = 60
RUN_TIMEOUT = 120.0
BUDGET = 140.0  # one call, rebuilding the environment included
JSON_ENV = "NANOAGENT_PYTEST_JSON"
TARGET = re.compile(r"^[^\s:\-][^\s:]*\.py(?:::[^:\n]+)*$")


@dataclass
class Outcomes:
    """One run's results: an outcome per node id, the modules that failed to load, and the run itself."""

    outcomes: dict[str, str] = field(default_factory=dict)
    collection_errors: list[str] = field(default_factory=list)
    recorded: bool = False
    exit_code: int = 0
    output: str = ""
    seconds: float = 0.0
    timed_out: bool = False


def check_target(target: str, repo: Path) -> str:
    """A test file or a test in it, ``path[::part...]``, existing and inside the repository."""
    if not TARGET.fullmatch(target):
        raise ValueError(f"not a test file or test id: {target!r}")
    path = target.split("::", 1)[0]
    if not confine(repo, path).is_file():
        raise FileNotFoundError(f"no such test file: {path!r}")
    return target


def run_suite(
    instance: instances.Instance, layout: Layout, targets: list[str], *, timeout: float, tail: int | None, label: str
) -> Outcomes:
    """Run ``targets`` with the instance's framework in its environment and collect the outcomes."""
    repo = layout.repo
    venv = layout.venv
    python = venv_python(venv)
    layout.runs.mkdir(parents=True, exist_ok=True)
    record = layout.runs / f"{label}.json"
    record.unlink(missing_ok=True)
    env = clean_env(layout.home, path_dirs=[venv / "bin"])
    env[JSON_ENV] = str(record)
    env["PYTHONPATH"] = str(venv)  # the runners copied there at set-up
    if instance.framework == "django":
        command = [python, venv / "nanoagent_django_runner.py", repo, record, *targets]
    else:
        command = [
            python, "-m", "pytest", "-p", "nanoagent_pytest_json", "-p", "no:cacheprovider", f"--rootdir={repo}",
            "--continue-on-collection-errors", "-q", "--no-header", "-rfE", *instance.pytest_args, *targets,
        ]  # fmt: skip
    result = run(command, cwd=repo, env=env, timeout=timeout, tail=tail, width=LINE_WIDTH)
    found = Outcomes(exit_code=result.exit_code, output=result.output, seconds=result.seconds, timed_out=result.timed_out)
    if record.is_file():
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            found.outcomes = {str(key): str(value) for key, value in data.get("outcomes", {}).items()}
            found.collection_errors = [str(item) for item in data.get("collection_errors", [])]
            found.recorded = True
        except (OSError, ValueError):
            found.recorded = False
        record.unlink(missing_ok=True)
    return found


def shown_command(instance: instances.Instance, targets: list[str]) -> str:
    if instance.framework == "django":
        labels = []
        for target in targets:
            path, _, rest = target.partition("::")
            module = path[len("tests/") : -len(".py")].replace("/", ".")
            labels.append(".".join([module, *rest.split("::")]) if rest else module)
        return "python tests/runtests.py --settings=test_sqlite " + " ".join(labels)
    return "python -m pytest -p no:cacheprovider " + " ".join([*instance.pytest_args, *targets])


def run_tests(given: RunTestsInput, workspace: Path) -> RunTestsOutput:
    started = time.perf_counter()
    instance, layout = current(workspace)
    repo = layout.repo
    if not 1 <= len(given.tests) <= MAX_TARGETS:
        raise ValueError(f"tests must name 1 to {MAX_TARGETS} test files or tests")
    if not 1 <= given.max_lines <= MAX_TAIL:
        raise ValueError(f"max_lines must be 1 to {MAX_TAIL}")
    targets = [check_target(target.strip(), repo) for target in given.tests]
    ensure_venv(layout, instance)  # a later process finds the scratch environment missing: rebuilt from the pins
    timeout = max(10.0, min(RUN_TIMEOUT, BUDGET - (time.perf_counter() - started)))
    found = run_suite(instance, layout, targets, timeout=timeout, tail=given.max_lines, label="run")
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    failing = []
    for nodeid, outcome in sorted(found.outcomes.items()):
        if outcome in ("passed", "xfailed"):
            counts["passed"] += 1 if outcome == "passed" else 0
            counts["skipped"] += 1 if outcome == "xfailed" else 0
        elif outcome in ("failed", "xpassed"):
            counts["failed"] += 1
            failing.append(nodeid)
        elif outcome == "error":
            counts["error"] += 1
            failing.append(nodeid)
        elif outcome == "skipped":
            counts["skipped"] += 1
    failing += [f"collection error: {item}" for item in found.collection_errors]
    tail = scrub(found.output, (str(repo), "repo"), (str(layout.root), "<root>"), (str(layout.scratch), "<scratch>"))
    if not found.recorded:
        tail = (tail + "\n[no test outcomes were recorded: the run did not reach the end]").strip()
    return RunTestsOutput(
        command=shown_command(instance, targets),
        exit_code=found.exit_code,
        passed=counts["passed"],
        failed=counts["failed"],
        errors=counts["error"] + len(found.collection_errors),
        skipped=counts["skipped"],
        failed_tests=failing[:20],
        tail=tail,
        seconds=found.seconds,
    )
