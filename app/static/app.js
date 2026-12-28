let videoJobPollTimer = null;
let videoJobPollInFlight = false;
let storageCleanupPreview = null;
const EXPECTED_API_CONTRACT_VERSION = 19;

const state = {
  config: null,
  projects: [],
  projectFilter: "",
  sidebarVisibleCount: 10,
  series: [],
  brandKits: [],
  novels: [],
  activeNovel: null,
  activeSeriesAssets: [],
  activeNovelId: null,
  renderOrderProjectId: null,
  renderOrderDraft: [],
  brandVideoGate: null,
  brandVideoProfileId: "",
  brandVideoProviders: [],
  selectedSeriesId: null,
  project: null,
  viewStage: null,
  selectedModel: null,
  modelDeletePending: null,
  chatMessages: [],
  chatHasMore: false,
  chatHistoryCursor: null,
  chatLoadingOlder: false,
  chatSending: false,
  pendingUploads: [],
  renameProjectId: null,
  recordQuery: null,
  viewMode: "new",
  reviewHydrating: false,
  canvasProjectId: null,
  canvasDraft: [],
  canvasUpdatedAt: null,
  canvasSavedSnapshot: "[]",
  canvasRevision: 0,
  canvasSavedRevision: 0,
  canvasSaveTimer: null,
  canvasSaveInFlight: false,
  canvasSaveQueued: false,
  canvasSaveError: "",
  canvasConflictProject: null,
  canvasReturnMode: "workflow",
  canvasReturnStage: null,
  returnToProductionCanvasProjectId: null,
};

const workspace = document.querySelector("#workspace");
let narrationVoiceMeta = null;
let bgmTrackList = null;
let sfxTrackList = null;
const NARRATION_VOICE_FALLBACKS = [["Tingting", "Tingting · 普通话"], ["Meijia", "Meijia · 台湾国语"], ["Sinji", "Sinji · 粤语"]];
const notice = document.querySelector("#notice");
const projectList = document.querySelector("#project-list");
const noticeText = document.querySelector("#notice-text");
const noticeClose = document.querySelector("#notice-close");
const sideFilter = document.querySelector("#side-filter");
const projectFilterInput = document.querySelector("#project-filter");
const modelSelect = document.querySelector("#model-select");
const modelsDialog = document.querySelector("#models-dialog");
const usageView = document.querySelector("#usage-view");
const confirmDialog = document.querySelector("#confirm-dialog");
const renameDialog = document.querySelector("#rename-dialog");

function escapeHTML(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function safeMarkdownHref(value) {
  if (!/^(https?:\/\/|mailto:|\/(?!\/))/i.test(value)) return "";
  try {
    const url = new URL(value, window.location.origin);
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function renderInlineMarkdown(value) {
  const text = String(value ?? "");
  const tokenPattern = /(`[^`\n]+`|\[[^\]\n]+\]\([^\s)]+\)|\*\*[^*\n]+\*\*|__[^_\n]+__|~~[^~\n]+~~|\*[^*\n]+\*|_[^_\n]+_)/g;
  let html = "";
  let offset = 0;

  for (const match of text.matchAll(tokenPattern)) {
    html += escapeHTML(text.slice(offset, match.index));
    const token = match[0];
    if (token.startsWith("`")) {
      html += `<code>${escapeHTML(token.slice(1, -1))}</code>`;
    } else if (token.startsWith("[")) {
      const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      const href = link ? safeMarkdownHref(link[2]) : "";
      html += href
        ? `<a href="${escapeHTML(href)}" target="_blank" rel="noopener noreferrer">${renderInlineMarkdown(link[1])}</a>`
        : escapeHTML(token);
    } else if (token.startsWith("**") || token.startsWith("__")) {
      html += `<strong>${renderInlineMarkdown(token.slice(2, -2))}</strong>`;
    } else if (token.startsWith("~~")) {
      html += `<del>${renderInlineMarkdown(token.slice(2, -2))}</del>`;
    } else {
      html += `<em>${renderInlineMarkdown(token.slice(1, -1))}</em>`;
    }
    offset = match.index + token.length;
  }
  return html + escapeHTML(text.slice(offset));
}

function splitMarkdownTableRow(line) {
  let source = line.trim();
  if (source.startsWith("|")) source = source.slice(1);
  if (source.endsWith("|")) source = source.slice(0, -1);
  return source.split("|").map((cell) => cell.trim());
}

function isMarkdownTableDelimiter(line) {
  const cells = splitMarkdownTableRow(line);
  return cells.length > 1 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function renderMarkdown(value) {
  const lines = String(value ?? "").replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];
  let paragraph = [];
  let listItems = [];
  let listTag = "";
  let quoteLines = [];
  let codeLines = null;
  let codeLanguage = "";

  const flushParagraph = () => {
    if (paragraph.length) blocks.push(`<p>${renderInlineMarkdown(paragraph.join(" ").trim())}</p>`);
    paragraph = [];
  };
  const flushList = () => {
    if (listItems.length) blocks.push(`<${listTag}>${listItems.map((item) => `<li>${renderInlineMarkdown(item)}</li>`).join("")}</${listTag}>`);
    listItems = [];
    listTag = "";
  };
  const flushQuote = () => {
    if (quoteLines.length) blocks.push(`<blockquote>${renderMarkdown(quoteLines.join("\n"))}</blockquote>`);
    quoteLines = [];
  };
  const flushCode = () => {
    const languageClass = /^[a-zA-Z0-9_+-]{1,24}$/.test(codeLanguage) ? ` class="language-${escapeHTML(codeLanguage)}"` : "";
    blocks.push(`<pre><code${languageClass}>${escapeHTML(codeLines.join("\n"))}</code></pre>`);
    codeLines = null;
    codeLanguage = "";
  };

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    if (codeLines !== null) {
      if (/^\s*```\s*$/.test(line)) flushCode();
      else codeLines.push(line);
      continue;
    }

    const fence = /^\s*```([a-zA-Z0-9_+-]*)\s*$/.exec(line);
    if (fence) {
      flushParagraph();
      flushList();
      flushQuote();
      codeLines = [];
      codeLanguage = fence[1];
      continue;
    }
    if (index + 1 < lines.length && line.includes("|") && isMarkdownTableDelimiter(lines[index + 1])) {
      flushParagraph();
      flushList();
      flushQuote();
      const headers = splitMarkdownTableRow(line);
      const rows = [];
      index += 1;
      while (index + 1 < lines.length) {
        const nextLine = lines[index + 1];
        if (!nextLine.trim() || !nextLine.includes("|")) break;
        const cells = splitMarkdownTableRow(nextLine);
        if (cells.length < 2) break;
        index += 1;
        rows.push(Array.from({ length: headers.length }, (_, cellIndex) => (
          cellIndex === headers.length - 1
            ? cells.slice(cellIndex).join(" | ")
            : cells[cellIndex] || ""
        )));
      }
      const head = headers.map((cell) => `<th scope="col">${renderInlineMarkdown(cell)}</th>`).join("");
      const body = rows.map((row) => `<tr>${row.map((cell) => `<td>${renderInlineMarkdown(cell)}</td>`).join("")}</tr>`).join("");
      blocks.push(`<div class="chat-markdown-table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`);
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      flushQuote();
      continue;
    }

    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    if (heading) {
      flushParagraph();
      flushList();
      flushQuote();
      const level = Math.min(heading[1].length, 3);
      blocks.push(`<h${level}>${renderInlineMarkdown(heading[2].trim())}</h${level}>`);
      continue;
    }
    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      flushParagraph();
      flushList();
      flushQuote();
      blocks.push("<hr>");
      continue;
    }

    const quote = /^\s*>\s?(.*)$/.exec(line);
    if (quote) {
      flushParagraph();
      flushList();
      quoteLines.push(quote[1]);
      continue;
    }
    const listItem = /^\s*(?:([-+*])|(\d+)[.)])\s+(.*)$/.exec(line);
    if (listItem) {
      flushParagraph();
      flushQuote();
      const nextTag = listItem[2] ? "ol" : "ul";
      if (listTag && listTag !== nextTag) flushList();
      listTag = nextTag;
      listItems.push(listItem[3]);
      continue;
    }

    flushList();
    flushQuote();
    paragraph.push(line);
  }

  if (codeLines !== null) flushCode();
  flushParagraph();
  flushList();
  flushQuote();
  return blocks.join("");
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof payload.detail === "string" ? payload.detail : `请求失败（${response.status}）`;
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function showCompatibilityStatus(status) {
  const banner = document.querySelector("#compatibility-status");
  if (!banner) return;
  const required = ["series", "series_transfer", "brand_kits", "story_continuity_ledger", "episode_outlines", "longform_novels", "shot_asset_links", "local_video_assembly", "local_subtitles", "assembly_presets", "local_visual_assets", "quality_checks", "story_quality_review", "scheduled_backups", "video_jobs", "content_revisions", "production_delivery", "production_reviews", "review_revision_plans", "manual_storyboard_canvas", "external_video_native_media", "reviewed_shot_keyframes", "image_submission_uncertainty", "video_output_localization_uncertainty", "image_output_localization_warnings", "audio_transcription_uncertainty_protection", "kern_python_sandbox"];
  const missing = required.filter((feature) => !status?.features?.includes(feature));
  const messages = [];
  const clientVersion = document.querySelector('meta[name="client-bundle-version"]')?.content || "未知";
  const diagnostics = document.querySelector("#system-diagnostics-details");
  if (diagnostics) {
    const startedAt = status?.server_started_at ? new Date(status.server_started_at).toLocaleString() : "未知";
    const rows = [
      ["页面资源", `v${clientVersion} · API ${EXPECTED_API_CONTRACT_VERSION}`],
      ["服务版本", status ? `${status.app_version || "未知"} · API ${status.api_contract_version ?? "未知"}` : "无法连接"],
      ["服务实例", status?.server_instance_id || "未知"],
      ["启动时间", startedAt],
      ["Python", status?.python_version || "未知"],
      ["视频任务线程", status ? (status.video_job_worker_running ? "运行中" : "未运行") : "未知"],
      ["功能标记", status ? `${(status.features || []).length} 项` : "未知"],
    ];
    diagnostics.innerHTML = rows.map(([label, value]) => `<dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd>`).join("");
  }
  if (!status) messages.push("无法读取本地服务版本信息。");
  else if (status.api_contract_version !== EXPECTED_API_CONTRACT_VERSION || missing.length) {
    messages.push(`前后端接口版本不兼容（服务端 ${status.api_contract_version ?? "未知"}，页面需要 ${EXPECTED_API_CONTRACT_VERSION}）。`);
  }
  if (missing.length) messages.push(`缺少功能：${missing.join("、")}。`);
  if (status && status.video_job_worker_running === false) messages.push("视频任务后台工作线程未运行，排队任务可能无法推进。");
  if (!messages.length) {
    banner.hidden = true;
    banner.textContent = "";
    return;
  }
  banner.hidden = false;
  banner.innerHTML = `${escapeHTML(messages.join(" "))} 请先重启本地服务，再刷新此页面；如确认服务已更新，可 <button class="compatibility-refresh" id="reload-page" type="button">重新加载页面</button>。本地单用户模式不会因此开放公网访问。`;
  banner.querySelector("#reload-page")?.addEventListener("click", () => window.location.reload());
}

let noticeTimer = null;

function hideNotice() {
  if (noticeTimer) {
    clearTimeout(noticeTimer);
    noticeTimer = null;
  }
  notice.hidden = true;
  noticeText.textContent = "";
  notice.classList.remove("notice-error");
}

function showNotice(message, isError = false) {
  if (noticeTimer) {
    clearTimeout(noticeTimer);
    noticeTimer = null;
  }
  notice.hidden = !message;
  noticeText.textContent = message || "";
  notice.classList.toggle("notice-error", isError);
  // 成功提示自动收起，错误保留到用户关闭或下一次提示，避免看漏
  if (message && !isError) {
    noticeTimer = setTimeout(() => hideNotice(), 6000);
  }
}

function showChatStatus(message, isError = false) {
  const status = document.querySelector("#chat-status");
  if (!status) return;
  status.textContent = message || "";
  status.classList.toggle("is-error", isError);
}

function confirmInApp({ title, message, confirmLabel = "确认", cancelLabel = "取消" }) {
  if (!confirmDialog || confirmDialog.open) return Promise.resolve(false);
  const titleElement = document.querySelector("#confirm-title");
  const messageElement = document.querySelector("#confirm-message");
  const cancelButton = document.querySelector("#confirm-cancel");
  const acceptButton = document.querySelector("#confirm-accept");
  const trigger = document.activeElement;

  titleElement.textContent = title;
  messageElement.textContent = message;
  cancelButton.textContent = cancelLabel;
  acceptButton.textContent = confirmLabel;

  return new Promise((resolve) => {
    let accepted = false;
    const cleanup = () => {
      cancelButton.removeEventListener("click", cancel);
      acceptButton.removeEventListener("click", accept);
      confirmDialog.removeEventListener("close", close);
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
    const cancel = () => confirmDialog.close();
    const accept = () => {
      accepted = true;
      confirmDialog.close();
    };
    const close = () => {
      cleanup();
      resolve(accepted);
    };

    cancelButton.addEventListener("click", cancel);
    acceptButton.addEventListener("click", accept);
    confirmDialog.addEventListener("close", close, { once: true });
    confirmDialog.showModal();
    cancelButton.focus();
  });
}

function stageLabel(stageId) {
  return state.config.stages.find((stage) => stage.id === stageId)?.label || stageId;
}

const TRACK_LABELS = {
  marketing: "品牌营销视频",
  drama: "短剧 / 漫剧",
  talking_head: "AI 口播 · 真人出镜",
};

function trackLabel(track) {
  return TRACK_LABELS[track] || "品牌营销视频";
}

function modelName(modelId) {
  return state.config?.model_profiles?.find((item) => item.id === modelId)?.name || modelId;
}

function safeMediaUrl(value) {
  try {
    const parsed = new URL(value, window.location.origin);
    return ["http:", "https:"].includes(parsed.protocol) ? escapeHTML(parsed.href) : "";
  } catch {
    return "";
  }
}

function chatAttachmentKind(file) {
  const extension = String(file.name || "").split(".").pop().toLowerCase();
  if (file.type?.startsWith("image/") || ["jpg", "jpeg", "png", "webp", "gif"].includes(extension)) return "image";
  if (file.type?.startsWith("video/") || ["mp4", "m4v", "mov", "webm"].includes(extension)) return "video";
  return "file";
}

function formatFileSize(size) {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(0)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function clearPendingUploads() {
  releaseUploadPreviews(state.pendingUploads);
  state.pendingUploads = [];
}

function renderPendingAttachments() {
  const tray = document.querySelector("#chat-pending-attachments");
  if (!tray) return;
  tray.hidden = state.pendingUploads.length === 0;
  tray.innerHTML = state.pendingUploads.map((item, index) => {
    const preview = item.kind === "image"
      ? `<img src="${escapeHTML(item.previewUrl)}" alt="${escapeHTML(item.name)}" />`
      : item.kind === "video"
        ? `<video src="${escapeHTML(item.previewUrl)}" muted preload="metadata" aria-label="${escapeHTML(item.name)}"></video>`
        : `<span class="chat-file-icon" aria-hidden="true">▤</span>`;
    return `<div class="chat-pending-file">${preview}<span><strong>${escapeHTML(item.name)}</strong><small>${formatFileSize(item.file.size)}</small></span>
      <button type="button" data-remove-pending="${index}" aria-label="移除附件：${escapeHTML(item.name)}">×</button></div>`;
  }).join("");
}

function addPendingUploads(fileList) {
  const files = [...fileList];
  const remaining = 8 - state.pendingUploads.length;
  let totalSize = state.pendingUploads.reduce((sum, item) => sum + item.file.size, 0);
  if (files.length > remaining) showChatStatus("一条消息最多添加 8 个附件。", true);
  for (const file of files.slice(0, Math.max(remaining, 0))) {
    if (file.size > 20 * 1024 * 1024) {
      showChatStatus(`${file.name} 超过 20 MB，未添加。`, true);
      continue;
    }
    if (totalSize + file.size > 40 * 1024 * 1024) {
      showChatStatus("一条消息的附件总大小不能超过 40 MB。", true);
      continue;
    }
    state.pendingUploads.push({
      file,
      name: file.name || "附件",
      kind: chatAttachmentKind(file),
      previewUrl: URL.createObjectURL(file),
    });
    totalSize += file.size;
  }
  renderPendingAttachments();
}

const SIDEBAR_PAGE_SIZE = 10;

function projectMatchesFilter(project, keyword) {
  if (!keyword) return true;
  const haystack = [
    project.title,
    project.mode === "chat" ? "普通对话 对话 chat" : "创作流程 workflow",
    stageLabel(project.active_stage),
    trackLabel(project.track),
  ].join(" ").toLowerCase();
  return haystack.includes(keyword);
}

function renderProjects() {
  const recentProjects = state.projects.filter((project) => !project.archived);
  const keyword = state.projectFilter.trim().toLowerCase();
  const filtered = recentProjects.filter((project) => projectMatchesFilter(project, keyword));
  const visible = filtered.slice(0, state.sidebarVisibleCount);
  const hidden = filtered.length - visible.length;
  // 搜索是查询能力，始终可用；列表足够长时才显示输入框。
  if (sideFilter) sideFilter.hidden = recentProjects.length < 6 && !keyword;
  projectList.innerHTML = (visible.length
    ? visible.map((project) => `
      <div class="project-entry">
        <button class="project-link ${state.project?.id === project.id ? "is-active" : ""}"
          type="button" data-project-id="${escapeHTML(project.id)}" ${state.project?.id === project.id ? 'aria-current="page"' : ""}>
          <span class="project-symbol" aria-hidden="true">${project.mode === "chat" ? "◌" : "▰"}</span>
          <span class="project-link-copy"><strong>${escapeHTML(project.title)}</strong><small>${project.mode === "chat" ? "普通对话" : escapeHTML(stageLabel(project.active_stage))}</small></span>
        </button>
        <span class="project-management">
          <button type="button" data-rename-project="${escapeHTML(project.id)}" aria-label="重命名：${escapeHTML(project.title)}" title="重命名">✎</button>
          <button type="button" data-archive-project="${escapeHTML(project.id)}" aria-label="从最近对话移除：${escapeHTML(project.title)}" title="从最近对话移除">×</button>
        </span>
      </div>`).join("")
    : keyword
      ? `<p class="empty-projects">没有匹配「${escapeHTML(state.projectFilter.trim())}」的对话。</p>`
      : '<p class="empty-projects">你的对话和创作流程会出现在这里。</p>')
    + (hidden > 0
      ? `<button type="button" id="load-more-projects" class="load-more-projects">加载更多（还有 ${hidden} 条）</button>`
      : "");
  projectList.querySelectorAll("[data-project-id]").forEach((button) => {
    button.addEventListener("click", () => openProject(button.dataset.projectId));
  });
  projectList.querySelectorAll("[data-rename-project]").forEach((button) => {
    button.addEventListener("click", () => openRenameProject(button.dataset.renameProject));
  });
  projectList.querySelectorAll("[data-archive-project]").forEach((button) => {
    button.addEventListener("click", () => archiveProject(button.dataset.archiveProject));
  });
  projectList.querySelector("#load-more-projects")?.addEventListener("click", () => {
    state.sidebarVisibleCount += SIDEBAR_PAGE_SIZE;
    renderProjects();
  });
}

function syncModelControl() {
  const models = state.config?.model_profiles?.filter((item) => item.modality === "text") || [];
  modelSelect.innerHTML = models.map((model) =>
    `<option value="${escapeHTML(model.id)}">${escapeHTML(model.name)}${model.configured ? "" : "（未配置 Key）"}</option>`).join("");
  modelSelect.disabled = models.length === 0;
  modelSelect.value = state.project?.model || state.selectedModel || state.config?.default_model || "";
}

const TRACK_SETUP_COPY = {
  marketing: {
    business: "你的业务是什么？",
    product: "这次要介绍什么？",
    audience: "你希望触达谁？",
    platform: "发布平台",
    duration: "视频时长（秒）",
    style: "整体风格",
    note: "创建后进入品牌营销工作台。建议补充已核实的产品事实、可展示的真实演示材料和唯一 CTA，避免脚本退化成泛化口号；媒体生成仍只会在你明确触发时调用。",
    defaults: { platform: "抖音 / Reels / Shorts", style: "真实、清晰、有记忆点" },
    placeholders: {
      business: "例如：为小型咖啡馆提供会员运营工具",
      product: "产品、服务或活动名称",
      audience: "描述目标用户、他们关心的问题或使用场景",
      style: "真实、清晰、有记忆点",
    },
  },
  talking_head: {
    business: "你的账号 / 身份定位是什么？",
    product: "这期要讲什么 AI 科普话题？",
    audience: "希望谁听完、听完能做什么？",
    platform: "发布平台",
    duration: "目标时长（秒）",
    style: "出镜与讲解风格",
    note: "创建后进入 AI 口播工作台：先上传出镜人像，再生成口播稿；默认用视频模型原生画面与声音，一段段生成后拼接。媒体生成只会在你明确触发时调用。",
    defaults: { platform: "抖音 / 视频号 / Reels", style: "真人半身出镜，像周鸿祎式第一人称口语讲解" },
    placeholders: {
      business: "例如：做 AI 工具科普的个人账号",
      product: "例如：为什么同一个问题换个问法，大模型答案差这么多",
      audience: "例如：想用 AI 但不知道从哪下手的职场人",
      style: "例如：真人半身出镜，口语化、有观点、不念稿",
    },
  },
  drama: {
    business: "故事背景 / 核心设定是什么？",
    product: "作品 / 项目名称",
    audience: "目标观众 / 题材偏好",
    platform: "发布平台 / 画幅方向",
    duration: "单集目标时长（秒）",
    style: "视觉风格 / 媒介",
    note: "创建后进入短剧 / 漫剧工作台；不会强加品牌卖点或 CTA，媒体生成仍须由你明确触发。",
    defaults: { platform: "竖屏短剧 / 漫剧平台", style: "真人短剧，克制写实" },
    placeholders: {
      business: "例如：被家族忽视的长女回到故乡，发现旧宅产权争议",
      product: "例如：旧宅回声 · EP001",
      audience: "例如：都市家庭悬疑 / 面向成年观众",
      style: "例如：真人短剧，克制写实；或二维漫剧，色彩鲜明",
    },
  },
};

function updateWorkflowTrackCopy(track) {
  const copy = TRACK_SETUP_COPY[track] || TRACK_SETUP_COPY.marketing;
  const marketingEvidence = document.querySelector("#marketing-evidence");
  if (marketingEvidence) {
    const marketingEnabled = track === "marketing";
    marketingEvidence.hidden = !marketingEnabled;
    marketingEvidence.querySelectorAll("textarea, input, select").forEach((field) => { field.disabled = !marketingEnabled; });
  }
  const seriesAssociation = document.querySelector("#series-association");
  if (seriesAssociation) {
    const dramaEnabled = track === "drama";
    seriesAssociation.hidden = !dramaEnabled;
    seriesAssociation.querySelectorAll("select, input").forEach((field) => { field.disabled = !dramaEnabled; });
  }
  for (const field of ["business", "product", "audience", "platform", "duration", "style"]) {
    const label = document.querySelector(`[data-track-label="${field}"]`);
    if (label) label.textContent = copy[field];
  }
  for (const [field, placeholder] of Object.entries(copy.placeholders)) {
    const input = document.querySelector(`[name="${field}"]`);
    if (input) input.placeholder = placeholder;
  }
  for (const [field, value] of Object.entries(copy.defaults)) {
    const input = document.querySelector(`[name="${field}"]`);
    if (input && !input.dataset.userEdited) input.value = value;
  }
  const durationInput = document.querySelector('[name="duration_seconds"]');
  if (durationInput && !durationInput.dataset.userEdited) {
    durationInput.value = track === "drama" ? "60" : "30";
  }
  const note = document.querySelector("#track-form-note");
  if (note) note.textContent = copy.note;
}

function renderWorkflowSetup() {
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  state.chatHasMore = false;
  state.chatHistoryCursor = null;
  state.chatLoadingOlder = false;
  state.viewMode = "workflow-setup";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "创作流程";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  const availableSeries = (state.series || []).filter((series) => !series.archived);
  const availableBrandKits = (state.brandKits || []).filter((kit) => !kit.archived);
  const selectedSeriesId = availableSeries.some((series) => series.id === state.selectedSeriesId)
    ? state.selectedSeriesId
    : "";
  workspace.innerHTML = `
    <section class="welcome-panel">
      <div class="welcome-copy">
        <div class="overline"><span class="overline-mark" aria-hidden="true"></span>分阶段创作</div>
        <h1>先定义这次创作。</h1>
        <p>选择创作类型，补充故事设定或业务背景、目标观众和内容方向，再逐步生成脚本、视觉设定、分镜与逐镜任务。每一步都可以先审阅、编辑，再确认。</p>
      </div>
      <form id="create-form" class="brief-form">
        <label for="project-track"><span>创作类型</span>
          <select name="track" id="project-track">
            <option value="marketing">品牌营销视频</option>
            <option value="drama">短剧 / 漫剧</option>
            <option value="talking_head">AI 口播 · 真人出镜讲解</option>
          </select>
        </label>
        <div class="form-row">
          <label><span data-track-label="business">你的业务是什么？</span><input name="business" required maxlength="300" placeholder="例如：为小型咖啡馆提供会员运营工具" /></label>
          <label><span data-track-label="product">这次要介绍什么？</span><input name="product" required maxlength="300" placeholder="产品、服务或活动名称" /></label>
        </div>
        <label><span data-track-label="audience">你希望触达谁？</span><textarea name="audience" required maxlength="500" rows="2" placeholder="描述目标用户、他们关心的问题或使用场景"></textarea></label>
        <section id="marketing-evidence" class="marketing-evidence-fields" aria-labelledby="marketing-evidence-title">
          <h2 id="marketing-evidence-title">营销内容素材（建议填写）</h2>
          <p class="form-note">内容有变化，先靠事实和演示素材；没有提供的功能、界面、数据或证言不会被当作事实补写。</p>
          <label for="marketing-product-facts">已核实的功能 / 卖点及来源<textarea id="marketing-product-facts" name="product_facts" maxlength="2000" rows="3" placeholder="每行一个事实；注明官网自述、说明文档或其他来源，以及适用限制。留空表示暂未确认。"></textarea></label>
          <label for="marketing-demo-material">可实际展示的界面、操作步骤或素材<textarea id="marketing-demo-material" name="demo_material" maxlength="1200" rows="2" placeholder="例如：真实页面地址 / 截图、可演示的配置步骤、产品实物镜头。没有就留空，不伪造 UI。"></textarea></label>
          <label for="marketing-demo-steps">产品操作镜头（每行一个动作，按顺序）<textarea id="marketing-demo-steps" name="product_demo_steps" maxlength="4000" rows="3" placeholder="例如：打开模型广场\n选择 Claude\n复制 API Key\n修改 base URL\n发起请求并看到成功响应"></textarea></label>
          <label for="marketing-cta">希望观众采取的下一步（可选）<input id="marketing-cta" name="cta" maxlength="300" placeholder="例如：访问官网查看接入文档"></label>
          <div class="brand-kit-create-choice"><label for="create-brand-kit">复用品牌资料包<select id="create-brand-kit" name="brand_kit_id" aria-describedby="create-brand-kit-help"><option value="">不关联</option>${availableBrandKits.map((kit) => `<option value="${escapeHTML(kit.id)}">${escapeHTML(kit.name)} · v${escapeHTML(kit.version)}</option>`).join("")}</select></label><button class="button button-subtle" id="manage-brand-kits-from-setup" type="button">管理品牌资料</button></div>
          <p id="create-brand-kit-help" class="form-note">项目会保存所选资料包的版本快照；后续资料包修改不会静默改变旧项目。Logo 仅作参考，不会自动叠加到视频。</p>
          <label for="marketing-audio-mode">声音方案<select id="marketing-audio-mode" name="audio_mode"><option value="voiceover_music" selected>旁白 + 配乐（建议）</option><option value="music_only">纯配乐</option><option value="silent">明确静音</option></select></label>
          <p class="form-note">该选择会约束脚本和剪辑方案；实际合成时仍需生成旁白或选择音轨。静音也可以，但应是有意决定。</p>
          <input type="hidden" name="marketing_gate_mode" value="strict" />
        </section>
        <div class="form-row form-row-three">
          <label><span data-track-label="platform">发布平台</span><input name="platform" value="抖音 / Reels / Shorts" maxlength="100" /></label>
          <label><span data-track-label="duration">视频时长（秒）</span><input name="duration_seconds" type="number" min="6" max="180" value="30" required /></label>
          <label><span data-track-label="style">整体风格</span><input name="style" value="真实、清晰、有记忆点" maxlength="300" /></label>
        </div>
        <div class="form-row form-row-three assembly-setup-fields">
          <label for="create-output-aspect-ratio">最终合成画幅<select id="create-output-aspect-ratio" name="output_aspect_ratio">
            <option value="9:16" selected>9:16 · 竖屏</option><option value="16:9">16:9 · 横屏</option><option value="1:1">1:1 · 方形</option><option value="4:3">4:3</option><option value="3:4">3:4</option><option value="2:3">2:3</option><option value="3:2">3:2</option><option value="21:9">21:9 · 宽银幕</option>
          </select></label>
          <label for="create-output-frame-mode">素材适配<select id="create-output-frame-mode" name="output_frame_mode"><option value="pad" selected>补边适配 · 保留完整画面</option><option value="crop">裁切填满 · 可能裁掉边缘</option></select></label>
          <label for="create-output-preset">文件预设<select id="create-output-preset" name="output_preset"><option value="compact">紧凑 · 720p 上限</option><option value="standard" selected>标准 · 1080p 上限</option><option value="quality">高质量 · 1440p 上限</option></select></label>
        </div>
        <section id="series-association" class="series-association" aria-labelledby="series-association-title" hidden>
          <h2 id="series-association-title">加入故事系列</h2>
          <div class="form-row">
            <label for="series-select">所属系列<select id="series-select" name="series_id" aria-describedby="series-association-help">
              <option value="">独立分集，不关联系列</option>
              ${availableSeries.map((series) => `<option value="${escapeHTML(series.id)}" ${series.id === selectedSeriesId ? "selected" : ""}>${escapeHTML(series.title)}</option>`).join("")}
            </select></label>
            <label for="episode-number">集数（可选）<input id="episode-number" name="episode_number" type="number" min="1" max="9999" placeholder="自动分配" aria-describedby="series-association-help" /></label>
          </div>
          <p id="series-association-help" class="form-note">选择系列后，该系列的梗概、视觉基调和有效资产会作为后续生成参考。集数留空时自动使用下一个可用编号。</p>
        </section>
        <div class="form-footer">
          <span class="form-note" id="track-form-note" aria-live="polite">创建后进入品牌营销工作台；每一步可先审阅和确认，媒体生成只会在你明确触发时调用已配置的服务。</span>
          <button class="button button-primary" type="submit">创建创作流程 <span aria-hidden="true">↗</span></button>
        </div>
      </form>
    </section>
    <section class="workflow-intro" aria-label="分阶段创作">
      <p class="section-kicker">需要结构化产出时，可逐步确认</p>
      <div class="workflow-preview">${state.config.stages.map((stage, index) => `
        <div class="preview-step"><span class="preview-number">${String(index + 1).padStart(2, "0")}</span><span>${escapeHTML(stage.label)}</span></div>
      `).join('<span class="step-connector" aria-hidden="true"></span>')}</div>
      <p class="workflow-note">每一步都可以先审阅和修改，再确认进入下一步。</p>
    </section>`;

  const createForm = document.querySelector("#create-form");
  const trackSelect = document.querySelector("#project-track");
  const durationInput = createForm.querySelector('[name="duration_seconds"]');
  durationInput.addEventListener("input", () => { durationInput.dataset.userEdited = "true"; });
  for (const field of ["platform", "style"]) {
    const input = createForm.querySelector(`[name="${field}"]`);
    input.addEventListener("input", () => { input.dataset.userEdited = "true"; });
  }
  trackSelect.addEventListener("change", () => updateWorkflowTrackCopy(trackSelect.value));
  createForm.querySelector("#manage-brand-kits-from-setup")?.addEventListener("click", showBrandKitLibrary);
  createForm.querySelector("#series-select").addEventListener("change", (event) => {
    state.selectedSeriesId = event.currentTarget.value || null;
  });
  updateWorkflowTrackCopy(trackSelect.value);
  createForm.addEventListener("submit", createProject);
}

function parseScenePlan(content) {
  try {
    const plan = JSON.parse(content);
    return plan && Array.isArray(plan.shots) ? plan : null;
  } catch {
    return null;
  }
}

function renderEditPlan(plan = {}) {
  const fields = [
    ["镜头顺序", Array.isArray(plan.sequence) ? plan.sequence.join(" → ") : ""],
    ["节奏", plan.pacing],
    ["转场", plan.transitions],
    ["音乐方向", plan.music_direction],
    ["声音设计", plan.sound_design],
    ["字幕方向", plan.subtitle_direction],
    ["制作备注", plan.notes],
  ].filter(([, value]) => String(value || "").trim());
  if (!fields.length) return "";
  return `<dl class="edit-plan-list">${fields.map(([label, value]) => `<div><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`).join("")}</dl>`;
}

function renderContinuityReport(report) {
  if (!report || typeof report !== "object") return "";
  const issues = Array.isArray(report.issues) ? report.issues : [];
  if (!issues.length) {
    return `<section class="continuity-card continuity-ok"><div class="scene-plan-heading"><div><p class="section-kicker">镜间承接检查</p><h3>故事与动作已接上</h3></div><span>${Number(report.linked_shots) || 0} / ${Number(report.shot_count) || 0} 镜有完整起止状态</span></div></section>`;
  }
  const items = issues.map((issue) => `<li><strong>${escapeHTML(issue.shot_id || "")}</strong><span>${escapeHTML(issue.detail || "")}</span></li>`).join("");
  return `<section class="continuity-card continuity-warn"><div class="scene-plan-heading"><div><p class="section-kicker">镜间承接检查</p><h3>${issues.length} 处需要确认</h3></div><span>不阻断生成，但会明显影响连贯性</span></div><ul class="continuity-issues">${items}</ul></section>`;
}

function sfxSummary(shot) {
  const fallback = typeof shot.sfx_volume === "number" ? shot.sfx_volume : null;
  const items = Array.isArray(shot.sfx)
    ? shot.sfx.map((entry) => (typeof entry === "string" ? { label: entry } : entry || {}))
    : shot.sfx ? [{ label: String(shot.sfx), volume: fallback }] : [];
  return items
    .filter((entry) => String(entry.label || "").trim())
    .map((entry) => {
      const label = String(entry.label || "").trim();
      const volume = typeof entry.volume === "number" ? entry.volume : fallback;
      if (volume === 0) return `${label}（已静音）`;
      if (typeof volume === "number") return `${label}（音量 ${Math.round(volume * 100)}%）`;
      return label;
    })
    .join("、");
}

function renderScenePlanPreview(content) {
  const plan = parseScenePlan(content);
  if (!plan) return '<p class="scene-plan-invalid" role="status">目前不是有效的镜头任务 JSON。请切回编辑，修复格式后保存。</p>';
  const shots = plan.shots.map((shot, index) => `<article class="scene-plan-shot">
    <header><div><p class="section-kicker">${escapeHTML(shot.shot_id || `S${String(index + 1).padStart(2, "0")}`)} · ${escapeHTML(shot.duration_seconds || "—")} 秒 · ${escapeHTML(shot.aspect_ratio || "—")}</p><h3>${escapeHTML(shot.purpose || shot.visual_description || "镜头任务")}</h3></div></header>
    ${shot.visual_description ? `<p>${escapeHTML(shot.visual_description)}</p>` : ""}
    ${shot.action ? `<p><strong>动作：</strong>${escapeHTML(shot.action)}</p>` : ""}
    ${shot.entry_state || shot.exit_state ? `<p><strong>起止：</strong>${escapeHTML(shot.entry_state || "—")} → ${escapeHTML(shot.exit_state || "—")}</p>` : ""}
    ${shot.dialogue ? `<p><strong>台词${shot.speaker ? `（${escapeHTML(shot.speaker)}）` : ""}：</strong>${escapeHTML(shot.dialogue)}</p>` : ""}
    ${shot.voiceover ? `<p><strong>旁白：</strong>${escapeHTML(shot.voiceover)}</p>` : ""}
    ${sfxSummary(shot) ? `<p><strong>音效：</strong>${escapeHTML(sfxSummary(shot))}</p>` : ""}
    ${shot.screen_text ? `<p><strong>屏幕文字：</strong>${escapeHTML(shot.screen_text)}</p>` : ""}
    <details><summary>图片 / 视频提示词与连续性</summary><dl class="edit-plan-list">
      ${[["图片提示词", shot.image_prompt], ["视频提示词", shot.video_prompt], ["连续性", shot.continuity], ["避免项", shot.negative_prompt]].filter(([, value]) => String(value || "").trim()).map(([label, value]) => `<div><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`).join("")}
    </dl></details>
  </article>`).join("");
  return `<div class="scene-plan-preview"><div class="scene-plan-heading"><strong>${plan.shots.length} 个镜头任务</strong><span>可在“编辑”中调整 JSON，再保存确认</span></div>${shots}${renderEditPlan(plan.edit_plan || {}) ? `<section class="edit-plan-card"><h3>AI 剪辑方案</h3>${renderEditPlan(plan.edit_plan || {})}</section>` : ""}</div>`;
}

function assetStatusLabel(asset = {}) {
  return ({
    pending: "待生成", queued: "后台排队中", submitting: "正在提交", generating: "生成中",
    ready: "已生成", review: "待人工确认", failed: "生成失败", interrupted: "提交结果待核对", stale: "需重新生成",
    cancelled: "本地队列已取消", timed_out: "监控超时（可恢复查询）", stalled: "查询暂停（可恢复）",
  })[asset.status] || "待生成";
}

function renderAssetVersions(asset = {}) {
  const versions = Array.isArray(asset.versions) ? asset.versions : [];
  if (!versions.length) return "";
  return `<details class="asset-version-history"><summary>素材版本记录（${versions.length}）</summary><ol>${versions.map((version) => {
    const url = version.asset_url ? safeMediaUrl(version.asset_url) : "";
    return `<li><span>v${escapeHTML(version.version)}</span>${url ? `<a href="${url}" target="_blank" rel="noreferrer">打开素材</a>` : ""}<span>${escapeHTML(recordDate(version.completed_at))}</span><span>${version.cost == null ? "费用未知" : `供应商报告：${escapeHTML(version.cost)}`}</span>${version.task_id ? `<span>任务 ${escapeHTML(version.task_id)}</span>` : ""}</li>`;
  }).join("")}</ol></details>`;
}

function renderShotAssetAssignment(shot) {
  if (!state.project?.series_id) return "";
  const assets = Array.isArray(state.activeSeriesAssets) ? state.activeSeriesAssets : [];
  const selected = new Set(Array.isArray(shot.asset_ids) ? shot.asset_ids : []);
  return `<section class="shot-assignment" aria-label="系列资产关联">
    <label for="shot-assets-${escapeHTML(shot.shot_id)}">本镜头引用的系列资产<select id="shot-assets-${escapeHTML(shot.shot_id)}" data-shot-assets="${escapeHTML(shot.shot_id)}" multiple size="${Math.min(Math.max(assets.length, 2), 5)}" aria-describedby="shot-assets-help-${escapeHTML(shot.shot_id)}">
      ${assets.map((asset) => `<option value="${escapeHTML(asset.id)}" ${selected.has(asset.id) ? "selected" : ""}>${escapeHTML(asset.name)} · ${escapeHTML(seriesAssetKindLabel(asset.kind))}${asset.archived ? "（已归档，仅保留既有关联）" : ""}</option>`).join("")}
    </select></label>
    <small id="shot-assets-help-${escapeHTML(shot.shot_id)}">选中资产会作为该镜头的文字连续性参考；不会自动上传本地资产文件。</small>
    <button class="button button-subtle" type="button" data-save-shot-assets="${escapeHTML(shot.shot_id)}" ${assets.length ? "" : "disabled"}>保存镜头资产关联</button>
  </section>`;
}

const reviewDecisionLabels = { approved: "通过", revision_requested: "需修改", comment: "意见" };
const reviewCategoryLabels = { general: "综合", story: "故事", continuity: "连续性", visual: "画面", audio: "声音", editing: "剪辑", subtitle: "字幕", technical: "技术", other: "其他" };
const revisionPlanStatusLabels = { draft: "草稿", queued: "已排队", applied: "已用于新版本", stale: "源版本已变化" };

function renderReviewRevisionPlan(project, record) {
  const plan = record.revision_plan;
  if (!plan) return "";
  const stale = Boolean(plan.is_stale);
  const finished = plan.status === "applied" || plan.status === "stale";
  const disabled = stale || finished;
  const instructionId = `revision-plan-${record.id}`;
  const statusLabel = stale ? "源版本已变化" : (revisionPlanStatusLabels[plan.status] || "待处理");
  const explanation = stale
    ? "此计划对应旧内容版本，不会注入生成提示词。请针对当前版本重新提交审阅。"
    : plan.status === "applied"
      ? "该计划已用于生成新版本；原审阅记录保持不变。"
      : plan.status === "queued"
        ? "已排队；仅在你下一次手动生成此阶段时使用，不会自动调用模型。"
        : "草稿不会影响生成；确认排队后，才会用于你下一次手动生成此阶段。";
  return `<form class="review-revision-plan ${stale ? "is-stale" : ""}" data-review-revision-plan data-review-id="${escapeHTML(record.id)}">
    <div class="review-revision-plan-heading"><strong>审阅修订计划</strong><span>${escapeHTML(statusLabel)}</span></div>
    <label for="${escapeHTML(instructionId)}">修改要求<textarea id="${escapeHTML(instructionId)}" name="instruction" maxlength="2000" rows="3" ${disabled ? "disabled" : ""}>${escapeHTML(plan.instruction || "")}</textarea></label>
    <input type="hidden" name="expected_updated_at" value="${escapeHTML(project.updated_at || "")}" />
    <p role="status">${escapeHTML(explanation)}</p>
    <div class="review-revision-plan-footer"><small>确认只保存生成指引，不会自动生成或产生供应商费用。</small><div>
      <button class="button button-subtle" type="submit" data-plan-status="draft" ${disabled ? "disabled" : ""}>${plan.status === "queued" ? "取消排队并保存草稿" : "保存草稿"}</button>
      <button class="button button-primary" type="submit" data-plan-status="queued" ${disabled ? "disabled" : ""}>确认用于下次生成</button>
    </div></div>
  </form>`;
}

function renderReviewPanel(project, targetType, targetId = "") {
  const key = targetType === "clip" ? `clip:${targetId}` : targetType;
  const target = project.review_targets?.[key];
  const records = (project.review_records || []).filter((item) => item.target_type === targetType && (item.target_id || "") === targetId);
  const titleId = `review-title-${targetType}-${targetId || "main"}`;
  const history = records.slice(0, 3).map((record) => `<li class="review-history-item ${record.is_current ? "is-current" : "is-historical"}">
    <div class="review-history-meta"><strong>${escapeHTML(reviewDecisionLabels[record.decision] || "意见")}</strong><span>${escapeHTML(reviewCategoryLabels[record.category] || record.category || "综合")}</span>${record.timecode ? `<span>时间码 ${escapeHTML(record.timecode)}</span>` : ""}<time>${escapeHTML(recordDate(record.created_at))}</time><span class="review-version-badge">${record.is_current ? "当前版本" : "旧版本"}</span>${record.revision_plan ? `<span class="review-plan-status">修订计划：${escapeHTML(record.revision_plan.is_stale ? "源版本已变化" : revisionPlanStatusLabels[record.revision_plan.status] || "待处理")}</span>` : ""}</div>
    ${record.note ? `<p>${escapeHTML(record.note)}</p>` : ""}${record.decision === "revision_requested" && !["script", "storyboard"].includes(targetType) ? `<p class="review-plan-note">镜头与成片意见只留存为审计记录，不会自动触发再生成。</p>` : ""}</li>`).join("");
  const actionablePlans = records.filter((record) => ["draft", "queued"].includes(record.revision_plan?.status));
  const planMarkup = actionablePlans.length ? `<section class="review-revision-plans" aria-label="待处理审阅修订计划"><div class="review-revision-plans-heading"><strong>审阅修订计划</strong><span>${actionablePlans.length} 条</span></div>${actionablePlans.map((record) => renderReviewRevisionPlan(project, record)).join("")}</section>` : "";
  const disabled = !target?.available;
  return `<section class="review-panel" aria-labelledby="${escapeHTML(titleId)}">
    <div class="review-panel-heading"><div><p class="section-kicker">人工审阅 · 绑定内容版本</p><h3 id="${escapeHTML(titleId)}">审阅与修改意见</h3></div><span>${records.length ? `${records.length} 条记录` : "尚无审阅记录"}</span></div>
    ${disabled ? `<p class="review-unavailable" role="status">${escapeHTML(target?.reason || "当前版本尚不可审阅。")}</p>` : `<p class="review-version-note">提交后会绑定当前版本；内容或媒体更新后，旧意见仍保留并标记为历史记录。</p>`}
    ${history ? `<ol class="review-history">${history}</ol>` : records.length ? `<p class="record-output-empty">此目标暂无意见。</p>` : ""}
    ${planMarkup}
    ${records.length > 3 ? `<small class="review-more-note">此目标共 ${records.length} 条；完整历史见项目制作记录。</small>` : ""}
    <form class="review-form" data-review-form data-review-target-type="${escapeHTML(targetType)}" data-review-target-id="${escapeHTML(targetId)}">
      <input type="hidden" name="target_revision" value="${escapeHTML(target?.revision || "")}" />
      <div class="review-form-fields">
        <label>结论<select name="decision" aria-label="审阅结论" ${disabled ? "disabled" : ""}><option value="revision_requested">需修改</option><option value="approved">通过</option><option value="comment">仅记录意见</option></select></label>
        <label>问题类型<select name="category" aria-label="问题类型" ${disabled ? "disabled" : ""}>${Object.entries(reviewCategoryLabels).map(([value, label]) => `<option value="${value}">${label}</option>`).join("")}</select></label>
        ${targetType === "clip" || targetType === "final_video" ? `<label>时间码（可选）<input name="timecode" type="text" inputmode="numeric" maxlength="6" placeholder="00:12" aria-label="视频意见时间码，格式为分:秒" ${disabled ? "disabled" : ""} /></label>` : ""}
      </div>
      <label class="review-note-label">意见 / 修改要求<textarea name="note" rows="3" maxlength="2000" placeholder="描述具体问题、预期修改或通过依据" aria-label="审阅意见或修改要求" ${disabled ? "disabled" : ""}></textarea></label>
      <div class="review-form-footer"><small>“通过”可不填写意见；其他结论需要填写。</small><button class="button button-subtle" type="submit" ${disabled ? "disabled" : ""}>保存审阅记录</button></div>
    </form>
  </section>`;
}

function narrationHoldNote(finalVideo) {
  const holds = Array.isArray(finalVideo?.narration_holds) ? finalVideo.narration_holds : [];
  if (!holds.length) return "";
  return `<ul class="assembly-stale-note" role="status">${holds.map((item) => `<li>${escapeHTML(item.shot_id)} 旁白 ${escapeHTML(item.narration_seconds)} 秒长于画面 ${escapeHTML(item.clip_seconds)} 秒；已定格末帧延长 ${escapeHTML(item.extended_seconds)} 秒，台词完整保留。</li>`).join("")}</ul>`;
}

function finalDurationNote(finalVideo, brief = {}) {
  const notes = [];
  const actual = Number(finalVideo?.duration_seconds);
  const target = Number(finalVideo?.duration_target_seconds ?? brief?.duration_seconds);
  if (Number.isFinite(actual) && actual > 0 && Number.isFinite(target) && target > 0) {
    const storedDelta = finalVideo?.duration_delta_seconds;
    const delta = storedDelta !== null && storedDelta !== undefined && Number.isFinite(Number(storedDelta))
      ? Number(storedDelta) : actual - target;
    const storedPercent = finalVideo?.duration_delta_percent;
    const percent = storedPercent !== null && storedPercent !== undefined && Number.isFinite(Number(storedPercent))
      ? Number(storedPercent) : delta / target * 100;
    const difference = Math.abs(delta) < 0.005
      ? "与目标一致"
      : `${delta > 0 ? "多" : "少"} ${Math.abs(delta).toFixed(2)} 秒（${delta > 0 ? "+" : ""}${percent.toFixed(1)}%）`;
    notes.push(`<p class="assembly-subtitle-note" role="status">目标 ${target.toFixed(2)} 秒 / 成片实长 ${actual.toFixed(2)} 秒；${difference}。</p>`);
  }

  const gaps = Array.isArray(finalVideo?.duration_gaps) ? finalVideo.duration_gaps : [];
  const planned = Number(finalVideo?.duration_planned_seconds);
  if (gaps.length && Number.isFinite(planned) && Number.isFinite(actual)) {
    const short = gaps.filter((item) => Number(item.gap) > 0.15);
    if (short.length) {
      const detail = short
        .map((item) => `${escapeHTML(item.shot_id)} 计划 ${escapeHTML(item.planned)} 秒 / 实际 ${escapeHTML(item.actual)} 秒`)
        .join("；");
      notes.push(`<p class="assembly-stale-note" role="status">成片比镜头计划短 ${(planned - actual).toFixed(2)} 秒（${detail}）。差额需拆成更短的镜头后重新生成再合成。</p>`);
    }
  }
  return notes.join("");
}

function finalQualityNote(finalVideo) {
  const quality = finalVideo?.quality;
  if (!quality || quality.status === "skipped") return "";
  const measured = quality.measured || {};
  const findings = Array.isArray(quality.findings) ? quality.findings : [];
  const bits = [];
  if (Number.isFinite(Number(measured.loudness_lufs))) bits.push(`${Number(measured.loudness_lufs).toFixed(1)} LUFS`);
  if (Number.isFinite(Number(measured.true_peak_dbfs))) bits.push(`真峰 ${Number(measured.true_peak_dbfs).toFixed(1)} dBFS`);
  const summary = bits.length ? ` · 实测 ${bits.join(" · ")}` : "";
  const warnings = findings.filter((item) => item.severity === "warning").length;
  const head = `<p class="assembly-quality${warnings ? " assembly-quality-warn" : ""}" role="status">文件 / 音频技术自检（不评估广告创意）：${warnings ? `${warnings} 项需要确认` : "未发现明显技术问题"}${escapeHTML(summary)}</p>`;
  if (!findings.length) return head;
  return `${head}<ul class="assembly-quality-issues">${findings.map((item) => `<li class="is-${escapeHTML(item.severity || "info")}">${escapeHTML(item.message)}</li>`).join("")}</ul>`;
}

function renderMarketingCreativeChecklist(project) {
  const audioMode = project.brief?.audio_mode || "voiceover_music";
  const audioLabel = { voiceover_music: "旁白 + 配乐", music_only: "纯配乐", silent: "明确静音" }[audioMode] || audioMode;
  const checks = [
    ["开场钩子", "首个镜头前几秒是否直接呈现目标用户的问题或产品动作，而不是空泛片头？"],
    ["真实证据", "是否展示真实产品 / 操作 / 可核实依据；是否避免伪造界面或未证实承诺？"],
    ["品牌识别", "品牌名、标识和视觉风格是否清楚一致，并在观看中留下记忆点？"],
    ["手机可读性", "手机全屏观看时，关键界面、字幕和 CTA 是否足够大、清楚且停留足够久？"],
    ["节奏", "各镜是否带来新信息或动作变化；是否避免重复画面、静态网页和无意义特效？"],
    ["声音与 CTA", `声音是否符合“${audioLabel}”，且结尾只保留一个明确、可执行的下一步？`],
  ];
  return `<section class="continuity-card continuity-warn creative-review-checklist" aria-labelledby="creative-review-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">人工创意验收</p><h3 id="creative-review-title">技术达标不等于品牌片通过</h3></div><span>请看完成片后再记录结论</span></div>
    <p>文件 / 音频自检不会评估品牌记忆、说服力、真实画面质量或剪辑节奏。请用手机全屏复核，并在下方人工审阅中记录“通过”或具体修改要求。</p>
    <ul class="continuity-issues">${checks.map(([label, instruction]) => `<li><strong>${escapeHTML(label)}</strong><span>${escapeHTML(instruction)}</span></li>`).join("")}</ul>
  </section>`;
}

function renderMarketingPublishGate(project) {
  if (project.track !== "marketing") return "";
  const final = project.workflow?.video?.final_video || {};
  const readiness = project.marketing_readiness || {};
  const checklist = readiness.publish_checklist || [];
  const records = (project.review_records || []).filter(
    (item) => item.target_type === "final_video" && item.decision === "approved" && item.is_current,
  );
  const gateBlocking = [
    ...(readiness.blocking || []),
    ...(final.status !== "ready" ? ["final_video_not_ready"] : []),
  ];
  return `<section class="marketing-publish-gate ${gateBlocking.length ? "is-blocked" : records.length ? "is-published" : "is-pending"}" aria-labelledby="marketing-publish-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">品牌推广 · 发布验收</p><h3 id="marketing-publish-title">${records.length ? "已有人工通过记录" : gateBlocking.length ? "尚未达到发布验收条件" : "等待人工验收"}</h3></div><span>${records.length ? `${records.length} 条当前版本通过记录` : "不是自动生成即已验收"}</span></div>
    ${gateBlocking.length ? `<p>仍需处理：${gateBlocking.map((key) => escapeHTML(MARKETING_READINESS_LABELS[key] || key)).join("、")}。</p>` : ""}
    ${checklist.length ? `<ul>${checklist.map((item) => `<li><strong>${escapeHTML(item.label)}</strong><span>${escapeHTML(item.instruction)}</span></li>`).join("")}</ul>` : ""}
    <p>技术文件通过、SHA-256 通过或自动剪辑完成，都不等于品牌片通过；请播放成片后提交当前版本的最终视频审阅。</p>
  </section>`;
}

function renderMarketingConcept(project) {
  const concept = project.workflow?.video?.marketing_concept;
  if (project.track !== "marketing" || !concept?.asset_url) return "";
  const videoUrl = safeMediaUrl(concept.asset_url);
  const posterUrl = concept.poster_url ? safeMediaUrl(concept.poster_url) : "";
  return `<section class="marketing-concept-card" aria-labelledby="marketing-concept-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">本机交付 · 视觉方向样片</p><h3 id="marketing-concept-title">${escapeHTML(concept.label || "视觉方向样片")}</h3></div><span>不是供应商成片 · 不可直接发布</span></div>
    <p>${escapeHTML(concept.note || "本机概念片，用真实品牌资料和确定性字幕验证方向；正式成片仍需供应商画面与人工验收。")}</p>
    <video controls preload="metadata" poster="${posterUrl}" src="${videoUrl}" aria-label="AI 星火视觉方向样片"></video>
  </section>`;
}

function shotDurationNote(shot) {
  const video = shot.video || {};
  const planned = Number(shot.duration_seconds);
  const actual = Number(video.duration_seconds);
  if (video.status !== "ready" || !Number.isFinite(actual) || actual <= 0) return "";
  if (!Number.isFinite(planned) || planned <= 0) return "";
  const gap = planned - actual;
  if (gap <= 0.15) return "";
  return `<small class="shot-help">片段 ${actual.toFixed(2)} 秒 / 计划 ${planned} 秒，还差 ${gap.toFixed(2)} 秒：需拆成更短的镜头后重新生成再合成。</small>`;
}

function renderVideoShot(shot) {
  const image = shot.image || {};
  const video = shot.video || {};
  const imageUrl = image.asset_url ? safeMediaUrl(image.asset_url) : "";
  const videoUrl = video.asset_url ? safeMediaUrl(video.asset_url) : "";
  const reviewSheetUrl = video.review_contact_sheet_url ? safeMediaUrl(video.review_contact_sheet_url) : "";
  const reviewSamples = Array.isArray(video.review_contact_sheet_sample_percentages)
    ? video.review_contact_sheet_sample_percentages.map(Number).filter((value) => Number.isFinite(value) && value >= 0 && value <= 100)
    : [];
  const imageBusy = image.status === "generating";
  const videoBusy = ["queued", "submitting", "generating"].includes(video.status);
  const videoNeedsRecovery = ["timed_out", "stalled"].includes(video.status);
  const videoProfile = state.config?.model_profiles?.find((item) => item.id === state.config?.defaults?.video);
  const localComfyVideo = ["comfyui_ltx_i2v", "comfyui_wan_i2v"].includes(videoProfile?.adapter);
  const nativeMedia = videoProfile?.adapter === "aixinghuo_grok_video";
  const localKeyframe = String(image.asset_url || "").startsWith("/media/");
  const keyframeApproved = image.status === "ready" && Boolean(image.approved_at) && localKeyframe;
  const keyframeNeedsApproval = localComfyVideo && localKeyframe && ["ready", "review"].includes(image.status) && !image.approved_at;
  const keyframeNeedsLocalImport = localComfyVideo && Boolean(imageUrl) && !localKeyframe;
  const videoCanGenerate = !localComfyVideo || keyframeApproved;
  const imageReady = image.status === "ready" && Boolean(imageUrl);
  const videoReady = Boolean(videoUrl);
  const imageConfigured = Boolean(state.config?.image_provider_ready);
  const videoConfigured = Boolean(state.config?.video_provider_ready || state.config?.media_provider_ready);
  const details = [shot.visual_description, shot.voiceover ? `口播：${shot.voiceover}` : "", shot.screen_text ? `屏幕文字：${shot.screen_text}` : ""].filter(Boolean).join(" · ");
  return `<article class="production-shot-card">
    <header class="production-shot-heading"><div><p class="section-kicker">${escapeHTML(shot.shot_id)} · ${escapeHTML(shot.duration_seconds)} 秒 · ${escapeHTML(shot.aspect_ratio)}</p><h3>${escapeHTML(shot.purpose || shot.visual_description || "镜头")}</h3></div>
      <span class="shot-status ${videoReady ? "is-ready" : ""}">${escapeHTML(assetStatusLabel(video))}</span></header>
    ${details ? `<p class="production-shot-description">${escapeHTML(details)}</p>` : ""}
    ${shot.stale ? `<p class="shot-stale-note" role="status">镜头任务已变化；过期素材仍保留供参考，需重新生成后再使用。</p>` : ""}
    ${shot.continuity ? `<p class="production-shot-continuity"><strong>连续性：</strong>${escapeHTML(shot.continuity)}</p>` : ""}
    ${renderShotAssetAssignment(shot)}
    <details class="production-shot-prompts"><summary>查看生成提示词</summary><dl class="edit-plan-list">
      <div><dt>图片提示词</dt><dd>${escapeHTML(shot.image_prompt)}</dd></div><div><dt>视频提示词</dt><dd>${escapeHTML(shot.video_prompt)}</dd></div>
      ${shot.negative_prompt ? `<div><dt>避免项</dt><dd>${escapeHTML(shot.negative_prompt)}</dd></div>` : ""}</dl></details>
    <div class="shot-assets-grid">
      <section class="shot-asset"><h4>关键帧 <span>${escapeHTML(assetStatusLabel(image))}</span></h4>
        ${imageUrl ? `<a class="shot-image-link" href="${imageUrl}" target="_blank" rel="noreferrer"><img src="${imageUrl}" alt="${escapeHTML(shot.shot_id)} 镜头关键帧" loading="lazy" /></a>` : `<div class="shot-asset-empty">${imageBusy ? "关键帧生成中…" : "尚未生成关键帧"}</div>`}
        ${image.error ? `<p class="shot-error" role="alert">${escapeHTML(image.error)}</p>` : ""}
        ${image.stale_reason ? `<small class="shot-help">${escapeHTML(image.stale_reason)}</small>` : ""}
        ${image.status !== "pending" ? `<small class="shot-help">${image.cost == null ? "费用信息未由供应商返回" : `供应商报告费用：${escapeHTML(image.cost)}`}</small>` : ""}
        ${keyframeNeedsApproval ? `<p class="shot-review-note" role="status">请先检查上方图片。确认后才会将此版本作为当前视频参考；确认动作不会自动开始视频生成。</p><button class="button button-subtle" type="button" data-shot-action="approve-image" data-shot-id="${escapeHTML(shot.shot_id)}" ${imageBusy || videoBusy ? "disabled" : ""}>确认使用此关键帧</button>` : ""}
        ${keyframeNeedsLocalImport ? '<small class="shot-help">当前兼容的本地视频适配器不会抓取远程图片；请导入本地关键帧并人工确认。</small>' : ""}
        ${localComfyVideo ? `<label class="shot-image-import" for="shot-image-import-${escapeHTML(shot.shot_id)}"><span>导入本机关键帧</span><input id="shot-image-import-${escapeHTML(shot.shot_id)}" type="file" accept="image/png,image/jpeg,image/webp" data-shot-image-upload="${escapeHTML(shot.shot_id)}" aria-describedby="shot-image-import-help-${escapeHTML(shot.shot_id)}" ${imageBusy || videoBusy ? "disabled" : ""} /></label><small class="shot-help" id="shot-image-import-help-${escapeHTML(shot.shot_id)}">PNG / JPEG / WebP，≤20 MiB。导入会创建新版本，旧素材保留；需检查并确认后才能用于视频。</small>` : ""}
        <button class="button button-subtle" type="button" data-shot-action="image" data-shot-id="${escapeHTML(shot.shot_id)}" ${imageBusy || !imageConfigured ? "disabled" : ""}>${imageBusy ? "正在生成…" : image.status === "interrupted" ? "核对后重试关键帧" : imageReady ? "重新生成关键帧" : image.status === "failed" ? "重试关键帧" : "生成关键帧"}</button>
        ${renderAssetVersions(image)}
        ${!imageConfigured ? '<small class="shot-help">请先配置默认图像模型及 Key。</small>' : ""}
      </section>
      <section class="shot-asset"><h4>视频片段 <span>${escapeHTML(assetStatusLabel(video))}</span></h4>
        ${nativeMedia ? '<small class="shot-help">Grok 原生视频：台词/旁白进入原生音轨，屏幕文字进入画面字幕；成片后仍可人工复核和局部重做。</small>' : ""}
        ${videoUrl ? `<video class="shot-video" controls preload="metadata" src="${videoUrl}" aria-label="${escapeHTML(shot.shot_id)} 镜头视频片段"></video>` : `<div class="shot-asset-empty">${videoBusy ? "视频片段生成中…" : "尚未生成视频片段"}</div>`}
        ${reviewSheetUrl ? `<details class="video-review-sheet"><summary>多时点人工复核${reviewSamples.length ? `（${reviewSamples.map((value) => `${escapeHTML(value)}%`).join(" · ")}）` : ""}</summary><p>本机抽帧总览，仅供人工检查动作与画面连续性，不代表自动质检结论。</p><a href="${reviewSheetUrl}" target="_blank" rel="noreferrer"><img src="${reviewSheetUrl}" alt="${escapeHTML(shot.shot_id)} 视频多时点抽帧总览" loading="lazy" /></a></details>` : ""}
        ${video.error ? `<p class="shot-error" role="alert">${escapeHTML(video.error)}</p>` : ""}
        ${video.stale_reason ? `<small class="shot-help">${escapeHTML(video.stale_reason)}</small>` : ""}
        ${video.status !== "pending" ? `<small class="shot-help">${video.cost == null ? "费用信息未由供应商返回" : `供应商报告费用：${escapeHTML(video.cost)}`}</small>` : ""}
        ${video.provider_status ? `<small class="shot-help">供应商状态：${escapeHTML(video.provider_status)}${video.poll_count ? ` · 已查询 ${video.poll_count} 次${video.last_polled_at ? ` · 上次查询 ${new Date(video.last_polled_at).toLocaleTimeString()}` : ""}` : ""}</small>` : ""}
        ${video.native_audio_requested ? `<small class="shot-help">原生音轨：已请求${video.status === "ready" ? (video.has_audio ? " · 成片检测到音轨" : " · 成片未检测到音轨，请人工复核") : ""}${video.native_subtitles_requested ? " · 画面字幕：已请求" : ""}</small>` : ""}
        ${(video.quality_warnings || []).map((warning) => `<p class="quality-warning" role="status">⚠ 质检：${escapeHTML(warning)}</p>`).join("")}
        ${video.job_id ? `<small class="shot-help">本地任务：${escapeHTML(video.job_id)}</small>` : ""}
        ${video.task_id ? `<small class="shot-help">供应商任务：${escapeHTML(video.task_id)}</small>` : ""}
        ${video.source === "local_motion" ? `<small class="shot-help">来源：${escapeHTML(video.source_label || "本机动态分镜")}${video.motion ? ` · 运镜 ${escapeHTML(video.motion)}` : ""}</small>` : ""}
        ${shotDurationNote(shot)}
        ${renderAssetVersions(video)}
        <button class="button button-primary" type="button" data-shot-action="video" data-shot-id="${escapeHTML(shot.shot_id)}" ${videoBusy || !videoConfigured || !videoCanGenerate ? "disabled" : ""}>${videoBusy ? video.status === "queued" ? "后台排队中…" : video.status === "submitting" ? "正在提交…" : "视频生成中…" : ["failed", "interrupted", "stalled", "timed_out"].includes(video.status) ? "核对后重试" : videoReady ? "重新生成视频片段" : "生成视频片段"}</button>
        ${video.status === "queued" ? `<button class="button button-subtle" type="button" data-shot-action="cancel-video" data-shot-id="${escapeHTML(shot.shot_id)}">取消本地排队</button>` : ""}
        ${videoNeedsRecovery ? `<button class="button button-subtle" type="button" data-shot-action="resume-video" data-shot-id="${escapeHTML(shot.shot_id)}">继续查询供应商状态</button><small class="shot-help">仅恢复状态查询，不会重新提交生成任务。供应商任务 ID：${escapeHTML(video.task_id || "未知")}</small>` : ""}
        ${["failed", "interrupted", "stalled", "timed_out"].includes(video.status) && video.task_id ? `<button class="button button-subtle" type="button" data-shot-action="reconcile-video" data-shot-id="${escapeHTML(shot.shot_id)}">核对供应商状态（不重新提交）</button>` : ""}
        ${["submitting", "generating"].includes(video.status) ? '<small class="shot-help">供应商可能已受理任务；当前不支持将此状态显示为“已取消”。</small>' : ""}
        ${!videoConfigured ? `<small class="shot-help">${localComfyVideo ? "兼容的本地视频服务尚未就绪；请检查自定义 profile 的本地地址。" : "暂未接入视频模型；请先配置可用的外部视频模型再生成镜头片段。"}</small>` : ""}
        ${localComfyVideo && !keyframeApproved ? '<small class="shot-help">本地图生视频需要已导入本机媒体目录、经人工确认的当前关键帧。</small>' : ""}
      </section>
    </div>
    ${renderReviewPanel(state.project || {}, "clip", shot.shot_id)}
  </article>`;
}

function renderKeyframeContactSheet(shots) {
  const frames = shots.flatMap((shot) => {
    const image = shot.image || {};
    if (shot.stale || image.stale_reason || image.status !== "ready" || !image.asset_url) return [];
    const url = safeMediaUrl(image.asset_url);
    return url ? [{ shot, url }] : [];
  });
  if (!frames.length) return "";
  return `<details class="keyframe-contact-sheet">
    <summary><strong>关键帧总览</strong><span>${frames.length} / ${shots.length} 张当前可用</span></summary>
    <p>仅展示当前有效关键帧；已过期素材不计入。可并排检查人物、道具与色调连续性，点击缩略图在新标签页查看原图。</p>
    <ol class="keyframe-contact-grid" aria-label="按镜头顺序排列的当前关键帧">${frames.map(({ shot, url }) => {
      const description = shot.purpose || shot.visual_description || "关键帧";
      return `<li><figure><a href="${url}" target="_blank" rel="noreferrer" aria-label="在新标签页打开 ${escapeHTML(shot.shot_id)} 镜头关键帧">
        <img src="${url}" alt="${escapeHTML(shot.shot_id)} · ${escapeHTML(description)}" loading="lazy" /></a>
        <figcaption><strong>${escapeHTML(shot.shot_id)}</strong><span>${escapeHTML(description)}</span></figcaption></figure></li>`;
    }).join("")}</ol>
  </details>`;
}

function renderLocalAssembly(project, shots, video) {
  const ids = shots.map((shot) => shot.shot_id);
  const validOrder = (order) => Array.isArray(order) && order.length === ids.length && new Set(order).size === ids.length && ids.every((id) => order.includes(id));
  if (state.renderOrderProjectId !== project.id || !validOrder(state.renderOrderDraft)) {
    state.renderOrderProjectId = project.id;
    const saved = video.render_order;
    const suggested = video.edit_plan?.sequence;
    state.renderOrderDraft = validOrder(saved) ? [...saved] : validOrder(suggested) ? [...suggested] : [...ids];
  }
  const order = state.renderOrderDraft;
  const byId = new Map(shots.map((shot) => [shot.shot_id, shot]));
  const needsSave = !validOrder(video.render_order) || order.some((id, index) => id !== video.render_order[index]);
  const clipsReady = shots.every((shot) => shot.video?.status === "ready" && !shot.video?.stale_reason && !shot.stale && shot.video?.asset_url);
  const busy = shots.some((shot) => ["queued", "submitting", "generating"].includes(shot.video?.status));
  const finalVideo = video.final_video || {};
  const demoEvidence = project.workflow?.product_demo?.rendered_timeline || {};
  const demoEvidenceNote = demoEvidence.asset_url
    ? `真实产品证据 ${Number(demoEvidence.timeline_duration_seconds || 0).toFixed(1)} 秒 · ${Array.isArray(demoEvidence.steps) ? demoEvidence.steps.length : 0} 个步骤`
      + (finalVideo.product_demo_sfx_count ? ` · ${finalVideo.product_demo_sfx_count} 个本机提示音` : " · 当前成片未含提示音")
    : "";
  const narration = project.workflow?.narration || {};
  const narrationDefaults = narrationDefaultsForProject(project);
  const narrationShots = narration.shots || {};
  const narrationCount = Object.keys(narrationShots).length;
  const narrationIdle = narration.status !== "ready" || !narrationCount;
  const narrationOverflow = Array.isArray(narration.overflow) ? narration.overflow : [];
  const narrationSkipped = Array.isArray(narration.skipped) ? narration.skipped : [];
  const narrationNote = narrationIdle
    ? `尚未生成旁白音轨；本机中文语音推荐 ${escapeHTML(narrationDefaults.voice)} · ${narrationDefaults.rate} 字/分，不联网、不调用模型。`
    : `已生成 ${narrationCount} 镜旁白 · 本机语音 ${escapeHTML(narration.voice || "Tingting")} · 合成时自动混入`
      + (narrationOverflow.length ? ` · ${narrationOverflow.length} 镜旁白长于镜头：合成时定格末帧延长画面，台词不截断` : "")
      + (narrationSkipped.length ? ` · ${narrationSkipped.length} 镜无台词已跳过` : "");
  const finalUrl = finalVideo.asset_url ? safeMediaUrl(finalVideo.asset_url) : "";
  const brief = project.brief || {};
  const audioMode = brief.audio_mode || "voiceover_music";
  const outputAspectRatio = brief.output_aspect_ratio || "9:16";
  const outputFrameMode = brief.output_frame_mode || "pad";
  const outputPreset = brief.output_preset || "standard";
  const outputTransition = brief.output_transition || "cut";
  const productDemoPlacement = video.edit_plan?.product_demo_placement || "auto";
  const scenePlan = parseScenePlan(project.workflow?.scenes?.content || "");
  const hasSubtitleText = Boolean(scenePlan?.shots?.some((shot) => (shot.dialogue || "").trim() || shot.voiceover?.trim() || shot.screen_text?.trim()));
  const hasNarrationText = Boolean(scenePlan?.shots?.some((shot) => (shot.dialogue || "").trim() || shot.voiceover?.trim()));
  const bgmSelected = Boolean(brief.bgm_id);
  const aspectOptions = [["9:16", "9:16 · 竖屏"], ["16:9", "16:9 · 横屏"], ["1:1", "1:1 · 方形"], ["4:3", "4:3"], ["3:4", "3:4"], ["2:3", "2:3"], ["3:2", "3:2"], ["21:9", "21:9 · 宽银幕"]];
  return `<section class="local-assembly-card" aria-labelledby="local-assembly-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">本机后期</p><h3 id="local-assembly-title" tabindex="-1">最终 MP4 合成</h3></div><span>${clipsReady ? "素材齐备" : `${shots.filter((shot) => shot.video?.status === "ready").length} / ${shots.length} 段可用`}</span></div>
    ${demoEvidenceNote ? `<p class="product-demo-evidence-note" role="status">${escapeHTML(demoEvidenceNote)}</p>` : ""}
    <p>仅读取已保存的本地镜头视频；按项目画幅统一缩放并补边或裁切，使用选定的 MP4 预设后在本机合成。真实产品证据会按下方位置插入，视频生成供应商不会被调用，原片段也不会被覆盖。</p>
    <div class="assembly-settings-grid">
      <label for="assembly-aspect-ratio">输出画幅<select id="assembly-aspect-ratio">${aspectOptions.map(([value, label]) => `<option value="${value}" ${outputAspectRatio === value ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      <label for="assembly-frame-mode">素材适配<select id="assembly-frame-mode"><option value="pad" ${outputFrameMode === "pad" ? "selected" : ""}>补边适配 · 不裁切</option><option value="crop" ${outputFrameMode === "crop" ? "selected" : ""}>裁切填满 · 可能裁边</option></select></label>
      <label for="assembly-transition">镜头衔接<select id="assembly-transition"><option value="cut" ${outputTransition === "cut" ? "selected" : ""}>硬切 · 直接拼接</option><option value="dissolve" ${outputTransition === "dissolve" ? "selected" : ""}>叠化 · 交叉淡化</option><option value="fadeblack" ${outputTransition === "fadeblack" ? "selected" : ""}>淡黑 · 经黑场过渡</option></select></label>
      <label class="assembly-inline-check" for="assembly-burn-subtitles"><input id="assembly-burn-subtitles" type="checkbox" ${brief.burn_subtitles === false ? "" : "checked"}> 把字幕烧进画面（关闭后画面干净，字幕仍可下载 SRT / ASS）</label>
      <label for="assembly-preset">文件预设<select id="assembly-preset"><option value="compact" ${outputPreset === "compact" ? "selected" : ""}>紧凑 · 720p 上限</option><option value="standard" ${outputPreset === "standard" ? "selected" : ""}>标准 · 1080p 上限</option><option value="quality" ${outputPreset === "quality" ? "selected" : ""}>高质量 · 1440p 上限</option></select></label>
    </div>
    <div class="assembly-audio-grid">
      ${project.track === "marketing" ? `<label for="assembly-audio-mode">品牌片声音方案<select id="assembly-audio-mode"><option value="voiceover_music" ${audioMode === "voiceover_music" ? "selected" : ""}>旁白 + 配乐</option><option value="music_only" ${audioMode === "music_only" ? "selected" : ""}>纯配乐</option><option value="silent" ${audioMode === "silent" ? "selected" : ""}>明确静音</option></select></label>` : ""}
      <label for="assembly-bgm">背景音乐<select id="assembly-bgm">${bgmChoices(brief.bgm_id || "")}</select></label>
      <label for="assembly-bgm-volume">音乐音量 <output id="assembly-bgm-volume-value">${Math.round(Number(brief.bgm_volume ?? 0.25) * 100)}%</output><input id="assembly-bgm-volume" type="range" min="0" max="100" step="5" value="${Math.round(Number(brief.bgm_volume ?? 0.25) * 100)}"></label>
      <label class="assembly-inline-check" for="assembly-bgm-ducking"><input id="assembly-bgm-ducking" type="checkbox" ${brief.bgm_ducking === false ? "" : "checked"}> 旁白说话时自动压低音乐</label>
      <span class="assembly-bgm-actions"><button class="button button-subtle" id="assembly-bgm-upload" type="button">导入音乐</button><input id="assembly-bgm-file" type="file" accept="audio/*" hidden><button class="button button-subtle" id="assembly-bgm-delete" type="button"${brief.bgm_id ? "" : " disabled"}>删除选中</button></span>
    </div>
    <div class="assembly-audio-grid">
      <label for="assembly-sfx">环境声<select id="assembly-sfx">${sfxChoices(brief.sfx_id || "")}</select></label>
      <label for="assembly-sfx-volume">环境声音量 <output id="assembly-sfx-volume-value">${Math.round(Number(brief.sfx_volume ?? 0.35) * 100)}%</output><input id="assembly-sfx-volume" type="range" min="0" max="100" step="5" value="${Math.round(Number(brief.sfx_volume ?? 0.35) * 100)}"></label>
      <span class="assembly-bgm-actions"><button class="button button-subtle" id="assembly-sfx-upload" type="button">导入环境声</button><input id="assembly-sfx-file" type="file" accept="audio/*" hidden><button class="button button-subtle" id="assembly-sfx-delete" type="button"${brief.sfx_id ? "" : " disabled"}>删除选中</button></span>
    </div>
    ${project.track === "marketing" ? '<p class="assembly-subtitle-note">若视频模型已原生生成声音，请先试听成片，避免再叠本机 TTS；本机语音仅用于补做旁白或兼容不含原生音轨的片段。画面字幕同理，已由供应商生成时关闭“烧录字幕”，保留 SRT / ASS 便于修改。</p>' : ""}
    <div class="local-assembly-actions"><button class="button button-subtle" id="save-assembly-settings" type="button">保存合成设置</button></div>
    ${project.track === "marketing" ? `<label class="product-demo-placement" for="product-demo-placement">真实产品证据位置<select id="product-demo-placement">
      <option value="auto" ${productDemoPlacement === "auto" ? "selected" : ""}>自动：先保留开场钩子，再进入真实证据</option>
      <option value="start" ${productDemoPlacement === "start" ? "selected" : ""}>片头：直接展示产品操作</option>
      ${ids.map((id) => `<option value="before:${escapeHTML(id)}" ${productDemoPlacement === `before:${id}` ? "selected" : ""}>在 ${escapeHTML(id)} 之前展示证据</option>`).join("")}
      ${ids.map((id) => `<option value="after:${escapeHTML(id)}" ${productDemoPlacement === `after:${id}` ? "selected" : ""}>在 ${escapeHTML(id)} 之后展示证据</option>`).join("")}
    </select><small>自动模式会绕开纯片头，在问题/承诺之后插入真实录屏；显式选择会覆盖模型建议。</small></label>` : ""}
    ${hasSubtitleText ? `<div class="subtitle-downloads"><span>字幕文件（台词 + 旁白 + 屏幕文字）</span><a class="button button-subtle" href="/api/projects/${encodeURIComponent(project.id)}/subtitles.srt">下载 SRT</a><a class="button button-subtle" href="/api/projects/${encodeURIComponent(project.id)}/subtitles.ass">下载 ASS</a></div>` : '<p class="assembly-subtitle-note">已确认镜头任务没有台词、旁白或屏幕文字；补充后可下载字幕，合成时会自动烧录。</p>'}
    <div class="assembly-audio-grid narration-voice-grid">
      <label for="narration-voice">旁白音色<select id="narration-voice" ${busy ? "disabled" : ""}>${narrationVoiceChoices(narration.voice)}</select></label>
      <label for="narration-rate">语速<select id="narration-rate" ${busy ? "disabled" : ""}>${narrationRateChoices(narration.rate)}</select></label>
      <span class="assembly-bgm-actions"><button class="button button-subtle" id="preview-narration" type="button" ${busy ? "disabled" : ""}>试听第一句</button></span>
    </div>
    <div class="local-assembly-actions narration-actions"><button class="button button-subtle" id="generate-narration" type="button" ${busy ? "disabled" : ""}>${narrationIdle ? "生成旁白（本机语音）" : "重新生成旁白（本机语音）"}</button><span class="narration-note" role="status">${narrationNote}</span></div>
    <div class="local-assembly-actions contact-sheet-actions">
      <button class="button button-subtle" id="build-contact-sheet" type="button">生成联系表</button>
      <span class="narration-note" role="status" id="contact-sheet-note">把已就绪的关键帧拼成一张总览图，本机 FFmpeg 生成，不调用供应商。</span>
    </div>
    <div id="contact-sheet-preview" class="contact-sheet-preview" hidden></div>
    <ol class="render-order-list">${order.map((shotId, index) => {
      const shot = byId.get(shotId) || {};
      return `<li><span class="render-order-number">${index + 1}</span><span class="render-order-name"><strong>${escapeHTML(shotId)}</strong><small>${escapeHTML(shot.purpose || shot.visual_description || "镜头")}</small></span>
        <span class="render-order-actions"><button class="button button-subtle" type="button" data-order-move="up" data-order-shot="${escapeHTML(shotId)}" aria-label="将 ${escapeHTML(shotId)} 上移" ${index === 0 ? "disabled" : ""}>↑</button>
        <button class="button button-subtle" type="button" data-order-move="down" data-order-shot="${escapeHTML(shotId)}" aria-label="将 ${escapeHTML(shotId)} 下移" ${index === order.length - 1 ? "disabled" : ""}>↓</button></span></li>`;
    }).join("")}</ol>
    <div class="local-assembly-actions"><button class="button button-subtle" id="save-render-order" type="button" ${needsSave ? "" : "disabled"}>保存镜头顺序</button>
      <button class="button button-primary" id="assemble-final-video" type="button" ${!clipsReady || busy || needsSave ? "disabled" : ""}>本机合成最终 MP4</button></div>
    ${project.track === "marketing" ? `<div class="local-assembly-actions auto-finalize-actions">
      <button class="button button-primary" id="auto-finalize-marketing" type="button" ${!clipsReady || busy || needsSave || !bgmSelected || !hasNarrationText || audioMode !== "voiceover_music" ? "disabled" : ""}>一键生成旁白并合成</button>
      <span class="narration-note" role="status">这是兼容补做流程，会生成额外本机旁白并合成；供应商已带声音时可能重复。${!bgmSelected ? "请先导入并选择配乐。" : ""}${!hasNarrationText ? "请先在镜头计划中填写旁白。" : ""}${audioMode !== "voiceover_music" ? "请先选择“旁白 + 配乐”声音方案。" : ""}</span>
    </div>` : ""}
    ${finalVideo.transition && finalVideo.transition !== "cut" ? `<p class="assembly-subtitle-note" role="status">当前成片使用${finalVideo.transition === "dissolve" ? "叠化" : "淡黑"}转场（${escapeHTML(String(finalVideo.transition_seconds || ""))} 秒）${finalVideo.transition_note ? ` · ${escapeHTML(finalVideo.transition_note)}` : ""}；总时长与字幕时间轴保持不变。</p>` : finalVideo.transition_note ? `<p class="assembly-stale-note" role="status">${escapeHTML(finalVideo.transition_note)}</p>` : ""}
    ${finalVideo.status === "stale" ? `<p class="assembly-stale-note" role="status">${escapeHTML(finalVideo.stale_reason || "镜头素材或顺序已更改，请重新合成。")}</p>` : ""}
    ${finalUrl ? `<div class="video-preview"><video controls preload="metadata" src="${finalUrl}" aria-label="本地合成的最终视频"></video><p>${finalVideo.status === "ready" ? `本机合成 · ${escapeHTML(finalVideo.width || "")} × ${escapeHTML(finalVideo.height || "")} · ${escapeHTML(finalVideo.output_aspect_ratio || "")} · ${escapeHTML(finalVideo.preset || "标准")} · ${escapeHTML(finalVideo.duration_seconds || "")} 秒 · ${finalVideo.subtitles_burned ? `已烧录 ${escapeHTML(finalVideo.subtitle_cue_count || 0)} 条字幕 · ` : "未烧录字幕 · "}SHA-256 ${escapeHTML(finalVideo.sha256 || "")}` : "保留的旧版合成结果，仅供参考，当前镜头尚未重新合成。"}</p>${finalDurationNote(finalVideo, project.brief)}${narrationHoldNote(finalVideo)}${finalQualityNote(finalVideo)}${project.track === "marketing" && finalVideo.status === "ready" ? `<div class="marketing-audit-actions"><button class="button button-subtle" id="run-marketing-audit" type="button">检查当前成片</button><div id="marketing-audit-result" role="status" aria-live="polite"></div></div>` : ""}</div>` : ""}
    ${renderMarketingConcept(project)}
    ${finalUrl && finalVideo.status === "ready" && project.track === "marketing" ? renderMarketingPublishGate(project) : ""}
    ${finalUrl && finalVideo.status === "ready" && project.track === "marketing" ? renderMarketingCreativeChecklist(project) : ""}
    ${renderReviewPanel(project, "final_video")}
  </section>`;
}

async function buildContactSheet() {
  if (!state.project) return;
  const note = document.querySelector("#contact-sheet-note");
  const preview = document.querySelector("#contact-sheet-preview");
  const button = document.querySelector("#build-contact-sheet");
  if (button) {
    button.disabled = true;
    button.textContent = "正在拼图…";
  }
  if (note) note.textContent = "正在用本机 FFmpeg 拼接联系表…";
  try {
    const result = await api(`/api/projects/${encodeURIComponent(state.project.id)}/contact-sheet`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    if (note) {
      const missing = Array.isArray(result.missing_shot_ids) ? result.missing_shot_ids.length : 0;
      note.textContent = `已拼 ${result.tile_count} 张关键帧 · ${result.columns}×${result.rows} 网格 · ${result.width}×${result.height}`
        + (missing ? ` · ${missing} 镜还没有关键帧` : "")
        + (result.dropped ? ` · 超出上限未纳入 ${result.dropped} 张` : "");
    }
    if (preview) {
      const url = safeMediaUrl(result.asset_url);
      preview.hidden = false;
      preview.innerHTML = `<img src="${url}" alt="镜头联系表：${result.tile_count} 张关键帧" loading="lazy">`
        + `<a class="button button-subtle" href="${url}" download="contact-sheet.png">下载联系表</a>`;
    }
  } catch (error) {
    if (note) note.textContent = error.message;
    if (preview) preview.hidden = true;
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = "生成联系表";
    }
  }
}

function renderMarketingAuditResult(audit) {
  const findings = Array.isArray(audit.findings) ? audit.findings : [];
  const labels = { blocked: "阻断", review: "需复核", ready: "未发现阻断项" };
  return `<div class="marketing-audit-result is-${escapeHTML(audit.status || "review")}">
    <strong>${escapeHTML(labels[audit.status] || audit.status || "检查完成")} · ${escapeHTML(audit.score ?? "—")} 分</strong>
    ${findings.length ? `<ul>${findings.map((item) => `<li class="${item.severity === "error" ? "is-error" : "is-warning"}"><b>${escapeHTML(item.title || item.code)}</b><span>${escapeHTML(item.message || "")}</span></li>`).join("")}</ul>` : "<p>容器、分辨率、音轨、时长与黑场未发现阻断项。</p>"}
    <p>${escapeHTML(audit.disclaimer || "自动检查不判断创意质量、产品界面可读性或事实真实性，仍需人工看成片。")}</p>
  </div>`;
}

async function runMarketingAudit() {
  const button = document.querySelector("#run-marketing-audit");
  const result = document.querySelector("#marketing-audit-result");
  const finalVideo = state.project?.workflow?.video?.final_video || {};
  if (!button || !result || !finalVideo.asset_url) return;
  button.disabled = true;
  result.innerHTML = "<p>正在检查当前成片…</p>";
  try {
    const response = await api(`/api/projects/${encodeURIComponent(state.project.id)}/marketing-audit`, {
      method: "POST",
      body: JSON.stringify({ media_url: finalVideo.asset_url }),
    });
    const audit = response.workflow?.marketing_audit || {};
    state.project = response;
    result.innerHTML = renderMarketingAuditResult(audit);
  } catch (error) {
    result.innerHTML = `<p class="is-error">${escapeHTML(error.message)}</p>`;
  } finally {
    button.disabled = false;
  }
}

function renderVideoStage(project) {
  const video = project.workflow?.video || {};
  const shots = Array.isArray(video.shots) ? video.shots : [];
  if (!shots.length) {
    const legacyUrl = video.asset_url ? safeMediaUrl(video.asset_url) : "";
    return legacyUrl
      ? `<div class="video-preview"><video controls preload="metadata" src="${legacyUrl}" aria-label="旧版单段视频"></video><p>这是旧版单段视频记录，不属于本机逐镜合成结果。</p></div>`
      : `<div class="provider-placeholder"><span class="placeholder-icon" aria-hidden="true">▧</span><div><strong>暂无逐镜任务</strong><p>先完成并确认“镜头任务”，再逐镜生成关键帧和视频片段。旧项目没有结构化镜头任务时，不会自动把整份分镜误当成单镜提示词。</p></div></div>`;
  }
  const completed = shots.filter((shot) => shot.video?.status === "ready" && shot.video?.asset_url).length;
  return `<div class="video-production"><section class="edit-plan-card"><div class="scene-plan-heading"><div><p class="section-kicker">AI 剪辑方案</p><h3>镜头片段顺序与声音方向</h3></div><span>${completed} / ${shots.length} 段已生成</span></div>
    ${renderEditPlan(video.edit_plan || {}) || '<p class="record-output-empty">暂无剪辑说明。</p>'}<p class="video-no-merge-note">可在下方调整最终顺序，并使用本机 FFmpeg 合成；供应商仍只负责生成逐镜片段。</p></section>
    ${renderGenerationPreflight(video.generation_preflight)}
    ${renderContinuityReport(project.workflow?.scenes?.continuity_report)}
    ${renderKeyframeContactSheet(shots)}
    ${renderLocalAssembly(project, shots, video)}<div class="production-shot-list">${shots.map(renderVideoShot).join("")}</div></div>`;
}

function renderGenerationPreflight(preflight) {
  if (!preflight) return "";
  const waste = Number(preflight.waste_seconds) || 0;
  const ratio = Number(preflight.waste_ratio) || 0;
  if (waste < 2 || ratio < 0.25) return "";
  return `<p class="preflight-note" role="status">付费预检：${preflight.shots} 镜按模型最低 ${preflight.floor_seconds} 秒生成，共 ${preflight.billed_seconds} 秒；成片计划 ${preflight.planned_seconds} 秒，约 ${preflight.waste_seconds} 秒（${Math.round(ratio * 100)}%）会被裁掉。减少镜数或抬高单镜时长更省。</p>`;
}

async function saveShotAssetAssignments(shotId) {
  const select = workspace.querySelector(`[data-shot-assets="${CSS.escape(shotId)}"]`);
  if (!select || !state.project) return;
  const asset_ids = [...select.selectedOptions].map((option) => option.value);
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(state.project.id)}/shots/${encodeURIComponent(shotId)}/assets`, {
      method: "PUT", body: JSON.stringify({ asset_ids }),
    });
    showNotice("已保存镜头资产关联。后续生成会把所选系列资产作为文字连续性参考。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function saveRenderOrder() {
  if (!state.project) return;
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(state.project.id)}/render-order`, {
      method: "PUT", body: JSON.stringify({ shot_ids: state.renderOrderDraft }),
    });
    showNotice("已保存本地合成的镜头顺序。已有成片若使用旧顺序会标记为过期。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function narrationDefaultsForProject(project = state.project) {
  const marketing = project?.track === "marketing";
  return {
    voice: marketing
      ? narrationVoiceMeta?.marketing_default_voice || "Meijia"
      : narrationVoiceMeta?.default_voice || "Tingting",
    rate: Number(marketing
      ? narrationVoiceMeta?.marketing_default_rate || 170
      : narrationVoiceMeta?.default_rate || 180),
  };
}

function narrationVoiceChoices(current) {
  const presets = narrationVoiceMeta?.presets?.length
    ? narrationVoiceMeta.presets
    : NARRATION_VOICE_FALLBACKS.map(([voice, label]) => ({ voice, label, available: true }));
  const value = current || narrationDefaultsForProject().voice || presets[0].voice;
  const options = presets.map((preset) => `<option value="${escapeHTML(preset.voice)}" ${preset.voice === value ? "selected" : ""}${preset.available === false ? " disabled" : ""}>${escapeHTML(preset.label || preset.voice)}${preset.available === false ? " · 本机未安装" : ""}</option>`);
  if (!presets.some((preset) => preset.voice === value)) {
    options.unshift(`<option value="${escapeHTML(value)}" selected>${escapeHTML(value)}</option>`);
  }
  return options.join("");
}

function narrationRateChoices(current) {
  const defaults = narrationDefaultsForProject();
  const value = Number(current) || defaults.rate;
  const rates = [120, 150, 180, 210, 240, 270];
  if (!rates.includes(value)) rates.push(value);
  rates.sort((a, b) => a - b);
  return rates.map((rate) => `<option value="${rate}" ${rate === value ? "selected" : ""}>${rate} 字/分${rate === defaults.rate ? " · 推荐" : rate < defaults.rate ? " · 偏慢" : " · 偏快"}</option>`).join("");
}

function sfxChoices(current) {
  const tracks = Array.isArray(sfxTrackList) ? sfxTrackList : [];
  const value = current || "";
  const head = `<option value="" ${value ? "" : "selected"}>不使用环境声</option>`;
  const orphan = value && !tracks.some((track) => track.id === value)
    ? `<option value="${escapeHTML(value)}" selected>已失效的环境声（请重新选择）</option>`
    : "";
  const body = tracks.map((track) => `<option value="${escapeHTML(track.id)}" ${track.id === value ? "selected" : ""}>${escapeHTML(track.name)} · ${escapeHTML(String(Math.round(Number(track.duration_seconds) || 0)))} 秒</option>`);
  return head + orphan + body.join("");
}

function bgmChoices(current) {
  const tracks = Array.isArray(bgmTrackList) ? bgmTrackList : [];
  const value = current || "";
  const head = `<option value="" ${value ? "" : "selected"}>不使用背景音乐</option>`;
  const orphan = value && !tracks.some((track) => track.id === value)
    ? `<option value="${escapeHTML(value)}" selected>已失效的音乐（请重新选择）</option>`
    : "";
  const body = tracks.map((track) => `<option value="${escapeHTML(track.id)}" ${track.id === value ? "selected" : ""}>${escapeHTML(track.name)} · ${escapeHTML(String(Math.round(Number(track.duration_seconds) || 0)))} 秒</option>`);
  return head + orphan + body.join("");
}

function firstVoiceoverLine() {
  const plan = parseScenePlan(state.project?.workflow?.scenes?.content || "");
  const shot = (plan?.shots || []).find((item) => (item.voiceover || "").trim());
  return shot ? shot.voiceover.trim() : "";
}

async function ensureNarrationVoices() {
  if (narrationVoiceMeta) return narrationVoiceMeta;
  try {
    narrationVoiceMeta = await api("/api/narration/voices");
  } catch {
    narrationVoiceMeta = { presets: [], default_voice: "Tingting", default_rate: 180 };
  }
  return narrationVoiceMeta;
}

async function ensureBgmTracks() {
  if (bgmTrackList) return bgmTrackList;
  try {
    const payload = await api("/api/audio/bgm");
    bgmTrackList = Array.isArray(payload?.tracks) ? payload.tracks : [];
  } catch {
    bgmTrackList = [];
  }
  return bgmTrackList;
}

async function ensureSfxTracks() {
  if (sfxTrackList) return sfxTrackList;
  try {
    const payload = await api("/api/audio/sfx");
    sfxTrackList = Array.isArray(payload?.tracks) ? payload.tracks : [];
  } catch {
    sfxTrackList = [];
  }
  return sfxTrackList;
}

async function fillAudioSelects() {
  const voiceSelect = workspace.querySelector("#narration-voice");
  const bgmSelect = workspace.querySelector("#assembly-bgm");
  const sfxSelect = workspace.querySelector("#assembly-sfx");
  if (!voiceSelect && !bgmSelect && !sfxSelect) return;
  await Promise.all([ensureNarrationVoices(), ensureBgmTracks(), ensureSfxTracks()]);
  if (voiceSelect?.isConnected && narrationVoiceMeta) {
    voiceSelect.innerHTML = narrationVoiceChoices(voiceSelect.value);
  }
  if (bgmSelect?.isConnected) {
    bgmSelect.innerHTML = bgmChoices(bgmSelect.value || state.project?.brief?.bgm_id || "");
  }
  if (sfxSelect?.isConnected) {
    sfxSelect.innerHTML = sfxChoices(sfxSelect.value || state.project?.brief?.sfx_id || "");
  }
}

async function previewNarrationVoice() {
  if (!state.project) return;
  const text = firstVoiceoverLine();
  if (!text) {
    showNotice("这个项目还没有旁白台词；先在场景任务里写台词再试听。", true);
    return;
  }
  const voice = workspace.querySelector("#narration-voice")?.value || undefined;
  const rate = Number(workspace.querySelector("#narration-rate")?.value) || undefined;
  const button = workspace.querySelector("#preview-narration");
  if (button) { button.disabled = true; button.textContent = "正在合成试听…"; }
  try {
    const result = await api("/api/narration/preview", { method: "POST", body: JSON.stringify({ text, voice, rate }) });
    const audio = new Audio(result.asset_url);
    audio.play().catch(() => {});
    showNotice(`试听已生成：${result.voice} · ${result.rate} 字/分 · ${result.duration_seconds} 秒。`, false);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (button?.isConnected) { button.disabled = false; button.textContent = "试听第一句"; }
  }
}

async function uploadBgmTrack(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const button = workspace.querySelector("#assembly-bgm-upload");
  if (button) { button.disabled = true; button.textContent = "正在导入…"; }
  showNotice("正在导入背景音乐…", false);
  try {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch("/api/audio/bgm", { method: "POST", body: formData });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `导入失败（${response.status}）`);
    bgmTrackList = null;
    await ensureBgmTracks();
    showNotice(`已导入《${payload.name || file.name}》（${Math.round(Number(payload.duration_seconds) || 0)} 秒）：选中后保存合成设置，下次合成即混入。`, false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (input) input.value = "";
    if (button?.isConnected) { button.disabled = false; button.textContent = "导入音乐"; }
  }
}

async function deleteSelectedBgmTrack() {
  const id = workspace.querySelector("#assembly-bgm")?.value || "";
  if (!id) {
    showNotice("先在列表里选中一首背景音乐再删除。", true);
    return;
  }
  const confirmed = await confirmInApp({
    title: "删除这首背景音乐？",
    message: "只删除本机音乐库里的这个文件；已经合成好的成片不受影响。",
    confirmLabel: "删除",
  });
  if (!confirmed) return;
  try {
    await api(`/api/audio/bgm/${encodeURIComponent(id)}`, { method: "DELETE" });
    bgmTrackList = null;
    await ensureBgmTracks();
    showNotice("已从音乐库删除。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function uploadSfxTrack(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const button = workspace.querySelector("#assembly-sfx-upload");
  if (button) { button.disabled = true; button.textContent = "正在导入…"; }
  showNotice("正在导入环境声…", false);
  try {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch("/api/audio/sfx", { method: "POST", body: formData });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `导入失败（${response.status}）`);
    sfxTrackList = null;
    await ensureSfxTracks();
    showNotice(`已导入《${payload.name || file.name}》（${Math.round(Number(payload.duration_seconds) || 0)} 秒）：选中后保存合成设置，下次合成即铺入。`, false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (input) input.value = "";
    if (button?.isConnected) { button.disabled = false; button.textContent = "导入环境声"; }
  }
}

async function deleteSelectedSfxTrack() {
  const id = workspace.querySelector("#assembly-sfx")?.value || "";
  if (!id) {
    showNotice("先在列表里选中一个环境声再删除。", true);
    return;
  }
  const confirmed = await confirmInApp({
    title: "删除这个环境声？",
    message: "只删除本机环境声库里的这个文件；已经合成好的成片不受影响。",
    confirmLabel: "删除",
  });
  if (!confirmed) return;
  try {
    await api(`/api/audio/sfx/${encodeURIComponent(id)}`, { method: "DELETE" });
    sfxTrackList = null;
    await ensureSfxTracks();
    showNotice("已从环境声库删除。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function assemblySettingsPayload() {
  return {
    output_aspect_ratio: workspace.querySelector("#assembly-aspect-ratio")?.value || "9:16",
    output_frame_mode: workspace.querySelector("#assembly-frame-mode")?.value || "pad",
    output_preset: workspace.querySelector("#assembly-preset")?.value || "standard",
    output_transition: workspace.querySelector("#assembly-transition")?.value || "cut",
    bgm_id: workspace.querySelector("#assembly-bgm")?.value || null,
    bgm_volume: Number(workspace.querySelector("#assembly-bgm-volume")?.value ?? 25) / 100,
    audio_mode: workspace.querySelector("#assembly-audio-mode")?.value || null,
    bgm_ducking: Boolean(workspace.querySelector("#assembly-bgm-ducking")?.checked),
    sfx_id: workspace.querySelector("#assembly-sfx")?.value || null,
    sfx_volume: Number(workspace.querySelector("#assembly-sfx-volume")?.value ?? 35) / 100,
    burn_subtitles: workspace.querySelector("#assembly-burn-subtitles")?.checked !== false,
    product_demo_placement: workspace.querySelector("#product-demo-placement")?.value || "auto",
  };
}

async function saveAssemblySettings() {
  if (!state.project) return;
  const payload = assemblySettingsPayload();
  const button = workspace.querySelector("#save-assembly-settings");
  if (button) { button.disabled = true; button.textContent = "正在保存…"; }
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(state.project.id)}/assembly-settings`, {
      method: "PUT", body: JSON.stringify(payload),
    });
    showNotice("合成设置已保存（画幅、适配方式、文件预设、转场、声音方案、字幕烧录、背景音乐与环境声）。声音方案同步到脚本生成与质检；实际音轨由旁白、背景音乐和环境声设置决定。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
    if (button?.isConnected) { button.disabled = false; button.textContent = "保存合成设置"; }
  }
}

async function autoFinalizeMarketingVideo() {
  if (!state.project) return;
  const confirmed = await confirmInApp({
    title: "一键生成旁白并合成品牌片？",
    message: "保存当前设置后，使用 macOS 本机语音朗读逐镜旁白、混入已选配乐，并在本机用 FFmpeg 生成一个新 MP4。不会调用音视频模型、覆盖镜头素材或删除旧成片。",
    confirmLabel: "开始本机处理",
  });
  if (!confirmed) return;
  const projectId = state.project.id;
  const button = workspace.querySelector("#auto-finalize-marketing");
  if (button) { button.disabled = true; button.textContent = "正在生成旁白并合成…"; }
  showNotice("正在本机生成旁白并混音合成；旧成片与原始镜头会保留。", false);
  try {
    const payload = {
      ...assemblySettingsPayload(),
      voice: workspace.querySelector("#narration-voice")?.value || undefined,
      rate: Number(workspace.querySelector("#narration-rate")?.value) || undefined,
    };
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}/marketing-finalize`, {
      method: "POST", body: JSON.stringify(payload),
    });
    await refreshProjects();
    showNotice("旁白与已选配乐已在本机合成完成；请试听并人工复核创意与声音效果。", false);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (state.project?.id === projectId) renderProject();
  }
}

async function assembleFinalVideo() {
  if (!state.project) return;
  const confirmed = await confirmInApp({
    title: "在本机合成最终 MP4？",
    message: "仅使用项目中已保存的本地镜头片段。会在本机运行 FFmpeg、创建一个新文件，不覆盖镜头，也不会调用媒体供应商。",
    confirmLabel: "开始本机合成",
  });
  if (!confirmed) return;
  const projectId = state.project.id;
  const button = workspace.querySelector("#assemble-final-video");
  if (button) { button.disabled = true; button.textContent = "正在本机合成…"; }
  showNotice("正在本机合成视频；原始镜头片段不会修改。", false);
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}/assemble`, { method: "POST" });
    await refreshProjects();
    showNotice("本机合成完成。最终 MP4 已保存为新的本地媒体文件，仍需人工审核。", false);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (state.project?.id === projectId) renderProject();
  }
}

async function generateNarrationAudio() {
  if (!state.project) return;
  const confirmed = await confirmInApp({
    title: "用本机语音生成旁白？",
    message: "读取每镜旁白台词，调用 macOS 本机 say 合成语音并保存为本地音频；不联网、不调用模型，也不修改镜头片段。",
    confirmLabel: "开始生成旁白",
  });
  if (!confirmed) return;
  const projectId = state.project.id;
  const button = workspace.querySelector("#generate-narration");
  if (button) { button.disabled = true; button.textContent = "正在生成旁白…"; }
  showNotice("正在用本机语音合成旁白…", false);
  try {
    const voice = workspace.querySelector("#narration-voice")?.value || undefined;
    const rate = Number(workspace.querySelector("#narration-rate")?.value) || undefined;
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}/narration`, {
      method: "POST", body: JSON.stringify({ voice, rate }),
    });
    await refreshProjects();
    showNotice("旁白已生成；重新合成即可把旁白混入成片。", false);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (state.project?.id === projectId) renderProject();
  }
}

function statusLabel(item, index, activeIndex) {
  if (item.status === "approved") return "已确认";
  if (item.status === "ready") return "待确认";
  if (item.status === "stale") return "内容已过期";
  return index === activeIndex ? "待生成" : "未解锁";
}

function renderRevisionHistory(item) {
  const revisions = Array.isArray(item.revisions) ? item.revisions : [];
  if (!revisions.length) return "";
  return `<details class="stage-revision-history"><summary>历史草稿（${revisions.length}）</summary><ol>${revisions.map((revision, index) => `
    <li><span>${escapeHTML(recordDate(revision.archived_at))} · ${escapeHTML(revision.reason || "旧版")}</span>
      <div class="stage-footer-actions"><button class="button button-subtle" type="button" data-revision-index="${index}">载入编辑区</button>
        <button class="button button-subtle" type="button" data-revision-restore="${escapeHTML(revision.revision_id || "")}">恢复为当前版本</button></div></li>`).join("")}</ol></details>`;
}

function newCanvasCard(index) {
  const used = new Set((state.canvasDraft || []).map((card) => card.shot_id));
  let number = index + 1;
  while (used.has(`S${String(number).padStart(2, "0")}`)) number += 1;
  const makeId = globalThis.crypto?.randomUUID?.bind(globalThis.crypto);
  return {
    id: makeId ? makeId() : `shot-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`,
    shot_id: `S${String(number).padStart(2, "0")}`,
    title: `镜头 ${String(number).padStart(2, "0")}`,
    duration_seconds: 5,
    purpose: "",
    visual_description: "",
    camera: "",
    voiceover: "",
    screen_text: "",
    transition: "",
    continuity: "",
  };
}

function normalizeCanvasCards(cards) {
  if (!Array.isArray(cards)) return [];
  return cards.slice(0, 24).map((card, index) => ({
    ...newCanvasCard(index),
    ...(card && typeof card === "object" ? card : {}),
    id: typeof card?.id === "string" ? card.id : `shot-import-${index + 1}`,
    shot_id: typeof card?.shot_id === "string" ? card.shot_id : `S${String(index + 1).padStart(2, "0")}`,
    title: typeof card?.title === "string" ? card.title : `镜头 ${String(index + 1).padStart(2, "0")}`,
    duration_seconds: Number.isInteger(Number(card?.duration_seconds)) ? Number(card.duration_seconds) : 5,
    purpose: typeof card?.purpose === "string" ? card.purpose : "",
    visual_description: typeof card?.visual_description === "string" ? card.visual_description : "",
    camera: typeof card?.camera === "string" ? card.camera : "",
    voiceover: typeof card?.voiceover === "string" ? card.voiceover : "",
    screen_text: typeof card?.screen_text === "string" ? card.screen_text : "",
    transition: typeof card?.transition === "string" ? card.transition : "",
    continuity: typeof card?.continuity === "string" ? card.continuity : "",
  }));
}

function openStoryboardCanvas() {
  if (!state.project || state.project.mode !== "workflow") return;
  state.canvasReturnMode = state.viewMode === "production-canvas" ? "production-canvas" : "workflow";
  state.canvasReturnStage = state.viewStage || state.project.active_stage;
  const board = state.project.storyboard_canvas || {};
  state.canvasProjectId = state.project.id;
  state.canvasDraft = normalizeCanvasCards(board.cards);
  state.canvasUpdatedAt = state.project.updated_at;
  state.canvasSavedSnapshot = JSON.stringify(state.canvasDraft);
  state.canvasRevision = 0;
  state.canvasSavedRevision = 0;
  state.canvasSaveError = "";
  state.canvasConflictProject = null;
  renderStoryboardCanvas();
}

function renderStoryboardCanvas() {
  const project = state.project;
  if (!project || project.id !== state.canvasProjectId) return;
  state.viewMode = "canvas";
  workspace.classList.remove("chat-workspace");
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = false;
  viewToggle.disabled = false;
  const canvasBackLabel = state.canvasReturnMode === "production-canvas" ? "返回2D制作预演" : "返回创作流程";
  viewToggle.textContent = canvasBackLabel;
  document.querySelector("#top-title").textContent = `镜头画布 · ${project.title}`;
  syncModelControl();

  const cards = state.canvasDraft || [];
  const totalDuration = cards.reduce((sum, card) => sum + (Number(card.duration_seconds) || 0), 0);
  const cardMarkup = cards.map((card, index) => {
    const id = `canvas-card-${index}`;
    const field = (name, label, { textarea = false, rows = 2, maxLength = 1200, required = false } = {}) => {
      const inputId = `${id}-${name}`;
      const common = `id="${inputId}" data-canvas-field="${name}" data-card-index="${index}" maxlength="${maxLength}" ${name === "shot_id" ? 'pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,39}"' : ""} ${required ? "required" : ""}`;
      return `<label class="canvas-field" for="${inputId}"><span>${label}</span>${textarea
        ? `<textarea ${common} rows="${rows}">${escapeHTML(card[name] ?? "")}</textarea>`
        : `<input ${common} type="text" value="${escapeHTML(card[name] ?? "")}" />`}</label>`;
    };
    return `<li class="canvas-card-item" data-canvas-card data-card-index="${index}">
      <article class="canvas-card">
        <header class="canvas-card-heading"><div><span class="canvas-shot-number">${String(index + 1).padStart(2, "0")}</span><strong>${escapeHTML(card.shot_id)}</strong></div>
          <div class="canvas-card-actions">
            <button class="button button-subtle canvas-icon-button" type="button" data-canvas-action="up" aria-label="将镜头 ${escapeHTML(card.shot_id)} 上移" ${index === 0 ? "disabled" : ""}>↑</button>
            <button class="button button-subtle canvas-icon-button" type="button" data-canvas-action="down" aria-label="将镜头 ${escapeHTML(card.shot_id)} 下移" ${index === cards.length - 1 ? "disabled" : ""}>↓</button>
            <button class="button button-subtle canvas-icon-button" type="button" data-canvas-action="remove" aria-label="删除镜头 ${escapeHTML(card.shot_id)}">×</button>
          </div>
        </header>
        <div class="canvas-card-fields">
          ${field("shot_id", "镜头编号", { maxLength: 40, required: true })}
          ${field("title", "镜头标题", { maxLength: 120 })}
          <label class="canvas-field" for="${id}-duration_seconds"><span>时长（秒，4–12）</span><input id="${id}-duration_seconds" data-canvas-field="duration_seconds" data-card-index="${index}" type="number" min="4" max="12" step="1" value="${escapeHTML(card.duration_seconds)}" required /></label>
          ${field("purpose", "叙事目的", { textarea: true, maxLength: 500 })}
          ${field("visual_description", "画面描述", { textarea: true, rows: 3, maxLength: 2000 })}
          ${field("camera", "镜头 / 运镜", { textarea: true, maxLength: 500 })}
          ${field("voiceover", "对白 / 旁白", { textarea: true, maxLength: 1200 })}
          ${field("screen_text", "屏幕文字", { maxLength: 500 })}
          ${field("transition", "转场", { maxLength: 300 })}
          ${field("continuity", "连续性备注", { textarea: true, maxLength: 1200 })}
        </div>
      </article>
    </li>`;
  }).join("");

  workspace.innerHTML = `<section class="storyboard-canvas-screen" aria-labelledby="canvas-title">
    <header class="canvas-page-heading"><div><p class="section-kicker">手工制作 · 本地保存 · 不调用模型</p><h1 id="canvas-title">镜头画布</h1>
      <p>直接拆镜、写画面和对白，再用上移 / 下移调整顺序。内容保存到当前项目，可导出 Markdown 交接；不请求文本、图片或视频生成服务。</p></div>
      <div class="canvas-page-actions"><button class="button button-subtle" type="button" data-canvas-back>${escapeHTML(canvasBackLabel)}</button>
        <button class="button button-subtle" type="button" data-open-production-canvas>制作总览</button>
        <button class="button button-subtle" id="export-canvas-markdown" type="button" ${cards.length ? "" : "disabled"}>下载分镜 Markdown</button>
        <button class="button button-primary" id="add-canvas-shot" type="button" ${cards.length >= 24 ? "disabled" : ""}>＋ 添加镜头</button></div>
    </header>
    <div class="canvas-summary" aria-label="画布统计"><span><strong id="canvas-shot-count">${cards.length}</strong> / 24 个镜头</span><span>预计总时长 <strong id="canvas-total-duration">${totalDuration}</strong> 秒</span><span>单镜计划时长 1–12 秒</span></div>
    <div class="canvas-save-row"><p id="canvas-save-status" role="status" aria-live="polite">${state.canvasSaveError ? escapeHTML(state.canvasSaveError) : state.canvasSavedRevision === state.canvasRevision ? "已保存到当前项目" : "有未保存的修改"}</p>
      <div class="canvas-save-actions"><button class="button button-subtle" id="canvas-retry-save" type="button" hidden>重试保存</button>
        <button class="button button-subtle" id="canvas-load-server" type="button" hidden>载入服务器版本</button>
        <button class="button button-subtle" id="canvas-overwrite-server" type="button" hidden>用本地版本覆盖</button>
        <button class="button button-subtle" id="canvas-save-now" type="button" ${state.canvasSavedRevision === state.canvasRevision ? "disabled" : ""}>立即保存</button></div>
    </div>
    ${cards.length ? `<ol class="storyboard-canvas-grid" aria-label="按剪辑顺序排列的镜头卡片">${cardMarkup}</ol>` : `<div class="canvas-empty"><span aria-hidden="true">＋</span><h2>从第一个镜头开始</h2><p>不需要先配置模型。添加一张卡片，手动写下画面、镜头运动、对白或屏幕文字。</p><button class="button button-primary" type="button" data-canvas-empty-add>添加第一个镜头</button></div>`}
    <p class="canvas-footnote">这是人工编排用的 2D 分镜板，不会自动生成媒体或替代人工审核。镜头数量最多 24 个；画面文字会按普通文本保存和导出。</p>
  </section>`;
  bindStoryboardCanvasEvents();
  updateCanvasSaveStatus();
}

function canvasIsDirty() {
  return state.canvasRevision !== state.canvasSavedRevision;
}

function updateCanvasSaveStatus() {
  const status = workspace.querySelector("#canvas-save-status");
  if (!status) return;
  const retry = workspace.querySelector("#canvas-retry-save");
  const loadServer = workspace.querySelector("#canvas-load-server");
  const overwrite = workspace.querySelector("#canvas-overwrite-server");
  const saveNow = workspace.querySelector("#canvas-save-now");
  const dirty = canvasIsDirty();
  if (state.canvasConflictProject) {
    status.textContent = "另一处已修改画布；当前本地编辑仍保留，但尚未覆盖服务器版本。请先载入服务器版本，或明确选择用本地版本覆盖。";
  } else if (state.canvasSaveError) {
    status.textContent = `保存失败：${state.canvasSaveError}`;
  } else if (state.canvasSaveInFlight) {
    status.textContent = "正在保存到本地项目…";
  } else if (dirty) {
    status.textContent = "有未保存的修改；正在自动保存。";
  } else {
    status.textContent = "已保存到当前项目。";
  }
  if (retry) retry.hidden = !state.canvasSaveError || Boolean(state.canvasConflictProject);
  if (loadServer) loadServer.hidden = !state.canvasConflictProject;
  if (overwrite) overwrite.hidden = !state.canvasConflictProject;
  if (saveNow) saveNow.disabled = !dirty || state.canvasSaveInFlight || Boolean(state.canvasConflictProject);
}

function scheduleCanvasSave(delay = 650) {
  if (state.canvasConflictProject) return;
  if (state.canvasSaveTimer) clearTimeout(state.canvasSaveTimer);
  state.canvasSaveTimer = setTimeout(() => {
    state.canvasSaveTimer = null;
    saveStoryboardCanvas();
  }, delay);
  updateCanvasSaveStatus();
}

function markCanvasDirty() {
  state.canvasRevision += 1;
  state.canvasSaveError = "";
  updateCanvasSaveStatus();
  scheduleCanvasSave();
}

async function saveStoryboardCanvas() {
  if (state.canvasSaveTimer) {
    clearTimeout(state.canvasSaveTimer);
    state.canvasSaveTimer = null;
  }
  if (!state.canvasProjectId || !state.project) return false;
  if (!canvasIsDirty()) return true;
  if (state.canvasConflictProject) return false;
  if (state.canvasSaveInFlight) {
    state.canvasSaveQueued = true;
    return false;
  }
  const invalidField = [...workspace.querySelectorAll("[data-canvas-field]")].find((field) => !field.checkValidity());
  if (invalidField) {
    state.canvasSaveError = "请先修正画布字段中的无效值。";
    updateCanvasSaveStatus();
    invalidField.reportValidity();
    invalidField.focus();
    return false;
  }

  const projectId = state.canvasProjectId;
  const expectedUpdatedAt = state.canvasUpdatedAt || state.project.updated_at;
  const revision = state.canvasRevision;
  const cards = JSON.parse(JSON.stringify(state.canvasDraft));
  state.canvasSaveInFlight = true;
  state.canvasSaveQueued = false;
  updateCanvasSaveStatus();
  try {
    const saved = await api(`/api/projects/${encodeURIComponent(projectId)}/storyboard-canvas`, {
      method: "PUT",
      body: JSON.stringify({ expected_updated_at: expectedUpdatedAt, cards }),
    });
    if (state.canvasProjectId === projectId) {
      state.canvasUpdatedAt = saved.updated_at;
      state.canvasSavedSnapshot = JSON.stringify(saved.storyboard_canvas?.cards || cards);
      state.canvasSavedRevision = revision;
      state.canvasSaveError = "";
      state.canvasConflictProject = null;
      if (state.project?.id === projectId) {
        state.project.updated_at = saved.updated_at;
        state.project.storyboard_canvas = saved.storyboard_canvas;
      }
    }
  } catch (error) {
    if (error.status === 409 && state.canvasProjectId === projectId) {
      try {
        const latest = await api(`/api/projects/${encodeURIComponent(projectId)}`);
        const latestCards = normalizeCanvasCards(latest.storyboard_canvas?.cards);
        if (JSON.stringify(latestCards) === state.canvasSavedSnapshot) {
          state.canvasUpdatedAt = latest.updated_at;
          if (state.project?.id === projectId) state.project.updated_at = latest.updated_at;
          state.canvasSaveError = "";
          state.canvasSaveQueued = true;
        } else {
          state.canvasConflictProject = latest;
          state.canvasSaveError = "";
        }
      } catch (refreshError) {
        state.canvasSaveError = refreshError.message || error.message;
      }
    } else if (state.canvasProjectId === projectId) {
      state.canvasSaveError = error.message;
    }
  } finally {
    state.canvasSaveInFlight = false;
    if (state.canvasProjectId === projectId) updateCanvasSaveStatus();
    const needsSave = state.canvasProjectId === projectId && canvasIsDirty() && !state.canvasConflictProject;
    const queued = state.canvasSaveQueued;
    state.canvasSaveQueued = false;
    if (needsSave && !state.canvasSaveError && (queued || state.canvasSavedRevision !== state.canvasRevision)) scheduleCanvasSave(queued ? 0 : 650);
  }
  return state.canvasProjectId !== projectId || !canvasIsDirty();
}

async function resolveCanvasConflict(action) {
  const latest = state.canvasConflictProject;
  if (!latest || state.canvasProjectId !== latest.id) return;
  if (action === "load") {
    const confirmed = await confirmInApp({
      title: "载入服务器画布并放弃本地修改？",
      message: "当前页面里未保存的镜头内容将被服务器版本替换。若要保留当前版本，请先下载 Markdown。",
      confirmLabel: "载入服务器版本",
    });
    if (!confirmed) return;
    state.project = latest;
    state.canvasDraft = normalizeCanvasCards(latest.storyboard_canvas?.cards);
    state.canvasUpdatedAt = latest.updated_at;
    state.canvasSavedSnapshot = JSON.stringify(state.canvasDraft);
    state.canvasRevision = 0;
    state.canvasSavedRevision = 0;
    state.canvasConflictProject = null;
    state.canvasSaveError = "";
    renderStoryboardCanvas();
    return;
  }
  const confirmed = await confirmInApp({
    title: "覆盖服务器上的分镜画布？",
    message: "服务器画布将被当前页面的本地编辑替换；镜头内容不会合并。",
    confirmLabel: "覆盖服务器画布",
  });
  if (!confirmed) return;
  state.canvasUpdatedAt = latest.updated_at;
  if (state.project?.id === latest.id) state.project.updated_at = latest.updated_at;
  state.canvasConflictProject = null;
  state.canvasSaveError = "";
  scheduleCanvasSave(0);
}

function escapeCanvasMarkdown(value) {
  const replacements = {
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\\": "\\\\", "`": "\\`", "*": "\\*",
    "_": "\\_", "{": "\\{", "}": "\\}", "[": "\\[", "]": "\\]", "(": "\\(", ")": "\\)",
    "#": "\\#", "+": "\\+", "-": "\\-", ".": "\\.", "!": "\\!", "|": "\\|", "~": "\\~",
  };
  return Array.from(String(value ?? "").replace(/\r\n?/g, "\n"), (character) => replacements[character] ?? character).join("");
}

function downloadStoryboardCanvas() {
  const cards = state.canvasDraft || [];
  if (!cards.length) return;
  const title = escapeCanvasMarkdown(state.project?.title || "未命名项目");
  const lines = [`# ${title} · 手工分镜`, "", `> ${cards.length} 个镜头 · 预计 ${cards.reduce((sum, card) => sum + Number(card.duration_seconds || 0), 0)} 秒 · 本地手工编排，未调用模型`, ""];
  const labels = [
    ["叙事目的", "purpose"], ["画面描述", "visual_description"], ["镜头 / 运镜", "camera"],
    ["对白 / 旁白", "voiceover"], ["屏幕文字", "screen_text"], ["转场", "transition"], ["连续性备注", "continuity"],
  ];
  cards.forEach((card, index) => {
    const shotId = escapeCanvasMarkdown(card.shot_id || `S${String(index + 1).padStart(2, "0")}`);
    const shotTitle = escapeCanvasMarkdown(card.title || "未命名镜头");
    lines.push(`## ${String(index + 1).padStart(2, "0")} · ${shotId} · ${shotTitle}`, "", `- 时长：${card.duration_seconds} 秒`);
    for (const [label, key] of labels) {
      const value = String(card[key] || "").trim();
      if (!value) continue;
      lines.push(`- ${label}：`, "");
      for (const line of escapeCanvasMarkdown(value).split("\n")) lines.push(line ? `> ${line}` : ">");
      lines.push("");
    }
    lines.push("");
  });
  const filename = (state.project?.title || "storyboard").replace(/[\\/:*?"<>|\s]+/g, "-").slice(0, 60) || "storyboard";
  const url = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${filename}-storyboard.md`;
  link.click();
  URL.revokeObjectURL(url);
}

function bindStoryboardCanvasEvents() {
  workspace.querySelectorAll("[data-canvas-field]").forEach((field) => {
    field.addEventListener("input", () => {
      const index = Number(field.dataset.cardIndex);
      const card = state.canvasDraft[index];
      if (!card) return;
      card[field.dataset.canvasField] = field.dataset.canvasField === "duration_seconds" ? Number(field.value) : field.value;
      const heading = field.closest("[data-canvas-card]")?.querySelector(".canvas-card-heading strong");
      if (heading && field.dataset.canvasField === "shot_id") heading.textContent = field.value;
      updateCanvasTotals();
      markCanvasDirty();
    });
  });
  workspace.querySelectorAll("[data-canvas-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const item = button.closest("[data-canvas-card]");
      const index = Number(item?.dataset.cardIndex);
      if (!Number.isInteger(index) || !state.canvasDraft[index]) return;
      const action = button.dataset.canvasAction;
      const card = state.canvasDraft[index];
      let focusIndex = index;
      if (action === "remove") {
        const confirmed = await confirmInApp({
          title: `删除镜头 ${card.shot_id}？`,
          message: "此卡片会从分镜画布中移除；已下载的 Markdown 文件不会改变。",
          confirmLabel: "删除镜头",
        });
        if (!confirmed) return;
        state.canvasDraft.splice(index, 1);
        focusIndex = Math.min(index, state.canvasDraft.length - 1);
      } else {
        const next = index + (action === "up" ? -1 : 1);
        if (next < 0 || next >= state.canvasDraft.length) return;
        [state.canvasDraft[index], state.canvasDraft[next]] = [state.canvasDraft[next], state.canvasDraft[index]];
        focusIndex = next;
      }
      markCanvasDirty();
      renderStoryboardCanvas();
      if (focusIndex >= 0) workspace.querySelector(`[data-canvas-card][data-card-index="${focusIndex}"] input[data-canvas-field="shot_id"]`)?.focus();
    });
  });
  const addCard = () => {
    if (state.canvasDraft.length >= 24) return;
    const card = newCanvasCard(state.canvasDraft.length);
    state.canvasDraft.push(card);
    markCanvasDirty();
    renderStoryboardCanvas();
    workspace.querySelector(`[data-canvas-card][data-card-index="${state.canvasDraft.length - 1}"] input[data-canvas-field="title"]`)?.focus();
  };
  workspace.querySelectorAll("#add-canvas-shot, [data-canvas-empty-add]").forEach((button) => button.addEventListener("click", addCard));
  workspace.querySelector("[data-canvas-back]")?.addEventListener("click", returnFromStoryboardCanvas);
  workspace.querySelector("[data-open-production-canvas]")?.addEventListener("click", openProductionCanvas);
  workspace.querySelector("#export-canvas-markdown")?.addEventListener("click", downloadStoryboardCanvas);
  workspace.querySelector("#canvas-save-now")?.addEventListener("click", saveStoryboardCanvas);
  workspace.querySelector("#canvas-retry-save")?.addEventListener("click", saveStoryboardCanvas);
  workspace.querySelector("#canvas-load-server")?.addEventListener("click", () => resolveCanvasConflict("load"));
  workspace.querySelector("#canvas-overwrite-server")?.addEventListener("click", () => resolveCanvasConflict("overwrite"));
}

async function returnFromStoryboardCanvas() {
  if (!(await saveStoryboardCanvas()) && canvasIsDirty()) return false;
  if (state.canvasReturnMode === "production-canvas") {
    renderProductionCanvas(state.project);
    return true;
  }
  state.viewStage = state.canvasReturnStage || state.project?.active_stage;
  renderProject();
  workspace.querySelector("#stage-title")?.focus();
  return true;
}

function updateCanvasTotals() {
  const count = workspace.querySelector("#canvas-shot-count");
  const duration = workspace.querySelector("#canvas-total-duration");
  if (count) count.textContent = String(state.canvasDraft.length);
  if (duration) duration.textContent = String(state.canvasDraft.reduce((sum, card) => sum + (Number(card.duration_seconds) || 0), 0));
  const add = workspace.querySelector("#add-canvas-shot");
  if (add) add.disabled = state.canvasDraft.length >= 24;
}

function productionCanvasStageClass(item, stageId, activeIndex) {
  if (item?.status === "approved") return "complete";
  if (item?.status === "ready") return "current";
  if (item?.status === "stale") return "stale";
  const index = state.config.stages.findIndex((stage) => stage.id === stageId);
  return index >= 0 && index <= activeIndex ? "current" : "waiting";
}

function productionCanvasStageButton(stageId, label, { disabled = false, focus = "", primary = false } = {}) {
  return `<button class="button ${primary ? "button-primary" : "button-subtle"}" type="button" data-production-stage="${escapeHTML(stageId)}" ${focus ? `data-production-focus="${escapeHTML(focus)}"` : ""} ${disabled ? "disabled" : ""}>${escapeHTML(label)}</button>`;
}

function productionCanvasStep({ number, title, status, summary, stateClass, actions }) {
  const validState = ["complete", "current", "stale", "waiting", "available"].includes(stateClass) ? stateClass : "waiting";
  return `<li class="production-flow-step is-${validState}"><article class="production-flow-node">
    <div class="production-flow-meta"><span class="production-flow-number">${String(number).padStart(2, "0")}</span><span class="production-flow-status">${escapeHTML(status)}</span></div>
    <h3>${escapeHTML(title)}</h3><p>${escapeHTML(summary)}</p><div class="production-flow-actions">${actions}</div>
  </article></li>`;
}

function renderProductionShotPreview(shot, index, manualCards, videoShots) {
  const shotId = String(shot.shot_id || `S${String(index + 1).padStart(2, "0")}`);
  const manual = manualCards.find((card) => card.shot_id === shotId) || {};
  const asset = videoShots.find((item) => item.shot_id === shotId) || shot;
  const title = manual.title || shot.purpose || `镜头 ${shotId}`;
  const description = manual.visual_description || shot.visual_description || manual.purpose || shot.purpose || "尚未填写画面描述。";
  const duration = Number(shot.duration_seconds || manual.duration_seconds || 0);
  const imageStatus = asset.image ? assetStatusLabel(asset.image) : "待生成";
  const videoStatus = asset.video ? assetStatusLabel(asset.video) : "待生成";
  return `<li class="production-shot-card"><div class="production-shot-frame" aria-hidden="true"><span>${escapeHTML(shotId)}</span><span>${duration ? `${escapeHTML(duration)} 秒` : "时长待定"}</span><i></i><b></b></div>
    <div class="production-shot-copy"><p class="section-kicker">镜头 ${String(index + 1).padStart(2, "0")}</p><h3>${escapeHTML(title)}</h3><p>${escapeHTML(description)}</p>
      <div class="production-shot-status"><span>关键帧 · ${escapeHTML(imageStatus)}</span><span>片段 · ${escapeHTML(videoStatus)}</span></div></div></li>`;
}

function renderProductionCanvas(project) {
  if (!project || project.mode !== "workflow") return;
  state.viewMode = "production-canvas";
  workspace.classList.remove("chat-workspace");
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = false;
  viewToggle.disabled = false;
  viewToggle.textContent = "返回创作流程";
  document.querySelector("#top-title").textContent = `2D 制作预演 · ${project.title}`;
  syncModelControl();

  const workflow = project.workflow || {};
  const brief = project.brief || {};
  const activeIndex = state.config.stages.findIndex((stage) => stage.id === project.active_stage);
  const unlocked = (stageId) => {
    const index = state.config.stages.findIndex((stage) => stage.id === stageId);
    return index >= 0 && index <= activeIndex;
  };
  const script = workflow.script || {};
  const prompt = workflow.prompt || {};
  const storyboard = workflow.storyboard || {};
  const scenes = workflow.scenes || {};
  const video = workflow.video || {};
  const videoShots = Array.isArray(video.shots) ? video.shots : [];
  const scenePlan = parseScenePlan(scenes.content || "");
  const sceneShots = scenePlan?.shots || [];
  const manualCards = Array.isArray(project.storyboard_canvas?.cards) ? project.storyboard_canvas.cards : [];
  const subtitleShotCount = sceneShots.filter((shot) => String(shot.voiceover || "").trim() || String(shot.screen_text || "").trim()).length;
  const imagesReady = videoShots.filter((shot) => shot.image?.status === "ready" && shot.image?.asset_url).length;
  const videosReady = videoShots.filter((shot) => shot.video?.status === "ready" && shot.video?.asset_url).length;
  const finalVideo = video.final_video || {};
  const finalReady = finalVideo.status === "ready" && Boolean(finalVideo.asset_url);
  const assetTarget = videoShots.length ? "video" : "scenes";
  const assetTargetLabel = videoShots.length ? "查看逐镜素材" : "准备镜头任务";
  const projectSummary = [brief.product, brief.platform, brief.duration_seconds ? `${brief.duration_seconds} 秒` : "", brief.style].filter(Boolean).join(" · ");
  const sceneSummary = `视觉设定：${productionStageStatus(project, "prompt")} · 分镜：${productionStageStatus(project, "storyboard")} · 镜头任务：${productionStageStatus(project, "scenes")}`;
  const assetSummary = videoShots.length
    ? `${videoShots.length} 个镜头 · 关键帧 ${imagesReady}/${videoShots.length} · 视频片段 ${videosReady}/${videoShots.length}`
    : sceneShots.length ? `${sceneShots.length} 个镜头任务已记录，尚未生成逐镜素材` : "确认镜头任务后，可逐镜准备关键帧和视频片段";
  const editStatus = finalReady ? "最终成片已就绪" : finalVideo.status === "stale" ? "最终成片需重新合成" : videosReady ? "素材可用于本机合成" : "等待逐镜视频片段";
  const editSummary = `${editStatus} · ${subtitleShotCount ? `${subtitleShotCount} 个镜头含口播或屏幕文字` : "当前镜头任务没有字幕文本"}`;
  const steps = [
    productionCanvasStep({ number: 1, title: "项目设定", status: "已建立", summary: projectSummary || project.title || "创作目标已保存", stateClass: "complete", actions: productionCanvasStageButton("script", "继续到脚本", { primary: true }) }),
    productionCanvasStep({ number: 2, title: "脚本", status: productionStageStatus(project, "script"), summary: script.content ? `当前稿件约 ${script.content.length} 字，可回到工作流继续编辑和审阅。` : "从项目目标开始起草，并在进入分镜前确认内容。", stateClass: productionCanvasStageClass(script, "script", activeIndex), actions: productionCanvasStageButton("script", script.content ? "查看 / 编辑脚本" : "打开脚本步骤", { disabled: !unlocked("script") }) }),
    productionCanvasStep({ number: 3, title: "分镜预演", status: productionStageStatus(project, "storyboard"), summary: `${sceneSummary} · 手工画布 ${manualCards.length} 镜`, stateClass: productionCanvasStageClass(storyboard, "storyboard", activeIndex), actions: `${productionCanvasStageButton("storyboard", "打开分镜步骤", { disabled: !unlocked("storyboard") })}<button class="button button-subtle" type="button" data-open-manual-storyboard>打开手工分镜</button>` }),
    productionCanvasStep({ number: 4, title: "逐镜素材", status: videoShots.length ? `${videosReady}/${videoShots.length} 段视频片段` : productionStageStatus(project, "scenes"), summary: assetSummary, stateClass: videosReady && videosReady === videoShots.length ? "complete" : videoShots.length || sceneShots.length ? "current" : productionCanvasStageClass(scenes, "scenes", activeIndex), actions: productionCanvasStageButton(assetTarget, assetTargetLabel, { disabled: !unlocked(assetTarget), primary: true }) }),
    productionCanvasStep({ number: 5, title: "剪辑 / 字幕", status: finalReady ? "本机合成已完成" : editStatus, summary: editSummary, stateClass: finalReady ? "complete" : finalVideo.status === "stale" ? "stale" : videosReady ? "current" : "waiting", actions: productionCanvasStageButton("video", "打开剪辑与字幕", { disabled: !unlocked("video"), focus: "assembly" }) }),
    productionCanvasStep({ number: 6, title: "交付", status: finalReady ? "成片可交付" : "可打包当前资料", summary: "导出本地制作交付包，包含项目资料、审阅记录与可用媒体；下载由你主动发起。", stateClass: finalReady ? "complete" : "available", actions: `<a class="button button-primary" href="/api/projects/${encodeURIComponent(project.id)}/delivery">下载制作交付包</a>` }),
  ].join("");
  const previewShots = videoShots.length ? videoShots : sceneShots.length ? sceneShots : manualCards;
  const shotSource = videoShots.length ? "当前逐镜素材任务" : sceneShots.length ? "已确认镜头任务" : manualCards.length ? "手工分镜卡片" : "等待分镜内容";
  const shotMarkup = previewShots.map((shot, index) => renderProductionShotPreview(shot, index, manualCards, videoShots)).join("");
  const previewShotIds = new Set(previewShots.map((shot) => shot.shot_id));
  const unlinkedManualCards = manualCards.filter((card) => !previewShotIds.has(card.shot_id));
  const unlinkedManualMarkup = unlinkedManualCards.map((card, index) => renderProductionShotPreview(card, index, manualCards, videoShots)).join("");

  workspace.innerHTML = `<section class="production-canvas-screen" aria-labelledby="production-canvas-title">
    <div class="production-canvas-toolbar"><button class="record-back-button" type="button" data-production-back><span aria-hidden="true">←</span> 返回创作流程</button><a class="button button-subtle" href="/api/projects/${encodeURIComponent(project.id)}/delivery">下载制作交付包</a></div>
    <header class="production-canvas-heading"><p class="section-kicker">2D 预演画布 · 项目本地数据</p><h1 id="production-canvas-title" tabindex="-1">从项目设定到交付</h1>
      <p>${escapeHTML(project.title)} 的制作状态总览。节点数据直接读取现有工作流；修改在原阶段保存，离开画布后可继续。这里不调用文本、图像或视频生成服务。</p></header>
    <section class="production-flow-panel" aria-labelledby="production-flow-title"><div class="production-panel-heading"><div><p class="section-kicker">全流程</p><h2 id="production-flow-title">制作路径</h2></div><span>按编号沿路径预演</span></div>
      <ol class="production-flow-map" aria-label="项目设定、脚本、分镜、逐镜素材、剪辑字幕与交付">${steps}</ol>
    </section>
    <section class="production-shot-panel" aria-labelledby="production-shot-title"><div class="production-panel-heading"><div><p class="section-kicker">镜头顺序 · ${escapeHTML(shotSource)}</p><h2 id="production-shot-title">2D 镜头预演带</h2></div>
      <button class="button button-subtle" type="button" data-open-manual-storyboard>打开手工分镜</button></div>
      ${shotMarkup ? `<ol class="production-shot-track" aria-label="按顺序排列的镜头与逐镜素材">${shotMarkup}</ol>` : `<div class="production-shot-empty"><span aria-hidden="true">▧</span><div><strong>镜头还没有进入预演带</strong><p>可先手工添加分镜卡片，或完成工作流中的镜头任务。手工分镜只保存在本项目，不会触发生成。</p></div><button class="button button-primary" type="button" data-open-manual-storyboard>添加手工分镜</button></div>`}
      ${unlinkedManualMarkup ? `<div class="production-manual-shot-panel"><h3>独立手工分镜 · 不自动同步</h3><p>这些卡片未与工作流逐镜任务按镜头编号关联；可在手工分镜画布继续编辑。</p><ol class="production-shot-track" aria-label="未关联到工作流的手工分镜">${unlinkedManualMarkup}</ol></div>` : ""}
    </section>
    <p class="production-canvas-footnote">状态是工作流数据的可视化摘要，不代表质量验收。手工分镜、逐镜素材、剪辑和交付仍按原流程分别保存；未生成的素材不会被自动补齐。</p>
  </section>`;
  workspace.querySelector("[data-production-back]")?.addEventListener("click", () => {
    state.viewStage = state.viewStage || project.active_stage;
    renderProject();
    workspace.querySelector("#stage-title")?.focus();
  });
  workspace.querySelectorAll("[data-production-stage]").forEach((button) => {
    button.addEventListener("click", () => {
      const stageId = button.dataset.productionStage;
      const stageIndex = state.config.stages.findIndex((stage) => stage.id === stageId);
      if (stageIndex < 0 || stageIndex > activeIndex) return;
      state.returnToProductionCanvasProjectId = project.id;
      state.viewStage = stageId;
      renderProject();
      const focus = button.dataset.productionFocus;
      if (focus === "assembly") {
        const heading = workspace.querySelector("#local-assembly-title");
        heading?.focus();
        heading?.scrollIntoView({ behavior: "smooth", block: "start" });
      } else {
        workspace.querySelector("#stage-title")?.focus();
      }
    });
  });
  workspace.querySelectorAll("[data-open-manual-storyboard]").forEach((button) => button.addEventListener("click", openStoryboardCanvas));
  workspace.querySelector("#production-canvas-title")?.focus({ preventScroll: true });
}

async function openProductionCanvas() {
  if (!state.project || state.project.mode !== "workflow") return;
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  const editor = state.viewMode === "workflow" ? workspace.querySelector("#stage-content") : null;
  const currentContent = state.project.workflow?.[state.viewStage]?.content || "";
  if (editor && editor.value !== currentContent) {
    const discard = await confirmInApp({
      title: "放弃未保存的修改？",
      message: "进入制作预演画布前，当前阶段的未保存编辑将丢失。",
      confirmLabel: "放弃修改并继续",
    });
    if (!discard) return;
  }
  renderProductionCanvas(state.project);
}

function renderProjectBrandKitControl(project) {
  if (project.track !== "marketing") return "";
  const snapshot = project.brand_kit_snapshot || null;
  const currentId = project.brand_kit_id || "";
  const options = (state.brandKits || []).filter((kit) => !kit.archived || kit.id === currentId);
  const confirmedFacts = Array.isArray(snapshot?.facts)
    ? snapshot.facts.filter((fact) => fact.confirmed_by_user).length
    : 0;
  const logoUrl = snapshot?.logo_asset?.asset_url ? safeMediaUrl(snapshot.logo_asset.asset_url) : "";
  const websiteUrl = snapshot?.website_url ? safeMarkdownHref(snapshot.website_url) : "";
  return `<section class="project-brand-kit-card" aria-label="项目品牌资料包">
    <div class="project-brand-kit-summary"><strong>品牌资料快照</strong><p>${snapshot
      ? `${escapeHTML(snapshot.name || "未命名品牌")} · v${escapeHTML(snapshot.version || 1)} · ${confirmedFacts} 条用户确认事实`
      : "当前未关联品牌资料包。"}</p>${websiteUrl ? `<a href="${escapeHTML(websiteUrl)}" target="_blank" rel="noopener noreferrer">打开官网</a>` : ""}
      ${logoUrl ? `<img src="${logoUrl}" alt="${escapeHTML(snapshot.name || "品牌")} Logo 参考" loading="lazy">` : ""}</div>
    <label for="project-brand-kit-select">选择资料包<select id="project-brand-kit-select" aria-describedby="project-brand-kit-help">
      <option value="">不关联</option>${options.map((kit) => `<option value="${escapeHTML(kit.id)}" ${kit.id === currentId ? "selected" : ""} ${kit.archived ? "disabled" : ""}>${escapeHTML(kit.name)} · v${escapeHTML(kit.version)}${kit.archived ? "（已归档）" : ""}</option>`).join("")}
    </select></label>
    <button class="button button-subtle" id="apply-project-brand-kit" type="button" ${currentId || options.length ? "" : "disabled"}>应用当前版本</button>
    <p id="project-brand-kit-help" class="form-note">保存后项目固定使用该版本快照；资料包后续编辑不会自动改写项目。Logo 仅作参考，不会自动合成或上传到媒体供应商。</p>
  </section>`;
}

async function ensureTalkingHeadVoices() {
  if (Array.isArray(state.voiceProfiles)) return state.voiceProfiles;
  const payload = await api("/api/voice-profiles");
  state.voiceProfiles = Array.isArray(payload?.profiles) ? payload.profiles : [];
  return state.voiceProfiles;
}

function renderTalkingHeadPanel(project) {
  if (project.track !== "talking_head") return "";
  const portraitUrl = project.portrait_asset_url ? safeMediaUrl(project.portrait_asset_url) : "";
  const output = project.workflow?.video?.talking_head_output || null;
  const finalUrl = output?.asset_url ? safeMediaUrl(output.asset_url) : "";
  const mode = state.talkingHeadMode || "native";
  const voices = Array.isArray(state.voiceProfiles) ? state.voiceProfiles : [];
  const voiceOptions = voices.length
    ? voices.map((item) => `<option value="${escapeHTML(item.voice_id)}">${escapeHTML(item.name || item.voice_id)}</option>`).join("")
    : '<option value="">暂无音色档案</option>';
  return `<section class="talking-head-panel" aria-labelledby="talking-head-panel-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">AI 口播 · 真人出镜</p><h3 id="talking-head-panel-title">${portraitUrl ? "出镜人像已就绪" : "先上传出镜人像"}</h3></div><span>${output ? "已有成片" : "等待生成"}</span></div>
    <div class="talking-head-panel-body">
      <div class="talking-head-portrait">
        ${portraitUrl ? `<img src="${escapeHTML(portraitUrl)}" alt="当前出镜人像" />` : '<div class="talking-head-portrait-empty">未上传人像</div>'}
        <label class="button button-subtle" for="talking-head-portrait-file">${portraitUrl ? "更换人像" : "上传正脸照"}</label>
        <input id="talking-head-portrait-file" type="file" accept="image/png,image/jpeg,image/webp" hidden />
      </div>
      <div class="talking-head-controls">
        <label for="talking-head-mode">出片模式<select id="talking-head-mode">
          <option value="native" ${mode === "native" ? "selected" : ""}>原生文生视频（画面 + 声音一次生成，推荐）</option>
          <option value="hybrid" ${mode === "hybrid" ? "selected" : ""}>克隆音色 + 本地唇形（可指定音色，嘴部会发软）</option>
        </select></label>
        ${mode === "hybrid" ? `<label for="talking-head-voice">克隆音色<select id="talking-head-voice">${voiceOptions}</select></label>` : ""}
        <p class="form-note">${mode === "native"
          ? "每段台词交给视频模型生成原生画面、声音和口型，不做后期贴嘴；音色是模型原生音色，多段之间人物可能有轻微漂移。"
          : "先合成克隆配音，再用本地 Wav2Lip 逐帧贴嘴；能用自己的声音，但嘴部清晰度受 96×96 模型上限影响。"}</p>
        ${Array.isArray(project.workflow?.video?.shots) && project.workflow.video.shots.length
          ? "" : '<p class="form-note">还没有口播分镜，请先在下面的创作步骤里生成脚本与分镜，再回来出片。</p>'}
        <button class="button button-primary" id="render-talking-head" type="button" ${portraitUrl ? "" : "disabled"}>${output ? "重新生成口播视频" : "生成口播视频"}<span aria-hidden="true"> ↗</span></button>
        <div id="talking-head-render-status" role="status" aria-live="polite"></div>
      </div>
    </div>
    ${finalUrl ? `<div class="video-preview"><video controls preload="metadata" src="${escapeHTML(finalUrl)}" aria-label="口播成片"></video>
      <p>${output.mode === "hybrid" ? "克隆音色 + 本地唇形" : "原生文生视频"} · ${escapeHTML(String(output.native_segments ?? output.lipsync_segments ?? output.segment_count ?? 0))} 段${output.native_cached_segments ? ` · 复用 ${escapeHTML(String(output.native_cached_segments))} 段缓存` : ""} · ${escapeHTML(String(output.narration_seconds ?? ""))} 秒${output.simulated ? " · 仅链路验收，不可发布" : ""}</p>
      <p class="form-note">${escapeHTML(output.quality_note || output.lipsync_notes?.join("；") || "")}</p></div>` : ""}
  </section>`;
}

async function uploadTalkingHeadPortrait(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const status = workspace.querySelector("#talking-head-render-status");
  if (status) status.textContent = "正在上传出镜人像…";
  try {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch(`/api/projects/${encodeURIComponent(state.project.id)}/talking-head/portrait`, {
      method: "POST", headers: { "Origin": window.location.origin }, body: formData,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `上传失败（${response.status}）`);
    state.project = payload.project || state.project;
    showNotice("出镜人像已保存。", false);
    renderProject();
  } catch (error) {
    if (status) status.textContent = error.message;
    showNotice(error.message, true);
  } finally {
    input.value = "";
  }
}

async function renderTalkingHeadVideo() {
  const button = workspace.querySelector("#render-talking-head");
  const status = workspace.querySelector("#talking-head-render-status");
  if (button) { button.disabled = true; button.textContent = "正在生成（可能数分钟）…"; }
  if (status) status.textContent = "逐段生成中，请勿关闭页面…";
  try {
    const payload = { mode: state.talkingHeadMode || "native" };
    if (payload.mode === "hybrid") {
      const voice = workspace.querySelector("#talking-head-voice")?.value;
      if (!voice) throw new Error("hybrid 模式需要先克隆一个音色档案。");
      payload.voice_id = voice;
    }
    const result = await api(`/api/projects/${encodeURIComponent(state.project.id)}/talking-head/render`, {
      method: "POST", headers: { "Origin": window.location.origin },
      body: JSON.stringify(payload),
    });
    state.project = result.project || state.project;
    showNotice("口播视频已生成。", false);
    renderProject();
  } catch (error) {
    if (status) status.textContent = error.message;
    showNotice(error.message, true);
  } finally {
    if (button?.isConnected) {
      button.disabled = false;
      button.innerHTML = '重新生成口播视频<span aria-hidden="true"> ↗</span>';
    }
  }
}

const MARKETING_READINESS_LABELS = {
  missing_brand_kit: "关联品牌资料包",
  missing_facts: "填写已核实产品事实",
  invalid_duration: "设置有效目标时长",
  missing_product: "填写产品 / 服务名称",
  missing_audience: "填写目标受众",
  missing_demo: "补充真实演示素材",
  missing_cta: "设置单一 CTA",
  final_video_not_ready: "完成最终视频",
  absolute_claim: "含未核实的绝对化承诺",
  unverified_url: "含未登记的网址",
};

function renderBrandVideoPanel(project) {
  if (project.track !== "marketing") return "";
  const output = project.workflow?.video?.brand_video || null;
  const finalUrl = output?.asset_url ? safeMediaUrl(output.asset_url) : "";
  const shots = Array.isArray(project.workflow?.video?.shots) ? project.workflow.video.shots : [];
  const ready = project.marketing_readiness?.ready === true;
  const gate = state.brandVideoGate || null;
  const gateBlockers = (gate?.blocking || []).map(
    (key) => MARKETING_READINESS_LABELS[key] || key,
  );
  const videoProfiles = state.brandVideoProviders || [];
  const activeProfile = state.brandVideoProfileId || "";
  const profileOptions = `<option value="">默认供应商</option>` +
    videoProfiles.map((p) =>
      `<option value="${escapeHTML(p.id)}" ${activeProfile === p.id ? "selected" : ""}>${escapeHTML(p.label)}</option>`
    ).join("");
  return `<section class="talking-head-panel brand-video-panel" aria-labelledby="brand-video-panel-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">${escapeHTML(String(gate?.estimate?.provider || output?.provider_label || output?.provider || "视频模型"))} · 一键品牌片</p><h3 id="brand-video-panel-title">${output ? "品牌片已生成" : "一键生成品牌宣传片"}</h3></div><span>${output ? "已有成片" : "等待生成"}</span></div>
    <div class="talking-head-panel-body">
      <div class="talking-head-controls">
        <p class="form-note">按已确认的镜头任务逐镜生成：视频模型一次产出产品 / 场景画面与原生音轨，再烧字幕自动拼接。不另做 TTS，也不伪造产品界面；结尾只落一个 CTA。</p>
        ${videoProfiles.length ? `<label for="brand-video-provider"><span>生成供应商</span><select id="brand-video-provider">${profileOptions}</select></label>` : ""}
        ${shots.length ? `<p class="form-note">检测到 ${shots.length} 个镜头任务；生成前会再检查品牌资料、真实演示与已确认分镜。</p>` : '<p class="form-note">还没有镜头任务，请先在下面的创作步骤里完成脚本、分镜与镜头任务，再回来一键出片。</p>'}
        ${gate?.estimate?.segment_count ? `<p class="form-note">预计生成 ${escapeHTML(String(gate.estimate.segment_count))} 段 / 约 ${escapeHTML(String(gate.estimate.estimated_seconds))} 秒；${escapeHTML(gate.estimate.price_note || "费用以供应商账单为准")}</p>` : ""}
        ${(gate?.fact_risks || []).filter((risk) => risk.severity === "warning").slice(0, 2).map((risk) => `<p class="form-note">${escapeHTML(risk.title)}：${escapeHTML(risk.message)}</p>`).join("")}
        ${gateBlockers.length ? `<p class="form-note">尚未满足生成条件：${escapeHTML(gateBlockers.join("、"))}。</p>` : ""}
        <button class="button button-primary" id="render-brand-video" type="button" ${shots.length ? "" : "disabled"}>${output ? "重新生成品牌片" : "一键生成品牌片"}<span aria-hidden="true"> ↗</span></button>
        <button class="button button-subtle" id="check-video-provider" type="button">检查供应商状态</button>
        <div id="brand-video-render-status" role="status" aria-live="polite"></div>
        <div id="video-provider-status" role="status" aria-live="polite"></div>
      </div>
    </div>
    ${finalUrl ? `<div class="video-preview"><video controls preload="metadata" src="${escapeHTML(finalUrl)}" aria-label="品牌宣传片成片"></video>
      <p>${escapeHTML(String(output.provider_label || output.provider || "视频模型"))} · ${escapeHTML(String(output.segment_count ?? output.shot_count ?? 0))} 段${output.cached_segments ? ` · 复用 ${escapeHTML(String(output.cached_segments))} 段缓存` : ""} · ${escapeHTML(String(output.narration_seconds ?? ""))} 秒${output.simulated ? " · 仅链路验收，不可发布" : ""}</p>
      <p class="form-note">${escapeHTML(output.quality_note || "")}</p></div>` : ""}
  </section>`;
}

async function loadBrandVideoProviders() {
  if (state.brandVideoProviders.length) return;
  try {
    const described = await api("/api/video-studio/modes");
    state.brandVideoProviders = (described.providers || []).filter(
      (p) => (p.modes || []).some((mode) => mode === "text" || mode === "image"),
    );
    if (state.brandVideoProfileId && !state.brandVideoProviders.some(
      (p) => p.id === state.brandVideoProfileId
    )) {
      state.brandVideoProfileId = "";
    }
  } catch (error) {
    state.brandVideoProviders = [];
    console.warn("Unable to load brand video providers", error);
  }
}

async function loadBrandVideoGate() {
  await loadBrandVideoProviders();
  if (!state.project || state.project.track !== "marketing" || state.project.mode !== "workflow") {
    state.brandVideoGate = null;
    return;
  }
  const profile = state.brandVideoProfileId
    ? `?profile_id=${encodeURIComponent(state.brandVideoProfileId)}`
    : "";
  try {
    state.brandVideoGate = await api(
      `/api/projects/${encodeURIComponent(state.project.id)}/brand-video/gate${profile}`
    );
  } catch (error) {
    state.brandVideoGate = null;
    console.warn("Unable to load brand video gate", error);
  }
}

async function renderBrandVideo() {
  const button = workspace.querySelector("#render-brand-video");
  const status = workspace.querySelector("#brand-video-render-status");
  if (button) { button.disabled = true; button.textContent = "正在逐镜生成（可能数分钟）…"; }
  if (status) status.textContent = "逐镜生成中，请勿关闭页面…";
  try {
    const profile = state.brandVideoProfileId
      ? `?profile_id=${encodeURIComponent(state.brandVideoProfileId)}`
      : "";
    const result = await api(
      `/api/projects/${encodeURIComponent(state.project.id)}/brand-video/render${profile}`,
      { method: "POST", headers: { "Origin": window.location.origin } },
    );
    state.project = result.project || state.project;
    await loadBrandVideoGate();
    showNotice("品牌宣传片已生成，请播放复核后再提交人工验收。", false);
    renderProject();
  } catch (error) {
    if (status) status.textContent = error.message;
    showNotice(error.message, true);
  } finally {
    if (button?.isConnected) {
      button.disabled = false;
      button.innerHTML = '重新生成品牌片<span aria-hidden="true"> ↗</span>';
    }
  }
}

async function checkVideoProvider() {
  const button = workspace.querySelector("#check-video-provider");
  const box = workspace.querySelector("#video-provider-status");
  if (button) button.disabled = true;
  if (box) box.textContent = "正在只读探测供应商（不提交任务、不产生费用）…";
  try {
    const result = await api("/api/video-provider/status", {
      headers: { "Origin": window.location.origin },
    });
    if (!box) return;
    if (!result.available) {
      box.textContent = result.message || "当前模型不支持该诊断。";
      return;
    }
    const reach = result.reachable ? "接口可达" : "接口不可达";
    const models = (result.models || []).join("、") || "无授权模型";
    const parts = [`供应商：${reach} · 授权模型：${models}`];
    if (result.task) {
      parts.push(`最近任务：${result.task.status || "未知"}${result.task.progress ? ` ${result.task.progress}` : ""}${result.task.group ? ` · ${result.task.group}` : ""}`);
    }
    const keyNotes = (result.notes || []).filter((n) => !n.startsWith("本诊断只做只读探测")).slice(0, 2);
    box.textContent = parts.concat(keyNotes).join("。");
  } catch (error) {
    if (box) box.textContent = `探测失败：${error.message}`;
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

function renderMarketingReadiness(project) {
  const readiness = project.marketing_readiness;
  if (project.track !== "marketing" || !readiness) return "";
  const blocking = readiness.blocking || [];
  const warning = readiness.warning || [];
  const chip = (key, type) => `<li class="${type}"><span>${type === "blocking" ? "必须补齐" : "建议补齐"}</span><strong>${escapeHTML(MARKETING_READINESS_LABELS[key] || key)}</strong></li>`;
  return `<section class="marketing-readiness ${blocking.length ? "is-blocked" : "is-ready"}" aria-labelledby="marketing-readiness-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">品牌推广 · 开工检查</p><h3 id="marketing-readiness-title">${blocking.length ? "还不能开始付费生成" : "可以开始逐镜制作"}</h3></div><span>${blocking.length ? `${blocking.length} 项必须补齐` : warning.length ? `${warning.length} 项建议复核` : "关键资料齐备"}</span></div>
    ${blocking.length || warning.length ? `<ul>${blocking.map((key) => chip(key, "blocking")).join("")}${warning.map((key) => chip(key, "warning")).join("")}</ul>` : "<p>品牌资料、已核实事实、演示依据和发布动作已经形成可追溯的项目快照。</p>"}
    ${blocking.length ? "<p>补齐后仍会先经过脚本、分镜和镜头任务人工确认；系统不会因为这些字段存在就自动调用供应商。</p>" : ""}
  </section>`;
}

function renderProductDemoEditor(project) {
  if (project.track !== "marketing" || project.mode !== "workflow") return "";
  const demo = project.workflow?.product_demo;
  const sourceUrl = demo?.source_url ? safeMediaUrl(demo.source_url) : "";
  const rendered = demo?.rendered_timeline;
  const renderedUrl = rendered?.asset_url ? safeMediaUrl(rendered.asset_url) : "";
  const steps = Array.isArray(demo?.steps) ? demo.steps : [];
  const sourceAudit = demo?.source_audit || rendered?.source_audit;
  return `<section class="marketing-readiness product-demo-editor" aria-labelledby="product-demo-title">
    <div class="scene-plan-heading"><div><p class="section-kicker">品牌能力证据</p><h3 id="product-demo-title">真实产品操作序列</h3></div><span>${demo ? `v${escapeHTML(demo.version || 1)} · ${escapeHTML(Number(demo.duration_seconds || 0).toFixed(1))} 秒` : "尚未登记"}</span></div>
    <p>上传一段真实产品录屏，并为每次操作标注时间。产品证据只使用这里登记的真实界面；生成模型只负责氛围补镜。</p>
    ${sourceUrl ? `<video class="product-demo-video" controls preload="metadata" src="${sourceUrl}" aria-label="真实产品操作录屏"></video>` : ""}
    ${sourceAudit ? `<div class="product-demo-audit is-${escapeHTML(sourceAudit.status || "review")}"><strong>录屏体检 · ${sourceAudit.status === "ready" ? "未发现明显问题" : sourceAudit.status === "blocked" ? "需要处理" : "建议复核"} · ${escapeHTML(sourceAudit.score ?? "—")} 分</strong>${Array.isArray(sourceAudit.findings) && sourceAudit.findings.length ? `<ul>${sourceAudit.findings.map((item) => `<li><b>${escapeHTML(item.title || item.code)}</b><span>${escapeHTML(item.message || "")}</span></li>`).join("")}</ul>` : "<p>分辨率、步骤时长和画面暗场未发现明显问题。</p>"}<small>${escapeHTML(sourceAudit.note || "录制质量过去后，才会进入真实产品证据渲染。")}</small></div>` : ""}
    ${renderedUrl ? `<div class="product-demo-rendered"><div class="scene-plan-heading"><div><p class="section-kicker">已生成的真实产品证据</p><h4>操作步骤片段</h4></div><span>${escapeHTML(Number(rendered.timeline_duration_seconds || 0).toFixed(1))} 秒 · 720p</span></div><video class="product-demo-video" controls preload="metadata" src="${renderedUrl}" aria-label="已生成的真实产品操作片段"></video><p>这段素材来自真实录屏，不经过生成模型；下一步会进入最终成片时间线。</p></div>` : ""}
    ${steps.length ? `<ol class="product-demo-steps">${steps.map((step) => `<li><strong>${escapeHTML(step.label)}</strong><span>${escapeHTML(Number(step.start_seconds).toFixed(1))}–${escapeHTML(Number(step.end_seconds).toFixed(1))} 秒</span>${step.focus ? `<small>聚焦 ${Math.round(step.focus.width * 100)}% × ${Math.round(step.focus.height * 100)}% · 入场推近</small>` : "<small>宽画面 · 操作区域越明确，观感越好</small>"}<small class="product-demo-motion-note">本机渲染会加入点击波纹；声音方案不是静音时还会加提示音。</small></li>`).join("")}</ol>` : "<p>还没有操作步骤。至少登记“打开页面、选择、编辑、提交、成功响应”中的一段。</p>"}
    <details class="product-demo-upload"><summary>${demo ? "替换或编辑产品演示" : "登记产品演示"}</summary>
      <label class="button button-subtle" for="product-demo-file">选择录屏文件</label><input id="product-demo-file" type="file" accept="video/mp4,video/webm,video/quicktime" hidden>
      <label for="product-demo-step">操作名称<input id="product-demo-step" maxlength="120" placeholder="选择一个模型并复制 API Key"></label>
      <div class="form-row"><label for="product-demo-start">开始秒<input id="product-demo-start" type="number" min="0" step="0.1" value="0"></label><label for="product-demo-end">结束秒<input id="product-demo-end" type="number" min="0.1" step="0.1" value="3"></label></div>
      <details class="product-demo-focus-editor"><summary>设置这一步的聚焦区域（可选）</summary><p>用画面比例定位操作控件。留空则保持宽画面；填写后会先展示上下文，再平滑推近该区域。</p>
        <div class="form-row"><label for="product-demo-focus-x">左侧 X<input id="product-demo-focus-x" type="number" min="0" max="0.99" step="0.01" placeholder="0.20"></label><label for="product-demo-focus-y">顶部 Y<input id="product-demo-focus-y" type="number" min="0" max="0.99" step="0.01" placeholder="0.20"></label></div>
        <div class="form-row"><label for="product-demo-focus-width">宽度<input id="product-demo-focus-width" type="number" min="0.05" max="1" step="0.01" placeholder="0.50"></label><label for="product-demo-focus-height">高度<input id="product-demo-focus-height" type="number" min="0.05" max="1" step="0.01" placeholder="0.35"></label></div>
      </details>
      <button id="product-demo-add-step" class="button button-subtle" type="button">添加操作步骤</button>
      <div id="product-demo-pending" class="product-demo-pending">尚未选择录屏。</div>
      <button id="product-demo-save" class="button button-primary" type="button" disabled>保存真实产品序列</button>
      <button id="product-demo-audit" class="button button-subtle" type="button" ${demo?.steps?.length ? "" : "disabled"}>体检录屏</button>
      <button id="product-demo-render" class="button button-subtle" type="button" ${demo?.steps?.length ? "" : "disabled"}>生成真实产品片段</button>
    </details>
  </section>`;
}

function bindProductDemoEditor(project) {
  const editor = workspace.querySelector(".product-demo-editor");
  if (!editor) return;
  const demo = project.workflow?.product_demo;
  const fileInput = editor.querySelector("#product-demo-file");
  const pending = editor.querySelector("#product-demo-pending");
  const saveButton = editor.querySelector("#product-demo-save");
  const renderButton = editor.querySelector("#product-demo-render");
  const auditButton = editor.querySelector("#product-demo-audit");
  const addButton = editor.querySelector("#product-demo-add-step");
  const stepName = editor.querySelector("#product-demo-step");
  const startInput = editor.querySelector("#product-demo-start");
  const endInput = editor.querySelector("#product-demo-end");
  const focusInputs = {
    x: editor.querySelector("#product-demo-focus-x"),
    y: editor.querySelector("#product-demo-focus-y"),
    width: editor.querySelector("#product-demo-focus-width"),
    height: editor.querySelector("#product-demo-focus-height"),
  };
  let sourceUrl = demo?.source_url || "";
  let sourceDuration = Number(demo?.duration_seconds || 0);
  const steps = Array.isArray(demo?.steps)
    ? demo.steps.map((step) => ({ ...step }))
    : [];
  const renderPendingSteps = () => {
    const items = steps.map((step, index) => `<li><span>${escapeHTML(step.label)} · ${escapeHTML(Number(step.start_seconds).toFixed(1))}–${escapeHTML(Number(step.end_seconds).toFixed(1))} 秒</span><button type="button" data-product-demo-remove="${index}" aria-label="删除操作步骤">×</button></li>`).join("");
    pending.innerHTML = sourceUrl
      ? `<strong>${demo && sourceUrl === demo.source_url ? "当前录屏" : "新录屏已上传"}</strong><span>${sourceDuration ? ` · ${sourceDuration.toFixed(1)} 秒` : ""}</span>${items ? `<ol>${items}</ol>` : "<small>请添加至少一个操作步骤。</small>"}`
      : "<strong>尚未选择录屏。</strong><small>保存前请选择真实 MP4、MOV 或 WebM 录屏。</small>";
    saveButton.disabled = !sourceUrl || !steps.length;
    pending.querySelectorAll("[data-product-demo-remove]").forEach((button) => {
      button.addEventListener("click", () => {
        steps.splice(Number(button.dataset.productDemoRemove), 1);
        renderPendingSteps();
      });
    });
  };
  renderPendingSteps();
  fileInput.addEventListener("change", async () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    if (file.size > 500 * 1024 * 1024) {
      pending.innerHTML = '<span class="is-error">录屏不能超过 500 MiB。</span>';
      fileInput.value = "";
      return;
    }
    pending.innerHTML = "<span>正在上传并读取录屏时长…</span>";
    saveButton.disabled = true;
    try {
      const form = new FormData();
      form.append("file", file);
      const uploaded = await api(`/api/projects/${encodeURIComponent(project.id)}/product-demo/upload`, {
        method: "POST",
        headers: {},
        body: form,
      });
      sourceUrl = uploaded.source_url;
      sourceDuration = Number(uploaded.duration_seconds || 0);
      if (steps.length) {
        steps.splice(0, steps.length);
        startInput.value = "0";
        endInput.value = Math.min(3, sourceDuration || 3).toFixed(1);
      }
      renderPendingSteps();
    } catch (error) {
      pending.innerHTML = `<span class="is-error">${escapeHTML(error.message)}</span>`;
      saveButton.disabled = true;
    } finally {
      fileInput.value = "";
    }
  });
  addButton.addEventListener("click", () => {
    const label = stepName.value.trim();
    const start = Number(startInput.value);
    const end = Number(endInput.value);
    if (!label) {
      showNotice("请填写这一步真实发生的产品操作。", true);
      stepName.focus();
      return;
    }
    if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start || (sourceDuration && end > sourceDuration + 0.05)) {
      showNotice("步骤时间必须递增，且不能超出录屏时长。", true);
      return;
    }
    const previousEnd = steps.at(-1)?.end_seconds;
    if (previousEnd !== undefined && start < Number(previousEnd) - 0.05) {
      showNotice("操作步骤需要按时间顺序添加，不能重叠。", true);
      return;
    }
    const focusValues = Object.fromEntries(
      Object.entries(focusInputs).map(([key, input]) => [key, input?.value?.trim() || ""]),
    );
    const hasFocus = Object.values(focusValues).some(Boolean);
    const focus = hasFocus
      ? Object.fromEntries(Object.entries(focusValues).map(([key, value]) => [key, Number(value)]))
      : null;
    if (focus && (
      Object.values(focus).some((value) => !Number.isFinite(value))
      || focus.x < 0 || focus.x >= 1 || focus.y < 0 || focus.y >= 1
      || focus.width <= 0 || focus.height <= 0
      || focus.x + focus.width > 1.0001 || focus.y + focus.height > 1.0001
    )) {
      showNotice("聚焦区域必须填写完整的 X、Y、宽度和高度，且不能超出画面。", true);
      return;
    }
    steps.push({ label, start_seconds: start, end_seconds: end, ...(focus ? { focus } : {}) });
    stepName.value = "";
    Object.values(focusInputs).forEach((input) => { if (input) input.value = ""; });
    startInput.value = end.toFixed(1);
    endInput.value = Math.min(sourceDuration || end + 3, end + 3).toFixed(1);
    renderPendingSteps();
  });
  saveButton.addEventListener("click", async () => {
    if (!sourceUrl || !steps.length) return;
    saveButton.disabled = true;
    try {
      const updated = await api(`/api/projects/${encodeURIComponent(project.id)}/product-demo`, {
        method: "PUT",
        body: JSON.stringify({
          expected_updated_at: project.updated_at,
          source_url: sourceUrl,
          source_type: "recording",
          version: Number(demo?.version || 0) + 1,
          steps,
        }),
      });
      state.project = updated;
      renderProject();
      showNotice("真实产品操作序列已保存。", false);
    } catch (error) {
      showNotice(error.message, true);
      saveButton.disabled = false;
    }
  });
  renderButton?.addEventListener("click", async () => {
    renderButton.disabled = true;
    try {
      const next = await api(`/api/projects/${encodeURIComponent(project.id)}/product-demo/render`, {
        method: "POST",
        body: JSON.stringify({ expected_updated_at: project.updated_at }),
      });
      state.project = next;
      renderProject();
      showNotice("真实产品操作片段已生成，可进入最终成片。", false);
    } catch (error) {
      renderButton.disabled = false;
      showNotice(error.message, true);
    }
  });
  auditButton?.addEventListener("click", async () => {
    auditButton.disabled = true;
    try {
      const audit = await api(`/api/projects/${encodeURIComponent(project.id)}/product-demo/audit`);
      const latest = await api(`/api/projects/${encodeURIComponent(project.id)}`);
      latest.workflow.product_demo = {
        ...(latest.workflow.product_demo || {}),
        source_audit: audit,
      };
      state.project = latest;
      renderProject();
      showNotice(audit.status === "ready" ? "录屏体检通过。" : "录屏体检完成，请先看重录建议。", audit.status !== "ready");
    } catch (error) {
      auditButton.disabled = false;
      showNotice(error.message, true);
    }
  });
}

function renderProject() {
  if (!state.project) return renderChatScreen();
  if (state.project.mode === "workflow" && !state.project.review_targets) hydrateReviewData();
  state.viewMode = "workflow";
  workspace.classList.remove("chat-workspace");
  const project = state.project;
  const activeIndex = state.config.stages.findIndex((stage) => stage.id === project.active_stage);
  const viewStage = state.viewStage || project.active_stage;
  const viewIndex = state.config.stages.findIndex((stage) => stage.id === viewStage);
  const item = project.workflow[viewStage];
  const linkedSeries = (state.series || []).find((series) => series.id === project.series_id);
  const isCurrent = viewStage === project.active_stage;
  const stage = state.config.stages[viewIndex];
  document.querySelector("#top-title").textContent = project.title;
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = false;
  viewToggle.disabled = false;
  viewToggle.textContent = "返回对话";
  syncModelControl();

  const stepButtons = state.config.stages.map((step, index) => {
    const status = project.workflow[step.id];
    const locked = index > activeIndex;
    return `<button class="stage-tab ${viewStage === step.id ? "is-current" : ""} ${status.status === "approved" ? "is-done" : ""} ${status.status === "stale" ? "is-stale" : ""}"
      type="button" data-stage="${escapeHTML(step.id)}" aria-current="${viewStage === step.id ? "step" : "false"}" ${locked ? "disabled" : ""}>
      <span class="stage-index">${status.status === "approved" ? "✓" : status.status === "stale" ? "!" : String(index + 1).padStart(2, "0")}</span>
      <span class="stage-tab-text"><strong>${escapeHTML(step.label)}</strong><small>${escapeHTML(statusLabel(status, index, activeIndex))}</small></span>
    </button>`;
  }).join('<span class="stage-connector" aria-hidden="true"></span>');

  const isVideo = viewStage === "video";
  const editorContent = item.content || "";
  const readOnlyContent = viewStage === "scenes"
    ? `<div class="approved-content">${renderScenePlanPreview(editorContent)}</div>`
    : `<div class="approved-content chat-markdown stage-markdown">${renderMarkdown(editorContent)}</div>`;
  let contentArea;
  if (isVideo) {
    contentArea = renderVideoStage(project);
  } else if (item.status === "approved") {
    contentArea = readOnlyContent;
  } else if ((item.status === "ready" || item.status === "stale") && isCurrent) {
    contentArea = `${item.status === "stale" ? `<p class="stage-stale-note" role="status">${escapeHTML(item.stale_reason || "上游内容已修改。")}</p>` : ""}
      ${item.validation_error ? `<p id="stage-validation-note" class="stage-stale-note" role="alert">镜头任务未通过 JSON 校验；原始输出已保留在编辑框中。请修正并保存后再确认。${escapeHTML(item.validation_error)}</p>` : ""}
      ${(Array.isArray(item.screen_text_warnings) ? item.screen_text_warnings : []).map((warning) => `<p class="quality-warning" role="status">⚠ 屏幕文字：${escapeHTML(warning)}</p>`).join("")}
      <div class="content-toolbar">
        <label class="content-label" for="stage-content">${viewStage === "scenes" ? "逐镜任务 JSON" : "审阅草稿"}</label>
        <div class="content-view-switch" role="group" aria-label="草稿显示方式">
          <button class="content-view-button is-active" id="edit-stage-view" type="button" aria-pressed="true">编辑</button>
          <button class="content-view-button" id="preview-stage-view" type="button" aria-pressed="false">预览</button>
        </div>
      </div>
      <textarea id="stage-content" class="content-editor" rows="18">${escapeHTML(editorContent)}</textarea>
      <div id="stage-preview" class="content-preview chat-markdown stage-markdown" hidden></div>
      <div class="editor-actions"><button class="button button-subtle" id="save-content" type="button">保存修改</button><span>保存后再确认；重新生成会覆盖当前草稿。</span></div>
      ${renderRevisionHistory(item)}`;
  } else if (item.status === "stale" && editorContent) {
    contentArea = `<div class="stage-stale-preview"><p class="stage-stale-note" role="status">${escapeHTML(item.stale_reason || "此内容依赖上游步骤，可能已过期。")}</p>${readOnlyContent}</div>`;
  } else {
    contentArea = `<div class="empty-stage"><span class="empty-stage-mark" aria-hidden="true">${String(viewIndex + 1).padStart(2, "0")}</span>
      <p>生成${escapeHTML(stage.label)}草稿后，会显示在这里。</p></div>`;
  }

  const videoShots = Array.isArray(item.shots) ? item.shots : [];
  const generatedShotVideos = videoShots.filter((shot) => shot.video?.status === "ready").length;
  const legacyDurationSupported = Number(project.brief?.duration_seconds) >= 4 && Number(project.brief?.duration_seconds) <= 12;
  const action = isVideo && project.track === "talking_head"
    ? '<span class="footer-hint">出片请在上方「AI 口播 · 真人出镜」面板操作；这里逐镜素材仅作口播脚本参考。</span>'
    : isVideo
    ? videoShots.length
      ? `<span class="approved-badge">${generatedShotVideos === videoShots.length ? "✓ 所有镜头片段已生成（未合并）" : `${generatedShotVideos} / ${videoShots.length} 段已生成`}</span>`
      : item.asset_url
        ? `<span class="approved-badge">✓ 旧版单段视频已生成</span>`
        : state.config.media_provider_ready && legacyDurationSupported
          ? `<button class="button button-primary" id="generate-stage" type="button">生成单段旧版视频</button>`
          : `<span class="footer-hint">${legacyDurationSupported ? "请配置视频模型后生成。" : "旧项目没有逐镜任务；单段视频仅支持 4–12 秒。"}</span>`
    : ((item.status === "approved" || item.status === "stale") && !isCurrent)
      ? `<button class="button button-primary" id="rollback-stage" type="button">回退到此步骤并修改</button>`
      : item.status === "approved"
        ? `<span class="approved-badge">✓ 已确认</span>`
        : item.status === "ready"
          ? `<div class="stage-footer-actions"><button class="button button-subtle" id="regenerate-stage" type="button">重新生成草稿</button><button class="button button-primary" id="approve-stage" type="button" ${item.validation_error ? 'disabled aria-describedby="stage-validation-note"' : ""}>确认${escapeHTML(stage.label)}，继续</button></div>`
          : item.status === "stale" && isCurrent
            ? `<button class="button button-primary" id="regenerate-stage" type="button">重新生成草稿</button>`
            : isCurrent
              ? `<button class="button button-primary" id="generate-stage" type="button">生成${escapeHTML(stage.label)}草稿 <span aria-hidden="true">↗</span></button>`
              : "";

  workspace.innerHTML = `
    <div class="project-heading">
      <div><p class="section-kicker">${escapeHTML(trackLabel(project.track))} · ${escapeHTML(project.brief.platform)} · ${escapeHTML(project.brief.duration_seconds)} 秒</p>
        <h1>${escapeHTML(project.title)}</h1>
        ${project.series_id ? `<p class="project-series-note">EP${String(project.episode_number || 0).padStart(2, "0")} · ${escapeHTML(linkedSeries?.title || "所属故事系列")}</p>` : ""}
        <p class="project-description">${escapeHTML(project.brief.business)} · 面向 ${escapeHTML(project.brief.audience)}</p></div>
      <div class="project-heading-actions"><div class="project-state"><span class="state-dot" aria-hidden="true"></span>当前步骤：${escapeHTML(stageLabel(project.active_stage))}</div>
        ${state.returnToProductionCanvasProjectId === project.id ? '<button class="button button-subtle" type="button" data-return-production-canvas>返回2D制作预演</button>' : ""}
        <button class="button button-subtle" type="button" data-open-production-canvas>2D 制作预演</button>
        <button class="button button-subtle" type="button" data-open-storyboard-canvas>打开手工分镜画布</button></div>
    </div>
    ${renderMarketingReadiness(project)}
    ${renderBrandVideoPanel(project)}
    ${renderTalkingHeadPanel(project)}
    ${renderProductDemoEditor(project)}
    ${renderProjectBrandKitControl(project)}
    <nav class="stage-rail" aria-label="创作步骤">${stepButtons}</nav>
    <section class="stage-panel" aria-labelledby="stage-title">
      <div class="stage-panel-heading"><div><p class="section-kicker">${escapeHTML(statusLabel(item, viewIndex, activeIndex))}</p>
        <h2 id="stage-title" tabindex="-1">${escapeHTML(stage.label)}</h2><p>${escapeHTML(stage.purpose)}</p></div><span class="stage-time">${escapeHTML(project.brief.duration_seconds)} 秒${project.track === "drama" ? "单集目标" : "目标"}时长</span></div>
      ${viewStage === "script" ? `<div class="brief-strip"><strong>${project.track === "drama" ? "作品 / 项目名" : "产品 / 服务"}</strong><span>${escapeHTML(project.brief.product)}</span><strong>${project.track === "drama" ? "媒介 / 风格" : "风格"}</strong><span>${escapeHTML(project.brief.style)}</span>${project.track === "marketing" && project.brief.product_facts ? `<strong>提供的产品事实</strong><span>${escapeHTML(project.brief.product_facts.slice(0, 240))}</span>` : ""}${project.track === "marketing" && project.brief.demo_material ? `<strong>演示素材</strong><span>${escapeHTML(project.brief.demo_material.slice(0, 180))}</span>` : ""}${project.track === "marketing" && project.brief.cta ? `<strong>目标 CTA</strong><span>${escapeHTML(project.brief.cta)}</span>` : ""}</div>` : ""}
      <div class="stage-content">${contentArea}</div>
      ${viewStage === "script" || viewStage === "storyboard" ? renderReviewPanel(project, viewStage) : ""}
      ${editorContent && !isVideo ? '<div class="quality-check-bar"><button class="button button-subtle" id="run-quality-check" type="button">运行质量检查</button><div id="quality-results" class="quality-results" role="status" aria-live="polite"></div></div>' : ""}
      <div class="stage-footer"><span class="footer-hint">${isVideo ? "镜头片段由供应商单独生成（可能产生费用）；最终 MP4 可在本机合成，不会调用媒体供应商。" : "已确认步骤可回退修改；后续内容会保留并标记为过期，重新审阅后再继续。"}</span>${action}</div>
    </section>
    <p class="workspace-footnote">文本模型：${escapeHTML(modelName(project.model))} <span aria-hidden="true">·</span> 本地技能：${state.skillCount ?? 0} 个</p>`;

  workspace.querySelectorAll("[data-review-form]").forEach((form) => {
    form.addEventListener("submit", submitProjectReview);
  });
  workspace.querySelectorAll("[data-review-revision-plan]").forEach((form) => {
    form.addEventListener("submit", saveReviewRevisionPlan);
  });
  workspace.querySelectorAll("[data-stage]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (stageEditor && stageEditor.value !== (item.content || "")) {
        const discard = await confirmInApp({
          title: "放弃未保存的修改？",
          message: "离开当前步骤后，尚未保存的编辑将丢失。",
          confirmLabel: "放弃修改并离开",
        });
        if (!discard) return;
      }
      state.viewStage = button.dataset.stage;
      renderProject();
    });
  });
  workspace.querySelector("#apply-project-brand-kit")?.addEventListener("click", saveProjectBrandKit);
  bindProductDemoEditor(project);
  const stageEditor = workspace.querySelector("#stage-content");
  const stagePreview = workspace.querySelector("#stage-preview");
  workspace.querySelectorAll("[data-revision-index]").forEach((button) => {
    button.addEventListener("click", () => {
      const revision = item.revisions?.[Number(button.dataset.revisionIndex)];
      if (!revision || !stageEditor) return;
      stageEditor.value = revision.content;
      stageEditor.focus();
      showNotice("旧版草稿已载入编辑区；保存后才会替换当前内容。", false);
    });
  });
  workspace.querySelectorAll("[data-revision-restore]").forEach((button) => {
    button.addEventListener("click", () => restoreStageRevision(viewStage, button.dataset.revisionRestore));
  });
  workspace.querySelector("[data-open-storyboard-canvas]")?.addEventListener("click", openStoryboardCanvas);
  workspace.querySelector("[data-open-production-canvas]")?.addEventListener("click", openProductionCanvas);
  workspace.querySelector("[data-return-production-canvas]")?.addEventListener("click", async () => {
    if (stageEditor && stageEditor.value !== (item.content || "")) {
      const discard = await confirmInApp({
        title: "放弃未保存的修改？",
        message: "返回 2D 制作预演前，当前步骤的未保存编辑将丢失。",
        confirmLabel: "放弃修改并返回",
      });
      if (!discard) return;
    }
    renderProductionCanvas(project);
  });
  workspace.querySelector("#run-quality-check")?.addEventListener("click", runStageQualityCheck);
  workspace.querySelector("#preview-stage-view")?.addEventListener("click", (event) => {
    stagePreview.innerHTML = viewStage === "scenes" ? renderScenePlanPreview(stageEditor.value) : renderMarkdown(stageEditor.value);
    stageEditor.hidden = true;
    stagePreview.hidden = false;
    event.currentTarget.classList.add("is-active");
    event.currentTarget.setAttribute("aria-pressed", "true");
    const editButton = workspace.querySelector("#edit-stage-view");
    editButton.classList.remove("is-active");
    editButton.setAttribute("aria-pressed", "false");
  });
  workspace.querySelector("#edit-stage-view")?.addEventListener("click", (event) => {
    stagePreview.hidden = true;
    stageEditor.hidden = false;
    event.currentTarget.classList.add("is-active");
    event.currentTarget.setAttribute("aria-pressed", "true");
    const previewButton = workspace.querySelector("#preview-stage-view");
    previewButton.classList.remove("is-active");
    previewButton.setAttribute("aria-pressed", "false");
  });
  document.querySelector("#generate-stage")?.addEventListener("click", requestGenerateStage);
  document.querySelector("#regenerate-stage")?.addEventListener("click", requestGenerateStage);
  document.querySelector("#rollback-stage")?.addEventListener("click", rollbackStage);
  workspace.querySelectorAll("[data-shot-action]").forEach((button) => {
    button.addEventListener("click", () => {
      if (button.dataset.shotAction === "cancel-video") {
        manageVideoJob(button.dataset.shotId, "cancel");
      } else if (button.dataset.shotAction === "resume-video") {
        manageVideoJob(button.dataset.shotId, "resume");
      } else if (button.dataset.shotAction === "reconcile-video") {
        reconcileVideoJob(button.dataset.shotId);
      } else if (button.dataset.shotAction === "approve-image") {
        approveShotImage(button.dataset.shotId);
      } else {
        generateShotAsset(button.dataset.shotId, button.dataset.shotAction);
      }
    });
  });
  workspace.querySelectorAll("[data-shot-image-upload]").forEach((input) => input.addEventListener("change", () => uploadShotImage(input)));
  workspace.querySelectorAll("[data-save-shot-assets]").forEach((button) => {
    button.addEventListener("click", () => saveShotAssetAssignments(button.dataset.saveShotAssets));
  });
  workspace.querySelectorAll("[data-order-move]").forEach((button) => {
    button.addEventListener("click", () => {
      const index = state.renderOrderDraft.indexOf(button.dataset.orderShot);
      const target = index + (button.dataset.orderMove === "up" ? -1 : 1);
      if (index < 0 || target < 0 || target >= state.renderOrderDraft.length) return;
      [state.renderOrderDraft[index], state.renderOrderDraft[target]] = [state.renderOrderDraft[target], state.renderOrderDraft[index]];
      renderProject();
    });
  });
  workspace.querySelector("#save-render-order")?.addEventListener("click", saveRenderOrder);
  workspace.querySelector("#save-assembly-settings")?.addEventListener("click", saveAssemblySettings);
  workspace.querySelector("#build-contact-sheet")?.addEventListener("click", () => buildContactSheet());
  workspace.querySelector("#assemble-final-video")?.addEventListener("click", assembleFinalVideo);
  workspace.querySelector("#talking-head-portrait-file")?.addEventListener("change", (event) => uploadTalkingHeadPortrait(event.target));
  workspace.querySelector("#talking-head-mode")?.addEventListener("change", async (event) => {
    state.talkingHeadMode = event.target.value;
    if (state.talkingHeadMode === "hybrid") {
      try { await ensureTalkingHeadVoices(); } catch (error) { showNotice(error.message, true); }
    }
    renderProject();
  });
  workspace.querySelector("#render-talking-head")?.addEventListener("click", renderTalkingHeadVideo);
  workspace.querySelector("#render-brand-video")?.addEventListener("click", renderBrandVideo);
  workspace.querySelector("#brand-video-provider")?.addEventListener("change", async (event) => {
    state.brandVideoProfileId = event.target.value || "";
    await loadBrandVideoGate();
    renderProject();
  });
  workspace.querySelector("#check-video-provider")?.addEventListener("click", checkVideoProvider);
  workspace.querySelector("#run-marketing-audit")?.addEventListener("click", runMarketingAudit);
  workspace.querySelector("#auto-finalize-marketing")?.addEventListener("click", autoFinalizeMarketingVideo);
  workspace.querySelector("#generate-narration")?.addEventListener("click", generateNarrationAudio);
  workspace.querySelector("#preview-narration")?.addEventListener("click", previewNarrationVoice);
  workspace.querySelector("#assembly-bgm-upload")?.addEventListener("click", () => workspace.querySelector("#assembly-bgm-file")?.click());
  workspace.querySelector("#assembly-bgm-file")?.addEventListener("change", (event) => uploadBgmTrack(event.target));
  workspace.querySelector("#assembly-bgm-delete")?.addEventListener("click", deleteSelectedBgmTrack);
  workspace.querySelector("#assembly-bgm-volume")?.addEventListener("input", (event) => {
    const output = workspace.querySelector("#assembly-bgm-volume-value");
    if (output) output.textContent = `${event.target.value}%`;
  });
  workspace.querySelector("#assembly-sfx-upload")?.addEventListener("click", () => workspace.querySelector("#assembly-sfx-file")?.click());
  workspace.querySelector("#assembly-sfx-file")?.addEventListener("change", (event) => uploadSfxTrack(event.target));
  workspace.querySelector("#assembly-sfx-delete")?.addEventListener("click", deleteSelectedSfxTrack);
  workspace.querySelector("#assembly-sfx-volume")?.addEventListener("input", (event) => {
    const output = workspace.querySelector("#assembly-sfx-volume-value");
    if (output) output.textContent = `${event.target.value}%`;
  });
  fillAudioSelects();
  document.querySelector("#approve-stage")?.addEventListener("click", approveStage);
  document.querySelector("#save-content")?.addEventListener("click", saveContent);
  scheduleVideoJobRefresh();
}

function hasActiveVideoJobs(project = state.project) {
  return (project?.workflow?.video?.shots || []).some((shot) =>
    ["queued", "submitting", "generating"].includes(shot.video?.status));
}

function scheduleVideoJobRefresh() {
  if (!hasActiveVideoJobs() || videoJobPollTimer || videoJobPollInFlight) return;
  const projectId = state.project.id;
  videoJobPollTimer = setTimeout(async () => {
    videoJobPollTimer = null;
    if (state.project?.id !== projectId || state.viewMode !== "workflow") {
      if (state.viewMode === "workflow") scheduleVideoJobRefresh();
      return;
    }
    videoJobPollInFlight = true;
    try {
      const refreshedProject = await api(`/api/projects/${encodeURIComponent(projectId)}`);
      if (state.viewMode === "workflow" && state.project?.id === projectId) {
        state.project = refreshedProject;
        renderProject();
      }
    } catch (error) {
      if (state.project?.id === projectId) showNotice(error.message, true);
    } finally {
      videoJobPollInFlight = false;
      if (state.viewMode === "workflow") scheduleVideoJobRefresh();
    }
  }, 2500);
}

function recordDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

function relativeTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  const seconds = Math.round((Date.now() - date.getTime()) / 1000);
  if (seconds < 45) return "刚刚";
  if (seconds < 3600) return `${Math.max(1, Math.floor(seconds / 60))} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  if (seconds < 86400 * 7) return `${Math.floor(seconds / 86400)} 天前`;
  return recordDate(value);
}

function videoShotStats(project) {
  const video = project.workflow?.video || {};
  const shots = Array.isArray(video.shots) ? video.shots : [];
  const ready = shots.filter((shot) => shot.video?.status === "ready" && shot.video?.asset_url).length;
  return { shots, ready, complete: Boolean(video.asset_url) || (shots.length > 0 && ready === shots.length), hasAssets: Boolean(video.asset_url) || shots.some((shot) => shot.video?.asset_url || shot.image?.asset_url) };
}

function productionStageStatus(project, stageId) {
  const item = project.workflow?.[stageId] || {};
  if (item.status === "stale") return "上游有修改，需重新审阅";
  if (stageId === "video") {
    if (item.asset_url) return "旧版单段已生成";
    const stats = videoShotStats(project);
    if (stats.shots.length) return `${stats.ready} / ${stats.shots.length} 段已生成`;
    return "待生成镜头片段";
  }
  if (item.status === "approved") return "已确认";
  if (item.status === "ready") return "待确认";
  return "未生成";
}

function productionState(project) {
  const stats = videoShotStats(project);
  if (project.workflow?.video?.asset_url) return { label: "旧版单段视频已生成", complete: true };
  if (project.workflow?.video?.status === "stale") return { label: "镜头素材需更新", complete: false };
  if (stats.complete) return { label: "镜头片段已生成（未合并）", complete: true };
  if (stats.ready) return { label: `镜头片段 ${stats.ready} / ${stats.shots.length}`, complete: false };
  if (project.active_stage === "video") return { label: "待生成镜头片段", complete: false };
  return { label: `创作中 · ${stageLabel(project.active_stage)}`, complete: false };
}

function recordArtifactButton(project, stageId, label) {
  const ready = stageId === "video"
    ? videoShotStats(project).hasAssets
    : Boolean(project.workflow?.[stageId]?.content);
  return `<button class="record-artifact-link ${ready ? "is-ready" : ""}" type="button" ${ready ? `data-open-record="${escapeHTML(project.id)}"` : "disabled"}>
    <strong>${escapeHTML(label)}</strong><small>${escapeHTML(productionStageStatus(project, stageId))}</small>
  </button>`;
}

const RECORD_PAGE_SIZES = [9, 18, 36];
let recordSearchTimer = null;
let recordSelection = new Set();

function recordQueryState() {
  if (!state.recordQuery) {
    state.recordQuery = {
      q: "", status: "all", track: "all", sort: "updated_desc",
      page: 1, pageSize: 9, total: 0, totalPages: 1, items: [], loading: false, error: "",
    };
  }
  return state.recordQuery;
}

async function loadRecords() {
  const query = recordQueryState();
  query.requestId = (query.requestId || 0) + 1;
  const requestId = query.requestId;
  query.loading = true;
  const count = workspace.querySelector("#record-count");
  if (count) count.textContent = "加载中…";
  const params = new URLSearchParams({
    q: query.q, status: query.status, track: query.track, sort: query.sort,
    page: String(query.page), page_size: String(query.pageSize),
  });
  try {
    const result = await api(`/api/projects/query?${params.toString()}`);
    if (query.requestId !== requestId) return;
    query.items = Array.isArray(result.items) ? result.items : [];
    query.total = Number(result.total) || 0;
    query.totalPages = Number(result.total_pages) || 1;
    query.page = Number(result.page) || 1;
    query.pageSize = Number(result.page_size) || query.pageSize;
    query.error = "";
  } catch (error) {
    if (query.requestId !== requestId) return;
    query.items = [];
    query.total = 0;
    query.totalPages = 1;
    query.error = error.message;
  } finally {
    if (query.requestId === requestId) query.loading = false;
  }
  paintRecords();
}

function recordCardMarkup(project) {
  const status = productionState(project);
  const completedStages = Object.values(project.workflow || {}).filter((item) => item.status === "approved").length
    + (videoShotStats(project).complete ? 1 : 0);
  const brief = project.brief || {};
  const searchText = [trackLabel(project.track), project.title, brief.product, brief.business, brief.platform, brief.audience].filter(Boolean).join(" ");
  return `<article class="record-card" data-record-card data-complete="${status.complete}" data-search-text="${escapeHTML(searchText)}">
    <header class="record-card-heading">
      <label class="record-check" title="选择此项目"><input type="checkbox" data-select-record="${escapeHTML(project.id)}" aria-label="选择 ${escapeHTML(project.title || "未命名制作")}" ${recordSelection.has(project.id) ? "checked" : ""} /></label>
      <div><p class="section-kicker">${escapeHTML(trackLabel(project.track))} · ${escapeHTML(brief.platform || "创作流程")} · ${escapeHTML(brief.duration_seconds || "—")} 秒</p>
        <h2>${escapeHTML(project.title || "未命名制作")}</h2></div>
      <span class="record-status ${status.complete ? "is-complete" : ""}">${escapeHTML(status.label)}</span>
    </header>
    <p class="record-card-summary">${escapeHTML(brief.business || "创作项目")}${brief.audience ? ` · 面向 ${escapeHTML(brief.audience)}` : ""}</p>
    <div class="record-progress"><span>流程进度</span><strong>${completedStages} / ${state.config.stages.length} 步已确认</strong></div>
    <div class="record-artifact-links" aria-label="产物状态">
      ${recordArtifactButton(project, "script", "脚本")}
      ${recordArtifactButton(project, "storyboard", "分镜")}
      ${recordArtifactButton(project, "video", "视频片段")}
    </div>
    <footer class="record-card-footer"><span>最近更新 ${escapeHTML(recordDate(project.updated_at))}${(project.review_count || project.review_records?.length) ? ` · ${project.review_count || project.review_records.length} 条审阅` : ""}</span>
      <span class="record-card-actions">
        <button class="record-action" type="button" data-rename-record="${escapeHTML(project.id)}" title="重命名">重命名</button>
        <button class="record-action is-danger" type="button" data-delete-record="${escapeHTML(project.id)}" title="永久删除">删除</button>
        <button class="record-open-button" type="button" data-open-record="${escapeHTML(project.id)}">查看产物 <span aria-hidden="true">↗</span></button>
      </span>
    </footer>
  </article>`;
}

function paintRecords() {
  const query = recordQueryState();
  const grid = workspace.querySelector("#records-grid");
  const pagination = workspace.querySelector("#records-pagination");
  const count = workspace.querySelector("#record-count");
  if (!grid) return;
  if (count) count.textContent = query.error ? "加载失败" : `共 ${query.total} 条记录`;

  if (query.error) {
    grid.innerHTML = `<div class="records-empty"><h2>制作记录加载失败</h2><p>${escapeHTML(query.error)}</p>
      <button class="button button-subtle" type="button" data-retry-records>重试</button></div>`;
    if (pagination) pagination.innerHTML = "";
    grid.querySelector("[data-retry-records]")?.addEventListener("click", () => loadRecords());
    updateRecordBulk();
    return;
  }

  if (!query.items.length) {
    const noFilter = !query.q && query.status === "all" && query.track === "all";
    grid.innerHTML = noFilter
      ? `<div class="records-empty"><span class="records-empty-mark" aria-hidden="true">▤</span><h2>还没有制作记录</h2>
          <p>创建创作流程后，确认过的脚本、分镜、逐镜片段和 AI 剪辑方案都会保存在这里。</p>
          <button class="button button-primary" id="record-empty-new-workflow" type="button">创建第一个项目 <span aria-hidden="true">↗</span></button></div>`
      : `<p id="record-filter-empty" class="record-filter-empty">没有符合条件的制作记录。试试换个关键词或放宽筛选。</p>`;
    if (pagination) pagination.innerHTML = "";
    grid.querySelector("#record-empty-new-workflow")?.addEventListener("click", () => startNewWorkflowFromRecords());
    updateRecordBulk();
    return;
  }

  grid.innerHTML = query.items.map(recordCardMarkup).join("");
  grid.querySelectorAll("[data-select-record]").forEach((input) => {
    input.addEventListener("change", () => {
      if (input.checked) recordSelection.add(input.dataset.selectRecord);
      else recordSelection.delete(input.dataset.selectRecord);
      updateRecordBulk();
    });
  });
  grid.querySelectorAll("[data-open-record]").forEach((button) => {
    button.addEventListener("click", () => openProductionRecord(button.dataset.openRecord));
  });
  grid.querySelectorAll("[data-rename-record]").forEach((button) => {
    button.addEventListener("click", () => openRenameProject(button.dataset.renameRecord));
  });
  grid.querySelectorAll("[data-delete-record]").forEach((button) => {
    button.addEventListener("click", () => deleteProjectRecord(button.dataset.deleteRecord));
  });

  if (!pagination) return;
  pagination.innerHTML = `<button class="button button-subtle" type="button" data-record-page="prev" ${query.page <= 1 ? "disabled" : ""}>上一页</button>
    <span class="record-page-info">第 <strong>${query.page}</strong> / ${query.totalPages} 页</span>
    <button class="button button-subtle" type="button" data-record-page="next" ${query.page >= query.totalPages ? "disabled" : ""}>下一页</button>
    <label class="record-select">每页
      <select id="record-page-size">${RECORD_PAGE_SIZES.map((size) => `<option value="${size}" ${query.pageSize === size ? "selected" : ""}>${size}</option>`).join("")}</select> 条</label>`;
  pagination.querySelectorAll("[data-record-page]").forEach((button) => {
    button.addEventListener("click", () => {
      if (button.disabled) return;
      query.page = button.dataset.recordPage === "prev" ? Math.max(1, query.page - 1) : query.page + 1;
      loadRecords();
    });
  });
  pagination.querySelector("#record-page-size")?.addEventListener("change", (event) => {
    query.pageSize = Number(event.currentTarget.value) || 9;
    query.page = 1;
    loadRecords();
  });
  updateRecordBulk();
}

function updateRecordBulk() {
  const bulk = workspace.querySelector("#record-bulk");
  if (!bulk) return;
  const known = new Set(recordQueryState().items.map((item) => item.id));
  recordSelection = new Set([...recordSelection].filter((id) => known.has(id)));
  const count = recordSelection.size;
  bulk.hidden = known.size === 0;
  const label = workspace.querySelector("#record-bulk-count");
  if (label) label.textContent = `已选 ${count} 项`;
  const clearButton = workspace.querySelector("#record-bulk-clear");
  if (clearButton) clearButton.disabled = count === 0;
  const deleteButton = workspace.querySelector("#record-bulk-delete");
  if (deleteButton) {
    deleteButton.disabled = count === 0;
    deleteButton.textContent = count > 0 ? `删除所选（${count}）` : "删除所选";
  }
  const exportButton = workspace.querySelector("#record-bulk-export");
  if (exportButton) {
    exportButton.disabled = count === 0;
    exportButton.textContent = count > 0 ? `导出交付包（${count}）` : "导出交付包";
  }
  const selectAll = workspace.querySelector("#record-select-all");
  if (selectAll) {
    selectAll.checked = count > 0 && count === known.size && known.size > 0;
    selectAll.indeterminate = count > 0 && count < known.size;
  }
  workspace.querySelectorAll("[data-select-record]").forEach((input) => {
    input.checked = recordSelection.has(input.dataset.selectRecord);
  });
  workspace.querySelectorAll("[data-record-card]").forEach((card) => {
    const input = card.querySelector("[data-select-record]");
    card.classList.toggle("is-selected", Boolean(input?.checked));
  });
  const refresh = workspace.querySelector("#records-refresh");
  if (refresh) refresh.disabled = recordQueryState().loading;
}

async function bulkDeleteRecords() {
  const ids = [...recordSelection];
  if (!ids.length) return;
  const confirmed = await confirmInApp({
    title: `删除选中的 ${ids.length} 个项目？`,
    message: "这些项目的脚本、分镜、视频片段、审阅记录，以及只被它们引用的本地媒体都会被删除，无法恢复。需要保留请先导出项目副本。",
    confirmLabel: `删除 ${ids.length} 个项目`,
    cancelLabel: "取消",
  });
  if (!confirmed) return;
  try {
    const result = await api("/api/projects/batch-delete", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    const deleted = new Set(result.deleted || []);
    state.projects = state.projects.filter((item) => !deleted.has(item.id));
    if (state.project && deleted.has(state.project.id)) state.project = null;
    recordSelection.clear();
    renderProjects();
    await loadRecords();
    showNotice(`已删除 ${deleted.size} 个项目。`);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function bulkExportRecords() {
  const ids = [...recordSelection];
  if (!ids.length) return;
  const button = workspace.querySelector("#record-bulk-export");
  if (button) {
    button.disabled = true;
    button.textContent = "正在打包…";
  }
  try {
    const response = await fetch("/api/projects/batch-export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || `批量导出失败（HTTP ${response.status}）。`);
    }
    const blob = await response.blob();
    const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `agent-platform-batch-${stamp}.zip`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    showNotice(`已导出 ${ids.length} 个项目的交付包（失败项写在包内 manifest.json）。`);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (button) {
      button.disabled = recordSelection.size === 0;
      button.textContent = `导出交付包（${recordSelection.size}）`;
    }
  }
}

async function deleteProjectRecord(projectId) {
  const project = recordQueryState().items.find((item) => item.id === projectId)
    || state.projects.find((item) => item.id === projectId);
  if (!project) return;
  const confirmed = await confirmInApp({
    title: "永久删除这个项目？",
    message: `“${project.title || "未命名制作"}”的脚本、分镜、视频片段、审阅记录，以及只被它引用的本地媒体都会被删除，无法恢复。需要保留请先导出项目副本。`,
    confirmLabel: "永久删除",
    cancelLabel: "取消",
  });
  if (!confirmed) return;
  try {
    await api(`/api/projects/${encodeURIComponent(projectId)}`, { method: "DELETE" });
    state.projects = state.projects.filter((item) => item.id !== projectId);
    if (state.project?.id === projectId) state.project = null;
    renderProjects();
    if (state.recordQuery?.items.length === 1 && state.recordQuery.page > 1) state.recordQuery.page -= 1;
    await loadRecords();
    showNotice("项目已删除。");
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function startNewWorkflowFromRecords() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  state.project = null;
  state.viewStage = null;
  showNotice("");
  renderWorkflowSetup();
  renderProjects();
}

async function importProjectBundleFromFile(input) {
  const file = input.files?.[0];
  input.value = "";
  if (!file) return;
  if (file.size > 512 * 1024 * 1024) {
    showNotice("项目导入包超过 512 MiB 限制。", true);
    return;
  }
  const confirmed = await confirmInApp({
    title: "导入为新的项目副本？",
    message: "现有项目不会被覆盖。导入会复制项目记录、聊天附件和本地媒体；在途供应商任务不会恢复，系列会作为只含当前分集的副本导入。导出包可能包含敏感创作内容，请仅导入可信文件。",
    confirmLabel: "导入副本",
    cancelLabel: "取消",
  });
  if (!confirmed) return;

  const button = document.querySelector("#import-project");
  if (button) button.disabled = true;
  showNotice("正在校验并导入项目副本…");
  try {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch("/api/projects/import", { method: "POST", body: formData });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || `导入失败（${response.status}）`);
    await Promise.all([refreshProjects(), refreshSeries()]);
    if (result.project.mode === "workflow") await openProductionRecord(result.project.id);
    else await openProject(result.project.id);
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];
    showNotice(`已导入新的项目副本。${warnings.length ? ` ${warnings.join(" ")}` : ""}`);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

function renderProductionRecords() {
  state.viewMode = "records";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "制作记录";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();

  const query = recordQueryState();
  workspace.innerHTML = `<section class="records-screen" aria-labelledby="records-title">
    <header class="records-heading"><div><p class="section-kicker">作品库</p><h1 id="records-title">制作记录</h1>
      <p>每次创作都会保留脚本、逐镜任务、视频片段和 AI 剪辑方案，随时回看或继续制作。</p></div>
      <div class="record-heading-actions"><button class="button button-subtle" id="import-project" type="button">导入项目副本</button>
        <input id="project-import-file" type="file" accept=".zip,application/zip" hidden />
        <button class="button button-primary" id="records-new-workflow" type="button">新建创作流程 <span aria-hidden="true">↗</span></button></div>
    </header>
    <div class="record-toolbar">
      <label class="record-search" for="record-search"><span class="sr-only">搜索制作记录</span><span aria-hidden="true">⌕</span>
        <input id="record-search" type="search" placeholder="搜索项目名称、故事设定或业务" value="${escapeHTML(query.q)}" /></label>
      <div class="record-toolbar-meta"><span id="record-count"></span>
        <button class="record-refresh" id="records-refresh" type="button" title="刷新列表"><span aria-hidden="true">↻</span> 刷新</button>
        <span class="record-divider" aria-hidden="true"></span>
        <div class="record-filters" role="group" aria-label="按进度筛选">
          <button type="button" data-record-filter="all" aria-pressed="${query.status === "all"}">全部</button>
          <button type="button" data-record-filter="active" aria-pressed="${query.status === "active"}">进行中</button>
          <button type="button" data-record-filter="complete" aria-pressed="${query.status === "complete"}">已完成</button>
        </div>
        <span class="record-divider" aria-hidden="true"></span>
        <label class="record-select">类型
          <select id="record-track">${[["all", "全部类型"], ["marketing", "品牌营销"], ["drama", "短剧 / 漫剧"], ["talking_head", "AI 口播"]].map(([value, label]) => `<option value="${value}" ${query.track === value ? "selected" : ""}>${label}</option>`).join("")}</select></label>
        <label class="record-select">排序
          <select id="record-sort">${[["updated_desc", "最近更新"], ["created_desc", "创建时间"], ["title", "名称"]].map(([value, label]) => `<option value="${value}" ${query.sort === value ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      </div>
    </div>
    <div class="record-bulk" id="record-bulk" hidden>
      <label class="record-select-all"><input type="checkbox" id="record-select-all" /> 全选本页</label>
      <span id="record-bulk-count">已选 0 项</span>
      <button class="button button-subtle" id="record-bulk-clear" type="button" disabled>取消选择</button>
      <button class="button button-subtle" id="record-bulk-export" type="button" disabled>导出交付包</button>
      <button class="button record-danger" id="record-bulk-delete" type="button" disabled>删除所选</button>
    </div>
    <div class="records-grid" id="records-grid" aria-live="polite"></div>
    <nav class="record-pagination" id="records-pagination" aria-label="制作记录分页"></nav>
  </section>`;

  workspace.querySelector("#import-project")?.addEventListener("click", () => workspace.querySelector("#project-import-file")?.click());
  workspace.querySelector("#project-import-file")?.addEventListener("change", (event) => importProjectBundleFromFile(event.currentTarget));
  workspace.querySelector("#records-new-workflow")?.addEventListener("click", startNewWorkflowFromRecords);
  const searchInput = workspace.querySelector("#record-search");
  searchInput?.addEventListener("input", (event) => {
    const value = event.currentTarget.value;
    clearTimeout(recordSearchTimer);
    recordSearchTimer = setTimeout(() => {
      const current = recordQueryState();
      current.q = value.trim();
      current.page = 1;
      loadRecords();
    }, 250);
  });
  searchInput?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      event.currentTarget.blur();
    }
  });
  workspace.querySelectorAll("[data-record-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      const current = recordQueryState();
      current.status = button.dataset.recordFilter;
      current.page = 1;
      workspace.querySelectorAll("[data-record-filter]").forEach((filter) => {
        filter.setAttribute("aria-pressed", String(filter === button));
      });
      loadRecords();
    });
  });
  workspace.querySelector("#record-track")?.addEventListener("change", (event) => {
    const current = recordQueryState();
    current.track = event.currentTarget.value;
    current.page = 1;
    loadRecords();
  });
  workspace.querySelector("#record-sort")?.addEventListener("change", (event) => {
    const current = recordQueryState();
    current.sort = event.currentTarget.value;
    current.page = 1;
    loadRecords();
  });
  workspace.querySelector("#records-refresh")?.addEventListener("click", () => refreshRecords());
  workspace.querySelector("#record-select-all")?.addEventListener("change", (event) => {
    const checked = event.currentTarget.checked;
    recordSelection = checked
      ? new Set(recordQueryState().items.map((item) => item.id))
      : new Set();
    workspace.querySelectorAll("[data-select-record]").forEach((input) => {
      input.checked = checked;
    });
    updateRecordBulk();
  });
  workspace.querySelector("#record-bulk-clear")?.addEventListener("click", () => {
    recordSelection.clear();
    updateRecordBulk();
  });
  workspace.querySelector("#record-bulk-delete")?.addEventListener("click", () => bulkDeleteRecords());
  workspace.querySelector("#record-bulk-export")?.addEventListener("click", () => bulkExportRecords());
  document.addEventListener("keydown", recordShortcuts);
  loadRecords();
}

function removeRecordShortcuts() {
  document.removeEventListener("keydown", recordShortcuts);
}

function isTextEntry(target) {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  if (target.tagName === "TEXTAREA") return true;
  if (target.tagName !== "INPUT") return false;
  const type = (target.getAttribute("type") || "text").toLowerCase();
  return !["checkbox", "radio", "button", "submit", "reset", "range", "color", "file"].includes(type);
}

function recordShortcuts(event) {
  if (state.viewMode !== "records") return;
  if (event.key === "/" && !isTextEntry(event.target)) {
    event.preventDefault();
    workspace.querySelector("#record-search")?.focus();
    return;
  }
  if (event.key !== "Escape") return;
  const search = workspace.querySelector("#record-search");
  if (search && search.value) {
    search.value = "";
    const current = recordQueryState();
    current.q = "";
    current.page = 1;
    loadRecords();
    return;
  }
  if (recordSelection.size) {
    recordSelection.clear();
    updateRecordBulk();
  }
}

async function refreshRecords() {
  await Promise.all([refreshProjects(), loadRecords()]);
  showNotice("制作记录已刷新。");
}

function recordContentCard(project, stageId, label) {
  const item = project.workflow?.[stageId] || {};
  const hasContent = Boolean(item.content);
  return `<article class="record-output-card">
    <header><div><p class="section-kicker">${escapeHTML(productionStageStatus(project, stageId))}</p><h2>${escapeHTML(label)}</h2></div>
      <button class="button button-subtle" type="button" data-record-stage="${escapeHTML(stageId)}" ${hasContent ? "" : "disabled"}>在工作流中打开</button></header>
    ${hasContent ? `<details class="record-content-disclosure"><summary>展开查看全文</summary><div class="chat-markdown record-markdown">${stageId === "scenes" ? renderScenePlanPreview(item.content) : renderMarkdown(item.content)}</div></details>`
      : `<p class="record-output-empty">这份内容还未生成。完成前序步骤后，可以回到工作流继续制作。</p>`}
  </article>`;
}

function renderProductionRecordDetail(project) {
  if (project.mode === "workflow" && !project.review_targets) hydrateReviewData();
  state.viewMode = "record-detail";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = project.title || "制作记录";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();

  const brief = project.brief || {};
  const video = project.workflow?.video || {};
  const videoUrl = video.asset_url ? safeMediaUrl(video.asset_url) : "";
  const shotStats = videoShotStats(project);
  const recordedShotMedia = shotStats.shots.map((shot) => {
    const imageUrl = shot.image?.asset_url ? safeMediaUrl(shot.image.asset_url) : "";
    const shotVideoUrl = shot.video?.asset_url ? safeMediaUrl(shot.video.asset_url) : "";
    if (!imageUrl && !shotVideoUrl) return "";
    return `<article class="record-shot-card"><header><strong>${escapeHTML(shot.shot_id)} · ${escapeHTML(shot.duration_seconds)} 秒</strong><span>${escapeHTML(assetStatusLabel(shot.video || {}))}</span></header>
      <div class="record-shot-media">${imageUrl ? `<img src="${imageUrl}" alt="${escapeHTML(shot.shot_id)} 镜头关键帧" loading="lazy" />` : ""}${shotVideoUrl ? `<video controls preload="metadata" src="${shotVideoUrl}" aria-label="${escapeHTML(shot.shot_id)} 镜头视频片段"></video>` : ""}</div>
      ${shotVideoUrl && shot.video?.cost == null ? '<small class="shot-help">费用信息未由供应商返回</small>' : ""}${renderAssetVersions(shot.image || {})}${renderAssetVersions(shot.video || {})}</article>`;
  }).filter(Boolean).join("");
  const videoContent = videoUrl
    ? `<div class="record-video-wrap"><video class="record-video" controls preload="metadata" src="${videoUrl}" aria-label="${escapeHTML(project.title)} 的旧版单段视频"></video><p>旧版单段视频记录</p></div>`
    : recordedShotMedia
      ? `<div class="record-shot-list">${recordedShotMedia}</div>`
      : `<div class="record-output-empty">尚无已生成的关键帧或视频片段。确认镜头任务后，可逐镜调用模型生成。</div>`;
  const finalVideo = video.final_video || {};
  const finalVideoUrl = finalVideo.asset_url ? safeMediaUrl(finalVideo.asset_url) : "";
  const finalVideoCard = `<article class="record-output-card record-final-video-card"><header><div><p class="section-kicker">${escapeHTML(assetStatusLabel(finalVideo))}</p><h2>最终视频</h2></div>
      <button class="button button-subtle" type="button" data-record-stage="video" ${finalVideoUrl ? "" : "disabled"}>在工作流中打开</button></header>
      ${finalVideoUrl ? `<video controls preload="metadata" src="${finalVideoUrl}" aria-label="${escapeHTML(project.title)} 最终视频"></video><p>${escapeHTML(finalVideo.duration_seconds || "—")} 秒 · ${escapeHTML(finalVideo.width || "—")} × ${escapeHTML(finalVideo.height || "—")} · SHA-256 ${escapeHTML(finalVideo.sha256 || "未知")}</p>` : '<p class="record-output-empty">暂无当前可播放的本机合成成片。</p>'}
      ${renderReviewPanel(project, "final_video")}</article>`;
  const editPlan = renderEditPlan(video.edit_plan || project.workflow?.scenes?.edit_plan || {});
  const editPlanContent = editPlan ? `<section class="record-edit-plan"><h3>AI 剪辑方案（未合并）</h3>${editPlan}</section>` : "";

  workspace.innerHTML = `<section class="record-detail" aria-labelledby="record-detail-title">
    <div class="record-detail-nav"><button class="record-back-button" id="back-to-records" type="button"><span aria-hidden="true">←</span> 返回制作记录</button>
      <div class="record-detail-actions"><a class="button button-subtle" href="/api/projects/${encodeURIComponent(project.id)}/export">导出项目副本</a>
        <a class="button button-primary" href="/api/projects/${encodeURIComponent(project.id)}/delivery">下载制作交付包</a>
        <button class="button button-subtle" id="continue-production" type="button">打开创作流程</button></div></div>
    <header class="record-detail-heading"><div><p class="section-kicker">${escapeHTML(trackLabel(project.track))} · ${escapeHTML(brief.platform || "创作流程")} · ${escapeHTML(brief.duration_seconds || "—")} 秒 · 创建于 ${escapeHTML(recordDate(project.created_at))}</p>
      <h1 id="record-detail-title">${escapeHTML(project.title || "未命名制作")}</h1>
      <p>${escapeHTML(brief.business || "创作项目")}${brief.audience ? ` · 面向 ${escapeHTML(brief.audience)}` : ""}</p></div>
      <span class="record-status ${productionState(project).complete ? "is-complete" : ""}">${escapeHTML(productionState(project).label)}</span></header>
    <div class="record-detail-grid">
      ${recordContentCard(project, "script", "脚本")}
      ${recordContentCard(project, "storyboard", "分镜")}
      ${recordContentCard(project, "scenes", "逐镜任务与 AI 剪辑方案")}
      <article class="record-output-card record-video-card"><header><div><p class="section-kicker">${escapeHTML(productionStageStatus(project, "video"))}</p><h2>逐镜视频片段</h2></div>
        <button class="button button-subtle" type="button" data-record-stage="video" ${shotStats.hasAssets || videoUrl ? "" : "disabled"}>在工作流中打开</button></header>
        ${videoContent}${editPlanContent}</article>
      ${finalVideoCard}
    </div>
    ${renderReviewTimeline(project)}
    <p class="record-detail-updated">最近更新：${escapeHTML(recordDate(project.updated_at))}</p>
  </section>`;

  document.querySelector("#back-to-records").addEventListener("click", renderProductionRecords);
  document.querySelector("#continue-production").addEventListener("click", () => {
    state.viewStage = project.active_stage;
    renderProject();
  });
  workspace.querySelectorAll("[data-record-stage]").forEach((button) => {
    button.addEventListener("click", () => {
      state.viewStage = button.dataset.recordStage;
      renderProject();
    });
  });
  workspace.querySelectorAll("[data-review-form]").forEach((form) => {
    form.addEventListener("submit", submitProjectReview);
  });
  workspace.querySelectorAll("[data-review-open-target]").forEach((button) => {
    button.addEventListener("click", () => {
      state.viewStage = ["script", "storyboard"].includes(button.dataset.reviewOpenTarget) ? button.dataset.reviewOpenTarget : "video";
      renderProject();
    });
  });
}

function renderReviewTimeline(project) {
  const records = project.review_records || [];
  const entries = records.map((record) => `<li class="project-review-entry">
    <div class="review-history-meta"><strong>${escapeHTML(record.target_label || "项目内容")}</strong><span>${escapeHTML(reviewDecisionLabels[record.decision] || "意见")}</span><span>${escapeHTML(reviewCategoryLabels[record.category] || record.category || "综合")}</span>${record.timecode ? `<span>时间码 ${escapeHTML(record.timecode)}</span>` : ""}<time>${escapeHTML(recordDate(record.created_at))}</time><span class="review-version-badge ${record.is_current ? "" : "is-historical"}">${record.is_current ? "当前版本" : "历史版本"}</span></div>
    ${record.note ? `<p>${escapeHTML(record.note)}</p>` : "<p>确认通过。</p>"}
    ${record.revision_plan ? `<span class="review-plan-status">修订计划：${escapeHTML(record.revision_plan.is_stale ? "源版本已变化" : revisionPlanStatusLabels[record.revision_plan.status] || "待处理")}</span>` : ""}
    <button class="button button-subtle" type="button" data-review-open-target="${escapeHTML(record.target_type)}" data-review-open-id="${escapeHTML(record.target_id || "")}">打开对应阶段</button>
  </li>`).join("");
  return `<section class="project-review-timeline" aria-labelledby="project-review-title"><div class="review-panel-heading"><div><p class="section-kicker">项目历史 · 按版本留存</p><h2 id="project-review-title">审阅记录</h2></div><span>${records.length} 条</span></div>
    ${entries ? `<ol class="project-review-list">${entries}</ol>` : '<p class="record-output-empty">还没有审阅记录。可在创作流程中对当前脚本、分镜、镜头片段或最终视频提交意见。</p>'}
  </section>`;
}

async function hydrateReviewData() {
  if (state.reviewHydrating || !state.project || state.project.review_targets) return;
  const projectId = state.project.id;
  const updatedAt = state.project.updated_at;
  let retryForCurrentProject = false;
  state.reviewHydrating = true;
  try {
    const fresh = await api(`/api/projects/${encodeURIComponent(projectId)}`);
    if (state.project?.id !== projectId || state.project.updated_at !== updatedAt) {
      retryForCurrentProject = Boolean(state.project?.mode === "workflow" && !state.project.review_targets);
      return;
    }
    state.project.review_targets = fresh.review_targets || {};
    state.project.review_records = fresh.review_records || [];
    if (state.viewMode === "record-detail") renderProductionRecordDetail(state.project);
    else if (state.viewMode === "workflow") renderProject();
  } catch (error) {
    console.warn("Unable to load project review history", error);
    const projectChanged = state.project?.id !== projectId || state.project.updated_at !== updatedAt;
    retryForCurrentProject = Boolean(projectChanged && state.project?.mode === "workflow" && !state.project.review_targets);
    if (state.project?.id === projectId) showNotice("审阅历史加载失败；可重新打开项目后重试。", true);
  } finally {
    state.reviewHydrating = false;
    if (retryForCurrentProject) queueMicrotask(hydrateReviewData);
  }
}

async function submitProjectReview(event) {
  event.preventDefault();
  if (!state.project) return;
  const form = event.currentTarget;
  const projectId = state.project.id;
  const button = form.querySelector('button[type="submit"]');
  const payload = {
    target_type: form.dataset.reviewTargetType,
    target_id: form.dataset.reviewTargetId || "",
    target_revision: form.elements.target_revision.value,
    decision: form.elements.decision.value,
    category: form.elements.category.value,
    note: form.elements.note.value,
    timecode: form.elements.timecode?.value.trim() || null,
  };
  if (payload.decision !== "approved" && !payload.note.trim()) {
    showNotice("请填写审阅意见或修改要求。", true);
    form.elements.note.focus();
    return;
  }
  if (button) { button.disabled = true; button.textContent = "正在保存…"; }
  try {
    const updatedProject = await api(`/api/projects/${encodeURIComponent(projectId)}/reviews`, {
      method: "POST", body: JSON.stringify(payload),
    });
    if (state.project?.id !== projectId) {
      showNotice("审阅记录已保存到原项目；当前打开的项目未更改。", false);
      return;
    }
    state.project = updatedProject;
    showNotice("审阅记录已保存，并绑定到提交时的内容版本。", false);
    if (state.viewMode === "record-detail") renderProductionRecordDetail(state.project);
    else renderProject();
  } catch (error) {
    showNotice(error.message, true);
    if (state.project?.id === projectId && (error.message.includes("已更新") || error.message.includes("不可审阅"))) {
      try {
        const refreshedProject = await api(`/api/projects/${encodeURIComponent(projectId)}`);
        if (state.project?.id !== projectId) return;
        state.project = refreshedProject;
        if (state.viewMode === "record-detail") renderProductionRecordDetail(state.project);
        else renderProject();
      } catch { /* Keep the submitted form available for retry. */ }
    } else if (button?.isConnected) {
      button.disabled = false;
      button.textContent = "保存审阅记录";
    }
  }
}

async function saveReviewRevisionPlan(event) {
  event.preventDefault();
  if (!state.project) return;
  const form = event.currentTarget;
  const projectId = state.project.id;
  const reviewId = form.dataset.reviewId;
  const status = event.submitter?.dataset.planStatus || "draft";
  const instruction = form.elements.instruction.value.trim();
  if (!instruction) {
    showNotice("请填写具体的修订要求。", true);
    form.elements.instruction.focus();
    return;
  }
  const buttons = [...form.querySelectorAll('button[type="submit"]')];
  buttons.forEach((button) => { button.disabled = true; });
  try {
    const updatedProject = await api(`/api/projects/${encodeURIComponent(projectId)}/reviews/${encodeURIComponent(reviewId)}/revision-plan`, {
      method: "PUT",
      body: JSON.stringify({
        expected_updated_at: form.elements.expected_updated_at.value,
        instruction,
        status,
      }),
    });
    if (state.project?.id !== projectId) {
      showNotice("修订计划已保存到原项目；当前打开的项目未更改。", false);
      return;
    }
    state.project = updatedProject;
    showNotice(status === "queued"
      ? "修订计划已排队；不会自动调用模型，需你手动启动下一次生成。"
      : "修订计划已保存为草稿；不会自动用于生成。", false);
    if (state.viewMode === "record-detail") renderProductionRecordDetail(state.project);
    else renderProject();
  } catch (error) {
    showNotice(error.message, true);
    if (error.message.includes("已更新") || error.message.includes("源内容已变化")) {
      try {
        const refreshed = await api(`/api/projects/${encodeURIComponent(projectId)}`);
        if (state.project?.id !== projectId) return;
        state.project = refreshed;
        renderProject();
      } catch { /* Keep the current plan available for manual recovery. */ }
    } else {
      buttons.forEach((button) => { if (button.isConnected) button.disabled = false; });
    }
  }
}

async function ensureCanvasSavedBeforeNavigation() {
  if (state.viewMode !== "canvas" || !canvasIsDirty()) return true;
  const saved = await saveStoryboardCanvas();
  if (saved || !canvasIsDirty()) return true;
  showNotice("分镜画布尚未保存；请先修复保存问题，或解决并发版本冲突后再离开。", true);
  return false;
}

async function openProductionRecord(projectId) {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
    state.viewStage = state.project.active_stage;
    showNotice("");
    renderProjects();
    renderProductionRecordDetail(state.project);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function showProductionRecords() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  clearPendingUploads();
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  state.chatHasMore = false;
  state.chatHistoryCursor = null;
  state.chatLoadingOlder = false;
  showNotice("");
  renderProjects();
  renderProductionRecords();
}

/* ---------------- 图片创作 ---------------- */

const STUDIO_RATIO_VALUES = {
  "1:1": 1,
  "3:4": 3 / 4,
  "4:3": 4 / 3,
  "9:16": 9 / 16,
  "16:9": 16 / 9,
  "2:3": 2 / 3,
  "3:2": 3 / 2,
};
let studioTimer = null;
let studioSearchTimer = null;

function studioState() {
  if (!state.imageStudio) {
    state.imageStudio = {
      presets: [],
      styles: [],
      aspectRatios: [],
      examples: [],
      provider: null,
      maxBatch: 4,
      maxPromptChars: 1200,
      dailyLimit: 0,
      preset: "product_main",
      style: "photoreal",
      ratio: "",
      count: 1,
      referenceId: "",
      prompt: "",
      images: [],
      nextOffset: null,
      total: 0,
      totalAll: 0,
      counts: {},
      filterPreset: "all",
      search: "",
      busy: false,
      busyStartedAt: null,
      loading: false,
      loaded: false,
      note: "",
      noteError: false,
      failures: [],
      lastRequest: null,
      uncertainSubmissionPending: false,
    };
  }
  return state.imageStudio;
}

function studioFormatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function studioFormatDuration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return ms >= 10000 ? `${Math.round(ms / 1000)} 秒` : `${(ms / 1000).toFixed(1)} 秒`;
}

function studioFormatTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function studioThumbStyle(image) {
  if (image.width && image.height) return `aspect-ratio: ${image.width} / ${image.height};`;
  const ratio = STUDIO_RATIO_VALUES[image.aspect_ratio];
  return ratio ? `aspect-ratio: ${ratio};` : "";
}

function studioCardMeta(image) {
  const dims = image.width && image.height ? `${image.width}×${image.height}` : "";
  return [
    image.preset_label,
    image.style_label,
    image.aspect_ratio,
    dims,
    studioFormatBytes(image.size_bytes),
    studioFormatDuration(image.duration_ms),
    studioFormatTime(image.created_at),
  ].filter(Boolean).join(" · ");
}

function studioCardHTML(image) {
  const unavailable = image.storage === "unavailable";
  const canUseLocally = image.storage === "local"
    || (!image.storage && String(image.asset_url || "").startsWith("/media/"));
  const preview = unavailable
    ? '<div class="studio-card-thumb studio-card-unavailable" role="img" aria-label="图片本地文件不可用">本地图片不可用</div>'
    : `<a class="studio-card-thumb" href="${escapeHTML(image.asset_url)}" target="_blank" rel="noreferrer" style="${studioThumbStyle(image)}">
        <img src="${escapeHTML(image.thumb_url || image.asset_url)}" alt="${escapeHTML(image.prompt)}" loading="lazy" />
      </a>`;
  return `<figure class="studio-card" data-studio-card="${escapeHTML(image.id)}">
      ${preview}
      <figcaption>
        <p class="studio-card-prompt" title="${escapeHTML(image.prompt)}">${escapeHTML(image.prompt)}</p>
        <p class="studio-card-meta">${escapeHTML(studioCardMeta(image))}</p>
        ${(image.quality_warnings || []).map((warning) => `<p class="quality-warning" role="status">⚠ 质检：${escapeHTML(warning)}</p>`).join("")}
        ${image.localization_warning ? `<p class="quality-warning" role="status">⚠ 存储提示：${escapeHTML(image.localization_warning)}</p>` : ""}
        <div class="studio-card-actions">
          ${unavailable ? "" : `<a class="button button-subtle" href="${escapeHTML(image.asset_url)}" download>下载</a>`}
          <button class="button button-subtle" type="button" data-studio-variant="${escapeHTML(image.id)}">同款再来</button>
          <button class="button button-subtle" type="button" data-studio-reuse="${escapeHTML(image.id)}">改提示词</button>
          <button class="button button-subtle" type="button" data-studio-to-shot="${escapeHTML(image.id)}" ${canUseLocally ? "" : 'disabled aria-label="设为关键帧（需要本地保存的图片）"'}>设为关键帧</button>
          <button class="studio-card-delete" type="button" data-studio-delete="${escapeHTML(image.id)}" aria-label="删除这张图片">删除</button>
        </div>
      </figcaption>
    </figure>`;
}

function studioExamplesHTML(studio) {
  if (!studio.examples.length) return "";
  return `<div class="studio-examples">${studio.examples.map((example) => `
      <button class="studio-example" type="button" data-studio-example="${escapeHTML(example.prompt)}">
        <strong>${escapeHTML(example.title)}</strong>
        <small>${escapeHTML(example.prompt)}</small>
      </button>`).join("")}</div>`;
}

function studioGalleryHTML(studio) {
  if (!studio.loaded && studio.loading) {
    return '<p class="studio-empty">正在读取作品集…</p>';
  }
  if (!studio.images.length) {
    if (studio.filterPreset !== "all" || studio.search.trim()) {
      return '<div class="studio-empty"><strong>没有符合条件的图片</strong><p>换个场景筛选，或清空搜索关键词再看看。</p></div>';
    }
    return `<div class="studio-empty"><strong>还没有图片</strong>
      <p>写下第一句需求，选好投放场景，点「生成图片」就开始。可以从这几个例子起步：</p>
      ${studioExamplesHTML(studio)}</div>`;
  }
  return studio.images.map(studioCardHTML).join("");
}

function studioFiltersHTML(studio) {
  const chips = [["all", "全部", studio.totalAll]].concat(
    studio.presets.map((preset) => [preset.id, preset.label, studio.counts[preset.id] || 0])
  );
  return chips.map(([id, label, count]) => `<button type="button" data-studio-filter="${escapeHTML(id)}"
      aria-pressed="${studio.filterPreset === id}">${escapeHTML(label)}<small>${count}</small></button>`).join("");
}

function studioProviderNote(studio) {
  if (!studio.provider) return "尚未配置默认图像模型。";
  if (!studio.provider.ready) {
    return `图像模型 ${studio.provider.label || studio.provider.profile_id} 还没配置 API Key，请到模型配置里补上。`;
  }
  const limit = studio.dailyLimit ? ` · 每日上限 ${studio.dailyLimit} 张` : "";
  return `当前图像模型：${studio.provider.label || studio.provider.profile_id}（${studio.provider.model_id || ""}）${limit}`;
}

function studioReferenceChoices(studio) {
  const items = Array.isArray(studio.images)
    ? studio.images.filter((item) => (item.storage === "local" || !item.storage)
      && String(item.asset_url || "").startsWith("/media/")).slice(0, 24)
    : [];
  if (studio.referenceId && !items.some((item) => item.id === studio.referenceId)) {
    studio.referenceId = "";
  }
  const options = items.map((item) => {
    const label = String(item.prompt || "未命名作品").slice(0, 18);
    return `<option value="${escapeHTML(item.id)}" ${studio.referenceId === item.id ? "selected" : ""}>${escapeHTML(label)}</option>`;
  }).join("");
  return `<option value="">不使用参考图</option>${options}`;
}

function updateStudioReferencePreview() {
  const studio = studioState();
  const preview = document.querySelector("#studio-reference-preview");
  if (!preview) return;
  const item = (studio.images || []).find((image) => image.id === studio.referenceId
    && (image.storage === "local" || !image.storage)
    && String(image.asset_url || "").startsWith("/media/"));
  if (!item) {
    preview.hidden = true;
    preview.removeAttribute("src");
    return;
  }
  preview.src = safeMediaUrl(item.thumb_url || item.asset_url);
  preview.hidden = false;
}

// ---------- 视频创作台（统一多模式入口）----------
let videoStudioPollTimer = null;

function videoStudioState() {
  if (!state.videoStudio) {
    state.videoStudio = {
      modes: [],
      aspectRatios: [],
      resolutions: [],
      durations: [],
      examples: [],
      dailyLimit: 0,
      maxPromptChars: 1200,
      defaultProviderId: null,
      providers: [],
      profileId: null,
      loaded: false,
      mode: "text",
      prompt: "",
      aspectRatio: "16:9",
      resolution: "720p",
      seconds: 5,
      referenceImages: [],
      sourceVideo: "",
      clips: [],
      clipCounts: {},
      totalAll: 0,
      jobs: [],
      busy: false,
      note: "",
      noteError: false,
      preflight: null,
    };
  }
  return state.videoStudio;
}

function videoMode(vs, id) {
  return vs.modes.find((m) => m.id === id) || null;
}

function vsFormatCost(value) {
  if (value === null || value === undefined) return "";
  return `¥${Number(value).toFixed(2)}`;
}

function videoStudioAssetChoices(vs) {
  const mode = videoMode(vs, vs.mode);
  const inputs = mode?.inputs || [];
  if (inputs.includes("source_video")) {
    const clips = vs.clips.filter((c) => c.asset_url && c.storage !== "unavailable");
    if (!clips.length) return '<option value="">作品集里还没有可用视频</option>';
    return clips.map((c) => `<option value="${escapeHTML(c.asset_url)}" ${vs.sourceVideo === c.asset_url ? "selected" : ""}>${escapeHTML((c.mode_label || "片段") + " · " + (c.prompt || "").slice(0, 22))}</option>`).join("");
  }
  const refs = vs.referenceImages;
  if (!refs.length) return '<option value="">先在「图片创作」里生成一张图</option>';
  return refs.map((url) => `<option value="${escapeHTML(url)}">${escapeHTML(url.split("/").pop())}</option>`).join("");
}

async function refreshVideoStudio() {
  const vs = videoStudioState();
  try {
    const described = await api("/api/video-studio/modes");
    vs.modes = described.modes || [];
    vs.aspectRatios = described.aspect_ratios || [];
    vs.resolutions = described.resolutions || [];
    vs.durations = described.durations || [];
    vs.examples = described.examples || [];
    vs.dailyLimit = described.daily_media_limit || 0;
    vs.maxPromptChars = described.max_prompt_chars || 1200;
    vs.defaultProviderId = described.default_provider_id || null;
    vs.providers = described.providers || [];
    if (vs.profileId && !vs.providers.some((p) => p.id === vs.profileId)) vs.profileId = null;
    if (!vs.modes.some((m) => m.id === vs.mode)) vs.mode = "text";
    const [clips, jobs] = await Promise.all([
      api("/api/video-studio/clips"),
      api("/api/video-studio/jobs"),
    ]);
    vs.clips = clips.clips || [];
    vs.clipCounts = clips.counts || {};
    vs.totalAll = clips.total_all || 0;
    vs.jobs = jobs.jobs || [];
    // 图片创作的作品集可作为图生视频 / 全局参考的素材来源。
    try {
      const images = await api("/api/images?limit=60");
      vs.referenceImages = (images.images || [])
        .filter((img) => img.asset_url && img.storage === "local")
        .map((img) => img.asset_url);
    } catch (_) {
      vs.referenceImages = [];
    }
    vs.loaded = true;
  } catch (error) {
    vs.note = error.message;
    vs.noteError = true;
  }
}

const VS_MODE_ICONS = {
  text: "✦",
  image: "▧",
  first_last: "⇥",
  global_ref: "◎",
  video_edit: "✎",
  video_continue: "⇢",
};

function renderVideoStudio() {
  const vs = videoStudioState();
  state.viewMode = "video-studio";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "视频创作";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  stopVideoStudioPolling();

  const mode = videoMode(vs, vs.mode) || vs.modes[0];
  const usable = vs.modes.filter((m) => m.supported).length;
  const modeChips = vs.modes.map((m) => {
    const status = m.supported ? (m.provider_ready ? "可用" : "待配置密钥") : "待接入";
    return `
    <button class="vs-mode-chip" type="button" data-vs-mode="${escapeHTML(m.id)}"
      aria-pressed="${m.id === vs.mode}">
      <span class="vs-mode-icon" aria-hidden="true">${VS_MODE_ICONS[m.id] || "▷"}</span>
      <span class="vs-mode-body">
        <strong>${escapeHTML(m.label)}</strong>
        <small class="vs-mode-desc">${escapeHTML(m.description || "")}</small>
      </span>
      <span class="vs-mode-status ${m.supported ? (m.provider_ready ? "is-ready" : "is-waiting") : "is-soon"}">${status}</span>
    </button>`;
  }).join("");
  const ratioOptions = (vs.aspectRatios.length ? vs.aspectRatios : ["16:9", "9:16", "1:1"])
    .map((r) => `<option value="${escapeHTML(r)}" ${vs.aspectRatio === r ? "selected" : ""}>${escapeHTML(r)}</option>`).join("");
  const resolutionOptions = (vs.resolutions.length ? vs.resolutions : ["480p", "720p", "1080p"])
    .map((r) => `<option value="${escapeHTML(r)}" ${vs.resolution === r ? "selected" : ""}>${escapeHTML(r)}</option>`).join("");
  const durationOptions = (vs.durations.length ? vs.durations : [5, 8, 10, 15])
    .map((d) => `<option value="${d}" ${Number(vs.seconds) === Number(d) ? "selected" : ""}>${d} 秒</option>`).join("");
  const exampleChips = vs.examples.map((ex) =>
    `<button class="vs-example" type="button" data-vs-example="${escapeHTML(ex.prompt)}" data-vs-example-mode="${escapeHTML(ex.mode)}">
      <span class="vs-example-mark" aria-hidden="true">↗</span>
      <strong>${escapeHTML(ex.title)}</strong>
      <small>${escapeHTML(ex.prompt.slice(0, 26))}…</small>
    </button>`
  ).join("");
  const modeProviders = vs.providers.filter((p) => (p.modes || []).includes(vs.mode));
  const providerOptions = `<option value="">默认供应商</option>` +
    modeProviders.map((p) => `<option value="${escapeHTML(p.id)}" ${vs.profileId === p.id ? "selected" : ""}>${escapeHTML(p.label)}</option>`).join("");

  let assetField = "";
  if (mode && mode.inputs.includes("source_video")) {
    assetField = `<label class="vs-asset" for="vs-source">源视频 <small>来自「视频创作」里已生成的片段</small>
      <select id="vs-source">${videoStudioAssetChoices(vs)}</select></label>`;
  } else if (mode && mode.inputs.length) {
    const multi = mode.inputs.includes("reference_images") || mode.inputs.includes("last_frame");
    assetField = `<label class="vs-asset" for="vs-ref">参考图 <small>${multi ? "选同一张即可；多主体可先各生成一张" : "作为画面起点"}</small>
      <select id="vs-ref" ${multi ? "multiple size=\"3\"" : ""}>${videoStudioAssetChoices(vs)}</select></label>`;
  }

  const activeJob = vs.jobs.find((j) => ["queued", "submitting", "polling"].includes(j.status));
  const jobStatus = activeJob ? `
    <div class="vs-job" role="status" aria-live="polite">
      <span class="vs-job-dot"></span>
      <div><strong>${escapeHTML(activeJob.mode_label || activeJob.mode)} · ${escapeHTML(activeJob.provider_status || activeJob.status)}</strong>
      <small>已查询 ${activeJob.poll_count || 0} 次 · 提交于 ${escapeHTML(activeJob.created_at || "")}</small></div>
    </div>` : "";
  const preflightNote = vs.preflight ? `
    <div class="vs-preflight ${vs.preflight.can_submit ? "" : "is-error"}">
      ${vs.preflight.can_submit
        ? `<strong>可以生成</strong><span>${escapeHTML(vs.preflight.provider?.label || "")}${vs.preflight.estimated_cost_cny !== null && vs.preflight.estimated_cost_cny !== undefined ? ` · ${vsFormatCost(vs.preflight.estimated_cost_cny)}（${escapeHTML(vs.preflight.cost_note)}）` : ""}</span>`
        : `<strong>暂不可生成</strong><span>${escapeHTML((vs.preflight.problems || []).join("；"))}</span>`}
      ${(vs.preflight.alternatives || []).length ? `
        <div class="vs-alt-row"><span>可切换</span>${vs.preflight.alternatives.map((alt) =>
          `<button class="vs-alt-btn" type="button" data-vs-alt-provider="${escapeHTML(alt.id)}">${escapeHTML(alt.label)}${alt.estimated_cost_cny !== null && alt.estimated_cost_cny !== undefined ? ` · ${vsFormatCost(alt.estimated_cost_cny)}` : ""}</button>`
        ).join("")}</div>` : ""}
    </div>` : "";
  const failedJob = vs.jobs.find((j) => j.status === "failed" && (j.suggested_alternatives || []).length);
  const retryNote = failedJob ? `
    <div class="vs-retry-row" role="status">
      <p>${escapeHTML((failedJob.error || "生成失败").slice(0, 140))}</p>
      <div>${failedJob.suggested_alternatives.map((alt) =>
        `<button class="vs-alt-btn" type="button" data-vs-retry-provider="${escapeHTML(alt.id)}">改用 ${escapeHTML(alt.label)} 手动重试</button>`
      ).join("")}</div>
    </div>` : "";

  workspace.innerHTML = `<section class="vs-screen" aria-labelledby="vs-title">
    <header class="vs-hero">
      <div class="vs-hero-inner">
        <p class="vs-kicker"><span class="vs-kicker-mark" aria-hidden="true"></span>VIDEO STUDIO · 多模式统一入口</p>
        <h1 id="vs-title">一句话，选个模式，出一段能用的视频。</h1>
        <p class="vs-subtitle">文生、图生、全局参考、风格重绘一次搞定。生成前先校验素材与供应商状态，能生成才提交，绝不空转扣费。</p>
        <div class="vs-hero-stats">
          <span><strong>${vs.modes.length}</strong> 种创作模式</span>
          <span><strong>${usable}</strong> 种当前可用</span>
          <span><strong>0</strong> 空转扣费</span>
        </div>
      </div>
      <div class="vs-hero-film" aria-hidden="true"></div>
    </header>

    <form class="vs-form" id="vs-form">
      <fieldset class="vs-modes">
        <legend><span class="vs-step">01</span> 创作模式</legend>
        <div class="vs-mode-grid">${modeChips}</div>
      </fieldset>

      <div class="vs-compose">
        <div class="vs-compose-main">
          <label class="vs-prompt" for="vs-prompt">
            <span><span class="vs-step">02</span> 要生成什么 <small>⌘/Ctrl + Enter 直接生成</small></span>
            <textarea id="vs-prompt" rows="4" maxlength="${vs.maxPromptChars}"
              placeholder="${escapeHTML(mode?.example || "描述你想生成的画面、主体与运动")}">${escapeHTML(vs.prompt)}</textarea>
          </label>

          ${mode?.hint ? `<p class="vs-hint">${escapeHTML(mode.hint)}</p>` : ""}

          ${assetField ? `<div class="vs-asset-row">${assetField}</div>` : ""}

          <fieldset class="vs-params">
            <legend><span class="vs-step">03</span> 输出参数</legend>
            <div class="vs-param-row">
              <label for="vs-ratio"><span>画幅</span><select id="vs-ratio">${ratioOptions}</select></label>
              <label for="vs-resolution"><span>清晰度</span><select id="vs-resolution">${resolutionOptions}</select></label>
              <label for="vs-seconds"><span>时长</span><select id="vs-seconds">${durationOptions}</select></label>
            </div>
            ${modeProviders.length ? `<label class="vs-provider-select" for="vs-provider"><span>生成供应商</span><select id="vs-provider">${providerOptions}</select></label>` : ""}
          </fieldset>
        </div>

        <aside class="vs-compose-side">
          <fieldset class="vs-examples">
            <legend>灵感示例</legend>
            <div class="vs-example-list">${exampleChips}</div>
          </fieldset>
          <div class="vs-preflight-slot">${preflightNote}${jobStatus}${retryNote}</div>
        </aside>
      </div>

      <div class="vs-actions">
        <button class="vs-generate" id="vs-generate" type="submit" ${vs.busy || !mode?.supported ? "disabled" : ""}>
          <span aria-hidden="true">▶</span>${vs.busy ? "正在提交…" : "生成视频"}
        </button>
        <button class="vs-check" id="vs-check" type="button">检查能否生成</button>
        <span class="vs-note${vs.noteError ? " is-error" : ""}" role="status" id="vs-note">${escapeHTML(vs.note || "")}</span>
      </div>
    </form>

    <section class="vs-gallery-section" aria-labelledby="vs-gallery-title">
      <header class="vs-gallery-heading">
        <div>
          <p class="section-kicker">GENERATED</p>
          <h2 id="vs-gallery-title">作品集</h2>
        </div>
        <div class="vs-gallery-tools"><span id="vs-gallery-count">${vs.totalAll ? `共 ${vs.totalAll} 段成片` : ""}</span></div>
      </header>
      <div class="vs-gallery" id="vs-gallery">${videoClipsHTML(vs)}</div>
    </section>
  </section>`;

  bindVideoStudioEvents();
  if (activeJob) startVideoStudioPolling();
}

function videoClipsHTML(vs) {
  if (!vs.clips.length) {
    return `<div class="vs-empty">
      <div class="vs-empty-reel" aria-hidden="true"><span>▶</span></div>
      <h3>作品集还是空的</h3>
      <p>选好模式、写好画面，点「生成视频」后成片会出现在这里，可在线预览、下载、复用。</p>
    </div>`;
  }
  return `<div class="vs-clip-grid">${vs.clips.map((clip) => `
    <article class="vs-clip-card">
      ${clip.storage === "local"
        ? `<video class="vs-clip-video" src="${escapeHTML(clip.asset_url)}" controls preload="metadata" playsinline></video>`
        : `<div class="vs-clip-remote">成片仅在供应商远端链接（可能过期）</div>`}
      <div class="vs-clip-meta">
        <div class="vs-clip-head"><span class="vs-clip-tag">${escapeHTML(clip.mode_label || clip.mode)}</span></div>
        <small>${escapeHTML((clip.prompt || "").slice(0, 48))}</small>
        <div class="vs-clip-actions"><a class="vs-clip-download" href="${escapeHTML(clip.asset_url)}" download>↓ 下载成片</a></div>
      </div>
      ${clip.warning ? `<p class="vs-clip-warning">${escapeHTML(clip.warning)}</p>` : ""}
    </article>`).join("")}</div>`;
}

function readVideoStudioForm() {
  const vs = videoStudioState();
  const promptEl = document.querySelector("#vs-prompt");
  const ratioEl = document.querySelector("#vs-ratio");
  const resolutionEl = document.querySelector("#vs-resolution");
  const secondsEl = document.querySelector("#vs-seconds");
  if (promptEl) vs.prompt = promptEl.value;
  if (ratioEl) vs.aspectRatio = ratioEl.value;
  if (resolutionEl) vs.resolution = resolutionEl.value;
  if (secondsEl) vs.seconds = Number(secondsEl.value);
  const refEl = document.querySelector("#vs-ref");
  const sourceEl = document.querySelector("#vs-source");
  if (refEl) vs.referenceImages = Array.from(refEl.selectedOptions).map((o) => o.value).filter(Boolean);
  if (sourceEl) vs.sourceVideo = sourceEl.value;
  const providerEl = document.querySelector("#vs-provider");
  if (providerEl) vs.profileId = providerEl.value || null;
  return vs;
}

function bindVideoStudioEvents() {
  workspace.querySelectorAll("[data-vs-mode]").forEach((button) => {
    button.addEventListener("click", () => {
      readVideoStudioForm();
      const vs = videoStudioState();
      vs.mode = button.dataset.vsMode;
      vs.preflight = null;
      vs.note = "";
      vs.noteError = false;
      // 模式切换后，图生类模式默认选第一张参考图。
      const mode = videoMode(vs, vs.mode);
      if (mode?.inputs.includes("reference_image") && vs.referenceImages.length) {
        vs.referenceImages = [vs.referenceImages[0]];
      }
      renderVideoStudio();
    });
  });
  workspace.querySelectorAll("[data-vs-example]").forEach((button) => {
    button.addEventListener("click", () => {
      const vs = readVideoStudioForm();
      vs.prompt = button.dataset.vsExample;
      vs.mode = button.dataset.vsExampleMode;
      vs.preflight = null;
      renderVideoStudio();
    });
  });
  const form = workspace.querySelector("#vs-form");
  if (form) {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitVideoStudio();
    });
    form.addEventListener("keydown", (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        event.preventDefault();
        submitVideoStudio();
      }
    });
  }
  workspace.querySelector("#vs-check")?.addEventListener("click", runVideoStudioPreflight);
  workspace.querySelectorAll("[data-vs-alt-provider]").forEach((button) => {
    button.addEventListener("click", () => {
      readVideoStudioForm();
      const vs = videoStudioState();
      vs.profileId = button.dataset.vsAltProvider;
      vs.preflight = null;
      renderVideoStudio();
      runVideoStudioPreflight();
    });
  });
  workspace.querySelectorAll("[data-vs-retry-provider]").forEach((button) => {
    button.addEventListener("click", () => submitVideoStudio(button.dataset.vsRetryProvider));
  });
}

async function runVideoStudioPreflight() {
  const vs = readVideoStudioForm();
  const note = document.querySelector("#vs-note");
  try {
    vs.preflight = await api("/api/video-studio/preflight", {
      method: "POST",
      body: JSON.stringify({
        mode: vs.mode,
        prompt: vs.prompt,
        reference_images: vs.referenceImages,
        source_video: vs.sourceVideo,
        seconds: vs.seconds,
        profile_id: vs.profileId || undefined,
      }),
    });
    vs.note = "";
    vs.noteError = false;
    renderVideoStudio();
  } catch (error) {
    if (note) { note.textContent = error.message; note.classList.add("is-error"); }
  }
}

async function submitVideoStudio(profileId) {
  const vs = readVideoStudioForm();
  if (profileId) vs.profileId = profileId;
  if (vs.busy) return;
  vs.busy = true;
  const button = document.querySelector("#vs-generate");
  if (button) { button.disabled = true; button.textContent = "正在提交…"; }
  try {
    const result = await api("/api/video-studio/generate", {
      method: "POST",
      body: JSON.stringify({
        mode: vs.mode,
        prompt: vs.prompt,
        aspect_ratio: vs.aspectRatio,
        resolution: vs.resolution,
        seconds: vs.seconds,
        reference_images: vs.referenceImages,
        source_video: vs.sourceVideo,
        profile_id: vs.profileId || undefined,
      }),
    });
    vs.note = result.cost_note ? `任务已排队 · ${result.cost_note}` : "任务已排队，成片会出现在作品集。";
    vs.noteError = false;
    vs.preflight = null;
    await refreshVideoStudio();
    renderVideoStudio();
  } catch (error) {
    vs.note = error.message;
    vs.noteError = true;
    vs.busy = false;
    const note = document.querySelector("#vs-note");
    if (note) { note.textContent = error.message; note.classList.add("is-error"); }
    if (button) { button.disabled = false; button.innerHTML = '<span aria-hidden="true">▶</span>生成视频'; }
  }
}

function startVideoStudioPolling() {
  stopVideoStudioPolling();
  videoStudioPollTimer = setInterval(async () => {
    if (state.viewMode !== "video-studio") { stopVideoStudioPolling(); return; }
    try {
      const [jobs, clips] = await Promise.all([
        api("/api/video-studio/jobs"),
        api("/api/video-studio/clips"),
      ]);
      const vs = videoStudioState();
      const wasBusy = vs.jobs.some((j) => ["queued", "submitting", "polling"].includes(j.status));
      vs.jobs = jobs.jobs || [];
      vs.clips = clips.clips || [];
      vs.clipCounts = clips.counts || {};
      vs.totalAll = clips.total_all || 0;
      const stillBusy = vs.jobs.some((j) => ["queued", "submitting", "polling"].includes(j.status));
      if (!stillBusy) {
        vs.busy = false;
        stopVideoStudioPolling();
        const done = vs.jobs[0];
        if (done?.status === "completed") { vs.note = "视频已生成，见下方作品集。"; vs.noteError = false; }
        else if (done?.error) { vs.note = done.error; vs.noteError = true; }
      } else if (!wasBusy) {
        vs.busy = true;
      }
      renderVideoStudio();
    } catch (_) { /* 轮询失败不打扰用户，下轮继续 */ }
  }, 4000);
}

function stopVideoStudioPolling() {
  if (videoStudioPollTimer) {
    clearInterval(videoStudioPollTimer);
    videoStudioPollTimer = null;
  }
}

async function showVideoStudio() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  await refreshVideoStudio();
  renderVideoStudio();
}

function renderImageStudio() {
  const studio = studioState();
  state.viewMode = "image-studio";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "图片创作";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();

  const ratioOptions = (studio.aspectRatios.length ? studio.aspectRatios : Object.keys(STUDIO_RATIO_VALUES))
    .map((ratio) => `<option value="${escapeHTML(ratio)}" ${studio.ratio === ratio ? "selected" : ""}>${escapeHTML(ratio)}</option>`)
    .join("");
  const countOptions = Array.from({ length: Math.max(1, studio.maxBatch) }, (_, index) => index + 1)
    .map((value) => `<option value="${value}" ${Number(studio.count) === value ? "selected" : ""}>${value} 张</option>`)
    .join("");
  const presetChips = studio.presets.map((preset) => `
      <button class="studio-chip" type="button" data-studio-preset="${escapeHTML(preset.id)}"
        aria-pressed="${studio.preset === preset.id}">
        <strong>${escapeHTML(preset.label)}</strong>
        <small>${escapeHTML(preset.description || "")} · ${escapeHTML(preset.aspect_ratio || "")}</small>
      </button>`).join("");

  workspace.innerHTML = `<section class="image-screen" aria-labelledby="studio-title">
    <header class="studio-hero">
      <p class="section-kicker">图片创作</p>
      <h1 id="studio-title">一句话，出一套能直接用的图。</h1>
      <p>电商主图、种草图、广告海报、社媒方图、Banner 一次生成。选好场景和风格，生成的图片进本地媒体库，可下载、可继续迭代。</p>
    </header>

    <form class="studio-form" id="studio-form">
      <label class="studio-prompt" for="studio-prompt">
        <span>要生成什么 <small>⌘/Ctrl + Enter 直接生成</small></span>
        <textarea id="studio-prompt" rows="3" maxlength="${studio.maxPromptChars}"
          placeholder="例：白色陶瓷咖啡杯放在大理石台面，旁边散落几颗咖啡豆，柔和侧光，背景干净">${escapeHTML(studio.prompt)}</textarea>
      </label>

      <fieldset class="studio-presets">
        <legend>投放场景</legend>
        <div class="studio-chip-row">${presetChips}</div>
      </fieldset>

      <div class="studio-row">
        <label for="studio-style">风格
          <select id="studio-style">${studio.styles.map((item) => `<option value="${escapeHTML(item.id)}" ${studio.style === item.id ? "selected" : ""}>${escapeHTML(item.label)}</option>`).join("")}</select>
        </label>
        <label for="studio-ratio">画幅
          <select id="studio-ratio"><option value="">跟随场景（推荐）</option>${ratioOptions}</select>
        </label>
        <label for="studio-count">数量
          <select id="studio-count">${countOptions}</select>
        </label>
      </div>

      <div class="studio-reference-row">
        <label for="studio-reference">参考图 <small>Agnes 图像模型会把它一起提交做图生图；不支持图像输入的模型只做本地取色</small>
          <select id="studio-reference">${studioReferenceChoices(studio)}</select>
        </label>
        <img id="studio-reference-preview" class="studio-reference-preview" alt="参考图预览" hidden />
      </div>

      <div class="studio-actions">
        <button class="button button-primary" id="studio-generate" type="submit" ${studio.busy ? "disabled" : ""}>${studio.busy ? "正在生成…" : "生成图片"}</button>
        <button class="button button-subtle" type="button" id="studio-retry-failed" ${(studio.failures || []).length ? "" : "hidden"}>重试失败的 ${(studio.failures || []).length} 张</button>
        <button class="button button-subtle" type="button" id="studio-resolve-uncertain" ${studio.uncertainSubmissionPending ? "" : "hidden"}>已核对，不再重试</button>
        <span class="studio-note${studio.noteError ? " is-error" : ""}" role="status" id="studio-note">${escapeHTML(studio.note || studioProviderNote(studio))}</span>
      </div>
    </form>

    <section class="studio-gallery-section" aria-labelledby="studio-gallery-title">
      <header class="studio-gallery-heading">
        <h2 id="studio-gallery-title">作品集</h2>
        <div class="studio-gallery-tools">
          <label class="studio-search" for="studio-search"><span class="sr-only">搜索作品</span>
            <input id="studio-search" type="search" placeholder="搜索提示词、场景或风格" value="${escapeHTML(studio.search)}" /></label>
          <span id="studio-gallery-count"></span>
        </div>
      </header>
      <div class="studio-filters" id="studio-filters" role="group" aria-label="按场景筛选"></div>
      <div class="studio-gallery" id="studio-gallery">${studioGalleryHTML(studio)}</div>
      <button class="button button-subtle studio-more" id="studio-load-more" type="button" hidden>加载更多</button>
    </section>
  </section>`;
  updateStudioGalleryRegion();
}

function updateStudioGalleryRegion() {
  const studio = studioState();
  const gallery = document.querySelector("#studio-gallery");
  if (!gallery) return;
  gallery.innerHTML = studioGalleryHTML(studio);
  const filters = document.querySelector("#studio-filters");
  if (filters) filters.innerHTML = studioFiltersHTML(studio);
  const count = document.querySelector("#studio-gallery-count");
  if (count) {
    const filtering = studio.filterPreset !== "all" || studio.search.trim();
    count.textContent = studio.totalAll
      ? (filtering ? `筛出 ${studio.total} 张 / 共 ${studio.totalAll} 张` : `共 ${studio.totalAll} 张`)
      : "";
  }
  const more = document.querySelector("#studio-load-more");
  if (more) more.hidden = studio.nextOffset == null;
  const reference = document.querySelector("#studio-reference");
  if (reference) {
    reference.innerHTML = studioReferenceChoices(studio);
    updateStudioReferencePreview();
  }
}

function studioQueryString(studio, extra = {}) {
  const params = new URLSearchParams({ limit: "30" });
  if (studio.filterPreset !== "all") params.set("preset", studio.filterPreset);
  const needle = studio.search.trim();
  if (needle) params.set("q", needle);
  if (extra.offset != null) params.set("offset", String(extra.offset));
  return params.toString();
}

function applyStudioListing(studio, listed, { append = false } = {}) {
  studio.images = append ? studio.images.concat(listed.images || []) : (listed.images || []);
  studio.nextOffset = listed.next_offset;
  studio.total = listed.total || 0;
  studio.totalAll = listed.total_all || 0;
  studio.counts = listed.counts || {};
  studio.loaded = true;
}

async function loadStudioGallery({ append = false, silent = false } = {}) {
  const studio = studioState();
  studio.loading = true;
  if (!silent) updateStudioGalleryRegion();
  try {
    const listed = await api(`/api/images?${studioQueryString(studio, { offset: append ? studio.nextOffset : null })}`);
    applyStudioListing(studio, listed, append);
    studio.noteError = false;
  } catch (error) {
    studio.note = error.message;
    studio.noteError = true;
    showStudioNote();
  } finally {
    studio.loading = false;
  }
  updateStudioGalleryRegion();
}

function showStudioNote() {
  const studio = studioState();
  const note = document.querySelector("#studio-note");
  if (!note) return;
  note.textContent = studio.note || studioProviderNote(studio);
  note.classList.toggle("is-error", Boolean(studio.noteError));
  const retry = document.querySelector("#studio-retry-failed");
  if (retry) {
    const pending = (studio.failures || []).length;
    retry.hidden = pending === 0;
    retry.textContent = `重试失败的 ${pending} 张`;
  }
  const resolveUncertain = document.querySelector("#studio-resolve-uncertain");
  if (resolveUncertain) resolveUncertain.hidden = !studio.uncertainSubmissionPending;
}

async function refreshImageStudio({ render = false } = {}) {
  const studio = studioState();
  studio.loading = true;
  try {
    const described = await api("/api/images/presets");
    studio.presets = described.presets || [];
    studio.styles = described.styles || [];
    studio.aspectRatios = described.aspect_ratios || [];
    studio.examples = described.examples || [];
    studio.provider = described.provider || null;
    studio.maxBatch = described.max_batch || 4;
    studio.maxPromptChars = described.max_prompt_chars || 1200;
    studio.dailyLimit = described.daily_media_limit || 0;
    studio.uncertainSubmissionPending = Boolean(described.uncertain_submission_pending);
    const listed = await api(`/api/images?${studioQueryString(studio)}`);
    applyStudioListing(studio, listed);
    studio.note = studio.uncertainSubmissionPending
      ? "上一次图片生成状态不确定。先核对供应商任务与账单；平台已阻止新的供应商请求。"
      : "";
    studio.noteError = studio.uncertainSubmissionPending;
  } catch (error) {
    studio.note = error.message;
    studio.noteError = true;
  } finally {
    studio.loading = false;
  }
  if (render) renderImageStudio();
  else {
    showStudioNote();
    updateStudioGalleryRegion();
  }
}

async function showImageStudio() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  clearPendingUploads();
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  state.chatHasMore = false;
  state.chatHistoryCursor = null;
  state.chatLoadingOlder = false;
  showNotice("");
  await refreshImageStudio();
  renderImageStudio();
  renderProjects();
}

function startStudioTimer() {
  clearInterval(studioTimer);
  const tick = () => {
    const studio = studioState();
    if (!studio.busy) return;
    const note = document.querySelector("#studio-note");
    if (!note) return;
    const seconds = Math.max(0, Math.floor((Date.now() - (studio.busyStartedAt || Date.now())) / 1000));
    note.textContent = `正在生成，已等 ${seconds} 秒（单张通常十几秒）…`;
    note.classList.remove("is-error");
  };
  tick();
  studioTimer = setInterval(tick, 1000);
}

function stopStudioTimer() {
  clearInterval(studioTimer);
  studioTimer = null;
}

function setStudioBusy(busy) {
  const studio = studioState();
  studio.busy = busy;
  studio.busyStartedAt = busy ? Date.now() : null;
  const button = document.querySelector("#studio-generate");
  if (button) {
    button.disabled = busy;
    button.textContent = busy ? "正在生成…" : "生成图片";
  }
  if (busy) startStudioTimer();
  else stopStudioTimer();
}

async function generateStudioImages(overrides = {}) {
  const studio = studioState();
  const promptField = document.querySelector("#studio-prompt");
  const prompt = String(overrides.prompt ?? promptField?.value ?? "").trim();
  if (prompt.length < 2) {
    studio.note = "请先写下要生成什么，至少两个字。";
    studio.noteError = true;
    showStudioNote();
    promptField?.focus();
    return;
  }
  if (studio.busy) return;
  let confirmUncertain = false;
  if (studio.uncertainSubmissionPending) {
    confirmUncertain = window.confirm(
      "上一次图片生成状态不确定。请先核对供应商任务与账单；如果尚未核对，请取消。\n\n确认后会发起新的生成请求，不能撤销供应商已接受的任务。"
    );
    if (!confirmUncertain) return;
  }
  studio.prompt = prompt;
  if (promptField && promptField.value !== prompt) promptField.value = prompt;
  studio.note = "";
  studio.noteError = false;
  setStudioBusy(true);
  try {
    const payload = {
      prompt,
      preset: overrides.preset || studio.preset,
      style: overrides.style || studio.style,
      aspect_ratio: overrides.ratio || studio.ratio || null,
      count: Number(overrides.count || studio.count) || 1,
      reference_image_id: (overrides.referenceId ?? studio.referenceId) || null,
      confirm_uncertain: confirmUncertain,
    };
    const created = await api("/api/images/generate", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const images = created.images || [];
    const failures = created.failures || [];
    studio.failures = failures;
    studio.lastRequest = payload;
    studio.uncertainSubmissionPending = Boolean(created.uncertain_submission_pending);
    if (studio.uncertainSubmissionPending) {
      studio.note = images.length
        ? `已生成 ${images.length} 张；另有图片请求状态不确定。平台已暂停后续提交，请先核对供应商任务与账单。`
        : "图片生成状态不确定。平台已暂停后续请求，请先核对供应商任务与账单。";
      studio.noteError = true;
    } else {
      studio.note = images.length
        ? (failures.length
            ? `已生成 ${images.length} 张，${failures.length} 张失败（${failures[0].error}）。成功的已存进作品集，可稍后重试。`
            : `已生成 ${images.length} 张，存进本地作品集（${studioFormatDuration(images[0].duration_ms) || "几十秒"}）。`)
        : "已提交生成。";
      studio.noteError = images.length === 0;
    }
    // 生成后回到「全部」并清空搜索，保证新图一定可见
    studio.filterPreset = "all";
    studio.search = "";
    const listed = await api(`/api/images?${studioQueryString(studio)}`);
    applyStudioListing(studio, listed);
    updateStudioGalleryRegion();
  } catch (error) {
    if (error.status === 409 && String(error.message).includes("图片生成状态不确定")) {
      studio.uncertainSubmissionPending = true;
    }
    studio.note = error.message;
    studio.noteError = true;
  } finally {
    setStudioBusy(false);
    showStudioNote();
  }
}

async function resolveStudioUncertainty() {
  const studio = studioState();
  if (!studio.uncertainSubmissionPending) return;
  const confirmed = window.confirm(
    "仅在你已核对供应商任务与账单，并确定不需要重新提交时继续。此操作只解除本机重试保护，不会取消供应商任务。"
  );
  if (!confirmed) return;
  try {
    const result = await api("/api/images/uncertain/resolve", { method: "POST", body: "{}" });
    studio.uncertainSubmissionPending = Boolean(result.uncertain_submission_pending);
    studio.note = "已记录核对结果；平台不会自动重试。之后的新生成仍需你主动提交。";
    studio.noteError = false;
  } catch (error) {
    studio.note = error.message;
    studio.noteError = true;
  }
  showStudioNote();
}

async function deleteStudioImage(imageId) {
  const studio = studioState();
  try {
    await api(`/api/images/${encodeURIComponent(imageId)}`, { method: "DELETE" });
    studio.images = studio.images.filter((image) => image.id !== imageId);
    studio.total = Math.max(0, studio.total - 1);
    studio.totalAll = Math.max(0, studio.totalAll - 1);
    studio.note = "已删除这张图片。";
    studio.noteError = false;
    const listed = await api(`/api/images?${studioQueryString(studio)}`);
    applyStudioListing(studio, listed);
  } catch (error) {
    studio.note = error.message;
    studio.noteError = true;
  }
  updateStudioGalleryRegion();
  showStudioNote();
}

function studioImageById(imageId) {
  return studioState().images.find((image) => image.id === imageId) || null;
}

function retryFailedStudioImages() {
  const studio = studioState();
  const pending = (studio.failures || []).length;
  if (!pending) return;
  const last = studio.lastRequest || {};
  generateStudioImages({
    prompt: last.prompt ?? studio.prompt,
    preset: last.preset,
    style: last.style,
    ratio: last.aspect_ratio ?? undefined,
    referenceId: last.reference_image_id ?? undefined,
    count: pending,
  });
}

function bindImageStudioEvents() {
  workspace.addEventListener("submit", (event) => {
    if (event.target.id !== "studio-form") return;
    event.preventDefault();
    generateStudioImages();
  });

  workspace.addEventListener("keydown", (event) => {
    if (event.target.id !== "studio-prompt") return;
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      generateStudioImages();
    }
  });

  workspace.addEventListener("input", (event) => {
    const studio = studioState();
    if (event.target.id === "studio-prompt") studio.prompt = event.target.value;
    if (event.target.id === "studio-search") {
      studio.search = event.target.value;
      clearTimeout(studioSearchTimer);
      studioSearchTimer = setTimeout(() => loadStudioGallery(), 350);
    }
  });

  workspace.addEventListener("change", (event) => {
    const studio = studioState();
    if (event.target.id === "studio-style") studio.style = event.target.value;
    if (event.target.id === "studio-ratio") studio.ratio = event.target.value;
    if (event.target.id === "studio-count") studio.count = Number(event.target.value);
    if (event.target.id === "studio-reference") {
      studio.referenceId = event.target.value;
      updateStudioReferencePreview();
    }
  });

  workspace.addEventListener("click", (event) => {
    const studio = studioState();
    const preset = event.target.closest("[data-studio-preset]");
    if (preset) {
      studio.preset = preset.dataset.studioPreset;
      studio.ratio = "";
      renderImageStudio();
      return;
    }
    const filter = event.target.closest("[data-studio-filter]");
    if (filter) {
      studio.filterPreset = filter.dataset.studioFilter;
      loadStudioGallery();
      return;
    }
    const example = event.target.closest("[data-studio-example]");
    if (example) {
      studio.prompt = example.dataset.studioExample || "";
      const field = document.querySelector("#studio-prompt");
      if (field) {
        field.value = studio.prompt;
        field.focus();
      }
      return;
    }
    const variant = event.target.closest("[data-studio-variant]");
    if (variant) {
      const image = studioImageById(variant.dataset.studioVariant);
      if (image) {
        generateStudioImages({
          prompt: image.prompt,
          preset: image.preset,
          style: image.style,
          ratio: image.aspect_ratio,
        });
      }
      return;
    }
    const reuse = event.target.closest("[data-studio-reuse]");
    if (reuse) {
      const image = studioImageById(reuse.dataset.studioReuse);
      if (image) {
        studio.prompt = image.prompt;
        studio.preset = image.preset;
        studio.style = image.style;
        studio.ratio = image.aspect_ratio;
        renderImageStudio();
        document.querySelector("#studio-prompt")?.focus();
      }
      return;
    }
    const toShot = event.target.closest("[data-studio-to-shot]");
    if (toShot) {
      openStudioShotDialog(toShot.dataset.studioToShot);
      return;
    }
    const remove = event.target.closest("[data-studio-delete]");
    if (remove) {
      deleteStudioImage(remove.dataset.studioDelete);
      return;
    }
    if (event.target.closest("#studio-retry-failed")) {
      retryFailedStudioImages();
      return;
    }
    if (event.target.closest("#studio-resolve-uncertain")) {
      resolveStudioUncertainty();
      return;
    }
    if (event.target.closest("#studio-load-more")) {
      loadStudioGallery({ append: true });
    }
  });
  document.querySelector("#studio-shot-project")?.addEventListener("change", studioShotProjectChanged);
  document.querySelector("#studio-shot-form")?.addEventListener("submit", confirmStudioShotImport);
  document.querySelector("#studio-shot-cancel")?.addEventListener("click", () => studioShotDialog.close());
}

const studioShotDialog = document.querySelector("#studio-shot-dialog");
let studioShotImageId = null;
let studioShotProjects = [];

function fillStudioShotShots(project) {
  const select = document.querySelector("#studio-shot-shot");
  const shots = project?.workflow?.video?.shots;
  const list = Array.isArray(shots) ? shots : [];
  select.innerHTML = list.length
    ? list.map((shot) => `<option value="${escapeHTML(shot.shot_id)}">${escapeHTML(shot.shot_id)}${shot.description ? " · " + escapeHTML(String(shot.description).slice(0, 18)) : ""}</option>`).join("")
    : '<option value="">该项目还没有镜头</option>';
  select.disabled = !list.length;
  document.querySelector("#studio-shot-confirm").disabled = !list.length;
  document.querySelector("#studio-shot-note").textContent = list.length
    ? "导入会创建新的关键帧版本，仍需在该镜头里人工确认后才能用于视频。"
    : "这个项目还没有镜头；请先在创作流程里生成分镜。";
}

async function openStudioShotDialog(imageId) {
  studioShotImageId = imageId;
  const note = document.querySelector("#studio-shot-note");
  const projectSelect = document.querySelector("#studio-shot-project");
  projectSelect.disabled = true;
  document.querySelector("#studio-shot-confirm").disabled = true;
  note.textContent = "正在读取项目…";
  if (!studioShotDialog.open) studioShotDialog.showModal();
  try {
    const listed = await api("/api/projects?view=summary");
    studioShotProjects = (Array.isArray(listed) ? listed : []).filter((project) => !project.archived);
    if (!studioShotProjects.length) {
      projectSelect.innerHTML = '<option value="">没有可用的项目</option>';
      note.textContent = "先创建一个创作流程，再回来导入关键帧。";
      return;
    }
    projectSelect.disabled = false;
    projectSelect.innerHTML = studioShotProjects
      .map((project) => `<option value="${escapeHTML(project.id)}">${escapeHTML(project.title || project.id)}</option>`)
      .join("");
    // 默认选已有镜头阶段的视频项目，省掉手动翻找
    const preferred = studioShotProjects.find((project) => project.active_stage === "video")
      || studioShotProjects[0];
    projectSelect.value = preferred.id;
    const full = await api(`/api/projects/${encodeURIComponent(preferred.id)}`);
    projectSelect.dataset.updatedAt = full.updated_at || "";
    fillStudioShotShots(full);
  } catch (error) {
    note.textContent = error.message;
  }
}

async function studioShotProjectChanged() {
  const projectSelect = document.querySelector("#studio-shot-project");
  const note = document.querySelector("#studio-shot-note");
  const projectId = projectSelect.value;
  if (!projectId) return;
  note.textContent = "正在读取镜头…";
  try {
    const full = await api(`/api/projects/${encodeURIComponent(projectId)}`);
    projectSelect.dataset.updatedAt = full.updated_at || "";
    fillStudioShotShots(full);
  } catch (error) {
    note.textContent = error.message;
  }
}

async function confirmStudioShotImport(event) {
  event.preventDefault();
  const projectSelect = document.querySelector("#studio-shot-project");
  const shotSelect = document.querySelector("#studio-shot-shot");
  const button = document.querySelector("#studio-shot-confirm");
  const note = document.querySelector("#studio-shot-note");
  if (!studioShotImageId || !projectSelect.value || !shotSelect.value) return;
  button.disabled = true;
  note.textContent = "正在导入…";
  try {
    await api(
      `/api/projects/${encodeURIComponent(projectSelect.value)}/shots/${encodeURIComponent(shotSelect.value)}/image/from-studio`,
      {
        method: "POST",
        body: JSON.stringify({
          image_id: studioShotImageId,
          expected_updated_at: projectSelect.dataset.updatedAt || null,
        }),
      },
    );
    studioShotDialog.close();
    showNotice(`已导入为 ${shotSelect.value} 的关键帧；请到该镜头检查并确认后再生视频。`, false);
  } catch (error) {
    note.textContent = error.message;
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function seriesAssetKindLabel(kind) {
  return ({ character: "人物", location: "场景", prop: "道具" })[kind] || "资产";
}

async function refreshSeries() {
  state.series = await api("/api/series");
}

async function refreshBrandKits() {
  state.brandKits = await api("/api/brand-kits");
}

async function showBrandKitLibrary() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  clearPendingUploads();
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  state.chatHasMore = false;
  state.chatHistoryCursor = null;
  state.chatLoadingOlder = false;
  showNotice("");
  try {
    await refreshBrandKits();
    renderBrandKitLibrary();
    renderProjects();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function brandKitFactsText(kit) {
  return (kit?.facts || []).map((fact) => `${fact.claim} | ${fact.source_url} | ${fact.confirmed_by_user ? "已核验" : "未核验"}`).join("\n");
}

function brandKitFormMarkup(kit = null) {
  const prefix = kit ? `brand-kit-${kit.id}` : "new-brand-kit";
  const facts = brandKitFactsText(kit);
  const logoUrl = kit?.logo_asset?.asset_url ? safeMediaUrl(kit.logo_asset.asset_url) : "";
  return `<form class="series-form brand-kit-form" data-brand-kit-form ${kit ? `data-brand-kit-id="${escapeHTML(kit.id)}"` : ""}>
    <h2>${kit ? "编辑品牌资料包" : "建立品牌资料包"}</h2>
    <label for="${prefix}-name">品牌名称<input id="${prefix}-name" name="name" required maxlength="120" value="${escapeHTML(kit?.name || "")}" placeholder="例如：星火 API 网关" /></label>
    <label for="${prefix}-website">官网地址<input id="${prefix}-website" name="website_url" type="url" maxlength="2000" value="${escapeHTML(kit?.website_url || "")}" placeholder="https://example.com" /></label>
    <label for="${prefix}-positioning">品牌定位<textarea id="${prefix}-positioning" name="positioning" maxlength="2000" rows="2" placeholder="产品是什么、为谁解决什么问题；避免未经证实的承诺。">${escapeHTML(kit?.positioning || "")}</textarea></label>
    <label for="${prefix}-voice">表达语气<textarea id="${prefix}-voice" name="voice_style" maxlength="1200" rows="2" placeholder="例如：专业、直接、克制；避免夸张承诺。">${escapeHTML(kit?.voice_style || "")}</textarea></label>
    <label for="${prefix}-visual">视觉规范<textarea id="${prefix}-visual" name="visual_guidelines" maxlength="2000" rows="2" placeholder="品牌色、字体或影像方向；不要把抽象示意图伪装为真实界面。">${escapeHTML(kit?.visual_guidelines || "")}</textarea></label>
    <label for="${prefix}-facts">产品事实、来源与核验状态<textarea id="${prefix}-facts" name="facts_text" maxlength="24000" rows="5" placeholder="每行：事实 | https://来源地址 | 已核验/未核验。仅明确标记“已核验”的事实会进入生成提示。">${escapeHTML(facts)}</textarea></label>
    <p class="form-note">来源由你提供，系统不会自动抓取或核验网页。每条事实都必须附 HTTPS 来源；未核验内容会保留在资料包中，但不作为已知产品事实传给生成模型。</p>
    ${kit ? `<div class="brand-kit-logo-tools"><label for="${prefix}-logo">官方 Logo（PNG / JPEG / WebP，≤ 5 MiB）<input id="${prefix}-logo" type="file" accept="image/png,image/jpeg,image/webp" data-brand-logo-file /></label><button class="button button-subtle" type="button" data-upload-brand-logo aria-label="上传 ${escapeHTML(kit.name)} 官方 Logo" disabled>上传 Logo</button>${logoUrl ? `<img src="${logoUrl}" alt="${escapeHTML(kit.name)} 官方 Logo 参考" loading="lazy">` : "<span>尚未上传 Logo。</span>"}</div>` : ""}
    ${kit ? `<label class="brand-kit-archive-toggle" for="${prefix}-archived"><input id="${prefix}-archived" name="archived" type="checkbox" ${kit.archived ? "checked" : ""}> 归档资料包（可恢复，不会删除历史项目快照）</label>` : ""}
    <p class="series-form-status" data-brand-kit-status role="status" aria-live="polite"></p>
    <div class="series-form-actions"><button class="button button-primary" type="submit" ${kit ? `aria-label="保存 ${escapeHTML(kit.name)} 品牌资料包"` : ""}>${kit ? "保存资料包" : "创建资料包"}</button></div>
  </form>`;
}

function renderBrandKitLibrary() {
  state.viewMode = "brand-kit-library";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "品牌资料";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  const activeKits = state.brandKits.filter((kit) => !kit.archived);
  const archivedKits = state.brandKits.filter((kit) => kit.archived);
  workspace.innerHTML = `<section class="series-screen brand-kit-screen">
    <header class="series-heading"><div><p class="section-kicker">营销内容 · 可复用品牌事实</p><h1>品牌资料包</h1>
      <p>集中维护品牌定位、表达语气、视觉规范、官方 Logo 和带来源的产品事实。关联项目时会保存不可变快照；资料包变更不会静默修改旧项目。此处不会调用模型或媒体供应商。</p></div>
      <div class="series-heading-tools"><button class="button button-primary" type="button" id="show-brand-kit-create" aria-expanded="false" aria-controls="brand-kit-create-container">新建品牌资料</button></div></header>
    <div id="brand-kit-create-container" class="brand-kit-create-container" hidden>${brandKitFormMarkup()}</div>
    ${activeKits.length ? `<div class="brand-kit-list">${activeKits.map((kit) => `<details class="brand-kit-detail"><summary><strong>${escapeHTML(kit.name)}</strong><span>${escapeHTML(kit.website_url || "未填写官网")} · v${escapeHTML(kit.version)} · ${kit.revision_count || 0} 个旧版本</span></summary>${brandKitFormMarkup(kit)}</details>`).join("")}</div>` : `<div class="series-empty"><span class="series-empty-mark" aria-hidden="true">◇</span><h2>还没有品牌资料包</h2><p>先添加可引用的来源和品牌规范，再在新项目或现有营销项目中关联。</p><button class="button button-subtle" type="button" id="brand-kit-empty-create" aria-expanded="false" aria-controls="brand-kit-create-container">建立第一个资料包</button></div>`}
    ${archivedKits.length ? `<section class="brand-kit-archived"><h2>已归档</h2><ul>${archivedKits.map((kit) => `<li><span>${escapeHTML(kit.name)} · v${escapeHTML(kit.version)}</span><button class="button button-subtle" type="button" data-restore-brand-kit="${escapeHTML(kit.id)}" aria-label="恢复 ${escapeHTML(kit.name)} 品牌资料包">恢复</button></li>`).join("")}</ul></section>` : ""}
  </section>`;
  const createContainer = workspace.querySelector("#brand-kit-create-container");
  const openCreate = () => {
    createContainer.hidden = false;
    workspace.querySelectorAll('[aria-controls="brand-kit-create-container"]').forEach((button) => {
      button.setAttribute("aria-expanded", "true");
    });
    createContainer.querySelector('[name="name"]').focus();
  };
  workspace.querySelector("#show-brand-kit-create")?.addEventListener("click", openCreate);
  workspace.querySelector("#brand-kit-empty-create")?.addEventListener("click", openCreate);
  workspace.querySelectorAll("[data-brand-kit-form]").forEach((form) => form.addEventListener("submit", saveBrandKitForm));
  workspace.querySelectorAll("[data-brand-logo-file]").forEach((input) => input.addEventListener("change", () => {
    const form = input.closest("[data-brand-kit-form]");
    const uploadButton = form?.querySelector("[data-upload-brand-logo]");
    if (uploadButton) uploadButton.disabled = !input.files?.[0];
  }));
  workspace.querySelectorAll("[data-upload-brand-logo]").forEach((button) => button.addEventListener("click", () => uploadBrandKitLogo(button)));
  workspace.querySelectorAll("[data-restore-brand-kit]").forEach((button) => button.addEventListener("click", () => restoreBrandKit(button.dataset.restoreBrandKit)));
}

function parseBrandKitFacts(value) {
  return String(value || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean).map((line) => {
    const parts = line.split("|").map((part) => part.trim());
    const marker = parts.length >= 3 ? parts.pop() : "未核验";
    const source_url = parts.pop() || "";
    const claim = parts.join(" | ").trim();
    if (!claim || !source_url) throw new Error("产品事实格式错误：每行请填写“事实 | HTTPS 来源 | 已核验/未核验”。");
    return { claim, source_url, confirmed_by_user: marker === "已核验" };
  });
}

async function saveBrandKitForm(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const status = form.querySelector("[data-brand-kit-status]");
  const submit = form.querySelector('[type="submit"]');
  const values = new FormData(form);
  const kitId = form.dataset.brandKitId;
  const archived = form.querySelector('[name="archived"]')?.checked;
  let payload;
  try {
    if (kitId && state.brandKits.find((kit) => kit.id === kitId)?.archived && archived) {
      throw new Error("请先使用归档列表中的“恢复”按钮，再编辑资料内容。");
    }
    payload = {
      name: String(values.get("name") || "").trim(),
      website_url: String(values.get("website_url") || "").trim(),
      positioning: String(values.get("positioning") || "").trim(),
      voice_style: String(values.get("voice_style") || "").trim(),
      visual_guidelines: String(values.get("visual_guidelines") || "").trim(),
      facts: parseBrandKitFacts(values.get("facts_text")),
    };
    if (kitId) {
      const existingKit = state.brandKits.find((kit) => kit.id === kitId);
      if (!existingKit) throw new Error("找不到当前品牌资料包，请刷新列表后重试。");
      payload.archived = Boolean(archived);
      payload.expected_updated_at = existingKit.updated_at;
    }
  } catch (error) {
    status.textContent = error.message;
    return;
  }
  submit.disabled = true;
  status.textContent = "正在保存品牌资料…";
  try {
    const result = await api(kitId ? `/api/brand-kits/${encodeURIComponent(kitId)}` : "/api/brand-kits", {
      method: kitId ? "PUT" : "POST", body: JSON.stringify(payload),
    });
    await refreshBrandKits();
    renderBrandKitLibrary();
    showNotice(kitId ? `品牌资料已保存为 v${result.version}；已关联项目仍使用原快照。` : "品牌资料包已创建。", false);
  } catch (error) {
    status.textContent = error.message;
    submit.disabled = false;
  }
}

async function uploadBrandKitLogo(button) {
  const form = button.closest("[data-brand-kit-form]");
  const kitId = form?.dataset.brandKitId;
  const input = form?.querySelector("[data-brand-logo-file]");
  const file = input?.files?.[0];
  if (!kitId || !file) return;
  if (file.size > 5 * 1024 * 1024) {
    showNotice("品牌 Logo 不能超过 5 MiB。", true);
    return;
  }
  button.disabled = true;
  const kit = state.brandKits.find((item) => item.id === kitId);
  if (!kit) {
    showNotice("找不到当前品牌资料包，请刷新列表后重试。", true);
    return;
  }
  const data = new FormData();
  data.append("file", file);
  data.append("expected_updated_at", kit.updated_at);
  try {
    const response = await fetch(`/api/brand-kits/${encodeURIComponent(kitId)}/logo`, { method: "POST", body: data });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || `Logo 上传失败（${response.status}）`);
    await refreshBrandKits();
    renderBrandKitLibrary();
    showNotice("官方 Logo 已保存为新的资料包版本；不会自动合成到视频。", false);
  } catch (error) {
    button.disabled = false;
    showNotice(error.message, true);
  }
}

async function restoreBrandKit(brandKitId) {
  const button = workspace.querySelector(`[data-restore-brand-kit="${CSS.escape(brandKitId)}"]`);
  if (button) button.disabled = true;
  try {
    const kit = state.brandKits.find((item) => item.id === brandKitId);
    if (!kit) throw new Error("找不到当前品牌资料包，请刷新列表后重试。");
    await api(`/api/brand-kits/${encodeURIComponent(brandKitId)}`, {
      method: "PUT", body: JSON.stringify({ archived: false, expected_updated_at: kit.updated_at }),
    });
    await refreshBrandKits();
    renderBrandKitLibrary();
    showNotice("品牌资料包已恢复。", false);
  } catch (error) {
    if (button) button.disabled = false;
    showNotice(error.message, true);
  }
}

async function showSeriesLibrary() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  clearPendingUploads();
  state.project = null;
  state.viewStage = null;
  state.chatMessages = [];
  state.chatHasMore = false;
  state.chatHistoryCursor = null;
  state.chatLoadingOlder = false;
  showNotice("");
  try {
    await refreshSeries();
    renderSeriesLibrary();
    renderProjects();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function exportSeriesBundle(seriesId) {
  showNotice("正在打包系列、分集、对话和引用的本地媒体…", false);
  try {
    const response = await fetch(`/api/series/${encodeURIComponent(seriesId)}/export`);
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || `系列导出失败（${response.status}）`);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("content-disposition") || "";
    const filename = /filename="?([^";]+)"?/i.exec(disposition)?.[1] || "agent-platform-series.zip";
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.hidden = true;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showNotice("系列副本已准备下载；请在浏览器下载列表确认文件。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function importSeriesBundleFromFile(input) {
  const file = input.files?.[0];
  input.value = "";
  if (!file) return;
  if (file.size > 512 * 1024 * 1024) {
    showNotice("系列导入包超过 512 MiB 限制。", true);
    return;
  }
  const confirmed = await confirmInApp({
    title: "导入为新的系列副本？",
    message: "现有系列不会被覆盖。导入会复制系列资产、分集、聊天附件和引用的本地媒体；在途供应商任务不会恢复。导入包可能包含敏感创作内容，请仅导入可信文件。",
    confirmLabel: "导入系列副本",
    cancelLabel: "取消",
  });
  if (!confirmed) return;
  const button = document.querySelector("#import-series");
  if (button) button.disabled = true;
  showNotice("正在校验并导入系列副本…", false);
  try {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch("/api/series/import", { method: "POST", body: formData });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || `系列导入失败（${response.status}）`);
    await Promise.all([refreshSeries(), refreshProjects()]);
    await openSeriesDetail(result.series.id);
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];
    showNotice(`已导入新的系列副本。${warnings.length ? ` ${warnings.join(" ")}` : ""}`, false);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

function renderSeriesLibrary() {
  state.viewMode = "series-library";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "剧集与资产";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  workspace.innerHTML = `
    <section class="series-screen">
      <header class="series-heading">
        <div><p class="section-kicker">短剧 / 漫剧 · 连续性资料</p><h1>剧集与创作资产</h1><p>按系列整理分集、人物、场景和道具。归档只会停止新增，不会删除已有内容。</p></div>
        <div class="series-heading-tools"><button class="button button-subtle" id="import-series" type="button">导入系列副本</button>
          <input id="series-import-file" type="file" accept=".zip,application/zip" hidden aria-label="选择系列导入包" />
          <button class="button button-primary" id="show-series-create" type="button">新建系列</button></div>
      </header>
      <form id="series-create-form" class="series-form series-create-form" hidden>
        <h2>建立一个故事系列</h2>
        <label>系列名称<input name="title" required maxlength="120" placeholder="例如：雾港来信" /></label>
        <label>一句话梗概<textarea name="logline" maxlength="3000" rows="2" placeholder="故事的核心冲突或贯穿线索"></textarea></label>
        <label>系列视觉基调<textarea name="visual_style" maxlength="2000" rows="2" placeholder="跨集保持一致的色彩、媒介与影像质感"></textarea></label>
        <label>系列备注<textarea name="notes" maxlength="5000" rows="2" placeholder="节奏、世界规则或其他长期设定"></textarea></label>
        <p id="series-create-status" class="series-form-status" role="status" aria-live="polite"></p>
        <div class="series-form-actions"><button class="button button-subtle" id="cancel-series-create" type="button">取消</button><button class="button button-primary" type="submit">保存系列</button></div>
      </form>
      ${state.series.length ? `<div class="series-list">${state.series.map((series) => `
        <article class="series-list-row ${series.archived ? "is-archived" : ""}">
          <div class="series-list-copy"><div class="series-list-title"><h2>${escapeHTML(series.title)}</h2>${series.archived ? '<span class="series-archive-badge">已归档</span>' : ""}</div>
            <p>${escapeHTML(series.logline || "尚未填写系列梗概。")}</p><small>${series.episode_count} 集 · ${series.asset_count} 项有效资产</small></div>
          <button class="button button-subtle" type="button" data-open-series="${escapeHTML(series.id)}">管理系列</button>
        </article>`).join("")}</div>` : `
        <div class="series-empty"><span class="series-empty-mark" aria-hidden="true">▤</span><h2>还没有故事系列</h2><p>先建立系列，再添加跨集复用的人物、场景和道具设定。</p><button class="button button-subtle" id="series-empty-create" type="button">建立第一个系列</button></div>`}
    </section>`;
  const createForm = workspace.querySelector("#series-create-form");
  workspace.querySelector("#import-series")?.addEventListener("click", () => workspace.querySelector("#series-import-file")?.click());
  workspace.querySelector("#series-import-file")?.addEventListener("change", (event) => importSeriesBundleFromFile(event.currentTarget));
  const openCreate = () => { createForm.hidden = false; createForm.querySelector('[name="title"]').focus(); };
  workspace.querySelector("#show-series-create")?.addEventListener("click", openCreate);
  workspace.querySelector("#series-empty-create")?.addEventListener("click", openCreate);
  workspace.querySelector("#cancel-series-create")?.addEventListener("click", () => { createForm.hidden = true; });
  createForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = workspace.querySelector("#series-create-status");
    const submit = createForm.querySelector('[type="submit"]');
    submit.disabled = true;
    status.textContent = "正在保存系列…";
    try {
      const created = await api("/api/series", { method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(createForm).entries())) });
      await refreshSeries();
      await openSeriesDetail(created.id);
      showNotice("系列已建立。", false);
    } catch (error) {
      status.textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelectorAll("[data-open-series]").forEach((button) => {
    button.addEventListener("click", () => openSeriesDetail(button.dataset.openSeries));
  });
}

async function openSeriesDetail(seriesId) {
  try {
    const series = await api(`/api/series/${encodeURIComponent(seriesId)}`);
    renderSeriesDetail(series);
    renderProjects();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function renderSeriesAssetForm(asset = null) {
  const prefix = asset ? `asset-${asset.id}` : "new-series-asset";
  const value = (field) => escapeHTML(asset?.[field] || "");
  const kind = asset?.kind || "character";
  const media = Array.isArray(asset?.media) ? asset.media : [];
  const mediaGallery = media.length ? `<div class="series-asset-media-grid">${media.map((item) => {
    const url = safeMediaUrl(item.asset_url);
    return url ? `<figure><img src="${url}" alt="${escapeHTML(asset.name)}参考图：${escapeHTML(item.filename || "本地图片")}" loading="lazy" /><figcaption>${escapeHTML(item.filename || "本地图片")} · ${escapeHTML(Math.ceil((item.size || 0) / 1024))} KB</figcaption></figure>` : "";
  }).join("")}</div>` : '<p class="series-form-hint">尚未上传本地参考图。</p>';
  return `<form class="series-form series-asset-form" ${asset ? `data-series-asset-form="${escapeHTML(asset.id)}"` : 'id="new-series-asset-form"'}>
    <div class="form-row"><label for="${prefix}-kind">资产类型<select id="${prefix}-kind" name="kind"><option value="character" ${kind === "character" ? "selected" : ""}>人物</option><option value="location" ${kind === "location" ? "selected" : ""}>场景</option><option value="prop" ${kind === "prop" ? "selected" : ""}>道具</option></select></label>
      <label for="${prefix}-name">名称<input id="${prefix}-name" name="name" required maxlength="120" value="${value("name")}" /></label></div>
    <label for="${prefix}-description">设定<textarea id="${prefix}-description" name="description" maxlength="3000" rows="2">${value("description")}</textarea></label>
    <label for="${prefix}-visual">视觉提示<textarea id="${prefix}-visual" name="visual_prompt" maxlength="3000" rows="2" placeholder="用于跨集保持外观、色彩或构图一致">${value("visual_prompt")}</textarea></label>
    <label for="${prefix}-continuity">连续性备注<textarea id="${prefix}-continuity" name="continuity_notes" maxlength="3000" rows="2" placeholder="例如：右手腕始终佩戴旧表">${value("continuity_notes")}</textarea></label>
    ${asset ? `<section class="series-asset-media" aria-label="本地参考图"><h3>本地参考图</h3>${mediaGallery}<label for="${prefix}-media-files">添加图片 <small>PNG / JPEG / WebP，单张不超过 20 MiB，每项最多 8 张</small><input id="${prefix}-media-files" type="file" accept="image/png,image/jpeg,image/webp" multiple ${asset.archived ? "disabled" : ""} /></label><button class="button button-subtle" type="button" data-upload-series-asset-media="${escapeHTML(asset.id)}" ${asset.archived ? "disabled" : ""}>上传选中的图片</button><p class="series-form-status" data-asset-media-status="${escapeHTML(asset.id)}" role="status" aria-live="polite"></p></section>` : '<p class="series-form-hint">保存资产后，可为其添加本地参考图。</p>'}
    ${asset ? `<label class="series-archive-toggle"><input type="checkbox" name="archived" ${asset.archived ? "checked" : ""} />归档此资产（保留已有分集）</label>` : ""}
    <p class="series-form-status" role="status" aria-live="polite"></p>
    <div class="series-form-actions"><button class="button button-primary" type="submit">${asset ? "保存资产" : "添加资产"}</button></div>
  </form>`;
}

function renderEpisodeOutlineCard(episode) {
  const outline = episode.episode_outline || {};
  const status = outline.status === "approved" ? "作者已确认" : outline.content ? "草稿 · 待审核" : "尚未创建";
  const revisions = Array.isArray(outline.revisions) ? outline.revisions : [];
  return `<details class="episode-outline-card"><summary>可选分集大纲 · ${status}</summary>
    <p>大纲不是新的工作流阶段；生成后可修改，只有点击“确认大纲”后才会作为脚本参考。</p>
    <label for="episode-outline-${escapeHTML(episode.id)}">分集大纲<textarea id="episode-outline-${escapeHTML(episode.id)}" data-episode-outline-content="${escapeHTML(episode.id)}" maxlength="12000" rows="6" placeholder="可以先生成，也可以直接写入自己的分集规划">${escapeHTML(outline.content || "")}</textarea></label>
    <div class="episode-outline-actions"><button class="button button-subtle" type="button" data-episode-outline-generate="${escapeHTML(episode.id)}">生成 / 重生成草稿</button>
      <button class="button button-subtle" type="button" data-episode-outline-save="draft" data-episode-id="${escapeHTML(episode.id)}">保存为草稿</button>
      <button class="button button-primary" type="button" data-episode-outline-save="approved" data-episode-id="${escapeHTML(episode.id)}">确认大纲</button></div>
    ${revisions.length ? `<details class="episode-outline-history"><summary>历史版本（${revisions.length}）</summary><ol>${[...revisions].reverse().map((revision) => `<li><small>${escapeHTML(recordDate(revision.archived_at))} · ${escapeHTML(revision.reason || "旧版")}</small><p>${escapeHTML(revision.content || "")}</p></li>`).join("")}</ol></details>` : ""}
  </details>`;
}

async function generateEpisodeOutline(projectId) {
  const confirmed = await confirmInApp({
    title: "生成分集大纲草稿？",
    message: "将使用当前系列设定、已确认连续性和此前已确认剧本调用所选文本模型。生成内容不会自动视为既定剧情。",
    confirmLabel: "生成大纲草稿",
  });
  if (!confirmed) return;
  try {
    await api(`/api/projects/${encodeURIComponent(projectId)}/episode-outline/generate`, {
      method: "POST", body: JSON.stringify({ model: state.selectedModel || state.config?.default_model }),
    });
    if (state.currentSeriesId) await openSeriesDetail(state.currentSeriesId);
    showNotice("分集大纲草稿已生成；请编辑并显式确认后，再用于脚本创作。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function saveEpisodeOutline(projectId, status) {
  const textarea = workspace.querySelector(`[data-episode-outline-content="${CSS.escape(projectId)}"]`);
  if (!textarea) return;
  try {
    await api(`/api/projects/${encodeURIComponent(projectId)}/episode-outline`, {
      method: "PUT", body: JSON.stringify({ content: textarea.value, status }),
    });
    const seriesId = state.currentSeriesId;
    if (seriesId) await openSeriesDetail(seriesId);
    showNotice(status === "approved" ? "分集大纲已确认，可作为本集剧本参考。" : "分集大纲草稿已保存。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

function renderSeriesDetail(series) {
  state.currentSeriesId = series.id;
  state.viewMode = "series-detail";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = series.title;
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  const episodes = Array.isArray(series.episodes) ? series.episodes : [];
  const assets = Array.isArray(series.assets) ? series.assets : [];
  const continuityEntries = Array.isArray(series.continuity_entries) ? series.continuity_entries : [];
  const approvedSources = episodes.flatMap((episode) => ["script", "prompt", "storyboard", "scenes"]
    .filter((stageId) => episode.workflow?.[stageId]?.status === "approved" && episode.workflow?.[stageId]?.content)
    .map((stageId) => ({
      value: `${episode.id}::${stageId}`,
      label: `EP${String(episode.episode_number || 0).padStart(2, "0")} · ${episode.title} · ${stageLabel(stageId)}`,
    })));
  const continuityKinds = { fact: "既定事实", event: "已发生事件", relationship: "关系变化", clue: "线索", open_thread: "未解线索", constraint: "创作约束" };
  const continuityStatuses = { confirmed: "已确认", open: "待解决", resolved: "已解决", archived: "已归档" };
  workspace.innerHTML = `
    <section class="series-screen series-detail-screen">
      <div class="series-detail-nav"><button class="record-back-button" id="back-to-series-list" type="button">← 返回系列列表</button>${series.archived ? '<span class="series-archive-badge">已归档 · 仍可查看</span>' : ""}</div>
      <header class="series-heading series-detail-heading"><div><p class="section-kicker">短剧 / 漫剧系列</p><h1>${escapeHTML(series.title)}</h1><p>${escapeHTML(series.logline || "尚未填写系列梗概。")}</p></div>
        <div class="series-heading-actions"><button class="button button-subtle" id="export-series" type="button">导出系列副本</button>
          <button class="button button-primary" id="new-series-episode" type="button" ${series.archived ? "disabled" : ""}>新建分集</button></div></header>
      <div class="series-detail-grid">
        <section class="series-panel" aria-labelledby="series-settings-title"><h2 id="series-settings-title">系列设定</h2>
          <form id="series-update-form" class="series-form">
            <label for="series-title">系列名称<input id="series-title" name="title" required maxlength="120" value="${escapeHTML(series.title)}" /></label>
            <label for="series-logline">一句话梗概<textarea id="series-logline" name="logline" maxlength="3000" rows="3">${escapeHTML(series.logline)}</textarea></label>
            <label for="series-genre">题材<input id="series-genre" name="genre" maxlength="300" value="${escapeHTML(series.genre || "")}" /></label>
            <label for="series-world-setting">世界设定<textarea id="series-world-setting" name="world_setting" maxlength="5000" rows="4">${escapeHTML(series.world_setting || "")}</textarea></label>
            <label for="series-central-theme">核心主题<textarea id="series-central-theme" name="central_theme" maxlength="2000" rows="3">${escapeHTML(series.central_theme || "")}</textarea></label>
            <label for="series-season-arc">季 / 主线弧光<textarea id="series-season-arc" name="season_arc" maxlength="5000" rows="4">${escapeHTML(series.season_arc || "")}</textarea></label>
            <label for="series-character-arcs">主要人物弧光<textarea id="series-character-arcs" name="character_arcs" maxlength="5000" rows="4">${escapeHTML(series.character_arcs || "")}</textarea></label>
            <label for="series-ending">计划结局<textarea id="series-ending" name="ending" maxlength="3000" rows="3">${escapeHTML(series.ending || "")}</textarea></label>
            <label for="series-tone">叙事基调<input id="series-tone" name="tone" maxlength="1000" value="${escapeHTML(series.tone || "")}" /></label>
            <label for="series-boundaries">内容边界<textarea id="series-boundaries" name="content_boundaries" maxlength="2000" rows="3">${escapeHTML(series.content_boundaries || "")}</textarea></label>
            <label for="series-visual-style">系列视觉基调<textarea id="series-visual-style" name="visual_style" maxlength="2000" rows="3">${escapeHTML(series.visual_style)}</textarea></label>
            <label for="series-notes">系列备注<textarea id="series-notes" name="notes" maxlength="5000" rows="3">${escapeHTML(series.notes)}</textarea></label>
            <label class="series-archive-toggle"><input type="checkbox" name="archived" ${series.archived ? "checked" : ""} />归档系列（保留已有分集和资产）</label>
            <button class="button button-primary" type="submit">保存系列设定</button>
          </form>
        </section>
        <section class="series-panel" aria-labelledby="series-episodes-title"><div class="series-panel-heading"><div><h2 id="series-episodes-title">分集</h2><p>${episodes.length} 集，按集数排序</p></div></div>
          ${episodes.length ? `<ol class="series-episode-list">${episodes.map((episode) => `<li><button type="button" data-open-episode="${escapeHTML(episode.id)}"><span>EP${String(episode.episode_number || 0).padStart(2, "0")}</span><strong>${escapeHTML(episode.title)}</strong></button><small>${escapeHTML(stageLabel(episode.active_stage))}${episode.archived ? " · 已从最近对话移除" : ""}</small>${renderEpisodeOutlineCard(episode)}</li>`).join("")}</ol>` : '<p class="series-panel-empty">系列还没有分集。新建分集后可逐步确认脚本、视觉设定与镜头任务。</p>'}
        </section>
      </div>
      <section class="series-panel continuity-panel" aria-labelledby="series-continuity-title">
        <div class="series-panel-heading"><div><h2 id="series-continuity-title">连续性台账</h2><p>仅已确认内容会作为事实，未解线索会提示模型保留；分集来源必须引用已确认步骤中的原文。</p></div></div>
        <form id="new-continuity-entry" class="series-form" ${series.archived ? "hidden" : ""}>
          <div class="form-row"><label for="continuity-kind">记录类型<select id="continuity-kind" name="kind">${Object.entries(continuityKinds).map(([value, label]) => `<option value="${value}">${label}</option>`).join("")}</select></label>
            <label for="continuity-status">状态<select id="continuity-status" name="status"><option value="confirmed">已确认</option><option value="open">待解决</option></select></label></div>
          <label for="continuity-summary">事实 / 线索<textarea id="continuity-summary" name="summary" required maxlength="1200" rows="3" placeholder="例如：林澄已经知道录音带标签上的蓝色划痕与旧仓库有关。"></textarea></label>
          <label for="continuity-source">来源分集步骤（可选）<select id="continuity-source"><option value="">人工补充（无分集引用）</option>${approvedSources.map((item) => `<option value="${escapeHTML(item.value)}">${escapeHTML(item.label)}</option>`).join("")}</select></label>
          <label for="continuity-excerpt">已确认原文节选<textarea id="continuity-excerpt" maxlength="1000" rows="2" placeholder="需与所选步骤中的文字完全一致；不选来源时留空"></textarea></label>
          <p class="series-form-status" role="status" aria-live="polite"></p><div class="series-form-actions"><button class="button button-primary" type="submit">添加台账记录</button></div>
        </form>
        ${continuityEntries.length ? `<div class="continuity-entry-list">${continuityEntries.map((entry) => {
          const source = entry.source || {};
          const sourceLabel = source.type === "episode" ? `EP${String(source.episode_number || 0).padStart(2, "0")} · ${stageLabel(source.stage)}` : "人工补充";
          return `<form class="continuity-entry" data-continuity-entry="${escapeHTML(entry.id)}">
            <header><div><span class="continuity-kind">${escapeHTML(continuityKinds[entry.kind] || entry.kind || "记录")}</span><small>${escapeHTML(sourceLabel)}</small></div><small>${escapeHTML(continuityStatuses[entry.status] || entry.status || "")}</small></header>
            ${source.excerpt ? `<blockquote>${escapeHTML(source.excerpt)}</blockquote>` : ""}
            <label for="continuity-entry-${escapeHTML(entry.id)}-summary">记录内容<textarea id="continuity-entry-${escapeHTML(entry.id)}-summary" name="summary" required maxlength="1200" rows="2">${escapeHTML(entry.summary || "")}</textarea></label>
            <p class="series-form-status" role="status" aria-live="polite"></p><div class="form-row"><label for="continuity-entry-${escapeHTML(entry.id)}-status">状态<select id="continuity-entry-${escapeHTML(entry.id)}-status" name="status">${Object.entries(continuityStatuses).map(([value, label]) => `<option value="${value}" ${entry.status === value ? "selected" : ""}>${label}</option>`).join("")}</select></label><button class="button button-subtle" type="submit">保存记录</button></div>
            ${(entry.versions || []).length ? `<details><summary>历史修改（${entry.versions.length}）</summary><ol>${entry.versions.map((version) => `<li>${escapeHTML(continuityStatuses[version.status] || version.status)} · ${escapeHTML(version.summary)}</li>`).join("")}</ol></details>` : ""}
          </form>`;
        }).join("")}</div>` : '<p class="series-panel-empty">尚无连续性记录。可先登记已确认事实、关系变化和待解决线索。</p>'}
      </section>
      <section class="series-panel series-assets-panel" aria-labelledby="series-assets-title"><div class="series-panel-heading"><div><h2 id="series-assets-title">人物、场景与道具</h2><p>有效资产会作为连续性参考，用于本系列后续生成；每次最多带入 20 项。</p></div><button class="button button-subtle" id="show-series-asset-form" type="button" ${series.archived ? "disabled" : ""}>添加资产</button></div>
        <div id="new-series-asset-host" hidden>${renderSeriesAssetForm()}</div>
        ${assets.length ? `<div class="series-asset-list">${assets.map((asset) => `<details class="series-asset-item" ${asset.archived ? "" : ""}><summary><span>${seriesAssetKindLabel(asset.kind)}</span><strong>${escapeHTML(asset.name)}</strong>${asset.archived ? '<small class="series-archive-badge">已归档</small>' : ""}</summary>${renderSeriesAssetForm(asset)}</details>`).join("")}</div>` : '<p class="series-panel-empty">还没有资产。可先登记主角外观、常驻场景或关键道具。</p>'}
      </section>
    </section>`;
  workspace.querySelector("#back-to-series-list").addEventListener("click", showSeriesLibrary);
  workspace.querySelector("#export-series").addEventListener("click", () => exportSeriesBundle(series.id));
  workspace.querySelector("#new-series-episode").addEventListener("click", () => {
    if (series.archived) return;
    state.selectedSeriesId = series.id;
    showNotice("");
    renderWorkflowSetup();
    renderProjects();
    document.querySelector("#project-track").value = "drama";
    updateWorkflowTrackCopy("drama");
    document.querySelector("#series-select").value = series.id;
  });
  workspace.querySelectorAll("[data-episode-outline-generate]").forEach((button) => {
    button.addEventListener("click", () => generateEpisodeOutline(button.dataset.episodeOutlineGenerate));
  });
  workspace.querySelectorAll("[data-episode-outline-save]").forEach((button) => {
    button.addEventListener("click", () => saveEpisodeOutline(button.dataset.episodeId, button.dataset.episodeOutlineSave));
  });
  workspace.querySelector("#series-update-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const payload = Object.fromEntries(new FormData(form).entries());
    payload.archived = form.elements.archived.checked;
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api(`/api/series/${encodeURIComponent(series.id)}`, { method: "PUT", body: JSON.stringify(payload) });
      await refreshSeries();
      await openSeriesDetail(series.id);
      showNotice("系列设定已保存。", false);
    } catch (error) {
      showNotice(error.message, true);
      submit.disabled = false;
    }
  });
  const newContinuityForm = workspace.querySelector("#new-continuity-entry");
  newContinuityForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const payload = Object.fromEntries(new FormData(form).entries());
    const sourceValue = workspace.querySelector("#continuity-source").value;
    if (sourceValue) {
      const [sourceProjectId, sourceStage] = sourceValue.split("::");
      payload.source_project_id = sourceProjectId;
      payload.source_stage = sourceStage;
      payload.source_excerpt = workspace.querySelector("#continuity-excerpt").value;
    }
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api(`/api/series/${encodeURIComponent(series.id)}/continuity`, { method: "POST", body: JSON.stringify(payload) });
      await refreshSeries();
      await openSeriesDetail(series.id);
      showNotice("连续性记录已保存；只有已确认内容会作为故事事实传入后续分集。", false);
    } catch (error) {
      form.querySelector(".series-form-status").textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelectorAll("[data-continuity-entry]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const currentForm = event.currentTarget;
      const payload = Object.fromEntries(new FormData(currentForm).entries());
      const submit = currentForm.querySelector('[type="submit"]');
      submit.disabled = true;
      try {
        await api(`/api/series/${encodeURIComponent(series.id)}/continuity/${encodeURIComponent(currentForm.dataset.continuityEntry)}`, {
          method: "PUT", body: JSON.stringify(payload),
        });
        await refreshSeries();
        await openSeriesDetail(series.id);
        showNotice("连续性记录已更新，旧版内容保留在历史中。", false);
      } catch (error) {
        currentForm.querySelector(".series-form-status").textContent = error.message;
        submit.disabled = false;
      }
    });
  });
  const newAssetHost = workspace.querySelector("#new-series-asset-host");
  workspace.querySelector("#show-series-asset-form").addEventListener("click", () => {
    newAssetHost.hidden = false;
    newAssetHost.querySelector('[name="name"]').focus();
  });
  const createAssetForm = workspace.querySelector("#new-series-asset-form");
  createAssetForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api(`/api/series/${encodeURIComponent(series.id)}/assets`, { method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(form).entries())) });
      await refreshSeries();
      await openSeriesDetail(series.id);
      showNotice("系列资产已添加。", false);
    } catch (error) {
      form.querySelector(".series-form-status").textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelectorAll("[data-series-asset-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const currentForm = event.currentTarget;
      const payload = Object.fromEntries(new FormData(currentForm).entries());
      payload.archived = currentForm.elements.archived.checked;
      const submit = currentForm.querySelector('[type="submit"]');
      submit.disabled = true;
      try {
        await api(`/api/series/${encodeURIComponent(series.id)}/assets/${encodeURIComponent(currentForm.dataset.seriesAssetForm)}`, { method: "PUT", body: JSON.stringify(payload) });
        await refreshSeries();
        await openSeriesDetail(series.id);
        showNotice("系列资产已保存。", false);
      } catch (error) {
        currentForm.querySelector(".series-form-status").textContent = error.message;
        submit.disabled = false;
      }
    });
  });
  workspace.querySelectorAll("[data-upload-series-asset-media]").forEach((button) => {
    button.addEventListener("click", () => uploadSeriesAssetMedia(series.id, button.dataset.uploadSeriesAssetMedia, button));
  });
  workspace.querySelectorAll("[data-open-episode]").forEach((button) => {
    button.addEventListener("click", () => openProductionRecord(button.dataset.openEpisode));
  });
}

async function uploadSeriesAssetMedia(seriesId, assetId, button) {
  const form = button.closest("form");
  const input = form?.querySelector('input[type="file"]');
  const files = Array.from(input?.files || []);
  const status = form?.querySelector(`[data-asset-media-status="${CSS.escape(assetId)}"]`);
  if (!files.length) {
    if (status) status.textContent = "请先选择一张或多张图片。";
    return;
  }
  if (files.length > 8) {
    if (status) status.textContent = "每次最多选择 8 张图片。";
    return;
  }
  const formData = new FormData();
  for (const file of files) formData.append("files", file, file.name);
  button.disabled = true;
  if (status) status.textContent = "正在上传并校验本地图片…";
  try {
    const response = await fetch(`/api/series/${encodeURIComponent(seriesId)}/assets/${encodeURIComponent(assetId)}/media`, {
      method: "POST", body: formData, credentials: "same-origin",
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || `上传失败（HTTP ${response.status}）`);
    if (input) input.value = "";
    await refreshSeries();
    await openSeriesDetail(seriesId);
    showNotice("本地参考图已关联到系列资产；图片不会自动发送给生成供应商。", false);
  } catch (error) {
    if (status?.isConnected) status.textContent = error.message;
    if (button.isConnected) button.disabled = false;
  }
}

async function refreshProjects() {
  // 侧栏只渲染标题/阶段，用摘要视图把正文与介质元数据留在服务端
  state.projects = await api("/api/projects?view=summary");
  renderProjects();
}

function openRenameProject(projectId) {
  const project = state.projects.find((item) => item.id === projectId);
  if (!project || renameDialog.open) return;
  state.renameProjectId = projectId;
  const input = document.querySelector("#rename-input");
  input.value = project.title || "";
  document.querySelector("#rename-error").textContent = "";
  renameDialog.showModal();
  input.focus();
  input.select();
}

async function saveProjectTitle(event) {
  event.preventDefault();
  if (!state.renameProjectId) return;
  const input = document.querySelector("#rename-input");
  const title = input.value.trim();
  if (!title) {
    document.querySelector("#rename-error").textContent = "名称不能为空。";
    input.focus();
    return;
  }
  try {
    const project = await api(`/api/projects/${encodeURIComponent(state.renameProjectId)}/title`, {
      method: "PUT", body: JSON.stringify({ title }),
    });
    state.projects = state.projects.map((item) => item.id === project.id ? project : item);
    if (state.project?.id === project.id) {
      state.project = project;
      document.querySelector("#top-title").textContent = project.title;
      if (state.viewMode === "record-detail") renderProductionRecordDetail(project);
    }
    if (state.viewMode === "records") {
      const item = recordQueryState().items.find((entry) => entry.id === project.id);
      if (item) item.title = project.title;
      paintRecords();
    }
    renameDialog.close();
    renderProjects();
  } catch (error) {
    document.querySelector("#rename-error").textContent = error.message;
  }
}

async function archiveProject(projectId) {
  const project = state.projects.find((item) => item.id === projectId);
  if (!project) return;
  const confirmed = await confirmInApp({
    title: "从最近对话移除？",
    message: `“${project.title}”只会从最近对话列表隐藏。聊天内容、制作记录、任务和本地媒体都会保留。之后可从制作记录继续打开创作流程。`,
    confirmLabel: "从列表移除",
  });
  if (!confirmed) return;
  try {
    const updated = await api(`/api/projects/${encodeURIComponent(projectId)}/archive`, { method: "POST" });
    state.projects = state.projects.map((item) => item.id === projectId ? updated : item);
    if (state.project?.id === projectId) state.project = updated;
    renderProjects();
    showNotice("已从最近对话移除；项目和制作记录仍保留。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function showNovelLibrary() {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  try {
    state.novels = await api("/api/novels");
    renderNovelLibrary();
    renderProjects();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function renderNovelLibrary() {
  state.viewMode = "novel-library";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "长篇作品";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  workspace.innerHTML = `<section class="novel-screen">
    <header class="series-heading"><div><p class="section-kicker">长篇写作 · 故事圣经与章节</p><h1>长篇作品</h1><p>先维护故事圣经，再按章节独立撰写、确认和修订。只有较早且已确认的章节正文会被用作后续生成参考。</p></div>
      <button class="button button-primary" id="show-novel-create" type="button">新建作品</button></header>
    <form id="novel-create-form" class="series-form novel-create-form" hidden>
      <h2>建立长篇作品</h2><label for="novel-create-title">作品名称<input id="novel-create-title" name="title" required maxlength="120" /></label>
      <label for="novel-create-logline">一句话梗概<textarea id="novel-create-logline" name="logline" maxlength="3000" rows="2"></textarea></label>
      <p class="series-form-status" role="status" aria-live="polite"></p><div class="series-form-actions"><button class="button button-subtle" id="cancel-novel-create" type="button">取消</button><button class="button button-primary" type="submit">创建作品</button></div>
    </form>
    ${state.novels.length ? `<div class="novel-list">${state.novels.map((novel) => `<article class="novel-list-row"><div><h2>${escapeHTML(novel.title)}</h2><p>${escapeHTML(novel.logline || "尚未填写梗概。")}</p><small>${novel.chapter_count} 章 · ${novel.approved_chapter_count} 章已确认</small></div><button class="button button-subtle" type="button" data-open-novel="${escapeHTML(novel.id)}">打开作品</button></article>`).join("")}</div>` : `<div class="series-empty"><span class="series-empty-mark" aria-hidden="true">▤</span><h2>还没有长篇作品</h2><p>建立作品后，可以集中维护人物、世界规则、主题和计划结局，再逐章规划与写作。</p><button class="button button-subtle" id="novel-empty-create" type="button">建立第一个作品</button></div>`}
  </section>`;
  const form = workspace.querySelector("#novel-create-form");
  const showCreate = () => { form.hidden = false; workspace.querySelector("#novel-create-title")?.focus(); };
  workspace.querySelector("#show-novel-create").addEventListener("click", showCreate);
  workspace.querySelector("#novel-empty-create")?.addEventListener("click", showCreate);
  workspace.querySelector("#cancel-novel-create").addEventListener("click", () => { form.hidden = true; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      const created = await api("/api/novels", { method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(form).entries())) });
      state.novels = await api("/api/novels");
      await openNovelDetail(created.id);
      showNotice("长篇作品已创建。", false);
    } catch (error) {
      form.querySelector(".series-form-status").textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelectorAll("[data-open-novel]").forEach((button) => {
    button.addEventListener("click", () => openNovelDetail(button.dataset.openNovel));
  });
}

async function openNovelDetail(novelId) {
  try {
    const novel = await api(`/api/novels/${encodeURIComponent(novelId)}`);
    renderNovelDetail(novel);
    renderProjects();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function novelChapterStatus(status) {
  return ({ planning: "规划中", draft: "草稿 · 待确认", approved: "作者已确认", stale: "前文有变更 · 待复核" })[status] || status || "规划中";
}

function renderNovelDetail(novel) {
  state.activeNovel = novel;
  state.activeNovelId = novel.id;
  state.viewMode = "novel-detail";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = novel.title;
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  const fields = [
    ["title", "作品名称", "input", 120], ["logline", "一句话梗概", "textarea", 3000],
    ["genre", "题材", "input", 300], ["world_setting", "世界与规则", "textarea", 5000],
    ["central_theme", "核心主题", "textarea", 2000], ["protagonist", "主角设定", "textarea", 3000],
    ["character_arcs", "主要人物弧光", "textarea", 5000], ["ending", "计划结局", "textarea", 3000],
    ["tone", "叙事基调", "input", 1000], ["content_boundaries", "内容边界", "textarea", 2000],
  ];
  const nextNumber = Math.max(0, ...novel.chapters.map((chapter) => Number(chapter.chapter_number) || 0)) + 1;
  workspace.innerHTML = `<section class="novel-screen novel-detail-screen">
    <div class="series-detail-nav"><button class="record-back-button" id="back-to-novel-library" type="button">← 返回长篇作品</button></div>
    <header class="series-heading"><div><p class="section-kicker">长篇故事圣经</p><h1>${escapeHTML(novel.title)}</h1><p>${escapeHTML(novel.logline || "尚未填写梗概。")}</p></div></header>
    <section class="series-panel novel-bible-panel"><h2>故事圣经</h2><p class="novel-guidance">修改故事圣经不会覆盖章节正文；后续生成会按需参考本设定和已确认的前文。</p>
      <form id="novel-bible-form" class="series-form novel-bible-form">${fields.map(([field, label, type, max]) => `<label for="novel-${field}">${label}${type === "input" ? `<input id="novel-${field}" name="${field}" maxlength="${max}" ${field === "title" ? "required" : ""} value="${escapeHTML(novel[field] || "")}" />` : `<textarea id="novel-${field}" name="${field}" maxlength="${max}" rows="${field === "world_setting" || field === "character_arcs" ? 4 : 3}">${escapeHTML(novel[field] || "")}</textarea>`}</label>`).join("")}
        <p class="series-form-status" role="status" aria-live="polite"></p><div class="series-form-actions"><button class="button button-primary" type="submit">保存故事圣经</button></div>
      </form>
    </section>
    <section class="series-panel novel-chapters-panel"><div class="series-panel-heading"><div><h2>章节</h2><p>${novel.chapters.length} 章 · 仅较早且已确认的正文会作为后续生成参考</p></div></div>
      <form id="novel-chapter-create" class="series-form novel-chapter-create"><h3>添加章节</h3><div class="form-row"><label for="new-chapter-number">章节编号<input id="new-chapter-number" name="chapter_number" type="number" min="1" max="9999" value="${nextNumber}" required /></label><label for="new-chapter-title">章节标题<input id="new-chapter-title" name="title" maxlength="160" required /></label></div>
        <label for="new-chapter-outline">初始大纲（可选）<textarea id="new-chapter-outline" name="outline" maxlength="12000" rows="3"></textarea></label><p class="series-form-status" role="status" aria-live="polite"></p><div class="series-form-actions"><button class="button button-primary" type="submit">添加章节</button></div></form>
      ${novel.chapters.length ? `<div class="novel-chapter-list">${novel.chapters.map((chapter) => `<article class="novel-chapter-card" data-novel-chapter="${escapeHTML(chapter.id)}">
        <header><div><p class="section-kicker">第 ${escapeHTML(chapter.chapter_number)} 章 · ${escapeHTML(novelChapterStatus(chapter.status))}</p><h3>${escapeHTML(chapter.title)}</h3>${chapter.stale_reason ? `<p class="novel-stale-note">${escapeHTML(chapter.stale_reason)}</p>` : ""}</div></header>
        <label for="chapter-title-${escapeHTML(chapter.id)}">章节标题<input id="chapter-title-${escapeHTML(chapter.id)}" data-novel-title value="${escapeHTML(chapter.title)}" maxlength="160" /></label>
        <label for="chapter-outline-${escapeHTML(chapter.id)}">章节大纲<textarea id="chapter-outline-${escapeHTML(chapter.id)}" data-novel-outline maxlength="12000" rows="4">${escapeHTML(chapter.outline || "")}</textarea></label>
        <label for="chapter-content-${escapeHTML(chapter.id)}">章节正文<textarea id="chapter-content-${escapeHTML(chapter.id)}" data-novel-content maxlength="100000" rows="16">${escapeHTML(chapter.content || "")}</textarea></label>
        <div class="novel-chapter-actions"><button class="button button-subtle" type="button" data-save-novel-chapter="${escapeHTML(chapter.id)}">保存章节</button><button class="button button-subtle" type="button" data-generate-novel="outline" data-chapter-id="${escapeHTML(chapter.id)}">生成大纲草稿</button><button class="button button-subtle" type="button" data-generate-novel="chapter" data-chapter-id="${escapeHTML(chapter.id)}">生成 / 重生成正文</button><button class="button button-primary" type="button" data-approve-novel-chapter="${escapeHTML(chapter.id)}">确认章节</button></div>
        ${(chapter.revisions || []).length ? `<details class="novel-revisions"><summary>历史版本（${chapter.revisions.length}）</summary><ol>${[...chapter.revisions].reverse().map((revision) => `<li><small>${escapeHTML(recordDate(revision.archived_at))} · ${escapeHTML(revision.reason || "旧版")}</small><p>${escapeHTML(revision.title || "")} · ${escapeHTML(novelChapterStatus(revision.status))}</p><button class="button button-subtle" type="button" data-load-novel-revision="${escapeHTML(revision.revision_id)}" data-chapter-id="${escapeHTML(chapter.id)}">载入历史版本到编辑区</button></li>`).join("")}</ol></details>` : ""}
      </article>`).join("")}</div>` : '<p class="series-panel-empty">还没有章节。先添加章节编号和标题，再填写或生成大纲、正文。</p>'}
    </section>
  </section>`;
  workspace.querySelector("#back-to-novel-library").addEventListener("click", showNovelLibrary);
  workspace.querySelector("#novel-bible-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api(`/api/novels/${encodeURIComponent(novel.id)}`, { method: "PUT", body: JSON.stringify(Object.fromEntries(new FormData(form).entries())) });
      state.novels = await api("/api/novels");
      await openNovelDetail(novel.id);
      showNotice("故事圣经已保存；现有章节不会被覆盖。", false);
    } catch (error) {
      form.querySelector(".series-form-status").textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelector("#novel-chapter-create").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const payload = Object.fromEntries(new FormData(form).entries());
    payload.chapter_number = Number(payload.chapter_number);
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api(`/api/novels/${encodeURIComponent(novel.id)}/chapters`, { method: "POST", body: JSON.stringify(payload) });
      await openNovelDetail(novel.id);
      showNotice("章节已添加。", false);
    } catch (error) {
      form.querySelector(".series-form-status").textContent = error.message;
      submit.disabled = false;
    }
  });
  workspace.querySelectorAll("[data-save-novel-chapter]").forEach((button) => button.addEventListener("click", () => saveNovelChapter(button.dataset.saveNovelChapter)));
  workspace.querySelectorAll("[data-generate-novel]").forEach((button) => button.addEventListener("click", () => generateNovelChapter(button.dataset.chapterId, button.dataset.generateNovel)));
  workspace.querySelectorAll("[data-approve-novel-chapter]").forEach((button) => button.addEventListener("click", () => approveNovelChapter(button.dataset.approveNovelChapter)));
  workspace.querySelectorAll("[data-load-novel-revision]").forEach((button) => button.addEventListener("click", () => loadNovelRevision(button.dataset.chapterId, button.dataset.loadNovelRevision)));
}

async function saveNovelChapter(chapterId) {
  const card = workspace.querySelector(`[data-novel-chapter="${CSS.escape(chapterId)}"]`);
  if (!card || !state.activeNovel) return;
  const payload = {
    title: card.querySelector("[data-novel-title]").value,
    outline: card.querySelector("[data-novel-outline]").value,
    content: card.querySelector("[data-novel-content]").value,
  };
  try {
    await api(`/api/novels/${encodeURIComponent(state.activeNovel.id)}/chapters/${encodeURIComponent(chapterId)}`, { method: "PUT", body: JSON.stringify(payload) });
    await openNovelDetail(state.activeNovel.id);
    showNotice("章节已保存。", false);
    return true;
  } catch (error) {
    showNotice(error.message, true);
    return false;
  }
}

async function generateNovelChapter(chapterId, kind) {
  if (!state.activeNovel) return;
  const label = kind === "outline" ? "章节大纲" : "章节正文";
  const confirmed = await confirmInApp({
    title: `生成${label}草稿？`,
    message: `将使用当前故事圣经、章节信息和较早的已确认正文调用所选文本模型。生成会归档旧版本，不会自动确认；模型使用可能产生费用。`,
    confirmLabel: `生成${label}`,
  });
  if (!confirmed) return;
  const novelId = state.activeNovel.id;
  if (!await saveNovelChapter(chapterId)) return;
  try {
    await api(`/api/novels/${encodeURIComponent(novelId)}/chapters/${encodeURIComponent(chapterId)}/generate`, {
      method: "POST", body: JSON.stringify({ kind, model: state.selectedModel || state.config?.default_model }),
    });
    await openNovelDetail(novelId);
    showNotice(`${label}草稿已生成，尚未确认。`, false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function approveNovelChapter(chapterId) {
  if (!state.activeNovel) return;
  const confirmed = await confirmInApp({
    title: "确认本章正文？",
    message: "确认前会先保存当前编辑。确认后，该章节正文可能作为编号更大的后续章节的连续性参考。",
    confirmLabel: "确认章节",
  });
  if (!confirmed) return;
  const novelId = state.activeNovel.id;
  if (!await saveNovelChapter(chapterId)) return;
  try {
    await api(`/api/novels/${encodeURIComponent(novelId)}/chapters/${encodeURIComponent(chapterId)}/approve`, { method: "POST" });
    await openNovelDetail(novelId);
    showNotice("本章已确认；后续生成仅会引用较早的已确认章节。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

function loadNovelRevision(chapterId, revisionId) {
  const chapter = state.activeNovel?.chapters?.find((item) => item.id === chapterId);
  const revision = chapter?.revisions?.find((item) => item.revision_id === revisionId);
  const card = workspace.querySelector(`[data-novel-chapter="${CSS.escape(chapterId)}"]`);
  if (!revision || !card) return;
  card.querySelector("[data-novel-title]").value = revision.title || "";
  card.querySelector("[data-novel-outline]").value = revision.outline || "";
  card.querySelector("[data-novel-content]").value = revision.content || "";
  showNotice("历史章节已载入编辑区；保存后才会替换当前内容。", false);
}

async function saveProjectBrandKit() {
  if (!state.project) return;
  const select = workspace.querySelector("#project-brand-kit-select");
  const button = workspace.querySelector("#apply-project-brand-kit");
  if (!select || !button) return;
  button.disabled = true;
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(state.project.id)}/brand-kit`, {
      method: "PUT",
      body: JSON.stringify({ brand_kit_id: select.value || null, expected_updated_at: state.project.updated_at }),
    });
    await refreshBrandKits();
    renderProject();
    showNotice(state.project.brand_kit_snapshot
      ? `已固定使用「${state.project.brand_kit_snapshot.name}」v${state.project.brand_kit_snapshot.version}。`
      : "已移除项目品牌资料关联。", false);
  } catch (error) {
    button.disabled = false;
    showNotice(error.message, true);
  }
}

async function openProject(projectId) {
  if (!(await ensureCanvasSavedBeforeNavigation())) return;
  try {
    if (state.project?.id !== projectId) clearPendingUploads();
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
    state.returnToProductionCanvasProjectId = null;
    state.activeSeriesAssets = [];
    if (state.project.series_id) {
      try {
        const linkedSeries = await api(`/api/series/${encodeURIComponent(state.project.series_id)}`);
        state.activeSeriesAssets = Array.isArray(linkedSeries.assets) ? linkedSeries.assets : [];
      } catch (error) {
        console.warn("Unable to load linked series assets", error);
      }
    }
    state.viewStage = state.project.active_stage;
    state.brandVideoGate = null;
    await loadBrandVideoGate();
    showNotice("");
    renderProjects();
    await openChat();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function createProject(event) {
  event.preventDefault();
  clearPendingUploads();
  const formData = new FormData(event.currentTarget);
  const payload = Object.fromEntries(formData.entries());
  payload.duration_seconds = Number(payload.duration_seconds);
  payload.model = state.selectedModel || state.config.default_model;
  if (!payload.brand_kit_id) delete payload.brand_kit_id;
  if (!payload.series_id) {
    delete payload.series_id;
    delete payload.episode_number;
  } else if (payload.episode_number) {
    payload.episode_number = Number(payload.episode_number);
  } else {
    delete payload.episode_number;
  }
  try {
    state.project = await api("/api/projects", { method: "POST", body: JSON.stringify(payload) });
    state.activeSeriesAssets = [];
    if (state.project.series_id) {
      const linkedSeries = await api(`/api/series/${encodeURIComponent(state.project.series_id)}`);
      state.activeSeriesAssets = Array.isArray(linkedSeries.assets) ? linkedSeries.assets : [];
    }
    state.selectedSeriesId = null;
    state.viewStage = state.project.active_stage;
    showNotice("");
    await refreshProjects();
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function requestGenerateStage() {
  const item = state.project.workflow[state.project.active_stage];
  const uncertainLegacyVideo = state.project.active_stage === "video" &&
    !item?.shots?.length &&
    ["failed", "interrupted", "stalled", "timed_out", "submitting", "generating", "uncertain"].includes(item?.status);
  if (uncertainLegacyVideo) {
    const confirmed = await confirmInApp({
      title: "视频供应商结果未知，确认重新提交？",
      message: "请先核查供应商控制台或账单。确认只表示你核查后仍接受重新提交；它不会取消旧任务，也不能证明旧任务失败，可能产生重复费用。",
      confirmLabel: "核对后重新提交",
      cancelLabel: "暂不重试",
    });
    if (!confirmed) return;
    generateStage(true);
    return;
  }
  if (item?.content) {
    const regenerate = await confirmInApp({
      title: "重新生成草稿？",
      message: "当前草稿会先归档，再由新结果替换；未保存的编辑会丢失。旧版本可从“历史草稿”载入。",
      confirmLabel: "重新生成",
    });
    if (!regenerate) return;
  }
  generateStage();
}

async function rollbackStage() {
  const stage = state.viewStage;
  if (!stage) return;
  const rollback = await confirmInApp({
    title: `回退到${stageLabel(stage)}？`,
    message: "此步骤将重新开放编辑。后续内容和素材会保留并标记为过期，需要重新审阅或生成。",
    confirmLabel: "回退并修改",
    cancelLabel: "暂不回退",
  });
  if (!rollback) return;
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(state.project.id)}/rollback/${encodeURIComponent(stage)}`, { method: "POST" });
    state.viewStage = stage;
    showNotice(`已回退到${stageLabel(stage)}。后续内容已保留并标记为过期。`, false);
    await refreshProjects();
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function generateStage(confirmUncertain = false) {
  const stage = state.project.active_stage;
  const button = document.querySelector("#generate-stage, #regenerate-stage");
  if (button) {
    button.disabled = true;
    button.textContent = "正在准备草稿…";
  }
  showNotice("正在生成内容，请稍候。", false);
  try {
    state.project = await api(`/api/projects/${state.project.id}/generate/${stage}`, {
      method: "POST", body: JSON.stringify({ model: modelSelect.value, confirm_uncertain: confirmUncertain }),
    });
    state.viewStage = stage;
    const validationError = state.project.workflow?.[stage]?.validation_error;
    showNotice(validationError
      ? "模型结果未通过镜头任务校验；原始输出已保留，请在编辑框修正并保存。"
      : "草稿已生成。审阅或修改后，再确认进入下一步。", Boolean(validationError));
    await refreshProjects();
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
    renderProject();
  }
}

async function manageVideoJob(shotId, action) {
  const projectId = state.project.id;
  if (action === "cancel") {
    const confirmed = await confirmInApp({
      title: "取消本地排队任务",
      message: "只会取消尚未提交给供应商的本地排队任务。正在提交或供应商已受理的任务不能在这里被视为已取消。",
      confirmLabel: "取消排队任务",
      cancelLabel: "继续等待",
    });
    if (!confirmed) return;
  }
  const endpoint = action === "cancel" ? "cancel" : "resume";
  const button = [...workspace.querySelectorAll("[data-shot-action]")]
    .find((item) => item.dataset.shotId === shotId && item.dataset.shotAction === `${endpoint}-video`);
  if (button) button.disabled = true;
  showNotice(action === "cancel" ? `正在取消 ${shotId} 的本地排队任务…` : `正在恢复 ${shotId} 的供应商状态查询…`, false);
  try {
    state.project = await api(
      `/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/video/${endpoint}`,
      { method: "POST" },
    );
    await refreshProjects();
    state.viewStage = "video";
    showNotice(action === "cancel" ? "本地排队任务已取消，未提交给供应商。" : "已恢复状态查询；不会重新提交生成任务。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
    try {
      state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
      state.viewStage = "video";
      renderProject();
    } catch {
      if (button) button.disabled = false;
    }
  }
}

async function reconcileVideoJob(shotId) {
  const projectId = state.project.id;
  const button = [...workspace.querySelectorAll("[data-shot-action='reconcile-video']")]
    .find((item) => item.dataset.shotId === shotId);
  if (button) button.disabled = true;
  showNotice(`正在向供应商核对 ${shotId} 的任务状态…（不会重新提交）`, false);
  try {
    const result = await api(
      `/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/video/reconcile`,
      { method: "POST" },
    );
    state.project = result.project;
    await refreshProjects();
    state.viewStage = "video";
    showNotice(result.message || "已核对供应商状态。", ["failed", "rejected"].includes(result.reconciled));
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
    try {
      state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
      state.viewStage = "video";
      renderProject();
    } catch {
      if (button) button.disabled = false;
    }
  }
}

async function uploadShotImage(input) {
  if (!state.project || !input.files?.length) return;
  const file = input.files[0];
  if (file.size > 20 * 1024 * 1024) {
    showNotice("单张关键帧不能超过 20 MiB。", true);
    input.value = "";
    return;
  }
  const projectId = state.project.id;
  const shotId = input.dataset.shotImageUpload;
  const formData = new FormData();
  formData.append("file", file, file.name);
  formData.append("expected_updated_at", state.project.updated_at);
  input.disabled = true;
  showNotice(`正在导入 ${shotId} 的本地关键帧…`, false);
  try {
    const response = await fetch(`/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/image/import`, {
      method: "POST", body: formData, credentials: "same-origin",
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof payload.detail === "string" ? payload.detail : `上传失败（${response.status}）`);
    if (state.project?.id !== projectId) return;
    state.project = payload;
    state.viewStage = "video";
    showNotice(`${shotId} 关键帧已导入为待确认版本；旧素材仍保留。`, false);
    await refreshProjects();
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (input.isConnected) {
      input.disabled = false;
      input.value = "";
    }
  }
}

async function approveShotImage(shotId) {
  if (!state.project) return;
  const projectId = state.project.id;
  const shot = state.project.workflow?.video?.shots?.find((item) => item.shot_id === shotId);
  if (!shot?.image?.asset_url) return;
  const confirmed = await confirmInApp({
    title: "确认此关键帧用于本机视频？",
    message: `请先检查 ${shotId} 的预览图。确认后，此版本才可作为本机 LTX 图生视频输入；不会自动提交视频任务，旧版本仍会保留。`,
    confirmLabel: "确认使用此图",
    cancelLabel: "继续检查",
  });
  if (!confirmed) return;
  const button = [...workspace.querySelectorAll('[data-shot-action="approve-image"]')].find((item) => item.dataset.shotId === shotId);
  if (button) { button.disabled = true; button.textContent = "正在确认…"; }
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/image/approve`, {
      method: "POST", body: JSON.stringify({ expected_updated_at: state.project.updated_at }),
    });
    state.viewStage = "video";
    await refreshProjects();
    renderProject();
    showNotice(`${shotId} 当前关键帧已确认；视频生成仍需单独启动。`, false);
  } catch (error) {
    showNotice(error.message, true);
    try {
      state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
      state.viewStage = "video";
      renderProject();
    } catch {
      if (button?.isConnected) button.disabled = false;
    }
  }
}

async function generateShotAsset(shotId, kind) {
  const projectId = state.project.id;
  const shot = state.project.workflow?.video?.shots?.find((item) => item.shot_id === shotId);
  const currentAsset = kind === "image" ? shot?.image : shot?.video;
  const confirmUncertain = kind === "image"
    ? currentAsset?.status === "interrupted" && currentAsset?.error_category === "submission_uncertain"
    : ["failed", "interrupted", "stalled", "timed_out"].includes(currentAsset?.status);
  if (confirmUncertain) {
    const confirmed = await confirmInApp({
      title: "供应商任务状态待核对",
      message: kind === "image"
        ? "上次关键帧请求结果不确定，供应商可能已经受理或生成。请先核对供应商控制台或账单；只有确认仍需重试并接受潜在重复费用后，才会再次提交。"
        : "上次视频任务已失败、中断、超时或暂停自动查询。本地状态未必能证明供应商已取消或未生成；请优先恢复查询或核对供应商状态，并在接受可能重复生成或计费后再重试。",
      confirmLabel: "我已核对，仍要重试",
      cancelLabel: "暂不重试",
    });
    if (!confirmed) return;
  }
  const button = [...workspace.querySelectorAll("[data-shot-action]")]
    .find((item) => item.dataset.shotId === shotId && item.dataset.shotAction === kind);
  if (button) {
    button.disabled = true;
    button.textContent = kind === "image" ? "正在生成关键帧…" : "正在提交视频任务…";
  }
  showNotice(`正在提交 ${shotId} ${kind === "image" ? "关键帧" : "视频片段"}任务…`, false);
  try {
    const confirmationQuery = confirmUncertain ? "?confirm_uncertain=true" : "";
    state.project = await api(
      `/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/${kind}${confirmationQuery}`,
      { method: "POST" },
    );
    state.viewStage = "video";
    await refreshProjects();
    const updatedShot = state.project.workflow?.video?.shots?.find((item) => item.shot_id === shotId);
    const status = kind === "video" ? updatedShot?.video?.status : updatedShot?.image?.status;
    if (kind === "video" && ["queued", "submitting", "generating"].includes(status)) {
      showNotice(`${shotId} 视频任务已进入后台处理；任务状态会自动更新。`, false);
    } else {
      showNotice(`${shotId} ${kind === "image" ? "关键帧" : "视频片段"}已生成。`, false);
    }
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
    try {
      state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
      state.viewStage = "video";
      renderProject();
    } catch {
      if (button) button.disabled = false;
    }
  }
}

async function runStageQualityCheck() {
  if (!state.project || !state.viewStage) return;
  const button = workspace.querySelector("#run-quality-check");
  const results = workspace.querySelector("#quality-results");
  if (button) button.disabled = true;
  if (results) results.textContent = "正在运行启发式检查…";
  try {
    const report = await api(`/api/projects/${encodeURIComponent(state.project.id)}/quality/${encodeURIComponent(state.viewStage)}`, { method: "POST" });
    if (!results) return;
    const findings = Array.isArray(report.findings) ? report.findings : [];
    const narrative = report.narrative_review;
    const creativeReview = report.creative_review;
    const creativeMarkup = creativeReview?.items?.length
      ? `<section class="narrative-review"><strong>品牌视频人工验收清单</strong><p>${escapeHTML(creativeReview.note || "规则扫描不能替代人工判断。")}</p><ul>${creativeReview.items.map((item) => `<li><strong>${escapeHTML(item.label)}</strong>：${escapeHTML(item.instruction)}</li>`).join("")}</ul></section>`
      : "";
    const narrativeMarkup = narrative?.dimensions?.length
      ? `<section class="narrative-review"><strong>叙事结构线索 · 启发式</strong><ul>${narrative.dimensions.map((item) => `<li class="narrative-${escapeHTML(item.status)}"><strong>${escapeHTML(item.label)}</strong>：${item.status === "signal_found" ? `检出信号${item.evidence ? `（${escapeHTML(item.evidence)}）` : ""}` : "未检出明显信号；请人工确认"}</li>`).join("")}</ul><p>${escapeHTML(narrative.note || "检出信号不代表叙事有效，未检出也不代表缺失。")}</p></section>`
      : "";
    const summary = creativeReview
      ? `${escapeHTML(report.grade)} · 规则扫描不代表创意通过`
      : `${escapeHTML(report.grade)} · ${escapeHTML(report.score)}/100 · 仅供参考`;
    results.innerHTML = `<strong>${summary}</strong>${findings.length
      ? `<ul>${findings.map((finding) => `<li class="is-${escapeHTML(finding.severity)}"><strong>${escapeHTML(finding.title)}</strong>：${escapeHTML(finding.message)}</li>`).join("")}</ul>`
      : "<p>未发现明显的格式或占位问题，请继续人工审阅内容质量。</p>"}${narrativeMarkup}${creativeMarkup}`;
  } catch (error) {
    if (results) results.textContent = error.message;
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

async function restoreStageRevision(stage, revisionId) {
  if (!state.project || !revisionId) return;
  const confirmed = await confirmInApp({
    title: "恢复历史内容？",
    message: "历史内容将替换当前步骤；当前内容会先归档，后续步骤会标记为过期并需要重新审阅。",
    confirmLabel: "恢复历史版本",
    cancelLabel: "保留当前内容",
  });
  if (!confirmed) return;
  const projectId = state.project.id;
  try {
    state.project = await api(`/api/projects/${encodeURIComponent(projectId)}/content/${encodeURIComponent(stage)}/revisions/${encodeURIComponent(revisionId)}/restore`, { method: "POST" });
    state.viewStage = stage;
    await refreshProjects();
    renderProject();
    showNotice("历史内容已恢复；当前内容已留档，后续步骤已标记为过期。", false);
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function saveContent() {
  const content = document.querySelector("#stage-content").value;
  try {
    state.project = await api(`/api/projects/${state.project.id}/content/${state.project.active_stage}`, {
      method: "PUT", body: JSON.stringify({ content }),
    });
    showNotice("修改已保存。", false);
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function approveStage() {
  const stage = state.project.active_stage;
  const editor = document.querySelector("#stage-content");
  const savedContent = state.project.workflow[stage]?.content || "";
  if (editor && editor.value !== savedContent) {
    showNotice("草稿有未保存的修改，请先保存，再确认继续。", true);
    return;
  }
  try {
    state.project = await api(`/api/projects/${state.project.id}/approve/${stage}`, { method: "POST" });
    state.viewStage = state.project.active_stage;
    showNotice(`${stageLabel(stage)}已确认，可以继续下一步。`, false);
    await refreshProjects();
    renderProject();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function updateModel() {
  state.selectedModel = modelSelect.value;
  if (!state.project) return;
  try {
    state.project = await api(`/api/projects/${state.project.id}/model`, {
      method: "POST", body: JSON.stringify({ model: modelSelect.value }),
    });
    showNotice(`后续文本步骤将使用 ${modelName(state.project.model)}。`, false);
    if (state.viewMode === "workflow") renderProject();
    else renderChatScreen({ preserveDraft: true });
  } catch (error) {
    showNotice(error.message, true);
  }
}

function renderChatMessage(item) {
  const isUser = item.role === "user";
  const attachments = (item.attachments || []).map((asset) => {
    const url = asset.preview_url?.startsWith("blob:")
      ? escapeHTML(asset.preview_url)
      : safeMediaUrl(asset.url);
    if (!url) return "";
    if (asset.type === "image") return `<a class="chat-image-link" href="${url}" target="_blank" rel="noreferrer"><img src="${url}" alt="${escapeHTML(asset.filename || "对话图片")}" loading="lazy" /></a>`;
    if (asset.type === "video") return `<video class="chat-video" controls preload="metadata" src="${url}" aria-label="${escapeHTML(asset.filename || "对话视频")}"></video>`;
    if (asset.type === "audio") return `<audio class="chat-audio" controls preload="metadata" src="${url}" aria-label="AI 生成的语音"></audio>`;
    if (asset.type === "file") return `<a class="chat-file-link" href="${url}" download="${escapeHTML(asset.filename || "附件")}"><span aria-hidden="true">▤</span><span><strong>${escapeHTML(asset.filename || "附件")}</strong><small>${formatFileSize(Number(asset.size || 0))}</small></span></a>`;
    return "";
  }).join("");
  const content = isUser
    ? `<p>${escapeHTML(item.content || (item.attachments?.length ? "请查看附件" : ""))}</p>`
    : item.pending && !String(item.content ?? "").trim()
      ? '<div class="chat-thinking" role="status" aria-label="助手正在思考"><i></i><i></i><i></i><span>思考中…</span></div>'
      : `<div class="chat-markdown">${renderMarkdown(item.content)}${item.pending ? '<span class="stream-cursor" aria-hidden="true"></span>' : ""}</div>`;
  const classes = [
    "chat-message",
    isUser ? "chat-message-user" : "chat-message-assistant",
    item.failed ? "is-failed" : "",
  ].filter(Boolean).join(" ");
  return `<article id="chat-message-${escapeHTML(item.id)}" class="${classes}">
    <div class="chat-avatar" aria-hidden="true">${isUser ? "你" : "片"}</div>
    <div class="chat-bubble">${content}${attachments ? `<div class="chat-attachments">${attachments}</div>` : ""}</div>
  </article>`;
}

function renderChat({ preserveScroll = null } = {}) {
  const container = document.querySelector("#chat-messages");
  if (!container) return;
  const messages = state.chatMessages.filter((item) => !item.internal && item.role !== "tool");
  const loadOlder = state.chatHasMore
    ? `<button type="button" id="load-older-chat" class="chat-load-older" ${state.chatLoadingOlder ? "disabled" : ""}>${state.chatLoadingOlder ? "正在加载…" : "加载更早消息"}</button>`
    : "";
  const content = messages.length
    ? messages.map(renderChatMessage).join("")
    : `<div class="chat-empty"><span class="chat-empty-mark" aria-hidden="true">✳</span>
      <h3>从一句话开始</h3><p>聊脚本、改方向，或直接说“生成一张……图片”“帮我生成一个 5 秒短视频”。</p></div>`;
  container.innerHTML = `${loadOlder}${content}`;
  if (preserveScroll) {
    const targetScrollTop = preserveScroll.scrollTop + container.scrollHeight - preserveScroll.scrollHeight;
    const previousBehavior = container.style.scrollBehavior;
    container.style.scrollBehavior = "auto";
    container.scrollTop = targetScrollTop;
    requestAnimationFrame(() => { container.style.scrollBehavior = previousBehavior; });
  } else {
    container.scrollTop = container.scrollHeight;
  }
}

async function loadOlderChatMessages() {
  if (!state.project || !state.chatHasMore || !state.chatHistoryCursor || state.chatLoadingOlder) return;
  const projectId = state.project.id;
  const cursor = state.chatHistoryCursor;
  const container = document.querySelector("#chat-messages");
  const preserveScroll = {
    scrollTop: container.scrollTop,
    scrollHeight: container.scrollHeight,
  };
  const button = document.querySelector("#load-older-chat");
  state.chatLoadingOlder = true;
  if (button) {
    button.disabled = true;
    button.textContent = "正在加载…";
  }
  let loaded = false;
  try {
    const page = await api(
      `/api/projects/${encodeURIComponent(projectId)}/chat/history?limit=10&before=${encodeURIComponent(cursor)}`,
    );
    if (state.project?.id !== projectId || state.viewMode !== "chat") return;
    const existingIds = new Set(state.chatMessages.map((item) => item.id));
    state.chatMessages = [
      ...page.messages.filter((item) => !existingIds.has(item.id)),
      ...state.chatMessages,
    ];
    state.chatHasMore = Boolean(page.has_more);
    state.chatHistoryCursor = page.next_cursor || null;
    loaded = true;
  } catch (error) {
    if (state.project?.id === projectId) showNotice(error.message, true);
  } finally {
    state.chatLoadingOlder = false;
    if (loaded && state.project?.id === projectId && state.viewMode === "chat") {
      renderChat({ preserveScroll });
    } else if (!loaded && state.project?.id === projectId) {
      const currentButton = document.querySelector("#load-older-chat");
      if (currentButton) {
        currentButton.disabled = false;
        currentButton.textContent = "加载更早消息";
      }
    }
  }
}

function mergeChatMessages(existing, incoming) {
  const messagesById = new Map();
  for (const item of existing) {
    if (!String(item.id || "").startsWith("local-")) messagesById.set(item.id, item);
  }
  for (const item of incoming) messagesById.set(item.id, item);
  return [...messagesById.values()].sort((left, right) => {
    const timeOrder = String(left.created_at || "").localeCompare(String(right.created_at || ""));
    return timeOrder || String(left.id || "").localeCompare(String(right.id || ""));
  });
}

function updateStreamingMessage(message) {
  const article = document.getElementById(`chat-message-${message.id}`);
  if (article) article.outerHTML = renderChatMessage(message);
  else renderChat();
  const container = document.querySelector("#chat-messages");
  container.scrollTop = container.scrollHeight;
}

function renderChatScreen({ preserveDraft = false } = {}) {
  const draft = preserveDraft ? document.querySelector("#chat-input")?.value || "" : "";
  const project = state.project;
  const isWorkflowProject = project?.mode !== "chat" && Boolean(project);
  state.viewMode = "chat";
  workspace.classList.add("chat-workspace");
  document.querySelector("#top-title").textContent = project?.title || "新对话";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = !isWorkflowProject;
  viewToggle.disabled = !isWorkflowProject;
  viewToggle.textContent = "查看工作流";
  syncModelControl();
  const conversationLabel = isWorkflowProject ? "项目对话" : "普通对话";
  const sandbox = state.config?.sandbox;
  workspace.innerHTML = `
    <section class="chat-screen" aria-label="${conversationLabel}">
      ${project ? `<div class="chat-project-tools"><span>${conversationLabel} · 本地副本</span><span class="chat-project-actions">${isWorkflowProject ? `<button class="chat-tool-button" id="open-production-record" type="button">制作详情</button>` : ""}<a href="/api/projects/${encodeURIComponent(project.id)}/export">导出项目副本</a></span></div>` : ""}
      <div id="chat-messages" class="chat-messages" role="log" aria-label="对话记录" aria-live="polite" aria-relevant="additions text"></div>
      <div class="chat-composer-area">
        <p id="chat-status" class="chat-status" role="status" aria-live="polite"></p>
        <form id="chat-form" class="chat-form">
          <div id="chat-pending-attachments" class="chat-pending-attachments" hidden></div>
          <label class="sr-only" for="chat-input">发送给创作助手</label>
          <textarea id="chat-input" rows="2" maxlength="10000" placeholder="说说你想聊什么，或描述想创作的内容……"></textarea>
          <div class="chat-form-footer">
            <div class="chat-composer-tools">
              <label class="chat-attach-button" for="chat-file-input" aria-label="添加图片、视频或文件">＋ 添加附件</label>
              <input id="chat-file-input" type="file" multiple accept="image/jpeg,image/png,image/webp,image/gif,video/mp4,video/quicktime,video/webm,.m4v,.txt,.md,.csv,.json,.yaml,.yml,.xml,.html,.log,.pdf,.docx" hidden />
              <span>每个附件≤20 MB、单条合计≤40 MB，最多 8 个。视频最多分析 6 帧、不含声音；媒体生成与 Python 代码执行前先确认。</span>
              ${sandbox ? `<small class="chat-sandbox-note">${escapeHTML(sandbox.label)} · ${sandbox.available ? "仅 Python、无网络、一次性工作区" : "当前不会执行代码"}</small>` : ""}
            </div>
            <button class="button button-primary" id="send-chat" type="submit" aria-label="发送消息">发送 <span aria-hidden="true">↗</span></button>
          </div>
        </form>
        <p class="chat-note">Enter 发送 · Shift + Enter 换行</p>
      </div>
    </section>`;
  renderChat();
  renderPendingAttachments();
  document.querySelector("#open-production-record")?.addEventListener("click", () => {
    if (project) openProductionRecord(project.id);
  });
  document.querySelector("#chat-messages").addEventListener("click", (event) => {
    if (event.target.closest("#load-older-chat")) loadOlderChatMessages();
  });
  document.querySelector("#chat-pending-attachments").addEventListener("click", (event) => {
    const remove = event.target.closest("[data-remove-pending]");
    if (!remove) return;
    const [item] = state.pendingUploads.splice(Number(remove.dataset.removePending), 1);
    if (item?.previewUrl) URL.revokeObjectURL(item.previewUrl);
    renderPendingAttachments();
  });
  document.querySelector("#chat-file-input").addEventListener("change", (event) => {
    addPendingUploads(event.target.files);
    event.target.value = "";
  });
  const chatForm = document.querySelector("#chat-form");
  chatForm.addEventListener("submit", sendChat);
  chatForm.addEventListener("dragover", (event) => {
    if (event.dataTransfer?.types.includes("Files")) event.preventDefault();
  });
  chatForm.addEventListener("drop", (event) => {
    if (!event.dataTransfer?.files.length) return;
    event.preventDefault();
    if (!state.chatSending) addPendingUploads(event.dataTransfer.files);
  });
  if (draft) document.querySelector("#chat-input").value = draft;
  document.querySelector("#chat-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      document.querySelector("#chat-form").requestSubmit();
    }
  });
}

async function openChat() {
  if (!state.project) return;
  try {
    const page = await api(`/api/projects/${encodeURIComponent(state.project.id)}/chat/history?limit=10`);
    state.chatMessages = page.messages || [];
    state.chatHasMore = Boolean(page.has_more);
    state.chatHistoryCursor = page.next_cursor || null;
    state.chatLoadingOlder = false;
    showNotice("");
    renderChatScreen();
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function toggleProjectView() {
  if (!state.project) return;
  if (state.viewMode === "canvas") {
    await returnFromStoryboardCanvas();
    return;
  }
  if (state.viewMode === "production-canvas") {
    state.viewStage = state.viewStage || state.project.active_stage;
    renderProject();
    workspace.querySelector("#stage-title")?.focus();
    return;
  }
  if (state.viewMode === "chat") {
    state.viewStage = state.project.active_stage;
    renderProject();
  } else {
    openChat();
  }
}

async function readChatStream(response, onEvent) {
  if (!response.body) throw new Error("浏览器无法读取模型响应流。");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let receivedDone = false;
  const dispatchFrame = (frame) => {
    const data = frame.split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart())
      .join("\n");
    if (!data) return;
    const event = JSON.parse(data);
    if (event.type === "error") throw new Error(event.message || "对话请求失败。");
    if (event.type === "done") receivedDone = true;
    onEvent(event);
  };
  while (true) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done }).replace(/\r\n/g, "\n");
    let boundary;
    while ((boundary = buffer.indexOf("\n\n")) >= 0) {
      dispatchFrame(buffer.slice(0, boundary));
      buffer = buffer.slice(boundary + 2);
    }
    if (done) break;
  }
  if (buffer.trim()) dispatchFrame(buffer);
  if (!receivedDone) throw new Error("连接已中断，模型回复尚未完成。");
}

async function uploadChatAttachments(projectId, pendingFiles) {
  const newFiles = pendingFiles.filter((item) => !item.storedAttachment);
  if (newFiles.length) {
    const formData = new FormData();
    for (const item of newFiles) formData.append("files", item.file, item.file.name);
    const response = await fetch(`/api/projects/${encodeURIComponent(projectId)}/chat/attachments`, {
      method: "POST", body: formData,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `附件上传失败（${response.status}）`);
    newFiles.forEach((item, index) => { item.storedAttachment = payload[index]; });
  }
  return pendingFiles.map((item) => item.storedAttachment);
}

function releaseUploadPreviews(uploads) {
  for (const item of uploads) {
    if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
  }
}

async function sendChat(event) {
  event.preventDefault();
  if (state.chatSending) return;
  const input = document.querySelector("#chat-input");
  const sendButton = document.querySelector("#send-chat");
  const message = input.value.trim();
  const pendingFiles = [...state.pendingUploads];
  if (!message && !pendingFiles.length) return;

  const sendStartedAt = Date.now();
  const localId = `local-${crypto.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`}`;
  const userMessage = {
    id: localId,
    role: "user",
    content: message || "请查看附件",
    attachments: pendingFiles.map((item) => ({
      type: item.kind, filename: item.name, size: item.file.size, preview_url: item.previewUrl,
    })),
  };
  const assistantMessage = { id: `${localId}-reply`, role: "assistant", content: "", pending: true };
  state.chatMessages.push(userMessage, assistantMessage);
  state.pendingUploads = [];
  input.value = "";
  renderPendingAttachments();
  renderChat();

  state.chatSending = true;
  sendButton.disabled = true;
  document.querySelector("#chat-file-input").disabled = true;
  input.disabled = true;
  modelSelect.disabled = true;
  showChatStatus("正在准备对话…");
  const model = modelSelect.value || state.selectedModel || state.config.default_model;
  let completed = false;
  let uploadedAttachments = [];
  try {
    if (!state.project) {
      state.project = await api("/api/chat/sessions", {
        method: "POST", body: JSON.stringify({ model }),
      });
      await refreshProjects();
    }
    if (pendingFiles.length) {
      showChatStatus("正在上传附件…");
      uploadedAttachments = await uploadChatAttachments(state.project.id, pendingFiles);
      userMessage.attachments = uploadedAttachments;
      renderChat();
    }
    const response = await fetch(`/api/projects/${encodeURIComponent(state.project.id)}/chat/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ message, model, attachment_ids: uploadedAttachments.map((item) => item.id) }),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || `请求失败（${response.status}）`);
    }
    await readChatStream(response, (streamEvent) => {
      if (streamEvent.type === "status") {
        showChatStatus(streamEvent.message || "正在处理…");
      } else if (streamEvent.type === "delta") {
        assistantMessage.content += streamEvent.text || "";
        updateStreamingMessage(assistantMessage);
      } else if (streamEvent.type === "done") {
        completed = true;
        state.chatMessages = mergeChatMessages(state.chatMessages, streamEvent.messages || []);
        state.project = streamEvent.project || state.project;
        renderChat();
        document.querySelector("#top-title").textContent = state.project.title;
      }
    });
    releaseUploadPreviews(pendingFiles);
    await refreshProjects();
    showChatStatus("");
  } catch (error) {
    showChatStatus(error.message, true);
    try {
      if (state.project) {
        const projectId = state.project.id;
        const page = await api(`/api/projects/${encodeURIComponent(projectId)}/chat/history?limit=10`);
        const history = page.messages || [];
        state.project = await api(`/api/projects/${encodeURIComponent(projectId)}`);
        await refreshProjects();
        const userWasSaved = history.some((item) =>
          item.role === "user"
          && Date.parse(item.created_at || "") >= sendStartedAt - 5000
          && (uploadedAttachments.length
            ? uploadedAttachments.every((attachment) => item.attachments?.some((saved) => saved.id === attachment.id))
            : item.content === (message || "请结合附件和之前的对话理解我的需求；如果目标不明确，先向我确认需要做什么。")),
        );
        state.chatMessages = mergeChatMessages(state.chatMessages, history);
        if (userWasSaved) {
          releaseUploadPreviews(pendingFiles);
          if (!completed) {
            state.chatMessages.push({
              id: `${localId}-error`, role: "assistant", content: `请求未完成：${error.message}`, failed: true,
            });
          }
        } else {
          state.chatMessages = state.chatMessages.filter((item) => item.id !== localId && item.id !== assistantMessage.id);
          state.pendingUploads = pendingFiles;
          renderPendingAttachments();
          if (!input.value.trim()) input.value = message;
        }
        if (!state.chatHasMore) {
          state.chatHasMore = Boolean(page.has_more);
          state.chatHistoryCursor = page.next_cursor || null;
        }
        renderChat();
      } else {
        state.chatMessages = state.chatMessages.filter((item) => item.id !== localId && item.id !== assistantMessage.id);
        state.pendingUploads = pendingFiles;
        renderPendingAttachments();
        if (!input.value.trim()) input.value = message;
        renderChat();
      }
    } catch {
      if (!completed) {
        state.chatMessages = state.chatMessages.filter((item) => item.id !== localId && item.id !== assistantMessage.id);
        state.pendingUploads = pendingFiles;
        renderPendingAttachments();
        if (!input.value.trim()) input.value = message;
        renderChat();
      }
    }
  } finally {
    state.chatSending = false;
    sendButton.disabled = false;
    document.querySelector("#chat-file-input").disabled = false;
    input.disabled = false;
    syncModelControl();
    input.focus();
  }
}

const MODEL_GROUPS = [
  ["text", "文本"], ["image", "图像"], ["video", "视频"], ["audio", "音频"],
];
const MODEL_ADAPTERS = {
  text: [["openai_compatible", "OpenAI-compatible"], ["anthropic", "Anthropic"]],
  image: [["agnes_image", "Agnes Images"], ["openai_images", "OpenAI Images"]],
  video: [
    ["agnes_video", "Agnes Video"],
    ["dashscope_async_video", "DashScope 异步视频（阿里云 MaaS）"],
    ["aixinghuo_grok_video", "Grok 视频（AI星火中转）"],
  ],
  audio: [["openai_audio", "OpenAI Audio"]],
};

function editableProfile(profile) {
  return {
    id: profile.id,
    name: profile.name,
    modality: profile.modality,
    adapter: profile.adapter,
    model_id: profile.model_id,
    base_url: profile.base_url || "",
    params: profile.params || {},
  };
}

function setModelConfigStatus(message, isError = false) {
  const status = document.querySelector("#model-config-status");
  status.textContent = message;
  status.classList.toggle("is-error", isError);
}

const TASK_ACTIVE_STATUSES = ["queued", "submitting", "polling"];
const TASK_STATUS_LABELS = {
  queued: "排队中", submitting: "提交中", polling: "生成中",
  completed: "已完成", succeeded: "已完成", timed_out: "已超时",
  stalled: "疑似停滞", interrupted: "已中断", failed: "失败", cancelled: "已取消",
};
const TASK_STATE_TONE = {
  queued: "is-active", submitting: "is-active", polling: "is-active",
  completed: "is-done", succeeded: "is-done",
  failed: "is-failed", timed_out: "is-warn", stalled: "is-warn", interrupted: "is-warn",
  cancelled: "is-muted",
};
const TASK_FILTERS = [
  ["all", "全部状态"],
  ["active", "进行中"],
  ["failed", "失败"],
  ["timed_out", "已超时"],
  ["completed", "已完成"],
];

function taskFilterLabel(value) {
  const found = TASK_FILTERS.find(([key]) => key === value);
  return found ? found[1] : value;
}

function taskMatchesFilter(job, filter) {
  if (!filter || filter === "all") return true;
  if (filter === "active") return TASK_ACTIVE_STATUSES.includes(job.status);
  if (filter === "completed") return job.status === "completed" || job.status === "succeeded";
  return job.status === filter;
}

function taskRowHTML(job) {
  const active = TASK_ACTIVE_STATUSES.includes(job.status);
  const cancellable = job.cancelable === true;
  const tone = TASK_STATE_TONE[job.status] || "is-muted";
  const elapsed = Number.isFinite(job.elapsed_seconds) ? `${job.elapsed_seconds} 秒` : "耗时未知";
  const label = job.status_label || job.status || "未知";
  const error = job.error ? String(job.error) : "";
  return `<article class="task-row ${tone}">
    <div class="task-row-main">
      <div class="task-row-head">
        <span class="task-state ${tone}">${escapeHTML(label)}</span>
        <strong>${escapeHTML(job.project_title || "未知项目")}</strong>
        <span class="task-shot">${escapeHTML(job.shot_id || "")}</span>
        <span class="task-row-when">更新于 ${escapeHTML(relativeTime(job.updated_at))}</span>
      </div>
      <p class="task-row-meta">${escapeHTML(elapsed)} · 任务 ${escapeHTML(String(job.id || "").slice(0, 8))}${job.poll_count ? ` · 已查询 ${job.poll_count} 次${job.last_polled_at ? `（上次 ${escapeHTML(new Date(job.last_polled_at).toLocaleTimeString())}）` : ""}` : ""}</p>
      ${error ? `<p class="task-row-error" title="${escapeHTML(error)}">${escapeHTML(error)}</p>` : ""}
    </div>
    <div class="task-row-actions">
      <button class="button button-subtle" type="button" data-task-open="${escapeHTML(job.project_id || "")}" data-task-mode="${escapeHTML(job.project_mode || "workflow")}">${job.project_mode === "chat" ? "打开对话" : "打开制作详情"}</button>
      ${cancellable
        ? `<button class="button button-subtle task-cancel" type="button" data-task-cancel="${escapeHTML(job.project_id || "")}|${escapeHTML(job.shot_id || "")}">取消</button>`
        : active
          ? '<span class="task-note" title="只有还没提交给供应商的本地排队任务可以取消">已提交，不可取消</span>'
          : ""}
    </div>
  </article>`;
}

function updateTasksBadge(count) {
  const badge = document.querySelector("#tasks-badge");
  if (!badge) return;
  const value = Number(count) || 0;
  badge.hidden = value === 0;
  badge.textContent = value === 0 ? "" : value > 99 ? "99+" : String(value);
}

async function refreshTasksBadge() {
  try {
    const payload = await api("/api/video-jobs?scope=active");
    updateTasksBadge(Number(payload.active_count || 0));
  } catch (error) {
    // 侧栏徽标属于辅助信息，失败时静默，不打断主流程
  }
}

function syncTaskScopeButtons() {
  const current = state.taskScope || "active";
  for (const scope of ["active", "all"]) {
    const button = workspace.querySelector(`[data-task-scope="${scope}"]`);
    if (!button) continue;
    button.setAttribute("aria-pressed", String(current === scope));
  }
}

function renderTaskCenter() {
  state.viewMode = "task-center";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "任务中心";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();

  workspace.innerHTML = `<section class="records-screen task-center-screen" aria-labelledby="task-center-title">
    <header class="records-heading"><div><p class="section-kicker">跨项目</p><h1 id="task-center-title">任务中心</h1>
      <p>本机所有项目的视频生成任务，列表每 5 秒自动刷新；取消只停止本机排队与轮询。</p></div></header>
    <div class="record-toolbar">
      <label class="record-search" for="task-center-search"><span class="sr-only">搜索任务</span><span aria-hidden="true">⌕</span>
        <input id="task-center-search" type="search" placeholder="搜索项目、镜头号或任务号" value="${escapeHTML(state.taskSearch || "")}" /></label>
      <div class="record-toolbar-meta">
        <button class="record-refresh" id="task-center-refresh" type="button" title="刷新列表"><span aria-hidden="true">↻</span> 刷新</button>
        <span class="record-divider" aria-hidden="true"></span>
        <div class="record-filters" role="group" aria-label="按范围筛选">
          <button type="button" data-task-scope="active" aria-pressed="${(state.taskScope || "active") === "active"}">需关注</button>
          <button type="button" data-task-scope="all" aria-pressed="${(state.taskScope || "active") === "all"}">全部</button>
        </div>
        <span class="record-divider" aria-hidden="true"></span>
        <label class="record-select">状态
          <select id="task-center-status">${TASK_FILTERS.map(([value, label]) => `<option value="${value}" ${(state.taskFilter || "all") === value ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      </div>
    </div>
    <p class="task-center-summary" id="task-center-summary" role="status">正在读取任务…</p>
    <div class="task-center-list" id="task-center-list" aria-live="polite"></div>
  </section>`;

  workspace.querySelector("#task-center-refresh")?.addEventListener("click", () => refreshTaskCenter());
  workspace.querySelector("#task-center-search")?.addEventListener("input", (event) => {
    state.taskSearch = event.currentTarget.value;
    renderTaskCenterRows();
  });
  workspace.querySelector("#task-center-status")?.addEventListener("change", (event) => {
    state.taskFilter = event.currentTarget.value;
    renderTaskCenterRows();
  });
  for (const scope of ["active", "all"]) {
    workspace.querySelector(`[data-task-scope="${scope}"]`)?.addEventListener("click", () => {
      state.taskScope = scope;
      syncTaskScopeButtons();
      refreshTaskCenter();
    });
  }
  workspace.querySelector("#task-center-list")?.addEventListener("click", (event) => {
    const open = event.target.closest("[data-task-open]");
    const cancel = event.target.closest("[data-task-cancel]");
    if (open) {
      const target = open.dataset.taskOpen;
      if (target) {
        // 视频任务属于制作流程，直接进制作详情才看得到镜头与装配；普通对话项目仍回对话页
        if (open.dataset.taskMode === "chat") openProject(target);
        else openProductionRecord(target);
      }
    } else if (cancel) {
      const [projectId, shotId] = String(cancel.dataset.taskCancel || "").split("|");
      cancelTaskFromCenter(projectId, shotId);
    }
  });
  syncTaskScopeButtons();
}

async function showTaskCenter() {
  renderTaskCenter();
  await refreshTaskCenter();
  clearInterval(state.taskCenterTimer);
  state.taskCenterTimer = setInterval(() => {
    if (state.viewMode !== "task-center") {
      clearInterval(state.taskCenterTimer);
      state.taskCenterTimer = null;
      return;
    }
    if (document.visibilityState === "visible") refreshTaskCenter();
  }, 5000);
}

function taskMatchesSearch(job, keyword) {
  const needle = String(keyword || "").trim().toLowerCase();
  if (!needle) return true;
  return [job.project_title, job.shot_id, job.id]
    .some((value) => String(value || "").toLowerCase().includes(needle));
}

function renderTaskCenterRows() {
  const list = document.querySelector("#task-center-list");
  const summary = document.querySelector("#task-center-summary");
  if (!list || !summary) return;
  const scope = state.taskScope || "active";
  const filter = state.taskFilter || "all";
  const keyword = (state.taskSearch || "").trim();
  const all = Array.isArray(state.taskJobs) ? state.taskJobs : [];
  const jobs = all.filter((job) => taskMatchesFilter(job, filter) && taskMatchesSearch(job, keyword));
  const scopeLabel = scope === "all" ? "全部任务" : "需关注任务";
  const worker = state.taskWorkerRunning === false ? "未运行" : "运行中";
  const chips = [
    `<span class="task-chip is-plain">${scopeLabel} ${all.length}</span>`,
    filter === "all" ? "" : `<span class="task-chip is-plain">只看「${taskFilterLabel(filter)}」</span>`,
    keyword ? `<span class="task-chip is-plain">搜索「${escapeHTML(keyword)}」</span>` : "",
    `<span class="task-chip ${Number(state.taskActiveCount || 0) ? "is-active" : "is-plain"}">进行中 ${Number(state.taskActiveCount || 0)}</span>`,
    `<span class="task-chip ${state.taskWorkerRunning === false ? "is-warn" : "is-ok"}">执行器${worker}</span>`,
    ...Object.entries(state.taskCounts || {})
      .filter(([, count]) => Number(count) > 0)
      .sort((a, b) => Number(b[1]) - Number(a[1]))
      .map(([status, count]) => `<span class="task-chip ${TASK_STATE_TONE[status] || ""}">${TASK_STATUS_LABELS[status] || status} ${count}</span>`),
  ].filter(Boolean).join("");
  summary.innerHTML = all.length
    ? chips
    : `<span class="task-chip is-plain">没有${scopeLabel}</span><span class="task-chip ${state.taskWorkerRunning === false ? "is-warn" : "is-ok"}">执行器${worker}</span>`;
  list.innerHTML = jobs.length
    ? jobs.map(taskRowHTML).join("")
    : `<p class="record-empty">${keyword
        ? `没有匹配「${escapeHTML(keyword)}」的任务。`
        : filter !== "all"
          ? `没有「${taskFilterLabel(filter)}」状态的任务。`
          : scope === "all"
            ? "这个项目库里还没有任何视频任务。"
            : "没有需要关注的视频任务——没有排队、提交中或失败的任务。"}</p>`;
}

async function refreshTaskCenter() {
  const list = document.querySelector("#task-center-list");
  const summary = document.querySelector("#task-center-summary");
  if (!list || !summary) return;
  try {
    const scope = state.taskScope || "active";
    const payload = await api(`/api/video-jobs?scope=${encodeURIComponent(scope)}`);
    state.taskJobs = Array.isArray(payload.jobs) ? payload.jobs.slice().reverse() : [];
    state.taskCounts = payload.counts || {};
    state.taskActiveCount = Number(payload.active_count || 0);
    state.taskWorkerRunning = payload.worker_running !== false;
    updateTasksBadge(state.taskActiveCount);
    renderTaskCenterRows();
  } catch (error) {
    summary.textContent = `读取任务失败：${error.message}`;
  }
}

async function cancelTaskFromCenter(projectId, shotId) {
  if (!projectId || !shotId) return;
  try {
    await api(`/api/projects/${encodeURIComponent(projectId)}/shots/${encodeURIComponent(shotId)}/video/cancel`, { method: "POST" });
    showNotice(`已取消 ${shotId} 的生成任务。`);
    await refreshTaskCenter();
    refreshTasksBadge();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function modelProbeStatusHTML(profileId) {
  const report = (state.modelProbe || {})[profileId];
  if (!report || report.pending) return "";
  const ok = report.ok === true;
  const latency = Number.isFinite(report.latency_ms) ? ` · ${report.latency_ms} ms` : "";
  return `<p class="model-probe-status ${ok ? "is-ok" : "is-fail"}" role="status">${ok ? "✓" : "✗"} ${escapeHTML(report.message || "")}${latency} · 未生成内容、零费用</p>`;
}

async function testModelConnection(profileId) {
  state.modelProbe = state.modelProbe || {};
  state.modelProbe[profileId] = { pending: true };
  renderModelSettings();
  try {
    const report = await api(`/api/config/models/${encodeURIComponent(profileId)}/test`, { method: "POST" });
    state.modelProbe[profileId] = report;
  } catch (error) {
    state.modelProbe[profileId] = { ok: false, message: error.message };
  }
  renderModelSettings();
}

function renderModelSettings() {
  const host = document.querySelector("#model-profiles");
  host.innerHTML = MODEL_GROUPS.map(([modality, label]) => {
    const profiles = state.config.model_profiles.filter((profile) => profile.modality === modality);
    const defaultId = state.config.defaults?.[modality] || "";
    return `<section class="model-group"><h3>${label}</h3>${profiles.length ? profiles.map((profile) => {
      const isDefault = defaultId === profile.id;
      const confirmingDelete = state.modelDeletePending === profile.id;
      const probe = (state.modelProbe || {})[profile.id];
      const onlyTextModel = modality === "text" && profiles.length === 1;
      return `<article class="model-row ${isDefault ? "is-default" : ""}">
        <div class="model-row-main">
          <div class="model-name-line"><strong>${escapeHTML(profile.name)}</strong>${isDefault ? '<span class="default-badge">默认</span>' : ""}</div>
          <small>${escapeHTML(profile.adapter)} · ${escapeHTML(profile.model_id)}</small>
          <small>${escapeHTML(profile.base_url || "Anthropic 官方 SDK")}</small>
        </div>
        <div class="model-row-actions">
          <span class="model-state ${profile.configured ? "is-ready" : "is-missing"}">${profile.configured ? "API Key 已配置" : "需填写 API Key"}</span>
          <button class="model-action" type="button" data-model-edit="${escapeHTML(profile.id)}">编辑</button>
          <button class="model-action" type="button" data-model-default="${escapeHTML(profile.id)}" ${isDefault ? "disabled" : ""}>${isDefault ? "当前默认" : "设为默认"}</button>
          ${confirmingDelete
            ? `<span class="model-delete-prompt">确定删除？</span><button class="model-action is-danger" type="button" data-model-delete-confirm="${escapeHTML(profile.id)}">确认删除</button><button class="model-action" type="button" data-model-delete-cancel>取消</button>`
            : `<button class="model-action is-danger" type="button" data-model-delete="${escapeHTML(profile.id)}" ${onlyTextModel ? 'disabled title="至少保留一个文本模型"' : ""}>删除</button>`}
          <button class="model-action" type="button" data-model-test="${escapeHTML(profile.id)}" ${probe?.pending ? "disabled" : ""}>${probe?.pending ? "测试中…" : "测试连接"}</button>
        </div>
        ${modelProbeStatusHTML(profile.id)}
      </article>`;
    }).join("") : '<p class="model-empty">尚未配置此类模型</p>'}</section>`;
  }).join("");
}

function renderAdapterOptions(select, modality, selected) {
  const options = [...(MODEL_ADAPTERS[modality] || [])];
  if (selected && !options.some(([value]) => value === selected)) {
    // 后端新增适配器前端还没登记时，保留原值，避免保存时被静默改成别的适配器
    options.push([selected, `${selected}（后端支持）`]);
  }
  select.innerHTML = options.map(([value, label]) =>
    `<option value="${escapeHTML(value)}" ${value === selected ? "selected" : ""}>${escapeHTML(label)}</option>`).join("");
}

async function openModelEditor(profile = null) {
  const existing = profile ? editableProfile(profile) : null;
  let apiKey = "";
  if (profile) {
    try {
      const credential = await api(`/api/config/models/${encodeURIComponent(profile.id)}/credential`);
      apiKey = credential.api_key || "";
    } catch (error) {
      setModelConfigStatus(error.message, true);
      return;
    }
  }
  const current = existing || {
    id: "", name: "", modality: "text", adapter: "openai_compatible",
    model_id: "", base_url: "", params: {},
  };
  const host = document.querySelector("#model-editor-host");
  host.innerHTML = `<form id="model-editor-form" class="model-editor" aria-labelledby="model-editor-title">
    <div class="model-editor-heading"><div><p class="section-kicker">${existing ? "编辑配置" : "新模型"}</p><h3 id="model-editor-title">${existing ? "编辑模型" : "添加模型"}</h3></div></div>
    <div class="model-form-grid">
      <label for="model-config-id">配置标识<input id="model-config-id" name="id" value="${escapeHTML(current.id)}" required maxlength="80" pattern="[a-z0-9][a-z0-9._-]*" placeholder="例如：agnes-text" ${existing ? "readonly" : ""}></label>
      <label for="model-config-name">显示名称<input id="model-config-name" name="name" value="${escapeHTML(current.name)}" required maxlength="100" placeholder="例如：Agnes 文本模型"></label>
      <label for="model-config-modality">模型类型<select id="model-config-modality" name="modality">${MODEL_GROUPS.map(([value, label]) => `<option value="${value}" ${value === current.modality ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      <label for="model-config-adapter">适配器<select id="model-config-adapter" name="adapter"></select></label>
      <label for="model-config-model-id">上游 model_id<input id="model-config-model-id" name="model_id" value="${escapeHTML(current.model_id)}" required maxlength="200" placeholder="供应商提供的模型 ID"></label>
      <label for="model-config-base-url">Base URL<input id="model-config-base-url" name="base_url" type="url" value="${escapeHTML(current.base_url)}" maxlength="2000" placeholder="https://api.example.com/v1"></label>
      <label class="model-field-wide" for="model-config-api-key">供应商 API Key<div class="model-secret-control"><input id="model-config-api-key" name="api_key" type="text" value="${escapeHTML(apiKey)}" maxlength="4096" placeholder="粘贴真实 API Key" autocomplete="off" spellcheck="false"><button class="model-action" id="toggle-model-key" type="button" aria-pressed="false">隐藏</button></div><small>编辑时会回填已保存的 Key。密钥仅保存在本机受限权限文件中，不会放入模型目录或普通配置接口。</small></label>
      <label class="model-field-wide" for="model-config-params">模型参数（JSON 对象）<textarea id="model-config-params" name="params_json" rows="6" spellcheck="false" required>${escapeHTML(JSON.stringify(current.params, null, 2))}</textarea></label>
    </div>
    <p class="model-editor-hint">适配器决定当前已实现的调用协议。Anthropic 使用官方 SDK；其他适配器请配置 HTTPS Base URL（本机服务可使用 HTTP）。清空 Key 并保存可移除此模型使用的凭据。</p>
    <p id="model-editor-error" class="model-editor-error" role="alert"></p>
    <div class="model-editor-actions"><button class="button button-subtle" id="cancel-model-edit" type="button">取消</button><button class="button button-primary" type="submit">保存模型</button></div>
  </form>`;

  const form = document.querySelector("#model-editor-form");
  const modalitySelect = form.elements.modality;
  const adapterSelect = form.elements.adapter;
  const baseUrlInput = form.elements.base_url;
  const keyInput = form.elements.api_key;
  const keyToggle = document.querySelector("#toggle-model-key");
  renderAdapterOptions(adapterSelect, current.modality, current.adapter);
  const updateBaseUrl = () => {
    const isAnthropic = adapterSelect.value === "anthropic";
    baseUrlInput.disabled = isAnthropic;
    if (isAnthropic) baseUrlInput.value = "";
    baseUrlInput.placeholder = isAnthropic ? "由 Anthropic 官方 SDK 管理" : "https://api.example.com/v1";
  };
  modalitySelect.addEventListener("change", () => {
    renderAdapterOptions(adapterSelect, modalitySelect.value, MODEL_ADAPTERS[modalitySelect.value][0][0]);
    updateBaseUrl();
  });
  adapterSelect.addEventListener("change", updateBaseUrl);
  keyToggle.addEventListener("click", () => {
    const showKey = keyInput.type === "password";
    keyInput.type = showKey ? "text" : "password";
    keyToggle.textContent = showKey ? "隐藏" : "显示";
    keyToggle.setAttribute("aria-pressed", String(showKey));
  });
  updateBaseUrl();
  document.querySelector("#cancel-model-edit").addEventListener("click", () => {
    host.innerHTML = "";
    document.querySelector("#add-model").focus();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = document.querySelector("#model-editor-error");
    error.textContent = "";
    let params;
    try {
      params = JSON.parse(form.elements.params_json.value);
      if (!params || Array.isArray(params) || typeof params !== "object") throw new Error("模型参数必须是 JSON 对象。");
    } catch (parseError) {
      error.textContent = parseError instanceof SyntaxError ? `模型参数 JSON 格式错误：${parseError.message}` : parseError.message;
      form.elements.params_json.focus();
      return;
    }
    const nextProfile = {
      id: form.elements.id.value.trim(),
      name: form.elements.name.value.trim(),
      modality: modalitySelect.value,
      adapter: adapterSelect.value,
      model_id: form.elements.model_id.value.trim(),
      base_url: baseUrlInput.value.trim(),
      api_key: keyInput.value,
      params,
    };
    const profiles = state.config.model_profiles.map(editableProfile);
    const index = profiles.findIndex((item) => item.id === nextProfile.id);
    if (index < 0) profiles.push(nextProfile);
    else profiles[index] = nextProfile;
    const defaults = Object.fromEntries(MODEL_GROUPS.map(([modality]) => [modality, state.config.defaults?.[modality] || ""]));
    try {
      await persistModelCatalog(profiles, defaults);
      host.innerHTML = "";
      setModelConfigStatus("模型配置已保存并立即生效。");
      renderModelSettings();
      focusModelEdit(nextProfile.id);
    } catch (saveError) {
      error.textContent = saveError.message;
    }
  });
  form.elements[existing ? "name" : "id"].focus();
}

function focusModelEdit(id) {
  const button = [...document.querySelectorAll("[data-model-edit]")].find((item) => item.dataset.modelEdit === id);
  (button || document.querySelector("#add-model")).focus();
}

async function persistModelCatalog(models, defaults) {
  state.config = await api("/api/config/models", {
    method: "PUT",
    body: JSON.stringify({ models, defaults }),
  });
  if (!state.project) state.selectedModel = state.config.default_model;
  syncModelControl();
  renderProjects();
  const configured = state.config.configured_modalities;
  const statusText = configured.text
    ? `已配置：文本${configured.image ? " · 图像" : ""}${configured.video ? " · 视频" : ""}${configured.audio ? " · 音频" : ""}`
    : "未配置文本模型 API Key · 请打开模型配置";
  document.querySelector("#provider-status").textContent = statusText;
  document.querySelector(".connection-dot").classList.toggle("is-unconfigured", state.config.provider_mode !== "connected");
}

async function setDefaultModel(id) {
  const profile = state.config.model_profiles.find((item) => item.id === id);
  if (!profile) return;
  const models = state.config.model_profiles.map(editableProfile);
  const defaults = Object.fromEntries(MODEL_GROUPS.map(([modality]) => [modality, state.config.defaults?.[modality] || ""]));
  defaults[profile.modality] = profile.id;
  try {
    await persistModelCatalog(models, defaults);
    setModelConfigStatus(`${profile.name} 已设为${MODEL_GROUPS.find(([modality]) => modality === profile.modality)?.[1]}默认模型。`);
    renderModelSettings();
  } catch (error) {
    setModelConfigStatus(error.message, true);
  }
}

async function deleteModel(id) {
  const profile = state.config.model_profiles.find((item) => item.id === id);
  if (!profile) return;
  const models = state.config.model_profiles.filter((item) => item.id !== id).map(editableProfile);
  const defaults = Object.fromEntries(MODEL_GROUPS.map(([modality]) => [modality, state.config.defaults?.[modality] || ""]));
  if (defaults[profile.modality] === id) {
    defaults[profile.modality] = models.find((item) => item.modality === profile.modality)?.id || "";
  }
  state.modelDeletePending = null;
  try {
    await persistModelCatalog(models, defaults);
    setModelConfigStatus(`${profile.name} 已删除。`);
    renderModelSettings();
  } catch (error) {
    setModelConfigStatus(error.message, true);
    renderModelSettings();
  }
}

function rememberDialogTrigger(dialog) {
  dialog.focusReturn = document.activeElement instanceof HTMLElement ? document.activeElement : null;
}

function restoreDialogFocus(dialog) {
  const target = dialog.focusReturn;
  dialog.focusReturn = null;
  if (target instanceof HTMLElement && target.isConnected) target.focus();
}

function showModelSettings() {
  state.modelDeletePending = null;
  setModelConfigStatus("");
  renderModelSettings();
  if (!modelsDialog.open) {
    rememberDialogTrigger(modelsDialog);
    modelsDialog.showModal();
  }
  document.querySelector("#add-model").focus();
}

function formatStorageBytes(value) {
  const bytes = Math.max(0, Number(value) || 0);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderUsageSummary(summary) {
  const host = document.querySelector("#usage-summary");
  if (!host) return;
  const limit = summary.daily_media_limit
    ? `${summary.media_calls_today} / ${summary.daily_media_limit}`
    : `${summary.media_calls_today} / 不限`;
  const remaining = summary.media_calls_remaining_today == null
    ? "不设每日上限"
    : `今日剩余 ${summary.media_calls_remaining_today} 次`;
  const rows = summary.totals || [];
  const failures = (summary.events || []).filter((event) =>
    ["failed", "timed_out", "stalled", "interrupted", "uncertain"].includes(event.status)
    && (event.error_detail || event.error_category || event.provider_status_code || event.provider_request_id)
  ).slice(0, 10);
  host.innerHTML = `
    <div class="usage-metrics">
      <div><span>今日媒体调用</span><strong>${escapeHTML(limit)}</strong><small>${escapeHTML(remaining)}</small></div>
      <div><span>本地保留记录</span><strong>${escapeHTML(summary.events?.length || 0)}</strong><small>最多展示最近 100 条</small></div>
    </div>
    ${rows.length ? `<div class="usage-table">${rows.map((row) => `
      <article class="usage-row">
        <div><strong>${escapeHTML(row.operation)}</strong><small>${escapeHTML(row.modality)} · ${escapeHTML(row.model_id)}</small></div>
        <div><strong>${escapeHTML(row.calls)} 次</strong><small>成功 ${escapeHTML(row.succeeded)} · 失败 ${escapeHTML(row.failed)} · 不确定 ${escapeHTML(row.uncertain || 0)}</small></div>
        <div><strong>${escapeHTML(row.input_tokens + row.output_tokens)} tokens</strong><small>已知费用 ${escapeHTML(Number(row.known_cost || 0).toFixed(4))}（${escapeHTML(row.cost_events)} 条供应商金额）</small></div>
      </article>`).join("")}</div>` : '<p class="usage-empty">尚无调用记录。</p>'}
    ${failures.length ? `<details class="usage-error-details"><summary>最近 ${failures.length} 条失败/状态不确定诊断（已脱敏）</summary><ol>${failures.map((event) => `<li>
      <strong>${escapeHTML(event.operation)} · ${escapeHTML(event.model_id || "未知模型")}</strong>
      <small>${escapeHTML(recordDate(event.created_at))} · ${escapeHTML(event.error_category || event.status)}${event.provider_status_code ? ` · HTTP ${escapeHTML(event.provider_status_code)}` : ""}${event.provider_request_id ? ` · 请求 ID ${escapeHTML(event.provider_request_id)}` : ""}</small>
      ${event.error_detail ? `<p>${escapeHTML(event.error_detail)}</p>` : ""}
    </li>`).join("")}</ol></details>` : ""}
  `;
}

async function refreshUsageSummary() {
  const host = document.querySelector("#usage-summary");
  if (host) host.textContent = "正在读取本地用量…";
  try {
    renderUsageSummary(await api("/api/usage"));
  } catch (error) {
    if (host) host.textContent = error.message;
  }
}

function renderVideoJobsSummary(data) {
  const host = document.querySelector("#video-jobs-summary");
  if (!host) return;
  const jobs = Array.isArray(data.jobs) ? data.jobs : [];
  const workerStatus = data.worker_running ? "后台工作线程运行中" : "后台工作线程未运行";
  host.innerHTML = `<p>${escapeHTML(workerStatus)} · ${jobs.length} 个需关注任务</p>${jobs.length
    ? `<div class="video-job-list">${jobs.slice().reverse().map((job) => `<article class="video-job-row">
      <strong>${escapeHTML(job.project_title || "未命名项目")} · ${escapeHTML(job.shot_id || "镜头未知")} · ${escapeHTML(job.status || "未知状态")}</strong>
      <small>更新于 ${escapeHTML(recordDate(job.updated_at || job.created_at))}${job.next_poll_at ? ` · 下次查询 ${escapeHTML(recordDate(job.next_poll_at))}` : ""}</small>
      ${job.error ? `<p>${escapeHTML(job.error)}</p>` : ""}</article>`).join("")}</div>`
    : '<p class="usage-empty">目前没有需关注的排队、失败或中断任务。</p>'}`;
}

async function refreshVideoJobsSummary() {
  const host = document.querySelector("#video-jobs-summary");
  if (host) host.textContent = "正在读取本地任务…";
  try {
    renderVideoJobsSummary(await api("/api/video-jobs"));
  } catch (error) {
    if (host) host.textContent = error.message;
  }
}

function selectedCleanupItems() {
  const host = document.querySelector("#storage-cleanup-list");
  if (!host) return { attachment_ids: [], storage_keys: [] };
  return {
    attachment_ids: [...host.querySelectorAll("[data-cleanup-attachment]:checked")].map((item) => item.dataset.cleanupAttachment),
    storage_keys: [...host.querySelectorAll("[data-cleanup-file]:checked")].map((item) => item.dataset.cleanupFile),
  };
}

function updateCleanupButton() {
  const button = document.querySelector("#confirm-storage-cleanup");
  if (!button) return;
  const selected = selectedCleanupItems();
  button.disabled = selected.attachment_ids.length + selected.storage_keys.length === 0;
}

function renderStorageCleanup(preview) {
  storageCleanupPreview = preview;
  const host = document.querySelector("#storage-cleanup-list");
  if (!host) return;
  const attachments = preview.attachments || [];
  const files = preview.files || [];
  if (!attachments.length && !files.length) {
    host.innerHTML = '<p class="usage-empty">没有发现可清理的未引用项目。</p>';
    updateCleanupButton();
    return;
  }
  host.innerHTML = `
    <p class="cleanup-total">${attachments.length} 个未引用附件记录 · ${files.length} 个未引用媒体文件 · ${formatStorageBytes(preview.total_bytes || 0)}</p>
    <div class="cleanup-candidates">
      ${attachments.map((item) => `<label class="cleanup-candidate"><input type="checkbox" data-cleanup-attachment="${escapeHTML(item.id)}" checked /><span><strong>${escapeHTML(item.filename)}</strong><small>附件记录 · ${formatStorageBytes(item.size)} · ${escapeHTML(item.project_id)}</small></span></label>`).join("")}
      ${files.map((item) => `<label class="cleanup-candidate"><input type="checkbox" data-cleanup-file="${escapeHTML(item.storage_key)}" checked /><span><strong>${escapeHTML(item.storage_key)}</strong><small>未引用媒体 · ${formatStorageBytes(item.size)}</small></span></label>`).join("")}
    </div>`;
  updateCleanupButton();
}

async function previewStorageCleanup() {
  const host = document.querySelector("#storage-cleanup-list");
  const status = document.querySelector("#storage-cleanup-status");
  const previewButton = document.querySelector("#preview-storage-cleanup");
  if (previewButton) previewButton.disabled = true;
  if (host) host.textContent = "正在检查本地引用…";
  if (status) status.textContent = "";
  try {
    renderStorageCleanup(await api("/api/storage/cleanup/preview"));
  } catch (error) {
    if (host) host.textContent = error.message;
  } finally {
    if (previewButton) previewButton.disabled = false;
  }
}

async function confirmStorageCleanup() {
  const selected = selectedCleanupItems();
  const count = selected.attachment_ids.length + selected.storage_keys.length;
  if (!count) return;
  const confirmed = await confirmInApp({
    title: "删除未引用的本地文件？",
    message: `将删除 ${selected.attachment_ids.length} 条未引用附件记录和 ${selected.storage_keys.length} 个未引用媒体文件。系统会在删除前再次检查引用；此操作无法撤销。`,
    confirmLabel: "确认删除",
    cancelLabel: "保留文件",
  });
  if (!confirmed) return;
  const button = document.querySelector("#confirm-storage-cleanup");
  if (button) button.disabled = true;
  const status = document.querySelector("#storage-cleanup-status");
  if (status) status.textContent = "正在再次检查引用并清理…";
  try {
    const result = await api("/api/storage/cleanup", {
      method: "POST",
      body: JSON.stringify({ confirm: true, ...selected }),
    });
    await previewStorageCleanup();
    if (status) status.textContent = `已删除 ${result.removed_attachments} 条附件记录、${result.removed_files.length} 个媒体文件（${formatStorageBytes(result.removed_bytes)}）。`;
  } catch (error) {
    if (status) status.textContent = error.message;
    updateCleanupButton();
  }
}

function healthRow(label, status, detail) {
  const tone = status === "failed" ? " is-failed" : status === "warning" ? " is-warn" : "";
  return `<div class="health-row${tone}"><strong>${label}</strong><span>${escapeHTML(detail)}</span></div>`;
}

function renderSystemHealth(snapshot) {
  const host = document.querySelector("#system-health-summary");
  if (!host) return;
  const checks = snapshot.checks || {};
  const database = checks.database || {};
  const storage = checks.storage || {};
  const ffmpeg = checks.ffmpeg || {};
  const speech = checks.speech || {};
  const worker = checks.video_worker || {};
  const backup = checks.backup || {};
  const queue = worker.queue || {};
  const labels = { ok: "运行正常", degraded: "有提醒", failed: "需要处理" };
  const formatMoment = (value) => (value ? new Date(value).toLocaleString() : "尚未运行");
  const rows = [
    healthRow("数据库", database.status, database.ok
      ? `schema v${database.schema_version} · 完整性通过 · ${formatStorageBytes(database.size_bytes || 0)}`
      : (database.detail || "检查失败")),
    healthRow("本地存储", storage.status, storage.exists
      ? `剩余 ${storage.free_gb ?? "?"} GB / ${storage.total_gb ?? "?"} GB（${storage.free_ratio == null ? "未知" : `${Math.round(Number(storage.free_ratio) * 100)}%`}） · 媒体 ${formatStorageBytes(storage.media_bytes || 0)} · 备份 ${formatStorageBytes(storage.backup_bytes || 0)}（${storage.backup_count || 0} 份） · 可回收 ${storage.orphan_count || 0} 个（${formatStorageBytes(storage.orphan_bytes || 0)}）`
      : (storage.detail || "媒体目录不可用")),
    healthRow("视频合成", ffmpeg.status, ffmpeg.available
      ? `${ffmpeg.libass ? "含 libass 字幕" : "缺少 libass（跳过烧录）"} · ${ffmpeg.version || "版本未知"}`
      : "未找到 ffmpeg"),
    healthRow("旁白语音", speech.status, speech.available
      ? `${speech.chinese_voices || 0} 个中文音色`
      : (speech.detail || "未找到 say")),
    healthRow("后台任务", worker.status, worker.running
      ? `循环 ${worker.cycles || 0} 次 · 队列 ${queue.queued || 0} / 提交中 ${queue.submitting || 0} / 轮询 ${queue.polling || 0}`
      : (worker.detail || "任务线程未运行")),
    healthRow("定时备份", backup.status, backup.enabled
      ? `每 ${backup.interval_hours}h · 保留 ${backup.retention} 份 · 上次 ${formatMoment(backup.last_run_at)}`
      : "未启用（BACKUP_INTERVAL_HOURS=0）"),
  ];
  host.innerHTML = `<div class="health-head"><span class="health-badge is-${escapeHTML(snapshot.status)}">${escapeHTML(labels[snapshot.status] || snapshot.status)}</span><span>自检时间 ${escapeHTML(formatMoment(snapshot.checked_at))}</span></div>${rows.join("")}`;
}

async function refreshSystemHealth(force = false) {
  const host = document.querySelector("#system-health-summary");
  const button = document.querySelector("#refresh-system-health");
  if (button) button.disabled = true;
  if (host && force) host.textContent = "正在自检…";
  try {
    renderSystemHealth(await api(`/api/system/diagnostics${force ? "?force=true" : ""}`));
  } catch (error) {
    if (host) host.textContent = error.message;
  } finally {
    if (button) button.disabled = false;
  }
}

function renderBackupSchedule(status) {
  const host = document.querySelector("#backup-schedule-summary");
  if (!host) return;
  if (!status.enabled) {
    host.textContent = "定时备份未启用（BACKUP_INTERVAL_HOURS=0）；仍可手动生成一次。";
    return;
  }
  const last = status.last_backup
    ? `${status.last_backup.name}（${formatStorageBytes(status.last_backup.bytes)}）`
    : "尚未生成";
  const next = status.next_run_at ? new Date(status.next_run_at).toLocaleString() : "待定";
  host.textContent = `每 ${status.interval_hours} 小时自动备份，保留 ${status.retention} 份；当前 ${status.backup_count} 份（${formatStorageBytes(status.total_bytes)}）。上次：${last}；下次：${next}。`;
}

async function refreshBackupStatus() {
  const host = document.querySelector("#backup-schedule-summary");
  try {
    renderBackupSchedule(await api("/api/backup/status"));
  } catch (error) {
    if (host) host.textContent = error.message;
  }
}

async function runBackupNow() {
  const button = document.querySelector("#run-backup-now");
  const status = document.querySelector("#backup-export-status");
  const confirmed = await confirmInApp({
    title: "立即生成一份完整备份？",
    message: "将把当前数据库和本地媒体打包到备份目录，并按保留策略清理旧备份。媒体较多时可能需要几十秒。",
    confirmLabel: "开始备份",
    cancelLabel: "取消",
  });
  if (!confirmed) return;
  if (button) button.disabled = true;
  if (status) status.textContent = "正在生成备份…";
  try {
    const result = await api("/api/backup/run", { method: "POST" });
    if (status) status.textContent = `已生成 ${result.backup.name}（${formatStorageBytes(result.backup.bytes)}），清理 ${result.pruned.length} 份旧备份。`;
    await Promise.all([refreshBackupStatus(), refreshSystemHealth(true)]);
  } catch (error) {
    if (status) status.textContent = error.message;
  } finally {
    if (button) button.disabled = false;
  }
}

async function latestBackupName() {
  const status = await api("/api/backup/status");
  const name = status.last_backup && status.last_backup.name;
  if (!name) throw new Error("还没有定时备份；先生成一份，再检查或恢复。");
  return name;
}

async function inspectLatestBackup() {
  const button = document.querySelector("#inspect-backup");
  const status = document.querySelector("#backup-export-status");
  if (button) button.disabled = true;
  if (status) status.textContent = "正在校验备份完整性…";
  try {
    const name = await latestBackupName();
    const result = await api(`/api/backup/inspect?name=${encodeURIComponent(name)}`);
    if (status) {
      status.textContent = `校验通过：${result.name} · ${result.file_count} 个文件 · ${formatStorageBytes(result.size_bytes)} · 创建于 ${new Date(result.created_at).toLocaleString()}。`;
    }
  } catch (error) {
    if (status) status.textContent = error.message;
  } finally {
    if (button) button.disabled = false;
  }
}

async function restoreLatestBackup() {
  const button = document.querySelector("#restore-backup");
  const status = document.querySelector("#backup-export-status");
  let name;
  try {
    name = await latestBackupName();
  } catch (error) {
    if (status) status.textContent = error.message;
    return;
  }
  const confirmed = await confirmInApp({
    title: "把最近的备份恢复到一个新目录？",
    message: `将从 ${name} 解出一份完整副本（数据库 + 媒体），放到单独的恢复目录；正在运行的数据库与媒体目录不会被覆盖。`,
    confirmLabel: "开始恢复",
    cancelLabel: "取消",
  });
  if (!confirmed) return;
  if (button) button.disabled = true;
  if (status) status.textContent = "正在校验并恢复到新目录…";
  try {
    const result = await api("/api/backup/restore", {
      method: "POST",
      body: JSON.stringify({ name, confirm: name }),
    });
    if (status) {
      status.textContent = `已恢复到 ${result.target}（${result.file_count} 个文件）。${result.note}`;
    }
  } catch (error) {
    if (status) status.textContent = error.message;
  } finally {
    if (button) button.disabled = false;
  }
}

async function showUsageSettings() {
  state.viewMode = "usage";
  workspace.classList.remove("chat-workspace");
  document.querySelector("#top-title").textContent = "用量与存储";
  const viewToggle = document.querySelector("#view-toggle");
  viewToggle.hidden = true;
  viewToggle.disabled = true;
  syncModelControl();
  // 沿用同一份内容节点，只把它移进工作台，保留已绑定的按钮事件。
  workspace.innerHTML = "";
  usageView.hidden = false;
  workspace.appendChild(usageView);
  renderProjects();
  await Promise.all([
    refreshUsageSummary(),
    refreshVideoJobsSummary(),
    previewStorageCleanup(),
    refreshSystemHealth(),
    refreshBackupStatus(),
  ]);
}

function announceBackupExport() {
  const status = document.querySelector("#backup-export-status");
  if (status) status.textContent = "正在生成备份；生成完成后请在浏览器下载列表确认文件。";
}

async function initialize() {
  try {
    let compatibility;
    [state.config, state.projects, state.skills, state.series, state.brandKits, state.novels, compatibility] = await Promise.all([
      api("/api/config"), api("/api/projects?view=summary"), api("/api/skills"), api("/api/series"), api("/api/brand-kits"), api("/api/novels"),
      api("/api/system/status").catch(() => null),
    ]);
    showCompatibilityStatus(compatibility);
    state.skillCount = state.skills.length;
    state.selectedModel = state.config.default_model;
    const configured = state.config.configured_modalities;
    const statusText = configured.text
      ? `已配置：文本${configured.image ? " · 图像" : ""}${configured.video ? " · 视频" : ""}${configured.audio ? " · 音频" : ""}`
      : "未配置文本模型 API Key · 请打开模型配置";
    document.querySelector("#provider-status").textContent = statusText;
    document.querySelector(".connection-dot").classList.toggle("is-unconfigured", state.config.provider_mode !== "connected");
    renderProjects();
    syncModelControl();
    modelSelect.addEventListener("change", updateModel);
    document.querySelector("#view-toggle").addEventListener("click", toggleProjectView);
    document.querySelector("#open-models").addEventListener("click", showModelSettings);
    document.querySelector("#open-tasks")?.addEventListener("click", showTaskCenter);
    refreshTasksBadge();
    setInterval(() => {
      if (document.visibilityState === "visible") refreshTasksBadge();
    }, 30000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshTasksBadge();
    });
    document.querySelector("#open-usage").addEventListener("click", showUsageSettings);
    document.querySelector("#notice-close")?.addEventListener("click", hideNotice);
    projectFilterInput?.addEventListener("input", () => {
      state.projectFilter = projectFilterInput.value || "";
      state.sidebarVisibleCount = SIDEBAR_PAGE_SIZE;
      renderProjects();
    });
    projectFilterInput?.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      projectFilterInput.value = "";
      state.projectFilter = "";
      state.sidebarVisibleCount = SIDEBAR_PAGE_SIZE;
      renderProjects();
    });
    document.querySelector("#export-backup").addEventListener("click", announceBackupExport);
    document.querySelector("#preview-storage-cleanup").addEventListener("click", previewStorageCleanup);
    document.querySelector("#confirm-storage-cleanup").addEventListener("click", confirmStorageCleanup);
    document.querySelector("#storage-cleanup-list").addEventListener("change", updateCleanupButton);
    document.querySelector("#refresh-video-jobs").addEventListener("click", refreshVideoJobsSummary);
    document.querySelector("#refresh-system-health").addEventListener("click", () => refreshSystemHealth(true));
    document.querySelector("#run-backup-now").addEventListener("click", runBackupNow);
    document.querySelector("#inspect-backup").addEventListener("click", inspectLatestBackup);
    document.querySelector("#restore-backup").addEventListener("click", restoreLatestBackup);
    document.querySelector("#add-model").addEventListener("click", () => openModelEditor());
    document.querySelector("#model-profiles").addEventListener("click", (event) => {
      const edit = event.target.closest("[data-model-edit]");
      const setDefault = event.target.closest("[data-model-default]");
      const requestDelete = event.target.closest("[data-model-delete]");
      const confirmDelete = event.target.closest("[data-model-delete-confirm]");
      const testConnection = event.target.closest("[data-model-test]");
      if (edit) {
        const profile = state.config.model_profiles.find((item) => item.id === edit.dataset.modelEdit);
        if (profile) openModelEditor(profile);
      } else if (setDefault) {
        setDefaultModel(setDefault.dataset.modelDefault);
      } else if (requestDelete) {
        state.modelDeletePending = requestDelete.dataset.modelDelete;
        setModelConfigStatus("");
        renderModelSettings();
        [...document.querySelectorAll("[data-model-delete-confirm]")]
          .find((button) => button.dataset.modelDeleteConfirm === state.modelDeletePending)?.focus();
      } else if (confirmDelete) {
        deleteModel(confirmDelete.dataset.modelDeleteConfirm);
      } else if (event.target.closest("[data-model-delete-cancel]")) {
        state.modelDeletePending = null;
        renderModelSettings();
      } else if (testConnection) {
        testModelConnection(testConnection.dataset.modelTest);
      }
    });
    document.querySelector("#close-models").addEventListener("click", () => modelsDialog.close());
    modelsDialog.addEventListener("close", () => restoreDialogFocus(modelsDialog));
    document.querySelector("#rename-form").addEventListener("submit", saveProjectTitle);
    document.querySelector("#rename-cancel").addEventListener("click", () => renameDialog.close());
    bindImageStudioEvents();
    document.querySelector("#open-image-studio")?.addEventListener("click", showImageStudio);
    document.querySelector("#open-video-studio")?.addEventListener("click", showVideoStudio);
    document.querySelector("#open-records")?.addEventListener("click", showProductionRecords);
    document.querySelector("#open-series")?.addEventListener("click", showSeriesLibrary);
    document.querySelector("#open-brand-kits")?.addEventListener("click", showBrandKitLibrary);
    document.querySelector("#open-novels")?.addEventListener("click", showNovelLibrary);
    document.querySelector("#new-project").addEventListener("click", async () => {
      if (!(await ensureCanvasSavedBeforeNavigation())) return;
      state.activeSeriesAssets = [];
      state.selectedSeriesId = null;
      clearPendingUploads();
      state.project = null;
      state.viewStage = null;
      state.chatMessages = [];
      state.chatHasMore = false;
      state.chatHistoryCursor = null;
      state.chatLoadingOlder = false;
      showNotice("");
      renderChatScreen();
      renderProjects();
      document.querySelector("#chat-input")?.focus();
    });
    document.querySelector("#new-workflow").addEventListener("click", async () => {
      if (!(await ensureCanvasSavedBeforeNavigation())) return;
      state.activeSeriesAssets = [];
      state.selectedSeriesId = null;
      clearPendingUploads();
      showNotice("");
      renderWorkflowSetup();
      renderProjects();
    });
    const mostRecent = state.projects.find((project) => !project.archived);
    if (mostRecent) await openProject(mostRecent.id);
    else renderChatScreen();
  } catch (error) {
    showNotice(error.message, true);
    workspace.innerHTML = '<div class="load-error"><h1>工作台暂时无法启动</h1><p>请确认后端服务已运行，然后刷新页面。</p></div>';
  }
}

initialize();
