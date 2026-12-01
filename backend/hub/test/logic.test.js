import assert from "node:assert/strict";
import test from "node:test";
import {
  applySnapshotToDay,
  buildHealthTiles,
  clearManualLocks,
  cloudFreshnessHint,
  emptyDay,
  formatMetricClock,
  formatSleepDuration,
  hasManualLocks,
  importNutritionMeals,
  latestBpReading,
  mealQtyLabel,
  mergeProfilesLww,
  normalizeMedications,
  normalizeMedsTaken,
  normalizeMedTime,
  normalizeNutritionItem,
  parseMetricInstant,
  setMedTakenTime,
  sleepQualityLabel,
  stepsCloudHint,
  syncTone,
  medTakenTime,
  weekGoalStats,
} from "../js/logic.js";

test("empty FatSecret collect does not wipe meals", () => {
  const d = emptyDay("2026-08-20");
  d.meals = [{ meal_type: "breakfast", name: "омлет", calories: 200, source: "fatsecret" }];
  const changed = importNutritionMeals(d, { source: "fatsecret", meals: [] }, true);
  assert.equal(changed, false);
  assert.equal(d.meals.length, 1);
});

test("FatSecret meals replace when incoming has items", () => {
  const d = emptyDay("2026-08-20");
  d.meals = [{ meal_type: "snack", name: "old", calories: 50, source: "manual" }];
  importNutritionMeals(
    d,
    {
      source: "fatsecret",
      meals: [{ meal_type: "lunch", items: [{ name: "суп", calories: 120, protein: 8, fat: 3, carbs: 10 }] }],
    },
    false,
  );
  assert.equal(d.meals.length, 1);
  assert.equal(d.meals[0].name, "суп");
  assert.equal(d.meals[0].source, "fatsecret");
});

test("mealQtyLabel shows FatSecret servings and real grams", () => {
  assert.equal(mealQtyLabel({ grams: 0.3 }), "×0.3 ед. FatSecret");
  assert.equal(mealQtyLabel({ grams: 192 }), "192 г");
  assert.equal(mealQtyLabel({ qty_label: "150 г" }), "150 г");
  assert.equal(
    mealQtyLabel({ number_of_units: 4, food_entry_description: "100 g" }),
    "400 г",
  );
  assert.equal(
    mealQtyLabel({ grams: 192, food_entry_description: "192 g" }),
    "192 г",
  );
  assert.equal(
    mealQtyLabel({
      number_of_units: 1.3,
      food_entry_description: "1.3 servings Пятерочка Помидоры",
    }),
    "130 г",
  );
  assert.equal(
    mealQtyLabel({
      number_of_units: 1.23,
      food_entry_description: "1.23 servings Мираторг Шашлык из Свиной Шейки",
    }),
    "123 г",
  );
  assert.equal(
    mealQtyLabel({
      number_of_units: 1,
      food_entry_description: "1 medium Банан",
      metric_serving_grams: 118,
    }),
    "118 г",
  );
});

test("normalizeNutritionItem keeps qty fields from FatSecret", () => {
  const row = normalizeNutritionItem({
    name: "Омлет",
    grams: 1,
    calories: 200,
    qty_label: "×1 ед. FatSecret",
    qty_is_servings: true,
  });
  assert.equal(row.qty_label, "×1 ед. FatSecret");
  assert.equal(row.qty_is_servings, true);
  const inferred = normalizeNutritionItem({ name: "Огурец", grams: 192, calories: 29 });
  assert.equal(inferred.qty_label, "192 г");
});

test("force refresh clears sleep when cloud reports null", () => {
  const d = emptyDay("2026-09-02");
  d.sleep_min = 420;
  d.sleep_deep_min = 50;
  applySnapshotToDay(
    d,
    { sleep: null, source: "mi_fitness_auto" },
    { force: true },
  );
  assert.equal(d.sleep_min, null);
  assert.equal(d.sleep_deep_min, null);
});

test("manual locks block passive cloud overwrite", () => {
  const d = emptyDay("2026-08-20");
  d.steps = 100;
  d.locks.steps = true;
  applySnapshotToDay(d, { steps: { count: 5000 }, source: "mi_fitness_auto" }, { force: false });
  assert.equal(d.steps, 100);
  assert.equal(d.locks.steps, true);
});

test("force refresh overrides manual step lock", () => {
  const d = emptyDay("2026-08-20");
  d.steps = 100;
  d.locks.steps = true;
  applySnapshotToDay(d, { steps: { count: 5000, source: "mi_fitness" }, source: "mi_fitness_auto" }, { force: true });
  assert.equal(d.steps, 5000);
  assert.equal(d.locks.steps, false);
  assert.equal(hasManualLocks(d), false);
});

test("empty step lock does not hide cloud steps", () => {
  const d = emptyDay("2026-08-20");
  d.steps = null;
  d.locks.steps = true;
  applySnapshotToDay(d, { steps: { count: 12166, source: "mi_fitness" }, source: "mi_fitness_auto" }, { force: false });
  assert.equal(d.steps, 12166);
  assert.equal(d.locks.steps, false);
  clearManualLocks(d);
});

test("Mi Fitness steps store distance and activity calories", () => {
  const d = emptyDay("2026-09-28");
  applySnapshotToDay(
    d,
    {
      source: "mi_fitness_auto",
      steps: { count: 6244, distance_m: 3755, calories: 312, source: "mi_fitness" },
      sleep: { total_min: 401, deep_min: 63, light_min: 245, rem_min: 93, avg_hr: 57, in_bed_min: 414 },
      heart_rate: { avg: 74, min: 49, max: 115, samples: 117 },
      workouts: [{ name: "Ходьба", duration_min: 10, calories: 49, distance_m: 736 }],
    },
    { force: true },
  );
  assert.equal(d.steps, 6244);
  assert.equal(d.steps_distance_m, 3755);
  assert.equal(d.steps_calories, 312);
  assert.equal(d.sleep_avg_hr, 57);
  assert.equal(d.heart_rate.avg, 74);
  assert.equal(d.workouts.length, 1);
});

test("week goal stats count days in range", () => {
  const stats = weekGoalStats(
    [
      { calories: 2000 },
      { calories: 2200 },
      { calories: 1950 },
      { calories: null },
    ],
    { kcal_min: 1900, kcal_max: 2100 },
  );
  assert.equal(stats.inGoal, 2);
  assert.equal(stats.withCal, 3);
});

test("syncTone covers busy stale off ok", () => {
  assert.equal(syncTone({ connected: true, refreshing: true }).tone, "busy");
  assert.equal(syncTone({ connected: false }).tone, "off");
  const staleAt = new Date(Date.now() - 7 * 3600000).toISOString();
  assert.equal(syncTone({ connected: true, lastSyncedAt: staleAt }).tone, "stale");
  const freshAt = new Date(Date.now() - 10 * 60000).toISOString();
  assert.equal(syncTone({ connected: true, lastSyncedAt: freshAt }).tone, "ok");
});

test("force refresh replaces cloud BP and keeps manuals", () => {
  const d = emptyDay("2026-08-27");
  d.bp = [
    { systolic: 147, diastolic: 91, measured_at: "2026-08-27", source: "medm_bp" },
    { systolic: 120, diastolic: 80, measured_at: "2026-08-27T08:00:00", source: "manual" },
  ];
  applySnapshotToDay(
    d,
    {
      blood_pressure: {
        readings_today: [
          { systolic: 133, diastolic: 88, pulse: 72, measured_at: "2026-08-27T09:05:00", source: "medm_bp" },
          { systolic: 140, diastolic: 90, pulse: 68, measured_at: "2026-08-27T14:13:00", source: "medm_bp" },
        ],
        latest: { systolic: 140, diastolic: 90, pulse: 68, measured_at: "2026-08-27T14:13:00", source: "medm_bp" },
      },
    },
    { force: true },
  );
  assert.equal(d.bp.length, 3);
  assert.equal(latestBpReading(d.bp).systolic, 140);
  assert.equal(latestBpReading(d.bp).measured_at, "2026-08-27T14:13:00");
  assert.ok(d.bp.some((b) => b.source === "manual" && b.systolic === 120));
  assert.equal(d.bp.some((b) => b.measured_at === "2026-08-27"), false);
});

test("profile merge last-write-wins", () => {
  const local = { height_cm: 165, updated_at: "2026-08-20T12:00:00Z", medications: ["A"] };
  const server = { height_cm: 170, updated_at: "2026-08-20T10:00:00Z", medications: ["B"] };
  const a = mergeProfilesLww(local, server);
  assert.equal(a.winner, "local");
  assert.equal(a.shouldPush, true);
  assert.equal(a.profile.height_cm, 165);

  const b = mergeProfilesLww(
    { height_cm: 165, updated_at: "2026-08-20T09:00:00Z" },
    { height_cm: 170, updated_at: "2026-08-20T11:00:00Z" },
  );
  assert.equal(b.winner, "server");
  assert.equal(b.profile.height_cm, 170);
});

test("formatSleepDuration and sleep quality", () => {
  assert.equal(formatSleepDuration(401), "6 ч 41 мин");
  assert.equal(formatSleepDuration(45), "45 мин");
  assert.equal(sleepQualityLabel(401), "Хорошо");
  assert.equal(sleepQualityLabel(480), "Отлично");
});

test("buildHealthTiles wires available day metrics", () => {
  const d = emptyDay("2026-09-28");
  d.sleep_min = 401;
  d.sleep_deep_min = 63;
  d.sleep_light_min = 245;
  d.sleep_rem_min = 93;
  d.sleep_wake_at = "2026-09-28T07:12:00+03:00";
  d.steps = 6244;
  d.steps_distance_m = 3755;
  d.steps_calories = 312;
  d.heart_rate = {
    avg: 74,
    min: 49,
    max: 115,
    samples: 117,
    latest: 81,
    sample_at: "2026-09-28T18:40:00+03:00",
  };
  d.bp = [{ systolic: 139, diastolic: 87, pulse: 72, measured_at: "2026-09-28T10:00:00", source: "medm" }];
  d.weight_kg = 111.3;
  d.weight_measured_at = "2026-09-28T08:05:00";
  d.body_composition = { weight_kg: 111.3, bmi: 34.1, measured_at: "2026-09-28T08:05:00" };
  d.workouts = [{ name: "Ходьба", duration_min: 10, calories: 49, start_at: "2026-09-28T17:00:00+00:00" }];
  const tiles = buildHealthTiles(d, { miConnected: true, dateLabel: "28 сентября" });
  assert.equal(tiles.length, 7);
  const byId = Object.fromEntries(tiles.map((t) => [t.id, t]));
  assert.equal(byId.sleep.value, "6 ч 41 мин");
  assert.equal(byId.sleep.empty, false);
  assert.match(byId.sleep.sub, /подъём 07:12/);
  assert.equal(byId.steps.value, "6244");
  assert.equal(byId.heart.value, "81");
  assert.match(byId.heart.sub, /18:40/);
  assert.match(byId.heart.sub, /ср\. 74/);
  assert.equal(byId.activity.value, "312");
  assert.equal(byId.bp.value, "139/87");
  assert.match(byId.bp.sub, /10:00/);
  assert.equal(byId.weight.value, "111.3");
  assert.match(byId.weight.sub, /08:05/);
  assert.equal(byId.workouts.value, "1");
  assert.match(byId.workouts.sub, /20:00|17:00/);
});

test("formatMetricClock treats naive ISO as Moscow wall time", () => {
  assert.equal(formatMetricClock("2026-09-28T10:00:00"), "10:00");
  assert.equal(formatMetricClock("2026-09-28T18:40:00+03:00"), "18:40");
  assert.ok(Number.isFinite(parseMetricInstant("2026-09-28T10:00:00")));
});

test("cloudFreshnessHint mirrors steps hint wording", () => {
  const now = Date.parse("2026-10-21T21:00:00+03:00");
  assert.match(
    cloudFreshnessHint("2026-10-21T14:13:14+03:00", { now, staleMinutes: 90 }),
    /облако до 14:13/,
  );
});

test("applySnapshotToDay keeps latest metric timestamps", () => {
  const d = emptyDay("2026-10-21");
  applySnapshotToDay(
    d,
    {
      source: "mi_fitness_auto",
      sleep: {
        total_min: 400,
        deep_min: 60,
        light_min: 240,
        rem_min: 100,
        bed_at: "2026-10-20T23:10:00+03:00",
        wake_at: "2026-10-21T06:50:00+03:00",
      },
      heart_rate: {
        avg: 70,
        min: 50,
        max: 110,
        samples: 40,
        latest: 76,
        sample_at: "2026-10-21T15:01:00+03:00",
        updated_at: "2026-10-21T15:02:00+03:00",
      },
      weight: { kg: 110.2, measured_at: "2026-10-21T08:00:00", source: "xiaomi_home" },
    },
    { force: true },
  );
  assert.equal(d.sleep_wake_at, "2026-10-21T06:50:00+03:00");
  assert.equal(d.sleep_bed_at, "2026-10-20T23:10:00+03:00");
  assert.equal(d.heart_rate.latest, 76);
  assert.equal(d.heart_rate.sample_at, "2026-10-21T15:01:00+03:00");
  assert.equal(d.weight_measured_at, "2026-10-21T08:00:00");
  assert.equal(d.body_composition.measured_at, "2026-10-21T08:00:00");
});

test("buildHealthTiles keeps empty placeholders", () => {
  const tiles = buildHealthTiles(emptyDay("2026-09-28"), { miConnected: true });
  assert.equal(tiles.length, 7);
  assert.ok(tiles.every((t) => t.empty));
  assert.equal(tiles.find((t) => t.id === "sleep").value, "Нет данных");
});

test("stepsCloudHint warns when Xiaomi upload is stale", () => {
  const now = Date.parse("2026-10-21T21:00:00+03:00");
  const stale = stepsCloudHint(
    { steps_updated_at: "2026-10-21T14:13:14+03:00" },
    { now, staleMinutes: 90 },
  );
  assert.match(stale, /облако до 14:13/);
  assert.match(stale, /Mi Fitness/);
  const fresh = stepsCloudHint(
    { steps_updated_at: "2026-10-21T20:30:00+03:00" },
    { now, staleMinutes: 90 },
  );
  assert.match(fresh, /^облако 20:30/);
  assert.equal(fresh.includes("откройте"), false);
});

test("applySnapshotToDay keeps Xiaomi step freshness", () => {
  const d = emptyDay("2026-10-21");
  applySnapshotToDay(
    d,
    {
      source: "mi_fitness_auto",
      steps: {
        count: 2186,
        distance_m: 1298,
        calories: 146,
        source: "mi_fitness",
        updated_at: "2026-10-21T14:13:14+03:00",
        sample_at: "2026-10-21T14:10:00+03:00",
      },
    },
    { force: true },
  );
  assert.equal(d.steps, 2186);
  assert.equal(d.steps_updated_at, "2026-10-21T14:13:14+03:00");
  assert.equal(d.steps_sample_at, "2026-10-21T14:10:00+03:00");
});

test("normalizeMedications dedupes and trims", () => {
  assert.deepEqual(
    normalizeMedications([" Эдарби АМ 40+5 ", "эдарби ам 40+5", "Магний", ""]),
    ["Эдарби АМ 40+5", "Магний"],
  );
  assert.deepEqual(normalizeMedications("A, B, a"), ["A", "B"]);
});

test("med intake stores name and time", () => {
  assert.equal(normalizeMedTime("8:30"), "08:30");
  assert.equal(normalizeMedTime("08.05"), "08:05");
  let taken = setMedTakenTime([], "Эдарби АМ", "8:30");
  assert.deepEqual(taken, [{ name: "Эдарби АМ", time: "08:30" }]);
  assert.equal(medTakenTime(taken, "Эдарби АМ"), "08:30");
  taken = setMedTakenTime(taken, "Эдарби АМ", "");
  assert.deepEqual(taken, []);
});

test("normalizeMedsTaken migrates legacy name list", () => {
  // Legacy name-only marks without time are dropped (need explicit time now).
  assert.deepEqual(normalizeMedsTaken(["Эдарби АМ", ""]), []);
  assert.deepEqual(
    normalizeMedsTaken([{ name: "Магний", time: "21:00" }, "Магний"]),
    [{ name: "Магний", time: "21:00" }],
  );
});

test("applySnapshotToDay restores medications_taken with times", () => {
  const d = emptyDay("2026-10-31");
  applySnapshotToDay(
    d,
    { medications_taken: [{ name: "Эдарби АМ", time: "08:15" }, ""] },
    { force: true },
  );
  assert.deepEqual(d.meds_taken, [{ name: "Эдарби АМ", time: "08:15" }]);
});
