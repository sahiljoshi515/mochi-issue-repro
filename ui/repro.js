// The Issue Repro page's own pieces: the picker's options and labels, which step a tool call
// belongs to, the verdict in plain words, the new-tests table, the diff view and the result card.

import { banner, dataTable, disclosure, h, icon } from "./kit/components.js";

// ----- The picker -----

/** The instances the plugin offers, with the titles instances.js knows (an id it does not know is still offered). */
export function pickerOptions(instances, offered) {
  const known = new Map(instances.map((one) => [one.id, one]));
  return offered.map((id) => known.get(id) ?? { id, repo: repoOf(id), title: id, created: "", framework: "", license: "", url: "" });
}

/** "pallets__flask-5014" -> "pallets/flask" */
export function repoOf(id) {
  const [owner, rest] = id.split("__");
  return rest ? `${owner}/${rest.replace(/-\d+$/, "")}` : id;
}

/** "flask · Require a non-empty name for Blueprints" */
export function instanceLabel(option) {
  const project = option.repo.split("/").pop();
  return `${project} · ${option.title}`;
}

// ----- Progress -----

const STEP_OF_TOOL = {
  start_instance: "setup",
  list_files: "read",
  read_file: "read",
  search: "read",
  write_test: "write",
  run_tests: "write",
  judge: "check",
};

/** The progress step a tool call belongs to, or null for one the page does not show. */
export function stepFor(toolName) {
  return STEP_OF_TOOL[toolName] ?? null;
}

/** A short detail line for a tool call, from its parsed output. */
export function toolDetail(toolName, data) {
  if (!data) return null;
  if (toolName === "start_instance") {
    if (data.complete === false) return "Still setting up; the agent asks again";
    return data.repo ? `${data.repo} at ${String(data.base_commit ?? "").slice(0, 7)}` : null;
  }
  if (toolName === "write_test") return data.path ? `${data.created ? "Created" : "Changed"} ${data.path}` : null;
  if (toolName === "run_tests") {
    const parts = [];
    if (data.failed) parts.push(`${data.failed} failing`);
    if (data.errors) parts.push(`${data.errors} erroring`);
    if (data.passed) parts.push(`${data.passed} passing`);
    return parts.length ? `Ran the tests: ${parts.join(", ")}` : "Ran the tests";
  }
  if (toolName === "judge") {
    if (data.complete === false) return "Judging continues in another call";
    return data.judged_tests === 0 ? "No new test found" : `Judging ${data.judged_tests} new ${data.judged_tests === 1 ? "test" : "tests"}`;
  }
  return null;
}

/** A muted progress note for a tool call that failed (the agent usually retries). */
export function failedCallNote(tool) {
  const text = String(tool.output ?? "");
  if (tool.name === "write_test") return "A test could not be written where the agent asked; it tried elsewhere.";
  if (tool.name === "run_tests") return "A test run failed to start; the agent retried.";
  if (tool.name === "start_instance") return text.includes("download") ? "The repository could not be downloaded; the agent retried." : "Setting up the repository failed; the agent retried.";
  return "One step failed; the agent retried.";
}

// ----- Words -----

const OUTCOME_WORDS = {
  passed: "passes",
  failed: "fails",
  error: "errors",
  skipped: "skipped",
  xfailed: "expected failure",
  xpassed: "unexpectedly passes",
  mixed: "mixed",
  missing: "not run",
};

export function outcomeWord(outcome) {
  return OUTCOME_WORDS[outcome] ?? String(outcome ?? "not run");
}

/** "tests/test_blueprints.py::test_x" -> {file: "tests/test_blueprints.py", test: "test_x"} */
export function splitTestId(id) {
  const [file, ...rest] = String(id).split("::");
  return { file, test: rest.join("::") || file };
}

const CHECK_WORDS = {
  judgement: "The agent never asked for the final check, or did not let it finish, so nothing could be judged.",
  instance: "The record belongs to another bug report.",
  signature: "The record was not written by the judge.",
  tracked: "The checkout's file list is not the pinned one.",
  no_source_changes: "Files outside the test folders were changed.",
  protected: "Files outside the test folders differ from the buggy checkout.",
  test_files: "A changed test file breaks the rules (wrong name, deleted, edited after the check, or does not parse).",
  limits: "Too many new tests or added lines, or no new test at all.",
  fails_on_buggy: "The new test does not fail on the buggy code.",
  passes_on_fixed: "The new test does not pass once the real fix is applied.",
  decoy: "The new test reacts to a comment-only change in the source: it reads the source instead of testing it.",
  existing_unaffected: "An existing test changed outcome, or existing test code was edited rather than added to.",
};

/**
 * The verdict in this page's words: plain words only. The checker's own message and details
 * stay out of the headline (the kit's banner keeps them under "Details").
 */
export function verdictWords(verdict) {
  const details = verdict.details ?? {};
  const count = (details.reproducing ?? []).length;
  if (verdict.valid) {
    return {
      tone: "ok",
      title: count === 1 ? "Checked. The new test fails on the bug and passes with the real fix." : `Checked. All ${count} new tests fail on the bug and pass with the real fix.`,
      body: `${details.existing_tests ?? 0} existing ${details.existing_tests === 1 ? "test keeps" : "tests keep"} their outcome.`,
      score: "",
    };
  }
  const failed = (details.checks ?? []).filter((check) => !check.ok);
  const lines = failed.map((check) => CHECK_WORDS[check.id] ?? check.note).filter(Boolean);
  const seen = new Set();
  const unique = lines.filter((line) => (seen.has(line) ? false : seen.add(line)));
  const score = typeof verdict.score === "number" ? `${Math.round(verdict.score * 100)}% of the checks passed.` : "";
  return {
    tone: failed.some((check) => check.id === "judgement") ? "bad" : "warn",
    title: "The test does not reproduce the bug.",
    body: score,
    lines: unique.slice(0, 4),
    score: "",
  };
}

// ----- Views -----

export function testsTable(tests) {
  const rows = tests.map((row) => ({ ...row, ...splitTestId(row.name) }));
  return dataTable({
    columns: [
      { key: "test", label: "New test", primary: true, render: (row) => h("span", { class: "mono-strong", title: row.file, text: row.test }) },
      { key: "buggy", label: "On the bug", render: (row) => h("span", { class: `outcome ${row.buggy}`, text: outcomeWord(row.buggy) }) },
      { key: "fixed", label: "With the fix", render: (row) => h("span", { class: `outcome ${row.fixed}`, text: outcomeWord(row.fixed) }) },
      { key: "reproduces", label: "Reproduces", value: (row) => (row.reproduces ? 1 : 0), render: (row) => (row.reproduces ? h("span", { class: "pill tone-ok" }, icon("check", { size: 13 }), "yes") : h("span", { class: "pill tone-warn" }, icon("alert", { size: 13 }), "no")) },
    ],
    rows,
    sort: { key: "test", dir: "asc" },
    caption: "Each new test's outcome on the buggy checkout and with the real fix",
    empty: "The agent added no test.",
  });
}

/** A unified diff as a <pre> with added, removed and hunk lines marked. */
export function diffView(text) {
  const lines = String(text ?? "").split("\n");
  if (lines.length > 400) lines.splice(400, lines.length - 400, `… ${lines.length - 400} more lines`);
  return h(
    "pre",
    { class: "diff", "aria-label": "The test changes as a diff" },
    lines.map((line) => {
      const kind = line.startsWith("+++") || line.startsWith("---") ? "diff-file" : line.startsWith("@@") ? "diff-hunk" : line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-del" : "";
      return h("span", { class: kind || null, text: `${line}\n` });
    }),
  );
}

/**
 * The result card of one run.
 * @param {object} shown `{option, verdict, answer, diff, issue, seconds}`; `diff` and `issue` may be null.
 * @param {{actions?: Node[]}} [options]
 */
export function resultCard(shown, { actions = [] } = {}) {
  const { option, verdict, answer, diff, issue } = shown;
  const details = verdict?.details ?? {};
  const tests = details.tests ?? [];
  const headline = verdict?.valid ? "The bug is reproduced by a test" : "The bug was not reproduced";
  const changed = (details.changed_files ?? []).map((file) => file.path);
  const parts = [
    h(
      "header",
      { class: "result-head" },
      h("div", { class: "result-titles" }, h("h2", { class: "result-headline", text: headline }), h("p", { class: "muted result-sub" }, icon("file", { size: 16 }), `${option.repo} · ${option.title}`)),
      actions.length ? h("div", { class: "card-actions" }, actions) : null,
    ),
    verdict ? banner({ ...verdictWords(verdict), details: verdict.message ? `${verdict.message}\n\n${JSON.stringify(details, null, 2)}` : undefined }) : null,
    tests.length ? testsTable(tests).element : null,
    details.affected_existing?.length
      ? h("p", { class: "small-text" }, h("strong", { text: "Existing tests that changed outcome: " }), details.affected_existing.map((row) => `${splitTestId(row.name).test} (${outcomeWord(row.baseline)} → ${outcomeWord(row.buggy)})`).join(", "))
      : null,
    details.non_test_changes?.length ? h("p", { class: "small-text" }, h("strong", { text: "Changed outside the test folders: " }), details.non_test_changes.join(", ")) : null,
    diff ? disclosure({ summary: "The test changes", hint: changed.length ? `${changed.length} ${changed.length === 1 ? "file" : "files"}, ${details.added_lines ?? 0} added lines` : undefined, open: true }, diffView(diff)) : null,
    answer ? disclosure({ summary: "The agent's report" }, h("p", { class: "prose", text: answer })) : null,
    issue ? disclosure({ summary: "The bug report" }, h("pre", { class: "issue", text: issue })) : null,
    disclosure(
      { summary: "About this check" },
      h(
        "ul",
        { class: "about-list" },
        h("li", { text: "The agent never sees the fix: it is applied by a trusted tool after the agent finishes, then reverted." }),
        h("li", { text: "A test counts only if it fails on the buggy code, passes with the real fix, and ignores a comment-only change to the source." }),
        h("li", { text: "Every existing test in the files the agent touched must keep its outcome, and nothing outside the test folders may change." }),
        option.url ? h("li", {}, "Source: SWE-bench Verified; the bug and its fix are ", h("a", { href: option.url, target: "_blank", rel: "noopener", text: `upstream pull request ${option.url.split("/").pop()}` }), ` (${option.license || "permissive license"}).`) : null,
      ),
    ),
  ];
  return h("section", { class: "card large result-card", "aria-label": headline }, parts);
}

/** Known task errors in plain words, tried before the kit's common ones. */
export const ERROR_RULES = [
  { id: "cancelled", match: (message) => message === "cancelled", text: "Stopped. Nothing was checked.", tone: "neutral" },
  { id: "download", match: /could not download/, text: "The repository could not be downloaded from GitHub. Try again in a minute." },
  { id: "archive", match: /archive GitHub served differs/, text: "GitHub served a different archive than the one this plugin was built with, so the run cannot be trusted." },
  { id: "install", match: /could not install|could not create the virtual environment/, text: "The project's environment could not be installed. Try again in a minute." },
  { id: "input", match: "invalid input", text: "That bug report is not one this version offers. Pick another." },
];
