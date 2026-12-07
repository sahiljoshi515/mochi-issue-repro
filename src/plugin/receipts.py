"""The run's call log: one record per tool call that did its job, in the order the tools ran.

Each record is chained to the one before (``prev``, that record's ``mac``) and signed with the judge's
key (sha256 of the key and the canonical record, the same as the judgement's signature), and the head
file names the last record, so the verifier can tell which calls this run made, in which order, and
that no record was edited, dropped, inserted or reordered since. Every record carries the run's set-up
token. Like the judgement, this is tamper evidence, not secrecy: the key derives from the public fix's
digest (see the README's limitations).

The tools run one at a time (``plugin.__main__`` holds one lock over every call, and this module holds
its own over each append), so the order of the records is the order the calls ran, whatever order the
calls of one model reply arrived in. The process keeps the same records in memory (``Setup.calls``):
the tools check what must come before a call against that copy, never against the workspace file."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path, PurePosixPath

CALLS = "calls.jsonl"
HEAD = "calls-head.json"
LOCK = threading.Lock()


def canonical(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def sign(record: dict, key: str) -> str:
    """sha256 of the key and the canonical record: the judgement's signature scheme."""
    return hashlib.sha256(f"{key}\n{canonical(record)}".encode()).hexdigest()


def folder_of(path: str) -> str:
    """The folder a repository path sits in, relative to the root ('' for the root itself)."""
    parent = PurePosixPath(path).parent.as_posix()
    return "" if parent == "." else parent


def write_head(judge_dir: Path, head: dict, key: str) -> None:
    """The head file, written whole and moved into place, so a reader never sees half of it."""
    signed = {**head, "signature": sign(head, key)}
    temporary = judge_dir / f".{HEAD}.tmp"
    temporary.write_text(json.dumps(signed, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, judge_dir / HEAD)


def reset(judge_dir: Path, token: str, key: str) -> None:
    """A new set-up starts an empty log under its own token."""
    with LOCK:
        judge_dir.mkdir(parents=True, exist_ok=True)
        (judge_dir / CALLS).write_text("", encoding="utf-8")
        write_head(judge_dir, {"seq": 0, "mac": "", "token": token}, key)


def append(judge_dir: Path, calls: list[dict], token: str, key: str, tool: str, fields: dict) -> dict:
    """Record one call: the next record of ``calls`` (the process's own copy) and of the workspace file."""
    with LOCK:
        previous = calls[-1] if calls else None
        record = {
            "seq": (previous["seq"] if previous else 0) + 1,
            "tool": tool,
            "token": token,
            "prev": previous["mac"] if previous else "",
            **fields,
        }
        record["mac"] = sign(record, key)
        judge_dir.mkdir(parents=True, exist_ok=True)
        with (judge_dir / CALLS).open("a", encoding="utf-8") as log:
            log.write(canonical(record) + "\n")
            log.flush()
        write_head(judge_dir, {"seq": record["seq"], "mac": record["mac"], "token": token}, key)
        calls.append(record)
        return record
