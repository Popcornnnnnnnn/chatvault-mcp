// Regenerates the README demo animations and the social preview.
// Usage: PLAYWRIGHT=path/to/playwright-core CHROME=path/to/chrome node .github/readme/render.cjs
// Requires ffmpeg.
const { chromium } = require(process.env.PLAYWRIGHT || "playwright-core");
const fs = require("fs"), os = require("os"), path = require("path");
const { execFileSync } = require("child_process");

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  const page = await browser.newPage({ viewport: { width: 960, height: 490 } });
  await page.goto("file://" + path.join(__dirname, "demo.html"));
  for (const lang of ["zh", "en"]) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "frames-"));
    const list = [];
    const shot = async (args, seconds) => {
      await page.evaluate(a => frame(...a), [lang, ...args]);
      const file = path.join(dir, `${list.length}.png`);
      await page.screenshot({ path: file });
      list.push([file, seconds]);
    };
    for (let i = 0; i < 3; i++) {
      const n = await page.evaluate(a => count(...a), [lang, i]);
      const cards = await page.evaluate(a => ncard(...a), [lang, i]);
      const steps = 12;
      for (let k = 0; k <= steps; k++) await shot([i, Math.round(n * k / steps), 0], k === steps ? 0.3 : 0.1);
      await shot([i, n, 1], 0.3);
      await shot([i, n, 2], 0.7);
      await shot([i, n, 3], 0.4);
      for (let c = 1; c <= cards; c++) await shot([i, n, 3 + c], c === cards ? 3.6 : 0.4);
    }
    // Open on a finished answer so the first frame already explains the product.
    const first = list.findIndex(f => f[1] === 3.6);
    const frames = [...list.slice(first), ...list.slice(0, first)];
    const concat = frames.map(([f, d]) => `file '${f}'\nduration ${d}`).join("\n") + `\nfile '${frames.at(-1)[0]}'\n`;
    fs.writeFileSync(path.join(dir, "list.txt"), concat);
    execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", path.join(dir, "list.txt"),
      "-filter_complex", "split[a][b];[a]palettegen=max_colors=96:stats_mode=full[p];[b][p]paletteuse=dither=none",
      "-fps_mode", "vfr", "-loop", "0", path.join(__dirname, `demo-${lang}.gif`)]);
    fs.rmSync(dir, { recursive: true });
  }
  await page.setViewportSize({ width: 1280, height: 640 });
  await page.evaluate(() => og());
  await page.screenshot({ path: path.join(__dirname, "social-preview.png") });
  await browser.close();
})();
