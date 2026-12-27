// Shared by timed boards and the seekable replay. Ply 1 is Black, including book stones.
function speechSwitch(root, onChange, available = true) {
  const button = root.querySelector(".speech-switch");
  button.hidden = !available;
  displaySwitch(root, button, "crestone-speech", "silent", onChange);
}

function displaySwitch(root, button, key, hiddenClass, onChange) {
  function set(enabled) {
    root.classList.toggle(hiddenClass, !enabled);
    button.setAttribute("aria-pressed", String(enabled));
  }
  function restore() {
    let enabled;
    try { enabled = localStorage.getItem(key) !== "off"; } catch { return; }
    if (enabled === root.classList.contains(hiddenClass)) {
      set(enabled);
      onChange();
    }
  }
  try { set(localStorage.getItem(key) !== "off"); } catch {}
  window.addEventListener("storage", event => { if (event.key === key || event.key === null) restore(); });
  window.addEventListener("pageshow", event => { if (event.persisted) restore(); });
  button.onclick = () => {
    const enabled = root.classList.contains(hiddenClass);
    set(enabled);
    try { localStorage.setItem(key, enabled ? "on" : "off"); } catch {}
    onChange();
  };
}

class EngineVoices {
  static hold = 3000;

  constructor(root) {
    this.panel = root.querySelector(".voices");
    this.estimates = this.panel.querySelector(".estimates");
    this.rates = [...this.estimates.querySelectorAll("strong")];
    this.bubbles = [...this.panel.querySelectorAll(".remarks span")];
  }

  reset(players, reports = {}) {
    this.reports = reports;
    this.panel.querySelectorAll(".rivals b").forEach((name, i) => {
      const [player, version] = players[i];
      name.textContent = player;
      name.nextElementSibling.textContent = version;
      name.title = (player + " " + version).trim();
    });
    const values = Object.values(reports);
    this.estimates.hidden = !values.some(item => item.winrate != null);
    this.panel.querySelector(".remarks").hidden = !values.some(item => item.say);
    this.seek(0);
  }

  rate(side, ply) {
    const rate = this.reports[ply]?.winrate;
    const field = this.rates[side];
    field.textContent = rate == null ? "—" : rate + "%";
    const move = en ? "Move " + ply : "第 " + ply + " 手";
    field.title = field.getAttribute("aria-label") + (rate == null ? "" : " · " + move);
  }

  // A manual seek always shows the exact remark, including one skipped during fast play.
  seek(ply) {
    this.until = [Infinity, Infinity];
    for (const side of [0, 1]) {
      const played = (ply - 1) % 2 === side;
      let last = played ? ply : ply - 1;
      while (last > 0 && this.reports[last]?.winrate == null) last -= 2;
      this.rate(side, last);
      this.bubbles[side].textContent = played && !this.panel.closest(".silent") ? this.reports[ply]?.say || "" : "";
    }
  }

  startPlayback(now) {
    // A comment selected manually should also have a full hold when play starts.
    this.until = this.bubbles.map(bubble => bubble.textContent ? now + EngineVoices.hold : Infinity);
  }

  delay(ms) {
    this.until = this.until.map(time => time + ms);
  }

  get nextExpiry() {
    return Math.min(...this.until);
  }

  advance(ply, now) {
    const report = this.reports[ply];
    if (!report) return;
    const side = (ply - 1) % 2;
    if (report.winrate != null) this.rate(side, ply);
    // Skip chatter during a hold. Queuing would play comments against a later position.
    if (report.say && !this.bubbles[side].textContent && !this.panel.closest(".silent")) {
      this.bubbles[side].textContent = report.say;
      this.until[side] = now + EngineVoices.hold;
    }
  }

  expire(now) {
    for (const side of [0, 1]) {
      if (this.until[side] <= now) {
        this.bubbles[side].textContent = "";
        this.until[side] = Infinity;
      }
    }
  }
}
