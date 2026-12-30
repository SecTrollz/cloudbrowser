/* One script for every page. Nothing here loads from another site. */
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const all = (s, el = document) => [...el.querySelectorAll(s)];

  async function send(url, data, method = "POST") {
    const json = data && !(data instanceof URLSearchParams);
    const res = await fetch(url, {
      method, credentials: "same-origin",
      headers: { "X-Toast": "1", ...(json ? { "Content-Type": "application/json" } : {}) },
      body: method === "GET" ? undefined : json ? JSON.stringify(data) : data || new URLSearchParams(),
    });
    let body = null;
    try { body = await res.json(); } catch {}
    if (res.status === 401 && location.pathname !== "/login") { location.href = "/login"; }
    if (!res.ok || !body || body.ok === false) {
      throw new Error((body && body.error) || (res.status === 429 ? "Too many tries. Wait a minute." : "Something went wrong. Try again."));
    }
    return body;
  }

  /* theme, shared with byteswamp.com's setting name */
  $("#theme")?.addEventListener("click", () => {
    const root = document.documentElement;
    const dark = (root.dataset.theme || (matchMedia("(prefers-color-scheme:dark)").matches ? "dark" : "light")) === "dark";
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("bs-theme", root.dataset.theme); } catch {}
  });
  const burger = $("#burger");
  burger?.addEventListener("click", () => {
    burger.setAttribute("aria-expanded", String($("#links").classList.toggle("show")));
  });

  /* every form and one-press button: send it, then show the answer or go on */
  async function submit(url, data, msg, busy) {
    busy.forEach((b) => (b.disabled = true));
    if (msg) msg.textContent = "";
    try {
      const r = await send(url, data);
      if (r.next) { location.href = r.next; return; }
      if (r.message && msg) msg.textContent = r.message; else if (!r.message) location.reload();
      busy.forEach((b) => (b.disabled = false));
      return r;
    } catch (e) {
      if (msg) msg.textContent = e.message; else alert(e.message);
      busy.forEach((b) => (b.disabled = false));
    }
  }
  all("form[data-send]").forEach((f) => f.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (f.dataset.confirm && !confirm(f.dataset.confirm)) return;
    const r = await submit(f.dataset.send, new URLSearchParams(new FormData(f, e.submitter)), $(".msg", f), all("button", f));
    if (r && f.dataset.then) { const n = $(f.dataset.then); n.hidden = false; $("input", n)?.focus(); }
    if (r && f.dataset.clear !== undefined) f.reset();
  }));
  all("button[data-post]").forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.confirm && !confirm(b.dataset.confirm)) return;
    submit(b.dataset.post, null, b.dataset.msg ? $(b.dataset.msg) : null, [b]);
  }));

  /* passkeys */
  async function passkey(data) {
    if (!window.PublicKeyCredential?.parseCreationOptionsFromJSON) throw new Error("This browser is too old for passkeys. Update it, or use another one.");
    const r = await send("/passkey/options", data);
    let c;
    try {
      c = r.create
        ? await navigator.credentials.create({ publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(r.options) })
        : await navigator.credentials.get({ publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(r.options) });
    } catch { throw new Error("The passkey wasn't used. Try again."); }
    location.href = (await send("/passkey/finish", c.toJSON())).next;
  }
  $("#passkey")?.addEventListener("click", (e) => {
    const msg = $(".msg"); msg.textContent = ""; e.target.disabled = true;
    passkey(null).catch((x) => { msg.textContent = x.message; e.target.disabled = false; });
  });
  $("#add-passkey")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const msg = $(".msg", e.target); msg.textContent = "";
    passkey(new URLSearchParams(new FormData(e.target))).catch((x) => { msg.textContent = x.message; });
  });

  /* choosing how long: buttons fill in the number box */
  all(".choices").forEach((group) => {
    const box = $("input[type=number]", group.closest("form"));
    const show = () => all("button", group).forEach((b) => b.setAttribute("aria-pressed", String(b.value === box.value)));
    group.addEventListener("click", (e) => { if (e.target.value) { box.value = e.target.value; show(); } });
    box.addEventListener("input", show); show();
  });
  const starter = $("#start");
  all("[data-browser]").forEach((b) => b.addEventListener("click", () => {
    $("input[name=browser]", starter).value = b.dataset.browser;
    $("h2", starter).textContent = "Start " + b.dataset.title;
    $(".msg", starter).textContent = "";
    starter.showModal();
  }));
  all("dialog").forEach((d) => {
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
    $("[data-close]", d)?.addEventListener("click", () => d.close());
  });
  $("#start form")?.addEventListener("submit", (e) => { $(".msg", e.target).textContent = "Starting. This takes a few seconds."; });

  /* countdowns */
  const text = (s) => {
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = String(s % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${x}` : `${m}:${x}`;
  };
  const clocks = all("[data-left]").map((el) => ({ el, ends: Date.now() + Number(el.dataset.left) * 1000 }));
  const tick = () => clocks.forEach((c) => {
    const s = Math.max(Math.round((c.ends - Date.now()) / 1000), 0);
    c.el.textContent = text(s) + " left";
    c.el.classList.toggle("low", s < 300);
    if (!s && !c.done) { c.done = true; c.el.dispatchEvent(new CustomEvent("over", { bubbles: true })); }
  });
  if (clocks.length) { tick(); setInterval(tick, 1000); }

  /* live view */
  const screen = $(".screen");
  if (!screen) return;
  const { name, url, kind } = screen.dataset, wait = $(".wait"), frame = $("iframe");
  const ended = (why) => { wait.dataset.over = "1"; frame.remove(); wait.hidden = false; $("p", wait).textContent = why; $("a", wait).hidden = false; };
  (async () => {
    const giveUp = Date.now() + 300000, slow = Date.now() + 8000;
    while (Date.now() < giveUp && !wait.dataset.over) {
      const r = await fetch(`/p/${name}/ready`, { credentials: "same-origin" }).catch(() => null);
      if (r && r.ok && !r.redirected) { frame.src = url; frame.hidden = false; wait.hidden = true; frame.focus(); return; }
      if (Date.now() > slow) $("p", wait).textContent = "Starting your browser. This can take a minute or two.";
      await new Promise((done) => setTimeout(done, 1500));
    }
    if (!wait.dataset.over) ended("The browser isn't answering. Go back and try again.");
  })();
  document.addEventListener("over", () => ended("Time's up. This browser has ended."));
  $("#full")?.addEventListener("click", () => (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen()));
  $("#more")?.addEventListener("click", () => $("#add-time").showModal());
  if (kind === "browser") setInterval(async () => {
    const r = await send("/api/browsers", null, "GET").catch(() => null);
    if (!r) return;
    const b = r.browsers.find((x) => x.id === name);
    if (!b) { if (!clocks[0]?.done) ended("This browser has ended."); }
    else if (clocks[0] && b.left !== null) clocks[0].ends = Date.now() + b.left * 1000;
  }, 20000);
  addEventListener("keydown", (e) => {
    if (e.target.matches("input,textarea,select") || e.ctrlKey || e.metaKey || e.altKey) return;
    const link = /^[1-9]$/.test(e.key) && all(".livebar [data-switch]")[e.key - 1];
    if (link) link.click();
  });
})();
