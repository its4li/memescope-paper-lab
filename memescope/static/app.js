// MemeScope Paper Lab - read-only dashboard client.
// The UI never sends orders, keys, or wallet data anywhere. Provider strings
// are escaped before insertion into HTML.

const state = {
  tab: "dashboard",
  tokens: [],
  journal: null,
  backtest: null,
};

const TOKEN_LIMITS = {
  PAPER_BUY_CANDIDATE: "واجد شرایط (کاغذی)",
  HOLD_INSUFFICIENT_DATA: "توقف - داده ناکافی",
  REJECT: "رد شده",
};

const FACTOR_LABELS = {
  authorities: "اختیار ضرب و انجماد",
  liquidity_lock: "قفل/سوزاندن نقدشوندگی",
  holder_concentration: "تمرکز دارندگان",
  pool_depth_impact: "عمق استخر و اثر قیمت",
  pair_age: "سن جفت",
  buy_sell_balance: "تعادل خرید و فروش",
  unique_wallets: "کیف پول‌های یکتا",
  wash_volume: "حجم مشکوک به واش",
  developer_history: "تاریخ کیف پول توسعه‌دهنده",
};

const STATUS_LABELS = { PASS: "قبول", WARN: "هشدار", FAIL: "رد", UNKNOWN: "نامشخص" };
const TRADE_STATUS_LABELS = { OPEN: "باز", CLOSED: "بسته" };
const ORDER_STATUS_LABELS = { FILLED: "پرشده", PARTIAL: "پرشده جزئی", REJECTED: "ردشده", BLOCKED: "مسدود" };
const SCAN_STATUS_LABELS = {
  COMPLETED: "کامل",
  COMPLETED_PARTIAL: "کامل جزئی — صف/پوشش ناقص",
  COMPLETED_PARTIAL_WITH_ERRORS: "کامل جزئی با خطا",
  COMPLETED_WITH_ERRORS: "کامل با خطا",
  FAILED: "ناموفق",
  RUNNING: "در حال اجرا",
};

const READINESS_FIELD_LABELS = {
  mint_authority: "اختیار ضرب",
  freeze_authority: "اختیار انجماد",
  lp_lock_verifiable: "اثبات قفل/سوزاندن LP",
  top10_holder_pct: "تمرکز ۱۰ دارندهٔ برتر",
  estimated_price_impact_pct: "اثر قیمت در اندازهٔ quote",
  unique_wallets: "تعداد کیف‌پول یکتا",
  wash_trade_repeat_ratio: "نسبت تکرار کیف‌پول (heuristic)",
};

function el(id) {
  return document.getElementById(id);
}

function esc(value) {
  return String(value === null || value === undefined ? "" : value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function fmt(value, digits = 2) {
  if (value === null || value === undefined || value === "") return "UNKNOWN";
  const num = Number(value);
  if (!Number.isFinite(num)) return esc(value);
  return num.toLocaleString("en-US", { maximumFractionDigits: digits });
}

function fmtTime(value) {
  if (!value) return "UNKNOWN";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return esc(value);
  const local = date.toLocaleString("fa-IR", { dateStyle: "short", timeStyle: "medium" });
  return `${esc(local)} <span class="muted small">(UTC: ${esc(value)})</span>`;
}

function setBanner(message, isError) {
  const banner = el("banner");
  if (!message) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  banner.classList.toggle("error", Boolean(isError));
  banner.textContent = message;
}

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function loadDashboard() {
  const [data, readiness] = await Promise.all([
    api("/api/dashboard"),
    api("/api/readiness"),
  ]);
  const paper = data.paper || {};
  el("card-cash").textContent = fmt(paper.cash_balance_usd, 4);
  el("card-realized").textContent = fmt(paper.realized_pnl_usd, 4);
  const metrics = paper.metrics || {};
  el("card-trades").textContent =
    `${fmt(metrics.closed_trade_count, 0)} / ${fmt(metrics.win_rate === null || metrics.win_rate === undefined ? "UNKNOWN" : metrics.win_rate, 2)}`;
  el("card-netpnl").textContent = fmt(metrics.net_pnl_after_assumed_costs_usd, 4);
  el("metrics-body").innerHTML = metricsHtml(metrics);
  el("metrics-note").textContent = [metrics.sample_warning, metrics.assumptions_note].filter(Boolean).join(" ");

  const freshness = data.provider_freshness || {};
  const providerStatus = data.provider_status || freshness;
  const scan = data.last_scan;
  const providerName = data.provider ? data.provider.name : "UNKNOWN";
  const dataLabel = providerStatus.data_label || (data.synthetic ? "SYNTHETIC_FIXTURE" : "LIVE_PROVIDER_DATA");
  const sourceFreshness = providerStatus.source_freshness || "UNKNOWN";
  const freshnessClass = sourceFreshness === "FRESH" ? "status-PASS" : "status-WARN";
  const lastErrorHtml = providerStatus.last_error
    ? `<span class="status-FAIL">${esc(providerStatus.last_error)}</span>` +
      ` <span class="muted small">${fmtTime(providerStatus.last_error_at)}</span>`
    : '<span class="status-PASS">ندارد</span>';
  const returnedCount = providerStatus.last_scan_returned_count !== null &&
    providerStatus.last_scan_returned_count !== undefined
    ? providerStatus.last_scan_returned_count
    : (scan ? scan.tokens_seen : null);
  el("card-provider").innerHTML =
    `${esc(providerName)} <span class="muted small">(${esc(dataLabel)})</span>` +
    ` <span class="${freshnessClass}">${esc(sourceFreshness)}</span><br>` +
    `<span class="muted small">آخرین مشاهده: ${fmtTime(providerStatus.latest_observation_at)}` +
    `${providerStatus.age_seconds === null || providerStatus.age_seconds === undefined ? "" : ` — عمر: ${fmt(providerStatus.age_seconds, 0)} ثانیه`}</span><br>` +
    `<span class="muted small">آخرین موفقیت: ${fmtTime(providerStatus.last_success_at)}</span><br>` +
    `<span class="muted small">آخرین خطا: ${lastErrorHtml}</span><br>` +
    `<span class="muted small">تعداد رکوردها: ${fmt(providerStatus.record_count, 0)}</span><br>` +
    `<span class="muted small">در صف ارزیابی: ${fmt(providerStatus.pending_evaluation_count, 0)}</span><br>` +
    `<span class="muted small">آخرین اسکن: ${fmt(returnedCount, 0)} استخر برگشتی از سرویس‌دهنده</span>` +
    `<div class="muted small">${esc(providerStatus.coverage_note || "")}</div>`;

  const scanCoverage = scan && scan.meta && scan.meta.coverage ? scan.meta.coverage : null;
  const scanCoverageHtml = scanCoverage
    ? `<div class="muted small">بازگشتی: ${fmt(scanCoverage.returned, 0)} — ارزیابی‌شده: ${fmt(scanCoverage.evaluated, 0)}` +
      ` — در صف/معوق: ${fmt(scanCoverage.queued, 0)} — خارج‌شده: ${fmt(scanCoverage.excluded, 0)}</div>`
    : "";
  el("card-scan").innerHTML = scan
    ? `${esc(SCAN_STATUS_LABELS[scan.status] || scan.status)} <span class="muted small">دیده‌شده: ${fmt(scan.tokens_seen, 0)}</span>${scanCoverageHtml}`
    : "هنوز اسکنی انجام نشده";
  el("card-recon").innerHTML = data.reconciliation && data.reconciliation.ok
    ? '<span class="status-PASS">متراکم</span>'
    : `<span class="status-FAIL">ناهماهنگ</span> <span class="small muted">${esc((data.reconciliation && data.reconciliation.errors || []).join(", "))}</span>`;

  const ready = readiness.ready_for_live_paper_entries === true;
  const coverage = readiness.critical_field_coverage || {};
  const fieldRows = Object.entries(coverage).map(([name, item]) => {
    const status = item.status === "AVAILABLE" ? "PASS" : item.status === "PARTIAL" ? "WARN" : "FAIL";
    return `<span class="status-${status}">${esc(READINESS_FIELD_LABELS[name] || name)}: ${esc(item.status)} (${fmt(item.available_snapshots, 0)}/${fmt(item.latest_scan_snapshots, 0)})</span>`;
  }).join("<br>");
  const birdeye = readiness.birdeye_holder || {};
  const usage = birdeye.monthly_usage || {};
  const entitlementLabel = birdeye.entitlement_status === "VERIFIED_BY_SUCCESSFUL_RESPONSE"
    ? "پاسخ موفق مشاهده شده"
    : birdeye.entitlement_status === "NOT_CONFIGURED_OPTIONAL"
      ? "اختیاری؛ بدون کلید غیرفعال و بدون درخواست"
      : "تأییدنشده";
  const holderUsageLabel = birdeye.entitlement_status === "NOT_CONFIGURED_OPTIONAL"
    ? "مصرف Birdeye: صفر؛ هیچ درخواستی ارسال نشده"
    : `مصرف CU: ${fmt(usage.compute_units_used, 0)} / ${fmt(usage.monthly_compute_unit_budget, 0)}؛ باقی‌مانده: ${fmt(usage.compute_units_remaining, 0)}؛ سقف ${fmt(birdeye.max_requests_per_scan, 0)} درخواست/اسکن`;
  const solanaHolderRpc = readiness.solana_holder_rpc || {};
  const holderSourceNote = (readiness.top10_holder_source_assessment || {}).note || "";
  const rugcheckSourceNote = (readiness.rugcheck_holder_source_assessment || {}).note || "";
  const lpLockSourceNote = (readiness.lp_lock_source_assessment || {}).note || "";
  const uniqueWalletSourceNote = (readiness.unique_wallet_source_assessment || {}).note || "";
  const washTradeSourceNote = (readiness.wash_trade_source_assessment || {}).note || "";
  const blockers = (readiness.blockers || []).map((item) => {
    const field = item.startsWith("CRITICAL_FIELD_MISSING:") ? item.split(":").slice(1).join(":") : item;
    const translations = {
      NO_LIVE_SNAPSHOTS_IN_LATEST_SCAN: "در اسکن اخیر snapshot زنده‌ای ثبت نشده",
      CURRENT_PROVIDER_IS_SYNTHETIC: "منبع فعلی داده نمایشی/سینتیک است",
      LIVE_MARKET_DATA_NOT_FRESH: "دادهٔ بازار زنده تازه نیست",
      LIVE_PAPER_MODE_DISABLED: "حالت paper با دادهٔ زنده خاموش است",
      REQUIRED_LIVE_QUOTES_DISABLED: "quote زندهٔ لازم برای paper خاموش است",
      NO_PAPER_BUY_CANDIDATE_IN_LATEST_SCAN: "در اسکن اخیر کاندیدای تأییدشدهٔ ریسک وجود ندارد",
      PAPER_LEDGER_RECONCILIATION_FAILED: "دفتر paper با ledger تطبیق ندارد",
    };
    return translations[item] || (item.startsWith("CRITICAL_FIELD_MISSING:")
      ? `دادهٔ بحرانی موجود نیست: ${READINESS_FIELD_LABELS[field] || field}`
      : item);
  });
  el("card-readiness").innerHTML =
    `<span class="${ready ? "status-PASS" : "status-FAIL"}">${ready ? "آماده" : "مسدود: آمادگی محصول کامل نیست"}</span><br>` +
    `<span class="small muted">منبع بازار: ${esc((readiness.live_market_data || {}).source_freshness || "UNKNOWN")}؛ کاندیدای دارای همهٔ فیلدها: ${fmt(readiness.fully_ready_candidates_in_latest_scan, 0)}؛ کاندیدای مجاز ریسک: ${fmt(readiness.paper_buy_candidates_in_latest_scan, 0)}</span><br>` +
    `<span class="small muted">Holder Birdeye (اختیاری): ${birdeye.configured_enabled ? "فعال" : "خاموش"}؛ کلید محیطی: ${birdeye.credential_configured ? "تنظیم‌شده" : "ندارد"}؛ ${entitlementLabel}</span><br>` +
    `<span class="small muted">Holder RPC Solana: ${solanaHolderRpc.configured_enabled ? "فعال با endpoint صریح" : "خاموش"}؛ گیت slot دقیق و تطبیق supply اجباری؛ حداکثر ${fmt(solanaHolderRpc.max_mints_per_scan, 0)} mint/اسکن</span><br>` +
    `<span class="small muted">${holderUsageLabel}</span><br>` +
    `<div class="small muted">${esc(holderSourceNote)}</div>` +
    `<div class="small muted">RugCheck: ${esc(rugcheckSourceNote)}</div>` +
    `<div class="small muted">LP: ${esc(lpLockSourceNote)}</div>` +
    `<div class="small muted">کیف‌پول‌های یکتا: ${esc(uniqueWalletSourceNote)}</div>` +
    `<div class="small muted">واش‌ترید: ${esc(washTradeSourceNote)}</div>` +
    `<div class="small">${fieldRows || "هنوز دادهٔ زنده‌ای برای سنجش پوشش نیست."}</div>` +
    `<div class="small status-FAIL">${blockers.length ? blockers.map(esc).join("؛ ") : "مانع بحرانی ثبت نشده"}</div>` +
    `<div class="small muted">هزینه/لغزش paper کالیبرهٔ fill واقعی نیست؛ هزینهٔ شبکه به USD افزوده نشده است.</div>`;

  const errors = data.recent_errors || [];
  setBanner(
    errors.length ? `خطاهای اخیر سرویس‌دهنده: ${errors.join(" | ")}` : null,
    Boolean(errors.length)
  );

  const pos = data.open_position;
  const posBody = el("position-body");
  if (pos && pos.position) {
    const p = pos.position;
    const netPnl = pos.net_unrealized_pnl_usd;
    const grossPnl = pos.gross_unrealized_pnl_usd;
    const exitCosts = pos.estimated_exit_costs_usd;
    const valuationNote = pos.valuation_status === "ESTIMATED"
      ? "ارزش خالص با کسر کارمزد و لغزش تخمینی خروج محاسبه شده است."
      : pos.valuation_status === "ESTIMATED_EXIT_BLOCKED_BY_LIQUIDITY"
        ? "خروج در نقدشوندگی فعلی مسدود می‌شود؛ ارزش خالص فقط یک برآورد است."
        : "بدون داده تازه، ارزش خالص UNKNOWN است و صفر در نظر گرفته نمی‌شود.";
    posBody.innerHTML = `
      <tr>
        <td>${esc(p.symbol)}</td>
        <td class="num">${fmt(p.quantity, 10)}</td>
        <td class="num">${fmt(p.entry_fill_price_usd, 10)}</td>
        <td class="num">${fmt(p.stop_loss_price_usd, 10)}</td>
        <td class="num">${netPnl === null || netPnl === undefined ? "UNKNOWN" : fmt(netPnl, 4)}
          <div class="muted small">ناخالص: ${grossPnl === null || grossPnl === undefined ? "UNKNOWN" : fmt(grossPnl, 4)}</div>
          <div class="muted small">هزینه خروج: ${exitCosts === null || exitCosts === undefined ? "UNKNOWN" : fmt(exitCosts, 4)}</div>
        </td>
        <td>${fmtTime(p.opened_at)}</td>
        <td class="muted small">${valuationNote}</td>
      </tr>`;
  } else {
    posBody.innerHTML = '<tr><td colspan="7" class="muted">موقعیت بازی کاغذی باز نیست</td></tr>';
  }
}

function percentOrUnknown(value, digits = 2) {
  if (value === null || value === undefined) return "UNKNOWN";
  const num = Number(value);
  return Number.isFinite(num) ? `${fmt(num * 100, digits)}%` : "UNKNOWN";
}

function drawdownSourceLabel(metrics) {
  const source = metrics.max_drawdown_source;
  if (source === "PORTFOLIO_EQUITY_AT_MARKS") {
    return `بر پایه ${fmt(metrics.equity_mark_count, 0)} نقطه ارزش‌گذاری (موجودی نقد + ارزش خالص موقعیت باز)`;
  }
  if (source === "CLOSED_TRADES_ONLY") {
    return "فقط معاملات بسته‌شده — افت درون معامله باز دیده نمی‌شود";
  }
  return "نامشخص";
}

function metricsHtml(metrics) {
  const pfNote = {
    defined: "",
    undefined_no_losses: " (تعریف‌نشده: بدون معامله زیان‌ده)",
    undefined_no_trades: " (تعریف‌نشده: بدون معامله)",
  }[metrics.profit_factor_note] || "";
  const rows = [
    ["تعداد معاملات بسته‌شده", fmt(metrics.closed_trade_count, 0)],
    ["حجم نمونه", fmt(metrics.sample_size, 0)],
    ["نرخ برد (توصیفی)", percentOrUnknown(metrics.win_rate)],
    ["سود/زیان خالص پس از هزینه‌های فرضی (دلار)", fmt(metrics.net_pnl_after_assumed_costs_usd, 4)],
    ["میانگین معامله برنده (دلار)", metrics.average_win_usd === null || metrics.average_win_usd === undefined ? "UNKNOWN" : fmt(metrics.average_win_usd, 4)],
    ["میانگین معامله بازنده (دلار)", metrics.average_loss_usd === null || metrics.average_loss_usd === undefined ? "UNKNOWN" : fmt(metrics.average_loss_usd, 4)],
    ["انتظار ریاضی هر معامله (دلار)", metrics.expectancy_per_closed_trade_usd === null || metrics.expectancy_per_closed_trade_usd === undefined ? "UNKNOWN" : fmt(metrics.expectancy_per_closed_trade_usd, 4)],
    ["ضریب سود", metrics.profit_factor === null || metrics.profit_factor === undefined ? `UNKNOWN${pfNote}` : fmt(metrics.profit_factor, 3)],
    [
      "حداکثر افت سرمایه (دلار / درصد)",
      `${fmt(metrics.max_drawdown_usd, 4)} / ${fmt(metrics.max_drawdown_pct, 2)}%` +
        ` <span class="muted small">(${drawdownSourceLabel(metrics)})</span>`,
    ],
    ["سود/زیان باز ناخالص (دلار)", metrics.open_gross_unrealized_pnl_usd === null || metrics.open_gross_unrealized_pnl_usd === undefined ? "UNKNOWN" : fmt(metrics.open_gross_unrealized_pnl_usd, 4)],
    ["برآورد کارمزد و لغزش خروج (دلار)", metrics.open_net_unrealized_pnl_usd === null || metrics.open_unrealized_pnl_usd === null || metrics.open_unrealized_pnl_usd === undefined ? "UNKNOWN" : fmt(Number(metrics.open_gross_unrealized_pnl_usd) - Number(metrics.open_net_unrealized_pnl_usd), 4)],
    ["سود/زیان باز خالص پس از هزینه‌های خروج (دلار)", metrics.open_net_unrealized_pnl_usd === null || metrics.open_net_unrealized_pnl_usd === undefined ? "UNKNOWN" : fmt(metrics.open_net_unrealized_pnl_usd, 4)],
  ];
  return rows.map(([label, value]) => `<tr><td>${esc(label)}</td><td class="num">${value}</td></tr>`).join("");
}

function keyMetric(item, name, digits) {
  const fields = (item.snapshot && item.snapshot.fields) || {};
  const field = fields[name];
  return field && field.value !== null && field.value !== undefined ? fmt(field.value, digits) : "UNKNOWN";
}

async function loadTokens() {
  const data = await api("/api/tokens?limit=200");
  state.tokens = data.items || [];
  const body = el("tokens-body");
  if (!state.tokens.length) {
    body.innerHTML = '<tr><td colspan="11" class="muted">هنوز ارزی ارزیابی نشده است</td></tr>';
    return;
  }
  body.innerHTML = state.tokens.map((item) => {
    const reasons = (item.reasons || []).join("، ");
    const labelText = TOKEN_LIMITS[item.label] || item.label;
    return `
      <tr>
        <td>${esc(item.symbol)}</td>
        <td class="num">${fmt(item.score, 1)}</td>
        <td class="label-${esc(item.label)}">${esc(labelText)}</td>
        <td class="num">${keyMetric(item, "price_usd", 6)}</td>
        <td class="num">${keyMetric(item, "liquidity_usd", 0)}</td>
        <td class="num">${keyMetric(item, "volume_24h_usd", 0)}</td>
        <td class="num">${fmt(item.data_age_seconds, 0)}</td>
        <td class="num">${fmt(item.assessed_at ? item.assessed_at : "UNKNOWN")}</td>
        <td>${item.synthetic ? '<span class="badge synthetic">SYNTHETIC</span>' : "read-only"}</td>
        <td class="small muted">${esc(reasons.slice(0, 80) || "—")}</td>
        <td><details><summary>شواهد</summary><div class="evidence">${renderEvidence(item)}</div></details></td>
      </tr>`;
  }).join("");
}

function yesNo(value) {
  return value === true ? "بله" : value === false ? "خیر" : "نامشخص";
}

function valueOrUnknown(value, unit = "") {
  return value === null || value === undefined ? "UNKNOWN" : `${fmt(value, 6)}${unit}`;
}

function factorPersian(factor) {
  const e = factor.evidence || {};
  switch (factor.factor) {
    case "authorities":
      return `اختیار ضرب: ${esc(e.mint_authority || "UNKNOWN")}؛ اختیار انجماد: ${esc(e.freeze_authority || "UNKNOWN")}`;
    case "liquidity_lock":
      return `قابل تأیید: ${yesNo(e.verifiable)}؛ قفل: ${valueOrUnknown(e.lp_locked_usd, " دلار")}؛ سوزانده: ${valueOrUnknown(e.lp_burned_usd, " دلار")}؛ نسبت پوشش: ${valueOrUnknown(e.secured_ratio, "")}`;
    case "holder_concentration":
      return `سهم ۱۰ دارنده برتر: ${valueOrUnknown(e.top10_pct, "٪")}؛ بزرگ‌ترین دارنده: ${valueOrUnknown(e.top1_pct, "٪")}؛ سقف‌ها: ${fmt(e.max_top10_pct, 1)}٪ / ${fmt(e.max_top1_pct, 1)}٪`;
    case "pool_depth_impact":
      return `نقدشوندگی: ${valueOrUnknown(e.liquidity_usd, " دلار")} (حداقل ${fmt(e.min_liquidity_usd, 0)} دلار)؛ اثر تخمینی ۱۰۰۰ دلار: ${valueOrUnknown(e.estimated_price_impact_pct, "٪")} (حداکثر ${fmt(e.max_price_impact_pct, 2)}٪)`;
    case "pair_age":
      return `سن جفت: ${e.pair_age_seconds === null || e.pair_age_seconds === undefined ? "UNKNOWN" : fmt(e.pair_age_seconds, 0) + " ثانیه"}؛ بازه: ${fmt(e.min_age_seconds, 0)} تا ${fmt(e.max_age_seconds, 0)} ثانیه`;
    case "buy_sell_balance":
      return `خرید: ${valueOrUnknown(e.buys_24h, "")}؛ فروش: ${valueOrUnknown(e.sells_24h, "")}؛ نسبت: ${valueOrUnknown(e.buy_sell_ratio, "")}؛ بازه مجاز: ${fmt(e.min_ratio, 2)} تا ${fmt(e.max_ratio, 2)}`;
    case "unique_wallets":
      return `کیف پول یکتا: ${valueOrUnknown(e.unique_wallets, "")} از ${valueOrUnknown(e.total_txns, "")} تراکنش؛ نسبت: ${valueOrUnknown(e.wallet_txn_ratio, "")}؛ حداقل‌ها: ${fmt(e.min_unique_wallets, 0)} و ${fmt(e.min_wallet_txn_ratio, 2)}`;
    case "wash_volume":
      return `نسبت تکرار کیف پول: ${valueOrUnknown(e.repeat_ratio, "")} (آستانه ${fmt(e.wash_trade_repeat_ratio, 2)})؛ حجم/نقدشوندگی: ${valueOrUnknown(e.volume_to_liquidity_ratio, "")} (آستانه ${fmt(e.max_volume_to_liquidity_ratio, 1)}). این فقط یک نشانهٔ اکتشافی است، نه اثبات واش‌تریدینگ.`;
    case "developer_history":
      return `تاریخ تأییدشده: ${yesNo(e.history_verified)}؛ پیوند تأییدشده: ${yesNo(e.link_verified)}؛ رویدادهای قبلی: ${valueOrUnknown(e.prior_rugs, "")}. بدون شاهد تأییدشده هیچ ادعایی دربارهٔ کیف پول توسعه‌دهنده مطرح نمی‌شود.`;
    default:
      return esc((factor.observed || []).join(" "));
  }
}

function renderEvidence(item) {
  const rows = (item.breakdown || []).map((factor) => {
    const status = factor.status;
    return `
      <div>
        <strong>${esc(FACTOR_LABELS[factor.factor] || factor.factor)}</strong>
        <span class="muted small">(${esc(factor.factor)})</span>
        <span class="status-${esc(status)}">[${esc(STATUS_LABELS[status] || status)}]</span>
        <span class="muted">وزن: ${fmt(factor.weight, 1)} / امتیاز: ${fmt(factor.points, 1)}</span>
        <div>${factorPersian(factor)}</div>
        <div class="small muted">کدهای دلیل: ${esc((factor.reasons || []).join(", "))}</div>
      </div>`;
  });
  const fields = (item.snapshot && item.snapshot.fields) || {};
  const provenance = Object.entries(fields).map(([name, field]) => {
    const value = field.value === null || field.value === undefined ? "UNKNOWN" : String(field.value);
    return `
      <tr>
        <td>${esc(name)}</td>
        <td>${esc(value)}</td>
        <td>${esc(field.source)}</td>
        <td>${fmtTime(field.observed_at)}</td>
        <td>${field.verified ? "تأییدشده" : "تأییدنشده"}</td>
        <td>${field.synthetic ? "SYNTHETIC" : "read-only"}</td>
      </tr>`;
  }).join("");
  const missing = (item.missing_critical || []).length
    ? `<div class="small status-FAIL">فیلدهای بحرانی ناشناخته: ${esc(item.missing_critical.join("، "))}</div>`
    : "";
  return `
    <div>${rows.join("<hr>")}</div>${missing}
    <details>
      <summary>منبع، زمان مشاهده و وضعیت تأیید هر فیلد</summary>
      <table>
        <thead><tr><th>فیلد</th><th>مقدار</th><th>منبع</th><th>زمان مشاهده (UTC + محلی)</th><th>تأیید</th><th>نوع</th></tr></thead>
        <tbody>${provenance}</tbody>
      </table>
    </details>`;
}

async function loadJournal() {
  const data = await api("/api/journal?limit=200");
  const tradesBody = el("trades-body");
  const trades = data.trades || [];
  if (!trades.length) {
    tradesBody.innerHTML = '<tr><td colspan="12" class="muted">هنوز معامله کاغذی ثبت نشده است</td></tr>';
  } else {
    tradesBody.innerHTML = trades.map((trade) => {
      const feeTotal = Number(trade.entry_fee_usd || 0) + Number(trade.exit_fee_usd || 0);
      const slipTotal = Number(trade.entry_slippage_usd || 0) + Number(trade.exit_slippage_usd || 0);
      return `
        <tr>
          <td>${esc(trade.symbol)}</td>
          <td>${esc(TRADE_STATUS_LABELS[trade.status] || trade.status)}</td>
          <td class="num small">${fmtTime(trade.opened_at)}</td>
          <td class="num small">${trade.closed_at ? fmtTime(trade.closed_at) : "—"}</td>
          <td class="num">${fmt(trade.entry_fill_price_usd, 10)}</td>
          <td class="num">${trade.exit_fill_price_usd === null || trade.exit_fill_price_usd === undefined ? "—" : fmt(trade.exit_fill_price_usd, 10)}</td>
          <td class="small">${esc(trade.entry_reason)}</td>
          <td class="small">${esc(trade.exit_reason || "—")}</td>
          <td class="num">${fmt(feeTotal, 6)}</td>
          <td class="num">${fmt(slipTotal, 6)}</td>
          <td class="num">${trade.status === "CLOSED" ? fmt(trade.pnl_before_costs_usd, 6) : "—"}</td>
          <td class="num">${trade.status === "CLOSED" ? fmt(trade.realized_pnl_usd, 6) : "—"}</td>
        </tr>`;
    }).join("");
  }
  const body = el("journal-body");
  const orders = data.orders || [];
  if (!orders.length) {
    body.innerHTML = '<tr><td colspan="8" class="muted">هنوز سفارش کاغذی ثبت نشده است</td></tr>';
  } else {
    body.innerHTML = orders.map((order) => `
      <tr>
        <td class="num small">${fmtTime(order.created_at)}</td>
        <td>${esc(order.symbol)}</td>
        <td>${order.side === "BUY" ? "خرید" : "فروش"}</td>
        <td>${esc(ORDER_STATUS_LABELS[order.status] || order.status)}</td>
        <td class="num small">${esc(order.reason)}</td>
        <td class="num">${fmt(order.filled_notional_usd, 4)}</td>
        <td class="num">${fmt(order.fee_usd, 4)}</td>
        <td><details><summary>مفروضات و جزئیات</summary><div class="evidence"><pre class="small">${esc(JSON.stringify(order.details || {}, null, 2))}</pre></div></details></td>
      </tr>`).join("");
  }
  const ledgerBody = el("ledger-body");
  const ledger = data.ledger || [];
  ledgerBody.innerHTML = ledger.length
    ? ledger.map((entry) => `
        <tr>
          <td class="num small">${fmtTime(entry.created_at)}</td>
          <td class="small">${esc(entry.entry_type)}</td>
          <td class="num">${fmt(entry.cash_delta_usd, 6)}</td>
          <td class="num">${fmt(entry.balance_after_usd, 6)}</td>
          <td class="small muted">${esc(entry.memo)}</td>
          <td>${entry.synthetic ? "SYNTHETIC" : ""}</td>
        </tr>`).join("")
    : '<tr><td colspan="6" class="muted">دفتر کل خالی است</td></tr>';
}

async function loadBacktest() {
  const data = await api("/api/backtest");
  state.backtest = data.report;
  renderBacktest();
}

function renderBacktest() {
  const container = el("backtest-container");
  const report = state.backtest;
  if (!report) {
    container.innerHTML = '<p class="muted">هنوز بک‌تست اجرا نشده است. با دکمه زیر فقط روی داده سینتیک اجرا کنید.</p>';
    return;
  }
  const m = report.metrics || {};
  const coverage = report.coverage || {};
  container.innerHTML = `
    <div class="banner">بک‌تست فقط روی داده سینتیک است و هیچ‌گونه پیش‌بینی بازده واقعی نیست.</div>
    <table>
      <thead><tr><th>معیار</th><th>مقدار</th></tr></thead>
      <tbody>${metricsHtml(m)}</tbody>
    </table>
    <p class="small muted">${esc([m.sample_warning, m.assumptions_note].filter(Boolean).join(" "))}</p>
    <p class="small muted">پوشش داده: ${fmt(coverage.bar_count, 0)} کندل، ${fmt(coverage.token_count, 0)} توکن نمادین؛ ${esc(coverage.survivorship_limit || "")}</p>
    <p class="small muted">تطبیق دفتر کل: ${report.reconciled ? "بله" : "خیر"} — منبع: ${esc(report.data_source)}</p>
    <h3 class="small">مفروضات</h3>
    <ul class="small muted">${(report.assumptions || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`;
}

async function runScan() {
  const button = el("btn-scan");
  button.disabled = true;
  try {
    const result = await api("/api/scans", { method: "POST" });
    setBanner(
      result.status === "BUSY"
        ? "اسکن دیگری در حال اجراست؛ تلاش بعدی بعد از آزاد شدن قفل."
        : `اسکن انجام شد: ${result.status}، توکن‌ها: ${result.tokens_seen}`,
      result.status === "BUSY" || (result.errors || []).length > 0
    );
    await Promise.all([loadDashboard(), loadTokens()]);
  } catch (error) {
    setBanner(`خطا در اجرای اسکن: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function runBacktest() {
  const button = el("btn-backtest");
  button.disabled = true;
  try {
    const report = await api("/api/backtest", { method: "POST" });
    state.backtest = report;
    renderBacktest();
  } catch (error) {
    setBanner(`خطا در بک‌تست: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function closePosition() {
  const phrase = window.prompt("برای بستن موقعیت کاغذی عبارت CLOSE PAPER POSITION را وارد کنید:");
  if (phrase === null) return;
  try {
    const result = await api("/api/paper/close", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: phrase }),
    });
    setBanner(`نتیجه بستن موقعیت: ${result.status} ${result.reason || ""}`, !result.ok);
    await loadDashboard();
  } catch (error) {
    setBanner(`خطا: ${error.message}`, true);
  }
}

async function loadEvaluation() {
  const data = await api("/api/evaluations/latest");
  renderEvaluation(data.report);
}

function renderEvaluation(report) {
  const container = el("evaluation-container");
  if (!report) {
    container.innerHTML = '<p class="muted">هنوز ارزیابی اجرا نشده است. با دکمهٔ «اجرای ارزیابی» گزارش ساخته می‌شود.</p>';
    return;
  }
  const m = report.metrics || {};
  const sample = report.sample || {};
  const viability = report.viability || {};
  const baseline = report.baseline || {};
  const segments = (report.segments && report.segments.segments) || [];
  const candidates = report.candidates || [];
  const sources = (report.data_sources || []).map((src) =>
    `${esc(src.source)} (${src.synthetic ? "SYNTHETIC" : "provider"}; snapshots=${fmt(src.snapshot_count, 0)}، raw=${fmt(src.raw_response_count, 0)}، کندل=${fmt(src.ohlcv_candle_count, 0)})`
  ).join(" | ");
  const baselineHtml = baseline.available
    ? `<p>خط پایهٔ خرید و نگهداری با میانگین برابر (نشانه‌های پایانی کندل، غیرقابل‌اجرا): ${fmt(baseline.equal_weight_net_return_pct, 4)}٪ خالص، ${fmt(baseline.equal_weight_gross_return_pct, 4)}٪ ناخالص، ${fmt(baseline.pool_count, 0)} استخر؛ ${esc(baseline.execution_quality || "")}</p>`
    : `<p class="muted">خط پایه در دسترس نیست: ${esc(baseline.reason || "UNKNOWN")}</p>`;
  const segmentRows = segments.map((seg) => `
    <tr>
      <td>${esc(seg.name)}</td>
      <td class="num">${fmt(seg.closed_trade_count, 0)}</td>
      <td class="num">${percentOrUnknown(seg.win_rate)}</td>
      <td class="num">${fmt(seg.net_pnl_after_assumed_costs_usd, 4)}</td>
      <td class="num">${seg.expectancy_per_closed_trade_usd === null || seg.expectancy_per_closed_trade_usd === undefined ? "UNKNOWN" : fmt(seg.expectancy_per_closed_trade_usd, 4)}</td>
      <td class="small muted">${esc(seg.sample_warning || seg.note || "")}</td>
    </tr>`).join("");
  const candidateRows = candidates.map((item) => `
    <tr>
      <td>${esc(item.symbol)}</td>
      <td><span class="label-${esc(item.label)}">${esc(TOKEN_LIMITS[item.label] || item.label)}</span></td>
      <td class="num">${item.score === null || item.score === undefined ? "—" : fmt(item.score, 1)}</td>
      <td class="num">${fmtTime(item.first_seen_at)}</td>
      <td>${item.traded ? "بله" : "خیر"}</td>
      <td class="small muted">${esc((item.reasons || []).slice(0, 4).join(", "))}</td>
    </tr>`).join("");
  container.innerHTML = `
    <div class="banner">این گزارش فقط شواهد معاملات کاغذی است و اثبات سوددهی یا پیش‌بینی بازده نیست. ${esc(report.synthetic_warning || (report.mixed_sources ? "منابع سینتیک و واقعی مخلوط‌اند؛ برچسب هر منبع را ببینید." : ""))}</div>
    <table>
      <tr><th>وضعیت شواهد</th><td>${esc(viability.status || "UNKNOWN")} <div class="small muted">${esc((viability.reasons || []).join(", "))}</div></td></tr>
      <tr><th>نمونه</th><td class="num">استخرهای کشف‌شده: ${fmt(sample.discovered_pools, 0)}؛ کاندیداها: ${fmt(sample.candidates, 0)}؛ معاملات بسته: ${fmt(sample.closed_trades, 0)}</td></tr>
      <tr><th>زمان حضور در بازار</th><td class="num">${fmt(sample.exposure_seconds, 2)} ثانیه (${sample.exposure_fraction === null || sample.exposure_fraction === undefined ? "UNKNOWN" : fmt(Number(sample.exposure_fraction) * 100, 2) + "%"})</td></tr>
      <tr><th>منابع داده</th><td class="small">${sources || "—"}</td></tr>
      <tr><th>هش قواعد ثابت</th><td class="num small">${esc((report.rules && report.rules.hash) || "")}</td></tr>
    </table>
    <h3 class="small">معیارها</h3>
    <table><thead><tr><th>معیار</th><th>مقدار</th></tr></thead><tbody>${metricsHtml(m)}</tbody></table>
    <p class="small muted">${esc([m.sample_warning, m.assumptions_note].filter(Boolean).join(" "))}</p>
    <h3 class="small">خط پایه</h3>
    <div class="small">${baselineHtml}</div>
    <h3 class="small">تفکیک زمانی (قواعد بدون بهینه‌سازی روی دورهٔ آزمون)</h3>
    <table>
      <thead><tr><th>بخش</th><th>معاملات</th><th>نرخ برد</th><th>سود خالص</th><th>انتظار ریاضی</th><th>هشدار</th></tr></thead>
      <tbody>${segmentRows || '<tr><td colspan="6" class="muted">—</td></tr>'}</tbody>
    </table>
    <h3 class="small">همهٔ کاندیداهای کشف‌شده (شامل توقف و ردشده)</h3>
    <table>
      <thead><tr><th>نماد</th><th>برچسب</th><th>امتیاز</th><th>اولین مشاهدهٔ محلی</th><th>معامله‌شده</th><th>دلایل</th></tr></thead>
      <tbody>${candidateRows || '<tr><td colspan="6" class="muted">—</td></tr>'}</tbody>
    </table>
    <h3 class="small">محدودیت‌ها</h3>
    <ul class="small muted">${(report.limitations || []).map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`;
}

async function runEvaluation() {
  const button = el("btn-evaluation-run");
  button.disabled = true;
  try {
    const report = await api("/api/evaluations/run", { method: "POST" });
    renderEvaluation(report);
  } catch (error) {
    setBanner(`خطا در ارزیابی: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

const TAB_LOADERS = {
  dashboard: loadDashboard,
  tokens: loadTokens,
  journal: loadJournal,
  backtest: loadBacktest,
  evaluation: loadEvaluation,
};

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll("nav.tabs button").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === tab);
  });
  document.querySelectorAll("main > section").forEach((section) => {
    section.hidden = section.dataset.tab !== tab;
  });
  TAB_LOADERS[tab]().catch((error) => setBanner(`خطا در بارگذاری: ${error.message}`, true));
}

document.querySelectorAll("nav.tabs button").forEach((button) => {
  button.addEventListener("click", () => switchTab(button.dataset.tab));
});
el("btn-scan").addEventListener("click", runScan);
el("btn-backtest").addEventListener("click", runBacktest);
el("btn-close-position").addEventListener("click", closePosition);
el("btn-evaluation-run").addEventListener("click", runEvaluation);

switchTab("dashboard");
