"""The judge: the trusted tool that records what the agent changed and how the changed tests behave
on the buggy checkout, on the fixed one and on a decoy, for the verifier to read. It works in stages
(collect, then the baseline, buggy, fixed and decoy runs), each recorded in ``.judge/progress.json``
so that a call that runs out of its budget answers ``complete: false`` and the next call carries on.
When done it writes ``.judge/judgement.json`` (signed with a key derived from the fix) and
``.judge/tests.diff``, and tells the agent only that it recorded, which files changed and how many
tests it judged: never an outcome from the fixed side."""

from __future__ import annotations

import ast
import hashlib
import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from contract import InstanceInput, JudgeOutput
from plugin import instances
from plugin.common import is_protected, scrub, sha256_file, tree_hash
from plugin.repo import (
    TRACKED,
    Layout,
    current,
    ensure_venv,
    git,
    git_bytes,
    git_env,
    git_home,
    git_status,
    pristine_bytes,
    protected_paths,
)
from plugin.testing import Outcomes, run_suite

BUDGET = 140.0  # one call's budget: the whole judge fits one tool call unless the runs are slow
FILE_RUN_CAP = 60.0  # a run of whole test files (baseline, buggy)
TEST_RUN_CAP = 45.0  # a run of the new tests alone (fixed, decoy)
MARGIN = 12.0  # seconds a stage needs beyond its run cap
DECOY = "\n# nanoagent decoy: a comment-only change to this file\n"
JUDGEMENT = "judgement.json"
PROGRESS = "progress.json"
SAVED = "saved"
DIFF = "tests.diff"
MAX_DIFF_BYTES = 200_000
RUNS = ("baseline", "buggy", "fixed", "decoy")


@dataclass
class Changed:
    path: str
    tracked: bool
    exists: bool
    sha256: str
    added_lines: int


# ----- Collecting what changed -----


def test_ids(path: str, source: str) -> set[str]:
    """Every ``test*`` function and method in ``source`` as ``path::Class::name`` node ids."""
    tree = ast.parse(source)
    found: set[str] = set()

    def visit(body: list[ast.stmt], prefix: list[str]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found.add("::".join([path, *prefix, node.name]))
            elif isinstance(node, ast.ClassDef):
                visit(node.body, [*prefix, node.name])

    visit(tree.body, [])
    return found


def header(node: ast.ClassDef) -> str:
    """A class's dump without its body: its name, bases, keywords and decorators."""
    return ast.dump(ast.ClassDef(name=node.name, bases=node.bases, keywords=node.keywords, body=[], decorator_list=node.decorator_list, type_params=node.type_params))


def preserved(old: list[ast.stmt], new: list[ast.stmt]) -> bool:
    """Whether every statement of ``old`` appears unchanged and in order in ``new``: a module or
    class may only gain statements. A class keeps its header and, recursively, its body."""
    position = 0
    for node in old:
        wanted = ast.dump(node)
        while position < len(new):
            candidate = new[position]
            position += 1
            if isinstance(node, ast.ClassDef) and isinstance(candidate, ast.ClassDef) and candidate.name == node.name:
                if header(candidate) == header(node) and preserved(node.body, candidate.body):
                    break
            elif ast.dump(candidate) == wanted:
                break
        else:
            return False
    return True


def count_added(repo: Path, item_path: str, tracked: bool, exists: bool) -> int:
    if not exists:
        return 0
    if not tracked:
        return len((repo / item_path).read_bytes().splitlines())
    raw = git_bytes(repo, "diff", "--numstat", "HEAD", "--", item_path)
    first = (raw or b"").decode("utf-8", errors="replace").split("\t")[0].strip()
    return int(first) if first.isdigit() else 0


def collect(instance: instances.Instance, layout: Layout) -> dict:
    """The collect stage: what changed, the new tests, and the hashes everything else is held to."""
    repo = layout.repo
    tracked_file = layout.judge_dir / TRACKED
    tracked_list = tracked_file.read_text(encoding="utf-8").splitlines() if tracked_file.is_file() else []
    protected = protected_paths(tracked_list, instance.test_dirs)
    changed: list[Changed] = []
    non_test: list[str] = []
    for code, path in git_status(repo):
        if is_protected(path, instance.test_dirs):
            non_test.append(path)
            continue
        tracked = code != "??"
        exists = (repo / path).is_file()
        changed.append(
            Changed(
                path=path,
                tracked=tracked,
                exists=exists,
                sha256=sha256_file(repo / path) if exists else "",
                added_lines=count_added(repo, path, tracked, exists),
            )
        )
    non_test.sort()
    changed.sort(key=lambda item: item.path)
    new_tests: set[str] = set()
    syntax_errors: list[str] = []
    modified_existing: list[str] = []
    for item in changed:
        if not item.exists:
            continue
        source = (repo / item.path).read_bytes().decode("utf-8", errors="replace")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            syntax_errors.append(item.path)
            continue
        now = test_ids(item.path, source)
        before: set[str] = set()
        if item.tracked:
            old = pristine_bytes(repo, item.path)
            old_source = old.decode("utf-8", errors="replace") if old is not None else ""
            try:
                old_tree = ast.parse(old_source)
            except SyntaxError:
                old_tree = None
            if old_tree is not None:
                before = test_ids(item.path, old_source)
                if not preserved(old_tree.body, tree.body):
                    modified_existing.append(item.path)
        new_tests |= now - before
    fingerprint = hashlib.sha256(
        json.dumps([[item.path, item.sha256, item.exists] for item in changed] + [non_test], sort_keys=True).encode()
    ).hexdigest()
    return {
        "changed": [asdict(item) for item in changed],
        "non_test": non_test,
        "new_tests": sorted(new_tests),
        "syntax_errors": syntax_errors,
        "modified_existing": modified_existing,
        "protected": protected,
        "tracked_sha": sha256_file(tracked_file) if tracked_file.is_file() else "",
        "expected_protected": tree_hash(repo, protected),
        "fingerprint": fingerprint,
    }


# ----- Patches, saving and restoring -----


def sign(record: dict, key: str) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{key}\n{canonical}".encode()).hexdigest()


def apply_patch(repo: Path, patch: bytes, *, reverse: bool = False) -> None:
    command = ["git", "apply", "--whitespace=nowarn", *(["-R"] if reverse else []), "-"]
    completed = subprocess.run(command, cwd=str(repo), env=git_env(git_home(repo)), input=patch, capture_output=True, timeout=60, check=False)
    if completed.returncode:
        text = (completed.stderr or completed.stdout).decode("utf-8", errors="replace")
        raise RuntimeError(f"the fix does not {'revert' if reverse else 'apply'} cleanly: {scrub(text, (str(repo), 'repo'))[:300]}")


def restore_protected(repo: Path, paths: list[str]) -> None:
    """Put the fix's files back as committed: a file the commit has is checked out, one it lacks is removed."""
    for path in paths:
        if pristine_bytes(repo, path) is not None:
            git(repo, "checkout", "HEAD", "--", path)
        else:
            (repo / path).unlink(missing_ok=True)


def save_tests(layout: Layout, changed: list[Changed]) -> dict[str, bytes | None]:
    """Copy the agent's tracked test files aside (on disk too, for a call cut short mid-stage)."""
    repo = layout.repo
    saved_dir = layout.judge_dir / SAVED
    if saved_dir.exists():
        shutil.rmtree(saved_dir)
    saved: dict[str, bytes | None] = {}
    listing = {}
    for item in changed:
        if not item.tracked:
            continue
        data = (repo / item.path).read_bytes() if item.exists else None
        saved[item.path] = data
        listing[item.path] = data is not None
        if data is not None:
            target = saved_dir / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    saved_dir.mkdir(parents=True, exist_ok=True)
    (saved_dir / "listing.json").write_text(json.dumps(listing), encoding="utf-8")
    return saved


def restore_tests(layout: Layout, saved: dict[str, bytes | None] | None = None) -> None:
    """Put the agent's test files back, from memory or from the copies on disk."""
    repo = layout.repo
    saved_dir = layout.judge_dir / SAVED
    if saved is None:
        listing_file = saved_dir / "listing.json"
        if not listing_file.is_file():
            return
        listing = json.loads(listing_file.read_text(encoding="utf-8"))
        saved = {path: (saved_dir / path).read_bytes() if present else None for path, present in listing.items()}
    for path, data in saved.items():
        file = repo / path
        if data is None:
            file.unlink(missing_ok=True)
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
    shutil.rmtree(saved_dir, ignore_errors=True)


def recover(layout: Layout, instance: instances.Instance, stage: str) -> None:
    """Undo what a call cut short in ``stage`` may have left in the tree."""
    if stage == "baseline":
        restore_tests(layout)
    elif stage in ("fixed", "decoy"):
        restore_protected(layout.repo, instance.gold_files)


def write_diff(repo: Path, changed: list[Changed], target: Path) -> None:
    parts: list[bytes] = []
    tracked = [item.path for item in changed if item.tracked]
    if tracked:
        parts.append(git_bytes(repo, "diff", "HEAD", "--", *tracked) or b"")
    for item in changed:
        if not item.tracked and item.exists:
            completed = subprocess.run(
                ["git", "diff", "--no-index", "--", "/dev/null", item.path],
                cwd=str(repo), env=git_env(git_home(repo)), capture_output=True, timeout=60, check=False,
            )  # fmt: skip
            parts.append(completed.stdout)
    text = b"".join(parts)[:MAX_DIFF_BYTES].decode("utf-8", errors="replace")
    target.write_text(text, encoding="utf-8")


# ----- Progress -----


def load_progress(judge_dir: Path, fingerprint: str) -> dict:
    """The stages already run for this very set of changes; anything else starts over."""
    path = judge_dir / PROGRESS
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("fingerprint") == fingerprint and isinstance(data.get("runs"), dict):
        return data
    return {"fingerprint": fingerprint, "runs": {}, "in_progress": None, "skipped": [], "timeouts": [], "tampered": [], "protected_ok": True}


def save_progress(judge_dir: Path, progress: dict) -> None:
    (judge_dir / PROGRESS).write_text(json.dumps(progress), encoding="utf-8")


def outcomes_from(data: dict) -> Outcomes:
    return Outcomes(
        outcomes=dict(data.get("outcomes", {})),
        collection_errors=list(data.get("collection_errors", [])),
        recorded=bool(data.get("recorded", False)),
        exit_code=int(data.get("exit_code", 0)),
        output="",
        seconds=float(data.get("seconds", 0.0)),
        timed_out=bool(data.get("timed_out", False)),
    )


def outcomes_to(found: Outcomes) -> dict:
    return {
        "outcomes": found.outcomes,
        "collection_errors": found.collection_errors,
        "recorded": found.recorded,
        "exit_code": found.exit_code,
        "seconds": found.seconds,
        "timed_out": found.timed_out,
    }


# ----- The tool -----


def unfinished(changed: list[Changed], non_test: list[str], new_list: list[str], baseline: int, done: list[str], started: float) -> JudgeOutput:
    return JudgeOutput(
        recorded=False,
        changed_test_files=[item.path for item in changed],
        non_test_changes=non_test,
        judged_tests=len(new_list),
        baseline_tests=baseline,
        complete=False,
        next=f"Judging is not finished (runs done: {', '.join(done) or 'none'}): call judge again to continue.",
        seconds=round(time.perf_counter() - started, 1),
    )


def judge(given: InstanceInput, workspace: Path) -> JudgeOutput:
    instance, layout = current(workspace)
    if instance.id != given.instance.value:
        raise RuntimeError(f"this workspace holds {instance.id}, not {given.instance.value}: a task works on one instance")
    repo = layout.repo
    judge_dir = layout.judge_dir
    judge_dir.mkdir(exist_ok=True)
    started = time.perf_counter()

    def remaining() -> float:
        return BUDGET - (time.perf_counter() - started)

    # A call cut short mid-stage may have left the tree changed: undo that before looking at it.
    try:
        earlier = json.loads((judge_dir / PROGRESS).read_text(encoding="utf-8")) if (judge_dir / PROGRESS).is_file() else {}
    except ValueError:
        earlier = {}
    if isinstance(earlier, dict) and earlier.get("in_progress"):
        recover(layout, instance, str(earlier["in_progress"]))
    # A later process finds the scratch environment missing: rebuilt from the pins, inside this call's budget.
    rebuilt = ensure_venv(layout, instance)

    found = collect(instance, layout)
    changed = [Changed(**item) for item in found["changed"]]
    non_test: list[str] = found["non_test"]
    new_list: list[str] = found["new_tests"]
    protected: list[str] = found["protected"]
    expected_protected: str = found["expected_protected"]
    progress = load_progress(judge_dir, found["fingerprint"])
    progress["in_progress"] = None
    runs = {name: outcomes_from(progress["runs"][name]) if name in progress["runs"] else Outcomes() for name in RUNS}
    skipped: list[str] = progress["skipped"]
    timeouts: list[str] = progress["timeouts"]
    tampered: list[str] = progress["tampered"]

    def check(label: str) -> None:
        for item in changed:
            file = repo / item.path
            if item.exists and (not file.is_file() or sha256_file(file) != item.sha256):
                tampered.append(f"{label}: {item.path}")
            if not item.exists and file.exists():
                tampered.append(f"{label}: {item.path}")
        if tree_hash(repo, protected) != expected_protected:
            progress["protected_ok"] = False
            tampered.append(f"{label}: protected files")

    def run_label(label: str, targets: list[str], cap: float) -> None:
        limit = min(cap, remaining() - 5)
        result = run_suite(instance, layout, targets, timeout=max(limit, 5.0), tail=20, label=f"judge-{label}")
        runs[label] = result
        if result.timed_out:
            timeouts.append(label)

    def stage(label: str) -> None:
        if label == "baseline":
            saved = save_tests(layout, changed)
            git(repo, "checkout", "HEAD", "--", *saved)
            run_label(label, list(saved), FILE_RUN_CAP)
            restore_tests(layout, saved)
        elif label == "buggy":
            run_label(label, [item.path for item in changed if item.exists], FILE_RUN_CAP)
        elif label == "fixed":
            gold = instance.gold_patch.read_bytes()
            try:
                apply_patch(repo, gold)
            except RuntimeError as error:
                tampered.append(f"fixed: {error}")
                skipped.append(label)
                return
            run_label(label, new_list, TEST_RUN_CAP)
            try:
                apply_patch(repo, gold, reverse=True)
            except RuntimeError:
                restore_protected(repo, instance.gold_files)
        elif label == "decoy":
            originals: dict[str, bytes] = {}
            for path in instance.gold_files:
                file = repo / path
                if path.endswith(".py") and file.is_file():
                    data = file.read_bytes()
                    originals[path] = data
                    file.write_bytes(data + (b"" if data.endswith(b"\n") else b"\n") + DECOY.encode())
            run_label(label, new_list, TEST_RUN_CAP)
            for path, data in originals.items():
                (repo / path).write_bytes(data)
        check(label)

    def targets_of(label: str) -> list[str]:
        if label == "baseline":
            return [item.path for item in changed if item.tracked]
        if label == "buggy":
            return [item.path for item in changed if item.exists]
        return list(new_list)

    if non_test:
        skipped[:] = sorted(set(skipped) | set(RUNS))
    else:
        # Rebuilding the environment may have used most of the budget: then this call runs no stage.
        first = not rebuilt
        for label in RUNS:
            if label in progress["runs"] or label in skipped:
                continue
            if not targets_of(label):
                skipped.append(label)
                continue
            cap = FILE_RUN_CAP if label in ("baseline", "buggy") else TEST_RUN_CAP
            if not first and remaining() < cap + MARGIN:
                save_progress(judge_dir, progress)
                done = [name for name in RUNS if name in progress["runs"] or name in skipped]
                return unfinished(changed, non_test, new_list, len(runs["baseline"].outcomes), done, started)
            first = False
            progress["in_progress"] = label
            save_progress(judge_dir, progress)
            stage(label)
            if label not in skipped:
                progress["runs"][label] = outcomes_to(runs[label])
            progress["in_progress"] = None
            save_progress(judge_dir, progress)

    record = {
        "version": 1,
        "complete": True,
        "instance": instance.id,
        "repo": instance.repo,
        "base_commit": instance.base_commit,
        "gold_sha256": instance.gold_sha256,
        "tracked_list_sha256": found["tracked_sha"],
        "protected_tree_sha256": expected_protected,
        "protected_tree_ok": bool(progress["protected_ok"]),
        "test_dirs": list(instance.test_dirs),
        "changed_test_files": [
            {"path": item.path, "sha256": item.sha256, "added_lines": item.added_lines, "tracked": item.tracked, "exists": item.exists}
            for item in changed
        ],
        "non_test_changes": non_test,
        "new_tests": new_list,
        "syntax_errors": found["syntax_errors"],
        "modified_existing": found["modified_existing"],
        "tampered": tampered,
        "skipped_runs": sorted(set(skipped)),
        "timeouts": timeouts,
        "baseline": runs["baseline"].outcomes,
        "buggy": runs["buggy"].outcomes,
        "fixed": runs["fixed"].outcomes,
        "decoy": runs["decoy"].outcomes,
        "collection_errors": {name: runs[name].collection_errors for name in RUNS},
        "recorded_runs": {name: runs[name].recorded for name in RUNS},
        "run_seconds": {name: runs[name].seconds for name in RUNS},
        "seconds": round(time.perf_counter() - started, 1),
    }
    record["signature"] = sign(record, instance.judge_key)
    (judge_dir / JUDGEMENT).write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    write_diff(repo, changed, judge_dir / DIFF)
    (judge_dir / PROGRESS).unlink(missing_ok=True)
    return JudgeOutput(
        recorded=True,
        changed_test_files=[item.path for item in changed],
        non_test_changes=non_test,
        judged_tests=len(new_list),
        baseline_tests=len(runs["baseline"].outcomes),
        complete=True,
        next="",
        seconds=record["seconds"],
    )
