"""How good start_instance's proposed look-up is, over the catalog, from the build's cached archives (no
set-up, no network when the archives are cached): for each offered instance, whether the first related
test module is the one the gold (SWE-bench's own test, rewritten) went into, whether it is among the
proposed ones, and whether the first definition, or any, is in a file the upstream fix changes.

    uv run --frozen python -m plugin.tools_dev.plan_check [--only ids...] [--out FILE]

Development only: it reads ~/mochi-dev/runs/issue-repro/build/ (oracle/, dataset.json, tarballs/)."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from plugin import catalog
from plugin.common import is_protected, is_under
from plugin.repo import definitions_from, related_from
from plugin.tools_dev.oracle import tarball_bytes
from plugin.tools_dev.shared import BUILD, read_json


def archive(repo: str, commit: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Every file path of the archive, and the text of its Python files."""
    names: list[str] = []
    texts: list[tuple[str, str]] = []
    with tarfile.open(fileobj=io.BytesIO(tarball_bytes(repo, commit))) as tar:
        for member in tar:
            if not member.isfile():
                continue
            name = member.name.split("/", 1)[-1]
            names.append(name)
            if name.endswith(".py"):
                try:
                    texts.append((name, tar.extractfile(member).read().decode("utf-8")))
                except UnicodeDecodeError:
                    continue
    return names, texts


def check(instance_id: str) -> dict:
    rows = read_json(BUILD / "dataset.json")["rows"]
    instance = catalog.load(instance_id)
    gold = read_json(BUILD / "oracle" / f"{instance_id}.json")["gold"]
    _, texts = archive(instance.repo, rows[instance_id]["base_commit"])
    issue = catalog.issue_text(instance)
    sources = sorted((name, text) for name, text in texts if is_protected(name, instance.test_dirs))
    found = definitions_from(sources, issue)
    files = [item.split(":", 1)[0] for item in found]
    modules = sorted((name, text) for name, text in texts if is_under(name, instance.test_dirs))
    related = related_from(modules, instance.test_dirs, issue, globs=instance.env.test_globs, definition_file=files[0] if files else "")
    return {
        "repo": instance.repo,
        "gold": gold["path"],
        "related": related,
        "related_first": bool(related) and related[0] == gold["path"],
        "related_any": gold["path"] in related,
        "related_none": not related,
        "definitions": found,
        "definition_first": bool(files) and files[0] in instance.fix_files,
        "definition_any": any(file in instance.fix_files for file in files),
        "definition_none": not found,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--out", default=str(BUILD / "plan-check.json"))
    parser.add_argument("--jobs", type=int, default=6)
    args = parser.parse_args(argv)
    chosen = [key for key in sorted(catalog.catalog()["offered"]) if not args.only or key in args.only]
    with ProcessPoolExecutor(args.jobs) as pool:
        results = dict(zip(chosen, pool.map(check, chosen)))
    Path(args.out).write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    totals: dict[str, Counter] = {}
    for value in results.values():
        for scope in (value["repo"], "all"):
            counts = totals.setdefault(scope, Counter())
            counts["n"] += 1
            for name in ("related_first", "related_any", "related_none", "definition_first", "definition_any", "definition_none"):
                counts[name] += int(value[name])
    for scope, counts in sorted(totals.items(), key=lambda item: -item[1]["n"]):
        print(f"{scope:22} n={counts['n']:3}  related first {counts['related_first']:3} any {counts['related_any']:3} none {counts['related_none']:3}"
              f"  definition first {counts['definition_first']:3} any {counts['definition_any']:3} none {counts['definition_none']:3}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
