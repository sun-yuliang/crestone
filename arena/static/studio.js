const form = document.querySelector("#submission");
if (form) {
  const file = form.elements.package;
  const fileName = form.querySelector("#file-name");
  const emptyName = fileName.textContent;
  file.onchange = () => { fileName.textContent = file.files[0]?.name || emptyName; };
  file.onchange();
  const engine = form.elements.engine;
  const progress = form.querySelector("progress");
  const error = form.querySelector("[role=alert]");
  const button = form.querySelector("button");
  const notice = form.querySelector("#availability");
  let timer;
  function refreshAvailability() {
    clearTimeout(timer);
    const until = new Date(engine.dataset.until);
    const delay = until - Date.now();
    const pending = engine.dataset.pending === "1";
    button.disabled = pending || delay > 0;
    notice.textContent = "";
    if (pending) {
      notice.textContent = en ? "Validation in progress. Wait for the result." : "正在验证，请等待结果。";
    } else if (delay > 0) {
      const when = until.toLocaleString(en ? "en-GB" : "zh-CN", {hour12: false});
      notice.textContent = en ? "Next submission available at " + when : "下次可提交时间为 " + when;
      timer = setTimeout(refreshAvailability, delay + 100);
    }
  }

  async function updateReports() {
    try {
      if (document.hidden || engine.disabled) return;
      const response = await fetch(location.href, {headers: {"X-Fragment": "1"}, signal: AbortSignal.timeout(10000)});
      if (!response.ok || response.redirected || engine.disabled) return;
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const next = doc.querySelector("#reports");
      const nextEngine = doc.querySelector("#engine");
      if (!next || !nextEngine) return;
      localize(next);
      document.querySelector("#reports").replaceWith(next);
      engine.value = nextEngine.value;
      engine.dataset.pending = nextEngine.dataset.pending;
      engine.dataset.until = nextEngine.dataset.until;
      refreshAvailability();
    } catch {
      // Keep the last report visible on intermittent connections.
    } finally {
      scheduleReports();
    }
  }

  function scheduleReports() {
    if (document.querySelector("#reports[data-pending]")) setTimeout(updateReports, 5000);
  }

  refreshAvailability();
  scheduleReports();
  form.onsubmit = (event) => {
    event.preventDefault();
    if (button.disabled || !file.files.length) return;
    const failed = (message, retry = 0) => {
      file.disabled = engine.disabled = picker.inert = false;
      if (retry > 0) engine.dataset.until = new Date(Date.now() + retry * 1000).toISOString();
      refreshAvailability();
      progress.hidden = true;
      error.hidden = false;
      error.textContent = message || (en ? "Upload failed. Check your session and try again." : "上传失败，请检查登录状态后重试。");
    };
    if (!file.files[0].name.endsWith(".tar.gz") || !file.files[0].size) {
      failed(en ? "Select a non-empty .tar.gz file." : "请选择非空的 .tar.gz 文件。");
      return;
    }
    if (file.files[0].size > 256 * 1024 ** 2) {
      failed(en ? "Package exceeds 256 MiB." : "参赛包超过 256 MiB。");
      return;
    }
    button.disabled = error.hidden = true;
    progress.hidden = false;
    progress.value = 0;
    const req = new XMLHttpRequest();
    req.open("POST", form.action);
    req.responseType = "json";
    req.upload.onprogress = e => { if (e.lengthComputable) progress.value = 100 * e.loaded / e.total; };
    req.timeout = 600000;
    req.onerror = req.ontimeout = req.onabort = () => failed(en
      ? "Upload status unknown. Check your submissions before retrying."
      : "上传结果未知，重试前请先检查提交记录。");
    req.onload = () => {
      if (req.status === 201) location.href = "/studio/?project=" + encodeURIComponent(form.elements.project.value);
      else failed(req.response?.error, Number(req.getResponseHeader("Retry-After")));
    };
    const data = new FormData(form);
    file.disabled = engine.disabled = picker.inert = true;
    req.send(data);
  };
}
