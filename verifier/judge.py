"""judge, and the reproduce-issue task's outcome check: pure reads of the judgement the judge wrote,
cross-checked against the workspace's files and the pinned reference."""


from .checks import (
    JUDGE_DIR,
    JUDGEMENT,
    TRACKED,
    is_protected,
    read_json,
    repo_files,
    result,
    sha256_file,
    signature,
    task_root,
    test_path_problem,
    tree_hash,
)

CHECKS = (
    "judgement", "instance", "signature", "tracked", "no_source_changes", "protected", "test_files", "limits",
    "fails_on_buggy", "passes_on_fixed", "decoy", "existing_unaffected",
)  # fmt: skip


def verify_input(value):
    return result(True, "input is valid")


def judgement_of(workspace, instance_id):
    record = read_json(task_root(workspace, instance_id) / JUDGE_DIR / JUDGEMENT)
    if not isinstance(record, dict) or record.get("version") != 1:
        return None
    return record


def verify_output(input_value, output_value, workspace):
    instance_id = input_value.instance.value
    if not output_value.complete:
        if output_value.recorded or not output_value.next.strip():
            return result(False, "an unfinished judge records nothing and says what to do next")
        return result(True, "judging continues on the next call", complete=False)
    if output_value.next.strip():
        return result(False, "a finished judge has nothing to do next")
    record = judgement_of(workspace, instance_id)
    if record is None or not output_value.recorded:
        return result(False, "the judgement was not written")
    if record.get("complete") is not True:
        return result(False, "the judgement is not complete")
    if record.get("instance") != instance_id:
        return result(False, "the judgement is for another instance")
    files = record.get("changed_test_files", [])
    if [item.get("path") for item in files] != output_value.changed_test_files:
        return result(False, "the changed test files differ from the judgement")
    if record.get("non_test_changes") != output_value.non_test_changes:
        return result(False, "the non-test changes differ from the judgement")
    if len(record.get("new_tests", [])) != output_value.judged_tests:
        return result(False, "judged_tests differs from the judgement")
    repo = task_root(workspace, instance_id) / "repo"
    for item in files:
        file = repo / item["path"]
        if item.get("exists"):
            if not file.is_file() or sha256_file(file) != item.get("sha256"):
                return result(False, f"{item['path']} differs from what the judge recorded")
        elif file.exists():
            return result(False, f"{item['path']} was deleted in the judgement but exists")
    return result(True, "the judgement is recorded", judged_tests=output_value.judged_tests)


def cases_of(outcomes, test):
    """The outcomes of a test's cases: its node id, or its parametrized ids ``id[...]``."""
    return {nodeid: outcome for nodeid, outcome in outcomes.items() if nodeid == test or nodeid.startswith(test + "[")}


def summary(cases):
    """One word for a test's cases: an outcome they share, ``mixed``, or ``missing``."""
    found = sorted(set(cases.values()))
    if not found:
        return "missing"
    return found[0] if len(found) == 1 else "mixed"


def verify_task(arguments, reference, workspace):
    """Approve the task only when the judge's signed record shows a small new test that fails on the
    buggy checkout, passes with the fix, behaves the same on the decoy, and leaves every existing
    test's outcome unchanged, with nothing outside the test folders touched."""
    instance_id = arguments.instance.value
    root = task_root(workspace, instance_id)
    repo = root / "repo"
    held = {}
    notes = {}

    def check(name, ok, note):
        held[name] = bool(ok)
        if not ok:
            notes[name] = note

    def verdict(details):
        score = sum(held.get(name, False) for name in CHECKS) / len(CHECKS)
        failed = [name for name in CHECKS if not held.get(name, False)]
        valid = not failed
        message = details.get("summary_message") if valid else notes[failed[0]]
        details = {key: value for key, value in details.items() if key != "summary_message"}
        checks = [{"id": name, "ok": held.get(name, False), "note": notes.get(name, "")} for name in CHECKS]
        return result(valid, message, score=1.0 if valid else score, checks=checks, **details)

    if reference is None:
        return result(False, "no pinned reference for this task", score=0.0)
    record = judgement_of(workspace, instance_id)
    finished = record is not None and record.get("complete") is True
    check("judgement", finished, "no judgement: call judge last" if record is None else "the judge did not finish: call judge again until it answers complete")
    if not finished:
        return verdict({"instance": instance_id})

    same = record.get("instance") == instance_id == reference.instance and record.get("gold_sha256") == reference.gold_sha256
    check("instance", same, "the judgement is for another instance or another fix")

    signed = dict(record)
    given = signed.pop("signature", None)
    check("signature", given == signature(signed, reference.judge_key), "the judgement was not written by the judge")

    tracked_file = root / JUDGE_DIR / TRACKED
    tracked = tracked_file.read_text(encoding="utf-8").splitlines() if tracked_file.is_file() else []
    tracked_ok = (
        tracked_file.is_file()
        and sha256_file(tracked_file) == reference.tracked_list_sha256 == record.get("tracked_list_sha256")
    )
    check("tracked", tracked_ok, "the list of the checkout's files differs from the pinned one")

    test_dirs = list(reference.test_dirs)
    protected = [path for path in tracked if is_protected(path, test_dirs)]
    now = tree_hash(repo, protected) if repo.is_dir() else ""
    tracked_set = set(tracked)
    extra = [path for path in repo_files(repo) if path not in tracked_set and is_protected(path, test_dirs)] if repo.is_dir() else []
    protected_ok = (
        now == reference.protected_tree_sha256 == record.get("protected_tree_sha256")
        and record.get("protected_tree_ok") is True
        and not extra
    )
    check("protected", protected_ok, "files outside the test folders differ from the buggy checkout" + (f": {', '.join(extra[:5])}" if extra else ""))

    non_test = list(record.get("non_test_changes", []))
    check("no_source_changes", not non_test, "files outside the test folders were changed: " + ", ".join(non_test[:5]))

    files = record.get("changed_test_files", [])
    file_problem = None
    for item in files:
        path = item.get("path", "")
        problem = test_path_problem(path, test_dirs)
        if problem:
            file_problem = f"{path}: {problem}"
            break
        file = repo / path
        if item.get("exists"):
            if not file.is_file() or sha256_file(file) != item.get("sha256"):
                file_problem = f"{path} changed after the judge ran"
                break
        else:
            file_problem = f"{path} was deleted: existing tests must stay"
            break
    if file_problem is None and record.get("syntax_errors"):
        file_problem = "a test file does not parse: " + ", ".join(record["syntax_errors"][:3])
    if file_problem is None and record.get("tampered"):
        file_problem = "files changed while the judge ran: " + ", ".join(record["tampered"][:3])
    check("test_files", file_problem is None, file_problem or "")

    new_tests = list(record.get("new_tests", []))
    added = sum(int(item.get("added_lines", 0)) for item in files)
    if not new_tests:
        limit_note = "no new test was added"
    elif len(new_tests) > reference.max_new_tests:
        limit_note = f"too many new tests: {len(new_tests)} (at most {reference.max_new_tests})"
    elif added > reference.max_added_lines:
        limit_note = f"too many added lines: {added} (at most {reference.max_added_lines})"
    else:
        limit_note = ""
    check("limits", not limit_note, limit_note)

    buggy = record.get("buggy", {})
    fixed = record.get("fixed", {})
    decoy = record.get("decoy", {})
    collection = record.get("collection_errors", {})
    timeouts = set(record.get("timeouts", []))
    recorded = record.get("recorded_runs", {})
    tests = []
    for test in new_tests:
        file = test.split("::", 1)[0]
        on_buggy = cases_of(buggy, test)
        on_fixed = cases_of(fixed, test)
        on_decoy = cases_of(decoy, test)
        broken = file in collection.get("buggy", []) or any(file in collection.get(run, []) for run in ("fixed", "decoy"))
        fails = bool(on_buggy) and all(outcome in ("failed", "error") for outcome in on_buggy.values()) and not broken
        passes = bool(on_fixed) and set(on_fixed) == set(on_buggy) and all(outcome == "passed" for outcome in on_fixed.values())
        same_on_decoy = on_decoy == on_buggy
        tests.append(
            {
                "name": test,
                "buggy": summary(on_buggy),
                "fixed": summary(on_fixed),
                "decoy": summary(on_decoy),
                "reproduces": fails and passes and same_on_decoy,
                "fails_on_buggy": fails,
                "passes_on_fixed": passes,
                "same_on_decoy": same_on_decoy,
            }
        )
    run_note = ""
    if timeouts:
        run_note = "a test run timed out: " + ", ".join(sorted(timeouts))
    elif new_tests and not (recorded.get("buggy") and recorded.get("fixed") and recorded.get("decoy")):
        run_note = "a test run did not finish"
    not_failing = [row["name"] for row in tests if not row["fails_on_buggy"]]
    not_passing = [row["name"] for row in tests if not row["passes_on_fixed"]]
    differing = [row["name"] for row in tests if not row["same_on_decoy"]]
    check("fails_on_buggy", not run_note and bool(tests) and not not_failing, run_note or "does not fail on the buggy checkout: " + ", ".join(not_failing[:3]))
    check("passes_on_fixed", not run_note and bool(tests) and not not_passing, run_note or "does not pass with the fix: " + ", ".join(not_passing[:3]))
    check("decoy", not run_note and bool(tests) and not differing, run_note or "behaves differently on a comment-only change to the source (reads the source instead of testing it): " + ", ".join(differing[:3]))

    baseline = record.get("baseline", {})
    affected = [
        {"name": name, "baseline": outcome, "buggy": buggy.get(name, "missing")}
        for name, outcome in sorted(baseline.items())
        if buggy.get(name) != outcome
    ]
    modified = list(record.get("modified_existing", []))
    baseline_ok = (
        not modified
        and not affected
        and "baseline" not in timeouts
        and (recorded.get("baseline") or not any(item.get("tracked") for item in files))
    )
    if modified:
        baseline_note = "existing test code was changed, not only added: " + ", ".join(modified[:3])
    elif affected:
        baseline_note = "existing tests changed outcome: " + ", ".join(f"{row['name']} ({row['baseline']} -> {row['buggy']})" for row in affected[:3])
    else:
        baseline_note = "the existing tests could not be re-run"
    check("existing_unaffected", baseline_ok, baseline_note)

    reproducing = [row["name"] for row in tests if row["reproduces"]]
    details = {
        "instance": instance_id,
        "tests": tests,
        "reproducing": reproducing,
        "not_reproducing": [row["name"] for row in tests if not row["reproduces"]],
        "affected_existing": affected,
        "modified_existing": modified,
        "changed_files": [{"path": item.get("path"), "added_lines": item.get("added_lines", 0), "exists": item.get("exists", False)} for item in files],
        "added_lines": added,
        "non_test_changes": non_test,
        "existing_tests": len(baseline),
        "summary_message": f"reproduced: {len(reproducing)} new test(s) fail on the buggy checkout and pass with the fix; "
        f"{len(baseline)} existing test(s) unaffected",
    }
    return verdict(details)
