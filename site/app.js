/* Holiday Gauntlet observability console.
 * Zero dependencies. Everything renders from data/dashboard.json (schema holiday-gauntlet/dashboard/v1).
 * Charts are hand-rolled inline SVG. All dynamic text is inserted via textContent / escaped. */
(function () {
  "use strict";

  var DATA_URL = "data/dashboard.json";
  var SPORTS = ["ALL", "NFL", "NBA", "CFP", "NCAAM"];
  var SERIES_VARS = { r0_home: "--s0", r1_elo: "--s1", r2_ridge: "--s2", r3_catboost: "--s3", r4_xgboost: "--s4", r5_ensemble: "--s5", market: "--market" };
  var TZ = { CT: "America/Chicago", ET: "America/New_York" };

  var state = {
    data: null,
    sport: "ALL",
    status: "ALL",
    query: "",
    hidden: {},       // bss series toggled off
    relSeries: null,  // reliability series id
    drawerGame: null,
    lastFocus: null,
  };

  // ---------- DOM helpers ----------
  function $(id) { return document.getElementById(id); }
  function el(tag, attrs, children) {
    var n = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined) return;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.slice(0, 2) === "on") n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    });
    (children || []).forEach(function (c) { if (c !== null && c !== undefined) n.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
    return n;
  }
  var SVGNS = "http://www.w3.org/2000/svg";
  function svg(tag, attrs, text) {
    var n = document.createElementNS(SVGNS, tag);
    if (attrs) Object.keys(attrs).forEach(function (k) { if (attrs[k] !== null && attrs[k] !== undefined) n.setAttribute(k, attrs[k]); });
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888"; }
  function seriesColor(id) { return cssVar(SERIES_VARS[id] || "--s0"); }
  function isNum(x) { return typeof x === "number" && isFinite(x); }
  function fmt(x, d) { return isNum(x) ? x.toFixed(d === undefined ? 4 : d) : "—"; }
  function fmtSigned(x, d, pct) {
    if (!isNum(x)) return "—";
    var v = pct ? x * 100 : x;
    return (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d === undefined ? 3 : d) + (pct ? "%" : "");
  }
  function signClass(x) { return !isNum(x) || x === 0 ? "" : x > 0 ? "pos" : "neg"; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }

  // ---------- Time ----------
  function parseUtc(s) { if (!s) return null; var d = new Date(s); return isNaN(d.getTime()) ? null : d; }
  function fmtTz(d, zone, opts) {
    if (!d) return "—";
    var o = Object.assign({ timeZone: TZ[zone] || zone, hour12: false }, opts || {});
    try { return new Intl.DateTimeFormat("en-US", o).format(d); } catch (e) { return d.toISOString(); }
  }
  function fmtClock(d, zone) { return fmtTz(d, zone, { hour: "2-digit", minute: "2-digit", second: "2-digit" }).replace(/^24:/, "00:"); }
  function fmtDayTime(d, zone) {
    return fmtTz(d, zone, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" }).replace(",", "") .replace(/ 24:/, " 00:");
  }
  function fmtUtc(d, withSeconds) {
    if (!d) return "—";
    var s = d.toISOString();
    return s.slice(0, 10) + " " + s.slice(11, withSeconds ? 19 : 16) + "Z";
  }
  function ctDateKey(d) {
    // YYYY-MM-DD in CT, used for day separators.
    var parts = new Intl.DateTimeFormat("en-CA", { timeZone: TZ.CT, year: "numeric", month: "2-digit", day: "2-digit" }).format(d);
    return parts;
  }
  function ctDayLabel(d) { return fmtTz(d, "CT", { weekday: "short", month: "short", day: "numeric" }); }

  // ---------- Theme ----------
  function initTheme() {
    $("theme-toggle").addEventListener("click", function () {
      var next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("hg-theme", next); } catch (e) {}
      if (state.data) { renderCharts(); renderLadder(); }
    });
  }

  // ---------- Load ----------
  function load() {
    fetch(DATA_URL, { cache: "no-cache" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status + " loading " + DATA_URL); return r.json(); })
      .then(function (d) {
        state.data = d;
        window.dispatchEvent(new CustomEvent("gauntlet-slate", { detail: d.slate }));
        boot();
      })
      .catch(function (err) {
        if (!state.data) window.dispatchEvent(new CustomEvent("gauntlet-slate", { detail: null }));
        var ls = $("load-state");
        ls.classList.add("error");
        clear(ls);
        ls.appendChild(document.createTextNode("Could not load data/dashboard.json — " + (err && err.message ? err.message : String(err)) + ". "));
        ls.appendChild(el("span", { text: "Serve the site over HTTP (e.g. python -m http.server) and ensure the build wrote site/data/dashboard.json." }));
      });
  }

  function boot() {
    $("load-state").hidden = true;
    ["kpis", "models-panel", "ladder-panel", "bss-panel", "rel-panel", "slate-panel", "runs-panel"].forEach(function (id) { $(id).hidden = false; });
    var d = state.data;
    if (d.window && d.window.label) $("window-label").textContent = d.window.label;
    $("foot-schema").textContent = (d.schema_version || "") + (d.generated_at_utc ? " · generated " + d.generated_at_utc : "");
    var mode = $("mode-pill");
    if (d.mode) {
      mode.hidden = false;
      mode.textContent = String(d.mode).replace(/_/g, " ");
      mode.classList.toggle("live", String(d.mode).toUpperCase() === "LIVE");
    }
    if (d.disclaimer) {
      var b = $("disclaimer");
      b.hidden = false;
      clear(b);
      b.appendChild(el("b", { text: String(d.mode || "NOTICE").replace(/_/g, " ") }));
      b.appendChild(document.createTextNode(d.disclaimer));
    }
    // URL hash: #sport=NBA&game=<id>
    var hash = parseHash();
    bindControls();
    if (hash.sport && SPORTS.indexOf(hash.sport) >= 0) markSport(hash.sport);
    renderTelemetry();
    setInterval(renderCountdown, 1000);
    renderAll();
    renderRuns();
    if (hash.game) openDrawer(hash.game);
  }

  function parseHash() {
    var out = {};
    (location.hash || "").replace(/^#/, "").split("&").forEach(function (kv) {
      var p = kv.split("=");
      if (p[0]) out[decodeURIComponent(p[0])] = decodeURIComponent(p[1] || "");
    });
    return out;
  }

  function bindControls() {
    Array.prototype.forEach.call($("sport-switcher").querySelectorAll("button"), function (b) {
      b.addEventListener("click", function () { setSport(b.getAttribute("data-sport")); });
    });
    Array.prototype.forEach.call($("status-filter").querySelectorAll("button"), function (b) {
      b.addEventListener("click", function () {
        state.status = b.getAttribute("data-status");
        Array.prototype.forEach.call($("status-filter").querySelectorAll("button"), function (x) { x.setAttribute("aria-pressed", String(x === b)); });
        renderSlate();
      });
    });
    $("slate-search").addEventListener("input", function (e) { state.query = e.target.value.trim().toLowerCase(); renderSlate(); });
    $("rel-select").addEventListener("change", function (e) { state.relSeries = e.target.value; renderReliability(); });
    $("drawer-close").addEventListener("click", closeDrawer);
    $("scrim").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.drawerGame) closeDrawer();
      if (e.key === "Tab" && state.drawerGame) trapFocus(e);
    });
    var rt;
    window.addEventListener("resize", function () { clearTimeout(rt); rt = setTimeout(function () { if (state.data) renderCharts(); }, 120); });
  }

  function markSport(sp) {
    state.sport = sp;
    Array.prototype.forEach.call($("sport-switcher").querySelectorAll("button"), function (x) {
      x.setAttribute("aria-selected", String(x.getAttribute("data-sport") === sp));
    });
  }

  function setSport(sp) { markSport(sp); renderAll(); }

  function renderAll() {
    renderScopeMeta();
    renderKpis();
    renderLive();
    renderModels();
    renderLadder();
    renderCharts();
    renderSlate();
  }

  function gamesInScope() {
    var s = state.sport;
    return (state.data.slate || []).filter(function (g) { return s === "ALL" || g.sport === s; });
  }

  // ---------- Telemetry strip ----------
  function renderTelemetry() {
    var t = state.data.telemetry || {};
    // DQ
    var dq = $("tm-dq"); clear(dq);
    var st = String(t.dq_status || "UNKNOWN").toUpperCase();
    var cls = st === "PASS" ? "pass" : st === "WARN" ? "warn" : st === "FAIL" ? "fail" : "";
    dq.appendChild(el("span", { class: "dot " + cls }));
    dq.appendChild(el("span", { class: "st-" + cls, text: st }));
    if (Array.isArray(t.dq_gates)) {
      var warn = t.dq_gates.filter(function (g) { return g.status !== "PASS"; });
      if (warn.length) dq.appendChild(el("span", { class: "sub", text: warn.length + " warn", title: warn.map(function (g) { return g.name + ": " + g.status; }).join("\n") }));
      dq.title = t.dq_gates.map(function (g) { return g.name + ": " + g.status; }).join("\n");
    }
    // Receipts
    var rc = $("tm-receipts"); clear(rc);
    var r = t.receipts || {};
    var ver = isNum(r.verified) ? r.verified : 0, tot = isNum(r.total) ? r.total : 0;
    var okAll = tot > 0 && ver === tot;
    rc.appendChild(el("span", { class: tot === 0 ? "" : okAll ? "st-pass" : "st-fail", text: ver + "/" + tot }));
    if (isNum(r.expected)) rc.appendChild(el("span", { class: "sub", text: "of " + r.expected + " games" }));
    // Next freeze
    renderCountdown();
    // SHA
    var sha = $("tm-sha"); clear(sha);
    var repo = state.data.repo || {};
    if (t.git_sha) {
      var short = t.git_sha_short || String(t.git_sha).slice(0, 7);
      if (repo.url) sha.appendChild(el("a", { href: repo.url.replace(/\/$/, "") + "/commit/" + t.git_sha, target: "_blank", rel: "noopener", text: short }));
      else sha.appendChild(document.createTextNode(short));
    } else {
      sha.appendChild(el("span", { class: "muted", text: t.git_sha_short || "—" }));
    }
    if (repo.branch) sha.appendChild(el("span", { class: "sub", text: repo.branch }));
    // Last run
    var lr = $("tm-last"); clear(lr);
    var d = parseUtc(t.last_run_utc);
    lr.appendChild(document.createTextNode(fmtUtc(d)));
    if (d) lr.appendChild(el("span", { class: "sub", text: fmtClock(d, "CT").slice(0, 5) + " CT" }));
  }

  function renderCountdown() {
    if (!state.data) return;
    var t = state.data.telemetry || {};
    var nf = t.next_freeze;
    var box = $("tm-next"); clear(box);
    if (!nf || !nf.hard_stop_utc) { box.appendChild(el("span", { class: "muted", text: "—" })); return; }
    var hs = parseUtc(nf.hard_stop_utc);
    var diff = hs.getTime() - Date.now();
    var label;
    if (diff <= 0) {
      label = "PASSED";
    } else {
      var s = Math.floor(diff / 1000);
      var dd = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
      var pad = function (n) { return (n < 10 ? "0" : "") + n; };
      label = (dd > 0 ? dd + "d " : "") + pad(hh) + ":" + pad(mm) + ":" + pad(ss);
    }
    box.appendChild(el("span", { class: diff <= 0 ? "st-warn" : diff < 3600e3 ? "st-warn" : "", text: label }));
    box.appendChild(el("span", { class: "sub", text: fmtDayTime(hs, "CT") + " CT · " + fmtDayTime(hs, "ET") + " ET" }));
    if (nf.label) box.appendChild(el("span", { class: "sub", text: (nf.sport ? nf.sport + " " : "") + nf.label }));
    box.title = "Hard stop = start − 10 min · " + fmtUtc(hs) + (nf.start_utc ? " · start " + fmtUtc(parseUtc(nf.start_utc)) : "");
  }

  function renderScopeMeta() {
    var gs = gamesInScope();
    var c = { PENDING: 0, FROZEN: 0, SETTLED: 0 };
    gs.forEach(function (g) { c[g.status] = (c[g.status] || 0) + 1; });
    $("scope-meta").textContent = (state.sport === "ALL" ? "ALL SPORTS" : state.sport) + " · " + gs.length + " games · " +
      (c.PENDING || 0) + " pending · " + (c.FROZEN || 0) + " frozen · " + (c.SETTLED || 0) + " settled" +
      (c.MISSED_FREEZE ? " · " + c.MISSED_FREEZE + " missed freeze" : "") + (c.OUT_OF_SCOPE ? " · " + c.OUT_OF_SCOPE + " not modelled (non-D-I opponent)" : "");
  }

  // ---------- KPIs ----------
  function ladderRows() { return ((state.data.ladder || {})[state.sport]) || []; }
  function metricOf(row) {
    // Prefer live metrics; fall back to labeled dry-run block when nothing is scored.
    if (isNum(row.games_scored) && row.games_scored > 0 && isNum(row.brier)) return { m: row, dry: false };
    if (row.dry_run && isNum(row.dry_run.brier)) return { m: row.dry_run, dry: true };
    return { m: row, dry: false };
  }

  function renderKpis() {
    var box = $("kpis"); clear(box);
    var gs = gamesInScope();
    var rows = ladderRows();
    var champId = state.data.champion_rung || "r5_ensemble";
    var champ = rows.filter(function (r) { return r.id === champId; })[0];
    var mkt = rows.filter(function (r) { return r.id === "market"; })[0];
    var settled = gs.filter(function (g) { return g.status === "SETTLED"; }).length;
    var frozen = gs.filter(function (g) { return g.status === "FROZEN"; }).length;
    var withMkt = gs.filter(function (g) { return isNum(g.market_p_home); }).length;
    var flagged = gs.filter(function (g) { return (g.blindspots || []).length > 0; }).length;
    var cm = champ ? metricOf(champ) : { m: {}, dry: false };
    var mm = mkt ? metricOf(mkt) : { m: {}, dry: false };
    var drySuffix = cm.dry ? " · dry-run" : state.data.metrics_basis === "walk_forward_backtest" ? " · backtest" : "";

    var items = [
      ["GAMES IN SCOPE", String(gs.length), frozen + " frozen · " + settled + " settled"],
      ["CHAMPION BRIER", fmt(cm.m.brier), (champ ? champ.name : "champion") + drySuffix],
      ["MARKET BRIER", fmt(mm.m.brier), (state.data.metrics_basis === "walk_forward_backtest" ? "historical closing line · backtest" : "frozen de-vigged benchmark") + (mm.dry ? " · dry-run" : "")],
      ["CHAMPION BSS", fmtSigned(cm.m.bss_vs_market, 4), cm.m.bss_ci95 ? "95% CI [" + fmtSigned(cm.m.bss_ci95[0], 3) + ", " + fmtSigned(cm.m.bss_ci95[1], 3) + "]" : "vs market" + drySuffix, signClass(cm.m.bss_vs_market)],
      ["MARKET COVERAGE", gs.length ? Math.round(100 * withMkt / gs.length) + "%" : "—", withMkt + "/" + gs.length + " with a pre-game quote"],
      ["BLINDSPOT FLAGS", String(flagged), "games with ≥1 registered blindspot"],
    ];
    items.forEach(function (it) {
      box.appendChild(el("div", { class: "kpi" }, [
        el("div", { class: "k", text: it[0] }),
        el("div", { class: "v " + (it[3] || ""), text: it[1] }),
        el("div", { class: "s", text: it[2] }),
      ]));
    });
  }

  // ---------- Live scorecard ----------
  function brierTd(x) { return el("td", { class: "num", text: fmt(x && x.brier) }); }
  function renderLive() {
    var live = state.data.live;
    var games = live ? live.games.filter(function (g) { return state.sport === "ALL" || g.sport === state.sport; }) : [];
    $("live-panel").hidden = !games.length;
    if (!games.length) return;
    var tb = $("live-table").querySelector("tbody"); clear(tb);
    games.forEach(function (g) {
      tb.appendChild(el("tr", {}, [
        el("td", {}, [el("span", { class: "sport-chip", text: g.sport })]),
        el("td", { text: g.away + " " + g.away_score + " – " + g.home_score + " " + g.home }),
        el("td", { class: "muted", text: g.model_version }),
        el("td", { class: "num", text: fmt(g.ensemble.p_home, 3) }),
        el("td", { class: "num", text: fmt(g.market && g.market.p_home, 3) }),
        brierTd(g.ensemble), brierTd(g.market), brierTd(g.books.kalshi), brierTd(g.books.draftkings),
      ]));
    });
    var s = live.scopes[state.sport];
    tb.appendChild(el("tr", { class: "champion" }, [
      el("td", { colspan: "5", text: "Mean of " + s.games + " settled game" + (s.games === 1 ? "" : "s") }),
      brierTd(s.ensemble), brierTd(s.market), brierTd(s.books.kalshi), brierTd(s.books.draftkings),
    ]));
    $("live-note").textContent = s.games + " settled · log-loss " + fmt(s.ensemble.log_loss) + " vs market " + fmt(s.market && s.market.log_loss);
    $("live-foot").textContent = live.note;
  }

  // ---------- Production models ----------
  function renderModels() {
    var tb = $("models-table").querySelector("tbody"); clear(tb);
    (state.data.models || []).filter(function (c) { return state.sport === "ALL" || c.sport === state.sport; }).forEach(function (c) {
      var others = ["v1", "v2b_full"].filter(function (v) { return v !== c.production; });
      [c.production].concat(others, ["market"]).forEach(function (v, i) {
        var m = c[v], prod = v === c.production, bench = v === "market";
        var role = prod ? "PRODUCTION" : bench ? "BENCHMARK" : v === c.shadow ? "SHADOW CHALLENGER" : v === "v1" ? "REPLACED" : "NOT PROMOTED";
        var tr = el("tr", { class: prod ? "champion" : bench ? "benchmark" : "", title: c.reason });
        tr.appendChild(el("td", {}, i === 0 ? [el("span", { class: "sport-chip", text: c.sport })] : []));
        tr.appendChild(el("td", { text: bench ? "Closing market" : v }));
        tr.appendChild(el("td", {}, [el("span", { class: prod ? "badge SETTLED" : "badge", text: role })]));
        tr.appendChild(el("td", { class: "num", text: c.games.toLocaleString("en-US") }));
        tr.appendChild(el("td", { class: "num", text: fmt(m.brier) }));
        tr.appendChild(el("td", { class: "num", text: fmt(m.log_loss) }));
        tr.appendChild(el("td", { class: "num", text: fmt(m.ece) }));
        tr.appendChild(el("td", { class: "num " + (bench ? "muted" : signClass(m.bss)), text: bench ? "0 (ref)" : fmtSigned(m.bss, 2, true) }));
        tr.appendChild(el("td", { class: "num muted", text: v === "v2b_full" ? fmtSigned(c.v2b_minus_v1_brier, 5) + "  [" + fmtSigned(c.ci95[0], 5) + ", " + fmtSigned(c.ci95[1], 5) + "]" : "" }));
        tb.appendChild(tr);
      });
    });
  }

  // ---------- Ladder ----------
  function ciSpark(ci, domain) {
    var w = 140, h = 14, pad = 4;
    var s = svg("svg", { class: "ci", viewBox: "0 0 " + w + " " + h, "aria-hidden": "true" });
    if (!ci || !isNum(ci[0]) || !isNum(ci[1])) return s;
    var x = function (v) { return pad + (v - domain[0]) / (domain[1] - domain[0]) * (w - 2 * pad); };
    s.appendChild(svg("line", { x1: pad, x2: w - pad, y1: h / 2, y2: h / 2, stroke: cssVar("--border-strong") }));
    s.appendChild(svg("line", { x1: x(0), x2: x(0), y1: 1, y2: h - 1, stroke: cssVar("--market"), "stroke-dasharray": "2 2" }));
    var col = ci[0] > 0 ? cssVar("--pass") : ci[1] < 0 ? cssVar("--fail") : cssVar("--fg-muted");
    s.appendChild(svg("line", { x1: x(ci[0]), x2: x(ci[1]), y1: h / 2, y2: h / 2, stroke: col, "stroke-width": 2 }));
    [ci[0], ci[1]].forEach(function (v) { s.appendChild(svg("line", { x1: x(v), x2: x(v), y1: 3, y2: h - 3, stroke: col })); });
    var mid = (ci[0] + ci[1]) / 2;
    s.appendChild(svg("circle", { cx: x(mid), cy: h / 2, r: 2.4, fill: col }));
    return s;
  }

  function renderLadder() {
    var tb = $("ladder-table").querySelector("tbody"); clear(tb);
    var rows = ladderRows();
    var champId = state.data.champion_rung;
    var anyDry = false;
    var cis = rows.map(function (r) { return metricOf(r).m.bss_ci95; }).filter(function (c) { return c && isNum(c[0]); });
    var lo = Math.min.apply(null, [0].concat(cis.map(function (c) { return c[0]; })));
    var hi = Math.max.apply(null, [0].concat(cis.map(function (c) { return c[1]; })));
    var span = Math.max(0.02, hi - lo) * 0.12;
    var domain = [lo - span, hi + span];

    rows.forEach(function (r) {
      var mo = metricOf(r); var m = mo.m; if (mo.dry) anyDry = true;
      var tr = el("tr", { class: (r.is_benchmark ? "benchmark " : "") + (r.id === champId ? "champion" : "") });
      tr.appendChild(el("td", {}, [el("span", { class: "rung-badge", text: r.is_benchmark ? "MKT" : "R" + r.rung })]));
      var nameTd = el("td", {}, [el("i", { class: "swatch", style: "background:" + seriesColor(r.id) }), el("span", { text: r.name })]);
      if (r.id === champId) nameTd.appendChild(el("span", { class: "tag-champ", text: "CHAMPION" }));
      if (mo.dry) nameTd.appendChild(el("span", { class: "dry-tag", text: "DRY-RUN" }));
      if (r.description) nameTd.title = r.description;
      tr.appendChild(nameTd);
      var games = isNum(r.games_scored) ? r.games_scored : 0;
      tr.appendChild(el("td", { class: "num", text: games + (isNum(r.games_scheduled) ? " / " + r.games_scheduled : "") , title: "scored / scheduled" }));
      tr.appendChild(el("td", { class: "num", text: fmt(m.brier) }));
      tr.appendChild(el("td", { class: "num", text: fmt(m.log_loss) }));
      var bssTd = el("td", { class: "num " + (r.is_benchmark ? "muted" : signClass(m.bss_vs_market)) });
      bssTd.textContent = r.is_benchmark ? "0 (ref)" : fmtSigned(m.bss_vs_market, 4);
      if (!r.is_benchmark && m.bss_ci95) bssTd.appendChild(el("span", { class: "muted", text: "  [" + fmtSigned(m.bss_ci95[0], 3) + ", " + fmtSigned(m.bss_ci95[1], 3) + "]" }));
      tr.appendChild(bssTd);
      var ciTd = el("td", { class: "ci-col" });
      if (!r.is_benchmark) ciTd.appendChild(ciSpark(m.bss_ci95, domain));
      tr.appendChild(ciTd);
      tr.appendChild(el("td", { class: "num", text: fmt(m.ece) }));
      tr.appendChild(el("td", { class: "num " + signClass(m.kelly_roi_shadow), text: r.is_benchmark ? "—" : fmtSigned(m.kelly_roi_shadow, 2, true) }));
      tb.appendChild(tr);
    });
    if (!rows.length) tb.appendChild(el("tr", {}, [el("td", { colspan: "9", class: "muted", text: "No ladder data for this scope." })]));
    var basis = state.data.metrics_basis === "walk_forward_backtest";
    $("ladder-note").textContent = (state.sport === "ALL" ? "All sports" : state.sport) + (anyDry ? " · metrics are DRY-RUN preview (no settled games yet)" : basis ? " · walk-forward out-of-sample backtest vs closing market (Games = historical OOS games)" : " · live scored from tagged freezes");
  }

  // ---------- Charts: shared ----------
  function chartWidth(container) { return Math.max(320, Math.floor(container.clientWidth - 12) || 600); }

  function niceTicks(lo, hi, n) {
    var span = hi - lo || 1;
    var raw = span / n;
    var mag = Math.pow(10, Math.floor(Math.log10(raw)));
    var norm = raw / mag;
    var step = (norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10) * mag;
    var start = Math.ceil(lo / step) * step;
    var out = [];
    for (var v = start; v <= hi + 1e-9; v += step) out.push(Math.abs(v) < 1e-12 ? 0 : v);
    return out;
  }

  var tip = null;
  function showTip(evt, text) {
    tip = tip || $("tooltip");
    tip.hidden = false;
    tip.textContent = text;
    var x = evt.clientX + 14, y = evt.clientY + 14;
    var r = tip.getBoundingClientRect();
    if (x + r.width > window.innerWidth - 8) x = evt.clientX - r.width - 14;
    if (y + r.height > window.innerHeight - 8) y = evt.clientY - r.height - 14;
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  function hideTip() { if (tip) tip.hidden = true; }

  function renderCharts() { renderBss(); renderReliability(); }

  // ---------- Chart 1: rolling cumulative BSS ----------
  function renderBss() {
    var box = $("bss-chart"); clear(box);
    var legend = $("bss-legend"); clear(legend);
    var rb = (state.data.rolling_bss || {})[state.sport];
    if (!rb || !rb.dates || !rb.dates.length) { box.appendChild(el("div", { class: "empty", text: "No rolling BSS data for this scope." })); return; }

    var live = (rb.series || []).filter(function (s) { return (s.values || []).some(isNum); });
    var useDry = live.length === 0 && (rb.dry_run_series || []).some(function (s) { return (s.values || []).some(isNum); });
    var series = useDry ? rb.dry_run_series : (rb.series || []);

    series.forEach(function (s) {
      var on = !state.hidden[s.id];
      var b = el("button", { type: "button", "aria-pressed": String(on), style: "color:" + seriesColor(s.id) }, [
        el("i", { class: useDry ? "dash" : "" }), el("span", { text: s.name, style: "color:var(--fg-muted)" }),
      ]);
      b.addEventListener("click", function () { state.hidden[s.id] = !state.hidden[s.id]; renderBss(); });
      legend.appendChild(b);
    });
    if (useDry) legend.appendChild(el("span", { class: "dry-tag", text: "DRY-RUN" }));

    var W = chartWidth(box), H = 320;
    var m = { l: 52, r: 16, t: 14, b: 40 };
    var iw = W - m.l - m.r, ih = H - m.t - m.b;
    var n = rb.dates.length;
    var vals = [0];
    series.forEach(function (s) { if (!state.hidden[s.id]) (s.values || []).forEach(function (v) { if (isNum(v)) vals.push(v); }); });
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    var padY = Math.max(0.01, (hi - lo) * 0.12);
    lo -= padY; hi += padY;
    var x = function (i) { return m.l + (n === 1 ? iw / 2 : i * iw / (n - 1)); };
    var y = function (v) { return m.t + (hi - v) / (hi - lo) * ih; };

    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Rolling cumulative Brier Skill Score versus market" });
    niceTicks(lo, hi, 6).forEach(function (t) {
      s.appendChild(svg("line", { class: "gridline", x1: m.l, x2: W - m.r, y1: y(t), y2: y(t) }));
      s.appendChild(svg("text", { x: m.l - 8, y: y(t) + 3.5, "text-anchor": "end" }, fmtSigned(t, 2)));
    });
    s.appendChild(svg("line", { class: "zero", x1: m.l, x2: W - m.r, y1: y(0), y2: y(0) }));
    s.appendChild(svg("text", { x: W - m.r, y: y(0) - 5, "text-anchor": "end" }, "market = 0"));
    rb.dates.forEach(function (d, i) {
      var lbl = /^\d{4}-\d{2}$/.test(d) ? d.slice(2).replace("-", "/") : d.slice(5).replace("-", "/");
      s.appendChild(svg("text", { x: x(i), y: H - m.b + 16, "text-anchor": "middle" }, lbl));
      var pt = (rb.points || [])[i];
      if (pt && isNum(pt.games_scored_cum)) s.appendChild(svg("text", { x: x(i), y: H - m.b + 30, "text-anchor": "middle", fill: cssVar("--fg-dim") }, "n=" + pt.games_scored_cum));
    });
    s.appendChild(svg("text", { transform: "rotate(-90 12 " + (m.t + ih / 2) + ")", x: 12, y: m.t + ih / 2, "text-anchor": "middle" }, "cumulative BSS"));

    var anyPoint = false;
    series.forEach(function (sr) {
      if (state.hidden[sr.id]) return;
      var dpath = "", started = false;
      (sr.values || []).forEach(function (v, i) {
        if (!isNum(v)) { started = false; return; }
        anyPoint = true;
        dpath += (started ? "L" : "M") + x(i).toFixed(1) + "," + y(v).toFixed(1);
        started = true;
      });
      if (dpath) s.appendChild(svg("path", { class: "series" + (useDry ? " dry" : ""), d: dpath, stroke: seriesColor(sr.id) }));
      (sr.values || []).forEach(function (v, i) {
        if (isNum(v)) s.appendChild(svg("circle", { cx: x(i), cy: y(v), r: 2.6, fill: seriesColor(sr.id) }));
      });
    });

    // Hover
    var hover = svg("line", { class: "hover-line", y1: m.t, y2: m.t + ih, visibility: "hidden" });
    s.appendChild(hover);
    var overlay = svg("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" });
    overlay.addEventListener("mousemove", function (evt) {
      var rect = s.getBoundingClientRect();
      var px = (evt.clientX - rect.left) * (W / rect.width);
      var i = Math.round((px - m.l) / (n === 1 ? 1 : iw / (n - 1)));
      i = Math.max(0, Math.min(n - 1, i));
      hover.setAttribute("x1", x(i)); hover.setAttribute("x2", x(i)); hover.setAttribute("visibility", "visible");
      var lines = [rb.dates[i] + (useDry ? "  (dry-run)" : "")];
      var pt = (rb.points || [])[i];
      if (pt) lines.push("scored cum: " + (isNum(pt.games_scored_cum) ? pt.games_scored_cum : "—") + (isNum(pt.games_scheduled_cum) ? " · scheduled cum: " + pt.games_scheduled_cum : ""));
      series.forEach(function (sr) { if (!state.hidden[sr.id]) lines.push(sr.name + ": " + fmtSigned((sr.values || [])[i], 4)); });
      showTip(evt, lines.join("\n"));
    });
    overlay.addEventListener("mouseleave", function () { hover.setAttribute("visibility", "hidden"); hideTip(); });
    s.appendChild(overlay);
    box.appendChild(s);
    if (!anyPoint) box.appendChild(el("div", { class: "empty", text: "No settled tagged freezes yet — the cumulative BSS curve fills in as games settle." }));
    else if (useDry) {
      var note = el("div", { class: "mono", text: "DRY-RUN preview curve (synthetic) — replaced by live values once tagged freezes settle", style: "position:absolute;left:60px;top:10px;font-size:10.5px;color:var(--warn);pointer-events:none;" });
      box.appendChild(note);
    }
  }

  // ---------- Chart 2: reliability diagram ----------
  function renderReliability() {
    var box = $("rel-chart"); clear(box);
    var sel = $("rel-select");
    var rl = (state.data.reliability || {})[state.sport];
    if (!rl) { box.appendChild(el("div", { class: "empty", text: "No reliability data for this scope." })); return; }
    var live = (rl.live_series || []).filter(function (s) { return (s.buckets || []).some(function (b) { return b.n > 0; }); });
    var useDry = live.length === 0 && (rl.dry_run_series || []).length > 0;
    var series = useDry ? rl.dry_run_series : (rl.live_series || []);
    if (!series.length) { box.appendChild(el("div", { class: "empty", text: "Reliability buckets appear once tagged freezes settle." })); return; }

    var prev = state.relSeries || "ALL_SERIES";
    clear(sel);
    sel.appendChild(el("option", { value: "ALL_SERIES", text: "all series" }));
    series.forEach(function (s) { sel.appendChild(el("option", { value: s.id, text: s.name })); });
    if (!Array.prototype.some.call(sel.options, function (o) { return o.value === prev; })) prev = "ALL_SERIES";
    sel.value = prev; state.relSeries = prev;

    var W = chartWidth(box), H = 320;
    var size = Math.min(H - 50, W - 70);
    var m = { l: 52, t: 14 };
    var x = function (v) { return m.l + v * size; };
    var y = function (v) { return m.t + (1 - v) * size; };
    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Reliability diagram: predicted probability versus empirical win rate" });
    for (var t = 0; t <= 1.0001; t += 0.2) {
      s.appendChild(svg("line", { class: "gridline", x1: x(t), x2: x(t), y1: y(0), y2: y(1) }));
      s.appendChild(svg("line", { class: "gridline", x1: x(0), x2: x(1), y1: y(t), y2: y(t) }));
      s.appendChild(svg("text", { x: x(t), y: y(0) + 16, "text-anchor": "middle" }, t.toFixed(1)));
      s.appendChild(svg("text", { x: x(0) - 8, y: y(t) + 3.5, "text-anchor": "end" }, t.toFixed(1)));
    }
    s.appendChild(svg("line", { class: "diag", x1: x(0), y1: y(0), x2: x(1), y2: y(1) }));
    s.appendChild(svg("text", { x: x(0.62), y: y(0.70), "text-anchor": "start", transform: "rotate(-45 " + x(0.62) + " " + y(0.70) + ")" }, "perfect calibration"));
    s.appendChild(svg("text", { x: x(0.5), y: y(0) + 32, "text-anchor": "middle" }, "mean predicted P(home)"));
    s.appendChild(svg("text", { transform: "rotate(-90 12 " + y(0.5) + ")", x: 12, y: y(0.5), "text-anchor": "middle" }, "empirical home win rate"));

    var maxN = 1;
    series.forEach(function (sr) { (sr.buckets || []).forEach(function (b) { if (b.n > maxN) maxN = b.n; }); });
    var rOf = function (nn) { return 3 + 9 * Math.sqrt((nn || 0) / maxN); };

    series.forEach(function (sr) {
      var focus = state.relSeries === "ALL_SERIES" || state.relSeries === sr.id;
      var col = seriesColor(sr.id);
      var pts = (sr.buckets || []).filter(function (b) { return b.n > 0 && isNum(b.mean_pred) && isNum(b.emp_rate); })
        .sort(function (a, b) { return a.mean_pred - b.mean_pred; });
      if (pts.length > 1) {
        s.appendChild(svg("path", { class: "series" + (useDry ? " dry" : "") + (focus ? "" : " dimmed"), stroke: col, "stroke-width": focus ? 1.6 : 1,
          d: pts.map(function (b, i) { return (i ? "L" : "M") + x(b.mean_pred).toFixed(1) + "," + y(b.emp_rate).toFixed(1); }).join("") }));
      }
      pts.forEach(function (b) {
        var c = svg("circle", { cx: x(b.mean_pred), cy: y(b.emp_rate), r: rOf(b.n), fill: col, "fill-opacity": focus ? 0.55 : 0.08,
          stroke: col, "stroke-opacity": focus ? 1 : 0.15, "stroke-width": 1.2, style: "cursor:crosshair" });
        c.addEventListener("mousemove", function (evt) {
          showTip(evt, sr.name + (useDry ? "  (dry-run)" : "") + "\nbucket [" + fmt(b.bin_lo, 1) + ", " + fmt(b.bin_hi, 1) + ")\nmean pred: " + fmt(b.mean_pred, 3) +
            "\nempirical: " + fmt(b.emp_rate, 3) + "\nn = " + b.n + "\ngap: " + fmtSigned(b.emp_rate - b.mean_pred, 3));
        });
        c.addEventListener("mouseleave", hideTip);
        s.appendChild(c);
      });
    });

    // Size legend
    var lx = x(1) + 28;
    if (W - lx > 70) {
      s.appendChild(svg("text", { x: lx, y: m.t + 8 }, "bucket n"));
      [Math.max(1, Math.round(maxN * 0.15)), Math.max(2, Math.round(maxN * 0.5)), maxN].forEach(function (nn, i) {
        var cy = m.t + 40 + i * 34;
        s.appendChild(svg("circle", { cx: lx + 12, cy: cy, r: rOf(nn), fill: "none", stroke: cssVar("--fg-muted") }));
        s.appendChild(svg("text", { x: lx + 30, y: cy + 3.5 }, String(nn)));
      });
    }
    box.appendChild(s);
    if (useDry) box.appendChild(el("div", { class: "mono", text: "DRY-RUN preview buckets (synthetic)", style: "position:absolute;right:14px;bottom:8px;font-size:10.5px;color:var(--warn);pointer-events:none;" }));
  }

  // ---------- Slate ----------
  function probCell(p, cls) {
    var td = el("td", { class: "num" });
    if (!isNum(p)) { td.appendChild(el("span", { class: "dim", text: "—" })); return td; }
    var wrap = el("span", { class: "prob" });
    var bar = el("span", { class: "pbar " + (cls || "") }, [el("i", { style: "width:" + Math.round(p * 100) + "%" })]);
    wrap.appendChild(bar);
    wrap.appendChild(document.createTextNode(p.toFixed(3)));
    td.appendChild(wrap);
    return td;
  }

  function renderSlate() {
    var tb = $("slate-table").querySelector("tbody"); clear(tb);
    var q = state.query;
    var rows = gamesInScope().filter(function (g) {
      if (state.status !== "ALL" && g.status !== state.status) return false;
      if (!q) return true;
      return [g.game_id, g.away, g.home, g.event_name, g.sport].some(function (v) { return v && String(v).toLowerCase().indexOf(q) >= 0; });
    }).sort(function (a, b) { return a.start_utc < b.start_utc ? -1 : a.start_utc > b.start_utc ? 1 : 0; });

    var lastDay = null;
    rows.forEach(function (g) {
      var d = parseUtc(g.start_utc);
      var day = d ? ctDateKey(d) : "?";
      if (day !== lastDay) {
        lastDay = day;
        var n = rows.filter(function (r) { var dd = parseUtc(r.start_utc); return dd && ctDateKey(dd) === day; }).length;
        tb.appendChild(el("tr", { class: "day-sep" }, [el("td", { colspan: "9", text: (d ? ctDayLabel(d) : day) + " · " + n + " game" + (n === 1 ? "" : "s") })]));
      }
      var tr = el("tr", { tabindex: "0", "data-game": g.game_id, "aria-label": "Open receipt for " + g.away + " at " + g.home });
      tr.addEventListener("click", function () { openDrawer(g.game_id); });
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDrawer(g.game_id); } });

      var startTd = el("td", { text: d ? fmtClock(d, "CT").slice(0, 5) : "—" });
      startTd.appendChild(document.createTextNode(" "));
      startTd.appendChild(el("span", { class: "dim", text: d ? fmtClock(d, "ET").slice(0, 5) + " ET" : "" }));
      tr.appendChild(startTd);
      tr.appendChild(el("td", {}, [el("span", { class: "sport-chip", text: g.sport })]));
      var mu = el("td", { class: "matchup" });
      mu.appendChild(el("b", { text: g.away }));
      mu.appendChild(el("span", { class: "vs", text: g.neutral_site ? "vs" : "@" }));
      mu.appendChild(el("b", { text: g.home }));
      if (g.neutral_site) mu.appendChild(el("span", { class: "neutral", text: "N" }));
      if (g.preview) mu.appendChild(el("span", { class: "preview-note", text: "PREVIEW" }));
      if (g.event_name) mu.appendChild(el("span", { class: "ev", text: g.event_name }));
      tr.appendChild(mu);
      tr.appendChild(probCell(g.champion_p_home));
      var mk = probCell(g.market_p_home, "mkt");
      if (g.market_source) mk.title = "source: " + g.market_source;
      tr.appendChild(mk);
      tr.appendChild(el("td", { class: "num " + signClass(g.edge), text: fmtSigned(g.edge, 3) }));
      var bs = el("td");
      (g.blindspots || []).forEach(function (b) {
        var code = typeof b === "string" ? b : b.code;
        var sev = typeof b === "string" ? "" : (b.severity || "");
        bs.appendChild(el("span", { class: "bs " + sev, text: code, title: typeof b === "string" ? b : (b.note || code) }));
      });
      if (!(g.blindspots || []).length) bs.appendChild(el("span", { class: "dim", text: "—" }));
      tr.appendChild(bs);
      var stTd = el("td", {}, [el("span", { class: "badge " + g.status, text: g.status.replace(/_/g, " "), title: g.status === "OUT_OF_SCOPE" ? "Opponent is not a D-I team. Such games were never scored in the backtest, so they are not frozen." : null })]);
      if (g.status === "SETTLED" && g.result) {
        stTd.appendChild(el("span", { class: "muted", text: "  " + (isNum(g.result.home_score) ? g.result.away_score + "–" + g.result.home_score : (g.result.home_win ? "H" : "A")) }));
      }
      tr.appendChild(stTd);
      var rc = g.receipt || {};
      tr.appendChild(el("td", {}, [el("span", { class: "receipt-link", text: rc.sha256 ? rc.sha256.slice(0, 10) + "… ▸" : (rc.state === "NOT_FROZEN" ? "not frozen ▸" : "inspect ▸") })]));
      tb.appendChild(tr);
    });
    if (!rows.length) tb.appendChild(el("tr", {}, [el("td", { colspan: "9", class: "muted", text: "No games match the current filters." })]));
    $("slate-count").textContent = rows.length + " shown";
  }

  // ---------- Runs feed ----------
  function renderRuns() {
    var tb = $("runs-table").querySelector("tbody"); clear(tb);
    var tsOf = function (r) { return r.ts_utc || r.started_at_utc || ""; };
    var runs = (state.data.runs || []).slice().sort(function (a, b) { return tsOf(a) < tsOf(b) ? 1 : -1; });
    runs.forEach(function (r) {
      var st = String(r.status || "").toUpperCase();
      if (st === "SUCCESS") st = "OK"; if (st === "FAILED" || st === "ERROR") st = "FAIL";
      var cls = st === "PASS" || st === "OK" ? "pass" : st === "WARN" ? "warn" : st === "FAIL" || st === "ERROR" ? "fail" : "skip";
      var tr = el("tr");
      tr.appendChild(el("td", { text: tsOf(r) ? fmtUtc(parseUtc(tsOf(r)), true) : "—" }));
      tr.appendChild(el("td", { class: "muted", text: r.run_id || "—" }));
      tr.appendChild(el("td", { text: r.stage || "—" }));
      tr.appendChild(el("td", { class: "muted", text: r.sport || "—" }));
      tr.appendChild(el("td", { class: "num", text: isNum(r.duration_ms) ? r.duration_ms.toLocaleString("en-US") + " ms" : "—" }));
      tr.appendChild(el("td", { class: "num", text: isNum(r.row_count) ? r.row_count.toLocaleString("en-US") : "—" }));
      tr.appendChild(el("td", {}, [el("span", { class: "dot " + cls, style: "margin-right:6px" }), el("span", { class: "st-" + cls, text: st || "—" })]));
      tr.appendChild(el("td", { class: "muted", text: r.detail || r.message || r.error || (r.extra && Object.keys(r.extra).length ? JSON.stringify(r.extra) : "") }));
      tb.appendChild(tr);
    });
    if (!runs.length) tb.appendChild(el("tr", {}, [el("td", { colspan: "8", class: "muted", text: "No run telemetry yet." })]));
  }

  // ---------- Receipt drawer ----------
  function jsonHighlight(obj) {
    var pre = el("pre", { class: "json" });
    var text = JSON.stringify(obj, null, 2);
    if (text === undefined) text = "null";
    var re = /("(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g;
    var last = 0, mt;
    while ((mt = re.exec(text)) !== null) {
      if (mt.index > last) pre.appendChild(document.createTextNode(text.slice(last, mt.index)));
      var tok = mt[0], cls = "j-num";
      if (/^"/.test(tok)) cls = /:$/.test(tok) ? "j-key" : "j-str";
      else if (/true|false/.test(tok)) cls = "j-bool";
      else if (/null/.test(tok)) cls = "j-null";
      pre.appendChild(el("span", { class: cls, text: tok }));
      last = re.lastIndex;
    }
    if (last < text.length) pre.appendChild(document.createTextNode(text.slice(last)));
    return pre;
  }

  function kv(pairs) {
    var dl = el("dl", { class: "kv" });
    pairs.forEach(function (p) {
      if (p[1] === undefined) return;
      dl.appendChild(el("dt", { text: p[0] }));
      var dd = el("dd");
      if (p[1] instanceof Node) dd.appendChild(p[1]); else dd.textContent = p[1] === null ? "—" : String(p[1]);
      dl.appendChild(dd);
    });
    return dl;
  }

  function checkRow(label, ok, val) {
    var cls = ok === true ? "pass" : ok === false ? "fail" : "";
    return el("div", { class: "check" }, [
      el("span", { class: "dot " + cls }),
      el("span", { class: "lbl", text: label }),
      el("span", { class: "val st-" + cls, text: val !== undefined ? val : ok === true ? "PASS" : ok === false ? "FAIL" : "PENDING" }),
    ]);
  }

  function openDrawer(gameId) {
    var g = (state.data.slate || []).filter(function (x) { return x.game_id === gameId; })[0];
    if (!g) return;
    if (!state.drawerGame) state.lastFocus = document.activeElement;
    state.drawerGame = gameId;
    var rc = g.receipt || {};
    var body = $("drawer-body"); clear(body);
    $("drawer-title").textContent = g.away + (g.neutral_site ? " vs " : " @ ") + g.home;
    $("drawer-kicker").textContent = "RECEIPT INSPECTOR · " + g.sport + " · " + g.game_id;

    var start = parseUtc(g.start_utc);
    // Summary
    var sum = el("section", { class: "dsec" }, [el("h3", { text: "Game" })]);
    sum.appendChild(kv([
      ["status", g.status + (g.preview ? " (preview)" : "")],
      ["start", fmtUtc(start) + " · " + fmtDayTime(start, "CT") + " CT · " + fmtDayTime(start, "ET") + " ET"],
      ["freeze hard stop", g.freeze_hard_stop_utc ? fmtUtc(parseUtc(g.freeze_hard_stop_utc)) + " · " + fmtDayTime(parseUtc(g.freeze_hard_stop_utc), "CT") + " CT" : null],
      ["event", g.event_name || undefined],
      ["champion P(home)", fmt(g.champion_p_home) + (g.preview ? "  (dry-run preview)" : "")],
      ["market P(home)", fmt(g.market_p_home) + (g.market_source ? "  (" + g.market_source + ")" : "")],
      ["edge", fmtSigned(g.edge, 4)],
      ["model version", g.model_version || "not modelled"],
      ["result", g.result ? JSON.stringify(g.result) : undefined],
    ]));
    body.appendChild(sum);

    // Ladder predictions for this game
    if (g.predictions) {
      var ps = el("section", { class: "dsec" }, [el("h3", { text: "Ladder P(home)" + (g.preview ? " · dry-run preview" : "") })]);
      var tbl = el("table", { class: "tbl" });
      var tbody = el("tbody");
      var names = {};
      (state.data.rungs || []).forEach(function (r) { names[r.id] = r.name; });
      Object.keys(g.predictions).forEach(function (k) {
        tbody.appendChild(el("tr", {}, [el("td", {}, [el("i", { class: "swatch", style: "background:" + seriesColor(k) }), names[k] || k]), el("td", { class: "num", text: fmt(g.predictions[k]) })]));
      });
      tbody.appendChild(el("tr", { class: "benchmark" }, [el("td", {}, [el("i", { class: "swatch", style: "background:" + seriesColor("market") }), "Frozen Market"]), el("td", { class: "num", text: fmt(g.market_p_home) })]));
      tbl.appendChild(tbody);
      ps.appendChild(tbl);
      body.appendChild(ps);
    }

    // Provenance checks
    var v = rc.verification || {};
    var asOf = parseUtc(rc.as_of_utc);
    var st = parseUtc(rc.start_utc || g.start_utc);
    var asOfOk = asOf && st ? asOf.getTime() < st.getTime() : (typeof v.as_of_before_start === "boolean" ? v.as_of_before_start : null);
    var prov = el("section", { class: "dsec" }, [el("h3", { text: "Provenance" })]);
    if (g.modelled === false) {
      prov.appendChild(el("div", { class: "callout", text: "Not modelled: one team is not in Division I. The backtest never scored such games, so this one will not be frozen." }));
    } else if (rc.state === "NOT_FROZEN" || !rc.sha256) {
      prov.appendChild(el("div", { class: "callout", text: "Not frozen yet. The receipt is created atomically at T−10 min before start: freeze JSON written, committed, and Git-tagged. Checks below stay pending until then." }));
    } else if (rc.provenance_ok === true) {
      prov.appendChild(el("div", { class: "callout ok", text: "Receipt verified: tagged bytes match, and the freeze predates start." }));
    }
    var checks = el("div", { style: "margin-top:8px" });
    checks.appendChild(checkRow("Git tag exists (" + (rc.tag || "freeze/" + g.game_id) + ")", typeof v.tag_exists === "boolean" ? v.tag_exists : null));
    checks.appendChild(checkRow("Committed bytes == tagged bytes", typeof v.bytes_match_tag === "boolean" ? v.bytes_match_tag : null));
    checks.appendChild(checkRow("Tag commit time < start_utc", typeof v.commit_before_start === "boolean" ? v.commit_before_start : null));
    checks.appendChild(checkRow("as_of_utc < start_utc", asOfOk, asOf ? fmtUtc(asOf, true) + (asOfOk ? " < " : " ≮ ") + fmtUtc(st, true) : undefined));
    prov.appendChild(checks);
    var repo = state.data.repo || {};
    var tagNode = rc.tag_url ? el("a", { href: rc.tag_url, target: "_blank", rel: "noopener", text: rc.tag || rc.tag_url })
      : (rc.tag && repo.url && v.tag_exists ? el("a", { href: repo.url.replace(/\/$/, "") + "/releases/tag/" + encodeURIComponent(rc.tag), target: "_blank", rel: "noopener", text: rc.tag }) : (rc.tag || null));
    var commitNode = rc.commit && repo.url ? el("a", { href: repo.url.replace(/\/$/, "") + "/commit/" + rc.commit, target: "_blank", rel: "noopener", text: rc.commit }) : (rc.commit || null);
    prov.appendChild(kv([
      ["receipt state", rc.state || (rc.sha256 ? "FROZEN" : "NOT_FROZEN")],
      ["sha256", el("span", { class: "hash", text: rc.sha256 || "—" })],
      ["git tag", tagNode],
      ["commit", commitNode],
      ["as_of_utc", rc.as_of_utc || null],
      ["start_utc", rc.start_utc || g.start_utc],
    ]));
    body.appendChild(prov);

    // Market snapshot
    var ms = g.market_snapshot;
    if (ms) {
      var msec = el("section", { class: "dsec" }, [el("h3", { text: "Market snapshot" + (ms.frozen ? " · frozen" : " · latest (not yet frozen)") })]);
      var pairs = [];
      if (ms.kalshi) {
        pairs.push(["kalshi ticker", ms.kalshi.ticker]);
        pairs.push(["kalshi yes bid/ask", fmt(ms.kalshi.yes_bid, 2) + " / " + fmt(ms.kalshi.yes_ask, 2)]);
        pairs.push(["kalshi P(home) devig", fmt(ms.kalshi.p_home_devig)]);
      } else pairs.push(["kalshi", "not listed at snapshot"]);
      if (ms.draftkings) {
        pairs.push(["dk moneyline H/A", ms.draftkings.ml_home + " / " + ms.draftkings.ml_away]);
        pairs.push(["dk P(home) devig", fmt(ms.draftkings.p_home_devig)]);
        pairs.push(["dk vig", fmt(ms.draftkings.vig)]);
      }
      pairs.push(["captured_at_utc", ms.captured_at_utc || null]);
      msec.appendChild(kv(pairs));
      body.appendChild(msec);
    }

    // Blindspots
    if ((g.blindspots || []).length) {
      var bsec = el("section", { class: "dsec" }, [el("h3", { text: "Blindspots" })]);
      g.blindspots.forEach(function (b) {
        bsec.appendChild(el("div", { class: "check" }, [
          el("span", { class: "bs " + (b.severity || ""), text: b.code || String(b) }),
          el("span", { class: "lbl muted", text: b.note || "" }),
        ]));
      });
      body.appendChild(bsec);
    }

    // Freeze JSON
    var js = el("section", { class: "dsec" });
    if (rc.freeze_json) {
      js.appendChild(el("h3", { text: rc.preview ? "DRY_RUN_PREVIEW freeze JSON (not official, not tagged)" : "Immutable freeze JSON" }));
      js.appendChild(jsonHighlight(rc.freeze_json));
    } else if (rc.planned_freeze_json) {
      js.appendChild(el("h3", { text: "Planned freeze JSON (shape only · preview values)" }));
      js.appendChild(jsonHighlight(rc.planned_freeze_json));
    }
    if (js.childNodes.length) body.appendChild(js);

    // Post-mortem
    var pm = el("section", { class: "dsec" }, [el("h3", { text: "Obsidian post-mortem" })]);
    var p = rc.postmortem;
    if (p) {
      var box = el("div", { class: "pm" });
      if (p.title) box.appendChild(el("div", {}, [el("b", { text: p.title })]));
      if (p.summary) box.appendChild(el("p", { text: p.summary }));
      if ((p.tags || []).length) box.appendChild(el("div", { class: "muted", text: p.tags.map(function (t) { return "#" + t; }).join("  ") }));
      if (p.vault_path) box.appendChild(el("div", { class: "mono muted", text: p.vault_path }));
      if (p.url) box.appendChild(el("a", { href: p.url, target: "_blank", rel: "noopener", text: "Open note ▸" }));
      pm.appendChild(box);
    } else {
      pm.appendChild(el("div", { class: "pm muted", text: g.status === "SETTLED" ? "No post-mortem linked yet." : "Written by the bounded morning analyst after settlement. Narrative only — never modifies probabilities or scores." }));
    }
    body.appendChild(pm);

    $("scrim").hidden = false;
    var dr = $("drawer");
    dr.classList.add("open");
    dr.setAttribute("aria-hidden", "false");
    $("drawer-close").focus();
  }

  function closeDrawer() {
    if (!state.drawerGame) return;
    state.drawerGame = null;
    var dr = $("drawer");
    dr.classList.remove("open");
    dr.setAttribute("aria-hidden", "true");
    $("scrim").hidden = true;
    hideTip();
    if (state.lastFocus && state.lastFocus.focus) state.lastFocus.focus();
  }

  function trapFocus(e) {
    var dr = $("drawer");
    var f = dr.querySelectorAll('button, a[href], [tabindex]:not([tabindex="-1"])');
    if (!f.length) return;
    var first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  // Expose a tiny debug hook for automated checks (read-only state snapshot).
  window.__HG__ = { state: state };

  initTheme();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", load); else load();
})();
