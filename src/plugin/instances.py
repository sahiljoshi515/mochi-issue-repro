"""The instances this plugin ships: ``src/plugin/instances/<id>/`` holds ``instance.json`` (what
the build script recorded), ``issue.md`` (the bug report), ``requirements.txt`` (the pins),
``gold.patch`` (the upstream fix, read by the judge alone) and ``gold_test.patch`` (the upstream
test, used only by this plugin's own tests)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from plugin.common import PACKAGE_DIR

INSTANCES_DIR = PACKAGE_DIR / "instances"
KEY_SALT = b"nanoagent issue-repro judge key\n"


@dataclass(frozen=True)
class Instance:
    id: str
    repo: str  # owner/name
    base_commit: str
    framework: str  # pytest | django
    test_dirs: tuple[str, ...]
    path_entries: tuple[str, ...]  # folders put on the environment's path instead of installing the project
    post_setup: tuple[tuple[str, str], ...]  # (path, content) written after set-up
    pytest_args: tuple[str, ...]
    import_check: str  # a module that must import once set up
    title: str
    tarball_url: str
    max_new_tests: int
    max_added_lines: int
    data: dict

    @property
    def folder(self) -> Path:
        return INSTANCES_DIR / self.id

    @property
    def gold_patch(self) -> Path:
        return self.folder / "gold.patch"

    @property
    def requirements(self) -> Path:
        return self.folder / "requirements.txt"

    @property
    def issue(self) -> str:
        return (self.folder / "issue.md").read_text(encoding="utf-8")

    @property
    def gold_sha256(self) -> str:
        return hashlib.sha256(self.gold_patch.read_bytes()).hexdigest()

    @property
    def judge_key(self) -> str:
        """What signs a judgement: derived from the fix itself, which the workspace never holds."""
        return hashlib.sha256(KEY_SALT + self.gold_patch.read_bytes()).hexdigest()

    @property
    def gold_files(self) -> list[str]:
        """The files the fix touches, from the patch headers."""
        files = []
        for line in self.gold_patch.read_text(encoding="utf-8").splitlines():
            if line.startswith("+++ b/"):
                files.append(line[len("+++ b/") :])
        return files


def available() -> list[str]:
    return sorted(path.name for path in INSTANCES_DIR.iterdir() if (path / "instance.json").is_file())


def load(instance_id: str) -> Instance:
    folder = INSTANCES_DIR / instance_id
    if not (folder / "instance.json").is_file():
        raise ValueError(f"unknown instance {instance_id!r}")
    data = json.loads((folder / "instance.json").read_text(encoding="utf-8"))
    return Instance(
        id=data["instance_id"],
        repo=data["repo"],
        base_commit=data["base_commit"],
        framework=data["framework"],
        test_dirs=tuple(data["test_dirs"]),
        path_entries=tuple(data["path_entries"]),
        post_setup=tuple((item["path"], item["content"]) for item in data.get("post_setup", [])),
        pytest_args=tuple(data.get("pytest_args", [])),
        import_check=data["import_check"],
        title=data["title"],
        tarball_url=data["tarball_url"],
        max_new_tests=int(data["max_new_tests"]),
        max_added_lines=int(data["max_added_lines"]),
        data=data,
    )
