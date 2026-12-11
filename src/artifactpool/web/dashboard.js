"use strict";

const byId = id => document.getElementById(id);
const set = (id, value) => {
  const element = byId(id);
  if (element.textContent !== String(value)) element.textContent = value;
};
const number = new Intl.NumberFormat();
const difficulty = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 8 });
const format = value => value == null ? "—" : number.format(value);
const date = value => value ? new Date(value).toLocaleString() : "—";
const shortHash = value => value ? `${value.slice(0, 8)}…${value.slice(-10)}` : "—";
const quantity = (value, singular, plural = singular + "s") =>
  `${format(value)} ${value === 1 ? singular : plural}`;
const blockTitle = height => height == null ? "Unknown height" : `Block ${format(height)}`;
const pageSize = 40;
const views = ["overview", "miners", "artifacts", "settings"];
const statuses = { found: "Found", current: "Current", not_found: "Not found", pending: "Pending", none: "—" };

let view = "overview";
let state;
let worker = "";
try { worker = localStorage.getItem("artifactpool-worker") || ""; } catch {}
let page = 0;
let currentJob = null;
let followJob = true;
let operator = null;
let operatorInitialized = false;
let operatorPending = false;
let operatorRequest = false;
let operatorEpoch = 0;
const actionErrors = {};

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function badge(text, kind) {
  return make("span", text, `status ${kind}`);
}

function hashCell(hash) {
  const text = make("code", shortHash(hash), "hash-cell");
  text.title = hash;
  return text;
}

function row(...values) {
  const result = make("tr");
  for (const value of values) {
    const cell = make("td");
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value;
    result.append(cell);
  }
  return result;
}

function table(id, rows, columns, message) {
  if (rows.length === 0) {
    const cell = make("td", message, "empty");
    cell.colSpan = columns;
    const empty = make("tr");
    empty.append(cell);
    rows.push(empty);
  }
  byId(id).replaceChildren(...rows);
}

function workers() {
  const names = state.workers.map(item => item.worker);
  if (!names.includes(worker)) worker = names[0] || "";
  for (const id of ["worker-select", "catalog-worker"]) {
    const select = byId(id);
    const options = names.length ? names : [""];
    const same = select.options.length === options.length
      && options.every((name, i) => select.options[i].value === name);
    if (!same) {
      select.replaceChildren(...options.map(name => new Option(name || "No workers", name)));
    }
    select.value = worker;
    select.disabled = !names.length;
  }
  return state.workers.find(item => item.worker === worker);
}

function renderOverview() {
  const { runtime, current_block: block, discoveries } = state;
  const current = state.artifacts[runtime.catalog_index];
  const ready = runtime.sessions.filter(item => item.authorized && item.subscribed).length;
  set("position", current ? `${format(runtime.catalog_index + 1)} / ${format(runtime.catalog_total)}` : "—");
  const mode = { empty: "No active catalog", single: "Single artifact", loop: "Loop", once: "One pass" }[runtime.catalog_mode];
  set("pass", runtime.pass !== null && runtime.catalog_mode !== "single"
    ? `Pass ${format(runtime.pass)} · ${mode}` : mode);
  set("miner-count", format(ready));
  set("connection-count", quantity(runtime.sessions.length, "open connection"));
  set("found-total", format(discoveries?.artifacts_found));
  set("finds-total", quantity(discoveries?.rediscovery_submissions, "rediscovery submission"));
  set("accepted", format(runtime.accepted_shares));
  set("rejected", `${format(runtime.rejected_shares)} rejected · ${format(runtime.duplicate_shares)} duplicates`);
  set("block-title", current ? blockTitle(current.height) : "No catalog active");
  byId("block-details").hidden = !current;
  byId("empty-catalog").hidden = Boolean(current);
  byId("job-timer").hidden = !current;
  if (current && block) {
    set("current-hash", current.hash);
    set("coinbase-message", block.coinbase_message);
    set("block-time", date(current.ntime * 1000));
    set("network-difficulty", difficulty.format(Number(block.network_difficulty)));
    set("hash-difficulty", difficulty.format(Number(block.winning_hash_difficulty)));
    set("block-nbits", block.nbits);
    set("block-version", block.version);
    set("block-nonce", current.nonce);
    set("merkle-depth", quantity(block.merkle_branch_depth, "hash", "hashes"));
    set("script-size", `Coinbase scriptSig · ${format(block.script_sig_size)} bytes`);
    set("script-sig", block.script_sig_hex);
    set("timer-label", runtime.rotation_seconds ? "Time left" : "Rotation");
    const seconds = Math.max(0, Math.ceil(runtime.rotation_seconds - runtime.job_elapsed_seconds));
    set("countdown", runtime.rotation_seconds === 0 ? "Off" : runtime.job_elapsed_seconds == null ? "Waiting" : `${seconds}s`);
  }

  const recent = discoveries?.recent ?? [];
  const activity = recent.slice(0, 5).map(entry => {
    const item = make("li");
    const label = make("div");
    label.append(make("strong", blockTitle(entry.height)), make("small", entry.worker));
    const found = new Date(entry.last_found_at);
    const time = make("time", found.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }));
    time.dateTime = entry.last_found_at;
    time.title = found.toLocaleString();
    item.append(label, time);
    return item;
  });
  byId("activity-list").replaceChildren(...(
    activity.length ? activity : [make("li", "No artifacts rediscovered yet.", "empty")]
  ));
}

function renderMiners() {
  const runtime = state.runtime;
  const endpoint = state.miner_endpoint;
  const url = byId("miner-url");
  if (url.value !== (endpoint?.url ?? "")) url.value = endpoint?.url ?? "";
  byId("copy-miner-url").disabled = !endpoint;
  set("miner-host", endpoint?.host ?? "—");
  set("miner-port", endpoint?.port ?? "—");
  const addressNote = endpoint?.local_only
    ? "This address accepts miners on the pool computer only."
    : "Give each miner a different worker name to track it separately.";
  set("miner-address-note", addressNote);
  set("miner-description", `Stratum V1 · Share difficulty ${format(runtime.difficulty)}`);
  table("miner-rows", runtime.sessions.map(session => {
    const ready = session.authorized && session.subscribed;
    const device = make("div", session.peer || "—");
    const client = session.user_agent || "Client not reported";
    const mask = session.version_mask ? ` · mask ${session.version_mask}` : "";
    device.append(make("small", client + mask));
    return row(
      session.worker || "Awaiting authorization",
      badge(ready ? "Ready" : "Connecting", ready ? "ready" : "pending"),
      device, date(session.connected_at), date(session.last_share_at),
      format(session.accepted_shares), format(session.rejected_shares),
      format(session.duplicate_shares), format(session.rediscoveries),
    );
  }), 9, "No miners are connected.");

  const item = workers();
  set("worker-detail", item ? (item.connected ? "Connected" : "Offline · showing catalog history") : "No worker activity yet.");
  byId("worker-progress").value = item?.completion_percent || 0;
  set("progress-text", item ? `${format(item.tested)} of ${format(item.total)} artifacts attempted in this pass` : "No attempts in this pass.");
  set("worker-found", format(item?.found));
  set("worker-missed", format(item?.not_found));
  set("worker-previous", item ? `${format(item.previous_found)} of ${format(item.previous_tested)} tested` : "—");
}

function outcomesFor(artifact) {
  return Object.hasOwn(artifact.outcomes, worker) ? artifact.outcomes[worker] : {};
}

function renderLedger(jump = false) {
  const { runtime, artifacts } = state;
  const filter = byId("catalog-filter").value;
  const filtered = artifacts.filter(artifact => artifact.current || filter === "all"
    || (outcomesFor(artifact).status || "pending") === filter);
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const changed = currentJob !== runtime.job_id;
  const locate = jump || (changed && followJob);
  currentJob = runtime.job_id;
  if (locate) page = Math.floor(filtered.findIndex(artifact => artifact.current) / pageSize);
  page = Math.max(0, Math.min(pages - 1, page));
  const visible = filtered.slice(page * pageSize, (page + 1) * pageSize);
  const rows = visible.map(artifact => {
    const outcome = outcomesFor(artifact);
    const status = outcome.status ?? "pending";
    const previous = outcome.previous_status ?? "none";
    const item = row(
      format(artifact.index + 1), format(artifact.height),
      badge(statuses[status], status), badge(statuses[previous], previous),
      format(outcome.find_count ?? 0), hashCell(artifact.hash), make("code", artifact.nonce),
      date(artifact.ntime * 1000),
    );
    if (artifact.current) item.className = "current";
    return item;
  });
  table("artifact-rows", rows, 8, artifacts.length ? "No matching artifacts." : "No catalog active.");
  if (locate) {
    const ledger = byId("ledger");
    const current = ledger.querySelector("tr.current");
    if (current) {
      const position = current.getBoundingClientRect().top - ledger.getBoundingClientRect().top;
      ledger.scrollTop += position - (ledger.clientHeight - current.offsetHeight) / 2;
    }
  }
  set("catalog-note", artifacts.length
    ? `${quantity(runtime.catalog_total, "artifact")} · Pass ${format(runtime.pass)}` : "Build a catalog in Settings.");
  byId("follow-job").disabled = !artifacts.length;
  set("page-count", `Page ${format(page + 1)} of ${format(pages)} · ${format(filtered.length)} shown by filter`);
  byId("previous-page").disabled = page === 0;
  byId("next-page").disabled = page + 1 >= pages;
}

function renderArtifacts() {
  const discoveries = state.discoveries;
  set("unique-found", format(discoveries?.artifacts_found));
  set("discovery-count", format(discoveries?.rediscovery_submissions));
  set("discovery-workers", format(discoveries?.miners_with_finds));
  set("history-range", discoveries?.persistent ? "Across saved runs" : "Session history");
  table("discovery-rows", (discoveries?.recent || []).map(entry => {
    const block = make("div", blockTitle(entry.height));
    block.append(make("br"), hashCell(entry.hash));
    return row(block, entry.worker, format(entry.find_count), date(entry.first_found_at),
      date(entry.last_found_at), make("code", entry.nonce), make("code", entry.extranonce2));
  }), 7, "No rediscoveries have been recorded.");
  workers();
  renderLedger();
}

function renderMonitor() {
  if (!state) return;
  if (view === "overview") renderOverview();
  if (view === "miners") renderMiners();
  if (view === "artifacts") renderArtifacts();
  set("updated", `Updated ${new Date(state.generated_at).toLocaleTimeString()}`);
}

function nodeInputs() {
  const core = byId("node-kind").value === "core";
  set("endpoint-label", core ? "RPC URL" : "Server address");
  byId("node-endpoint").placeholder = core ? "http://127.0.0.1:8332" : "127.0.0.1:50001";
  byId("tls-option").hidden = core;
  byId("cookie-option").hidden = !core;
}

function feedback(id, message, failed = false) {
  set(id, message);
  byId(id).classList.toggle("error", failed);
}

function describeProbe(probe) {
  if (probe.status === "checking") return "Checking the node…";
  if (probe.status === "failed") return probe.message;
  if (probe.status === "connected") {
    const prune = probe.prune_height == null ? "" : ` · pruned below ${format(probe.prune_height)}`;
    return `${probe.server} · mainnet tip ${format(probe.height)}${prune}`;
  }
  return "";
}

function renderOperator() {
  if (!operator) return;
  byId("operator-panels").hidden = false;
  byId("operator-unavailable").hidden = true;
  const { node, search, probe, scan, latest_build: latest, active_build: active } = operator;
  if (!operatorInitialized) {
    byId("node-kind").value = node.kind;
    byId("node-endpoint").value = node.endpoint;
    byId("node-tls").checked = node.tls;
    byId("node-cookie").value = node.cookie_path;
    byId("start-height").value = search.start_height;
    byId("end-height").value = search.end_height ?? "";
    byId("nonce-byte-max").value = search.nonce_byte_max;
    byId("max-artifacts").value = search.max_artifacts ?? "";
    nodeInputs();
    operatorInitialized = true;
  }
  set("saved-node", node.endpoint ? `Saved · ${node.endpoint}` : "No node saved");
  if (actionErrors["node-feedback"]) feedback("node-feedback", actionErrors["node-feedback"], true);
  else if (probe.status !== "idle") feedback("node-feedback", describeProbe(probe), probe.status === "failed");
  const count = `${format(scan.scanned_headers)} scanned · ${format(scan.artifact_count)} kept`;
  const searchStatus = {
    idle: "",
    running: `Searching · ${count}`,
    cancelling: "Stopping search…",
    complete: `Search complete · ${count}`,
    failed: scan.message,
    cancelled: `Search cancelled · ${count}`,
  }[scan.status];
  if (actionErrors["search-feedback"]) feedback("search-feedback", actionErrors["search-feedback"], true);
  else if (scan.status !== "idle") feedback("search-feedback", searchStatus, scan.status === "failed");
  const running = ["running", "cancelling"].includes(scan.status);
  const progress = byId("scan-progress");
  progress.hidden = !running;
  if (scan.total_headers && running) {
    progress.max = scan.total_headers;
    progress.value = scan.scanned_headers;
  } else {
    progress.removeAttribute("value");
  }
  byId("cancel-search").hidden = !running;
  byId("cancel-search").disabled = operatorPending || scan.status === "cancelling";
  const busy = operator.busy || operatorPending;
  byId("save-node").disabled = busy;
  byId("check-node").disabled = busy;
  byId("start-search").disabled = busy || !node.endpoint;
  byId("activate-catalog").disabled = busy || !latest || latest.id === active;
  byId("restore-catalog").disabled = busy || !active;
  const startup = operator.startup_empty ? "No catalog active" : "Using the startup artifact or catalog";
  set("active-catalog", active ? "Using a catalog built from the dashboard" : startup);
  set("restore-catalog", operator.startup_empty ? "Clear active catalog" : "Restore startup catalog");
  const latestRange = latest && (latest.start_height === latest.end_height
    ? `height ${format(latest.start_height)}`
    : `heights ${format(latest.start_height)}–${format(latest.end_height)}`);
  set("latest-build", latest
    ? `Latest search · ${quantity(latest.artifact_count, "artifact")} from ${latestRange} · ${date(latest.created_at)}`
    : "No web catalog built yet.");
}

async function loadOperator() {
  if (operatorRequest || operatorPending) return;
  operatorRequest = true;
  const epoch = operatorEpoch;
  try {
    const response = await fetch("/api/operator", { cache: "no-store" });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    if (epoch === operatorEpoch) {
      operator = result;
      renderOperator();
    }
  } catch (error) {
    if (epoch !== operatorEpoch) return;
    const notice = byId("operator-unavailable");
    notice.hidden = false;
    notice.textContent = error.message || "Unable to reach the settings service.";
    if (!operator) byId("operator-panels").hidden = true;
  } finally {
    operatorRequest = false;
  }
}

async function action(path, data, feedbackId, success = "") {
  if (operatorPending) return;
  operatorPending = true;
  operatorEpoch += 1;
  delete actionErrors[feedbackId];
  renderOperator();
  feedback(feedbackId, "");
  try {
    const response = await fetch(`/api/operator/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    operator = result;
    if (success) feedback(feedbackId, success);
  } catch (error) {
    actionErrors[feedbackId] = error.message || "The request failed.";
    feedback(feedbackId, actionErrors[feedbackId], true);
  } finally {
    operatorPending = false;
  }
  renderOperator();
}

function nodeValues() {
  return {
    kind: byId("node-kind").value,
    endpoint: byId("node-endpoint").value,
    tls: byId("node-tls").checked,
    cookie_path: byId("node-cookie").value,
  };
}

function numberInput(id) {
  const input = byId(id);
  return input.value === "" ? null : input.valueAsNumber;
}

byId("copy-miner-url").addEventListener("click", async () => {
  const url = byId("miner-url");
  byId("miner-copy-feedback").hidden = false;
  try {
    await navigator.clipboard.writeText(url.value);
    feedback("miner-copy-feedback", "Pool URL copied.");
  } catch {
    url.focus();
    url.select();
    feedback("miner-copy-feedback", "Copy the selected URL.");
  }
});

byId("node-kind").addEventListener("change", nodeInputs);
byId("node-form").addEventListener("submit", event => {
  event.preventDefault();
  action("node", nodeValues(), "node-feedback", "Node saved.");
});
byId("check-node").addEventListener("click", () => {
  if (byId("node-form").reportValidity()) action("check", nodeValues(), "node-feedback");
});
byId("search-form").addEventListener("submit", event => {
  event.preventDefault();
  action("search", {
    start_height: numberInput("start-height"), end_height: numberInput("end-height"),
    nonce_byte_max: numberInput("nonce-byte-max"), max_artifacts: numberInput("max-artifacts"),
  }, "search-feedback");
});
byId("cancel-search").addEventListener("click", () => action("cancel", {}, "search-feedback"));
byId("activate-catalog").addEventListener("click", () => {
  action("activate", { id: operator.latest_build.id }, "catalog-feedback", "Catalog activated.");
});
byId("restore-catalog").addEventListener("click", () => {
  const message = operator.startup_empty ? "Active catalog cleared." : "Startup catalog restored.";
  action("activate", { id: null }, "catalog-feedback", message);
});
for (const id of ["worker-select", "catalog-worker"]) {
  byId(id).addEventListener("change", event => {
    worker = event.target.value;
    try { localStorage.setItem("artifactpool-worker", worker); } catch {}
    renderMonitor();
  });
}
byId("catalog-filter").addEventListener("change", () => {
  page = 0;
  followJob = false;
  renderLedger();
});
byId("follow-job").addEventListener("click", () => {
  followJob = true;
  renderLedger(true);
});
byId("previous-page").addEventListener("click", () => {
  page -= 1;
  followJob = false;
  renderLedger();
});
byId("next-page").addEventListener("click", () => {
  page += 1;
  followJob = false;
  renderLedger();
});

function navigate() {
  const requested = location.hash.slice(1);
  view = views.includes(requested) ? requested : "overview";
  for (const name of views) {
    byId(name).hidden = view !== name;
    const link = document.querySelector(`nav a[data-view="${name}"]`);
    if (view === name) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (view === "settings") loadOperator();
  renderMonitor();
}

async function refresh() {
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error("Status unavailable");
    state = await response.json();
    renderMonitor();
    set("connection-label", "Pool online");
    byId("connection").classList.add("online");
  } catch (error) {
    console.error(error);
    set("connection-label", "Reconnecting");
    byId("connection").classList.remove("online");
  } finally {
    if (view === "settings" || operator?.busy) loadOperator();
    setTimeout(refresh, 1500);
  }
}

window.addEventListener("hashchange", navigate);
navigate();
refresh();
