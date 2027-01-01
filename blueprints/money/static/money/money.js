/* The Money Machine screen. Plain fetch, no framework. Polls /money/panels every 5 minutes. */
(function () {
  const boot = JSON.parse(document.getElementById("boot").textContent || "{}");
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const $ = (id) => document.getElementById(id);

  let panels = boot.panels || null;
  let brief = boot.brief || null;
  let mode = "abs";
  let previewToken = null;

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
      body: JSON.stringify(body)
    }).then(async (r) => ({status: r.status, body: await r.json()}));
  }

  function money(n, digits) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    return "$" + Number(n).toFixed(digits);
  }

  function pct(n) {
    if (n === null || n === undefined) return "—";
    const v = Number(n) * 100;
    const sign = v > 0 ? "+" : "";
    return sign + v.toFixed(1) + "%";
  }

  function dirWord(d) { return Number(d) === 1 ? "UP" : "DOWN"; }

  function renderStatus() {
    if (!panels) return;
    $("dots").innerHTML = panels.status.map((d) =>
      `<span class="dot ${d.color}" title="${escapeAttr(d.title)}">${escapeText(d.job)}</span>`
    ).join("");
    const lock = panels.next_lock;
    $("lockline").textContent =
      `Next lock: ${lock.entry_label} open — deadline ${lock.deadline_label} Manila (${lock.countdown})`;
    const s = panels.spend;
    const line = $("spendline");
    line.className = "spendline " + (s.level === "ok" ? "" : s.level);
    line.textContent =
      `Spend: data ${money(s.data, 0)} / $${s.data_cap} month · LLM ${money(s.llm_today, 2)} / $${s.llm_day_cap} today · ${money(s.llm_month, 2)} / $${s.llm_month_cap} month`;
  }

  function renderCalls() {
    const rows = (panels && panels.open_calls) || [];
    const box = $("opencalls");
    if (!rows.length) {
      box.innerHTML = '<p class="small">No open calls.</p>';
      return;
    }
    const head = "<tr><th>Symbol</th><th>Dir</th><th class=num>Days</th><th>Entered</th>"
      + "<th class=num>Left</th><th class=num>Mark</th><th>Rationale</th></tr>";
    const body = rows.map((r) => {
      const dir = `<span class="${r.direction === 1 ? "up" : "down"}">${dirWord(r.direction)}</span>`;
      let left = "—";
      let mark = "—";
      if (r.state === "locked") {
        mark = "locks at " + r.locks_at;
      } else {
        left = r.days_left;
        mark = pct(r.mark) + " <span class=small>" + escapeText(r.mark_label) + "</span>";
      }
      return `<tr><td>${escapeText(r.symbol)}</td><td>${dir}</td><td class=num>${r.horizon}</td>`
        + `<td>${escapeText(r.entry_label)}</td><td class=num>${left}</td><td class=num>${mark}</td>`
        + `<td>${escapeText(r.rationale || "")}</td></tr>`;
    }).join("");
    box.innerHTML = `<table>${head}${body}</table>`;
  }

  function boardRows(board, signals) {
    const byKey = {};
    (board || []).forEach((row) => { byKey[row.signal + ":" + row.horizon] = row; });
    const lines = [];
    signals.forEach((sig) => {
      [5, 20].forEach((horizon) => {
        const row = byKey[sig.name + ":" + horizon];
        if (!row) {
          lines.push({signal: sig.name, horizon: horizon, predictions: 0, days: 0,
                      hit_rate: null, mean_signed_excess: null, t_stat: null, too_early: true});
        } else {
          lines.push(row);
        }
      });
    });
    return lines;
  }

  function renderBoard(title, rows) {
    if (!rows.length) return "";
    const head = `<tr><th>${escapeText(title)}</th><th class=num>Hit</th><th class=num>Mean</th>`
      + `<th class=num>n</th><th class=num>Days</th><th class=num>t</th></tr>`;
    const body = rows.map((r) => {
      const cls = r.too_early ? "early" : "";
      const note = r.too_early ? " <span class=small>too early to read</span>" : "";
      return `<tr class="${cls}"><td>${escapeText(r.signal)} ${r.horizon}d${note}</td>`
        + `<td class=num>${r.hit_rate === null ? "—" : Number(r.hit_rate).toFixed(3)}</td>`
        + `<td class=num>${r.mean_signed_excess === null ? "—" : Number(r.mean_signed_excess).toFixed(5)}</td>`
        + `<td class=num>${r.predictions}</td><td class=num>${r.days}</td>`
        + `<td class=num>${r.t_stat === null || r.t_stat === undefined ? "—" : r.t_stat}</td></tr>`;
    }).join("");
    return `<table>${head}${body}</table>`;
  }

  function renderScore() {
    const box = $("scoreboard");
    if (!panels || !panels.scoreboard) {
      box.innerHTML = '<p class="small">No scoreboard yet.</p>';
      return;
    }
    const sb = panels.scoreboard;
    const main = boardRows(sb.boards[mode], sb.signals);
    let html = renderBoard("Signal", main);
    const side = (sb.illiquid[mode] || []);
    if (side.length) {
      html += '<p class="small" style="margin-top:10px">Illiquid names, kept out of the numbers above.</p>';
      html += renderBoard("Illiquid", side);
    }
    box.innerHTML = html;
  }

  function renderThesis() {
    const box = $("thesis");
    if (!panels || !panels.thesis) {
      box.innerHTML = "";
      return;
    }
    const t = panels.thesis;
    const cards = (t.checkpoints || []).map((c) => {
      const actual = c.actual === null || c.actual === undefined ? 0 : Math.max(0, Math.min(1, c.actual));
      const expected = c.expected === null || c.expected === undefined ? null : c.expected;
      const tick = expected === null ? "" : `<i class="tick" style="left:${(expected * 100).toFixed(1)}%"></i>`;
      const latest = c.latest === null || c.latest === undefined ? "no reading yet" : c.latest;
      return `<p style="margin:0 0 4px"><b>${escapeText(c.thesis)}</b> `
        + `<span class="small">${escapeText(c.metric)}</span></p>`
        + `<div class="barline"><span style="width:${(actual * 100).toFixed(1)}%"></span>${tick}</div>`
        + `<p class="small" style="margin:0 0 10px">${c.baseline} → ${latest} → ${c.target}. ${escapeText(c.state)}.</p>`;
    }).join("");
    const unlocks = (t.spcx_unlocks || []).map((d) => d === t.spcx_next ? `<b>${d}</b>` : d).join("; ");
    box.innerHTML = cards
      + `<p class="small" style="margin:8px 0 0">Next SPCX unlock: ${t.spcx_next || "none scheduled"}. `
      + `Dates: ${unlocks}.</p>`;
  }

  function showBrief(b) {
    brief = b;
    const frame = $("brief");
    const label = $("brieflabel");
    if (!b) {
      label.textContent = "No brief yet. The first one arrives after a US session closes, around 7:15 AM Manila.";
      frame.srcdoc = "<p style='font:15px sans-serif;color:#666;padding:12px'>No brief yet.</p>";
      $("briefprev").disabled = true;
      $("briefnext").disabled = true;
      return;
    }
    label.textContent = b.subject || b.session;
    frame.srcdoc = b.html;
    $("briefprev").disabled = !b.prev;
    $("briefnext").disabled = !b.next;
  }

  async function loadBrief(session) {
    const url = session ? "/money/brief?session=" + encodeURIComponent(session) : "/money/brief";
    const r = await fetch(url);
    const j = await r.json();
    showBrief(j.brief);
  }

  function escapeText(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function escapeAttr(s) {
    return escapeText(s).replace(/"/g, "&quot;");
  }

  function showPreview(p, extra) {
    previewToken = p.token;
    if (p.raw_input && !$("calltext").value.trim()) $("calltext").value = p.raw_input;
    const dir = p.direction === 1 || p.direction === "1" ? "up" : "down";
    const warns = (p.warnings || []).map((w) => `<div class="warn">${escapeText(w)}</div>`).join("");
    const note = extra ? `<div class="warn">${escapeText(extra)}</div>` : "";
    $("preview").hidden = false;
    $("preview").innerHTML =
      `<div class="head">${escapeText(p.symbol)} · <span class="${dir}">${dirWord(p.direction)}</span> · `
      + `${p.horizon} trading days · ${p.confidence} · locks for ${escapeText(p.entry_label)} open</div>`
      + `<p>Rationale: ${escapeText(p.rationale)}</p>`
      + warns + note
      + `<div class="row"><button type="button" class="primary" id="confirmbtn">Confirm</button>`
      + `<button type="button" class="ghost" id="editbtn">Edit</button>`
      + `<button type="button" class="ghost" id="cancelbtn">Cancel</button></div>`;
    $("confirmbtn").onclick = confirmCall;
    $("editbtn").onclick = editCall;
    $("cancelbtn").onclick = cancelCall;
  }

  function showDuplicate(body) {
    previewToken = null;
    const ex = body.existing;
    const dir = ex.direction === 1 ? "up" : "down";
    $("preview").hidden = false;
    $("preview").innerHTML =
      `<div class="head">${escapeText(ex.symbol)} · <span class="${dir}">${dirWord(ex.direction)}</span> · `
      + `${ex.horizon} trading days · already locked for ${escapeText(ex.entry_label)}</div>`
      + `<p>Rationale: ${escapeText(ex.rationale)}</p>`
      + `<p class="warn">${escapeText(body.message)}</p>`
      + `<div class="row"><button type="button" class="ghost" id="dismissbtn">Close</button></div>`;
    $("dismissbtn").onclick = () => { $("preview").hidden = true; };
  }

  function showError(errors) {
    const box = $("callmsg");
    box.hidden = false;
    box.textContent = (errors || ["Could not read that call."]).join(" ");
  }

  async function onPreview(ev) {
    ev.preventDefault();
    $("callmsg").hidden = true;
    const text = $("calltext").value.trim();
    const res = await post("/money/call/preview", {text: text});
    if (res.body.duplicate) {
      showDuplicate(res.body);
      return;
    }
    if (!res.body.ok) {
      $("preview").hidden = true;
      showError(res.body.errors);
      return;
    }
    showPreview(res.body);
  }

  async function confirmCall() {
    if (!previewToken) return;
    const res = await post("/money/call/confirm", {token: previewToken});
    if (res.status === 409 && res.body.error === "deadline") {
      showPreview(res.body, res.body.message);
      return;
    }
    if (!res.body.ok) {
      showError([res.body.message || res.body.error || "Not locked."]);
      return;
    }
    const dir = res.body.direction === 1 ? "up" : "down";
    $("preview").hidden = true;
    $("calltext").value = "";
    $("callmsg").hidden = false;
    $("callmsg").className = "small";
    $("callmsg").textContent =
      `Locked. ${res.body.symbol} ${dir}, ${res.body.horizon} days, for ${res.body.weekday}'s open.`;
    refresh();
  }

  async function cancelCall() {
    if (previewToken) await post("/money/call/cancel", {token: previewToken});
    previewToken = null;
    $("preview").hidden = true;
  }

  function editCall() {
    const raw = $("calltext").value;
    cancelCall();
    $("calltext").value = raw;
    $("calltext").focus();
  }

  async function refresh() {
    const r = await fetch("/money/panels");
    panels = await r.json();
    renderStatus();
    renderCalls();
    renderScore();
    renderThesis();
  }

  $("callform").addEventListener("submit", onPreview);
  $("briefprev").onclick = () => brief && brief.prev && loadBrief(brief.prev);
  $("briefnext").onclick = () => brief && brief.next && loadBrief(brief.next);
  document.querySelectorAll("#modetoggle button").forEach((btn) => {
    btn.onclick = () => {
      mode = btn.dataset.mode;
      document.querySelectorAll("#modetoggle button").forEach((b) => {
        const on = b === btn;
        b.setAttribute("aria-pressed", on ? "true" : "false");
        b.className = on ? "" : "ghost";
      });
      renderScore();
    };
  });

  renderStatus();
  renderCalls();
  renderScore();
  renderThesis();
  showBrief(brief);
  if (boot.pending && boot.pending.ok) showPreview(boot.pending);
  else if (boot.pending && boot.pending.error === "expired") {
    showError(["That preview expired. Say it again, or type it."]);
    if (boot.pending.raw_input) $("calltext").value = boot.pending.raw_input;
  }
  setInterval(refresh, 5 * 60 * 1000);
})();
