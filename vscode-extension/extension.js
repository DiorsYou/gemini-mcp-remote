'use strict';

const fs = require('fs');
const path = require('path');
const vscode = require('vscode');

const CONTEXT_FILENAME = 'vscode_context.json';
const DEBOUNCE_MS = 250;
const MAX_SELECTION_CHARS = 12000;
const MAX_DIAGNOSTICS = 30;
const MAX_OPEN_TABS = 25;

const SENSITIVE_NAME_PATTERNS = [
  /^\.env$/i,
  /^\.env\..+$/i,
  /\.pem$/i,
  /\.key$/i,
  /\.pfx$/i,
  /\.p12$/i,
  /^id_rsa/i,
  /^id_ed25519/i,
  /^credentials\.json$/i,
  /^secrets\.json$/i,
];

function isSensitivePath(filePath) {
  if (!filePath) return false;
  const normalized = filePath.replace(/\\/g, '/');
  const parts = normalized.split('/');
  for (const part of parts) {
    if (!part) continue;
    for (const rx of SENSITIVE_NAME_PATTERNS) {
      if (rx.test(part)) return true;
    }
  }
  return false;
}

function resolveContextFilePath(extensionPath) {
  const cfg = vscode.workspace.getConfiguration('pcRemoteMcp');
  const explicit = String(cfg.get('contextFile') || '').trim();
  if (explicit) {
    return explicit;
  }
  const stateDirFile = path.join(extensionPath, 'state-dir.txt');
  try {
    if (fs.existsSync(stateDirFile)) {
      const stateDir = fs.readFileSync(stateDirFile, 'utf8').replace(/^\uFEFF/, '').trim();
      if (stateDir) {
        return path.join(stateDir, CONTEXT_FILENAME);
      }
    }
  } catch (_) {
    // Ignore read errors and fall back to unconfigured state
  }
  return null;
}

function severityName(sev) {
  switch (sev) {
    case vscode.DiagnosticSeverity.Error:
      return 'error';
    case vscode.DiagnosticSeverity.Warning:
      return 'warning';
    case vscode.DiagnosticSeverity.Information:
      return 'info';
    case vscode.DiagnosticSeverity.Hint:
      return 'hint';
    default:
      return 'info';
  }
}

function collectOpenTabs() {
  const tabs = [];
  const seen = new Set();
  const groups = (vscode.window.tabGroups && vscode.window.tabGroups.all) || [];
  for (const group of groups) {
    for (const tab of group.tabs || []) {
      const input = tab.input;
      const uri = input && input.uri ? input.uri : null;
      if (!uri || uri.scheme !== 'file') continue;
      const fp = uri.fsPath;
      if (!fp || isSensitivePath(fp) || seen.has(fp)) continue;
      seen.add(fp);
      tabs.push(fp);
      if (tabs.length >= MAX_OPEN_TABS) return tabs;
    }
  }
  return tabs;
}

function collectDiagnostics(activeFsPath) {
  const result = [];
  const pushFrom = (uri, diags) => {
    if (!uri || uri.scheme !== 'file') return;
    const fp = uri.fsPath;
    if (!fp || isSensitivePath(fp)) return;
    for (const d of diags) {
      if (
        d.severity !== vscode.DiagnosticSeverity.Error &&
        d.severity !== vscode.DiagnosticSeverity.Warning
      ) {
        continue;
      }
      result.push({
        file: fp,
        severity: severityName(d.severity),
        line: d.range.start.line + 1,
        character: d.range.start.character + 1,
        source: String(d.source || '').slice(0, 60),
        message: String(d.message || '').slice(0, 400),
      });
      if (result.length >= MAX_DIAGNOSTICS) return;
    }
  };

  const isWin = process.platform === 'win32';
  const activeNorm = activeFsPath ? (isWin ? activeFsPath.toLowerCase() : activeFsPath) : null;

  if (activeFsPath && !isSensitivePath(activeFsPath)) {
    const activeUri = vscode.Uri.file(activeFsPath);
    pushFrom(activeUri, vscode.languages.getDiagnostics(activeUri));
  }
  if (result.length < MAX_DIAGNOSTICS) {
    for (const [uri, diags] of vscode.languages.getDiagnostics()) {
      const uriNorm = isWin ? uri.fsPath.toLowerCase() : uri.fsPath;
      if (activeNorm && uriNorm === activeNorm) continue;
      pushFrom(uri, diags);
      if (result.length >= MAX_DIAGNOSTICS) break;
    }
  }
  return result;
}

function buildPayload(paused) {
  const nowSec = Date.now() / 1000.0;
  if (paused) {
    return {
      schema_version: 1,
      updated_at: nowSec,
      paused: true,
    };
  }

  const editor = vscode.window.activeTextEditor;
  const openTabs = collectOpenTabs();

  if (!editor || !editor.document || editor.document.uri.scheme !== 'file') {
    return {
      schema_version: 1,
      updated_at: nowSec,
      paused: false,
      active_file: null,
      open_tabs: openTabs,
      diagnostics: collectDiagnostics(null),
    };
  }

  const doc = editor.document;
  const fsPath = doc.uri.fsPath;

  if (isSensitivePath(fsPath)) {
    return {
      schema_version: 1,
      updated_at: nowSec,
      paused: false,
      active_file: fsPath,
      sensitive: true,
      open_tabs: openTabs,
      diagnostics: [],
    };
  }

  const primary = editor.selection;
  const cursor = {
    line: primary.active.line + 1,
    character: primary.active.character + 1,
  };

  const selections = [];
  let remaining = MAX_SELECTION_CHARS;
  for (const sel of (editor.selections || []).slice(0, 5)) {
    let text = sel.isEmpty ? '' : doc.getText(sel);
    if (text.length > remaining) {
      text = text.slice(0, Math.max(0, remaining));
    }
    remaining = Math.max(0, remaining - text.length);
    selections.push({
      start_line: sel.start.line + 1,
      start_character: sel.start.character + 1,
      end_line: sel.end.line + 1,
      end_character: sel.end.character + 1,
      is_empty: sel.isEmpty,
      text,
    });
  }

  return {
    schema_version: 1,
    updated_at: nowSec,
    paused: false,
    sensitive: false,
    active_file: fsPath,
    language_id: doc.languageId || '',
    is_dirty: Boolean(doc.isDirty),
    cursor,
    selections,
    diagnostics: collectDiagnostics(fsPath),
    open_tabs: openTabs,
  };
}

function writeJsonAtomic(targetPath, payload) {
  const dir = path.dirname(targetPath);
  fs.mkdirSync(dir, { recursive: true });
  const body = JSON.stringify(payload, null, 2);
  const tmpPath = `${targetPath}.${process.pid}.${Date.now()}.tmp`;
  try {
    fs.writeFileSync(tmpPath, body, 'utf8');
    fs.renameSync(tmpPath, targetPath);
  } catch (_) {
    try {
      fs.unlinkSync(tmpPath);
    } catch (_) {}
    try {
      fs.writeFileSync(targetPath, body, 'utf8');
    } catch (_) {
      // Never interrupt editing on transient lock errors
    }
  }
}

function displayRelPath(uri) {
  try {
    const rel = vscode.workspace.asRelativePath(uri, false);
    if (rel && rel !== uri.fsPath) {
      return rel.replace(/\\/g, '/');
    }
  } catch (_) {}
  return path.basename(uri.fsPath || '');
}

function activate(context) {
  let paused = !vscode.workspace.getConfiguration('pcRemoteMcp').get('enabled', true);
  let timer = null;

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 50);
  statusBar.command = 'pcRemoteMcp.toggleSync';
  context.subscriptions.push(statusBar);

  function updateStatusBar() {
    const target = resolveContextFilePath(context.extensionPath);
    if (!target) {
      statusBar.text = '$(warning) MCP Unconfigured';
      statusBar.tooltip = 'PC Remote MCP: 未配置上下文文件路径，请运行 scripts/install-vscode.ps1 或设置 pcRemoteMcp.contextFile。';
    } else if (paused) {
      statusBar.text = '$(circle-slash) MCP Paused';
      statusBar.tooltip = 'PC Remote MCP 上下文同步已暂停（点击恢复）。';
    } else {
      statusBar.text = '$(radio-tower) MCP Sync';
      statusBar.tooltip = `PC Remote MCP 正在本地同步编辑器上下文（点击暂停）\n目标: ${target}`;
    }
    statusBar.show();
  }

  function flushNow() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    const target = resolveContextFilePath(context.extensionPath);
    updateStatusBar();
    if (!target) return;
    const payload = buildPayload(paused);
    writeJsonAtomic(target, payload);
  }

  function scheduleSync() {
    if (paused) return;
    if (timer) clearTimeout(timer);
    timer = setTimeout(flushNow, DEBOUNCE_MS);
  }

  async function copyEditorQuote() {
    const editor = vscode.window.activeTextEditor;
    if (!editor || !editor.document || editor.document.uri.scheme !== 'file') {
      vscode.window.showWarningMessage('PC Remote MCP: 当前没有打开本地文件。');
      return;
    }
    if (isSensitivePath(editor.document.uri.fsPath)) {
      vscode.window.showWarningMessage('PC Remote MCP: 当前文件命中敏感文件规则，已阻止引用。');
      return;
    }
    if (paused) {
      paused = false;
    }
    flushNow();

    const rel = displayRelPath(editor.document.uri);
    const sel = editor.selection;
    let loc = rel;
    let hasSel = false;
    if (sel && !sel.isEmpty) {
      hasSel = true;
      const s = sel.start.line + 1;
      const e = sel.end.line + 1;
      loc = s === e ? `${rel}:L${s}` : `${rel}:L${s}-L${e}`;
    } else if (sel) {
      loc = `${rel}:L${sel.active.line + 1}`;
    }

    // 简洁引用前缀，方便用户粘贴后自己接着打问题（类 Cursor @file:L1-L2 体验）
    const targetDesc = hasSel ? '选区' : '光标位置';
    const text = `[@${loc} | 请调用 vscode_get_context 读取我的 VS Code ${targetDesc}] `;

    await vscode.env.clipboard.writeText(text);
    vscode.window.setStatusBarMessage(
      `PC Remote MCP: 已复制引用 @${loc} 到剪贴板，切到 Gemini 窗口粘贴即可`,
      3500
    );
  }

  context.subscriptions.push(
    vscode.commands.registerCommand('pcRemoteMcp.toggleSync', () => {
      paused = !paused;
      flushNow();
      vscode.window.setStatusBarMessage(
        paused ? 'PC Remote MCP: 已暂停编辑器上下文同步' : 'PC Remote MCP: 已恢复编辑器上下文同步',
        2500
      );
    }),
    vscode.commands.registerCommand('pcRemoteMcp.syncNow', () => {
      flushNow();
      vscode.window.setStatusBarMessage('PC Remote MCP: 已立即同步编辑器上下文', 2000);
    }),
    vscode.commands.registerCommand('pcRemoteMcp.quoteToGemini', () => copyEditorQuote()),
    vscode.commands.registerCommand('pcRemoteMcp.quoteResource', async (resourceUri, allSelectedUris) => {
      const rawList = Array.isArray(allSelectedUris) && allSelectedUris.length > 0
        ? allSelectedUris
        : (resourceUri ? [resourceUri] : []);
      const uris = rawList.filter((u) => u && u.scheme === 'file');
      if (uris.length === 0) {
        vscode.window.showWarningMessage('PC Remote MCP: 未选中本地文件或目录。');
        return;
      }

      const safeRefs = [];
      let blocked = 0;
      for (const u of uris) {
        if (isSensitivePath(u.fsPath)) {
          blocked++;
          continue;
        }
        let suffix = '';
        try {
          if (fs.existsSync(u.fsPath) && fs.statSync(u.fsPath).isDirectory()) {
            suffix = '/';
          }
        } catch (_) {}
        safeRefs.push(`@${displayRelPath(u)}${suffix}`);
      }

      if (safeRefs.length === 0) {
        vscode.window.showWarningMessage('PC Remote MCP: 所选文件命中敏感文件规则，已阻止引用。');
        return;
      }

      const refStr = safeRefs.join(' ');
      const prompt = `[${refStr} | 请通过 MCP 读取上述工作区路径] `;
      await vscode.env.clipboard.writeText(prompt);
      const extra = blocked > 0 ? `（已跳过 ${blocked} 个敏感文件）` : '';
      vscode.window.setStatusBarMessage(
        `PC Remote MCP: 已复制引用 ${refStr}${extra}，切到 Gemini 粘贴并提问即可`,
        3500
      );
    }),
    vscode.window.onDidChangeWindowState((e) => {
      if (e.focused) scheduleSync();
    }),
    vscode.window.onDidChangeActiveTextEditor(() => {
      if (vscode.window.state.focused) scheduleSync();
    }),
    vscode.window.onDidChangeTextEditorSelection(() => {
      if (vscode.window.state.focused) scheduleSync();
    }),
    vscode.workspace.onDidSaveTextDocument(() => {
      if (vscode.window.state.focused) scheduleSync();
    }),
    vscode.languages.onDidChangeDiagnostics(() => {
      if (vscode.window.state.focused) scheduleSync();
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration('pcRemoteMcp')) {
        paused = !vscode.workspace.getConfiguration('pcRemoteMcp').get('enabled', true);
        flushNow();
      }
    }),
    {
      dispose: () => {
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
      },
    }
  );

  if (vscode.window.tabGroups && typeof vscode.window.tabGroups.onDidChangeTabs === 'function') {
    context.subscriptions.push(
      vscode.window.tabGroups.onDidChangeTabs(() => {
        if (vscode.window.state.focused) scheduleSync();
      })
    );
  }

  const initTarget = resolveContextFilePath(context.extensionPath);
  if (vscode.window.state.focused || !initTarget || !fs.existsSync(initTarget)) {
    flushNow();
  } else {
    updateStatusBar();
  }
}

function deactivate() {
  // Nothing to clean up
}

module.exports = {
  activate,
  deactivate,
};
