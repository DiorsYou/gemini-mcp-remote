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
      const granted = await chrome.permissions.request({ origins: [`https://${url.hostname}/*`] });
      if (!granted) throw new Error("未授予网站权限");
      const reply = await chrome.runtime.sendMessage({
        kind: "allow",
        origin: url.origin,
        windowId: tab.windowId,
        tabId: tab.id,
      });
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
  await chrome.runtime.sendMessage({ kind: "stop" });
  const { origins } = await chrome.permissions.getAll();
  if (origins?.length) await chrome.permissions.remove({ origins });
  await refresh();
};

chrome.runtime.onMessage.addListener((m) => {
  if (m.kind === "changed") refresh().catch(() => {});
});

init().catch((e) => {
  stateEl.textContent = e.message || String(e);
});
