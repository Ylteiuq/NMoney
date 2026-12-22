"use strict";

function webReport(result) {
  const {web, start, end, count, preview, added, skipped} = result;
  const panel = document.createElement("section");
  panel.className = "web-check";
  const label = {review: "待核对", add: preview ? "可补入" : "已补入", skip: "已匹配"};
  const title = added ? label.add + " " + added + " 笔付款" : "没有可新增的付款";
  const range = start === end ? start : start + " 至 " + end;
  const gap = web.ledger_only ? "同期账本另有 " + web.ledger_only + " 笔支付宝订单未出现在该文件中。" : "";
  const rows = web.items.map(item => {
    const amount = [item.expense ? "−" + money(item.expense) : "", item.income ? "+" + money(item.income) : ""]
      .filter(Boolean).join(" / ");
    return '<li><span>' + escapeHTML(item.title) + '</span><b>' + amount + '</b><small>' +
      escapeHTML(item.time) + ' · ' + label[item.action] + ' · ' + escapeHTML(item.reason) + '</small></li>';
  });
  const net = added ? '<span>新增净支出 ' + money(web.net) + '</span>' : "";
  panel.innerHTML = '<small>支付宝网页账务 · ' + escapeHTML(range) + ' · ' + web.flows + ' 条流水</small>' +
    '<div class="web-total"><strong>' + title + '</strong>' + net + '</div>' +
    '<div>' + (preview ? "本次仅预览" : "核对完成") + ' · 已匹配 ' + skipped + ' 笔 · 待核对 ' + web.review + ' 笔</div>' +
    '<div class="hint">' + gap + '待核对项不写入，已有订单保持原样。</div>' +
    (count ? '<details><summary>查看 ' + count + ' 个业务单号的核对结果</summary><ul>' + rows.join("") + '</ul></details>' : "");
  if (web.in_ledger) {
    const link = document.createElement("a");
    link.href = "#" + new URLSearchParams({page: "details", period: "custom", start, end,
      platform: "支付宝", q: "网页在线支付", bucket: "实际支付"});
    link.textContent = "查看同期网页补入的实付明细";
    panel.append(link);
  }
  return panel;
}

// 本地文件和收件目录共用队列。解压码只留在各自输入框里，预览后可直接确认。
function bindImports() {
  const queue = new Map();
  let inbox = [];
  const busy = () => $("files").disabled;

  function render() {
    const items = [...queue.values()];
    $("selected-files").replaceChildren(...items.map(item => item.row));
    $("selected-files").hidden = !items.length;
    $("code-hint").hidden = !items.some(item => item.code && !item.code.hidden);
    $("file-label").textContent = items.length ? "继续添加文件" : "选择或拖入账单";
    $("upload").textContent = items.length ? "导入 " + items.length + " 份账单" : "导入所选文件";
    const single = items.length === 1 && items[0].webResult;
    if (single) $("upload").textContent = single.added ? "补入 " + single.added + " 笔付款" : "无需补入";
    $("upload").disabled = !items.some(item => !item.webResult || item.webResult.added);
    $("preview").disabled = !items.length;
    for (const file of inbox) {
      file.button.disabled = queue.has(file.id);
      file.button.textContent = file.button.disabled ? "已选择" : file.download ? "核对" : "选择";
    }
  }

  function add(files) {
    if (busy()) return;
    for (const file of files) {
      const key = file.id || JSON.stringify([file.name, file.size, file.lastModified]);
      if (queue.has(key)) continue;
      const row = document.createElement("div");
      const name = document.createElement("span");
      name.textContent = (file.download ? "下载 · " : file.id ? "收件箱 · " : "") + file.name;
      row.append(name);
      const status = document.createElement("div");
      status.className = "file-status";
      status.setAttribute("role", "status");
      let code;
      if (/\.zip$/i.test(file.name) && !/_业务账单(?: \([0-9]+\))?\.zip$/i.test(file.name)) {
        code = document.createElement("input");
        code.type = "password";
        code.inputMode = "numeric";
        code.autocomplete = "one-time-code";
        code.maxLength = 128;
        code.placeholder = "账单解压码";
        code.setAttribute("aria-label", file.name + " 的解压码");
        code.oninput = () => { status.textContent = ""; };
        row.append(code);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "row-action";
      remove.textContent = "移除";
      remove.setAttribute("aria-label", "移除 " + file.name);
      remove.onclick = () => { queue.delete(key); render(); };
      row.append(remove, status);
      queue.set(key, {file, row, code, status});
    }
    $("files").value = "";
    render();
  }

  async function scan() {
    if (busy() || $("scan-inbox").disabled) return;
    $("scan-inbox").disabled = true;
    try {
      const result = await request("/api/inbox?downloads=1");
      const {directory, files, downloads = [], error, download_error} = result;
      $("inbox-directory").textContent = directory;
      $("copy-inbox").disabled = Boolean(error);
      inbox = [...downloads, ...files];
      $("inbox-files").textContent = files.length ? "" : error || "暂无待导入的 ZIP";
      $("download-files").textContent = result.downloads === undefined ? "服务已更新，请退出并重新启动 NMoney。" :
        downloads.length ? "" : download_error || "暂未发现支付宝网页账单";
      for (const file of inbox) {
        const row = document.createElement("div");
        const name = document.createElement("span");
        name.textContent = file.name;
        file.button = document.createElement("button");
        file.button.className = "row-action";
        file.button.onclick = async () => {
          add([file]);
          if (file.download) {
            await importFiles(true, [file.id]);
            queue.get(file.id)?.row.scrollIntoView({block: "nearest"});
          }
        };
        row.append(name, file.button);
        $(file.download ? "download-files" : "inbox-files").append(row);
      }
      for (const [key, item] of queue) {
        if (item.file.id && !inbox.some(file => file.id === key)) queue.delete(key);
      }
      render();
    } catch (error) {
      $("inbox-files").textContent = error.message;
    } finally {
      $("scan-inbox").disabled = false;
    }
  }

  async function importFiles(preview, keys = [...queue.keys()]) {
    if (!queue.size || busy() || $("scan-inbox").disabled) return;
    const button = $(preview ? "preview" : "upload");
    button.setAttribute("aria-busy", "true");
    $("files").disabled = $("preview").disabled = $("upload").disabled = true;
    $("selected-files").inert = $("download-files").inert = $("inbox-files").inert = true;
    $("import-results").replaceChildren();
    let imported = false;
    try {
      for (const key of keys) {
        const item = queue.get(key);
        const {file, code, status} = item;
        status.className = "file-status";
        status.textContent = preview ? "正在预览…" : "正在导入…";
        try {
          const suffix = file.download ? ".zip" : file.name.match(/\.(zip|csv|xlsx)$/i)?.[0];
          if (!suffix) throw new Error("请选择 ZIP、XLSX 或 CSV 账单。");
          if (file.size > 16 * 1024 * 1024) throw new Error("单份账单不能超过 16 MB。");
          const query = new URLSearchParams(file.download ? {download: key} :
            file.id ? {inbox: key} : {filename: "statement" + suffix});
          const headers = {"X-NMoney": "1", "Content-Type": "application/octet-stream"};
          if (code?.value.trim()) headers["X-NMoney-Zip-Code"] = encodeURIComponent(code.value.trim());
          const result = await request((preview ? "/api/import/preview?" : "/api/import?") + query, {
            method: "POST", headers, body: file.id ? undefined : file
          });
          const range = result.count ? " · " + result.start + " 至 " + result.end : "";
          const summary = result.platform + range + " · 共 " + result.count + " 笔，新增 " +
            result.added + "，更新 " + result.changed + "，重复 " + result.skipped;
          if (preview) {
            if (result.web) {
              item.webResult = result;
              if (code) { code.value = ""; code.hidden = true; }
              status.replaceChildren(webReport(result));
            } else {
              status.textContent = "预览 · " + summary;
            }
          } else {
            const line = result.web ? webReport(result) : document.createElement("p");
            if (!result.web) line.textContent = "已导入 · " + summary;
            if (result.warning) line.append(" " + result.warning);
            $("import-results").append(line);
            if (code) code.value = "";
            queue.delete(key);
            imported = true;
          }
        } catch (error) {
          status.textContent = error.message;
          status.classList.add("error");
          if (code) code.value = "";
        }
      }
    } finally {
      button.removeAttribute("aria-busy");
      $("files").disabled = $("selected-files").inert = $("download-files").inert = $("inbox-files").inert = false;
      render();
    }
    if (imported) await Promise.all([refresh(), scan()]);
  }

  on("files", "change", () => add($("files").files));
  for (const eventName of ["dragenter", "dragover"]) {
    $("file-drop").addEventListener(eventName, event => {
      event.preventDefault();
      $("file-drop").classList.add("dragging");
    });
  }
  $("file-drop").addEventListener("dragleave", () => $("file-drop").classList.remove("dragging"));
  $("file-drop").addEventListener("drop", event => {
    event.preventDefault();
    $("file-drop").classList.remove("dragging");
    add(event.dataTransfer.files);
  });
  on("import-form", "submit", () => importFiles(true));
  on("upload", "click", () => importFiles(false));
  on("scan-inbox", "click", scan);
  on("copy-inbox", "click", async () => {
    await navigator.clipboard.writeText($("inbox-directory").textContent);
    notice("已复制收件目录路径。");
  });
  function clearCodes() {
    for (const {code} of queue.values()) if (code) code.value = "";
  }
  window.addEventListener("pagehide", clearCodes);
  return visible => visible ? scan() : clearCodes();
}
