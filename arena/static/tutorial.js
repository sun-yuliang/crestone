(() => {
  const root = document.querySelector(".tutorial");
  const tr = (zh, english) => en ? english : zh;
  const el = (tag, value, style) => {
    const node = document.createElement(tag);
    node.textContent = value;
    if (style) node.className = style;
    return node;
  };

  function choice(buttons, change) {
    buttons.forEach((button, index) => {
      button.onclick = () => {
        for (const item of buttons) item.setAttribute("aria-pressed", String(item === button));
        change(index);
      };
    });
  }

  function replay(board, setup = 0) {
    const view = new Board(board);
    const marker = document.createElementNS(board.namespaceURI, "circle");
    marker.setAttribute("r", ".16");
    marker.setAttribute("class", "suggestion");
    view.marker.after(marker);
    // The puzzle starts from an unnumbered position.
    if (setup) view.pieces.forEach((piece, index) => {
      const number = index < setup ? "" : index - setup + 1;
      piece.querySelector("text").textContent = number;
      const title = piece.querySelector("title");
      title.textContent = title.textContent.replace(/^\d+ · /, number ? number + " · " : "");
    });
    return (step, point) => {
      const end = setup + step;
      const finished = end === view.points.length;
      view.show(end, finished, step ? step + " · " + point : "");
      marker.toggleAttribute("hidden", !step || finished);
      if (!finished) marker.setAttribute("transform", view.pieces[end].getAttribute("transform"));
    };
  }

  function tactics(box) {
    const puzzle = JSON.parse(document.getElementById("problem").textContent);
    const board = box.querySelector(".board");
    const setup = puzzle.black.length + puzzle.white.length;
    const show = replay(board, setup);
    const choices = box.querySelectorAll("[data-choice]");
    const note = box.querySelector(".hint");
    const line = box.querySelector(".variation");
    const next = box.querySelector("[data-next]");
    // Anchor the buttons to the shared board's intersections at any screen size.
    const view = board.viewBox.baseVal;
    const pieces = board.querySelectorAll(".piece");
    for (const button of choices) {
      const index = puzzle.line.indexOf(button.dataset.choice);
      const piece = pieces[setup + index];
      const center = new DOMPoint().matrixTransform(piece.transform.baseVal.getItem(0).matrix)
        .matrixTransform(piece.parentNode.transform.baseVal.getItem(0).matrix);
      button.style.left = (center.x - view.x) / view.width * 100 + "%";
      button.style.top = (center.y - view.y) / view.height * 100 + "%";
      button.onclick = () => {
        if (index === 0) {
          draw(1);
          next.focus({preventScroll: true});
        } else {
          note.textContent = puzzle.hint;
          button.classList.add("tried");
        }
      };
    }
    function draw(step) {
      show(step, puzzle.line[step - 1]);
      for (const button of choices) {
        button.hidden = step > 0;
        button.classList.remove("tried");
      }
      note.textContent = puzzle.notes[step];
      line.replaceChildren();
      for (const [index, point] of puzzle.line.slice(0, step).entries()) {
        const chip = el("button", point, index % 2 ? "light-chip" : "dark-chip");
        chip.onclick = () => draw(index + 1);
        line.append(chip);
      }
      next.disabled = step === puzzle.line.length;
      next.textContent = !step ? tr("演示第一手", "Show first move") : next.disabled ?
        tr("演示完成", "Complete") : tr("下一手", "Next move") + " · " + puzzle.line[step];
      next.onclick = () => draw(step + 1);
    }
    box.querySelector("[data-reset]").onclick = () => draw(0);
    draw(0);
  }

  function game(box) {
    const lines = JSON.parse(document.getElementById("game-lines").textContent);
    const slider = box.querySelector("input");
    const prev = box.querySelector("[data-prev]");
    const next = box.querySelector("[data-next]");
    const boards = [...box.querySelectorAll(".board")];
    const players = boards.map(board => replay(board));
    let moves = lines[0];
    function draw(step) {
      slider.max = moves.length;
      slider.value = step;
      prev.disabled = step === 1;
      next.disabled = step === moves.length;
      const active = lines.indexOf(moves);
      boards.forEach((board, index) => board.toggleAttribute("hidden", index !== active));
      players[active](step, moves[step - 1]);
      box.querySelector("output").textContent = step + " / " + moves.length;
      box.querySelector("h3").textContent = (step % 2 ? tr("黑 ", "Black ") : tr("白 ", "White ")) +
        step + " · " + moves[step - 1];
      const main = active === 0;
      box.querySelector(".hint").textContent =
        step < 19 ? tr("橙点是下一手。留意第 5 行。", "Orange marks the next move. Watch row 5.") :
        step === 19 ? tr("黑棋做成活三。白棋该挡哪一端？", "Black has an open three. Which end should White block?") :
        step === 20 ? tr("白挡 E5，右端 I5 仍空着。", "White blocks E5, leaving I5 open.") :
        step === 21 ? tr("黑棋又做出活三。切换上方防点，比较两种应对。", "Another open three. Switch defenses above to compare.") :
        step === moves.length ? tr("黑棋连五。", "Five for Black.") :
        step === moves.length - 1 ? tr("白棋只能挡住一端。", "White can cover only one end.") :
        step === moves.length - 2 ? (main ? tr("G11 和 L6 都能赢。", "Both G11 and L6 win.") : tr("C7 和 H12 都能赢。", "Both C7 and H12 win.")) :
        main && step === 22 ? tr("白棋反冲四，黑棋必须挡 F10。", "White makes a counter-four. Black must block F10.") :
        !main && step === 29 ? tr("黑棋做出斜活三。", "Black makes a diagonal open three.") :
        !main && step === 30 ? tr("白棋反冲四，黑棋必须挡 J5。", "White makes a counter-four. Black must block J5.") :
        !main && step === 31 ? tr("黑棋借 J5 冲四，白棋必须补 I5。", "J5 threatens five. White must cover I5.") :
        step % 2 ? tr("白棋必须挡 ", "White must block ") + moves[step] :
        tr("白棋堵住了这个胜点。", "White blocks the winning point.");
    }
    choice(box.querySelectorAll(".switches button"), index => { moves = lines[index]; draw(22); });
    prev.onclick = () => draw(Number(slider.value) - 1);
    next.onclick = () => draw(Number(slider.value) + 1);
    slider.oninput = () => draw(Number(slider.value));
    box.querySelector("[data-reset]").onclick = () => draw(21);
    draw(21);
  }

  function search(box) {
    const slider = box.querySelector("input");
    const tree = box.querySelector("svg");
    const branches = {A: [6, 8, 7], B: [3, 9, 8], C: [4, 5, 7]};
    let order, events;
    function run(mode) {
      order = mode === 1 ? ["B", "C", "A"] : ["A", "B", "C"];
      events = [];
      let alpha = -Infinity;
      let best = "";
      for (const name of order) {
        let low = Infinity;
        for (const [index, score] of branches[name].entries()) {
          low = Math.min(low, score);
          const cut = mode !== 2 && low <= alpha && index < 2;
          if (index === 2 && low > alpha) {
            alpha = low;
            best = name;
          }
          events.push({name, index, low, cut, alpha, best});
          if (cut) break;
        }
      }
      slider.max = events.length;
      slider.value = events.length;
      draw();
    }
    function add(tag, attrs, value = "") {
      const node = document.createElementNS(tree.namespaceURI, tag);
      for (const [key, val] of Object.entries(attrs)) node.setAttribute(key, val);
      node.textContent = value;
      tree.append(node);
    }
    function drawNode(x, y, value, style = "") {
      add("rect", {x: x - 23, y: y - 16, width: 46, height: 32, rx: 8, class: style});
      add("text", {x, y: y + 6, class: style}, value);
    }
    function draw() {
      tree.replaceChildren();
      const count = Number(slider.value);
      const seen = events.slice(0, count);
      const now = seen.at(-1);
      let skipped = 0;
      for (const [i, name] of order.entries()) {
        const center = 90 + 180 * i;
        const branch = seen.filter(event => event.name === name);
        const end = branch.at(-1);
        add("line", {x1: 270, y1: 20, x2: center, y2: 87, class: now.best === name ? "chosen" : ""});
        branches[name].forEach((score, j) => {
          const x = center + 54 * (j - 1);
          const cut = end?.cut && j >= branch.length;
          if (cut) skipped++;
          const style = cut ? "pruned" : !branch[j] ? "unseen" : branch[j] === now ? "chosen" : "";
          add("line", {x1: center, y1: 87, x2: x, y2: 164, class: style});
          drawNode(x, 164, cut ? "×" : branch[j] ? score : "?", style);
        });
        const label = !end ? name : name + (end.index === 2 ? " " : "≤") + end.low;
        drawNode(center, 87, label, name === now.best ? "chosen" : "");
      }
      drawNode(270, 20, now.best ? now.best + " " + now.alpha : "?", "chosen");
      box.querySelector("output").textContent = count + " / " + events.length;
      box.querySelector("strong").textContent = Number.isFinite(now.alpha) ?
        tr("当前最佳 ", "Best so far ") + now.best + " · α = " + now.alpha : tr("正在检查第一手", "Checking first move");
      box.querySelector(".tree-summary span").textContent = en ?
        count + " evaluated · " + skipped + " skipped" : "已算 " + count + " 个叶子 · 剪去 " + skipped + " 个";
      box.querySelector("p").textContent = now.cut ?
        tr(now.name + " 最多得 " + now.low + " 分，无法超过 " + now.alpha + " 分。跳过虚线分支。",
           "White can hold " + now.name + " to " + now.low + " or less. It cannot beat " + now.alpha + ". Skip the dashed branches.") :
        count === events.length ? tr("黑棋选 A，保底 6 分。试试换顺序，比较叶子数量。", "A secures 6. Switch the order and compare leaf counts.") :
        tr("白棋会选让黑棋得分最低的应手。", "White chooses the reply that minimizes Black’s score.");
    }
    choice(box.querySelectorAll(".switches button"), run);
    slider.oninput = draw;
    run(0);
  }

  function mcts(box) {
    const slider = box.querySelector("input");
    const rows = box.querySelector(".visits");
    let edges, pick;
    function draw() {
      const c = Number(slider.value);
      const total = edges.reduce((sum, edge) => sum + edge.n, 0);
      for (const e of edges) {
        e.q = e.sum / e.n;
        e.bonus = c * e.p * Math.sqrt(total) / (1 + e.n);
        e.score = e.q + e.bonus;
      }
      pick = edges.reduce((a, b) => a.score >= b.score ? a : b);
      rows.replaceChildren();
      for (const e of edges) {
        const row = el("div", "", e === pick ? "picked" : "");
        const bar = el("div", "", "bar-track");
        for (const value of [e.q, e.bonus]) {
          const segment = document.createElement("span");
          segment.style.width = 100 * value / Math.max(1, pick.score) + "%";
          bar.append(segment);
        }
        row.append(el("b", e.move), el("small", "P " + e.p.toFixed(2) + " · n " + e.n), bar,
          el("span", e.q.toFixed(3) + " + " + e.bonus.toFixed(3)), el("b", e.score.toFixed(3)));
        rows.append(row);
      }
      box.querySelector("output").textContent = c.toFixed(1);
      box.querySelector("p").textContent = "N = " + total + tr("，下一次访问 ", ". Next visit to ") + pick.move +
        tr("。深色是均分 Q，橙色是探索奖励。", ". Bars show mean Q plus the orange exploration bonus.");
    }
    function reset() {
      edges = [{move: "A", p: .5, n: 12, sum: 8.4}, {move: "B", p: .35, n: 3, sum: 1.65}, {move: "C", p: .15, n: 1, sum: .4}];
      slider.value = 1.2;
      draw();
    }
    box.querySelector("[data-restart]").onclick = reset;
    box.querySelector("[data-simulate]").onclick = () => { pick.sum += .5; pick.n++; draw(); };
    slider.oninput = draw;
    reset();
  }

  for (const [name, setup] of Object.entries({"tactic-lab": tactics, "game-lab": game, "tree-lab": search, "mcts-lab": mcts})) {
    const box = root.querySelector("." + name);
    setup(box);
    box.hidden = false;
  }
  const menu = root.querySelector(".rule-menu");
  const toggle = menu.querySelector(".chapter-toggle");
  const links = [...menu.querySelectorAll("nav a")];
  function closeMenu() {
    toggle.setAttribute("aria-expanded", "false");
  }
  toggle.hidden = false;
  toggle.onclick = () => toggle.setAttribute("aria-expanded", toggle.getAttribute("aria-expanded") !== "true");
  menu.querySelector("nav").addEventListener("click", closeMenu);
  document.addEventListener("click", event => { if (!menu.contains(event.target)) closeMenu(); });
  menu.addEventListener("keydown", event => {
    if (event.key === "Escape" && toggle.getAttribute("aria-expanded") === "true") {
      closeMenu();
      toggle.focus();
    }
  });
  const sections = links.map(link => document.querySelector(link.hash));
  function markChapter() {
    const offset = document.querySelector("header").offsetHeight + (toggle.offsetWidth ? menu.offsetHeight : 0) + 45;
    const end = window.scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
    const active = end ? sections.length - 1 : Math.max(0, sections.findLastIndex(s => s.getBoundingClientRect().top <= offset));
    links.forEach((link, i) => i === active ? link.setAttribute("aria-current", "location") : link.removeAttribute("aria-current"));
  }
  window.addEventListener("scroll", markChapter, {passive: true});
  markChapter();
})();
