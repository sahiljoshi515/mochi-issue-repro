"""start_instance in stages on the synthetic instance, with the download faked: every call makes
progress, a call past its budget answers complete: false, and the finished set-up is idempotent."""

from __future__ import annotations

import importlib
import io
import json
import shutil
import tarfile
from pathlib import Path

from synthetic import FILES, arguments, make_instance

import verifier
from plugin.repo import start_instance

plugin_repo = importlib.import_module("plugin.repo")


def archive() -> bytes:
    """A GitHub-style archive of the synthetic repository: one top folder."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, content in FILES.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"calc-0000000/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_start_instance_resumes_stage_by_stage(tmp_path: Path, monkeypatch) -> None:
    make_instance(tmp_path, monkeypatch)  # registers the synthetic instance (its own task folder is not used here)
    workspace = tmp_path / "fresh"
    workspace.mkdir()
    layout = plugin_repo.layout_of(workspace, "pallets__flask-5014")
    monkeypatch.setattr(plugin_repo, "download", lambda url, timeout=90.0: archive())
    monkeypatch.setattr(plugin_repo, "BUDGET", 0.0)  # one stage per call
    root = workspace / "issue-repro" / "pallets__flask-5014"
    answers = []
    for _ in range(8):
        started = start_instance(arguments(), workspace)
        assert verifier.verify_output("start_instance", arguments(), started, str(workspace))["valid"], started
        answers.append(started.complete)
        if started.complete:
            break
        assert "call start_instance again" in started.next and started.top_level == []
        progress = json.loads((root / ".judge" / "setup-progress.json").read_text())
        assert len(progress["done"]) == len(answers)
    assert answers == [False] * 5 + [True], answers
    assert started.next == "" and started.top_level == ["README.md", "calc/", "tests/"]
    assert started.related_tests == ["tests/test_calc.py"] and "calc.add()" in started.issue
    assert (root / ".judge" / "ready.json").is_file() and not (root / ".judge" / "setup-progress.json").exists()
    assert (root / ".judge" / "tracked.txt").is_file() and (root / "repo" / ".git").is_dir()
    # The workspace holds only the checkout and the judge's folder; the environment and the archive live in scratch.
    assert sorted(path.name for path in root.iterdir()) == [".judge", "repo"]
    assert (layout.venv / "bin" / "python").is_file() and (layout.venv / "nanoagent_pytest_json.py").is_file()
    assert layout.venv.is_relative_to(tmp_path / "scratch") and not layout.archive.exists()
    assert plugin_repo.venv_ready(layout, plugin_repo.instances.load("pallets__flask-5014"))
    # Finished: the same answer, at once, with a generous budget.
    monkeypatch.setattr(plugin_repo, "BUDGET", 140.0)
    assert start_instance(arguments(), workspace) == started
    # A later process without the scratch environment rebuilds it from the pins and answers the same.
    shutil.rmtree(layout.scratch)
    assert start_instance(arguments(), workspace) == started
    assert (layout.venv / "bin" / "python").is_file()


def test_related_tests_match_words_of_the_report(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    for path in ("tests/test_blueprints.py", "tests/test_basic.py", "tests/test_cli.py", "tests/conftest.py", "tests/helpers.py"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("")
    found = plugin_repo.related_tests(repo, ("tests",), "Require a non-empty name for Blueprints\n\nThe CLI is fine.")
    assert found == ["tests/test_blueprints.py", "tests/test_cli.py"]
    assert plugin_repo.related_tests(repo, ("tests",), "Nothing matches here.") == []
    assert plugin_repo.tokens("FileResponse mime_type for .br files") == {"file", "response", "mime", "type", "for", "files"}
