"""Tabulate real-model rehearsals (the course harness's app_task.py runs) from their own files: for each run
folder under ~/mochi-dev/runs/app/issue-repro/, the instance, the limits, the plugin's tool calls before submit,
the model replies, the seconds, the tokens and cost (summed from the run's model requests, so a run that ended
without a submission counts too) and the verdict or the error.

    uv run --frozen python -m plugin.tools_dev.rehearsals [--prefix LABEL_PREFIX ...] [--json OUT]

Development only: it reads the run folders, nothing else."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

RUNS = Path.home() / "mochi-dev" / "runs" / "app" / "issue-repro"


def tally(folder: Path) -> dict | None:
    events_file, summary_file = folder / "events.jsonl", folder / "summary.json"
    if not events_file.is_file() or not summary_file.is_file():
        return None
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    calls, replies, usage, cost, submitted, instance = [], 0, {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0}, 0.0, False, ""
    for line in events_file.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event["type"] == "task.tool":
            if event["name"] == "submit":
                submitted = True
            else:
                calls.append((event["name"], bool(event.get("isError"))))
                if event["name"] == "start_instance":
                    instance = instance or event["arguments"].get("instance", "")
        elif event["type"] == "task.graph" and event.get("op") == "update" and isinstance(event.get("set"), dict):
            for call in event["set"].get("modelCalls") or []:
                replies += 1
                for key in usage:
                    usage[key] += int((call.get("usage") or {}).get(key) or 0)
                cost += float(call.get("cost") or 0.0)
    verdict = summary.get("verdict") or {}
    limits = summary.get("limits") or {}
    return {
        "label": folder.name,
        "instance": instance or (summary.get("arguments") or {}).get("instance", ""),
        "limits": f"{limits.get('max_steps', 6)}/{limits.get('max_tokens', 2048)}",
        "tool_calls": len(calls),
        "refused": sum(1 for _, error in calls if error),
        "replies": replies,
        "seconds": summary.get("seconds"),
        "tokens": usage["prompt_tokens"] + usage["completion_tokens"],
        "reasoning": usage["reasoning_tokens"],
        "cost": round(cost, 5),
        "submitted": submitted,
        "valid": verdict.get("valid"),
        "score": verdict.get("score"),
        "outcome": verdict.get("message") or summary.get("error") or "",
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", nargs="*", default=[])
    parser.add_argument("--json", default="")
    args = parser.parse_args(argv)
    rows = [row for folder in sorted(RUNS.iterdir()) if folder.is_dir() and (not args.prefix or folder.name.startswith(tuple(args.prefix))) for row in [tally(folder)] if row]
    print("| label | instance | limits | calls (refused) | replies | s | tokens | cost $ | verdict |")
    print("|---|---|---|---|---|---|---|---|---|")
    for row in rows:
        verdict = f"valid {row['score']}" if row["valid"] else (f"invalid {row['score']}: {row['outcome'][:90]}" if row["valid"] is False else f"no submission: {row['outcome'][:70]}")
        print(f"| {row['label']} | {row['instance']} | {row['limits']} | {row['tool_calls']} ({row['refused']}) | {row['replies']} | {row['seconds']} | {row['tokens']} | {row['cost']} | {verdict} |")
    valid = sum(1 for row in rows if row["valid"])
    print(f"\n{len(rows)} runs: {valid} valid, {sum(1 for row in rows if row['valid'] is False)} invalid, {sum(1 for row in rows if row['valid'] is None)} without a submission; ${sum(row['cost'] for row in rows):.4f}")
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
