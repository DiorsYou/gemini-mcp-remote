const stateEl = document.getElementById("state");
const siteEl = document.getElementById("site");
const allowBtn = document.getElementById("allow");
const stopBtn = document.getElementById("stop");

async function refresh() {
  const info = await chrome.runtime.sendMessage({ kind: "state" });
  stateEl.textContent = info.sites?.length
    ? `已连接 · ${info.sites.join("、")}`
    : info.message || "尚未连接";
}

async function init() {
  await refresh();
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.url?.startsWith("https://") || tab.incognito) {
    siteEl.textContent = "请先切到普通窗口里的 HTTPS 网站";
    return;
  }
  const url = new URL(tab.url);
  siteEl.textContent = url.origin;
  allowBtn.disabled = false;
  allowBtn.onclick = async () => {
    allowBtn.disabled = true;
    try {
      const payload = {
        origin: url.origin,
        windowId: tab.windowId,
        tabId: tab.id,
      };
      // Fire-and-forget BEFORE permissions.request() so we preserve the synchronous user gesture,
      // while allowing worker.js to finish connecting via permissions.onAdded if Chrome/Edge closes this popup.
      chrome.runtime.sendMessage({ kind: "prepare_allow", ...payload }).catch(() => {});
      const granted = await chrome.permissions.request({ origins: [`https://${url.hostname}/*`] });
      if (!granted) {
        chrome.runtime.sendMessage({ kind: "cancel_prepare", origin: url.origin }).catch(() => {});
        throw new Error("未授予网站权限");
      }
      const reply = await chrome.runtime.sendMessage({ kind: "allow", ...payload });
      if (reply?.error) throw new Error(reply.error);
      await refresh();
    } catch (e) {
      stateEl.textContent = e.message || String(e);
    } finally {
      allowBtn.disabled = false;
    }
  };
}

stopBtn.onclick = async () => {
  stopBtn.disabled = true;
  try {
    await chrome.runtime.sendMessage({ kind: "stop" });
    const { origins } = await chrome.permissions.getAll();
    if (origins?.length) await chrome.permissions.remove({ origins });
    await refresh();
  } catch (e) {
    stateEl.textContent = e.message || String(e);
  } finally {
    stopBtn.disabled = false;
  }
};

chrome.runtime.onMessage.addListener((m) => {
  if (m.kind === "changed") refresh().catch(() => {});
});

init().catch((e) => {
  stateEl.textContent = e.message || String(e);
});
