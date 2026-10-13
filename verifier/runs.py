"""run_tests: a run on the buggy checkout, bounded in what it asks and what it returns."""

from .checks import TARGET, path_problem, result

MAX_TARGETS = 20
MAX_TAIL = 60
MAX_FAILED = 20


def verify_input(value):
    if not 1 <= len(value.tests) <= MAX_TARGETS:
        return result(False, f"tests must name 1 to {MAX_TARGETS} test files or tests")
    for target in value.tests:
        stripped = target.strip()
        problem = path_problem(stripped.split("::", 1)[0]) if TARGET.fullmatch(stripped) else "not a test file or test id"
        if problem:
            return result(False, f"{target!r}: {problem}")
    if not 1 <= value.max_lines <= MAX_TAIL:
        return result(False, f"max_lines must be 1 to {MAX_TAIL}")
    return result(True, "input is valid")


def verify_output(input_value, output_value, workspace):
    if len(output_value.tail.splitlines()) > input_value.max_lines + 1:
        return result(False, "the tail holds more lines than asked for")
    counts = (output_value.passed, output_value.failed, output_value.errors, output_value.skipped)
    if any(count < 0 for count in counts) or len(output_value.failed_tests) > MAX_FAILED:
        return result(False, "counts must be non-negative and failed_tests at most 20 long")
    return result(True, "run is well formed", passed=output_value.passed, failed=output_value.failed, errors=output_value.errors)
