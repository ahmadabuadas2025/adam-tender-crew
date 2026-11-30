// ADAM Tender Desk. Talks only to this local server's /api/ endpoints.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (x) => (x == null ? "—" : Number(x).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const human = (s) => String(s ?? "").replaceAll("_", " ").toLowerCase().replace(/^./, (c) => c.toUpperCase());
const time = (iso) => { const d = new Date(iso); return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":"); };

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(body.detail || "Request failed"), { status: res.status, body });
  return body;
}

const S = { overview: null, runId: null, after: 0, timer: null, outputs: {}, selected: null, pinned: false, live: false };

/* ---------------- views ---------------- */
function show(view) {
  $$(".view").forEach((v) => (v.hidden = v.id !== `view-${view}`));
  $$(".tab").forEach((t) => (t.dataset.view === view ? t.setAttribute("aria-current", "page") : t.removeAttribute("aria-current")));
  if (location.hash !== `#${view}`) history.replaceState(null, "", `#${view}`);
  if (view === "packages") loadPackages();
  if (view === "catalog") loadCatalog();
}
$$(".tab").forEach((t) => t.addEventListener("click", () => show(t.dataset.view)));
window.addEventListener("hashchange", () => {
  const v = location.hash.slice(1);
  if (["relay", "packages", "catalog"].includes(v) && $(`#view-${v}`).hidden) show(v);
});

/* ---------------- relay ---------------- */
async function init() {
  S.overview = await api("/api/overview");
  const { llm, inbox, counts } = S.overview;
  $("#llm").innerHTML = llm.model
    ? `<b>${esc(llm.provider)}</b>${esc(llm.model.split("/").slice(-1)[0])}`
    : `<b>No model key</b>Dry runs only`;
  $("#live-note").textContent = llm.model ? `Each agent reasons with ${llm.model.split("/").slice(-1)[0]}. Takes a few minutes.` : "Add an API key to .env to enable.";
  $('input[value="live"]').disabled = !llm.model;
  $("#inbox").innerHTML = inbox.map((f, i) => `
    <label class="file"><input type="radio" name="file" value="${esc(f.name)}" ${i === 0 || f.name === "SAMPLE_tvtc_ev_lab.md" ? "checked" : ""}>
      <span><b>${esc(f.name)}</b><small>${f.name.includes("scam") ? "Fictional scam, to watch the verifier stop it" : f.sample ? "Fictional sample tender" : `${Math.ceil(f.size / 1024)} KB`}</small></span></label>`).join("") || `<p class="empty">Drop tender files into tenders/inbox/.</p>`;
  setCount(counts.pending);
  drawTrack();
  await loadRuns();
  const hash = location.hash.slice(1);
  show(["relay", "packages", "catalog"].includes(hash) ? hash : "relay");
}

function setCount(n) {
  const c = $("#pending-count");
  c.hidden = !n; c.textContent = n || "";
}

function drawTrack() {
  $("#track").innerHTML = `<span class="rail-fill" id="rail"></span>` + S.overview.agents.map((a, i) => `
    <li><button class="desk" data-agent="${a.key}" data-state="idle" aria-pressed="false" title="${esc(a.goal)}">
      <span class="num">${i + 1}</span>
      <span class="d-name">${esc(a.name)}</span>
      <span class="now">Waiting</span>
      <span class="stamp-slot"></span>
    </button></li>`).join("");
  $$(".desk").forEach((d) => d.addEventListener("click", () => { S.pinned = true; select(d.dataset.agent); }));
}

function desk(key) { return $(`.desk[data-agent="${key}"]`); }

function setRail() {
  const keys = S.overview.agents.map((a) => a.key);
  const done = keys.filter((k) => desk(k).dataset.state === "done").length;
  const working = keys.findIndex((k) => desk(k).dataset.state === "working");
  const reach = working >= 0 ? working : Math.max(0, done - 1);
  $("#rail").style.width = `${(reach / (keys.length - 1)) * 92}%`;
}

async function loadRuns() {
  const runs = await api("/api/runs");
  $("#runs").innerHTML = runs.map((r) => {
    const st = r.finished ? r.status || "done" : "running";
    return `<li><button data-run="${esc(r.run_id)}" aria-current="${r.run_id === S.runId}">
      <i class="dot ${esc(st)}"></i>
      <span><span class="r-name">${esc(r.label || r.run_id)}</span>
      <span class="r-meta">${esc(r.mode === "live" ? "Live" : r.mode === "dry" ? "Dry run" : human(r.mode))}, ${esc(r.started ? new Date(r.started).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "")}</span></span>
    </button></li>`;
  }).join("") || `<li class="empty">No runs yet.</li>`;
  $$("#runs button").forEach((b) => b.addEventListener("click", () => attach(b.dataset.run)));
}

$("#go").addEventListener("click", async () => {
  const file = $('input[name="file"]:checked')?.value;
  const mode = $('input[name="mode"]:checked').value;
  const err = $("#go-error");
  err.hidden = true;
  try {
    $("#go").disabled = true;
    const { run_id } = await api("/api/runs", { method: "POST", body: JSON.stringify({ file, mode, pace: 0.9 }) });
    attach(run_id);
    loadRuns();
  } catch (e) {
    err.textContent = e.message; err.hidden = false; $("#go").disabled = false;
  }
});

function attach(runId) {
  clearTimeout(S.timer);
  Object.assign(S, { runId, after: 0, outputs: {}, selected: null, pinned: false });
  drawTrack();
  $("#feed").innerHTML = "";
  $("#inspector").innerHTML = `<p class="empty">Each desk's structured output appears here once it finishes.</p>`;
  $("#insp-title").textContent = "What the agent produced";
  $("#insp-sub").textContent = "Select a desk to read its work.";
  if (window.matchMedia("(max-width: 980px)").matches) $("#dossier").scrollIntoView({ behavior: "smooth", block: "start" });
  $("#dossier-label").textContent = `Run ${runId}`;
  $("#dossier-title").textContent = "Opening the file…";
  $("#dossier-status").textContent = "";
  $$("#runs button").forEach((b) => b.setAttribute("aria-current", b.dataset.run === runId));
  poll();
}

async function poll() {
  const runId = S.runId;
  try {
    const { events, alive } = await api(`/api/runs/${encodeURIComponent(runId)}/events?after=${S.after}`);
    if (runId !== S.runId) return;
    const replay = events.length > 12 && S.after === 0;
    for (const ev of events) {
      S.after = ev.seq; // advance first so one bad event can never loop
      try { handle(ev, replay); } catch (err) { console.error("event", ev.type, err); }
    }
    const finished = events.some((e) => e.type === "run_finished") || (!alive && S.after > 0 && $("#go").disabled === false);
    if (events.some((e) => e.type === "run_finished")) { $("#go").disabled = false; loadRuns(); refreshCount(); return; }
    if (!finished) S.timer = setTimeout(poll, 450);
  } catch { S.timer = setTimeout(poll, 1500); }
}

async function refreshCount() {
  const o = await api("/api/overview"); setCount(o.counts.pending);
}

const NAMES = () => Object.fromEntries(S.overview.agents.map((a) => [a.key, a.name]));

function feed(ev, cls, text) {
  if (!text) return;
  const who = ev.agent ? `<span class="who">${esc(NAMES()[ev.agent] || ev.agent)}</span> ` : "";
  const li = document.createElement("li");
  li.className = cls;
  li.innerHTML = `<time>${esc(time(ev.ts))}</time><span class="msg">${cls === "tool" ? "" : who}${esc(text)}</span>`;
  const list = $("#feed");
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.append(li);
  if (atBottom) list.scrollTop = list.scrollHeight;
}

function handle(ev, replay) {
  const d = ev.data || {};
  switch (ev.type) {
    case "run_started":
      S.live = d.mode === "live";
      $("#dossier-title").textContent = d.file || "Tender search";
      $("#dossier-status").textContent = S.live ? `Live agents with ${d.model || "the model"}` : "Dry run: rules and tools only, fake prices";
      feed(ev, "", ev.message);
      break;
    case "agent_started": {
      const k = desk(ev.agent); if (!k) break;
      k.dataset.state = "working";
      $(".now", k).textContent = "Working";
      setRail();
      feed(ev, "", `started: ${d.task || ""}`);
      break;
    }
    case "tool_called": {
      const k = desk(ev.agent); if (k) $(".now", k).textContent = `Using ${d.tool}`;
      const args = Object.entries(d.args || {}).filter(([kk]) => !["price_list_path", "text"].includes(kk))
        .map(([kk, v]) => `${kk}=${typeof v === "string" ? v : JSON.stringify(v)}`).join(", ");
      feed(ev, "tool", `${d.tool}(${args.length > 140 ? args.slice(0, 140) + "…" : args})`);
      break;
    }
    case "agent_thought":
      feed(ev, "thought", ev.message);
      break;
    case "agent_finished": {
      const k = desk(ev.agent); if (!k) break;
      k.dataset.state = "done";
      $(".now", k).textContent = "";
      $(".stamp-slot", k).replaceChildren();
      const st = document.createElement("span");
      st.className = `stamp ${d.tone === "warn" ? "warn" : d.tone === "stop" ? "stop" : ""} ${replay ? "" : "landed"}`;
      st.style.setProperty("--tilt", `${(Math.random() * 7 - 4.5).toFixed(1)}deg`);
      st.textContent = d.stamp;
      $(".stamp-slot", k).replaceChildren(st);
      S.outputs[ev.agent] = d.output;
      if (ev.agent === "scout" && d.output) {
        $("#dossier-title").textContent = d.output.title_en || $("#dossier-title").textContent;
        $("#dossier-label").textContent = [d.output.tender_ref, d.output.buyer_name].filter(Boolean).join(", ");
      }
      setRail();
      feed(ev, `finished ${d.tone || ""}`, ev.message);
      if (!S.pinned) select(ev.agent);
      break;
    }
    case "handoff":
      feed(ev, "handoff", `hands the file to ${NAMES()[d.to] || d.to}${d.what ? ` (${d.what})` : ""}`);
      break;
    case "guardrail":
      feed(ev, "finished warn", ev.message);
      break;
    case "tender_stopped":
      $$(".desk").forEach((k) => { if (k.dataset.state === "idle") { k.dataset.state = "skipped"; $(".now", k).textContent = "Skipped"; } });
      $("#dossier-status").innerHTML = `<b>Stopped by the verifier.</b> The other desks were skipped. Saved under rejected packages.`;
      feed(ev, "stopped outcome", ev.message);
      break;
    case "package_written":
      $("#dossier-status").innerHTML = `${esc(human(d.recommendation))}, score ${esc(d.score)}/100. <a href="#packages" data-open="${esc(d.package_id)}">Read the package and decide</a>`;
      $("#dossier-status a").addEventListener("click", (e) => { e.preventDefault(); openPackage(d.package_id, "pending"); });
      feed(ev, "finished outcome", ev.message);
      break;
    case "error":
      feed(ev, "error", ev.message);
      if (ev.agent && desk(ev.agent)) $(".now", desk(ev.agent)).textContent = "Failed";
      $("#dossier-status").textContent = ev.message;
      break;
    case "run_finished":
      $$(".desk").forEach((k) => { if (k.dataset.state === "working") k.dataset.state = "idle"; });
      setRail();
      break;
    default:
      feed(ev, "", ev.message);
  }
}

function select(key) {
  S.selected = key;
  $$(".desk").forEach((d) => d.setAttribute("aria-pressed", d.dataset.agent === key));
  const name = NAMES()[key];
  const out = S.outputs[key];
  $("#insp-title").textContent = name;
  const a = S.overview.agents.find((x) => x.key === key);
  $("#insp-sub").innerHTML = a ? `${esc(a.goal)}<span class="tools-used">Tools: ${a.tools.map(esc).join(", ")}</span>` : "";
  $("#inspector").innerHTML = out ? (RENDER[key] || renderJSON)(out) : `<p class="empty">${esc(name)} has not finished yet.</p>`;
}

/* ---- readable renderers for each agent's output ---- */
const kv = (pairs) => `<dl class="kv">${pairs.filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>`;
const list = (title, items, cls = "") => items?.length ? `<div class="block ${cls}"><h4>${esc(title)}</h4><ul>${items.map((i) => `<li>${esc(i)}</li>`).join("")}</ul></div>` : "";
const tone = { full: "ok", partial: "warn", none: "stop", met: "ok", not_met: "stop", unknown: "warn", not_applicable: "info" };
const renderJSON = (o) => `<pre>${esc(JSON.stringify(o, null, 2))}</pre>`;

const RENDER = {
  scout: (t) => kv([
    ["Reference", esc(t.tender_ref)], ["Buyer", `${esc(t.buyer_name)} <span class="tag info">${esc(t.buyer_type)}</span>`],
    ["Source", esc(t.source)], ["Deadline", esc(t.submission_deadline || "Not stated")],
    ["Bid bond", t.bid_bond_percent != null ? `${esc(t.bid_bond_percent)}%` : "Not stated"],
    ["Contact", esc(t.contact_email || "Not stated")], ["City", esc(t.location_city)], ["Language", esc(t.language)],
  ]) + list("Requested items, as written", t.requested_items) + list("Conditions", (t.notes || "").split(";").map((s) => s.trim()).filter(Boolean)),

  verifier: (v) => `<div class="verdict"><span class="stamp ${v.recommendation === "stop" ? "stop" : v.recommendation === "proceed" ? "" : "warn"}">${esc(human(v.trust_level))}</span>
      <p>${v.recommendation === "stop" ? "Stop. Do not pay or send anything." : v.recommendation === "proceed" ? "Proceed: the buyer and tender check out." : "Proceed with caution."}</p></div>` +
    kv([["Known buyer", esc(v.matched_known_buyer || "Not in the list")], ["Official domain", esc(v.official_domain || "—")],
        ["Contact domain", v.contact_domain_ok == null ? "Not checked" : v.contact_domain_ok ? "Matches the buyer" : "Does not match"],
        ["Official source", v.found_on_official_source == null ? "Unknown" : v.found_on_official_source ? "Yes" : "No"],
        ["Enough time", v.deadline_ok ? "Yes" : "No"]]) +
    list("Red flags", v.red_flags, "flags") + list("Evidence", v.evidence),

  matcher: (f) => `<p class="muted">${esc(human(f.overall_fit))} fit, ${esc(f.coverage_percent)}% of lines covered.</p>
    <table class="data"><thead><tr><th>Requested</th><th>T-TECKS product</th><th>Match</th><th class="n">Score</th></tr></thead><tbody>
    ${f.lines.map((l) => `<tr><td>${esc(l.requested_item)}${l.gaps.length ? `<div class="gaps">${l.gaps.map(esc).join("<br>")}</div>` : ""}</td>
      <td>${l.ttecks_product_id ? `${esc(l.ttecks_product_name)}<div class="gaps">${esc(l.ttecks_product_id)}</div>` : "No match"}</td>
      <td><span class="tag ${tone[l.match_level]}">${esc(human(l.match_level))}</span>${l.brand_name_spec_risk ? ` <span class="tag stop">Brand named</span>` : ""}</td>
      <td class="n">${esc(l.match_score)}</td></tr>`).join("")}</tbody></table>` + list("Questions for T-TECKS", f.questions_for_ttecks),

  compliance: (c) => `<div class="callout ${c.bidder_route === "NOT_ELIGIBLE" ? "stop" : "ok"}"><b>Route: ${esc(human(c.bidder_route))}.</b> ${esc(c.route_reason)}</div>
    ${list("Blocking issues", c.blocking_issues)}
    <table class="data"><thead><tr><th>Rule</th><th>Requirement</th><th>Owner</th><th>Status</th></tr></thead><tbody>
    ${c.requirements.filter((r) => r.applies).map((r) => `<tr><td>${esc(r.rule_id)}</td><td>${esc(r.description)}${r.action_needed ? `<div class="gaps">${esc(r.action_needed)}</div>` : ""}</td>
      <td>${esc(r.owner ? human(r.owner) : "")}</td><td><span class="tag ${tone[r.status]}">${esc(human(r.status))}</span>${r.blocking ? ` <span class="tag stop">Blocking</span>` : ""}</td></tr>`).join("")}
    </tbody></table>` + kv([["Local content", esc(c.local_content_impact)], ["Electrical", esc(c.electrical_notes)]]),

  pricing: (q) => `${q.complete ? "" : `<div class="callout">Incomplete: ${esc(q.missing_costs.length)} line(s) need a T-TECKS quote before this can go.</div>`}
    <table class="data"><thead><tr><th>Line</th><th class="n">Qty</th><th class="n">Unit SAR ex VAT</th><th class="n">Total SAR ex VAT</th></tr></thead><tbody>
    ${q.lines.map((l) => `<tr><td>${esc(l.description)}${l.status !== "priced" ? ` <span class="tag warn">Needs quote</span>` : `<div class="gaps">T-TECKS cost ${money(l.ttecks_unit_cost_usd)} USD, landed ${money(l.landed_unit_cost_sar)} SAR</div>`}</td>
      <td class="n">${esc(l.quantity)}</td><td class="n">${money(l.unit_price_sar_ex_vat)}</td><td class="n">${money(l.line_total_sar_ex_vat)}</td></tr>`).join("")}
    <tr><td>Training and travel</td><td></td><td></td><td class="n">${money(q.services_sar)}</td></tr></tbody>
    <tfoot><tr><td colspan="3">Subtotal ex VAT</td><td class="n">${money(q.subtotal_sar_ex_vat)}</td></tr>
    <tr><td colspan="3">VAT 15%</td><td class="n">${money(q.vat_sar)}</td></tr>
    <tr><td colspan="3">Total inc VAT</td><td class="n">${money(q.total_sar_inc_vat)}</td></tr></tfoot></table>` +
    kv([["ADAM gross margin", q.adam_gross_margin_sar != null ? `${money(q.adam_gross_margin_sar)} SAR (${esc(q.adam_gross_margin_percent)}%)` : "—"],
        ["Bid bond", q.bid_bond_amount_sar != null ? `${money(q.bid_bond_amount_sar)} SAR` : "—"]]) + list("Assumptions", q.assumptions),

  writer: (p) => `<p>Five documents drafted. Every fact that could not be verified is left as a placeholder for a person to fill.</p>` +
    kv([["Placeholders", `<span class="tag ${p.placeholders.length ? "warn" : "ok"}">${esc(p.placeholders.length)}</span>`],
        ["Arabic summary", p.arabic_summary_md ? "Included" : "Not required"]]) +
    list("Placeholders to fill", p.placeholders.map((x) => x.replace(/^\[PLACEHOLDER:\s*|\]$/g, ""))) + list("Attachments needed", p.attachments_needed),

  manager: (m) => `<div class="verdict"><span class="stamp ${m.recommendation === "GO" ? "" : m.recommendation === "NO_GO" ? "stop" : "warn"}">${esc(human(m.recommendation))}</span>
      <p><b>${esc(m.score)}/100.</b> ${esc(m.deadline_summary)}</p></div>
    <div class="bars">${Object.entries(m.scorecard).map(([k, v]) => {
      const max = { buyer_trust: 20, product_fit: 30, eligibility: 20, margin: 15, timeline: 15 }[k] || 100;
      return `<div class="bar"><span>${esc(human(k))}</span><span class="track-b"><i style="width:${(v / max) * 100}%"></i></span><span class="n">${esc(v)} / ${max}</span></div>`; }).join("")}</div>` +
    list("Why", m.reasons) + list("Conditions before submitting", m.conditions) + list("Consistency errors", m.consistency_errors) + list("Next human steps", m.next_human_steps),
};

$("#show-tools").addEventListener("change", (e) => document.body.classList.toggle("hide-tools", !e.target.checked));

/* ---------------- packages ---------------- */
let pkgStatus = "pending";
let currentPkg = null;
$$(".seg button").forEach((b) => b.addEventListener("click", () => { pkgStatus = b.dataset.status; loadPackages(); }));

async function loadPackages() {
  $$(".seg button").forEach((b) => b.setAttribute("aria-selected", b.dataset.status === pkgStatus));
  const all = await api("/api/packages");
  setCount(all.pending.length);
  const rows = all[pkgStatus];
  $("#pkgs").innerHTML = rows.map((p) => {
    const rec = p.recommendation || p.status;
    const t = rec === "GO" ? "ok" : rec === "NO_GO" || rec === "STOPPED" ? "stop" : "warn";
    const days = p.days_left == null ? "" : p.days_left < 0 ? "Deadline passed" : `${p.days_left} days left`;
    return `<li><button data-id="${esc(p.package_id)}" aria-current="${p.package_id === currentPkg}">
      <span class="p-title">${esc(p.title || p.package_id)}</span>
      <span class="p-meta"><span class="tag ${t}">${esc(human(rec))}</span>${p.score != null ? `<span>${esc(p.score)}/100</span>` : ""}<span>${esc(days)}</span>${p.sample ? `<span>Sample</span>` : ""}</span>
    </button></li>`;
  }).join("") || `<li class="empty">${pkgStatus === "pending" ? "Nothing is waiting. Run the crew on a tender to create a package." : `No ${pkgStatus} packages.`}</li>`;
  $$("#pkgs button").forEach((b) => b.addEventListener("click", () => openPackage(b.dataset.id)));
}

async function openPackage(id, status) {
  if (status) pkgStatus = status;
  if ($("#view-packages").hidden) show("packages");
  currentPkg = id;
  await loadPackages();
  const p = await api(`/api/packages/${encodeURIComponent(id)}`);
  const meta = p.data.meta || {};
  const memo = p.data.memo || {};
  const quote = p.data.quote || {};
  const rec = memo.recommendation || meta.recommendation || "STOPPED";
  const t = rec === "GO" ? "" : rec === "NO_GO" || rec === "STOPPED" ? "stop" : "warn";
  const docs = p.docs;
  const days = meta.submission_deadline ? Math.round((new Date(meta.submission_deadline) - new Date(S.overview.today)) / 864e5) : null;
  $("#pkg").innerHTML = `
    <header class="pkg-head">
      <div><p class="muted">${esc([meta.tender_ref, meta.buyer].filter(Boolean).join(", "))}</p>
        <h2>${esc(meta.title || id)}</h2>
        <p class="sub">${meta.sample ? "Sample built from fictional data and fake prices. " : ""}Package ${esc(id)}</p></div>
      <span class="stamp ${t}">${esc(human(rec))}</span>
    </header>
    <div class="facts">
      ${memo.score != null ? `<div><span>Score</span><b>${esc(memo.score)}/100</b></div>` : ""}
      ${quote.total_sar_inc_vat != null ? `<div><span>Total inc VAT</span><b>SAR ${money(quote.total_sar_inc_vat)}</b></div>` : quote.lines ? `<div><span>Total</span><b>Needs quote</b></div>` : ""}
      ${quote.adam_gross_margin_percent != null ? `<div><span>ADAM margin</span><b>${esc(quote.adam_gross_margin_percent)}%</b></div>` : ""}
      ${days != null ? `<div><span>Deadline</span><b>${esc(meta.submission_deadline)}${days >= 0 ? `, ${days} days` : ", passed"}</b></div>` : ""}
      ${meta.bidder_route ? `<div><span>Bidder route</span><b>${esc(human(meta.bidder_route))}</b></div>` : ""}
    </div>
    <div class="pkg-body">
      <div class="docs">
        <div class="doc-tabs" role="tablist">${docs.map((d, i) => `<button role="tab" data-i="${i}" aria-selected="${i === 0}">${esc(d.title)}${d.placeholders ? `<span class="ph">${d.placeholders}</span>` : ""}</button>`).join("")}</div>
        <div class="doc" id="doc"></div>
      </div>
      <aside class="decide" id="decide"></aside>
    </div>`;
  const showDoc = (i) => {
    $$(".doc-tabs button").forEach((b) => b.setAttribute("aria-selected", Number(b.dataset.i) === i));
    const d = docs[i];
    const el = $("#doc");
    el.classList.toggle("rtl", d.rtl);
    el.innerHTML = d.html.replace(/\[PLACEHOLDER:[^\]]*\]/g, (m) => `<mark class="ph">${m}</mark>`);
  };
  $$(".doc-tabs button").forEach((b) => b.addEventListener("click", () => showDoc(Number(b.dataset.i))));
  if (docs.length) showDoc(0);
  renderDecision(id, p, memo);
}

function renderDecision(id, p, memo) {
  const el = $("#decide");
  if (p.status !== "pending") {
    const meta = p.data.meta || {};
    el.innerHTML = `<h3>${p.status === "approved" ? "Approved" : "Rejected"}</h3>
      ${meta.decided_by ? `<p class="note">By ${esc(meta.decided_by)}${meta.decision_note ? `: ${esc(meta.decision_note)}` : ""}</p>` : ""}
      ${p.status === "approved" ? `<p class="note">Submit by hand. This system never submits.</p>` + list("Next steps", memo.next_human_steps || []) : ""}
      ${meta.reason ? `<p class="note">${esc(meta.reason)}</p>` : ""}`;
    return;
  }
  const name = localStorage.getItem("approver") || "";
  const nogo = memo.recommendation === "NO_GO";
  el.innerHTML = `
    <h3>Your decision</h3>
    ${p.blockers.length ? `<div><p class="note">Approval is blocked until these are fixed:</p><ul class="blockers">${p.blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>`
      : `<div class="callout ok">Ready to approve. Approving does not submit anything.</div>`}
    <form id="approve-form">
      <label>Your name<input name="by" required value="${esc(name)}" autocomplete="name"></label>
      <label>Note<textarea name="note" placeholder="What you checked"></textarea></label>
      ${nogo ? `<label>Reason to override NO GO<textarea name="override_reason" placeholder="Required to approve a NO GO"></textarea></label>` : ""}
      <button class="primary" ${p.blockers.length ? "disabled" : ""}>Approve package</button>
    </form>
    <form id="reject-form">
      <label>Reason to reject<textarea name="reason" required placeholder="Why we will not bid"></textarea></label>
      <button class="reject-btn">Reject package</button>
    </form>
    <p class="note">Fill placeholders by editing the files in outputs/pending/${esc(id)}/, then reload this page.</p>
    <p id="decide-msg" role="alert"></p>`;
  const submit = (path, form) => async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(form));
    const byName = body.by || $('#approve-form [name="by"]').value;
    if (!byName) { $("#decide-msg").innerHTML = `<span class="form-error">Enter your name first.</span>`; return; }
    body.by = byName; localStorage.setItem("approver", byName);
    try {
      const r = await api(`/api/packages/${encodeURIComponent(id)}/${path}`, { method: "POST", body: JSON.stringify(body) });
      pkgStatus = path === "approve" ? "approved" : "rejected";
      await openPackage(id);
      if (r.next_steps) $("#decide").insertAdjacentHTML("afterbegin", `<div class="callout ok">Approved. Now do these by hand:</div>`);
    } catch (err) {
      const reasons = err.body?.reasons || [err.message];
      $("#decide-msg").innerHTML = `<ul class="blockers">${reasons.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
    }
  };
  $("#approve-form").addEventListener("submit", submit("approve", $("#approve-form")));
  $("#reject-form").addEventListener("submit", submit("reject", $("#reject-form")));
}

/* ---------------- catalog ---------------- */
let catalogLoaded = false;
async function loadCatalog(q = "") {
  const data = await api(`/api/catalog?q=${encodeURIComponent(q)}`);
  if (q) {
    $("#cat-results").innerHTML = data.results.map((r) => `<li><span class="score">${esc(r.score)}</span>
      <span><b>${esc(r.name)}</b><div class="gaps">${esc(r.id)}, ${esc(r.category)}${r.description ? `: ${esc(r.description)}` : ""}</div></span>
      <span class="tag ${r.score >= 70 ? "ok" : r.score >= 45 ? "warn" : "stop"}">${r.score >= 70 ? "Strong" : r.score >= 45 ? "Partial" : "Too weak"}</span></li>`).join("")
      || `<li class="empty">No product matches. The matcher would answer "no match".</li>`;
  }
  if (catalogLoaded) return;
  catalogLoaded = true;
  const byCat = {};
  data.products.forEach((p) => (byCat[p.category] ||= []).push(p));
  $("#cat-table").innerHTML = Object.entries(byCat).map(([cat, ps]) => `<section class="cat-cat"><h2>${esc(cat)} <span class="muted">(${ps.length})</span></h2>
    <table class="data"><thead><tr><th>Code</th><th>Product</th><th>Power for KSA (60 Hz)</th><th>KSA fit</th><th>Price on file</th></tr></thead><tbody>
    ${ps.map((p) => `<tr><td>${esc(p.id)}</td><td>${esc(p.name)}${p.description ? `<div class="gaps">${esc(p.description)}</div>` : `<div class="gaps">Specs not yet read from T-TECKS</div>`}</td>
      <td><span class="tag ${p.ksa_power_ok === "yes" ? "ok" : p.ksa_power_ok === "needs_60hz_version" ? "stop" : "warn"}">${esc(p.ksa_power_ok === "yes" ? "Rated 60 Hz" : p.ksa_power_ok === "needs_60hz_version" ? "Needs 60 Hz version" : "Confirm")}</span></td>
      <td>${esc(human(p.ksa_fit))}</td><td>${p.has_price ? `<span class="tag ok">Yes</span>` : `<span class="tag warn">Needs quote</span>`}</td></tr>`).join("")}
    </tbody></table></section>`).join("");
}
$("#cat-form").addEventListener("submit", (e) => { e.preventDefault(); loadCatalog($("#cat-q").value); });

init().catch((e) => { document.body.insertAdjacentHTML("afterbegin", `<p class="form-error" style="padding:1rem">Could not reach the server: ${esc(e.message)}</p>`); });
