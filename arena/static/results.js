const results = document.querySelector(".page.games");

function drawChart(container, inspected) {
  const key = container.dataset.series;
  const series = JSON.parse(document.getElementById(key).textContent);
  const releases = key === "release-points";
  const picker = results.querySelector(".version-picker select");
  const width = container.clientWidth, height = container.clientHeight;
  const left = 45, right = width - 26, bottom = height - 28;
  const last = series.length - 1;
  const ratings = series.map(point => point[1]).filter(value => value !== null);
  if (!ratings.length) return;
  const min = ratings.reduce((a, b) => Math.min(a, b)), max = ratings.reduce((a, b) => Math.max(a, b));
  const mid = Math.round((min + max) / 20) * 10;
  const step = Math.max(10, Math.ceil(Math.max(max - mid, mid - min) / 20) * 10);
  const x = i => last ? left + (right - left) * (releases ? i / last : series[i][0] / series[last][0]) : (left + right) / 2;
  const y = rating => 36 + (bottom - 36) * (0.5 - (rating - mid) / (4 * step));
  const selected = releases ? series.findIndex(point => point[2] === Number(picker.value)) : last;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("aria-hidden", "true");
  function add(tag, attributes, content) {
    const element = document.createElementNS(svg.namespaceURI, tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    if (content !== undefined) element.textContent = content;
    svg.append(element);
    return element;
  }
  for (let i = -2; i <= 2; i++) {
    const rating = mid + i * step;
    add("line", {x1: left, x2: right, y1: y(rating), y2: y(rating)});
    add("text", {x: left - 10, y: y(rating) + 4, "text-anchor": "end"}, rating);
  }
  const ticks = Math.max(1, Math.floor((right - left) / 54));
  let path = "", previous = -Infinity;
  series.forEach(([label, rating], i) => {
    if (i === last || (x(i) - previous >= (right - left) / ticks - 1 && right - x(i) >= 45)) {
      add("text", {x: x(i), y: height - 6, "text-anchor": "middle"}, label);
      previous = x(i);
    }
    if (rating !== null) path += (i && series[i - 1][1] !== null ? "L" : "M") + x(i) + "," + y(rating);
  });
  add("path", {d: path, class: "trace"});
  if (releases && last < (right - left) / 10) {
    series.forEach(([, rating], i) => {
      if (rating !== null) add("circle", {cx: x(i), cy: y(rating), r: i === selected ? 6 : 4});
    });
  }
  const guide = add("line", {class: "guide", y1: 8, y2: bottom});
  const dot = add("circle", {class: "marker", r: 5});
  const tip = document.createElement("output");
  container.replaceChildren(svg, tip);
  let index;
  function show(i) {
    index = i;
    const [label, value] = series[i];
    guide.setAttribute("x1", x(i));
    guide.setAttribute("x2", x(i));
    dot.setAttribute("cx", x(i));
    dot.setAttribute("cy", y(value ?? mid));
    dot.style.display = value === null ? "none" : "";
    const unit = releases ? "" : en ? " games" : " 局";
    tip.textContent = label + unit + " · " + (value ?? "—");
    tip.style.left = Math.min(width - tip.offsetWidth, Math.max(0, x(i) - tip.offsetWidth / 2)) + "px";
    tip.style.top = Math.max(0, y(value ?? mid) - 35) + "px";
    container.setAttribute("aria-valuenow", i);
    container.setAttribute("aria-valuetext", tip.textContent + " Elo");
  }
  function nearest(event) {
    const target = event.clientX - svg.getBoundingClientRect().left;
    let low = 0, high = last;
    while (low < high) {
      const i = Math.floor((low + high) / 2);
      if (target > (x(i) + x(i + 1)) / 2) low = i + 1;
      else high = i;
    }
    return low;
  }
  function select(i) {
    picker.value = series[i][2];
    picker.form.requestSubmit();
  }
  container.tabIndex = 0;
  container.setAttribute("role", "slider");
  container.setAttribute("aria-valuemin", 0);
  container.setAttribute("aria-valuemax", last);
  container.onpointermove = event => show(nearest(event));
  container.onpointerleave = event => { if (event.pointerType === "mouse") show(selected); };
  container.onclick = event => releases ? select(nearest(event)) : show(nearest(event));
  container.onkeydown = event => {
    if (releases && event.key === "Enter") return select(index);
    const steps = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: 1, ArrowDown: -1, Home: -last, End: last};
    if (!(event.key in steps)) return;
    event.preventDefault();
    show(Math.min(last, Math.max(0, index + steps[event.key])));
  };
  show(Math.min(inspected ?? selected, last));
}

const charts = new ResizeObserver(entries => {
  for (const {target} of entries) if (target.isConnected && target.clientWidth) drawChart(target);
});
function setupResults() {
  charts.disconnect();
  for (const chart of results.querySelectorAll(".chart")) charts.observe(chart);
  const row = results.querySelector(".target-row");
  if (row) {
    const box = row.closest(".scroll");
    box.scrollTop = row.offsetTop - (box.clientHeight - row.offsetHeight) / 2;
  }
}
setupResults();

let pending;
let displayed = location.href;
const error = document.createElement("small");
error.setAttribute("role", "alert");
error.className = "game-filter-error";
results.before(error);

function savePosition() {
  const values = {};
  for (const input of results.querySelectorAll("input[type=search]")) {
    values[input.name] = input.name === "opponent" ? input.defaultValue : input.value;
  }
  history.replaceState({y: scrollY, expanded: results.querySelector("details")?.open, values}, "");
}

function restorePosition() {
  const state = history.state;
  if (!state?.values) return;
  const details = results.querySelector("details");
  if (details) details.open = state.expanded;
  for (const input of results.querySelectorAll("input[type=search]")) input.value = state.values[input.name] ?? input.value;
  window.scrollTo(0, state.y);
}

function refreshResults(next) {
  // Keep the search forms, open details and scroll containers in place.
  for (const selector of [
    "#players", ".game-summary", ".game-list", "#history summary", "#history input[name=version]",
    ".version-picker select", ".chart-head small", ".scope-note", ".analysis-head"
  ]) {
    const current = results.querySelector(selector);
    const replacement = next.querySelector(selector);
    if (!current || !replacement || current.isEqualNode(replacement)) continue;
    if (current.matches("select, summary")) current.replaceChildren(...replacement.childNodes);
    else current.replaceWith(replacement);
  }
  for (const selector of [".releases table", ".nearby table"]) {
    const table = results.querySelector(selector);
    if (table) refreshTable(table, next.querySelector(selector));
  }
  for (const chart of results.querySelectorAll(".chart")) {
    const data = document.getElementById(chart.dataset.series);
    const series = next.querySelector("#" + data.id);
    if (data.textContent !== series.textContent) {
      data.textContent = series.textContent;
      const inspecting = chart.matches(":hover, :focus");
      drawChart(chart, inspecting ? Number(chart.getAttribute("aria-valuenow")) : undefined);
    }
  }
}

async function updateResults(url, {restoring = false, headers} = {}) {
  const refresh = Boolean(headers);
  const switching = !restoring && !refresh && !url.hash &&
    (url.searchParams.has("q") || url.searchParams.has("engine"));
  const current = results.querySelector("#history");
  if (switching && current?.open) {
    url.searchParams.set("details", "1");
    if (Number(current.dataset.page) > 1) url.searchParams.set("page", current.dataset.page);
  }
  pending?.abort();
  const request = pending = new AbortController();
  if (!refresh) {
    results.setAttribute("aria-busy", "true");
    error.textContent = "";
  }
  try {
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(15000)]);
    const response = await fetch(url, {signal, headers, mode: "same-origin"});
    if (refresh && response.status === 204) return;
    if (!response.ok) throw new Error("Game results unavailable");
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    if (signal.aborted) return;
    const next = doc.querySelector(".page.games");
    if (!next) throw new Error("Missing game list");
    localize(next);
    const same = results.querySelector("#history input[name=engine]")?.value ===
      next.querySelector("#history input[name=engine]")?.value;
    if (refresh) {
      if (document.hidden) return;
      const revision = response.headers.get("X-Ladder-Revision");
      if (same) {
        refreshResults(next);
        return revision;
      }
      // A first approved release can turn the empty page into a player view.
      next.querySelector("[name=q]").value = results.querySelector("[name=q]").value;
      document.title = doc.title;
      results.replaceChildren(...next.childNodes);
      setupResults();
      return revision;
    }
    const y = scrollY;
    const focus = document.activeElement;
    const selector = focus.matches("select,input") ? "[name=" + focus.name + "]:not([type=hidden])" :
      focus.matches(".chart") ? "[data-series=" + focus.dataset.series + "]" : ".target-row a";
    if (!restoring && url.href !== displayed) {
      savePosition();
      history.pushState(null, "", url);
    }
    displayed = url.href;
    document.title = doc.title;
    results.replaceChildren(...next.childNodes);
    setupResults();
    if (restoring) restorePosition();
    else if (url.hash === "#history" && results.querySelector("#history")) {
      const details = results.querySelector("#history");
      details.open = true;
      details.scrollIntoView();
      details.querySelector(focus.matches("select,input") ? selector : "summary")?.focus({preventScroll: true});
    } else {
      window.scrollTo(0, switching || (same && results.querySelector("#history")) ? y : 0);
      if (same) results.querySelector(selector)?.focus({preventScroll: true});
    }
    savePosition();
  } catch {
    if (request.signal.aborted || refresh) return;
    for (const select of results.querySelectorAll("select")) {
      const selected = select.querySelector("[selected]");
      if (selected) select.value = selected.value;
    }
    if (restoring) history.replaceState(history.state, "", displayed);
    error.textContent = en ? "Could not load games. Please try again." : "对局加载失败，请重试。";
  } finally {
    if (pending === request) {
      pending = null;
      results.removeAttribute("aria-busy");
    }
  }
}

results.addEventListener("input", event => {
  const input = event.target;
  if (input.name !== "opponent" || event.isComposing || !input.defaultValue || input.value) return;
  input.form.requestSubmit();
  // Do not overwrite a new search if the clear request is still in flight.
  const clearing = pending;
  input.addEventListener("input", () => clearing?.abort(), {once: true});
});
results.addEventListener("change", event => {
  if (event.target.matches("select")) event.target.form.requestSubmit();
});
results.addEventListener("submit", event => {
  event.preventDefault();
  // A form without an action inherits the current URL, including a stale #history.
  const url = new URL(event.target.action);
  if (!event.target.hasAttribute("action")) url.hash = "";
  const data = new FormData(event.target);
  const input = event.target.elements.opponent;
  if (input && input.value !== input.defaultValue) data.delete("against");
  if (input && !input.value) data.delete("opponent");
  url.search = new URLSearchParams(data);
  updateResults(url);
});
results.addEventListener("click", event => {
  if (event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.defaultPrevented) return;
  const link = event.target.closest("a") || (window.getSelection().isCollapsed &&
    event.target.closest(".releases tbody tr,.nearby tbody tr")?.querySelector(".name"));
  if (!link) return;
  if (link.pathname !== location.pathname || link.origin !== location.origin) {
    savePosition();
    return;
  }
  event.preventDefault();
  updateResults(new URL(link.href));
});
window.addEventListener("popstate", () => {
  if (location.href !== displayed) updateResults(new URL(location.href), {restoring: true});
  else pending?.abort();
});
window.addEventListener("pagehide", () => pending?.abort());
window.addEventListener("pageshow", restorePosition);

watchScores(headers => {
  if (!pending) return updateResults(new URL(displayed), {headers});
});
