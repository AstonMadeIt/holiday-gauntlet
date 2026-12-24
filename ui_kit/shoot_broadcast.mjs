// Screenshots and behaviour checks for the broadcast cards, on a local preview built by src.broadcast_cards.
// Serve state/preview/site, then: node ui_kit/shoot_broadcast.mjs <url> <out-dir>. The images show ESPN-derived data: keep them out of Git.
import { spawn } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
const [url, out] = [process.argv[2] || "http://localhost:8765/", process.argv[3] || "state/preview"];
const port = 9345, sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", "--no-proxy-server", "--hide-scrollbars", "--remote-debugging-port=" + port, "--user-data-dir=" + mkdtempSync("/tmp/bc-"), "about:blank"], { stdio: "ignore" });
let page;
for (let i = 0; i < 60 && !page; i++) { try { page = (await (await fetch("http://localhost:" + port + "/json")).json()).find((t) => t.type === "page"); } catch { await sleep(250); } }
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let id = 0, bad = 0; const waiting = {}, hosts = new Set();
ws.onmessage = (m) => {
  const d = JSON.parse(m.data);
  if (waiting[d.id]) { waiting[d.id](d.result); delete waiting[d.id]; }
  if (d.method === "Network.requestWillBeSent" && d.params.request.url.startsWith("http")) hosts.add(new URL(d.params.request.url).host);
  if (d.method === "Runtime.exceptionThrown" || (d.method === "Log.entryAdded" && d.params.entry.level === "error")) { bad++; console.log("PAGE ERROR", JSON.stringify(d.params).slice(0, 400)); }
};
const send = (method, params = {}) => new Promise((r) => { waiting[++id] = r; ws.send(JSON.stringify({ id, method, params })); });
const ev = async (expression) => { const r = await send("Runtime.evaluate", { expression, returnByValue: true }); if (r.exceptionDetails) { bad++; console.log("EVAL ERROR", r.exceptionDetails.exception?.description); } return r.result?.value; };
const shot = async (name) => { const r = await send("Page.captureScreenshot", { format: "png" }); writeFileSync(out + "/" + name, Buffer.from(r.data, "base64")); };
const check = (label, ok, info) => { if (!ok) bad++; console.log(ok ? "ok  " : "FAIL", label, info ?? ""); };
const size = (width, height, mobile) => send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 2, mobile });
const open = (g) => ev(`(()=>{const c=document.getElementById("ck-${g}");c.querySelectorAll(".ck-swap button")[1].click();scrollTo(0,c.querySelector(".ck-swap").getBoundingClientRect().top+scrollY-8-(innerWidth>700?120:0))})()`);
const pick = (g, text) => ev(`(()=>{const b=[...document.querySelectorAll("#ck-${g} .bc-pills button")].find(b=>b.textContent.includes("${text}"));b.click();return document.querySelector("#ck-${g} .bc-who b").textContent})()`);
const NFL = "nfl-401873140", NBA = "nba-401910186";
for (const m of ["Runtime", "Log", "Page", "Network"]) await send(m + ".enable");
await size(390, 844, true);
await send("Page.navigate", { url }); await sleep(1500);
check("switch only on games with a card", (await ev("document.querySelectorAll('.ck-swap').length")) === 2);
await open(NFL); await sleep(200); await shot("broadcast_nfl_mobile.png");
check("week and CPOE labels", await ev("(t=>t.includes('Season through Week 15')&&t.includes('NGS CPOE')&&t.includes('Play-by-play CPOE'))(document.querySelector('#ck-" + NFL + " .bc').textContent)"));
check("twelve zones and no pass markers", (await ev("document.querySelectorAll('#ck-" + NFL + " .bc-zone').length")) === 12 && (await ev("document.querySelectorAll('#ck-" + NFL + " .bc circle').length")) === 0);
check("quarterback switch", (await pick(NFL, "McKee")) === "Tanner McKee"); await shot("broadcast_nfl_phi_mobile.png");
await open(NBA); await sleep(200); await shot("broadcast_nba_mobile.png");
check("Curry has 22 markers", (await ev("document.querySelectorAll('#ck-" + NBA + " .bc-make, #ck-" + NBA + " .bc-miss').length")) === 22);
await pick(NBA, "GS team");
check("GS has 95 markers", (await ev("document.querySelectorAll('#ck-" + NBA + " .bc-make, #ck-" + NBA + " .bc-miss').length")) === 95);
await shot("broadcast_nba_team_mobile.png");
check("no sideways scroll", await ev("document.documentElement.scrollWidth <= innerWidth"));
// Every three on every NBA card must be drawn outside the drawn arc, in the SVG's own coordinates.
for (const g of await ev("Object.values(__CK__.data().broadcast).filter(g => g.sport === 'nba').map(g => g.game_id)")) {
  const r = await ev(`(()=>{const g=__CK__.data().broadcast["${g}"],h=document.createElement("div");h.className="bc";document.body.appendChild(h);let threes=0,inside=0,onLine=0,heaves=0,off=0;
    for(const s of g.subjects.filter(s=>s.kind==="team")){h.textContent="";h.appendChild(BroadcastCards.render(g,{who:s.id,state:"post",onPick(){}}));const arc=h.querySelector(".bc-three:not(.glow)"),wood=h.querySelector(".bc-wood"),svg=arc.ownerSVGElement;
      heaves+=h.querySelectorAll("path.bc-make,path.bc-miss").length;
      for(const c of h.querySelectorAll("circle.bc-make,circle.bc-miss")){const p=svg.createSVGPoint();p.x=+c.getAttribute("cx");p.y=+c.getAttribute("cy");if(!wood.isPointInFill(p))off++;if(c.classList.contains("three")){threes++;if(arc.isPointInStroke(p))onLine++;else if(arc.isPointInFill(p))inside++;}}}
    h.remove();return {threes,inside,onLine,heaves,off}})()`);
  check(g + " threes outside the arc, all shots on the floor", r.threes > 20 && r.inside === 0 && r.off === 0, JSON.stringify(r));
}
await ev("document.querySelector('[data-mode=plain]').click()"); await sleep(200);
check("plain mode keeps the view and player", (await ev("document.querySelector('#ck-" + NBA + " .bc-who b').textContent")) === "Golden State Warriors");
await open(NFL); await sleep(200); await shot("broadcast_plain_mobile.png");
await ev("document.querySelector('[data-mode=quant]').click()");
await size(1280, 800, false); await sleep(500);
await pick(NBA, "Curry"); await open(NBA); await open(NFL); await sleep(200); await shot("broadcast_desktop.png");
check("desktop no sideways scroll", await ev("document.documentElement.scrollWidth <= innerWidth"));
check("no images and no outside hosts", (await ev("document.querySelectorAll('.bc img, .bc image').length")) === 0 && hosts.size === 1, [...hosts].join());
console.log(bad ? bad + " problem(s)" : "all checks passed");
ws.close(); chrome.kill(); process.exit(bad ? 1 : 0);
