"use strict";
// Радар: выпуск → досье → карточка → экономика. Без внешних библиотек; все расчёты — radar-core.

const $ = (s, el = document) => el.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n, d = 0) => (n === null || n === undefined || Number.isNaN(n)) ? "—" : Number(n).toLocaleString("ru-RU", { maximumFractionDigits: d, minimumFractionDigits: d });
const mln = (n) => n === null || n === undefined ? "—" : fmt(n / 1e6, 1) + " млн ₽";
const link = (url, text) => url && /^https?:/.test(url) ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(text || url)}</a>` : esc(text || url || "—");
const dt = (s) => { const m = String(s || "").match(/^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?/); return m ? [m[3], m[2], m[1]].filter(Boolean).join(".") : "—"; };
async function api(path) {
  const r = await fetch(path);
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

const RU = {
  decision: { DEVELOP: "Собственная разработка", LICENSE: "Лицензирование", MANUFACTURE: "Производство", WATCH: "Наблюдать", WAIT: "Ждать", DEPRIORITIZE: "Снизить приоритет" },
  tier: { TIER_A: "A", TIER_B: "B", TIER_C: "C" },
  cohort: { CONFIRMED: "подтверждено", HYPOTHESIS: "гипотеза", UNMAPPED: "не сопоставлено" },
  event: { NEW_PROTOCOL: "новый протокол", RECRUITMENT_START: "старт набора", FIRST_IN_HUMAN_DATA: "первые данные у людей",
           PHASE2_TARGET_POPULATION_START: "КИ в целевой когорте", INTERIM_RESULTS: "промежуточные результаты", FINAL_RESULTS: "итоговые результаты",
           NEGATIVE_RESULTS: "отрицательные результаты", TRIAL_TERMINATED: "КИ прекращено", TRIAL_SUSPENDED: "КИ приостановлено", TRIAL_WITHDRAWN: "КИ отозвано",
           SUBMISSION: "подача заявки", SUBMISSION_ACCEPTED: "заявка принята", APPROVAL: "одобрение", NEW_INDICATION: "новое показание",
           REJECTION: "отказ", WITHDRAWAL: "отзыв", STATUS_CHANGE: "обновление записи", OTHER: "прочее" },
  modality: { SMALL_MOLECULE: "малая молекула", PEPTIDE: "пептид", PROTEIN: "белок", MONOCLONAL_ANTIBODY: "антитело", ADC: "конъюгат ADC",
              RADIOPHARMACEUTICAL: "радиофармпрепарат", CELL_THERAPY: "клеточная терапия", GENE_THERAPY: "генная терапия", MRNA_LNP: "мРНК/LNP",
              PLASMID_DNA: "плазмида", OTHER: "другое", UNSPECIFIED: "не определена" },
  grls: { REGISTERED: "зарегистрирован", NOT_REGISTERED: "не зарегистрирован", NOT_VERIFIED: "не сверен", UNKNOWN: "неизвестно" },
  phase: { EARLY_PHASE1: "0/I", PHASE1: "I", PHASE1_2: "I/II", PHASE2: "II", PHASE2_3: "II/III", PHASE3: "III", PHASE4: "IV", NOT_APPLICABLE: "—", UNKNOWN: "?" },
  trial: { NOT_YET_RECRUITING: "набор не начат", RECRUITING: "идёт набор", ENROLLING_BY_INVITATION: "набор по приглашению",
           ACTIVE_NOT_RECRUITING: "идёт, набор закрыт", COMPLETED: "завершено", SUSPENDED: "приостановлено", TERMINATED: "прекращено", WITHDRAWN: "отозвано", UNKNOWN: "неизвестно" },
  state: { LOCALIZED: "локализованный", M0_HORMONE_SENSITIVE: "M0, гормоночувствительный", BCR: "биохим. рецидив", MHSPC: "мГЧРПЖ", CRPC: "КРРПЖ",
           NMCRPC: "нмКРРПЖ", MCRPC: "мКРРПЖ", ADT_CANDIDATE: "показана АДТ", METASTATIC_UNSPECIFIED: "метастатический" },
  step: { BASE_PATIENTS: "База когорты", TESTED: "Протестированы", MUTATION_POSITIVE: "С нужной мутацией", ELIGIBLE: "Подходят по критериям", STARTED: "Начали терапию" },
  scenario: { PESSIMISTIC: "Пессимистичный", BASE: "Базовый", OPTIMISTIC: "Оптимистичный" },
  source: { ctgov: "CT.gov", openfda: "FDA", pubmed: "PubMed", jrct: "jRCT", chictr: "ChiCTR", cde: "CDE", grls: "ГРЛС" },
  sens: { PRICE_RUB: "Цена за цикл, ₽", SHARE: "Доля назначений", LAUNCH_YEAR: "Год запуска" },
  rule: { DEV_CODE: "код разработки", INN: "МНН", SYNONYM: "синоним", NEW: "новая молекула", CONFLICT: "конфликт — проверить" },
};
const GOOD = new Set(["DEVELOP", "LICENSE", "MANUFACTURE"]);
const decision = (d) => `<span class="${GOOD.has(d) ? "pos" : d === "DEPRIORITIZE" ? "neg" : ""}">${esc(RU.decision[d] || d)}</span>`;
const phase = (p) => `<span class="mono">${esc(RU.phase[p] || p)}</span>`;
const trialStatus = (s) => `<span class="${s === "TERMINATED" || s === "WITHDRAWN" ? "neg" : ""}">${esc(RU.trial[s] || s || "—")}</span>`;

// Происхождение данных: ● наблюдение, ◐ оценка, ○ нет данных.
const PV = { OBSERVED: ["●", "obs", "наблюдение — из источника"], ESTIMATED: ["◐", "est", "оценка или допущение"],
             MISSING: ["○", "miss", "нет данных — вес исключён, не ноль"], NOT_EXTRACTED: ["○", "miss", "не извлечено"],
             NOT_APPLICABLE: ["○", "miss", "неприменимо"] };
const pv = (k) => { const [g, c, t] = PV[k] || PV.MISSING; return `<span class="pv ${c}" title="${esc(t)}">${g}</span>`; };

// Тексты ядра — человеческими словами: коды критериев, рангов, событий и статусов.
const CRIT = { EFFICACY: "эффективность", SAFETY: "безопасность", DESIGN: "дизайн КИ", REG_MOMENTUM: "регуляторная динамика",
  COHORT_SIZE: "размер когорты", UNMET_NEED_RF: "потребность в РФ", CAGR: "динамика когорты", DENSITY_5Y: "плотность конкурентов",
  TIME_GAP: "отставание от лидера", DIFFERENTIATION: "дифференциация", PATENT_WINDOW: "патентное окно", OWNER_TYPE: "правообладатель",
  UMBRELLA_RISK: "зонтичные патенты", MODALITY_FIT: "совпадение с мощностями", ECONOMICS_HTA: "экономика", FUNDING_CHANNEL: "канал финансирования" };
function human(t) {
  return String(t)
    .replace(/TIER_([ABC])/g, "ранг $1")
    .replace(/DataConfidence/g, "полнота данных").replace(/PotentialScore/g, "балл")
    .replace(/\b([A-Z][A-Z_0-9]{2,})\s*\((\d+(?:\.\d+)?)\)/g, (m, code, w) => CRIT[code] ? `${CRIT[code]} (вес ${Math.round(+w * 100)} %)` : m)
    .replace(/\b[A-Z][A-Z_0-9]{3,}\b/g, (m) => CRIT[m] || RU.scenario[m]?.toLowerCase() || RU.event[m] || RU.trial[m] || (RU.phase[m] ? "фаза " + RU.phase[m] : null) || RU.decision[m]?.toLowerCase() || m)
    .replace(/(\d+)\.(\d)%/g, "$1,$2 %")
    .replace(/(\d)\.(\d)/g, "$1,$2");
}

// Значок «i»: справка по клику. Абзацы разделяются «|».
const info = (text) => text ? `<button type="button" class="i" data-i="${esc(human(text))}">i</button>` : "";
const pop = $("#infopop");
let popOwner = null;
document.addEventListener("click", (e) => {
  const b = e.target.closest(".i[data-i]");
  if (!b) return;
  e.preventDefault();
  if (popOwner === b && pop.matches(":popover-open")) { pop.hidePopover(); return; }
  pop.innerHTML = b.dataset.i.split("|").map((p) => `<p>${esc(p.trim())}</p>`).join("");
  pop.showPopover();
  const r = b.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
  pop.style.left = Math.max(8, Math.min(r.left - 12, innerWidth - w - 8)) + "px";
  pop.style.top = (r.bottom + h + 12 < innerHeight ? r.bottom + 6 : Math.max(8, r.top - h - 6)) + "px";
  popOwner?.setAttribute("aria-expanded", "false");
  b.setAttribute("aria-expanded", "true");
  popOwner = b;
});
pop.addEventListener("toggle", (e) => { if (e.newState === "closed") popOwner?.setAttribute("aria-expanded", "false"); });

const busy = (btn, on) => { if (btn) btn.disabled = on; };
let state = { release: null };

// ---------- вкладки ----------
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
function showTab(name) {
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + name));
  if (name === "pathway" && $("#pathway").src === "about:blank") $("#pathway").src = "/pathway";
  if (name === "sources") renderSources();
}

// ---------- срезы и выпуск ----------
async function loadWindows() {
  const w = await api("/api/windows");
  state.windows = w;
  const sel = $("#snapshot");
  const list = w.snapshots.filter((s) => s.window_start);
  sel.innerHTML = list.map((s) => `<option value="${esc(s.id)}">${esc(s.id)} · ${dt(s.window_start)}–${dt(s.window_end)} · ${fmt(s.n_raw)} записей</option>`).join("")
    + `<option value="">свой период</option>`;
  const lastWeekly = list.filter((s) => s.kind === "WEEKLY").pop() || list[list.length - 1];
  sel.value = lastWeekly ? lastWeekly.id : "";
  pickWindow();
}
function pickWindow() {
  const s = (state.windows?.snapshots || []).find((x) => x.id === $("#snapshot").value);
  if (s) { $("#from").value = s.window_start; $("#to").value = s.window_end; }
}

async function loadRelease() {
  busy($("#release-btn"), true);
  $("#release-meta").textContent = "Считаю выпуск…";
  $("#cands tbody").innerHTML = "";
  try {
    state.release = await api(`/api/release?from=${$("#from").value}&to=${$("#to").value}&top=300`);
    renderRelease();
  } catch (e) {
    $("#release-meta").innerHTML = `<span class="err">Выпуск не построен: ${esc(e.message)}</span>`;
  } finally { busy($("#release-btn"), false); }
}

function coverage(r) {
  const w = r.warnings.join(" | ");
  const fetched = [...w.matchAll(/(\w+) (OK|EMPTY|FAILED|BLOCKED|NOT_IMPLEMENTED|SKIPPED_OFFLINE) \((\d+)\)/g)].map((m) => ({ src: m[1], st: m[2], n: +m[3] }));
  const ok = fetched.filter((f) => f.st === "OK" || f.st === "EMPTY");
  const no = fetched.filter((f) => f.st === "NOT_IMPLEMENTED" || f.st === "BLOCKED");
  const bad = fetched.filter((f) => f.st === "FAILED");
  const cn = w.match(/Китае: (\d+), в Японии: (\d+)/);
  const evaluated = w.match(/оценено кандидатов: (\d+)/);
  return { ok, no, bad, cn: cn ? [+cn[1], +cn[2]] : null, evaluated: evaluated ? +evaluated[1] : null };
}

function renderRelease() {
  const r = state.release; if (!r) return;
  const area = $("#area").value, onlyNew = $("#only-new").checked, top = +$("#top").value || 15;
  const areaOf = (c) => c.ui?.area || "";
  let list = r.candidates.filter((c) => !area || (area === "oncology" ? areaOf(c) === "oncology" : areaOf(c).startsWith(area)));
  if (onlyNew) list = list.filter((c) => !c.ui?.in_reference);
  list = list.slice(0, top);
  const cov = coverage(r);
  const lowData = list.filter((c) => (c.score_breakdown?.gate?.triggers || []).some((t) => t.code === "LOW_DATA_CONFIDENCE")).length;
  $("#release-meta").innerHTML = `
    <span>Окно <b>${dt(r.window.from)}–${dt(r.window.to)}</b></span>
    <span>${cov.ok.map((f) => `${esc(RU.source[f.src] || f.src)} <b>${fmt(f.n)}</b>`).join(" · ")}</span>
    ${cov.cn ? `<span>КИ с центрами в Китае <b>${fmt(cov.cn[0])}</b>, в Японии <b>${fmt(cov.cn[1])}</b></span>` : ""}
    ${cov.bad.length ? `<span class="err">сбой: ${cov.bad.map((f) => esc(RU.source[f.src] || f.src)).join(", ")}</span>` : ""}
    ${info([`Формула ${r.scoring_version}, выпуск сформирован ${r.generated_at}.`,
            cov.no.length ? `Без открытого API: ${cov.no.map((f) => RU.source[f.src] || f.src).join(", ")} — Китай и Япония видны через CT.gov и номера КИ в публикациях.` : "",
            `Оценено кандидатов: ${cov.evaluated ?? "—"}. Срезы: ${r.snapshot_ids.join(", ")}.`].filter(Boolean).join("|"))}
    ${lowData === list.length && list.length ? `<span>Полнота данных ниже 70 % у всех строк — ранг A недоступен ${info("Чаще всего не хватает патентного поиска по РФ/ЕАПВ и частот НЯ ≥ 3. Эти данные добавляются в досье экспертной оценкой с источником.")}</span>` : ""}`;
  $("#cands tbody").innerHTML = list.map((c, i) => {
    const b = c.score_breakdown || {};
    const stop = b.gate?.status === "REJECT";
    const main = c.events.find((e) => e.event_type !== "STATUS_CHANGE") || c.events[0];
    return `<tr class="click" data-id="${esc(c.canonical_molecule_id)}">
      <td class="num muted">${i + 1}</td>
      <td><b>${esc(c.inn)}</b>${c.inn_ru ? ` <span class="muted">${esc(c.inn_ru)}</span>` : ""}${c.ui?.in_reference ? "" : '<span class="new">новая</span>'}
        ${(c.dev_codes || []).length ? `<div class="mono muted">${esc(c.dev_codes.slice(0, 3).join(", "))}</div>` : ""}</td>
      <td>${esc(RU.modality[c.modality] || c.modality)}</td>
      <td class="num">${fmt(c.score, 1)}</td>
      <td class="num">${fmt(b.data_confidence, 0)} %<span class="meter"><i style="width:${Math.round(b.data_confidence || 0)}%"></i></span></td>
      <td>${decision(c.decision)} <span class="muted">· ${esc(RU.tier[b.tier] || "—")}</span>${stop ? ' <span class="neg">· стоп</span>' : ""}</td>
      <td>${main ? `${esc(RU.event[main.event_type] || main.event_type)} <span class="muted mono">${dt(main.event_date || main.publication_date)}</span>` : "—"}
        ${c.events.length > 1 ? `<span class="muted"> · ещё ${c.events.length - 1}</span>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="empty">В этом окне нет кандидатов с событиями. Расширьте период или снимите фильтры.</td></tr>`;
  $("#cands tbody").querySelectorAll("tr.click").forEach((tr) => tr.addEventListener("click", () => openDossier(tr.dataset.id)));
}

// ---------- досье ----------
async function openDossier(id) {
  showTab("dossier");
  $("#dossier").innerHTML = `<p class="empty">Загружаю досье…</p>`;
  try {
    const c = state.release?.candidates.find((x) => x.canonical_molecule_id === id);
    const d = await api(`/api/molecule/${encodeURIComponent(id)}`);
    let sim = null;
    if (d.scenarios.length) {
      const base = d.scenarios.find((s) => /BASE/.test(s.scenario_id)) || d.scenarios[0];
      try { sim = await api(`/api/simulate?scenario=${encodeURIComponent(base.scenario_id)}`); } catch (e) { sim = { error: e.message }; }
    }
    $("#dossier").innerHTML = renderDossier(c, d, sim);
    $("#dossier").querySelectorAll("[data-scenario]").forEach((b) => b.addEventListener("click", () => {
      $("#scenario").value = b.dataset.scenario; onScenario(); showTab("econ");
    }));
  } catch (e) {
    $("#dossier").innerHTML = `<p class="empty err">Досье не открылось: ${esc(e.message)}</p>`;
  }
}

function renderDossier(c, d, sim) {
  const m = d.molecule, b = c?.score_breakdown;
  const trials = d.trials;
  const lead = trials[0];
  const crits = b ? b.blocks.flatMap((x) => x.criteria) : [];
  const missing = crits.filter((x) => x.score === null);
  const cohorts = [...new Map(trials.filter((t) => t.cohort_node_id || t.disease_state).map((t) => [t.cohort_node_id || t.disease_state, t])).values()];
  const epi = Object.fromEntries(d.epidemiology.map((e) => [e.indicator_code, e]));
  const ep = (e) => e.value !== null
    ? `${esc(e.endpoint_code)}${e.progression_kind ? " " + esc(e.progression_kind) : ""} <span class="mono">HR ${fmt(e.value, 2)}${e.ci_low !== null ? ` (${fmt(e.ci_low, 2)}–${fmt(e.ci_high, 2)})` : ""}</span>`
    : `<span class="muted">${pv("NOT_EXTRACTED")}${esc(e.endpoint_code)}</span>`;
  return `
  <h1>${esc(m.inn)}${m.inn_ru ? ` <span class="muted" style="font-weight:400">${esc(m.inn_ru)}</span>` : ""}</h1>
  <div class="sub">${esc(RU.modality[m.modality] || m.modality)}${m.dev_codes.length ? ` · <span class="mono">${esc(m.dev_codes.join(", "))}</span>` : ""}
    · ${m.in_reference ? "есть в эталонном справочнике РПЖ" : '<span class="pos">найдена радаром</span>'}
    ${m.synonyms.length ? info("Синонимы: " + m.synonyms.slice(0, 10).join(", ")) : ""}</div>

  ${b ? `<div class="verdict">
      <div><span class="k">Решение</span><span class="v">${decision(c.decision)}</span> ${info(b.decision_reason)}</div>
      <div><span class="k">Балл</span><span class="v">${fmt(c.score, 1)}</span></div>
      <div><span class="k">Полнота данных</span><span class="v">${fmt(b.data_confidence, 0)} %</span></div>
      <div><span class="k">Ранг</span><span class="v">${esc(RU.tier[b.tier])}</span></div>
      ${b.gate.triggers.length ? `<div><span class="k">Стоп-факторы</span><span class="v ${b.gate.status === "REJECT" ? "neg" : ""}" style="font-size:15px">${b.gate.triggers.length}</span> ${info(b.gate.triggers.map((t) => t.explanation).join("|"))}</div>` : ""}
    </div>
    ${missing.length ? `<p class="gaps">Решение изменят данные: <b>${missing.slice(0, 6).map((x) => esc(x.label.split(" (")[0])).join(", ")}</b>${missing.length > 6 ? ` и ещё ${missing.length - 6}` : ""}
      ${info(missing.map((x) => `${x.label}: ${x.reason}`).join("|"))}</p>` : ""}`
    : `<p class="gaps">Молекулы нет в текущем выпуске — показаны данные базы без оценки.</p>`}

  <h2>1. Когорта пациентов</h2>
  ${cohorts.length ? `<table class="grid"><thead><tr><th>Узел маршрута</th><th>Состояние</th><th>Сопоставление</th><th>КИ</th></tr></thead><tbody>
    ${cohorts.map((t) => `<tr><td>${esc(t.cohort_label || t.cohort_node_id || "—")}</td><td>${esc(RU.state[t.disease_state] || "—")}</td>
      <td>${esc(RU.cohort[t.cohort_status])} ${info(t.cohort_rule)}</td><td class="mono">${link(t.source_url, t.registry_id)}</td></tr>`).join("")}</tbody></table>`
    : `<p class="muted">Узел маршрута не сопоставлен. Условия КИ: ${esc(lead?.population || "—")}.</p>`}
  ${epi.NEW_PATIENTS_REGISTERED ? `<div class="figures">
      <div><span class="k">Впервые взяты на учёт, C61, ${epi.NEW_PATIENTS_REGISTERED.year}</span><span class="v">${fmt(epi.NEW_PATIENTS_REGISTERED.value)}</span> <span class="d">пациентов</span></div>
      ${epi.REGISTERED_TUMORS ? `<div><span class="k">Зарегистрировано ЗНО</span><span class="v">${fmt(epi.REGISTERED_TUMORS.value)}</span> <span class="d">опухолей</span></div>` : ""}
      ${epi.CONTINGENT_EOY ? `<div><span class="k">На учёте на конец года</span><span class="v">${fmt(epi.CONTINGENT_EOY.value)}</span></div>` : ""}
      ${epi.STAGE_IV ? `<div><span class="k">Стадия IV, % от ЗНО</span><span class="v">${fmt(epi.STAGE_IV.value, 1)}</span></div>` : ""}
      <div style="align-self:center">${info("Источник: сборник МНИОИ им. Герцена под ред. Каприна, табл. 51.|Впервые взятые на учёт (пациенты) ≠ зарегистрированные ЗНО (опухоли).|Контингент на учёте ≠ 5-летняя выживаемость.|Стадия IV включает IVA (N1M0, регионарные лимфоузлы) и IVB (M1, отдалённые метастазы).")}</div>
    </div>` : ""}

  <h2>2. Препарат и схема лечения ${info(`Журнал сшивки: ${d.dedup_log.length} записей источников отнесены к этой молекуле. Подробности — под таблицей.`)}</h2>
  <table class="grid"><thead><tr><th>КИ</th><th>Роль</th><th>Экспериментальная группа</th><th>Контроль</th><th>Спонсор</th></tr></thead><tbody>
    ${trials.slice(0, 12).map((t) => `<tr><td class="mono">${link(t.source_url, t.acronym || t.registry_id)}</td>
      <td>${esc({ EXPERIMENTAL: "исследуемая", CONTROL: "контроль", BOTH_ARMS: "в обеих группах", UNSPECIFIED: "не указана" }[t.role] || "—")}</td>
      <td>${esc(t.experimental_arm || "—")}</td><td>${esc(t.control_arm || "нет контрольной группы")}</td><td class="muted">${esc(t.sponsor || "—")}</td></tr>`).join("")}
  </tbody></table>
  ${d.dedup_log.length ? `<details><summary>Журнал сшивки молекулы, ${d.dedup_log.length}</summary>
    <table class="grid"><thead><tr><th>Название в источнике</th><th>Правило</th><th>Ключ</th><th>Запись</th></tr></thead><tbody>
    ${d.dedup_log.map((l) => `<tr><td>${esc(l.name_raw)}</td><td class="${l.match_rule === "CONFLICT" ? "neg" : ""}">${esc(RU.rule[l.match_rule] || l.match_rule)}</td>
      <td class="mono muted">${esc(l.match_key || "")}</td><td class="mono">${link(l.source_url, l.external_id)}</td></tr>`).join("")}</tbody></table></details>` : ""}

  <h2>3. Клинические доказательства ${info(c?.comparability_note || lead?.comparability_note || "")}</h2>
  <table class="grid"><thead><tr><th>КИ</th><th>Фаза</th><th>Статус</th><th class="num">N</th><th>Центры</th><th>Конечные точки, внутри КИ</th></tr></thead><tbody>
    ${trials.slice(0, 15).map((t) => `<tr><td><span class="mono">${link(t.source_url, t.acronym || t.registry_id)}</span><div class="muted">${esc((t.title || "").slice(0, 100))}</div></td>
      <td>${phase(t.phase)}</td><td>${trialStatus(t.overall_status)}${t.why_stopped ? " " + info("Причина остановки (из реестра): " + t.why_stopped) : ""}</td>
      <td class="num">${t.n_enrolled ?? "—"}</td><td class="muted">${esc(t.countries.slice(0, 4).join(", ") || "—")}${t.countries.length > 4 ? ` +${t.countries.length - 4}` : ""}</td>
      <td>${t.endpoints.map(ep).join("<br>") || "—"}</td></tr>`).join("")}
  </tbody></table>
  ${c?.events.length ? `<h2>События окна ${info("У каждого события хранятся три даты: события, публикации в источнике и загрузки в радар.|Δ — изменение приоритета по таблице весов событий.")}</h2>
    <ul class="events">${c.events.map((e) => `<li><span class="mono">${dt(e.event_date || e.publication_date)}</span>
      <span>${esc(RU.event[e.event_type] || e.event_type)}</span><span>${esc(e.reason)} ${info(`Дата события: ${dt(e.event_date)}|Публикация в источнике: ${dt(e.publication_date)}|Загрузка в радар: ${dt(e.load_date)}`)}</span>
      <span class="mono ${e.priority_delta < 0 ? "neg" : "muted"}">${e.priority_delta > 0 ? "+" : ""}${fmt(e.priority_delta, 1)} · ${link(e.source_url, "источник")}</span></li>`).join("")}</ul>` : ""}

  <h2>4. Годовая потребность в РФ</h2>
  ${sim && !sim.error ? `<p class="muted">Сценарий <span class="mono">${esc(sim.scenario_id)}</span>: ${esc(sim.cohort_name)} ${info(sim.inputs.assumptions_source)}</p>
    <div class="figures">
      <div><span class="k">Бюджет плательщика РФ, ${sim.inputs.horizon_years} лет</span><span class="v">${mln(sim.totals.payer_budget_rub)}</span></div>
      <div><span class="k">Выручка «Изварино Фарма», ${sim.inputs.horizon_years} лет ${info("Отдельный контур: с бюджетом плательщика не складывается.")}</span><span class="v">${mln(sim.totals.company_revenue_rub)}</span></div>
      <div><span class="k">LTV на начавшего терапию</span><span class="v">${fmt(sim.totals.company_ltv_rub)} ₽</span></div>
      <div><span class="k">Расчёт рекомендует</span><span class="v">${decision(sim.decision)}</span></div>
    </div>
    <button type="button" class="btn" data-scenario="${esc(sim.scenario_id)}">Открыть расчёт и пересчитать</button>`
    : sim?.error ? `<p class="err">Расчёт не выполнен: ${esc(sim.error)}</p>`
    : `<p class="muted">Сценарий экономики не задан ${info("Сценарий добавляется в таблицу допущений (radar-ingest/seed_analyst.py или импорт Excel). После этого расчёт появится здесь и в критерии «Экономика».")}</p>`}

  <h2>5. Продуктовая гипотеза и контекст РФ</h2>
  <dl class="kv">
    <dt>Статус в ГРЛС</dt><dd>${d.rf_context ? `${esc(RU.grls[d.rf_context.grls_status])} ${info(d.rf_context.source_note || "")}` : "не проверялся"}</dd>
    <dt>Регистрации в РФ</dt><dd>${d.rf_registrations.map((r) => `${esc(r.product_details || r.inn_or_regimen)} — ${esc(RU.grls[r.grls_status])}`).join("<br>") || "—"}</dd>
    <dt>Патенты РФ/ЕАПВ</dt><dd>${d.rf_context?.patents_json ? esc(d.rf_context.patents_json) : `${pv("MISSING")} поиск не проводился ${info("Отсутствие поиска не означает отсутствия патентов.")}`}</dd>
    <dt>Профиль производства</dt><dd>${esc((crits.find((x) => x.code === "MODALITY_FIT") || {}).reason || "—")}</dd>
    <dt>Экспертные оценки</dt><dd>${d.analyst_inputs.map((a) => `${esc(a.criterion_code)} ${a.score}/5 ${info(a.reason)} ${link(a.source_url, "источник")}`).join("<br>") || "нет"}</dd>
  </dl>

  ${b ? `<h2>Раскладка оценки ${info("16 критериев в 5 блоках. Вклад — баллы после перевзвешивания по критериям с данными; сумма вкладов равна баллу.")}</h2>
  <p class="legend">${pv("OBSERVED")} наблюдение · ${pv("ESTIMATED")} оценка · ${pv("MISSING")} нет данных</p>
  <table class="grid"><thead><tr><th>Критерий</th><th class="num">Балл</th><th class="num">Вклад</th><th>Основание</th></tr></thead><tbody>
    ${b.blocks.map((blk) => `<tr class="group"><td>${esc(blk.label)}</td><td class="num">вес ${fmt(blk.weight * 100, 0)} %</td>
        <td class="num">${blk.contribution === null ? "—" : fmt(blk.contribution, 1)}</td><td></td></tr>
      ${blk.criteria.map((x) => `<tr><td>${pv(x.status)} ${esc(x.label)}</td><td class="num">${x.score === null ? '<span class="muted">—</span>' : x.score + "/5"}</td>
        <td class="num">${x.contribution === null ? "—" : fmt(x.contribution, 1)}</td><td>${info(x.reason)} ${x.source_url ? link(x.source_url, "источник") : ""}</td></tr>`).join("")}`).join("")}
  </tbody></table>
  <details><summary>Лог расчёта</summary><pre class="log">${b.log.map(esc).join("\n")}</pre></details>` : ""}`;
}

// ---------- экономика ----------
async function loadScenarios() {
  const list = await api("/api/scenarios");
  state.scenarios = list;
  $("#scenario").innerHTML = list.map((s) => `<option value="${esc(s.scenario_id)}">${esc(s.scenario_id)} — ${esc(s.cohort_name)}</option>`).join("");
  $("#scenario").value = (list.find((s) => s.scenario_id === "PARP_MCRPC_BASE") || list[0] || {}).scenario_id || "";
  if (list.length) onScenario();
  else $("#econ").innerHTML = `<p class="empty">Сценариев нет. Добавьте их в таблицу допущений.</p>`;
}

async function onScenario() {
  const sc = $("#scenario").value;
  $("#econ-status").textContent = "Считаю…";
  try {
    const sim = await api(`/api/simulate?scenario=${encodeURIComponent(sc)}`);
    state.base = sim;
    const p = sim.inputs.price_rub;
    Object.assign($("#price"), { min: Math.round(p * 0.2), max: Math.round(p * 2.5), step: Math.max(1, Math.round(p / 200)), value: p });
    $("#share").value = sim.inputs.share;
    Object.assign($("#year"), { min: sim.years[0].year, max: sim.years[sim.years.length - 1].year, value: sim.inputs.launch_year });
    showOutputs();
    renderEcon(sim);
    $("#econ-status").textContent = "";
  } catch (e) { $("#econ-status").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
}

function showOutputs() {
  $("#price-out").textContent = fmt(+$("#price").value) + " ₽";
  $("#share-out").textContent = fmt(+$("#share").value * 100, 0) + " %";
  $("#year-out").textContent = $("#year").value;
}

async function recalc() {
  showOutputs();
  $("#econ").classList.add("busy");
  $("#econ-status").textContent = "Пересчёт…";
  const q = `scenario=${encodeURIComponent($("#scenario").value)}&price=${$("#price").value}&share=${$("#share").value}&launch_year=${$("#year").value}`;
  try { renderEcon(await api("/api/simulate?" + q)); $("#econ-status").textContent = ""; }
  catch (e) { $("#econ-status").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  finally { $("#econ").classList.remove("busy"); }
}

function renderEcon(s) {
  const base = state.base;
  const delta = (a, b) => base && s !== base && Math.abs(a - b) > 1 ? `<span class="d">${a >= b ? "+" : "−"}${fmt(Math.abs(a - b) / 1e6, 1)} млн к исходному</span>` : "";
  const pe = s.pharmacoeconomics;
  const why = (s.warnings.find((w) => w.startsWith("рекомендация")) || "").replace(/^рекомендация: \w+ — /, "");
  $("#econ").innerHTML = `
    <div class="verdict">
      <div><span class="k">Расчёт рекомендует</span><span class="v">${decision(s.decision)}</span> ${info(why)}</div>
      <div><span class="k">Бюджет плательщика РФ за окно</span><span class="v">${mln(s.totals.payer_budget_rub)}</span> ${delta(s.totals.payer_budget_rub, base?.totals.payer_budget_rub)}</div>
      <div><span class="k">Выручка компании за окно ${info("Отдельный контур: с бюджетом плательщика не складывается.")}</span><span class="v">${mln(s.totals.company_revenue_rub)}</span> ${delta(s.totals.company_revenue_rub, base?.totals.company_revenue_rub)}</div>
      <div><span class="k">LTV на пациента</span><span class="v">${fmt(s.totals.company_ltv_rub)} ₽</span></div>
      <div><span class="k">CAGR стартов</span><span class="v">${s.cagr === null ? "—" : fmt(s.cagr * 100, 1) + " %"}</span></div>
    </div>
    <div class="two">
      <div><h2>Воронка когорты ${info("База — наблюдение (пациенты, не ЗНО); доли перехода — допущения сценария. Пустой шаг не применяется: доля 1, а не 0.")}</h2>
        <table class="grid"><thead><tr><th>Шаг</th><th class="num">Доля</th><th class="num">Пациентов</th></tr></thead><tbody>
        ${s.funnel.map((f) => `<tr><td>${pv(f.data_kind)} ${esc(RU.step[f.step] || f.step)}</td><td class="num">${f.rate === null ? "—" : fmt(f.rate * 100, 1) + " %"}</td><td class="num">${fmt(f.patients, 1)}</td></tr>`).join("")}
        </tbody></table></div>
      <div><h2>Пороги смены решения</h2>
        <table class="grid"><thead><tr><th>Параметр</th><th class="num">Сейчас</th><th class="num">Порог</th><th>Ниже</th><th>Выше</th></tr></thead><tbody>
        ${s.sensitivity.map((r) => `<tr><td>${esc(RU.sens[r.parameter] || r.parameter)} ${info(r.note || "")}</td>
          <td class="num">${r.parameter === "SHARE" ? fmt(r.current * 100, 0) + " %" : r.parameter === "LAUNCH_YEAR" ? r.current : fmt(r.current)}</td>
          <td class="num">${r.threshold === null ? "не меняется" : r.parameter === "SHARE" ? fmt(r.threshold * 100, 1) + " %" : r.parameter === "LAUNCH_YEAR" ? r.threshold : fmt(r.threshold)}</td>
          <td>${decision(r.decision_below)}</td><td>${decision(r.decision_above)}</td></tr>`).join("")}
        </tbody></table></div>
    </div>
    <h2>По годам ${info("Старты распределены по месяцам; стартовавшие в июле попадают в бюджет года только за июль–декабрь.")}</h2>
    <table class="grid"><thead><tr><th>Год</th><th class="num">Новые старты</th><th class="num">Пациенто-месяцы</th><th class="num">Бюджет РФ, ₽</th><th class="num">Выручка компании, ₽</th></tr></thead><tbody>
      ${s.years.map((y) => `<tr><td class="mono">${y.year}</td><td class="num">${fmt(y.starts, 1)}</td><td class="num">${fmt(y.patient_months, 1)}</td><td class="num">${fmt(y.payer_budget_rub)}</td><td class="num">${fmt(y.company_revenue_rub)}</td></tr>`).join("")}
    </tbody></table>
    <h2>CER и ICER</h2>
    ${pe ? `<p>CER <b class="mono">${pe.cer === null ? "—" : fmt(pe.cer) + " ₽"}</b> · ICER <b class="mono">${pe.icer === null ? esc(pe.icer_status) : fmt(pe.icer) + " ₽"}</b> · порог ${fmt(pe.threshold_rub)} ₽ ${info("Порог — сценарно 3 × ВВП РФ на душу населения.")}</p>`
      : `<p class="muted">${pv("MISSING")} Входы сравнения стратегий не заданы — ICER не считается ${info("Нужны затраты и эффект на пациента для новой схемы и схемы сравнения за общий горизонт. Ноль не подставляется.")}</p>`}
    <details><summary>Допущения сценария</summary><p>${esc(s.inputs.assumptions_source)}</p><pre class="log">${s.warnings.map(esc).join("\n")}</pre></details>`;
}

async function compare() {
  const sc = $("#scenario").value;
  const fam = sc.replace(/_(LOW|BASE|HIGH)$/, "");
  const ids = ["LOW", "BASE", "HIGH"].map((x) => `${fam}_${x}`).filter((id) => state.scenarios.some((s) => s.scenario_id === id));
  if (ids.length < 2) { $("#econ-status").textContent = "У этого сценария нет вариантов Low / Base / High."; return; }
  busy($("#cmp-btn"), true);
  try {
    const res = await Promise.all(ids.map((id) => api(`/api/simulate?scenario=${id}`)));
    $("#econ").innerHTML = `<h2>Сценарии ${esc(fam)} ${info("Все параметры сценариев — допущения с источниками в таблице assumptions; база когорты — наблюдение (Каприн, пациенты).")}</h2>
      <table class="grid"><thead><tr><th>Сценарий</th><th class="num">Цена, ₽</th><th class="num">Доля</th><th class="num">Стартов в год, пик</th>
      <th class="num">Бюджет РФ за окно</th><th class="num">Выручка компании</th><th>Решение</th></tr></thead><tbody>
      ${res.map((s) => `<tr><td class="mono">${esc(s.scenario_id)}</td><td class="num">${fmt(s.inputs.price_rub)}</td><td class="num">${fmt(s.inputs.share * 100, 0)} %</td>
        <td class="num">${fmt(Math.max(...s.years.map((y) => y.starts)), 1)}</td><td class="num">${mln(s.totals.payer_budget_rub)}</td><td class="num">${mln(s.totals.company_revenue_rub)}</td>
        <td>${decision(s.decision)}</td></tr>`).join("")}</tbody></table>`;
  } finally { busy($("#cmp-btn"), false); }
}

// ---------- источники ----------
function renderSources() {
  const w = state.windows; if (!w) return;
  const by = {};
  w.fetches.forEach((f) => { (by[f.snapshot_id] ||= []).push(f); });
  const stCls = (s) => (s === "FAILED" || s === "BLOCKED" ? "neg" : s === "OK" ? "" : "muted");
  const stRu = { OK: "получено", EMPTY: "пусто", FAILED: "сбой", BLOCKED: "заблокировано", NOT_IMPLEMENTED: "нет API", SKIPPED_OFFLINE: "офлайн" };
  $("#sources").innerHTML = `<table class="grid"><thead><tr><th>Срез</th><th>Окно</th><th class="num">Записей</th><th>Источники</th></tr></thead><tbody>
    ${w.snapshots.map((s) => `<tr><td class="mono">${esc(s.id)} ${info(`${s.kind}, ${s.status}, создан ${s.created_at}.|${s.note || ""}`)}</td>
      <td class="mono">${s.window_start ? `${dt(s.window_start)}–${dt(s.window_end)}` : "—"}</td><td class="num">${fmt(s.n_raw)}</td>
      <td>${(by[s.id] || []).map((f) => `<span class="${stCls(f.status)}">${esc(RU.source[f.source] || f.source)} ${f.status === "OK" ? fmt(f.n_records) : esc(stRu[f.status] || f.status)}</span>${f.error ? info(f.error) : ""}`).join(" · ") || "—"}</td></tr>`).join("")}
  </tbody></table>`;
}

// ---------- карточка препарата ----------
const CHECK = { OK: ["✓", "", "сходится"], MISMATCH: ["✕", "neg", "расхождение"], NOT_REPRODUCIBLE: ["?", "muted", "нельзя проверить"], WARNING: ["!", "neg", "внимание"] };
async function importCard(file) {
  $("#card-status").textContent = "Читаю и пересчитываю карточку…";
  busy($("#card-example"), true);
  try {
    const isExample = !file;
    const r = await fetch("/api/card/import", { method: "POST", headers: { "X-Filename": isExample ? "__example__" : encodeURIComponent(file.name) },
      body: isExample ? "" : await file.arrayBuffer() });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error);
    $("#card-status").textContent = "";
    renderCard(j);
  } catch (e) { $("#card-status").innerHTML = `<span class="err">Карточка не прочитана: ${esc(e.message)}</span>`; }
  finally { busy($("#card-example"), false); }
}

function renderCard(res) {
  const c = res.card, rep = res.report, f = res.facts || {}, ci = c.card_input, t = c.texts || {};
  const rec = { LICENSE: "Включить в работу", WATCH: "Не включать сейчас, наблюдать", DEPRIORITIZE: "Не включать" }[rep.decision] || rep.decision;
  const base = rep.scenarios.find((s) => s.name === "BASE") || rep.scenarios[0];
  $("#card").innerHTML = `
    <h1>${esc(c.title)}</h1>
    <div class="sub">${esc(ci.nosology)} · старт продаж в РФ ${esc(ci.launch_year_rf ?? "—")} · патент до ${esc(ci.patent_expiry_year ?? "—")}
      · <span class="mono">${esc(c.source_file.split(/[\\/]/).pop())}</span></div>
    <div class="verdict">
      <div><span class="k">Вывод радара</span><span class="v ${rep.decision === "LICENSE" ? "pos" : rep.decision === "DEPRIORITIZE" ? "neg" : ""}">${esc(rec)}</span> ${info(rep.decision_reason)}</div>
      <div><span class="k">Пиковые продажи, базовый</span><span class="v">${mln(base.peak_sales_rub)}</span></div>
      <div><span class="k">Наши пациенты на пике</span><span class="v">${fmt(base.our_patients, 0)}</span></div>
      <div><span class="k">Упаковок в год</span><span class="v">${fmt(base.packs_per_year)}</span></div>
      ${res.out ? `<div class="act"><button type="button" class="btn primary" id="card-save">Сохранить карточку .xlsx</button> ${info("Файл: " + res.out)}</div>` : ""}
    </div>
    ${t["17"] ? `<p class="gaps">Заключение в карточке заказчика: <b>${esc(t["17"])}</b></p>` : ""}

    <h2>Проверка карточки</h2>
    <table class="grid"><thead><tr><th style="width:150px">Результат</th><th style="width:220px">Пункт</th><th>Что проверено</th></tr></thead><tbody>
      ${rep.checks.map((x) => { const [g, cls, txt] = CHECK[x.status] || ["", "", x.status];
        return `<tr><td class="${cls}"><span class="mono">${g}</span> ${txt}</td><td>${esc(x.item)}</td><td>${esc(human(x.message))}</td></tr>`; }).join("")}
    </tbody></table>

    <h2>7–15. Воронка и пиковые продажи</h2>
    <table class="grid"><thead><tr><th>Сценарий</th><th class="num">Пул пациентов</th><th class="num">Доля</th><th class="num">Наши пациенты</th><th class="num">Упаковок в год</th><th class="num">Цена, ₽</th><th class="num">Пиковые продажи</th></tr></thead><tbody>
      ${rep.scenarios.map((s) => `<tr><td>${esc(RU.scenario[s.name] || s.name)}</td><td class="num">${fmt(s.pool_patients)}</td><td class="num">${fmt(s.share * 100, 0)} %</td><td class="num">${fmt(s.our_patients, 1)}</td>
        <td class="num">${fmt(s.packs_per_year)}</td><td class="num">${fmt(s.price_rub)}</td><td class="num">${mln(s.peak_sales_rub)}</td></tr>`).join("")}
    </tbody></table>
    <div class="two">
      <div><h2>16. Жизненный цикл</h2><table class="grid"><thead><tr><th>Год</th><th>Фаза</th><th class="num">Продажи</th></tr></thead><tbody>
        ${rep.lifecycle.map((y) => `<tr><td class="mono">${y.year ?? y.year_index}</td><td>${esc(y.phase)}</td><td class="num">${mln(y.sales_rub)}</td></tr>`).join("")}
        <tr class="group"><td colspan="2">Итого</td><td class="num">${mln(rep.lifecycle_total_rub)}</td></tr></tbody></table></div>
      <div><h2>14в. Каналы закупок на пике</h2><table class="grid"><tbody>
        ${rep.channels_peak_rub.map(([n, v]) => `<tr><td>${esc(n)}</td><td class="num">${mln(v)}</td></tr>`).join("") || `<tr><td class="muted">нет данных</td></tr>`}</tbody></table></div>
    </div>

    <h2>Что нашёл радар ${info("Наблюдения из реестров с прямыми ссылками. Конкуренты — молекулы с КИ II–III фазы в той же нозологии в базе радара.")}</h2>
    ${f.molecule_found ? `<table class="grid"><thead><tr><th>КИ</th><th>Фаза</th><th>Статус</th><th>Спонсор</th><th class="num">N</th><th>Центры</th></tr></thead><tbody>
      ${f.trials.map((x) => { const cc = JSON.parse(x.countries_json || "[]");
        return `<tr><td><span class="mono">${link(x.source_url, x.acronym || x.registry_id)}</span><div class="muted">${esc((x.title || "").slice(0, 90))}</div></td>
        <td>${phase(x.phase)}</td><td>${trialStatus(x.overall_status)}${x.why_stopped ? " " + info("Причина остановки: " + x.why_stopped) : ""}</td>
        <td>${esc(x.sponsor || "—")}</td><td class="num">${x.n_enrolled ?? "—"}</td><td class="muted">${esc(cc.slice(0, 4).join(", "))}${cc.length > 4 ? ` +${cc.length - 4}` : ""}</td></tr>`; }).join("")}</tbody></table>
      <p><button type="button" class="btn" id="card-dossier">Открыть досье молекулы</button></p>`
      : `<p class="muted">Молекулы нет в срезах радара. Найдите её через поле «МНН или код» в шапке.</p>`}
    <p><span class="muted">Конкуренты в нозологии:</span> ${(f.competitors || []).map((x) => `${esc(x.inn)} <span class="muted mono">${esc(RU.phase[x.phase] || x.phase)}</span>`).join(", ") || "—"}</p>

    <h2>1–6. Текстовые пункты ${info("Перенесены из карточки заказчика как есть и радаром не проверялись — например, статус площадки поставщика субстанции.")}</h2>
    <dl class="kv">${["1", "2", "3", "4", "5", "6", "8", "14а", "14б"].map((k) => `<dt>${esc(k)}) ${esc(c.labels[k] || "")}</dt><dd>${t[k] ? esc(t[k]) : `<span class="muted">${pv("MISSING")} нет данных</span>`}</dd>`).join("")}</dl>`;
  $("#card-save")?.addEventListener("click", () => saveFile(res.out));
  $("#card-dossier")?.addEventListener("click", () => openDossier(f.canonical_id));
}

async function saveFile(path) {
  if (window.pywebview?.api?.save_file) {
    const r = await window.pywebview.api.save_file(path);
    if (r) $("#card-status").textContent = "Сохранено: " + r;
  } else {
    location.href = "/api/file?path=" + encodeURIComponent(path);
  }
}

// ---------- поиск и обновление данных ----------
function jobLine(html) { const el = $("#job-status"); el.hidden = !html; el.innerHTML = html || ""; }
async function postJob(url, body, btn) {
  busy(btn, true);
  const r = await fetch(url, { method: "POST", body: JSON.stringify(body || {}) });
  const j = await r.json();
  if (j.error) { jobLine(`<span class="err">${esc(j.error)}</span>`); busy(btn, false); return; }
  pollJob(btn);
}
async function pollJob(btn) {
  const j = await api("/api/job");
  if (!j.name) { busy(btn, false); return; }
  if (j.status === "running") { jobLine(`${esc(j.name)}: выполняется…`); setTimeout(() => pollJob(btn), 2000); return; }
  busy(btn, false);
  if (j.status === "failed") {
    jobLine(`<span class="err">${esc(j.name)}: ошибка</span> ${info(j.log)}`);
    return;
  }
  jobLine(`${esc(j.name)}: готово`);
  await loadWindows();
  loadRelease();
  const term = $("#search-term").value.trim().toLowerCase();
  if (j.name.startsWith("поиск") && term) {
    const id = "mol_" + term.replace(/[^a-z0-9]+/g, "_");
    try { await api(`/api/molecule/${encodeURIComponent(id)}`); openDossier(id); } catch { /* молекула под другим id */ }
  }
}

// ---------- обработчики (один раз) ----------
$("#snapshot").addEventListener("change", pickWindow);
$("#window-form").addEventListener("submit", (e) => { e.preventDefault(); loadRelease(); });
$("#area").addEventListener("change", renderRelease);
$("#only-new").addEventListener("change", renderRelease);
$("#top").addEventListener("change", renderRelease);
$("#scenario").addEventListener("change", onScenario);
["price", "share", "year"].forEach((id) => $("#" + id).addEventListener("input", debounce(recalc, 250)));
$("#reset-btn").addEventListener("click", onScenario);
$("#cmp-btn").addEventListener("click", compare);
$("#search-form").addEventListener("submit", (e) => { e.preventDefault(); postJob("/api/search", { term: $("#search-term").value }, e.submitter); });
$("#update-btn").addEventListener("click", (e) => {
  if (confirm("Запустить сбор за последние 30 дней (CT.gov, FDA, PubMed)? Нужен интернет, займёт несколько минут.")) postJob("/api/update", { days: 30 }, e.currentTarget);
});
$("#card-file").addEventListener("change", (e) => { if (e.target.files[0]) importCard(e.target.files[0]); });
$("#card-example").addEventListener("click", () => importCard(null));
window.addEventListener("pywebviewready", () => {
  const b = $("#open-exports");
  b.hidden = false;
  b.addEventListener("click", () => window.pywebview.api.open_exports());
});

function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

(async () => {
  try {
    await loadWindows();
    await loadScenarios();
    if ($("#from").value) loadRelease();
  } catch (e) {
    $("#release-meta").innerHTML = `<span class="err">Нет связи с базой: ${esc(e.message)}</span>`;
  }
})();
