// The Issue Repro page: pick a real bug report, have the agent write a test that reproduces it,
// and see the test checked against the project's real fix. The chat with the plugin's agent lives
// in a drawer. Mirrors plugins/nasdaq-drawdown/ui/app.js; the page's own logic is in ./repro.js.

import { announce, appShell, banner, card, errorCard, explainError, h, howItWorks, icon, parseToolOutput, readText, runButton, skeleton, taskRun } from "./kit/components.js";
import { INSTANCES } from "./instances.js";
import { ERROR_RULES, failedCallNote, instanceLabel, pickerOptions, resultCard, stepFor, toolDetail } from "./repro.js";

const TASK = "reproduce-issue";

const STEPS = [
  { id: "pin", label: "Preparing the answer key" },
  { id: "setup", label: "Setting up the repository" },
  { id: "read", label: "Agent reading the issue and the code" },
  { id: "write", label: "Agent writing and running the test" },
  { id: "check", label: "Checking against the real fix" },
];

export default async function page({ plugin }) {
  // These cannot be recovered from on the page, and the message reaches a reader, so it says what
  // is wrong without naming the task or its argument.
  const task = plugin.tasks.find((one) => one.id === TASK);
  if (!task) throw new Error("This version of Issue Repro no longer offers the bug-reproduction task this page is built around.");
  const offered = task.inputSchema?.properties?.instance?.enum ?? [];
  const options = pickerOptions(INSTANCES, offered);
  if (!options.length) throw new Error("This version of Issue Repro offers no bug report this page can pick from.");

  let chosen = options[0];
  let progress = null; // what the current run has told the page so far
  let shown = null; // what the result card shows

  // ----- Chat -----

  const suggestionsFor = (option) => [
    `What does the bug report "${option.title}" describe?`,
    `Which files in ${option.repo} would a test for this bug touch?`,
    "How is a test checked against the real fix?",
  ];
  const shell = appShell({
    plugin,
    chat: {
      intro: h("div", { class: "chat-intro small" }, h("img", { src: plugin.product.icon, alt: "" }), h("p", { class: "muted", text: "Ask about a bug report, the code it concerns, or how the check works." })),
      note: "The agent can read the repository once a run has set it up. Answers here are not checked; the test on the page is.",
      placeholder: "Ask about the bug or the code",
      suggestions: suggestionsFor(chosen),
      prepare: (text) => (shown ? `(I'm looking at ${shown.option.repo}: ${shown.option.title}.)\n\n${text}` : text),
    },
  });

  // ----- Picker -----

  const select = h(
    "select",
    { class: "input instance-select", id: "instance-select", "aria-describedby": "instance-caption", onchange: () => pick(select.value) },
    options.map((option) => h("option", { value: option.id, text: instanceLabel(option) })),
  );
  const caption = h("p", { class: "muted small-text picker-caption", id: "instance-caption" });
  function describe(option) {
    const when = option.created ? ` Reported ${option.created.slice(0, 4)}.` : "";
    caption.textContent = `${option.repo} at the commit that had the bug.${when} The agent gets the report and the code, never the fix.`;
  }
  function pick(id) {
    chosen = options.find((option) => option.id === id) ?? options[0];
    select.value = chosen.id;
    describe(chosen);
    shell.drawer.chat.setSuggestions(suggestionsFor(chosen));
  }

  const run = taskRun({ task: TASK, title: "Reproducing the bug", steps: STEPS, onEvent: track, onFinish: finished });
  run.element.tabIndex = -1; // so starting a run can put the keyboard in the progress card (`start`)
  const go = runButton({
    label: "Reproduce the bug",
    run,
    block: true,
    onClick: () => start(chosen),
    note: "Takes a few minutes and more steps than Mochi's hosted runner allows: run it from your own computer's Mochi Lab or a local NanoAgent. The repository is downloaded twice (once for the answer key), then the agent reads, writes and runs its test, and the test is checked against the real fix. Keep this page open.",
  });
  run.subscribe((busy) => {
    select.disabled = busy;
  });

  const pickerCard = card(
    { title: "Pick a bug report", className: "picker-card" },
    h("div", { class: "picker-grid" }, h("div", { class: "field" }, h("label", { class: "field-label", for: "instance-select", text: "Bug report" }), select, caption), go.element),
  );

  // ----- Results -----

  // Not a live region: a whole result card is far too much for a screen reader to read out. Each
  // outcome announces one sentence instead, below.
  const result = h("div", { class: "result-area" });
  const intro = card({ className: "intro-card" }, h("p", { class: "intro-summary", text: plugin.product.summary }), howItWorks(plugin.product.steps));

  function show(...nodes) {
    intro.hidden = true;
    result.classList.remove("stale");
    result.replaceChildren(...nodes);
  }

  function start(option) {
    if (run.busy) return;
    progress = { option, reads: 0, runs: 0, written: null };
    if (shown && result.firstChild) result.classList.add("stale");
    else show(h("div", { class: "card large" }, skeleton({ lines: 3, block: true })));
    run.start({ instance: option.id });
    run.element.focus({ preventScroll: true });
    run.element.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
  }

  function track(name, data, controller) {
    switch (name) {
      case "task.started":
      case "task.reference":
        controller.step("pin", { detail: "Pinning the buggy checkout and the fix's digest, so the agent's test can be checked.", progress: "indeterminate" });
        break;
      case "task.tool":
        trackTool(data, controller);
        break;
      case "task.answer":
        controller.step("check", { detail: "Running the test on the buggy code, with the real fix, and on a decoy.", progress: "indeterminate" });
        break;
    }
  }

  function trackTool(tool, controller) {
    const step = stepFor(tool.name);
    const parsed = parseToolOutput(tool.output);
    if (tool.isError || !parsed) {
      if (step) controller.step(step);
      controller.note(failedCallNote(tool));
      return;
    }
    if (tool.name === "start_instance") {
      if (parsed.complete === false) {
        controller.step("setup", { detail: toolDetail(tool.name, parsed), progress: "indeterminate" });
        return;
      }
      controller.step("setup", { state: "done", detail: toolDetail(tool.name, parsed) });
      controller.step("read", { progress: "indeterminate" });
      return;
    }
    if (step === "read") {
      progress.reads += 1;
      controller.step("read", { detail: `${progress.reads} ${progress.reads === 1 ? "look" : "looks"} at the code`, progress: "indeterminate" });
      return;
    }
    if (step === "write") {
      if (tool.name === "write_test") progress.written = parsed.path;
      if (tool.name === "run_tests") progress.runs += 1;
      controller.step("write", { detail: toolDetail(tool.name, parsed) ?? (progress.written ? `Writing ${progress.written}` : undefined), progress: "indeterminate" });
      return;
    }
    if (step === "check") controller.step("check", { detail: toolDetail(tool.name, parsed), progress: "indeterminate" });
  }

  async function finished(outcome) {
    const { option } = progress;
    if (outcome.verdict?.details) {
      const root = `issue-repro/${option.id}`;
      const [diff, issue] = await Promise.all([readQuietly(`${root}/.judge/tests.diff`), readQuietly(`${root}/.judge/issue.md`)]);
      shown = { option, verdict: outcome.verdict, answer: outcome.answer, diff, issue, seconds: outcome.seconds };
      const again = h("button", { type: "button", class: "button small", onclick: () => start(option) }, icon("refresh", { size: 15 }), "Run again");
      show(resultCard(shown, { actions: [again] }));
      announce(outcome.verdict.valid ? "Checked: the new test reproduces the bug." : "The test does not reproduce the bug.");
      return;
    }
    shown = null;
    const message = outcome.error ?? (outcome.verdict ? `the check returned nothing to show: ${outcome.verdict.message}` : "The run ended without checking a test.");
    const actions = [h("button", { type: "button", class: "button small", onclick: () => start(option) }, icon("refresh", { size: 15 }), "Run again")];
    show(errorCard({ message, rules: ERROR_RULES, title: outcome.startFailed ? "Couldn't start" : undefined, actions }));
    announce(explainError(message, ERROR_RULES).text);
  }

  async function readQuietly(path) {
    try {
      return await readText(path);
    } catch {
      return null;
    }
  }

  pick(chosen.id);
  shell.main.append(pickerCard, run.element, result, intro, h("p", { class: "muted small-text data-note" }, banner({ tone: "neutral", title: "Bug reports come from SWE-bench Verified; the code and fixes are the projects' own, under permissive licenses.", live: false })));
  return shell.element;
}
