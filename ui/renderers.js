// How this plugin's page draws the reproduce-issue task's output, a ReproductionOutput: the issue and
// the agent's claim, then the verdict's own record (verdict.details): the twenty checks, each new test's
// outcome in every judged run, the test diff, and where the bug report and the fix came from.
import { dataTable, disclosure, h, icon, plural, statusPill } from "./kit/components.js";

const RUNS = [
  ["buggy_1", "Buggy"],
  ["buggy_2", "Buggy again"],
  ["fixed_1", "Fixed"],
  ["fixed_2", "Fixed again"],
  ["decoy", "Buggy + comments"],
  ["decoy_fixed", "Fixed + comments"],
];
const TONE = { passed: "ok", failed: "bad", error: "bad", missing: "neutral", mixed: "warn", skipped: "warn", xfailed: "warn", xpassed: "warn" };
const MAX_DIFF_LINES = 150;

/** The test's own name, without its file: "Class::test_name". */
function shortName(test) {
  const parts = String(test).split("::");
  return parts.length > 1 ? parts.slice(1).join("::") : String(test);
}

/** A function's cases share an outcome, or some failed and the rest passed as controls ("1 of 4 failed"). */
const outcomePill = (outcome) => statusPill(outcome ?? "missing", TONE[outcome] ?? (/ of \d+ failed$/.test(String(outcome)) ? "bad" : "neutral"));

/** One line per check: a mark, the constraint, and why it failed. */
function checksList(constraints) {
  return h(
    "ol",
    { class: "repro-checks" },
    constraints.map((row) => {
      const mark = row.ok === true ? icon("check", { size: 14, label: "Holds" }) : row.ok === false ? icon("error", { size: 14, label: "Fails" }) : h("span", { class: "muted", text: "–" });
      return h(
        "li",
        { class: row.ok === true ? "check ok" : row.ok === false ? "check bad" : "check skipped" },
        mark,
        h("span", { text: row.constraint }),
        row.ok === false && row.note ? h("span", { class: "check-note", text: row.note }) : null,
      );
    }),
  );
}

function testsTable(tests) {
  return dataTable({
    caption: "New tests in every judged run",
    rows: tests,
    limit: 10,
    empty: "No new test was judged.",
    columns: [
      { key: "name", label: "Test", primary: true, value: (row) => row.name, render: (row) => h("span", { class: "repro-test", title: row.name, text: shortName(row.name) }) },
      ...RUNS.map(([key, label]) => ({ key, label, sortable: false, value: (row) => row[key], render: (row) => outcomePill(row[key]) })),
      { key: "crash", label: "Fails with", sortable: false, value: (row) => (row.crash ?? []).join(", "), render: (row) => h("span", { class: "small-text", text: (row.crash ?? []).join(", ") || "—" }) },
    ],
  }).element;
}

/** A unified diff, its added and removed lines marked. */
function diffView(text) {
  const lines = String(text).split("\n").slice(0, MAX_DIFF_LINES);
  return h(
    "pre",
    { class: "repro-diff" },
    lines.map((line) => h("span", { class: line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : "", text: `${line}\n` })),
  );
}

function provenance(details) {
  const source = details.provenance;
  if (!source) return null;
  const short = (value) => String(value ?? "").slice(0, 12);
  return h(
    "p",
    { class: "small-text muted repro-source" },
    `Bug report and fix from ${source.dataset} (revision ${short(source.revision)}), checked by sha256 (fix ${short(source.fix_sha256)}); buggy commit ${short(source.base_commit)}. `,
    source.pull_request ? h("a", { href: source.pull_request, target: "_blank", rel: "noopener noreferrer", text: "The upstream pull request" }) : null,
  );
}

function reproduction(output, { verdict }) {
  const details = verdict?.details ?? {};
  const constraints = details.constraints ?? [];
  const held = constraints.filter((row) => row.ok === true).length;
  const tests = details.tests ?? [];
  return h(
    "div",
    { class: "repro" },
    h(
      "div",
      { class: "repro-head" },
      icon("file", { size: 16 }),
      h("strong", { text: output.instance }),
      details.fit ? statusPill(details.fit === "hosted" ? "Fits a hosted run" : "Local runner", details.fit === "hosted" ? "ok" : "info") : null,
    ),
    h("p", { class: "repro-claim", text: output.claim }),
    h("p", { class: "small-text" }, `${plural(output.tests.length, "new test")} in ${output.files.join(", ") || "no file"}.`),
    constraints.length ? h("div", { class: "repro-section" }, h("h4", { text: `Checks: ${held} of ${constraints.length} hold` }), checksList(constraints)) : null,
    tests.length ? testsTable(tests) : null,
    details.tests_diff ? disclosure({ summary: "The test as judged" }, diffView(details.tests_diff)) : null,
    provenance(details),
  );
}

export default { ReproductionOutput: reproduction };
