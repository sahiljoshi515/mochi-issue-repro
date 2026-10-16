"""A synthetic instance for the offline tests: a tiny package with a bug, its fix as a patch, and a
task folder set up the way start_instance leaves one (git baseline, runners, a .venv on this very
interpreter), so the file tools, the judge and the verifier run end to end without the network."""

from __future__ import annotations

import difflib
import importlib
import json
import shutil
import sys
from pathlib import Path

from slimconfig import build_output

from contract import InstanceInput, PinOutput
from plugin import instances
from plugin.common import RUNNERS_DIR
from plugin.repo import digests, init_git, tracked_text

plugin_repo = importlib.import_module("plugin.repo")

INSTANCE = "pallets__flask-5014"  # an id the contract knows; the synthetic content stands in for it
BUGGY = '"""A tiny calculator."""\n\n\ndef add(a, b):\n    return a - b  # the bug\n\n\ndef mul(a, b):\n    return a * b\n'
FIXED = BUGGY.replace("return a - b  # the bug", "return a + b")
TESTS = "from calc import add, mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n\n\ndef test_add_zero():\n    assert add(2, 0) == 2\n"
FILES = {
    "calc/__init__.py": BUGGY,
    "tests/__init__.py": "",
    "tests/test_calc.py": TESTS,
    "tests/conftest.py": "import sys\nsys.path.insert(0, '.')\n",
    "README.md": "# calc\n",
}
ISSUE = "calc.add() returns the difference\n\nCalling calc.add(2, 3) gives -1 instead of 5.\n"


def gold_patch() -> str:
    lines = difflib.unified_diff(
        BUGGY.splitlines(keepends=True), FIXED.splitlines(keepends=True), fromfile="a/calc/__init__.py", tofile="b/calc/__init__.py"
    )
    return "".join(lines)


def make_instance(tmp_path: Path, monkeypatch, *, instance_id: str = INSTANCE) -> tuple[Path, Path]:
    """Register the synthetic instance and set it up in a workspace; returns (workspace, task root)."""
    instances_dir = tmp_path / "instances"
    folder = instances_dir / instance_id
    folder.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    root = workspace / "issue-repro" / instance_id
    repo = root / "repo"
    for path, content in FILES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(content, encoding="utf-8")
    files, tracked_sha, protected_sha = digests(repo, ("tests",))
    (folder / "gold.patch").write_text(gold_patch(), encoding="utf-8")
    (folder / "gold_test.patch").write_text("", encoding="utf-8")
    (folder / "requirements.txt").write_text("", encoding="utf-8")
    (folder / "issue.md").write_text(ISSUE, encoding="utf-8")
    record = {
        "instance_id": instance_id,
        "repo": "example/calc",
        "base_commit": "0" * 40,
        "framework": "pytest",
        "tarball_url": "",
        "title": "calc.add() returns the difference",
        "test_dirs": ["tests"],
        "path_entries": ["."],
        "post_setup": [],
        "pytest_args": [],
        "import_check": "calc",
        "max_new_tests": 5,
        "max_added_lines": 150,
        "tracked_list_sha256": tracked_sha,
        "protected_tree_sha256": protected_sha,
    }
    (folder / "instance.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(instances, "INSTANCES_DIR", instances_dir)
    monkeypatch.setattr(plugin_repo, "SCRATCH_BASE", tmp_path / "scratch")  # the scratch folder stays under the test's path
    layout = plugin_repo.layout_of(workspace, instance_id)
    judge_dir = root / ".judge"
    judge_dir.mkdir(parents=True)
    (judge_dir / "tracked.txt").write_text(tracked_text(files), encoding="utf-8")
    init_git(repo)
    fake_venv(layout, instances.load(instance_id))
    output = {
        "root": f"issue-repro/{instance_id}",
        "repo": "example/calc",
        "base_commit": "0" * 40,
        "framework": "pytest",
        "python": "3.12",
        "issue": ISSUE,
        "test_dirs": ["tests"],
        "run_hint": "pytest",
        "top_level": ["README.md", "calc/", "tests/"],
        "related_tests": ["tests/test_calc.py"],
        "complete": True,
        "next": "",
    }
    (judge_dir / "ready.json").write_text(json.dumps({"instance": instance_id, "output": output}), encoding="utf-8")
    return workspace, root


def fake_venv(layout, instance) -> None:
    """A stand-in for the scratch environment: this interpreter (which has pytest) behind a wrapper,
    the runners and the marker, as setup_venv would leave them."""
    venv = layout.venv
    if venv.exists():
        shutil.rmtree(venv)
    (venv / "bin").mkdir(parents=True)
    # A wrapper, not a symlink: a symlink would resolve to the base interpreter and lose this venv (and its pytest).
    python = venv / "bin" / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    for runner in ("nanoagent_pytest_json.py", "nanoagent_django_runner.py"):
        shutil.copyfile(RUNNERS_DIR / runner, venv / runner)
    marker = {"instance": instance.id, "requirements_sha256": plugin_repo.requirements_sha256(instance), "repo": str(layout.repo.resolve())}
    (venv / plugin_repo.VENV_MARKER).write_text(json.dumps(marker), encoding="utf-8")


def reference(instance_id: str = INSTANCE) -> PinOutput:
    """The pin the host would record for the synthetic instance (from its instance.json)."""
    instance = instances.load(instance_id)
    return build_output(
        {
            "instance": instance.id,
            "repo": instance.repo,
            "base_commit": instance.base_commit,
            "gold_sha256": instance.gold_sha256,
            "judge_key": instance.judge_key,
            "tracked_list_sha256": instance.data["tracked_list_sha256"],
            "protected_tree_sha256": instance.data["protected_tree_sha256"],
            "test_dirs": list(instance.test_dirs),
            "max_new_tests": instance.max_new_tests,
            "max_added_lines": instance.max_added_lines,
        },
        PinOutput,
    )


def arguments(instance_id: str = INSTANCE) -> InstanceInput:
    return build_output({"instance": instance_id}, InstanceInput)
