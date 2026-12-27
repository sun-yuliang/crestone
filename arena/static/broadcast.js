(() => {
  const root = document.querySelector("#broadcast");
  const list = root.querySelector(".broadcasts");
  const toggle = root.querySelector("#broadcast-toggle");
  const template = document.querySelector("#broadcast-card");
  const mine = root.querySelector("#broadcast-mine");
  const status = root.querySelector("#broadcast-status");
  const empty = status.textContent;
  const boards = [];
  let seen = new Set(), pending = [], active, nextSlot = 0;
  const CAPACITY = 6, COLLAPSED = 3, MIN_MOVE_MS = 50, HOLD = 3000, RETRY = 3000;
  let expanded = false, showingMine = false;
  const switching = () => Boolean(mine?.checked) !== showingMine;
  let timer, frame, request;
  let retryAt = 0, visible = true;
  speechSwitch(root, () => {
    for (const board of boards) board.voices.expire(Infinity);
    schedule();
  });

  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (entry.target === root) visible = entry.isIntersecting;
      else {
        const board = boards.find(b => b.card === entry.target);
        if (board) board.inView = entry.intersectionRatio >= 0.15;
      }
    }
    visibilityChanged();
  }, {threshold: [0, 0.15]});

  function fitNames(panel) {
    if (!panel.clientWidth) return;
    const names = [...panel.querySelectorAll(".rivals b")];
    for (const name of names) {
      name.style.maxWidth = "";
      name.style.transform = "";
    }
    for (const name of names) {
      const side = name.parentElement;
      const room = side.getBoundingClientRect().width - side.querySelector(".stone").offsetWidth -
        parseFloat(getComputedStyle(side).columnGap);
      const width = name.getBoundingClientRect().width;
      // Keep extreme names legible and expose the full text on tap or focus.
      const scale = Math.max(.58, Math.min(1, room / width));
      if (scale < 1) {
        name.style.maxWidth = room / scale + "px";
        name.style.transform = "scaleX(" + scale + ")";
      }
      if (width * scale > room + .01) {
        side.dataset.full = name.textContent;
        name.tabIndex = 0;
      } else {
        delete side.dataset.full;
        name.removeAttribute("tabindex");
      }
    }
  }

  const nameObserver = new ResizeObserver(entries => {
    for (const {target} of entries) fitNames(target);
  });

  function show(board, count, finished) {
    const {card, game, view} = board;
    view.show(count, finished && game.reason === "five");
    const winner = finished ? game.winner : "";
    if (card.dataset.winner !== winner) card.dataset.winner = winner;
    describe(board, count, winner);
  }

  function describe({card, game, points}, count, winner) {
    const side = winner || (count % 2 ? "white" : "black");
    const [x, y] = points[count - 1] || [];
    const square = count ? "ABCDEFGHIJKLMNO"[x] + (15 - y) : "—";
    const color = side === "white" ? (en ? "White" : "白方") : (en ? "Black" : "黑方");
    const draw = side === "draw";
    const turn = draw ? (en ? "Draw" : "和棋") : color + (winner
      ? (en ? " wins" : game.reason === "five" ? "连五获胜" : "获胜")
      : (en ? " to play" : "走棋"));
    const marker = card.querySelector(".broadcast-meta .stone");
    marker.hidden = draw;
    marker.className = "stone " + side;
    card.querySelector(".turn-label").textContent = turn;
    const label = card.querySelector(".move-label");
    label.querySelector(".ply").textContent = count;
    label.querySelector(".square").textContent = square;
    card.querySelector(".board").setAttribute("aria-label", label.textContent + ", " + (draw ? "" : game[side] + " · ") + turn);
  }

  function start(board, now) {
    const {card, view} = board;
    const game = pending.shift();
    seen.add(game.id);
    board.game = game;
    board.active = active;
    board.points = game.opening.concat(game.moves.map(([x, y]) => [x, y]));
    // All deadlines share one origin. Rounding to a display frame must not
    // shift every subsequent move by the same rounding error.
    let elapsed = 0;
    board.timeline = game.moves.map(([, , ms]) => {
      elapsed += Math.max(MIN_MOVE_MS, ms);
      return elapsed;
    });
    // A fault consumes thinking time but adds no stone.
    if (game.reason !== "five" && game.reason !== "full") {
      board.timeline.push(elapsed + game.fault_ms);
    }
    if (!board.visible) board.paused = now;
    board.started = now;
    board.step = 0;
    board.due = now + board.timeline[0];
    board.ready = Infinity;
    card.dataset.id = game.id;
    view.reset(board.points);
    board.voices.reset([[game.black, ""], [game.white, ""]], game.reports);
    fitNames(board.voices.panel);
    show(board, game.opening.length, false);
  }

  function finish(board) {
    show(board, board.points.length, true);
    board.due = Infinity;
    board.ready = performance.now() + HOLD;
  }

  function paint(now) {
    frame = null;
    if (document.hidden || !visible) return;
    for (const board of boards) {
      if (!board.visible) continue;
      board.voices.expire(now);
      if (board.due > now) continue;
      // A stalled renderer cannot show missed frames. Resume the sequence
      // from this frame instead of flashing overdue stones in quick succession.
      const late = now - board.due;
      if (late >= MIN_MOVE_MS / 2) board.started += late;
      board.step++;
      if (board.step <= board.game.moves.length) {
        board.voices.advance(board.game.opening.length + board.step, now);
      }
      if (board.step === board.timeline.length) {
        finish(board);
      } else {
        show(board, board.game.opening.length + board.step, false);
        board.due = board.started + board.timeline[board.step];
      }
    }
    schedule();
  }

  function addBoard() {
    const card = template.content.firstElementChild.cloneNode(true);
    const view = new Board(card.querySelector(".board"), "slot-" + nextSlot++ + "-");
    const board = {card, view, voices: new EngineVoices(card), visible: true, inView: true};
    boards.push(board);
    list.append(card);
    observer.observe(card);
    nameObserver.observe(board.voices.panel);
    return board;
  }

  function updateClock(board, now) {
    const running = !document.hidden && visible && board.inView && !board.card.hidden;
    if (board.visible === running) return;
    board.visible = running;
    if (!running) {
      board.paused = now;
    } else {
      const delay = now - board.paused;
      board.started += delay;
      board.due += delay;
      board.ready += delay;
      board.voices.delay(delay);
    }
  }

  function layout() {
    toggle.hidden = boards.length <= COLLAPSED;
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.querySelector("span").textContent = expanded
      ? (en ? "Show less" : "收起")
      : (en ? "Show all" : "展开");
    const now = performance.now();
    boards.forEach((board, i) => {
      board.card.hidden = !expanded && i >= COLLAPSED;
      updateClock(board, now);
    });
  }

  toggle.addEventListener("click", () => {
    expanded = !expanded;
    layout();
    schedule();
  });

  function removeBoard(board) {
    observer.unobserve(board.card);
    nameObserver.unobserve(board.voices.panel);
    board.card.remove();
    boards.splice(boards.indexOf(board), 1);
  }

  function switchFeed(games, now) {
    // Commit the new selection in one frame. Keep shared games running in place.
    showingMine = mine.checked;
    seen = new Set(games.map(game => game.id));
    const kept = new Set(boards.map(board => board.game.id));
    pending = games.filter(game => !kept.has(game.id));
    for (const board of [...boards]) {
      if (seen.has(board.game.id)) board.active = active;
      else if (pending.length) start(board, now);
      else removeBoard(board);
    }
    while (pending.length) start(addBoard(), now);
  }

  function fill(data) {
    const now = performance.now();
    active = data.active;
    if (switching()) switchFeed(data.games, now);
    else rotate(data.games, now);
    status.hidden = boards.length > 0;
    status.textContent = showingMine
      ? (en ? "No games for your current ladder version yet." : "你的最新天梯版本暂无对局。")
      : empty;
    layout();
  }

  function rotate(games, now) {
    // A snapshot ranks candidates, never the cards already on screen.
    pending = games.filter(game => game.moves && !seen.has(game.id));
    seen = new Set(games.filter(game => !game.moves || seen.has(game.id)).map(game => game.id));
    const ready = boards.filter(board => board.visible && board.ready <= now)
      .sort((a, b) => a.ready - b.ready);
    // Grow a sparse feed before recycling a slot, including a new personal feed.
    while (pending.length && boards.length < games.length) start(addBoard(), now);
    for (const board of ready) {
      if (pending.length) start(board, now);
      else if (board.active !== active) removeBoard(board);
    }
  }

  mine?.addEventListener("change", () => {
    request?.abort();
    request = null;
    pending = [];
    if (switching()) retryAt = 0;
    schedule();
  });

  async function refresh() {
    const url = new URL(root.dataset.url, location.href);
    pending = [];
    if (mine?.checked) url.searchParams.set("mine", "1");
    if (!switching()) {
      for (const board of boards) url.searchParams.append("known", board.game.id);
    }
    const controller = request = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4000);
    try {
      const response = await fetch(url, {signal: controller.signal, credentials: mine?.checked ? "same-origin" : "omit"});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (controller !== request) return;
      fill(data);
      retryAt = performance.now() + RETRY;
    } catch {
      // Existing games are self-contained and continue even while offline.
      if (controller === request) {
        retryAt = performance.now() + RETRY;
        if (switching()) mine.checked = showingMine;
        else if (!boards.length) status.textContent = en ? "Connection failed. Retrying…" : "加载失败，正在重试…";
      }
    } finally {
      clearTimeout(timeout);
      if (controller === request) {
        request = null;
        schedule();
      }
    }
  }

  // Check the selection when a visible game ends or the feed isn't full.
  function schedule() {
    clearTimeout(timer);
    if (document.hidden || !visible) return;
    const now = performance.now();
    let move = Infinity, refill = switching() || boards.length < CAPACITY ? retryAt : Infinity;
    for (const board of boards) {
      if (!board.visible) continue;
      // Reuse a fresh download if a second hold expires between polls.
      if (board.ready <= now && pending.length && now < retryAt) start(board, now);
      move = Math.min(move, board.due, board.voices.nextExpiry);
      refill = Math.min(refill, pending.length ? board.ready : Math.max(board.ready, retryAt));
    }
    if (!request && refill <= now) refresh();
    // Stay on the display clock through fast runs. Sleep through long
    // searches and wake a beat early so timer jitter stays off the critical path.
    const wake = move - MIN_MOVE_MS;
    if (frame != null) return;
    if (wake <= now) {
      frame = requestAnimationFrame(paint);
      return;
    }
    const next = Math.min(wake, request ? Infinity : refill);
    if (next < Infinity) timer = setTimeout(schedule, Math.ceil(next - now));
  }

  function visibilityChanged() {
    const now = performance.now();
    for (const board of boards) updateClock(board, now);
    if (document.hidden || !visible) {
      clearTimeout(timer);
      if (frame != null) cancelAnimationFrame(frame);
      frame = null;
      request?.abort();
      request = null;
      return;
    }
    schedule();
  }

  observer.observe(root);
  document.addEventListener("visibilitychange", visibilityChanged);
  fill(JSON.parse(document.getElementById("initial-broadcast").textContent));
  retryAt = performance.now() + RETRY;
  schedule();
})();
