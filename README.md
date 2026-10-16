# Issue Repro

A `nanoagent.plugin/v1` plugin, created by `nanoagent plugin new` with the
structure of NanoAgent's reference plugin, `plugins/arxiv-source`. Its task,
`reproduce-issue`, hands an agent a real, public bug report from a well-known
Python project, checked out at the commit that had the bug, and asks for a
minimal test that fails because of that bug, passes once the project's actual
fix is applied, and leaves the existing tests unaffected. The fix never enters
the agent's workspace: the trusted `judge` tool applies it in place and reverts
it, and the verifier only reads what the judge recorded.

## Tools

| Tool | Does | Code |
|---|---|---|
| `pin_instance` | The task's reference, never the agent's: downloads the buggy commit into its own scratch workspace and pins the list of the checkout's files, the hash of every protected file, the fix's digest and the limits | `src/plugin/repo.py` |
| `start_instance` | Sets the instance up in six stages (download, extract, git baseline, environment, pinned install, finish), each recorded in `.judge/setup-progress.json`: a call past its 140 s budget answers `complete: false` and the next call carries on. The checkout goes to `issue-repro/<instance>/repo/`; the environment, the downloaded archive, the subprocess home and the run records go to a scratch folder outside the workspace (see Layout) and are rebuilt from the pins whenever a later process finds them missing. Returns the bug report, the test folders, how tests are named and up to 10 existing test modules whose names match words of the report. Once set up, every call returns the same answer | `src/plugin/repo.py` |
| `list_files` | One folder of the repository, up to 500 entries | `src/plugin/files.py` |
| `read_file` | Up to 200 lines of one file | `src/plugin/files.py` |
| `search` | A regular expression over the files a glob selects, up to 50 hits | `src/plugin/files.py` |
| `write_test` | Creates, appends to or replaces a `test*.py` / `tests.py` file inside a test folder, at most 64 KB; refuses `conftest.py`, `__init__.py`, configuration files and anything outside the test folders | `src/plugin/files.py` |
| `run_tests` | Runs up to 20 test files or single tests (`tests/test_x.py::TestClass::test_name`) on the buggy checkout, 120 s at most, and returns the outcome counts, the failing tests and the last lines of output | `src/plugin/testing.py` |
| `judge` | Records what changed and how the changed tests behave: pristine (baseline), on the buggy checkout, with the fix applied, and on a decoy, in stages recorded in `.judge/progress.json` (a call past its budget answers `complete: false`; the next call resumes, and first undoes anything a cut-short stage left in the tree); writes `.judge/judgement.json` and tells the agent only that it recorded, which files changed and how many tests it judged | `src/plugin/judge.py` |

**Where files go.** The host copies a run's workspace into every later run
through an API that refuses files over 10 MB, so the workspace holds only the
checkout (`issue-repro/<instance>/repo/`, one commit, loose git objects, no
automatic packing) and the judge's folder (`.judge/`: `tracked.txt`,
`ready.json`, `issue.md`, progress files, `judgement.json`, `tests.diff`).
The virtual environment, the downloaded archive (deleted after extraction),
the subprocess home and the run records live in
`<temp dir>/nanoagent-issue-repro-<sha256 of the workspace path>/<instance>/`
(the sandbox home on the macOS sandbox, `/tmp` on the hosted runner); a
marker there names the checkout and the pins it serves, and `start_instance`,
`run_tests` and `judge` rebuild it when it is missing, inside their budget.
No file over 8 MB is written into the workspace: the archive's members are
checked before extraction, the checkout and `.git` after, and tests are
capped at 64 KB. Scratch folders of other workspaces untouched for a day are
removed.

Every path an agent passes is relative to the repository root. Tool outputs
are compact (reads of at most 200 lines and 8 KB, 50 search hits of at most
200 characters, 60-line output tails of at most 200 characters, at most 30
top-level entries, the bug report cut to 6 000 characters, and `write_test`
never echoes content) so a whole task fits a small context; every call keeps
inside a 140 s budget and the two long tools resume across calls.

### The task

`reproduce-issue` takes one input, the instance id. NanoAgent first runs
`pin_instance` in a throwaway workspace and pins its output. The agent then
works with `start_instance`, the three read tools, `write_test`, `run_tests`
and `judge`, in a workspace of its own, and reports. Finally `verify_task`
reads the workspace and the pin.

Tests run in a clean subprocess environment (no inherited `PYTHONPATH`,
`PYTEST_*` or `UV_*` settings, `TZ=UTC`, `PYTHONHASHSEED=0`, no bytecode)
through two runners in `src/plugin/runners/`: a pytest plugin that records
every test's outcome (`passed`, `failed`, `error`, `skipped`, `xfailed`,
`xpassed`, and collection errors) in a JSON file, loaded with
`-p nanoagent_pytest_json -p no:cacheprovider --continue-on-collection-errors`;
and a Django adapter that turns file-style test ids into the labels
`tests/runtests.py` takes, runs them with `--settings=test_sqlite` and records
outcomes through a `TextTestResult` subclass. Both are copied into the
instance's environment at set-up.

### Instances

Twelve bugs from SWE-bench Verified, chosen empirically on this plugin's own
interpreter (CPython 3.12, the one uv gives the plugin): the archive download,
virtual environment and install take under 90 s (under 30 s here), the test
file the upstream fix came with runs in under 3 s, and the upstream test
reproduces: it fails on the buggy checkout and passes with the fix, with the
other tests in its file unaffected. Set-up times below were measured on a
slow link (10 MB Django archives at about 0.7 MB/s); the test-run time is the
slowest of three runs of the upstream test file.

| Instance | Repository | Bug report | Runner | Test folder | Set-up s | Test run s |
|---|---|---|---|---|---|---|
| `django__django-16429` | django/django | timesince() raises TypeError with USE_TZ=True and >1 month interval | django | `tests` | 21 | 0.4 |
| `django__django-16485` | django/django | floatformat() crashes on "0.00" | django | `tests` | 20 | 0.4 |
| `django__django-16527` | django/django | "show_save_as_new" in admin can add without this permission | django | `tests` | 22 | 0.8 |
| `django__django-16642` | django/django | Improper guessing of Mime Type for "br" and "Z" file types | django | `tests` | 25 | 0.5 |
| `django__django-17029` | django/django | Apps.clear_cache() does not clear get_swappable_settings_name cache | django | `tests` | 24 | 0.4 |
| `pallets__flask-5014` | pallets/flask | Require a non-empty name for Blueprints | pytest | `tests` | 2 | 0.4 |
| `pytest-dev__pytest-10356` | pytest-dev/pytest | Consider MRO when obtaining marks for classes | pytest | `testing` | 3 | 1.5 |
| `sphinx-doc__sphinx-11445` | sphinx-doc/sphinx | Using rst_prolog removes top level headings containing a domain directive | pytest | `tests` | 13 | 1.3 |
| `sympy__sympy-24213` | sympy/sympy | collect_factor_and_dimension does not detect equivalent dimensions in addition | pytest | `sympy/physics/units/tests` | 15 | 1.1 |
| `sympy__sympy-24443` | sympy/sympy | `_check_homomorphism` is broken on PermutationGroups | pytest | `sympy/combinatorics/tests` | 15 | 1.1 |
| `sympy__sympy-24539` | sympy/sympy | `PolyElement.as_expr()` not accepting symbols | pytest | `sympy/polys/tests` | 12 | 1.2 |
| `sympy__sympy-24562` | sympy/sympy | Rational calc value error | pytest | `sympy/core/tests` | 14 | 2.2 |

Each instance lives in `src/plugin/instances/<instance>/`: `instance.json`
(repository, commit, archive URL, framework, test folders, the folders put on
the environment's path instead of installing the project, post-setup files,
pinned digests, timings, source and license), `issue.md` (the bug report),
`requirements.txt` (`==` pins of every dependency, recorded from a working
environment on Python 3.12 and installed with `--no-deps`), `gold.patch` (the
upstream fix, read by the judge alone) and `gold_test.patch` (the upstream
test, used only by this plugin's own tests and the build script). The patches
sit in the plugin package, outside the agent's workspace, because the task is
to reproduce the bug, not to read the fix.

`src/plugin/tools_dev/build_instances.py` builds them from a local copy of
the dataset: it downloads each archive, resolves a per-repository recipe of
loose requirements and freezes them, checks every pin has a wheel for Linux
x86_64 and macOS arm64 on Python 3.12, sets the environment up exactly as
`start_instance` does, proves the upstream test reproduces, and drops any
instance that fails a step. Candidates dropped on Python 3.12:
`sympy__sympy-24661` (two parser tests fail even with the fix) and
`pytest-dev__pytest-10051` (`test_change_level_undo` fails even with the fix).
Flask's and pytest's own pytest configuration turns every warning into an
error, so their instances run with `-W ignore::DeprecationWarning`: Python
3.12's deprecations are not the bug under test.

### Data and licenses

The bug reports, buggy commits, fixes and upstream tests come from
[SWE-bench Verified](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified)
(MIT license; a human-validated subset of
[SWE-bench](https://github.com/SWE-bench/SWE-bench)). The issue text, the code
and the patches are those of the upstream open-source projects, all under
permissive licenses; nothing under a copyleft license is used (the dataset's
pylint instances were left out). Each `instance.json` records its
`pull_request_url`, `commit_url`, `tarball_url` and `license`.

| Repository | License | Instances | Upstream commits |
|---|---|---|---|
| [django/django](https://github.com/django/django) | [BSD-3-Clause](https://github.com/django/django/blob/main/LICENSE) | 16429, 16485, 16527, 16642, 17029 | [6c86495](https://github.com/django/django/commit/6c86495bcee22eac19d7fb040b2988b830707cbd), [39f8376](https://github.com/django/django/commit/39f83765e12b0e5d260b7939fc3fe281d879b279), [bd366ca](https://github.com/django/django/commit/bd366ca2aeffa869b7dbc0b0aa01caea75e6dc31), [fbe8501](https://github.com/django/django/commit/fbe850106b2e4b85f838219cb9e1df95fba6c164), [953f29f](https://github.com/django/django/commit/953f29f700a60fc09b08b2c2270c12c447490c6a) |
| [pallets/flask](https://github.com/pallets/flask) | [BSD-3-Clause](https://github.com/pallets/flask/blob/main/LICENSE.txt) | 5014 | [7ee9ceb](https://github.com/pallets/flask/commit/7ee9ceb71e868944a46e1ff00b506772a53a4f1d) |
| [pytest-dev/pytest](https://github.com/pytest-dev/pytest) | [MIT](https://github.com/pytest-dev/pytest/blob/main/LICENSE) | 10356 | [3c15349](https://github.com/pytest-dev/pytest/commit/3c1534944cbd34e8a41bc9e76818018fadefc9a1) |
| [sphinx-doc/sphinx](https://github.com/sphinx-doc/sphinx) | [BSD-2-Clause](https://github.com/sphinx-doc/sphinx/blob/master/LICENSE.rst) | 11445 | [71db08c](https://github.com/sphinx-doc/sphinx/commit/71db08c05197545944949d5aa76cd340e7143627) |
| [sympy/sympy](https://github.com/sympy/sympy) | [BSD-3-Clause](https://github.com/sympy/sympy/blob/master/LICENSE) | 24213, 24443, 24539, 24562 | [e8c22f6](https://github.com/sympy/sympy/commit/e8c22f6eac7314be8d92590bfff92ced79ee03e2), [809c53c](https://github.com/sympy/sympy/commit/809c53c077485ca48a206cee78340389cb83b7f1), [193e382](https://github.com/sympy/sympy/commit/193e3825645d93c73e31cdceb6d742cc6919624d), [b1cb676](https://github.com/sympy/sympy/commit/b1cb676cf92dd1a48365b731979833375b188bf2) |

The archives are fetched from `codeload.github.com` at run time (the plugin
ships no project source); the pinned requirements come from `pypi.org` and
`files.pythonhosted.org`. Instance environments are created with
`uv venv --python <the plugin's own interpreter>` and never download a Python.

### Judge and verifier

`judge` runs `git status` against the pristine commit and splits the changes
into test files (inside a test folder, never a protected name) and everything
else. It finds the new tests by comparing the `test*` functions and methods of
each changed file with its committed version (`git show HEAD:<path>`, parsed
with `ast`), and records whether every statement of the committed module is
still there, unchanged and in order (a module or class may only gain
statements: an existing test rewritten, neutered or removed is a change, a
new import, function, class or method is an addition). Then, unless something
outside the test folders changed, it runs:

1. **baseline**: the committed versions of the changed files, restored for the
   run and put back afterwards (the agent's versions are copied aside on disk
   first, so a call cut short mid-run can put them back);
2. **buggy**: the changed test files as they are, on the buggy checkout;
3. **fixed**: `gold.patch` applied in place, the new tests alone, then
   `git apply -R`;
4. **decoy**: a comment-only line appended to each source file the fix
   touches, the new tests alone, then the files restored. A test that reads
   the source (its hash, its modification time) instead of exercising it
   behaves differently here.

After every revert it checks that the test files and the protected tree are
back to what they were. The judgement holds the instance, the fix's digest,
the hash of the file list and of the protected tree, every changed test file
with its sha256 and added lines, the non-test changes, the new test ids and
the four outcome maps, and a signature: sha256 of a key derived from the fix
(returned by the pin, never written to the workspace) and the canonical
record. `judge` also writes `.judge/tests.diff` for the page.

A judgement carries `complete: true`; the verifier refuses anything else, and
a run that stops before `judge` gets the message `no judgement: call judge
last`.

`verify_task` (`verifier/judge.py`) only reads files: it recomputes the hash of
`.judge/tracked.txt` and the tree hash of every protected file and compares
them with the pin, checks the judgement's signature, instance and fix digest,
that nothing outside the test folders changed (no edit, no new file), that
every changed test file is a test module whose sha256 still matches the
judgement, that there are 1 to 5 new tests and at most 150 added lines, that
every new test fails or errors on the buggy checkout (not a collection error,
not a skip or xfail), passes with the fix, and has the same outcomes on the
decoy, that the committed code of every changed test module is preserved (only
additions), and that every existing test of the changed files keeps its
baseline outcome. The score is 1.0 when valid, otherwise the share of the
twelve checks that held. `details` lists every new test with its three outcomes, the
reproducing and non-reproducing ones, affected existing tests, changed files
and added lines, and each check.

The verifier's own tests (`tests/test_verifier.py`, `tests/test_judge.py`)
cover each adversarial case: source edited or added behind the tools, an
existing test weakened, neutered, deleted or renamed, an always-failing test, a test
that passes on the buggy checkout, a syntax or collection error, skip and
xfail games, source-hash sniffing, `conftest.py` / `__init__.py` /
configuration files, too many tests or lines, a forged or edited judgement,
an edit after the judge ran, a judgement for another instance, and no judge
call at all.

### Limitations

- **Mochi's hosted runner cannot finish this task.** The hosted NanoAgent
  caps every run at 6 steps, 2 048 output tokens per completion and $0.10,
  and members cannot raise those. A reproduction needs at least
  `start_instance` → `read_file` → `write_test` → `run_tests` → `judge` and
  a report, and usually several reads and runs. The plugin is meant for a
  runner with a higher step limit: the member's own computer running Mochi
  Lab, or NanoAgent locally. The tools are still step-frugal (`start_instance`
  returns the report and the related test modules in one answer) so that a
  strong model can finish in five steps when it goes straight to the point.
- **No OS sandbox on the hosted runner.** There the plugin runs with its own
  privileges and so does every test the agent writes, since tests are code.
  The judge and verifier design (the protected-tree digest pinned before the
  agent runs, the baseline run, the decoy run, the hash-bound and signed
  judgement) covers tampering with the repository and the judgement; a test
  that rewrote the plugin's own files, its instances or its verifier could
  not be detected by the plugin itself. The desktop and sandboxed hosts make
  the plugin folder read-only; the hosted runner does not. This is said
  plainly rather than worked around.
- A test could in principle locate the plugin's installed package and read
  `gold.patch`, or test for the fix's exact wording after guessing it; the
  decoy catches hash and timestamp sniffing, not that. Tool outputs never
  print the plugin's path.
- The instances are pinned to Python 3.12 (`requires-python = ">=3.12,<3.13"`),
  the interpreter the pins were recorded on; a 2022 pytest checkout and a
  2023 Sphinx checkout would not survive a newer interpreter.
- Django's full test package is a test folder, so any `test*.py` under
  `tests/<app>/` may be written; `tests/runtests.py`, `tests/test_sqlite.py`,
  `conftest.py` and `__init__.py` stay protected everywhere.
- Each judge run is cut off at 60 s (whole files) or 45 s (the new tests
  alone); a changed test module that takes longer than that fails the task.
  The judge resumes across calls, so slow but bounded runs still fit.

## Layout

```text
.
├── nanoagent.yaml   # manifest (a slimconfig ManifestConfig): id, runtime, permissions, tools, tasks
├── contract.py      # each tool's and task's typed input and output: slimconfig Output classes
├── README.md
├── LICENSE
├── pyproject.toml
├── uv.lock
├── .gitignore
├── .env             # environment variable NAMEs this plugin needs (none here)
├── run.sh           # exits 0 when this environment can run the plugin
├── src/plugin/      # the MCP server (__main__.py, its IMPLEMENTATIONS), common.py, repo.py (layout, set-up, pin), files.py, testing.py, judge.py
│   ├── runners/     # the pytest JSON plugin and the Django adapter, copied into each instance's environment
│   ├── instances/   # one folder per instance: instance.json, issue.md, requirements.txt, gold.patch, gold_test.patch
│   └── tools_dev/   # build_instances.py (development only)
├── tests/           # offline tests on a synthetic instance; network tests behind NANOAGENT_NETWORK=1; cases/ for the harness
├── ui/              # the page: app.js, repro.js (its logic), instances.js (generated), app.css
├── product/         # product.yaml and icon.svg
└── verifier/        # deterministic verifier package: checks.py, instance.py, files.py, write.py, runs.py, judge.py
```

`contract.py` types every value: the server builds each call's input into its
class and checks its output against its own, and NanoAgent and the verifier
get the same classes. `verifier/` imports only the standard library and
`contract`.

## Develop and run

```bash
uv sync --extra dev
uv run pytest                      # offline: synthetic instance, runners, verifier, MCP schemas
NANOAGENT_NETWORK=1 uv run pytest  # also the real flask instance end to end (GitHub + PyPI)
uv run python src/plugin/tools_dev/build_instances.py <swebench_verified.json> <build dir> [instance ids]
```

From the NanoAgent repository root:

```bash
.venv/bin/nanoagent plugin inspect <this folder>
```

The harness cases under `tests/cases/` script a whole task through NanoAgent's
runner: `gold-<instance>.json` (valid, score 1.0) and `wrong-*.json` (each
refused with its message).
