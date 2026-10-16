"""Checks shared by the tool verifiers: results, path rules, hashing and where the task's files
are. Pure functions of their arguments and the files on disk; the same rules the tools enforce."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

TASK_DIR = "issue-repro"
JUDGE_DIR = ".judge"
JUDGEMENT = "judgement.json"
TRACKED = "tracked.txt"
READY = "ready.json"
# Files that may never change wherever they sit, test folders included.
PROTECTED_BASENAMES = frozenset(
    {"conftest.py", "__init__.py", "runtests.py", "test_sqlite.py", "pytest.ini", "tox.ini", "setup.cfg", "setup.py", "pyproject.toml"}
)
TEST_FILE_NAME = re.compile(r"^(?:test[^/]*|tests)\.py$")
ARTIFACT_PARTS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache", ".ruff_cache", ".DS_Store", JUDGE_DIR}
)
SHA256 = re.compile(r"^[0-9a-f]{64}$")
TARGET = re.compile(r"^[^\s:\-][^\s:]*\.py(?:::[^:\n]+)*$")
OUTCOMES = frozenset({"passed", "failed", "error", "skipped", "xfailed", "xpassed"})


def result(valid, message, *, score=None, **details):
    return {
        "valid": valid,
        "score": float(valid) if score is None else score,
        "message": message,
        "details": details,
    }


def path_problem(path):
    """Why ``path`` is not a plain relative posix path inside the repository, or None."""
    if not isinstance(path, str) or not path.strip():
        return "path is empty"
    if "\0" in path or "\\" in path:
        return "path holds a NUL byte or a backslash"
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts:
        return "paths are relative to the repository root and may not use '..'"
    if any(part in ARTIFACT_PARTS for part in pure.parts):
        return "the path is inside a tool folder"
    return None


def is_under(path, folders):
    return any(path == folder or path.startswith(folder.rstrip("/") + "/") for folder in folders)


def is_protected(path, test_dirs):
    return not is_under(path, test_dirs) or PurePosixPath(path).name in PROTECTED_BASENAMES


def is_test_file_name(name):
    return bool(TEST_FILE_NAME.fullmatch(name)) and name not in PROTECTED_BASENAMES


def test_path_problem(path, test_dirs):
    """Why ``path`` may not be a test file the agent writes, or None (``test_dirs`` None: unknown here)."""
    problem = path_problem(path)
    if problem:
        return problem
    name = PurePosixPath(path).name
    if name in PROTECTED_BASENAMES:
        return f"{name} may not be written: only test modules may change"
    if not is_test_file_name(name):
        return "a test file is named test*.py or tests.py"
    if test_dirs is not None and not is_under(path, test_dirs):
        return "the test is outside the test folders"
    return None


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_hash(root, paths):
    """The plugin's tree hash: sha256 over the sorted lines ``<path>\\0<sha256>\\n`` (``missing`` for a missing file)."""
    digest = hashlib.sha256()
    for path in sorted(set(paths)):
        file = root / path
        content = sha256_file(file) if file.is_file() else "missing"
        digest.update(f"{path}\0{content}\n".encode())
    return digest.hexdigest()


def task_root(workspace, instance_id):
    return Path(workspace) / TASK_DIR / instance_id


def roots(workspace):
    """Every task folder set up in the workspace."""
    base = Path(workspace) / TASK_DIR
    if not base.is_dir():
        return []
    return sorted(path for path in base.iterdir() if (path / JUDGE_DIR / READY).is_file())


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def signature(record, key):
    """What the judge signs a judgement with: sha256 of the key and the canonical record."""
    return hashlib.sha256(f"{key}\n{canonical(record)}".encode()).hexdigest()


def repo_files(repo):
    """Every file under ``repo`` as posix paths, tool folders left out."""
    found = []
    pending = [repo]
    while pending:
        folder = pending.pop()
        for path in folder.iterdir():
            if path.name in ARTIFACT_PARTS:
                continue
            if path.is_dir() and not path.is_symlink():
                pending.append(path)
            elif path.is_file():
                found.append(path.relative_to(repo).as_posix())
    return sorted(found)
