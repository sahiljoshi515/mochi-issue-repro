"""pin_instance (the task's reference) and start_instance."""

from pathlib import Path

from .checks import JUDGE_DIR, READY, SHA256, TASK_DIR, TRACKED, path_problem, result


def verify_input(value):
    return result(True, "input is valid")


def verify_pin_output(input_value, output_value, workspace):
    if output_value.instance != input_value.instance.value:
        return result(False, "the pin is for another instance")
    hashes = (output_value.gold_sha256, output_value.judge_key, output_value.tracked_list_sha256, output_value.protected_tree_sha256)
    if not all(SHA256.fullmatch(value) for value in hashes):
        return result(False, "every hash must be a sha256")
    if not output_value.test_dirs or any(path_problem(folder) for folder in output_value.test_dirs):
        return result(False, "test_dirs must be relative folders inside the repository")
    if output_value.max_new_tests < 1 or output_value.max_added_lines < 1:
        return result(False, "the limits must be positive")
    return result(True, "the instance is pinned", test_dirs=output_value.test_dirs)


MAX_TOP_LEVEL = 30
MAX_RELATED = 10


def verify_start_output(input_value, output_value, workspace):
    expected = f"{TASK_DIR}/{input_value.instance.value}"
    if output_value.root != expected:
        return result(False, f"the task folder must be {expected}")
    if not output_value.complete:
        if not output_value.next.strip():
            return result(False, "an unfinished set-up must say what to do next")
        return result(True, "set-up continues on the next call", complete=False)
    if output_value.next.strip():
        return result(False, "a finished set-up has nothing to do next")
    if len(output_value.top_level) > MAX_TOP_LEVEL or len(output_value.related_tests) > MAX_RELATED:
        return result(False, f"at most {MAX_TOP_LEVEL} top-level entries and {MAX_RELATED} related tests")
    if any(path_problem(path) for path in output_value.related_tests):
        return result(False, "related tests must be paths inside the repository")
    root = Path(workspace) / expected
    if not (root / JUDGE_DIR / READY).is_file() or not (root / JUDGE_DIR / TRACKED).is_file() or not (root / "repo").is_dir():
        return result(False, "the task folder is incomplete: .judge/ready.json, .judge/tracked.txt and repo/ must exist")
    if output_value.framework not in ("pytest", "django"):
        return result(False, "framework must be pytest or django")
    if not output_value.issue.strip() or not output_value.test_dirs:
        return result(False, "the issue text and the test folders must be given")
    return result(True, "the instance is set up", test_dirs=output_value.test_dirs, complete=True)
