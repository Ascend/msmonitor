// Use only against the disposable loopback benchmark Center.
const { chromium } = require("playwright-core");
const fs = require("fs");
const host = "http://127.0.0.1:" + (process.env.GRAFANA_PORT || "28300");
const pageTimeout = Number(process.env.BENCH_PAGE_TIMEOUT ?? 300) * 1000;
if (!Number.isSafeInteger(pageTimeout / 1000) || pageTimeout <= 0 || pageTimeout > 2147483647)
  throw Error("BENCH_PAGE_TIMEOUT must be an integer between 1 and 2147483 seconds");
const [file, cases] = process.argv.slice(2);
const jobs = fs.readFileSync(file, "utf8").trim().split("\n").map(JSON.parse);
(async () => {
  const browser = await chromium.launch({ args: ["--disable-dev-shm-usage"] });
  try {
    const ctx = await browser.newContext({
      locale: "zh-CN",
      viewport: { width: 1920, height: 2160 },
    });
    const res = await ctx.request.post(host + "/login", {
      data: { user: "admin", password: "admin" },
    });
    if (!res.ok()) throw Error(await res.text());
    for (const spec of cases.split(",")) {
      const [job, window, level = "l1", hold = "0"] = spec.split("/");
      const q = Number(window);
      const item = jobs.find((x) => x.job === job);
      const end = item.end + (item.period ? 1000 : 5000) + Number(process.env.PAGE_RUN || 0);
      const range = q
        ? "from=" + (item.period ? item.end - q * item.period : end - q * 12292) + "&to=" + end
        : "from=now-" + (window === "5m" ? "5m" : "30m") + "&to=now";
      const url =
        host +
        "/d/msmonitor-" +
        level +
        "?var-job=" +
        job +
        "&" +
        range +
        (item.period ? "&refresh=off" : "") +
        (level === "l3" ? "&var-step=" + (item.last ?? 59) : "");
      const page = await ctx.newPage();
      await page.addInitScript(() => {
        window.paints = [];
        const clear = CanvasRenderingContext2D.prototype.clearRect;
        CanvasRenderingContext2D.prototype.clearRect = function (...args) {
          const name = this.canvas.ariaLabel;
          if (name) window.paints.push([name, Date.now()]);
          return clear.apply(this, args);
        };
      });
      const start = Date.now(),
        requests = [],
        errors = [];
      const output = { spec, start, requests, errors };
      page.on("pageerror", (e) => errors.push(e.message.slice(0, 140)));
      const pending = [];
      async function handleResponse(resp, u) {
        const req = resp.request();
        const row = {
          path: u.pathname.split("/").pop(),
          job: u.searchParams.get("job"),
          from: u.searchParams.get("from") || undefined,
          to: u.searchParams.get("to") || undefined,
          code: resp.status(),
          at: Math.round(req.timing().startTime - start),
        };
        requests.push(row);
        row.headers = Date.now() - start;
        try {
          const data = await resp.json();
          row.done = Date.now() - start;
          // Keep the final synthetic responses for the same checks as standalone API runs.
          if (item.period && level !== "l1" && !data.partial) row.data = data;
          if (data.partial) row.partial = true;
          if (data.total !== undefined) row.total = data.total;
          if (u.searchParams.has("kind")) row.kind = u.searchParams.get("kind");
          if (data.rows?.length)
            Object.assign(row, {
              n: data.rows.length,
              last: data.rows.at(-1).step,
              partial: data.partial,
            });
          if (item.period && ["overview", "rank-trend"].includes(row.path)) {
            if (data.rows?.length !== q || !data.rows.every((r, i) =>
              r.step === item.last - q + i + 1 && Number.isFinite(r.mean) &&
              (row.path !== "rank-trend" || Number.isFinite(r.duration))
            )) row.error = "Incomplete step data";
          }
          if (row.path === "overview" && data.rows?.length) {
            const counts = data.rows.map((r) => r.count);
            row.min = Math.min(...counts);
            row.max = Math.max(...counts);
            if (row.min !== row.max)
              row.lowerCounts = data.rows
                .filter((r) => r.count < row.max)
                .map(({ step, count }) => ({ step, count }));
          }
          if (row.path === "nodes" && data.nodes) {
            row.online = data.nodes.filter((x) => x.online).length;
            row.ranks = data.nodes.reduce((n, x) => n + x.ranks.length, 0);
          }
          if (row.path === "recent") row.step = data.step;
          if (data.error) row.error = String(data.error).slice(0, 180);
        } catch (e) {
          row.error = e.message.slice(0, 140);
        }
      }
      function onResponse(resp) {
        const u = new URL(resp.url());
        if (u.pathname.includes("/summary/")) pending.push(handleResponse(resp, u));
      }
      page.on("response", onResponse);
      try {
        const remaining = () => Math.max(1, pageTimeout - (Date.now() - start));
        page.setDefaultTimeout(pageTimeout);
        await page.goto(url, { waitUntil: "domcontentloaded" });
        await page.waitForFunction((level) => {
          const has = (s) => document.querySelector(s);
          if (has(".msm-error")) return true;
          if (level === "l1")
            return !!(
              has(".msm-stat") &&
              has(".msm-node") &&
              has('canvas[aria-label^="Step"]') &&
              has('canvas[aria-label^="单 Rank"]')
            );
          if (level === "l2")
            return (
              document.querySelectorAll(".msm-chart canvas").length >= 2 &&
              has(".msm-coverage-ranks tbody tr") &&
              !has(".msm-muted[role=status]")
            );
          return !!(
            document.querySelectorAll(".msm-chart canvas").length >= 2 &&
            has(".msm-rank-plot") &&
            document.querySelectorAll(".msm-kde").length >= 2
          );
        }, level, { timeout: remaining() });
        // With cached trends the plots can render before the communication
        // group selector receives its data. Keep the page open through the body.
        if (level !== "l1" && !(await page.locator(".msm-error").count())) {
          if (!requests.some((row) => row.path === "groups" && row.job === job)) {
            await page.waitForResponse((resp) => {
              const u = new URL(resp.url());
              return u.pathname.endsWith("/summary/groups") && u.searchParams.get("job") === job;
            }, { timeout: remaining() });
          }
          await Promise.all(pending);
        }
        await page.evaluate(
          () =>
            new Promise((r) =>
              requestAnimationFrame(() => requestAnimationFrame(() => r(true))),
            ),
        );
        output.ms = Date.now() - start;
        if (await page.locator(".msm-error").count())
          output.failure = "panel error";
        output.hints = await page.locator(".msm-hint").allTextContents();
        if (+hold) await page.waitForTimeout(+hold * 1000);
      } catch (e) {
        output.failure = e.message.slice(0, 180);
      }
      output.paints = await page.evaluate(() => window.paints);
      output.charts = await page
        .locator(".msm-chart canvas")
        .evaluateAll((cs) => cs.map((c) => c.ariaLabel));
      if (output.failure)
        output.body = (await page.locator("body").innerText()).slice(-450);
      // Finish parsing the captured responses without extending the first-paint timer.
      page.off("response", onResponse);
      await Promise.all(pending);
      console.log(JSON.stringify(output));
      await page.close();
    }
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
