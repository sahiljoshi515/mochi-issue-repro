"""write_test: the one tool that changes the repository, held to the test-file rules."""

from contract import WriteMode

from .checks import result, roots, test_path_problem

MAX_BYTES = 64 * 1024


def verify_input(value):
    path = value.path.strip().strip("/")
    problem = test_path_problem(path, None)
    if problem:
        return result(False, problem)
    if "\0" in value.content:
        return result(False, "content may not hold a NUL byte")
    if len(value.content.encode("utf-8")) > MAX_BYTES:
        return result(False, "content is over 64 KB")
    return result(True, "input is valid")


def verify_output(input_value, output_value, workspace):
    path = input_value.path.strip().strip("/")
    if output_value.path != path:
        return result(False, "the output names another path")
    files = [root / "repo" / path for root in roots(workspace) if (root / "repo" / path).is_file()]
    if len(files) != 1:
        return result(False, "the test file is not in the set-up repository")
    data = files[0].read_bytes()
    wanted = input_value.content.encode("utf-8")
    if output_value.bytes != len(data):
        return result(False, "bytes does not match the file")
    if input_value.mode is WriteMode.APPEND:
        if not data.endswith(wanted):
            return result(False, "the file does not end with the appended content")
    elif data != wanted:
        return result(False, "the file does not hold the content")
    return result(True, "the test file is written", bytes=len(data))
