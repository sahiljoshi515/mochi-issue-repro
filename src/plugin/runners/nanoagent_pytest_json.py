"""A pytest plugin that records every test's outcome in a JSON file.

Loaded with ``-p nanoagent_pytest_json`` (the module is copied into the instance's virtual
environment at set-up). It writes ``{"outcomes": {node id: outcome}, "collection_errors": [node
ids], "exit_status": int}`` to the file named by ``NANOAGENT_PYTEST_JSON`` when the session ends.
Outcomes are ``passed``, ``failed``, ``error`` (a failing setup or teardown), ``skipped``,
``xfailed`` and ``xpassed``; a module that fails to import is a collection error.

Pure standard library, so it runs under every pytest from 6 on.
"""

import json
import os

ENV = "NANOAGENT_PYTEST_JSON"
OUTCOMES = {}
COLLECTION_ERRORS = []


def pytest_runtest_logreport(report):
    nodeid = report.nodeid
    xfail = hasattr(report, "wasxfail")
    if report.when == "setup":
        if report.failed:
            OUTCOMES[nodeid] = "error"
        elif report.skipped:
            OUTCOMES[nodeid] = "xfailed" if xfail else "skipped"
        return
    if report.when == "call":
        if xfail:
            OUTCOMES[nodeid] = "xfailed" if report.skipped else "xpassed" if report.passed else "failed"
        else:
            OUTCOMES[nodeid] = report.outcome
        return
    if report.when == "teardown" and report.failed and OUTCOMES.get(nodeid) == "passed":
        OUTCOMES[nodeid] = "error"


def pytest_collectreport(report):
    if report.failed:
        COLLECTION_ERRORS.append(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get(ENV)
    if not path:
        return
    record = {
        "outcomes": OUTCOMES,
        "collection_errors": COLLECTION_ERRORS,
        "exit_status": int(exitstatus),
    }
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(record, stream, indent=1, sort_keys=True)
