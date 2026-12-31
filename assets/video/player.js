// Draws any moment of the video. seek(t) sets every animated style from t alone and returns the
// state as text, so render.py can tell which frames are the same.
const FADE = 0.45;
const clamp = (x) => Math.min(1, Math.max(0, x));
const ease = (x) => 1 - (1 - clamp(x)) ** 3;
const num = (n) => Math.round(n).toLocaleString("en-US");

const scenes = [...document.querySelectorAll(".scene")];
let clock = 0;
for (const s of scenes) {
  s.start = clock;
  s.length = Number(s.dataset.dur);
  s.fades = [...s.querySelectorAll("[data-at]")];
  s.counts = [...s.querySelectorAll("[data-count]")];
  s.widths = [...s.querySelectorAll("[data-width]")];
  s.typed = [...s.querySelectorAll("[data-type]")];
  clock += s.length;
}
const duration = clock;
const steps = document.getElementById("steps");
const report = document.getElementById("report");

function seek(t) {
  const state = [];
  for (const s of scenes) {
    const at = t - s.start;
    const on = at >= 0 && at < s.length;
    s.style.visibility = on ? "visible" : "hidden";
    if (!on) continue;
    const last = s === scenes[scenes.length - 1];
    const shown = Math.min(clamp(at / FADE), last ? 1 : clamp((s.length - at) / FADE));
    s.style.opacity = shown;
    state.push(scenes.indexOf(s), shown.toFixed(3));
    for (const el of s.fades) {
      const p = clamp((at - Number(el.dataset.at)) / FADE);
      el.style.opacity = p;
      state.push(p.toFixed(3));
    }
    for (const el of s.counts) {
      const text = num(Number(el.dataset.count) * ease((at - Number(el.dataset.from)) / 1.4));
      el.textContent = text;
      state.push(text);
    }
    for (const el of s.widths) {
      const w = (Number(el.dataset.width) * ease((at - Number(el.dataset.from)) / 0.9)).toFixed(2);
      el.style.width = `${w}%`;
      state.push(w);
    }
    for (const el of s.typed) {
      const all = el.dataset.type;
      const n = Math.floor(clamp((at - Number(el.dataset.from)) / Number(el.dataset.secs)) * all.length);
      el.textContent = all.slice(0, n) + (n < all.length ? "▌" : "");
      state.push(n);
    }
    if (s.contains(report)) {
      const y = SCROLL.reduce((sum, [from, secs, px]) => {
        const p = clamp((at - from) / secs);
        return sum + px * (p * p * (3 - 2 * p));
      }, 0);
      report.style.transform = `scale(${REPORT_SCALE}) translateY(${-y.toFixed(1)}px)`;
      state.push(y.toFixed(1));
    }
    const step = Number(s.dataset.step || 0);
    steps.style.visibility = step ? "visible" : "hidden";
    steps.style.opacity = shown;
    [...steps.children].forEach((el, i) => {
      el.className = i + 1 < step ? "done" : i + 1 === step ? "now" : "";
    });
  }
  return state.join(" ");
}

const ready = Promise.all([
  document.fonts.load("400 20px Inter"),
  document.fonts.load("700 20px Inter"),
  document.fonts.load("400 20px JetBrains"),
  new Promise((done) => {
    if (document.readyState === "complete") done();
    else addEventListener("load", done);
  }),
]).then((loaded) => {
  if (loaded.slice(0, 3).some((faces) => !faces.length)) throw new Error("The fonts did not load.");
});

// In a browser, not the renderer: play it, or open index.html#40 to see second 40.
if (!navigator.webdriver) {
  ready.then(() => {
    const from = Number(location.hash.slice(1)) || 0;
    if (from) return seek(from);
    const t0 = performance.now();
    (function tick() {
      seek(Math.min(duration - 0.01, (performance.now() - t0) / 1000));
      requestAnimationFrame(tick);
    })();
  });
}
