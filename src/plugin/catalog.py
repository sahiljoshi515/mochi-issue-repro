"""The instances this plugin offers and how their environments are built, as the build pipeline
recorded them in ``src/plugin/data/``:

- ``catalog.json``: every SWE-bench Verified instance the build-time oracle validated (``offered``),
  with the digests of its bug report, fix and test patch, its checkout's tree hashes, its limits,
  measured timings and fit tag; and every other one with the reason it is not offered (``rejected``).
- ``envs.json``: one recipe per repository version: the CPython minor, how tests run, and a lock of
  hashed, wheel-only pins per platform.
- ``pythons.json``: the python-build-standalone build for each CPython minor and platform, with its sha256.

Nothing here holds a bug report, a fix or a test: those are fetched at run time and checked against
the digests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from plugin import ids
from plugin.common import PACKAGE_DIR

DATA_DIR = PACKAGE_DIR / "data"
KEY_SALT = b"nanoagent issue-repro judge key\n"


@dataclass(frozen=True)
class Env:
    id: str
    repo: str
    version: str
    python: str  # the CPython minor, e.g. 3.9
    runner: str  # pytest | django
    path_entries: tuple[str, ...]  # folders put on the environment's path instead of installing the project
    post_setup: tuple[tuple[str, str], ...]  # (path, content) written after extracting
    pytest_args: tuple[str, ...]
    import_check: str
    test_globs: tuple[str, ...]  # test modules the repository runs beyond test*.py and tests.py
    locks: dict  # platform -> the sha256 of its lock text in envs.json's "locks"


@dataclass(frozen=True)
class Instance:
    id: str
    row: int
    repo: str
    version: str
    base_commit: str
    title: str
    env: Env
    test_dirs: tuple[str, ...]
    fix_files: tuple[str, ...]
    issue_sha256: str
    fix_sha256: str
    tracked_list_sha256: str
    protected_tree_sha256: str
    max_new_tests: int
    max_added_lines: int
    max_changed_files: int
    fit: str
    fit_note: str
    data: dict

    @property
    def tarball_url(self) -> str:
        return f"https://codeload.github.com/{self.repo}/tar.gz/{self.base_commit}"

    @property
    def framework(self) -> str:
        return self.env.runner


def read(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def catalog() -> dict:
    return read("catalog.json")


@lru_cache(maxsize=1)
def envs() -> dict:
    return read("envs.json")


@lru_cache(maxsize=1)
def pythons() -> dict:
    return read("pythons.json")


def reset() -> None:
    """Forget the cached data files (tests swap them)."""
    catalog.cache_clear()
    envs.cache_clear()
    pythons.cache_clear()


def rejected_reasons() -> dict[str, str]:
    return {key: value["detail"] for key, value in catalog().get("rejected", {}).items()}


def resolve(text: str) -> str:
    """The canonical id of the offered instance ``text`` names; a plain error otherwise."""
    offered = catalog()["offered"]
    problem = ids.problem(text, offered, rejected_reasons())
    if problem:
        raise ValueError(problem)
    return ids.canonical(text)


def lock_texts() -> dict[str, str]:
    return envs().get("locks", {})


def env(env_id: str) -> Env:
    data = envs()["envs"][env_id]
    return Env(
        id=env_id,
        repo=data["repo"],
        version=data["version"],
        python=data["python"],
        runner=data["runner"],
        path_entries=tuple(data["path_entries"]),
        post_setup=tuple((item["path"], item["content"]) for item in data.get("post_setup", [])),
        pytest_args=tuple(data.get("pytest_args", [])),
        import_check=data["import_check"],
        test_globs=tuple(data.get("test_globs", [])),
        locks=data["locks"],
    )


def load(text: str) -> Instance:
    """The offered instance ``text`` names (an id, a pull request URL or owner/repo#N)."""
    instance_id = resolve(text)
    data = catalog()["offered"][instance_id]
    limits = data["limits"]
    return Instance(
        id=instance_id,
        row=int(data["row"]),
        repo=data["repo"],
        version=data["version"],
        base_commit=data["base_commit"],
        title=data["title"],
        env=env(data["env"]),
        test_dirs=tuple(data["test_dirs"]),
        fix_files=tuple(data["fix_files"]),
        issue_sha256=data["issue_sha256"],
        fix_sha256=data["fix_sha256"],
        tracked_list_sha256=data["tracked_list_sha256"],
        protected_tree_sha256=data["protected_tree_sha256"],
        max_new_tests=int(limits["max_new_tests"]),
        max_added_lines=int(limits["max_added_lines"]),
        max_changed_files=int(limits["max_changed_files"]),
        fit=data["fit"],
        fit_note=data["fit_note"],
        data=data,
    )


def offered_ids() -> list[str]:
    return sorted(catalog()["offered"])


def data_file(name: str) -> Path:
    return DATA_DIR / name
