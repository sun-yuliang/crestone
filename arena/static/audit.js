(() => {
  const data = JSON.parse(document.getElementById("audit-data").textContent);
  const panels = document.querySelectorAll(".audit-panel");
  let mode = "hours";

  function draw(panel) {
    const rows = data[mode];
    const plot = panel.querySelector(".plot");
    const keys = [...panel.querySelectorAll("[data-key][aria-pressed=true]")];
    const values = keys.flatMap(b => rows.map(row => row[b.dataset.key])).filter(v => v !== null);
    const last = rows.length - 1;
    const max = Math.max(1, ...values);
    const unit = 10 ** Math.floor(Math.log10(max / 4));
    const step = Math.ceil(max / (4 * unit)) * unit;
    const ceiling = mode === "hours" ? Math.ceil(step) * 4 : step * 4;
    const width = plot.clientWidth, bottom = plot.clientHeight - 30;
    const left = Math.max(30, Math.ceil(ceiling).toString().length * 8 + 12);
    const span = width - left - 10;
    const x = i => left + span * i / last;
    const y = v => bottom - (bottom - 16) * v / ceiling;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    const tip = document.createElement("div");
    tip.className = "plot-tip";
    tip.hidden = true;
    plot.replaceChildren(svg, tip);
    plot.setAttribute("aria-valuemax", last);
    function add(tag, attrs, text) {
      const element = document.createElementNS(svg.namespaceURI, tag);
      for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
      if (text) element.textContent = text;
      svg.append(element);
      return element;
    }
    for (let i = 0; i <= 4; i++) {
      const v = i * ceiling / 4;
      add("line", {x1: left, x2: width - 10, y1: y(v), y2: y(v)});
      add("text", {x: left - 7, y: y(v) + 4, "text-anchor": "end"}, String(+v.toFixed(2)));
    }
    const ticks = Math.max(2, Math.min(8, Math.floor(span / (last > 24 ? 110 : 64))));
    for (let t = 0; t < ticks; t++) {
      const i = Math.round(t * last / (ticks - 1));
      const anchor = !t ? "start" : t === ticks - 1 ? "end" : "middle";
      add("text", {x: x(i), y: bottom + 22, "text-anchor": anchor},
        last > 24 ? rows[i].label : rows[i].label.slice(-5));
    }

    for (const button of keys) {
      const key = button.dataset.key;
      let path = "";
      rows.forEach((row, i) => {
        const value = row[key];
        if (value === null) return;
        const first = !i || rows[i-1][key] === null;
        path += (first ? "M" : "L") + x(i) + " " + y(value);
        if (last < 24 || first || i === last || rows[i+1][key] === null) {
          add("circle", {class: button.className, cx: x(i), cy: y(value), r: 3.5});
        }
      });
      add("path", {class: button.className, d: path});
    }
    if (!values.length) {
      add("text", {x: left + span / 2, y: bottom / 2, "text-anchor": "middle"},
        en ? "No observations yet" : "暂无可用数据");
    }
    const cursor = add("line", {class: "cursor", y1: 12, y2: bottom, visibility: "hidden"});
    let index = last;
    function show(i, visible = true) {
      index = Math.max(0, Math.min(i, last));
      cursor.setAttribute("x1", x(index));
      cursor.setAttribute("x2", x(index));
      cursor.setAttribute("visibility", visible ? "visible" : "hidden");
      const row = rows[index];
      tip.textContent = row.label;
      const spoken = [row.label];
      for (const button of keys) {
        const line = document.createElement("div");
        const number = document.createElement("b");
        line.className = button.className;
        line.textContent = button.querySelector("span").textContent;
        number.textContent = row[button.dataset.key] ?? "—";
        spoken.push(line.textContent + " " + number.textContent);
        line.append(number);
        tip.append(line);
      }
      plot.setAttribute("aria-valuenow", index);
      plot.setAttribute("aria-valuetext", spoken.join(", "));
      tip.hidden = !visible;
      tip.style.left = Math.max(0, Math.min(width - tip.offsetWidth,
        x(index) + 14 + tip.offsetWidth > width ? x(index) - tip.offsetWidth - 14 : x(index) + 14)) + "px";
    }
    plot.onpointermove = plot.onpointerdown = event => {
      show(Math.round((event.clientX - plot.getBoundingClientRect().left - left) * last / span));
    };
    plot.onpointerleave = event => { if (event.pointerType === "mouse") show(index, false); };
    plot.onfocus = () => show(index);
    plot.onblur = () => show(index, false);
    plot.onkeydown = event => {
      const next = {Home: 0, End: last, ArrowLeft: index - 1, ArrowRight: index + 1};
      if (!(event.key in next)) return;
      event.preventDefault();
      show(next[event.key]);
    };
    show(last, false);
  }

  const observer = new ResizeObserver(entries => {
    for (const {target} of entries) draw(target.closest(".audit-panel"));
  });
  for (const panel of panels) {
    observer.observe(panel.querySelector(".plot"));
    panel.querySelector(".audit-series").onclick = event => {
      const button = event.target.closest("button");
      if (!button) return;
      const selected = button.getAttribute("aria-pressed") === "true";
      if (selected && panel.querySelectorAll('[aria-pressed=true]').length === 1) return;
      button.setAttribute("aria-pressed", !selected);
      draw(panel);
    };
  }
  for (const button of document.querySelectorAll("[data-mode]")) {
    button.onclick = () => {
      mode = button.dataset.mode;
      for (const choice of document.querySelectorAll("[data-mode]")) choice.setAttribute("aria-pressed", choice === button);
      document.querySelector("#average-note").hidden = mode !== "averages";
      panels.forEach(draw);
    };
  }
  const live = document.querySelector(".audit-live");
  const status = live.querySelector(".live-indicator");
  const normal = status.textContent;
  async function refresh() {
    if (document.hidden) return;
    try {
      const response = await fetch(live.dataset.source, {cache: "no-store", signal: AbortSignal.timeout(10000)});
      if (!response.ok) throw new Error(response.status);
      const values = await response.json();
      for (const item of live.querySelectorAll("[data-live]")) item.textContent = values[item.dataset.live];
      live.classList.remove("stale");
      status.textContent = normal;
    } catch {
      live.classList.add("stale");
      status.textContent = en ? "Update failed" : "更新失败";
    }
  }
  setInterval(refresh, 20000);
  document.addEventListener("visibilitychange", refresh);
})();
