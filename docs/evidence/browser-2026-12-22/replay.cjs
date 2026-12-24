// Second execute POST with a valid CSRF token; the server must refuse it, not just hide the button.
const { chromium } = require(process.env.PLAYWRIGHT_CORE || "playwright-core");
(async () => {
  const b = await chromium.launch({ executablePath: process.env.BROWSER_EXE, headless: true });
  const p = await b.newPage(); const rid = process.argv[2];
  await p.goto("http://127.0.0.1:8765/");
  const csrf = await p.getAttribute("input[name=csrf]", "value");
  const r = await p.evaluate(async ([rid, csrf]) => { const res = await fetch(`/cases/${rid}/execute`, { method: "POST", body: new URLSearchParams({ csrf }) }); return [res.status, (await res.text()).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").slice(0, 300)]; }, [rid, csrf]);
  await p.screenshot({ path: require("path").join(__dirname, "5-replay-post.png"), fullPage: true });
  console.log("replay POST:", r[0], r[1]); await b.close();
})();
