"""Setting an instance up and pinning it.

``pin_instance`` is the task's reference tool: offline, it pins the catalog's digests of the
instance's bug report, fix and checkout, the sources the judge may take the fix from, the key the
judge signs with, and the digest of any judgement the workspace already held before this run.

``start_instance`` sets the instance up for this run. Two threads work at once: one takes the bug
report from the plugin's bundle (checked against its digest), downloads the repository at the buggy
commit from GitHub, checks its file list and protected tree against the catalog and commits it to
git; the other unpacks the instance's CPython
and installs the hashed, wheel-only lock into a virtual environment. The checkout, the environment
and the run records live in a scratch folder outside the workspace (a checkout of Django has more
files than the host writes back from a workspace); the workspace holds only ``issue.md``,
``reproduction/`` (the changed tests as judged) and ``.judge/``. Set-up keeps running between calls:
a call that runs out of its budget answers ``complete: false`` and the next call waits for it.

Every tool call that does its job is recorded in the run's call log (``plugin.receipts``), started
afresh by each set-up under its token; ``log_call`` records one, and ``lookup_plan`` is what
start_instance proposes for the look-up reply that follows it."""

from __future__ import annotations

import builtins
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from contract import InstanceInput, PinOutput, StartOutput
from plugin import catalog, pythons, receipts, upstream
from plugin.catalog import KEY_SALT, Instance
from plugin.common import (
    ARTIFACT_PARTS,
    JUDGE_DIR,
    LINE_WIDTH,
    RUNNERS_DIR,
    TASK_DIR,
    clean_env,
    has_artifact_part,
    is_protected,
    is_test_file,
    is_under,
    run,
    scrub,
    sha256_bytes,
    sha256_file,
    site_packages,
    tree_hash,
    uv_pip_install,
    uv_venv,
    venv_python,
)

MAX_ARCHIVE_BYTES = 96 << 20
MAX_CHECKOUT_FILE = 32 << 20
ISSUE_LIMIT = 4000
MAX_TOP_LEVEL = 20
MAX_RELATED = 6
MAX_DEFINITIONS = 6
SOURCE_LINES = 80  # lines start_instance proposes to read of the source the report is about
MAX_SOURCE_LINES = 120  # or of the definition it names, read whole up to this
MODULE_LINES = 60  # and of the test module to add to
# One call's budget, inside the hosted limit per tool call; set-up keeps going and the next call waits.
BUDGET = 140.0
READY = "ready.json"
ISSUE_FILE = "issue.md"
REPRODUCTION = "reproduction"
PRISTINE = "pristine"
JUDGEMENT = "judgement.json"
STALE = ("judgement.json", "tests.diff", "progress.json", READY)
VENV_MARKER = "nanoagent-venv.json"
SCRATCH_PREFIX = "nanoagent-issue-repro-"
SCRATCH_MAX_AGE = 24 * 3600  # another workspace's scratch folder older than this is removed
SCRATCH_BASE: Path | None = None  # set by tests and the build pipeline
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "nanoagent",
    "GIT_AUTHOR_EMAIL": "nanoagent@localhost",
    "GIT_COMMITTER_NAME": "nanoagent",
    "GIT_COMMITTER_EMAIL": "nanoagent@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


# ----- Where things are -----


def scratch_base(workspace: Path) -> Path:
    """The scratch folder of ``workspace``, outside it: under the temp directory, named by the workspace's path."""
    if SCRATCH_BASE is not None:
        return SCRATCH_BASE
    digest = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()
    # Resolved: a test runner names tests relative to its root, and a child's working directory is the
    # physical path (macOS's /var is /private/var), so the checkout's path must be physical too.
    return Path(tempfile.gettempdir()).resolve() / f"{SCRATCH_PREFIX}{digest}"


@dataclass(frozen=True)
class Layout:
    """Every path of one instance in one workspace: the reports in the workspace, the checkout and
    its environment in the scratch folder."""

    workspace: Path
    instance_id: str

    @property
    def root(self) -> Path:
        return self.workspace / TASK_DIR / self.instance_id

    @property
    def judge_dir(self) -> Path:
        return self.root / JUDGE_DIR

    @property
    def ready(self) -> Path:
        return self.judge_dir / READY

    @property
    def issue_file(self) -> Path:
        return self.root / ISSUE_FILE

    @property
    def reproduction(self) -> Path:
        return self.root / REPRODUCTION

    @property
    def pristine(self) -> Path:
        return self.judge_dir / PRISTINE

    @property
    def base(self) -> Path:
        return scratch_base(self.workspace)

    @property
    def scratch(self) -> Path:
        return self.base / self.instance_id

    @property
    def repo(self) -> Path:
        return self.scratch / "repo"

    @property
    def venv(self) -> Path:
        return self.scratch / "venv"

    @property
    def home(self) -> Path:
        return self.scratch / "home"

    @property
    def runs(self) -> Path:
        return self.scratch / "runs"

    @property
    def lock(self) -> Path:
        return self.scratch / "requirements.lock"


def layout_of(workspace: Path, instance_id: str) -> Layout:
    return Layout(workspace=workspace, instance_id=instance_id)


def tidy_scratch(keep: Path) -> None:
    """Remove other workspaces' scratch folders that have not been touched for a day."""
    base = keep.parent
    if not base.is_dir():
        return
    now = time.time()
    for path in base.iterdir():
        if path == keep or not path.name.startswith(SCRATCH_PREFIX) or not path.is_dir():
            continue
        try:
            if now - path.stat().st_mtime > SCRATCH_MAX_AGE:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


# ----- The archive -----


def extract(data: bytes, dest: Path) -> None:
    """Extract a GitHub archive (one top folder) into ``dest`` without that top folder."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            tops = {member.name.split("/", 1)[0] for member in members}
            if len(tops) != 1:
                raise RuntimeError("the archive does not hold exactly one top folder")
            top = tops.pop()
            kept = []
            for member in members:
                if not (member.isfile() or member.isdir() or member.issym()):
                    raise RuntimeError(f"the archive holds an unexpected entry: {member.name}")
                if member.isfile() and member.size > MAX_CHECKOUT_FILE:
                    raise RuntimeError(f"the archive holds a file over {MAX_CHECKOUT_FILE >> 20} MB: {member.name}")
                member.name = member.name[len(top) :].lstrip("/")
                if member.name:
                    kept.append(member)
            dest.mkdir(parents=True, exist_ok=True)
            archive.extractall(dest, members=kept, filter="data")
    except tarfile.TarError as error:
        raise RuntimeError(f"the repository archive is not a .tar.gz: {error}") from None


def post_setup(repo: Path, items: tuple[tuple[str, str], ...]) -> None:
    """Write the files the checkout needs but the archive lacks (a version module setuptools_scm
    would generate, say); they are part of the checkout from then on, pinned and committed."""
    for path, content in items:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def tracked_files(repo: Path) -> list[str]:
    """Every regular file of the checkout, sorted, as posix paths; tool folders left out."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(name for name in dirnames if name not in ARTIFACT_PARTS)
        folder = Path(dirpath)
        for name in filenames:
            if name in ARTIFACT_PARTS:
                continue
            path = folder / name
            if path.is_file():
                found.append(path.relative_to(repo).as_posix())
    return sorted(found)


def tracked_text(files: list[str]) -> str:
    return "".join(f"{path}\n" for path in files)


def protected_paths(files: list[str], test_dirs: tuple[str, ...]) -> list[str]:
    return [path for path in files if is_protected(path, test_dirs)]


def digests(repo: Path, test_dirs: tuple[str, ...]) -> tuple[list[str], str, str]:
    """The tracked files, the sha256 of their list and the protected tree hash."""
    files = tracked_files(repo)
    return files, sha256_bytes(tracked_text(files).encode("utf-8")), tree_hash(repo, protected_paths(files, test_dirs))


# ----- git -----


def git_home(repo: Path) -> Path:
    return repo.parent / "home"


def git_env(home: Path) -> dict[str, str]:
    return {**clean_env(home), **GIT_ENV}


def git(repo: Path, *args: str, timeout: float = 120, tail: int | None = 40) -> str:
    result = run(["git", *args], cwd=repo, env=git_env(git_home(repo)), timeout=timeout, tail=tail)
    if result.exit_code:
        raise RuntimeError(f"git {args[0]} failed: {scrub(result.output, (str(repo), 'repo'))}")
    return result.output


def git_bytes(repo: Path, *args: str, timeout: float = 60) -> bytes | None:
    """``git <args>``'s exact stdout, or None when it fails (a path not in HEAD, say)."""
    completed = subprocess.run(["git", *args], cwd=str(repo), env=git_env(git_home(repo)), capture_output=True, timeout=timeout, check=False)
    return completed.stdout if completed.returncode == 0 else None


def init_git(repo: Path) -> None:
    """Commit the checkout as is: every file forced in, no line-ending or attribute conversion, no packing."""
    git(repo, "init", "-q")
    info = repo / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("* -text -eol -filter\n", encoding="utf-8")
    settings = (
        ("core.autocrlf", "false"), ("core.safecrlf", "false"), ("core.quotepath", "false"), ("core.precomposeunicode", "true"),
        ("gc.auto", "0"), ("gc.autoDetach", "false"), ("maintenance.auto", "false"),
    )  # fmt: skip
    for key, value in settings:
        git(repo, "config", key, value)
    git(repo, "add", "-A", "-f", ".")
    git(repo, "commit", "-q", "--no-verify", "--no-gpg-sign", "-m", "pristine")
    if git_status(repo):
        raise RuntimeError("the checkout is not clean right after its first commit")


def git_status(repo: Path) -> list[tuple[str, str]]:
    """``(status, path)`` for every changed, deleted or untracked file; tool folders left out."""
    raw = git_bytes(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    if raw is None:
        raise RuntimeError("git status failed")
    found = []
    for entry in raw.decode("utf-8", errors="replace").split("\0"):
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if not has_artifact_part(path):
            found.append((code.strip() or "??", path))
    return found


def restore_protected(repo: Path, test_dirs: tuple[str, ...] | list[str]) -> list[str]:
    """Put back what a test run changed among the protected files (everything outside the test folders,
    and the protected names inside them): committed files from git, new files removed. Only test runs
    can change these (the tools write test modules only), so the next call starts from the buggy commit."""
    restored = []
    for code, path in git_status(repo):
        if not is_protected(path, test_dirs):
            continue
        target = repo / path
        if code == "??":
            if target.is_symlink() or target.is_file():
                target.unlink()
        else:
            git(repo, "checkout", "HEAD", "--", path)
        restored.append(path)
    return sorted(restored)


def pristine_bytes(repo: Path, path: str) -> bytes | None:
    """The file as committed, or None when the commit has no such file."""
    return git_bytes(repo, "show", f"HEAD:{path}")


# ----- The environment -----


def lock_text(instance: Instance) -> str:
    platform = pythons.platform_key()
    digest = instance.env.locks.get(platform)
    text = catalog.lock_texts().get(digest) if digest else None
    if text is None:
        raise RuntimeError(f"{instance.id}'s environment has no lock for {platform}")
    if sha256_bytes(text.encode("utf-8")) != digest:
        raise RuntimeError(f"{instance.id}'s environment lock for {platform} does not match its digest")
    return text


def build_venv(layout: Layout, instance: Instance, timings: dict) -> str:
    """The instance's CPython, a virtual environment on it and the hashed lock installed: returns the exact Python version."""
    started = time.perf_counter()
    python, version = pythons.python_for(instance.env.python, layout.base)
    timings["python_s"] = round(time.perf_counter() - started, 1)
    started = time.perf_counter()
    if layout.venv.exists():
        shutil.rmtree(layout.venv)
    env = clean_env(layout.home, network=True)
    uv_venv(layout.venv, python, env=env)
    text = lock_text(instance)
    layout.lock.write_text(text, encoding="utf-8")
    if text.strip():
        uv_pip_install(layout.venv, layout.lock, env=env, timeout=150)
    timings["install_s"] = round(time.perf_counter() - started, 1)
    return version


def finish_venv(layout: Layout, instance: Instance) -> None:
    """The repository's source folders on the environment's path, the runners inside it, a check
    that it imports, and the marker that says which checkout it serves."""
    env = clean_env(layout.home, path_dirs=[layout.venv / "bin"])
    site = site_packages(layout.venv, env=env)
    entries = "".join(f"{(layout.repo / entry).resolve()}\n" for entry in instance.env.path_entries)
    (site / "nanoagent_instance.pth").write_text(entries, encoding="utf-8")
    for runner in ("nanoagent_pytest_json.py", "nanoagent_django_runner.py"):
        shutil.copyfile(RUNNERS_DIR / runner, layout.venv / runner)
    check = run([venv_python(layout.venv), "-c", f"import {instance.env.import_check}"], cwd=layout.repo, env=env, timeout=60)
    if check.exit_code:
        text = scrub(
            check.output,
            *((str(path), name) for path, name in ((layout.repo.resolve(), "repo"), (layout.repo, "repo"), (layout.base.resolve(), "<scratch>"), (layout.base, "<scratch>"))),
        )
        shown = text if len(text) <= 900 else f"{text[:300]} ... {text[-600:]}"  # where the import started, and how it failed
        raise RuntimeError(f"the repository does not import once set up: {shown}")
    marker = {"instance": instance.id, "lock_sha256": sha256_bytes(lock_text(instance).encode()), "repo": str(layout.repo.resolve())}
    (layout.venv / VENV_MARKER).write_text(json.dumps(marker), encoding="utf-8")


# ----- What start_instance shows the agent -----

WORD = re.compile(r"[A-Za-z][A-Za-z0-9]+")
STOP_WORDS = frozenset(
    ["the", "and", "for", "with", "that", "this", "from", "into", "when", "then", "than", "are", "was", "were", "not", "but", "can", "could", "should", "would", "also", "have", "has", "had", "does", "did", "which", "while", "where", "what", "who", "how", "why", "any", "all", "some", "each", "other", "such", "only", "more", "most", "very", "just", "like", "get", "got", "set", "use", "used", "using", "python", "error", "exception", "issue", "bug", "fix", "fixed", "problem", "expected", "actual", "behaviour", "behavior", "version", "versions", "code", "file", "files", "line", "lines", "test", "tests", "testing", "describe", "reproduce", "reproduces", "example", "output", "input", "result", "results", "value", "values", "return", "returns", "returned", "raise", "raises", "raised", "call", "calls", "called", "run", "runs", "running", "import", "imports"]
)  # fmt: skip
# Names the report writes as code: `name`, name( or a dotted.name.
CODE_NAME = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)(?:\(\))?`|\b([A-Za-z_][A-Za-z0-9_]{2,})\(|\b([A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_.]*)")
BUILTIN_NAMES = frozenset(
    ["print", "len", "str", "int", "float", "list", "dict", "set", "tuple", "type", "range", "repr", "open", "isinstance", "getattr", "setattr", "super", "object", "self", "cls", "none", "true", "false", "assert", "lambda", "return", "import"]
)  # fmt: skip
# Capitalized words of the report, CamelCase included: class names as often as not.
CAPITALIZED = re.compile(r"\b([A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)?)\b")
MAX_NAMES = 24
MAX_SCAN_FILES = 8000
SCAN_SECONDS = 6.0


def tokens(text: str) -> set[str]:
    """The words of ``text`` in lower case, camelCase and snake_case split, 3 letters or more."""
    found: set[str] = set()
    for word in WORD.findall(text.replace("_", " ")):
        for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", word):
            if len(part) >= 3:
                found.add(part.lower())
    return found


# Folders inside the test folders that hold data the runner does not collect: sample projects and scripts.
NOT_TEST_PARTS = frozenset({"example_scripts", "roots", "test_apps", "fixtures", "data", "testdata"})
USES_CAP = 30  # uses of a name in a module counted at most
PATH_WEIGHT = 3  # the report's words in a test module's path, against the uses of its names inside
DEFINITION_WEIGHT = 3  # the first definition's file name in a test module's path


def path_score(path: str, words: Iterable[str]) -> int:
    """How well a path's words match ``words``: the length of each matching word (a longer word says more)."""
    parts = tokens(path.removesuffix(".py").replace("/", " ")) - {"test", "tests", "testing", "init"}
    return sum(len(word) for word in words if any(word == part or (len(word) >= 4 and (word in part or part in word)) for part in parts))


def related_from(
    modules: Iterable[tuple[str, str]],
    test_dirs: tuple[str, ...],
    issue: str,
    *,
    globs: tuple[str, ...] = (),
    definition_file: str = "",
    most: int = MAX_RELATED,
) -> list[str]:
    """Of ``modules`` (path and text of the repository's Python files under the test folders), the test
    modules most likely to cover the report, best first: those that use the names it mentions most (each
    name's length times log2 of its uses), whose path holds its words, and whose path holds the name of
    the file defining its first name. A test folder that is one module (test_requests.py) comes first.
    (Measured on the catalog: the module SWE-bench's own test went into is the first one for 41 % of the
    instances and among the six for 68 %.)"""
    names = code_names(issue)[:12]
    uses = [(name, re.compile(r"\b" + re.escape(name) + r"\b")) for name in names]
    words = {word for word in tokens(issue) if word not in STOP_WORDS}
    stem = tokens(definition_file.removesuffix(".py").rsplit("/", 1)[-1]) - {"init", "test", "tests"} if definition_file else set()
    scored: list[tuple[float, int, str]] = []
    for path, text in modules:
        if path in test_dirs and path.endswith(".py"):
            scored.append((-1e9, len(path), path))
            continue
        if not is_under(path, test_dirs) or not is_test_file(path, globs) or set(path.split("/")) & (NOT_TEST_PARTS | ARTIFACT_PARTS):
            continue
        used = sum(len(name) * math.log2(1 + min(len(pattern.findall(text)), USES_CAP)) for name, pattern in uses)
        score = PATH_WEIGHT * path_score(path, words) + used + DEFINITION_WEIGHT * path_score(path, stem)
        if score:
            scored.append((-score, len(path), path))
    return [path for _, _, path in sorted(scored)[:most]]


def test_modules(repo: Path, test_dirs: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Path and text of the Python files under the test folders, bounded in count and time."""
    started = time.perf_counter()
    scanned = 0
    for folder in test_dirs:
        base = repo / folder
        found = [base] if base.is_file() else []
        if base.is_dir():
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(name for name in dirnames if name not in ARTIFACT_PARTS and name not in NOT_TEST_PARTS)
                found += [Path(dirpath) / name for name in sorted(filenames) if name.endswith(".py")]
        for path in found:
            scanned += 1
            if scanned > MAX_SCAN_FILES or time.perf_counter() - started > SCAN_SECONDS:
                return
            try:
                yield path.relative_to(repo).as_posix(), path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue


def related_tests(repo: Path, test_dirs: tuple[str, ...], issue: str, *, globs: tuple[str, ...] = (), definition_file: str = "", most: int = MAX_RELATED) -> list[str]:
    """Existing test modules likely to cover the report (see related_from)."""
    return related_from(test_modules(repo, test_dirs), test_dirs, issue, globs=globs, definition_file=definition_file, most=most)


def code_names(issue: str) -> list[str]:
    """The names the report writes as code, in order of appearance (the last part of dotted names), then
    its capitalized words, which name classes as often as not ("a Blueprint given an empty name"), each
    with its singular; Python's own names (ValueError) left out."""
    found: list[str] = []

    def add(name: str) -> None:
        if len(name) >= 3 and name.lower() not in BUILTIN_NAMES and name.lower() not in STOP_WORDS and not hasattr(builtins, name) and name not in found:
            found.append(name)

    for match in CODE_NAME.finditer(issue):
        name = next(group for group in match.groups() if group)
        add(name.rstrip(".").split(".")[-1])
    for match in CAPITALIZED.finditer(issue):
        word = match.group(1)
        add(word)
        if word.endswith("s") and len(word) > 4:
            add(word[:-1])
    return found[:MAX_NAMES]


# Folders of the repository that hold no code a report is about.
NOT_SOURCE_PREFIXES = ("docs/", "doc/", "examples/", "scripts/", "extras/", "benchmarks/")


def strict_names(issue: str) -> list[str]:
    """The names the report writes as code (`name`, name( or dotted.name), not its capitalized words."""
    return [name for name in code_names(issue) if re.search(r"`" + re.escape(name) + r"|\b" + re.escape(name) + r"\(|\." + re.escape(name) + r"\b", issue)]


def definitions_from(sources: Iterable[tuple[str, str]], issue: str, *, most: int = MAX_DEFINITIONS) -> list[str]:
    """Where ``sources`` (path and text of each source file outside the test folders) define the names the
    report mentions, as ``path:line: line``, best first: a name written as code weighs three times a
    capitalized word, a longer name and one the report repeats weigh more, and so does a file whose path
    holds the report's words; at most three places per name. (Measured on the catalog: the first is in a
    file the upstream fix changes for 44 % of the instances, one of the six for 58 %.)"""
    names = code_names(issue)
    if not names:
        return []
    strict = set(strict_names(issue))
    words = {word for word in tokens(issue) if word not in STOP_WORDS}
    weight = {name: (3 if name in strict else 1) * len(name) * (1 + min(len(re.findall(r"\b" + re.escape(name) + r"\b", issue)), 5)) for name in names}
    pattern = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(" + "|".join(re.escape(name) for name in names) + r")\b")
    hits: list[tuple[int, str, int, str, str]] = []
    for rel, text in sources:
        if rel.startswith(NOT_SOURCE_PREFIXES) or "/tests/" in f"/{rel}":
            continue
        where = 2 * path_score(rel, words)
        for number, line in enumerate(text.splitlines(), 1):
            match = pattern.match(line)
            if match:
                hits.append((-(weight[match.group(1)] + where), rel, number, match.group(1), line.strip()))
    found: list[str] = []
    per_name: dict[str, int] = {}
    for _, rel, number, name, line in sorted(hits):
        if per_name.get(name, 0) >= 3:
            continue
        per_name[name] = per_name.get(name, 0) + 1
        found.append(f"{rel}:{number}: {line[: max(40, LINE_WIDTH - len(rel) - 10)]}")
        if len(found) >= most:
            break
    return found


def source_files(repo: Path, test_dirs: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Path and text of the repository's Python files outside the test folders, bounded in count and time."""
    started = time.perf_counter()
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(name for name in dirnames if name not in ARTIFACT_PARTS)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = Path(dirpath) / filename
            rel = path.relative_to(repo).as_posix()
            if not is_protected(rel, test_dirs):
                continue  # a test file
            scanned += 1
            if scanned > MAX_SCAN_FILES or time.perf_counter() - started > SCAN_SECONDS:
                return
            try:
                yield rel, path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue


def definitions(repo: Path, test_dirs: tuple[str, ...], issue: str, *, most: int = MAX_DEFINITIONS) -> list[str]:
    """Where the source (outside the test folders) defines the names the report mentions (see definitions_from)."""
    return definitions_from(source_files(repo, test_dirs), issue, most=most)


def trimmed_issue(text: str) -> str:
    text = text.strip()
    if len(text) <= ISSUE_LIMIT:
        return text
    return text[:ISSUE_LIMIT].rstrip() + f"\n\n[... cut here: {len(text) - ISSUE_LIMIT} more characters are in issue.md]"


def run_hint(instance: Instance) -> str:
    where = ", ".join(instance.test_dirs)
    if instance.framework == "django":
        return (
            "Tests run through Django's tests/runtests.py with --settings=test_sqlite. Name them as files or "
            "methods relative to the repository root: tests/<app>/test_x.py or "
            "tests/<app>/test_x.py::TestClass::test_name. New tests are methods of a django.test "
            f"SimpleTestCase/TestCase class in a test*.py file of an existing app folder under {where}."
        )
    return (
        "Tests run with pytest. Name them as files or node ids relative to the repository root: "
        f"{instance.test_dirs[0]}/test_x.py or {instance.test_dirs[0]}/test_x.py::TestClass::test_name. "
        f"New tests go in a test*.py file under {where}."
    )


def defined_name(definition: str) -> str:
    """The name a ``path:line: def name(...)`` or ``class name`` definition line defines, or ''."""
    match = re.search(r"\b(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", definition.split(": ", 1)[-1])
    return match.group(1) if match else ""


def search_glob(instance: Instance, folder: str) -> str:
    """A glob over the Python files of a test folder (a test folder may be one file, such as test_requests.py)."""
    if folder.endswith(".py"):
        return folder
    return f"{folder}/*.py" if folder else "*.py"


def block_end(text: str, line: int) -> int:
    """The last line of the def or class that starts at ``line`` (1-based): before the next line, not blank
    nor a comment, indented no deeper than it."""
    lines = text.splitlines()
    if not 1 <= line <= len(lines):
        return line
    indent = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    last = line
    for number in range(line + 1, len(lines) + 1):
        current = lines[number - 1]
        stripped = current.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(current) - len(current.lstrip()) <= indent and not stripped.startswith((")", "]", "}")):
            break
        last = number
    return last


def source_window(repo: Path | None, path: str, line: int) -> tuple[int, int]:
    """Where to read the definition at ``path:line``: from a few lines above it to its end, at most
    MAX_SOURCE_LINES lines (SOURCE_LINES when the file cannot be read)."""
    start = max(1, line - 5)
    try:
        text = (repo / path).read_text(encoding="utf-8") if repo is not None else None
    except (OSError, UnicodeDecodeError):
        text = None
    if text is None:
        return start, SOURCE_LINES
    return start, max(40, min(MAX_SOURCE_LINES, block_end(text, line) - start + 2))


# A Python file the report names, with the line when it gives one: `File "/x/y/options.py", line 1634`,
# `admin/options.py line 1634`, `options.py:1634`.
NAMED_FILE = re.compile(r"([A-Za-z0-9_./\\-]*[A-Za-z0-9_]\.py)\b(?:\"?,?\s*(?:line\s+|:)(\d+))?")


def named_places(issue: str, files: Iterable[str]) -> list[tuple[str, int]]:
    """The repository's source files the report names (by a path or its tail, as tracebacks do), each with the
    line it names (0 when none), the last named first: the deepest traceback frame is closest to the bug."""
    by_tail: dict[str, list[str]] = {}
    for path in files:
        parts = path.split("/")
        for start in range(len(parts)):
            by_tail.setdefault("/".join(parts[start:]), []).append(path)
    found: list[tuple[str, int]] = []
    for match in NAMED_FILE.finditer(issue):
        parts = [part for part in match.group(1).replace("\\", "/").split("/") if part not in ("", ".")]
        for start in range(len(parts)):  # the longest tail of the named path that is a repository path, unambiguous
            candidates = by_tail.get("/".join(parts[start:]), [])
            if len(candidates) == 1:
                place = (candidates[0], int(match.group(2) or 0))
                if place not in found:
                    found.append(place)
                break
            if len(candidates) > 1:
                break
    return list(reversed(found))


def lookup_plan(instance: Instance, definitions_found: list[str], related: list[str], issue: str, repo: Path | None = None, named: list[tuple[str, int]] | None = None) -> str:
    """The look-up reply start_instance proposes: four calls to make together (write_test refuses before
    them), with arguments taken from the definitions and related test modules it found (the first
    definition read whole when it fits in MAX_SOURCE_LINES lines)."""
    calls: list[str] = []
    place = next(((path, line) for path, line in named or [] if line), None) or next(iter(named or []), None)
    if place is not None and (place[1] or not definitions_found):
        # The report names the place (a traceback frame, a file and line): read there.
        path, line = place
        start = max(1, line - 25) if line else 1
        calls.append(f'read_file path="{path}" start_line={start} max_lines={SOURCE_LINES} (the place the report names)')
    elif definitions_found:
        path, line = definitions_found[0].split(":", 2)[:2]
        start, lines = source_window(repo, path, int(line))
        calls.append(f'read_file path="{path}" start_line={start} max_lines={lines} (the code the report is about)')
    else:
        calls.append(f"read_file of the source file the report is about (a .py file outside {', '.join(instance.test_dirs)}), max_lines {SOURCE_LINES}")
    name = next((found for found in (defined_name(item) for item in definitions_found) if found), "") or next(iter(code_names(issue)), "")
    # A test folder may be a single module (psf/requests: test_requests.py): then that module is the one.
    module = related[0] if related else next((test_dir for test_dir in instance.test_dirs if test_dir.endswith(".py")), "")
    folder = receipts.folder_of(module) if module else instance.test_dirs[0]
    target = next((test_dir for test_dir in instance.test_dirs if module and (module == test_dir or module.startswith(test_dir.rstrip("/") + "/"))), instance.test_dirs[0])
    pattern = f"\\b{name}\\b" if name else "a name the report mentions"
    calls.append(f'search pattern="{pattern}" glob="{search_glob(instance, target)}" max_hits=10 (how existing tests use it)')
    if module:
        calls.append(f'read_file path="{module}" start_line=1 max_lines={MODULE_LINES} (the test module to add your test to)')
        calls.append(f'list_files path="{folder}" max_entries=60 (that module\'s folder)')
    else:
        calls.append(f"read_file of the test module you will add your test to (start_line 1, max_lines {MODULE_LINES})")
        calls.append("list_files of that module's folder (max_entries 60)")
    return (
        "Next reply, four calls together (guessed from the names in the report: where it points elsewhere, at a file, "
        "a traceback, a class or a test module, use that instead): "
        + "; ".join(f"{index}. {call}" for index, call in enumerate(calls, 1))
        + ". Then write the test with write_test (run true) in the reply after."
    )


def start_output(instance: Instance, layout: Layout, *, complete: bool, python: str, issue: str, next_step: str = "") -> StartOutput:
    top_level: list[str] = []
    related: list[str] = []
    found: list[str] = []
    if complete:
        top_level = sorted(path.name + ("/" if path.is_dir() else "") for path in layout.repo.iterdir() if path.name not in ARTIFACT_PARTS)
        sources = list(source_files(layout.repo, instance.test_dirs))
        found = definitions_from(sources, issue)
        named = named_places(issue, [path for path, _ in sources])
        first_file = named[0][0] if named and named[0][1] else found[0].split(":", 1)[0] if found else ""
        related = related_tests(layout.repo, instance.test_dirs, issue, globs=instance.env.test_globs, definition_file=first_file)
        next_step = lookup_plan(instance, found, related, issue, layout.repo, named)
    return StartOutput(
        root=f"{TASK_DIR}/{instance.id}",
        instance=instance.id,
        repo=instance.repo,
        base_commit=instance.base_commit,
        framework=instance.framework,
        python=python,
        environment=instance.env.id,
        issue=trimmed_issue(issue) if issue else "",
        test_dirs=list(instance.test_dirs),
        run_hint=run_hint(instance),
        top_level=top_level[:MAX_TOP_LEVEL],
        definitions=found,
        related_tests=related,
        fit=instance.fit,
        fit_note=instance.fit_note,
        complete=complete,
        next=next_step,
    )


# ----- Set-up, in the background of this process -----


@dataclass
class Setup:
    instance: Instance
    layout: Layout
    token: str
    started: float
    done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None
    output: StartOutput | None = None
    timings: dict = field(default_factory=dict)
    calls: list[dict] = field(default_factory=list)  # this set-up's call log, as the process recorded it
    asked: set = field(default_factory=set)  # (tool, path) the last refused write_test asked for


SETUPS: dict[tuple[str, str], Setup] = {}
FIXES: dict[str, upstream.Fix] = {}  # each judged instance's upstream fix, in this process's memory only
LOCK = threading.Lock()


def workspace_key(workspace: Path) -> str:
    return str(workspace.resolve())


def clear_stale(layout: Layout) -> None:
    """A run starts clean: no judgement, copies or set-up record of an earlier run stay in the workspace."""
    for name in STALE:
        (layout.judge_dir / name).unlink(missing_ok=True)
    for folder in (layout.pristine, layout.reproduction, layout.judge_dir / "saved"):
        shutil.rmtree(folder, ignore_errors=True)
    layout.issue_file.unlink(missing_ok=True)


def source_stage(job: Setup) -> None:
    """The archive, its digests and the git baseline (the bug report comes from the bundle)."""
    instance, layout, timings = job.instance, job.layout, job.timings
    started = time.perf_counter()
    data = upstream.tarball(instance.tarball_url, timeout=90.0, max_bytes=MAX_ARCHIVE_BYTES)
    timings["download_s"] = round(time.perf_counter() - started, 1)
    started = time.perf_counter()
    extract(data, layout.repo)
    del data
    post_setup(layout.repo, instance.env.post_setup)
    _, tracked_sha, protected_sha = digests(layout.repo, instance.test_dirs)
    if tracked_sha != instance.tracked_list_sha256 or protected_sha != instance.protected_tree_sha256:
        raise RuntimeError("the archive GitHub served differs from the checkout this plugin validated")
    init_git(layout.repo)
    timings["extract_git_s"] = round(time.perf_counter() - started, 1)


def run_setup(job: Setup) -> None:
    instance, layout = job.instance, job.layout
    try:
        issue = catalog.issue_text(instance)  # the bundled bug report, checked before anything is fetched
        if layout.scratch.exists():
            shutil.rmtree(layout.scratch)
        layout.scratch.mkdir(parents=True)
        layout.root.mkdir(parents=True, exist_ok=True)
        clear_stale(layout)
        results: dict = {}
        errors: list[BaseException] = []

        def worker(name: str, function) -> None:
            try:
                results[name] = function()
            except BaseException as error:  # noqa: BLE001 - reported by the call that waits for set-up
                errors.append(error)

        threads = [
            threading.Thread(target=worker, args=("source", lambda: source_stage(job)), daemon=True),
            threading.Thread(target=worker, args=("python", lambda: build_venv(layout, instance, job.timings)), daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]
        started = time.perf_counter()
        finish_venv(layout, instance)
        job.timings["finish_s"] = round(time.perf_counter() - started, 1)
        layout.issue_file.write_text(issue.strip() + "\n", encoding="utf-8")
        output = start_output(instance, layout, complete=True, python=results["python"], issue=issue)
        layout.judge_dir.mkdir(parents=True, exist_ok=True)
        job.timings["setup_s"] = round(time.perf_counter() - job.started, 1)
        record = {
            "instance": instance.id,
            "setup_token": job.token,
            "python": results["python"],
            "platform": pythons.platform_key(),
            "timings": job.timings,
        }
        layout.ready.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        job.output = output
    except BaseException as error:  # noqa: BLE001
        job.error = error
    finally:
        job.done.set()


def start_instance(given: InstanceInput, workspace: Path) -> StartOutput:
    """Set the instance up for this run (see the module docstring); waits up to the call's budget."""
    called = time.perf_counter()
    instance = catalog.load(given.instance)
    layout = layout_of(workspace, instance.id)
    key = (workspace_key(workspace), instance.id)
    with LOCK:
        others = [other for other in SETUPS if other[0] == key[0] and other[1] != instance.id]
        if others:
            raise RuntimeError(f"this run already set up {others[0][1]}: a task works on one instance")
        job = SETUPS.get(key)
        if job is None or job.error is not None:
            tidy_scratch(layout.base)
            job = Setup(instance=instance, layout=layout, token=secrets.token_hex(16), started=time.perf_counter())
            # A new set-up starts a new call log under its own token, before anything else of this run is recorded.
            receipts.reset(layout.judge_dir, job.token, judge_key(instance.fix_sha256))
            SETUPS[key] = job
            threading.Thread(target=run_setup, args=(job,), daemon=True).start()
    job.done.wait(timeout=max(1.0, BUDGET - (time.perf_counter() - called)))
    if job.error is not None:
        reason = scrub(str(job.error), (str(layout.base), "<scratch>"))
        retry = " (a passing outage: call start_instance again to retry)" if reason.startswith("could not fetch") else ""
        raise RuntimeError(f"set-up failed: {reason}{retry}") from None
    if job.output is not None:
        log_call(job, "start_instance", {"complete": True})
        return job.output
    waited = round(time.perf_counter() - job.started)
    log_call(job, "start_instance", {"complete": False})
    return start_output(
        instance,
        layout,
        complete=False,
        python=instance.env.python,
        issue="",
        next_step=f"Set-up is still running ({waited} s so far): call start_instance again with the same instance to continue.",
    )


def log_call(job: Setup, tool: str, fields: dict) -> dict:
    """Record one call of this run in its call log (see plugin.receipts)."""
    return receipts.append(job.layout.judge_dir, job.calls, job.token, judge_key(job.instance.fix_sha256), tool, fields)


def repo_path(repo: Path, path: Path) -> str:
    """``path`` (inside the checkout) as a posix path relative to its root, '' for the root itself."""
    rel = path.relative_to(repo.resolve()).as_posix()
    return "" if rel == "." else rel


def current(workspace: Path) -> tuple[Instance, Layout, Setup]:
    """The one instance set up in this run, where its files are, and its set-up."""
    with LOCK:
        jobs = [job for (where, _), job in SETUPS.items() if where == workspace_key(workspace)]
    if not jobs:
        raise RuntimeError("no instance is set up in this run: call start_instance first (set-up is per run)")
    job = jobs[0]
    if not job.done.is_set():
        raise RuntimeError("set-up is still running: call start_instance again to wait for it")
    if job.error is not None or job.output is None:
        raise RuntimeError("set-up failed: call start_instance again")
    return job.instance, job.layout, job


def fix_of(instance: Instance, *, deadline: float | None = None) -> upstream.Fix:
    """The upstream fix the judge applies: fetched on first use (the dataset server, else the pull
    request's diff where the build proved it equal) before ``deadline``, checked against its digest,
    and kept in this process's memory only, never in the workspace."""
    found = FIXES.get(instance.id)
    if found is None:
        found = upstream.fix(
            instance.id,
            row=instance.row,
            fix_sha256=instance.fix_sha256,
            repo=instance.repo,
            number=instance.pull_number,
            files=instance.fix_files,
            fallback=instance.fix_fallback,
            deadline=deadline,
        )
        FIXES[instance.id] = found
    return found


# ----- The reference -----


def judge_key(fix_sha256: str) -> str:
    """What signs a judgement: derived from the fix's digest. Tamper evidence, not a secret: the fix is public."""
    return hashlib.sha256(KEY_SALT + fix_sha256.encode("ascii")).hexdigest()


def pin_instance(given: InstanceInput, workspace: Path) -> PinOutput:
    """Pin what the verifier holds the judgement to: the catalog's digests of the instance (set-up
    refuses a bundled bug report, and the judge a fetched fix, unless they match), where the fix may
    come from, the judge's key, the limits, and the digest of any judgement the workspace already held."""
    instance = catalog.load(given.instance)
    prior = workspace / TASK_DIR / instance.id / JUDGE_DIR / JUDGEMENT
    return PinOutput(
        instance=instance.id,
        repo=instance.repo,
        base_commit=instance.base_commit,
        dataset_revision=catalog.catalog()["dataset"].get("revision", ""),
        issue_sha256=instance.issue_sha256,
        fix_sha256=instance.fix_sha256,
        fix_sources=instance.fix_sources,
        judge_key=judge_key(instance.fix_sha256),
        tracked_list_sha256=instance.tracked_list_sha256,
        protected_tree_sha256=instance.protected_tree_sha256,
        test_dirs=list(instance.test_dirs),
        fix_files=list(instance.fix_files),
        max_new_tests=instance.max_new_tests,
        max_added_lines=instance.max_added_lines,
        max_changed_files=instance.max_changed_files,
        python=instance.env.python,
        environment=instance.env.id,
        fit=instance.fit,
        prior_judgement_sha256=sha256_file(prior) if prior.is_file() else "",
    )
