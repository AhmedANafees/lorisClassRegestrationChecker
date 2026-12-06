const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ago = iso => { if (!iso) return "—"; const m = Math.round((Date.now() - new Date(iso)) / 60000); return m < 1 ? "just now" : m < 60 ? `${m}m ago` : m < 1440 ? `${Math.round(m/60)}h ago` : `${Math.round(m/1440)}d ago`; };
let key = (() => { try { return sessionStorage.getItem("adminKey") || ""; } catch { return ""; } })();

async function call(path, method = "GET") {
  const r = await fetch(path, { method, headers: { "x-admin-key": key } });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { const e = new Error(d.detail || "Failed"); e.status = r.status; throw e; }
  return d;
}

async function load() {
  try {
    const d = await call("/api/admin/overview");
    $("login").classList.add("hidden"); $("dash").classList.remove("hidden");
    const ec = d.email_counts, lr = d.last_run || {};
    $("stats").innerHTML = [
      [d.confirmed + " / " + d.subscribers, "confirmed users"],
      [d.requests.length, "sections watched"],
      [d.subjects_tracked, "LORIS requests / check"],
      [(ec.sent || 0), "emails sent"],
      [(ec.pending || 0) + " / " + (ec.failed || 0), "pending / failed"],
      [(lr.errors || []).length ? `${lr.errors.length} failed` : "ok", lr.consecutive_failures ? `last check · ${lr.consecutive_failures} bad in a row` : "last check status"],
      [lr.at ? ago(lr.at) : "not yet", d.check_interval > 0 ? `last check · every ${Math.round(d.check_interval/60)} min` : "last check · timer off"],
    ].map(([b, s]) => `<div class="stat"><b>${esc(b)}</b><span>${esc(s)}</span></div>`).join("");
    $("reqs").innerHTML = d.requests.length ? d.requests.map(r => `<tr>
      <td><b>${esc(r.subject)} ${esc(r.course_number)} ${esc(r.section)}</b><br><span class="meta">${esc(r.title)}</span></td>
      <td>${esc(r.term_desc)}</td><td class="mono">${esc(r.crn)}</td>
      <td>${r.confirmed_watchers}${r.watchers > r.confirmed_watchers ? ` <span class="meta">(+${r.watchers - r.confirmed_watchers} unconfirmed)</span>` : ""}</td>
      <td>${r.seats_available == null ? "—" : r.seats_available > 0 ? `<span class="badge open">${r.seats_available} open</span>` : `<span class="badge full">full</span>`}</td>
      <td>${ago(r.last_checked)}</td></tr>`).join("") : `<tr><td colspan="6" class="meta">No monitoring requests yet.</td></tr>`;
    $("log").innerHTML = d.log.length ? d.log.map(n => `<tr>
      <td>${ago(n.created_at)}</td><td>${esc(n.to)}</td><td>${esc(n.kind)}</td><td>${esc(n.subject)}</td>
      <td><span class="pill ${esc(n.status)}">${esc(n.status)}</span>${n.attempts > 1 ? ` <span class="meta">×${n.attempts}</span>` : ""}
        ${n.error ? `<br><span class="meta">${esc(n.error)}</span>` : ""}</td></tr>`).join("") : `<tr><td colspan="5" class="meta">No emails yet.</td></tr>`;
  } catch (e) {
    $("dash").classList.add("hidden"); $("login").classList.remove("hidden");
    if (key) $("loginMsg").innerHTML = `<div class="msg err">${esc(e.message)}</div>`;
  }
}

$("login").addEventListener("submit", e => {
  e.preventDefault(); key = $("pw").value;
  try { sessionStorage.setItem("adminKey", key); } catch {}
  load();
});
$("logout").onclick = () => { key = ""; try { sessionStorage.removeItem("adminKey"); } catch {} $("loginMsg").innerHTML = ""; load(); };
$("refresh").onclick = load;
$("runBtn").onclick = async () => {
  $("runBtn").disabled = true; $("runBtn").textContent = "Checking LORIS…";
  try {
    const r = await call("/api/admin/run-check", "POST");
    const errs = (r.errors || []);
    $("runMsg").innerHTML = `<div class="msg ${errs.length ? "err" : "ok"}">Checked ${r.subjects} subject(s): ${r.opened} opened, ${r.queued} alert(s) logged, ${r.sent} email(s) sent${r.failed ? `, ${r.failed} failed` : ""}.${errs.length ? "<br>" + errs.map(esc).join("<br>") : ""}</div>`;
    load();
  } catch (e) { $("runMsg").innerHTML = `<div class="msg err">${esc(e.message)}</div>`; }
  finally { $("runBtn").disabled = false; $("runBtn").textContent = "Run check now"; }
};
load();
