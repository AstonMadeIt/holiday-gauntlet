/* Broadcast cards for the Live Cockpit. Draws data/broadcast_cards.json (schema holiday-gauntlet/broadcast/v1) with inline
 * SVG and no dependencies, images or web fonts. NFL passes are shown only as zone totals: the source has no locations. */
(function () {
  "use strict";

  var SVGNS = "http://www.w3.org/2000/svg", W = 360;
  var SIDES = ["left", "middle", "right"], DEPTHS = ["behind_los", "short", "intermediate", "deep"];
  var RANGE = { behind_los: "≤0", short: "1–9", intermediate: "10–19", deep: "20+" };
  var SMALL = 10; // attempts under which a zone is marked as a small sample

  function el(tag, cls, text, kids) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    (kids || []).forEach(function (k) { if (k) n.appendChild(k); });
    return n;
  }
  function svg(parent, tag, attrs, text) {
    var n = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    if (text !== undefined) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }
  function signed(x, d) { return (x > 0 ? "+" : x < 0 ? "−" : "") + Math.abs(x).toFixed(d); }
  function pct(x) { return x === null || x === undefined ? "–" : (100 * x).toFixed(1) + "%"; }

  /** A floor seen from behind the near edge. u runs left to right and v runs near to far, both 0 to 1. */
  function floor(width, height, bottom, k) {
    return function (u, v) {
      var s = 1 / (1 + k * v);
      return [W / 2 + (u - 0.5) * width * s, bottom - height * v * (1 + k) * s];
    };
  }
  function points(list) { return list.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" "); }

  // ---------- NFL ----------
  function tone(z) { return z.mean_epa === null ? "none" : z.mean_epa < 0 ? "bad" : z.mean_epa > 0.1 ? "good" : "mid"; }
  function field(sub) {
    var P = floor(312, 292, 316, 0.35);
    var s = svg(null, "svg", { viewBox: "0 0 " + W + " 324", role: "img", "aria-label": sub.name + " completion rate and EPA per attempt in twelve passing zones" });
    svg(s, "polygon", { points: points([P(-0.03, 0), P(1.03, 0), P(1.03, 1), P(-0.03, 1)]), class: "bc-turf" });
    SIDES.forEach(function (side, i) { svg(s, "text", { x: P((i + 0.5) / 3, 1)[0], y: 14, "text-anchor": "middle", class: "bc-axis" }, side.toUpperCase()); });
    DEPTHS.forEach(function (depth, r) {
      SIDES.forEach(function (side, i) {
        var z = sub.zones[side + "|" + depth], a = i / 3 + 0.006, b = (i + 1) / 3 - 0.006, lo = r / 4 + 0.006, hi = (r + 1) / 4 - 0.006;
        var g = svg(s, "g", { class: "bc-zone " + tone(z) + (z.attempts < SMALL ? " small" : "") });
        var shape = svg(g, "polygon", { points: points([P(a, lo), P(b, lo), P(b, hi), P(a, hi)]) });
        if (z.mean_epa !== null) shape.style.fillOpacity = (0.16 + 0.4 * Math.min(1, Math.abs(z.mean_epa) / 0.6)).toFixed(2);
        svg(g, "title", {}, side + ", " + RANGE[depth] + " air yards: " + z.completions + " of " + z.attempts + ", " + z.tds + " TD, " + z.ints + " INT");
        var x = P((i + 0.5) / 3, (lo + hi) / 2)[0], y = (P(0, lo)[1] + P(0, hi)[1]) / 2;
        if (!z.attempts) { svg(g, "text", { x: x, y: y + 4, "text-anchor": "middle", class: "bc-sub" }, "n = 0"); return; }
        svg(g, "text", { x: x, y: y - 6, "text-anchor": "middle", class: "bc-big" }, Math.round(100 * z.comp_pct) + "%");
        svg(g, "text", { x: x, y: y + 8, "text-anchor": "middle", class: "bc-sub" }, "(" + z.completions + "/" + z.attempts + ")");
        svg(g, "text", { x: x, y: y + 22, "text-anchor": "middle", class: "bc-epa" }, "EPA " + signed(z.mean_epa, 2));
      });
      var mid = P(1.03, (r + 0.5) / 4);
      svg(s, "text", { x: mid[0] + 4, y: mid[1] + 3, class: "bc-axis" }, RANGE[depth]);
    });
    [[0.25, "LOS"], [0.5, "+10"], [0.75, "+20"]].forEach(function (l) {
      var a = P(-0.03, l[0]), b = P(1.03, l[0]);
      svg(s, "line", { x1: a[0], y1: a[1], x2: b[0], y2: b[1], class: l[1] === "LOS" ? "bc-los" : "bc-yard" });
      svg(s, "text", { x: a[0] - 4, y: a[1] + 3.5, "text-anchor": "end", class: l[1] === "LOS" ? "bc-axis los" : "bc-axis" }, l[1]);
    });
    for (var h = 1; h < 20; h++) { // hash marks along both edges
      [[-0.03, 0], [1, 0.03]].forEach(function (e) { var a = P(e[0], h / 20), b = P(e[0] + 0.03, h / 20); svg(s, "line", { x1: a[0], y1: a[1], x2: b[0], y2: b[1], class: "bc-hash" }); });
    }
    return s;
  }

  // ---------- NBA ----------
  function court(game, sub) {
    var P0 = floor(344, 288, 312, 0.22), P = function (x, y) { return P0(x / 50, y / 47); }, RIM = 5.25;
    var s = svg(null, "svg", { viewBox: "0 0 " + W + " 322", role: "img", "aria-label": sub.name + " shot chart, " + sub.tracked.made + " made of " + sub.tracked.shots });
    var line = function (list, cls) { svg(s, "polyline", { points: points(list), class: cls || "bc-line" }); };
    var arc = function (cx, cy, r, from, to) {
      var out = [];
      for (var i = 0; i <= 40; i++) { var t = (from + (to - from) * i / 40) * Math.PI / 180; out.push(P(cx + r * Math.cos(t), cy + r * Math.sin(t))); }
      return out;
    };
    svg(s, "polygon", { points: points([P(0, 0), P(50, 0), P(50, 47), P(0, 47)]), class: "bc-wood" });
    for (var b = 2.5; b < 50; b += 2.5) line([P(b, 0), P(b, 47)], "bc-plank");
    svg(s, "polygon", { points: points([P(17, 0), P(33, 0), P(33, 19), P(17, 19)]), class: "bc-paint" });
    line([P(0, 0), P(50, 0), P(50, 47), P(0, 47), P(0, 0)]);
    line(arc(25, 19, 6, 0, 360)); line(arc(25, 47, 6, 180, 360)); line(arc(25, RIM, 4, 0, 180));
    var turn = Math.acos(22 / 23.75) * 180 / Math.PI, three = [P(47, 0)].concat(arc(25, RIM, 23.75, turn, 180 - turn), [P(3, 0)]);
    line(three, "bc-three glow"); line(three, "bc-three");
    line([P(22, 4), P(28, 4)], "bc-board"); line(arc(25, RIM, 0.75, 0, 360), "bc-rim");
    game.shots.filter(function (h) { return h[4] === sub.id || h[5] === sub.id; }).sort(function (a, b) { return a[2] - b[2]; }).forEach(function (h) {
      var p = P(h[0], h[1]), three = h[3] === 3, cls = (h[2] ? "bc-make" : "bc-miss") + (three ? " three" : "");
      if (h[6]) { svg(s, "path", { d: "M" + (p[0] - 5) + " " + (p[1] - 2) + "l5 -8l5 8z", class: cls }); return; }
      if (h[2] && three) svg(s, "circle", { cx: p[0], cy: p[1], r: 7.6, class: "bc-halo" });
      svg(s, "circle", { cx: p[0], cy: p[1], r: three ? 5.6 : 3.8, class: cls });
    });
    return s;
  }

  // ---------- Shared ----------
  function badge(sub) {
    var s = svg(null, "svg", { viewBox: "0 0 52 52", class: "bc-badge", "aria-hidden": "true" });
    var tag = sub.jersey ? "#" + sub.jersey : sub.team;
    svg(s, "path", { d: "M15 3h6q5 6 10 0h6l12 8-5 11-5-2v29H13V20l-5 2-5-11z", style: "stroke:" + sub.accent });
    svg(s, "text", { x: 26, y: 36, "text-anchor": "middle", "font-size": tag.length > 3 ? 13 : 16 }, tag);
    return s;
  }
  function tiles(list) {
    return el("div", "bc-kpis", null, list.map(function (t) { return el("div", null, null, [el("b", t[1] === "Not qualified" ? "nq" : null, t[1]), el("span", null, t[0])]); }));
  }
  function nflTiles(st, plain, kind, games) {
    var out = [[plain ? "Caught" : "Comp/Att", st.comp + "/" + st.att], ["Yards", st.yards.toLocaleString("en-US")], [plain ? "TDs–picks" : "TD-INT", st.tds + "–" + st.ints]];
    var charted = ["Play-by-play CPOE", st.pbp_cpoe === null ? "–" : signed(st.pbp_cpoe, 1)];
    if (kind === "team") return out.concat([charted, [plain ? "Points per throw" : "PBP EPA/att", signed(st.pbp_epa_per_att, 2)], ["Games", games]]);
    return out.concat([["NGS CPOE", st.ngs ? signed(st.ngs.ngs_cpoe, 1) : "Not qualified"], charted, [plain ? "NGS secs to throw" : "NGS time to throw", st.ngs ? st.ngs.time_to_throw.toFixed(2) + "s" : "Not qualified"]]);
  }
  function nbaTiles(st, plain) {
    return [[plain ? "Points" : "PTS", st.pts], [plain ? "Shots" : "FG", st.fgm + "–" + st.fga], [plain ? "Threes" : "3PT", st.tpm + "–" + st.tpa], ["TS%", pct(st.ts_pct)],
      [plain ? "Boards / assists" : "REB/AST", st.reb + "/" + st.ast], [plain ? "Score while on" : "+/−", signed(st.plus_minus, 0) || "0"]];
  }
  function nflNote(game, sub, plain) {
    var st = sub.stats, who = sub.kind === "team" ? "the team's" : "his";
    var left = " " + sub.excluded + (sub.excluded === 1 ? " pass was" : " passes were") + " left out of the zones because the records don't say where " + (sub.excluded === 1 ? "it" : "they") + " went.";
    if (plain) return "Each box is a part of the field: the percentage is how often " + who + " passes there were caught, and EPA is how many points a throw there was worth, so green helped and pink hurt."
      + " CPOE is how much more or less often " + (sub.kind === "team" ? "they complete" : "he completes") + " passes than expected from throws that hard; " + (sub.kind === "team" ? "this one comes from play records." : "the NFL's tracking computers (NGS) and the play-by-play records each have their own version, so the two won't match.")
      + left + " These are season totals and don't change during the game.";
    return "Zones: completion rate, sample (C/A) and PBP EPA/att on " + sub.located + " of " + st.att + " attempts." + left + " nflverse has no pass locations, so none are drawn. Play-by-play CPOE: nflverse model, " + st.pbp_cpoe_attempts + " attempts."
      + (sub.kind === "team" ? "" : st.ngs ? " NGS CPOE: the NFL's tracking model, " + st.ngs.attempts + " attempts (" + st.ngs.basis + ")." : " NGS: under the NFL's attempt minimum.");
  }
  function nbaNote(game, sub, plain) {
    var gap = sub.tracked.shots - sub.stats.fga, far = game.shots.some(function (h) { return h[6] && (h[4] === sub.id || h[5] === sub.id); });
    var gone = game.xy_coverage.attempts - game.xy_coverage.tracked;
    var heave = far ? " ▲ is a heave from past half court" + (gap === 1 ? ", which the box score doesn't count" : "") + "." : "";
    if (gone) heave += " " + gone + " shot" + (gone === 1 ? "" : "s") + " in this game had no usable location and " + (gone === 1 ? "is" : "are") + " not drawn.";
    if (plain) return "Every ring is a real shot from this game: green went in, gray missed, and bigger rings are threes. TS% is scoring per shot once threes and free throws count for what they're worth." + heave;
    return "ESPN shot locations, rounded to the foot; free throws excluded." + heave + " TS% = PTS / (2·(FGA + 0.44·FTA)).";
  }

  /** opts: { plain, state, who, onPick(id) } */
  function render(game, opts) {
    var nfl = game.sport === "nfl", box = el("section", "bc"), subs = game.subjects;
    var first = subs.filter(function (s) { return s.kind === "player"; }).sort(function (a, b) { return nfl ? 0 : b.stats.pts - a.stats.pts; })[0] || subs[0];
    var tag = nfl ? game.window_label : opts.state === "in" ? "In progress" : opts.state === "post" ? "Final" : "";
    box.appendChild(el("div", "bc-head", null, [el("b", null, nfl ? "Pass zones" : "Shot chart"), el("span", null, tag)]));
    var pills = el("div", "bc-pills"), stage = el("div");
    pills.setAttribute("role", "group"); pills.setAttribute("aria-label", "Choose a player or team");
    box.appendChild(pills); box.appendChild(stage);

    function draw(sub) {
      Array.prototype.forEach.call(pills.children, function (b) { b.setAttribute("aria-pressed", String(b.value === sub.id)); });
      stage.textContent = "";
      stage.appendChild(nfl ? field(sub) : court(game, sub));
      stage.appendChild(el("div", "bc-legend", null, nfl
        ? [el("i", "good", "EPA over +0.10"), el("i", "mid", "0 to +0.10"), el("i", "bad", "below 0"), el("i", "small", "under " + SMALL + " passes")]
        : [el("i", "make", "made"), el("i", "miss", "missed"), el("span", null, "large = 3PT"), el("em", null, game.xy_coverage.tracked + "/" + game.xy_coverage.attempts + " FG tracked, both teams")]));
      var role = sub.kind === "team" ? (nfl ? "All passers" : "Team total") : sub.team + " · " + sub.position;
      var when = nfl ? game.window_label + " · " + sub.weeks.length + " games · nflverse NGS + PBP batch, read " + new Intl.DateTimeFormat("en-US", { timeZone: "America/Chicago", month: "short", day: "numeric" }).format(new Date(game.as_of)) : game.source;
      if (nfl && sub.kind === "team") when = when.replace("NGS + ", "");
      var foot = el("div", "bc-foot", null, [badge(sub), el("div", "bc-who", null, [el("b", null, sub.name), el("span", null, role + " · " + when)])]);
      foot.style.setProperty("--team", sub.accent);
      stage.appendChild(foot);
      var kpis = tiles(nfl ? nflTiles(sub.stats, opts.plain, sub.kind, sub.weeks.length) : nbaTiles(sub.stats, opts.plain));
      stage.appendChild(kpis);
      stage.appendChild(el("p", "bc-note", (nfl ? nflNote : nbaNote)(game, sub, opts.plain)));
    }
    subs.forEach(function (sub) {
      var last = sub.name.split(" ").slice(1).join(" ") || sub.name;
      var b = el("button", null, sub.kind === "team" ? sub.team + " team" : sub.team + " " + last);
      b.type = "button"; b.value = sub.id; b.style.setProperty("--team", sub.accent);
      b.addEventListener("click", function () { opts.onPick(sub.id); draw(sub); });
      pills.appendChild(b);
    });
    draw(subs.filter(function (s) { return s.id === opts.who; })[0] || first);
    return box;
  }

  window.BroadcastCards = { render: render };
})();
