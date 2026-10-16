"""Setting an instance up and pinning it: the tarball of the buggy commit from GitHub, a git
baseline of it, a virtual environment on this plugin's own Python with the pinned requirements,
and the files the judge and the verifier read. ``pin_instance`` is the task's reference tool:
it downloads the same archive into its scratch workspace and hashes what must never change.

The workspace holds only the repository (``issue-repro/<instance>/repo/``) and the judge's folder
(``.judge/``): the host copies a workspace into every later run and refuses large files, so the
environment, the downloaded archive, the subprocess home and the run records live in a scratch
folder under the system's temp directory, named after the workspace, and are rebuilt whenever a
later process finds them missing. No file over :data:`MAX_WORKSPACE_FILE` is ever written into
the workspace."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass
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
    sha256_file,
    site_packages,
    tree_hash,
    uv_pip_install,
    uv_venv,
    venv_python,
)

MAX_ARCHIVE_BYTES = 64 << 20
MAX_WORKSPACE_FILE = 8 << 20  # the host refuses larger files when it copies a workspace
ISSUE_LIMIT = 6000
MAX_TOP_LEVEL = 30
MAX_RELATED = 10
# One call's budget, inside the hosted limit per tool call; set-up resumes on the next call past it.
BUDGET = 140.0
USER_AGENT = "nanoagent-issue-repro/0.1 (+https://mochi-lab.org)"
TRACKED = "tracked.txt"
READY = "ready.json"
SETUP_PROGRESS = "setup-progress.json"
ISSUE_FILE = "issue.md"
VENV_MARKER = "nanoagent-venv.json"
SCRATCH_PREFIX = "nanoagent-issue-repro-"
SCRATCH_MAX_AGE = 24 * 3600  # another workspace's scratch folder older than this is removed
SCRATCH_BASE: Path | None = None  # set by tests to keep scratch folders under their temp path
# The set-up stages, in order, with the seconds a stage needs before this call starts it.
STAGES = (("download", 30.0), ("extract", 20.0), ("git", 15.0), ("venv", 10.0), ("install", 45.0), ("finish", 15.0))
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
    return Path(tempfile.gettempdir()) / f"{SCRATCH_PREFIX}{digest}"


@dataclass(frozen=True)
class Layout:
    """Every path of one instance in one workspace: the checkout and the judge's folder inside the
    workspace, everything else in the scratch folder."""

    workspace: Path
    instance_id: str

    @property
    def root(self) -> Path:
        return self.workspace / TASK_DIR / self.instance_id

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def judge_dir(self) -> Path:
        return self.root / JUDGE_DIR

    @property
    def ready(self) -> Path:
        return self.judge_dir / READY

    @property
    def scratch(self) -> Path:
        return scratch_base(self.workspace) / self.instance_id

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
    def archive(self) -> Path:
        return self.scratch / "archive.tar.gz"


def layout_of(workspace: Path, instance_id: str) -> Layout:
    return Layout(workspace=workspace, instance_id=instance_id)


def check_workspace_sizes(folder: Path) -> None:
    """Fail if any file under ``folder`` is over what the host accepts in a workspace."""
    for dirpath, _, filenames in os.walk(folder):
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_file() and not path.is_symlink() and path.stat().st_size > MAX_WORKSPACE_FILE:
                shown = path.relative_to(folder).as_posix()
                raise RuntimeError(f"{shown} is {path.stat().st_size} bytes, over the {MAX_WORKSPACE_FILE >> 20} MB a workspace file may have")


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
                if member.isfile() and member.size > MAX_WORKSPACE_FILE:
                    raise RuntimeError(f"the archive holds a file over {MAX_WORKSPACE_FILE >> 20} MB: {member.name}")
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


def git_env(home: Path) -> dict[str, str]:
    return {**clean_env(home), **GIT_ENV}


def git(repo: Path, *args: str, timeout: float = 120, tail: int | None = 40) -> str:
    result = run(["git", *args], cwd=repo, env=git_env(git_home(repo)), timeout=timeout, tail=tail)
    if result.exit_code:
        raise RuntimeError(f"git {args[0]} failed: {scrub(result.output, (str(repo), 'repo'))}")
    return result.output


def git_bytes(repo: Path, *args: str, timeout: float = 60) -> bytes | None:
    """``git <args>``'s exact stdout, or None when it fails (a path not in HEAD, say)."""
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), env=git_env(git_home(repo)), capture_output=True, timeout=timeout, check=False
    )
    return completed.stdout if completed.returncode == 0 else None


def git_home(repo: Path) -> Path:
    """A home for git's subprocesses: the instance's scratch home when the checkout sits in a task folder."""
    root = repo.parent
    if root.parent.name == TASK_DIR:
        return layout_of(root.parent.parent, root.name).home
    return Path(tempfile.gettempdir()) / f"{SCRATCH_PREFIX}git-{hashlib.sha256(str(repo).encode()).hexdigest()[:16]}"


def init_git(repo: Path) -> None:
    """Commit the checkout as is: every file forced in, no line-ending or attribute conversion,
    and no automatic packing (a pack of a big checkout would be a large file in the workspace)."""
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


def pristine_bytes(repo: Path, path: str) -> bytes | None:
    """The file as committed, or None when the commit has no such file."""
    return git_bytes(repo, "show", f"HEAD:{path}")


# ----- The virtual environment, in the scratch folder -----


def requirements_sha256(instance: instances.Instance) -> str:
    return sha256_file(instance.requirements)


def create_venv(layout: Layout) -> None:
    if layout.venv.exists():
        shutil.rmtree(layout.venv)
    layout.scratch.mkdir(parents=True, exist_ok=True)
    uv_venv(layout.venv, env=clean_env(layout.home, network=True))


def install_pins(layout: Layout, instance: instances.Instance) -> None:
    pins = [line for line in instance.requirements.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    if pins:
        uv_pip_install(layout.venv, instance.requirements, env=clean_env(layout.home, network=True))


def finish_venv(layout: Layout, instance: instances.Instance) -> None:
    """The repository's source folders on the environment's path, the runners inside it, a check
    that it imports, and the marker that says which checkout it serves."""
    env = clean_env(layout.home, path_dirs=[layout.venv / "bin"])
    site = site_packages(layout.venv, env=env)
    entries = "".join(f"{(layout.repo / entry).resolve()}\n" for entry in instance.path_entries)
    (site / "nanoagent_instance.pth").write_text(entries, encoding="utf-8")
    for runner in ("nanoagent_pytest_json.py", "nanoagent_django_runner.py"):
        shutil.copyfile(RUNNERS_DIR / runner, layout.venv / runner)
    check = run([venv_python(layout.venv), "-c", f"import {instance.import_check}"], cwd=layout.repo, env=env, timeout=60)
    if check.exit_code:
        raise RuntimeError(f"the repository does not import once set up: {scrub(check.output, (str(layout.repo), 'repo'))}")
    marker = {"instance": instance.id, "requirements_sha256": requirements_sha256(instance), "repo": str(layout.repo.resolve())}
    (layout.venv / VENV_MARKER).write_text(json.dumps(marker), encoding="utf-8")


def setup_venv(layout: Layout, instance: instances.Instance) -> None:
    """Every environment stage at once (the build script, the tests, and a rebuild)."""
    create_venv(layout)
    install_pins(layout, instance)
    finish_venv(layout, instance)


def venv_ready(layout: Layout, instance: instances.Instance) -> bool:
    """Whether the scratch environment exists and serves this checkout with these pins."""
    marker = layout.venv / VENV_MARKER
    if not venv_python(layout.venv).is_file() or not marker.is_file():
        return False
    try:
        saved = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError:
        return False
    wanted = {"instance": instance.id, "requirements_sha256": requirements_sha256(instance), "repo": str(layout.repo.resolve())}
    return saved == wanted


def ensure_venv(layout: Layout, instance: instances.Instance) -> bool:
    """Rebuild the scratch environment when a later process finds it missing; True when it was rebuilt."""
    if venv_ready(layout, instance):
        return False
    setup_venv(layout, instance)
    return True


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


WORD = re.compile(r"[A-Za-z][A-Za-z0-9]+")
STOP_WORDS = frozenset(
    ["the", "and", "for", "with", "that", "this", "from", "into", "when", "then", "than", "are", "was", "were", "not", "but", "can", "could", "should", "would", "also", "have", "has", "had", "does", "did", "which", "while", "where", "what", "who", "how", "why", "any", "all", "some", "each", "other", "such", "only", "more", "most", "very", "just", "like", "get", "got", "set", "use", "used", "using", "python", "error", "exception", "issue", "bug", "fix", "fixed", "problem", "expected", "actual", "behaviour", "behavior", "version", "versions", "code", "file", "files", "line", "lines", "test", "tests", "testing", "describe", "reproduce", "reproduces", "example", "output", "input", "result", "results", "value", "values", "return", "returns", "returned", "raise", "raises", "raised", "call", "calls", "called", "run", "runs", "running", "import", "imports"]
)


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


def load_progress(layout: Layout) -> dict:
    path = layout.judge_dir / SETUP_PROGRESS
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) and isinstance(data.get("done"), list) else {"done": []}


def save_progress(layout: Layout, progress: dict) -> None:
    layout.judge_dir.mkdir(parents=True, exist_ok=True)
    (layout.judge_dir / SETUP_PROGRESS).write_text(json.dumps(progress), encoding="utf-8")


def start_stage(stage: str, layout: Layout, instance: instances.Instance, remaining: float) -> None:
    repo = layout.repo
    if stage == "download":
        layout.scratch.mkdir(parents=True, exist_ok=True)
        layout.archive.write_bytes(download(instance.tarball_url, timeout=max(20.0, min(90.0, remaining - 5))))
    elif stage == "extract":
        if repo.exists():
            shutil.rmtree(repo)
        extract(layout.archive.read_bytes(), repo)
        post_setup(repo, instance.post_setup)
        files, tracked_sha, _ = digests(repo, instance.test_dirs)
        if tracked_sha != instance.data["tracked_list_sha256"]:
            raise RuntimeError("the archive GitHub served differs from the instance this plugin was built with")
        check_workspace_sizes(repo)
        layout.judge_dir.mkdir(parents=True, exist_ok=True)
        (layout.judge_dir / TRACKED).write_text(tracked_text(files), encoding="utf-8")
    elif stage == "git":
        if (repo / ".git").exists():
            shutil.rmtree(repo / ".git")
        init_git(repo)
        check_workspace_sizes(repo / ".git")
    elif stage == "venv":
        create_venv(layout)
    elif stage == "install":
        install_pins(layout, instance)
    elif stage == "finish":
        finish_venv(layout, instance)
        (layout.judge_dir / ISSUE_FILE).write_text(instance.issue, encoding="utf-8")
        layout.archive.unlink(missing_ok=True)
        check_workspace_sizes(layout.root)


def start_output(instance: instances.Instance, layout: Layout, *, complete: bool, done: int) -> StartOutput:
    top_level: list[str] = []
    related: list[str] = []
    if complete:
        top_level = sorted(path.name + ("/" if path.is_dir() else "") for path in layout.repo.iterdir() if path.name not in ARTIFACT_PARTS)
        related = related_tests(layout.repo, instance.test_dirs, instance.issue)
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
    """Set the instance up at ``issue-repro/<instance>/`` in stages, each recorded in
    ``.judge/setup-progress.json``: a call that runs out of its budget answers ``complete: false``
    and the next call carries on; once ``.judge/ready.json`` is written every call returns the same
    answer, rebuilding the scratch environment first when a later process finds it missing."""
    instance = instances.load(given.instance.value)
    layout = layout_of(workspace, instance.id)
    tidy_scratch(scratch_base(workspace))
    if layout.ready.is_file():
        saved = json.loads(layout.ready.read_text(encoding="utf-8"))
        if saved.get("instance") == instance.id and (layout.repo / ".git").is_dir():
            ensure_venv(layout, instance)
            return build_output(saved["output"], StartOutput)
    if layout.root.exists() and not (layout.judge_dir / SETUP_PROGRESS).is_file():
        shutil.rmtree(layout.root)
    layout.root.mkdir(parents=True, exist_ok=True)
    progress = load_progress(layout)
    started = time.perf_counter()
    first = True
    for stage, needed in STAGES:
        if stage in progress["done"]:
            continue
        remaining = BUDGET - (time.perf_counter() - started)
        if not first and remaining < needed:
            save_progress(layout, progress)
            return start_output(instance, layout, complete=False, done=len(progress["done"]))
        first = False
        try:
            start_stage(stage, layout, instance, remaining)
        except BaseException:
            save_progress(layout, progress)
            raise
        progress["done"].append(stage)
        save_progress(layout, progress)
    output = start_output(instance, layout, complete=True, done=len(STAGES))
    layout.ready.write_text(
        json.dumps({"instance": instance.id, "seconds": round(time.perf_counter() - started, 1), "output": plain_output(output)}, indent=1),
        encoding="utf-8",
    )
    (layout.judge_dir / SETUP_PROGRESS).unlink(missing_ok=True)
    return output


def current(workspace: Path) -> tuple[instances.Instance, Layout]:
    """The one instance set up in this workspace, and where its files are."""
    base = workspace / TASK_DIR
    roots = sorted(path for path in base.iterdir() if (path / JUDGE_DIR / READY).is_file()) if base.is_dir() else []
    if not roots:
        raise RuntimeError("no instance is set up: call start_instance first")
    if len(roots) > 1:
        raise RuntimeError("several instances are set up in this workspace; a task works on one")
    return instances.load(roots[0].name), layout_of(workspace, roots[0].name)
