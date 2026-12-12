"use strict";

const browser = globalThis.browser ?? chrome;
const hostName = "com.gemini_tailscale.mcp";
const successMessages = {
  status: "状态已刷新。",
  start: "文件服务已启动。",
  stop: "文件服务已停止。",
  copy_url: "连接地址已复制。",
  funnel_on: "Funnel 已开启。",
  funnel_off: "Funnel 已关闭。",
};
const actions = Object.keys(successMessages);
const byId = (id) => document.getElementById(id);
const rootInput = byId("root");
const writeInput = byId("write");
const connectorInput = byId("connector");
const autoInput = byId("auto");
const saveButton = byId("save-consent");
const statusButton = byId("status");
const copyButton = byId("copy_url");
const copyLabel = byId("copy-url-label");
const hostMessage = byId("host-message");
const consentMessage = byId("consent-message");
const runningCard = byId("running-card");
const funnelCard = byId("funnel-card");
const activeRootEl = byId("active-root");
const activeWriteEl = byId("active-write");
const consentBadge = byId("consent-badge");
let busy = false;
let serviceState = {};
let copyResetTimer;

function setMessage(element, text, tone = "info") {
  element.textContent = text;
  if (text) element.dataset.tone = tone;
  else delete element.dataset.tone;
}

function setConsentBadge(enabled) {
  consentBadge.textContent = enabled ? "已启用" : "已关闭";
  consentBadge.dataset.consent = enabled ? "on" : "off";
}

function flashCopied() {
  clearTimeout(copyResetTimer);
  copyButton.classList.add("is-copied");
  copyLabel.textContent = "已复制到剪贴板";
  copyResetTimer = setTimeout(() => {
    copyButton.classList.remove("is-copied");
    copyLabel.textContent = "复制连接地址";
  }, 1800);
}

async function requestHost(action, options = {}) {
  let reply;
  try {
    reply = await browser.runtime.sendNativeMessage(hostName, { action, ...options });
  } catch (error) {
    throw new Error(`无法连接本机宿主。请检查扩展 ID 和宿主注册。\n${error.message}`);
  }
  if (reply?.ok !== true) throw new Error(reply?.message || "本机宿主返回错误或无效响应。");
  return reply;
}

function showState(state) {
  serviceState = state;

  const runningText = state.running === true ? "运行中" : state.running === false ? "已停止" : "未知";
  byId("running").textContent = runningText;
  runningCard.dataset.state = state.running === true ? "running" : state.running === false ? "stopped" : "unknown";

  const rootText = state.root || (state.running === false ? "—" : "未知");
  activeRootEl.textContent = rootText;
  activeRootEl.title = state.root || "";

  const writeText = state.write === true ? "可写" : state.write === false ? "只读" : "未知";
  activeWriteEl.textContent = writeText;
  activeWriteEl.dataset.write = state.write === true ? "true" : state.write === false ? "false" : "unknown";

  const funnelText = state.funnel === true ? "已开启" : state.funnel === false ? "已关闭" : "未知";
  byId("funnel").textContent = funnelText;
  funnelCard.dataset.state = state.funnel === true ? "on" : state.funnel === false ? "off" : "unknown";
}

function updateControls() {
  for (const action of actions) byId(action).disabled = busy;
  byId("start").disabled ||= serviceState.running === true;
  byId("stop").disabled ||= serviceState.running === false;
  byId("copy_url").disabled ||= serviceState.running === false;
  byId("funnel_on").disabled ||= serviceState.running === false || serviceState.funnel === true;
  byId("funnel_off").disabled ||= serviceState.funnel === false;
  rootInput.disabled = busy;
  writeInput.disabled = busy;
}

async function runAction(action, options, initialize = false) {
  if (busy) return;
  busy = true;
  if (action === "status") statusButton.classList.add("is-spinning");
  updateControls();
  setMessage(hostMessage, "处理中…", "info");
  const messages = [];
  let hasError = false;
  try {
    const reply = await requestHost(action, options);
    if (action === "status") {
      showState(reply);
      if (initialize) {
        if (reply.root) rootInput.value = reply.root;
        writeInput.checked = reply.write === true;
      }
    }
    if (action === "copy_url") flashCopied();
    messages.push(action === "status" && reply.message ? reply.message : successMessages[action]);
  } catch (error) {
    hasError = true;
    if (action === "status") showState({});
    messages.push(error.message);
  }
  if (action !== "status" && action !== "copy_url") {
    try {
      showState(await requestHost("status"));
    } catch (error) {
      hasError = true;
      showState({});
      messages.push(`状态刷新失败。${error.message}`);
    }
  }
  setMessage(hostMessage, messages.join("\n"), hasError ? "error" : "success");
  busy = false;
  statusButton.classList.remove("is-spinning");
  updateControls();
}

byId("service-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const root = rootInput.value.trim();
  if (root) runAction("start", { root, write: writeInput.checked });
  else {
    setMessage(hostMessage, "请输入共享目录。", "error");
    rootInput.focus();
  }
});

for (const action of actions.filter((item) => item !== "start")) {
  byId(action).addEventListener("click", () => runAction(action));
}

byId("consent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (saveButton.disabled) return;
  const connector = connectorInput.value.trim();
  if (autoInput.checked && !connector) {
    setMessage(consentMessage, "启用前请输入连接的确切名称。", "error");
    connectorInput.focus();
    return;
  }
  saveButton.disabled = true;
  connectorInput.disabled = true;
  autoInput.disabled = true;
  try {
    await browser.storage.local.set({ webConsent: { enabled: autoInput.checked, connector } });
    connectorInput.value = connector;
    setConsentBadge(autoInput.checked);
    setMessage(
      consentMessage,
      autoInput.checked ? "网页自动确认已启用。" : "网页自动确认已关闭。",
      "success",
    );
  } catch (error) {
    setMessage(consentMessage, `设置保存失败。${error.message}`, "error");
  } finally {
    saveButton.disabled = false;
    connectorInput.disabled = false;
    autoInput.disabled = false;
  }
});

async function loadConsent() {
  connectorInput.disabled = true;
  autoInput.disabled = true;
  try {
    const { webConsent } = await browser.storage.local.get("webConsent");
    const connector = typeof webConsent?.connector === "string" ? webConsent.connector.trim() : "";
    const enabled = Boolean(connector && webConsent?.enabled === true);
    connectorInput.value = connector;
    autoInput.checked = enabled;
    setConsentBadge(enabled);
    saveButton.disabled = false;
    connectorInput.disabled = false;
    autoInput.disabled = false;
  } catch (error) {
    setMessage(consentMessage, `设置读取失败。${error.message}`, "error");
  }
}

const approvalList = byId("approval-list");
const approvalRefresh = byId("approval-refresh");
const approvalState = byId("approval-state");
const approvalResult = byId("approval-result");
const approvalRows = new Map();
const approvalKinds = new Map([
  ["run_command", "运行命令"],
  ["trash_file", "移入回收站"],
  ["restore_file", "还原文件"],
]);
let approvalVersion = 0;
let deciding = false;
let listValid = false;

function approvalText(value) {
  // Keep argument boundaries and expose invisible direction and control characters.
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return text.replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, (char) => {
    if (char === "\n" && Array.isArray(value)) return char;
    return `\\u{${char.codePointAt(0).toString(16)}}`;
  });
}

function approvalElement(tag, className, text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function approvalProblem(request) {
  if (request.error) return approvalText(request.error);
  const hasText = (value) => typeof value === "string" && value.trim().length > 0;
  const hasArgs = (args) => Array.isArray(args) && args.length && args.every((arg) => typeof arg === "string");
  const { directory, kind } = request;
  if (!hasText(directory) || !/^(?:[A-Za-z]:[\\/]|\\\\|\/)/.test(directory)) return "缺少绝对目录。";
  if (!Number.isFinite(request.expires_in_seconds)) return "过期时间无效。";
  if (!approvalKinds.has(kind)) return "未知请求类型。";
  if (kind === "run_command" && (!hasArgs(request.launch_argv) || !hasArgs(request.requested_argv))) {
    return "命令参数不完整。";
  }
  if (kind === "trash_file" && !hasText(request.path)) return "缺少文件路径。";
  if (kind === "restore_file" && (!hasText(request.trash_id) || !hasText(request.destination))) {
    return "还原信息不完整。";
  }
  return "";
}

function createApprovalRow(request, signature) {
  const item = approvalElement("article", "approval-item");
  const header = approvalElement("div", "card-header");
  const expiry = approvalElement("span", "badge");
  header.append(approvalElement("strong", "", approvalKinds.get(request.kind) || "未知请求"), expiry);
  const details = approvalElement("dl", "");
  const fields = [
    ["请求 ID", request.request_id],
    [request.kind === "run_command" ? "工作目录" : "共享根目录", request.directory],
    ["请求参数（requested_argv）", request.requested_argv],
    ["实际启动参数（launch_argv）", request.launch_argv],
    ["文件路径", request.path],
    ["回收站 ID", request.trash_id],
    ["还原目标", request.destination],
  ];
  for (const [label, value] of fields) {
    if (value == null) continue;
    details.append(approvalElement("dt", "", label), approvalElement("dd", "mono", approvalText(value)));
  }
  const buttons = approvalElement("div", "actions");
  const accept = approvalElement("button", "btn btn-primary", "批准一次");
  const reject = approvalElement("button", "btn btn-danger", "拒绝");
  accept.type = reject.type = "button";
  buttons.append(accept, reject);
  const problem = approvalProblem(request);
  const warning = approvalElement("p", "message");
  setMessage(warning, problem, "error");
  item.append(header, details, buttons, warning);
  const row = { id: request.request_id, signature, item, expiry, accept, reject, problem };
  accept.addEventListener("click", (event) => {
    if (event.detail <= 1) decideApproval(row, "approval_accept");
  });
  reject.addEventListener("click", (event) => {
    if (event.detail <= 1) decideApproval(row, "approval_reject");
  });
  return row;
}

function updateApprovals() {
  const now = Date.now();
  for (const row of approvalRows.values()) {
    const seconds = Math.ceil((row.deadline - now) / 1000);
    const label = row.inactive || (seconds > 0 ? `剩余 ${seconds} 秒` : "已过期");
    if (row.expiry.textContent !== label) row.expiry.textContent = label;
    row.reject.disabled = Boolean(deciding || !listValid || row.inactive || !(seconds > 0));
    row.accept.disabled = row.reject.disabled || Boolean(row.problem);
  }
}

function reconcileApprovals(requests, started) {
  const ids = new Set();
  for (const request of requests) {
    const id = request?.request_id;
    if (typeof id !== "string" || !id.trim() || ids.has(id)) throw new Error("请求 ID 无效或重复。");
    ids.add(id);
  }
  // Append new IDs and keep existing buttons in place while the user interacts.
  const interacting = approvalList.matches(":hover, :focus-within");
  for (const [id, row] of approvalRows) {
    if (ids.has(id)) continue;
    if (interacting) row.inactive = "已失效";
    else {
      row.item.remove();
      approvalRows.delete(id);
    }
  }
  for (const request of requests) {
    const { request_id: id, expires_in_seconds: seconds, ...details } = request;
    const fields = Object.keys(details).sort().map((key) => [key, details[key]]);
    const signature = JSON.stringify([Number.isFinite(seconds), fields]);
    let row = approvalRows.get(id);
    if (row && (row.signature !== signature || (row.inactive && !row.completed))) {
      if (interacting) {
        row.inactive = "内容已变更，请刷新";
        continue;
      }
      row.item.remove();
      row = null;
    }
    if (!row) {
      row = createApprovalRow(request, signature);
      approvalRows.set(id, row);
      approvalList.append(row.item);
    }
    row.deadline = Number.isFinite(seconds) ? started + seconds * 1000 : 0;
  }
  byId("approval-count").textContent = requests.length;
  setMessage(approvalState, requests.length ? "" : "暂无待审批请求。");
}

async function refreshApprovals() {
  if (deciding || approvalRefresh.disabled) return;
  approvalRefresh.disabled = true;
  const version = ++approvalVersion;
  const started = Date.now();
  try {
    const { requests } = await requestHost("approval_list");
    if (version !== approvalVersion) return;
    if (!Array.isArray(requests)) throw new Error("审批列表格式无效。");
    reconcileApprovals(requests, started);
    listValid = true;
  } catch (error) {
    if (version !== approvalVersion) return;
    listValid = false;
    byId("approval-count").textContent = "—";
    setMessage(approvalState, `审批列表刷新失败。${error.message}`, "error");
  } finally {
    if (version === approvalVersion) {
      approvalRefresh.disabled = false;
      updateApprovals();
    }
  }
}

async function decideApproval(row, action) {
  updateApprovals();
  const button = action === "approval_reject" ? row.reject : row.accept;
  if (approvalRows.get(row.id) !== row || button.disabled) return;
  ++approvalVersion; // Ignore any list response started before this decision.
  deciding = true;
  approvalRefresh.disabled = true;
  updateApprovals();
  setMessage(approvalResult, "正在提交审批…");
  try {
    const result = await requestHost(action, { request_id: row.id });
    if (!result.status) throw new Error("本机宿主未返回审批状态。");
    row.completed = true;
    row.inactive = "已处理";
    const failed = result.status === "failed" || Boolean(result.exit_code);
    const message = result.status === "rejected" ? "已拒绝请求。" : failed
      ? approvalText(result.error || `命令退出码为 ${result.exit_code}`)
      : result.trash_id ? `已移入回收站，恢复编号为 ${approvalText(result.trash_id)}`
      : result.path ? `已恢复到 ${approvalText(result.path)}` : "命令已完成。";
    setMessage(approvalResult, message, failed ? "error" : "success");
  } catch (error) {
    setMessage(approvalResult, `审批提交失败。${error.message}`, "error");
  } finally {
    deciding = false;
    listValid = false;
    approvalRefresh.disabled = false;
    refreshApprovals();
  }
}

approvalRefresh.addEventListener("click", refreshApprovals);
refreshApprovals();
setInterval(refreshApprovals, 3000);
setInterval(updateApprovals, 1000);
loadConsent();
runAction("status", undefined, true);
