function setupReplay() {
  const root = document.querySelector(".replay");
  const board = root.querySelector(".board");
  const view = new Board(board);
  const log = root.querySelector(".move-grid");
  const moves = [...log.querySelectorAll("[data-ply]")];
  const timeline = root.querySelector("#timeline");
  const speed = root.querySelector("#speed");
  const controls = Object.fromEntries([...root.querySelectorAll("[data-action]")]
    .map(button => [button.dataset.action, button]));
  const opening = root.querySelector("#opening-jump");
  let position = moves.length;
  let timer = null;
  const data = document.querySelector("#move-reports");
  const voices = data && new EngineVoices(root);
  let expiry;
  if (voices) {
    const reports = JSON.parse(data.textContent);
    const players = [...root.querySelectorAll(".score-line a")].map(link =>
      [link.textContent, link.nextElementSibling?.textContent || ""]);
    voices.reset(players, reports);
    speechSwitch(root, () => {
      if (timer === null) voices.seek(position);
      else voices.expire(Infinity);
      revealMove();
    }, Object.values(reports).some(item => item.say));
    for (const [ply, report] of Object.entries(reports)) {
      const button = moves[ply - 1];
      if (report.winrate != null) {
        const rate = document.createElement("span");
        rate.className = "log-rate";
        rate.textContent = report.winrate + "%";
        rate.title = en ? "Engine’s win estimate" : "引擎自评胜率";
        button.querySelector("b").append(rate);
      }
      if (report.say) {
        const text = document.createElement("span");
        text.className = "log-say";
        text.textContent = report.say;
        button.append(text);
      }
    }
  }

  function expireSpeech() {
    clearTimeout(expiry);
    const now = performance.now();
    voices.expire(now);
    const next = voices.nextExpiry;
    if (next < Infinity) expiry = setTimeout(expireSpeech, Math.ceil(next - now));
  }

  function stop() {
    clearInterval(timer);
    timer = null;
    controls.play.title = en ? "Play" : "自动播放";
    controls.play.setAttribute("aria-pressed", "false");
    controls.play.setAttribute("aria-label", controls.play.title);
  }

  function revealMove() {
    // Keep the current turn visible without scrolling the whole page.
    const move = moves[position - 1];
    if (!move) {
      log.scrollTop = 0;
    } else if (move.offsetTop < log.scrollTop ||
               move.offsetTop + move.offsetHeight > log.scrollTop + log.clientHeight) {
      log.scrollTop = move.offsetTop - (log.clientHeight - move.offsetHeight) / 2;
    }
  }

  function show(ply) {
    const next = Math.max(0, Math.min(moves.length, ply));
    if (position) moves[position - 1].removeAttribute("aria-current");
    position = next;
    timeline.value = next;
    const move = moves[next - 1];
    const point = move?.dataset.point || "—";
    root.querySelector("#ply").textContent = next;
    root.querySelector("#coordinate").textContent = point;
    root.querySelector("#move-cost").textContent = move?.querySelector("small:last-of-type").textContent || "";
    if (voices && timer !== null) {
      const now = performance.now();
      voices.expire(now);
      voices.advance(next, now);
      expireSpeech();
    } else if (voices) {
      clearTimeout(expiry);
      voices.seek(next);
    }
    const status = next + " / " + moves.length + " · " + point;
    timeline.setAttribute("aria-valuetext", status);
    view.show(next, next === moves.length && root.dataset.reason === "five", status);
    controls.first.disabled = next === 1 || !moves.length;
    controls.play.disabled = !moves.length;
    controls.prev.disabled = next === 0;
    controls.last.disabled = controls.next.disabled = next === moves.length;
    if (next === moves.length) stop();
    if (move) {
      move.setAttribute("aria-current", "step");
    }
    revealMove();
  }

  function seek(ply) {
    stop();
    show(ply);
  }

  function play() {
    if (position === moves.length) show(0);
    if (voices) {
      voices.startPlayback(performance.now());
      expireSpeech();
    }
    controls.play.title = en ? "Pause" : "暂停";
    controls.play.setAttribute("aria-pressed", "true");
    controls.play.setAttribute("aria-label", controls.play.title);
    timer = setInterval(() => show(position + 1), 1000 / Number(speed.value));
  }

  controls.first.onclick = () => seek(1);
  controls.prev.onclick = () => seek(position - 1);
  controls.next.onclick = () => seek(position + 1);
  controls.last.onclick = () => seek(moves.length);
  controls.play.onclick = () => timer === null ? play() : seek(position);
  timeline.oninput = () => seek(Number(timeline.value));
  opening.onclick = () => seek(Number(opening.dataset.opening));
  speed.onchange = () => {
    if (timer !== null) {
      stop();
      play();
    }
  };
  for (const button of root.querySelectorAll("[data-action]")) {
    button.title = button.getAttribute("aria-label");
  }
  log.addEventListener("click", event => {
    const move = event.target.closest("[data-ply]");
    if (move) seek(Number(move.dataset.ply));
  });

  document.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
        event.target.closest("input,select,textarea,[contenteditable],.project-picker")) return;
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      seek(position + (event.key === "ArrowRight" ? 1 : -1));
    }
  });
  let accumulated = 0;
  let lastWheel = 0;
  root.querySelector(".replay-board").addEventListener("wheel", event => {
    if (event.ctrlKey || event.metaKey || !event.deltaY || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
    event.preventDefault();
    if (event.timeStamp - lastWheel > 160 || accumulated * event.deltaY < 0) accumulated = 0;
    lastWheel = event.timeStamp;
    accumulated += event.deltaY;
    if (event.deltaMode || Math.abs(accumulated) >= 32) {
      seek(position - Math.sign(accumulated));
      accumulated = 0;
    }
  }, {passive: false});
  window.addEventListener("pagehide", stop);
  document.addEventListener("visibilitychange", () => { if (document.hidden) stop(); });

  // Prefer the actual list entry, including its scroll position and unsubmitted text.
  const back = root.querySelector("#back-to-games");
  if (document.referrer && history.length > 1) {
    const referrer = new URL(document.referrer);
    if (referrer.origin === location.origin && referrer.pathname === back.pathname) {
      back.onclick = event => {
        if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
        event.preventDefault();
        history.back();
      };
    }
  }
  root.querySelector(".transport").hidden = false;
  show(position);
  new ResizeObserver(revealMove).observe(log);
}

setupReplay();
