const en = document.documentElement.lang === "en";

// Only visible signed-in pages contribute to the online account estimate.
if (document.body.dataset.presence) {
  let last = 0;
  const ping = () => {
    if (document.hidden || Date.now() - last < 55000) return;
    last = Date.now();
    fetch(document.body.dataset.presence, {
      method: "POST", mode: "same-origin", headers: {"X-CSRFToken": document.body.dataset.csrf},
      signal: AbortSignal.timeout(10000)
    }).catch(() => {});
  };
  setInterval(ping, 60000);
  document.addEventListener("visibilitychange", ping);
  ping();
}
document.querySelector("#language").onclick = () => {
  document.cookie = `lang=${en ? "zh" : "en"}; path=/; max-age=31536000; SameSite=Lax`;
  const url = new URL(location.href);
  if (url.searchParams.has("lang")) {
    url.searchParams.delete("lang");
    location.assign(url);
  } else location.reload();
};

// Keep the current destination in view on narrow, scrollable navigation bars.
const nav = document.querySelector(".primary-nav");
const currentPage = nav.querySelector("[aria-current]");
if (currentPage && nav.scrollWidth > nav.clientWidth) {
  nav.scrollLeft = currentPage.offsetLeft - (nav.clientWidth - currentPage.offsetWidth) / 2;
}

const picker = document.querySelector(".project-picker");
const projectToggle = picker.querySelector("summary");
function closeProjects() {
  picker.open = false;
  projectToggle.focus();
}
for (const type of ["pointerdown", "focusin"]) {
  document.addEventListener(type, event => {
    if (picker.open && !picker.contains(event.target)) picker.open = false;
  });
}
picker.addEventListener("click", event => {
  if (event.target.closest("a[aria-current]")) {
    event.preventDefault();
    closeProjects();
  }
});
picker.addEventListener("keydown", event => {
  if (event.key === "Escape" && picker.open) {
    event.preventDefault();
    closeProjects();
    return;
  }
  if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
  event.preventDefault();
  picker.open = true;
  const links = [...picker.querySelectorAll("a")];
  const index = links.indexOf(document.activeElement);
  const next = event.key === "ArrowDown" ? index + 1 : index <= 0 ? links.length - 1 : index - 1;
  links[next % links.length].focus();
});

function setupCopy(button, source, help) {
  if (!button) return;
  const label = button.querySelector("span");
  const initial = label.textContent;
  button.hidden = false;
  let reset;
  function restore() {
    label.textContent = initial;
    button.classList.remove("copied");
  }
  button.onclick = async () => {
    clearTimeout(reset);
    restore();
    if (help) help.hidden = true;
    try {
      await navigator.clipboard.writeText(source.textContent.trim());
      button.classList.add("copied");
      label.textContent = en ? (help ? "Copied!" : "Copied") : "已复制";
    } catch {
      const details = source.closest("details");
      if (details) details.open = true;
      source.focus({preventScroll: true});
      window.getSelection().selectAllChildren(source);
      if (help) help.hidden = false;
      else label.textContent = en ? "Selected · Copy manually" : "已选中，请手动复制";
    }
    reset = setTimeout(restore, 2500);
  };
}
for (const button of document.querySelectorAll('button[data-copy]')) {
  const source = document.getElementById(button.getAttribute("aria-controls"));
  setupCopy(button, source, source.closest(".prompt-source").querySelector(".copy-help"));
}
setupCopy(document.querySelector(".copy-moves"), document.querySelector(".move-string"));

// Keep the same identity layout when a GitHub avatar is unavailable.
function avatarFallback(img) {
  const badge = document.createElement("span");
  badge.className = "avatar";
  badge.setAttribute("aria-hidden", "true");
  badge.textContent = img.dataset.initial;
  img.replaceWith(badge);
}
document.addEventListener("error", event => {
  if (event.target.matches?.(".github-avatar")) avatarFallback(event.target);
}, true);
for (const img of document.querySelectorAll(".github-avatar")) {
  if (img.complete && !img.naturalWidth) avatarFallback(img);
}

// Reuse rows across rank changes so avatars, focus and table scroll survive a poll.
function refreshTable(table, next) {
  if (!table.tHead.isEqualNode(next.tHead)) {
    table.replaceWith(next);
    return;
  }
  const body = table.tBodies[0];
  const rows = new Map([...body.rows].map(row => [row.dataset.row, row]));
  for (const [index, fresh] of [...next.tBodies[0].rows].entries()) {
    const row = rows.get(fresh.dataset.row);
    const before = body.rows[index] ?? null;
    if (!row) {
      body.insertBefore(fresh, before);
      continue;
    }
    rows.delete(fresh.dataset.row);
    if (table.id === "ranking") {
      const delta = Number(row.cells[0].textContent) - (index + 1);
      if (delta) {
        const cell = fresh.cells[0];
        cell.dataset.direction = delta > 0 ? "up" : "down";
        cell.title = en
          ? (delta > 0 ? "Up " : "Down ") + Math.abs(delta)
          : (delta > 0 ? "上升 " : "下降 ") + Math.abs(delta) + " 名";
        cell.setAttribute("aria-label", (index + 1) + ", " + cell.title);
        setTimeout(() => {
          delete cell.dataset.direction;
          cell.removeAttribute("title");
          cell.removeAttribute("aria-label");
        }, 3000);
      }
    }
    if (row !== before) {
      if (body.moveBefore) body.moveBefore(row, before);
      else body.insertBefore(row, before);
    }
    if (row.className !== fresh.className) row.className = fresh.className;
    // A relative timestamp can change without any change to the player.
    const time = row.querySelector("time[data-relative]");
    const stamp = fresh.querySelector("time[data-relative]");
    if (time && stamp && time.dateTime === stamp.dateTime && time.textContent !== stamp.textContent) {
      time.textContent = stamp.textContent;
    }
    const image = fresh.querySelector(".github-avatar");
    if (image && row.querySelector(".avatar")) avatarFallback(image);
    for (const [column, cell] of [...fresh.cells].entries()) {
      const current = row.cells[column];
      if (!current.isEqualNode(cell)) current.replaceWith(cell);
    }
  }
  for (const row of rows.values()) row.remove();
}

// Check settled scores cheaply. Periodically refresh metadata outside the scoring transaction.
function watchScores(refresh) {
  let busy = false, revision = "-", updated = 0;
  async function check(force = false) {
    if (document.hidden || busy) return;
    busy = true;
    try {
      const previous = force || performance.now() - updated >= 30000 ? "-" : revision;
      const next = await refresh({"X-Ladder-Revision": previous});
      if (next) {
        revision = next;
        updated = performance.now();
      }
    } finally {
      busy = false;
    }
  }
  setInterval(check, 2000);
  document.addEventListener("visibilitychange", () => check(true));
  window.addEventListener("pageshow", event => { if (event.persisted) check(true); });
}

// Filter the fully loaded ladder without renumbering the standings.
const search = document.querySelector("#ladder-search");
if (search) {
  const results = document.querySelector("#standing-results");
  function filterLadder() {
    const empty = results.querySelector("#no-results");
    search.closest("label").hidden = !empty;
    if (!empty) return;
    const query = search.value.trim().replace(/^@/, "").toLowerCase();
    let found = false;
    for (const row of results.querySelectorAll("tbody tr")) {
      const name = row.querySelector(".name").textContent.toLowerCase();
      const owner = row.querySelector(".by-owner")?.textContent.trim().toLowerCase() || "";
      row.hidden = !name.includes(query) && !owner.includes(query);
      if (!row.hidden) found = true;
    }
    empty.hidden = found;
  }
  search.addEventListener("input", filterLadder);
  window.addEventListener("pageshow", filterLadder);
  filterLadder();

  watchScores(async headers => {
    try {
      const response = await fetch(document.querySelector("#standings").dataset.url, {
        headers, signal: AbortSignal.timeout(10000)
      });
      if (!response.ok || response.status === 204) return;
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const ranking = doc.querySelector("#ranking");
      if (!ranking || document.hidden) return;
      localize(doc);
      if (Boolean(results.querySelector("#no-results")) !== Boolean(doc.querySelector("#no-results"))) {
        results.replaceChildren(...doc.body.children);
      } else {
        refreshTable(results.querySelector("#ranking"), ranking);
      }
      filterLadder();
      return response.headers.get("X-Ladder-Revision");
    } catch {
      // Keep the last successful snapshot until the next poll.
    }
  });
}

function setupMoveNumbers() {
  const container = document.querySelector(".library, .replay");
  const toggle = container?.querySelector(".number-switch");
  if (!toggle) return;
  function numbers(visible) {
    container.classList.toggle("no-numbers", !visible);
    toggle.setAttribute("aria-pressed", String(visible));
  }
  try { numbers(localStorage.getItem("crestone-move-numbers") !== "off"); } catch {}
  toggle.hidden = false;
  toggle.onclick = () => {
    const visible = toggle.getAttribute("aria-pressed") !== "true";
    numbers(visible);
    try { localStorage.setItem("crestone-move-numbers", visible ? "on" : "off"); } catch {}
  };
}
setupMoveNumbers();

const relative = new Intl.RelativeTimeFormat(en ? "en" : "zh-CN", {numeric: "always"});

function timeAgo(date) {
  const age = (Date.now() - date.getTime()) / 1000;
  if (age < 60) return en ? "Just now" : "刚刚";
  const [size, unit] = age < 3600 ? [60, "minute"] : age < 86400 ? [3600, "hour"] : [86400, "day"];
  const text = relative.format(-Math.floor(age / size), unit);
  return en ? text : text.replace(/(\d)(?=[^\d,])/g, "$1 ");
}

function localize(root = document) {
  for (const el of root.querySelectorAll("time")) {
    const date = new Date(el.dateTime);
    el.title = date.toLocaleString();
    el.textContent = el.hasAttribute("data-relative") ? timeAgo(date) : date.toLocaleString(en ? "en-GB" : "zh-CN", {
      year: el.hasAttribute("data-year") ? "numeric" : undefined,
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false
    });
  }
  for (const el of root.querySelectorAll("[data-ms]")) {
    const ms = Number(el.dataset.ms);
    el.title = ms + " ms";
    el.textContent = ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(2) + " s";
  }
}

localize();
if (document.querySelector("time[data-relative]")) setInterval(localize, 60000);

const evidence = document.querySelector("#similarity-evidence");
if (evidence) {
  document.addEventListener("click", event => {
    const trigger = event.target.closest(".score-open");
    if (!trigger) return;
    evidence.querySelector(".evidence-body").replaceChildren(trigger.nextElementSibling.content.cloneNode(true));
    evidence.showModal();
    evidence.scrollTop = 0;
  });
  evidence.addEventListener("click", event => {
    if (event.target !== evidence) return;
    const rect = evidence.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) evidence.close();
  });
}

async function refreshComparisons() {
  const results = document.querySelector("#comparison-results[data-pending]");
  if (!results) return;
  try {
    if (document.hidden || evidence?.open) return;
    const response = await fetch(location.href, {signal: AbortSignal.timeout(10000)});
    if (!response.ok) return;
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    const next = doc.querySelector("#comparison-results");
    if (next && !evidence.open && !document.hidden) {
      localize(next);
      results.replaceWith(next);
    }
  } catch {
    // Retry temporary connection failures without losing the displayed results.
  } finally {
    if (document.querySelector("#comparison-results[data-pending]")) setTimeout(refreshComparisons, 2000);
  }
}
if (document.querySelector("#comparison-results[data-pending]")) setTimeout(refreshComparisons, 2000);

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
      const response = await fetch(location.href, {signal: AbortSignal.timeout(10000)});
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

function renderNotices(container, lines) {
  const list = container.querySelector(".banner-lines");
  if (list.children.length === lines.length &&
      lines.every((text, index) => list.children[index].textContent === text)) return;
  list.replaceChildren(...lines.map(text => {
    const item = document.createElement("bdi");
    item.dataset.bannerText = "";
    item.textContent = text;
    return item;
  }));
}

function setupSiteBanner() {
  const banner = document.getElementById("site-banner");
  if (!banner) return;
  let pending = false;
  async function refresh() {
    if (pending || document.hidden) return;
    pending = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch(banner.dataset.source, {cache: "no-store", credentials: "omit", signal: controller.signal});
      if (!response.ok) return;
      const {text} = await response.json();
      if (typeof text !== "string") return;
      renderNotices(banner, text ? text.split("\n") : []);
      banner.hidden = !text;
    } catch {
      // Keep the last confirmed state on a transient network failure.
    } finally {
      clearTimeout(timeout);
      pending = false;
    }
  }
  setInterval(refresh, 20000);
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });

  const editor = document.getElementById("banner-editor");
  if (!editor) return;
  const list = editor.querySelector("#notice-list");
  const preview = editor.querySelector(".banner-preview");
  const publish = editor.querySelector('[value="publish"]');
  const add = editor.querySelector("#add-notice");
  const undo = editor.querySelector("#undo-notice");
  const removed = [];
  add.hidden = false;

  function updatePreview(changed = true) {
    if (changed) editor.parentElement.querySelector('[role="status"]')?.remove();
    const rows = [...list.children];
    const lines = [];
    rows.forEach((row, index) => {
      const input = row.querySelector("input");
      input.id = "notice-" + (index + 1);
      row.querySelector("label").htmlFor = input.id;
      row.querySelector("label span").textContent = index + 1;
      row.querySelector("small span").textContent = input.value.length;
      row.querySelector(".notice-controls").hidden = rows.length === 1;
      row.querySelector('[data-move="up"]').disabled = index === 0;
      row.querySelector('[data-move="down"]').disabled = index === rows.length - 1;
      if (input.value.trim()) lines.push(input.value.trim());
    });
    add.disabled = rows.length >= Number(editor.dataset.maximum);
    undo.hidden = !removed.length;
    undo.disabled = add.disabled;
    renderNotices(preview, lines);
    preview.hidden = !lines.length;
    publish.disabled = lines.length !== rows.length;
  }

  add.onclick = () => {
    const row = list.firstElementChild.cloneNode(true);
    row.querySelector("input").value = "";
    list.append(row);
    updatePreview();
    row.querySelector("input").focus();
  };
  undo.onclick = () => {
    const {row, index} = removed.pop();
    list.insertBefore(row, list.children[index] ?? null);
    updatePreview();
    row.querySelector("input").focus();
  };
  list.onclick = event => {
    const button = event.target.closest("button");
    if (!button) return;
    const row = button.closest(".notice-row");
    if (button.hasAttribute("data-remove")) {
      removed.push({row, index: [...list.children].indexOf(row)});
      row.remove();
      updatePreview();
      undo.focus();
      return;
    }
    if (button.dataset.move === "up") row.previousElementSibling.before(row);
    else row.nextElementSibling.after(row);
    updatePreview();
    (button.disabled ? row.querySelector("input") : button).focus();
  };
  list.addEventListener("input", updatePreview);
  updatePreview(false);
}
setupSiteBanner();
