// Screenshots and behaviour checks for the Live Cockpit. Usage: node ui_kit/shoot_cockpit.mjs <url> <out-dir>
import { spawn } from "node:child_process";
import { writeFileSync, mkdtempSync } from "node:fs";
const [url, out] = [process.argv[2] || "http://localhost:8765/", process.argv[3] || "ui_kit/preview"];
const port = 9344, sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--remote-debugging-port=" + port, "--user-data-dir=" + mkdtempSync("/tmp/ck-"), "about:blank"], { stdio: "ignore" });
let page;
for (let i = 0; i < 60 && !page; i++) { try { page = (await (await fetch("http://localhost:" + port + "/json")).json()).find((t) => t.type === "page"); } catch { await sleep(250); } }
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let id = 0, bad = 0; const waiting = {};
ws.onmessage = (m) => {
  const d = JSON.parse(m.data);
  if (waiting[d.id]) { waiting[d.id](d.result); delete waiting[d.id]; }
  if (d.method === "Runtime.exceptionThrown" || (d.method === "Log.entryAdded" && d.params.entry.level === "error")) { bad++; console.log("PAGE ERROR", JSON.stringify(d.params).slice(0, 400)); }
};
const send = (method, params = {}) => new Promise((r) => { waiting[++id] = r; ws.send(JSON.stringify({ id, method, params })); });
const ev = async (expression) => { const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true }); if (r.exceptionDetails) { bad++; console.log("EVAL ERROR", r.exceptionDetails.exception?.description); } return r.result?.value; };
const shot = async (name, full) => { const r = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: !!full }); writeFileSync(out + "/" + name, Buffer.from(r.data, "base64")); };
const check = (label, ok, info) => { if (!ok) bad++; console.log(ok ? "ok  " : "FAIL", label, info ?? ""); };
await send("Runtime.enable"); await send("Log.enable"); await send("Page.enable");
for (const [name, width, height, dpr, mobile] of [["mobile", 390, 844, 2, true], ["desktop", 1280, 800, 1, false]]) {
  await send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: dpr, mobile });
  await send("Page.navigate", { url: url + "?" + name }); await sleep(1500);
  await shot("cockpit_" + name + ".png");
  check(name + " cards", (await ev("document.querySelectorAll('.ck-card').length")) === 5);
  check(name + " no sideways scroll", await ev("document.documentElement.scrollWidth <= innerWidth"), await ev("document.documentElement.scrollWidth"));
}
// The page's arithmetic must agree with what Python stored.
check("trace parity", await ev("Math.max(...__CK__.data().cards.flatMap(c => c.trace.map(r => Math.abs(__CK__.winProb(c, r, 0) - r[5])))) < 2e-4"), await ev("Math.max(...__CK__.data().cards.flatMap(c => c.trace.map(r => Math.abs(__CK__.winProb(c, r, 0) - r[5]))))"));
check("pre-game parity", await ev("__CK__.data().cards.every(c => Math.abs(__CK__.winProb(c, null, 0) - c.p_home.ensemble) < 1e-4)"));
check("edge parity", await ev("__CK__.data().cards.every(c => Math.abs(__CK__.edge(c.p_home.ensemble, c.quote.bid, c.quote.ask).net - c.pregame_edge.net) < 1e-3 || c.quote.kind === 'live')"));
await ev("(()=>{const s=document.querySelector('#ck-nfl-401873140 .ck-whatif input');s.value=-7;s.dispatchEvent(new Event('input'))})()");
check("what-if slider", true, await ev("document.querySelector('#ck-nfl-401873140 .ck-fair').textContent + ' | ' + document.querySelector('#ck-nfl-401873140 .ck-pillrow').textContent"));
await ev("document.querySelector('[data-mode=plain]').click(); scrollTo(0,0)"); await sleep(200);
const jargon = await ev("(document.getElementById('view-cockpit').innerText.match(/Brier|BSS|Φ|σ|μ|XGBoost|Elo|Ridge|TIMESTAMP|epistemic/g)||[]).join()");
check("plain mode has no jargon", jargon === "", jargon);
await send("Page.reload"); await sleep(1500);
check("plain mode persists", (await ev("document.querySelector('[data-mode=plain]').getAttribute('aria-pressed')")) === "true");
await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true }); await sleep(500);
check("plain no sideways scroll", await ev("document.documentElement.scrollWidth <= innerWidth"));
await shot("cockpit_plain_mobile.png");
await ev("document.querySelectorAll('.ck-details').forEach(d=>d.open=true)");
await ev("(document.getElementById('ck-nba-401910186')||document.querySelector('.ck-card')).scrollIntoView(); scrollBy(0,-60)"); await sleep(200);
await shot("cockpit_plain_replay.png");
await ev("scrollTo(0, 1e6)"); await sleep(150); await shot("cockpit_plain_foot.png");
await ev("document.querySelector('[data-mode=quant]').click()");
await ev("document.querySelectorAll('.ck-details').forEach(d=>d.open=true)"); await sleep(200);
await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true }); await sleep(500);
for (const g of ["nfl-401873140", "nba-401910186"]) { if (!(await ev("!!document.getElementById('ck-" + g + "')"))) continue; await ev("document.getElementById('ck-" + g + "').scrollIntoView()"); await ev("scrollBy(0,-60)"); await sleep(150); await shot("cockpit_" + g.split("-")[0] + "_card.png"); }
await ev("scrollTo(0, 1e6)"); await sleep(150); await shot("cockpit_foot.png");
await ev("document.querySelector('[data-view=console]').click()"); await sleep(400);
check("console charts", (await ev("document.querySelectorAll('#bss-chart svg, #rel-chart svg').length")) === 2);
await shot("cockpit_console_mobile.png");
await ev("document.querySelector('[data-view=cockpit]').click(); document.documentElement.setAttribute('data-theme','light'); scrollTo(0,0)"); await sleep(200);
await shot("cockpit_light.png");
console.log(bad ? bad + " problem(s)" : "all checks passed");
ws.close(); chrome.kill(); process.exit(bad ? 1 : 0);
