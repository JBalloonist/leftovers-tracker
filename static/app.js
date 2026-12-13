const $ = (sel) => document.querySelector(sel);
const views = ["list", "history", "scan", "add", "detail", "check", "fadd", "fdetail", "print"];
const FREEZER_NAMES = { kitchen: "Kitchen freezer", garage: "Garage freezer" };
const LIST_TITLES = { fridge: "In the fridge", ...FREEZER_NAMES };
let scanner = null;
let scanBusy = false; // the scanner reports the same code many times a second; handle one
// "store" can add or remove items; "check" only shows what's in a label; "batch" puts the
// leftovers just saved into every label scanned
let scanMode = "store";
let batch = null; // { name, stored_at, codes } while scanning more containers of the same food
let lastBatchScan = null; // { text, at } of the label last seen, so it's handled once per sighting
let currentCode = null;
let currentItem = null;
let currentTab = LIST_TITLES[localStorage.getItem("tab")] ? localStorage.getItem("tab") : "fridge";
let currentBarcode = null; // barcode being added to a freezer, or null when adding by name
let currentFreezerItem = null;
let searchItems = null; // everything currently stored, loaded when a search starts

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { location.href = "/login"; return; }
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), 3000);
}

function ageDays(iso) {
  // Calendar days in the phone's time zone; round because DST days aren't 24 hours.
  const midnight = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate());
  return Math.round((midnight(new Date()) - midnight(new Date(iso))) / 86400000);
}

function ageText(iso) {
  const d = ageDays(iso);
  return d === 0 ? "today" : d === 1 ? "1 day" : `${d} days`;
}

function freshness(iso) {
  const d = ageDays(iso);
  return d <= 2 ? "fresh" : d <= 4 ? "aging" : "old";
}

function formatWhen(iso) {
  return new Date(iso).toLocaleString(undefined, {
    weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
}

// "YYYY-MM-DD" for a date in the phone's time zone (what <input type="date"> uses).
function dateValue(d) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// Turn a picked date into an ISO timestamp, keeping the time of day from `timeFrom`
// and never landing in the future.
function pickedTimestamp(value, timeFrom = new Date()) {
  const [y, m, d] = value.split("-").map(Number);
  const t = new Date(y, m - 1, d, timeFrom.getHours(), timeFrom.getMinutes(), timeFrom.getSeconds());
  return new Date(Math.min(t, Date.now())).toISOString();
}

function setDateInput(input, iso) {
  input.max = dateValue(new Date());
  input.value = dateValue(iso ? new Date(iso) : new Date());
}

// "YYYY-MM-DD" (a best-by date) as a local Date at midnight.
function localDate(value) {
  const [y, m, d] = value.split("-").map(Number);
  return new Date(y, m - 1, d);
}

function shortDate(d) {
  const opts = { month: "short", day: "numeric" };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";
  return d.toLocaleDateString(undefined, opts);
}

// Freezer items are flagged by best-by date: within 30 days is "aging", past it is "old".
function bestByStatus(item) {
  if (!item.best_by) return "fresh";
  const daysLeft = -ageDays(localDate(item.best_by));
  return daysLeft < 0 ? "old" : daysLeft <= 30 ? "aging" : "fresh";
}

function freezerWhenText(item) {
  const parts = [`Added ${shortDate(new Date(item.added_at))}`];
  if (item.best_by) {
    const expired = bestByStatus(item) === "old";
    parts.push(`${expired ? "past best-by" : "best by"} ${shortDate(localDate(item.best_by))}`);
  }
  return parts.join(" · ");
}

function freezerRow(it, showFreezer = false) {
  const li = document.createElement("li");
  li.className = `item ${bestByStatus(it)}`;
  li.innerHTML = `<span class="name"></span><span class="age"></span><span class="code small"></span>`;
  li.querySelector(".name").textContent = it.name;
  li.querySelector(".age").textContent = `×${it.quantity}`;
  li.querySelector(".code").textContent =
    (showFreezer ? `${FREEZER_NAMES[it.freezer]} · ` : "") + freezerWhenText(it);
  li.onclick = () => openFreezerItem(it);
  return li;
}

function detailWhenText(item) {
  return `Stored ${formatWhen(item.stored_at)} (${ageText(item.stored_at)})`;
}

async function show(view) {
  if (scanner && view !== "scan") {
    await scanner.stop().catch(() => {});
    scanner = null;
  }
  views.forEach((v) => ($(`#view-${v}`).hidden = v !== view));
  if (view === "list") { searchItems = null; showTab(currentTab); runSearch(); }
  if (view === "history") loadHistory();
  if (view === "scan") {
    const inBatch = scanMode === "batch";
    $("#scan-title").textContent = { check: "Check label", batch: "Scan more containers" }[scanMode] || "Scan";
    $("#scan-cancel").hidden = inBatch;
    $("#batch").hidden = !inBatch;
    $("#manual-code").value = "";
    if (inBatch) renderBatch();
    startScanner();
  }
  if (view === "add") setTimeout(() => $("#name").focus(), 50);
  if (view === "fadd" && !$("#fadd-name").value) setTimeout(() => $("#fadd-name").focus(), 50);
}

function showTab(tab) {
  currentTab = tab;
  localStorage.setItem("tab", tab);
  $("#list-title").textContent = LIST_TITLES[tab];
  document.querySelectorAll("[data-tab]").forEach((b) =>
    b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  $("#tab-fridge").hidden = tab !== "fridge";
  $("#tab-freezer").hidden = tab === "fridge";
  if (tab === "fridge") loadList(); else loadFreezer(tab);
}

const searchWords = () => $("#search").value.toLowerCase().split(/\s+/).filter(Boolean);

// Search what's in the fridge and both freezers. Every word must appear in the name,
// label code or barcode, so "chick cur" finds "Chicken curry".
async function runSearch() {
  const searching = searchWords().length > 0;
  $("#search-results").hidden = !searching;
  $(".tabs").hidden = searching;
  $("#tab-fridge").hidden = searching || currentTab !== "fridge";
  $("#tab-freezer").hidden = searching || currentTab === "fridge";
  $("#list-title").textContent = searching ? "Search" : LIST_TITLES[currentTab];
  if (!searching) return;
  if (!searchItems) {
    const [leftovers, frozen] = await Promise.all([api("/api/items?active=1"), api("/api/freezer")]);
    searchItems = [
      ...leftovers.map((it) => ({ kind: "leftover", text: `${it.name} ${it.label_code}`, it })),
      ...frozen.map((it) => ({ kind: "freezer", text: `${it.name} ${it.barcode || ""}`, it })),
    ];
  }
  const words = searchWords(); // the query may have changed while loading
  const matches = searchItems
    .filter((m) => words.every((w) => m.text.toLowerCase().includes(w)))
    .sort((a, b) => a.it.name.localeCompare(b.it.name));
  const ul = $("#search-items");
  ul.innerHTML = "";
  $("#search-empty").hidden = matches.length > 0;
  for (const { kind, it } of matches) {
    if (kind === "freezer") { ul.appendChild(freezerRow(it, true)); continue; }
    const li = document.createElement("li");
    li.className = `item ${freshness(it.stored_at)}`;
    li.innerHTML = `<span class="name"></span><span class="age"></span><span class="code small"></span>`;
    li.querySelector(".name").textContent = it.name;
    li.querySelector(".age").textContent = ageText(it.stored_at);
    li.querySelector(".code").textContent = `Fridge · ${it.label_code}`;
    li.onclick = () => openLabel(it.label_code);
    ul.appendChild(li);
  }
}

async function loadFreezer(freezer) {
  const items = await api(`/api/freezer?freezer=${freezer}`);
  if (currentTab !== freezer) return; // switched tabs while loading
  const ul = $("#freezer-items");
  ul.innerHTML = "";
  $("#freezer-empty").hidden = items.length > 0;
  items.forEach((it) => ul.appendChild(freezerRow(it)));
}

async function loadList() {
  const items = await api("/api/items?active=1");
  const ul = $("#items");
  ul.innerHTML = "";
  $("#empty").hidden = items.length > 0;
  for (const it of items) {
    const li = document.createElement("li");
    li.className = `item ${freshness(it.stored_at)}`;
    li.innerHTML = `<span class="name"></span><span class="age"></span><span class="code small"></span>`;
    li.querySelector(".name").textContent = it.name;
    li.querySelector(".age").textContent = ageText(it.stored_at);
    li.querySelector(".code").textContent = it.label_code;
    li.onclick = () => openLabel(it.label_code);
    ul.appendChild(li);
  }
}

async function loadHistory() {
  const [leftovers, frozen] = await Promise.all([api("/api/items?active=0"), api("/api/freezer?active=0")]);
  const items = [
    ...leftovers.filter((it) => it.removed_at),
    ...frozen.filter((it) => it.emptied_at).map((it) => ({
      name: it.name, removed_at: it.emptied_at, outcome: "used", label_code: FREEZER_NAMES[it.freezer],
    })),
  ].sort((a, b) => b.removed_at.localeCompare(a.removed_at));
  const ul = $("#history-items");
  ul.innerHTML = "";
  $("#history-empty").hidden = items.length > 0;
  for (const it of items) {
    const li = document.createElement("li");
    li.className = `item removed ${it.outcome}`;
    li.innerHTML = `<span class="name"></span><span class="outcome"></span><span class="code small"></span>`;
    li.querySelector(".name").textContent = it.name;
    li.querySelector(".outcome").textContent = { eaten: "Eaten", tossed: "Tossed", used: "Used up" }[it.outcome];
    li.querySelector(".code").textContent = `${formatWhen(it.removed_at)} · ${it.label_code}`;
    ul.appendChild(li);
  }
}

// A scanned or typed code: an LO- label means leftovers, digits mean a product barcode.
async function openCode(raw, mode = "store") {
  const text = String(raw).trim();
  if (mode === "batch") return addToBatch(text);
  if (/^\d{6,14}$/.test(text)) return openBarcode(text);
  return openLabel(text, mode);
}

async function openBarcode(raw) {
  try {
    const { barcode, name, items } = await api(`/api/barcodes/${encodeURIComponent(raw)}`);
    startFreezerAdd(barcode, name, items);
  } catch (e) {
    toast(e.message);
  }
}

function startFreezerAdd(barcode = null, name = null, existing = []) {
  currentBarcode = barcode;
  $("#fadd-barcode").hidden = !barcode;
  $("#fadd-barcode strong").textContent = barcode || "";
  $("#fadd-name").value = name || "";
  $("#fadd-qty").value = 1;
  $("#fadd-best-by").value = "";
  const freezer = existing[0]?.freezer || (currentTab === "fridge" ? "kitchen" : currentTab);
  document.querySelector(`[name=fadd-freezer][value=${freezer}]`).checked = true;
  const ul = $("#fadd-existing-items");
  ul.innerHTML = "";
  existing.forEach((it) => ul.appendChild(freezerRow(it, true)));
  $("#fadd-existing").hidden = existing.length === 0;
  show("fadd");
}

function openFreezerItem(item) {
  currentFreezerItem = item;
  renderFreezerDetail();
  show("fdetail");
}

function renderFreezerDetail() {
  const it = currentFreezerItem;
  $("#fdetail-name").textContent = it.name;
  $("#fdetail-when").textContent = freezerWhenText(it) + (it.barcode ? ` · ${it.barcode}` : "");
  $("#fdetail-qty").textContent = it.quantity;
  document.querySelector(`[name=fdetail-freezer][value=${it.freezer}]`).checked = true;
  $("#fdetail-best-by").value = it.best_by || "";
}

async function patchFreezerItem(body) {
  currentFreezerItem = await api(`/api/freezer/${currentFreezerItem.id}`, { method: "PATCH", body });
  if (currentFreezerItem.emptied_at) {
    toast(`${currentFreezerItem.name} used up`);
    show("list");
  } else {
    renderFreezerDetail();
  }
}

async function openLabel(raw, mode = "store") {
  const match = String(raw).toUpperCase().match(/LO-\d{4,}/);
  if (!match) { toast("That's not a leftovers label"); return; }
  try {
    const { code, item } = await api(`/api/labels/${match[0]}`);
    currentCode = code;
    currentItem = item;
    document.querySelectorAll(".code").forEach((el) => {
      if (el.closest("section")) el.textContent = code;
    });
    if (mode === "check") {
      $("#check-name").textContent = item ? item.name : "Empty label";
      $("#check-when").textContent = item
        ? `Stored ${formatWhen(item.stored_at)} (${ageText(item.stored_at)})`
        : "Nothing is logged under this label.";
      show("check");
    } else if (item) {
      $("#detail-name").textContent = item.name;
      $("#detail-when").textContent = detailWhenText(item);
      setDateInput($("#detail-made-on"), item.stored_at);
      show("detail");
    } else {
      $("#name").value = "";
      setDateInput($("#made-on"));
      show("add");
    }
  } catch (e) {
    toast(e.message);
  }
}

function renderBatch() {
  const n = batch.codes.length;
  $("#batch-name").textContent = batch.name;
  $("#batch-codes").textContent = `${n} ${n === 1 ? "container" : "containers"}: ${batch.codes.join(", ")}`;
}

// Log another container of the food in `batch` under a scanned or typed label.
async function addToBatch(raw) {
  const match = raw.toUpperCase().match(/LO-\d{4,}/);
  if (!match) { toast("That's not a leftovers label"); return; }
  const code = match[0];
  if (batch.codes.includes(code)) { toast(`${code} is already saved`); return; }
  try {
    await api("/api/items", {
      method: "POST",
      body: { label_code: code, name: batch.name, stored_at: batch.stored_at },
    });
    batch.codes.push(code);
    renderBatch();
    $("#manual-code").value = "";
    toast(`Saved ${batch.name} in ${code}`);
  } catch (e) {
    toast(e.message);
  }
}

function startScanner() {
  if (!window.Html5Qrcode) { toast("Scanner failed to load. Type the code instead."); return; }
  const F = Html5QrcodeSupportedFormats;
  // Our QR labels plus the product barcodes printed on packaged food.
  scanner = new Html5Qrcode("reader", {
    formatsToSupport: [F.QR_CODE, F.EAN_13, F.EAN_8, F.UPC_A, F.UPC_E],
    verbose: false,
  });
  // A wide box fits long product barcodes as well as square QR codes.
  const qrbox = (w, h) => ({ width: Math.floor(Math.min(w * 0.85, 320)), height: Math.floor(Math.min(h * 0.6, 200)) });
  scanBusy = false;
  scanner
    .start({ facingMode: "environment" }, { fps: 10, qrbox }, async (text) => {
      if (scanBusy) return;
      // The camera stays on between containers, so ignore a label until it has been out of
      // view for 2 seconds. Scanning it again after that retries a save that failed.
      if (scanMode === "batch") {
        const stillInView = text === lastBatchScan?.text && Date.now() - lastBatchScan.at < 2000;
        lastBatchScan = { text, at: Date.now() };
        if (stillInView) return;
      }
      scanBusy = true;
      if (navigator.vibrate) navigator.vibrate(50);
      await openCode(text, scanMode);
      scanBusy = false;
    })
    .catch((err) => toast(`Camera unavailable: ${err}`));
}

// Voice input via Web Speech API (Safari exposes it as webkitSpeechRecognition).
// If it's missing, the iOS keyboard's own dictation mic still works in the text field.
function setupMic(mic, input, status) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { mic.hidden = true; status.textContent = "Tip: use the keyboard's mic to dictate."; return; }
  let rec = null;
  mic.onclick = () => {
    if (rec) { rec.stop(); return; }
    rec = new SR();
    rec.lang = navigator.language || "en-US";
    rec.interimResults = true;
    rec.onresult = (e) => {
      input.value = Array.from(e.results).map((r) => r[0].transcript).join("");
    };
    rec.onerror = (e) => (status.textContent = `Mic error: ${e.error}`);
    rec.onend = () => { rec = null; mic.classList.remove("listening"); status.textContent = ""; };
    mic.classList.add("listening");
    status.textContent = "Listening…";
    rec.start();
  };
}

$("#add-form").onsubmit = async (e) => {
  e.preventDefault();
  const name = $("#name").value.trim();
  if (!name) { toast("Enter a name"); return; }
  const madeOn = $("#made-on").value;
  const body = { label_code: currentCode, name };
  // Today means "now"; an earlier date backdates the item so its age is counted from that day.
  if (madeOn && madeOn !== dateValue(new Date())) body.stored_at = pickedTimestamp(madeOn);
  try {
    const item = await api("/api/items", { method: "POST", body });
    toast(`Saved ${name}`);
    if (e.submitter?.id === "save-more") {
      batch = { name: item.name, stored_at: item.stored_at, codes: [item.label_code] };
      lastBatchScan = null;
      scanMode = "batch";
      show("scan");
    } else {
      show("list");
    }
  } catch (err) { toast(err.message); }
};

document.querySelectorAll("[data-outcome]").forEach((btn) => {
  btn.onclick = async () => {
    try {
      await api(`/api/items/${currentItem.id}/remove`, { method: "POST", body: { outcome: btn.dataset.outcome } });
      toast(`${currentItem.name} marked ${btn.dataset.outcome}`);
      show("list");
    } catch (err) { toast(err.message); }
  };
});

$("#detail-made-on").onchange = async (e) => {
  const value = e.target.value;
  if (!value || value === dateValue(new Date(currentItem.stored_at))) return;
  try {
    currentItem = await api(`/api/items/${currentItem.id}`, {
      method: "PATCH",
      body: { stored_at: pickedTimestamp(value, new Date(currentItem.stored_at)) },
    });
    $("#detail-when").textContent = detailWhenText(currentItem);
    toast("Date updated");
  } catch (err) {
    toast(err.message);
    setDateInput(e.target, currentItem.stored_at);
  }
};

$("#fadd-form").onsubmit = async (e) => {
  e.preventDefault();
  const name = $("#fadd-name").value.trim();
  if (!name) { toast("Enter a name"); return; }
  const freezer = document.querySelector("[name=fadd-freezer]:checked").value;
  const body = { name, freezer, quantity: Number($("#fadd-qty").value) || 1 };
  if (currentBarcode) body.barcode = currentBarcode;
  if ($("#fadd-best-by").value) body.best_by = $("#fadd-best-by").value;
  try {
    const item = await api("/api/freezer", { method: "POST", body });
    toast(`${name}: ${item.quantity} in the ${FREEZER_NAMES[freezer].toLowerCase()}`);
    currentTab = freezer;
    show("list");
  } catch (err) { toast(err.message); }
};

$("#freezer-manual").onclick = () => startFreezerAdd();

document.querySelectorAll("[data-delta]").forEach((btn) => {
  btn.onclick = () => patchFreezerItem({ delta: Number(btn.dataset.delta) }).catch((err) => toast(err.message));
});

document.querySelectorAll("[name=fdetail-freezer]").forEach((radio) => {
  radio.onchange = () => patchFreezerItem({ freezer: radio.value })
    .then(() => toast(`Moved to ${FREEZER_NAMES[radio.value].toLowerCase()}`))
    .catch((err) => { toast(err.message); renderFreezerDetail(); });
});

$("#fdetail-best-by").onchange = (e) => {
  patchFreezerItem({ best_by: e.target.value || null })
    .then(() => toast("Best-by date updated"))
    .catch((err) => { toast(err.message); renderFreezerDetail(); });
};

$("#search").oninput = () => runSearch().catch((err) => toast(err.message));

document.querySelectorAll("[data-tab]").forEach((btn) => { btn.onclick = () => showTab(btn.dataset.tab); });

$("#manual").onsubmit = (e) => { e.preventDefault(); openCode($("#manual-code").value, scanMode); };

document.querySelectorAll("[data-go]").forEach((el) => {
  el.onclick = (e) => {
    e.preventDefault();
    if (el.dataset.go === "scan") scanMode = el.dataset.mode || "store";
    show(el.dataset.go);
  };
});

setupMic($("#mic"), $("#name"), $("#mic-status"));
setupMic($("#fadd-mic"), $("#fadd-name"), $("#fadd-mic-status"));

// Arriving from a label scanned with the iPhone Camera app: /l/LO-0001 redirects to /?label=LO-0001
const fromLink = new URLSearchParams(location.search).get("label");
if (fromLink) {
  history.replaceState(null, "", "/");
  openLabel(fromLink);
} else {
  show("list");
}
