// 仅申请 activeTab / scripting / nativeMessaging，绝不读取 Cookie、历史记录或其它标签页列表。
// 每次只在你手动点击「允许当前网站并连接」的普通 HTTPS 窗口新建静音后台标签页；切入即放手。
const NATIVE_HOST_NAME = "com.pc_remote_mcp.browser";
const allowedSites = new Map(); // origin -> windowId
const agentPages = new Map();   // page_id -> { tabId, windowId, origin, documentId, url }
let port = null;
let statusMessage = "";
let pendingApproval = null; // { origin, hostPattern, windowId, tabId, expiresAt }

function assert(cond, reason) {
  if (!cond) throw new Error(reason);
}

function notify() {
  chrome.action.setBadgeText({ text: allowedSites.size ? "ON" : "" });
  chrome.action.setBadgeBackgroundColor({ color: "#0f766e" });
  chrome.runtime.sendMessage({ kind: "changed" }).catch(() => {});
}

function stopAll(reason) {
  const prev = port;
  port = null;
  pendingApproval = null;
  agentPages.clear();
  allowedSites.clear();
  statusMessage = reason;
  prev?.disconnect();
  notify();
}

function releaseTab(tabId) {
  for (const [id, page] of agentPages) {
    if (page.tabId === tabId) agentPages.delete(id);
  }
}

chrome.tabs.onActivated.addListener(({ tabId }) => releaseTab(tabId));
chrome.tabs.onRemoved.addListener(releaseTab);
chrome.tabs.onDetached.addListener(releaseTab);
chrome.tabs.onReplaced.addListener((_added, removed) => releaseTab(removed));
chrome.windows.onRemoved.addListener((winId) => {
  for (const [origin, w] of allowedSites) {
    if (w === winId) allowedSites.delete(origin);
  }
  if (!allowedSites.size && port) stopAll("授权窗口已关闭");
  else notify();
});
chrome.permissions.onAdded.addListener((permissions) => {
  const pending = pendingApproval;
  if (!pending) return;
  if (Date.now() > pending.expiresAt) {
    pendingApproval = null;
    return;
  }
  const origins = permissions?.origins || [];
  if (!origins.includes(pending.hostPattern)) return;
  pendingApproval = null;
  approveOrigin(pending).catch((e) => {
    statusMessage = String(e?.message || e);
    notify();
  });
});
chrome.permissions.onRemoved.addListener(() => stopAll("网站授权已撤销"));

function hasOriginPerm(url) {
  return chrome.permissions.contains({ origins: [`https://${url.hostname}/*`] });
}

async function ensureBackgroundTab(id, page, channel) {
  const tab = await chrome.tabs.get(page.tabId);
  if (tab.active || tab.incognito || tab.windowId !== page.windowId) {
    agentPages.delete(id);
  }
  assert(
    port === channel && agentPages.get(id) === page && allowedSites.get(page.origin) === page.windowId,
    "标签页已释放或被用户接管，禁止继续操作。"
  );
  return tab;
}

async function approveOrigin(msg) {
  const url = new URL(msg.origin);
  assert(url.protocol === "https:" && url.origin === msg.origin, "仅支持 HTTPS 网站");
  const tab = await chrome.tabs.get(msg.tabId);
  const win = await chrome.windows.get(msg.windowId);
  assert(
    tab.active && tab.windowId === win.id && !win.incognito && win.type === "normal" && new URL(tab.url).origin === msg.origin,
    "请在普通窗口的目标 HTTPS 标签页弹窗中授权"
  );
  assert(await hasOriginPerm(url), "请先授予该网站访问权限");

  if (!port) {
    const channel = chrome.runtime.connectNative(NATIVE_HOST_NAME);
    port = channel;
    channel.onDisconnect.addListener(() => {
      const err = chrome.runtime.lastError;
      if (port === channel) {
        stopAll(err ? `本机桥接未连接: ${err.message}` : "本机桥接已断开");
      }
    });
    channel.onMessage.addListener(async (req) => {
      let reply;
      try {
        const data = await handleRequest(req, channel);
        reply = { data };
      } catch (e) {
        reply = { error: String(e?.message || e).slice(0, 512), unknown: Boolean(e?.unknown) };
      }
      if (port === channel) {
        try {
          channel.postMessage({ id: req.id, ...reply });
        } catch {
          // Port may have disconnected concurrently before onDisconnect fired
        }
      }
    });
  }
  allowedSites.set(msg.origin, win.id);
  statusMessage = "";
  notify();
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.url !== chrome.runtime.getURL("popup.html")) return;
  if (msg.kind === "stop") {
    stopAll("已停止全部操作");
    sendResponse({ sites: [], message: statusMessage });
    return;
  }
  if (msg.kind === "prepare_allow") {
    try {
      const url = new URL(msg.origin);
      assert(url.protocol === "https:" && url.origin === msg.origin, "仅支持 HTTPS 网站");
      pendingApproval = {
        origin: msg.origin,
        hostPattern: `https://${url.hostname}/*`,
        windowId: msg.windowId,
        tabId: msg.tabId,
        expiresAt: Date.now() + 60000,
      };
      sendResponse({});
    } catch (e) {
      sendResponse({ error: String(e?.message || e) });
    }
    return;
  }
  if (msg.kind === "cancel_prepare") {
    if (pendingApproval && pendingApproval.origin === msg.origin) {
      pendingApproval = null;
    }
    sendResponse({});
    return;
  }
  if (msg.kind === "allow") {
    if (pendingApproval && pendingApproval.origin === msg.origin) {
      pendingApproval = null;
    }
    approveOrigin(msg).then(
      () => sendResponse({}),
      (e) => sendResponse({ error: String(e?.message || e) })
    );
    return true;
  }
  sendResponse({ sites: [...allowedSites.keys()], message: statusMessage });
});

async function handleRequest(req, channel) {
  const action = req.action;
  if (action === "status") {
    return { connected: true, sites: [...allowedSites.keys()], pages: [...agentPages.keys()] };
  }
  if (action === "open") {
    const url = new URL(req.url);
    const windowId = allowedSites.get(url.origin);
    assert(
      url.protocol === "https:" && !url.username && !url.password && windowId !== undefined && (await hasOriginPerm(url)) && port === channel,
      "请先在 Chrome 扩展弹窗中授权该 HTTPS 域名。"
    );
    assert(agentPages.size < 8, "后台标签页已达上限（8 个），请先关闭部分标签页。");
    const tab = await chrome.tabs.create({ windowId, active: false, url: "about:blank" });
    assert(port === channel && !tab.active && !tab.incognito, "无法创建后台标签页。");
    const pageId = crypto.randomUUID();
    const page = { tabId: tab.id, windowId, origin: url.origin, documentId: null, url: "" };
    agentPages.set(pageId, page);
    try {
      await ensureBackgroundTab(pageId, page, channel);
      await chrome.tabs.update(tab.id, { muted: true, url: url.href });
      await ensureBackgroundTab(pageId, page, channel);
      return { page_id: pageId, origin: page.origin };
    } catch (e) {
      agentPages.delete(pageId);
      e.unknown = true;
      throw e;
    }
  }

  const pageId = req.page_id;
  const page = agentPages.get(pageId);
  assert(page, "未找到该后台标签页（可能已被你切入接管或关闭）。");
  const tab = await ensureBackgroundTab(pageId, page, channel);

  if (action === "close") {
    agentPages.delete(pageId);
    await chrome.tabs.remove(tab.id);
    return { closed: true };
  }

  assert(["read", "fill", "click"].includes(action), "不支持的操作类型。");
  assert(tab.status === "complete" && !tab.pendingUrl, "页面正在加载，请稍后重试 read。");
  assert(
    tab.url && new URL(tab.url).origin === page.origin && (await hasOriginPerm(new URL(tab.url))),
    "页面已跳转到未授权域名，已拒绝读取或操作。"
  );

  const isRead = action === "read";
  assert(isRead || (page.documentId && page.url === tab.url && req.ref), "请先调用 read 获取当前页面的最新控件 ref。");
  const target = { tabId: tab.id };
  if (!isRead) target.documentIds = [page.documentId];
  page.documentId = null;

  await ensureBackgroundTab(pageId, page, channel);
  try {
    const [injected] = await chrome.scripting.executeScript({
      target,
      world: "ISOLATED",
      func: runPageAction,
      args: [tab.url, action, req.ref || "", req.text || ""],
    });
    const result = injected?.result;
    assert(result, "文档已变化或脚本无法注入。");
    await ensureBackgroundTab(pageId, page, channel);
    if (result.error) return Promise.reject(new Error(result.error));
    if (isRead) {
      page.documentId = injected.documentId;
      page.url = tab.url;
    }
    return { page_id: pageId, ...result };
  } catch (e) {
    e.unknown = !isRead;
    throw e;
  }
}

// 仅在隔离世界执行，不执行任何外部传入的 JS 或选择器；跳过密码/验证码/信用卡输入框。
function runPageAction(expectedUrl, action, ref, text) {
  if (location.href !== expectedUrl || document.visibilityState !== "hidden" || document.hasFocus()) {
    return { error: "页面已变化或已切至前台，用户控制权优先。" };
  }
  const state = globalThis;
  const getLabel = (el) =>
    (el.getAttribute("aria-label") || el.labels?.[0]?.innerText || el.placeholder || el.innerText || el.title || "")
      .trim()
      .slice(0, 160);

  const classify = (el) => {
    if (
      !el.isConnected ||
      el.matches(":disabled,[aria-disabled=true]") ||
      el.closest("[hidden],[inert],[aria-hidden=true]") ||
      !el.getClientRects().length ||
      getComputedStyle(el).visibility !== "visible"
    ) {
      return "";
    }
    if (el.matches("input,textarea")) {
      if (
        el.readOnly ||
        !["textarea", "text", "search", "url", "email", "tel"].includes(el.type) ||
        /password|one-time-code|cc-|webauthn/i.test(el.autocomplete || "")
      ) {
        return "";
      }
      return "fill";
    }
    if (el.closest("a[download]")) return "";
    const anchor = el.closest("a[href]");
    if (anchor) {
      try {
        const link = new URL(anchor.href);
        if (link.origin !== location.origin || link.username || link.password || link.protocol !== "https:") return "";
      } catch {
        return "";
      }
    }
    const form = el.form || el.closest("form");
    if (form || el.hasAttribute("formaction")) {
      const tag = el.localName;
      const btnType = (el.getAttribute("type") || "").toLowerCase();
      const isSubmitter =
        (tag === "button" && btnType !== "button" && btnType !== "reset") ||
        (tag === "input" && (btnType === "submit" || btnType === "image")) ||
        el.hasAttribute("formaction");
      if (isSubmitter) {
        try {
          const actionRaw = el.hasAttribute("formaction")
            ? el.formAction
            : (form?.getAttribute("action") || location.href);
          const actionUrl = new URL(actionRaw, location.href);
          if (actionUrl.origin !== location.origin || actionUrl.username || actionUrl.password || actionUrl.protocol !== "https:") {
            return "";
          }
        } catch {
          return "";
        }
      }
    }
    const baseTarget = document.querySelector("base[target]")?.target;
    if ([el.target, anchor?.target, el.formTarget, form?.target, baseTarget].some((t) => t && t !== "_self")) {
      return "";
    }
    return "click";
  };

  if (action === "read") {
    const controls = [];
    state.__pcRemoteRefs = new Map();
    for (const el of document.querySelectorAll("a[href],button,input,textarea,[role=button]")) {
      const op = classify(el);
      if (!op) continue;
      const token = crypto.randomUUID();
      const name = getLabel(el);
      const anchorHref = el.closest("a[href]")?.href;
      const formAction = el.hasAttribute("formaction") ? el.formAction : el.form?.action;
      state.__pcRemoteRefs.set(token, { el, op, name, href: anchorHref, form: formAction, time: Date.now() });
      controls.push({ ref: token, action: op, name, role: el.getAttribute("role") || el.localName });
      if (controls.length >= 120) break;
    }
    return {
      title: document.title.slice(0, 250),
      text: (document.body?.innerText || "").slice(0, 24000),
      controls,
    };
  }

  const entry = state.__pcRemoteRefs?.get(ref);
  state.__pcRemoteRefs = null;
  if (
    !entry ||
    Date.now() - entry.time > 60000 ||
    entry.op !== action ||
    classify(entry.el) !== action ||
    entry.name !== getLabel(entry.el) ||
    entry.el.closest("a[href]")?.href !== entry.href ||
    (entry.el.hasAttribute("formaction") ? entry.el.formAction : entry.el.form?.action) !== entry.form
  ) {
    return { error: "控件 ref 已过期或页面已变化，请重新 read。" };
  }

  const el = entry.el;
  if (action === "fill") {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
    el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return { dispatched: true, value_matches: el.value === text };
  }
  if (action === "click") {
    el.click();
    return { dispatched: true };
  }
  return { error: "不支持的操作。" };
}
