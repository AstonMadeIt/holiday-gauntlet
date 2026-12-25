/* Live Cockpit. Renders data/live.json (schema holiday-gauntlet/live/v2) with inline SVG and no dependencies.
 * The win-probability and fee arithmetic repeats src/live_wp.py so the what-if slider needs no server. */
(function () {
  "use strict";

  var POLL_MS = 60000, SVGNS = "http://www.w3.org/2000/svg";
  // Trace columns, as written by src/live_collector.py.
  var T = 0, SHARE = 1, HOME = 2, AWAY = 3, BALL = 4, WP = 5, ESPN = 6, PER = 7, CLOCK = 8, SWING = 9, BID = 10, ASK = 11, TEXT = 12;
  var SPORT = { nfl: "NFL", nba: "NBA", cfb: "CFB", ncaam: "NCAAM" };
  var RUNGS = [["home", "Home prior", "--s0"], ["elo", "Elo", "--s1"], ["ridge", "Ridge", "--s2"], ["catboost", "CatBoost", "--s3"], ["xgboost", "XGBoost", "--s4"], ["ensemble", "Ensemble", "--s5"]];
  var data = null, plain = false, noCast = false, ui = {}; // ui[game_id] = { pick, delta, open, cast, who }

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text, kids) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    (kids || []).forEach(function (k) { if (k) n.appendChild(k); });
    return n;
  }
  function svg(tag, attrs, text) {
    var n = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function pct(p, d) { return (100 * p).toFixed(d === undefined ? 1 : d) + "%"; }
  function cents(p) { return Math.round(100 * p) + "¢"; }
  function signed(x, d) { return (x > 0 ? "+" : x < 0 ? "−" : "") + Math.abs(x).toFixed(d); }
  function ct(iso, opts) { return new Intl.DateTimeFormat("en-US", Object.assign({ timeZone: "America/Chicago" }, opts)).format(new Date(iso)); }
  function clockCT(iso) { return ct(iso, { hour: "numeric", minute: "2-digit" }) + " CT"; }

  // ---------- Model arithmetic ----------
  function phi(z) { // Abramowitz & Stegun 26.2.17, absolute error under 7.5e-8
    var a = Math.abs(z), t = 1 / (1 + 0.2316419 * a);
    var tail = 0.3989422804014327 * Math.exp(-a * a / 2) * t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
    return z >= 0 ? 1 - tail : tail;
  }
  function winProb(c, pt, delta) {
    if (!pt) return phi((c.mu + delta) / c.sigma);
    if (pt[SHARE] < 0) return pt[HOME] > pt[AWAY] ? 1 : 0;
    var f = pt[SHARE], sd = Math.max(c.sigma * Math.sqrt(f), data.params.sigma_floor);
    return phi((f * (c.mu + delta) + pt[HOME] - pt[AWAY] + pt[BALL]) / sd);
  }
  function fee(p) { return Math.ceil(+(7 * p * (1 - p)).toFixed(9)) / 100; }
  function edge(p, bid, ask) {
    var best = null;
    [["BUY_HOME", p, ask], ["BUY_AWAY", 1 - p, 1 - bid]].forEach(function (o) {
      if (o[2] <= 0 || o[2] >= 1) return;
      var f = fee(o[2]), net = +(100 * (o[1] - o[2] - f)).toFixed(4);
      if (!best || net > best.net) best = { side: o[0], net: net, price: o[2], fee: 100 * f };
    });
    if (!best) return { side: "PASS", net: 0, pill: "No book — Pass", reason: "no_book" };
    if (best.net <= data.params.min_edge_cents) return { side: "PASS", net: best.net, price: best.price, fee: best.fee, pill: "Tight — Pass", reason: "tight" };
    return best;
  }
  // Same uncertainty gate as src/live_wp.py::Gate: it can only suppress a BUY, never invent one.
  function gateEdge(c, e) {
    if (!e || e.side === "PASS") return e;
    var why = null;
    if (c.qb_out && c.qb_out.length) why = ["qb_out", "Blindspot — QB out"];
    else if (c.disagreement > data.params.disagreement_limit) why = ["disagreement", "High uncertainty — rungs " + (100 * c.disagreement).toFixed(1) + " pts apart"];
    else if (!(c.backtest && c.backtest.market_edge) && e.net < data.params.unproven_hurdle_cents) why = ["model_gap", "Model gap — no BUY"];
    else if (c.qb_unknown) why = ["qb_unknown", "Blindspot — QB report unavailable"];
    if (!why) return e;
    return { side: "PASS", net: e.net, price: e.price, fee: e.fee, pill: why[1], reason: why[0] };
  }

  // ---------- Plain English ----------
  function in100(p) { return Math.round(100 * p) + " in 100"; }
  function golf(p, won) { return Math.pow(p - (won ? 1 : 0), 2).toFixed(3); }
  function periodWord(c, pt) { return pt[PER] > c.periods ? "overtime" : (c.periods === 2 ? "half " : "quarter ") + pt[PER]; }
  function plainEdge(c, e) {
    if (e.side === "PASS") {
      if (e.reason === "qb_unknown") return "Pregame quarterback availability is unknown";
      if (e.reason === "qb_out") return "The robot hasn't read the injury list — sit this one out";
      if (e.reason === "disagreement") return "The robot's helpers disagree too much — sit this one out";
      if (e.reason === "model_gap") return "Too small a gap to trust the robot — pass";
      if (e.reason === "no_book") return "No price to look at — pass";
      return "Too close to call — pass";
    }
    var team = e.side === "BUY_HOME" ? c.home_name : c.away_name, by = "~" + Math.round(e.net) + "¢ cheaper than our robot ";
    return c.state === "post" ? team + " looked " + by + "thought" : "Worth a look: " + team + " at " + cents(e.price) + " is " + by + "thinks";
  }
  function plainStory(c, last) {
    var robot = c.p_home.ensemble, hers = c.quote ? c.quote.p : null;
    if (c.state === "pre") {
      var gap = hers === null ? 0 : robot - hers;
      return "🤖 Our robot gives " + c.home_name + " " + in100(robot) + " to win. " + (hers === null ? "" : "👵 The really smart neighbor (everyone betting money) says " + in100(hers) + ". " +
        (Math.abs(gap) < 0.03 ? "They mostly agree." : "The robot likes " + (gap > 0 ? c.home_name : c.away_name) + " more than she does."));
    }
    if (c.state === "in") return "🤖 Right now our robot gives " + c.home_name + " " + in100(winProb(c, last, 0)) + " to win. Before the game it said " + in100(robot) + ".";
    var top = c.trace[c.top_plays[0]], won = c.score[0] > c.score[1];
    return (won ? c.home_name : c.away_name) + " won " + Math.max(c.score[0], c.score[1]) + "–" + Math.min(c.score[0], c.score[1]) + ". Before the game the robot gave " + c.home_name + " " + in100(robot) +
      (c.quote ? " and the neighbor said " + in100(c.quote.p) : "") + "." + (top ? " The biggest moment came in " + periodWord(c, top) + ": " + c.home_name + " went from " + in100(top[WP] - top[SWING]) + " to " + in100(top[WP]) + "." : "");
  }
  function versus(c) {
    return el("div", "ck-vs", null, [["🤖 Robot", c.p_home.ensemble, ""], ["👵 Neighbor", c.quote ? c.quote.p : null, "mkt"]].map(function (r) {
      if (r[1] === null) return null;
      var bar = el("i", r[2]); bar.style.width = 100 * r[1] + "%";
      return el("div", "ck-vsrow", null, [el("span", null, r[0]), el("span", "ck-vsbar", null, [bar]), el("b", null, in100(r[1]))]);
    }));
  }
  function plainDetails(c, d) {
    var say = function (t) { d.appendChild(el("p", "ck-say", t)); }, b = c.backtest;
    say("The robot mostly studies past scores. The neighbor also hears who's hurt tonight, so when they disagree a lot she may know something the robot doesn't.");
    if (c.qb_out && c.qb_out.length) say("A quarterback is ruled out, and the robot has not read that: " + c.qb_out.map(function (q) { return q.name + " (" + q.team + ", " + q.status.toLowerCase() + ")"; }).join("; ") + ".");
    if (c.injuries.length) say("Injury list the robot has not read: " + c.injuries.map(function (i) { return i.name + " (" + (i.team === c.home ? c.home_name : c.away_name) + ", " + i.status.toLowerCase() + ")"; }).join("; ") + ".");
    say("✉️ The robot's guess went into a sealed envelope at " + clockCT(c.frozen_at_utc) + ", before the game. No peeking and no changing it after.");
    if (c.state === "post" && c.quote) {
      var won = c.score[0] > c.score[1];
      say("⛳ Scored like golf, smaller is better: robot " + golf(c.p_home.ensemble, won) + ", neighbor " + golf(c.quote.p, won) + ". One game can be luck.");
    }
    if (b) say("On " + b.games.toLocaleString() + " old " + SPORT[c.sport] + " games the robot averaged " + b.brier.toFixed(3) + " and the neighbor " + b.market_brier.toFixed(3) + ". " + (b.bss < 0 ? "She is still better." : "The robot was better."));
  }

  // ---------- Card state ----------
  function st(c) {
    if (!ui[c.game_id]) ui[c.game_id] = { pick: null, delta: 0, open: false, cast: false, who: null };
    return ui[c.game_id];
  }
  function pickIndex(c) {
    var s = st(c);
    if (!c.trace.length) return -1;
    if (s.pick !== null && s.pick < c.trace.length) return s.pick;
    return c.state === "post" ? c.top_plays[0] : c.trace.length - 1; // a replay opens on its biggest swing
  }
  function isStale(c) {
    return c.quote && c.quote.kind === "live" && (Date.now() - new Date(c.quote.ts)) / 1000 > data.quote_ttl_sec;
  }
  /** The quote that may be compared with the model at the selected moment, or null. */
  function quoteAt(c, i) {
    if (c.state === "pre") return c.quote && !isStale(c) ? c.quote : null;
    var pt = c.trace[i];
    if (c.state === "in" && i === c.trace.length - 1) return c.quote && c.quote.kind === "live" && !isStale(c) ? c.quote : null;
    return pt && pt[BID] !== null && pt[SHARE] >= 0 ? { bid: pt[BID], ask: pt[ASK] } : null;
  }
  function sideText(c, e) { return signed(e.net, 1) + "¢ BUY " + (e.side === "BUY_HOME" ? c.home : c.away); }
  function gated(e) { return !!(e && e.side === "PASS" && e.reason && e.reason !== "tight" && e.reason !== "no_book"); }
  function setPill(n, c, e, note) {
    n.className = "ck-pill " + (!e ? "none" : e.side === "PASS" ? (gated(e) ? "gate" : "pass") : "buy");
    n.textContent = plain ? (e ? plainEdge(c, e) : "No fresh price — sit tight")
      : !e ? note : e.side === "PASS" ? (e.pill || "Tight — Pass") : sideText(c, e);
  }

  // ---------- Charts ----------
  function lineChart(c, width) {
    var W = width, H = 190, L = 34, R = 10, top = 10, bot = 20, tr = c.trace;
    var t0 = tr[0][T], t1 = Math.max(tr[tr.length - 1][T], t0 + 60);
    var x = function (t) { return L + (Math.min(Math.max(t, t0), t1) - t0) / (t1 - t0) * (W - L - R); };
    var y = function (p) { return top + (1 - p) * (H - top - bot); };
    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": c.home + " live win probability by play" });
    [0, 0.25, 0.5, 0.75, 1].forEach(function (p) {
      s.appendChild(svg("line", { x1: L, x2: W - R, y1: y(p), y2: y(p), class: p === 0.5 ? "ck-half" : "ck-grid" }));
      s.appendChild(svg("text", { x: L - 5, y: y(p) + 3.5, "text-anchor": "end" }, String(100 * p)));
    });
    var seen = 0;
    tr.forEach(function (r) {
      if (r[PER] === seen) return;
      seen = r[PER];
      if (seen > 1) s.appendChild(svg("line", { x1: x(r[T]), x2: x(r[T]), y1: top, y2: H - bot, class: "ck-grid" }));
      s.appendChild(svg("text", { x: x(r[T]) + 3, y: H - 6 }, seen > c.periods ? "OT" : c.period_label + seen));
    });
    var ks = c.kalshi_series.filter(function (k) { return k[0] >= t0 && k[0] <= t1; });
    if (ks.length > 1) {
      var up = ks.map(function (k) { return x(k[0]) + "," + y(k[2]); }), lo = ks.map(function (k) { return x(k[0]) + "," + y(k[1]); }).reverse();
      s.appendChild(svg("polygon", { points: up.concat(lo).join(" "), class: "ck-band" }));
      s.appendChild(svg("polyline", { points: ks.map(function (k) { return x(k[0]) + "," + y((k[1] + k[2]) / 2); }).join(" "), class: "ck-line ck-kalshi" }));
    } else if (c.quote) {
      s.appendChild(svg("line", { x1: L, x2: W - R, y1: y(c.quote.p), y2: y(c.quote.p), class: "ck-line ck-kalshi ck-frozen" }));
    }
    var es = tr.filter(function (r) { return r[ESPN] !== null; });
    if (es.length > 1) s.appendChild(svg("polyline", { points: es.map(function (r) { return x(r[T]) + "," + y(r[ESPN]); }).join(" "), class: "ck-line ck-espn" }));
    s.appendChild(svg("polyline", { points: tr.map(function (r) { return x(r[T]) + "," + y(r[WP]); }).join(" "), class: "ck-line ck-model" }));
    c.top_plays.forEach(function (i) { s.appendChild(svg("circle", { cx: x(tr[i][T]), cy: y(tr[i][WP]), r: 4, class: "ck-swing" })); });
    var cur = svg("line", { y1: top, y2: H - bot, class: "ck-cursor" }), dot = svg("circle", { r: 5, class: "ck-dot" });
    s.appendChild(cur); s.appendChild(dot);
    s.ckMove = function (i) {
      cur.setAttribute("x1", x(tr[i][T])); cur.setAttribute("x2", x(tr[i][T]));
      dot.setAttribute("cx", x(tr[i][T])); dot.setAttribute("cy", y(tr[i][WP]));
    };
    s.ckFind = function (clientX) {
      var box = s.getBoundingClientRect(), px = (clientX - box.left) * W / box.width, best = 0, d = Infinity;
      tr.forEach(function (r, i) { var e = Math.abs(x(r[T]) - px); if (e < d) { d = e; best = i; } });
      return best;
    };
    return s;
  }

  /** Before kickoff there is no trace, so show where each rung sits against the market. */
  function rungChart(c, width) {
    var W = width, rowH = 21, top = 6, L = 76, R = 46, H = top + RUNGS.length * rowH + 20;
    var ps = RUNGS.map(function (r) { return c.p_home[r[0]]; }).concat(c.quote ? [c.quote.bid, c.quote.ask] : []);
    var lo = Math.max(0, Math.floor((Math.min.apply(null, ps) - 0.03) * 20) / 20), hi = Math.min(1, Math.ceil((Math.max.apply(null, ps) + 0.03) * 20) / 20);
    var x = function (p) { return L + (p - lo) / (hi - lo) * (W - L - R); }, base = top + RUNGS.length * rowH;
    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Pre-game P(" + c.home + ") by model rung against Kalshi" });
    var step = hi - lo > 0.3 ? 0.1 : 0.05;
    for (var p = Math.ceil(lo / step - 1e-9) * step; p <= hi + 1e-9; p += step) {
      s.appendChild(svg("line", { x1: x(p), x2: x(p), y1: top, y2: base, class: "ck-grid" }));
      s.appendChild(svg("text", { x: x(p), y: H - 5, "text-anchor": "middle" }, pct(p, 0)));
    }
    if (c.quote) s.appendChild(svg("rect", { x: x(c.quote.bid), width: Math.max(3, x(c.quote.ask) - x(c.quote.bid)), y: top, height: base - top, class: "ck-quote" }));
    RUNGS.forEach(function (r, k) {
      var cy = top + (k + 0.5) * rowH, v = c.p_home[r[0]], ens = r[0] === "ensemble";
      s.appendChild(svg("text", { x: 0, y: cy + 4, class: ens ? "ck-strong" : "" }, r[1]));
      if (c.quote) s.appendChild(svg("line", { x1: x(c.quote.p), x2: x(v), y1: cy, y2: cy, style: "stroke:var(" + r[2] + ")", class: "ck-stem" }));
      s.appendChild(svg("circle", { cx: x(v), cy: cy, r: ens ? 6 : 4.5, style: "fill:var(" + r[2] + ")" }));
      s.appendChild(svg("text", { x: W, y: cy + 4, "text-anchor": "end", class: ens ? "ck-strong" : "" }, pct(v)));
    });
    return s;
  }

  function key(cls, text) { return el("span", "ck-key " + cls, text); }

  // ---------- Card ----------
  function card(c, width) {
    var s = st(c), box = el("article", "ck-card" + (c.state === "in" ? " live" : "") + (plain ? " plain" : ""));
    box.id = "ck-" + c.game_id;
    var when = c.state === "pre" ? ct(c.start_utc, { weekday: "short" }) + " " + clockCT(c.start_utc)
      : c.state === "post" ? "FINAL · replay" : "LIVE · " + clockCT(data.generated_at_utc);
    box.appendChild(el("div", "ck-meta", null, [
      el("span", "ck-badge", SPORT[c.sport] + " " + c.model_version), el("span", "ck-when" + (c.state === "in" ? " on" : ""), when)]));

    var last = c.trace[c.trace.length - 1];
    var teams = el("div", "ck-teams", null, [["away", 1], ["home", 0]].map(function (t) {
      return el("div", "ck-team", null, [el("span", "ck-abbr", c[t[0]]), el("span", "ck-name", c[t[0] + "_name"]),
        el("span", "ck-score", c.score ? String(c.score[t[1]]) : "")]);
    }));
    box.appendChild(teams);
    if (c.state === "in" && last) box.appendChild(el("div", "ck-clock", (last[PER] > c.periods ? "OT" : c.period_label + last[PER]) + " " + last[CLOCK]));

    var pill = el("span"), pillNote = el("span", "ck-pill-note");
    box.appendChild(el("div", "ck-pillrow", null, [pill, pillNote]));
    var body = el("div"), cast = data.broadcast[c.game_id];
    if (cast) box.appendChild(castSwitch(c, s, cast, body));
    box.appendChild(body);

    var chart = null;
    var frame = el("div", "ck-chart");
    if (c.trace.length) {
      body.appendChild(el("div", "ck-keys", null, [key("model", plain ? "🤖 " + c.home + "'s chance" : c.home + " live model"),
        c.kalshi_series.length > 1 ? key("kalshi", plain ? "👵 neighbor" : "Kalshi bid–ask") : c.quote ? key("frozen", plain ? "👵 neighbor before the game" : "Kalshi pre-game " + cents(c.quote.p)) : null,
        c.trace.some(function (r) { return r[ESPN] !== null; }) ? key("espn", plain ? "ESPN's guess" : "ESPN") : null, key("swing", plain ? "big moments" : "top swings")]));
      chart = lineChart(c, width);
    } else if (plain) {
      body.appendChild(el("div", "ck-keys", null, [el("span", null, "How often should " + c.home_name + " win?")]));
      frame.appendChild(versus(c));
    } else {
      body.appendChild(el("div", "ck-keys", null, [el("span", null, "P(" + c.home + " wins) by sub-model"), c.quote ? key("quote", "Kalshi " + cents(c.quote.bid) + "–" + cents(c.quote.ask)) : null]));
      frame.appendChild(rungChart(c, width));
    }
    if (chart) frame.appendChild(chart);
    body.appendChild(frame);

    var scrub = null, play = null;
    if (chart) {
      scrub = el("input", "ck-range");
      scrub.type = "range"; scrub.min = 0; scrub.max = c.trace.length - 1; scrub.step = 1;
      scrub.setAttribute("aria-label", "Scrub through the plays");
      scrub.addEventListener("input", function () { s.pick = +scrub.value; update(); });
      var grab = function (e) { if (e.type === "pointerdown" || e.buttons || e.pointerType === "mouse") { s.pick = chart.ckFind(e.clientX); update(); } };
      chart.addEventListener("pointerdown", grab); chart.addEventListener("pointermove", grab);
      play = el("p", "ck-play");
      body.appendChild(scrub); body.appendChild(play);
    }
    body.appendChild(el("p", "ck-callout", plain ? plainStory(c, last) : c.callout));

    // What-if
    var fair = el("span", "ck-fair"), shift = el("span", "ck-shift"), wpill = el("span"), math = el("p", "ck-math"), slider = el("input", "ck-range");
    slider.type = "range"; slider.min = -7; slider.max = 7; slider.step = 0.5; slider.value = s.delta;
    slider.setAttribute("aria-label", "What-if: points added to " + c.home);
    slider.addEventListener("input", function () { s.delta = +slider.value; update(); });
    var reset = el("button", "ck-reset", "Reset");
    reset.type = "button";
    reset.addEventListener("click", function () { s.delta = 0; slider.value = 0; update(); });
    body.appendChild(el("div", "ck-whatif", null, [
      el("div", "ck-row", null, [el("span", "ck-h", "What if"), shift, reset]), slider,
      el("div", "ck-row", null, [fair, wpill]), math]));

    body.appendChild(details(c, s));

    function update() {
      var i = pickIndex(c), pt = i < 0 ? null : c.trace[i], over = pt && pt[SHARE] < 0;
      var base = winProb(c, pt, 0), p = winProb(c, pt, s.delta), q = quoteAt(c, i);
      if (chart) {
        chart.ckMove(i); scrub.value = i;
        play.textContent = "";
        play.appendChild(el("b", null, (pt[PER] > c.periods ? "OT" : c.period_label + pt[PER]) + " " + pt[CLOCK] + "  " + c.away + " " + pt[AWAY] + "–" + pt[HOME] + " " + c.home));
        play.appendChild(document.createTextNode(plain ? "  Robot: " + in100(pt[WP]) + " for " + c.home + (pt[BID] !== null ? ", neighbor: " + in100((pt[BID] + pt[ASK]) / 2) : "") + ". " + pt[TEXT]
          : "  " + c.home + " " + pct(pt[WP]) + " (" + signed(100 * pt[SWING], 1) + " pp)" + (pt[BID] !== null ? " · Kalshi " + cents(pt[BID]) + "–" + cents(pt[ASK]) : "") + ". " + pt[TEXT]));
      }
      slider.disabled = !!over;
      if (plain) shift.textContent = s.delta ? (s.delta < 0 ? "we take " : "we give ") + Math.abs(s.delta) + " points " + (s.delta < 0 ? "from " : "to ") + c.home_name + "?" : "a star gets hurt? Slide to see";
      else shift.textContent = s.delta ? c.home + " " + signed(s.delta, 1) + " pts over a full game" : "a star sits? Shift " + c.home + " by ±7 pts";
      reset.hidden = !s.delta;
      math.textContent = "";
      if (plain) fair.textContent = over ? "The game was over by this play" : s.delta ? "Robot changes from " + in100(base) + " to " + in100(p) : "Robot says " + in100(base) + (pt && c.state === "post" ? " at this play" : "");
      else fair.textContent = over ? "Game over at this play" : "Fair P(" + c.home + ") " + pct(base) + (s.delta ? " → " + pct(p) : "");
      if (!plain && !over) {
        var f = pt ? pt[SHARE] : 1, diff = pt ? pt[HOME] - pt[AWAY] : 0, ball = pt ? pt[BALL] : 0, sd = Math.max(c.sigma * Math.sqrt(f), data.params.sigma_floor), mu = f * (c.mu + s.delta) + diff + ball;
        math.textContent = "μ_rem = " + f.toFixed(2) + "·(" + signed(c.mu + s.delta, 1) + ")" + (diff ? " " + signed(diff, 0) + " score" : "") + (ball ? " " + signed(ball, 1) + " ball" : "") + " = " + signed(mu, 2) + " · σ_rem = " + sd.toFixed(2) + " · Φ(" + signed(mu / sd, 2) + ") = " + pct(p);
      }
      if (q && !over && !plain) setPill(wpill, c, gateEdge(c, edge(p, q.bid, q.ask))); else { wpill.className = ""; wpill.textContent = ""; }

      if (c.state === "post") {
        setPill(pill, c, c.pregame_edge, "No Kalshi quote");
        var won = c.score[0] > c.score[1] ? "BUY_HOME" : "BUY_AWAY";
        var hit = c.pregame_edge && c.pregame_edge.side !== "PASS" ? c.pregame_edge.side === won : null;
        pillNote.textContent = plain ? "before the game" + (hit === null ? (gated(c.pregame_edge) ? " · no signal" : "") : hit ? " · that side won" : " · that side lost")
          : (gated(c.pregame_edge) ? "pre-game gate · no signal" : "pre-game signal") + (hit === null ? "" : hit ? " · side won" : " · side lost");
      } else {
        var now = c.state === "pre" ? null : last, live = c.state === "pre" ? q : quoteAt(c, c.trace.length - 1);
        setPill(pill, c, live ? gateEdge(c, edge(winProb(c, now, s.delta), live.bid, live.ask)) : null, "No fresh Kalshi quote");
        var fresh = c.quote && c.quote.kind === "live", e = live ? gateEdge(c, edge(winProb(c, now, s.delta), live.bid, live.ask)) : null;
        if (plain) {
          pillNote.textContent = !live ? "We can't see her latest price, so we don't guess." : (gated(e) ? e.pill : e.side === "PASS" ? "After the fee there's nothing left over." : "Pay " + cents(e.price) + " plus a " + cents(fee(e.price)) + " fee, get $1 if they win.") + (fresh ? "" : " Price from " + clockCT(c.quote.ts) + ".");
          return;
        }
        pillNote.textContent = (s.delta ? "what-if · " : "") + (live ? cents(live.bid) + "–" + cents(live.ask) + (fresh ? " live " : " at freeze, ") + clockCT(c.quote.ts) : "edge withheld");
      }
    }
    update();
    return box;
  }

  /** Swaps the card's body between the win-probability view and the broadcast card. */
  function castSwitch(c, s, cast, body) {
    var tabs = el("div", "ck-swap"), stage = el("div");
    tabs.setAttribute("role", "group"); tabs.setAttribute("aria-label", "Card view");
    [["Win probability", false], ["Broadcast Card", true]].forEach(function (t) {
      var b = el("button", null, plain && !t[1] ? "Who will win" : t[0]);
      b.type = "button";
      b.addEventListener("click", function () { s.cast = t[1]; set(); });
      tabs.appendChild(b);
    });
    function set() {
      body.hidden = s.cast; stage.hidden = !s.cast;
      Array.prototype.forEach.call(tabs.children, function (b, i) { b.setAttribute("aria-pressed", String(s.cast === !!i)); });
      if (s.cast && !stage.firstChild) stage.appendChild(window.BroadcastCards.render(cast, { plain: plain, state: c.state, who: s.who, onPick: function (id) { s.who = id; } }));
    }
    set();
    return el("div", null, null, [tabs, stage]);
  }

  function details(c, s) {
    var d = el("details", "ck-details"), max = 0;
    d.open = s.open;
    d.addEventListener("toggle", function () { s.open = d.open; });
    if (plain) { d.appendChild(el("summary", null, "Why don't they agree?")); plainDetails(c, d); return d; }
    d.appendChild(el("summary", null, "Why the model says " + pct(c.p_home.ensemble), [el("span", null, "sub-models " + (100 * c.disagreement).toFixed(1) + " pts apart")]));
    var rows = c.waterfall.concat([{ id: "ensemble", label: "Ensemble", pts: c.mu }]), run = 0;
    var ends = rows.map(function (w) { var a = w.id === "ensemble" ? 0 : run; run = w.id === "ensemble" ? w.pts : run + w.pts; max = Math.max(max, Math.abs(a), Math.abs(run)); return [a, run]; });
    max = max || 1;
    var grid = el("div", "ck-fall");
    grid.appendChild(el("div", "ck-fallhead", null, [el("span", null, "Rung"), el("span", null, c.away + " ← margin → " + c.home), el("span", null, "Pts"), el("span", null, "P(" + c.home + ")")]));
    rows.forEach(function (w, i) {
      var a = Math.min(ends[i][0], ends[i][1]), b = Math.max(ends[i][0], ends[i][1]), bar = el("i", w.id === "ensemble" ? "total" : w.pts >= 0 ? "up" : "down");
      bar.style.left = (50 + 48 * a / max) + "%"; bar.style.width = Math.max(0.6, 48 * (b - a) / max) + "%";
      grid.appendChild(el("div", "ck-fallrow" + (w.id === "ensemble" ? " sum" : ""), null, [el("span", null, w.label), el("span", "ck-bar", null, [bar]),
        el("span", "num", signed(w.pts, 1)), el("span", "num", c.p_home[w.id] !== undefined ? pct(c.p_home[w.id]) : "")]));
    });
    d.appendChild(grid);
    d.appendChild(el("p", "ck-small", "Each rung's pull on the expected margin, weighted by its share of the blend. This is the blend's arithmetic, not a cause of winning."));
    if (c.injuries.length) {
      d.appendChild(el("p", "ck-small", null, [el("b", null, "ESPN injury list, not in the model: "), document.createTextNode(c.injuries.map(function (i) { return i.name + " (" + i.team + ", " + i.status + ")"; }).join("; "))]));
    }
    if (c.qb_out && c.qb_out.length) {
      d.appendChild(el("p", "ck-small", null, [el("b", null, "QB ruled out (blindspot, not in the model): "), document.createTextNode(c.qb_out.map(function (q) { return q.name + " (" + q.team + ", " + q.status + ")"; }).join("; "))]));
    }
    if (c.disagreement > data.params.disagreement_limit) {
      d.appendChild(el("p", "ck-small", "No BUY pill: the sub-models disagree by " + (100 * c.disagreement).toFixed(1) + " pts (limit " + (100 * data.params.disagreement_limit).toFixed(0) + ")."));
    }
    if (c.sigma > c.sigma_base) {
      d.appendChild(el("p", "ck-small", "Live σ widened from " + c.sigma_base.toFixed(1) + " to " + c.sigma.toFixed(1) + " points for the rung spread."));
    }
    if (c.backtest && !c.backtest.market_edge) {
      d.appendChild(el("p", "ck-small", "The model has not beaten the market out of sample (market-orthogonal β not above zero), so a small edge is labelled Model gap, not BUY."));
    }
    if (c.grade) d.appendChild(el("p", "ck-small", "Live Brier over " + c.grade.plays + " plays: model " + c.grade.live_brier.toFixed(3) + ", ESPN " + c.grade.espn_brier.toFixed(3) + ". One game is one data point."));
    if (c.state === "post" && c.quote) d.appendChild(el("p", "ck-small", "Pre-game Brier: model " + golf(c.p_home.ensemble, c.score[0] > c.score[1]) + ", Kalshi " + golf(c.quote.p, c.score[0] > c.score[1]) + "."));
    if (c.backtest) d.appendChild(el("p", "ck-small", SPORT[c.sport] + " " + c.model_version + " backtest, " + c.backtest.games.toLocaleString() + " priced games: Brier " + c.backtest.brier.toFixed(4) + ", market " + c.backtest.market_brier.toFixed(4) + ", BSS " + signed(100 * c.backtest.bss, 2) + "%."));
    d.appendChild(el("p", "ck-small mono", c.tag + " · sha256 " + c.sha256.slice(0, 12) + " · frozen " + clockCT(c.frozen_at_utc)));
    return d;
  }

  function lakeStrip() {
    var L = data.lake, n = $("ck-lake");
    n.textContent = "";
    if (plain) {
      n.appendChild(el("p", "ck-small", "🧸 The toy box: we keep all " + L.rows.live_pbp_wp_trace_v2.toLocaleString() + " plays and " + L.rows.raw_market_ticks.toLocaleString() + " prices we saw, each marked with when we saw it. We can rewind to any moment and check what the robot knew."));
      return;
    }
    n.appendChild(el("div", "ck-lakefacts", null, [
      ["Engine", "DuckDB " + L.duckdb], ["Lake", "DuckLake format " + L.ducklake_format], ["Catalog", "SQLite + Parquet"], ["Snapshots", String(L.snapshots)],
      ["Play rows", L.rows.live_pbp_wp_trace_v2.toLocaleString()], ["Market ticks", L.rows.raw_market_ticks.toLocaleString()],
      ["Kalshi feed", { ok: "live", ip_blocked: "blocked on this network", not_polled: "not polled" }[data.kalshi_status] || data.kalshi_status]
    ].map(function (f) { return el("div", null, null, [el("span", null, f[0]), el("b", null, f[1])]); })));
    if (L.time_travel) {
      n.appendChild(el("pre", null, L.time_travel.sql));
      n.appendChild(el("p", "ck-small", "Time travel, run at export: " + L.time_travel.rows_then + " rows then, " + L.time_travel.rows_now + " now."));
    }
  }

  var centralDay = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Chicago", year: "numeric", month: "2-digit", day: "2-digit" });
  var easternDay = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" });
  var leagues = { NFL: "football/nfl", NBA: "basketball/nba", CFP: "football/college-football", NCAAM: "basketball/mens-college-basketball" };
  var slate = null, boardRequest = 0;

  function scoreboardUrl(g) {
    var date = easternDay.format(new Date(g.start_utc)).replace(/-/g, "");
    var group = g.sport === "CFP" ? "&groups=80" : g.sport === "NCAAM" ? "&groups=50" : "";
    return "https://site.api.espn.com/apis/site/v2/sports/" + leagues[g.sport] + "/scoreboard?dates=" + date + "&limit=300" + group;
  }

  function forecastLabel(g) {
    if ((g.receipt && g.receipt.provenance_ok) || (data && data.cards.some(function (c) { return c.game_id === g.game_id; }))) return "Tagged forecast";
    if (!g.modelled) return "Outside model coverage";
    return "No tagged forecast";
  }

  function gameStatus(g, event) {
    var comp = event && event.competitions && event.competitions[0];
    var kind = event && event.status && event.status.type;
    if (comp && kind) {
      var sides = comp.competitors || [], away = sides.find(function (s) { return s.homeAway === "away"; });
      var home = sides.find(function (s) { return s.homeAway === "home"; });
      if ((kind.state === "in" || kind.completed) && away && home && away.score != null && home.score != null) {
        return g.away + " " + away.score + " · " + g.home + " " + home.score + " · " + kind.shortDetail;
      }
      if (kind.name === "STATUS_SCHEDULED") return "Scheduled";
      return kind.shortDetail || kind.description || "Score unavailable";
    }
    if (g.result) return g.away + " " + g.result.away_score + " · " + g.home + " " + g.result.home_score + " · Final";
    return "Live status unavailable";
  }

  function refreshSlate() {
    if (!slate) return;
    var request = ++boardRequest, now = new Date(), today = centralDay.format(now), list = $("ck-slate");
    var games = slate.filter(function (g) { return centralDay.format(new Date(g.start_utc)) === today; })
      .sort(function (a, b) { return a.start_utc.localeCompare(b.start_utc); });
    $("ck-slate-title").textContent = "Today's games · " + ct(now, { month: "short", day: "numeric" }) + " CT";
    if (!games.length) { list.textContent = "No games on today's Gauntlet schedule."; return; }
    var urls = new Map();
    var rows = games.map(function (g) {
      var url = scoreboardUrl(g), status = el("span", "ck-game-status", "Checking ESPN…");
      if (!urls.has(url)) urls.set(url, []);
      urls.get(url).push({ game: g, node: status });
      return el("div", "ck-schedule-row", null, [el("span", "ck-badge", g.sport), el("strong", null, g.away + " @ " + g.home),
        el("time", "ck-when", clockCT(g.start_utc)), status, el("span", "ck-when", forecastLabel(g))]);
    });
    list.replaceChildren.apply(list, rows);
    urls.forEach(function (entries, url) {
      get(url, { cache: "no-cache", signal: AbortSignal.timeout(12000) })
        .then(function (board) { return board.events || []; }).catch(function () { return []; })
        .then(function (events) {
          if (request !== boardRequest) return;
          var byId = new Map(events.map(function (e) { return [String(e.id), e]; }));
          entries.forEach(function (entry) {
            entry.node.textContent = gameStatus(entry.game, byId.get(String(entry.game.espn_event_id)));
          });
        });
    });
  }

  window.addEventListener("gauntlet-slate", function (e) {
    slate = e.detail;
    if (slate) refreshSlate(); else $("ck-slate").textContent = "Schedule unavailable.";
  });

  function render() {
    var grid = $("ck-grid"), order = { "in": 0, pre: 1, post: 2 };
    var scroll = window.scrollY, width = Math.max(280, Math.min(620, (grid.clientWidth || window.innerWidth - 20) / (window.innerWidth >= 900 ? 2 : 1) - 30));
    grid.textContent = "";
    var today = centralDay.format(new Date());
    var sorted = data.cards.slice().sort(function (a, b) { return order[a.state] - order[b.state] || a.start_utc.localeCompare(b.start_utc); });
    [true, false].forEach(function (current) {
      var group = sorted.filter(function (c) { return (centralDay.format(new Date(c.start_utc)) === today) === current; });
      if (!group.length) return;
      grid.appendChild(el("h2", "ck-group-title", current ? "Today's forecast cards" : "Other dates · forecast snapshots"));
      group.forEach(function (c) { grid.appendChild(card(c, Math.round(width))); });
    });
    var led = data.ledger;
    $("ck-status").textContent = "Forecast cards updated " + ct(data.generated_at_utc, { month: "short", day: "numeric" }) + ", " + clockCT(data.generated_at_utc);
    $("ck-lead").textContent = plain ? "A game of guessing who wins: our robot against a really smart neighbor. On old games she still beats the robot in all four sports." : "Research signals, not proven edges: in backtest the closing market has beaten every model here.";
    Array.prototype.forEach.call($("ck-mode").children, function (b) { b.setAttribute("aria-pressed", String((b.getAttribute("data-mode") === "plain") === plain)); });
    if (plain) $("ck-caveat").textContent = "The live guesses are new and haven't been tested on old games yet. TV scores can also reach her before us, so a bargain right after a score may be old news." + (led.settled ? " Replaying this rule on " + led.settled + " settled games flags " + led.signals + " prices and " + led.wins + " paid off, for " + signed(led.net_cents, 0) + "¢ in total on paper. That's like flipping a coin a few times." : "");
    else $("ck-caveat").textContent = data.caveat + (led.settled ? " Current rule replay on " + led.settled + " settled freezes: " + led.signals + " pre-game signals, " + led.wins + " won, " + signed(led.net_cents, 0) + "¢ in total at one contract each, on paper." : "");
    lakeStrip();
    window.scrollTo(0, scroll);
  }

  // ---------- Data ----------
  function get(url, opts) { return fetch(url, opts).then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }); }
  /** On GitHub Pages, today's cards also come from the collector's data branch, which updates without a site deploy. */
  function remote(base) {
    var host = location.hostname.match(/^([\w-]+)\.github\.io$/), repo = location.pathname.split("/")[1];
    if (!host || !repo) return Promise.resolve(base);
    var path = host[1] + "/" + repo;
    return get("https://api.github.com/repos/" + path + "/contents/live.json?ref=" + base.live_branch, { headers: { Accept: "application/vnd.github.raw+json" } })
      .catch(function () { return get("https://raw.githubusercontent.com/" + path + "/" + base.live_branch + "/live.json", { cache: "no-cache" }); })
      .then(function (d) {
        if (d.schema !== base.schema || d.generated_at_utc <= base.generated_at_utc) return base;
        var ids = d.cards.map(function (c) { return c.game_id; });
        d.cards = d.cards.concat(base.cards.filter(function (c) { return ids.indexOf(c.game_id) < 0; }));
        return d;
      })
      .catch(function () { return base; });
  }
  function load() {
    // Only a local preview has this file. When it is missing, ask once and leave the cards out.
    var cards = noCast ? {} : get("data/broadcast_cards.json", { cache: "no-cache" }).then(function (b) { return b.games; }).catch(function () { noCast = true; return {}; });
    return Promise.all([get("data/live.json", { cache: "no-cache" }).then(remote), cards]).then(function (r) {
      var d = r[0], had = JSON.stringify(data && data.broadcast);
      if (d.schema !== "holiday-gauntlet/live/v2") throw new Error("Awaiting updated Cockpit data");
      d.broadcast = r[1];
      if (data && data.generated_at_utc === d.generated_at_utc && had === JSON.stringify(d.broadcast)) return;
      data = d;
      render();
    }).catch(function (e) { if (!data) $("ck-status").textContent = "Could not load data/live.json (" + e.message + ")"; });
  }

  // ---------- Views ----------
  try { plain = localStorage.getItem("hg-explain") === "plain"; } catch (e) {}
  Array.prototype.forEach.call($("ck-mode").children, function (b) {
    b.addEventListener("click", function () {
      plain = b.getAttribute("data-mode") === "plain";
      try { localStorage.setItem("hg-explain", plain ? "plain" : "quant"); } catch (e) {}
      if (data) render();
    });
  });
  function show(view) {
    document.body.setAttribute("data-view", view);
    $("view-cockpit").hidden = view !== "cockpit";
    $("view-console").hidden = view !== "console";
    Array.prototype.forEach.call(document.querySelectorAll("#view-switcher button"), function (b) { b.setAttribute("aria-selected", String(b.getAttribute("data-view") === view)); });
    window.dispatchEvent(new Event("resize")); // console charts size themselves from a visible container
  }
  Array.prototype.forEach.call(document.querySelectorAll("#view-switcher button"), function (b) {
    b.addEventListener("click", function () { show(b.getAttribute("data-view")); window.scrollTo(0, 0); try { history.replaceState(null, "", "#view=" + b.getAttribute("data-view")); } catch (e) {} });
  });
  show(/view=console|sport=|game=/.test(location.hash) ? "console" : "cockpit");

  var timer, lastW = window.innerWidth;
  window.addEventListener("resize", function () {
    if (window.innerWidth === lastW || !data) return; // iOS fires resize when its toolbar collapses
    lastW = window.innerWidth;
    clearTimeout(timer); timer = setTimeout(render, 150);
  });
  function refresh() {
    if (document.hidden) return;
    refreshSlate();
    load();
  }
  setInterval(refresh, POLL_MS);
  document.addEventListener("visibilitychange", refresh);
  window.__CK__ = { winProb: winProb, edge: edge, data: function () { return data; } };
  if (window.__HG__ && window.__HG__.state.data) { slate = window.__HG__.state.data.slate; refreshSlate(); }
  load();
})();
