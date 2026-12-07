const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ago = iso => { if (!iso) return "not checked yet"; const m = Math.round((Date.now() - new Date(iso)) / 60000); return m < 1 ? "just now" : m < 60 ? `${m} min ago` : `${Math.round(m/60)} h ago`; };
const store = {
  get: k => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch {} },
  del: k => { try { localStorage.removeItem(k); } catch {} },
};

/* The token comes from an email link (?token=...) or from this browser's memory.
   It is taken out of the address bar right away, so it isn't left in history
   or in a screenshot. */
const params = new URLSearchParams(location.search);
const justConfirmed = params.has("confirmed"), staleLink = params.has("stale");
let token = params.get("token");
if (token) { store.set("alertsToken", token); history.replaceState(null, "", "/manage"); }
else token = store.get("alertsToken");

async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || "Something went wrong. Try again in a minute.");
  return d;
}

function show(which) { $("mine").classList.toggle("hidden", which !== "mine"); $("find").classList.toggle("hidden", which !== "find"); }

function showFind(note, kind) {
  token = null; store.del("alertsToken");
  $("findBanner").innerHTML = note ? `<div class="msg ${kind || "ok"}">${note}</div>` : "";
  const saved = store.get("email"); if (saved && !$("findEmail").value) $("findEmail").value = saved;
  show("find"); loadCaptcha();
}

async function load() {
  if (!token) return showFind();
  const r = await fetch(`/api/manage?token=${encodeURIComponent(token)}`);
  if (r.status === 404) return showFind("That alerts link doesn't work anymore. Enter your email for a new one.", "err");
  if (!r.ok) { show("mine"); $("who").textContent = "Couldn't load your alerts. Refresh in a minute."; return; }
  const d = await r.json();
  show("mine");
  $("who").textContent = `Alerts for ${d.email}`;
  if (justConfirmed) {
    $("banner").innerHTML = `<div class="msg ok">Confirmed. Alerts are on. You can always get back here from <b>My alerts</b> at the top of Hawkeye.<span id="tip"></span></div>`;
    fetch("/api/config").then(r => r.json()).then(cfg => {
      if (cfg.sender_email && $("tip")) $("tip").innerHTML = `<br><b>One more thing:</b> add <b>${esc(cfg.sender_email)}</b> to your contacts so seat alerts go to your inbox, not spam.`;
    }).catch(() => {});
  }
  else if (staleLink) $("banner").innerHTML = `<div class="msg err">That confirmation link was replaced by a newer email, or the request expired. Use the latest email, or add the sections again from here.</div>`;
  else if (!d.confirmed) $("banner").innerHTML = `<div class="msg err">Not confirmed yet. Click the link in your confirmation email to turn alerts on.</div>`;
  else $("banner").innerHTML = "";
  $("list").innerHTML = d.watches.length ? d.watches.map(w => {
    const seats = w.pending ? `<span class="badge pending">waiting for you</span>`
      : w.seats_available == null ? "" : w.seats_available > 0
      ? `<span class="badge open">${w.seats_available} open</span>` : `<span class="badge full">full</span>`;
    return `<div class="sec" style="cursor:default;align-items:center"><div class="main">
      <div class="top"><span>${esc(w.subject)} ${esc(w.course_number)} ${esc(w.section)} · ${esc(w.term_desc)}</span>${seats}</div>
      <div class="meta">${esc(w.title)}</div>
      <div class="meta mono">CRN ${esc(w.crn)} · ${w.pending ? "not watched until you confirm it from your email, or add it again here" : "checked " + ago(w.last_checked)}${w.last_notified ? " · last alert " + ago(w.last_notified) : ""}</div></div>
      <button class="ghost" data-id="${w.id}" aria-label="Stop watching ${esc(w.subject)} ${esc(w.course_number)} ${esc(w.section)}">Remove</button></div>`;
  }).join("") : `<div class="sec" style="cursor:default"><p class="meta">You're not watching anything right now.</p></div>`;
}

$("list").addEventListener("click", async e => {
  const id = e.target.dataset?.id; if (!id) return;
  e.target.disabled = true;
  try { await post("/api/manage/remove", { token, watch_id: Number(id) }); load(); }
  catch (err) { e.target.disabled = false; $("banner").innerHTML = `<div class="msg err">${esc(err.message)}</div>`; }
});
$("stopAll").addEventListener("click", async () => {
  if (!confirm("Stop all alerts and delete your email from Hawkeye?")) return;
  try { await post("/api/manage/remove", { token }); showFind("All alerts stopped and your email was deleted."); }
  catch (err) { $("banner").innerHTML = `<div class="msg err">${esc(err.message)}</div>`; }
});
$("forget").addEventListener("click", e => { e.preventDefault(); showFind("This browser no longer remembers your alerts page. Your alerts are still on."); });

/* ---------- "email me my link" ---------- */
let captchaWidget = null, captchaLoaded = false;
function loadCaptcha() {
  if (captchaLoaded) return; captchaLoaded = true;
  fetch("/api/config").then(r => r.json()).then(cfg => {
    if (!cfg.turnstile_site_key) return;
    window.onTurnstileLoad = () => { captchaWidget = turnstile.render("#captcha", { sitekey: cfg.turnstile_site_key, theme: "auto" }); };
    const s = document.createElement("script");
    s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=onTurnstileLoad";
    s.async = true; document.head.appendChild(s);
  }).catch(() => {});
}
const captchaToken = () => { try { return captchaWidget !== null ? turnstile.getResponse(captchaWidget) : null; } catch { return null; } };

$("findForm").addEventListener("submit", async e => {
  e.preventDefault();
  const email = $("findEmail").value.trim();
  $("findBtn").disabled = true; $("findMsg").innerHTML = "";
  try {
    const r = await post("/api/access-link", { email, captcha: captchaToken() });
    store.set("email", email);
    let text = `If <b>${esc(email)}</b> is signed up, a link to your alerts is on its way. It can take a minute, so check spam too. You can ask for a new one every 10 minutes.`;
    if (r.email_mode === "log") text += `<br><small>Test mode: emails aren't sent. The link is printed in the server's PowerShell window.</small>`;
    $("findMsg").innerHTML = `<div class="msg ok">${text}</div>`;
  } catch (err) { $("findMsg").innerHTML = `<div class="msg err">${esc(err.message)}</div>`; }
  finally { $("findBtn").disabled = false; try { if (captchaWidget !== null) turnstile.reset(captchaWidget); } catch {} }
});

load();
