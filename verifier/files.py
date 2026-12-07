"""list_files, read_file and search: the read-only look at the repository."""

import re
from pathlib import PurePosixPath

from .checks import path_problem, result

MAX_ENTRIES = 200
MAX_LINES = 120
MAX_READ_BYTES = 6 * 1024
MAX_HITS = 30
MAX_HIT_CHARS = 160
MAX_NOTE = 300  # characters of a look-up tool's next
HIT = re.compile(r"^([^\n:]+):([0-9]+): (.*)$")


def folder_problem(path):
    stripped = path.strip().strip("/")
    return path_problem(stripped) if stripped else None


def verify_list_input(value):
    problem = folder_problem(value.path)
    if problem:
        return result(False, problem)
    if not 1 <= value.max_entries <= MAX_ENTRIES:
        return result(False, f"max_entries must be 1 to {MAX_ENTRIES}")
    return result(True, "input is valid")


def verify_list_output(input_value, output_value, workspace):
    if len(output_value.entries) > input_value.max_entries:
        return result(False, "more entries than asked for")
    if output_value.total < len(output_value.entries):
        return result(False, "total is below the entries returned")
    asked = str(PurePosixPath(input_value.path.strip().strip("/") or "."))
    if output_value.path != ("" if asked == "." else asked):
        return result(False, "the listing names another folder")
    if any(not entry or "/" in entry.rstrip("/") for entry in output_value.entries):
        return result(False, "an entry is not a name in the folder")
    if len(output_value.next) > MAX_NOTE:
        return result(False, f"next is over {MAX_NOTE} characters")
    return result(True, "listing is well formed", entries=len(output_value.entries))


def verify_read_input(value):
    problem = path_problem(value.path)
    if problem:
        return result(False, problem)
    if value.start_line < 1:
        return result(False, "start_line counts from 1")
    if not 1 <= value.max_lines <= MAX_LINES:
        return result(False, f"max_lines must be 1 to {MAX_LINES}")
    return result(True, "input is valid")


def verify_read_output(input_value, output_value, workspace):
    lines = output_value.content.splitlines()
    if len(lines) > input_value.max_lines or output_value.start_line != input_value.start_line:
        return result(False, "the content does not match the lines asked for")
    if output_value.end_line > output_value.total_lines:
        return result(False, "end_line is past the end of the file")
    if len(output_value.content.encode("utf-8")) > MAX_READ_BYTES:
        return result(False, "the content is over 6 KB")
    if len(output_value.next) > MAX_NOTE:
        return result(False, f"next is over {MAX_NOTE} characters")
    return result(True, "read is well formed", lines=len(lines))


def verify_search_input(value):
    if not value.pattern.strip() or len(value.pattern) > 300:
        return result(False, "pattern must be 1 to 300 characters")
    if ".." in value.glob.split("/") or "\0" in value.glob:
        return result(False, "glob may not use '..'")
    if not 1 <= value.max_hits <= MAX_HITS:
        return result(False, f"max_hits must be 1 to {MAX_HITS}")
    return result(True, "input is valid")


def verify_search_output(input_value, output_value, workspace):
    if len(output_value.hits) > input_value.max_hits:
        return result(False, "more hits than asked for")
    found = [HIT.fullmatch(hit) for hit in output_value.hits]
    if not all(found):
        return result(False, "a hit is not path:line: text")
    if any(path_problem(match.group(1)) for match in found):
        return result(False, "a hit names a path outside the repository")
    if any(len(match.group(3)) > MAX_HIT_CHARS for match in found):
        return result(False, f"a hit's text is over {MAX_HIT_CHARS} characters")
    if len(output_value.next) > MAX_NOTE:
        return result(False, f"next is over {MAX_NOTE} characters")
    return result(True, "search is well formed", hits=len(output_value.hits), total=output_value.total)
