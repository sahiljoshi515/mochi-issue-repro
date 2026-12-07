"""The run's call log (written by the plugin's tools, never by the agent): whether it is intact and
from this run, and what the completeness constraints read from it.

Each line of ``.judge/calls.jsonl`` is one tool call that did its job, in the order the tools ran:
``{seq, tool, token, prev, ..., mac}``, ``prev`` the previous record's ``mac`` and ``mac`` the
signature of the record without it (the judgement's scheme, with the pin's judge key).
``.judge/calls-head.json`` names the last record, so a log cut short is caught as well as an edited,
inserted or reordered record."""

import json

from .checks import is_under, judge_dir, read_json, signature

CALLS = "calls.jsonl"
HEAD = "calls-head.json"


def folder_of(path):
    """The folder a repository path sits in ('' for the root): the plugin's receipts.folder_of."""
    parts = str(path).split("/")
    return "/".join(parts[:-1])


def load(workspace, instance, key, token):
    """The log's records and why it cannot be trusted ('' when it can)."""
    folder = judge_dir(workspace, instance)
    log, head_file = folder / CALLS, folder / HEAD
    if not log.is_file() or not head_file.is_file():
        return [], "The tools' call log is missing: call start_instance and the other tools in this run"
    records = []
    for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
        try:
            record = json.loads(line)
        except ValueError:
            return [], f"Line {number} of the tools' call log is not a record"
        if not isinstance(record, dict):
            return [], f"Line {number} of the tools' call log is not a record"
        records.append(record)
    previous = ""
    for position, record in enumerate(records, 1):
        signed = {name: value for name, value in record.items() if name != "mac"}
        if record.get("seq") != position or record.get("prev") != previous:
            return [], f"The tools' call log was reordered or has a record taken out or put in (record {position})"
        if record.get("mac") != signature(signed, key):
            return [], f"Record {position} of the tools' call log ({record.get('tool')}) was not written by this plugin's tools for this instance"
        if record.get("token") != token:
            return [], f"Record {position} of the tools' call log is from another run's set-up"
        previous = record["mac"]
    head = read_json(head_file)
    head_fields = {name: value for name, value in head.items() if name != "signature"} if isinstance(head, dict) else {}
    if not isinstance(head, dict) or head.get("signature") != signature(head_fields, key) or head.get("token") != token:
        return [], "The tools' call log's head was not written by this plugin's tools in this run"
    if head.get("seq") != len(records) or head.get("mac") != previous:
        return [], f"The tools' call log was cut short: its head names record {head.get('seq')}, the log holds {len(records)}"
    return records, ""


def brief(record):
    """One call in a few words, for the verdict's details."""
    tool = record.get("tool")
    if tool == "read_file":
        return f"{record.get('seq')} read_file {record.get('path')}:{record.get('start')}-{record.get('end')}"
    if tool == "search":
        return f"{record.get('seq')} search {record.get('pattern')!r} in {record.get('glob')} ({record.get('hits')} hits)"
    if tool == "list_files":
        return f"{record.get('seq')} list_files {record.get('path') or '.'}"
    if tool == "write_test":
        return f"{record.get('seq')} write_test {record.get('path')} ({record.get('mode')})"
    if tool == "run_tests":
        return f"{record.get('seq')} run_tests {', '.join(str(target) for target in record.get('targets', []))}"
    if tool in ("judge", "start_instance"):
        return f"{record.get('seq')} {tool}" + ("" if record.get("complete") else " (not finished)")
    return f"{record.get('seq')} {tool}"


def first_write(records):
    """The seq of the first write_test, or None."""
    return next((record["seq"] for record in records if record.get("tool") == "write_test"), None)


def before(records, seq):
    return [record for record in records if record.get("seq", 0) < seq]


def lookups(records, files, test_dirs):
    """The look-up the first write rests on, per constraint: (problems for source-read, symbol-searched,
    test-folder-listed, test-module-read). ``files`` are the judged files: (path, committed)."""
    start = first_write(records)
    if start is None:
        reason = "No write_test is recorded in this run"
        return [reason], [reason], [reason], [reason]
    earlier = before(records, start)
    reads = [str(record.get("path")) for record in earlier if record.get("tool") == "read_file"]
    sources = [path for path in reads if path.endswith(".py") and not is_under(path, test_dirs)]
    source = [] if sources else ["No source file outside the test folders was read before the first write_test"]
    searched = [] if any(record.get("tool") == "search" for record in earlier) else ["No search ran before the first write_test"]
    listed, read = [], []
    for path, committed in files:
        seq = next((record["seq"] for record in records if record.get("tool") == "write_test" and record.get("path") == path), None)
        if seq is None:
            continue  # judged-after-last-write names a file no write_test wrote
        prior = before(records, seq)
        folder = folder_of(path)
        if not any(record.get("tool") == "list_files" and record.get("path") == folder for record in prior):
            listed.append(f"{folder or 'the repository root'} was not listed before {path} was first written")
        prior_reads = [str(record.get("path")) for record in prior if record.get("tool") == "read_file"]
        if committed and path not in prior_reads:
            read.append(f"{path} was not read before it was first written")
        if not committed and not any(item.endswith(".py") and folder_of(item) == folder for item in prior_reads):
            read.append(f"no module in {folder or 'the repository root'} was read before {path} was created there")
    return source, searched, listed, read


def module_runs(records, paths):
    """Why each judged file was not run whole after the last write_test, as write_test last wrote it."""
    writes = [record for record in records if record.get("tool") == "write_test"]
    if not writes:
        return ["No write_test is recorded in this run"]
    last = writes[-1]["seq"]
    problems = []
    for path in paths:
        written = next((record for record in reversed(writes) if record.get("path") == path), None)
        if written is None:
            continue  # judged-after-last-write names a file no write_test wrote
        runs = [
            record for record in records
            if record.get("tool") == "run_tests" and record.get("seq", 0) > last and isinstance(record.get("targets"), list) and path in record["targets"]
        ]  # fmt: skip
        if not runs:
            problems.append(f"{path} was not run whole with run_tests after the last write_test")
        elif not any(isinstance(run.get("files"), dict) and run["files"].get(path) == written.get("sha256") for run in runs):
            problems.append(f"the run of {path} after the last write_test ran another version of it")
        elif not any(run.get("recorded") and not run.get("timed_out") for run in runs):
            problems.append(f"the run of {path} after the last write_test did not finish")
    return problems


def judged_after(records, files, judgement_sha256):
    """Why the judgement is not the last word on the files write_test last wrote ('' when it is)."""
    writes = [record for record in records if record.get("tool") == "write_test"]
    judges = [record for record in records if record.get("tool") == "judge" and record.get("complete")]
    if not judges:
        return "No finished judge call is recorded in this run"
    last_judge = judges[-1]
    if writes and writes[-1]["seq"] > last_judge["seq"]:
        return f"write_test ran after the last judge (call {writes[-1]['seq']} after call {last_judge['seq']})"
    if last_judge.get("judgement_sha256") != judgement_sha256:
        return "The judgement is not the one the last judge call recorded"
    for path, digest in files:
        last_write = next((record for record in reversed(writes) if record.get("path") == path), None)
        if last_write is None:
            return f"{path} changed, but no write_test wrote it"
        if last_write.get("sha256") != digest:
            return f"{path} as judged is not the file write_test last wrote"
    return ""
