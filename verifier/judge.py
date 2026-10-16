"""The judge tool's input and output: the record it writes must say what its answer says."""

from . import ids
from .checks import JUDGEMENT, judge_dir, read_json, result
from .instance import verify_input as verify_instance_input

VERSION = 2


def verify_input(value):
    return verify_instance_input(value)


def verify_output(input_value, output_value, workspace):
    instance = ids.canonical(input_value.instance)
    if output_value.judged_tests != len(output_value.new_tests):
        return result(False, "judged_tests must count new_tests")
    if any(test.split("::", 1)[0] not in output_value.changed_files for test in output_value.new_tests):
        return result(False, "a new test is not in a changed file")
    if not output_value.complete:
        if output_value.recorded or not output_value.next.strip():
            return result(False, "an unfinished judge records nothing and says what to do next")
        return result(True, "judging continues on the next call", complete=False)
    if output_value.next.strip():
        return result(False, "a finished judge has nothing to do next")
    record = read_json(judge_dir(workspace, instance) / JUDGEMENT)
    if not isinstance(record, dict) or record.get("version") != VERSION or not output_value.recorded:
        return result(False, "the judgement was not written")
    if record.get("complete") is not True or record.get("instance") != instance:
        return result(False, "the judgement is not complete or is for another instance")
    files = [item.get("path") for item in record.get("changed_files", []) if isinstance(item, dict)]
    if files != output_value.changed_files:
        return result(False, "the changed files differ from the judgement")
    if record.get("non_test_changes") != output_value.non_test_changes or record.get("new_tests") != output_value.new_tests:
        return result(False, "the answer differs from the judgement")
    return result(True, "the judgement is recorded", judged_tests=output_value.judged_tests)
