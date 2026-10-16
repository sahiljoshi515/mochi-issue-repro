"""Fetching the bug report and fix: retried, found when its row moved, and refused when it differs."""

from __future__ import annotations

from pathlib import Path

import pytest
from synthetic import INSTANCE, gold_patch, install, row

from plugin import catalog, upstream


def report(tmp_path: Path, monkeypatch):
    install(tmp_path, monkeypatch)
    entry = catalog.load(INSTANCE)
    return lambda: upstream.report(entry.id, entry.row, entry.issue_sha256, entry.fix_sha256)


def test_retries_transient_failures(tmp_path: Path, monkeypatch) -> None:
    fetch = report(tmp_path, monkeypatch)
    upstream.OPENER.failures = 2
    found = fetch()
    assert found.fix == gold_patch() and found.revision == "r" * 40 and len(upstream.OPENER.calls) == 3


def test_gives_up_with_a_plain_message(tmp_path: Path, monkeypatch) -> None:
    fetch = report(tmp_path, monkeypatch)
    upstream.OPENER.failures = 10
    with pytest.raises(RuntimeError, match=r"could not fetch the SWE-bench Verified rows: HTTP 503 \(after 4 tries\)"):
        fetch()


def test_finds_a_moved_row(tmp_path: Path, monkeypatch) -> None:
    fetch = report(tmp_path, monkeypatch)
    upstream.OPENER.offset = 230  # the dataset gained rows before it
    assert fetch().fix == gold_patch()
    assert any("offset=200&length=100" in url for url in upstream.OPENER.calls)


@pytest.mark.parametrize(("field", "words"), [("patch", "different fix"), ("problem_statement", "different bug report")])
def test_refuses_a_changed_row(tmp_path: Path, monkeypatch, field: str, words: str) -> None:
    fetch = report(tmp_path, monkeypatch)
    upstream.OPENER.row = {**row(), field: "something else"}
    with pytest.raises(RuntimeError, match=words):
        fetch()


def test_refuses_a_cut_row(tmp_path: Path, monkeypatch) -> None:
    fetch = report(tmp_path, monkeypatch)
    original = upstream.OPENER.__call__

    def cut(url, **options):
        response = original(url, **options)
        return upstream.Response(response.status, response.headers, response.body.replace(b'"truncated_cells": []', b'"truncated_cells": ["patch"]'))

    monkeypatch.setattr(upstream, "OPENER", cut)
    with pytest.raises(RuntimeError, match="cut row"):
        fetch()


def test_refuses_oversized_answers(monkeypatch) -> None:
    monkeypatch.setattr(upstream, "OPENER", lambda url, **options: upstream.Response(200, {}, b"x" * 11))
    with pytest.raises(RuntimeError, match="larger than this plugin accepts"):
        upstream.get("https://example.org/x", what="the thing", max_bytes=10, retries=())
