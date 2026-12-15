// Screenshot of the Grafana dashboard behind scripts/aws_demo.sh's SSM tunnel.
// Runs inside the official Playwright image (aws_demo.sh screenshot), so
// nothing is installed on the host. URL and OUT come from the environment.
const { chromium } = require("playwright");

(async () => {
  const browser = await chromium.launch();
  // Tall enough for every panel. Not a full-page capture: that made Grafana's
  // kiosk footer cut across the SLO tiles.
  const page = await browser.newPage({
    viewport: { width: 1600, height: 1560 },
    deviceScaleFactor: 2,
  });
  await page.goto(process.env.URL, { waitUntil: "networkidle", timeout: 60000 });
  // Each time series panel draws into a uPlot canvas. A fixed wait wasn't
  // enough (the first capture had empty graphs), so wait for all six.
  await page.waitForFunction(
    () => document.querySelectorAll(".uplot canvas").length >= 6,
    null,
    { timeout: 60000 },
  );
  await page.waitForTimeout(4000); // let the last queries paint
  await page.screenshot({ path: process.env.OUT });
  await browser.close();
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
