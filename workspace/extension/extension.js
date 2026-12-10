// Aaptor workspace extension: shows time and AI budget left, and reports
// pastes, saves and terminal commands to the engine. Candidates submit from the Aaptor page. These events come from the candidate's
// own workspace, so scoring treats them as hints; the LiteLLM log and the timeline are the record.
const vscode = require("vscode");
const path = require("path");

const API = (process.env.AIWS_API_URL || "").replace(/\/$/, "");
const TOKEN = process.env.AIWS_WORKSPACE_TOKEN || "";
const BIG_PASTE_CHARS = 200;
const queue = [];

async function call(method, route, body) {
  const res = await fetch(`${API}/engine/v1/ws${route}`, {
    method,
    headers: { "Content-Type": "application/json", "X-Aiws-Workspace-Token": TOKEN },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

function rel(uri) {
  const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  return root && uri.fsPath.startsWith(root) ? path.relative(root, uri.fsPath) : uri.fsPath;
}

function record(type, data) {
  queue.push({ type, at: new Date().toISOString(), ...data });
}

async function flush() {
  if (!queue.length || !API) return;
  const batch = queue.splice(0, 200);
  try {
    await call("POST", "/events", { events: batch });
  } catch {
    queue.unshift(...batch); // try again next time
    queue.splice(2000);
  }
}

function fmtTime(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m`;
}

function activate(context) {
  const timeItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  const aiItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 99);
  for (const item of [timeItem, aiItem]) { item.show(); context.subscriptions.push(item); }

  let secondsLeft = null;
  let warned = false;
  async function refresh() {
    try {
      const s = await call("GET", "/status");
      secondsLeft = s.seconds_left;
      if (s.ai_mode === "off") {
        aiItem.text = "$(circle-slash) AI off";
        aiItem.tooltip = "This task is done without the AI agent.";
      } else {
        const spent = Number(s.spend_usd || 0), budget = Number(s.budget_usd || 0);
        const left = Math.max(0, budget - spent);
        aiItem.text = `$(sparkle) AI $${left.toFixed(2)} left`;
        aiItem.tooltip = `AI spend $${spent.toFixed(3)} of $${budget.toFixed(2)}. Mode: ${s.ai_mode}. When it runs out the agent stops and you can keep working by hand.`;
        aiItem.backgroundColor = left <= budget * 0.1 ? new vscode.ThemeColor("statusBarItem.errorBackground") : undefined;
      }
    } catch {
      aiItem.text = "$(sparkle) AI";
    }
  }
  function tick() {
    if (secondsLeft === null) return;
    secondsLeft -= 1;
    timeItem.text = `$(clock) ${fmtTime(secondsLeft)} left`;
    timeItem.backgroundColor = secondsLeft < 600 ? new vscode.ThemeColor("statusBarItem.warningBackground") : undefined;
    if (!warned && secondsLeft > 0 && secondsLeft < 600) {
      warned = true;
      vscode.window.showWarningMessage("10 minutes left. Your work is submitted automatically when time runs out, or press Submit on the Aaptor page.");
    }
  }
  refresh();
  const timers = [setInterval(refresh, 30000), setInterval(tick, 1000), setInterval(flush, 10000)];
  context.subscriptions.push({ dispose: () => timers.forEach(clearInterval) });

  context.subscriptions.push(
    vscode.commands.registerCommand("aiws.paste", async () => {
      const text = await vscode.env.clipboard.readText();
      const editor = vscode.window.activeTextEditor;
      if (text && text.length >= BIG_PASTE_CHARS) {
        record("paste", {
          file: editor ? rel(editor.document.uri) : null,
          chars: text.length,
          lines: text.split("\n").length,
        });
      }
      await vscode.commands.executeCommand("editor.action.clipboardPasteAction");
    }),

    vscode.commands.registerCommand("aiws.openTask", async () => {
      const root = vscode.workspace.workspaceFolders?.[0]?.uri;
      if (!root) return;
      for (const name of ["TASK.md", "README.md"]) {
        const uri = vscode.Uri.joinPath(root, name);
        try {
          await vscode.workspace.fs.stat(uri);
          await vscode.commands.executeCommand("markdown.showPreview", uri);
          return;
        } catch { /* try the next one */ }
      }
    }),

    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (doc.uri.scheme === "file") record("save", { file: rel(doc.uri), lines: doc.lineCount });
    }),
    vscode.workspace.onDidCreateFiles((e) => record("create", { files: e.files.map(rel) })),
    vscode.workspace.onDidDeleteFiles((e) => record("delete", { files: e.files.map(rel) })),
  );

  if (vscode.window.onDidEndTerminalShellExecution) {
    context.subscriptions.push(
      vscode.window.onDidEndTerminalShellExecution((e) => {
        record("command", {
          command: (e.execution.commandLine?.value || "").slice(0, 500),
          exit: e.exitCode ?? null,
          terminal: e.terminal.name,
        });
      }),
    );
  }

  record("opened", {});
  vscode.commands.executeCommand("aiws.openTask");

  // Place the Cline AI agent in the right-hand Secondary Side Bar and keep Explorer on the left.
  if ((process.env.AIWS_AI_MODE || "agent") !== "off") {
    setTimeout(async () => {
      try {
        await vscode.commands.executeCommand("claude-dev.SidebarProvider.focus");
        await vscode.commands.executeCommand("workbench.action.moveViewToSecondarySideBar");
        await vscode.commands.executeCommand("workbench.view.explorer");
      } catch {
        // Ignore if Cline is not installed in this mode.
      }
    }, 1500);
  }
}

async function deactivate() {
  await flush();
}

module.exports = { activate, deactivate };
