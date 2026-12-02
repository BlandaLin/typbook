function moveNavRuler() {
  const nav = document.getElementById("desktopNav");
  const ruler = document.getElementById("navRuler");
  const activeBtn = nav.querySelector(`.step-tab[data-step="${state.step}"]`);
  if (!activeBtn || !ruler) return;
  const navRect = nav.getBoundingClientRect();
  const btnRect = activeBtn.getBoundingClientRect();
  ruler.style.width = `${btnRect.width}px`;
  ruler.style.transform = `translateX(${btnRect.left - navRect.left}px)`;
}

function tweenValue(el, from, to, duration, formatter) {
  cancelAnimationFrame(tweenFrame);
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || Math.abs(to - from) < 0.00001) {
    el.textContent = formatter(to);
    return;
  }
  const start = performance.now();
  function frame(now) {
    const t = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - t, 3);
    el.textContent = formatter(from + (to - from) * eased);
    if (t < 1) tweenFrame = requestAnimationFrame(frame);
  }
  tweenFrame = requestAnimationFrame(frame);
}

let tweenFrame = 0;
let preferenceWrites = Promise.resolve();

const state = {
  bookId: "", epoch: 0, step: 1, preset: "balanced", fmt: "pdf-mono", auditFilter: "all",
  lastUsd: 0, books: [], chapters: [], terms: [], issues: [], selected: new Set(),
  book: null, bookLoading: false, job: null, stream: null, config: null, provider: "", proof: null,
  estimate: null, glossaryToolsBusy: false,
  auditItems: [], auditRendered: 0, auditLoading: false, exportRunning: false,
  proofChoices: [], proofOrigin: "rules", proofView: "rules", proofSaving: false,
  consistency: {report: null, loading: false, saving: false},
  specimen: {mode: "mock", revision: 0, timer: 0, pending: false, warning: "", pages: [], total: 0, index: 0},
};
const AUDIT_PAGE_SIZE = 30;
const $ = id => document.getElementById(id);
const all = selector => [...document.querySelectorAll(selector)];
const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const html = value => String(value ?? "").replace(/[&<>"\x27]/g, char => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "\x27": "&#39;",
})[char]);
const chapterTitle = ch => ch.title_tgt || ch.title_src || `第 ${ch.seq_index} 章`;
const roleNames = {
  body: "正文", reference: "文献", figure: "图片", table: "表格", verse: "诗节",
  verbatim: "代码 / 公式", callout: "侧栏", footnote: "脚注", caption: "图注", inset: "插段", blockquote: "引文",
  heading_1: "一级标题", heading_2: "二级标题", heading_3: "三级标题", heading_4: "四级标题",
  endnote: "尾注", divider: "分隔线",
};
const skipReasons = {front_matter: "前辅文", back_matter: "尾注或索引"};
const assetKinds = [
  ["figures", "图片"], ["tables", "表格"], ["verses", "诗节"],
  ["verbatims", "代码 / 公式"], ["callouts", "侧栏"], ["assets_count", "存档图片"],
];
const ruleNames = {
  untranslated_or_english_leak: "英文漏译", number_year_mismatch: "数字差异",
  ocr_fused_year_suspect: "粘连年份", table_structure_mismatch: "表格结构",
};
const providerNames = { deepseek: "DeepSeek", openai: "OpenAI", anthropic: "Anthropic", gemini: "Gemini", ollama: "Ollama" };
const keyHelp = {
  deepseek: "支持自动前缀缓存。DeepSeek Tools 可复用 DeepSeek 密钥。",
  openai: "使用 OpenAI 兼容接口，支持前缀缓存遥测。",
  anthropic: "使用原生 Anthropic Messages 接口与显式前缀缓存。",
  gemini: "使用 Gemini 的 OpenAI 兼容接口。",
  ollama: "本地服务可免密钥。请填入本机已安装的模型名。",
};

async function api(path, {method = "GET", body} = {}) {
  const isForm = body instanceof FormData;
  const response = await fetch(`/api${path}`, {
    method, credentials: "same-origin",
    headers: body && !isForm ? {"Content-Type": "application/json"} : undefined,
    body: isForm ? body : body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail ?? data?.error;
    throw new Error(typeof detail === "string" ? detail :
      detail?.message || (response.status === 403 ? "请重新打开启动时的会话链接。" : `请求失败 (${response.status})`));
  }
  return data;
}

const bookPath = (suffix = "") => `/books/${encodeURIComponent(state.bookId)}${suffix}`;
const checkedChapters = () => state.chapters.filter(ch => !ch.skipped).map(ch => ch.seq_index);
const jobActive = () => ["queued", "running", "cancelling"].includes(state.job?.state);
const missingTranslationKey = () => state.config?.translation_requires_key &&
  state.config.api_key_source === "unset";

function notice(message = "", target = "workbenchStatus") {
  const node = $(target);
  node.textContent = message;
  if (target === "workbenchStatus") node.classList.toggle("hidden", !message);
}

function handle(node, event, action, target) {
  $(node).addEventListener(event, async evt => {
    try { await action(evt); } catch (error) { notice(error.message, target); }
  });
}

function switchStep(nextStep) {
  if (state.step === nextStep) return;
  state.step = nextStep;
  renderNavigation(true);
  refreshStep().catch(error => notice(error.message));
}

function renderNavigation(animatePanel = false) {
  all(".step-tab, .step-tab-m").forEach(btn => {
    const active = Number(btn.dataset.step) === state.step;
    if (active) btn.setAttribute("aria-current", "step");
    else btn.removeAttribute("aria-current");
    btn.classList.toggle("text-[var(--foreground)]", active);
    btn.classList.toggle("text-[var(--muted-foreground)]", !active);
    if (btn.classList.contains("step-tab-m")) {
      btn.classList.toggle("border-[var(--primary)]", active);
      btn.classList.toggle("border-transparent", !active);
    }
  });
  requestAnimationFrame(moveNavRuler);
  all(".step-panel").forEach((el, idx) => {
    const show = idx + 1 === state.step;
    el.classList.toggle("hidden", !show);
    if (show && animatePanel) {
      el.classList.remove("panel-enter");
      void el.offsetWidth;
      el.classList.add("panel-enter");
    }
  });
}

async function refreshBooks(preferred = state.bookId, refresh = false) {
  const {books, default_book_id} = await api(refresh ? "/books?refresh=true" : "/books");
  state.books = books;
  const book = [preferred, default_book_id].map(id => books.find(item => item.id === id)).find(Boolean) || books[0];
  $("bookSwitcher").replaceChildren(new Option(books.length ? "选择书目" : "暂无书目", ""),
    ...books.map(item => new Option(editionLabel(item), item.id)));
  await selectBook(book?.id || "");
}

function editionLabel(book) {
  return `${book.title} (${book.source_language} → ${book.target_language})`;
}

function setBookBusy(busy) {
  state.bookLoading = busy;
  $("bookLoadStatus").classList.toggle("hidden", !busy);
  $("chapterPanel").setAttribute("aria-busy", busy);
}

async function selectBook(id) {
  const epoch = ++state.epoch;
  if (id !== state.bookId) {
    $("seriesSelect").replaceChildren(new Option("未启用", ""));
    $("tmReuseExact").checked = false;
    $("newSeriesForm").classList.add("hidden");
    $("newSeriesName").value = "";
    $("optCoverStyle").value = "classic";
    for (const id of ["optSubtitle", "optTranslator", "optSeriesName", "optCoverImage"]) $(id).value = "";
  }
  state.bookId = id;
  state.book = state.books.find(book => book.id === id);
  setBookBusy(Boolean(id));
  $("bookSwitcher").value = id;
  state.stream?.close();
  state.stream = null;
  state.job = null;
  state.chapters = [];
  state.terms = [];
  state.estimate = null;
  state.glossaryToolsBusy = false;
  renderTermCandidates([]);
  notice("", "glossaryToolStatus");
  state.issues = [];
  setAuditBusy(false);
  state.selected.clear();
  state.auditFilter = "all";
  state.proof = null;
  state.proofSaving = false;
  state.consistency = {report: null, loading: false, saving: false};
  renderConsistency();
  notice("", "consistencyStatus");
  clearBookPreview();
  for (const id of ["proofChapter", "proofRole", "proofStatus", "proofSearch"]) $(id).value = "";
  clearTimeout(proofSearchTimer);
  proofChoicesRevision++;
  setProofChoices("输入关键词或选择筛选条件");
  cancelAnimationFrame(tweenFrame);
  state.lastUsd = 0;
  $("estUsd").textContent = id ? "计算中…" : "—";
  for (const field of ["estParas", "estTokens"]) $(field).textContent = "—";
  setEstimateBusy(Boolean(id));
  $("estimateNote").textContent = "";
  renderPolishEstimate();
  $("autoSkipNotice").classList.add("hidden");
  toggleMetadataForm(false);
  $("proofEditor").classList.add("hidden");
  $("styleCard").classList.add("hidden");
  $("styleCard").open = false;
  $("exportToast").classList.add("hidden");
  renderTelemetry();
  renderGlossary();
  renderAudits();
  renderBook(state.book);
  if (!id) return;
  try {
    const [catalog, status] = await Promise.all([api(bookPath("/chapters")), api(bookPath("/status"))]);
    if (epoch !== state.epoch) return;
    setBookBusy(false);
    applyCatalog(catalog);
    if (status.job) watchJob(status.job);
    await Promise.all([updateEstimate(), refreshStep(status)]).catch(error => {
      if (epoch === state.epoch) notice(error.message);
    });
  } finally {
    if (epoch === state.epoch && state.bookLoading) {
      setBookBusy(false);
      setEstimateBusy(false);
      $("estUsd").textContent = "未计算";
      updateButtons();
    }
  }
}

function applyCatalog({book, chapters}) {
  state.book = book;
  state.chapters = chapters;
  renderBook(book);
  if (state.specimen.mode === "pdf") refreshBookPreview(true);
}

async function reloadChapters() {
  const epoch = state.epoch;
  const catalog = await api(bookPath("/chapters"));
  if (epoch === state.epoch) applyCatalog(catalog);
}

function toggleMetadataForm(open) {
  $("bookMetadataForm").classList.toggle("hidden", !open);
  $("editBookBtn").setAttribute("aria-expanded", open);
  if (open) {
    $("bookTitleInput").value = state.book.title;
    $("bookAuthorInput").value = state.book.author;
    $("bookTitleInput").focus();
  }
}

async function saveBookMetadata(event) {
  event.preventDefault();
  const epoch = state.epoch;
  const body = {title: $("bookTitleInput").value.trim(), author: $("bookAuthorInput").value.trim()};
  if (!body.title) {
    notice("请输入书名。");
    return;
  }
  const {book} = await api(bookPath(), {method: "PATCH", body});
  if (epoch !== state.epoch) return;
  state.book = book;
  state.books = state.books.map(item => item.id === book.id ? book : item);
  $("bookSwitcher").selectedOptions[0].textContent = editionLabel(book);
  renderBook(book);
  if (state.specimen.mode === "pdf") refreshBookPreview(true);
  toggleMetadataForm(false);
  $("editBookBtn").focus();
  notice("已保存书名与作者。");
}

function renderBook(book) {
  const source = book?.source_type;
  const labels = state.config?.publication_labels?.[book?.target_language];
  $("tocLabel").textContent = labels ? `生成书前目录（${labels.toc_title}）` : "生成书前目录页";
  $("colophonLabel").textContent = labels ? `附《${labels.colophon_title}》` : "附译本版权页";
  $("s1SourceBadge").textContent = ({
    native_pdf: "NATIVE PDF", scanned_pdf: "SCANNED PDF", ocr: "SCANNED PDF",
    markdown: "MARKDOWN", epub: "EPUB", docx: "DOCX",
  })[source] || "—";
  $("s1BookTitle").textContent = book?.title || "打开底本";
  $("s1BookMeta").textContent = book ? [book.author, book.page_count && `${book.page_count} 页`].filter(Boolean).join(" · ")
    : "上传 PDF、EPUB 原版电子书、DOCX 或 Markdown，或在上方选择已有书目。";
  $("editBookBtn").classList.toggle("hidden", !book);
  const scanned = source === "scanned_pdf" || source === "ocr";
  $("s1OcrNotice").classList.toggle("hidden", !scanned);
  $("s1OcrDetails").textContent = scanned ? `${state.config?.ocr_api_style || "OCR"} · ${book.paragraph_count ? "可恢复 OCR" : "等待识别"}` : "";
  $("s1StatChapters").textContent = book ? book.chapter_count : "—";
  $("s1StatRefs").textContent = book ? state.chapters.reduce((sum, ch) => sum + (ch.reference || 0), 0) : "—";
  $("s1StatMerges").textContent = book ? state.chapters.reduce((sum, ch) => sum + (ch.cross_page_merges || 0), 0) : "—";
  const badges = assetKinds.filter(([key]) => (book?.[key] ?? 0) > 0);
  $("assetBadges").innerHTML = badges.map(([key, label]) =>
    `<span class="asset-badge">${label} <b>${html(book[key])}</b></span>`).join("") ||
    (book ? '<span class="text-xs text-[var(--muted-foreground)]">纯文本结构</span>' : "");
  $("chapterTableBody").innerHTML = state.chapters.length ? state.chapters.map(ch => {
    const page = ch.page_start == null ? "—" : ch.page_start === ch.page_end || ch.page_end == null ? ch.page_start : `${ch.page_start}–${ch.page_end}`;
    const tags = ["reference", "figure", "table", "verse", "verbatim", "callout"]
      .filter(role => ch[role]).map(role => `${roleNames[role]} ${ch[role]}`);
    if (ch.suggested_skip) tags.push(skipReasons[ch.skip_reason] || "建议跳过");
    return `
      <tr class="hover:bg-[var(--background)]/70 transition-colors">
        <td class="py-2.5 px-4"><input type="checkbox" aria-label="选译第 ${html(ch.seq_index)} 章" data-ch="${html(ch.seq_index)}" class="ch-check accent-[var(--primary)] cursor-pointer" ${ch.skipped ? "" : "checked"} /></td>
        <td class="py-2.5 px-2 font-mono text-[var(--muted-foreground)]">${html(String(ch.seq_index).padStart(2, "0"))}</td>
        <td class="py-2.5 px-3 font-medium">${html(chapterTitle(ch))}</td>
        <td class="py-2.5 px-3 font-mono text-[var(--muted-foreground)]">${html(page)}</td>
        <td class="py-2.5 px-3 font-mono tabular-nums text-right">${html(ch.paragraph_count)}</td>
        <td class="py-2.5 px-4 font-mono text-[var(--muted-foreground)]">${html(tags.join(" · ") || "—")}</td>
      </tr>`;
  }).join("") : `<tr><td class="empty-cell" colspan="6">${book ? "暂无已解析章节" : "选择或上传底本后显示章节"}</td></tr>`;
  const currentChapter = $("proofChapter").value;
  $("proofChapter").replaceChildren(new Option("全部章节", ""),
    ...state.chapters.map(ch => new Option(chapterTitle(ch), ch.seq_index)));
  $("proofChapter").value = state.chapters.some(ch => String(ch.seq_index) === currentChapter) ? currentChapter : "";
  renderPreview();
  updateButtons();
}

function updateButtons() {
  const selected = Boolean(state.bookId);
  const available = selected && !state.bookLoading && state.chapters.length > 0;
  const running = jobActive();
  const references = $("translateReferences").checked;
  const scope = state.chapters.filter(ch => !ch.skipped);
  const translatable = scope.some(ch => ch.translatable_count > 0 || references && ch.translatable_references > 0);
  const sourceType = state.book?.source_type;
  const needsOcr = sourceType === "scanned_pdf" || (sourceType === "ocr" && !state.book.paragraph_count);
  const canTranslate = available && !needsOcr && translatable && !state.changingChapters;
  $("prepBtn").disabled = $("runTranslateBtn").disabled = !canTranslate || running;
  $("approveAllGlossaryBtn").disabled = !available || running || !state.terms.some(term => !term.approved && term.term_tgt);
  all("#scanGlossaryBtn, #importGlossaryBtn, #addCandidatesBtn").forEach(node => {
    node.disabled = !available || running || state.glossaryToolsBusy;
  });
  $("exportGlossaryBtn").disabled = !available;
  const seriesBusy = !available || running || state.glossaryToolsBusy;
  $("seriesSelect").disabled = seriesBusy;
  all("#newSeriesForm button, #newSeriesName").forEach(node => { node.disabled = seriesBusy; });
  for (const id of ["pullSeriesBtn", "pushSeriesBtn", "tmReuseExact"]) {
    $(id).disabled = seriesBusy || !$("seriesSelect").value;
  }
  const review = $("pauseForGlossary").checked;
  const ready = state.terms.length > 0 &&
    (!review || (state.book?.brief_prepared && state.terms.every(term => term.approved)));
  $("prepBtn").classList.toggle("primary-action", !ready);
  $("runTranslateBtn").classList.toggle("primary-action", Boolean(ready));
  all(".ch-check, #autoSkipMatterBtn, #selectAllChBtn, #selectCoreChBtn").forEach(node => {
    node.disabled = !available || running || state.changingChapters;
  });
  $("startOcrBtn").disabled = !selected || state.bookLoading || running;
  $("editBookBtn").disabled = !selected || state.bookLoading || running;
  $("goStep2Btn").disabled = !canTranslate || running;
  let scopeAction = "确认范围并进入翻译台 →";
  if (!state.bookLoading && needsOcr) scopeAction = "请先在上方启动 OCR 识别";
  else if (available && !translatable) scopeAction = "请先选择包含可译段落的章节";
  $("goStep2Btn").textContent = scopeAction;
  $("cancelJobBtn").classList.toggle("hidden", !running);
  $("concurrencyRange").disabled = running;
  all("#addTermForm button, .g-edit").forEach(node => { node.disabled = !available || running; });
  all(".g-approve").forEach(node => {
    node.disabled = !available || running || !node.closest("[data-grow]").querySelector(".g-edit").value.trim();
  });
  const proofWriting = running || state.proofSaving || state.consistency.saving;
  $("requeueSelectedBtn").disabled = !state.selected.size || proofWriting;
  $("requeueRuleBtn").disabled = state.auditFilter === "all" || proofWriting;
  for (const id of ["proofSearch", "proofChapter", "proofRole", "proofStatus"]) $(id).disabled = !selected || state.bookLoading;
  updateConsistencyControls();
  if ($("proofSave")) {
    const readOnly = state.proof?.editable === false;
    $("proofSave").disabled = readOnly || proofWriting;
    all("#proofForm textarea").forEach(input => {
      input.readOnly = readOnly || state.proofSaving || state.consistency.saving;
    });
  }
  updateExportControls();
}

let estimateRevision = 0;
function setEstimateBusy(busy) {
  $("estimatePanel").setAttribute("aria-busy", busy);
  $("estimateLoading").classList.toggle("hidden", !busy);
}

function renderPolishEstimate(result) {
  const route = result?.polish_route;
  const warning = result?.polish_warning || "";
  $("polishRoute").textContent = route ? `润色接口 ${route.provider} · ${route.endpoint} · ${route.model}` : "";
  $("polishWarning").textContent = warning;
  $("polishJobWarning").textContent = warning;
  $("polishJobWarning").classList.toggle("hidden", !warning);
}

async function updateEstimate() {
  const revision = ++estimateRevision;
  const epoch = state.epoch;
  all(".preset-btn").forEach(btn => {
    const active = btn.dataset.preset === state.preset;
    btn.className = `preset-btn py-2 px-2.5 text-left cursor-pointer transition-colors duration-150 ${active ? "preset-active" : "text-[var(--muted-foreground)] hover:bg-[var(--card)]"}`;
    btn.setAttribute("role", "radio");
    btn.setAttribute("aria-checked", active);
  });
  $("polishEndnotes").disabled = state.preset !== "literary";
  state.estimate = null;
  renderPolishEstimate();
  if (!state.bookId || state.bookLoading) return;
  cancelAnimationFrame(tweenFrame);
  setEstimateBusy(true);
  let result;
  try {
    result = await api(bookPath("/estimate"), {
      method: "POST", body: {
        preset: state.preset, chapters: checkedChapters(), retranslate: false, retry_failed: true,
        translate_references: $("translateReferences").checked,
        polish_endnotes: $("polishEndnotes").checked, ...memoryOptions(),
      },
    });
  } catch (error) {
    if (epoch !== state.epoch || revision !== estimateRevision) return;
    $("estUsd").textContent = "未计算";
    throw error;
  } finally {
    if (epoch === state.epoch && revision === estimateRevision) setEstimateBusy(false);
  }
  if (epoch !== state.epoch || revision !== estimateRevision) return;
  const [estimate] = result.estimates;
  state.estimate = {...estimate, independent_polish: result.polish_route?.independent};
  renderPolishEstimate(result);
  $("estParas").textContent = `${estimate.paragraphs} 段` +
    (estimate.tm_reused_paragraphs ? ` · 记忆复用 ${estimate.tm_reused_paragraphs} 段` : "");
  const formatTokens = count => count == null ? "—" : `${(count / 1000).toFixed(1)}k`;
  $("estTokens").textContent = `${formatTokens(estimate.input_cache_hit_tokens)} / ${formatTokens(estimate.input_cache_miss_tokens)}`;
  const unknown = estimate.unpriced_models || result.unpriced_models || [];
  $("estimateNote").textContent = unknown.length ? `未定价模型 ${unknown.join("、")} · 金额仅含可定价模型` : "";
  const next = Number(estimate.cost_usd || 0);
  tweenValue($("estUsd"), state.lastUsd, next, 220, value => `$${value.toFixed(4)}`);
  state.lastUsd = next;
}

async function skipChapters(body) {
  if (!state.bookId) return;
  const epoch = state.epoch;
  state.changingChapters = true;
  updateButtons();
  try {
    const result = await api(bookPath("/chapters/skip"), {method: "POST", body});
    if (epoch !== state.epoch) return;
    applyCatalog(result);
    await updateEstimate();
  } finally {
    state.changingChapters = false;
    updateButtons();
  }
}

async function ingest(body) {
  notice("正在解析底本…");
  const languages = {source_language: $("importSourceLang").value, target_language: $("importTargetLang").value};
  if (body instanceof FormData) {
    for (const [key, value] of Object.entries(languages)) body.set(key, value);
  } else {
    Object.assign(body, languages);
  }
  const result = await api("/books/ingest", {method: "POST", body});
  await refreshBooks(result.book_id || result.book.id);
  if (state.bookId === result.book_id && result.auto_skipped_count > 0) {
    $("autoSkipMessage").textContent = `已自动跳过 ${result.auto_skipped_count} 个前后辅文，以节省预算并减少校样噪声。可在下方重新勾选恢复。`;
    $("autoSkipNotice").classList.remove("hidden");
  }
  if (result.ocr_suggestion) {
    const suggested = result.ocr_suggestion;
    state.ocrSuggestion = {...suggested, bookId: state.bookId};
    $("s1OcrDetails").textContent = [suggested.ocr_api_style, suggested.purpose,
      suggested.dpi && `${suggested.dpi} DPI`].filter(Boolean).join(" · ");
  }
  notice(result.source_type === "scanned_pdf" ? "检测到扫描件，可启动 OCR。" : "已打开底本。");
}

async function refreshStep(status) {
  if (!state.bookId || state.bookLoading) return;
  if (state.step === 2) await Promise.all([loadGlossary(), loadStyleCard(status), loadSeries()]);
  if (state.step === 3) {
    const {mode, pages, pending} = state.specimen;
    if (mode === "pdf" && !pages.length && !pending) refreshBookPreview();
    await Promise.all([state.proofView === "consistency" ? loadConsistency() : loadAudit(), loadProofChoices()]);
  }
}

async function loadStyleCard(status) {
  const epoch = state.epoch;
  const {profile, prepared} = status || await api(bookPath("/status"));
  if (epoch !== state.epoch) return;
  const labels = {genre: "体裁", era: "时代", syntax: "句法", extra_notes: "编辑注记"};
  const values = Object.entries(labels).filter(([key]) => profile?.[key]);
  $("styleCard").classList.toggle("hidden", !prepared || !values.length);
  $("styleCardValues").innerHTML = values.map(([key, label]) =>
    `<dt>${label}</dt><dd>${html(profile[key])}</dd>`).join("");
}

async function loadGlossary() {
  const epoch = state.epoch;
  const {terms} = await api(bookPath("/glossary"));
  if (epoch !== state.epoch) return;
  state.terms = terms;
  renderGlossary();
}

function memoryOptions() {
  const series = $("seriesSelect").value;
  return series ? {series, tm_reuse_exact: $("tmReuseExact").checked} : {};
}

async function loadSeries(preferred) {
  const epoch = state.epoch;
  const {series} = await api("/memory/series");
  if (epoch !== state.epoch) return;
  const select = $("seriesSelect");
  const selected = preferred ?? select.value;
  const compatible = series.filter(item => item.source_language === state.book.source_language &&
    item.target_language === state.book.target_language);
  const create = new Option("新建词库…", "");
  create.dataset.create = "true";
  select.replaceChildren(new Option("未启用", ""), ...compatible.map(item =>
    new Option(`${item.name}（${item.term_count} 词 / ${item.tm_count} 段）`, item.name)), create);
  select.value = compatible.some(item => item.name === selected) ? selected : "";
  $("newSeriesForm").classList.add("hidden");
  updateButtons();
}

async function createSeries(event) {
  event.preventDefault();
  const name = $("newSeriesName").value.trim();
  if (!name) return;
  await runGlossaryTool(async epoch => {
    const created = await api("/memory/series", {method: "POST", body: {
      name, source_language: state.book.source_language, target_language: state.book.target_language,
    }});
    if (epoch !== state.epoch) return;
    $("newSeriesName").value = "";
    await loadSeries(created.name);
    if (epoch !== state.epoch) return;
    notice(`已选择「${created.name}」。`, "glossaryToolStatus");
    await updateEstimate();
  });
}

async function transferSeries(action) {
  const series = $("seriesSelect").value;
  if (!series) return;
  await runGlossaryTool(async epoch => {
    const push = action === "push";
    const result = await api(bookPath(`/memory/${action}`), {
      method: "POST", body: push ? {series, include_tm: true} : {series},
    });
    if (epoch !== state.epoch) return;
    notice(push ? `已回写 ${result.term_count} 条术语、${result.tm_count} 段译文。` :
      `已挂载「${series}」，导入 ${result.term_count} 条术语。`, "glossaryToolStatus");
    await Promise.all([push ? loadSeries(series) : loadGlossary(), updateEstimate()]);
  });
}

function stamp(row, index = 0) {
  row.classList.remove("row-approved-flash");
  void row.offsetWidth;
  if (index && !reducedMotion()) setTimeout(() => row.classList.add("row-approved-flash"), index * 45);
  else row.classList.add("row-approved-flash");
}

function renderGlossary() {
  const q = $("glossarySearch").value.trim().toLowerCase();
  const rows = state.terms.filter(g => [g.term_src, g.term_tgt].some(text => text.toLowerCase().includes(q)));
  $("glossaryTableBody").innerHTML = rows.length ? rows.map(g => `
    <tr data-grow="${html(g.id)}" class="hover:bg-[var(--background)]/70 transition-colors">
      <td class="py-2 px-4"><input type="checkbox" aria-label="核准 ${html(g.term_src)}" class="g-approve accent-[var(--primary)] cursor-pointer" ${g.approved ? "checked" : ""} /></td>
      <td class="py-2 px-3 font-mono font-medium">${html(g.term_src)}</td>
      <td class="py-2 px-3"><input type="text" aria-label="${html(g.term_src)} 的定译" value="${html(g.term_tgt)}" class="g-edit w-full px-2 py-1 border border-[var(--border)] bg-[var(--background)] text-xs focus:outline-none focus:border-[var(--primary)] transition-colors" /></td>
      <td class="py-2 px-4 text-[var(--muted-foreground)] truncate max-w-[170px]" title="${html(g.local_context || g.note)}">${html(g.local_context || g.note || "—")}</td>
    </tr>`).join("") : `<tr><td class="empty-cell" colspan="4">${glossaryEmptyMessage()}</td></tr>`;
  updateButtons();
}

function glossaryEmptyMessage() {
  if (state.terms.length) return "暂无匹配术语";
  if (!state.bookId) return "选择书目后可抽取术语";
  if (state.book?.brief_prepared) return "本次未抽取到术语。可手动新增定译，也可继续批翻。";
  return "术语表为空。先抽取术语与风格并核准定译，批翻时可保持人名和专名一致。";
}

function renderTermCandidates(candidates) {
  $("termCandidates").classList.toggle("hidden", !candidates.length);
  $("termCandidates").open = Boolean(candidates.length);
  $("termCandidateList").innerHTML = candidates.map(term => `
    <li><strong>${html(term.term_src)}</strong> · ${term.frequency} 次 · ${term.paragraph_count} 段
      ${term.translated_paragraph_count ? ` · ${term.translated_paragraph_count} 段已译` : ""}
      <div class="text-[var(--muted-foreground)]">${html(term.context)}</div></li>`).join("");
}

async function runGlossaryTool(action) {
  if (state.glossaryToolsBusy) return;
  const epoch = state.epoch;
  state.glossaryToolsBusy = true;
  notice("正在处理词表…", "glossaryToolStatus");
  updateButtons();
  try { await action(epoch); }
  catch (error) { if (epoch === state.epoch) notice(error.message, "glossaryToolStatus"); }
  finally {
    if (epoch === state.epoch) {
      state.glossaryToolsBusy = false;
      updateButtons();
    }
  }
}

async function scanGlossary(addPending = false) {
  await runGlossaryTool(async epoch => {
    const result = await api(bookPath("/glossary/scan"), {
      method: "POST", body: {add_pending: addPending},
    });
    if (epoch !== state.epoch) return;
    renderTermCandidates(result.candidates);
    notice(result.candidates.length ? `发现 ${result.candidates.length} 个高频候选词${
      addPending ? `，新增 ${result.added_count} 条待审术语` : ""}。` : "没有达到频次门槛的未核准词。", "glossaryToolStatus");
    if (addPending) await loadGlossary();
  });
}

async function importGlossary(input) {
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  await runGlossaryTool(async epoch => {
    const body = new FormData();
    body.set("file", file);
    body.set("approve", $("approveImportedTerms").checked);
    const result = await api(bookPath("/glossary/import"), {method: "POST", body});
    if (epoch !== state.epoch) return;
    renderTermCandidates([]);
    notice(`已导入 ${result.imported_count} 条术语。`, "glossaryToolStatus");
    await Promise.all([loadGlossary(), updateEstimate()]);
  });
}

async function updateTerm(control) {
  const row = control.closest("[data-grow]");
  if (!row) return;
  const id = row.dataset.grow;
  const original = state.terms.find(term => term.id === id);
  const isApproval = control.classList.contains("g-approve");
  const body = isApproval ? {approved: control.checked} : {term_tgt: control.value.trim()};
  try {
    const epoch = state.epoch;
    const term = await api(bookPath(`/glossary/${encodeURIComponent(id)}`), {method: "PATCH", body});
    if (epoch !== state.epoch) return;
    state.terms = state.terms.map(item => item.id === id ? term : item);
    if (isApproval && term.approved) stamp(row);
    updateButtons();
  } catch (error) {
    if (isApproval) control.checked = original.approved;
    else control.value = original.term_tgt;
    throw error;
  }
}

function renderWorkerLanes() {
  const configured = Number($("concurrencyRange").value);
  const lanes = jobActive() && state.job?.lanes?.length ? state.job.lanes :
    Array.from({length: configured}, (_, i) => ({id: `W${i + 1}`, active: false}));
  const active = lanes.filter(lane => lane.active).length;
  const grid = $("workerLanesGrid");
  $("workerLanesLabel").textContent = `${active} / ${lanes.length} ACTIVE CHANNELS`;
  grid.style.gridTemplateColumns = `repeat(${Math.min(lanes.length, 8)}, minmax(0, 1fr))`;
  if (grid.children.length !== lanes.length) {
    grid.innerHTML = lanes.map(lane => `
      <div class="border border-[var(--border)] bg-[var(--background)] px-2 py-1 font-mono text-xs flex items-center justify-between">
        <span class="text-[var(--muted-foreground)]">${html(lane.id)}</span>
        <span class="w-1.5 h-1.5 rounded-full"></span>
      </div>`).join("");
  }
  lanes.forEach((lane, index) => {
    const marker = grid.children[index].lastElementChild;
    marker.classList.toggle("worker-active", lane.active);
    marker.classList.toggle("bg-[var(--primary)]", lane.active);
    marker.classList.toggle("bg-[var(--border)]", !lane.active);
  });
}

function renderTelemetry() {
  const job = state.job;
  const completed = job?.progress?.completed ?? 0;
  const total = job?.progress?.total ?? 0;
  const pct = total ? Math.min(100, Math.round(completed * 100 / total)) :
    (job?.tm_reused_paragraphs && job.state === "succeeded" ? 100 : 0);
  const labels = {queued: "排队", running: "运行", succeeded: "完成", failed: "熔断", cancelling: "正在停止", cancelled: "已停止"};
  const unit = job?.kind === "ocr" ? "页" : "次请求";
  const cost = Number(job?.cost_usd || 0);
  const cap = $("maxCostInput").value;
  $("runStatusBadge").textContent = job ? [
    labels[job.cancel_requested && jobActive() ? "cancelling" : job.state] || job.state, job.stage,
  ].filter(Boolean).join(" · ") : "就绪";
  $("cancelJobBtn").disabled = Boolean(job?.cancel_requested);
  $("runStatusBadge").classList.toggle("text-[var(--warning)]", Boolean(job?.error));
  $("headerDot").classList.toggle("worker-active", jobActive());
  $("progressBar").style.width = `${pct}%`;
  $("progressBar").parentElement.setAttribute("aria-valuenow", pct);
  $("progressPct").textContent = `${pct}%`;
  $("progressLabel").textContent = job ? `${completed} / ${total} ${unit}` : "—";
  if (job?.tm_reused_paragraphs) $("progressLabel").textContent += ` · 记忆复用 ${job.tm_reused_paragraphs} 段`;
  $("liveCacheHit").textContent = job?.cache_hit_rate == null ? "—" : `${(Number(job.cache_hit_rate) * 100).toFixed(1)}%`;
  $("liveCostUsd").textContent = job ? `$${cost.toFixed(5)}` : "—";
  $("headerBudget").textContent = `$${cost.toFixed(5)} / ${cap ? "$" + cap : "—"}`;
  const error = job?.error;
  $("jobError").textContent = error ? [error.status && `HTTP ${error.status}`, error.code, error.message].filter(Boolean).join(" · ") : "";
  $("jobError").classList.toggle("hidden", !error);
  const logs = (job?.logs || []).map(entry => typeof entry === "string" ? entry : entry.message);
  renderLogs(logs, job?.job_id);
  renderWorkerLanes();
  updateButtons();
}

function renderLogs(logs, id) {
  const box = $("runLogBox");
  if (box.dataset.job !== (id || "") || logs.length < box.children.length ||
      (logs.length && box.firstElementChild?.textContent !== logs[0])) {
    box.replaceChildren();
    box.dataset.job = id || "";
  }
  for (const message of logs.slice(box.children.length)) {
    const line = document.createElement("div");
    line.className = "log-entry-in";
    line.textContent = message;
    box.append(line);
  }
  box.scrollTop = box.scrollHeight;
}

function watchJob(job) {
  state.stream?.close();
  state.stream = null;
  state.job = job;
  renderTelemetry();
  if (!jobActive()) return;
  const epoch = state.epoch;
  const stream = new EventSource(`/api/jobs/${encodeURIComponent(job.job_id)}/events`);
  state.stream = stream;
  async function apply(snapshot) {
    if (epoch !== state.epoch || state.stream !== stream) return;
    state.job = snapshot;
    renderTelemetry();
    if (jobActive()) return;
    stream.close();
    state.stream = null;
    await reloadChapters();
    if (epoch !== state.epoch) return;
    await Promise.all([updateEstimate(), refreshStep()]);
  }
  stream.addEventListener("snapshot", event => {
    apply(JSON.parse(event.data)).catch(error => notice(error.message));
  });
  stream.onerror = async () => {
    if (epoch !== state.epoch || state.stream !== stream) return;
    try {
      await apply(await api(`/jobs/${encodeURIComponent(job.job_id)}`));
    } catch (error) {
      stream.close();
      if (epoch === state.epoch) notice(error.message);
    }
  };
}

async function startJob(kind) {
  if (!state.bookId || jobActive()) return;
  const estimate = state.estimate;
  const needsMain = !estimate || estimate.draft_batches + estimate.prep_requests > 0 ||
    estimate.polish_batches > 0 && !estimate.independent_polish;
  if ((kind === "prep" || (kind === "translate" && needsMain)) && missingTranslationKey()) {
    await openSettings("请填写当前服务商的 API 密钥并保存，再继续抽取术语或批翻。", "cfgApiKey");
    return;
  }
  if (kind === "translate" && estimate?.polish_batches && state.config.polish_requires_key &&
      state.config.polish_api_key_source === "unset") {
    await openSettings("请填写润色槽位的 API 密钥并保存。", "cfgPolishKey");
    return;
  }
  if (kind === "translate" && $("pauseForGlossary").checked) {
    if (!state.book.brief_prepared || state.terms.some(term => !term.approved)) {
      notice("请先抽取术语与风格，并核准术语表中的定译。");
      return;
    }
  }
  if (!$("maxCostInput").reportValidity()) return;
  const epoch = state.epoch;
  const concurrency = Number($("concurrencyRange").value);
  const cap = $("maxCostInput").value;
  const body = {concurrency};
  if (cap) body.max_cost_usd = cap;
  if (kind !== "ocr") {
    Object.assign(body, {chapters: checkedChapters(), translate_references: $("translateReferences").checked});
  } else if (state.ocrSuggestion?.bookId === state.bookId) {
    const {pages, dpi} = state.ocrSuggestion;
    Object.assign(body, {pages, dpi});
  }
  if (kind === "translate") Object.assign(body, {preset: state.preset, retry_failed: true,
    require_approved_glossary: $("pauseForGlossary").checked, polish_endnotes: $("polishEndnotes").checked,
    ...memoryOptions()});
  if (kind === "ocr") body.retry_failed = true;
  const job = await api(bookPath(`/${kind}`), {method: "POST", body});
  if (epoch !== state.epoch) return;
  notice(kind === "ocr" ? "OCR 已进入调度台，可在「翻译与术语」查看进度。" : "");
  watchJob(job);
}

function proofPath(id) {
  return bookPath(`/paragraphs/${encodeURIComponent(id)}`);
}

async function selectProofView(view) {
  if (state.proofView === view) return;
  state.proofView = view;
  all("[data-proof-view]").forEach(tab => {
    const active = tab.dataset.proofView === view;
    tab.setAttribute("aria-selected", active);
    tab.tabIndex = active ? 0 : -1;
    $(tab.getAttribute("aria-controls")).classList.toggle("hidden", !active);
  });
  if (state.bookId && !state.bookLoading) await (view === "consistency" ? loadConsistency() : loadAudit());
}

let consistencyRevision = 0;
function updateConsistencyControls() {
  const {report, loading, saving} = state.consistency;
  const enabled = Boolean(state.bookId) && !state.bookLoading && !loading && !saving;
  $("consistencyRefresh").disabled = !enabled;
  const summary = loading ? "正在检查译名一致性…" : !state.bookId ? "选择书目后检查译名" :
    report ? `已查 ${report.chapters_checked} 章、${report.terms_checked} 个术语，发现 ${report.findings.length} 项` : "待检查译名";
  if ($("consistencySummary").textContent !== summary) $("consistencySummary").textContent = summary;
  $("consistencyList").setAttribute("aria-busy", loading || saving);
  all(".consistency-fix").forEach(updateConsistencyForm);
}

function updateConsistencyForm(form) {
  const {report, loading, saving} = state.consistency;
  const locked = loading || saving || jobActive() || state.proofSaving;
  const target = form.elements.term_tgt;
  const term = target.value.trim();
  const valid = !locked && term;
  const finding = report.findings[Number(form.dataset.finding)];
  target.disabled = locked;
  form.querySelectorAll("[data-variant]").forEach(button => {
    button.disabled = locked;
    button.setAttribute("aria-pressed", button.dataset.variant === term);
  });
  form.querySelector('[value="requeue"]').disabled = !valid;
  form.querySelector('[value="replace"]').disabled = !valid || !finding.variants.some(variant =>
    variant.text && variant.text !== term);
}

function renderConsistency() {
  const {report} = state.consistency;
  $("consistencyList").innerHTML = (report?.findings || []).map((finding, index) => `
    <article class="consistency-item space-y-2.5 tabular-nums">
      <div class="consistency-heading">
        <h3>${html(finding.term_src)}</h3>
        <span class="asset-badge">${finding.kind === "approved_drift" ? "已锁漂移" : "跨章分裂"}</span>
        <span class="text-[var(--muted-foreground)]">${finding.affected_paragraph_ids.length} 段</span>
      </div>
      <form class="consistency-fix" data-finding="${index}">
        <ul class="consistency-variants">
          ${finding.variants.map(variant => `
            <li class="consistency-variant">
              ${variant.text ? `<button type="button" class="utility-button" data-variant="${html(variant.text)}" aria-label="选为定译：${html(variant.text)}">${html(variant.text)}</button>` : "未提取到绑定译名"}
              <span class="text-[var(--muted-foreground)]">${html(variant.count)} 段</span>
              ${variant.chapter_seqs.map(seq => `<span class="asset-badge">第 ${html(seq)} 章</span>`).join("")}
            </li>`).join("")}
        </ul>
        <input name="term_tgt" class="field" aria-label="${html(finding.term_src)} 的全书定译" value="${html(finding.canonical_tgt)}" placeholder="输入或选择全书定译" required />
        <button type="submit" value="replace" class="utility-button primary-action">锁定并精准替换</button>
        <button type="submit" value="requeue" class="utility-button">锁定并重排待译</button>
      </form>
    </article>`).join("") || (report ? '<p class="loading-status">未发现已锁漂移或跨章分裂。</p>' : "");
  updateConsistencyControls();
}

async function loadConsistency() {
  const epoch = state.epoch;
  const revision = ++consistencyRevision;
  const current = () => epoch === state.epoch && revision === consistencyRevision;
  state.consistency.loading = true;
  updateConsistencyControls();
  try {
    const report = await api(bookPath("/consistency"));
    if (current()) {
      state.consistency.report = report;
      renderConsistency();
    }
  } catch (error) {
    if (current()) throw error;
  } finally {
    if (current()) {
      state.consistency.loading = false;
      updateConsistencyControls();
    }
  }
}

async function saveConsistency(event) {
  event.preventDefault();
  const form = event.target;
  const mode = event.submitter?.value;
  if ((mode !== "replace" && mode !== "requeue") || event.submitter.disabled) return;
  const finding = state.consistency.report.findings[Number(form.dataset.finding)];
  const term_tgt = form.elements.term_tgt.value.trim();
  const variants = finding.variants.filter(variant => variant.text && variant.text !== term_tgt);
  const paragraph_ids = mode === "replace" ? [...new Set(variants.flatMap(variant => variant.paragraph_ids))] :
    finding.affected_paragraph_ids;
  if (paragraph_ids.includes(state.proof?.id) && proofIsDirty()) {
    notice("请先保存或收起当前段落的修订。", "consistencyStatus");
    return;
  }
  const body = {term_src: finding.term_src, term_tgt, mode, paragraph_ids};
  if (mode === "replace") body.replace_variants = variants.map(variant => variant.text);
  const epoch = state.epoch;
  state.consistency.saving = true;
  updateButtons();
  notice("正在回修…", "consistencyStatus");
  try {
    const result = await api(bookPath("/consistency/unify"), {method: "POST", body});
    if (epoch !== state.epoch) return;
    const action = mode === "replace" ? "已替换" : "已重排待译";
    notice(`已锁定「${result.term_tgt}」，${action} ${result.updated_paragraphs} 段。`, "consistencyStatus");
    result.paragraph_ids.forEach(id => state.selected.delete(id));
    const activeProof = result.paragraph_ids.includes(state.proof?.id) ? openProof(state.proof.id, state.proofOrigin) : null;
    await Promise.all([loadConsistency(), loadGlossary(), loadAudit(), loadProofChoices(),
      reloadChapters().then(updateEstimate), activeProof]);
  } catch (error) {
    if (epoch === state.epoch) throw error;
  } finally {
    if (epoch === state.epoch) {
      state.consistency.saving = false;
      updateButtons();
    }
  }
}

let auditRevision = 0;
function setAuditBusy(busy) {
  state.auditLoading = busy;
  $("auditCardsList").setAttribute("aria-busy", busy);
  $("auditLoading").classList.toggle("hidden", !busy);
}

async function loadAudit(resolvedParagraph) {
  const epoch = state.epoch;
  const revision = ++auditRevision;
  const current = () => epoch === state.epoch && revision === auditRevision;
  setAuditBusy(true);
  try {
    const {issues} = await api(bookPath("/audit"));
    if (!current()) return;
    if (resolvedParagraph) {
      const remaining = new Set(issues.filter(issue => issue.paragraph_id === resolvedParagraph).map(issue => issue.code));
      await collapseAudits(row => row.acard === resolvedParagraph && !remaining.has(row.rule));
      if (!current()) return;
      if (!remaining.size) state.selected.delete(resolvedParagraph);
    }
    state.issues = issues;
    if (state.auditFilter !== "all" && !issues.some(issue => issue.code === state.auditFilter)) {
      state.auditFilter = "all";
    }
  } catch (error) {
    if (current()) throw error;
    return;
  } finally {
    if (current()) setAuditBusy(false);
  }
  renderAudits();
}

function renderAudits() {
  const counts = new Map([["all", state.issues.length]]);
  for (const issue of state.issues) counts.set(issue.code, (counts.get(issue.code) || 0) + 1);
  $("auditFilterBar").innerHTML = [...counts].map(([code, count]) => {
    const active = state.auditFilter === code;
    const label = code === "all" ? "ALL" : (ruleNames[code] || code);
    return `<button class="audit-chip px-2.5 py-1 border cursor-pointer transition-colors ${active ? "border-[var(--foreground)] bg-[var(--foreground)] text-[var(--background)] font-semibold" : "border-[var(--border)] text-[var(--muted-foreground)]"}" data-filter="${html(code)}" title="${html(code)}" aria-pressed="${active}">${html(label)} (${count})</button>`;
  }).join("");

  state.auditItems = state.auditFilter === "all" ? state.issues :
    state.issues.filter(issue => issue.code === state.auditFilter);
  state.auditRendered = 0;
  $("auditCardsList").innerHTML = state.auditItems.length ? "" : `<div class="panel-enter text-center py-12 font-mono text-xs text-[var(--muted-foreground)]">${state.bookId
    ? state.bookLoading || state.auditLoading ? "" : "当前没有审计问题" : "选择书目后检查校样"
  }</div>`;
  $("auditCardsList").parentElement.scrollTop = 0;
  appendAuditPage();
  updateButtons();
}

function appendAuditPage() {
  const start = state.auditRendered;
  const page = state.auditItems.slice(start, start + AUDIT_PAGE_SIZE);
  $("auditCardsList").insertAdjacentHTML("beforeend", page.map(a => `
    <div data-acard="${html(a.paragraph_id)}" data-rule="${html(a.code)}" class="audit-item p-4 space-y-2.5 text-xs">
      <div class="flex items-center justify-between gap-2">
        <label class="flex flex-wrap items-center gap-2 font-mono font-medium cursor-pointer">
          <input type="checkbox" data-aid="${html(a.paragraph_id)}" class="audit-check accent-[var(--primary)] cursor-pointer" ${state.selected.has(a.paragraph_id) ? "checked" : ""} ${a.paragraph_id ? "" : "disabled"} />
          <span>${html(a.code)}</span>
          <span class="asset-badge">${html(a.severity)} ${html(roleNames[a.role] || a.role || "")}</span>
        </label>
        <button type="button" data-proof="${html(a.paragraph_id)}" class="utility-button" ${a.paragraph_id ? "" : "disabled"}>打开校样</button>
      </div>
      <p class="text-[var(--muted-foreground)]">${html(typeof a.detail === "string" ? a.detail : "")}</p>
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-4 pt-1 proof-serif audit-excerpts">
        <div class="text-[var(--muted-foreground)] leading-relaxed border-l border-[var(--border)] pl-3">${html(a.src_excerpt)}</div>
        <div class="leading-relaxed border-l border-[var(--primary)] pl-3">${highlightLeak(a)}</div>
      </div>
    </div>`).join(""));
  state.auditRendered += page.length;
  const remaining = state.auditItems.length - state.auditRendered;
  $("auditPager").classList.toggle("hidden", remaining === 0);
  $("auditMoreBtn").textContent = `加载更多（剩余 ${remaining} 条）`;
  if (page.length && document.activeElement === $("auditMoreBtn")) {
    $("auditCardsList").children[start]?.querySelector("button:not(:disabled), input:not(:disabled)")?.focus();
  }
}

function highlightLeak(issue) {
  const text = issue.tgt_excerpt || "";
  if (issue.code !== "untranslated_or_english_leak") return html(text);
  return text.split(/([A-Za-z][A-Za-z'-]{3,}(?:\s+[A-Za-z][A-Za-z'-]{3,})*)/).map((part, i) =>
    i % 2 ? `<span class="leak-highlight">${html(part)}</span>` : html(part)).join("");
}

async function collapseAudits(predicate) {
  const rows = all(".audit-item").filter(row => predicate(row.dataset));
  rows.forEach(row => row.classList.add("resolving"));
  if (rows.length && !reducedMotion()) await new Promise(resolve => setTimeout(resolve, 270));
}

async function requeue(byRule) {
  const rule = state.auditFilter;
  const payload = byRule ? {codes: [rule]} : {paragraph_ids: [...state.selected]};
  if (byRule ? rule === "all" : !payload.paragraph_ids.length) return;
  const epoch = state.epoch;
  const result = await api(bookPath("/requeue"), {method: "POST", body: payload});
  if (epoch !== state.epoch) return;
  const ids = new Set(result.paragraph_ids);
  await collapseAudits(row => ids.has(row.acard));
  if (epoch !== state.epoch) return;
  ids.forEach(id => state.selected.delete(id));
  notice(`已将 ${result.requeued ?? ids.size} 段送回待译队列。`);
  await Promise.all([loadAudit(), reloadChapters().then(updateEstimate)]);
}

let proofChoicesRevision = 0;
let proofSearchTimer = 0;
function setProofChoices(label, paragraphs = [], query = "") {
  state.proofChoices = paragraphs.map(p => p.id);
  const options = paragraphs.map(p => {
    const targetMatches = query && p.target_excerpt?.toLowerCase().includes(query);
    const excerpt = targetMatches ? p.target_excerpt : p.source_excerpt || p.target_excerpt || "无图注";
    return new Option(`第 ${p.chapter_seq} 章 · ${roleNames[p.role] || p.role} · ${excerpt}`, p.id);
  });
  const select = $("proofParagraph");
  const fragment = document.createDocumentFragment();
  for (const option of options) fragment.append(option);
  select.replaceChildren(new Option(label, ""), fragment);
  $("proofParagraph").disabled = !paragraphs.length;
  syncProofChoice();
}

function syncProofChoice() {
  const id = state.proof?.id;
  $("proofParagraph").value = state.proofChoices.includes(id) ? id : "";
}

async function loadProofChoices() {
  clearTimeout(proofSearchTimer);
  const epoch = state.epoch;
  const revision = ++proofChoicesRevision;
  const current = () => epoch === state.epoch && revision === proofChoicesRevision;
  const q = $("proofSearch").value.trim();
  const chapter = $("proofChapter").value;
  const role = $("proofRole").value;
  const status = $("proofStatus").value;
  const params = new URLSearchParams(Object.entries({q, chapter, role, status}).filter(([, value]) => value));
  if (!state.bookId || state.bookLoading || !params.size) {
    setProofChoices("输入关键词或选择筛选条件");
    return;
  }
  setProofChoices("正在检索…");
  try {
    const {paragraphs} = await api(bookPath(`/paragraphs?${params}`));
    if (!current()) return;
    setProofChoices(paragraphs.length ? `选择段落（${paragraphs.length}）` : "无匹配段落", paragraphs, q.toLowerCase());
  } catch (error) {
    if (current()) {
      setProofChoices("检索失败");
      throw error;
    }
  }
}

function scheduleProofSearch() {
  clearTimeout(proofSearchTimer);
  proofChoicesRevision++;
  setProofChoices("正在检索…");
  proofSearchTimer = setTimeout(() => loadProofChoices().catch(error => notice(error.message)), 220);
}

function proofQueue(origin) {
  return origin === "paragraphs" ? state.proofChoices :
    [...new Set(state.auditItems.map(issue => issue.paragraph_id).filter(Boolean))];
}

function proofIsDirty() {
  return all("#proofForm textarea").some(input => input.value !== input.defaultValue);
}

async function openProof(id, origin = "rules", focus = false) {
  const epoch = state.epoch;
  const revision = ++proofRevision;
  const oldChapter = specimenChapter()?.seq_index;
  const paragraph = await api(proofPath(id));
  if (epoch !== state.epoch || revision !== proofRevision) return;
  state.proof = paragraph;
  state.proofOrigin = origin;
  syncProofChoice();
  renderProof();
  $("proofEditor").scrollTop = 0;
  if (focus) $("proofTranslation").focus();
  renderPreview();
  if (state.specimen.mode === "pdf" && specimenChapter()?.seq_index !== oldChapter) refreshBookPreview(true);
}

let proofRevision = 0;
function closeProof() {
  proofRevision++;
  $("proofEditor").classList.add("hidden");
  $("proofParagraph").value = "";
  state.proof = null;
  renderPreview();
}

function proofTable(grid, editable = false) {
  if (!Array.isArray(grid?.headers) || !Array.isArray(grid?.rows)) return "";
  const cell = (tag, value, row, col) => `<${tag}>${editable ?
    `<textarea class="field table-cell" rows="2" aria-label="第 ${row + 1} 行第 ${col + 1} 列" data-cell="${row}:${col}">${html(value)}</textarea>` :
    html(value)}</${tag}>`;
  const head = grid.headers.length ? `<thead><tr>${grid.headers.map((value, col) => cell("th", value, 0, col)).join("")}</tr></thead>` : "";
  const body = grid.rows.map((row, i) => `<tr>${row.map((value, col) => cell("td", value, i + 1, col)).join("")}</tr>`).join("");
  return `<div class="table-scroll"><table class="proof-table">${head}<tbody>${body}</tbody></table></div>`;
}

function renderProof() {
  const p = state.proof;
  const host = $("proofEditor");
  const role = roleNames[p.role] || p.role;
  const source = p.metadata;
  const translated = source?.translated;
  const canEdit = p.editable !== false;
  const grid = p.role === "table" && Array.isArray(source?.rows) && Array.isArray(source?.headers);
  const target = grid ? (translated || {headers: source.headers.map(() => ""), rows: source.rows.map(row => row.map(() => "")), caption: ""}) : null;
  const targetText = p.translation || p.text_final || "";
  const image = p.role === "figure" && /^[0-9a-f]{64}$/.test(p.asset_sha256 || "") ?
    `<img class="proof-image" src="/api${bookPath(`/assets/${p.asset_sha256}`)}" alt="${html(p.source_text || "原图")}" loading="lazy" />` : "";
  host.innerHTML = `
    <form id="proofForm" class="space-y-2.5">
      <div class="flex items-center justify-between gap-2 text-xs">
        <span class="asset-badge">${html(role)} · ${html(p.status)}</span>
        <button class="utility-button" type="button" id="closeProofBtn">收起校样</button>
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-4 pt-1 proof-serif">
        <section aria-label="原文" class="proof-column">
          <span class="config-label">原文</span>
          ${image}
          ${grid ? `<p class="proof-text">${html(source.caption)}</p>${proofTable(source)}` :
            `<p class="proof-text proof-${html(p.role)}">${html(p.source_text)}</p>`}
        </section>
        <section aria-label="译文" class="proof-column proof-target">
          <label for="proofTranslation" class="config-label">${p.role === "figure" ? "译文图注" : grid ? "表格译文 / 表题" : "译文"}</label>
          ${grid ? `<textarea id="proofTranslation" class="field" rows="2">${html(target.caption)}</textarea>${proofTable(target, true)}` :
            `<textarea id="proofTranslation" class="field proof-text" rows="5" ${canEdit ? "required" : "readonly"}>${html(targetText)}</textarea>`}
        </section>
      </div>
      <div class="proof-save">
        <button id="proofSave" type="submit" class="utility-button">保存修订</button>
        ${canEdit ? '<span class="proof-shortcut" title="Alt+↓ 下一条，Alt+↑ 上一条">Ctrl+Enter 保存并下一条</span>' : ""}
        <button id="proofSaveNext" type="submit" hidden>保存并下一条</button>
      </div>
    </form>`;
  host.classList.remove("hidden");
  updateButtons();
  $("closeProofBtn").addEventListener("click", () => {
    const oldChapter = specimenChapter()?.seq_index;
    closeProof();
    if (state.specimen.mode === "pdf" && specimenChapter()?.seq_index !== oldChapter) refreshBookPreview(true);
  });
  handle("proofForm", "submit", async event => {
    event.preventDefault();
    if ($("proofSave").disabled) return;
    const epoch = state.epoch;
    const revision = proofRevision;
    const origin = state.proofOrigin;
    const advance = event.submitter?.id === "proofSaveNext";
    const queue = proofQueue(origin);
    const following = advance ? queue.slice(queue.indexOf(p.id) + 1) : [];
    let body = {translation: $("proofTranslation").value};
    if (grid) {
      const headers = target.headers.map((_, col) => document.querySelector(`[data-cell="0:${col}"]`).value);
      const rows = target.rows.map((row, i) => row.map((_, col) => document.querySelector(`[data-cell="${i + 1}:${col}"]`).value));
      body = {table: {headers, rows, caption: body.translation}};
    }
    state.proofSaving = true;
    updateButtons();
    try {
      const updated = await api(proofPath(p.id), {method: "PATCH", body});
      if (epoch !== state.epoch) return;
      if (revision === proofRevision) {
        state.proof = updated;
        renderProof();
        renderPreview();
      }
      notice("修订已写入书库。");
      await Promise.all([loadAudit(p.id), reloadChapters(), loadProofChoices(),
        state.proofView === "consistency" ? loadConsistency() : null]);
      if (!advance || epoch !== state.epoch || revision !== proofRevision) return;
      const remaining = new Set(proofQueue(origin));
      const next = following.find(id => remaining.has(id));
      if (next) await openProof(next, origin, true);
      else {
        $("proofTranslation").focus();
        notice("修订已保存，当前列表没有下一条待校样段落。");
      }
    } catch (error) {
      if (epoch === state.epoch) throw error;
    } finally {
      if (epoch === state.epoch) {
        state.proofSaving = false;
        updateButtons();
      }
    }
  });
  handle("proofForm", "keydown", async event => {
    if (event.isComposing || !event.target.matches("textarea")) return;
    if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key === "Enter") {
      event.preventDefault();
      if (!event.repeat && !$("proofSave").disabled) $("proofForm").requestSubmit($("proofSaveNext"));
      return;
    }
    if (!event.altKey || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    if (event.repeat || state.proofSaving || state.consistency.saving) return;
    const origin = state.proofOrigin;
    const queue = proofQueue(origin);
    const offset = event.key === "ArrowDown" ? 1 : -1;
    const id = queue[queue.indexOf(p.id) + offset];
    if (id && (!proofIsDirty() || window.confirm("当前修订尚未保存，仍要切换段落？"))) {
      await openProof(id, origin, true);
    }
  });
}

const renderMode = () => state.fmt === "pdf-bi" ? "bilingual"
  : state.fmt === "pdf-mono" ? "monolingual" : $("optRenderMode").value;
const layoutTheme = () => $("optTheme").value;
const coverLayout = () => ({
  cover_style: $("optCoverStyle").value, subtitle: $("optSubtitle").value,
  translator: $("optTranslator").value, series_name: $("optSeriesName").value,
  cover_image: $("optCoverImage").value.trim() || null,
});
const typstLayout = () => ({
  toc: $("optToc").checked, latin_font: $("optLatinFont").value, recto: $("optRecto").checked,
});

function specimenChapter() {
  const selected = $("proofChapter").value;
  return state.chapters.find(ch => ch.id === state.proof?.chapter_id) ||
    state.chapters.find(ch => String(ch.seq_index) === selected);
}

function renderPreview() {
  const theme = layoutTheme();
  const bilingual = renderMode() === "bilingual";
  const chapter = specimenChapter();
  $("bilingualThemeHint").hidden = theme !== "bilingual-spread" || bilingual;
  $("mockPreview").dataset.layoutTheme = theme;
  $("previewPaper").textContent = theme === "academic-a5" ? "A5" : "B5";
  $("previewRunningHeader").textContent = state.book?.title || "—";
  $("previewTitle").textContent = chapter ? chapterTitle(chapter) : "";
  const target = (state.proof?.translation || state.proof?.text_final || "").trim();
  const source = state.proof?.source_text?.trim() || "";
  const paired = theme === "bilingual-spread" && bilingual && Boolean(target && source) &&
    ["body", "inset", "blockquote"].includes(state.proof?.role);
  const excerpt = text => text.length > 460 ? `${text.slice(0, 460).trimEnd()}…` : text;
  $("previewTextPair").dataset.paired = paired;
  $("previewSourceText").hidden = !paired;
  $("previewSourceText").textContent = paired ? excerpt(source) : "";
  $("previewSourceText").lang = state.book?.source_language || "";
  $("previewText").lang = (target ? state.book?.target_language : state.book?.source_language) || "";
  $("previewSourceBadge").classList.toggle("hidden", Boolean(target) || !source);
  $("previewText").textContent = excerpt(target || source || "选择段落时显示文字样张。");
  renderPreviewControls();
}

const canPreview = () => Boolean(state.bookId) && !state.bookLoading &&
  state.chapters.some(ch => !ch.skipped && ch.paragraph_count > 0);

function clearBookPreview() {
  const sample = state.specimen;
  clearTimeout(sample.timer);
  sample.revision++;
  Object.assign(sample, {pending: false, warning: "", pages: [], total: 0, index: 0});
  $("pdfPreviewPage").replaceChildren();
  $("previewDiagnosticsList").replaceChildren();
  $("previewDiagnostics").open = false;
}

function renderPreviewControls() {
  const sample = state.specimen;
  const available = canPreview();
  all("[data-preview-mode]").forEach(button => {
    button.setAttribute("aria-pressed", button.dataset.previewMode === sample.mode);
    button.disabled = button.dataset.previewMode === "pdf" && !available;
  });
  $("refreshPreviewBtn").disabled = !available || sample.pending;
  const message = sample.warning || (sample.pending ? "正在载入 PDF 样张…" : "");
  const notice = $("previewNotice");
  notice.textContent = message;
  notice.hidden = !message;
  notice.dataset.warning = Boolean(sample.warning);
  const raster = $("pdfPreviewPage");
  const showRaster = sample.mode === "pdf" && Boolean(raster.firstChild);
  $("mockPreview").hidden = showRaster;
  raster.hidden = !showRaster;
  $("previewViewport").setAttribute("aria-busy", sample.pending);
  $("previewPager").hidden = !showRaster;
  $("previewPrevBtn").disabled = sample.pending || sample.index === 0;
  $("previewNextBtn").disabled = sample.pending || sample.index >= sample.pages.length - 1;
  const limit = sample.pages.length < sample.total ? `（预览前 ${sample.pages.length} 页）` : "";
  $("previewPageNumber").textContent = showRaster ? `第 ${sample.pages[sample.index].page} / ${sample.total} 页${limit}` : "";
  $("previewDiagnostics").hidden = !showRaster || !$("previewDiagnosticsList").firstChild;
}

function showMockPreview(warning = "") {
  clearBookPreview();
  state.specimen.mode = "mock";
  state.specimen.warning = warning;
  renderPreviewControls();
}

function showPreviewPage(index) {
  const sample = state.specimen;
  const page = sample.pages[index];
  if (!page) return;
  const revision = sample.revision;
  const image = new Image(page.width, page.height);
  image.alt = `PDF 样张第 ${page.page} 页`;
  sample.pending = true;
  renderPreviewControls();
  image.onload = () => {
    if (sample.revision !== revision) return;
    $("pdfPreviewPage").replaceChildren(image);
    sample.index = index;
    sample.pending = false;
    renderPreviewControls();
  };
  image.onerror = () => {
    if (sample.revision === revision) showMockPreview("样张图片无法载入，可刷新样张后重试。");
  };
  image.src = page.url;
}

function refreshBookPreview(defer = false) {
  clearBookPreview();
  const sample = state.specimen;
  sample.mode = "pdf";
  sample.pending = state.step === 3 && canPreview();
  renderPreviewControls();
  if (!sample.pending) return;
  const revision = sample.revision;
  const chapter = specimenChapter();
  const colophon = $("optColophon").checked;
  const body = {
    theme: layoutTheme(), mode: renderMode(), ...typstLayout(), ...coverLayout(),
    colophon, allow_partial: true, max_pages: colophon ? 5 : 3,
  };
  if (chapter && !chapter.skipped) body.chapters = [chapter.seq_index];
  const path = bookPath("/preview");
  sample.timer = setTimeout(async () => {
    try {
      const result = await api(path, {method: "POST", body});
      if (sample.revision !== revision) return;
      if (result.status === "unavailable") {
        showMockPreview(result.message);
        return;
      }
      if (result.status !== "ok" || !result.pages.length) throw new Error("此章节没有可显示的页。");
      sample.pages = result.pages;
      sample.total = result.total_pages;
      $("previewDiagnosticsList").replaceChildren(...(result.diagnostics ?? []).map(message => {
        const item = document.createElement("li");
        item.textContent = message;
        return item;
      }));
      showPreviewPage(0);
    } catch (error) {
      if (sample.revision === revision) showMockPreview(`无法生成 PDF 样张。${error.message}`);
    }
  }, defer ? 160 : 0);
}

function renderFormats() {
  all(".fmt-btn").forEach(btn => {
    const active = btn.dataset.fmt === state.fmt;
    btn.setAttribute("aria-pressed", active);
    btn.className = `fmt-btn py-2 px-2 text-center cursor-pointer font-medium transition-colors ${active ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "hover:bg-[var(--card)] text-[var(--muted-foreground)]"}`;
  });
  const pdf = state.fmt.startsWith("pdf");
  const typst = pdf || state.fmt === "typst";
  $("renderModeOption").hidden = pdf;
  $("coverOptions").hidden = state.fmt === "markdown";
  $("typstOptions").classList.toggle("hidden", !typst);
  $("colophonOptions").classList.toggle("hidden", !typst && state.fmt !== "epub");
  $("typstStatus").classList.toggle("hidden", !pdf);
  $("fontEnvironment").classList.toggle("hidden", !pdf);
  $("exportBookBtn").textContent = pdf ? "编译并下载成书" : "导出并下载成书";
  updateExportControls();
  renderPreview();
}

function updateExportControls() {
  const typstMissing = state.fmt.startsWith("pdf") && state.config?.typst_available === false;
  const scope = state.chapters.filter(ch => !ch.skipped && ch.paragraph_count > 0);
  const noTranslation = scope.length > 0 && !scope.some(ch => ch.translated_count > 0);
  const guide = state.bookId && !state.bookLoading ? (
    !scope.length ? "当前范围没有可导出的段落。请先完成识别或勾选章节。"
      : noTranslation && !$("optPartial").checked ? "当前范围还没有译文。请先翻译，或勾选「允许部分导出」以保留原文。"
        : ""
  ) : "";
  $("typstGuide").classList.toggle("hidden", !typstMissing);
  $("exportGuide").classList.toggle("hidden", !guide);
  $("exportGuide").textContent = guide;
  $("exportBookBtn").disabled = !scope.length || Boolean(guide) || typstMissing ||
    jobActive() || state.bookLoading || state.exportRunning;
}

async function exportBook() {
  const button = $("exportBookBtn");
  if (button.disabled) return;
  const toast = $("exportToast");
  const sweep = $("pressSweepOverlay");
  const epoch = state.epoch;
  const body = {
    format: state.fmt.startsWith("pdf") ? "pdf" : state.fmt,
    mode: renderMode(), theme: layoutTheme(),
    allow_partial: $("optPartial").checked,
  };
  if (body.format === "pdf" || body.format === "typst") {
    Object.assign(body, typstLayout());
  }
  if (body.format !== "markdown") Object.assign(body, coverLayout(), {colophon: $("optColophon").checked});
  if ($("optSelected").checked) body.chapters = checkedChapters();
  state.exportRunning = true;
  updateExportControls();
  toast.textContent = body.format === "pdf" ? "正在编译…" : "正在导出…";
  toast.classList.remove("hidden");
  try {
    const result = await api(bookPath("/render"), {method: "POST", body});
    if (epoch !== state.epoch) return;
    sweep.classList.remove("hidden", "press-sweep-bar");
    void sweep.offsetWidth;
    sweep.classList.add("press-sweep-bar");
    sweep.addEventListener("animationend", () => sweep.classList.add("hidden"), {once: true});
    const link = document.createElement("a");
    link.href = `/api/exports/${encodeURIComponent(result.export_id)}`;
    link.download = result.filename;
    link.textContent = `下载 ${result.filename}`;
    toast.replaceChildren(link);
    link.click();
  } catch (error) {
    if (epoch === state.epoch) {
      toast.classList.add("hidden");
      throw error;
    }
  } finally {
    state.exportRunning = false;
    updateExportControls();
  }
}

function savePreference(field, value) {
  preferenceWrites = preferenceWrites.catch(() => {}).then(async () => {
    state.config = await api("/config", {method: "PATCH", body: {[field]: value}});
  });
  return preferenceWrites;
}

function showConfig(config) {
  state.config = config;
  $("importSourceLang").value = config.source_language || "";
  $("importTargetLang").value = config.target_language;
  renderConnection();
  $("concurrencyRange").value = config.concurrency;
  $("concurrencyReadout").textContent = config.concurrency;
  $("optToc").checked = config.toc;
  $("optPartial").checked = config.allow_partial;
  $("optTheme").value = config.theme || "academic-a5";
  if (![...$("optLatinFont").options].some(option => option.value === config.latin_font)) {
    $("optLatinFont").add(new Option(config.latin_font, config.latin_font));
  }
  $("optLatinFont").value = config.latin_font;
  $("typstStatus").textContent = config.typst_available ? "Typst 已就绪" : "未探测到 Typst";
  $("fontStatus").textContent = `${config.font_paths.length} 个字体目录`;
  renderWorkerLanes();
  updateExportControls();
  renderPreview();
}

function renderConnection() {
  const config = state.config;
  const warning = missingTranslationKey();
  const name = providerNames[config.provider] || config.provider;
  $("headerConnection").dataset.status = warning ? "warning" : "ready";
  $("headerProvider").textContent = warning ? "未配置密钥 · 点击设置"
    : !config.translation_requires_key ? `${name} · 本地就绪` : name;
  $("headerConnection").setAttribute("aria-label", `${$("headerProvider").textContent}。打开接口设置`);
}

function chooseProvider(provider) {
  state.provider = provider;
  const config = state.config;
  const values = provider === config.provider ? config : config.providers[provider];
  $("cfgBaseUrl").value = values.base_url;
  $("cfgFastModel").value = values.fast_model;
  $("cfgSmartModel").value = values.smart_model;
  $("cfgBaseUrl").placeholder = provider === "ollama" ? "http://localhost:11434/v1" : "";
  $("cfgFastModel").placeholder = provider === "ollama" ? "qwen2.5:14b" : "";
  $("cfgSmartModel").placeholder = provider === "ollama" ? "qwen2.5:14b" : "";
  $("cfgApiKey").value = "";
  $("cfgApiKey").disabled = provider === "ollama";
  $("forgetKey").disabled = provider === "ollama";
  $("cfgApiKey").placeholder = config.api_key_sources[provider];
  $("forgetKey").checked = false;
  $("providerHint").textContent = `${keyHelp[provider]} · 密钥来源 ${config.api_key_sources[provider]}`;
  all(".prov-btn").forEach(btn => {
    const active = btn.dataset.prov === provider;
    btn.setAttribute("aria-pressed", active);
    btn.className = `prov-btn py-1.5 cursor-pointer transition-colors ${active ? "bg-[var(--primary)] text-[var(--primary-foreground)] font-semibold" : "text-[var(--muted-foreground)] hover:bg-[var(--card)]"}`;
  });
}

function chooseOCR(style) {
  const config = state.config;
  const values = style === config.ocr_api_style ? config : config.ocr_profiles[style];
  $("cfgOcrStyle").value = style;
  $("cfgOcrUrl").value = values.ocr_base_url;
  $("cfgOcrModel").value = values.ocr_model;
  $("cfgOcrKey").value = "";
  $("cfgOcrKey").placeholder = config.ocr_api_key_sources[style];
  $("ocrKeyLabel").textContent = `OCR API KEY · ${config.ocr_api_key_sources[style]}`;
  $("forgetOcrKey").checked = false;
}

function doctorRows(report) {
  const states = {ok: "正常", missing: "缺失", unavailable: "未能检测", error: "检查失败",
    attention: "需要检查", unexpected_schema: "库结构不匹配", unsupported: "版本过低"};
  const {python, packages, typst, fonts, memory, workspace} = report;
  const rows = [["Python", `${python.version} · ${states[python.status]}`]];
  for (const [kind, items] of Object.entries(packages)) {
    const missing = Object.keys(items).filter(name => items[name].status !== "ok");
    rows.push([kind === "core" ? "核心依赖" : "工作台依赖", missing.length
      ? `请检查 ${missing.join("、")}` : `${Object.keys(items).length} 项就绪`]);
  }
  const missingFonts = Object.entries(fonts.families).filter(([, names]) => !names.length);
  rows.push(["Typst", typst.version || states[typst.status]],
    ["中文字体", missingFonts.length ? `缺少 ${missingFonts.map(([name]) => name).join("、")}` : states[fonts.status]],
    ["API 环境变量", Object.entries(report.api_keys).map(([name, status]) =>
      `${name.replace(/_API_KEY$/, "")} ${status}`).join(" · ")],
    ["共享记忆库", memory.status === "missing" ? "尚未创建" : states[memory.status]],
    ["工作区", `${workspace.database_count} 个库 · ${workspace.book_count} 本书 · ${states[workspace.status]}`]);
  for (const item of workspace.databases.filter(db => db.status !== "ok")) {
    rows.push([item.path, states[item.status]]);
  }
  return rows;
}

async function refreshDoctor() {
  const button = $("refreshDoctorBtn"), status = $("doctorStatus");
  if (button.disabled) return;
  button.disabled = true;
  status.textContent = "正在检查本机环境…";
  try {
    const rows = doctorRows(await api("/doctor"));
    const list = document.createElement("dl");
    for (const [name, detail] of rows) {
      const term = document.createElement("dt"), value = document.createElement("dd");
      term.textContent = name;
      value.textContent = detail;
      list.append(term, value);
    }
    status.replaceChildren(list);
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

let settingsTrigger;
function closeSettings() {
  $("settingsModal").classList.add("hidden");
  $("cfgApiKey").value = "";
  $("cfgOcrKey").value = "";
  $("cfgPolishKey").value = "";
  document.querySelector("header").inert = false;
  document.querySelector("main").inert = false;
  settingsTrigger?.focus();
}

async function openSettings(message = "", focus = "closeSettingsBtn") {
  settingsTrigger = document.activeElement;
  await preferenceWrites.catch(() => {});
  const config = await api("/config");
  state.config = config;
  renderConnection();
  chooseProvider(config.provider);
  chooseOCR(config.ocr_api_style);
  $("cfgPolishProvider").value = config.polish_provider || "";
  $("cfgPolishUrl").value = config.polish_base_url;
  $("cfgPolishModel").value = config.polish_model;
  $("cfgPolishReasoning").value = config.polish_reasoning;
  $("cfgPolishKey").value = "";
  $("cfgPolishKey").placeholder = config.polish_api_key_source;
  $("forgetPolishKey").checked = false;
  $("cfgOcrPurpose").value = config.ocr_purpose;
  $("cfgTimeout").value = config.timeout;
  $("cfgTypst").value = config.typst_path;
  $("cfgFonts").value = config.font_paths.join("\n");
  $("keySourceList").textContent = Object.entries(config.key_sources).map(([name, source]) => `${name} ${source}`).join(" · ");
  notice(message, "settingsStatus");
  document.querySelector("header").inert = true;
  document.querySelector("main").inert = true;
  const dialog = $("settingsDialog");
  $("settingsModal").classList.remove("hidden");
  dialog.classList.remove("modal-enter");
  void dialog.offsetWidth;
  dialog.classList.add("modal-enter");
  $(focus).focus();
  refreshDoctor();
}

async function saveSettings() {
  if (!$("cfgTimeout").reportValidity() || !$("cfgTimeout").value) return;
  const body = {
    provider: state.provider, base_url: $("cfgBaseUrl").value.trim(),
    fast_model: $("cfgFastModel").value.trim(), smart_model: $("cfgSmartModel").value.trim(),
    ocr_api_style: $("cfgOcrStyle").value, ocr_base_url: $("cfgOcrUrl").value.trim(),
    ocr_model: $("cfgOcrModel").value.trim(), ocr_purpose: $("cfgOcrPurpose").value.trim(),
    timeout: Number($("cfgTimeout").value), typst_path: $("cfgTypst").value.trim(),
    font_paths: $("cfgFonts").value.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
  };
  for (const [field, value] of Object.entries({
    polish_provider: $("cfgPolishProvider").value || null,
    polish_base_url: $("cfgPolishUrl").value.trim(),
    polish_model: $("cfgPolishModel").value.trim(),
    polish_reasoning: $("cfgPolishReasoning").value,
  })) {
    if (value !== state.config[field]) body[field] = value;
  }
  for (const [id, clear, key] of [
    ["cfgApiKey", "forgetKey", "api_key"], ["cfgOcrKey", "forgetOcrKey", "ocr_api_key"],
    ["cfgPolishKey", "forgetPolishKey", "polish_api_key"],
  ]) {
    if ($(clear).checked) body[key] = null;
    else if ($(id).value.trim()) body[key] = $(id).value.trim();
  }
  await preferenceWrites.catch(() => {});
  const config = await api("/config", {method: "PATCH", body});
  showConfig(config);
  closeSettings();
  renderBook(state.book);
  if (state.specimen.mode === "pdf") refreshBookPreview(true);
  await updateEstimate();
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $("themeToggle").textContent = theme === "dark" ? "亮色" : "暗色";
}

function activateTheme() {
  const preferred = localStorage.getItem("typbook-theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  setTheme(preferred);
  handle("themeToggle", "click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    setTheme(next);
    localStorage.setItem("typbook-theme", next);
  });
}

function bindActions() {
  all(".step-tab, .step-tab-m").forEach(btn => btn.addEventListener("click", () => switchStep(Number(btn.dataset.step))));
  handle("goStep2Btn", "click", () => switchStep(2));
  handle("goStep3Btn", "click", () => switchStep(3));
  window.addEventListener("resize", moveNavRuler);

  handle("bookSwitcher", "change", event => selectBook(event.target.value));
  for (const [id, field] of [["importSourceLang", "source_language"], ["importTargetLang", "target_language"]]) {
    handle(id, "change", event => savePreference(field, event.target.value || null));
  }
  handle("refreshBooksBtn", "click", () => refreshBooks(state.bookId, true));
  handle("editBookBtn", "click", () => toggleMetadataForm($("bookMetadataForm").classList.contains("hidden")));
  handle("bookMetadataForm", "submit", saveBookMetadata);
  handle("cancelBookEditBtn", "click", () => {
    toggleMetadataForm(false);
    $("editBookBtn").focus();
  });
  handle("dismissAutoSkipBtn", "click", () => {
    $("autoSkipNotice").classList.add("hidden");
    $("autoSkipMatterBtn").focus();
  });
  handle("uploadBtn", "click", () => $("uploadFile").click());
  const upload = file => {
    const data = new FormData();
    data.append("file", file);
    return ingest(data);
  };
  handle("uploadFile", "change", async event => {
    const file = event.target.files[0];
    event.target.value = "";
    if (file) await upload(file);
  });
  handle("uploadZone", "dragover", event => {
    event.preventDefault();
    $("uploadZone").classList.add("dragging");
  });
  handle("uploadZone", "dragleave", () => $("uploadZone").classList.remove("dragging"));
  handle("uploadZone", "drop", async event => {
    event.preventDefault();
    $("uploadZone").classList.remove("dragging");
    const file = event.dataTransfer.files[0];
    if (file) await upload(file);
  });
  handle("localIngest", "submit", async event => {
    event.preventDefault();
    await ingest({path: $("localSourcePath").value.trim()});
    event.target.reset();
  });

  handle("chapterTableBody", "change", async event => {
    const checkbox = event.target;
    if (!checkbox.classList.contains("ch-check")) return;
    checkbox.disabled = true;
    try {
      await skipChapters({chapters: [Number(checkbox.dataset.ch)], skipped: !checkbox.checked});
    } catch (error) {
      checkbox.checked = !checkbox.checked;
      throw error;
    } finally {
      checkbox.disabled = false;
    }
  });
  handle("autoSkipMatterBtn", "click", () => skipChapters({action: "skip_matter"}));
  handle("selectAllChBtn", "click", () => skipChapters({action: "select_all"}));
  handle("selectCoreChBtn", "click", () => skipChapters({action: "core_only"}));
  handle("translateReferences", "change", () => {
    updateButtons();
    return updateEstimate();
  });
  handle("polishEndnotes", "change", updateEstimate);
  handle("pauseForGlossary", "change", updateButtons);
  all(".preset-btn").forEach(btn => btn.addEventListener("click", () => {
    state.preset = btn.dataset.preset;
    updateEstimate().catch(error => notice(error.message));
  }));

  handle("startOcrBtn", "click", () => startJob("ocr"));
  handle("prepBtn", "click", () => startJob("prep"));
  handle("runTranslateBtn", "click", () => startJob("translate"));
  handle("cancelJobBtn", "click", async () => {
    if (!state.job) return;
    const epoch = state.epoch;
    const job = await api(`/jobs/${encodeURIComponent(state.job.job_id)}/cancel`, {method: "POST"});
    if (epoch === state.epoch && job.job_id === state.job?.job_id) watchJob(job);
  });
  handle("concurrencyRange", "input", event => {
    $("concurrencyReadout").textContent = event.target.value;
    renderWorkerLanes();
  });
  handle("concurrencyRange", "change", async event => {
    state.config = await api("/config", {method: "PATCH", body: {concurrency: Number(event.target.value)}});
  });
  handle("maxCostInput", "input", renderTelemetry);
  handle("glossarySearch", "input", renderGlossary);
  handle("seriesSelect", "change", async event => {
    const create = Boolean(event.target.selectedOptions[0]?.dataset.create);
    $("newSeriesForm").classList.toggle("hidden", !create);
    $("tmReuseExact").checked = false;
    updateButtons();
    if (create) $("newSeriesName").focus();
    await updateEstimate();
  });
  handle("newSeriesForm", "submit", createSeries);
  handle("pullSeriesBtn", "click", () => transferSeries("pull"));
  handle("pushSeriesBtn", "click", () => transferSeries("push"));
  handle("tmReuseExact", "change", updateEstimate);
  handle("scanGlossaryBtn", "click", () => scanGlossary());
  handle("addCandidatesBtn", "click", () => scanGlossary(true));
  handle("importGlossaryBtn", "click", () => $("glossaryFile").click());
  handle("glossaryFile", "change", event => importGlossary(event.target));
  handle("exportGlossaryBtn", "click", () => {
    window.location.assign(`/api${bookPath("/glossary/export")}?format=${$("glossaryFormat").value}`);
  });
  handle("glossaryTableBody", "change", event => updateTerm(event.target));
  handle("addTermForm", "submit", async event => {
    event.preventDefault();
    const epoch = state.epoch;
    await api(bookPath("/glossary"), {
      method: "POST", body: {term_src: $("termSource").value.trim(), term_tgt: $("termTarget").value.trim()},
    });
    if (epoch !== state.epoch) return;
    event.target.reset();
    await loadGlossary();
  });
  handle("approveAllGlossaryBtn", "click", async () => {
    const epoch = state.epoch;
    await api(bookPath("/glossary/approve-all"), {method: "POST"});
    if (epoch !== state.epoch) return;
    await loadGlossary();
    if (epoch === state.epoch) all("#glossaryTableBody tr[data-grow]").forEach(stamp);
    await updateEstimate();
  });

  handle("auditFilterBar", "click", event => {
    const chip = event.target.closest("button[data-filter]");
    if (chip) {
      state.auditFilter = chip.dataset.filter;
      renderAudits();
    }
  });
  handle("auditCardsList", "change", event => {
    const {aid} = event.target.dataset;
    if (!aid) return;
    if (event.target.checked) state.selected.add(aid);
    else state.selected.delete(aid);
    all(".audit-check").filter(check => check.dataset.aid === aid).forEach(check => {
      check.checked = event.target.checked;
    });
    updateButtons();
  });
  handle("auditCardsList", "click", async event => {
    const id = event.target.closest("[data-proof]")?.dataset.proof;
    if (id) await openProof(id);
  });
  handle("auditMoreBtn", "click", appendAuditPage);
  handle("proofViews", "click", event => {
    const view = event.target.closest("[data-proof-view]")?.dataset.proofView;
    if (view) return selectProofView(view);
  });
  handle("proofViews", "keydown", event => {
    const tabs = all("[data-proof-view]");
    const index = tabs.indexOf(event.target);
    const moves = {ArrowLeft: (index + tabs.length - 1) % tabs.length, ArrowRight: (index + 1) % tabs.length,
      Home: 0, End: tabs.length - 1};
    const next = tabs[moves[event.key]];
    if (!next) return;
    event.preventDefault();
    next.focus();
    return selectProofView(next.dataset.proofView);
  });
  handle("consistencyRefresh", "click", loadConsistency, "consistencyStatus");
  handle("consistencyList", "click", event => {
    const variant = event.target.closest("[data-variant]");
    if (!variant) return;
    variant.form.elements.term_tgt.value = variant.dataset.variant;
    updateConsistencyForm(variant.form);
  });
  handle("consistencyList", "input", event => updateConsistencyForm(event.target.form));
  handle("consistencyList", "submit", saveConsistency, "consistencyStatus");
  $("proofRole").append(...Object.entries(roleNames).map(([value, label]) => new Option(label, value)));
  handle("proofSearch", "input", scheduleProofSearch);
  handle("proofRole", "change", loadProofChoices);
  handle("proofStatus", "change", loadProofChoices);
  handle("proofChapter", "change", () => {
    closeProof();
    if (state.specimen.mode === "pdf") refreshBookPreview(true);
    return loadProofChoices();
  });
  handle("proofParagraph", "change", event => event.target.value ? openProof(event.target.value, "paragraphs") : undefined);
  handle("requeueSelectedBtn", "click", () => requeue(false));
  handle("requeueRuleBtn", "click", () => requeue(true));
  all(".fmt-btn").forEach(btn => btn.addEventListener("click", () => {
    state.fmt = btn.dataset.fmt;
    renderFormats();
    if (state.specimen.mode === "pdf") refreshBookPreview(true);
  }));

  const updateSpecimen = () => {
    renderPreview();
    if (state.specimen.mode === "pdf") refreshBookPreview(true);
  };
  for (const [id, field] of [
    ["optTheme", "theme"], ["optToc", "toc"], ["optLatinFont", "latin_font"], ["optPartial", "allow_partial"],
  ]) {
    handle(id, "change", async event => {
      const target = event.target;
      const value = target.type === "checkbox" ? target.checked : target.value;
      updateExportControls();
      if (id !== "optPartial") updateSpecimen();
      await savePreference(field, value);
    });
  }
  for (const id of ["optRenderMode", "optRecto", "optColophon"]) handle(id, "change", updateSpecimen);
  handle("coverOptions", "change", updateSpecimen);
  handle("optSelected", "change", updateExportControls);
  handle("exportBookBtn", "click", exportBook);
  all("[data-preview-mode]").forEach(button => button.addEventListener("click", () => {
    const mode = button.dataset.previewMode;
    if (mode === state.specimen.mode) return;
    if (mode === "pdf") refreshBookPreview();
    else showMockPreview();
  }));
  handle("refreshPreviewBtn", "click", () => refreshBookPreview());
  handle("previewPrevBtn", "click", () => showPreviewPage(state.specimen.index - 1));
  handle("previewNextBtn", "click", () => showPreviewPage(state.specimen.index + 1));

  handle("openSettingsBtn", "click", () => openSettings());
  handle("headerConnection", "click", () => missingTranslationKey()
    ? openSettings("请填写当前服务商的 API 密钥并保存。", "cfgApiKey") : openSettings());
  handle("configureTypstBtn", "click", () => openSettings("填入 Typst 可执行文件路径，再保存配置。", "cfgTypst"));
  handle("closeSettingsBtn", "click", closeSettings);
  handle("refreshDoctorBtn", "click", refreshDoctor);
  handle("settingsModal", "click", event => { if (event.target === $("settingsModal")) closeSettings(); });
  handle("settingsDialog", "keydown", event => {
    if (event.key === "Escape") closeSettings();
    if (event.key !== "Tab") return;
    const fields = [...$("settingsDialog").querySelectorAll("button, input, textarea, select")].filter(el => !el.disabled);
    const first = fields[0];
    const last = fields.at(-1);
    if (event.shiftKey && event.target === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && event.target === last) {
      event.preventDefault();
      first.focus();
    }
  });
  all(".prov-btn").forEach(btn => btn.addEventListener("click", () => chooseProvider(btn.dataset.prov)));
  handle("cfgOcrStyle", "change", event => chooseOCR(event.target.value));
  handle("saveSettingsBtn", "click", saveSettings, "settingsStatus");
}

async function init() {
  activateTheme();
  bindActions();
  renderNavigation();
  renderFormats();
  showConfig(await api("/config"));
  await refreshBooks();
}
init().catch(error => notice(error.message));

