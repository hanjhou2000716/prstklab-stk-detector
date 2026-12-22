const telegram = window.Telegram?.WebApp;
if (telegram) { telegram.ready(); telegram.expand(); }

const setText = (id, value) => { const node = document.getElementById(id); if (node) node.textContent = value; };
const escapeHtml = (value) => String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[char]));
const formatNumber = (value) => typeof value === "number" ? value.toLocaleString("en-US", { maximumFractionDigits: 2 }) : "—";
const signedPercent = (value) => value === null || value === undefined ? "—" : `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
const marketName = (key) => key === "taiwan" ? "台股" : key === "us" ? "美股" : key;
const PUBLIC_TEXT_MAX_CHARS = 60;
const PUBLISHABLE_RELEASE_STATUSES = new Set(["ready", "ready_with_quarantine"]);
const performanceMark = (name) => {
  try { window.performance?.mark?.(`prstk:${name}`); } catch (_) { /* metrics are non-critical */ }
};
const recordLoadMetric = (name, value) => {
  try {
    const key = "prstk.loadMetrics.v1";
    const rows = JSON.parse(window.localStorage?.getItem(key) || "[]");
    rows.push({ name, value: Math.round(Number(value) || 0), at: new Date().toISOString() });
    window.localStorage?.setItem(key, JSON.stringify(rows.slice(-40)));
  } catch (_) { /* metrics are best effort and contain no user identity */ }
};

const quoteMovement = (rawValue) => {
  if (rawValue === null || rawValue === undefined || rawValue === "" || typeof rawValue === "boolean"
    || (typeof rawValue === "string" && !rawValue.trim())) return { state: "flat", icon: "" };
  const value = Number(rawValue);
  if (!Number.isFinite(value)) return { state: "flat", icon: "" };
  const state = value > 0 ? "market-up" : value < 0 ? "market-down" : "flat";
  if (value >= 2.0) return { state, icon: "🐂" };
  if (value >= 0.3) return { state, icon: "🌱" };
  if (value > -0.3) return { state, icon: "🐢" };
  if (value > -2.0) return { state, icon: "🍂" };
  return { state, icon: "🐻" };
};

const quoteMovementPrefix = (rawValue) => {
  const movement = quoteMovement(rawValue);
  return movement.icon ? `${movement.icon} ` : "";
};

const isValidMarketDate = (value) => {
  const date = String(value || "").slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return false;
  const [year, month, day] = date.split("-").map(Number);
  const parsed = new Date(Date.UTC(year, month - 1, day));
  return parsed.getUTCFullYear() === year && parsed.getUTCMonth() === month - 1 && parsed.getUTCDate() === day;
};

const verifiedPairChange = (fact) => {
  const quote = fact?.quote && typeof fact.quote === "object" ? fact.quote : null;
  if (!quote) return null;
  if (Object.prototype.hasOwnProperty.call(fact, "display_change_percent")
    || Object.prototype.hasOwnProperty.call(fact, "display_state")) {
    const state = String(fact.display_state || "");
    const value = fact.display_change_percent;
    if (!["live", "recent_close", "recent_close_reference", "historical_reference"].includes(state)
      || value === null || value === undefined || value === "" || typeof value === "boolean") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }
  // Historical projection compatibility: do not infer direction from raw
  // evidence unless its date, price, freshness, and (for TXF) contract verify.
  const date = quote.quote_date || quote.quote_time;
  const freshness = String(quote.freshness || quote.data_status || "").toLowerCase();
  const rawPrice = quote.price;
  const price = typeof rawPrice === "boolean" || rawPrice === null || rawPrice === undefined || rawPrice === ""
    ? NaN : Number(rawPrice);
  const change = quote.change_percent;
  const percent = typeof change === "boolean" || change === null || change === undefined || change === ""
    ? NaN : Number(change);
  if (!isValidMarketDate(date) || !Number.isFinite(price)
    || !["live", "recent_close"].includes(freshness)
    || quote.quote_delayed === true || quote.stale_used === true
    || !Number.isFinite(percent)
    || (String(fact.ticker || quote.ticker || "") === "TXF" && !/^\d{6}$/.test(String(quote.contract_month || "")))) {
    return null;
  }
  return percent;
};

const renderMarkets = (markets) => {
  const text = ["taiwan", "us"].map((key) => {
    const market = markets[key];
    return market ? `${marketName(key)}｜${market.session}` : null;
  }).filter(Boolean).join("　");
  setText("market-status", text || "交易日資訊暫時無法取得");
};

const compactQuoteMeta = (item) => {
  const raw = String(item.quote_source || "公開來源");
  const provider = raw.includes("TPEx") ? "TPEx" : raw.includes("TWSE") ? "TWSE" : raw.includes("TAIFEX") ? "TAIFEX" : raw.includes("Yahoo") ? "Yahoo" : "公開";
  const observed = String(item.quote_time || item.quote_date || "");
  const match = observed.match(/(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{2}):(\d{2}))?/);
  if (!match) return "來源時間暫時無法取得";
  const date = `${Number(match[1]) % 100}/${Number(match[2])}/${Number(match[3])}`;
  const clock = match[4] ? ` ${match[4]}:${match[5]}` : "";
  // A daily bar without an intraday timestamp is a previous close, not a
  // live Yahoo observation. Keep that distinction visible and compact.
  const label = !clock && (item.freshness === "recent_close" || raw.includes("daily quote"))
    ? "最近收盤"
    : provider;
  const time = `${date}${clock}`;
  const freshness = item.data_status ? `｜${item.data_status}` : item.freshness === "stale" ? "｜逾時" : item.freshness === "live" ? "｜盤中" : "";
  const checked = item.cross_checked ? "｜已核對" : "｜未核對";
  const base = `${label} | ${time}${freshness}`;
  // Legacy compact form: return `${label} | ${time}${freshness}`
  return `${base}${checked}`;
};


const renderEvidenceDetails = (containerId, rows, heading = "系統分析資料") => {
  const container = document.getElementById(containerId);
  if (!container) return;
  const details = container.closest("details");
  const records = (Array.isArray(rows) ? rows : []).filter((item) => item && typeof item === "object");
  container.replaceChildren();
  if (!records.length) {
    if (details) details.hidden = true;
    return;
  }
  if (details) details.hidden = false;
  const list = document.createElement("ul");
  list.className = "evidence-list";
  records.forEach((item) => {
    const identity = String(item.name || item.ticker || item.kind || "資料").trim();
    const source = String(item.source_label || item.source_name || item.source || item.quote_source || item.provider || "").trim();
    const observed = String(item.data_as_of || item.observed_at || item.quote_time || item.quote_date || item.as_of || item.published_at || item.checked_at || "").slice(0, 19).replace("T", " ");
    const contract = [item.contract_month, item.contract_basis, item.session].filter(Boolean).join("／");
    const freshness = [...new Set([item.data_status, item.freshness, item.status].filter(Boolean))].join("／");
    const verification = item.cross_checked === true ? "已核對" : item.cross_checked === false ? "未核對" : "";
    const values = [item.summary, item.value, item.change_percent !== undefined && item.change_percent !== null ? `漲跌幅 ${signedPercent(Number(item.change_percent))}` : "", item.price !== undefined && item.price !== null ? `價格 ${formatNumber(Number(item.price))}` : ""].filter(Boolean);
    const text = [identity, source, observed ? `資料時間 ${observed}` : "", contract, freshness, verification, ...values].filter(Boolean).join("｜");
    const row = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = text;
    row.append(label);
    const url = safeHttpsUrl(item.source_url || item.url);
    if (url) {
      const link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "查看來源";
      row.append(link);
    }
    list.append(row);
  });
  const group = document.createElement("section");
  group.className = "evidence-group";
  const title = document.createElement("h4");
  title.textContent = heading;
  group.append(title, list);
  container.append(group);
};

const renderQuoteList = (id, items) => {
  const container = document.getElementById(id);
  if (!container) return;
  const evidenceId = id === "index-list" ? "index-evidence" : id === "quote-list" ? "quote-evidence" : "";
  if (!items?.length) { container.innerHTML = '<li class="empty">公開報價暫時無法取得</li>'; if (evidenceId) renderEvidenceDetails(evidenceId, []); return; }
  const ordered = [...items].sort((a, b) => {
    const rank = (item) => item.ticker === "TAIEX" ? 0 : item.ticker === "TPEx" ? 1 : 2;
    return rank(a) - rank(b);
  });
  container.innerHTML = ordered.map((item) => {
    const movement = quoteMovement(item.change_percent);
    return `<li><span><b>${escapeHtml(item.ticker)}</b><small>${escapeHtml(item.name)}</small></span><span class="quote-value ${movement.state}"><b>${quoteMovementPrefix(item.change_percent)}${formatNumber(item.price)} ${escapeHtml(item.currency || "")}</b><small>${signedPercent(item.change_percent)}</small></span></li>`;
  }).join("");
  if (evidenceId) renderEvidenceDetails(evidenceId, ordered, id === "index-list" ? "指數來源與資料時間" : "標的來源與資料時間");
};

const activeExternalAlert = (alert) => {
  if (!alert?.summary || !alert?.expires_at) return null;
  const expiresAt = new Date(alert.expires_at);
  return Number.isNaN(expiresAt.getTime()) || expiresAt <= new Date() ? null : alert;
};

const cleanBriefHeadline = (value) => String(value || "")
  .replace(/\s+/g, " ").trim()
  .replace(/(?:[；;]\s*(?:晨報|台股盤前|台股盤中|台股午盤|台股收盤前|台股盤後|美股盤前|市場簡報))+[。．.]?$/u, "")
  .trim();
// Report label is shown once (briefing-report-title); hero/card headlines
// must not repeat it.
const stripReportLabel = (value) => cleanBriefHeadline(value)
  .replace(/^(?:📊\s*)?(?:晨報|台股盤前|台股盤中|台股午盤|台股收盤前|台股盤後|美股盤前|市場簡報)\s*[｜|]\s*/u, "")
  .trim();

const renderFocus = (events, externalAlert, briefing) => {
  const publicHeadline = stripReportLabel(briefing?.public_short_message || briefing?.brief_title || "");
  if (briefing?.digest_status === "ready" && publicHeadline) {
    setText("market-focus", publicHeadline);
    return;
  }
  const assessment = String(briefing?.assessment_summary || briefing?.overview || "").trim();
  if (briefing?.digest_status === "ready" && assessment) {
    // Historical releases may not have the shared public headline. Keep the
    // long-form assessment as a compatibility fallback only.
    setText("market-focus", assessment);
    return;
  }
  if (externalAlert) {
    setText("market-focus", `外部快訊｜${externalAlert.summary}`);
    return;
  }
  const event = events?.items?.[0];
  setText("market-focus", event ? (event.brief_title || `${event.short_label}｜${event.title}`) : "今日無重大市場事件，持續觀察。");
};

const formatAlertQuote = (item) => {
  if (!item) return "";
  const name = item.name || item.ticker || "關聯市場";
  if (item.price === null || item.price === undefined) {
    const rawStatus = String(item.data_status || item.freshness || "").toLowerCase();
    const status = item.data_status || (rawStatus === "stale" ? "資料過期" : rawStatus === "unavailable" || rawStatus === "failed" ? "來源失敗" : "報價待取得");
    const title = rawStatus === "stale" ? "報價已過期" : rawStatus === "unavailable" || rawStatus === "failed" ? "報價無法取得" : "報價待取得";
    return `<div class="alert-quote"><b>${escapeHtml(name)}</b><strong class="flat">${escapeHtml(title)}</strong><small class="flat">${escapeHtml(status)}</small></div>`;
  }
  const movement = quoteMovement(item.change_percent);
  const meta = compactQuoteMeta(item);
  return `<div class="alert-quote"><b>${escapeHtml(name)}</b><strong class="${movement.state}">${quoteMovementPrefix(item.change_percent)}${formatNumber(item.price)}${item.currency ? ` ${escapeHtml(item.currency)}` : ""}</strong><small class="${movement.state}">${item.change === null || item.change === undefined ? "" : `${item.change > 0 ? "+" : ""}${formatNumber(item.change)}　`}${signedPercent(item.change_percent)}</small></div>`;
};

const alertLinkedMarketNames = {
  TAIEX: "台股加權指數",
  TPEx: "櫃買指數",
  TXF: "台指期",
  "6505": "台塑化（6505）",
  "2330": "台積電（2330）",
  NASDAQ: "那斯達克綜合指數",
  SOX: "費城半導體指數",
  "S&P 500": "標普 500",
  DJIA: "道瓊工業指數",
  US10Y: "美國10年債殖利率",
  DXY: "美元指數",
  WTI: "WTI 原油",
  BRENT: "Brent 原油",
  GOLD: "黃金期貨",
};

const quoteHasValues = (item) => item && item.price !== null && item.price !== undefined
  && item.change_percent !== null && item.change_percent !== undefined
  && Number.isFinite(Number(item.price)) && Number.isFinite(Number(item.change_percent));

const quoteHasExplicitFailure = (item) => {
  const status = String(item?.data_status || item?.freshness || "").toLowerCase();
  return ["unavailable", "failed", "stale", "delayed"].includes(status)
    || item?.quote_delayed === true || item?.stale_used === true;
};

const alertMarketEvidence = (event, snapshot = null) => {
  const evidence = Array.isArray(event?.market_evidence) ? event.market_evidence : [];
  const linked = Array.isArray(event?.linked_markets) ? event.linked_markets : [];
  // Historical alerts may borrow values only from their exact release-bound
  // snapshot.  A missing snapshot id is intentionally not enough to hydrate
  // a legacy ticker-only row with today's market data.
  const sameSnapshot = snapshot && event?.snapshot_id
    && String(event.snapshot_id) === String(snapshot.snapshot_id);
  const snapshotQuotes = sameSnapshot
    ? [...(snapshot.indices || []), ...(snapshot.quotes || []), ...(snapshot.macro_quotes || [])]
    : [];
  const snapshotByTicker = new Map(snapshotQuotes
    .map((item) => [String(item?.ticker || "").toUpperCase(), item])
    .filter(([ticker]) => ticker));
  const byTicker = new Map();
  [...evidence, ...linked.map((ticker) => ({ ticker }))].forEach((item) => {
    const key = String(item?.ticker || "").toUpperCase();
    if (!key || byTicker.has(key)) return;
    const bound = snapshotByTicker.get(key);
    byTicker.set(key, bound && !quoteHasValues(item) && !quoteHasExplicitFailure(item)
      ? { ...bound, ...item } : item);
  });
  return [...byTicker.values()].filter((item) => quoteHasValues(item) || quoteHasExplicitFailure(item)).slice(0, 2);
};

const movementClass = (value) => {
  const text = String(value || "");
  if (/(急升|上漲|漲勢|大漲|走高|反彈)/.test(text)) return "market-up";
  if (/(急跌|下跌|跌勢|大跌|走低|回落)/.test(text)) return "market-down";
  return "flat";
};

const externalAlertProfile = (category, indices) => {
  const profiles = {
    black_swan: { tickers: ["WTI", "GOLD"], why: "已核對的極端災害、重大系統性事故或市場中斷，可能快速改變全球風險偏好。", linked: "可能連動油價、黃金、美元、日韓市場、Nasdaq 與加密資產；需由後續公開報價確認。", watch: "觀察官方災情更新、能源與避險資產，以及主要股市是否出現持續且同步的波動。" },
    material_positive: { tickers: ["NASDAQ", "SOX"], why: "已核對的停火、政策緩和或其他重大正向事件，可能降低短期風險溢酬；實際影響仍取決於後續細節。", linked: "可能連動油價、黃金、美元、Nasdaq、費半與出口導向市場。", watch: "觀察事件是否有正式細節、油價與避險資產是否回落，以及科技與半導體指數是否同步確認。" },
    energy: { tickers: ["WTI", "GOLD"], why: "能源供應、地緣消息或油價大幅波動可能改變通膨與利率預期。", linked: "可能連動油價、黃金、美元、航運與全球股市風險偏好；以後續價格確認。", watch: "觀察油價、黃金、美元與主要科技指數是否出現可核對的同步變化。" },
    conflict: { tickers: ["WTI", "GOLD"], why: "地緣事件可能推升避險與能源風險溢酬，影響範圍須待官方與市場資料確認。", linked: "可能連動油價、黃金、美元、航運與全球股市風險偏好。", watch: "觀察地緣消息、油價與主要市場是否持續擴大波動。" },
    policy: { tickers: ["NASDAQ", "SOX"], why: "政策或關稅消息可能改變供應鏈、成本與需求預期，應區分公告與實際執行範圍。", linked: "可能連動費半、Nasdaq、出口導向與台股科技權值。", watch: "觀察費半、Nasdaq 與台股電子權值是否出現同步反應或分歧。" },
    semiconductor: { tickers: ["SOX", "NASDAQ"], why: "半導體巨頭消息可能改變需求與資本支出預期，但不代表整個產業。", linked: "可能連動費半、Nasdaq、台積電與台股半導體權值。", watch: "觀察費半與台美半導體權值是否以後續價格同步確認。" },
  };
  const fallback = { tickers: ["NASDAQ", "SOX"], why: "外部公開快訊已通過系統簽章驗證，影響範圍仍須由官方與市場資料確認。", linked: "可能連動市場待後續公開報價確認。", watch: "觀察主要股市、能源、利率或半導體指數是否出現可核對的同步變化。" };
  const profile = profiles[category] || fallback;
  return { ...profile, related: profile.tickers.map((ticker) => indices.find((item) => item.ticker === ticker)).filter(Boolean) };
};

const externalAlertLabel = (category) => ({
  black_swan: "黑天鵝事件",
  material_positive: "重大正向事件",
}[category] || "外部快訊");

const safeHttpsUrl = (value) => {
  try {
    const url = new URL(String(value || ""));
    return url.protocol === "https:" ? url.href : "";
  } catch (_) { return ""; }
};

const traceTime = (value) => {
  if (!value) return "";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false });
};

const renderAlertTrace = (event, quoteRows = []) => {
  const container = document.getElementById("alert-trace");
  if (!container) return;
  container.replaceChildren();
  container.hidden = true;
  const trace = event?.source_trace;
  const identity = [];
  const evidence = [];
  const decision = [];
  const observationId = event?.observation_id || event?.instrument?.observation_id;
  if (observationId) identity.push(`觀測 ID：${observationId}`);
  if (event?.snapshot_id) identity.push(`快照 ID：${event.snapshot_id}`);
  if (event?.trace_id) identity.push(`Trace ID：${event.trace_id}`);
  if (event?.impact_confirmation?.method) {
    const markets = (event.impact_confirmation.markets || []).join("、");
    evidence.push(`市場影響核對：${event.impact_confirmation.method}${markets ? `（${markets}）` : ""}`);
  }
  if (trace?.verification) evidence.push(`核對：${trace.verification}`);
  if (trace?.source_label) evidence.push(`來源：${trace.source_label}`);
  // FinancialJuice is an attributed discovery source.  Keep its vendor
  // priority visibly separate from the PRStK risk decision so the risk card
  // cannot be read as a vendor score being promoted to system risk.
  const isFinancialJuice = String(event?.source_key || event?.source || "").toLowerCase() === "financialjuice";
  if (isFinancialJuice) {
    const importance = event?.vendor_importance ?? trace?.vendor_importance;
    evidence.push(`來源重要度：${importance === null || importance === undefined || importance === "" ? "待核對" : `${importance} / 10`}`);
    const riskLevel = event?.prstk_risk?.prstk_risk_level || event?.risk_level || "R2";
    evidence.push(`PRStK Risk：${riskLevel}`);
    const hasCrosscheck = Boolean(event?.crosscheck_status && event.crosscheck_status !== "unverified")
      || Boolean(trace?.crosscheck_status && trace.crosscheck_status !== "unverified");
    evidence.push(`Evidence：${hasCrosscheck ? "已完成來源核對" : "等待第二來源"}`);
  }
  const domains = Array.isArray(trace?.verified_domains) ? trace.verified_domains.filter(Boolean) : [];
  if (domains.length) evidence.push(`核對網域：${domains.join("、")}`);
  const crosscheckStatus = String(event?.crosscheck_status || trace?.crosscheck_status || "").trim();
  const crosscheckDomains = Array.isArray(event?.crosscheck_domains)
    ? event.crosscheck_domains.filter(Boolean)
    : (Array.isArray(trace?.crosscheck_domains) ? trace.crosscheck_domains.filter(Boolean) : []);
  if (crosscheckStatus && crosscheckStatus !== "unverified") {
    const label = crosscheckStatus === "official_confirmed"
      ? "官方＋第二來源已核對"
      : crosscheckStatus === "corroborated"
        ? "第二來源已核對"
        : "等待第二來源";
    evidence.push(`事件交叉核對：${label}${crosscheckDomains.length ? `（${crosscheckDomains.join("、")}）` : ""}`);
  }
  const evidenceState = String(event?.evidence_state || trace?.evidence_state || "").trim();
  const evidenceReason = String(event?.evidence_reason || trace?.evidence_reason || "").trim();
  if (evidenceState || evidenceReason) {
    const stateLabels = {
      discovery: "探索中",
      single_source: "單一來源",
      pending_crosscheck: "等待核對",
      corroborated: "第二來源已核對",
      official_confirmed: "官方已確認",
    };
    const stateLabel = stateLabels[evidenceState] || evidenceState || "證據狀態待確認";
    evidence.push(`證據狀態：${stateLabel}${evidenceReason ? `｜${evidenceReason}` : ""}`);
  }
  const eventTime = traceTime(trace?.event_time);
  if (eventTime) identity.push(`事件時間：${eventTime} CST`);
  const checkedAt = traceTime(trace?.checked_at);
  if (checkedAt) evidence.push(`核對時間：${checkedAt} CST`);
  const pendingReasons = Array.isArray(event?.notification_reasons)
    ? event.notification_reasons.filter(Boolean)
    : (event?.notification_reason ? [event.notification_reason] : []);
  if (event?.notification_status === "pending" && pendingReasons.length) {
    decision.push(`未推播原因：${pendingReasons.join("、")}`);
  }
  const verificationPlan = Array.isArray(event?.verification_plan) && event.verification_plan.length
    ? event.verification_plan
    : (Array.isArray(trace?.verification_plan) ? trace.verification_plan : []);
  if (verificationPlan.length) decision.push(`核對計畫：${verificationPlan.join("＋")}`);
  const status = event?.notification_status || event?.lifecycle_state;
  if (status) decision.push(`通知判定：${status}`);
  const sourceUrl = safeHttpsUrl(trace?.source_url);
  if (sourceUrl) {
    const link = document.createElement("a");
    link.href = sourceUrl;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "開啟原始來源 ↗";
    link.dataset.traceSource = sourceUrl;
  }
  const groups = [["資料識別", identity], ["來源與證據", evidence], ["通知判定", decision]];
  groups.forEach(([title, facts]) => {
    if (!facts.length) return;
    const section = document.createElement("section");
    section.className = "trace-group";
    const heading = document.createElement("h4");
    heading.textContent = title;
    section.append(heading);
    facts.forEach((fact) => {
      const item = document.createElement("span");
      item.textContent = fact;
      section.append(item);
    });
    if (title === "來源與證據" && sourceUrl) {
      const link = document.createElement("a");
      link.href = sourceUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "開啟原始來源 ↗";
      section.append(link);
    }
    container.append(section);
  });
  container.hidden = container.childElementCount === 0;
  renderEvidenceDetails("alert-market-evidence", quoteRows, "行情與來源依據");
};

const externalRiskReasonLabel = (reason) => ({
  risk_threshold_not_reached: "風險門檻尚未達成",
  official_confirmation_missing: "等待官方核對",
  market_sync_missing: "等待市場同步",
})[String(reason || "")] || `待核對：${String(reason || "資料證據不足")}`;

// FJ cards and Telegram alerts share this exact public headline.  Keep the
// browser-side guard because historical/reconciled snapshots can outlive the
// producer that created them; an invalid card must never silently fall back to
// a different event or a generic placeholder.
const PUBLIC_EMOJI_RE = /(?:[#*0-9]\uFE0F?\u20E3|[\u{1F1E6}-\u{1F1FF}]{2}|[\u{1F000}-\u{1FAFF}\u{2300}-\u{23FF}\u{2600}-\u{27BF}\uFE0E\uFE0F\u200D])/gu;
const stripPublicIcons = (value) => String(value || "").replace(PUBLIC_EMOJI_RE, " ");

const fjFactIsUsable = (value) => {
  const body = stripPublicIcons(value).replace(/\s+/g, " ").trim();
  if (!body || /…|\.\.\.|undefined|https?:\/\//i.test(body)) return false;
  if (/^(?:📰\s*)?(?:financialjuice|morning\s+juice)(?:\s*新聞|\s*快訊|\s+公開(?:新聞|快訊)?|\s*\(|$)/iu.test(body)) return false;
  if (/^(?:[📰🟢🟡🟠🔴⚪⚫🟣]\s*)?(?:financialjuice|morning\s+juice)(?:\s+公開)?(?:新聞|快訊)?(?:\s|[（(]|[-–—]|$)/iu.test(body)) return false;
  if (/(?:關聯市場|資料待更新|報價待取得|資訊待核對)/i.test(body)) return false;
  if (/^(?:直播影片|直播|影片|embed|live|financialjuice|morning\s+juice)$/iu.test(body)) return false;
  if (/(?:直播影片|直播|影片)\s*[:：]\s*(?:Fed\.?|Embed|LIVE|https?:\/\/|$)/i.test(body)) return false;
  if (/(?:\b(?:Embed|LIVE)\b|StockRocket)/i.test(body)) return false;
  if (/[-–—]\s*\.?$/.test(body)) return false;
  const conditional = body.match(/(?:如果|若)\s*([^。！？.!?]*)/u);
  if (conditional && !/(?:則|就|將|會|可能|would|will|then)/iu.test(conditional[1])) return false;
  if (/[🟢🟡🟠🔴⚪⚫🟣]\s*[。！？!?，,、:：；;.\s]*$/u.test(body)) return false;
  if (!/[\u4e00-\u9fffA-Za-z0-9]/.test(body)) return false;
  if (/^[🟢🟡🟠🔴⚪⚫🟣\s。！？!?，,、:：|｜()（）\[\]{}]+$/u.test(body)) return false;
  return true;
};

const cleanFjFact = (value) => {
  let body = String(value || "").replace(/\s+/g, " ").trim();
  // Historical artifacts sometimes contain a vendor dot or a second risk
  // icon inside the body.  Icons are display decoration, never event facts.
  body = stripPublicIcons(body);
  body = body.replace(/(?<![A-Za-z0-9])R[0-4](?![A-Za-z0-9])\s*[｜|:]?/giu, " ");
  body = body.replace(/https?:\/\/\S+/gi, "").trim().replace(/^[｜|,，:：\s]+|[｜|,，:：\s]+$/g, "");
  body = body.replace(/^(?:translation|original headline|headline|event|事件)\s*[:：]\s*/i, "");
  body = body.replace(/^(?:據|根據)\s*[《「"']([^》」"']+)[》」"']\s*(?:報導|指出|稱)?\s*[,，:：]?\s*/u, "");
  body = body.replace(/^[🟣🟡🟠🔴⚪⚫]\s*FJ\s*\d+(?:\.\d+)?\s*\/\s*10\s*[｜|:]\s*/iu, "");
  body = body.replace(/\s*(?:📈\s*)?StockRocket[^。！？]*$/i, "").trim();
  body = body.replace(/\s*\[(?:Embed|LIVE)\].*$/i, "").trim();
  const liveMatch = body.match(/(?:直播影片|直播|影片)\s*[:：]\s*/i);
  if (liveMatch) {
    const prefix = body.slice(0, liveMatch.index).trim().replace(/[ ，,。；;:：]+$/u, "");
    const details = body.slice((liveMatch.index || 0) + liveMatch[0].length).trim();
    const topicMatch = details.match(/(?:討論|談及|談到|addresses?|discuss(?:es)?)\s*(.+)$/i);
    if (prefix && topicMatch) {
      const subjectMatch = prefix.match(/^([^，,。；;]+?)(?:在[^，,。；;]+中)?(?:發表|表示|稱|指出|說|談)/u);
      const subject = subjectMatch ? subjectMatch[1].trim() : prefix;
      body = `${subject}談${topicMatch[1].trim()}`;
    } else {
      body = prefix;
    }
  }
  return body.trim();
};

const canonicalFjSummary = (item) => {
  if (!item || typeof item !== "object") return "";
  const stored = String(item.public_short_message || "").replace(/\s+/g, " ").trim();
  const storedMatch = stored.match(/^🟣\s*FJ\s*(\d+(?:\.\d+)?)\s*\/\s*10｜(.+)$/iu);
  if (storedMatch) {
    const storedBody = cleanFjFact(storedMatch[2]);
    const canonicalStored = `🟣 FJ ${storedMatch[1]}/10｜${storedBody}`;
    if (fjFactIsUsable(storedBody) && [...canonicalStored].length <= PUBLIC_TEXT_MAX_CHARS) return canonicalStored;
  }
  const importanceMatch = String(item.public_short_message || item.brief_title || item.title || "").match(/FJ\s*(\d+(?:\.\d+)?)\s*\/\s*10/i);
  const importance = item.vendor_importance ?? (importanceMatch ? importanceMatch[1] : "");
  if (importance === "") return "";
  const prefix = `🟣 FJ ${importance}/10｜`;
  // Prefer a parsed event fact over a legacy transport/title field.  A
  // historical public_short_message such as "直播影片" is not allowed to
  // win merely because it is short; a complete fact from the same event
  // must be used when available.
  const candidates = [item.event, item.chinese_translation, item.headline, item.original_headline, item.vendor_original_headline, item.public_short_message, item.brief_title, item.title];
  for (const candidate of candidates) {
    const body = cleanFjFact(candidate);
    // A source envelope is metadata, not an event fact.  Do not let a
    // provider name become a public card merely because it fits the length
    // limit.
    if (/(?:financialjuice|morning\s+juice)/iu.test(body)) continue;
    const message = `${prefix}${body}`;
    if (fjFactIsUsable(body) && [...message].length <= PUBLIC_TEXT_MAX_CHARS) return message;
    if ([...message].length > PUBLIC_TEXT_MAX_CHARS) {
      for (const clause of body.split(/(?<=[，,、；;])/u)) {
        const fact = clause.trim().replace(/^[，,、；;。]+|[，,、；;。]+$/gu, "");
        if (!fact || !/(表示|宣稱|指出|談|攻擊|上升|下降|簽|升|跌|維持|達|高於|低於|發射|宣布|supports|announces|says|claims|reports|raises|cuts)/iu.test(fact)) continue;
        const compressed = `${prefix}${fact}。`;
        if (fjFactIsUsable(fact) && [...compressed].length <= PUBLIC_TEXT_MAX_CHARS) return compressed;
      }
    }
  }
  return "";
};

const isCanonicalFjSummary = (item) => Boolean(canonicalFjSummary(item));

const canonicalFjBody = (item) => canonicalFjSummary(item).replace(/^🟣 FJ (?:[0-9]|10)\/10｜/, "").trim();

const displayAlertProjection = (alert) => {
  if (!alert || typeof alert !== "object") return alert;
  const source = alertSourceKey(alert);
  const projected = { ...alert };
  if (source === "financialjuice") {
    // This is a display-only projection.  Never write it back to the
    // immutable artifact or use it for lineage/hash comparison.
    projected.public_short_message = canonicalFjSummary(alert) || "🟣 歷史摘要不完整，請查看原文";
    projected.brief_title = projected.public_short_message;
    return projected;
  }
  const kind = String(alert.message_kind || alert.notification_kind || alert.kind || "").toLowerCase();
  if (kind === "session_news_focus") return projected;
  const raw = String(alert.public_short_message || alert.brief_title || alert.event || alert.title || "")
    .replace(/\s+/g, " ").trim();
  const isBrief = kind === "scheduled_brief" || source === "scheduled_brief" || source === "market_briefing" || raw.startsWith("📊");
  const withoutIcons = raw
    .replace(PUBLIC_EMOJI_RE, " ")
    .replace(/(?<![A-Za-z0-9])R[0-4](?![A-Za-z0-9])\s*[｜|:]?/giu, " ")
    .replace(/\s+/g, " ").trim();
  if (isBrief) {
    const parts = withoutIcons.split(/[｜|]/u).map((part) => part.trim()).filter(Boolean);
    const labels = new Set(["晨報", "台股盤前", "台股盤中", "台股午盤", "台股收盤前", "台股盤後", "美股盤前", "市場簡報", "盤中", "午報", "午盤", "盤後", "美股開盤"]);
    const label = parts.length && labels.has(parts[0]) ? parts.shift() : "市場簡報";
    const body = cleanBriefHeadline(parts.join("，") || withoutIcons)
      .replace(new RegExp(`(?:[；;，,]\\s*${label})+$`, "u"), "").trim();
    if (body) projected.public_short_message = `📊 ${label}｜${body}`;
  } else if (withoutIcons) {
    const level = String(alert.prstk_risk_level || alert.prstk_risk?.prstk_risk_level || "R2").toUpperCase();
    const icon = { R0: "🟢", R1: "🟢", R2: "🟡", R3: "🟠", R4: "🔴" }[level] || "🟡";
    projected.public_short_message = `${icon} ${withoutIcons}`;
  }
  projected.brief_title = projected.public_short_message || projected.brief_title;
  return projected;
};

const alertSourceKey = (item) => String(
  item?.source_key || item?.source || item?.content_origin || "",
).trim().toLowerCase();

const usableEventField = (value) => {
  const text = String(value || "").trim();
  return Boolean(text)
    && !/[�]/.test(text)
    && !/undefined|https?:\/\//i.test(text)
    && !/^(資訊待核對|資訊待核對。)$/.test(text);
};

const sameFjIdentity = (left, right) => {
  const fields = ["notification_key", "observation_id", "item_id", "event_cluster_key", "source_url"];
  return fields.some((field) => {
    const a = String(left?.[field] || "").trim();
    const b = String(right?.[field] || "").trim();
    return Boolean(a && b && a === b);
  });
};

// The alert card and the external-intelligence list must consume the same
// release-bound FJ projection.  Older snapshots can contain a malformed
// `events.items[0]` while the validated observation still carries the public
// summary; merge that one matching event instead of replacing it with an
// unrelated current event.
const primaryAlertEvents = (snapshot) => {
  const items = Array.isArray(snapshot?.events?.items) ? snapshot.events.items : [];
  const external = Array.isArray(snapshot?.external_observations) ? snapshot.external_observations : [];
  const projected = Array.isArray(snapshot?.financialjuice_priority_events)
    ? snapshot.financialjuice_priority_events : [];
  const fjCandidates = [...external, ...projected].filter((item) => {
    const source = String(item?.source_key || item?.source || item?.content_origin || "").toLowerCase();
    return source === "financialjuice" && isCanonicalFjSummary(item);
  });
  if (!items.length) return fjCandidates.length ? [fjCandidates[0]] : items;
  const primary = items[0];
  const source = String(primary?.source_key || primary?.source || primary?.content_origin || "").toLowerCase();
  if (source !== "financialjuice") return items;
  const matching = fjCandidates.find((candidate) => sameFjIdentity(primary, candidate));
  const fallback = !matching && fjCandidates.length === 1 ? fjCandidates[0] : null;
  const canonical = matching || fallback;
  if (!canonical) return items;
  const summary = canonicalFjSummary(canonical);
  const merged = { ...primary, ...canonical, public_short_message: summary, brief_title: summary };
  const body = canonicalFjBody(canonical);
  if (!usableEventField(merged.event)) merged.event = body;
  if (!usableEventField(merged.title)) merged.title = body;
  if (!usableEventField(merged.summary)) merged.summary = body;
  return [merged, ...items.slice(1)];
};

// The scheduled briefing is the primary owner of the market-risk summary.
// Project it into the existing alert-card contract so the homepage and the
// release-bound briefing use one event narrative and one quote set.
const primaryBriefingEvent = (snapshot) => {
  const briefing = snapshot?.briefing;
  const primary = briefing?.primary_theme;
  if (!briefing || briefing.digest_status !== "ready" || !briefing.public_short_message
    || !primary || typeof primary !== "object" || !Object.keys(primary).length) return null;
  const quoteEvidence = Array.isArray(primary.quote_evidence) ? primary.quote_evidence : [];
  return {
    kind: "market_briefing",
    source: "PRStK 多來源市場判讀",
    source_key: "scheduled_brief",
    notification_id: briefing.briefing_id,
    alert_id: briefing.briefing_id,
    event_cluster_key: briefing.briefing_id,
    release_id: snapshot.release_id,
    snapshot_id: briefing.snapshot_id || snapshot.snapshot_id || snapshot.market_snapshot_id,
    observation_id: briefing.observation_id,
    trace_id: briefing.trace_id,
    market_card_projection: briefing.market_card_projection,
    report_summary: briefing.report_summary || briefing.session_news_summary?.report_summary,
    session_news_summary: briefing.session_news_summary,
    brief_title: briefing.public_short_message,
    public_short_message: briefing.public_short_message,
    title: briefing.public_short_message,
    event: primary.what_happened || briefing.assessment_summary,
    why_important: primary.why_important,
    possible_linkage: primary.market_implication,
    stock_observation: primary.stock_observation,
    market_evidence: quoteEvidence,
    linked_markets: Array.isArray(primary.linked_markets) ? primary.linked_markets : [],
    linked_market_details: Array.isArray(primary.linked_market_details) ? primary.linked_market_details : [],
    source_evidence: primary.source_evidence || briefing.source_evidence || [],
    canonical_event_key: primary.canonical_event_key || primary.event_key || briefing.briefing_id,
    notification_status: "eligible",
    briefing,
  };
};

const renderAlertCard = (events, generatedAt, externalAlert, indices = [], externalRisk = null, snapshot = null, emptyState = "") => {
  const profile = externalAlert ? externalAlertProfile(externalAlert.category, indices) : null;
  const rawEvent = externalAlert ? {
    kind: "external_alert", risk_level: externalAlert.category === "black_swan" ? "高風險" : "警戒", short_label: externalAlertLabel(externalAlert.category),
    brief_title: `金十｜${externalAlertLabel(externalAlert.category)}`, summary: externalAlert.summary,
    trigger: `事件時間：${externalAlert.occurred_at}`,
    why_important: profile.why,
    market_context: `${profile.linked} 來源：${externalAlert.source}。`,
    stock_observation: profile.watch,
    event: externalAlert.summary,
    importance_detail: profile.why,
    market_impact: profile.linked,
    watch: profile.watch,
    related: profile.related,
    source_trace: {
      verification: externalAlert.source === "gdelt" ? "兩個獨立新聞網域交叉核對" : "已簽章驗證的外部公開快訊",
      source_label: externalAlert.source === "jin10" ? "金十授權快訊" : "GDELT 交叉核對",
      source_url: externalAlert.source_url || "",
      event_time: externalAlert.occurred_at || "",
      checked_at: externalAlert.received_at || "",
      verified_domains: externalAlert.verified_domains || [],
    },
  } : events?.items?.[0];
  const projectedEvent = displayAlertProjection(rawEvent);
  const primaryTheme = projectedEvent?.kind === "market_briefing" && projectedEvent?.briefing?.primary_theme
    && typeof projectedEvent.briefing.primary_theme === "object"
    ? projectedEvent.briefing.primary_theme : null;
  const event = primaryTheme ? {
    ...projectedEvent,
    event: primaryTheme.what_happened || projectedEvent.event,
    why_important: primaryTheme.why_important || projectedEvent.why_important,
    possible_linkage: primaryTheme.market_implication || projectedEvent.possible_linkage,
    stock_observation: primaryTheme.stock_observation || projectedEvent.stock_observation,
    // The primary theme is the release-bound owner of briefing quote
    // evidence.  Prefer it over a legacy outer ticker-only projection so the
    // risk card can show the actual same-snapshot values.
    market_evidence: Array.isArray(primaryTheme.quote_evidence) && primaryTheme.quote_evidence.length
      ? primaryTheme.quote_evidence : projectedEvent.market_evidence,
    canonical_event_key: primaryTheme.canonical_event_key || primaryTheme.event_key || projectedEvent.canonical_event_key,
  } : projectedEvent;
  const marketCardProjection = event?.briefing?.market_card_projection
    || event?.market_card_projection || null;
  const card = document.getElementById("alert-card");
  if (!card) return;
  const pendingNode = document.getElementById("alert-pending");
  if (pendingNode) {
    const pendingItems = externalAlert ? [] : (events?.items || []).filter((item) => item?.notification_status === "pending");
    const reasons = [...new Set(pendingItems.flatMap((item) => Array.isArray(item.notification_reasons)
      ? item.notification_reasons
      : (item.notification_reason ? [item.notification_reason] : [])))];
    const externalReasons = externalRisk?.status === "pending"
      ? (Array.isArray(externalRisk.notification?.reasons) ? externalRisk.notification.reasons : [])
      : [];
    const externalText = externalReasons.length
      ? `外部事件 ${externalRisk.score?.prstk_risk_level || "R2"}｜${externalReasons.map(externalRiskReasonLabel).join("、")}｜目前不具備高風險推播資格`
      : "";
    const suppressed = externalAlert ? [] : (events?.suppressed_signals || []);
    const suppressedText = suppressed.slice(0, 3).map((item) => {
      const ticker = item.ticker || "市場";
      if (item.reason === "quote_delayed") return `${ticker} 報價逾時`;
      if (item.reason === "taiex_crosscheck_pending") return `${ticker} 等待 TWSE／TAIFEX 核對`;
      if (item.reason === "missing_change_percent") return `${ticker} 缺少漲跌幅`;
      if (item.reason === "below_threshold") {
        const daily = Number.isFinite(item.change_percent) ? `${item.change_percent >= 0 ? "+" : ""}${item.change_percent.toFixed(2)}%` : "無日內幅度";
        const threshold = Number.isFinite(item.daily_threshold) ? `${item.daily_threshold.toFixed(1)}%` : "門檻";
        return `${ticker} ${daily} 未達海外門檻 ${threshold}`;
      }
      return `${ticker} 暫未達提醒條件`;
    });
    const detail = [externalText, ...reasons.map((reason) => `核對：${reason}`), ...suppressedText].filter(Boolean);
    pendingNode.hidden = detail.length === 0;
    pendingNode.textContent = detail.length ? `未推播原因：${detail.join("；")}` : "";
  }
  const displayTime = generatedAt ? new Date(generatedAt).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "公開資料更新中";
  // Update time is shown once in the hero (最後更新); do not repeat it on the card.
  setText("alert-time", "");
  if (!event) {
    const alertDetail = document.querySelector("#alert-card .alert-detail");
    if (alertDetail) alertDetail.hidden = true;
    card.dataset.risk = "neutral";
    const notificationState = emptyState === "pending" || emptyState === "unavailable";
    setText("alert-banner", emptyState === "pending" ? "正在核對通知原版" : emptyState === "unavailable" ? "通知原版暫時無法載入" : "今日無重大市場事件，持續觀察");
    setText("alert-headline", emptyState === "pending" ? "正在核對通知內容" : emptyState === "unavailable" ? "尚未驗證此通知" : "市場訊號尚未達提醒門檻");
    setText("alert-summary", emptyState === "pending" ? "正在讀取通知所屬版本，請稍候。" : emptyState === "unavailable" ? "通知原版目前無法驗證；完成核對前不顯示其他事件。" : "目前沒有需優先提示的重大市場事件。");
    setText("alert-trigger", notificationState ? "驗證完成前，不判定本通知內容。" : "日內價格訊號尚未觸及提醒門檻。");
    setText("alert-context", notificationState ? "可稍後重新開啟此通知進行核對。" : "持續核對公開資料與主要市場變化。");
    setText("alert-stock-observation", notificationState ? "尚未載入本通知的原版行情。" : "等待可核對的市場變化，不預設市場間因果。");
    document.getElementById("alert-quote-grid").innerHTML = notificationState
      ? '<p class="empty">通知原版行情尚未載入</p>'
      : '<p class="empty">目前沒有符合門檻的價格訊號</p>';
    renderAlertTrace(null);
    return;
  }
  const eventSource = String(event.source_key || event.source || event.content_origin || "").toLowerCase();
  if (eventSource === "financialjuice" && !isCanonicalFjSummary(event)) {
    card.dataset.risk = "neutral";
    setText("alert-banner", "FJ 事件無法核對");
    setText("alert-headline", "找不到可驗證的原始事件");
    setText("alert-summary", "該事件缺少完整公開事實，已停止顯示。");
    setText("alert-trigger", "請等待下一份可核對的 FinancialJuice 事件。");
    setText("alert-context", "不以其他事件替代，也不預設市場方向。");
    setText("alert-stock-observation", "暫無可驗證的市場觀察。");
    document.getElementById("alert-quote-grid").innerHTML = '<p class="empty">本事件無可核對的連動市場</p>';
    renderAlertTrace(event);
    return;
  }
  const risk = event.risk_level || "持續觀察";
  card.dataset.risk = risk.includes("高風險") ? "high" : risk.includes("警戒") ? "warning" : "neutral";
  const externalBanner = externalAlert?.category === "black_swan" ? "極端黑天鵝／重大風險事件" : externalAlert?.category === "material_positive" ? "已核對重大正向事件" : "已核對外部快訊";
  const banner = document.getElementById("alert-banner");
  // A market signal already states its instrument in the detail headline.
  // Hiding this label avoids rendering "台指價格訊號觸發" twice.
  if (banner) {
    banner.hidden = event.kind === "market_signal";
    const corporatePending = event.corporate_event && event.notification_status === "pending";
    const corporateRoutine = event.corporate_event && event.notification_status === "observe_only";
    banner.textContent = eventSource === "scheduled_brief" || event.kind === "market_briefing"
      ? "市場快訊"
      : event.kind === "session_news_focus"
      ? "市場開收盤焦點"
      : event.kind === "external_alert"
        ? externalBanner
        : corporatePending
          ? "官方來源已核對｜等待台股／台指同步"
          : corporateRoutine
            ? "例行公司公告｜觀察"
            : "已核對的重要市場事件";
  }
  // Older immutable alert artifacts predate the headline aliases.  Fall
  // back to their preserved event text so historical Telegram links never
  // render an "undefined｜undefined" heading.
  const headline = stripReportLabel(event.public_short_message || event.brief_title || event.title || event.event || `${event.short_label || "公開事件"}｜市場事件`);
  setText("alert-headline", headline);
  const isSessionNewsFocus = event.kind === "session_news_focus";
  const alertDetail = document.querySelector("#alert-card .alert-detail");
  if (alertDetail) alertDetail.hidden = isSessionNewsFocus;
  const alertBriefList = document.querySelector("#alert-card .alert-brief-list");
  if (alertBriefList) alertBriefList.hidden = isSessionNewsFocus;
  const headlineNode = document.getElementById("alert-headline");
  if (headlineNode) {
    headlineNode.className = `market-signal-title ${movementClass(headline)}`;
    headlineNode.hidden = event.kind === "session_news_focus";
  }
  const isNativeMarketSignal = event.kind === "market_signal";
  const nativeMove = String(event.market_move || "").trim();
  const nativePattern = String(event.pattern || "").trim();
  const nativePriority = String(event.native_priority || "P2").trim();
  const nativeShortFact = isNativeMarketSignal
    ? [String(event.market_direction || "市場波動").trim(), nativeMove, nativePattern].filter(Boolean).join("｜")
    : "";
  const nativeTrigger = isNativeMarketSignal
    ? `${nativePriority} 原生行情門檻已觸發${event.instrument?.change_15m_percent != null ? `；15分鐘 ${Number(event.instrument.change_15m_percent).toFixed(2)}%` : ""}。`
    : "";
  const rawBriefingSummary = event.report_summary || event.briefing?.report_summary
    || event.briefing?.session_news_summary?.report_summary;
  const briefingSummaryText = rawBriefingSummary
    && rawBriefingSummary.schema_version === "report-summary-v1"
    && (!rawBriefingSummary.release_id || !event.release_id || String(rawBriefingSummary.release_id) === String(event.release_id))
    && (!rawBriefingSummary.snapshot_id || !event.snapshot_id || String(rawBriefingSummary.snapshot_id) === String(event.snapshot_id))
    && String(rawBriefingSummary.text || "").trim().length <= 420
    ? String(rawBriefingSummary.text || "").trim() : "";
  const isScheduledBriefEvent = eventSource === "scheduled_brief" || event.kind === "market_briefing";
  setText("alert-summary", isScheduledBriefEvent
    ? (briefingSummaryText || "目前沒有可核實的新聞或行情，總結暫未生成。")
    : nativeShortFact || event.event || event.summary || event.title || "公開市場事件更新。");
  if (isScheduledBriefEvent) {
    const rows = document.querySelectorAll("#alert-card .alert-brief-list [role='listitem']");
    rows.forEach((row, index) => {
      row.hidden = index > 0;
      if (index === 0) {
        const label = row.querySelector("strong");
        if (label) label.textContent = "總結";
      }
    });
  } else {
    const rows = document.querySelectorAll("#alert-card .alert-brief-list [role='listitem']");
    rows.forEach((row, index) => {
      row.hidden = false;
      if (index === 0) {
        const label = row.querySelector("strong");
        if (label) label.textContent = "事件";
      }
    });
  }
  setText("alert-trigger", nativeTrigger || event.importance_detail || event.why_important || event.ai_commentary || event.trigger || "已核對公開訊號，等待後續市場反應。");
  setText("alert-context", event.market_impact || event.market_context || event.possible_linkage || event.possible_impact || "已連動市場待後續公開報價確認。");
  setText("alert-stock-observation", ["taiwan", "us"].includes(marketCardProjection?.market_scope)
    ? (marketCardProjection.takeaway || event.stock_observation || "台股現貨與期貨分列觀察。")
    : event.watch || event.stock_observation || event.follow_up_observation || "觀察已連動市場是否出現可核對的同步變化。");
  const quoteItems = [];
  const quoteTickers = new Set();
  const linkagePlaceholders = Array.isArray(event.linked_market_details)
    ? event.linked_market_details.map((detail) => ({
      ...detail,
      ticker: detail.ticker,
      name: alertLinkedMarketNames[String(detail.ticker || "").toUpperCase()] || detail.ticker,
      data_status: detail.quote_available ? undefined : "unavailable",
    })) : [];
  const projectedMarketQuotes = ["taiwan", "us"].includes(marketCardProjection?.market_scope)
    && Array.isArray(marketCardProjection.instruments)
    ? marketCardProjection.instruments
      .filter((item) => marketCardProjection.market_scope === "taiwan"
        || ["recent_close_reference", "verified_premarket", "recent_close_auxiliary"].includes(item?.display_state))
      .map((item) => ({
      ...(item && typeof item === "object" ? item : {}),
      ...(item?.quote && typeof item.quote === "object" ? item.quote : {}),
    }))
    : [];
  for (const item of [...projectedMarketQuotes, event.instrument, ...(Array.isArray(event.related) ? event.related : []), ...alertMarketEvidence(event, snapshot), ...linkagePlaceholders]) {
    const ticker = String(item?.ticker || "").toUpperCase();
    if (!quoteHasValues(item) || (ticker && quoteTickers.has(ticker))) continue;
    if (ticker) quoteTickers.add(ticker);
    quoteItems.push(item);
    if (quoteItems.length >= 2) break;
  }
  const linkedTickers = [
    ...(Array.isArray(event.linked_markets) ? event.linked_markets : []),
    ...(Array.isArray(event.market_evidence) ? event.market_evidence.map((item) => item?.ticker) : []),
    ...(Array.isArray(event.linked_market_details) ? event.linked_market_details.map((item) => item?.ticker) : []),
  ].filter(Boolean).map((ticker) => alertLinkedMarketNames[ticker] || ticker);
  const linkedMarkets = [...new Set(linkedTickers)].join("、");
  const quoteGrid = document.getElementById("alert-quote-grid");
  if (quoteGrid) {
    quoteGrid.innerHTML = quoteItems.length
        ? quoteItems.map(formatAlertQuote).join("")
        : linkedMarkets
        ? `<p class="empty">已連動市場：${escapeHtml(linkedMarkets)}；報價待取得（此歷史版本未保存可核對的結構化報價）</p>`
        : '<p class="empty">本事件尚無可核對的連動市場</p>';
  }
  renderAlertTrace(event, quoteItems);
};

const renderLegacyRisk = (risk) => {
  const container = document.getElementById("risk-list");
  if (!container) return;
  const markets = [risk?.taiwan, risk?.us].filter(Boolean);
  if (!markets.length) { container.innerHTML = '<li class="empty">風控資料暫時無法取得</li>'; return; }
  container.innerHTML = markets.map((market) => {
    const sentiment = market.sentiment || {};
    const score = sentiment.score === null || sentiment.score === undefined ? "資料暫時無法取得" : `${sentiment.source_label || "情緒"} ${Number(sentiment.score).toFixed(1)}｜${sentiment.label}`;
    const subScores = Object.entries(sentiment.components || {}).map(([label, value]) => `${label} ${Number(value).toFixed(0)}`).join(" · ");
    const vix = market.vix?.value === undefined || market.vix?.value === null ? "VIX 暫時無法取得" : `VIX ${market.vix.value}${market.vix.change_percent === null ? "" : ` (${signedPercent(market.vix.change_percent)})`}`;
    return `<li><span><b>${escapeHtml(market.label)}</b><small>${escapeHtml(score)}${sentiment.date ? ` · ${escapeHtml(sentiment.date)}` : ""}</small>${subScores ? `<small>${escapeHtml(subScores)}</small>` : ""}</span><span class="risk-value"><small>${escapeHtml(vix)}</small></span></li>`;
  }).join("");
};

const renderRisk = (risk) => {
  const container = document.getElementById("risk-list");
  if (!container) return;
  const markets = [["taiwan", risk?.taiwan], ["us", risk?.us]].filter(([, market]) => Boolean(market));
  if (!markets.length) {
    container.innerHTML = '<p class="empty">情緒資料暫時無法取得</p>';
    renderEvidenceDetails("risk-evidence", []);
    return;
  }
  container.innerHTML = markets.map(([marketKey, market]) => {
    const sentiment = market.sentiment || {};
    const source = sentiment.source_label || (marketKey === "taiwan" ? "TAIEX Macro FGI" : "CNN Fear & Greed");
    const score = sentiment.score === null || sentiment.score === undefined ? "—" : Number(sentiment.score).toFixed(1);
    const sentimentLabel = sentiment.label || "資料暫時無法取得";
    const sentimentQuality = sentiment.data_quality === "stale_last_good"
      ? "｜資料降級（最後成功版本）"
      : sentiment.data_quality === "unavailable" ? "｜來源失敗" : "";
    const vix = market.vix || {};
    const vixValue = vix.value === undefined || vix.value === null ? "—" : Number(vix.value).toFixed(2);
    const vixChange = vix.change_percent === null || vix.change_percent === undefined ? "—" : signedPercent(vix.change_percent);
    const vixStage = vix.stage || "波動階段待確認";
    const vixState = vix.change_percent > 0 ? "risk-up" : vix.change_percent < 0 ? "risk-down" : "flat";
    const vixPercentile = vix.percentile_status === "available" && vix.percentile !== null && vix.percentile !== undefined
      ? `｜歷史百分位 ${Number(vix.percentile).toFixed(1)}` : "";
    return `<section class="risk-market-group"><h4>${escapeHtml(market.label)}</h4><div class="risk-metric-grid"><article class="risk-metric-card"><span>${escapeHtml(source)}</span><strong>${escapeHtml(score)}</strong><small>${escapeHtml(sentimentLabel)}${escapeHtml(sentimentQuality)}</small></article><article class="risk-metric-card ${vixState}"><span>VIX</span><strong>${escapeHtml(vixValue)}</strong><small>${escapeHtml(vixChange)}｜${escapeHtml(vixStage)}${escapeHtml(vixPercentile)}</small></article></div></section>`;
  }).join("");
  const evidence = markets.flatMap(([marketKey, market]) => {
    const sentiment = market.sentiment || {};
    const vix = market.vix || {};
    return [
      { name: `${market.label} 情緒`, source_label: sentiment.source_label || (marketKey === "taiwan" ? "TAIEX Macro FGI" : "CNN Fear & Greed"), data_as_of: sentiment.date || sentiment.as_of, value: sentiment.score === null || sentiment.score === undefined ? "" : `${Number(sentiment.score).toFixed(1)}｜${sentiment.label || ""}`, source_url: sentiment.source_url },
      { name: `${market.label} VIX`, source_label: vix.source_label || vix.source, data_as_of: vix.quote_time || vix.quote_date || vix.as_of, price: vix.value, change_percent: vix.change_percent, freshness: vix.freshness || vix.data_status, source_url: vix.source_url },
    ].filter((item) => item.value || item.price !== undefined || item.data_as_of || item.source_label);
  });
  renderEvidenceDetails("risk-evidence", evidence, "情緒與波動來源、資料時間");
};

const newsEmptyState = (health, intelligence = null) => {
  const status = String(health?.status || "").toLowerCase();
  const collectionState = String(health?.collection_state || "").toLowerCase();
  const checkedAt = traceTime(health?.checked_at || health?.fetched_at);
  const summary = intelligence?.scan_summary || {};
  const sourceDetail = Number.isFinite(Number(summary.provider_count))
    ? `來源 ${Number(summary.provider_count)} 個｜成功 ${Number(summary.successful_provider_count) || 0}／失敗 ${Number(summary.failed_provider_count) || 0}`
    : "";
  if (collectionState === "source_failed") return { title: "新聞來源掃描失敗", detail: ["本輪未採用不完整來源，等待下一次重試", sourceDetail].filter(Boolean).join("｜") };
  if (collectionState === "degraded") return { title: "新聞來源部分降級", detail: ["部分來源失敗，本輪內容需待核對", sourceDetail].filter(Boolean).join("｜") };
  if (status === "failed") return { title: "新聞來源暫時失敗", detail: "本輪未採用不完整來源，等待下一次重試" };
  if (status === "stale") return { title: "目前使用最近成功快取", detail: checkedAt ? `最後成功 ${checkedAt}` : "等待來源恢復後更新" };
  if (status === "pending") return { title: "新聞來源檢查中", detail: "等待本輪市場掃描完成" };
  if (status === "no_event") return { title: "本輪沒有符合條件的公開新聞", detail: "來源掃描完成，沒有可列出的市場事件" };
  return { title: "目前沒有可顯示的公開新聞", detail: "等待下一次市場掃描" };
};

const newsBadgeLabels = (story) => {
  const reasons = Array.isArray(story?.relevance_reasons) ? story.relevance_reasons.map((item) => String(item)) : [];
  const reasonText = reasons.join(" ").toLowerCase();
  const topics = Array.isArray(story?.topics) ? story.topics.map((item) => String(item)) : [];
  const topicText = topics.join(" ").toLowerCase();
  const badges = [];
  const add = (key, label, matched) => {
    if (matched && !badges.some((item) => item.key === key)) badges.push({ key, label });
  };
  const sourceTier = String(story?.source_tier || story?.authority_tier || "").toLowerCase();
  add("official", "官方", sourceTier === "official" || reasons.some((item) => /^official(?::|$)/i.test(item)));
  add("research", "研究標的", reasons.some((item) => /^research_candidate:/i.test(item)) || (story?.research_tickers || []).length > 0);
  add("tracked", "追蹤標的", reasons.some((item) => /^tracked_ticker:/i.test(item)) || (story?.ticker_interest || []).length > 0);
  add("creator", "Creator 提及", reasons.some((item) => /^creator_mentioned:/i.test(item)) || (story?.creator_mentions || []).length > 0);
  add("sector", "產業", reasons.some((item) => /^tracked_sector:/i.test(item)) || (story?.sector_interest || []).length > 0);
  add("macro", "總經", reasons.some((item) => /^active_topic:/i.test(item)) || /macro|econom|rate|fed|inflation|cpi|pce|gdp|央行|利率|通膨|總經/.test(`${reasonText} ${topicText}`));
  const eventCategory = String(story?.event_classification?.category || "").trim();
  const eventLabels = {
    black_swan: "黑天鵝",
    conflict: "地緣衝突",
    policy: "政策",
    fed: "央行／利率",
    macro: "總經數據",
    energy: "能源",
    semiconductor: "半導體",
    market: "市場波動",
    material_positive: "風險降級",
  };
  add("event", `事件：${eventLabels[eventCategory] || eventCategory}`, Boolean(eventCategory));
  if (!badges.length) add("source", "公開來源", true);
  return badges;
};

const humanNewsReason = (reason) => {
  const value = String(reason || "");
  if (/^tracked_ticker:/i.test(value)) return "追蹤標的相關";
  if (/^research_candidate:/i.test(value)) return "研究標的相關";
  if (/^tracked_sector:/i.test(value)) return "追蹤產業相關";
  if (/^active_topic:/i.test(value)) return "主題相關";
  if (/^active_event:/i.test(value)) return "進行中事件相關";
  if (/^creator_mentioned:/i.test(value)) return "Creator 提及";
  if (/^market:/i.test(value) || value === "keyword_no_match") return "市場公開資訊";
  if (/^official(?::|$)/i.test(value)) return "官方來源";
  return value && !value.includes(":") ? value : "";
};

const renderNewsList = (id, stories, providerRegistry = [], health = null, intelligence = null) => {
  const container = document.getElementById(id);
  if (!container) return;
  const diversityNode = document.getElementById(`${id}-source-status`);
  const diversity = intelligence?.source_diversity;
  const scanSummary = intelligence?.scan_summary || {};
  const observationCount = (stories || []).filter((story) => String(story?.source_tier || story?.authority_tier || "").toLowerCase() !== "official").length;
  const hasInventoryFunnel = ["current_eligible", "inventory_selected", "final_public_count"]
    .some((field) => Object.prototype.hasOwnProperty.call(scanSummary, field));
  const publicCount = Number.isFinite(Number(scanSummary.final_public_count))
    ? Number(scanSummary.final_public_count) : (stories || []).length;
  const inventoryShortfall = hasInventoryFunnel && publicCount < 5 ? "｜合格庫存不足" : "";
  const funnelDetail = hasInventoryFunnel
    ? `｜本輪 ${Number(scanSummary.current_eligible) || 0} 則｜近期庫存 ${Number(scanSummary.inventory_selected) || 0} 則｜共 ${publicCount} 則｜排除 ${Number(scanSummary.filtered_story_count) || 0} 則${inventoryShortfall}`
    : Number.isFinite(Number(scanSummary.provider_count))
      ? `｜來源 ${Number(scanSummary.provider_count)} 個｜可用 ${Number(scanSummary.ranked_story_count) || 0} 則｜排除 ${Number(scanSummary.filtered_story_count) || 0} 則`
      : "";
  if (diversityNode) {
    if (!diversity || diversity.status === "no_event") {
      diversityNode.textContent = `來源核對：本輪沒有可用新聞${funnelDetail}`;
      diversityNode.dataset.state = "no-event";
    } else if (diversity.status === "multi_source") {
      diversityNode.textContent = `來源核對：${Number(diversity.independent_source_count) || 0} 個獨立來源${observationCount ? `｜觀察 ${observationCount} 則` : ""}${funnelDetail}`;
      diversityNode.dataset.state = "multi-source";
    } else {
      diversityNode.textContent = `來源核對：單一來源，等待第二來源${observationCount ? `｜觀察 ${observationCount} 則` : ""}${funnelDetail}`;
      diversityNode.dataset.state = "single-source";
    }
  }
  if (!stories?.length) {
    const state = newsEmptyState(health, intelligence);
    container.innerHTML = `<li class="empty news-empty-state"><strong>${escapeHtml(state.title)}</strong><small>${escapeHtml(state.detail)}</small></li>`;
    return;
  }
  container.innerHTML = stories.slice(0, 5).map((story) => {
    // URL safety is release-provided.  The UI never infers trust from a
    // provider label or accepts an arbitrary URL from the payload.
    let url = "#";
    try {
      const parsed = new URL(story.url || "", window.location.href);
      const provider = providerRegistry.find((item) => item.provider_id === story.provider);
      const domains = provider?.domains || [];
      if (parsed.protocol === "https:" && domains.some((domain) => parsed.hostname === domain || parsed.hostname.endsWith(`.${domain}`)) && story.public_safe !== false) url = parsed.href;
    } catch (_) {
      url = "#";
    }
    const title = String(story.title || "").replace(/^\s*\d+\.\s*/, "");
    const badges = newsBadgeLabels(story).map((badge) => `<span class="news-badge news-badge-${badge.key}">${escapeHtml(badge.label)}</span>`).join("");
    const reasonDetails = (story.relevance_reasons || []).map(humanNewsReason).filter(Boolean).slice(0, 2).join("、");
    const eventReason = story?.event_classification?.reason && story.event_classification.reason !== "keyword_no_match" ? "事件分類已核對" : "";
    const source = escapeHtml(story.source || story.provider_name || "公開來源");
    const detailParts = [reasonDetails, eventReason].filter(Boolean).map((item) => escapeHtml(item));
    const detail = detailParts.length ? `<span class="news-reason-detail">${detailParts.join("、")}</span>` : "";
    const isInventory = story?.selection_lane === "inventory";
    const inventoryBadge = isInventory ? ' <span class="news-badge news-badge-inventory">近期庫存</span>' : "";
    const isRecentReference = story?.date_eligibility_status === "recent_reference";
    const recentBadge = isRecentReference ? ' <span class="news-badge news-badge-recent-reference">近期參考</span>' : "";
    const publishedDate = story?.published_local_date || (story.published_at ? String(story.published_at).slice(0, 10) : "");
    const referenceTime = isRecentReference && publishedDate ? `｜原發布 ${escapeHtml(publishedDate)}` : "";
    return `<li><a href="${url}" target="_blank" rel="noopener noreferrer">${escapeHtml(title)}</a><div class="news-badges" aria-label="這則新聞的關聯理由">${badges}${inventoryBadge}${recentBadge}</div><small>${source}${detail}${referenceTime}</small></li>`;
  }).join("");
};

let latestNewsState = { status: "loading", data: null, manifest: null, message: "" };
let latestNewsRequest = 0;
const NEWS_MARKETS = ["taiwan", "us"];

const renderLatestNewsPanels = (fallbackNews = null, fallbackMarketSnapshotId = "") => {
  const state = latestNewsState;
  const fallbackIsBound = Boolean(fallbackNews && fallbackMarketSnapshotId
    && String(fallbackNews.market_snapshot_id || "") === String(fallbackMarketSnapshotId)
    && (!state.manifest?.market_snapshot_id || String(state.manifest.market_snapshot_id) === String(fallbackMarketSnapshotId)));
  const news = state.data || (fallbackIsBound ? fallbackNews : null);
  const markets = news?.markets || news?.intelligence || news || null;
  const registry = Array.isArray(news?.provider_registry) ? news.provider_registry : [];
  const sourceHealth = Array.isArray(news?.source_health) ? news.source_health : [];
  for (const market of NEWS_MARKETS) {
    const listId = market === "taiwan" ? "taiwan-news" : "us-news";
    const list = document.getElementById(listId);
    const statusNode = document.getElementById(`${listId}-source-status`);
    const retry = document.getElementById(`${listId}-retry`);
    if (!list) continue;
    const marketData = markets?.[market] ?? news?.[market];
    const intelligence = Array.isArray(marketData) ? null : marketData;
    const stories = Array.isArray(marketData) ? marketData : Array.isArray(marketData?.stories) ? marketData.stories : null;
    const aggregate = sourceHealth.find((row) => row?.key === `news_${market}`) || {};
    const health = {
      ...aggregate,
      collection_state: intelligence?.collection_state || aggregate.collection_state,
      source_failure_count: intelligence?.source_failure_count ?? aggregate.source_failure_count,
    };

    if (!news) {
      const isLoading = state.status === "loading";
      const title = isLoading ? "正在載入市場新聞" : state.status === "missing" ? "新聞資料／來源紀錄未取得" : "新聞驗證失敗";
      const detail = state.message || (isLoading ? "新聞會獨立核對，不影響通知原版。" : "目前沒有可核實的新聞資料；可在此重試。" );
      list.innerHTML = `<li class="empty news-empty-state"><strong>${escapeHtml(title)}</strong><small>${escapeHtml(detail)}</small></li>`;
      if (statusNode) statusNode.textContent = `新聞依據：${state.manifest?.release_id || "尚未核實發布版本"}｜${detail}`;
      if (retry) retry.hidden = isLoading;
      continue;
    }
    if (!Array.isArray(stories)) {
      list.innerHTML = '<li class="empty news-empty-state"><strong>新聞來源紀錄未取得</strong><small>此發布版本沒有可核對的市場新聞清單。</small></li>';
      if (statusNode) statusNode.textContent = `新聞資料契約不完整｜發布版本 ${state.manifest?.release_id || "相容快取"}`;
      if (retry) retry.hidden = false;
      continue;
    }
    const funnel = intelligence?.scan_summary || {};
    const hasScanRecord = Number.isInteger(funnel.provider_count)
      && funnel.provider_count >= 0
      && Number.isInteger(funnel.final_public_count)
      && funnel.final_public_count >= 0;
    const hasCompleteZeroScan = hasScanRecord
      && funnel.final_public_count === 0
      && Number.isInteger(funnel.successful_provider_count)
      && funnel.successful_provider_count > 0
      && Number.isInteger(funnel.failed_provider_count)
      && funnel.failed_provider_count === 0
      && intelligence?.collection_state === "no_event";
    let baseStatus = "來源核對資料未提供";
    if (!stories.length && !hasCompleteZeroScan) {
      const partial = ["degraded", "source_failed"].includes(String(intelligence?.collection_state || ""))
        ? newsEmptyState(health, intelligence)
        : { title: "新聞來源紀錄未取得", detail: "本輪來源未全部完成核對，不能確認零候選。" };
      list.innerHTML = `<li class="empty news-empty-state"><strong>${escapeHtml(partial.title)}</strong><small>${escapeHtml(partial.detail)}</small></li>`;
      baseStatus = `${partial.title}；不能判定本輪零候選。`;
    } else {
      renderNewsList(listId, stories, registry, health, intelligence);
      baseStatus = statusNode?.textContent || baseStatus;
    }
    if (statusNode) {
      const version = state.manifest?.release_id || news.release_id || "舊版已核實資料";
      const updated = intelligence?.checked_at || news.generated_at || news.checked_at || "";
      const cacheNote = state.status === "cached" ? "最後已核實版本" : "最新已核實版本";
      const errorNote = state.message || "";
      const exclusions = Object.entries(intelligence?.exclusion_reasons || {}).slice(0, 5)
        .map(([reason, count]) => `${reason} ${Number(count) || 0}`).join("、");
      const exclusionNote = exclusions ? `排除原因 ${exclusions}` : "";
      const sourceNote = sourceHealth.filter((row) => row?.market === market || String(row?.key || "").startsWith(`news_${market}_`))
        .slice(0, 6).map((row) => `${row.provider || row.key || "來源"}:${row.status || "unknown"}${row.error_stage ? `/${row.error_stage}` : ""}${row.http_status ? `/HTTP ${row.http_status}` : ""}`)
        .join("、");
      const countNote = Number.isInteger(funnel.final_public_count) && funnel.final_public_count >= 0
        ? `選用 ${Number(funnel.final_public_count)} 則／本輪日期合格 ${Number(funnel.date_eligible_current ?? funnel.current_eligible ?? 0)} 則／日期排除 ${Number(funnel.date_excluded_current ?? 0)} 則`
        : "";
      statusNode.textContent = [baseStatus, `${cacheNote} ${version}`, updated ? `掃描／資料時間 ${updated}` : "資料時間未提供", countNote, exclusionNote, sourceNote, errorNote].filter(Boolean).join("｜");
    }
    if (retry) retry.hidden = state.status === "verified";
  }
};

const stableEventKeys = (item) => {
  if (!item || typeof item !== "object") return [];
  const values = [
    item.canonical_event_key, item.event_key, item.event_cluster_key,
    item.notification_id, item.observation_id, item.item_id,
    ...(Array.isArray(item.source_event_keys) ? item.source_event_keys : []),
  ];
  return [...new Set(values.map((value) => String(value || "").trim()).filter(Boolean))];
};

const eventKeysOverlap = (left, right) => {
  const known = new Set(stableEventKeys(right));
  return stableEventKeys(left).some((key) => known.has(key));
};

const briefingDisplayRows = (events, briefing) => {
  const items = Array.isArray(events?.items) ? events.items.filter((item) => item && typeof item === "object") : [];
  const primary = briefing?.primary_theme && typeof briefing.primary_theme === "object"
    ? briefing.primary_theme : items[0] || null;
  const primaryKeys = new Set(stableEventKeys(primary));
  const configured = Array.isArray(briefing?.secondary_signals) ? briefing.secondary_signals : [];
  // An explicit release projection owns the visible event set.  An empty
  // secondary_signals array therefore means “no secondary signals”, not
  // “fall back to the raw event stream”, which would reintroduce the primary
  // event in the sync list and external-information section.
  const hasProjection = Boolean(briefing && typeof briefing === "object"
    && (Object.prototype.hasOwnProperty.call(briefing, "primary_theme")
      || Object.prototype.hasOwnProperty.call(briefing, "secondary_signals")
      || Object.prototype.hasOwnProperty.call(briefing, "displayed_event_keys")));
  const candidates = hasProjection ? configured : items.slice(1);
  const rows = [];
  const seen = new Set(primaryKeys);
  for (const item of candidates) {
    if (!item || eventKeysOverlap(item, primary)) continue;
    const keys = stableEventKeys(item);
    const key = keys[0] || String(item.what_happened || item.event || item.title || "").trim();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    rows.push(item);
    if (rows.length >= 3) break;
  }
  return { primary, rows };
};

const displayedEventKeys = (snapshot) => {
  const briefing = snapshot?.briefing;
  const hasReleaseProjection = Boolean(
    briefing && typeof briefing === "object"
      && (briefing.primary_theme && typeof briefing.primary_theme === "object"
        || Array.isArray(briefing.displayed_event_keys)
        || Array.isArray(briefing.secondary_signals)),
  );
  // A legacy snapshot without the shared projection has no safe ownership
  // boundary to apply across sections.  Keep its historical external lane
  // visible; new release-bound briefings always carry the explicit set.
  if (!hasReleaseProjection) return [];
  const selected = briefingDisplayRows(snapshot?.events, snapshot?.briefing);
  return [...new Set([
    ...stableEventKeys(selected.primary),
    ...selected.rows.flatMap(stableEventKeys),
    ...(Array.isArray(snapshot?.briefing?.displayed_event_keys) ? snapshot.briefing.displayed_event_keys : []),
  ])];
};

const renderEvents = (events, briefing = null) => {
  setText("event-tag", events?.status || "觀察中");
  const container = document.getElementById("event-list");
  if (!container) return;
  const { primary, rows: secondary } = briefingDisplayRows(events, briefing);
  const validSecondary = secondary.filter((event) => {
    const source = String(event?.source_key || event?.source || event?.content_origin || "").toLowerCase();
    return source !== "financialjuice" || isCanonicalFjSummary(event);
  });
  if (!validSecondary.length) { container.innerHTML = '<li class="empty">目前沒有其他同步市場訊號</li>'; }
  else container.innerHTML = `<li class="signal-list-title">同步市場訊號</li>${validSecondary.map((event) => {
    const source = String(event?.source_key || event?.source || event?.content_origin || "").toLowerCase();
    const title = source === "financialjuice"
      ? canonicalFjSummary(event)
      : event.public_short_message || event.what_happened || event.brief_title || `${event.short_label || "市場訊號"}｜${event.title || event.event || "公開事件"}`;
    return `<li class="signal-card"><b class="${movementClass(title)}">${escapeHtml(title)}</b><small>${escapeHtml(event.source || "公開市場報價")}</small></li>`;
  }).join("")}`;
  const timeline = document.getElementById("event-timeline");
  const timelineList = document.getElementById("event-timeline-list");
  const feedback = document.getElementById("event-feedback");
  if (!timeline || !timelineList || !feedback) return;
  const rows = (events?.items || []).flatMap((event) => {
    const history = Array.isArray(event.lifecycle_history) ? event.lifecycle_history : [];
    return history.map((entry) => ({ ...entry, event_key: entry.event_key || event.event_cluster_key || event.event_key, title: event.brief_title || event.title }));
  }).filter((entry) => entry.event_key && (entry.at || entry.timestamp || entry.created_at));
  if (!rows.length) {
    timeline.hidden = true;
    timelineList.replaceChildren();
    feedback.hidden = true;
    feedback.replaceChildren();
    return;
  }
  timelineList.innerHTML = rows.slice(-8).reverse().map((entry) => `<li><time>${escapeHtml(traceTime(entry.at || entry.timestamp || entry.created_at) || "時間暫時無法取得")}</time><b>${escapeHtml(entry.state || entry.lifecycle_state || "事件更新")}</b><span>${escapeHtml(entry.reason || entry.note || entry.title || "公開事件狀態更新")}</span></li>`).join("");
  const eventKey = rows[0].event_key;
  feedback.innerHTML = `<span>這則事件對你有幫助嗎？</span><div role="group" aria-label="事件回饋"><button type="button" data-event-feedback="correct" data-event-key="${escapeHtml(eventKey)}">正確</button><button type="button" data-event-feedback="irrelevant" data-event-key="${escapeHtml(eventKey)}">不相關</button><button type="button" data-event-feedback="duplicate" data-event-key="${escapeHtml(eventKey)}">重複</button><button type="button" data-event-feedback="too_late" data-event-key="${escapeHtml(eventKey)}">太晚通知</button></div><small>回饋僅供品質檢視，不會自動修改警報門檻。</small>`;
  timeline.hidden = false;
  feedback.hidden = false;
};

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-event-feedback]");
  if (!button) return;
  const key = button.dataset.eventKey;
  const label = button.dataset.eventFeedback;
  if (!key || !label) return;
  const payload = { event_key: key, label, release_id: window.marketSnapshot?.release_id || null, snapshot_id: window.marketSnapshot?.snapshot_id || null };
  const endpoint = String(window.PRSTK_FEEDBACK_ENDPOINT || "").trim();
  try {
    if (endpoint) {
      const response = await fetch(endpoint, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      if (!response.ok) throw new Error("feedback rejected");
    } else {
      const pending = JSON.parse(window.localStorage?.getItem("prstk_event_feedback") || "[]");
      pending.push(payload);
      window.localStorage?.setItem("prstk_event_feedback", JSON.stringify(pending.slice(-100)));
    }
    button.parentElement.querySelectorAll("button").forEach((item) => { item.disabled = true; });
    button.parentElement.insertAdjacentHTML("afterend", `<small class="feedback-confirmed">已記錄${endpoint ? "並送出" : "於本機待同步"}，不會自動修改政策。</small>`);
  } catch (_) {
    button.insertAdjacentText("afterend", "（暫時無法送出）");
  }
});

const renderSourceHealth = (health, snapshot = {}) => {
  const card = document.getElementById("source-health");
  const summary = document.getElementById("source-health-summary");
  const event = document.getElementById("source-health-event");
  const list = document.getElementById("source-health-list");
  if (!summary || !event || !list) return;
  if (!health?.sources || !health?.event_scan) {
    const observedAt = traceTime(snapshot.generated_at);
    summary.textContent = "等待下一輪健康檢查";
    event.textContent = "此市場快照建立於健康狀態欄位上線前；下一次資料刷新將顯示各來源狀態。";
    event.dataset.status = "partial";
    list.innerHTML = `<li><span><b>目前市場快照</b><small>${escapeHtml(observedAt || "時間暫時無法取得")}</small></span><em class="source-status partial">待刷新</em></li>`;
    if (card) card.open = false;
    return;
  }
  const degradedStates = ["critical", "critical_gap", "failed", "degraded_with_fallback", "fallback_active", "partial", "data_gap", "stale", "configuration_missing", "configuration_required"];
  const visibleSources = health.sources.filter((source) => source && source.disabled !== true && source.status !== "disabled");
  const sourceState = (source) => source.semantic_state || source.state || source.status;
  // The backend emits the canonical semantic gap count.  Older snapshots may
  // not have it, so retain a deterministic compatibility fallback; current
  // releases must never derive a second, divergent investor count in the UI.
  const declaredMissing = Number(health.missing_source_count);
  const missing = Number.isFinite(declaredMissing) && declaredMissing >= 0
    ? Math.trunc(declaredMissing)
    : visibleSources.filter((source) => degradedStates.includes(sourceState(source))).length;
  const declaredRuntimeFailure = Number(health.runtime_failure_count);
  const critical = visibleSources.filter((source) => ["critical", "critical_gap", "failed", "configuration_missing", "configuration_required"].includes(sourceState(source))).length;
  // Keep optional credential gaps in engineering rows, but show investors the
  // canonical runtime degradation count rather than implying an outage for
  // an unconfigured enrichment provider.
  const displayedMissing = Number.isFinite(declaredRuntimeFailure) && declaredRuntimeFailure >= 0
    ? Math.trunc(declaredRuntimeFailure) : missing;
  const pending = Number(health.pending_event_count || health.monitor_health?.pending_count || 0);
  const aggregate = health.investor_status || (missing === 0 ? "資料正常" : critical > 0 ? "核心資料不足" : "部分資料降級");
  summary.textContent = `${aggregate}${displayedMissing ? `｜${displayedMissing} 個來源有資料缺口` : ""}`;
  if (pending) summary.textContent += `｜${pending} 個事件待核對`;
  const scan = health.event_scan;
  const scanState = scan.state || scan.status || "unknown";
  // Normalize legacy/backend aliases in one place so an empty successful
  // scan can never be presented as a failed source (or vice versa).
  const sourceHealthStateLabel = (state) => {
    const normalized = String(state || "").trim().toLowerCase();
    if (["scan_failed", "failed", "failure", "error"].includes(normalized)) return "掃描失敗";
    if (["no_events", "no_event", "no_new_content", "empty", "none"].includes(normalized)) return "本輪無事件";
    if (["scanning", "running", "in_progress"].includes(normalized)) return "掃描中";
    if (["healthy", "ok", "complete", "completed"].includes(normalized)) return "本輪已掃描";
    return "狀態待確認";
  };
  const scanStateLabel = sourceHealthStateLabel(scanState);
  const observation = health.observability || health.slo || health.monitor_health || {};
  const history = observation.history && typeof observation.history === "object" ? observation.history : null;
  const historyWindow = (key) => history && history.windows && history.windows[key] && typeof history.windows[key] === "object"
    ? history.windows[key] : null;
  const historyParts = [];
  ["24h", "7d"].forEach((key) => {
    const metric = historyWindow(key);
    if (!metric || !Number.isFinite(Number(metric.sample_count))) return;
    const label = key === "24h" ? "24 小時" : "7 日";
    const success = Number.isFinite(Number(metric.success_rate)) ? `成功率 ${Number(metric.success_rate).toFixed(1)}%` : "成功率待定";
    historyParts.push(`${label} ${success}／失敗 ${Number(metric.failure_count) || 0}／無事件 ${Number(metric.no_event_count) || 0}`);
  });
  const healthMetricParts = [
    Number.isFinite(Number(observation.success_rate)) ? `成功率 ${Number(observation.success_rate).toFixed(1)}%` : "",
    Number.isFinite(Number(observation.no_event_count)) ? `無事件 ${Number(observation.no_event_count)} 個` : "",
    Number.isFinite(Number(observation.failure_count)) ? `掃描失敗 ${Number(observation.failure_count)} 個` : "",
    Number.isFinite(Number(observation.crosscheck_rate)) ? `核對率 ${Number(observation.crosscheck_rate).toFixed(1)}%` : "",
    Number.isFinite(Number(observation.stale_count)) ? `快取 ${Number(observation.stale_count)} 筆` : "",
    historyParts.length ? `歷史：${historyParts.join("；")}` : "",
  ].filter(Boolean).join("｜");
  event.textContent = `${scan.label || "事件掃描"}｜${scanStateLabel}${scan.detail ? `｜${scan.detail}` : ""}${healthMetricParts ? `｜${healthMetricParts}` : ""}`;
  event.dataset.status = scan.status || "partial";
  list.innerHTML = visibleSources.map((source) => {
    // Use the canonical semantic state for both the aggregate count and the
    // row label; legacy state/status fields are only compatibility fallbacks.
    const state = source.semantic_state || source.state || source.status;
    // Keep the legacy status spelling for older snapshots and source-health
    // fixtures (source.status === "warming" ? "建檔中").
    const normalizedState = String(state || "").toLowerCase();
    const status = state === "healthy" ? "正常" : ["no_event", "no_events", "no_new_content", "empty", "none"].includes(normalizedState) ? "無事件" : ["not_checked", "not_scanned", "not_checked_yet"].includes(normalizedState) ? "尚未檢查" : state === "warming" ? "建檔中" : state === "pending_confirmation" || state === "pending" ? "待核對" : state === "configuration_missing" || state === "configuration_required" ? "需設定" : state === "optional_degraded" ? "選配降級" : state === "degraded_with_fallback" || state === "fallback_active" ? "備援可用" : state === "secondary_unavailable" ? "第二來源不可用" : state === "stale" ? "使用快取" : ["failed", "scan_failed", "failure", "error", "provider_failed", "parse_failed"].includes(normalizedState) ? "掃描失敗" : "資料缺口";
    const pendingReasons = source.status === "pending" && source.pending_reasons && typeof source.pending_reasons === "object"
      ? Object.entries(source.pending_reasons).filter(([, count]) => Number(count) > 0).map(([reason, count]) => {
        const labels = {
          waiting_second_trusted_source: "等待第二來源：尚未有第二個可信新聞網域核對",
          waiting_shared_entity_action: "等待共同實體／動作：來源尚未指向同一事件",
          waiting_market_sync_for_warning: "等待市場同步：相關價格或波動尚未確認",
        };
        return `${labels[reason] || `待核對：${reason}`}（${Number(count)} 個候選）`;
      }).join("；") : "";
    const fallbackPendingReason = source.status === "pending" && !pendingReasons
      ? (source.market_sync_status === "confirmed"
        ? `等待第二來源：尚未有第二個可信新聞網域核對（${Number(source.pending_count || 0)} 個候選）`
        : `等待市場同步：相關價格或波動尚未確認（${Number(source.pending_count || 0)} 個候選）`)
      : "";
    const issue = pendingReasons || fallbackPendingReason || (Array.isArray(source.issues) && source.issues.length ? source.issues.join("；") : "本輪可用");
    let provenance = "";
    if (source.status === "pending" && (source.checked_at || source.source_url)) {
      let domain = "公開來源";
      try { domain = new URL(String(source.source_url || "")).hostname || domain; } catch (_) { /* keep generic label */ }
      const checkedAt = traceTime(source.checked_at) || "時間暫時無法取得";
      provenance = `來源 ${domain}｜核對 ${checkedAt}`;
    }
    const candidateNote = source.key === "research" && source.candidate_state
      ? source.candidate_state === "no_candidates"
        ? "本輪無符合門檻候選"
        : `候選 ${source.candidate_count ?? 0} 檔｜正式 ${source.formal_candidates ?? 0} 檔｜觀察 ${source.observation_candidates ?? 0} 檔`
      : "";
    const sourceCount = Array.isArray(source.source_urls) ? source.source_urls.length : 0;
    const freshness = [];
    if (sourceCount) freshness.push(`端點 ${sourceCount} 個`);
    if (Number.isFinite(Number(source.item_count))) freshness.push(`資料 ${Number(source.item_count)} 筆`);
    if (source.last_success_at) freshness.push(`最近成功 ${traceTime(source.last_success_at)}`);
    if (Number.isFinite(Number(source.latency_ms))) freshness.push(`延遲 ${Math.round(Number(source.latency_ms))} ms`);
    const quality = [
      Number.isFinite(Number(source.success_rate)) ? `成功率 ${Number(source.success_rate).toFixed(1)}%` : "",
      Number.isFinite(Number(source.consecutive_failures)) ? `連續失敗 ${Number(source.consecutive_failures)} 次` : "",
      Number.isFinite(Number(source.crosscheck_rate)) ? `核對率 ${Number(source.crosscheck_rate).toFixed(1)}%` : "",
    ].filter(Boolean).join("｜");
    const providerSummary = Array.isArray(source.provider_results)
      ? source.provider_results.map((item) => `${item.provider} ${item.status === "healthy" ? "本輪有回應／有效" : item.status === "degraded_with_fallback" ? "備援成功" : "本輪不可用"}`).join("；")
      : "";
    const external = source.key === "external_financialjuice" && source.observability && typeof source.observability === "object"
      ? [
        source.observability.last_received_at ? `最近收到 ${traceTime(source.observability.last_received_at)}` : "",
        Number.isFinite(Number(source.observability.qualifying_item_count)) ? `>=9 ${Number(source.observability.qualifying_item_count)} 筆` : "",
        Number.isFinite(Number(source.observability.pending_cluster_count)) ? `待核對群組 ${Number(source.observability.pending_cluster_count)}` : "",
        Number.isFinite(Number(source.observability.parser_error_count)) ? `解析失敗 ${Number(source.observability.parser_error_count)} 筆` : "",
        source.observability.last_notification_decision === "eligible" ? "通知資格：已具備" : source.observability.last_notification_decision === "pending_confirmation" ? "通知資格：待核對" : "",
      ].filter(Boolean).join("｜") : "";
    const creator = String(source.key || "").startsWith("creator_") && source.observability && typeof source.observability === "object"
      ? [
        Number.isFinite(Number(source.observability.observations)) ? `觀測 ${Number(source.observability.observations)} 筆` : "",
        source.observability.last_parsed_at ? `最近解析 ${traceTime(source.observability.last_parsed_at)}` : "",
        Number.isFinite(Number(source.observability.parser_error_count)) ? `解析失敗 ${Number(source.observability.parser_error_count)} 筆` : "",
        source.observability.last_delivery_at ? `最近送達 ${traceTime(source.observability.last_delivery_at)}` : "",
      ].filter(Boolean).join("｜") : "";
    const importanceGte9At = source.observability && typeof source.observability === "object"
      ? source.observability.last_importance_gte_9_at
        || source.observability.last_importance_ge9_at
        || source.observability.last_importance_ge8_at
        || source.observability.last_importance_gte_8_at
      : "";
    const lineage = source.observability && typeof source.observability === "object"
      ? [
        source.observability.morning_batch_state ? `晨批 ${source.observability.morning_batch_state}` : "",
        source.observability.morning_batch_key ? `批次 ${source.observability.morning_batch_key}` : "",
        Number.isFinite(Number(source.observability.daily_coverage_count)) ? `日覆蓋 ${Number(source.observability.daily_coverage_count)} 筆` : "",
        source.observability.last_snapshot_id ? `快照 ${source.observability.last_snapshot_id}` : "",
        source.observability.last_observation_id ? `觀測 ${source.observability.last_observation_id}` : "",
        source.observability.last_telegram_delivery_status ? `Telegram ${source.observability.last_telegram_delivery_status}` : "",
        importanceGte9At ? `>=9 最近 ${traceTime(importanceGte9At)}` : "",
      ].filter(Boolean).join("｜") : "";
    const detail = [issue, candidateNote, providerSummary, provenance, quality, freshness.join("｜"), external, creator, lineage].filter(Boolean).join("｜");
    return `<li><span><b>${escapeHtml(source.label || source.key)}</b><small>${escapeHtml(detail)}</small></span><em class="source-status ${escapeHtml(state || "partial")}">${status}</em></li>`;
  }).join("");
  if (card) card.open = false;
};

const renderBriefing = (briefing, generatedAt) => {
  const report = briefing || {};
  // Render the digest primary theme once, then keep the six fixed market
  // columns as the detailed coverage.  Dynamic themes are supporting data,
  // not a replacement for those columns.
  const primaryTheme = report.primary_theme && typeof report.primary_theme === "object"
    ? report.primary_theme
    : Array.isArray(report.themes) && report.themes[0] && typeof report.themes[0] === "object"
      ? report.themes[0] : null;
  const primaryObservations = primaryTheme && Object.keys(primaryTheme).length ? [{
    title: primaryTheme.title || "本次重點主題",
    event: primaryTheme.what_happened || "公開資料已核對。",
    importance: primaryTheme.why_important || "持續核對公開資料。",
    market_impact: primaryTheme.market_implication || "尚無足夠資料判定跨市場連動。",
    watch: primaryTheme.stock_observation || "持續觀察後續市場資料。",
    source_note: (primaryTheme.source_evidence || primaryTheme.evidence || [])
      .map((item) => item.source || item.source_key).filter(Boolean).join("；"),
  }] : [];
  const fixedObservations = Array.isArray(report.observations) ? report.observations : [];
  const reportLabels = {
    morning: "晨報",
    pre_open: "台股盤前",
    intraday: "台股盤中",
    midday: "台股午盤",
    afternoon: "台股收盤前",
    post_close: "台股盤後",
    us_premarket: "美股盤前",
    us_open: "美股開盤",
  };
  const reportLabel = reportLabels[String(report.slot || "").trim()];
  // Report label shown once in hero; keep generic section title here.
  const displayTime = generatedAt ? new Date(generatedAt).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "公開資料更新中";
  // A routine slot is stale once the next fixed anchor has passed; say so
  // instead of presenting e.g. the 08:45 pre-open card all evening.
  const anchorMinutes = { morning: 360, pre_open: 525, post_close: 860, us_premarket: 1260 };
  const slotMinute = anchorMinutes[String(report.slot || "").trim()];
  let staleNote = "";
  if (generatedAt && slotMinute !== undefined) {
    const gen = new Date(generatedAt);
    const nowTaipei = new Date(new Date().toLocaleString("en-US", { timeZone: "Asia/Taipei" }));
    const genTaipei = new Date(gen.toLocaleString("en-US", { timeZone: "Asia/Taipei" }));
    const nextAnchor = Math.min(...Object.values(anchorMinutes).filter((m) => m > slotMinute), 1440);
    const minutesNow = nowTaipei.getHours() * 60 + nowTaipei.getMinutes();
    if (genTaipei.toDateString() !== nowTaipei.toDateString() || minutesNow >= nextAnchor) {
      staleNote = "｜已過期，等待下一時段更新";
    }
  }
  // Card update time removed: the page header already shows it.
  setText("briefing-time", staleNote.replace(/^｜/, ""));
  const routineSlots = new Set(["morning", "pre_open", "post_close", "us_premarket"]);
  const isRoutine = routineSlots.has(String(report.slot || ""));
  const session = report.session_news_summary;
  const reportSummary = report.report_summary || session?.report_summary || null;
  const sameIdentity = (item) => {
    if (!item || typeof item !== "object") return false;
    return (!item.release_id || !report.release_id || String(item.release_id) === String(report.release_id))
      && (!item.snapshot_id || !report.snapshot_id || String(item.snapshot_id) === String(report.snapshot_id));
  };
  const legacySummaryText = () => {
    if (!sameIdentity(session)) return "";
    const raw = Array.isArray(session.summary_sentences)
      ? session.summary_sentences
      : [String(session.summary || "")];
    const safe = raw.map((item) => String(item || "").trim()).filter((item) => item
      && !/有效因子不足|暫不把新聞|價格參考|來源未提供可核實中文摘要|行情資料不足|資料不足，暫/.test(item));
    const text = safe.join(" ");
    return text && text.length <= 420 ? text : "";
  };
  const storedSummaryText = reportSummary && sameIdentity(reportSummary)
    && reportSummary.schema_version === "report-summary-v1"
    ? String(reportSummary.text || "").trim() : "";
  const summaryText = isRoutine
    ? (storedSummaryText && storedSummaryText.length <= 420 ? storedSummaryText : legacySummaryText())
    : "";
  const routineSummaryMarkup = isRoutine
    ? `<p class="briefing-report-summary"><b>總結</b>｜${escapeHtml(summaryText || "目前沒有可核實的新聞或行情，總結暫未生成。")}</p>`
    : "";
  const sessionNewsEvidenceMarkup = (() => {
    if (!isRoutine || !sameIdentity(session)) return "";
    const title = String(session.headline || "").trim();
    const source = String(session.source || "").trim();
    const published = session.published_at ? traceTime(session.published_at) : "";
    const sourceUrl = safeHttpsUrl(session.source_url);
    if (!title && !source && !published && !sourceUrl) return "";
    const details = [
      session.reference_label,
      session.target_session_date ? `目標交易日 ${session.target_session_date}` : "",
      title,
      source,
      published,
    ].filter(Boolean).join("｜");
    const link = sourceUrl
      ? `<li><a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">查看原文</a></li>` : "";
    return `<details class="briefing-evidence briefing-news-evidence"><summary>新聞依據</summary><ul><li>${escapeHtml(details || "本時段新聞來源")}</li>${link}</ul></details>`;
  })();
  const overview = document.getElementById("briefing-overview");
  if (overview) {
    overview.replaceChildren();
    const addOverviewText = (tag, className, value) => {
      const node = document.createElement(tag);
      node.className = className;
      node.textContent = String(value || "");
      overview.append(node);
      return node;
    };
    if (isRoutine) overview.append(document.createRange().createContextualFragment(routineSummaryMarkup));
    else addOverviewText("p", "briefing-overview-base",
      report.assessment_summary || report.overview || "本次以公開市場報價、官方事件與風險資料整理市場脈絡。");
  }
  const correlation = document.getElementById("briefing-correlation");
  if (correlation) {
    correlation.replaceChildren();
    const values = [
      ["觀測 ID", report.observation_id],
      ["報告 Trace ID", report.trace_id],
      ["快照 ID", report.snapshot_id],
    ].filter(([, value]) => value);
    values.forEach(([label, value]) => {
      const item = document.createElement("span");
      item.textContent = `${label}：${value}`;
      correlation.append(item);
    });
    correlation.hidden = correlation.childElementCount === 0;
  }
  const intelligenceContent = document.getElementById("briefing-intelligence-content");
  const context = report.intelligence;
  if (intelligenceContent) {
    if (!context || typeof context !== "object") {
      if (intelligenceContent) intelligenceContent.innerHTML = '<p class="empty">本輪市場情報證據暫時無法取得。</p>';
    } else {
      const regime = context.market_regime || {};
      const contagion = context.contagion || {};
      const gate = context.advice_gate_detail || {};
      const surprise = context.macro_surprise || {};
      const impactPaths = Array.isArray(context.market_impact_graph?.paths) ? context.market_impact_graph.paths : [];
      const factors = Object.entries(regime.factor_contributions || {})
        .map(([name, value]) => `${name} ${Number(value).toFixed(2)}`)
        .join("、") || "目前沒有足夠因子";
      const signals = (contagion.confirmed_signals || []).join("、") || "尚未確認跨資產同步";
      const blocking = (gate.blocking_reasons || []).join("、") || "研究閘門已通過（仍不構成交易指令）";
      const scenarios = (context.stress_scenarios || []).slice(0, 3).map((item) => {
        const effect = Number(item.estimated_weighted_effect || 0).toFixed(2);
        return `<li><b>${escapeHtml(item.scenario || "情境")}</b><span>非預測情境｜加權影響 ${escapeHtml(effect)}%</span></li>`;
      }).join("");
      const pathText = impactPaths.length
        ? impactPaths.slice(0, 3).map((path) => `${path.key || "傳導路徑"}｜${path.market_sync ? "已有市場同步" : "等待市場證據"}`).join("；")
        : "尚無符合事件的傳導路徑";
      const externalRisk = context.external_event_risk || {};
      const unifiedEvents = Array.isArray(externalRisk.unified_events) ? externalRisk.unified_events : [];
      const unifiedText = unifiedEvents.slice(0, 3).map((item) => {
        const state = item.lifecycle_state || "pending_confirmation";
        const reasons = Array.isArray(item.pending_reasons) && item.pending_reasons.length
          ? item.pending_reasons.join("、")
          : "證據已完成核對";
        return `${state}｜${reasons}`;
      }).join("；") || "本輪沒有外部事件候選";
      const surpriseText = surprise.status === "insufficient_evidence"
        ? "總經驚喜：缺少預期值或實際值，證據不足"
        : `總經驚喜：${surprise.status}｜實際 ${surprise.actual ?? "—"}／預期 ${surprise.expected ?? "—"}`;
      const reaction = surprise.market_reaction || {};
      const reactionQuotes = Array.isArray(reaction.quotes) ? reaction.quotes : [];
      const reactionText = reaction.status === "observed_only"
        ? `已觀測 ${reactionQuotes.length} 筆價格反應，尚未確認方向`
        : "本輪沒有可用的事件後市場報價";
      if (intelligenceContent) intelligenceContent.innerHTML = `<p><b>市場狀態：</b>${escapeHtml(regime.regime || "資料不足")}｜分數 ${escapeHtml(String(regime.score ?? "—"))}</p><p><b>因子：</b>${escapeHtml(factors)}</p><p><b>跨資產核對：</b>${escapeHtml(contagion.status || "資料不足")}｜${escapeHtml(signals)}</p><p><b>傳導路徑：</b>${escapeHtml(pathText)}</p><p><b>外部事件證據：</b>${escapeHtml(unifiedText)}</p><p><b>${escapeHtml(surpriseText)}</b>（不單獨推定市場方向）</p><p><b>市場第一反應：</b>${escapeHtml(reactionText)}｜${escapeHtml(reaction.reason || "")}</p><p><b>建議閘門：</b>${escapeHtml(context.advice_gate || "observation_only")}｜${escapeHtml(blocking)}</p>${scenarios ? `<ul class="briefing-stress-list"><li class="briefing-stress-heading">壓力情境（非預測）</li>${scenarios}</ul>` : ""}<small>資料不足時維持觀察，不產生買進／賣出指令。</small>`;
    }
  }
  const paperContent = document.getElementById("briefing-paper-content");
  if (paperContent) {
    const tracker = report.paper_portfolio;
    if (!tracker || typeof tracker !== "object") {
      paperContent.innerHTML = '<p class="empty">本輪紙上研究追蹤資料暫時無法取得。</p>';
    } else {
      const records = Array.isArray(tracker.records) ? tracker.records : [];
      const tracking = tracker.tracking || {};
      const state = tracker.state === "available" ? "可追蹤" : "僅觀察／等待有效回測與報價";
      const rows = records.slice(0, 5).map((item) => {
        const horizons = item.horizons || {};
        return `<li><b>${escapeHtml(item.ticker || "—")}</b>｜${escapeHtml(item.strategy || "研究觀察")}｜5日 ${escapeHtml(String(horizons["5d"] ?? "待完成"))}%｜20日 ${escapeHtml(String(horizons["20d"] ?? "待完成"))}%｜60日 ${escapeHtml(String(horizons["60d"] ?? "待完成"))}%</li>`;
      }).join("");
      paperContent.innerHTML = `<p><b>狀態：</b>${escapeHtml(state)}</p><p><b>追蹤進度：</b>${escapeHtml(String(tracking.completed_horizon_count ?? 0))} 個期限已完成</p>${rows ? `<ul>${rows}</ul>` : '<p class="empty">目前沒有符合紙上追蹤條件的研究候選。</p>'}<small>僅為公開資料的紙上研究觀察，不代表實際持倉或交易績效。</small>`;
    }
  }
  const container = document.getElementById("briefing-observations");
  if (!container) return;
  const morningAnalysis = report.morning_analysis && typeof report.morning_analysis === "object"
    ? report.morning_analysis : null;
  const marketProjection = morningAnalysis?.market_card_projection;
  const projectionCards = Array.isArray(marketProjection?.cards) ? marketProjection.cards : null;
  const morningSections = (projectionCards || (Array.isArray(morningAnalysis?.sections) ? morningAnalysis.sections : []))
    .filter((item) => item && typeof item === "object");
  if (morningSections.length) {
    const confidenceLabel = (value) => ({ high: "高", medium: "中", low: "低" }[String(value || "").toLowerCase()] || String(value || "低"));
    const evidenceTime = (item) => String(
      item?.observed_date || item?.data_as_of || item?.quote_date || item?.quote_time
      || item?.published_at || item?.source_published_at || ""
    ).slice(0, 19).replace("T", " ");
    const rawEvidenceSource = (item) => String(
      item?.source_label || item?.source_name || item?.source || item?.quote_source
      || item?.source_domain || "公開資料"
    ).trim();
    const evidenceSource = (item) => {
      const raw = rawEvidenceSource(item);
      const lower = raw.toLowerCase();
      if (lower.includes("twse")) return "TWSE";
      if (lower.includes("tpex")) return "TPEx";
      if (lower.includes("taifex")) return "TAIFEX";
      if (lower.includes("yahoo")) return "Yahoo";
      if (lower.includes("stooq")) return "Stooq";
      if (lower.includes("nasdaq")) return "Nasdaq";
      if (lower.includes("binance")) return "Binance";
      if (lower.includes("coingecko")) return "CoinGecko";
      if (lower.includes("google news")) return "Google News";
      return raw;
    };
    const renderEvidence = (items) => {
      const rows = (Array.isArray(items) ? items : []).filter((item) => item && typeof item === "object").slice(0, 5);
      if (!rows.length) return "";
      const summary = "來源與資料依據";
      const detailRows = rows.map((item) => {
        const identity = String(item.ticker || item.name || item.kind || "資料");
        const source = rawEvidenceSource(item);
        const time = evidenceTime(item);
        const proxy = item.is_proxy === true ? "代理資料" : item.is_proxy === false ? "官方／原始資料" : "";
        const url = String(item.source_url || item.url || "").trim();
        const hasNumber = (value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
        const price = hasNumber(item.price) ? `行情 ${formatNumber(Number(item.price))}` : "";
        const change = hasNumber(item.change) ? `漲跌 ${Number(item.change) > 0 ? "+" : ""}${formatNumber(Number(item.change))} 點` : "";
        const percent = hasNumber(item.change_percent) ? `漲跌幅 ${signedPercent(Number(item.change_percent))}` : "";
        const freshness = String(item.freshness || item.data_status || "").trim();
        const session = String(item.session || "").trim();
        const contract = [item.contract_month, item.contract_basis].filter(Boolean).join("／");
        const delay = item.quote_delayed === true ? "延遲行情" : "";
        const label = [identity, source, time, price, change, percent, freshness, session, contract, delay, proxy].filter(Boolean).join("｜");
        return `<li>${url.startsWith("https://") ? `<a href="${escapeHtml(url)}" target="_blank" rel="noreferrer">${escapeHtml(label)}</a>` : escapeHtml(label)}</li>`;
      }).join("");
      return `<details class="briefing-evidence"><summary>${escapeHtml(summary)}</summary><ul>${detailRows}</ul></details>`;
    };
    const summaryFacts = Array.isArray(report.summary_facts)
      ? report.summary_facts.filter((item) => item && typeof item === "object" && String(item.value || "").trim())
      : [];
    const missingQuoteNames = new Set([
      "加權指數", "櫃買指數", "台積電", "費半", "Nasdaq", "日經225", "韓國綜合",
      "美國10年債殖利率", "美元指數", "美元兌台幣", "WTI油價", "Brent油價", "黃金",
    ]);
    const isMissingQuoteLine = (value) => {
      const text = String(value || "").trim().replace(/[。．.]$/, "");
      return [...missingQuoteNames].some((name) => (
        text === `${name}資料暫時無法取得` || text === `${name}：本輪未取得可核對資料`
      ));
    };
    const cleanQuoteFacts = (facts) => (Array.isArray(facts) ? facts : [])
      .filter((fact) => fact && typeof fact === "object" && !isMissingQuoteLine(fact.text));
    const cleanQuoteLines = (facts) => (Array.isArray(facts) ? facts : [])
      .map((fact) => String(fact || "").trim())
      .filter((fact) => fact && !isMissingQuoteLine(fact));
    const cleanMarketObservation = (value) => String(value || "")
      .split(/[；;]/)
      .map((part) => part.trim())
      .filter((part) => part && !isMissingQuoteLine(part))
      .join("；");
    // One market per line: values join markets with ；, render each part
    // on its own line instead of one crowded run-on line.
    const marketLines = (value) => String(value || "").split(/[；;]/).map((part) => part.trim()).filter(Boolean)
      .map((part) => `<span class="briefing-fact-line">${escapeHtml(part)}</span>`).join("");
    const renderSummaryFacts = () => summaryFacts.slice(0, 2).map((item, index) => {
      const value = item.key === "confidence" ? confidenceLabel(item.raw_value || item.value) : String(item.value || "");
      return `<p class="briefing-fact-row"><b class="briefing-analysis-label"><span class="briefing-analysis-index">${index + 1}.</span>${escapeHtml(String(item.label || "市場資料"))}：</b>${marketLines(value)}</p>`;
    }).join("");
    const renderLabeledValue = (label, value, number) => String(value || "").trim()
      ? `<p><b class="briefing-analysis-label"><span class="briefing-analysis-index">${number}.</span>${escapeHtml(label)}：</b>${marketLines(value)}</p>` : "";
    const renderMorningSection = (item, index) => {
      const facts = Array.isArray(item.facts) ? item.facts : [];
      const structuredFacts = Array.isArray(item.facts_structured) ? item.facts_structured : [];
      const visibleStructuredFacts = cleanQuoteFacts(structuredFacts);
      const visibleFacts = cleanQuoteLines(facts);
      if (item.layout === "us_cash_v2" || item.layout === "us_futures_sox_v2") {
        const renderUsFact = (fact) => {
          const rawPercent = fact?.display_change_percent;
          const movement = quoteMovement(rawPercent);
          return `<p class="morning-analysis-fact ${movement.state}">${rawPercent === null || rawPercent === undefined ? "" : quoteMovementPrefix(rawPercent)}${escapeHtml(String(fact?.text || ""))}</p>`;
        };
        const title = escapeHtml(item.title || "美股市場資訊");
        const takeaway = String(item.takeaway || "").trim();
        const takeawayMarkup = takeaway
          ? `<p class="us-market-takeaway"><b>簡要觀察：</b>${escapeHtml(takeaway)}</p>` : "";
        const evidence = renderEvidence(item.evidence);
        const renderUsRows = (label, facts, className) => {
          if (!facts.length) return "";
          return `<section class="us-market-subgroup ${className}"><h4>${escapeHtml(label)}</h4><div class="us-market-facts">${facts.map(renderUsFact).join("")}</div></section>`;
        };
        if (item.layout === "us_cash_v2") {
          const rows = visibleStructuredFacts.length
            ? `<section class="us-market-subgroup us-market-date-group"><h4>現貨指數</h4><div class="us-market-facts">${visibleStructuredFacts.map(renderUsFact).join("")}</div></section>`
            : '<p class="morning-analysis-fact">本輪未取得可核對資料。</p>';
          return `<article class="morning-analysis-section us-market-card us-market-cash"><div class="morning-analysis-section-heading"><h3>${title}</h3></div>${rows}${takeawayMarkup}${evidence}</article>`;
        }
        const references = Array.isArray(item.reference_facts) ? item.reference_facts : [];
        const supplements = Array.isArray(item.supplementary_facts) ? item.supplementary_facts : [];
        const group = (label, facts, className) => renderUsRows(label, facts, className);
        const body = group(
          "盤前觀測",
          visibleStructuredFacts,
          "us-market-primary",
        ) || '<section class="us-market-subgroup us-market-primary"><h4>盤前觀測</h4><small class="quote-group-status">本輪未取得可核對資料</small><div class="us-market-facts"><p class="morning-analysis-fact">本輪未取得可核對資料。</p></div></section>';
        const groupedBody = body
          + group("期貨參考", references, "us-market-reference")
          + group("半導體參考", supplements, "us-market-sox");
        return `<article class="morning-analysis-section us-market-card us-market-futures"><div class="morning-analysis-section-heading"><h3>${title}</h3></div>${groupedBody}${takeawayMarkup}${evidence}</article>`;
      }
      const renderStructuredFacts = () => visibleStructuredFacts.slice(0, 6).map((fact) => {
        const quote = fact && fact.quote && typeof fact.quote === "object" ? fact.quote : null;
        const rawChange = quote?.change_percent;
        const normalizedChange = rawChange === null || rawChange === undefined || rawChange === "" ? NaN : rawChange;
        const movement = quoteMovement(quote ? normalizedChange : NaN);
        return `<p class="morning-analysis-fact ${movement.state}">${quote ? quoteMovementPrefix(rawChange) : ""}${escapeHtml(String(fact?.text || ""))}</p>`;
      }).join("");
      const factsMarkup = index === 0 && summaryFacts.length
        ? renderSummaryFacts()
        : visibleStructuredFacts.length ? renderStructuredFacts() : visibleFacts.slice(0, 5).map((fact) => `<p class="morning-analysis-fact">${escapeHtml(String(fact))}</p>`).join("");
      if (item.layout === "taiwan_pair_v2" || item.layout === "taiwan_stats_v2") {
        const cardClass = item.layout === "taiwan_pair_v2" ? "taiwan-market-pair" : "taiwan-market-stats";
        const compactFacts = visibleStructuredFacts.length
          ? visibleStructuredFacts.map((fact) => {
            const pairQuote = item.layout === "taiwan_pair_v2";
            const displayChange = pairQuote ? verifiedPairChange(fact) : null;
            const movement = quoteMovement(displayChange);
            const statisticIcons = { turnover: "💰", breadth: "📊", institutions: "🏦" };
            const statisticIcon = item.layout === "taiwan_stats_v2"
              ? (statisticIcons[String(fact?.statistic_kind || "")] || "•")
              : "";
            const prefix = pairQuote && displayChange !== null ? quoteMovementPrefix(displayChange) : statisticIcon;
            const lineClass = pairQuote ? movement.state : "statistic-item";
            return '<p class="morning-analysis-fact ' + lineClass + '">' + prefix + escapeHtml(String(fact?.text || "")) + "</p>";
          }).join("")
          : visibleFacts.map((fact) => '<p class="morning-analysis-fact">' + escapeHtml(String(fact)) + "</p>").join("");
        const takeaway = String(item.takeaway || "").trim();
        const title = escapeHtml(item.title || "台股市場資訊");
        const evidence = renderEvidence(item.evidence);
        const hasStaleFact = visibleStructuredFacts.some((fact) => fact?.display_is_today === false);
        const statusMarkup = item.date_footer && hasStaleFact ? '<p class="taiwan-market-date-footer">' + escapeHtml(String(item.date_footer)) + "</p>" : "";
        const takeawayMarkup = takeaway
          ? '<p class="taiwan-market-takeaway"><b>簡要觀察：</b>' + escapeHtml(takeaway) + "</p>"
          : "";
        return '<article class="morning-analysis-section ' + cardClass + '"><div class="morning-analysis-section-heading"><h3>' + title + '</h3></div>' + statusMarkup + '<div class="taiwan-market-card-facts">' + (compactFacts || '<p class="morning-analysis-fact">本輪未取得可核對資料。</p>') + "</div>" + takeawayMarkup + evidence + "</article>";
      }
      const labeledItems = [
        ["為何重要", item.why_it_matters],
        ["可能傳導", item.transmission],
        ["市場觀察", cleanMarketObservation(item.market_observation)],
        ["下一項催化劑", item.next_catalyst],
      ].filter(([, value]) => String(value || "").trim());
      let nextNumber = index === 0 ? 3 : 1;
      const labeledValues = labeledItems.map(([label, value]) => renderLabeledValue(label, value, nextNumber++)).join("");
      return `<article class="morning-analysis-section"><div class="morning-analysis-section-heading"><h3>${escapeHtml(item.title || "市場判讀")}</h3></div>${factsMarkup}${labeledValues}${renderEvidence(item.evidence)}</article>`;
    };
    const sessionState = String(morningAnalysis.market_session_state || "").trim();
    const sessionMeta = sessionState && sessionState !== "本輪市場時段"
      ? `<div class="morning-analysis-meta">${escapeHtml(sessionState)}</div>` : "";
    // The lower "市場情緒與波動" card is the single sentiment surface for all four report slots.
    const sentimentMarkup = "";
    const systemAnalysis = document.getElementById("briefing-morning-system-analysis");
    if (systemAnalysis) {
      const gapReasonLabels = {
        quote_missing: "缺少行情",
        invalid_or_missing_price: "價格缺少或無效",
        missing_change_percent: "漲跌幅缺少",
        quote_delayed: "行情延遲",
        quote_unusable_freshness: "行情新鮮度不可用",
        invalid_or_missing_change_percent: "漲跌幅缺少或無效",
        quote_unavailable: "行情不可用",
        not_available_this_round: "本輪未取得",
      };
      const formatDataGap = (item) => {
        if (!item || typeof item !== "object") return String(item || "").trim();
        const name = String(item.name || item.ticker || "資料").trim();
        const reason = gapReasonLabels[String(item.reason || "").trim()] || String(item.reason || "資料缺口").trim();
        const status = String(item.data_status || "").trim();
        const observedAt = String(item.observed_at || item.checked_at || "").trim();
        const attemptLabels = {
          not_published: "尚未公布",
          connection_failed: "連線失敗",
          parse_or_contract_mismatch: "解析／契約不符",
          response_parse_failed: "回應解析失敗",
          backup_expired: "備援過期",
          backup_not_found: "無核實備援",
          backup_store_unavailable: "備援帳本不可讀",
          backup_identity_or_contract_mismatch: "備援身份不符",
          backup_source_unverified: "備援來源未核實",
          verified: "來源核實",
        };
        const attempts = Array.isArray(item.source_attempts)
          ? item.source_attempts.map((entry) => attemptLabels[String(entry.outcome || "")] || String(entry.outcome || ""))
            .filter(Boolean).join("、") : "";
        return [name, reason, status && `狀態 ${status}`, observedAt && `時間 ${observedAt}`,
          attempts && `來源檢查 ${attempts}`]
          .filter(Boolean).join("｜");
      };
      const rawGaps = [
        ...(Array.isArray(morningAnalysis.system_analysis?.data_gaps) ? morningAnalysis.system_analysis.data_gaps : []),
        ...(Array.isArray(morningAnalysis.missing_evidence) ? morningAnalysis.missing_evidence : []),
      ];
      const gapKeys = new Set();
      const gaps = rawGaps.map((item) => {
        const formatted = formatDataGap(item);
        const key = item && typeof item === "object"
          ? `name:${item.name || item.ticker || formatted}` : `name:${formatted}`;
        if (!formatted || gapKeys.has(key)) return "";
        gapKeys.add(key);
        return formatted;
      }).filter(Boolean);
      const note = String(morningAnalysis.system_analysis?.note || "").trim();
      const joint = morningAnalysis.system_analysis?.joint_market_signal;
      const jointMarkup = joint && typeof joint === "object"
        ? `<p><b>台美訊號證據：</b>${escapeHtml(String(joint.label || "資料不足，台美狀態待確認"))}｜有效因子 ${escapeHtml(String(joint.valid_factor_count ?? "未知"))}｜${escapeHtml(String(joint.status || "未確認"))}</p>` : "";
      const decisionLabels = {
        notification_candidate: "可進入通知判定",
        no_material_change: "正常無實質變化",
        market_closed: "休市",
        data_insufficient: "資料不足",
        late_schedule: "排程過期",
        contract_error: "排程契約錯誤",
        suppressed: "通知抑制",
      };
      const decisions = Array.isArray(morningAnalysis.system_analysis?.schedule_decisions)
        ? morningAnalysis.system_analysis.schedule_decisions
          .filter((item) => item && typeof item === "object").slice(-4).reverse() : [];
      const scheduleMarkup = decisions.length
        ? `<p><b>最近錨點決策：</b>${decisions.map((item) => {
          const label = decisionLabels[String(item.notification_status || "")] || String(item.notification_status || "未知");
          const slot = String(item.scheduled_slot || item.effective_market_phase || "錨點");
          const date = String(item.slot_date || "");
          const reason = String(item.suppression_reason || (item.delivery_eligible ? "可進入通知判定" : "未取得通知資格"));
          return `${escapeHtml(`${slot}${date ? ` ${date}` : ""}：${label}（${reason}）`)}`;
        }).join("；")}</p>` : "";
      systemAnalysis.innerHTML = gaps.length || note || scheduleMarkup || jointMarkup
        ? `${jointMarkup}${scheduleMarkup}${gaps.length ? `<p><b>資料缺口：</b>${escapeHtml(gaps.join("、"))}</p>` : ""}${note ? `<p>${escapeHtml(note)}</p>` : ""}`
        : '<p class="empty">本輪沒有額外系統分析資料。</p>';
    }
    container.innerHTML = `<div class="morning-analysis">${sessionMeta}${sentimentMarkup}${morningSections.slice(0, 4).map(renderMorningSection).join("")}</div>${sessionNewsEvidenceMarkup}`;
    return;
  }
  const systemAnalysis = document.getElementById("briefing-morning-system-analysis");
  if (systemAnalysis) systemAnalysis.innerHTML = '<p class="empty">本輪沒有新的結構化晨報資料。</p>';
  if (!primaryObservations.length && !fixedObservations.length) { container.innerHTML = '<p class="empty">本次定時報資料暫時無法取得</p>' + sessionNewsEvidenceMarkup; return; }
  const renderObservation = (item) => `<article class="briefing-observation"><h4>${escapeHtml(item.title || "公開市場觀察")}</h4><p><b>事件：</b>${String(item.event || "公開資料更新中。").split(/[；;\n]/).map((part) => part.trim()).filter(Boolean).map((part) => `<span class="briefing-fact-line">${escapeHtml(part)}</span>`).join("")}</p><p><b>為何重要：</b>${escapeHtml(item.importance || "持續核對公開資料。")}</p><p><b>可能連動：</b>${escapeHtml(item.market_impact || "尚無足夠公開資料判定連動。")}</p><p><b>股市觀察：</b>${escapeHtml(item.watch || "觀察後續公開市場報價。")}</p>${item.data_as_of ? `<small class="briefing-source">資料日期：${escapeHtml(String(item.data_as_of).slice(0, 19).replace("T", " "))}</small>` : ""}${item.source_note ? `<small class="briefing-source">${escapeHtml(item.source_note)}</small>` : ""}</article>`;
  const sections = [];
  // The page-top alert card already renders the primary theme's points;
  // repeating them under 本次重點主題 printed the same sentences twice.
  // Only show it here when there are no fixed columns to fill the section.
  if (primaryObservations.length && !fixedObservations.length) sections.push(`<h3 class="briefing-subheading">本次重點主題</h3>${primaryObservations.map(renderObservation).join("")}`);
  if (fixedObservations.length) sections.push(`<h3 class="briefing-subheading">市場固定專欄</h3>${fixedObservations.map(renderObservation).join("")}`);
  container.innerHTML = sections.join("") + sessionNewsEvidenceMarkup;
};


const moveBriefingEvidenceToAnalysis = () => {
  const source = document.getElementById("briefing-observations");
  const destination = document.getElementById("briefing-reference-evidence");
  if (!source || !destination) return;
  destination.replaceChildren();
  const movedDetails = [...source.querySelectorAll(".briefing-evidence")]
    .filter((item) => !item.parentElement?.closest(".briefing-evidence"));
  movedDetails.forEach((item) => destination.append(item));
  const sourceNotes = [...source.querySelectorAll(".briefing-source")];
  const notes = [...new Set(sourceNotes.map((item) => String(item.textContent || "").trim()).filter(Boolean))];
  sourceNotes.forEach((item) => item.remove());
  if (notes.length) {
    const group = document.createElement("details");
    group.className = "briefing-evidence";
    const summary = document.createElement("summary");
    summary.textContent = "摘要、行情與統計資料時間及來源";
    const list = document.createElement("ul");
    notes.forEach((note) => {
      const row = document.createElement("li");
      const parts = note.split(/(https:\/\/[^\s<>"'）)\]}，；、]+)/g);
      parts.forEach((part) => {
        const url = safeHttpsUrl(part);
        if (!url) {
          row.append(document.createTextNode(part));
          return;
        }
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        try { link.textContent = new URL(url).hostname; } catch (_error) { link.textContent = "查看來源"; }
        row.append(link);
      });
      list.append(row);
    });
    group.append(summary, list);
    destination.append(group);
  }
  const section = destination.childElementCount ? document.createElement("section") : null;
  if (section) {
    section.className = "evidence-group";
    const title = document.createElement("h4");
    title.textContent = "報告、行情與新聞依據";
    destination.prepend(section);
    while (destination.children.length > 1) section.append(destination.children[1]);
    section.prepend(title);
  }
  destination.hidden = destination.childElementCount === 0;
};

const renderFixedBriefingColumns = (report) => {
  const container = document.getElementById("briefing-observations");
  const observations = Array.isArray(report?.observations) ? report.observations : [];
  if (!container || !observations.length) return;
  const renderObservation = (item) => `<article class="briefing-observation"><h4>${escapeHtml(item.title || "市場固定專欄")}</h4><p><b>事件：</b>${String(item.event || "公開資料更新中。").split(/[；;\n]/).map((part) => part.trim()).filter(Boolean).map((part) => `<span class="briefing-fact-line">${escapeHtml(part)}</span>`).join("")}</p><p><b>為何重要：</b>${escapeHtml(item.importance || "持續核對公開資料。")}</p><p><b>可能連動：</b>${escapeHtml(item.market_impact || "尚無足夠資料判定連動。")}</p><p><b>股市觀察：</b>${escapeHtml(item.watch || "觀察後續公開市場報價。")}</p>${item.data_as_of ? `<small class="briefing-source">資料日期：${escapeHtml(String(item.data_as_of).slice(0, 19).replace("T", " "))}</small>` : ""}${item.source_note ? `<small class="briefing-source">${escapeHtml(item.source_note)}</small>` : ""}</article>`;
  // Compatibility entry point for older callers.  Replacement rendering is
  // idempotent; the live page renders the primary theme and fixed columns in
  // one pass via renderBriefing.
  container.innerHTML = `<h3 class="briefing-subheading">市場固定專欄</h3>${observations.map(renderObservation).join("")}`;
};

const renderExternalIntelligence = (snapshot, displayedKeys = null) => {
  const content = document.getElementById("external-intelligence-content");
  if (!content) return;
  const effectiveDisplayedKeys = displayedKeys === null
    ? displayedEventKeys(snapshot) : displayedKeys;
  const observations = Array.isArray(snapshot?.external_observations)
    ? snapshot.external_observations
    : Array.isArray(snapshot?.briefing?.external_observations)
      ? snapshot.briefing.external_observations : [];
  const decisions = Array.isArray(snapshot?.financialjuice_priority_decisions)
    ? snapshot.financialjuice_priority_decisions : [];
  const priorityEvents = Array.isArray(snapshot?.financialjuice_priority_events)
    ? snapshot.financialjuice_priority_events : [];
  const displayed = new Set(effectiveDisplayedKeys.map((key) => String(key || "").trim()).filter(Boolean));
  const eventRowKeys = (item) => {
    const source = String(item?.source_key || item?.source || item?.content_origin || "").toLowerCase();
    const notificationKey = String(item?.notification_key || "").trim();
    const keys = stableEventKeys(item);
    if (source === "financialjuice" || notificationKey.toLowerCase().startsWith("financialjuice:")) {
      const summary = canonicalFjSummary(item);
      if (summary) keys.push(`financialjuice:${summary.toLocaleLowerCase()}`);
    }
    if (notificationKey) keys.push(notificationKey);
    const fallback = String(item?.observation_id || item?.item_id || item?.notification_id || "").trim();
    if (fallback) keys.push(fallback);
    return [...new Set(keys.filter(Boolean))];
  };
  const decisionByKey = new Map();
  decisions.forEach((item) => eventRowKeys(item).forEach((key) => decisionByKey.set(key, item)));
  const priorityLabels = {
    eligible: "供應商優先：可通知",
    not_eligible: "供應商優先：未達 8/10",
    already_cluster_notified: "供應商優先：同事件已通知",
  };
  const projectedRows = observations.map((item) => ({
    ...item,
    _priorityDecision: eventRowKeys(item).map((key) => decisionByKey.get(key)).find(Boolean) || null,
  })).filter((item) => {
    const source = String(item?.source_key || item?.source || item?.content_origin || "").toLowerCase();
    const duplicated = eventRowKeys(item).some((key) => displayed.has(key));
    return source === "financialjuice" && isCanonicalFjSummary(item) && !duplicated;
  });
  const rows = [];
  const seenRowKeys = new Set();
  for (const item of projectedRows) {
    const key = eventRowKeys(item)[0] || "";
    if (key && seenRowKeys.has(key)) continue;
    if (key) seenRowKeys.add(key);
    rows.push(item);
  }
  const seen = new Set(rows.flatMap(eventRowKeys));
  // Keep release-projected eligible events visible even when the raw source
  // observation was compacted out of the public snapshot.  This is still the
  // same canonical event lane, not a second notification pipeline.
  for (const event of priorityEvents) {
    if (!isCanonicalFjSummary(event)) continue;
    const keys = eventRowKeys(event);
    if (!keys.length || keys.some((key) => seen.has(key)) || keys.some((key) => displayed.has(key))) continue;
    rows.push({ ...event, _priorityDecision: { notification_status: "eligible" } });
    keys.forEach((key) => seen.add(key));
  }
  if (!rows.length) {
    content.innerHTML = '<p class="empty">本輪沒有可公開顯示的外部快訊；來源無事件與掃描失敗分開記錄。</p>';
    return;
  }
  content.innerHTML = rows.slice(0, 5).map((item) => {
    const source = escapeHtml(item.source || item.content_origin || "外部來源");
    const isFinancialJuice = String(item.source_key || item.source || item.content_origin || "").toLowerCase() === "financialjuice";
    // Consume the canonical semantic projection.  The remaining fallbacks
    // are only for legacy snapshots; parsing and semantic selection stay
    // upstream in the release-bound event projection.
    const semanticEvent = isFinancialJuice
      ? (canonicalFjBody(item) || item.event || item.chinese_translation || "")
      : (item.event || item.chinese_translation || item.title || item.headline || item.original_headline || "外部市場觀察");
    const semanticWhy = item.why_important || item.ai_commentary || item.summary || "目前尚無額外重要性說明，等待後續公開資料核對。";
    const semanticLinkage = item.possible_linkage || item.possible_impact || "尚無足夠公開資料判定連動。";
    const semanticObservation = item.stock_observation || item.watch || "等待官方後續確認，並觀察相關市場是否同步反應。";
    const title = escapeHtml(isFinancialJuice
      ? canonicalFjSummary(item)
      : (item.title || item.headline || item.original_headline || semanticEvent));
    const semanticHtml = `<p><b>事件：</b>${escapeHtml(semanticEvent)}</p><p><b>為何重要：</b>${escapeHtml(semanticWhy)}</p><p><b>可能連動：</b>${escapeHtml(semanticLinkage)}</p><p><b>股市觀察：</b>${escapeHtml(semanticObservation)}</p>`;
    const official = item.official_confirmed === true;
    const synced = item.market_sync_confirmed === true;
    const state = official && synced ? "已核對" : official ? "等待市場同步" : synced ? "等待官方核對" : "等待官方核對／市場同步";
    const priority = item._priorityDecision;
    const priorityStatus = String(priority?.notification_status || "").trim();
    const priorityText = priorityStatus
      ? `${priorityLabels[priorityStatus] || "供應商優先：待核對"}${priority?.notification_reason ? `｜${escapeHtml(priority.notification_reason)}` : ""}`
      : "供應商優先：尚未產生決策";
    const vendorImportance = item.vendor_importance ?? priority?.vendor_importance;
    const prstkRisk = item.prstk_risk?.prstk_risk_level || item.risk_level || "R2";
    const evidenceText = official && synced
      ? "官方與市場同步已核對"
      : official ? "等待市場同步"
        : synced ? "等待官方核對"
          : "等待官方核對／市場同步";
    const evidence = isFinancialJuice
      ? `<small class="external-evidence">來源重要度：${escapeHtml(vendorImportance === null || vendorImportance === undefined || vendorImportance === "" ? "待核對" : `${vendorImportance}/10`)}（不等同 PRStK 風險）｜PRStK Risk：${escapeHtml(prstkRisk)}｜${escapeHtml(evidenceText)}</small>`
      : "";
    const lineage = isFinancialJuice
      ? [
          item.release_id ? `release ${item.release_id}` : "",
          item.snapshot_id ? `snapshot ${item.snapshot_id}` : "",
          item.observation_id ? `observation ${item.observation_id}` : "",
        ].filter(Boolean).join("｜")
      : "";
    const lineageText = lineage ? `<small class="external-lineage">發布鏈：${escapeHtml(lineage)}</small>` : "";
    const timing = isFinancialJuice && (item.published_at || item.fetched_at)
      ? `<small class="external-timing">資料時間：${escapeHtml(traceTime(item.published_at || item.fetched_at))}</small>`
      : "";
    const url = String(item.source_url || "").trim();
    const link = /^https:\/\//.test(url) ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">公開來源</a>` : "";
    return `<article class="external-insight"><h4>${title}</h4><small>${source}｜${state}</small><small>${priorityText}</small>${evidence}${lineageText}${timing}${semanticHtml}${link}</article>`;
  }).join("");
};

const renderLegacyResearchList = (id, items, empty) => {
  const container = document.getElementById(id);
  if (!container) return;
  if (!items?.length) { container.innerHTML = `<li class="empty">${empty}</li>`; return; }
  const structureText = (value) => String(value || "").replace(/[\[\]'\"]/g, "").split(",").map((item) => item.trim()).filter(Boolean).join("、");
  const strategyScore = (item) => {
    if (item.strategy === "price_action") {
      const labels = structureText(item.structure).split("、").filter(Boolean);
      const weights = { "撐壓互換回踩": 50, "雙底右腳確認": 60, "假跌破收復": 70, "訂單塊回踩": 60 };
      const fallback = labels.length ? Math.min(Math.max(...labels.map((label) => weights[label] || 0)) + Math.min((new Set(labels).size - 1) * 10, 30), 100) : null;
      const score = item.score ?? fallback;
      return score === null ? "裸 K相符度 暫時無法取得" : `裸 K相符度 ${Number(score).toFixed(1)} / 100`;
    }
    if (item.score === null || item.score === undefined) return "策略相符度 暫時無法取得";
    if (item.strategy === "resonance") return `共振相符度 ${Number(item.score).toFixed(1)} / 100`;
    if (item.strategy === "value") return `璞玉價值分數 ${Number(item.score).toFixed(0)} / 100`;
    return `動能相符度 ${Number(item.score).toFixed(1)} / 100`;
  };
  container.innerHTML = items.slice(0, 5).map((item) => {
    const valueMetrics = item.strategy === "value" ? `｜ROE ${item.roe === null || item.roe === undefined ? "—" : `${(Number(item.roe) * 100).toFixed(1)}%`}｜本益比 ${item.pe === null || item.pe === undefined ? "—" : Number(item.pe).toFixed(1)}` : "";
    const structure = structureText(item.structure);
    return `<li><span><b>${escapeHtml(item.ticker)}</b><small>${escapeHtml(item.name || item.ticker)}${structure ? `｜${escapeHtml(structure)}` : ""}${valueMetrics}</small></span><span class="risk-value"><small>${escapeHtml(strategyScore(item))}</small></span></li>`;
  }).join("");
};

const researchStructureLabel = (value) => String(value || "").replace(/[\[\]'\"]/g, "").split(",").map((item) => item.trim()).filter(Boolean).join("、");

const researchStrategyLabel = (item) => {
  if (item.strategy === "price_action") return researchStructureLabel(item.structure) || "裸 K 結構觀察";
  if (item.strategy === "momentum") return "動能觀察";
  if (item.strategy === "resonance") return item.status || "三維共振";
  return item.pe === null || item.pe === undefined ? "璞玉價值｜本益比暫時無法取得" : `璞玉價值｜本益比 ${Number(item.pe).toFixed(1)}`;
};

const researchStrategyTags = (item) => {
  if (item.strategy === "price_action") {
    const labels = researchStructureLabel(item.structure).split("、").filter(Boolean);
    return labels.length ? labels : ["裸 K 結構觀察"];
  }
  if (item.strategy === "resonance") {
    const labels = researchStructureLabel(item.conditions_matched).split("、").filter(Boolean);
    return labels.length ? labels : [researchStrategyLabel(item)];
  }
  if (item.strategy === "value") {
    // Keep the six-condition evidence in the release JSON for audit and
    // explainability, but project the public card to one compact strategy
    // label.  Rendering every internal rule as a chip makes the investor view
    // unreadable and leaks implementation taxonomy.
    return ["璞玉價值"];
  }
  return [researchStrategyLabel(item)];
};

const researchScoreParts = (item) => {
  if (item.score === null || item.score === undefined) return { label: "策略分數", value: "暫時無法取得" };
  if (item.strategy === "price_action") return { label: "裸 K 相符度", value: `${Number(item.score).toFixed(1)} / 100` };
  if (item.strategy === "resonance") return { label: item.status || "共振分數", value: `${Number(item.score).toFixed(1)} / 100` };
  if (item.strategy === "value") return { label: "璞玉價值分數", value: `${Number(item.score).toFixed(0)} / 100` };
  return { label: "動能分數", value: `${Number(item.score).toFixed(1)} / 100` };
};

// Research cards remain concise; detailed explainability is available in the
// backend/Creator report and is intentionally not rendered in the public list.
const researchExplainability = () => "";
const researchValueEvidence = (item) => {
  if (item?.strategy !== "value" || item?.quality_rule_version !== "tw_value_total_equity_quality_v3") return "";
  const eps = typeof item.eps_ytd === "number" ? item.eps_ytd.toFixed(2) : "資料不足";
  const quality = typeof item.annualized_quality_ratio === "number"
    ? `${(item.annualized_quality_ratio * 100).toFixed(2)}%`
    : item.current_quality_pass === false ? "不合格" : "資料不足";
  return `<div class="research-quality-evidence"><span>當期基本 EPS ${escapeHtml(eps)}（${item.current_eps_positive === true ? "通過" : "未通過"}）</span><span>年化稅後獲利／期末總權益估算 ${escapeHtml(quality)}（${item.current_quality_pass === true ? "通過" : "未通過"}）</span><span>六項條件 ${escapeHtml(String(item.condition_count || "資料不足"))}</span></div>`;
};

const renderResearchList = (id, items, empty) => {
  const container = document.getElementById(id);
  if (!container) return;
  if (!items?.length) { container.innerHTML = `<li class="empty">${escapeHtml(empty)}</li>`; return; }
  container.innerHTML = items.slice(0, 5).map((item) => {
    const state = item.change_percent > 0 ? "market-up" : item.change_percent < 0 ? "market-down" : "flat";
    const currency = item.market === "taiwan" ? "TWD" : "USD";
    const price = item.close === null || item.close === undefined ? "報價待完整掃描" : `${formatNumber(item.close)} ${currency}`;
    const change = item.change_percent === null || item.change_percent === undefined ? "—" : signedPercent(item.change_percent);
    const tags = researchStrategyTags(item).map((label) => `<span class="strategy-chip">${escapeHtml(label)}</span>`).join("");
    const score = researchScoreParts(item);
    return `<li class="research-item"><div class="research-item-top"><div class="research-identity"><b class="research-ticker">${escapeHtml(item.ticker)}</b><span class="research-company">${escapeHtml(item.name || item.ticker)}</span></div><span class="research-price ${state}"><span class="research-price-label">收盤參考</span><strong>${escapeHtml(price)}</strong><small>${escapeHtml(change)}</small></span></div><div class="research-strategies">${tags}</div><div class="research-item-bottom"><span class="research-score-label">${escapeHtml(score.label)}</span><strong class="research-score">${escapeHtml(score.value)}</strong></div>${researchExplainability(item)}</li>`;
  }).join("");
};

const renderValueResearch = (id, items, empty) => {
  const container = document.getElementById(id);
  if (!container) return;
  const formal = (items || []).filter((item) => item.list_type === "formal");
  const observation = (items || []).filter((item) => item.list_type === "observation");
  if (!formal.length && !observation.length) {
    container.innerHTML = `<li class="empty">${escapeHtml(empty)}</li>`;
    return;
  }
  // The product output is a five-stock shortlist.  Observation rows are only
  // a fallback while fewer than five formal candidates are available; once
  // the formal list is full, do not make users read a second redundant list.
  const visibleFormal = formal.slice(0, 5);
  const visibleObservation = visibleFormal.length >= 5 ? [] : observation.slice(0, 5 - visibleFormal.length);
  const renderGroup = (title, group) => group.map((item) => {
    const state = item.change_percent > 0 ? "market-up" : item.change_percent < 0 ? "market-down" : "flat";
    const currency = item.market === "taiwan" ? "TWD" : "USD";
    const price = item.close === null || item.close === undefined ? "報價待完整掃描" : `${formatNumber(item.close)} ${currency}`;
    const change = item.change_percent === null || item.change_percent === undefined ? "—" : signedPercent(item.change_percent);
    const tags = researchStrategyTags(item).map((label) => `<span class="strategy-chip">${escapeHtml(label)}</span>`).join("");
    const score = researchScoreParts(item);
    const explanation = researchExplainability(item);
    return `<li class="research-item"><div class="research-item-top"><div class="research-identity"><b class="research-ticker">${escapeHtml(item.ticker)}</b><span class="research-company">${escapeHtml(item.name || item.ticker)}</span></div><span class="research-price ${state}"><span class="research-price-label">收盤參考</span><strong>${escapeHtml(price)}</strong><small>${escapeHtml(change)}</small></span></div><div class="research-strategies">${tags}</div><div class="research-item-bottom"><span class="research-score-label">${escapeHtml(score.label)}</span><strong class="research-score">${escapeHtml(score.value)}${item.condition_count ? ` · ${escapeHtml(item.condition_count)}` : ""}</strong></div>${researchValueEvidence(item)}${explanation}</li>`;
  }).join("");
  container.innerHTML = `${visibleFormal.length ? `<li class="research-subheading">正式候選（至少 5/6，最多 5 檔）</li>${renderGroup("正式候選", visibleFormal)}` : ""}${visibleObservation.length ? `<li class="research-subheading">觀察名單（3/6 或 4/6，補足至 5 檔）</li>${renderGroup("觀察名單", visibleObservation)}` : ""}`;
};

let activeResearchMarket = "taiwan";

let latestResearchState = { status: "loading", report: null, manifest: null, message: "" };
let latestResearchRequest = 0;



const renderResearch = () => {
  const report = latestResearchState.report;
  const strategyLabels = { price_action: "裸 K 結構", momentum: "動能狙擊", resonance: "三維共振", value: "璞玉價值" };
  setText("research-tag", activeResearchMarket === "taiwan" ? "台股" : "美股");
  const researchTrace = document.getElementById("research-trace");
  const researchDetails = document.getElementById("research-system-analysis");
  const retry = document.getElementById("research-retry");
  const setMeta = (strategy, value) => {
    const label = strategyLabels[strategy];
    const summary = document.querySelector(`.research-drawer[data-strategy="${strategy}"] summary`);
    if (summary) summary.textContent = label;
    const meta = document.querySelector(`[data-research-meta="${strategy}"]`);
    if (meta) meta.innerHTML = value ? `<span class="research-meta-status">${escapeHtml(value)}</span>` : "";
  };
  if (!report || typeof report !== "object") {
    const isLoading = latestResearchState.status === "loading";
    const notice = latestResearchState.message || (isLoading ? "正在載入最新已核實研究資料。" : "研究資料尚未取得。");
    setText("research-status", isLoading ? "正在載入策略研究。" : "策略研究尚未核實；請展開系統分析資料查看原因。");
    setText("research-notice", notice);
    if (retry) retry.hidden = isLoading;
    if (researchTrace) researchTrace.innerHTML = `<p>${escapeHtml(notice)}</p>`;
    if (researchDetails) researchDetails.hidden = false;
    Object.keys(strategyLabels).forEach((strategy) => {
      setMeta(strategy, isLoading ? "載入中" : "研究資料未取得");
      const listId = { price_action: "research-list", momentum: "momentum-list", resonance: "resonance-list", value: "value-list" }[strategy];
      const message = isLoading ? "正在載入已核實研究資料" : "研究資料未取得；不能判定本輪沒有符合標的";
      if (strategy === "value") renderValueResearch(listId, [], message);
      else renderResearchList(listId, [], message);
    });
    return;
  }
  const generatedAt = report.generated_at ? new Date(report.generated_at).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "";
  const reportIdentity = String(report.snapshot_id || latestResearchState.manifest?.research_snapshot_id || "版本識別未提供");
  const cacheText = latestResearchState.status === "cached"
    ? `目前顯示最後已核實版本 ${reportIdentity}${generatedAt ? `（${generatedAt}）` : ""}${latestResearchState.message ? `；${latestResearchState.message}` : ""}`
    : `已核實研究版本 ${reportIdentity}${generatedAt ? `｜更新 ${generatedAt}` : ""}`;
  const staleResearch = latestResearchState.status === "cached"
    || report.availability === "expired"
    || report.research_freshness === "stale_fallback"
    || report.fallback_used === true
    || report.scan_state === "failed";
  const lastSuccessfulAt = report.last_successful_generated_at || report.fallback_from_generated_at;
  const staleNotice = staleResearch
    ? `資料降級｜顯示的候選依各策略標示實際資料日${lastSuccessfulAt ? `｜最近成功 ${new Date(lastSuccessfulAt).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false })}` : ""}`
    : "";
  const backtestState = latestResearchState.manifest?.backtest_publication_state;
  const backtestNotice = backtestState && backtestState !== "ready"
    ? "正式回測尚未發布；候選僅供研究觀察，不提供操作判斷。"
    : "";
  const mixedNotice = report.publication_state === "mixed_strategy"
    ? "各策略分開更新；歷史候選依實際資料日標示。"
    : "";
  const statusText = latestResearchState.status === "verified"
    ? "最新已核實策略研究已載入。"
    : latestResearchState.status === "cached"
      ? "正在核對最新研究；暫時顯示最後已核實版本。"
      : "策略研究狀態待核對。";
  setText("research-status", statusText);
  setText("research-notice", [cacheText, staleNotice, mixedNotice, backtestNotice].filter(Boolean).join("｜"));
  if (retry) retry.hidden = latestResearchState.status === "verified";
  const sources = Array.isArray(report.sources) ? report.sources : [];
  const candidates = Array.isArray(report.candidates) ? report.candidates : [];
  const sourceFor = (strategy) => sources.find((item) => item.market === activeResearchMarket && item.strategy === strategy) || null;
  const researchDate = (value) => String(value || "").match(/^\d{4}-\d{2}-\d{2}/)?.[0] || "";
  const researchStamp = (value) => {
    if (!value) return "";
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value).slice(0, 16).replace("T", " ");
    return new Intl.DateTimeFormat("zh-TW", {
      timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(parsed);
  };
  const sourceCandidateCount = (source) => Number(source?.visible_candidates ?? source?.visible_candidate_count ?? source?.candidates ?? source?.candidate_count ?? 0);
  const scanComplete = (source) => {
    if (source?.scan_state !== "complete" || source?.historical_fallback === true) return false;
    if (source?.scan_completeness === "complete") return true;
    const expected = Number(source.universe_expected ?? source.requested_records ?? source.requested ?? 0);
    const completed = Number(source.universe_completed ?? source.complete_records ?? source.data_complete ?? 0);
    const failed = Number(source.universe_failed ?? source.failed_records ?? source.failed ?? 0);
    return expected > 0 && completed >= expected && failed === 0;
  };
  Object.entries(strategyLabels).forEach(([strategy]) => {
    const source = sourceFor(strategy);
    if (!source) {
      setMeta(strategy, "掃描來源紀錄未取得");
      return;
    }
    const date = researchDate(source.scan_trading_date || source.quote_cutoff_at);
    const state = source.freshness_state
      || (source.historical_fallback === true ? "歷史資料" : source.scan_state === "building" ? "建檔中" : source.scan_state === "failed" ? "更新失敗" : source.scan_state === "partial" ? "部分完成" : source.scan_state === "complete" ? "掃描完成" : source.status || "狀態待確認");
    const successful = source.last_successful_at || source.last_successful_generated_at;
    const financialText = strategy === "value" && source.rule_version === "tw_value_total_equity_quality_v3" && source.financial_period
      ? `｜財報期間 ${source.financial_period}` : "";
    const ruleText = strategy === "value" && source.rule_version === "tw_value_total_equity_quality_v3"
      ? "｜當期總權益品質＋低熱度 v3" : "";
    const reason = source.blocking_reason || source.notice || source.failure_reason || "";
    const detail = reason && ["更新失敗", "建檔中", "狀態待確認", "資料暫時無法取得"].includes(state)
      ? `｜${String(reason)}` : "";
    setMeta(strategy, [date ? `資料日 ${date}` : "", state, successful ? `最後成功 ${researchStamp(successful)}` : "", financialText, ruleText, detail].filter(Boolean).join("｜"));
  });
  const marketCandidates = candidates.filter((item) => item.market === activeResearchMarket);
  const strategyItems = (strategy) => {
    const all = marketCandidates.filter((item) => item.strategy === strategy);
    const current = all.filter((item) => item.research_version_state !== "historical");
    return current.length ? current : all;
  };
  const sourceBlocked = (strategy) => {
    const source = sourceFor(strategy);
    if (!source) return true;
    const present = marketCandidates.some((item) => item.strategy === strategy);
    const building = source.status === "建檔中" || source.scan_state === "building";
    return ((!present && (source.status === "掃描失敗" || source.status === "資料暫時無法取得" || source.scan_state === "failed"))
      || (building && source.partial_candidates_allowed !== true && !present));
  };
  const sourceMessage = (strategy, noMatchMessage) => {
    const source = sourceFor(strategy);
    if (!source) return "此版本缺少本策略的來源紀錄，掃描結果無法核實。";
    const items = strategyItems(strategy);
    const knownCount = sourceCandidateCount(source);
    if (items.length) return "";
    if (knownCount > 0) return `來源紀錄有 ${knownCount} 檔候選，但本版本未提供可顯示的候選資料。`;
    if (source.historical_fallback === true || source.strategy_version_state === "historical") {
      return "此策略沿用歷史版本，但沒有保存可顯示候選；不能當成本輪零候選。";
    }
    if (source.scan_state === "failed" || source.status === "掃描失敗" || source.status === "資料暫時無法取得") {
      const evidence = source.failure_evidence || {};
      const attempts = Number.isFinite(Number(evidence.attempts)) ? `（已重試 ${Number(evidence.attempts)} 次）` : "";
      return `本輪掃描失敗${attempts}；沒有可核實候選可供顯示。`;
    }
    if (source.scan_state === "building" || source.status === "建檔中") {
      return "本輪掃描尚未完成；目前不能判定沒有符合標的。";
    }
    const expected = Number(source.universe_expected ?? source.requested_records ?? source.requested ?? 0);
    const scanned = Number(source.universe_scanned ?? source.universe_completed ?? source.complete_records ?? source.data_complete ?? 0);
    if (source.scan_state === "partial" || (expected > 0 && scanned > 0 && scanned < expected)) {
      return `本輪只完成部分掃描（${scanned}/${expected || "—"}）；目前不能判定全市場沒有符合標的。`;
    }
    if (scanComplete(source)) return noMatchMessage;
    return "本輪掃描完整性尚未核實；目前不能判定沒有符合標的。";
  };
  const valueSource = sourceFor("value");
  const valuePending = valueSource?.scan_state === "building";
  const valueDiagnostics = valueSource?.selection_diagnostics || {};
  const valueMessage = valuePending && valueSource.rule_version === "tw_value_total_equity_quality_v3"
    ? `官方批次財報核對中：已核對 ${valueSource.official_financial_coverage ?? 0}/${valueSource.universe_expected ?? "—"} 檔；未完成全池資料覆核前不列入完整璞玉價值排名。`
    : valuePending
      ? `歷史核對中：已完成 ${valueSource.history_cached ?? 0}/${valueSource.history_expected ?? "—"} 檔（${valueSource.history_progress_pct ?? 0}%）；未完成六項公開資料覆核前不列入正式璞玉價值候選或觀察名單。`
      : valueDiagnostics.records === 0
        ? "本輪沒有可評估的公開資料；請查看來源健康狀態。"
        : valueDiagnostics.complete_records === 0
          ? `本輪 ${valueDiagnostics.records} 檔仍有必要資料缺口，未列入正式候選。`
          : valueDiagnostics.formal_eligible_records === 0 && valueDiagnostics.observation_eligible_records === 0
            ? `本輪 ${valueDiagnostics.complete_records} 檔資料完整，但未達正式 5/6 或觀察 3/6–4/6 門檻。`
            : "本輪沒有同時通過璞玉品質與三月去熱門化公開資料覆核的標的";
  renderResearchList("research-list", sourceBlocked("price_action") ? [] : strategyItems("price_action"), sourceMessage("price_action", "本輪完整掃描完成，沒有符合裸 K 結構的候選標的"));
  renderResearchList("momentum-list", sourceBlocked("momentum") ? [] : strategyItems("momentum"), sourceMessage("momentum", "本輪完整掃描完成，沒有符合動能條件的候選標的"));
  renderResearchList("resonance-list", sourceBlocked("resonance") ? [] : strategyItems("resonance"), sourceMessage("resonance", "本輪完整掃描完成，沒有符合三維共振條件的候選標的"));
  renderValueResearch("value-list", sourceBlocked("value") ? [] : strategyItems("value"), sourceMessage("value", valueMessage));
  if (researchTrace && researchDetails) {
    const missingDates = sources.filter((item) => !researchDate(item.scan_trading_date || item.quote_cutoff_at))
      .map((item) => `${item.market === "taiwan" ? "台股" : item.market === "us" ? "美股" : item.market || "市場"} ${strategyLabels[item.strategy] || item.strategy || "策略"}`);
    const diagnostics = sources.map((item) => {
      const market = item.market === "taiwan" ? "台股" : item.market === "us" ? "美股" : item.market || "市場";
      const name = `${market}｜${strategyLabels[item.strategy] || item.strategy || "策略"}`;
      const date = researchDate(item.scan_trading_date || item.quote_cutoff_at) || "資料日未提供";
      const coverageExpected = item.universe_expected ?? item.requested_records ?? item.requested;
      const coverageDone = item.universe_completed ?? item.universe_scanned ?? item.complete_records ?? item.data_complete;
      const failed = item.universe_failed ?? item.failed_records ?? item.failed;
      const candidateCount = sourceCandidateCount(item);
      const reason = item.blocking_reason || item.failure_reason || item.notice || "";
      return `<li><b>${escapeHtml(name)}</b>｜資料日 ${escapeHtml(date)}｜狀態 ${escapeHtml(String(item.freshness_state || item.status || item.scan_state || "未提供"))}｜候選 ${escapeHtml(String(candidateCount))}${coverageExpected !== undefined ? `｜掃描 ${escapeHtml(String(coverageDone ?? 0))}/${escapeHtml(String(coverageExpected))}` : ""}${failed !== undefined ? `｜失敗 ${escapeHtml(String(failed))}` : ""}${item.last_successful_at || item.last_successful_generated_at ? `｜最近成功 ${escapeHtml(researchStamp(item.last_successful_at || item.last_successful_generated_at))}` : ""}${reason ? `｜原因 ${escapeHtml(String(reason))}` : ""}${item.execution_version ? `｜版本 ${escapeHtml(String(item.execution_version).slice(0, 12))}` : ""}</li>`;
    }).join("");
    const candidateCount = candidates.length;
    const header = `<p><b>研究快照：</b>${escapeHtml(reportIdentity)}${generatedAt ? `｜更新 ${escapeHtml(generatedAt)}` : ""}｜候選 ${candidateCount} 檔</p>`;
    researchTrace.innerHTML = `${header}${missingDates.length ? `<p><b>資料日未提供：</b>${escapeHtml([...new Set(missingDates)].join("、"))}</p>` : ""}${diagnostics ? `<ul class="research-evidence-list">${diagnostics}</ul>` : '<p>本版本沒有策略來源紀錄。</p>'}`;
    researchDetails.hidden = false;
  }
};

document.getElementById("research-retry")?.addEventListener("click", () => {
  if (window.releaseManifest) void loadLatestResearch(window.releaseManifest, { force: true });
});

document.querySelectorAll(".research-tab").forEach((tab) => tab.addEventListener("click", () => {
  activeResearchMarket = tab.dataset.market || "taiwan";
  document.querySelectorAll(".research-tab").forEach((item) => {
    const selected = item === tab;
    item.classList.toggle("active", selected);
    item.setAttribute("aria-selected", String(selected));
  });
  renderResearch();
}));

let activeNewsMarket = "taiwan";
document.querySelectorAll(".news-tab").forEach((tab) => tab.addEventListener("click", () => {
  activeNewsMarket = tab.dataset.market || "taiwan";
  document.querySelectorAll(".news-tab").forEach((item) => {
    const selected = item === tab;
    item.classList.toggle("active", selected);
    item.setAttribute("aria-selected", String(selected));
  });
  document.querySelectorAll(".news-panel").forEach((panel) => {
    panel.hidden = panel.dataset.newsMarket !== activeNewsMarket;
  });
}));

const renderCreatorInsights = (creatorRelease) => {
  const panel = document.getElementById("creator-intelligence");
  const content = document.getElementById("creator-intelligence-content");
  const status = document.getElementById("creator-status");
  if (!panel || !content) return;
  panel.hidden = false;
  content.replaceChildren();
  if (status) status.textContent = "資料可用";
  if (!creatorRelease || typeof creatorRelease !== "object") {
    if (status) status.textContent = "尚未發布";
    content.innerHTML = '<p class="empty">本輪尚未發布財經內容洞察；不代表沒有內容，請等待下一個已核對版本。</p>';
    return;
  }
  if (creatorRelease.status !== "ready") {
    if (status) status.textContent = "來源待核對";
    const reason = Array.isArray(creatorRelease.validation_errors) && creatorRelease.validation_errors.length
      ? creatorRelease.validation_errors.slice(0, 3).join("、")
      : "本輪來源未完成驗證";
    content.innerHTML = `<p class="empty">財經內容洞察目前不可用：${escapeHtml(reason)}。不影響核心市場資料。</p>`;
    return;
  }
  const consensus = creatorRelease.creator_consensus;
  if (consensus && typeof consensus === "object") {
    const stateLabels = {
      aligned: "多來源方向一致（僅描述觀點）",
      mixed: "多來源觀點分歧",
      insufficient_sources: "來源不足，暫不形成共識",
      pending_verification: "有內容但缺少可比的明確立場",
      stale: "內容過期，暫不作為目前觀察",
    };
    const evidenceLabels = {
      aligned: "市場資料可比對",
      partially_aligned: "部分市場資料可比對",
      stale: "市場資料過期",
      insufficient_evidence: "市場證據不足",
    };
    const topicStateLabels = {
      aligned: "一致",
      mixed: "分歧",
      insufficient_sources: "來源不足",
      pending_verification: "待核對",
    };
    const topics = Array.isArray(consensus.topic_consensus) ? consensus.topic_consensus.slice(0, 6) : [];
    const topicText = topics.map((item) => `${escapeHtml(item.topic || "未命名主題")}：${escapeHtml(topicStateLabels[item.consensus_state] || "待核對")}`).join("、");
    const divergent = Array.isArray(consensus.divergent_views) ? consensus.divergent_views : [];
    const risks = Array.isArray(consensus.common_risks) ? consensus.common_risks : [];
    const asOf = consensus.as_of ? new Date(consensus.as_of).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "尚無時間資料";
    content.insertAdjacentHTML("beforeend", `<article class="creator-consensus"><h4>多來源內容共識</h4><p><b>狀態：</b>${escapeHtml(stateLabels[consensus.consensus_state] || "待核對")}</p><p><b>涵蓋：</b>${escapeHtml(consensus.coverage || "0/0")}｜<b>主題：</b>${topicText || "尚無可比主題"}</p><p><b>觀點分歧：</b>${divergent.length ? divergent.map((item) => escapeHtml(item.topic || "未命名主題")).join("、") : "未發現明確分歧"}</p><p><b>共同風險：</b>${risks.length ? risks.map(escapeHtml).join("、") : "尚無可交集風險標籤"}</p><small>市場證據：${escapeHtml(evidenceLabels[consensus.evidence_alignment] || "尚未核對")}｜資料時間：${escapeHtml(asOf)}</small><small>此區為公開內容觀點整理，不是事件核對，也不是投資訊號。</small></article>`);
  }
  let insights = Array.isArray(creatorRelease.insights) ? creatorRelease.insights : [];
  if (!insights.length && creatorRelease.creators && typeof creatorRelease.creators === "object") {
    insights = Object.values(creatorRelease.creators).flatMap((creator) => {
      const episodes = Array.isArray(creator?.episodes) ? creator.episodes : [];
      return episodes.map((episode) => ({ ...episode, creator_name: creator.creator_name || creator.creator_id }));
    });
  }
  if (!insights.length) {
    content.innerHTML = '<p class="empty">本輪沒有可公開顯示的內容洞察。</p>';
    return;
  }
  content.innerHTML = insights.slice(0, 5).map((item) => {
    const title = escapeHtml(item.episode_title || item.episode_key || "Creator Insight");
    const verificationLabels = {
      verified: "已核對", partially_verified: "部分核對", unverified: "待核對",
      contradicted: "與已知證據不一致", not_applicable: "不適用",
    };
    const verification = escapeHtml(verificationLabels[item.verification_state] || "待核對");
    const claims = Array.isArray(item.claims) ? item.claims.filter(Boolean).slice(0, 3) : [];
    const opinions = Array.isArray(item.opinions) ? item.opinions.filter(Boolean).slice(0, 2) : [];
    const claimsHtml = claims.map((value) => `<li>來源主張：${escapeHtml(value)}</li>`).join("");
    const views = opinions.map((value) => `<li>作者觀點：${escapeHtml(value)}</li>`).join("");
    const creator = escapeHtml(item.creator_name || "公開財經內容來源");
    const sourceUrl = String(item.source_url || "").trim();
    const sourceLink = /^https:\/\//.test(sourceUrl)
      ? `<a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">開啟公開來源</a>`
      : "";
    return `<article class="creator-insight"><h4>${title}</h4><small>${creator}｜核對狀態：${verification}</small><ul>${claimsHtml}${views}</ul>${sourceLink}</article>`;
  }).join("");
};

const render = (snapshot, { deferAlert = false } = {}) => {
  const manifest = window.releaseManifest;
  const releaseId = String(manifest?.release_id || "");
  const marketSnapshotId = String(manifest?.market_snapshot_id || "");
  if (releaseId && !snapshot.release_id) snapshot.release_id = releaseId;
  if (marketSnapshotId && !snapshot.snapshot_id) snapshot.snapshot_id = marketSnapshotId;
  if (snapshot.briefing && typeof snapshot.briefing === "object") {
    const summary = snapshot.briefing.session_news_summary;
    if (summary && typeof summary === "object") {
      if (!summary.release_id) summary.release_id = releaseId;
      if (!summary.snapshot_id) summary.snapshot_id = marketSnapshotId;
    }
    const projection = snapshot.briefing.market_card_projection;
    if (projection && typeof projection === "object") {
      if (!projection.release_id) projection.release_id = releaseId;
      if (!projection.snapshot_id) projection.snapshot_id = marketSnapshotId;
    }
  }
  window.marketSnapshot = snapshot;
  const externalAlert = activeExternalAlert(snapshot.external_alert);
  setText("data-status", snapshot.data_status || "資料更新中");
  const generatedMs = snapshot.generated_at ? Date.parse(snapshot.generated_at) : NaN;
  const ageMinutes = Number.isFinite(generatedMs) ? Math.max(0, Math.round((Date.now() - generatedMs) / 60000)) : null;
  const ageNote = ageMinutes === null ? "" : ageMinutes < 2 ? "｜即時" : ageMinutes < 60 ? `｜${ageMinutes} 分鐘前` : `｜${Math.floor(ageMinutes / 60)} 小時 ${ageMinutes % 60} 分鐘前（非即時）`;
  setText("updated-at", snapshot.generated_at ? `${new Date(snapshot.generated_at).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false })}${ageNote}` : "尚未更新");
  if (deferAlert) {
    renderDeepLinkPending(snapshot);
  } else {
    renderFocus(snapshot.events, externalAlert, snapshot.briefing);
  }
  renderMarkets(snapshot.markets || {});
  renderQuoteList("index-list", snapshot.indices || []);
  renderQuoteList("quote-list", snapshot.quotes || []);
  renderRisk(snapshot.risk);
  if (!deferAlert) {
    const briefingEvent = primaryBriefingEvent(snapshot);
    const candidates = [
      ...(Array.isArray(snapshot.events?.items) ? snapshot.events.items : []),
      ...(Array.isArray(snapshot.external_observations) ? snapshot.external_observations : []),
      ...(Array.isArray(snapshot.financialjuice_priority_events) ? snapshot.financialjuice_priority_events : []),
    ];
    const eligibleMajor = candidates.find((item) => {
      const source = String(item?.source_key || item?.source || item?.content_origin || "").toLowerCase();
      if (item?.notification_status !== "eligible" || source === "news" || source === "scheduled_brief") return false;
      return source !== "financialjuice" || isCanonicalFjSummary(item);
    });
    const focusEvents = eligibleMajor ? [eligibleMajor]
      : briefingEvent?.source_key !== "scheduled_brief" ? (briefingEvent ? [briefingEvent] : primaryAlertEvents(snapshot))
      : primaryAlertEvents(snapshot);
    renderAlertCard({ ...(snapshot.events || {}), items: focusEvents }, snapshot.generated_at, externalAlert, snapshot.indices || [], snapshot.intelligence?.external_event_risk, snapshot);
  }
  renderEvents(snapshot.events, snapshot.briefing);
  renderSourceHealth(snapshot.source_health, snapshot);
  renderBriefing(snapshot.briefing, snapshot.generated_at);
  renderExternalIntelligence(snapshot);
  renderResearch(snapshot);
  renderLatestNewsPanels(snapshot.news, snapshot.snapshot_id || snapshot.market_snapshot_id || "");
  moveBriefingEvidenceToAnalysis();
};

// Telegram buttons carry the release and alert identity.  Resolve that
// identity only after the manifest/hash boundary has succeeded; never fall
// back to an unrelated current event when a deep link is stale or unknown.
const ensureAlertIndex = async (snapshot, { forceComplete = false } = {}) => {
  const embedded = snapshot?.alert_index;
  if (!forceComplete && Array.isArray(embedded?.alerts)
    && (embedded.coverage === "complete" || embedded.coverage === "current_release")) return embedded;
  const manifest = window.releaseManifest;
  if (!manifest?.artifact_hashes?.["alert-index.json"]) throw new Error("immutable alert index is not available");
  const text = await loadVerifiedArtifactText(manifest, "alert-index.json", { timeoutMs: 12000 });
  const index = JSON.parse(text);
  if (!Array.isArray(index.alerts)) throw new Error("alert index is invalid");
  index.coverage = "complete";
  snapshot.alert_index = index;
  return index;
};

const lookupArchivedAlertRow = async (snapshot, notificationId, releaseId) => {
  const embedded = snapshot?.alert_index;
  const embeddedRow = Array.isArray(embedded?.alerts)
    ? embedded.alerts.find((item) => String(item?.notification_id || "") === notificationId
      && String(item?.release_id || "") === releaseId)
    : null;
  if (embeddedRow) return embeddedRow;

  const manifest = window.releaseManifest;
  const descriptor = manifest?.alert_lookup;
  if (descriptor?.schema_version === "1.0" && descriptor.path && descriptor.sha256) {
    const descriptorText = await loadVerifiedArtifactText(manifest, "alert-lookup-root.json", { timeoutMs: 12000 });
    const publishedDescriptor = JSON.parse(descriptorText);
    if (String(publishedDescriptor.path || "") !== String(descriptor.path)
      || String(publishedDescriptor.sha256 || "") !== String(descriptor.sha256)) {
      throw new Error("immutable alert lookup root identity mismatch");
    }
    const rootPath = String(descriptor.path);
    if (!rootPath.startsWith("alerts/index/") || rootPath.includes("..")
      || String(manifest?.artifact_hashes?.[rootPath] || "") !== String(descriptor.sha256)) {
      throw new Error("immutable alert lookup root path or hash is invalid");
    }
    let node = JSON.parse(await loadVerifiedArtifactText(manifest, rootPath, { timeoutMs: 12000 }));
    const identity = `${notificationId}\n${releaseId}`;
    const digest = await sha256Hex(identity);
    let prefix = "";
    for (let depth = 0; depth <= digest.length; depth += 1) {
      if (Array.isArray(node.rows)) {
        const lookupRow = node.rows.find((item) => String(item?.notification_id || "") === notificationId
          && String(item?.release_id || "") === releaseId) || null;
        if (!lookupRow) return null;
        const completeIndex = await ensureAlertIndex(snapshot, { forceComplete: true });
        const indexRow = completeIndex.alerts.find((item) => String(item?.notification_id || "") === notificationId
          && String(item?.release_id || "") === releaseId) || null;
        if (!indexRow || String(lookupRow.path || "") !== String(indexRow.path || "")
          || String(lookupRow.sha256 || "") !== String(indexRow.sha256 || "")) {
          throw new Error("immutable alert lookup row does not match the release index");
        }
        return indexRow;
      }
      const children = node.children;
      const child = children && children[digest[depth]];
      if (!child || !child.path || !child.sha256) return null;
      const path = String(child.path);
      if (!path.startsWith("alerts/index/") || path.includes("..")) throw new Error("immutable alert lookup path is invalid");
      const manifestHash = String(manifest?.artifact_hashes?.[path] || "");
      if (manifestHash !== String(child.sha256)) throw new Error("immutable alert lookup child hash mismatch");
      const childText = await loadVerifiedArtifactText(manifest, path, { timeoutMs: 12000 });
      node = JSON.parse(childText);
      prefix += digest[depth];
      if (String(node.prefix || "") !== prefix) throw new Error("immutable alert lookup prefix mismatch");
    }
    return null;
  }

  const legacy = await ensureAlertIndex(snapshot, { forceComplete: true });
  return legacy.alerts.find((item) => String(item?.notification_id || "") === notificationId
    && String(item?.release_id || "") === releaseId) || null;
};

const loadArchivedAlert = async (snapshot, notificationId, releaseId, snapshotId, observationId) => {
  const row = await lookupArchivedAlertRow(snapshot, notificationId, releaseId);
  if (!row || !row.path || !row.sha256) throw new Error("immutable alert artifact is not indexed");
  const path = String(row.path);
  const sourceCommit = String(row.source_commit || "").trim().toLowerCase();
  let alertUrl = `data/${path}?sha=${String(row.sha256)}`;
  let fetchOptions = { timeoutMs: 12000 };
  if (sourceCommit) {
    const alertPath = path.startsWith("data/") ? path.slice(5) : path;
    if (!/^[a-f0-9]{40}$/.test(sourceCommit)
      || !/^alerts\/[A-Za-z0-9][A-Za-z0-9._-]*\.json$/.test(alertPath)) {
      throw new Error("immutable alert fixed source is invalid");
    }
    alertUrl = `https://raw.githubusercontent.com/hanjhou2000716/prstklab-stk-detector/${sourceCommit}/site/data/${alertPath}`;
    fetchOptions = { timeoutMs: 12000, revalidate: true, redirect: "error", credentials: "omit" };
  } else if (path.startsWith("/") || path.includes("..") || !path.startsWith("alerts/")) {
    throw new Error("immutable alert artifact path is invalid");
  }
  // Try the immutable commit-pinned source first, then the same-origin
  // Pages copy of the same content-addressed artifact.  Either source must
  // still pass the sha256 check below, so a fallback can never substitute
  // different content; it only survives one host being unreachable from
  // the Telegram WebView.
  const candidates = [{ url: alertUrl, options: fetchOptions }];
  if (sourceCommit) {
    const alertPath = path.startsWith("data/") ? path.slice(5) : path;
    candidates.push({ url: `data/${alertPath}?sha=${String(row.sha256)}`, options: { timeoutMs: 12000 } });
  }
  let text = null;
  let lastError = null;
  for (const candidate of candidates) {
    try {
      const response = await fetchResponseWithRetry(candidate.url, candidate.options);
      const candidateText = await response.text();
      if (await sha256Hex(candidateText) !== String(row.sha256)) {
        throw new Error("immutable alert artifact hash mismatch");
      }
      text = candidateText;
      break;
    } catch (error) {
      lastError = error;
    }
  }
  if (text === null) throw lastError || new Error("immutable alert artifact unavailable");
  const alert = JSON.parse(text);
  if (!alert || String(alert.notification_id || "") !== notificationId || String(alert.release_id || "") !== releaseId) {
    throw new Error("immutable alert identity mismatch");
  }
  if (snapshotId && String(alert.snapshot_id || "") !== snapshotId) throw new Error("immutable alert snapshot mismatch");
  if (observationId && String(alert.observation_id || "") !== observationId) throw new Error("immutable alert observation mismatch");
  const indexedCanonicalHash = String(row.canonical_content_hash || "").trim();
  const artifactCanonicalHash = String(alert.canonical_content_hash || "").trim();
  if (indexedCanonicalHash && artifactCanonicalHash && indexedCanonicalHash !== artifactCanonicalHash) {
    throw new Error("immutable alert canonical content hash mismatch");
  }
  // Legacy rows may carry the canonical hash only in alert-index.  Binding it
  // to the verified artifact keeps latest-release comparison stable without
  // re-rendering the historical text through today's summarizer.
  if (indexedCanonicalHash && !artifactCanonicalHash) alert.canonical_content_hash = indexedCanonicalHash;
  // Content quality is a display concern for already authenticated history.
  // Keep the original bytes/hash and let the display projection show a
  // neutral incomplete-history message when the old summary cannot be
  // reconstructed.  Integrity, identity, snapshot and observation checks
  // above remain fail-closed.
  return alert;
};

const deepLinkFocusText = (alert) => {
  const projected = displayAlertProjection(alert);
  return String(projected?.public_short_message || projected?.brief_title || projected?.event || projected?.title || "").replace(/\s+/g, " ").trim();
};

const renderResolvedDeepLink = (snapshot, alert) => {
  const projected = displayAlertProjection(alert);
  const context = alert.notification_view_context;
  const originalSnapshot = context && String(context.release_id || "") === String(alert.release_id || "")
    && String(context.snapshot_id || "") === String(alert.snapshot_id || "")
    ? { ...context, events: { items: [alert] } }
    : {
      release_id: alert.release_id,
      snapshot_id: alert.snapshot_id,
      generated_at: alert.created_at || snapshot.generated_at,
      data_status: "通知原版資料有限",
      markets: {}, indices: [], quotes: [], macro_quotes: [], risk: {},
      briefing: alert.briefing && typeof alert.briefing === "object" ? alert.briefing : {},
      events: { items: [alert] },
    };
  render(originalSnapshot, { deferAlert: true });
  renderAlertCard({ items: [projected] }, alert.created_at || originalSnapshot.generated_at, null, alert.market_evidence || [], null, originalSnapshot);
  window.marketSnapshot = originalSnapshot;
  setText("data-status", "通知原版");
  const focus = deepLinkFocusText(projected);
  setText("market-focus", focus || "已載入本次通知事件。");
  setReleaseHealth("", "ready");
};

const renderDeepLinkPending = (snapshot) => {
  renderAlertCard({ items: [] }, snapshot.generated_at, null, [], null, snapshot, "pending");
  setText("market-focus", "正在核對通知事件…");
};

const renderDeepLinkUnavailable = (snapshot) => {
  renderAlertCard({ items: [] }, snapshot.generated_at, null, [], null, snapshot, "unavailable");
  setText("market-focus", "此通知無法驗證，未載入其他事件。");
};

const applyDeepLinkWithDeadline = async (snapshot) => {
  const params = new URLSearchParams(window.location.search);
  const requestedRelease = String(params.get("release") || "").trim();
  const requestedAlert = String(params.get("alert") || "").trim();
  const requestedSnapshot = String(params.get("snapshot") || "").trim();
  const requestedObservation = String(params.get("observation") || "").trim();
  const view = String(params.get("view") || "").trim().toLowerCase();
  if (!requestedRelease && !requestedAlert && !view) return;
  const manifestRelease = String(window.releaseManifest?.release_id || "");
  if (!requestedRelease || requestedRelease !== manifestRelease) {
    if (requestedAlert && requestedRelease) {
      try {
        const archived = await loadArchivedAlert(snapshot, requestedAlert, requestedRelease, requestedSnapshot, requestedObservation);
        renderResolvedDeepLink(snapshot, archived);
        return;
      } catch (error) {
        renderDeepLinkUnavailable(snapshot);
        setReleaseHealth(`該訊息版本不可驗證；已安全停止載入（${error.message}）。`, "error");
        return;
      }
    }
    renderDeepLinkUnavailable(snapshot);
    setReleaseHealth("該訊息版本已歸檔或不可用；目前顯示最新安全版本。", "error");
    return;
  }
  // Prefer the immutable alert artifact even when the requested release is
  // current.  The live event list is a projection and may be reordered or
  // reconciled after delivery; the button must reopen the exact alert that
  // was sent, with the same title and evidence.
  if (requestedAlert) {
    try {
      const archived = await loadArchivedAlert(snapshot, requestedAlert, requestedRelease, requestedSnapshot, requestedObservation);
      if (!archived) throw new Error("immutable alert artifact is not indexed");
      renderResolvedDeepLink(snapshot, archived);
      return;
    } catch (error) {
      renderDeepLinkUnavailable(snapshot);
      setReleaseHealth(`該訊息版本不可驗證；已安全停止載入（${error.message}）。`, "error");
      return;
    }
  }
  const knownSnapshots = [
    window.releaseManifest?.market_snapshot_id,
    window.releaseManifest?.research_snapshot_id,
    window.releaseManifest?.event_snapshot_id,
  ].filter(Boolean).map(String);
  if (requestedSnapshot && knownSnapshots.length && !knownSnapshots.includes(requestedSnapshot)) {
    renderDeepLinkUnavailable(snapshot);
    setReleaseHealth("該訊息快照不屬於目前 release；暫不載入其他資料。", "error");
    return;
  }
  const sectionByView = {
    event: "risk", resolved: "risk", market: "market", briefing: "briefing-report",
    research: "research", "source-health": "source-health",
  };
  const targetId = sectionByView[view] || (requestedAlert ? "risk" : "");
  const target = targetId ? document.getElementById(targetId) : null;
  if (target?.tagName === "DETAILS") target.open = true;
  if (requestedAlert) {
    const items = Array.isArray(snapshot.events?.items) ? snapshot.events.items : [];
    // Delivery producers use the durable event-cluster/notification identity,
    // while older market artifacts may expose only `id` or `canonical_key`.
    // Accept every contract identity that can be emitted in a deep link, but
    // still resolve only against this release's event items.
    const event = items.find((item) => [
      item.alert_id,
      item.event_id,
      item.id,
      item.canonical_key,
      item.event_cluster_key,
      item.event_key,
      item.notification_id,
      item.item_id,
      item.story_id,
    ].filter(Boolean).some((value) => String(value) === requestedAlert));
    if (!event) {
      renderDeepLinkUnavailable(snapshot);
      setReleaseHealth("該訊息已歸檔或不可用；未顯示其他事件。", "error");
      return;
    }
    if (requestedSnapshot && event.snapshot_id && String(event.snapshot_id) !== requestedSnapshot) {
      renderDeepLinkUnavailable(snapshot);
      setReleaseHealth("該訊息快照與事件不一致；暫不載入其他事件。", "error");
      return;
    }
    if (requestedObservation && event.observation_id && String(event.observation_id) !== requestedObservation) {
      renderDeepLinkUnavailable(snapshot);
      setReleaseHealth("該訊息觀測 ID 與事件不一致；暫不載入其他事件。", "error");
      return;
    }
    renderResolvedDeepLink(snapshot, event);
  }
  if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
};

const applyDeepLink = async (snapshot) => {
  window.__notificationDeepLinkDeadline = Date.now() + 20000;
  try {
    await applyDeepLinkWithDeadline(snapshot);
  } finally {
    window.__notificationDeepLinkDeadline = 0;
  }
};

// The manifest is the release boundary.  Fetching an artifact directly could
// otherwise combine a new market file with an older research/event file when
// GitHub Pages or Telegram's WebView serves different cache generations.
const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
const fetchResponseWithRetry = async (url, options = {}, attempt = 0) => {
  const revalidate = options.revalidate === true;
  const requestedTimeoutMs = Number(options.timeoutMs || (revalidate ? 8000 : 12000));
  const deadlineAt = Number(options.deadlineAt || window.__notificationDeepLinkDeadline || 0);
  const remainingMs = deadlineAt ? deadlineAt - Date.now() : requestedTimeoutMs;
  if (remainingMs <= 0) throw new Error(`artifact unavailable: ${url} (notification lookup deadline exceeded)`);
  const timeoutMs = Math.max(1, Math.min(requestedTimeoutMs, remainingMs));
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  const timer = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
  // Never send a Cache-Control request header: it is not CORS-safelisted, so
  // a cross-origin fetch (the immutable alert artifact on
  // raw.githubusercontent.com) triggers a preflight that the raw host
  // rejects with 403 and no Access-Control-Allow-Headers, surfacing in the
  // Telegram WebView as "Failed to fetch" even though the file exists.
  // cache: "no-cache" below already forces revalidation where it matters.
  const headers = { Accept: "application/json" };
  try {
    const response = await fetch(url, {
      cache: revalidate ? "no-cache" : "default",
      headers,
      signal: controller?.signal,
      redirect: options.redirect === "error" ? "error" : "follow",
      credentials: options.credentials === "omit" ? "omit" : "same-origin",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const body = await response.arrayBuffer();
    const activeDeadline = Number(options.deadlineAt || window.__notificationDeepLinkDeadline || 0);
    if (activeDeadline && Date.now() > activeDeadline) throw new Error("notification lookup deadline exceeded");
    return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
  } catch (error) {
    if (timer) window.clearTimeout(timer);
    const latestDeadline = Number(options.deadlineAt || window.__notificationDeepLinkDeadline || 0);
    const canRetry = attempt < 2 && (!latestDeadline || latestDeadline - Date.now() > 250 * (attempt + 1));
    if (canRetry) {
      await sleep(200 * (attempt + 1));
      return fetchResponseWithRetry(url, options, attempt + 1);
    }
    throw new Error(`artifact unavailable: ${url} (${error.name === "AbortError" ? "timeout" : error.message})`);
  } finally {
    if (timer) window.clearTimeout(timer);
  }
};

const fetchJson = (url) => fetchResponseWithRetry(url).then((response) => response.json());
const fetchJsonWithOptions = (url, options = {}) => fetchResponseWithRetry(url, options).then((response) => response.json());

const sha256Hex = async (text) => {
  if (!window.crypto?.subtle) throw new Error("integrity verification unavailable");
  const bytes = new TextEncoder().encode(text);
  const digest = await window.crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
};

const LAST_GOOD_RELEASE_KEY = "prstk.lastGoodRelease.v1";

const setReleaseHealth = (message, kind = "degraded") => {
  const node = document.getElementById("release-health");
  if (!node) return;
  // A verified historical/current alert is a successful silent projection,
  // not a user-facing health condition.  Keep this node reserved for
  // degraded and error states so a green success banner cannot reappear.
  if (kind === "ready") {
    node.hidden = true;
    node.textContent = "";
    node.removeAttribute("data-state");
    return;
  }
  node.hidden = !message;
  node.textContent = message || "";
  node.dataset.state = kind;
};

const saveLastGoodRelease = (manifest, artifactTexts) => {
  try {
    localStorage.setItem(LAST_GOOD_RELEASE_KEY, JSON.stringify({
      manifest,
      artifactTexts,
      saved_at: new Date().toISOString(),
    }));
  } catch (_error) {
    // Quota/private mode is non-fatal; the current network release is still usable.
  }
};

const LAST_GOOD_BOOTSTRAP_KEY = "prstk.lastGoodBootstrap.v1";
const LAST_GOOD_RESEARCH_KEY = "prstk.lastGoodResearch.v1";

const safeArtifactPath = (manifest, name) => {
  const paths = manifest?.artifact_paths || {};
  const relativePath = String(paths[name] || "");
  if (!relativePath || relativePath.startsWith("/") || relativePath.includes("..")) {
    throw new Error(`invalid artifact path: ${name}`);
  }
  return `data/${relativePath.replace(/^data\//, "")}`;
};

const loadVerifiedArtifactText = async (manifest, name, options = {}) => {
  const hashes = manifest?.artifact_hashes || {};
  const expectedHash = String(hashes[name] || "");
  if (!expectedHash) throw new Error(`artifact hash missing: ${name}`);
  // Content-address the URL with the expected hash.  The manifest is fetched
  // with revalidation while artifacts used the default cache, so during a
  // Pages publish (or in Telegram's WebView) a new manifest could pair with
  // a stale cached artifact and fail hash verification even though the
  // published release is consistent.  A per-hash URL can never serve bytes
  // from a previous release generation.
  const url = `${safeArtifactPath(manifest, name)}?sha=${expectedHash}`;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const response = await fetchResponseWithRetry(
      url,
      attempt === 0 ? options : { ...options, revalidate: true },
    );
    const text = await response.text();
    const deadlineAt = Number(options.deadlineAt || window.__notificationDeepLinkDeadline || 0);
    if (deadlineAt && Date.now() > deadlineAt) throw new Error(`artifact verification deadline exceeded: ${name}`);
    if (await sha256Hex(text) === expectedHash) return text;
    // CDN publish skew: the edge may still serve the previous generation
    // for a few seconds.  Revalidate and retry before failing closed.
    if (attempt < 2) await sleep(600 * (attempt + 1));
  }
  throw new Error(`artifact hash mismatch: ${name}`);
};


const validateResearchArtifact = async (manifest, text) => {
  if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id) {
    throw new Error("research_release_identity_invalid");
  }
  const expectedHash = String(manifest.artifact_hashes?.["research-report.json"] || "");
  const expectedSnapshot = String(manifest.research_snapshot_id || "");
  if (!expectedHash || !expectedSnapshot) throw new Error("research_artifact_not_published");
  if (await sha256Hex(text) !== expectedHash) throw new Error("research_artifact_hash_mismatch");
  const report = JSON.parse(text);
  if (!report || typeof report !== "object" || String(report.snapshot_id || "") !== expectedSnapshot) {
    throw new Error("research_snapshot_identity_mismatch");
  }
  if (!Array.isArray(report.candidates) || !Array.isArray(report.sources)) {
    throw new Error("research_artifact_contract_invalid");
  }
  return report;
};

const saveLastGoodResearch = (manifest, text) => {
  try {
    localStorage.setItem(LAST_GOOD_RESEARCH_KEY, JSON.stringify({
      manifest,
      researchText: text,
      saved_at: new Date().toISOString(),
    }));
  } catch (_error) {
    // Storage limits do not block the verified network result.
  }
};

const readLastGoodResearch = async () => {
  try {
    const saved = JSON.parse(localStorage.getItem(LAST_GOOD_RESEARCH_KEY) || "null");
    if (typeof saved?.researchText !== "string" || !saved.manifest) return null;
    const report = await validateResearchArtifact(saved.manifest, saved.researchText);
    return { manifest: saved.manifest, text: saved.researchText, report, saved_at: saved.saved_at };
  } catch (_error) {
    return null;
  }
};

const loadLatestResearch = async (manifest, { force = false } = {}) => {
  const requestId = ++latestResearchRequest;
  const prior = latestResearchState.report ? latestResearchState : null;
  if (!prior) {
    const cached = await readLastGoodResearch();
    if (requestId !== latestResearchRequest) return;
    if (cached) latestResearchState = { status: "cached", report: cached.report, manifest: cached.manifest, message: "正在核對最新研究版本。" };
  } else if (prior.status !== "verified") {
    latestResearchState = { ...prior, status: "cached", message: "正在核對最新研究版本。" };
  }
  if (!force && latestResearchState.status === "verified"
    && String(latestResearchState.manifest?.release_id || "") === String(manifest?.release_id || "")
    && String(latestResearchState.manifest?.research_snapshot_id || "") === String(manifest?.research_snapshot_id || "")) {
    renderResearch();
    return;
  }
  if (!manifest?.research_snapshot_id || !manifest?.artifact_hashes?.["research-report.json"]) {
    if (requestId !== latestResearchRequest) return;
    const hasVerifiedCache = Boolean(latestResearchState.report && latestResearchState.manifest);
    latestResearchState = {
      status: hasVerifiedCache ? "cached" : "missing",
      report: latestResearchState.report,
      manifest: latestResearchState.manifest,
      message: hasVerifiedCache
        ? "最新發布版本沒有研究檔；沿用最後已核實研究。"
        : "此發布版本沒有可核實的研究資料。",
    };
    renderResearch();
    return;
  }
  latestResearchState = {
    ...latestResearchState,
    status: latestResearchState.report ? "cached" : "loading",
    message: latestResearchState.report ? "正在核對最新研究版本。" : "",
    manifest: latestResearchState.report ? latestResearchState.manifest : manifest,
  };
  renderResearch();
  const deadlineAt = Date.now() + 20000;
  try {
    const text = await loadVerifiedArtifactText(manifest, "research-report.json", {
      timeoutMs: 12000,
      deadlineAt,
      revalidate: true,
    });
    const report = await validateResearchArtifact(manifest, text);
    if (Date.now() > deadlineAt) throw new Error("research_verification_timeout");
    if (requestId !== latestResearchRequest) return;
    latestResearchState = { status: "verified", report, manifest, message: "" };
    saveLastGoodResearch(manifest, text);
    renderResearch();
  } catch (error) {
    if (requestId !== latestResearchRequest) return;
    const hadVerifiedReport = Boolean(latestResearchState.report);
    const reason = String(error?.message || "research_load_failed")
      .replace(/https?:\/\/\S+/g, "[來源]")
      .slice(0, 180);
    latestResearchState = {
      ...latestResearchState,
      status: hadVerifiedReport ? "cached" : "error",
      message: hadVerifiedReport ? `最新研究核對失敗（${reason}）` : `研究載入失敗（${reason}）`,
    };
    renderResearch();
  }
};

const LAST_GOOD_NEWS_KEY = "prstk.lastGoodNews.v1";

const validateNewsArtifact = async (manifest, text) => {
  if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id) {
    throw new Error("news_release_identity_invalid");
  }
  const expectedHash = String(manifest.artifact_hashes?.["news.json"] || "");
  if (!expectedHash) throw new Error("news_artifact_not_published");
  if (await sha256Hex(text) !== expectedHash) throw new Error("news_artifact_hash_mismatch");
  const news = JSON.parse(text);
  if (!news || typeof news !== "object" || Array.isArray(news)) throw new Error("news_artifact_contract_invalid");
  const expectedMarket = String(manifest.market_snapshot_id || "");
  if (!expectedMarket || String(news.market_snapshot_id || "") !== expectedMarket) throw new Error("news_market_snapshot_mismatch");
  const expectedNews = String(manifest.news_snapshot_id || "");
  if (!expectedNews || String(news.snapshot_id || "") !== expectedNews) throw new Error("news_snapshot_identity_mismatch");
  if (news.release_id && String(news.release_id) !== String(manifest.release_id)) throw new Error("news_release_identity_mismatch");
  const markets = news.markets || news.intelligence || news;
  if (!markets || typeof markets !== "object" || Array.isArray(markets)) throw new Error("news_market_structure_invalid");
  const hasMarket = NEWS_MARKETS.some((market) => Array.isArray(markets[market]) || Array.isArray(markets[market]?.stories));
  if (!hasMarket) throw new Error("news_market_structure_invalid");
  return news;
};

const saveLastGoodNews = (manifest, newsText) => {
  try {
    localStorage.setItem(LAST_GOOD_NEWS_KEY, JSON.stringify({ manifest, newsText, saved_at: new Date().toISOString() }));
  } catch (_error) {
    // A full/private browser store never blocks a verified news response.
  }
};

const readLastGoodNews = async () => {
  try {
    const saved = JSON.parse(localStorage.getItem(LAST_GOOD_NEWS_KEY) || "null");
    if (typeof saved?.newsText !== "string" || !saved.manifest) return null;
    const data = await validateNewsArtifact(saved.manifest, saved.newsText);
    return { manifest: saved.manifest, newsText: saved.newsText, data, saved_at: saved.saved_at };
  } catch (_error) {
    return null;
  }
};

const newsFailureMessage = (error) => {
  const reason = String(error?.message || "").toLowerCase();
  if (reason.includes("timeout") || reason.includes("deadline")) return "新聞下載／驗證逾時";
  if (reason.includes("hash")) return "新聞檔雜湊核對失敗";
  if (reason.includes("snapshot") || reason.includes("identity") || reason.includes("structure") || reason.includes("contract")) return "新聞發布身份或資料格式核對失敗";
  if (reason.includes("http")) return "新聞來源暫時無法下載";
  return "新聞資料暫時無法核實";
};

const loadLatestNews = async (manifest, { force = false, deadlineAt = 0, requestId: requestedId = null } = {}) => {
  const requestId = requestedId === null ? ++latestNewsRequest : requestedId;
  if (requestId !== latestNewsRequest) return;
  const deadline = Number(deadlineAt || Date.now() + 20000);
  if (!latestNewsState.data) {
    const cached = await readLastGoodNews();
    if (requestId !== latestNewsRequest) return;
    if (cached) latestNewsState = { status: "cached", data: cached.data, manifest: cached.manifest, message: "正在核對最新市場新聞。" };
  }
  if (!force && latestNewsState.status === "verified"
    && String(latestNewsState.manifest?.release_id || "") === String(manifest?.release_id || "")
    && String(latestNewsState.manifest?.news_snapshot_id || "") === String(manifest?.news_snapshot_id || "")) {
    renderLatestNewsPanels();
    return;
  }
  if (!manifest?.artifact_hashes?.["news.json"]) {
    const hasCached = Boolean(latestNewsState.data);
    latestNewsState = {
      ...latestNewsState,
      status: hasCached ? "cached" : "missing",
      manifest: hasCached ? latestNewsState.manifest : manifest,
      message: hasCached ? "此發布版本沒有新聞檔；保留最後已核實新聞。" : "此發布版本沒有可核實的新聞檔。",
    };
    renderLatestNewsPanels();
    return;
  }
  const verifiedData = latestNewsState.data;
  const verifiedManifest = latestNewsState.manifest;
  latestNewsState = {
    status: verifiedData ? "cached" : "loading",
    data: verifiedData,
    manifest: verifiedData ? verifiedManifest : manifest,
    message: verifiedData ? "正在核對最新市場新聞。" : "",
    pendingManifest: manifest,
  };
  renderLatestNewsPanels();
  try {
    if (Date.now() >= deadline) throw new Error("news_verification_timeout");
    const text = await loadVerifiedArtifactText(manifest, "news.json", {
      timeoutMs: 12000, deadlineAt: deadline, revalidate: true,
    });
    const data = await validateNewsArtifact(manifest, text);
    if (Date.now() > deadline) throw new Error("news_verification_timeout");
    if (requestId !== latestNewsRequest) return;
    latestNewsState = { status: "verified", data, manifest, message: "" };
    saveLastGoodNews(manifest, text);
    renderLatestNewsPanels();
  } catch (error) {
    if (requestId !== latestNewsRequest) return;
    latestNewsState = {
      status: verifiedData ? "cached" : "error",
      data: verifiedData,
      manifest: verifiedData ? verifiedManifest : manifest,
      message: `${newsFailureMessage(error)}；${verifiedData ? "暫用最後已核實版本" : "可重試"}`,
    };
    renderLatestNewsPanels();
  }
};

const retryLatestNews = async () => {
  const requestId = ++latestNewsRequest;
  const deadlineAt = Date.now() + 20000;
  latestNewsState = {
    ...latestNewsState,
    status: latestNewsState.data ? "cached" : "loading",
    message: latestNewsState.data ? "正在重新核對最新市場新聞。" : "",
  };
  renderLatestNewsPanels();
  try {
    const manifest = await fetchJsonWithOptions("data/release-manifest.json", {
      revalidate: true, timeoutMs: 12000, deadlineAt,
    });
    if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id) {
      throw new Error("news_release_identity_invalid");
    }
    if (requestId !== latestNewsRequest) return;
    await loadLatestNews(manifest, { force: true, deadlineAt, requestId });
  } catch (error) {
    if (requestId !== latestNewsRequest) return;
    latestNewsState = {
      ...latestNewsState,
      status: latestNewsState.data ? "cached" : "error",
      message: `${newsFailureMessage(error)}；可重試`,
    };
    renderLatestNewsPanels();
  }
};

document.querySelectorAll(".news-retry").forEach((button) => button.addEventListener("click", () => void retryLatestNews()));

const saveLastGoodBootstrap = (manifest, bootstrapText) => {
  try {
    localStorage.setItem(LAST_GOOD_BOOTSTRAP_KEY, JSON.stringify({
      manifest,
      bootstrapText,
      saved_at: new Date().toISOString(),
    }));
  } catch (_error) {
    // Private mode or quota exhaustion must not block the network release.
  }
};

const readLastGoodBootstrap = async () => {
  try {
    const saved = JSON.parse(localStorage.getItem(LAST_GOOD_BOOTSTRAP_KEY) || "null");
    const manifest = saved?.manifest;
    const text = saved?.bootstrapText;
    if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id || typeof text !== "string") return null;
    const expectedHash = String(manifest.artifact_hashes?.["bootstrap.json"] || "");
    if (!expectedHash || await sha256Hex(text) !== expectedHash) return null;
    const bootstrap = JSON.parse(text);
  if (!["1.0", "1.1"].includes(String(bootstrap.schema_version || "")) || String(bootstrap.release_id || "") !== String(manifest.release_id)) return null;
    if (String(bootstrap.snapshot_id || "") !== String(manifest.market_snapshot_id || "")) return null;
    return { manifest, bootstrap, saved_at: saved.saved_at };
  } catch (_error) {
    return null;
  }
};

const readLastGoodRelease = async () => {
  try {
    const saved = JSON.parse(localStorage.getItem(LAST_GOOD_RELEASE_KEY) || "null");
    if (!saved?.manifest || !PUBLISHABLE_RELEASE_STATUSES.has(saved.manifest.status) || !saved.manifest.release_id) return null;
    if (!saved.artifactTexts?.["market.json"]) return null;
    for (const [name, text] of Object.entries(saved.artifactTexts)) {
      const expectedHash = saved.manifest.artifact_hashes?.[name];
      if (!expectedHash || typeof text !== "string" || await sha256Hex(text) !== String(expectedHash)) return null;
    }
    const requiredNames = ["market.json", "research-report.json", "event-ledger.json"]
      .filter((name) => name === "market.json" || Object.prototype.hasOwnProperty.call(saved.manifest.artifact_hashes || {}, name));
    for (const required of requiredNames) {
      if (typeof saved.artifactTexts[required] !== "string") return null;
    }
    const snapshot = JSON.parse(saved.artifactTexts["market.json"]);
    if (String(snapshot.snapshot_id || "") !== String(saved.manifest.market_snapshot_id || "")) return null;
    const research = saved.artifactTexts["research-report.json"] ? JSON.parse(saved.artifactTexts["research-report.json"]) : null;
    const events = saved.artifactTexts["event-ledger.json"] ? JSON.parse(saved.artifactTexts["event-ledger.json"]) : null;
    if (saved.manifest.research_snapshot_id && String(research?.snapshot_id || "") !== String(saved.manifest.research_snapshot_id)) return null;
    if (research && typeof research === "object") snapshot.research_report = research;
    if (saved.manifest.event_snapshot_id && String(events?.snapshot_id || "") !== String(saved.manifest.event_snapshot_id)) return null;
    const newsText = saved.artifactTexts["news.json"];
    if (newsText) {
      const news = JSON.parse(newsText);
      if (String(news.market_snapshot_id || "") !== String(saved.manifest.market_snapshot_id || "")) return null;
      if (saved.manifest.news_snapshot_id && String(news.snapshot_id || "") !== String(saved.manifest.news_snapshot_id)) return null;
      snapshot.news = news;
    }
    const alertIndexText = saved.artifactTexts["alert-index.json"];
    if (alertIndexText) {
      const alertIndex = JSON.parse(alertIndexText);
      if (!Array.isArray(alertIndex.alerts)) return null;
      snapshot.alert_index = alertIndex;
    }
    const creatorText = saved.artifactTexts["creator-release.json"];
    if (creatorText) {
      const creator = JSON.parse(creatorText);
      if (String(creator.parent_release_id || "") !== String(saved.manifest.release_id || "")) return null;
      if (String(creator.market_snapshot_id || "") !== String(saved.manifest.market_snapshot_id || "")) return null;
      if (String(creator.event_snapshot_id || "") !== String(saved.manifest.event_snapshot_id || "")) return null;
      if (saved.manifest.creator_release_id && String(creator.release_id || "") !== String(saved.manifest.creator_release_id)) return null;
      snapshot.creator_release = creator;
    }
    const creatorPublicText = saved.artifactTexts["creator-insights.json"];
    if (creatorPublicText) {
      const creatorPublic = JSON.parse(creatorPublicText);
      if (String(creatorPublic.parent_release_id || "") !== String(saved.manifest.release_id || "")) return null;
      if (String(creatorPublic.market_snapshot_id || "") !== String(saved.manifest.market_snapshot_id || "")) return null;
      if (String(creatorPublic.research_snapshot_id || "") !== String(saved.manifest.research_snapshot_id || "")) return null;
      if (String(creatorPublic.event_snapshot_id || "") !== String(saved.manifest.event_snapshot_id || "")) return null;
      if (saved.manifest.creator_snapshot_id && String(creatorPublic.snapshot_id || "") !== String(saved.manifest.creator_snapshot_id)) return null;
      snapshot.creator_public_artifact = creatorPublic;
    }
    return { ...saved, snapshot };
  } catch (_error) {
    return null;
  }
};

const loadFullRelease = async (manifest, { includeImmutableAlerts = false } = {}) => {
  const hashes = manifest.artifact_hashes || {};
  const names = Object.keys(hashes).filter((name) => name !== "news.json" && (includeImmutableAlerts
    || (!name.startsWith("alerts/") && name !== "alert-index.json" && name !== "alert-lookup-root.json")));
  const artifactEntries = await Promise.all(names.map(async (name) => [
    name,
    await loadVerifiedArtifactText(manifest, name),
  ]));
  const artifactTexts = Object.fromEntries(artifactEntries);
  const marketText = artifactTexts["market.json"];
  if (!marketText) throw new Error("market artifact missing from release");
  const snapshot = JSON.parse(marketText);
  if (String(snapshot.snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
    throw new Error("market snapshot does not match release");
  }
  const researchText = artifactTexts["research-report.json"];
  if (manifest.research_snapshot_id && researchText) {
    const research = JSON.parse(researchText);
    if (String(research.snapshot_id || "") !== String(manifest.research_snapshot_id)) throw new Error("research snapshot does not match release");
    snapshot.research_report = research;
  } else if (researchText) snapshot.research_report = JSON.parse(researchText);
  const eventText = artifactTexts["event-ledger.json"];
  if (manifest.event_snapshot_id && eventText) {
    const events = JSON.parse(eventText);
    if (String(events.snapshot_id || "") !== String(manifest.event_snapshot_id)) throw new Error("event snapshot does not match release");
  }
  const newsText = artifactTexts["news.json"];
  if (newsText) {
    const news = JSON.parse(newsText);
    if (String(news.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) throw new Error("news market snapshot does not match release");
    if (manifest.news_snapshot_id && String(news.snapshot_id || "") !== String(manifest.news_snapshot_id)) throw new Error("news snapshot does not match release");
    snapshot.news = news;
  }
  const creatorText = artifactTexts["creator-release.json"];
  if (creatorText) snapshot.creator_release = JSON.parse(creatorText);
  const creatorPublicText = artifactTexts["creator-insights.json"];
  if (creatorPublicText) snapshot.creator_public_artifact = JSON.parse(creatorPublicText);
  const healthText = artifactTexts["source-health.json"];
  if (healthText) {
    const healthEnvelope = JSON.parse(healthText);
    if (String(healthEnvelope.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) throw new Error("source-health snapshot does not match release");
    if (!healthEnvelope.source_health || !Array.isArray(healthEnvelope.source_health.sources)) throw new Error("source-health artifact is invalid");
    snapshot.source_health = healthEnvelope.source_health;
  }
  const alertIndexText = artifactTexts["alert-index.json"];
  if (alertIndexText) {
    const alertIndex = JSON.parse(alertIndexText);
    if (!Array.isArray(alertIndex.alerts)) throw new Error("alert index is invalid");
    snapshot.alert_index = alertIndex;
  }
  saveLastGoodRelease(manifest, artifactTexts);
  return snapshot;
};

const loadLegacyPublishedRelease = async (manifest) => {
  if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id) {
    throw new Error("published release is incomplete");
  }
  const hashes = manifest.artifact_hashes || {};
  const paths = manifest.artifact_paths || {};
  const artifactTexts = {};
  for (const [name, expectedHash] of Object.entries(hashes)) {
    if (name === "news.json" || name === "alert-index.json" || name === "alert-lookup-root.json" || name.startsWith("alerts/index/")) continue;
    const relativePath = String(paths[name] || "");
    if (!relativePath || relativePath.startsWith("/") || relativePath.includes("..")) {
      throw new Error(`invalid artifact path: ${name}`);
    }
    const text = await loadVerifiedArtifactText(manifest, name);
    artifactTexts[name] = text;
  }
  const marketText = artifactTexts["market.json"];
  if (!marketText) throw new Error("market artifact missing from release");
  const snapshot = JSON.parse(marketText);
  if (String(snapshot.snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
    throw new Error("market snapshot does not match release");
  }
  const researchText = artifactTexts["research-report.json"];
  if (manifest.research_snapshot_id && researchText) {
    const research = JSON.parse(researchText);
    if (String(research.snapshot_id || "") !== String(manifest.research_snapshot_id)) {
      throw new Error("research snapshot does not match release");
    }
    snapshot.research_report = research;
  } else if (researchText) {
    snapshot.research_report = JSON.parse(researchText);
  }
  const eventText = artifactTexts["event-ledger.json"];
  if (manifest.event_snapshot_id && eventText) {
    const events = JSON.parse(eventText);
    if (String(events.snapshot_id || "") !== String(manifest.event_snapshot_id)) {
      throw new Error("event snapshot does not match release");
    }
  }
  const newsText = artifactTexts["news.json"];
  if (newsText) {
    const news = JSON.parse(newsText);
    if (String(news.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
      throw new Error("news market snapshot does not match release");
    }
    if (manifest.news_snapshot_id && String(news.snapshot_id || "") !== String(manifest.news_snapshot_id)) {
      throw new Error("news snapshot does not match release");
    }
    snapshot.news = news;
  }
  const creatorText = artifactTexts["creator-release.json"];
  if (creatorText) {
    const creator = JSON.parse(creatorText);
    if (String(creator.parent_release_id || "") !== String(manifest.release_id || "")) {
      throw new Error("creator release parent does not match release");
    }
    if (String(creator.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
      throw new Error("creator release market snapshot does not match release");
    }
    if (String(creator.event_snapshot_id || "") !== String(manifest.event_snapshot_id || "")) {
      throw new Error("creator release event snapshot does not match release");
    }
    if (manifest.creator_release_id && String(creator.release_id || "") !== String(manifest.creator_release_id)) {
      throw new Error("creator release id does not match release manifest");
    }
    snapshot.creator_release = creator;
  }
  const creatorPublicText = artifactTexts["creator-insights.json"];
  if (creatorPublicText) {
    const creatorPublic = JSON.parse(creatorPublicText);
    if (String(creatorPublic.parent_release_id || "") !== String(manifest.release_id || "")) {
      throw new Error("creator public artifact parent does not match release");
    }
    if (String(creatorPublic.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
      throw new Error("creator public artifact market snapshot does not match release");
    }
    if (String(creatorPublic.research_snapshot_id || "") !== String(manifest.research_snapshot_id || "")) {
      throw new Error("creator public artifact research snapshot does not match release");
    }
    if (String(creatorPublic.event_snapshot_id || "") !== String(manifest.event_snapshot_id || "")) {
      throw new Error("creator public artifact event snapshot does not match release");
    }
    if (manifest.creator_snapshot_id && String(creatorPublic.snapshot_id || "") !== String(manifest.creator_snapshot_id)) {
      throw new Error("creator public snapshot does not match release manifest");
    }
    snapshot.creator_public_artifact = creatorPublic;
  }
  const healthText = artifactTexts["source-health.json"];
  if (healthText) {
    const healthEnvelope = JSON.parse(healthText);
    if (String(healthEnvelope.market_snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
      throw new Error("source-health snapshot does not match release");
    }
    if (!healthEnvelope.source_health || !Array.isArray(healthEnvelope.source_health.sources)) {
      throw new Error("source-health artifact is invalid");
    }
    if (String(healthEnvelope.snapshot_id || "") !== `${manifest.market_snapshot_id}-health`) {
      throw new Error("source-health artifact binding is invalid");
    }
    snapshot.source_health = healthEnvelope.source_health;
  }
  const alertIndexText = artifactTexts["alert-index.json"];
  if (alertIndexText) {
    const alertIndex = JSON.parse(alertIndexText);
    if (!Array.isArray(alertIndex.alerts)) throw new Error("alert index is invalid");
    snapshot.alert_index = alertIndex;
  }
  window.releaseManifest = manifest;
  saveLastGoodRelease(manifest, artifactTexts);
  return snapshot;
};

const loadPublishedRelease = async () => {
  const manifest = await fetchJsonWithOptions("data/release-manifest.json", { revalidate: true, timeoutMs: 8000 });
  performanceMark("manifest-verified");
  if (!manifest || !PUBLISHABLE_RELEASE_STATUSES.has(manifest.status) || !manifest.release_id) {
    throw new Error("published release is incomplete");
  }
  void loadLatestResearch(manifest);
  void loadLatestNews(manifest);
  const bootstrapName = Array.isArray(manifest.bootstrap_artifacts) && manifest.bootstrap_artifacts.includes("bootstrap.json")
    ? "bootstrap.json" : "";
  if (!bootstrapName) {
    return { manifest, snapshot: await loadLegacyPublishedRelease(manifest), legacy: true };
  }
  const bootstrapText = await loadVerifiedArtifactText(manifest, bootstrapName, { timeoutMs: 8000 });
  performanceMark("bootstrap-verified");
  const bootstrap = JSON.parse(bootstrapText);
  if (!["1.0", "1.1"].includes(String(bootstrap.schema_version || "")) || String(bootstrap.release_id || "") !== String(manifest.release_id)) {
    throw new Error("bootstrap release identity mismatch");
  }
  if (String(bootstrap.snapshot_id || "") !== String(manifest.market_snapshot_id || "")) {
    throw new Error("bootstrap snapshot does not match release");
  }
  const maxBytes = Number(manifest.bootstrap_contract?.max_bytes || 150 * 1024);
  if (new TextEncoder().encode(bootstrapText).byteLength > maxBytes) throw new Error("bootstrap artifact exceeds performance budget");
  saveLastGoodBootstrap(manifest, bootstrapText);
  window.releaseManifest = manifest;
  return {
    manifest,
    snapshot: bootstrap,
    legacy: false,
    deferred: loadFullRelease(manifest).then((snapshot) => {
      performanceMark("full-release-verified");
      return { snapshot };
    }).catch((error) => ({ error })),
  };
};

const renderLoadedSnapshot = async (snapshot, { historical = false } = {}) => {
  const hasAlertDeepLink = Boolean(new URLSearchParams(window.location.search).get("alert"));
  render(snapshot, { deferAlert: hasAlertDeepLink });
  performanceMark(hasAlertDeepLink ? "alert-shell-rendered" : "bootstrap-rendered");
  const navigationStart = window.performance?.timeOrigin || Date.now();
  recordLoadMetric(hasAlertDeepLink ? "alert-shell" : "bootstrap", Date.now() - navigationStart);
  if (hasAlertDeepLink) await applyDeepLink(snapshot);
  if (hasAlertDeepLink) performanceMark("alert-rendered");
  if (!historical && !hasAlertDeepLink) setReleaseHealth("", "ready");
};

const startPublishedRelease = async () => {
  const hasAlertDeepLink = Boolean(new URLSearchParams(window.location.search).get("alert"));
  const savedResearch = await readLastGoodResearch();
  if (savedResearch) {
    latestResearchState = { status: "cached", report: savedResearch.report, manifest: savedResearch.manifest, message: "正在核對最新研究版本。" };
    renderResearch();
  }
  const savedNews = await readLastGoodNews();
  if (savedNews) {
    latestNewsState = { status: "cached", data: savedNews.data, manifest: savedNews.manifest, message: "正在核對最新市場新聞。" };
    renderLatestNewsPanels();
  }
  // Local storage is only used after a previous SHA-256 verification.  It is
  // a fast paint source, never a notification-eligibility or delivery source.
  const cached = await readLastGoodBootstrap();
  let cachedRendered = false;
  if (cached) {
    window.releaseManifest = cached.manifest;
    void loadLatestNews(cached.manifest);
    await renderLoadedSnapshot(cached.bootstrap);
    cachedRendered = true;
    const savedAt = cached.saved_at ? new Date(cached.saved_at).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "未知";
    if (!hasAlertDeepLink) {
      setText("data-status", "已驗證快取");
      setReleaseHealth(`已顯示最後驗證版本（${savedAt}）；正在核對最新資料。`, "degraded");
    }
  }
  try {
    const loaded = await loadPublishedRelease();
    // A cached release remains visible while the manifest is checked.  Avoid
    // replacing it with the same bytes and causing a visible layout flash.
    if (!cachedRendered || String(loaded.manifest.release_id) !== String(cached?.manifest?.release_id || "")) {
      await renderLoadedSnapshot(loaded.snapshot);
    }
    if (loaded.deferred) {
      const completed = await loaded.deferred;
      if (completed.error) {
        if (!hasAlertDeepLink) setReleaseHealth(`首屏已載入；其餘資料背景更新失敗（${completed.error.message}）。`, "degraded");
        return;
      }
      await renderLoadedSnapshot(completed.snapshot);
    }
  } catch (error) {
    if (cachedRendered) {
      if (!hasAlertDeepLink) setReleaseHealth("目前沿用最後驗證版本；最新資料暫時無法取得。", "degraded");
      return;
    }
    const saved = await readLastGoodRelease();
    if (saved) {
      window.releaseManifest = saved.manifest;
      render(saved.snapshot);
      const savedAtValue = saved.manifest.created_at || saved.saved_at;
      const savedAt = savedAtValue ? new Date(savedAtValue).toLocaleString("zh-TW", { timeZone: "Asia/Taipei", hour12: false }) : "未知";
      setText("data-status", "資料降級");
      setText("market-focus", "目前沿用上一個成功版本；本輪資料不可觸發高風險快訊。");
      setReleaseHealth(`資料降級｜最後成功 ${savedAt}｜來源失敗：${error.message}`, "degraded");
      return;
    }
    setText("data-status", "來源失敗");
    setText("market-focus", "本輪資料無法取得，暫不判斷市場風險。");
    setReleaseHealth(`發布資料不完整｜${error.message}｜目前不可觸發高風險快訊`, "error");
  }
};

startPublishedRelease();
// Revalidate the published release every 60s while visible so a new slot /
// monitor snapshot appears without reopening the Mini App.  The manifest
// fetch already bypasses cache generations; this only re-runs that check.
window.setInterval(() => {
  if (document.visibilityState === "visible" && !window.__notificationDeepLinkDeadline) {
    startPublishedRelease();
  }
}, 60000);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") startPublishedRelease();
});
