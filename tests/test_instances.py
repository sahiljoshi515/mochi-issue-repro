"""The shipped instances, the contract's InstanceId and the page's picker data agree."""

from __future__ import annotations

import json
import re
from pathlib import Path

from contract import InstanceId
from plugin import instances

ROOT = Path(__file__).resolve().parents[1]


def test_contract_and_picker_list_exactly_the_shipped_instances() -> None:
    shipped = instances.available()
    assert len(shipped) == 12
    assert {member.value for member in InstanceId} == set(shipped)
    picker = json.loads(re.search(r"export const INSTANCES = (\[.*?\]);", (ROOT / "ui" / "instances.js").read_text(), re.DOTALL).group(1))
    assert [row["id"] for row in picker] == shipped


def test_every_instance_is_complete_and_permissively_licensed() -> None:
    for instance_id in instances.available():
        instance = instances.load(instance_id)
        for name in ("instance.json", "issue.md", "requirements.txt", "gold.patch", "gold_test.patch"):
            assert (instance.folder / name).is_file(), f"{instance_id}: missing {name}"
        data = instance.data
        assert data["license"]["name"] in ("BSD-3-Clause", "BSD-2-Clause", "MIT") and "pylint" not in instance.repo
        assert data["dataset"]["name"] == "SWE-bench Verified" and data["pull_request_url"].startswith("https://github.com/")
        assert instance.framework in ("pytest", "django") and instance.test_dirs and instance.gold_files
        assert data["fail_to_pass"] and data["timings"]["setup_s"] + data["timings"]["download_s"] < 90
        assert all("==" in line for line in instance.requirements.read_text().splitlines() if line.strip())
