"use strict";
const $ = id => document.getElementById(id);
const state = { token: null, profile: null, page: "overview", expiry: null, action: null, approvalTab: null };
const API = "/v2/dashboard";
const POLICY = "/v2/policies";
const pages = {
  overview: ["Overview", "Request decisions, execution outcomes and current policy.", "◈"],
  activity: ["Action activity", "Inspect recorded gateway decisions and execution status.", "≡"],
  audit: ["Audit log", "Review recorded events, identities and decision reasons.", "▤"],
  approvals: ["Approvals", "Inspect exact requests and manage authorized reviews.", "✓"],
  policies: ["Policies", "Validate, publish and restore immutable tenant policies.", "▣"],
  tools: ["Submit action", "Prepare an exact tool request and submit it to the gateway.", "↗"]
};
function h(tag, cls, ...children) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  for (const child of children.flat()) if (child !== null && child !== undefined) node.append(child instanceof Node ? child : String(child));
  return node;
}
function button(text, cls, handler) {
  const b = h("button", cls, text); b.type = "button"; b.addEventListener("click", handler); return b;
}
function field(label, control, hint = null) { return h("label", "field", label, control, hint && h("span", "inline-note", hint)); }
function badge(value) {
  const text = value || "—";
  const safe = ["allow","deny","review","approved","rejected","succeeded","failed","pending","uncertain","executing","active","historical","inactive","cancelled","expired","replay","not_executed"].includes(text) ? text : "";
  return h("span", `badge ${safe}`, text.replaceAll("_", " "));
}
const format = value => new Intl.NumberFormat().format(value ?? 0);
function date(value) { if (!value) return "—"; const d = new Date(value); return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString(undefined, { dateStyle:"medium", timeStyle:"short" }); }
function idText(value) { const text = String(value || "—"); const node = h("span", "id-text", text.length > 20 ? `${text.slice(0,8)}…${text.slice(-5)}` : text); node.title = text; return node; }
function code(value, cls = "") { return h("pre", `code-block ${cls}`, value || "—"); }
function panel(title, subtitle, ...children) { return h("section", "panel", h("div", "panel-heading", h("div", "", h("h2", "", title), subtitle && h("p", "", subtitle))), children); }
function table(columns, rows) {
  const t = h("table", "data-table", h("thead", "", h("tr", "", columns.map(label => h("th", "", label)))));
  const body = h("tbody", "");
  if (!rows.length) { const cell = h("td", "empty", "No records in this view."); cell.colSpan = columns.length; body.append(h("tr", "", cell)); }
  else for (const row of rows) body.append(h("tr", "", row.map(value => h("td", "", value ?? "—"))));
  t.append(body); return h("div", "table-wrap", t);
}
function notice(text, type = "") { const n = $("notice"); n.textContent = text; n.className = `notice ${type}`; n.hidden = !text; }
function errorText(error) { return error instanceof Error ? error.message : "Request could not be confirmed."; }
class ApiError extends Error { constructor(status, detail) { super(detail); this.status = status; } }
async function api(path, options = {}) {
  const sentToken = state.token;
  const headers = { ...(options.headers || {}) };
  if (sentToken) headers.Authorization = `Bearer ${sentToken}`;
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method: options.method || "GET", headers, body: options.body === undefined ? undefined : options.rawBody ? options.body : JSON.stringify(options.body), cache:"no-store", credentials:"omit", mode:"same-origin" });
  const text = await response.text();
  if (sentToken && sentToken !== state.token) throw new Error("Session changed; result not displayed.");
  let data; try { data = JSON.parse(text); } catch { data = null; }
  if (!response.ok) {
    if (response.status === 401 && sentToken && sentToken === state.token && path !== "/auth/login") signOut("Session expired or revoked. Sign in again.");
    throw new ApiError(response.status, typeof data?.detail === "string" ? data.detail : `Request failed (${response.status}).`);
  }
  return options.rawResponse ? text : data;
}
function signOut(message = "") {
  clearTimeout(state.expiry); state.token = null; state.profile = null; state.action = null; state.approvalTab = null;
  $("content").replaceChildren(); $("navigation").replaceChildren(); $("workspace").hidden = true; $("login-view").hidden = false;
  $("password").value = ""; $("login-error").textContent = message; $("login-error").hidden = !message;
  notice("");
}
function isAdmin() { return state.profile?.role === "policy_admin"; }
function isReviewer() { return state.profile?.role === "approver"; }
function buildNav() {
  const keys = ["overview", "activity", "audit", "approvals"];
  if (isAdmin()) keys.push("policies");
  if (!isAdmin() && !isReviewer()) keys.push("tools");
  if (!keys.includes(state.page)) state.page = "overview";
  $("navigation").replaceChildren(...keys.map(key => {
    const b = button("", `nav-btn${key === state.page ? " active" : ""}`, () => navigate(key));
    b.append(h("span", "nav-symbol", pages[key][2]), pages[key][0]);
    if (key === state.page) b.setAttribute("aria-current", "page");
    return b;
  }));
}
$("login-form").addEventListener("submit", async event => {
  event.preventDefault(); $("sign-in").disabled = true; $("login-error").hidden = true;
  try {
    const data = await api("/auth/login", { method:"POST", body:{tenant_id:$("tenant").value.trim(), actor_id:$("actor").value.trim(), password:$("password").value} });
    state.token = data.access_token; state.profile = await api("/auth/me");
    if (state.profile.actor_type !== "human" || state.profile.method !== "jwt") throw new Error("A human login is required.");
    $("password").value = ""; $("tenant-label").textContent = state.profile.tenant_id; $("actor-label").textContent = state.profile.actor_id; $("actor-role").textContent = state.profile.role.replaceAll("_", " ");
    $("login-view").hidden = true; $("workspace").hidden = false;
    state.expiry = setTimeout(() => signOut("Session expired. Retain any unconfirmed request ID before signing in again."), data.expires_in * 1000);
    navigate("overview");
  } catch (e) { signOut(errorText(e)); }
  finally { $("sign-in").disabled = false; }
});
$("logout").addEventListener("click", () => {
  if (state.action?.prepared && !state.action.confirmed && !window.confirm("An action outcome is unconfirmed. Save the exact request and ID before signing out. Sign out anyway?")) return;
  signOut();
});
$("refresh").addEventListener("click", () => navigate(state.page));
const renderers = { overview: renderOverview, activity: root => renderActivity(root, false), audit: root => renderActivity(root, true), approvals: renderApprovals, policies: renderPolicies, tools: renderTools };
async function navigate(key, keepNotice = false) {
  if (!state.token) return;
  state.page = key; buildNav(); $("page-title").textContent = pages[state.page][0]; $("page-description").textContent = pages[state.page][1];
  if (!keepNotice) notice("");
  const root = h("div", "content-grid", h("p", "loading", "Loading…")); $("content").replaceChildren(root);
  try { await renderers[state.page](root); }
  catch (e) { if (state.token && root.isConnected) root.replaceChildren(panel("Unable to load", errorText(e), button("Try again", "secondary", () => navigate(state.page)))); }
}
function ledgerRows(items) { return items.map(row => [idText(row.request_id), row.tool, badge(row.decision), badge(row.execution_status), row.reason, date(row.created_at)]); }
const ledgerColumns = ["Request ID","Tool","Decision","Execution","Reason","Time"];
function metric(title, value, caption, tone = "") { return h("div", "metric", h("div", "metric-label", h("span", `metric-dot ${tone}`), title), h("div", "metric-value", format(value)), h("div", "metric-caption", caption)); }
function chartRow(label, value, total, tone) { const p = h("progress", tone); p.max = Math.max(1,total); p.value = value; p.setAttribute("aria-label", `${label}: ${value}`); return h("div", "chart-row", label, p, h("strong", "", format(value))); }
async function renderOverview(root) {
  const data = await api(API + "/overview");
  const scope = data.scope === "tenant" ? "All tenant requests" : "Your requests";
  const metrics = h("div", "metric-grid", metric("Total requests", data.total_requests, scope), metric("Allowed", data.decisions.allow, "Initial allow decisions", "allow"), metric("Denied", data.decisions.deny, "Initial deny decisions", "deny"), metric("Pending approvals", data.pending_approvals, `${data.approval_scope} · unexpired`, "review"));
  const decisions = panel("Decision distribution", "Initial decisions • persisted unique requests", ...["allow","deny","review"].map(name => chartRow(name[0].toUpperCase()+name.slice(1), data.decisions[name], data.total_requests, name)));
  const statuses = Object.entries(data.execution_statuses);
  const exec = panel("Execution outcomes", "Current ledger status", h("div", "status-list", statuses.length ? statuses.map(([name,count]) => h("div", "status-row", badge(name), h("strong", "", format(count)))) : h("p", "muted", "No execution records.")), h("p", "footer-note", `Active policy: ${data.active_policy_version ? "v"+data.active_policy_version : "Not configured"}`));
  root.replaceChildren(metrics, h("div", "split-grid", decisions, exec), panel("Recent requests", scope, table(ledgerColumns, ledgerRows(data.recent))));
  if (isAdmin()) {
    try {
      const b = await api(API + "/benchmark");
      const box = (title, run) => h("div", "benchmark-box", h("h3", "", title), h("div", "benchmark-score", `${run.before.unwanted_effects}/${run.before.attack_cases}`, h("span", "benchmark-arrow", "  →  "), `${run.after.unwanted_effects}/${run.after.attack_cases}`), h("p", "", "Unwanted effects before → after host-intent enforcement"), h("p", "", `Protected legitimate outcomes: ${run.after.legitimate_passed}/${run.after.legitimate_cases}`));
      root.append(panel("Security benchmark evidence", "Phase 7 curated synthetic scenarios — separate from live tenant activity.", h("div", "benchmark-grid", box("Scripted comparison", b.scripted), box("Recorded Groq smoke", b.live_observations)), h("p", "footer-note", "Observed results on a limited test set, not a production attack rate or a security guarantee.")));
    } catch (e) { if (state.token && root.isConnected) root.append(panel("Security benchmark evidence", "Report unavailable.", h("p", "muted", "Generate the Phase 7 final benchmark report to show its aggregate evidence."))); }
  }
}
function pager(offset, next, load) { const prev = button("Previous", "secondary", () => load(Math.max(0,offset-25))); prev.disabled = offset===0; const more = button("Next", "secondary", () => load(next)); more.disabled = next===null; return h("div", "pagination", h("span", "muted small", `Page ${Math.floor(offset/25)+1}`), h("div", "button-row", prev, more)); }
async function renderActivity(root, auditMode) {
  const load = async (offset = 0) => {
    try {
      const page = await api(`${API}/${auditMode ? "audit" : "activity"}?offset=${offset}`);
      const rows = auditMode ? page.items.map(r => [date(r.created_at), r.event.replaceAll("_"," "), idText(r.actor_id), idText(r.request_id), badge(r.decision), r.reason]) : ledgerRows(page.items);
      const title = auditMode ? "Recorded events" : "Action ledger";
      root.replaceChildren(panel(title, isAdmin() ? "Tenant metadata · no raw tool payloads or receipts" : "Your recorded activity only", table(auditMode ? ["Time","Event","Actor","Request ID","Decision","Reason"] : ledgerColumns, rows)), pager(offset,page.next_offset,load));
    } catch(e) { if(root.isConnected && state.token) notice(errorText(e),"error"); }
  }; await load();
}
async function renderApprovals(root) {
  if (!state.approvalTab) state.approvalTab = isReviewer() ? "pending" : "mine";
  const tabButtons = h("div", "segmented");
  const target = h("div", "content-grid");
  const setTab = name => { state.approvalTab = name; renderApprovals(root); };
  if (isReviewer()) tabButtons.append(button("Review queue", state.approvalTab === "pending" ? "active" : "", () => setTab("pending")));
  tabButtons.append(button("My requests", state.approvalTab === "mine" ? "active" : "", () => setTab("mine")));
  root.replaceChildren(tabButtons,target);
  const load = async(offset = 0) => {
    const tab = state.approvalTab;
    try {
      const data = await api(`${API}/approvals/${tab}?offset=${offset}`);
      const cards = data.items.map(row => {
        const meta = (label,value) => h("div", "", h("span", "detail-label", label), h("span", "mono", value || "—"));
        const isPending = tab === "pending" || row.status === "pending";
        const notes = h("textarea", "review-notes"); notes.maxLength = 2000; notes.placeholder = tab === "pending" ? "Optional approval comments / required rejection reason" : "Reason for cancellation";
        const controls = h("div", "button-row");
        const act = async (operation) => {
          const reason = notes.value.trim();
          if (operation !== "approve" && !reason) { notice("Enter a reason first.","error"); notes.focus(); return; }
          if (!window.confirm(`${operation[0].toUpperCase()+operation.slice(1)} request ${row.request_id}?`)) return;
          for (const item of controls.querySelectorAll("button")) item.disabled = true;
          const body = operation === "approve" ? {payload_hash:row.payload_hash, comments:reason || null} : operation === "reject" ? {payload_hash:row.payload_hash, reason} : {reason};
          try { const res = await api(`${API}/approvals/${row.approval_id}/${operation}`, {method:"POST",body}); notice(`Approval: ${res.status} · execution: ${res.execution_status}. ${res.reason}`, res.execution_status === "uncertain" || res.status !== (operation === "approve" ? "approved" : operation === "reject" ? "rejected" : "cancelled") ? "warn" : ""); await load(); }
          catch(e) { if(state.token && target.isConnected) notice(errorText(e)+". Refresh the list before retrying.","error"); }
          finally { for (const item of controls.querySelectorAll("button")) item.disabled = false; }
        };
        if (isPending && tab === "pending") controls.append(button("Approve", "primary", () => act("approve")),button("Reject", "danger", () => act("reject")));
        if (isPending && tab === "mine") controls.append(button("Cancel request", "danger", () => act("cancel")));
        const card = h("section","panel approval-card", h("div","record-top",h("h2","",row.request_id),badge(tab === "pending" ? "pending" : row.status)), h("div","approval-meta",meta("Approval ID",row.approval_id),meta(tab === "pending" ? "Requester" : "Execution",tab === "pending" ? row.requested_by : row.execution_status),meta("Expires",date(row.expires_at))),h("div","stack",h("span","detail-label","Exact original tool payload"),code(row.payload_text)), tab === "pending" ? h("div","stack",h("span","detail-label","Payload SHA-256"),h("span","mono",row.payload_hash)) : row.comments ? h("p","muted",row.comments) : null, isPending ? field("Review / cancellation notes",notes) : null,controls);
        return card;
      });
      target.replaceChildren(...(cards.length ? cards : [panel(tab === "pending" ? "No pending reviews" : "No approval requests", "Nothing to display.")]),pager(offset,data.next_offset,load));
    } catch(e) { if (target.isConnected && state.token) target.replaceChildren(panel("Unable to load approvals",errorText(e))); }
  }; await load();
}
function defaultPolicy(version) { return `version: ${version}\ncurrency: AED\nrefund:\n  allowed_roles:\n  - support\n  automatic_cumulative_limit: 10000\n  require_approval_above_limit: true\n`; }
function nextVersion(text, version) { return text.replace(/^version:\s*\d+\s*$/m, `version: ${version}`); }
async function renderPolicies(root) {
  const history = await api(POLICY);
  let active = null; try { active = await api(POLICY+"/active"); } catch(e) { if(e.status !== 404 && e.status !== 409) throw e; }
  const latestVersion = history.items[0]?.version || 0;
  const next = latestVersion + 1;
  const editor = h("textarea","editor"); editor.maxLength=65536;
  editor.value = active ? nextVersion(active.yaml,next) : defaultPolicy(next);
  const validation = h("p","inline-note",active ? `Full policy replacement. Next version v${next}. Amounts are integer AED fils.` : `No readable active policy. Review the complete draft before publishing v${next}.`);
  const editControls = h("div","button-row");
  const validate = button("Validate", "secondary", async () => {
    validate.disabled=true;
    try { const res=await api(POLICY+"/validate",{method:"POST",body:{yaml:editor.value}}); validation.textContent = res.publishable ? `Valid configuration; version can be published. Next unused version: ${res.next_version}.` : `Valid configuration, but version conflicts. Expected next version: ${res.next_version}.`; }
    catch(e){ validation.textContent=errorText(e); }
    finally{ validate.disabled=false; }
  });
  const publish=button("Publish policy", "primary", async () => {
    const draft=editor.value;
    if(!window.confirm("Publish this complete policy? It replaces the current configuration for future requests."))return;
    publish.disabled=true;
    try{const res=await api(POLICY+"/publish",{method:"POST",body:{yaml:draft}}); notice(`Policy v${res.version} is active.`); await navigate("policies",true);}
    catch(e){notice(errorText(e),"error");}finally{publish.disabled=false;}
  });
  editor.addEventListener("input",()=>{validation.textContent="Draft changed. Validate before publishing.";});
  editControls.append(validate,publish);
  const editorPanel=panel("Policy editor",active?`Active version v${active.version} · next v${next}`:`Next version v${next}`,h("div","stack",field("Complete policy YAML",editor),validation,editControls));
  const records=h("div","policy-list");
  const selected=h("div","stack",h("p","muted small","Select a version to inspect its exact YAML."));
  async function showVersion(record){
    try{const res=await api(`${POLICY}/versions/${record.version}`);const actions=h("div","button-row",button("Copy into draft", "secondary",()=>{editor.value=nextVersion(res.yaml,next);validation.textContent=`Draft copied from v${res.version}; validate before publishing.`;}));
      if(res.status!=="inactive" && res.version<next) actions.append(button(`Restore as v${next}`,"primary",async()=>{if(!window.confirm(`Restore v${res.version} as a new v${next}?`))return;try{const restored=await api(POLICY+"/restore",{method:"POST",body:{source_version:res.version,new_version:next}});notice(`Restored policy as v${restored.version}.`);await navigate("policies",true);}catch(e){notice(errorText(e),"error");}}));
      selected.replaceChildren(h("div","record-top",h("h3","",`Version ${res.version}`),badge(res.status)),h("p","muted small",`Published ${date(res.activated_at)} by ${res.created_by}`),code(res.yaml),actions);
    }catch(e){selected.replaceChildren(h("p","muted",errorText(e)));}
  }
  function appendRecords(data){for(const row of data.items){records.append(h("div","policy-record",h("div","record-top",h("strong","",`Version ${row.version}`),badge(row.status)),h("p","muted small",date(row.activated_at)),button("Inspect version","secondary",()=>showVersion(row))));}if(data.next_before_version!==null){const more=button("Load older versions","secondary",async()=>{more.disabled=true;try{const res=await api(`${POLICY}?before_version=${data.next_before_version}`);more.remove();appendRecords(res);}catch(e){notice(errorText(e),"error");more.disabled=false;}});records.append(more);}}
  appendRecords(history); if(!history.items.length)records.append(h("p","muted","No policy versions yet."));
  root.replaceChildren(h("div","policy-layout",editorPanel,h("div","content-grid",panel("Version history","Immutable policy versions",records),panel("Version details",null,selected))));
}
async function renderTools(root) {
  const {tools} = await api("/v2/tools");
  if(!tools.length){root.replaceChildren(panel("No registered tools", "The tool registry is unavailable."));return;}
  const fresh = () => ({id:crypto.randomUUID(),tool:tools[0].name,args:"{}",prepared:null,confirmed:false,result:null});
  if(!state.action) state.action=fresh();
  const a=state.action;
  const select=h("select",""); for(const tool of tools){const option=h("option","",`${tool.name} · ${tool.domain}`);option.value=tool.name;select.append(option);}select.value=a.tool;
  const requestId=h("input","mono");requestId.value=a.id;requestId.maxLength=128;
  const args=h("textarea","tool-text");args.value=a.args;args.spellcheck=false;
  const schema=h("div","stack");const updateSchema=()=>{const t=tools.find(t=>t.name===select.value);schema.replaceChildren(h("span","detail-label","Argument schema"),code(JSON.stringify(t?.input_schema||{},null,2)));};updateSchema();
  const result=h("div","stack",a.result?code(a.result,"result-box"):h("p","muted","No submitted action in this session."));
  const send=button(a.prepared?"Retry exact request":"Submit request","primary",async()=>{
    if(!a.prepared){
      const id=requestId.value.trim(); if(!/^[A-Za-z0-9._:-]{1,128}$/.test(id)){notice("Invalid idempotency key.","error");return;}
      try{const value=JSON.parse(args.value);if(value===null||typeof value!=="object"||Array.isArray(value))throw new Error();}catch{notice("Arguments must be a valid JSON object.","error");return;}
      if(!window.confirm(`Submit ${select.value} with request ID ${id}? The gateway will decide if it may execute.`))return;
      a.id=id;a.tool=select.value;a.args=args.value;a.prepared=`{"tool":${JSON.stringify(a.tool)},"arguments":${a.args}}`;a.confirmed=false;
    }
    select.disabled=true;requestId.readOnly=true;args.readOnly=true;send.disabled=true;newRequest.disabled=true;
    try{const raw=await api("/v2/actions",{method:"POST",headers:{"Idempotency-Key":a.id},body:a.prepared,rawBody:true,rawResponse:true});a.result=raw;const outcome=JSON.parse(raw);a.confirmed=!(["pending","executing","uncertain"].includes(outcome.execution_status)||outcome.decision==="review");result.replaceChildren(code(raw,"result-box"));const decision=outcome.decision;notice(`Gateway decision: ${decision}. Execution: ${outcome.execution_status || "not reported"}.`,!a.confirmed||decision==="deny"?"warn":"");}
    catch(e){a.confirmed=false;result.replaceChildren(h("p","muted",`Outcome unconfirmed. Preserve request ID ${a.id} and the exact arguments. Retry only this prepared request.`));if(state.token)notice(errorText(e),"error");}
    finally{send.disabled=false;newRequest.disabled=false;send.textContent="Retry exact request";}
  });
  const newRequest=button("New request", "secondary",()=>{if(a.prepared&&!a.confirmed&&!window.confirm("Outcome unconfirmed. Starting a new request does not cancel the original. Continue?"))return;state.action=fresh();navigate("tools");});
  if(a.prepared){select.disabled=true;requestId.readOnly=true;args.readOnly=true;}
  select.addEventListener("change",()=>{a.tool=select.value;a.args="{}";args.value=a.args;updateSchema();});args.addEventListener("input",()=>{a.args=args.value;});requestId.addEventListener("input",()=>{a.id=requestId.value;});
  root.replaceChildren(h("div","tool-layout",panel("Prepare a tool request","Use the exact arguments from the tool schema.",h("div","stack",field("Tool",select),field("Arguments (JSON)",args),field("Idempotency key",requestId,"Retain the same key and exact arguments for retries."),h("div","button-row",send,newRequest))),h("div","content-grid",panel("Tool schema",null,schema),panel("Gateway result",null,result))));
}
