const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const store = { get: k => { try { return localStorage.getItem(k); } catch { return null; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch {} } };
let current = null, mode = "course";

/* ---------- optional CAPTCHA (Cloudflare Turnstile), only if the server has keys ---------- */
let captchaWidget = null, senderEmail = null;
fetch("/api/config").then(r => r.json()).then(cfg => {
  senderEmail = cfg.sender_email;
  document.querySelectorAll(".sender-email").forEach(el => { if (senderEmail) el.textContent = senderEmail; });
  if (!cfg.turnstile_site_key) return;
  window.onTurnstileLoad = () => { captchaWidget = turnstile.render("#captcha", { sitekey: cfg.turnstile_site_key, theme: "auto" }); };
  const s = document.createElement("script");
  s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=onTurnstileLoad";
  s.async = true; document.head.appendChild(s);
}).catch(() => {});
function captchaToken() { try { return captchaWidget !== null ? turnstile.getResponse(captchaWidget) : null; } catch { return null; } }
function resetCaptcha() { try { if (captchaWidget !== null) turnstile.reset(captchaWidget); } catch {} }

/* ---------- hero stage ---------- */
const stage = $("stage"), reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
let timers = [];
function playStage() {
  timers.forEach(clearTimeout); timers = [];
  stage.classList.remove("is-open", "mailed", "checking");
  $("count").textContent = "0/50"; $("state").textContent = "FULL"; $("tickLabel").textContent = "checking LORIS";
  const finish = () => { stage.classList.add("is-open", "mailed"); $("count").textContent = "2/50"; $("state").textContent = "OPEN"; $("tickLabel").textContent = "change found · email sent"; };
  if (reduce) return finish();
  timers.push(setTimeout(() => stage.classList.add("checking"), 700));
  timers.push(setTimeout(() => { $("count").textContent = "1/50"; }, 1900));
  timers.push(setTimeout(() => { $("count").textContent = "2/50"; $("state").textContent = "OPEN"; stage.classList.add("is-open"); $("tickLabel").textContent = "change found"; }, 2150));
  timers.push(setTimeout(() => { stage.classList.add("mailed"); $("tickLabel").textContent = "change found · email sent"; }, 2900));
}
new IntersectionObserver((e, o) => { if (e[0].isIntersecting) { playStage(); o.disconnect(); } }, { threshold: .5 }).observe(stage);
$("replay").onclick = playStage;

/* ---------- tool ---------- */
async function api(path, opts) {
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || "Something went wrong. Try again in a minute.");
  return data;
}
function msg(el, text, kind) { $(el).innerHTML = text ? `<div class="msg ${kind}">${text}</div>` : ""; }

async function loadSubjects() {
  const sel = $("subject"), keep = sel.value || store.get("subject");
  sel.innerHTML = `<option value="">Loading subjects…</option>`;
  try {
    const list = await api(`/api/subjects?term=${$("term").value}`);
    sel.innerHTML = `<option value="">Choose a subject</option>` +
      list.map(s => `<option value="${esc(s.code)}">${esc(s.description)} (${esc(s.code)})</option>`).join("");
    if (keep && list.some(s => s.code === keep)) sel.value = keep;
  } catch (e) { sel.innerHTML = `<option value="">Couldn't load subjects</option>`; }
}

(async () => {
  try {
    const terms = await api("/api/terms");
    $("term").innerHTML = terms.map(t => `<option value="${esc(t.code)}">${esc(t.description)}</option>`).join("");
    const saved = store.get("email"); if (saved) $("email").value = saved;
    loadSubjects();
  } catch (e) { $("term").innerHTML = "<option>LORIS unavailable</option>"; msg("searchMsg", "Couldn't load terms from LORIS. Refresh the page in a minute.", "err"); }
})();
$("term").addEventListener("change", loadSubjects);
$("subject").addEventListener("change", () => store.set("subject", $("subject").value));

document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => {
  mode = t.dataset.mode;
  document.querySelectorAll(".tab").forEach(x => { x.classList.toggle("active", x === t); x.setAttribute("aria-selected", x === t); });
  const crnMode = mode === "crn";
  (crnMode ? $("termSlot") : $("courseFields")).prepend($("term").parentElement);
  $("courseFields").classList.toggle("hidden", crnMode); $("crnFields").classList.toggle("hidden", !crnMode);
  $("subject").required = $("course").required = !crnMode; $("crn").required = crnMode;
  $("searchBtn").textContent = crnMode ? "Find section" : "Show sections";
  msg("searchMsg");
}));

function sectionRow(s, checked) {
  const badge = s.is_open ? `<span class="badge open">${s.seats_available} open</span>` : `<span class="badge full">full · ${s.seats_total}</span>`;
  const wl = s.wait_total ? ` · waitlist ${s.wait_available}/${s.wait_total}` : "";
  return `<label class="sec"><input type="checkbox" value="${esc(s.crn)}" ${checked ? "checked" : ""}>
    <div class="main"><div class="top"><span>${esc(s.subject)} ${esc(s.course_number)} ${esc(s.section)} · ${esc(s.type)}</span>${badge}</div>
    <div class="meta">${esc(s.title)} · ${esc(s.instructor)}</div>
    <div class="meta mono">CRN ${esc(s.crn)} · ${esc(s.meetings)}${wl}</div></div></label>`;
}
function updateWatchBtn() {
  const n = document.querySelectorAll("#sections input:checked").length;
  $("watchBtn").textContent = n ? `Watch ${n} section${n > 1 ? "s" : ""}` : "Pick a section first";
  $("watchBtn").disabled = !n;
}
function showSections(secs, checkFn) {
  $("sections").innerHTML = secs.map(s => sectionRow(s, checkFn(s))).join("");
  $("pick").classList.remove("hidden"); $("notify").classList.remove("hidden"); msg("watchMsg"); updateWatchBtn();
}
function hideSteps() { $("pick").classList.add("hidden"); $("notify").classList.add("hidden"); }
$("sections").addEventListener("change", updateWatchBtn);

function busy(on, idleText) { $("searchBtn").disabled = on; $("searchBtn").textContent = on ? "Checking LORIS…" : idleText; }

$("search").addEventListener("submit", async e => {
  e.preventDefault(); msg("searchMsg");
  const term = $("term").value;
  if (mode === "crn") {
    const crn = $("crn").value.trim(); busy(true);
    try {
      const s = await api(`/api/crn?term=${term}&crn=${encodeURIComponent(crn)}`);
      current = { term, subject: s.subject, course: s.course_number };
      showSections([s], () => true);
    } catch (err) { msg("searchMsg", esc(err.message), "err"); hideSteps(); }
    finally { busy(false, "Find section"); }
    return;
  }
  const subject = $("subject").value, course = $("course").value.trim().toUpperCase();
  if (!subject) { msg("searchMsg", "Choose a subject first.", "err"); return; }
  busy(true);
  try {
    const secs = await api(`/api/sections?term=${term}&subject=${encodeURIComponent(subject)}&course=${encodeURIComponent(course)}`);
    if (!secs.length) { msg("searchMsg", `No sections of ${esc(subject)} ${esc(course)} in that term. Check the course number and the term.`, "err"); hideSteps(); return; }
    current = { term, subject, course };
    showSections(secs, s => !s.is_open);
  } catch (err) { msg("searchMsg", esc(err.message), "err"); }
  finally { busy(false, "Show sections"); }
});

$("watch-form").addEventListener("submit", async e => {
  e.preventDefault();
  const crns = [...document.querySelectorAll("#sections input:checked")].map(i => i.value);
  if (!crns.length) return msg("watchMsg", "Tick at least one section above.", "err");
  const email = $("email").value.trim();
  $("watchBtn").disabled = true; msg("watchMsg");
  try {
    const r = await api("/api/watch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, crns, captcha: captchaToken(), token: store.get("alertsToken"), ...current }) });
    store.set("email", email);
    let text;
    if (r.status === "added") {
      const n = r.added, k = r.already_watching, pl = x => x === 1 ? "" : "s";
      text = n ? `Added ${n} section${pl(n)} to your alerts.` : `You're already watching ${k === 1 ? "that section" : "those sections"}.`;
      if (n && k) text += ` (${k} you were already watching.)`;
      text += ` <a href="/manage">See My alerts</a>`;
    } else {
      text = `<b>Check ${esc(email)} for a confirmation email.</b> These sections start being watched once you click the link in it. ` +
             `Nothing there? Check spam, or try again in 10 minutes.`;
      if (senderEmail) text += `<br><b>Tip:</b> add <b>${esc(senderEmail)}</b> to your contacts so seat alerts don't land in spam.`;
      if (r.email_mode === "log") text += `<br><small>Test mode: emails aren't sent. The link is printed in the server's PowerShell window.</small>`;
    }
    msg("watchMsg", text, "ok");
  } catch (err) { msg("watchMsg", esc(err.message), "err"); }
  finally { updateWatchBtn(); resetCaptcha(); }
});
