"""Setting an instance up and pinning it: the tarball of the buggy commit from GitHub, a git
baseline of it, a virtual environment on this plugin's own Python with the pinned requirements,
and the files the judge and the verifier read. ``pin_instance`` is the task's reference tool:
it downloads the same archive into its scratch workspace and hashes what must never change."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

from slimconfig import build_output, plain_output

from contract import InstanceInput, PinOutput, StartOutput
from plugin import instances
from plugin.common import (
    ARTIFACT_PARTS,
    JUDGE_DIR,
    PROTECTED_BASENAMES,
    RUNNERS_DIR,
    TASK_DIR,
    TEST_FILE_NAME,
    clean_env,
    has_artifact_part,
    is_protected,
    python_version,
    run,
    scrub,
    sha256_bytes,
    site_packages,
    tree_hash,
    uv_pip_install,
    uv_venv,
    venv_python,
)

MAX_ARCHIVE_BYTES = 64 << 20
ISSUE_LIMIT = 6000
MAX_TOP_LEVEL = 30
MAX_RELATED = 10
# One call's budget, inside the hosted limit per tool call; set-up resumes on the next call past it.
BUDGET = 140.0
PROGRESS = "progress.json"
ARCHIVE = "archive.tar.gz"
# The set-up stages, in order, with the seconds a stage needs before this call starts it.
STAGES = (("download", 30.0), ("extract", 20.0), ("git", 15.0), ("venv", 10.0), ("install", 45.0), ("finish", 15.0))
USER_AGENT = "nanoagent-issue-repro/0.1 (+https://mochi-lab.org)"
TRACKED = "tracked.txt"
READY = "ready.json"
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


# ----- The archive -----


def download(url: str, *, timeout: float = 90.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/x-gzip"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_ARCHIVE_BYTES + 1)
    except OSError as error:
        raise RuntimeError(f"could not download the repository archive: {error}") from None
    if len(data) > MAX_ARCHIVE_BYTES:
        raise RuntimeError("the repository archive is larger than this plugin accepts")
    return data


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


def git_env(root: Path) -> dict[str, str]:
    return {**clean_env(root / ".home"), **GIT_ENV}


def git(repo: Path, *args: str, timeout: float = 120, tail: int | None = 40) -> str:
    result = run(["git", *args], cwd=repo, env=git_env(repo.parent), timeout=timeout, tail=tail)
    if result.exit_code:
        raise RuntimeError(f"git {args[0]} failed: {scrub(result.output, (str(repo), 'repo'))}")
    return result.output


def git_bytes(repo: Path, *args: str, timeout: float = 60) -> bytes | None:
    """``git <args>``'s exact stdout, or None when it fails (a path not in HEAD, say)."""
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), env=git_env(repo.parent), capture_output=True, timeout=timeout, check=False
    )
    return completed.stdout if completed.returncode == 0 else None


def init_git(repo: Path) -> None:
    """Commit the checkout as is: every file forced in, no line-ending or attribute conversion."""
    git(repo, "init", "-q")
    info = repo / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("* -text -eol -filter\n", encoding="utf-8")
    for key, value in (("core.autocrlf", "false"), ("core.safecrlf", "false"), ("core.quotepath", "false"), ("core.precomposeunicode", "true")):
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


def pristine_bytes(repo: Path, path: str) -> bytes | None:
    """The file as committed, or None when the commit has no such file."""
    return git_bytes(repo, "show", f"HEAD:{path}")


# ----- The virtual environment -----


def create_venv(root: Path) -> Path:
    """``root/.venv`` on this plugin's Python, empty."""
    venv = root / ".venv"
    if venv.exists():
        shutil.rmtree(venv)
    uv_venv(venv, env=clean_env(root / ".home", network=True))
    return venv


def install_pins(root: Path, instance: instances.Instance) -> None:
    pins = [line for line in instance.requirements.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    if pins:
        uv_pip_install(root / ".venv", instance.requirements, env=clean_env(root / ".home", network=True))


def finish_venv(root: Path, instance: instances.Instance) -> None:
    """The repository's source folders on the environment's path, the runners inside it, and a check that it imports."""
    repo = root / "repo"
    venv = root / ".venv"
    env = clean_env(root / ".home", path_dirs=[venv / "bin"])
    site = site_packages(venv, env=env)
    entries = "".join(f"{(repo / entry).resolve()}\n" for entry in instance.path_entries)
    (site / "nanoagent_instance.pth").write_text(entries, encoding="utf-8")
    for runner in ("nanoagent_pytest_json.py", "nanoagent_django_runner.py"):
        shutil.copyfile(RUNNERS_DIR / runner, venv / runner)
    check = run([venv_python(venv), "-c", f"import {instance.import_check}"], cwd=repo, env=env, timeout=60)
    if check.exit_code:
        raise RuntimeError(f"the repository does not import once set up: {scrub(check.output, (str(repo), 'repo'))}")


def setup_venv(root: Path, instance: instances.Instance) -> Path:
    """Every environment stage at once (the build script and the tests)."""
    venv = create_venv(root)
    install_pins(root, instance)
    finish_venv(root, instance)
    return venv


# ----- The tools -----


def trimmed_issue(text: str) -> str:
    text = text.strip()
    if len(text) <= ISSUE_LIMIT:
        return text
    return text[:ISSUE_LIMIT].rstrip() + f"\n\n[... cut here: {len(text) - ISSUE_LIMIT} more characters of the report are not shown]"


def run_hint(instance: instances.Instance) -> str:
    where = ", ".join(instance.test_dirs)
    if instance.framework == "django":
        return (
            "Tests run through Django's tests/runtests.py with --settings=test_sqlite. Name them as files or "
            "methods relative to the repository root: tests/<app>/test_x.py or "
            "tests/<app>/test_x.py::TestClass::test_name. New tests must be methods of a django.test "
            f"SimpleTestCase/TestCase class in a test*.py file of an existing app folder under {where}."
        )
    return (
        "Tests run with pytest. Name them as files or node ids relative to the repository root: "
        f"{instance.test_dirs[0]}/test_x.py or {instance.test_dirs[0]}/test_x.py::TestClass::test_name. "
        f"New tests go in a test*.py file under {where}."
    )


def pin_instance(given: InstanceInput, workspace: Path) -> PinOutput:
    """Download the buggy commit into this scratch workspace and hash what the agent may never change."""
    instance = instances.load(given.instance.value)
    scratch = workspace / f"pin-{instance.id}"
    if scratch.exists():
        shutil.rmtree(scratch)
    try:
        extract(download(instance.tarball_url), scratch)
        post_setup(scratch, instance.post_setup)
        _, tracked_sha, protected_sha = digests(scratch, instance.test_dirs)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    recorded = instance.data
    if tracked_sha != recorded["tracked_list_sha256"] or protected_sha != recorded["protected_tree_sha256"]:
        raise RuntimeError("the archive GitHub served differs from the instance this plugin was built with")
    return PinOutput(
        instance=instance.id,
        repo=instance.repo,
        base_commit=instance.base_commit,
        gold_sha256=instance.gold_sha256,
        judge_key=instance.judge_key,
        tracked_list_sha256=tracked_sha,
        protected_tree_sha256=protected_sha,
        test_dirs=list(instance.test_dirs),
        max_new_tests=instance.max_new_tests,
        max_added_lines=instance.max_added_lines,
    )


def task_root(workspace: Path, instance_id: str) -> Path:
    return workspace / TASK_DIR / instance_id


WORD = re.compile(r"[A-Za-z][A-Za-z0-9]+")


def tokens(text: str) -> set[str]:
    """The words of ``text`` in lower case, camelCase and snake_case split, 3 letters or more."""
    found: set[str] = set()
    for word in WORD.findall(text.replace("_", " ")):
        for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", word):
            if len(part) >= 3:
                found.add(part.lower())
    return found


def related_tests(repo: Path, test_dirs: tuple[str, ...], issue: str, *, most: int = MAX_RELATED) -> list[str]:
    """Existing test modules whose path words match words of the report: cheap name matching, no contents."""
    words = {word for word in tokens(issue) if word not in STOP_WORDS}
    scored: list[tuple[int, int, str]] = []
    for folder in test_dirs:
        base = repo / folder
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(name for name in dirnames if name not in ARTIFACT_PARTS)
            for name in filenames:
                if not TEST_FILE_NAME.fullmatch(name) or name in PROTECTED_BASENAMES:
                    continue
                path = (Path(dirpath) / name).relative_to(repo).as_posix()
                parts = tokens(path.removesuffix(".py").replace("/", " ")) - {"test", "tests", "testing"}
                # Longer matching words weigh more: "blueprints" says more than "cli".
                score = sum(len(word) for word in words if any(word == part or (len(word) >= 4 and (word in part or part in word)) for part in parts))
                if score:
                    scored.append((-score, len(path), path))
    return [path for _, _, path in sorted(scored)[:most]]


STOP_WORDS = frozenset(
    ["the", "and", "for", "with", "that", "this", "from", "into", "when", "then", "than", "are", "was", "were", "not", "but", "can", "could", "should", "would", "also", "have", "has", "had", "does", "did", "which", "while", "where", "what", "who", "how", "why", "any", "all", "some", "each", "other", "such", "only", "more", "most", "very", "just", "like", "get", "got", "set", "use", "used", "using", "python", "error", "exception", "issue", "bug", "fix", "fixed", "problem", "expected", "actual", "behaviour", "behavior", "version", "versions", "code", "file", "files", "line", "lines", "test", "tests", "testing", "describe", "reproduce", "reproduces", "example", "output", "input", "result", "results", "value", "values", "return", "returns", "returned", "raise", "raises", "raised", "call", "calls", "called", "run", "runs", "running", "import", "imports"]
)


def load_progress(root: Path) -> dict:
    path = root / PROGRESS
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) and isinstance(data.get("done"), list) else {"done": []}


def save_progress(root: Path, progress: dict) -> None:
    (root / PROGRESS).write_text(json.dumps(progress), encoding="utf-8")


def start_stage(stage: str, root: Path, instance: instances.Instance, remaining: float) -> None:
    repo = root / "repo"
    if stage == "download":
        (root / ARCHIVE).write_bytes(download(instance.tarball_url, timeout=max(20.0, min(90.0, remaining - 5))))
    elif stage == "extract":
        if repo.exists():
            shutil.rmtree(repo)
        extract((root / ARCHIVE).read_bytes(), repo)
        post_setup(repo, instance.post_setup)
        files, tracked_sha, _ = digests(repo, instance.test_dirs)
        if tracked_sha != instance.data["tracked_list_sha256"]:
            raise RuntimeError("the archive GitHub served differs from the instance this plugin was built with")
        judge_dir = root / JUDGE_DIR
        judge_dir.mkdir(exist_ok=True)
        (judge_dir / TRACKED).write_text(tracked_text(files), encoding="utf-8")
    elif stage == "git":
        if (repo / ".git").exists():
            shutil.rmtree(repo / ".git")
        init_git(repo)
    elif stage == "venv":
        create_venv(root)
    elif stage == "install":
        install_pins(root, instance)
    elif stage == "finish":
        finish_venv(root, instance)
        (root / "issue.md").write_text(instance.issue, encoding="utf-8")
        (root / ARCHIVE).unlink(missing_ok=True)


def start_output(instance: instances.Instance, root: Path, *, complete: bool, done: int) -> StartOutput:
    repo = root / "repo"
    top_level: list[str] = []
    related: list[str] = []
    if complete:
        top_level = sorted(path.name + ("/" if path.is_dir() else "") for path in repo.iterdir() if path.name not in ARTIFACT_PARTS)
        related = related_tests(repo, instance.test_dirs, instance.issue)
    return StartOutput(
        root=f"{TASK_DIR}/{instance.id}",
        repo=instance.repo,
        base_commit=instance.base_commit,
        framework=instance.framework,
        python=python_version(),
        issue=trimmed_issue(instance.issue),
        test_dirs=list(instance.test_dirs),
        run_hint=run_hint(instance),
        top_level=top_level[:MAX_TOP_LEVEL],
        related_tests=related,
        complete=complete,
        next="" if complete else f"Set-up is not finished ({done} of {len(STAGES)} stages done): call start_instance again with the same instance to continue.",
    )


def start_instance(given: InstanceInput, workspace: Path) -> StartOutput:
    """Set the instance up at ``issue-repro/<instance>/`` in stages, each recorded in ``progress.json``:
    a call that runs out of its budget answers ``complete: false`` and the next call carries on; once
    ``ready.json`` is written every call returns the same answer."""
    instance = instances.load(given.instance.value)
    root = task_root(workspace, instance.id)
    ready = root / READY
    if ready.is_file():
        saved = json.loads(ready.read_text(encoding="utf-8"))
        if saved.get("instance") == instance.id and (root / "repo" / ".git").is_dir() and venv_python(root / ".venv").is_file():
            return build_output(saved["output"], StartOutput)
    if root.exists() and not (root / PROGRESS).is_file():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    progress = load_progress(root)
    started = time.perf_counter()
    first = True
    for stage, needed in STAGES:
        if stage in progress["done"]:
            continue
        remaining = BUDGET - (time.perf_counter() - started)
        if not first and remaining < needed:
            save_progress(root, progress)
            return start_output(instance, root, complete=False, done=len(progress["done"]))
        first = False
        try:
            start_stage(stage, root, instance, remaining)
        except BaseException:
            save_progress(root, progress)
            raise
        progress["done"].append(stage)
        save_progress(root, progress)
    output = start_output(instance, root, complete=True, done=len(STAGES))
    ready.write_text(
        json.dumps({"instance": instance.id, "seconds": round(time.perf_counter() - started, 1), "output": plain_output(output)}, indent=1),
        encoding="utf-8",
    )
    (root / PROGRESS).unlink(missing_ok=True)
    return output


def current(workspace: Path) -> tuple[instances.Instance, Path]:
    """The one instance set up in this workspace, and its task folder."""
    base = workspace / TASK_DIR
    roots = sorted(path for path in base.iterdir() if (path / READY).is_file()) if base.is_dir() else []
    if not roots:
        raise RuntimeError("no instance is set up: call start_instance first")
    if len(roots) > 1:
        raise RuntimeError("several instances are set up in this workspace; a task works on one")
    return instances.load(roots[0].name), roots[0]
