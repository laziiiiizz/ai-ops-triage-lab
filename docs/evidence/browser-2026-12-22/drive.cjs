// Drives the approval UI end to end in headless Edge; the token is minted out of band.
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const { execFileSync } = require("child_process");
const path = require("path");

const BASE = "http://127.0.0.1:8765";
const OUT = __dirname;
const PROJECT = path.resolve(__dirname, "../../..");
const REASON = "Trace request matches the runbook and the payment record";

function mintToken(rid) {
  const out = execFileSync("uv", ["run", "python", "-m", "triage.demo", "token", "--db", process.env.WEB_DB,
    "--request-id", rid, "--approver", "human:dana.reviewer", "--verdict", "approve", "--reason", REASON],
    { cwd: PROJECT, encoding: "utf-8" });
  return out.trim().split(/\r?\n/).pop().trim();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXE, headless: true });
  const page = await browser.newPage();
  const log = [];
  await page.goto(BASE + "/");
  await page.screenshot({ path: path.join(OUT, "1-queue.png"), fullPage: true });
  await page.selectOption("select[name=ticket_id]", "T-901");
  const t0 = Date.now();
  await Promise.all([page.waitForNavigation({ timeout: 180000 }), page.click("text=Open case")]);
  log.push(`open case: ${((Date.now() - t0) / 1000).toFixed(1)} s, url ${page.url()}`);
  await page.screenshot({ path: path.join(OUT, "2-case.png"), fullPage: true });
  const rid = decodeURIComponent(page.url().split("/cases/")[1] || "");
  log.push("case text: " + (await page.innerText("body")).replace(/\s+/g, " ").slice(0, 700));
  if (!rid || !(await page.$("input[name=token]"))) { console.log(log.join("\n")); await browser.close(); return; }

  await page.fill("input[name=approver]", "human:dana.reviewer");
  await page.selectOption("select[name=verdict]", "approve");
  await page.fill("input[name=reason]", REASON);
  await page.fill("input[name=token]", mintToken(rid));
  await Promise.all([page.waitForNavigation(), page.click("button:has-text('Submit')")]);
  await page.screenshot({ path: path.join(OUT, "3-decision.png"), fullPage: true });
  log.push("decision: " + (await page.innerText("body")).replace(/\s+/g, " ").slice(0, 400));

  for (const [i, name] of [[4, "execute"], [5, "replay"]]) {
    await page.goto(`${BASE}/cases/${encodeURIComponent(rid)}`);
    const btn = await page.$("button:has-text('Run simulated execution')");
    if (!btn) { log.push(`${name}: no execute button on the case page`); continue; }
    await Promise.all([page.waitForNavigation(), btn.click()]);
    await page.screenshot({ path: path.join(OUT, `${i}-${name}.png`), fullPage: true });
    log.push(`${name}: ` + (await page.innerText("body")).replace(/\s+/g, " ").slice(0, 400));
  }
  const metrics = await (await page.request.get(BASE + "/metrics")).text();
  log.push("metrics: " + metrics.replace(/\s+/g, " ").slice(0, 300));
  console.log(log.join("\n"));
  await browser.close();
})().catch((e) => { console.error("DRIVER ERROR", e.message); process.exit(1); });
