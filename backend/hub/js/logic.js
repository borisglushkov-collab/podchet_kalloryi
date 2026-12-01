/**
 * Pure hub day/profile logic — safe to unit-test in Node.
 */
export const MEAL_RU = {
  breakfast: "Завтрак",
  lunch: "Обед",
  dinner: "Ужин",
  snack: "Перекус",
};

export const defaultProfile = () => ({
  height_cm: null,
  weight_kg_latest: null,
  medications: [],
  coaching_calorie_target: {
    kcal_min: 1900,
    kcal_max: 2100,
    protein_g: 130,
  },
  updated_at: null,
});

export const emptyDay = (date) => ({
  date,
  meals: [],
  bp: [],
  workouts: [],
  sleep_min: null,
  sleep_deep_min: null,
  sleep_light_min: null,
  sleep_rem_min: null,
  sleep_in_bed_min: null,
  sleep_avg_hr: null,
  sleep_bed_at: null,
  sleep_wake_at: null,
  steps: null,
  steps_distance_m: null,
  steps_calories: null,
  steps_updated_at: null,
  steps_sample_at: null,
  heart_rate: null,
  weight_kg: null,
  weight_measured_at: null,
  body_composition: null,
  notes: "",
  meds_taken: [],
  sources_status: null,
  last_synced_at: null,
  locks: { steps: false, sleep: false, weight: false },
});

/** Normalize free-text / array medication names for profile.medications. */
export function normalizeMedications(list) {
  const raw = Array.isArray(list) ? list : String(list || "").split(",");
  const out = [];
  const seen = new Set();
  for (const item of raw) {
    const name = String(item || "").trim().replace(/\s+/g, " ");
    if (!name) continue;
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(name);
  }
  return out;
}

/** HH:MM or empty; accepts "8:30", "08.30", "0830". */
export function normalizeMedTime(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  const m = s.match(/^(\d{1,2})[:.hH]?(\d{2})$/);
  if (!m) return "";
  const hh = Number(m[1]);
  const mm = Number(m[2]);
  if (!Number.isFinite(hh) || !Number.isFinite(mm) || hh > 23 || mm > 59) return "";
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

/**
 * Daily intake log: [{ name, time }].
 * Migrates legacy string[] (names only) to objects with empty time.
 */
export function normalizeMedsTaken(list) {
  const raw = Array.isArray(list) ? list : [];
  const byKey = new Map();
  for (const item of raw) {
    let name = "";
    let time = "";
    if (typeof item === "string") {
      name = item.trim().replace(/\s+/g, " ");
    } else if (item && typeof item === "object") {
      name = String(item.name || item.medication || "").trim().replace(/\s+/g, " ");
      time = normalizeMedTime(item.time || item.taken_at || item.at || "");
    }
    if (!name) continue;
    const key = name.toLowerCase();
    const prev = byKey.get(key);
    // Prefer entry that already has a time.
    if (!prev || (!prev.time && time)) byKey.set(key, { name, time });
  }
  // Only keep intakes that have a time — empty means «ещё не принял».
  return [...byKey.values()].filter((x) => x.time);
}

export function medTakenTime(takenList, name) {
  const key = String(name || "").trim().toLowerCase();
  if (!key) return "";
  const hit = normalizeMedsTaken(takenList).find((x) => x.name.toLowerCase() === key);
  return hit?.time || "";
}

export function setMedTakenTime(takenList, name, time) {
  const med = String(name || "").trim().replace(/\s+/g, " ");
  if (!med) return normalizeMedsTaken(takenList);
  const t = normalizeMedTime(time);
  const key = med.toLowerCase();
  const next = normalizeMedsTaken(takenList).filter((x) => x.name.toLowerCase() !== key);
  if (t) next.push({ name: med, time: t });
  // Keep stable order: existing first, then newly timed.
  return next;
}

/** @deprecated checkbox API — maps to set/clear time (now / empty). */
export function toggleMedTaken(takenList, name, taken) {
  if (taken) {
    const existing = medTakenTime(takenList, name);
    return setMedTakenTime(takenList, name, existing || currentTimeHm());
  }
  return setMedTakenTime(takenList, name, "");
}

function currentTimeHm(date = new Date()) {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Moscow",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function countNutritionItems(nutrition) {
  return (nutrition?.meals || []).reduce((n, m) => n + (m.items?.length || 0), 0);
}

/** FatSecret number_of_units is often servings, not grams (<20 → порции). */
export function mealQtyLabel(item) {
  if (!item) return "";
  if (item.qty_label) return String(item.qty_label);
  const units = Number(
    item.units ?? item.number_of_units ?? item.grams ?? 0,
  );
  if (!Number.isFinite(units) || units <= 0) return "";
  if (item.grams_estimated != null && Number(item.grams_estimated) > 0) {
    return `${Number(item.grams_estimated)} г`;
  }
  const desc = String(item.serving_description || item.food_entry_description || "");
  const metric = Number(item.metric_serving_grams ?? item.serving_grams ?? 0);
  // Multiply description/metric grams only for serving counts (<20). Weighed
  // items often have units=192 and desc="192 g" — already grams.
  if (units < 20 && Number.isFinite(metric) && metric > 0) {
    return `${Math.round(units * metric * 10) / 10} г`;
  }
  const gm = units < 20 ? desc.match(/(\d+(?:[.,]\d+)?)\s*(?:г|гр|g|gram|grams)\b/i) : null;
  if (gm) {
    const per = Number(String(gm[1]).replace(",", "."));
    if (Number.isFinite(per) && per > 0) {
      return `${Math.round(units * per * 10) / 10} г`;
    }
  }
  // Custom/brand diary rows: «1.3 servings …» → 130 г (FatSecret app).
  if (units < 20 && /\b(?:servings?|порц(?:ия|ии|ий|ию)?)\b/i.test(desc)) {
    return `${Math.round(units * 100 * 10) / 10} г`;
  }
  if (units >= 20) return `${units} г`;
  return `×${units} ед. FatSecret`;
}

export function normalizeNutritionItem(it) {
  if (!it) return null;
  const name = String(it.name || it.food_entry_name || it.food_name || "").trim();
  if (!name) return null;
  const units = Number(it.units ?? it.number_of_units ?? it.grams ?? 0);
  const row = {
    name,
    grams: Number.isFinite(units) ? units : Number(it.grams ?? 0),
    calories: Number(it.calories ?? 0),
    protein: Number(it.protein ?? it.protein_g ?? 0),
    fat: Number(it.fat ?? it.fat_g ?? 0),
    carbs: Number(it.carbs ?? it.carbs_g ?? it.carbohydrate ?? 0),
  };
  if (it.units != null || it.number_of_units != null) row.units = Number(it.units ?? it.number_of_units);
  if (it.qty_label) row.qty_label = String(it.qty_label);
  if (it.qty_is_servings != null) row.qty_is_servings = Boolean(it.qty_is_servings);
  if (it.grams_estimated != null) row.grams_estimated = Number(it.grams_estimated);
  const desc = it.serving_description || it.food_entry_description;
  if (desc) row.serving_description = String(desc);
  if (!row.qty_label) {
    const label = mealQtyLabel(row);
    if (label) row.qty_label = label;
  }
  return row;
}

export function importNutritionMeals(d, nutrition, force = false) {
  const n = nutrition || {};
  const incomingCount = countNutritionItems(n);
  if (incomingCount === 0) return false;

  const shouldReplace =
    force ||
    n.source === "fatsecret" ||
    incomingCount > (d.meals?.length || 0);
  if (!shouldReplace) return false;

  d.meals = [];
  for (const m of n.meals) {
    const mt = String(m.meal_type || "snack").toLowerCase();
    const items = Array.isArray(m.items) ? m.items : [];
    for (const it of items) {
      const row = normalizeNutritionItem(it);
      if (!row) continue;
      d.meals.push({ meal_type: mt, source: n.source || "auto", ...row });
    }
  }
  return true;
}

export function bodyCompositionFromWeight(w) {
  if (!w || w.kg == null) return null;
  return {
    weight_kg: Number(w.kg),
    bmi: w.bmi ?? null,
    body_fat_pct: w.bodyFat ?? null,
    muscle_kg: w.muscle ?? null,
    water_pct: w.water ?? null,
    bone_kg: w.bone ?? null,
    visceral_fat: w.visceralFat ?? null,
    body_age: w.bodyAge ?? null,
    bmr_kcal: w.bmr ?? null,
    body_score: w.bodyScore ?? null,
    heart_rate: w.heartRate ?? null,
    skeletal_muscle_kg: w.skeletalMuscle ?? null,
    protein_kg: w.protein ?? null,
    measured_at: w.measured_at || null,
    source: w.source || "xiaomi_home",
  };
}

export function applySnapshotToDay(d, snap, { force = false, onWeight } = {}) {
  d.locks = d.locks || { steps: false, sleep: false, weight: false };
  let stepCount = snap.steps?.count ?? snap.activity?.steps;
  // Prefer Mi Fitness cloud totals when steps/activity disagree (old max-merge left stale highs).
  if (snap.steps?.source === "mi_fitness" && snap.steps?.count != null) {
    stepCount = snap.steps.count;
  } else if (snap.activity?.source === "mi_fitness" && snap.activity?.steps != null) {
    stepCount = snap.activity.steps;
  }
  // Manual lock only protects a real local count. An empty lock (or force refresh)
  // must not hide Mi Fitness steps — that left the tile as «Нет данных».
  const stepsLocked = Boolean(d.locks.steps && d.steps != null);
  if (
    stepCount != null
    && (force || !stepsLocked)
    && (force || d.steps == null || snap.source === "mi_fitness_auto")
  ) {
    d.steps = Number(stepCount);
    if (force || !stepsLocked) d.locks.steps = false;
  }
  if (snap.steps && (force || snap.source === "mi_fitness_auto" || d.steps_distance_m == null)) {
    if (snap.steps.distance_m != null) d.steps_distance_m = Number(snap.steps.distance_m);
    if (snap.steps.calories != null) d.steps_calories = Number(snap.steps.calories);
    if (snap.steps.updated_at) d.steps_updated_at = String(snap.steps.updated_at);
    if (snap.steps.sample_at) d.steps_sample_at = String(snap.steps.sample_at);
  }
  const sleepMin = snap.sleep?.total_min ?? snap.sleep?.duration_min;
  const cloudSleep = snap.source === "mi_fitness_auto";
  if (
    (force || !d.locks.sleep)
    && (force || d.sleep_min == null || cloudSleep)
  ) {
    if (force && (sleepMin != null || (cloudSleep && Object.prototype.hasOwnProperty.call(snap, "sleep")))) {
      d.locks.sleep = false;
    }
    if (sleepMin != null) {
      d.sleep_min = Number(sleepMin);
      if (snap.sleep?.deep_min != null) d.sleep_deep_min = Number(snap.sleep.deep_min);
      if (snap.sleep?.light_min != null) d.sleep_light_min = Number(snap.sleep.light_min);
      if (snap.sleep?.rem_min != null) d.sleep_rem_min = Number(snap.sleep.rem_min);
      if (snap.sleep?.in_bed_min != null) d.sleep_in_bed_min = Number(snap.sleep.in_bed_min);
      else d.sleep_in_bed_min = null;
      if (snap.sleep?.avg_hr != null) d.sleep_avg_hr = Number(snap.sleep.avg_hr);
      else d.sleep_avg_hr = null;
      d.sleep_bed_at = snap.sleep?.bed_at ? String(snap.sleep.bed_at) : null;
      d.sleep_wake_at = snap.sleep?.wake_at ? String(snap.sleep.wake_at) : null;
    } else if (force && cloudSleep && Object.prototype.hasOwnProperty.call(snap, "sleep") && snap.sleep == null) {
      d.sleep_min = null;
      d.sleep_deep_min = null;
      d.sleep_light_min = null;
      d.sleep_rem_min = null;
      d.sleep_in_bed_min = null;
      d.sleep_avg_hr = null;
      d.sleep_bed_at = null;
      d.sleep_wake_at = null;
    }
  }
  if (
    snap.weight?.kg != null
    && (force || !d.locks.weight)
    && (
      force
      || d.weight_kg == null
      || snap.weight.source === "xiaomi_home"
      || snap.weight.source === "picooc"
    )
  ) {
    const bc = bodyCompositionFromWeight(snap.weight);
    if (bc) {
      d.weight_kg = bc.weight_kg;
      d.body_composition = bc;
      d.weight_measured_at = bc.measured_at || null;
      if (force) d.locks.weight = false;
      if (typeof onWeight === "function") onWeight(bc.weight_kg);
    }
  }
  if (snap.heart_rate && (force || !d.heart_rate || snap.source === "mi_fitness_auto")) {
    d.heart_rate = snap.heart_rate;
  }
  if (force) {
    d.workouts = Array.isArray(snap.workouts) ? snap.workouts : [];
  } else if (Array.isArray(snap.workouts) && snap.workouts.length) {
    d.workouts = snap.workouts;
  }

  if (snap.sources_status) d.sources_status = snap.sources_status;
  if (snap.generated_at) d.last_synced_at = snap.generated_at;

  const incoming = [];
  const readings = snap.blood_pressure?.readings_today;
  if (Array.isArray(readings) && readings.length) {
    for (const r of readings) {
      if (!r?.systolic || !r?.diastolic) continue;
      incoming.push({
        systolic: r.systolic,
        diastolic: r.diastolic,
        pulse: r.pulse,
        measured_at: r.measured_at,
        source: r.source || "auto",
      });
    }
  }
  const latest = snap.blood_pressure?.latest;
  if (latest?.systolic && latest?.diastolic) {
    const measuredAt = latest.measured_at || null;
    // Do not invent "now" for undated latest — that sorts above real timed readings.
    if (measuredAt || !incoming.length) {
      incoming.push({
        systolic: latest.systolic,
        diastolic: latest.diastolic,
        pulse: latest.pulse,
        measured_at: measuredAt || `${d.date || ""}`,
        source: latest.source || "auto",
      });
    }
  }
  if (force) {
    // Collect-now is authoritative for cloud BP; keep only local manuals not present server-side.
    const manuals = (d.bp || []).filter((b) => b.source === "manual" || b.source === "csv");
    d.bp = [];
    for (const r of [...incoming, ...manuals]) {
      if (!d.bp.some((b) => b.systolic === r.systolic && b.diastolic === r.diastolic && b.measured_at === r.measured_at)) {
        d.bp.push(r);
      }
    }
  } else {
    for (const r of incoming) {
      if (!d.bp.some((b) => b.systolic === r.systolic && b.diastolic === r.diastolic && b.measured_at === r.measured_at)) {
        d.bp.push(r);
      }
    }
  }
  d.bp = sortBpNewestFirst(d.bp);

  importNutritionMeals(d, snap.nutrition, force);
  if (Array.isArray(snap.medications_taken)) {
    d.meds_taken = normalizeMedsTaken(snap.medications_taken);
  }
  return d;
}

/** Sort key for BP measured_at; date-only counts as start-of-day (older than timed same day). */
export function bpSortKey(measuredAt) {
  const s = String(measuredAt || "");
  if (!s) return 0;
  const t = Date.parse(s.includes("T") ? s : `${s}T00:00:00`);
  return Number.isFinite(t) ? t : 0;
}

export function sortBpNewestFirst(list) {
  return [...(list || [])].sort((a, b) => bpSortKey(b.measured_at) - bpSortKey(a.measured_at));
}

export function latestBpReading(list) {
  return sortBpNewestFirst(list)[0] || null;
}

export function clearManualLocks(d) {
  d.locks = { steps: false, sleep: false, weight: false };
  return d;
}

export function hasManualLocks(d) {
  const locks = d?.locks || {};
  return Boolean(locks.steps || locks.sleep || locks.weight);
}

export function nutritionTotals(meals) {
  return (meals || []).reduce(
    (acc, m) => ({
      calories: acc.calories + Number(m.calories || 0),
      protein_g: acc.protein_g + Number(m.protein ?? m.protein_g ?? 0),
      fat_g: acc.fat_g + Number(m.fat ?? m.fat_g ?? 0),
      carbs_g: acc.carbs_g + Number(m.carbs ?? m.carbs_g ?? 0),
    }),
    { calories: 0, protein_g: 0, fat_g: 0, carbs_g: 0 },
  );
}

export function weekGoalStats(series, target = {}) {
  const lo = Number(target.kcal_min || 0);
  const hi = Number(target.kcal_max || lo);
  const withCal = (series || []).filter((s) => s.calories != null);
  let inGoal = 0;
  if (lo || hi) {
    for (const s of withCal) {
      const cal = Number(s.calories);
      if ((!lo || cal >= lo) && (!hi || cal <= hi)) inGoal += 1;
    }
  }
  const sleepVals = (series || []).map((s) => s.sleep_min).filter((v) => v != null);
  const avgSleep = sleepVals.length
    ? Math.round(sleepVals.reduce((a, b) => a + b, 0) / sleepVals.length)
    : null;
  return {
    inGoal,
    withCal: withCal.length,
    lo: lo || null,
    hi: hi || null,
    avgSleep,
  };
}

export function syncTone({ connected, status, lastSyncedAt, refreshing, now = Date.now() }) {
  if (refreshing) return { tone: "busy", label: "обновляю…" };
  if (!connected) return { tone: "off", label: "не подключён" };
  if (status?.ok === false && status.error !== "not_connected") {
    return { tone: "err", label: "ошибка" };
  }
  if (lastSyncedAt) {
    const ageH = (now - new Date(lastSyncedAt).getTime()) / 3600000;
    if (Number.isFinite(ageH) && ageH > 6) {
      const t = new Date(lastSyncedAt).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      return { tone: "stale", label: `устарело · ${t}` };
    }
    const t = new Date(lastSyncedAt).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
    return { tone: "ok", label: `ок · ${t}` };
  }
  return { tone: "ok", label: "подключён" };
}

/** Last-write-wins: prefer newer updated_at; ties keep server. */
export function mergeProfilesLww(local, server) {
  const l = { ...defaultProfile(), ...(local || {}) };
  const s = { ...defaultProfile(), ...(server || {}) };
  const lt = l.updated_at ? Date.parse(l.updated_at) : 0;
  const st = s.updated_at ? Date.parse(s.updated_at) : 0;
  if (lt > st) return { profile: l, winner: "local", shouldPush: true };
  return { profile: s, winner: "server", shouldPush: false };
}

export function todayIso(date = new Date()) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Moscow",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

export function formatSleepDuration(min) {
  if (min == null || Number.isNaN(Number(min))) return null;
  const n = Math.round(Number(min));
  const h = Math.floor(n / 60);
  const m = n % 60;
  if (h <= 0) return `${m} мин`;
  return `${h} ч ${m} мин`;
}

/** Rough sleep-quality label from total minutes (hub design, not Mi score). */
export function sleepQualityLabel(sleepMin) {
  if (sleepMin == null) return null;
  const n = Number(sleepMin);
  if (!Number.isFinite(n)) return null;
  if (n >= 450) return "Отлично";
  if (n >= 390) return "Хорошо";
  if (n >= 330) return "Нормально";
  if (n >= 270) return "Слабо";
  return "Плохо";
}

export function sleepQualityPct(sleepMin) {
  if (sleepMin == null) return null;
  const n = Number(sleepMin);
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(100, Math.round((n / 480) * 100)));
}

/**
 * Parse metric timestamps. Naive ISO (no zone) is treated as Europe/Moscow wall time.
 */
export function parseMetricInstant(iso) {
  if (!iso) return NaN;
  const s = String(iso).trim();
  if (!s) return NaN;
  if (/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) return Date.parse(s);
  const m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)/);
  if (m) {
    const time = m[2].length === 5 ? `${m[2]}:00` : m[2];
    return Date.parse(`${m[1]}T${time}+03:00`);
  }
  return Date.parse(s);
}

/** HH:MM in Europe/Moscow for a metric timestamp, or null. */
export function formatMetricClock(iso) {
  const ms = parseMetricInstant(iso);
  if (!Number.isFinite(ms)) return null;
  return new Date(ms).toLocaleTimeString("ru-RU", {
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "Europe/Moscow",
  });
}

/**
 * Cloud freshness label from an ISO timestamp ("облако HH:MM"), or null.
 */
export function cloudFreshnessHint(iso, { now = Date.now(), staleMinutes = 90 } = {}) {
  if (!iso) return null;
  const updated = parseMetricInstant(iso);
  if (!Number.isFinite(updated)) return null;
  const ageMin = (now - updated) / 60000;
  const t = formatMetricClock(iso);
  if (!t) return null;
  if (ageMin >= staleMinutes) {
    return `облако до ${t} · откройте Mi Fitness`;
  }
  return `облако ${t}`;
}

/** Xiaomi cloud freshness for steps (upload time), or null. */
export function stepsCloudHint(day, opts = {}) {
  return cloudFreshnessHint(day?.steps_updated_at || day?.steps_sample_at, opts);
}

/**
 * Build Mi Fitness–style health tiles from a day snapshot.
 * Only metrics we actually collect; empty tiles still appear so the grid stays stable.
 * When present, each tile prefers the latest reading time over a bare date label.
 */
export function buildHealthTiles(d, { miConnected = false, dateLabel = "" } = {}) {
  const day = d || {};
  const sleepH = formatSleepDuration(day.sleep_min);
  const quality = sleepQualityLabel(day.sleep_min);
  const qualityPct = sleepQualityPct(day.sleep_min);
  const deep = Number(day.sleep_deep_min || 0);
  const light = Number(day.sleep_light_min || 0);
  const rem = Number(day.sleep_rem_min || 0);
  const stageSum = deep + light + rem;
  const stages = stageSum > 0
    ? {
      deep: Math.round((deep / stageSum) * 100),
      light: Math.round((light / stageSum) * 100),
      rem: Math.max(0, 100 - Math.round((deep / stageSum) * 100) - Math.round((light / stageSum) * 100)),
    }
    : null;

  const distKm = day.steps_distance_m != null
    ? (Number(day.steps_distance_m) / 1000).toFixed(1)
    : null;
  const stepsGoal = 10000;
  const stepsPct = day.steps != null
    ? Math.max(0, Math.min(100, Math.round((Number(day.steps) / stepsGoal) * 100)))
    : null;

  const hr = day.heart_rate || null;
  const hrLatest = hr?.latest ?? null;
  const hrClock = formatMetricClock(hr?.sample_at || hr?.updated_at);
  const hrCloud = cloudFreshnessHint(hr?.updated_at || hr?.sample_at);
  const bp = latestBpReading(day.bp);
  const bpClock = formatMetricClock(bp?.measured_at);
  const bc = day.body_composition;
  const weightVal = bc?.weight_kg ?? day.weight_kg ?? null;
  const weightClock = formatMetricClock(bc?.measured_at || day.weight_measured_at);
  const workouts = Array.isArray(day.workouts) ? [...day.workouts] : [];
  workouts.sort((a, b) => parseMetricInstant(b?.start_at) - parseMetricInstant(a?.start_at));
  const lastWorkout = workouts[0] || null;
  const workoutClock = formatMetricClock(lastWorkout?.start_at);
  const wakeClock = formatMetricClock(day.sleep_wake_at);
  const bedClock = formatMetricClock(day.sleep_bed_at);

  const stamp = dateLabel || "";

  return [
    {
      id: "sleep",
      tone: "sleep",
      title: "Сон",
      value: sleepH || "Нет данных",
      sub: sleepH
        ? [
          wakeClock ? `подъём ${wakeClock}` : (bedClock ? `отбой ${bedClock}` : stamp),
          quality,
        ].filter(Boolean).join(" · ")
        : (miConnected ? "Наденьте устройство на ночь" : "Нет данных Mi Fitness"),
      empty: !sleepH,
      viz: sleepH ? "sleep-scale" : "none",
      vizData: { pct: qualityPct, stages, labels: ["Плохо", "Превосходно"] },
    },
    {
      id: "steps",
      tone: "steps",
      title: "Шаги",
      value: day.steps != null ? String(day.steps) : "Нет данных",
      sub: day.steps != null
        ? [
          distKm != null ? `${distKm} км` : null,
          stepsCloudHint(day) || stamp || (miConnected ? "Mi Fitness" : null),
        ].filter(Boolean).join(" · ")
        : (miConnected ? "Пока нет шагов за день" : "Нет данных"),
      empty: day.steps == null,
      viz: day.steps != null ? "progress" : "none",
      vizData: { pct: stepsPct, left: "0", right: "10 000" },
    },
    {
      id: "heart",
      tone: "heart",
      title: "Пульс",
      value: hrLatest != null ? String(hrLatest) : (hr?.avg != null ? String(hr.avg) : "Нет данных"),
      sub: hr
        ? [
          "уд/мин",
          hrClock || hrCloud || stamp,
          hrLatest != null && hr?.avg != null && Number(hr.avg) !== Number(hrLatest)
            ? `ср. ${hr.avg}`
            : null,
          hr?.samples != null ? `${hr.samples} зам.` : null,
        ].filter(Boolean).join(" · ")
        : "Нет данных Mi Fitness",
      empty: !hr,
      viz: hr ? "range" : "none",
      vizData: {
        min: hr?.min ?? null,
        mid: hr?.avg ?? null,
        max: hr?.max ?? null,
        left: "мин",
        right: "макс",
      },
    },
    {
      id: "activity",
      tone: "activity",
      title: "Активность",
      value: day.steps_calories != null ? `${day.steps_calories}` : "Нет данных",
      sub: day.steps_calories != null || workouts.length
        ? [
          day.steps_calories != null ? "ккал" : null,
          distKm != null ? `${distKm} км` : null,
          workouts.length ? `трен. ${workouts.length}` : null,
          stepsCloudHint(day) || workoutClock || stamp,
        ].filter(Boolean).join(" · ")
        : "Нет данных",
      empty: day.steps_calories == null && !workouts.length,
      viz: day.steps_calories != null ? "progress" : "none",
      vizData: {
        pct: day.steps_calories != null
          ? Math.max(0, Math.min(100, Math.round((Number(day.steps_calories) / 500) * 100)))
          : null,
        left: "0",
        right: "500",
      },
    },
    {
      id: "bp",
      tone: "bp",
      title: "Давление",
      value: bp ? `${bp.systolic}/${bp.diastolic}` : "Нет данных",
      sub: bp
        ? [
          bp.pulse != null ? `пульс ${bp.pulse}` : null,
          bpClock || stamp,
          (day.bp || []).length > 1 ? `${day.bp.length} зам.` : null,
        ].filter(Boolean).join(" · ")
        : "Измерьте или подключите MedM",
      empty: !bp,
      viz: bp ? "bp-mark" : "none",
      vizData: {
        high: bp ? (bp.systolic >= 140 || bp.diastolic >= 90) : false,
        left: "норма",
        right: "высоко",
      },
    },
    {
      id: "weight",
      tone: "weight",
      title: "Вес",
      value: weightVal != null ? String(weightVal) : "Нет данных",
      sub: weightVal != null
        ? [bc?.bmi != null ? `ИМТ ${bc.bmi}` : "кг", weightClock || stamp].filter(Boolean).join(" · ")
        : "Встаньте на весы Xiaomi или Picooc",
      empty: weightVal == null,
      viz: weightVal != null && bc?.body_score != null ? "progress" : "none",
      vizData: {
        pct: bc?.body_score != null ? Math.max(0, Math.min(100, Number(bc.body_score))) : null,
        left: "0",
        right: "100",
      },
    },
    {
      id: "workouts",
      tone: "workouts",
      title: "Тренировки",
      value: workouts.length ? String(workouts.length) : "Нет данных",
      sub: workouts.length
        ? [
          lastWorkout?.name || "Тренировка",
          lastWorkout?.duration_min != null ? `${lastWorkout.duration_min} мин` : null,
          workoutClock,
        ].filter(Boolean).join(" · ")
        : "Пока без тренировок",
      empty: !workouts.length,
      viz: workouts.length ? "progress" : "none",
      vizData: {
        pct: workouts.length ? Math.min(100, workouts.length * 25) : null,
        left: "0",
        right: `${Math.max(workouts.length, 4)}`,
      },
    },
  ];
}
