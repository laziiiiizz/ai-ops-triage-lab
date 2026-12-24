// Drives sign-in, roles and four-eyes in headless Edge; tokens are minted out of band and never logged.
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
const { execFileSync } = require("child_process");
const path = require("path");

const BASE = process.env.WEB_BASE;
const PROJECT = path.resolve(__dirname, "../../..");
const REASON = "Trace request matches the runbook and the payment record";
const DANA = "human:dana.reviewer", SAM = "human:sam.lead", LEE = "human:lee.analyst";

const demo = (...args) => execFileSync("uv", ["run", "--offline", "python", "-m", "triage.demo", ...args],
  { cwd: PROJECT, encoding: "utf-8" }).trim().split(/\r?\n/).pop().trim();
const loginToken = (who) => demo("login-token", "--principal", who);

let failures = 0;
function check(name, ok, detail) {
  if (!ok) failures++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  (" + detail + ")" : ""}`);
}

async function submit(page, selector) {
  const [res] = await Promise.all([page.waitForNavigation(), page.click(selector)]);
  return { status: res.status(), text: (await page.innerText("body")).replace(/\s+/g, " ") };
}

async function signIn(page, who, token) {
  await page.goto(BASE + "/login");
  await page.fill("input[name=principal]", who);
  await page.fill("input[name=token]", token);
  return (await submit(page, "button:has-text('Sign in')")).status;
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXE, headless: true });
  const fresh = async () => {
    const page = await (await browser.newContext()).newPage();
    page.setDefaultTimeout(10000);
    return page;
  };
  const shot = (page, name) => page.screenshot({ path: path.join(__dirname, name), fullPage: true });

  const dana = await fresh();
  await dana.goto(BASE + "/");
  check("no session is sent to sign-in", dana.url() === BASE + "/login");
  await shot(dana, "1-login.png");

  const token = loginToken(DANA);
  check("one person's token is refused for another", (await signIn(await fresh(), SAM, token)) === 401);
  check("sign-in works", (await signIn(dana, DANA, token)) === 200 && dana.url() === BASE + "/");
  check("the same token is refused a second time", (await signIn(await fresh(), DANA, token)) === 401);
  check("a made-up token is refused", (await signIn(await fresh(), DANA, "x.y")) === 401);
  await shot(dana, "2-queue.png");

  await dana.selectOption("select[name=ticket_id]", "T-901");
  await submit(dana, "text=Open case");
  const rid = decodeURIComponent(dana.url().split("/cases/")[1] || "");
  check("case opens and waits for review", (await dana.innerText("body")).includes("awaiting_review"));

  const casePage = `${BASE}/cases/${encodeURIComponent(rid)}`;
  const decide = async (page, tok) => {
    await page.goto(casePage);
    await page.selectOption("select[name=verdict]", "approve");
    await page.fill("input[name=reason]", REASON);
    await page.fill("input[name=token]", tok);
    return submit(page, "button:has-text('Submit')");
  };
  const lee = await fresh();
  await signIn(lee, LEE, loginToken(LEE));
  check("an analyst cannot decide", (await decide(lee, "x")).status === 403);

  const approval = demo("token", "--db", process.env.WEB_DB, "--request-id", rid, "--approver", DANA,
    "--verdict", "approve", "--reason", REASON);
  const done = await decide(dana, approval);
  check("the reviewer approves", done.text.includes("authorized"), done.text.slice(-80));
  await shot(dana, "3-decision.png");

  const run = async (page) => {
    await page.goto(casePage);
    return submit(page, "button:has-text('Run simulated execution')");
  };
  check("the approver cannot trigger the execution", (await run(dana)).status === 403);
  const sam = await fresh();
  await signIn(sam, SAM, loginToken(SAM));
  const ran = await run(sam);
  check("a second person triggers it", ran.text.includes("succeeded"), ran.text.slice(-80));
  await sam.goto(casePage);
  await shot(sam, "4-case-after-execution.png");

  await dana.goto(BASE + "/");
  await submit(dana, "form[action='/logout'] button");
  await dana.goto(BASE + "/");
  check("signing out ends the session", dana.url() === BASE + "/login");
  await browser.close();
  console.log(failures ? `${failures} failed` : "all passed");
  process.exit(failures ? 1 : 0);
})().catch((e) => { console.error("DRIVER ERROR", e.message); process.exit(1); });
