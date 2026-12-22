/* 门诊检查路线规划 · 前端逻辑
 *
 * 路由：
 *   /                        患者端（挂号 → 就诊 → 路线）
 *   /patient/tickets         检查取号
 *   /doctor                  医生端科室列表（儿童内科 / 儿童外科）
 *   /doctor/<code>           某临床科室工作台
 *   /queues                  模拟叫号看板
 *   /queues/imaging          影像预约明细
 */

const $ = (id) => document.getElementById(id);

const DEPT_COLOR = {
  "检验科": "#2563EB",
  "心电科": "#7C3AED",
  "脑电图室": "#9333EA",
  "超声科": "#0D9488",
  "放射科": "#D97706",
  "呼吸科": "#DB2777",
  "内镜中心": "#0891B2",
  "眼科": "#65A30D",
  "儿童内科": "#246FDE",
  "儿童外科": "#0D9488",
};

let CATALOG = { exams: [], departments: [], snapshot_time: "" };
const BY_CODE = {};

let live = true;
let pollTimer = null;
let tickCount = 0;

let DEPTS = [];                       // 临床科室（儿童内科 / 儿童外科）
let route = { view: "patient" };
let queueDashboardResize = null;

/* ---------------- 患者端状态 ---------------- */
const LS_KEY = "exam_patient_id";
let myId = localStorage.getItem(LS_KEY) || "";
let myPatient = null;                 // 当前挂号记录
let rx = null;                        // 医嘱
let regDept = "";                     // 表单里选中的科室
let planSig = "";                     // 上次渲染的方案指纹，避免无谓重绘
let pendingPlan = "";
let fastingRequest = 0;
let savingFasting = false;

/* ---------------- 取号页状态 ---------------- */
let ticketPage = null;                // 取号页数据（项目、队列、推荐顺序）
let ticketSelected = [];              // 按点击先后记录的检查编码
let ticketError = "";
let takingTickets = false;

/* ---------------- 医生端状态 ---------------- */
let doctorDept = null;
let patients = [];
let patientTab = "waiting";           // waiting=待诊 / issued=已开单
let currentPatient = null;
let orderRows = [];                   // 开单行：{key, dept, code, date, slot, locked}
let rowSeq = 0;
let preparation = {};                 // 准备条件：condition_id -> bool
let confirmedChecks = new Set();      // 已确认的前置规则
let issuingOrder = false;
let suppressComboOpen = false;   // 选完科室后聚焦检查项目时不要立刻展开列表

/* ==================== 工具 ==================== */

let toastTimer = null;
function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

async function api(path, options) {
  const res = await fetch(path, options);
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok) {
    const err = new Error((data && data.error) || ("HTTP " + res.status));
    err.status = res.status;
    throw err;
  }
  return data;
}

function postJSON(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
}

function parseBase(iso) {
  if (iso) {
    const d = new Date(iso);
    if (!isNaN(d.getTime())) return d;
  }
  return new Date();
}

function ymd(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/* ==================== 路由 ==================== */

function parseRoute() {
  const raw = location.pathname.replace(/\/+$/, "");
  const p = raw === "" ? "/" : raw;
  if (p === "/" || p === "/patient") return { view: "patient" };
  if (p === "/patient/tickets" || p === "/patient/imaging-tickets") return { view: "tickets" };
  if (p === "/doctor") return { view: "doctor", dept: "" };
  if (p === "/queues") return { view: "queues" };
  if (p === "/queues/imaging") return { view: "imagingQueues" };
  const m = p.match(/^\/doctor\/([\w-]+)$/);
  if (m) return { view: "doctor", dept: m[1] };
  return { view: "notfound" };
}

async function navigate(path) {
  if (path !== location.pathname) history.pushState({}, "", path);
  await renderRoute();
}

window.addEventListener("popstate", () => renderRoute());

document.addEventListener("click", (e) => {
  const a = e.target.closest("a[href]");
  if (!a) return;
  const href = a.getAttribute("href");
  if (!href || !href.startsWith("/") || a.target === "_blank") return;
  e.preventDefault();
  navigate(href);
});

async function renderRoute() {
  route = parseRoute();
  if ($("orderModal").open) $("orderModal").close();
  $("viewPatient").hidden = route.view !== "patient";
  $("viewTickets").hidden = route.view !== "tickets";
  $("viewDoctor").hidden = route.view !== "doctor";
  $("viewImagingQueues").hidden = route.view !== "imagingQueues";
  $("viewNotFound").hidden = route.view !== "notfound";
  setQueueDashboardVisible(route.view === "queues");

  const activeTab = route.view === "patient" || route.view === "tickets" ? "user"
    : route.view === "imagingQueues" ? "queues" : route.view;
  document.querySelectorAll("#viewTabs a").forEach((a) => {
    const active = a.dataset.view === activeTab;
    a.classList.toggle("on", active);
    if (active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });

  if (route.view === "patient") {
    document.title = "患者端 · 门诊检查路线规划";
    await renderPatient();
  } else if (route.view === "tickets") {
    document.title = "检查取号 · 门诊检查路线规划";
    await renderTicketsPage();
  } else if (route.view === "doctor") {
    document.title = "医生端 · 门诊检查路线规划";
    await renderDoctor();
  } else if (route.view === "queues") {
    document.title = "模拟叫号 · 门诊检查路线规划";
  } else if (route.view === "imagingQueues") {
    document.title = "影像预约明细 · 门诊检查路线规划";
    await refreshImagingQueues();
  } else {
    document.title = "页面不存在";
  }
}

function setQueueDashboardVisible(visible) {
  $("viewQueues").hidden = !visible;
  const panel = $("regularQueueDashboard");
  if (!visible) {
    queueDashboardResize?.disconnect();
    queueDashboardResize = null;
    panel.replaceChildren();
    return;
  }
  if (panel.firstElementChild) return;

  const frame = document.createElement("iframe");
  frame.className = "queue-dashboard";
  frame.title = "模拟叫号看板";
  frame.src = "/queues/dashboard.html";
  frame.addEventListener("load", () => {
    const body = frame.contentDocument?.body;
    if (!body || !frame.isConnected) return;
    const resize = () => {
      frame.style.height = `${Math.ceil(body.getBoundingClientRect().height)}px`;
    };
    queueDashboardResize?.disconnect();
    queueDashboardResize = new ResizeObserver(resize);
    queueDashboardResize.observe(body);
    resize();
  });
  panel.append(frame);
}

async function refreshImagingQueues() {
  const currentRoute = route;
  const status = $("imagingQueueStatus");
  const list = $("imagingQueueList");
  const dateInput = $("imagingQueueDate");
  const requestedDate = dateInput.value;
  try {
    const query = requestedDate ? "?date=" + encodeURIComponent(requestedDate) : "";
    const data = await api("/api/imaging-queues" + query, { cache: "no-store" });
    if (route !== currentRoute || dateInput.value !== requestedDate) return;
    if (!data.slot_starts) throw new Error("请重启后端以加载预约时段");
    dateInput.value ||= data.snapshot_time.slice(0, 10);
    const html = data.slot_starts.map((start) => {
      const slotStart = `${dateInput.value}T${start}`;
      const end = imagingSlotEnd(start, data.slot_hours);
      const slotEnd = `${dateInput.value}T${end}`;
      const state = data.snapshot_time >= slotEnd ? "已结束" : data.snapshot_time >= slotStart ? "进行中" : "未开始";
      const queues = data.queues.filter((queue) => queue.slot_start === slotStart);
      const groups = data.modalities.map((modality) => {
        const queue = queues.find((item) => item.modality === modality);
        const rows = (queue?.bookings || []).map((booking) => `<li>
          <b>${booking.ticket == null ? "待挂号" : esc(booking.ticket) + " 号"} · ${esc(booking.patient_name)}</b>
          <div class="hint">${esc(booking.visit_no)} · ${esc(booking.exam_name)}</div>
        </li>`).join("");
        return `<section class="imaging-queue-group"><h4>${esc(modality)}</h4>
          ${rows ? `<ul>${rows}</ul>` : '<p class="hint">暂无预约</p>'}</section>`;
      }).join("");
      const count = new Set(queues.flatMap((queue) => queue.bookings.map((booking) => booking.patient_id))).size;
      return `<section class="imaging-queue-period">
        <h3>${start}–${end} <span class="hint">${state} · ${count} 位患者</span></h3>
        <div class="imaging-queue-grid">${groups}</div>
      </section>`;
    }).join("");
    if (list.dataset.content !== html) {
      list.innerHTML = html;
      list.dataset.content = html;
    }
    status.hidden = true;
  } catch (e) {
    if (route !== currentRoute || dateInput.value !== requestedDate) return;
    status.textContent = "读取影像预约队列失败：" + e.message;
    status.hidden = false;
  }
}

function imagingSlotEnd(start, hours) {
  return `${String(Number(start.slice(0, 2)) + hours).padStart(2, "0")}:00`;
}

/* ==================== 数据加载 ==================== */

async function loadDepartments() {
  try {
    const d = await api("/api/departments", { cache: "no-store" });
    DEPTS = d.departments || [];
  } catch (e) {
    DEPTS = [];
  }
}

async function boot() {
  try {
    CATALOG = await api("/api/catalog");
  } catch (e) {
    toast("读取配置失败：" + e.message);
    return;
  }
  [...(CATALOG.exams || []), ...(CATALOG.legacy_exams || [])].forEach((e) => (BY_CODE[e.code] = e));
  refreshSubtle(CATALOG.snapshot_time);

  await loadDepartments();
  await renderRoute();
  poll();
}

function refreshSubtle(snapshotTime) {
  const st = parseBase(snapshotTime);
  const hh = String(st.getHours()).padStart(2, "0");
  const mm = String(st.getMinutes()).padStart(2, "0");
  $("subtle").textContent =
    hh + ":" + mm + " 快照 · " + (CATALOG.departments || []).length +
    " 个执行科室候检 · 共 " + (CATALOG.exams || []).length + " 项检查项目";
}

/* ==================== 轮询 ==================== */

async function poll() {
  clearTimeout(pollTimer);
  tickCount += 1;

  if (route.view === "imagingQueues") await refreshImagingQueues();

  if (live) {
    try {
      const d = await api("/api/snapshot", { cache: "no-store" });
      refreshSubtle(d.snapshot_time);
      renderDepts(d.departments);
      updateDeptHint(d);
    } catch (e) { /* 下一轮再试 */ }

    if (route.view === "patient" && myId) {
      await refreshMyStatus();
    }
    if (route.view === "doctor" && route.dept) {
      // 医生端低频刷新，能看到新挂号的患者
      if (tickCount % 2 === 0) await loadDeptPatients(true);
    }
    if (route.view === "tickets" && myId) {
      // 取号页的排队数字跟队列一起走
      if (tickCount % 2 === 0) await refreshTicketsQuiet();
    }
  }

  pollTimer = setTimeout(poll, 3000);
}

function renderDepts(list) {
  const box = $("depts");
  if (!box || !list || !list.length) return;
  const maxWait = Math.max(1, ...list.map((d) => d.wait_minutes));
  const sig = list.map((d) => d.name).join("|");

  if (box.dataset.sig !== sig) {
    box.dataset.sig = sig;
    box.innerHTML = list.map((d) => {
      const color = DEPT_COLOR[d.name] || "#8899AA";
      const pct = Math.max(4, (d.wait_minutes / maxWait) * 100);
      return `<div class="dept" data-dept="${esc(d.name)}">
        <div class="name"><i class="dot" style="background:${color}"></i>${esc(d.name)}</div>
        <div class="num">${Math.round(d.wait_minutes)}<small>分钟</small></div>
        <div class="hint">${d.queue_length} 人排队 · 叫到 ${d.serving_no == null ? "–" : d.serving_no} 号</div>
        <div class="bar"><i style="width:${pct}%;background:${color}"></i></div>
      </div>`;
    }).join("");
  } else {
    list.forEach((d) => {
      const el = box.querySelector('[data-dept="' + d.name + '"]');
      if (!el) return;
      el.querySelector(".num").innerHTML = Math.round(d.wait_minutes) + "<small>分钟</small>";
      el.querySelector(".hint").textContent =
        d.queue_length + " 人排队 · 叫到 " + (d.serving_no == null ? "–" : d.serving_no) + " 号";
      const bar = el.querySelector(".bar i");
      if (bar) bar.style.width = Math.max(4, (d.wait_minutes / maxWait) * 100) + "%";
    });
  }
}

function updateDeptHint(d) {
  const s = d.status || {};
  const el = $("deptHint");
  if (!el) return;
  if (s.ok) el.textContent = "来自叫号系统 · 更新于 " + (s.fetched_at || "—");
  else el.textContent = "数据源异常，显示上次快照" +
    (s.age_seconds != null ? "（" + s.age_seconds + " 秒前）" : "");
}

/* ==================== 患者端：挂号 ==================== */

async function renderPatient() {
  $("deptPanel").hidden = false;
  document.body.dataset.view = "patient";

  if (!DEPTS.length) await loadDepartments();
  renderRegDepts();

  if (!myId) {
    showReg();
    return;
  }
  const patientId = myId;
  try {
    const d = await api("/api/patient/" + encodeURIComponent(patientId), { cache: "no-store" });
    if (route.view !== "patient" || myId !== patientId) return;
    myPatient = d.patient;
  } catch (e) {
    if (route.view !== "patient" || myId !== patientId) return;
    if (e.status === 404) {
      myId = "";
      localStorage.removeItem(LS_KEY);
      showReg();
      return;
    }
    toast("读取就诊记录失败：" + e.message);
    showReg();
    return;
  }
  renderVisit();
}

function showReg() {
  $("regPanel").hidden = false;
  $("visitPanel").hidden = true;
  $("rxPanel").hidden = true;
  $("result").classList.remove("show");
  $("result").innerHTML = "";
  rx = null;
  planSig = "";
  updateRegButton();
}

function renderRegDepts() {
  const box = $("regDepts");
  if (!box) return;
  if (!DEPTS.length) {
    box.innerHTML = '<div class="empty">科室信息加载失败</div>';
    return;
  }
  box.innerHTML = DEPTS.map((d) => {
    const color = DEPT_COLOR[d.name] || "#8899AA";
    const on = d.code === regDept;
    return `<button class="dept-pick ${on ? "on" : ""}" data-dept="${d.code}">
      <div class="dn"><i class="dot" style="background:${color}"></i>${esc(d.name)}
        ${d.waiting ? `<span class="badge">待诊 ${d.waiting}</span>` : ""}</div>
      <div class="dd">${esc(d.desc)}</div>
      <div class="dm"><span>可开检查 <b>${(d.exams || []).length}</b> 项</span></div>
    </button>`;
  }).join("");

  box.querySelectorAll("[data-dept]").forEach((el) => {
    el.onclick = () => {
      regDept = el.dataset.dept;
      renderRegDepts();
      updateRegButton();
    };
  });
}

function updateRegButton() {
  const btn = $("regSubmit");
  if (!btn) return;
  btn.disabled = !regDept;
  btn.textContent = regDept ? "确认挂号" : "请先选择科室";
}

async function submitRegister() {
  const btn = $("regSubmit");
  const name = $("regName").value.trim();
  if (!regDept) { toast("请先选择科室"); return; }
  if (!name) { toast("请填写姓名"); $("regName").focus(); return; }

  btn.disabled = true;
  btn.textContent = "挂号中…";
  try {
    const d = await postJSON("/api/register", {
      name: name,
      age: Number($("regAge").value) || 0,
      gender: $("regGender").value,
      chief_complaint: $("regChief").value.trim(),
      department: regDept,
    });
    myId = d.patient.patient_id;
    myPatient = d.patient;
    localStorage.setItem(LS_KEY, myId);
    toast("挂号成功，已进入 " + d.patient.department + " 队列");
    renderVisit();
    await loadDepartments();
  } catch (e) {
    toast("挂号失败：" + e.message);
  } finally {
    updateRegButton();
  }
}

/* ==================== 患者端：就诊与医嘱 ==================== */

function renderVisit() {
  if (!myPatient) { showReg(); return; }
  $("regPanel").hidden = true;
  $("visitPanel").hidden = false;

  const issued = myPatient.status === "issued" && myPatient.prescription;
  $("visitMeta").textContent = "挂号科室：" + myPatient.department;

  $("visitCard").innerHTML = `
    <div class="visit-no">${esc(myPatient.visit_no || "—")}<small>就诊号</small></div>
    <div class="visit-info">
      <b>${esc(myPatient.name)}</b> · ${myPatient.age} 岁 · ${esc(myPatient.gender)}<br>
      ${esc(myPatient.department)} · 主诉：${esc(myPatient.chief_complaint)}
    </div>
    <div class="visit-state">
      <span class="pill ${issued ? "done" : ""}">${issued ? "已开单" : "待医生开单"}</span>
    </div>`;

  $("visitWaiting").hidden = !!issued;

  if (issued) {
    if (rx?.prescription_id !== myPatient.prescription.prescription_id) planSig = "";
    rx = myPatient.prescription;
    renderRx();
    run();
  } else {
    rx = null;
    planSig = "";
    $("rxPanel").hidden = true;
    $("result").classList.remove("show");
    $("result").innerHTML = "";
  }
}

async function refreshMyStatus() {
  if (savingFasting) return;
  const patientId = myId;
  const revision = fastingRequest;
  let d;
  try {
    d = await api("/api/patient/" + encodeURIComponent(patientId), { cache: "no-store" });
  } catch (e) {
    return;
  }
  if (myId !== patientId || route.view !== "patient" || revision !== fastingRequest) return;
  const p = d.patient;
  const before = myPatient ? myPatient.status : "";
  const hadRx = !!(myPatient && myPatient.prescription);
  const lastRxId = myPatient?.prescription?.prescription_id;
  const previousTickets = JSON.stringify(myPatient?.tickets);
  const lastFasting = myPatient?.prescription?.patient_fasting;
  myPatient = p;

  if (!hadRx && p.prescription) {
    renderVisit();
    toast("医生已开具检查单");
    return;
  }
  if (before !== p.status || lastRxId !== p.prescription?.prescription_id) {
    renderVisit();
    return;
  }
  if (rx && (previousTickets !== JSON.stringify(p.tickets) || lastFasting !== p.prescription?.patient_fasting)) {
    rx = p.prescription;
    renderRx();
    await run();
    return;
  }
  // 已开单：队列在变，隔一次轮询重算，避免频繁重绘
  if (p.prescription && rx && tickCount % 2 === 0) await run();
}

function examGroup(code) {
  return BY_CODE[code]?.group || "routine";
}

function renderRx() {
  const taken = (myPatient && myPatient.tickets) || {};
  const bookings = myPatient?.imaging_bookings || {};
  $("rxPanel").hidden = false;
  renderFasting($("rxFasting"), rx);

  $("rxItems").innerHTML = (rx.items || []).map((c) => {
    const e = BY_CODE[c] || { name: c, department: "—" };
    const color = DEPT_COLOR[e.department] || "#8899AA";
    const tk = taken[c];
    const booking = bookings[c];
    return `<div class="rx-item">
      <span class="nm">${esc(e.name)}</span>
      <span class="dp"><i class="dot" style="background:${color};margin-right:4px"></i>${esc(e.department)}</span>
      ${booking ? `<span class="rx-appt">预约 ${esc(booking.slot_start.replace("T", " "))}</span>` : ""}
      ${tk != null ? `<span class="tk-tag">${tk} 号</span>` : ""}
    </div>`;
  }).join("");
  $("rxMeta").textContent =
    rx.patient_name + " · " + rx.department + " · " + rx.doctor +
    (rx.created_at ? " · 开单于 " + rx.created_at : "");

  const remaining = (rx.items || []).filter((c) => !(c in taken));
  const btn = $("goTickets");
  btn.textContent = remaining.length ? `去取号（${remaining.length} 项）` : "已全部取号";
  btn.disabled = remaining.length === 0;
}

function renderFasting(panel, prescription) {
  const exams = (prescription?.items || []).map((c) => BY_CODE[c]).filter((e) => e?.requires_fasting);
  panel.hidden = !exams.length;
  if (panel.hidden) {
    panel.replaceChildren();
    delete panel.dataset.signature;
    return;
  }
  const signature = JSON.stringify([prescription.prescription_id, prescription.items, prescription.states,
    prescription.patient_fasting, savingFasting, takingTickets]);
  if (panel.dataset.signature === signature) return;
  panel.dataset.signature = signature;
  const fasting = prescription.patient_fasting;
  const denied = prescription.states?.S01 === false;
  let status = "待本人确认。确认已按医嘱空腹后，才能为这些检查取号。";
  if (fasting === true) status = "您已确认按医嘱空腹。";
  if (fasting === false) status = "您已登记目前未空腹，暂不能为这些检查取号。";
  if (denied) status = "医生已记录空腹条件未满足。请联系开单医生复核后再取号。";
  const actions = [];
  if (!denied) {
    if (fasting !== true) actions.push(["true", "我已按医嘱空腹"]);
    if (fasting !== false) actions.push(["false", "我目前未空腹"]);
    if (typeof fasting === "boolean") actions.push(["clear", "撤回确认"]);
  }
  const fastingCodes = new Set(exams.map((e) => e.code));
  const otherChecks = new Set((CATALOG.required_conditions || [])
    .filter((r) => fastingCodes.has(r.exam_id) && r.condition_id !== "S01").map((r) => r.condition_id));
  const otherPrep = (CATALOG.conditions || []).filter((c) => otherChecks.has(c.condition_id)).map((c) => {
    const state = prescription.states?.[c.condition_id];
    return esc(c.name) + "（" + (state === true ? "已满足" : state === false ? "未满足" : "待确认") + "）";
  });
  panel.innerHTML = '<div><h3>空腹确认</h3><p>涉及检查：' + exams.map((e) => esc(e.name)).join("、") +
    '</p><p class="fasting-status' + (denied || fasting === false ? " fasting-warning" : "") +
    '" role="status">' + status + "</p>" +
    (otherPrep.length ? "<p>部分项目另需医生核对：" + otherPrep.join("、") + "</p>" : "") +
    '</div><div class="fasting-controls">' +
    actions.map(([value, label]) => '<button type="button" class="btn ' + (value === "true" ? "primary" : "ghost") +
      '" data-fasting-action="' + value + '"' + (savingFasting || takingTickets ? " disabled" : "") + ">" + label + "</button>").join("") + "</div>";
  panel.querySelectorAll("[data-fasting-action]").forEach((button) => {
    button.onclick = () => {
      const action = button.dataset.fastingAction;
      updateFasting(prescription, action === "clear" ? null : action === "true");
    };
  });
}

async function updateFasting(prescription, confirmed) {
  if (savingFasting || takingTickets || !myId) return;
  const patientId = myId;
  const prescriptionId = prescription.prescription_id;
  fastingRequest += 1;
  savingFasting = true;
  const onTicketPage = route.view === "tickets";
  if (onTicketPage) renderTicketList();
  else renderFasting($("rxFasting"), prescription);
  try {
    const result = await postJSON("/api/patient/" + encodeURIComponent(patientId) + "/fasting",
      { prescription_id: prescriptionId, confirmed });
    if (myId !== patientId) return;
    if (rx?.prescription_id === prescriptionId) {
      rx = result.prescription;
      if (myPatient?.patient_id === patientId) myPatient.prescription = rx;
    }
    if (ticketPage?.prescription?.prescription_id === prescriptionId) ticketPage.prescription = result.prescription;
    ticketError = "";
    toast(confirmed === null ? "已撤回空腹确认" : "空腹状态已更新");
  } catch (e) {
    toast("更新空腹状态失败：" + e.message);
  } finally {
    savingFasting = false;
    if (myId === patientId && route.view === "tickets") {
      await refreshTicketsQuiet();
      renderTicketList();
    } else if (myId === patientId && route.view === "patient" && rx) {
      renderRx();
      await refreshMyStatus();
      await run();
    }
  }
}

async function run() {
  if (!rx) return;
  const pid = rx.patient_id;
  const prescriptionId = rx.prescription_id;
  const requestKey = JSON.stringify([prescriptionId, myPatient?.tickets, myPatient?.fixed_prefix, rx.patient_fasting]);
  if (pendingPlan === requestKey) return;
  pendingPlan = requestKey;
  if (!planSig) {
    $("result").textContent = "正在根据医嘱和当前队列计算推荐路线…";
    $("result").classList.add("show");
  }
  try {
    const d = await postJSON("/api/recommend", { patient_id: pid });
    if (rx?.prescription_id !== prescriptionId || pendingPlan !== requestKey) return;
    const sig = JSON.stringify([requestKey, d.route_status, d.status, d.steps, d.deferred,
      d.ticket_block_size, d.fixed_prefix, d.conflicts, d.notes, d.reminders, d.imaging, d.snapshot_time]);
    if (sig === planSig) return;
    planSig = sig;
    renderResult(d);
  } catch (e) {
    if (rx?.prescription_id !== prescriptionId || pendingPlan !== requestKey) return;
    planSig = "";
    $("result").innerHTML = '<div class="alert"><b>生成路线失败</b>' + esc(e.message) + "</div>";
    $("result").classList.add("show");
  } finally {
    if (pendingPlan === requestKey) pendingPlan = "";
  }
}

/* ==================== 检查取号页 ==================== */

async function renderTicketsPage() {
  if (!myId) { await navigate("/"); return; }
  const patientId = myId;
  const ticketRoute = route;
  $("orderModal").hidden = true;
  $("tkTitle").textContent = "需要取号的检查";
  $("tkGuide").textContent = "左侧编号是推荐顺序。可按自己的顺序点选，受限项目会显示原因。";
  ticketPage = null;
  ticketSelected = [];
  ticketError = "";
  $("tkList").textContent = "正在读取可取号项目和推荐顺序…";
  $("tkFasting").hidden = true;
  $("tkSelectAll").disabled = true;
  $("tkClearAll").disabled = true;
  $("tkSubmit").disabled = true;
  $("tkPin").hidden = true;
  $("tkSelectedOrder").hidden = true;
  $("tkHint").hidden = true;
  $("ticketCount").textContent = "已选 0 项";
  $("ticketCrumbHint").textContent = "";
  try {
    const data = await api("/api/patient/" + encodeURIComponent(patientId) + "/tickets",
      { cache: "no-store" });
    if (route !== ticketRoute || myId !== patientId) return;
    ticketPage = data;
  } catch (e) {
    if (route !== ticketRoute || myId !== patientId) return;
    toast("读取检查取号信息失败：" + e.message);
    await navigate("/");
    return;
  }
  renderTicketList();
}

async function refreshTicketsQuiet() {
  if (!myId || !ticketPage || savingFasting || takingTickets || $("orderModal").open) return;
  const patientId = myId;
  const ticketRoute = route;
  const revision = fastingRequest;
  try {
    const data = await api("/api/patient/" + encodeURIComponent(patientId) + "/tickets",
      { cache: "no-store" });
    if (myId !== patientId || route !== ticketRoute || revision !== fastingRequest ||
        takingTickets || $("orderModal").open) return;
    if (ticketPage?.prescription?.prescription_id !== data.prescription?.prescription_id) {
      ticketSelected = [];
      ticketError = "检查单已更新，请重新选择取号项目。";
    }
    ticketPage = data;
    renderTicketList();
  } catch (e) { /* 下一轮再试 */ }
}

function renderTicketList() {
  const box = $("tkList");
  const exams = (ticketPage && ticketPage.exams) || [];
  renderFasting($("tkFasting"), ticketPage?.prescription);

  if (!exams.length) {
    ticketSelected = [];
    box.innerHTML = '<div class="empty"><b>暂无检查医嘱</b><p>医生开单后会显示在这里。</p></div>';
    $("ticketCount").textContent = "已选 0 项";
    $("tkSelectAll").disabled = true;
    $("tkClearAll").disabled = true;
    $("tkSubmit").disabled = true;
    $("tkPin").hidden = true;
    $("tkSelectedOrder").hidden = true;
    $("tkHint").hidden = true;
    return;
  }

  const takenSet = new Set(exams.filter((e) => e.taken).map((e) => e.code));
  const byCode = new Map(exams.map((exam) => [exam.code, exam]));
  const selSet = new Set();
  // 前置尚未取号且未在本批选中时，需先选择前置检查
  const openReq = (e) => (e.requires_open || []).filter((c) => !takenSet.has(c) && !selSet.has(c));
  const nameOf = (c) => (BY_CODE[c] || {}).name || c;
  const blockers = (e) => e.ticket_blockers?.length ? e.ticket_blockers : (
    (e.requires_absent || []).length
      ? [`缺少前置检查「${e.requires_absent.map(nameOf).join("、")}」，请联系医生补开后再取号。`] : []
  );
  ticketSelected = ticketSelected.filter((code) => {
    const item = byCode.get(code);
    if (!item || item.taken || blockers(item).length || openReq(item).length) return false;
    selSet.add(code);
    return true;
  });
  const orderedCodes = new Set([...(ticketPage.recommended_order || []), ...byCode.keys()]);
  const candidates = [...orderedCodes].map((code) => byCode.get(code))
    .filter((item) => item && !item.taken && !selSet.has(item.code) && !blockers(item).length);
  $("tkSelectAll").disabled = takingTickets || !candidates.some((item) => !openReq(item).length);
  $("tkSelectAll").onclick = () => {
    if (takingTickets) return;
    // 每次选取推荐顺序中最靠前且前置已满足的项目。
    let item = candidates.find((exam) => !selSet.has(exam.code) && !openReq(exam).length);
    while (item) {
      ticketSelected.push(item.code);
      selSet.add(item.code);
      item = candidates.find((exam) => !selSet.has(exam.code) && !openReq(exam).length);
    }
    ticketError = "";
    renderTicketList();
  };
  $("tkClearAll").disabled = takingTickets || !ticketSelected.length;
  $("tkClearAll").onclick = () => {
    if (takingTickets) return;
    ticketSelected = [];
    ticketError = "";
    renderTicketList();
  };
  const nextCode = (ticketPage.recommended_order || []).find((code) => {
    const item = byCode.get(code);
    return item && !item.taken && !selSet.has(code) && !blockers(item).length &&
      !openReq(item).length && !item.route_notes?.length;
  });

  box.innerHTML = exams.map((e) => {
    const color = DEPT_COLOR[e.department] || "#8899AA";
    const dp = `<span class="dp"><i class="dot" style="background:${color}"></i>${esc(e.department)}</span>`;
    if (e.taken) {
      const fixed = (ticketPage.fixed_prefix || []).indexOf(e.code) + 1;
      return `<div class="tk-row done">
        <div class="tk-ord">${e.order || "·"}</div>
        <div class="tk-main">
          <div class="tk-name">${esc(e.name)}${dp}</div>
          <div class="tk-meta">${fixed ? "已取号 · 自选顺序第 " + fixed + " 项" : (e.appointment_queue ? esc(imagingQueueText(e.appointment_queue)) : "已取号 · 由系统安排检查顺序")}</div>
          ${(e.route_notes || []).map((reason) => `<div class="tk-meta tk-lock">${esc(reason)}</div>`).join("")}
        </div>
        <span class="tk-taken">${e.ticket} 号</span>
      </div>`;
    }
    const on = ticketSelected.includes(e.code);
    const missing = openReq(e);
    const lockReasons = blockers(e);
    const lockMessage = lockReasons.join(" ") || (missing.length ? `请先为「${missing.map(nameOf).join("、")}」取号` : "");
    const now = (e.next_ticket == null) ? "–" : e.next_ticket;
    const eta = (e.call_eta == null) ? "" : `（约 ${Math.round(e.call_eta)} 分后叫到）`;
    const row = `<button type="button" class="tk-row ${on ? "on" : ""}${lockMessage ? " locked" : ""}" data-code="${esc(e.code)}" aria-pressed="${on}"${lockMessage ? ' aria-disabled="true"' : ""}>
      <div class="tk-ord">${e.order || "·"}</div>
      <div class="tk-main">
        <div class="tk-name">${esc(e.name)}${dp}${e.code === nextCode ? '<span class="next-tag">建议先取号</span>' : ""}</div>
        ${e.appointment_queue ? `<div class="tk-meta">${esc(imagingQueueText(e.appointment_queue))}</div>` : ""}
        ${lockMessage
          ? `<div class="tk-meta tk-lock">${esc(lockMessage)}</div>`
          : e.modality ? "" : `<div class="tk-meta">
          当前叫到 <b>${e.serving_no == null ? "–" : e.serving_no}</b> 号 ·
          排队 <b>${e.queue_length}</b> 人 / 约 ${Math.round(e.wait_minutes)} 分 ·
          现在取号≈<b>${now}</b> 号${eta}
        </div>`}
        ${!lockMessage ? (e.route_notes || []).map((reason) => `<div class="tk-meta tk-lock">${esc(reason)}</div>`).join("") : ""}
      </div>
      <span class="tk-tick"></span>
    </button>`;
    return row;
  }).join("");

  box.querySelectorAll("button[data-code]").forEach((el) => {
    el.onclick = () => {
      const c = el.dataset.code;
      const e = byCode.get(c);
      if (takingTickets || savingFasting) return;
      const reasons = blockers(e);
      if (reasons.length) { toast(reasons[0]); return; }
      const i = ticketSelected.indexOf(c);
      if (i >= 0) {
        // 取消这一项时，依赖它的已选项一并取消，保证选择始终合法
        ticketSelected.splice(i, 1);
        const dropped = [];
        const unavailable = new Set([c]);
        ticketSelected = ticketSelected.filter((x) => {
          const it = byCode.get(x);
          if (it && (it.requires_open || []).some((code) => unavailable.has(code))) {
            dropped.push(nameOf(x));
            unavailable.add(x);
            return false;
          }
          return true;
        });
        if (dropped.length) {
          toast(`已取消「${nameOf(c)}」，${dropped.join("、")} 依赖它，一并取消`);
        }
      } else {
        const missing = openReq(e || {});
        if (missing.length) {
          toast(`请先为「${missing.map(nameOf).join("、")}」取号，再为「${(e || {}).name || c}」取号`);
          return;
        }
        ticketSelected.push(c);          // 记录点击先后，这就是取号顺序
      }
      ticketError = "";
      renderTicketList();
    };
  });

  const left = exams.filter((e) => !e.taken).length;
  $("ticketCrumbHint").textContent = left
    ? `还有 ${left} 项未取号`
    : "全部项目已取号";
  $("ticketCount").textContent = `已选 ${ticketSelected.length} 项`;
  $("tkSelectedOrder").hidden = !ticketSelected.length;
  $("tkSelectedOrder").textContent = "本次取号顺序　" + ticketSelected.map(nameOf).join(" → ");
  $("tkSubmit").disabled = takingTickets || savingFasting || ticketSelected.length === 0;
  $("tkPin").hidden = !ticketSelected.length || !matchesRecommendation();
  $("tkPin").disabled = takingTickets || savingFasting;
  $("tkSubmit").textContent = ticketSelected.length
    ? `确认取号（${ticketSelected.length} 项）` : "确认取号";

  // 一次为多项检查取号时，两个号可能同时被叫到——提前说清楚，别等号作废了才发现
  const hint = ticketError || collisionHint();
  $("tkHint").hidden = !hint;
  $("tkHint").textContent = hint;
}

/** 选中项的「取号后叫到时刻」是否挤在一起 */
function collisionHint() {
  const exams = (ticketPage && ticketPage.exams) || [];
  const travel = (ticketPage && ticketPage.travel_minutes) || 4;
  const sel = ticketSelected
    .map((c) => exams.find((e) => e.code === c))
    .filter((e) => e && e.call_eta != null)
    .sort((a, b) => a.call_eta - b.call_eta);

  for (let i = 1; i < sel.length; i += 1) {
    const prev = sel[i - 1];
    const cur = sel[i];
    // 同科室两项是一次到场顺带做完，不算撞车
    if (prev.department === cur.department) continue;
    const gap = cur.call_eta - prev.call_eta;
    const need = (prev.service_minutes || 0) + travel;
    if (gap < need) {
      return `「${prev.name}」与「${cur.name}」取号后的叫号时间只差约 ${Math.round(gap)} 分钟，` +
        `而做完前一项再走到下一个科室约需 ${Math.round(need)} 分钟，可能来不及两边都到。` +
        `建议先为一项检查取号，做完后再为下一项取号。`;
    }
  }
  return "";
}

function availableRecommendation() {
  const available = new Set(ticketPage.exams.filter((e) => !e.taken &&
    !e.route_notes?.length && !e.ticket_blockers?.length && !e.requires_absent?.length).map((e) => e.code));
  return (ticketPage.recommended_order || []).filter((code) => available.has(code));
}

function matchesRecommendation() {
  const recommended = availableRecommendation();
  const routineSel = ticketSelected.filter((code) => examGroup(code) !== "imaging");
  return routineSel.every((code, i) => code === recommended[i]);
}

function reviewTicketOrder() {
  if (takingTickets || savingFasting || !ticketSelected.length) return;
  const names = (codes) => esc(codes.map((c) => BY_CODE[c]?.name || c).join(" → "));
  const recommended = availableRecommendation();
  const fixed = ticketPage.fixed_prefix || [];
  $("orderModalText").innerHTML = (recommended.length ? "当前建议：" + names(recommended) + "。<br>" : "") +
    "您本次选择：<b>" + names(ticketSelected) + "</b>。<br>" +
    (fixed.length ? "这些检查将依次接在此前固定的 " + fixed.length + " 项之后。" : "这些检查将按点击顺序固定在路线最前。") +
    "其余项目由 CP-SAT 重新规划。";
  $("orderModal").showModal();
}

function submitTickets() {
  if (takingTickets || savingFasting || !ticketSelected.length) return;
  if (!matchesRecommendation()) reviewTicketOrder();
  else doTakeTickets("recommended");
}

async function doTakeTickets(mode) {
  if (takingTickets || savingFasting || !ticketSelected.length) return;
  const patientId = myId;
  takingTickets = true;
  ticketError = "";
  $("tkSelectAll").disabled = true;
  $("tkClearAll").disabled = true;
  const btn = $("tkSubmit");
  btn.disabled = true;
  btn.textContent = "取号中…";
  const issued = [];
  try {
    const routine = ticketSelected.filter((c) => examGroup(c) !== "imaging");
    const imaging = ticketSelected.filter((c) => examGroup(c) === "imaging");
    const calls = [];
    if (routine.length) calls.push({ codes: routine, mode, group: "routine" });
    if (imaging.length) calls.push({ codes: imaging, mode: "recommended", group: "imaging" });
    for (const call of calls) {
      const r = await postJSON(`/api/patient/${encodeURIComponent(patientId)}/tickets`, {
        items: call.codes, mode: call.mode,
        prescription_id: ticketPage.prescription.prescription_id, group: call.group,
      });
      issued.push(...(r.issued || []));
    }
    if (route.view !== "tickets" || myId !== patientId) return;
    const nums = issued.map((x) => `${x.name} ${x.ticket} 号`).join("、");
    toast(nums ? "取号成功：" + nums : "已完成取号");
    ticketSelected = [];
    planSig = "";                       // 号变了，回去必须重绘
    await navigate("/");
  } catch (e) {
    const done = issued.length
      ? "已取号：" + issued.map((x) => `${x.name} ${x.ticket} 号`).join("、") + "；" : "";
    ticketError = "本次未能完成取号。" + done + e.message;
    toast(ticketError);
  } finally {
    takingTickets = false;
    if (route.view === "tickets") {
      renderTicketList();
      if (ticketError) await refreshTicketsQuiet();
    } else if (route.view === "patient" && rx && myId === patientId) {
      renderFasting($("rxFasting"), rx);
    }
  }
}

/* ==================== 医生端 ==================== */

function clinicalCodes() {
  return (doctorDept && CATALOG.clinical_catalog?.[doctorDept.code]) || [];
}

function clinicalDeptsInOrder() {
  const out = [];
  for (const code of clinicalCodes()) {
    const dept = BY_CODE[code]?.department;
    if (dept && !out.includes(dept)) out.push(dept);
  }
  return out;
}

function examsOfDept(dept) {
  return clinicalCodes().filter((code) => BY_CODE[code]?.department === dept);
}

function defaultSlotDate() {
  const base = parseBase(CATALOG.snapshot_time);
  const starts = CATALOG.imaging_slot_starts || [];
  const last = starts[starts.length - 1] || "14:00";
  const cutoff = new Date(base);
  cutoff.setHours(Number(last.slice(0, 2)) + (CATALOG.imaging_slot_hours || 2), 0, 0, 0);
  if (base >= cutoff) {
    const next = new Date(base);
    next.setDate(next.getDate() + 1);
    return ymd(next);
  }
  return ymd(base);
}

function newRow() {
  return { key: ++rowSeq, dept: "", code: "", date: defaultSlotDate(), slot: "", locked: false };
}

async function renderDoctor() {
  document.body.dataset.view = "doctor";

  if (!DEPTS.length) await loadDepartments();

  if (!route.dept) {
    doctorDept = null;
    currentPatient = null;
    patients = [];
    orderRows = [];
    $("doctorHome").hidden = false;
    $("doctorDept").hidden = true;
    renderDoctorDepts();
    return;
  }

  const cfg = DEPTS.find((d) => d.code === route.dept);
  if (!cfg) {
    $("viewDoctor").hidden = true;
    $("viewNotFound").hidden = false;
    return;
  }

  doctorDept = cfg;
  $("doctorHome").hidden = true;
  $("doctorDept").hidden = false;
  $("crumbName").textContent = cfg.name;
  $("crumbHint").textContent = cfg.desc;
  document.title = cfg.name + " · 医生端";

  patientTab = "waiting";
  currentPatient = null;
  patients = [];
  orderRows = [];
  preparation = {};
  confirmedChecks = new Set();
  renderPatientTabs();
  renderPatientList();
  renderPatientInfo();
  renderOrderRows();
  renderExamChecks();

  await loadDeptPatients();
}

function renderDoctorDepts() {
  const box = $("doctorDepts");
  box.innerHTML = DEPTS.map((d) => {
    const color = DEPT_COLOR[d.name] || "#8899AA";
    const waiting = d.waiting || 0;
    return `<a class="dept-pick" href="/doctor/${d.code}">
      <div class="dn"><i class="dot" style="background:${color}"></i>${esc(d.name)}
        <span class="badge">${waiting ? "待诊 " + waiting : "暂无待诊"}</span></div>
      <div class="dd">${esc(d.desc)}</div>
      <div class="dm"><span>本科室可开 <b>${(d.exams || []).length}</b> 项检查</span></div>
    </a>`;
  }).join("");
}

async function loadDeptPatients(quiet) {
  if (!doctorDept) return;
  const code = doctorDept.code;
  try {
    const d = await api("/api/doctor/" + code + "/patients", { cache: "no-store" });
    if (route.view !== "doctor" || route.dept !== code) return;
    patients = d.patients || [];
  } catch (e) {
    if (route.view !== "doctor" || route.dept !== code) return;
    if (!quiet) {
      toast("读取患者失败：" + e.message);
      patients = [];
    } else {
      return;
    }
  }
  if (currentPatient && !patients.some((p) => p.patient_id === currentPatient)) {
    currentPatient = null;
    orderRows = [];
    preparation = {};
    confirmedChecks = new Set();
    renderOrderRows();
    renderExamChecks();
  }
  renderPatientTabs();
  renderPatientList();
  renderPatientInfo();
}

function renderPatientTabs() {
  const waiting = patients.filter((p) => p.status !== "issued").length;
  const issued = patients.length - waiting;
  $("waitingCount").textContent = waiting;
  $("issuedCount").textContent = issued;
  document.querySelectorAll(".ptab").forEach((btn) => {
    const on = btn.dataset.tab === patientTab;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-selected", String(on));
  });
}

function renderPatientList() {
  const box = $("patients");
  if (!doctorDept) return;
  const list = patients.filter((p) => (patientTab === "issued" ? p.status === "issued" : p.status !== "issued"));
  if (!list.length) {
    box.innerHTML = `<div class="empty"><b>${patientTab === "issued" ? "暂无已开单患者" : "暂无待诊患者"}</b>
      <p>${patientTab === "issued" ? "医生开单后会显示在这里。" : "患者在患者端挂「" + esc(doctorDept.name) + "」后，会出现在这里。"}</p></div>`;
    return;
  }
  box.innerHTML = list.map((p) => {
    const on = p.patient_id === currentPatient;
    const st = p.status === "issued"
      ? '<span class="st done">已开单</span>'
      : '<span class="st wait">待诊</span>';
    const line = p.prescription
      ? "医嘱：" + p.prescription.items.map((c) => (BY_CODE[c] || {}).name || c).join("、")
      : "主诉：" + (p.chief_complaint || "—");
    return `<button type="button" class="patient-card ${on ? "on" : ""}" data-pid="${esc(p.patient_id)}">
      <div class="row1">
        <span class="pname">${esc(p.name)}</span>
        <span class="pmeta">${esc(p.visit_no || "")} · ${p.age} 岁 · ${esc(p.gender)}</span>
        ${st}
      </div>
      <div class="chief">${esc(line)}</div>
    </button>`;
  }).join("");

  box.querySelectorAll("[data-pid]").forEach((el) => {
    el.onclick = () => selectPatient(el.dataset.pid);
  });
}

function renderPatientInfo() {
  const box = $("patientInfo");
  const p = patients.find((x) => x.patient_id === currentPatient);
  if (!p) {
    box.innerHTML = '<div class="empty"><b>请从左侧选择一位患者</b><p>选择后这里显示患者个人信息，下方可为其开具检查。</p></div>';
    return;
  }
  const rxInfo = p.prescription;
  const taken = p.tickets || {};
  let rxHtml = "";
  if (rxInfo) {
    const chips = (rxInfo.items || []).map((c) => {
      const e = BY_CODE[c] || { name: c, department: "—" };
      const booking = p.imaging_bookings?.[c];
      const extra = booking ? " · " + booking.slot_start.replace("T", " ") : "";
      const tk = taken[c] != null ? " · 已取 " + taken[c] + " 号" : "";
      return `<span class="rx-chip">${esc(e.name)}<small>${esc(e.department)}${esc(extra)}${esc(tk)}</small></span>`;
    }).join("");
    rxHtml = `<div class="info-rx"><span class="hint">已开单（${esc(rxInfo.created_at || "—")}）：</span>${chips}</div>`;
  }
  box.innerHTML = `
    <div class="panel-head">
      <h2>${esc(p.name)} <small class="pinfo-sub">${esc(p.department)}</small></h2>
      <span class="pill ${p.status === "issued" ? "done" : ""}">${p.status === "issued" ? "已开单" : "待诊"}</span>
      <span class="spacer"></span>
      <span class="hint">就诊号 ${esc(p.visit_no || "—")}</span>
    </div>
    <div class="info-grid">
      <div class="info-item"><span>姓名</span><b>${esc(p.name)}</b></div>
      <div class="info-item"><span>性别 / 年龄</span><b>${esc(p.gender)} · ${p.age} 岁</b></div>
      <div class="info-item"><span>挂号科室</span><b>${esc(p.department)}</b></div>
      <div class="info-item"><span>就诊号</span><b>${esc(p.visit_no || "—")}</b></div>
      <div class="info-item wide"><span>主诉</span><b>${esc(p.chief_complaint || "—")}</b></div>
    </div>
    ${rxHtml}`;
}

function selectPatient(pid) {
  if (issuingOrder) return;
  currentPatient = pid;
  const p = patients.find((x) => x.patient_id === pid);
  orderRows = [];
  preparation = { ...(p?.prescription?.states || {}) };
  confirmedChecks = new Set(p?.prescription?.confirmed_prerequisites || []);
  for (const code of (p?.prescription?.items || [])) {
    const e = BY_CODE[code];
    if (!e) continue;
    const booking = p?.imaging_bookings?.[code];
    orderRows.push({
      key: ++rowSeq,
      dept: e.department,
      code,
      date: booking?.slot_start?.slice(0, 10) || defaultSlotDate(),
      slot: booking?.slot_start?.slice(11, 16) || "",
      locked: examGroup(code) === "imaging" && p?.tickets?.[code] != null,
    });
  }
  if (!orderRows.length) orderRows.push(newRow());
  renderPatientTabs();
  renderPatientList();
  renderPatientInfo();
  renderOrderRows();
  renderExamChecks();
}

/* ---------- 可搜索下拉框 ---------- */

function comboOptionsFor(row, field) {
  if (field === "dept") {
    return clinicalDeptsInOrder().map((name) => ({
      value: name,
      label: name,
      sub: `${examsOfDept(name).length} 项`,
    }));
  }
  if (!row.dept) return [];
  return examsOfDept(row.dept).map((code) => {
    const e = BY_CODE[code];
    const tags = [];
    if (e.service_minutes) tags.push(`${e.service_minutes} 分钟`);
    if (e.requires_fasting) tags.push("需空腹");
    if (examGroup(code) === "imaging") tags.push("需预约");
    if (e.requires && e.requires.length) tags.push("有前置检查");
    return { value: code, label: e.name, sub: tags.join(" · ") };
  });
}

function setupCombo(container, cfg) {
  const input = container.querySelector(".combo-input");
  const list = container.querySelector(".combo-list");
  input.value = cfg.selectedLabel || "";
  input.placeholder = cfg.placeholder || "";
  input.disabled = !!cfg.disabled;
  container.classList.toggle("disabled", !!cfg.disabled);
  let active = -1;
  let visible = [];

  const close = () => {
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
  };
  const choose = (value) => {
    close();
    cfg.onSelect(value);
  };
  const highlight = () => {
    list.querySelectorAll(".combo-opt").forEach((btn, i) => btn.classList.toggle("active", i === active));
    const el = list.querySelector(".combo-opt.active");
    if (el) el.scrollIntoView({ block: "nearest" });
  };
  const open = (filter) => {
    if (cfg.disabled) return;
    const q = String(filter || "").trim().toLowerCase();
    visible = cfg.options.filter((o) =>
      !q || o.label.toLowerCase().includes(q) || o.value.toLowerCase().includes(q) ||
      String(o.sub || "").toLowerCase().includes(q));
    active = visible.length ? 0 : -1;
    list.innerHTML = visible.length
      ? visible.map((o, i) => `<button type="button" class="combo-opt${i === 0 ? " active" : ""}" data-value="${esc(o.value)}">
          <span>${esc(o.label)}</span>${o.sub ? `<small>${esc(o.sub)}</small>` : ""}
        </button>`).join("")
      : `<div class="combo-empty">${cfg.options.length ? "没有匹配的选项" : "暂无可选项"}</div>`;
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
    list.querySelectorAll(".combo-opt").forEach((btn) => {
      btn.onmousedown = (e) => { e.preventDefault(); choose(btn.dataset.value); };
    });
  };

  input.onfocus = () => { if (!suppressComboOpen) open(""); };
  input.onclick = () => { if (list.hidden) open(""); };
  input.oninput = () => open(input.value);
  input.onkeydown = (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (list.hidden) { open(""); return; }
      if (!visible.length) return;
      active = (active + (e.key === "ArrowDown" ? 1 : -1) + visible.length) % visible.length;
      highlight();
    } else if (e.key === "Enter") {
      if (!list.hidden && active >= 0 && visible[active]) {
        e.preventDefault();
        choose(visible[active].value);
      }
    } else if (e.key === "Escape") {
      input.value = cfg.selectedLabel || "";
      close();
      input.blur();
    }
  };
  input.onblur = () => {
    setTimeout(() => {
      if (list.hidden) input.value = cfg.selectedLabel || "";
    }, 140);
    setTimeout(close, 120);
  };
}

/* ---------- 开单行 ---------- */

function orderSelection() {
  const codes = [];
  const problems = [];
  for (let i = 0; i < orderRows.length; i += 1) {
    const row = orderRows[i];
    if (!row.dept && !row.code) continue;
    if (!row.dept) { problems.push(`第 ${i + 1} 项请选择执行科室`); continue; }
    if (!row.code) { problems.push(`第 ${i + 1} 项请选择检查项目`); continue; }
    const exam = BY_CODE[row.code];
    if (!exam) { problems.push(`第 ${i + 1} 项检查项目无效`); continue; }
    if (codes.includes(row.code)) { problems.push(`「${exam.name}」重复选择，请合并为一项`); continue; }
    if (examGroup(row.code) === "imaging" && !row.slot) {
      problems.push(`请为「${exam.name}」选择预约时段`);
      continue;
    }
    codes.push(row.code);
  }
  return { codes, problems };
}

function updateOrderButtons() {
  const btn = $("issueOrder");
  const summary = $("orderSummary");
  const { codes, problems } = orderSelection();
  const ready = !!currentPatient && !issuingOrder && codes.length > 0 && !problems.length;
  btn.disabled = !ready;
  btn.textContent = issuingOrder ? "开单中…" : "开单";
  if (!currentPatient) summary.textContent = "请先从左侧选择患者";
  else if (problems.length) summary.textContent = problems[0];
  else if (!codes.length) summary.textContent = "请添加至少一项检查";
  else summary.textContent = `本次将开具 ${codes.length} 项检查`;
}

function renderOrderRows() {
  const box = $("orderRows");
  if (!currentPatient) {
    box.innerHTML = '<div class="empty"><b>请先选择患者</b><p>选择左侧患者后，即可在下方逐行选择执行科室与检查项目。</p></div>';
    updateOrderButtons();
    return;
  }
  const enabled = !issuingOrder;
  const minDate = (CATALOG.snapshot_time || "").slice(0, 10);
  box.innerHTML = orderRows.map((row, i) => {
    const exam = row.code ? BY_CODE[row.code] : null;
    const needsSlot = exam && examGroup(row.code) === "imaging";
    const slots = (CATALOG.imaging_slot_starts || []).map((t) => {
      const end = imagingSlotEnd(t, CATALOG.imaging_slot_hours || 2);
      return `<option value="${esc(t)}"${row.slot === t ? " selected" : ""}>${esc(t)}–${esc(end)}</option>`;
    }).join("");
    return `<div class="order-row" data-key="${row.key}">
      <div class="order-head">
        <span class="order-idx">检查 ${i + 1}</span>
        ${exam ? `<span class="hint">${esc(exam.department)} · ${esc(exam.name)}${exam.requires_fasting ? " · 需空腹" : ""}</span>` : ""}
      </div>
      <div class="order-fields${needsSlot ? " with-slot" : ""}">
        <div class="field">
          <label>执行科室</label>
          <div class="combo" data-field="dept">
            <input type="text" class="combo-input" autocomplete="off" role="combobox" aria-expanded="false" placeholder="点击选择或输入科室"${enabled ? "" : " disabled"}>
            <span class="combo-arrow">▾</span>
            <div class="combo-list" hidden></div>
          </div>
        </div>
        <div class="field">
          <label>检查项目</label>
          <div class="combo" data-field="exam">
            <input type="text" class="combo-input" autocomplete="off" role="combobox" aria-expanded="false"${row.dept && enabled ? "" : " disabled"}>
            <span class="combo-arrow">▾</span>
            <div class="combo-list" hidden></div>
          </div>
        </div>
        ${needsSlot ? `<div class="field slot-field">
          <label>预约时段</label>
          <div class="slot-inputs">
            <input type="date" class="slot-date" min="${esc(minDate)}" value="${esc(row.date || minDate)}"${row.locked || !enabled ? " disabled" : ""}>
            <select class="slot-time"${row.locked || !enabled ? " disabled" : ""}>
              <option value="">选择时段</option>${slots}
            </select>
          </div>
          ${row.locked ? '<div class="hint slot-lock">已挂号，时段不可修改</div>' : ""}
        </div>` : ""}
        <button type="button" class="row-remove" title="删除该项"${enabled ? "" : " disabled"}>×</button>
      </div>
    </div>`;
  }).join("");

  [...box.querySelectorAll(".order-row")].forEach((el, i) => bindRow(el, orderRows[i], enabled));
  updateOrderButtons();
}

function bindRow(el, row, enabled) {
  const deptCombo = el.querySelector('.combo[data-field="dept"]');
  const examCombo = el.querySelector('.combo[data-field="exam"]');
  setupCombo(deptCombo, {
    options: comboOptionsFor(row, "dept"),
    selectedLabel: row.dept || "",
    placeholder: "点击选择或输入科室",
    disabled: !enabled,
    onSelect: (value) => {
      if (row.dept === value) return;
      row.dept = value;
      row.code = "";
      row.slot = "";
      row.date = defaultSlotDate();
      row.locked = false;
      renderOrderRows();
      renderExamChecks();
      const next = document.querySelector(`.order-row[data-key="${row.key}"] .combo[data-field="exam"] .combo-input`);
      if (next) {
        suppressComboOpen = true;
        next.focus();
        suppressComboOpen = false;
      }
    },
  });
  setupCombo(examCombo, {
    options: comboOptionsFor(row, "exam"),
    selectedLabel: row.code ? (BY_CODE[row.code]?.name || row.code) : "",
    placeholder: row.dept ? "点击选择或输入项目" : "请先选择执行科室",
    disabled: !enabled || !row.dept,
    onSelect: (value) => {
      row.code = value;
      if (examGroup(value) === "imaging") {
        if (!row.date) row.date = defaultSlotDate();
      } else {
        row.slot = "";
      }
      renderOrderRows();
      renderExamChecks();
      if (examGroup(value) === "imaging") {
        const sel = document.querySelector(`.order-row[data-key="${row.key}"] .slot-time`);
        sel?.focus();
      }
    },
  });
  const dateInput = el.querySelector(".slot-date");
  const timeSel = el.querySelector(".slot-time");
  if (dateInput) dateInput.onchange = () => { row.date = dateInput.value; renderOrderRows(); };
  if (timeSel) timeSel.onchange = () => { row.slot = timeSel.value; renderOrderRows(); };
  const rm = el.querySelector(".row-remove");
  if (rm) rm.onclick = () => {
    if (!enabled) return;
    orderRows = orderRows.filter((r) => r.key !== row.key);
    if (!orderRows.length) orderRows.push(newRow());
    renderOrderRows();
    renderExamChecks();
  };
}

function neededConditionsFor(codes) {
  const codeSet = new Set(codes);
  const needed = new Set((CATALOG.required_conditions || [])
    .filter((rule) => codeSet.has(rule.exam_id))
    .map((rule) => rule.condition_id));
  if (codes.some((code) => BY_CODE[code]?.requires_fasting)) needed.add("S01");
  return needed;
}

function renderExamChecks() {
  const panel = $("examChecks");
  const { codes } = orderSelection();
  const codeSet = new Set(codes);
  const needed = neededConditionsFor(codes);
  const records = (CATALOG.prerequisite_checks || []).filter((rule) => codeSet.has(rule.after_exam_id));
  panel.hidden = !currentPatient || (!needed.size && !records.length);
  if (panel.hidden) {
    panel.replaceChildren();
    return;
  }
  const fastingHint = needed.has("S01")
    ? '<p class="hint exam-checks-note">空腹项目需医患双重确认：请先在此记录空腹条件，患者还需在患者端本人确认后才能取号。</p>'
    : "";
  panel.innerHTML = fastingHint + (CATALOG.conditions || []).filter((condition) => needed.has(condition.condition_id))
    .map((condition) => `<label class="field"><span>${esc(condition.name)}</span>
      <select data-condition="${esc(condition.condition_id)}" title="${esc(condition.assessment)}">
        <option value="">待确认</option><option value="true">已满足</option><option value="false">未满足</option>
      </select></label>`).join("") + records.map((rule) => `<label class="hint">
      <input type="checkbox" data-rule="${esc(rule.rule_id)}"> 已确认${esc(rule.before_node)}（${esc(rule.timing)}）
    </label>`).join("");
  panel.querySelectorAll("[data-condition]").forEach((select) => {
    const code = select.dataset.condition;
    select.value = code in preparation ? String(preparation[code]) : "";
    select.onchange = () => {
      if (select.value) preparation[code] = select.value === "true";
      else delete preparation[code];
    };
  });
  panel.querySelectorAll("[data-rule]").forEach((checkbox) => {
    const code = checkbox.dataset.rule;
    checkbox.checked = confirmedChecks.has(code);
    checkbox.onchange = () => {
      if (checkbox.checked) confirmedChecks.add(code);
      else confirmedChecks.delete(code);
    };
  });
}

function addOrderRow() {
  if (!currentPatient || issuingOrder) return;
  const last = orderRows[orderRows.length - 1];
  if (last && !last.dept && !last.code) {
    document.querySelector(`.order-row[data-key="${last.key}"] .combo[data-field="dept"] .combo-input`)?.focus();
    return;
  }
  const row = newRow();
  orderRows.push(row);
  renderOrderRows();
  const input = document.querySelector(`.order-row[data-key="${row.key}"] .combo[data-field="dept"] .combo-input`);
  input?.focus();
}

async function issueOrder() {
  if (issuingOrder || !currentPatient || !doctorDept) return;
  const p = patients.find((x) => x.patient_id === currentPatient);
  if (!p) return;
  const { codes, problems } = orderSelection();
  if (problems.length) { toast(problems[0]); return; }
  if (!codes.length) { toast("请至少添加一项检查"); return; }

  const appointments = {};
  for (const row of orderRows) {
    if (!row.code || examGroup(row.code) !== "imaging") continue;
    if (!row.date || !row.slot) { toast(`请为「${BY_CODE[row.code].name}」选择预约时段`); return; }
    appointments[row.code] = `${row.date}T${row.slot}`;
  }
  const codeSet = new Set(codes);
  const neededConditions = neededConditionsFor(codes);
  const states = {};
  for (const [condition, value] of Object.entries(preparation)) {
    if (neededConditions.has(condition) && typeof value === "boolean") states[condition] = value;
  }
  const confirmed = [...confirmedChecks].filter((ruleId) =>
    (CATALOG.prerequisite_checks || []).some((rule) => rule.rule_id === ruleId && codeSet.has(rule.after_exam_id)));
  const body = {
    patient_id: currentPatient,
    items: codes,
    department: doctorDept.code,
    doctor: doctorDept.doctor || doctorDept.name + "医生",
    states,
    confirmed,
  };
  if (Object.keys(appointments).length) body.appointments = appointments;

  issuingOrder = true;
  renderOrderRows();
  $("issueOrder").disabled = true;
  try {
    await postJSON("/api/prescription", body);
    toast(`已为 ${p.name} 开单，患者端已同步`);
    patientTab = "issued";
    await loadDeptPatients();
  } catch (e) {
    toast("开单失败：" + e.message);
  } finally {
    issuingOrder = false;
    if (route.view === "doctor" && route.dept) {
      renderOrderRows();
      renderExamChecks();
    }
  }
}

async function resetDemo() {
  try {
    await postJSON("/api/prescription/reset");
    currentPatient = null;
    orderRows = [];
    patients = [];
    preparation = {};
    confirmedChecks = new Set();
    myId = "";
    myPatient = null;
    rx = null;
    planSig = "";
    localStorage.removeItem(LS_KEY);
    await loadDepartments();
    if (route.dept) await loadDeptPatients();
    else renderDoctorDepts();
    toast("演示已重置");
  } catch (e) {
    toast("重置失败：" + e.message);
  }
}

/* ==================== 结果渲染 ==================== */

function segmentsOf(d) {
  const segs = [];
  let cursor = 0;
  d.steps.forEach((s, i) => {
    const travel = s.travel_minutes || 0;
    if (travel > 0.01) segs.push({ type: "travel", m: travel, label: "移动" });
    const idle = s.arrive_at - cursor - travel;
    if (idle > 0.01) segs.push({ type: "idle", m: idle, label: "等待结果" });
    if (s.wait_minutes > 0.01) segs.push({ type: "wait", m: s.wait_minutes, label: "排队" });
    segs.push({ type: "svc", m: s.service_minutes, label: s.name, dept: s.department, idx: i + 1 });
    cursor = s.finish_at;
  });
  return segs;
}

function imagingQueueText(booking) {
  const { modality, slot_start, slot_end } = booking;
  const end = slot_start.slice(0, 10) === slot_end.slice(0, 10) ? slot_end.slice(11) : slot_end.replace("T", " ");
  return `${modality}预约队列 · ${slot_start.replace("T", " ")}–${end}`;
}

function renderResult(d) {
  const box = $("result");
  const algorithm = esc(d.algorithm || CATALOG.recommendation_algorithm || "CP-SAT");
  const steps = d.steps || [];
  const deferred = d.deferred || [];
  const conflicts = d.conflicts || [];
  const routeStatus = d.route_status || d.status;
  const imaging = d.imaging || [];
  const imagingHtml = imaging.length ? `<div class="imaging-list">
    <h3>预约检查（${imaging.length} 项）</h3>
    ${imaging.map((item) => {
      const status = item.appointment_queue ? imagingQueueText(item.appointment_queue)
        : item.ticket != null ? "已挂号，请联系科室确认预约"
          : item.reasons.length ? "暂缓挂号" : "请联系医生确认预约时间";
      return `<div class="imaging-item">
        <div><b>${esc(item.name)}</b><span class="dept">${esc(item.department)}</span>${item.ticket != null ? `<span class="tk-tag">${esc(item.ticket)} 号</span>` : ""}</div>
        <div class="tk-meta">${esc(status)}</div>
        ${item.reasons.map((reason) => `<div class="tk-meta tk-lock">${esc(reason)}</div>`).join("")}
      </div>`;
    }).join("")}
  </div>` : "";

  if (!steps.length && !deferred.length) {
    if (imaging.length && !conflicts.length) {
      box.innerHTML = `<div class="panel-head route-head"><h2>推荐路线</h2><span class="hint">本单仅含预约检查，按预约时段到对应科室取号</span></div>${imagingHtml}`;
      box.classList.add("show");
      return;
    }
    const msg = conflicts.map((c) => "<li>" + esc(c) + "</li>").join("");
    box.innerHTML = `<div class="alert"><b>请核对检查单</b><ul>${msg}</ul></div>`;
    box.classList.add("show");
    return;
  }

  const segs = segmentsOf(d);
  const total = Math.max(0.1, d.total_minutes);
  const travelTotal = steps.reduce((a, s) => a + (s.travel_minutes || 0), 0);
  const serviceTotal = steps.reduce((a, s) => a + s.service_minutes, 0);

  const segHtml = segs.map((s) => {
    const pct = (s.m / total) * 100;
    let style = "flex:0 0 " + pct + "%";
    if (s.type === "svc") {
      style += ";background:" + (DEPT_COLOR[s.dept] || "#8899AA");
    }
    let label = "";
    if (s.type === "svc") {
      if (s.idx) label = pct >= 9 ? s.idx + "." + s.label : String(s.idx);
    } else {
      label = pct >= 7 ? s.label : "";
    }
    return '<div class="seg ' + s.type + '" style="' + style + '" title="' +
      esc(s.label) + " " + Math.round(s.m) + ' 分钟">' +
      (label ? "<span>" + esc(label) + "</span>" : "") + "</div>";
  }).join("");

  const legend = [...new Set(steps.map((s) => s.department))].map((dept) =>
    '<span><i style="background:' + (DEPT_COLOR[dept] || "#8899AA") + '"></i>' +
    esc(dept) + "</span>").join("");

  const fixed = d.fixed_prefix || [];
  const fixedNumbers = new Map(fixed.map((code, i) => [code, i + 1]));
  const split = Math.min(d.ticket_block_size || 0, steps.length);
  const routeOrder = routeStatus === "OPTIMAL" ? "组内按最优顺序排列" : "组内按当前可行顺序排列";

  const stepRow = (s, i) => {
    const bits = [];
    if (s.travel_minutes > 0.01) bits.push("移动 " + Math.round(s.travel_minutes) + " 分");
    if (s.wait_minutes > 0.5) bits.push("排队 " + Math.round(s.wait_minutes) + " 分");
    else bits.push("到点即做");
    bits.push(`出发后第 ${Math.round(s.start_at)}–${Math.round(s.finish_at)} 分钟检查`);

    let badge = "";
    if (s.missed) {
      badge = '<span class="est-tag warn">号已过 · 现场重取</span>';
    } else if (s.ticket) {
      badge = '<span class="tk-tag">' + s.ticket + " 号</span>";
    } else if (s.needs_ticket) {
      badge = '<span class="est-tag">待取号</span>';
    }
    const srcTag = (s.wait_source === "ticket" || s.needs_ticket || s.missed)
      ? "" : '<span class="est-tag">预估</span>';

    const fixedOrder = fixedNumbers.get(s.code);
    const fixedLabel = fixedOrder ? '<span class="fixed-label">自选顺序 ' + fixedOrder + "</span>" : "";
    return `<li class="step" data-code="${esc(s.code)}"${fixedOrder ? ' data-fixed-order="' + fixedOrder + '"' : ""}>
      <div class="idx">${i + 1}</div>
      <div class="body">
        <div class="l1"><b>${esc(s.name)}</b><span class="dept">${esc(s.department)}</span>${badge}${srcTag}${fixedLabel}</div>
        <div class="l2">${Math.round(s.arrive_at) === 0 ? "出发即到" : `出发后 ${Math.round(s.arrive_at)} 分钟到达`} · ${bits.join(" · ")}</div>
        ${s.reason ? '<div class="reason">' + esc(s.reason) + "</div>" : ""}
      </div>
    </li>`;
  };

  let stepsHtml = "";
  const blockSteps = steps.slice(0, split);
  const blockTicketed = blockSteps.filter((s) => s.ticket).length;
  const blockExtra = split - blockTicketed;
  steps.forEach((s, i) => {
    if (fixed.length && i === 0 && fixedNumbers.has(s.code)) {
      stepsHtml += '<li class="step-group"><b>您固定的检查顺序</b>按您的选择依次进行</li>';
    }
    if (fixed.length && !fixedNumbers.has(s.code) && (!i || fixedNumbers.has(steps[i - 1].code))) {
      stepsHtml += '<li class="step-group rest"><b>其余检查</b>按 CP-SAT 重新规划的顺序进行</li>';
    }
    if (!fixed.length && split > 0 && i === 0) {
      const extra = blockExtra ? `另有 ${blockExtra} 项前置一起做 · ` : "";
      stepsHtml += `<li class="step-group"><b>已取号 ${blockTicketed} 项</b>${extra}${routeOrder}</li>`;
    }
    if (!fixed.length && split > 0 && i === split) {
      const restCount = steps.length - split;
      const restSteps = steps.slice(split);
      const restTicketed = restSteps.filter((s) => s.ticket).length;
      const restMissed = restSteps.filter((s) => s.ticket && s.missed).length;
      const label = restTicketed ? `其余 ${restCount} 项` : `待取号 ${restCount} 项`;
      const hint = restTicketed
        ? (restMissed
            ? `其中 ${restTicketed} 项的号排不到最前，${restMissed} 项需现场重取`
            : `其中 ${restTicketed} 项的号排不到最前，已按号安排在后面`)
        : "随后按推荐顺序进行";
      stepsHtml += `<li class="step-group rest"><b>${label}</b>${hint}</li>`;
    }
    stepsHtml += stepRow(s, i);
  });

  if (deferred.length) {
    stepsHtml += `<li id="routeDeferred" class="step-group deferred-group"><b>待安排 ${deferred.length} 项</b>参考顺序</li>`;
    deferred.forEach((s, i) => {
      const number = s.ticket;
      const ticket = number ? `<span class="tk-tag">${esc(number)} 号</span>` : "";
      const fixedOrder = fixedNumbers.get(s.code);
      const fixedLabel = fixedOrder ? '<span class="fixed-label">自选顺序 ' + fixedOrder + "</span>" : "";
      const reasons = (s.reasons || []).map((reason) => `<div class="reason">${esc(reason)}</div>`).join("");
      stepsHtml += `<li class="step deferred" data-code="${esc(s.code)}">
        <div class="idx">${steps.length + i + 1}</div>
        <div class="body">
          <div class="l1"><b>${esc(s.name)}</b><span class="dept">${esc(s.department)}</span>${ticket}${fixedLabel}</div>
          ${reasons}
        </div>
      </li>`;
    });
  }

  const reminders = d.reminders || [];
  const remindHtml = reminders.length
    ? '<div class="remind"><h3>取号提醒</h3><ul>' +
      reminders.map((r) => "<li>" + esc(r.reason) + "</li>").join("") + "</ul></div>"
    : "";

  const notes = (d.notes || []).length
    ? '<ul class="notes">' + d.notes.map((n) => "<li>" + esc(n) + "</li>").join("") + "</ul>"
    : "";

  const ticketCount = steps.filter((s) => s.ticket).length;
  const blockWarn = (!fixed.length && split === 0 && ticketCount > 0)
    ? '<div class="alert" style="margin-bottom:14px"><b>部分已取号项目需要稍后检查</b>' +
      "路线已按现有号码和前置检查顺序调整，详情见各项目说明。</div>"
    : "";
  const routeText = routeStatus === "OPTIMAL"
    ? "已为当前可安排项目求得最优顺序"
    : routeStatus === "FEASIBLE" ? "已找到可行顺序，尚未验证最优" : "供取号时参考";
  const summary = deferred.length
    ? `<div class="alert route-summary">
        <b>共 ${steps.length + deferred.length} 项，${steps.length ? `当前可安排 ${steps.length} 项` : "当前仅提供参考顺序"}</b>
        <a href="#routeDeferred">查看 ${deferred.length} 项待安排检查及原因 ↓</a>
        ${conflicts[0] ? `<div>${esc(conflicts[0])}</div>` : ""}
      </div>`
    : "";

  box.innerHTML = `
    <div class="panel-head route-head">
      <h2>推荐路线</h2><span class="reorder-tag">${algorithm} 推荐算法</span>${fixed.length
        ? `<span class="reorder-tag">已固定 ${fixed.length} 项自选顺序</span>`
        : split > 0 ? `<span class="reorder-tag">已取号 ${blockTicketed} 项排在最前</span>` : ""}
      <span class="spacer"></span>
      <span class="hint">${routeText}</span>
    </div>
    ${summary}
    ${remindHtml}
    ${blockWarn}
    ${steps.length ? `
    <div class="stat">
      <div class="big">${Math.round(d.total_minutes)}<small>分钟</small></div>
      <div class="substat">
        ${deferred.length ? `可安排的 ${steps.length} 项预计用时，其中` : "预计用时，其中"}排队 <b>${Math.round(d.total_wait)}</b> 分钟 ·
        移动 <b>${Math.round(travelTotal)}</b> 分钟 ·
        检查 <b>${Math.round(serviceTotal)}</b> 分钟
      </div>
    </div>

    <div class="timeline">
      <div class="tl-bar">${segHtml}</div>
      <div class="tl-legend">${legend}</div>
    </div>` : ""}

    <ul class="steps">${stepsHtml}</ul>
    ${imagingHtml}
    ${notes}
  `;

  box.classList.add("show");
}

/* ==================== 事件绑定 ==================== */

$("regSubmit").onclick = submitRegister;
$("regName").addEventListener("keydown", (e) => { if (e.key === "Enter") submitRegister(); });
$("regChief").addEventListener("keydown", (e) => { if (e.key === "Enter") submitRegister(); });

$("regAgain").onclick = () => {
  myId = "";
  myPatient = null;
  rx = null;
  localStorage.removeItem(LS_KEY);
  regDept = "";
  showReg();
  toast("已退出当前就诊，可重新挂号");
};

$("resetRx").onclick = resetDemo;

$("goTickets").onclick = () => navigate("/patient/tickets");
$("imagingQueueDate").onchange = refreshImagingQueues;
$("tkSubmit").onclick = submitTickets;
$("tkPin").onclick = reviewTicketOrder;

$("orderCancel").onclick = () => $("orderModal").close();
$("orderConfirm").onclick = async () => {
  if (!$("orderModal").open) return;
  $("orderModal").close();
  await doTakeTickets("custom");
};
$("orderModal").addEventListener("click", (event) => {
  const dialog = $("orderModal");
  if (event.target !== dialog || !dialog.open) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
});

$("addOrderRow").onclick = addOrderRow;
$("issueOrder").onclick = issueOrder;
document.querySelectorAll(".ptab").forEach((btn) => {
  btn.onclick = () => {
    patientTab = btn.dataset.tab;
    renderPatientTabs();
    renderPatientList();
  };
});

$("live").onclick = () => {
  live = !live;
  $("live").classList.toggle("paused", !live);
  $("liveText").textContent = live ? "实时" : "已暂停";
  if (live) poll();
};

boot();
