"""The fit tags under the task's reply plan (0.3.0: the look-up, the write's run, a whole-module run_tests
beside the judge): re-tag the offered instances of src/plugin/data/catalog.json from new timings, keeping
everything else, and rewrite the README's catalog numbers.

    uv run --frozen python -m plugin.tools_dev.refit --loaded <pass>-runs --alone <pass>-runs [--write]

``--loaded`` is a gold pass run several at a time: since load only lengthens a run, an instance within the
hosted limits there is within them alone. Every other instance must be in ``--alone`` (a timing pass, one
case at a time), which decides it. Timings go to build/harness/fit-v07.json; the catalog changes only with
``--write``."""

from __future__ import annotations

import argparse
import sys
import time

from plugin.tools_dev.harness_runs import timings_of
from plugin.tools_dev.make_catalog import HOSTED, fit_of, write_readme_numbers
from plugin.tools_dev.shared import BUILD, DATA, log, read_json, write_json

FIT_V07 = BUILD / "harness" / "fit-v07.json"


def within(timing: dict) -> bool:
    return timing["tool_s"] <= HOSTED["tool_s"] and timing["setup_s"] <= HOSTED["setup_s"] and timing["judge_s"] <= HOSTED["judge_s"] and timing["single_calls"]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--loaded", nargs="*", default=[])
    parser.add_argument("--alone", nargs="*", default=[])
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    timings: dict[str, dict] = {}
    for name in args.loaded:
        for case in sorted((BUILD / "harness" / name).iterdir()):
            timing = timings_of(case) if case.is_dir() else None
            if timing and within(timing):
                timings[case.name] = {**timing, "measured": f"{name} (several at a time)"}
    for name in args.alone:
        for case in sorted((BUILD / "harness" / name).iterdir()):
            timing = timings_of(case) if case.is_dir() else None
            if timing and case.name not in timings:
                timings[case.name] = {**timing, "measured": f"{name} (one at a time)"}
    write_json(FIT_V07, timings)
    data = read_json(DATA / "catalog.json")
    offered = data["offered"]
    missing = sorted(set(offered) - set(timings))
    moved = []
    for instance, entry in offered.items():
        fit, note = fit_of(timings.get(instance))
        if fit != entry["fit"]:
            moved.append(f"{instance}: {entry['fit']} -> {fit} ({timings.get(instance, {}).get('tool_s')} s)")
        entry["fit"], entry["fit_note"] = fit, note
    hosted = sum(1 for entry in offered.values() if entry["fit"] == "hosted")
    log(f"{len(timings)} timed, {len(missing)} not timed ({', '.join(missing[:10])}); {hosted} of {len(offered)} hosted")
    for line in moved:
        log(f"  {line}")
    if args.write:
        data.setdefault("built", {})["refit"] = {"plugin": "0.3.0", "at": time.strftime("%Y-%m-%d"), "timings": FIT_V07.name, "hosted": hosted}
        write_json(DATA / "catalog.json", data)
        write_readme_numbers(offered, data["rejected"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
