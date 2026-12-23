/* Sends the chosen files, a few at a time, and reports what the server said about each. */
(() => {
  "use strict";
  const input = document.getElementById("files");
  const list = document.getElementById("list");
  const summary = document.getElementById("summary");
  const PARALLEL = 10;
  const queue = [];
  const items = [];
  let active = 0;
  let screenLock = null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function report() {
    const done = items.filter((i) => i.result === "ok").length;
    const failed = items.filter((i) => i.result === "bad").length;
    const total = items.length;
    if (active) {
      summary.className = "summary";
      summary.textContent = `Sending… ${done} of ${total} received. Keep this page open.`;
    } else if (failed) {
      summary.className = "summary bad";
      summary.textContent = `${failed} of ${total} NOT uploaded. ${done} received.`;
    } else if (total) {
      summary.className = "summary ok";
      summary.textContent = `All ${total} received.`;
    }
  }

  function finish(item, ok, message) {
    item.result = ok ? "ok" : "bad";
    item.row.className = item.result;
    item.state.textContent = message;
    item.bar.remove();
    if (!ok) {
      const retry = el("button", "", "Try again");
      retry.type = "button";
      retry.addEventListener("click", () => {
        retry.remove();
        item.result = "";
        item.row.className = "";
        item.state.textContent = "Waiting";
        item.bar.value = 0;
        item.row.append(item.bar);
        queue.push(item);
        pump();
      });
      item.row.append(retry);
    }
  }

  function send(item) {
    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      const done = (ok, message) => {
        finish(item, ok, message);
        resolve();
      };
      xhr.open("PUT", "/upload/file?name=" + encodeURIComponent(item.file.name));
      xhr.setRequestHeader("X-Intake-CSRF", input.dataset.token);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (event) => {
        if (!event.lengthComputable) return;
        item.bar.value = event.loaded / event.total;
        item.state.textContent =
          event.loaded < event.total ? `Sending ${Math.floor((100 * event.loaded) / event.total)}%` : "Saving…";
      };
      xhr.onload = () => {
        let reply = null;
        try {
          reply = JSON.parse(xhr.responseText);
        } catch (_) {
          /* a proxy or sign-in page, not intake */
        }
        // Only intake's own confirmation, with the full size, counts as received.
        if (reply && reply.ok === true && reply.bytes === item.file.size) {
          done(true, reply.already_there ? "Received (it was already there)" : `Received as ${reply.name}`);
        } else if (reply && reply.error) {
          done(false, "Failed: " + reply.error);
        } else if (xhr.status === 401) {
          done(false, "Failed: your PIN session ended. Reload the page, enter the PIN and choose the file again.");
        } else {
          done(false, `Failed: no confirmation from intake (${xhr.status}). Reload the page and try again.`);
        }
      };
      xhr.onerror = xhr.onabort = () => done(false, "Failed: the connection dropped.");
      item.state.textContent = "Sending";
      xhr.send(item.file);
    });
  }

  // Keep the screen on while anything is sending, where the browser allows it.
  function holdScreen() {
    if (active && !screenLock && navigator.wakeLock) {
      screenLock = navigator.wakeLock.request("screen").catch(() => null);
    } else if (!active && screenLock) {
      screenLock.then((lock) => lock && lock.release().catch(() => {}));
      screenLock = null;
    }
  }

  function pump() {
    while (active < PARALLEL && queue.length) {
      active += 1;
      send(queue.shift()).then(() => {
        active -= 1;
        pump();
      });
    }
    holdScreen();
    report();
  }

  input.addEventListener("change", () => {
    for (const file of input.files) {
      const row = el("li");
      const state = el("span", "state", "Waiting");
      const bar = el("progress");
      bar.max = 1;
      bar.value = 0;
      row.append(el("span", "name", file.name), state, bar);
      list.append(row);
      const item = { file, row, state, bar, result: "" };
      items.push(item);
      if (file.size > Number(input.dataset.max)) finish(item, false, "Failed: the file is too large.");
      else queue.push(item);
    }
    input.value = "";
    pump();
  });

  window.addEventListener("beforeunload", (event) => {
    if (active) event.preventDefault();
  });
})();
