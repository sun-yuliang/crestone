(() => {
  const root = document.querySelector(".practice");
  const get = selector => root.querySelector(selector);
  const form = get("#new-game"), select = get("#opponent"), restart = get("#restart");
  const end = get("#end-game"), choices = [...root.querySelectorAll("[data-side]")];
  const status = get("#play-status"), error = get("#play-error"), log = get(".move-grid");
  const undo = get("#undo"), clear = get("#clear-board"), hint = get(".play-leave");
  const editBoard = get("#edit-board"), apply = get("#apply-board"), restore = get("#restore-board");
  const interruption = get("#play-interruption");
  const board = new Board(get(".board")), voices = new EngineVoices(root);
  const svg = board.svg, confirm = get("#confirm-play");
  const csrf = form.elements.csrfmiddlewaretoken.value;
  const t = (zh, english) => en ? english : zh;
  const coordinate = ([x, y]) => String.fromCharCode(65 + x) + (15 - y);
  const messages = {
    offline: t("对战服务暂不可用，请稍后再试。", "The play service is offline. Please try later."),
    unsupported: t("该引擎的当前版本暂不可挑战，请刷新或换一个对手。", "This release is unavailable. Refresh or choose another engine."),
    session: t("登录已失效，请重新登录。", "Your session expired. Please sign in again."),
    busy: t("这个账号已在其他页面对战或等位。可以接管原对局，无需重新排队。", "This account is playing or waiting elsewhere. Continue here without losing your place."),
    transferred: t("对局已转到其他页面。", "Your game is now active on another page."),
    expired: t("对局已过期，请重新开始。", "Game expired. Start another game."),
    network: t("网络中断，正在重连…", "Connection lost. Reconnecting…"),
    illegal_setup: t("开局无效，请检查落子或悔棋。", "Invalid position. Undo a move and try again."),
    illegal: t("这里不能落子。", "You cannot play here."),
    stale: t("棋盘已更新。", "Position updated."),
    invalid: t("操作失败，请刷新后重试。", "Please refresh and retry."),
  };
  const outcomes = {
    full: t("棋盘已满 · 和棋", "Draw · Board full"),
    resign: t("已认输 · 对局结束", "You resigned"),
    end: t("已离席", "Seat released"),
    switched: t("已更换引擎", "Opponent changed"),
    leave: t("本局已结束", "Game ended"),
    restarted: t("已在其他页面重新开局", "New game started in another tab"),
    timeout: t("引擎超时 · 你赢了", "You win · Engine timed out"),
    memory: t("引擎超出 128 MiB 内存上限", "The engine exceeded its 128 MiB memory limit"),
    crash: t("引擎意外退出", "The engine stopped unexpectedly"),
    protocol: t("引擎没有正确回应", "The engine sent an invalid response"),
    illegal: t("引擎给出了无效的落子位置", "The engine returned an illegal move"),
    busy: t("对战服务器资源不足，暂时无法启动引擎", "The server is too busy to start the engine"),
    idle: t("长时间未落子，对局已结束", "Game ended due to inactivity"),
    disconnected: t("断线时间过长，对局已结束", "Game closed after disconnect"),
    retired: t("引擎已换版，请刷新页面", "Engine updated. Refresh this page."),
    unavailable: t("服务中断，对局已结束", "Service interruption · Game ended"),
    offline: t("对战服务已断开", "Play service disconnected"),
  };
  let game = null, human = 0, locked = false, pending = false, disconnected = false;
  let elsewhere = false, setup = [], setupWon = false;
  const settingUp = () => !game || game.editing;
  const currentMoves = () => settingUp() ? setup : game.moves;
  const finishedSetup = () => setupWon || setup.length === 225;
  let timer, sequence = 0, bubbleTimer, heldSpeech = "", shownSpeech = "", lastLog = "";
  const active = () => game && game.state !== "done";
  const positionKey = () => game?.id + ":" + game?.revision + ":" + game?.scope;
  const interrupted = () => ["memory", "crash", "protocol", "illegal", "busy", "unavailable", "offline"].includes(game?.reason);
  const canMove = () => !locked && !disconnected && (settingUp() ? !finishedSetup() :
    ["human", "paused"].includes(game.state) && !game.reason);
  const canUndo = () => {
    if (locked || disconnected) return false;
    if (settingUp()) return setup.length > 0;
    const firstHuman = game.setup_count + (game.setup_count % 2 === game.human ? 0 : 1);
    return active() && game.moves.length > firstHuman;
  };
  const hasEngines = !!select.querySelector("[data-release]");
  const player = () => {
    const engine = select.selectedOptions[0]?.dataset;
    return [engine?.name || "—", engine?.version || ""];
  };

  function notify(text = "") {
    error.textContent = text;
    error.hidden = !text;
  }

  function guidance() {
    if (game?.editing) {
      if (finishedSetup()) return t("悔棋或清空后可继续对战。", "Undo or clear to continue.");
      if (game.state === "paused") return t("已让座，继续对战时重新入席。", "Seat released. Play to rejoin.");
      if (game.state === "waiting") return t("排队中，摆棋不影响排队顺序。", "Editing keeps your place in line.");
      return human === setup.length % 2 ?
        t("引擎已暂停，继续后你先下。", "Engine paused. You move next.") :
        t("引擎已暂停，继续后引擎先下。", "Engine paused. The engine moves next.");
    }
    if (!game) {
      if (elsewhere) return "";
      if (finishedSetup()) return t("悔棋或清空棋盘后可开战。", "Undo or clear the board to play.");
      if (!hasEngines) return t("可在棋盘上自由摆棋。", "You can still set up the board.");
      if (setup.length) return human === setup.length % 2 ?
        t("从这里开战，你先下。", "Play from here. You move first.") :
        t("从这里开战，引擎先下。", "Play from here. The engine moves first.");
      return t("点击棋盘可自由摆棋，开始对战才入席。", "Set up the board first or press Play to take a seat.");
    }
    if (game.idle) return t("满席时，有人排队会自动让座。", "Your seat may pass to a waiting player.");
    if (game.seated) return t("重开、换色保留席位，换引擎要重新排队。", "Keep your seat on restart or color change. Changing engines rejoins the queue.");
    if (game.state === "waiting") return t("取消排队后可继续摆棋。", "Cancel to go back to setup.");
    return "";
  }

  function controls() {
    const waiting = game?.state === "waiting";
    const busy = locked || disconnected;
    select.disabled = busy || elsewhere || !hasEngines || !!game?.editing;
    editBoard.hidden = !active() || game.editing;
    editBoard.disabled = busy;
    restart.parentElement.hidden = !!game?.editing;
    get("#edit-actions").hidden = !game?.editing;
    apply.disabled = busy || finishedSetup();
    restore.disabled = busy;
    for (const button of choices) {
      const side = Number(button.dataset.side);
      button.disabled = busy || elsewhere || !select.value;
      button.setAttribute("aria-pressed", String(side === human));
      button.querySelector("span").textContent = game || setup.length ? "" :
        side === 0 ? t("先手", "First") : t("后手", "Second");
    }
    restart.disabled = busy || (!elsewhere && (!select.value || waiting || (!game && finishedSetup()) ||
      (game?.state === "human" && !game.moves.length)));
    restart.querySelector("span").textContent = elsewhere ? t("在此继续", "Continue here") :
      !game ? t("开始对战", "Play") : game.reason ? t("再来一局", "Play again") : t("重开", "Restart");
    end.hidden = !game;
    end.disabled = busy;
    end.querySelector("span").textContent = !active() ? t("继续摆棋", "Edit board") :
      waiting ? t("取消排队", "Cancel") : game.state === "paused" ? t("结束本局", "End game") : t("离席", "Leave");
    clear.hidden = !settingUp();
    clear.disabled = busy || !setup.length;
    undo.disabled = !canUndo();
    undo.title = settingUp() ? t("撤回一手，可连续悔棋", "Undo the last stone") :
      t("撤回上一轮，可连续悔棋", "Undo your last turn and the reply");
    root.classList.toggle("has-seat", !!game?.seated);
    get("#seat-status").textContent = game?.idle ? t("空闲在席", "Idle · Seated") : game?.seated ? t("已入席", "Seated") :
      waiting ? t("等位中", "Waiting") : "";
    hint.textContent = guidance();
    if (settingUp() && !finishedSetup()) root.dataset.next = setup.length % 2 ? "white" : "black";
    else delete root.dataset.next;
    svg.setAttribute("aria-disabled", String(!canMove()));
    svg.setAttribute("aria-label", board.label + " · " + title());
  }

  function showInterruption() {
    interruption.hidden = !interrupted();
    root.classList.toggle("interrupted", interrupted());
    if (interruption.hidden) return;
    interruption.querySelector("strong").textContent = outcomes[game.reason];
    const retained = game.moves.length ? t("棋盘和落子记录留在本页。", "The board and moves remain on this page. ") : "";
    const later = ["busy", "offline", "unavailable"].includes(game.reason);
    const hint = later ? t("请稍后再开一局。", "Please try again later.") :
      select.querySelectorAll("option[data-release]").length > 1 ?
        t("可以重新开局，也可以换个对手。", "Start a new game or choose another opponent.") :
        t("可以重新开局。", "You can start a new game.");
    interruption.querySelector("p").textContent = retained + hint;
  }

  function title() {
    if (settingUp()) {
      if (locked && !get("#play-login").hidden) return t("请重新登录", "Sign in again");
      if (locked && !game) return t("正在入席…", "Joining…");
      if (setupWon) return setup.length % 2 ? t("黑棋获胜", "Black wins") : t("白棋获胜", "White wins");
      if (finishedSetup()) return outcomes.full;
      return setup.length % 2 ? t("自由摆棋 · 轮到白棋", "Setup · White next") :
        t("自由摆棋 · 轮到黑棋", "Setup · Black next");
    }
    const {state, ahead, reason, moves} = game;
    if (reason) {
      if (interrupted()) return t("对局中断", "Game interrupted");
      if (reason === "five") return (moves.length - 1) % 2 === game.human ?
        t("你赢了", "You win") : t("引擎获胜", "Engine wins");
      return outcomes[reason] || t("对局结束", "Game over");
    }
    if (state === "waiting") return game.seat_ahead ?
      t("等待席位 · 前方 " + game.seat_ahead + " 人", "Seat queue · " + game.seat_ahead + " ahead") :
      t("席位已满 · 你排在首位", "All seats taken · You’re next");
    if (state === "paused") return t("棋局已保留 · 落子继续", "Position kept · Play to resume");
    if (state === "queued") return ahead ? t("等待计算 · 前方 " + ahead + " 手", "Move queue · " + ahead + " ahead") :
      t("等待引擎计算…", "Waiting for the engine…");
    if (state === "loading") return t("准备引擎中…", "Preparing engine…");
    if (state === "thinking") return t("引擎思考中…", "Engine thinking…");
    if (!moves.length) return t("你执黑 · 点击棋盘落子", "You play Black · Click to play");
    return human ? t("轮到你了 · 执白", "Your turn · White") : t("轮到你了 · 执黑", "Your turn · Black");
  }

  function comments() {
    voices.panel.hidden = !game;
    if (!game) {
      get("#analysis").textContent = "";
      return;
    }
    const me = [t("你", "You"), ""], engine = player();
    const reports = game.editing ? {} : game.reports;
    const side = 1 - human;
    const last = Number(Object.keys(reports).at(-1) || 0);
    voices.reset(side === 0 ? [engine, me] : [me, engine], reports);
    const panel = voices.panel;
    const badge = voices.estimates;
    const players = panel.querySelectorAll(".rivals > div:not(.estimates)");
    players.forEach((el, i) => el.classList.toggle("engine-side", i === side));
    if (badge.parentNode !== players[side]) {
      if (side === 0) players[side].append(badge);
      else players[side].prepend(badge);
    }
    badge.hidden = game.editing;
    if (game.editing) {
      get("#analysis").textContent = "";
      return;
    }
    voices.rates[1 - side].hidden = true;
    voices.rates[side].hidden = false;
    let ply = last;
    while (ply > 0 && reports[ply]?.winrate == null) ply -= 2;
    voices.rate(side, ply);
    const said = reports[last]?.say;
    const key = positionKey() + "/" + last;
    if (said && shownSpeech !== key) {
      shownSpeech = key;
      if (!heldSpeech) {
        heldSpeech = said;
        bubbleTimer = setTimeout(() => {
          voices.bubbles[side].textContent = heldSpeech = "";
        }, EngineVoices.hold);
      }
    }
    if (heldSpeech && !root.classList.contains("silent")) voices.bubbles[side].textContent = heldSpeech;
    const moves = game.moves;
    let index = moves.length - 1;
    if (index >= 0 && index % 2 !== side) index--;
    const thinking = game.state === "thinking";
    const detail = reports[thinking ? moves.length + 1 : index + 1] || {};
    const parts = [];
    if (!thinking && moves[index]?.[2] != null) parts.push(t("引擎 ", "Engine ") + moves[index][2] + " ms");
    if (detail.depth != null) parts.push(t("深度 ", "Depth ") + detail.depth);
    if (detail.nodes != null) parts.push(detail.nodes.toLocaleString() + t(" 节点", " nodes"));
    get("#analysis").textContent = parts.join(" · ");
  }

  function add(parent, tag, text, cls = "") {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    parent.append(el);
    return el;
  }

  function draw() {
    const moves = currentMoves(), count = moves.length;
    const position = positionKey();
    const key = position + "/" + count;
    if (key === lastLog) return;
    if (lastLog.split("/")[0] !== position) {
      clearTimeout(bubbleTimer);
      heldSpeech = "";
      shownSpeech = game?.revision && game.state === "human" ? position + "/" + (Object.keys(game.reports).at(-1) || 0) : "";
    }
    // Keep the existing SVG stones and log rows on an append-only update.
    const append = !settingUp() && lastLog.split("/")[0] === position && count > board.count;
    const start = append ? board.count : 0;
    lastLog = key;
    if (append) {
      board.points.push(...moves.slice(start).map(([x, y]) => [x, y]));
      log.lastElementChild?.removeAttribute("aria-current");
    } else {
      board.reset(moves.map(([x, y]) => [x, y]));
      log.replaceChildren();
    }
    board.show(count, settingUp() || game.reason === "five", title());
    setupWon = settingUp() && board.lines.childElementCount > 0;
    for (let i = start; i < count; i++) {
      const point = moves[i];
      const [x, y, ms] = point;
      const label = document.createElementNS(svg.namespaceURI, "text");
      label.setAttribute("class", "move-number");
      label.setAttribute("x", x);
      label.setAttribute("y", y + .17);
      label.setAttribute("font-size", i >= 99 ? ".425" : ".48");
      label.setAttribute("fill", i % 2 ? "#101923" : "#fff");
      label.textContent = i + 1;
      board.grid.append(label);
      const cell = add(log, "div", "");
      add(cell, "small", i + 1);
      const name = add(cell, "b", coordinate(point));
      const report = settingUp() ? null : game.reports[i + 1];
      if (report?.winrate != null) add(name, "span", report.winrate + "%", "log-rate");
      if (ms != null) add(cell, "small", ms + " ms");
      if (report?.say) add(cell, "span", report.say, "log-say");
      if (i === count - 1) cell.setAttribute("aria-current", "true");
    }
    get("#empty-log").hidden = !!count;
    get("#last-move").textContent = count ? t("第 " + count + " 手", "Move " + count) + " · " + coordinate(moves.at(-1)) : "";
    get("#ply-count").textContent = t(count + " 手", count + " moves");
    log.scrollTop = log.scrollHeight;
  }

  function render(data) {
    if (data?.id) {
      // A heartbeat may update the seat or queue, but never the local draft.
      if (!data.editing || game?.id !== data.id || game.revision !== data.revision) {
        setup = data.editing ? data.moves.map(([x, y]) => [x, y]) : [];
        human = data.human;
      }
      game = data;
      select.value = game.engine;
    }
    root.dataset.state = game?.editing ? "editing" : game?.state || "setup";
    draw();
    showInterruption();
    if (status.textContent !== title()) status.textContent = title();
    controls();
    comments();
  }

  function schedule(action, delay) {
    clearTimeout(timer);
    timer = setTimeout(() => send(action), delay);
  }

  function mergeDelta(data) {
    if (data.since == null) return data;
    if (!game || game.moves.length !== data.since) throw new Error("Missing position");
    const reports = {...game.reports};
    // The previous live annotation is provisional, even if the move never arrives.
    delete reports[data.since + 1];
    Object.assign(reports, data.reports);
    return {...game, ...data, moves: game.moves.concat(data.moves), reports};
  }

  async function send(action, fields = {}) {
    const seq = ++sequence;
    clearTimeout(timer);
    const read = action === "state" || action === "resume";
    if (!read || fields.takeover) {
      locked = true;
      controls();
      if (!game) status.textContent = title();
      notify();
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    pending = true;
    try {
      const delta = (action === "state" || action === "move") && game?.scope && !disconnected
        ? {since: game.moves.length, scope: game.scope, stamp: read ? game.stamp : undefined} : {};
      if (read && delta.stamp && !document.hidden && !game.ahead &&
          ["queued", "loading", "thinking"].includes(game.state)) delta.wait = true;
      const response = await fetch(form.action, {
        method: "POST", headers: {"X-CSRFToken": csrf, "Content-Type": "application/json"},
        body: JSON.stringify({action, tab: root.dataset.tab, hidden: document.hidden,
          id: game?.id, revision: game?.revision, ...delta, ...fields}), signal: controller.signal,
      });
      if (seq !== sequence) return;
      if (response.status >= 500 && response.status !== 503) throw new Error();
      const reply = response.status === 403 ? {error: "session"} :
        response.status === 204 ? null : await response.json();
      if (seq !== sequence) return;
      const data = reply ? mergeDelta(reply) : {};
      disconnected = false;
      locked = data.error === "session";
      get("#play-login").hidden = !locked;
      elsewhere = data.error === "busy" || data.error === "transferred";
      if (elsewhere || data.error === "expired" || locked) {
        game = null;
        if (confirm.open) confirm.close("cancel");
      }
      if (action === "resume" && !data.id && !data.error) game = null;
      notify(data.error ? messages[data.error] || messages.invalid : "");
      if (game?.editing && data.state === "done") {
        // A service interruption must not overwrite uncommitted local moves.
        game = null;
        render();
        notify(outcomes[data.reason] || messages.expired);
      } else if (action === "end" && data.state === "done") edit(data.moves);
      else if (reply) render(data);
      if (data.error === "stale") schedule("state", 0);
      else if (active()) {
        const waiting = response.headers.has("X-Play-Wait");
        const wait = game.state === "waiting" ? 1400 :
          ["human", "paused", "finished"].includes(game.state) ? 10000 :
            waiting && !game.ahead ? 35 :
            Math.min(1400, (reply ? 170 : 280) + game.ahead * 130);
        schedule("state", data.error ? 300 : document.hidden ? Math.max(1500, wait) : wait);
      }
    } catch {
      if (seq !== sequence) return;
      disconnected = true;
      locked = false;
      controls();
      notify(messages.network);
      schedule(action === "start" || !game ? "resume" : "state", 1300);
    } finally {
      clearTimeout(timeout);
      if (seq === sequence) pending = false;
    }
  }

  function confirmAction(verb, text, label, detail) {
    const id = game?.id;
    confirm.querySelector("h2").textContent = text;
    confirm.querySelector("p").textContent = detail;
    confirm.querySelector(".primary").textContent = label;
    confirm.returnValue = "";
    confirm.onclose = () => {
      if (confirm.returnValue === "yes" && id === game?.id) verb();
    };
    confirm.showModal();
  }

  function newGame(option, side) {
    if (locked || disconnected || !option?.value) return;
    const begin = () => send("start", {
      engine: Number(option.value), release: Number(option.dataset.release), human: side, setup,
    });
    const changing = game && option.value !== String(game.engine);
    if (!active() || game.editing || (!changing && (!game.moves.length || game.reason))) return begin();
    const question = changing ? t("换成 " + option.dataset.name + "？", "Switch to " + option.dataset.name + "?") :
      side !== human ? (side ? t("改执白棋？", "Switch to White?") : t("改执黑棋？", "Switch to Black?")) :
        t("重新开局？", "Restart game?");
    const detail = changing ? t("清空棋盘，重新排队。", "Clear the board and rejoin the queue.") :
      game.seated ? t("清空棋盘，保留席位。", "Clear the board and keep your seat.") :
      game.state === "waiting" ? t("清空棋盘，保留排队位置。", "Clear the board and keep your place in line.") :
        t("清空棋盘，重新入席。", "Clear the board and request a seat.");
    confirmAction(begin, question, changing ? t("换对手", "Switch") :
      side !== human ? t("换色", "Switch") : t("重开", "Restart"), detail);
  }
  function edit(moves) {
    if (!game?.editing) game = null;
    setup = moves.map(([x, y]) => [x, y]);
    if (!elsewhere) notify();
    render();
  }
  form.onsubmit = event => event.preventDefault();
  select.onchange = () => {
    const option = select.selectedOptions[0];
    if (!active()) return edit(currentMoves());
    select.value = game.engine;
    newGame(option, human);
  };
  for (const choice of choices) choice.onclick = () => {
    const side = Number(choice.dataset.side);
    if (settingUp() || !active()) {
      human = side;
      edit(currentMoves());
    } else if (side !== human) newGame(select.selectedOptions[0], side);
  };
  editBoard.onclick = () => send("edit");
  restore.onclick = () => send("cancel_edit");
  apply.onclick = () => {
    const unchanged = human === game.human && setup.length === game.moves.length &&
      setup.every(([x, y], i) => x === game.moves[i][0] && y === game.moves[i][1]);
    if (unchanged) return send("cancel_edit");
    newGame(select.selectedOptions[0], human);
  };
  restart.onclick = () => elsewhere ? send("resume", {takeover: true}) : newGame(select.selectedOptions[0], human);
  end.onclick = () => {
    if (!active()) return edit(currentMoves());
    const finish = () => send("end");
    if (!game.moves.length || game.reason || game.state === "waiting") return finish();
    confirmAction(finish, t("结束本局？", "End this game?"), end.textContent.trim(),
      t("离席后保留棋盘，可继续摆棋。", "Keep the position and return to setup."));
  };
  svg.setAttribute("tabindex", "0");
  let cursor = [7, 7];
  const occupied = ([x, y]) => currentMoves().some(([i, j]) => i === x && j === y);
  function intersection(event) {
    const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(board.grid.getScreenCTM().inverse());
    const x = Math.round(p.x), y = Math.round(p.y);
    return x >= 0 && x < 15 && y >= 0 && y < 15 ? [x, y] : null;
  }
  function play(point) {
    if (!point || !canMove() || occupied(point)) return;
    if (settingUp()) return edit([...setup, point]);
    send("move", {ply: game.moves.length, point});
  }
  svg.onclick = event => play(intersection(event));
  undo.onclick = () => {
    if (!canUndo()) return;
    if (settingUp()) return edit(setup.slice(0, -1));
    send("undo", {ply: game.moves.length});
  };
  clear.onclick = () => confirmAction(() => edit([]), t("清空棋盘？", "Clear the board?"),
    t("清空", "Clear"), t("移除所有棋子。", "Remove all stones."));
  svg.oncontextmenu = event => {
    if (event.button !== 2 || event.shiftKey) return;
    event.preventDefault();
    undo.click();
  };
  svg.onkeydown = event => {
    const step = {ArrowUp:[0,-1], ArrowDown:[0,1], ArrowLeft:[-1,0], ArrowRight:[1,0]}[event.key];
    if (!canMove() || !(step || ["Enter", " "].includes(event.key))) return;
    event.preventDefault();
    if (step) {
      cursor = cursor.map((x, i) => Math.max(0, Math.min(14, x + step[i])));
      status.textContent = title() + " · " + coordinate(cursor);
      svg.setAttribute("aria-label", status.textContent);
    } else play(cursor);
  };
  window.addEventListener("pagehide", () => {
    clearTimeout(timer);
    sequence++;
    if (!active()) return;
    const data = new FormData();
    data.set("action", "leave");
    data.set("tab", root.dataset.tab);
    data.set("revision", game.revision);
    data.set("id", game.id);
    data.set("csrfmiddlewaretoken", csrf);
    navigator.sendBeacon(form.action, data);
  });
  window.addEventListener("pageshow", event => { if (event.persisted && active()) send("state"); });
  document.addEventListener("visibilitychange", () => {
    if (active() && !pending) send("state");
  });
  speechSwitch(root, comments);
  displaySwitch(root, get(".rate-switch"), "crestone-play-rates", "no-rates", comments);
  render();
})();
