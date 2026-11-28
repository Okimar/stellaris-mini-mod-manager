const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let cdpQueue = Promise.resolve();

async function performCdpClick(tabId, x, y) {
  if (!chrome.debugger || typeof chrome.debugger.attach !== "function") {
    return { ok: false, error: "no_debugger_perm" };
  }
  const target = { tabId };
  let attached = false;
  try {
    await chrome.debugger.attach(target, "1.3");
    attached = true;

    const jitter = () => Math.round((Math.random() - 0.5) * 2);
    const fx = Math.max(2, Math.round(x) + jitter());
    const fy = Math.max(2, Math.round(y) + jitter());

    const steps = [
      [Math.max(1, fx - 26), Math.max(1, fy - 7), 45],
      [Math.max(1, fx - 9), Math.max(1, fy - 2), 40],
      [fx, fy, 55],
    ];
    for (const [mx, my, delay] of steps) {
      await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", {
        type: "mouseMoved",
        x: mx,
        y: my,
        button: "none",
        buttons: 0,
      });
      await sleep(delay);
    }

    await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", {
      type: "mousePressed",
      x: fx,
      y: fy,
      button: "left",
      buttons: 1,
      clickCount: 1,
    });
    await sleep(65);

    await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", {
      type: "mouseReleased",
      x: fx,
      y: fy,
      button: "left",
      buttons: 0,
      clickCount: 1,
    });
    await sleep(40);

    return { ok: true, x: fx, y: fy };
  } catch (err) {
    return { ok: false, error: String(err && err.message ? err.message : err) };
  } finally {
    if (attached) {
      try {
        await chrome.debugger.detach(target);
      } catch {}
    }
    await sleep(120);
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !sender || !sender.tab || !sender.tab.id) return;

  if (msg.type === "close_me") {
    chrome.tabs.remove(sender.tab.id).catch(() => {});
    return;
  }

  if (msg.type === "cdp_click") {
    const tabId = sender.tab.id;
    const x = Number(msg.x) || 0;
    const y = Number(msg.y) || 0;

    cdpQueue = cdpQueue
      .catch(() => {})
      .then(() => performCdpClick(tabId, x, y))
      .then((res) => {
        try {
          sendResponse(res);
        } catch {}
      });
    return true;
  }
});
