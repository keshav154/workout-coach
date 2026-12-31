// Runtime smoke test for the template JS: mock the browser, load the script,
// and actually invoke the main render functions with realistic payloads so a
// ReferenceError (undefined variable) surfaces instead of hiding until runtime.
const fs = require('fs');
const vm = require('vm');
const path = process.argv[2];
const html = fs.readFileSync(path, 'utf8');
// The app's main script is the largest inline block (a tiny theme script runs in <head>).
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).sort((a, b) => b.length - a.length)[0];

// A permissive mock: any property/method access returns another mock.
function mock() {
  const fn = function () { return mock(); };
  return new Proxy(fn, {
    get(_t, p) {
      if (p === 'style') return {};
      if (p === 'classList') return { toggle(){}, add(){}, remove(){}, contains(){return false} };
      if (p === 'dataset') return {};
      if (p === 'value') return '';
      if (p === 'textContent') return '';
      if (p === 'children' || p === 'files') return [];
      if (p === 'length') return 0;
      if (p === Symbol.toPrimitive) return () => 0;
      if (p === 'offsetWidth' || p === 'width' || p === 'height') return 300;
      return mock();
    },
    set() { return true; },
    apply() { return mock(); },
  });
}
const doc = {
  getElementById: () => mock(),
  createElement: () => mock(),
  querySelector: () => mock(),
  querySelectorAll: () => [],
  body: mock(),
  addEventListener() {},
};

const MOCK = {
  '/nutrition_data': { totals: { calories: 800, protein_g: 40, carbs_g: 60, fat_g: 20, count: 1 },
    targets: { calories: 2300, protein_g: 194, carbs_g: 250, fat_g: 64 },
    burned: 500, adjusted_calories: 2800, net_calories: 300,
    meals: [{ description: 'Dal', calories: 400, protein_g: 20, carbs_g: 55, fat_g: 9 }],
    week: [{ date: '2026-08-10', calories: 1000 }, { date: '2026-08-11', calories: 2000 }],
    protein_fix: { gap: 40, options: [{ name: 'Paneer', protein_g: 30 }] } },
  '/water': { ml: 1500, goal: 3500, count: 6, glass_ml: 250, week: [] },
  '/meal_quick': { frequent: [{ description: 'Dal', calories: 400, protein_g: 20, carbs_g: 55, fat_g: 9, count: 3 }], yesterday: [] },
  '/dashboard': { ready: true, name: 'K', date: '2026-08-16',
    week_activity: [{ date: '2026-08-16', dow: 'S', trained: true, rest: false, today: true }],
    workout: { day: 'A', name: 'Push', focus: 'chest', exercises: 6, done_today: false, rest_day: false },
    water: { ml: 1500, goal: 3500 },
    nutrition: { calories: 800, protein_g: 40, cal_target: 2300, adjusted_target: 2800, burned: 500, protein_target: 194, meals: 1 },
    habits: [{ name: 'Log meals', done_today: false, streak: 3 }],
    quests: { date: '2026-08-16', items: [
        { name: 'Train or rest as planned', stat: 'strength', kind: 'auto', xp: 20, status: 'done', source: 'auto', detail: 'session logged',
          frequency: 'Daily', difficulty: 'Hard', progress: { value: 1, target: 1, unit: '' }, streak: 9, image: 'https://images.unsplash.com/photo-x' },
        { name: 'Read 10 pages', stat: 'mind', kind: 'manual', xp: 10, status: 'skipped', source: null, detail: '',
          frequency: 'Daily', difficulty: 'Medium', progress: { value: 0, target: 1, unit: '' }, streak: 0, image: null },
        { name: 'Walk', stat: 'recovery', kind: 'auto', xp: 10, status: 'no_data', source: null, detail: '',
          frequency: 'Daily', difficulty: 'Medium', progress: { value: 6200, target: 8000, unit: 'steps' }, streak: 3, image: 'https://images.unsplash.com/photo-y' },
        { name: 'Mobility and posture', stat: 'recovery', kind: 'manual', xp: 10, status: 'open', source: null, detail: '' }],
      is_today: true, nav: { prev: '2026-08-15', next: '2026-08-17', today: '2026-08-16' }, counts: { todo: 2, done: 1, skipped: 1 },
      possible: 40, earned: 20, perfect: false, counted: false, streak: 4, best_streak: 6, shields: 1,
      hard_mode: true, paused: false, pause: null, upcoming_pause: { start: '2026-08-20', end: '2026-08-22' },
      program: { started: true, start_date: '2026-08-01', day: 16, length: 66, end_date: '2026-10-05', graduated_on: null, next_milestone: 21 },
      level: { level: 3, xp: 420, level_start: 300, next_level_at: 600, into_level: 120, level_span: 300 } },
    health: { steps: 9000, active_kcal: 500, resting_hr: 56, sleep_hours: 7, energy_score: 74 },
    recovery: { score: 7, label: 'train as planned', reasons: ['watch energy score 74/100'], source: 'watch' },
    streak: 3, consistent_weeks: 2, sessions_this_week: 3, days_per_week: 6, last_weight: 96.5 },
  '/money_data': { month: '2026-08', is_current: true, total: 700, avg_per_day: 350,
    by_category: [{ category: 'Food', amount: 500, budget: 8000 }],
    day_series: [{ date: '2026-08-03', amount: 700 }], months: [{ month: '2026-08', total: 700 }],
    recent: [{ id: 'e1', date: '2026-08-03', amount: 500, category: 'Food', description: 'dal' }] },
  '/stats': { total_sessions: 10, last_weight: 96.5, weight_delta_week: -0.3, next_day: 'A', next_name: 'Push',
    sessions_this_week: 3, days_per_week: 6, streak: 3, consistent_weeks: 2,
    recent_sessions: [{ day: 'A', name: 'Push', date: '2026-08-16', exercises: 3, detail: [] }],
    plateaus: [], volume: { this_week: 5000, last_week: 4000 },
    heatmap: [{ date: '2026-08-10', volume: 0, dow: 0 }, { date: '2026-08-16', volume: 200, dow: 6 }],
    heatmap_meta: { training_days: 1, span_days: 7, first_date: '2026-08-10', best_streak: 1, total_kg: 200 } },
  '/today_program': { ready: true, day: 'B', scheduled_day: 'A', override: true, name: 'Pull', today: '2026-08-16',
    rotation: [{ day: 'A', name: 'Push' }, { day: 'B', name: 'Pull' }], week: [], autodeload: [],
    exercises: [{ name: 'Dumbbell Row', sets: 3, rep_range: '8-12', superset_linked: false, history: [],
                  suggestion: { weight: 16, target_reps: 10, reason: 'r', kind: 'rep_up' } },
                { name: 'Hammer Curl', sets: 3, rep_range: '8-12', superset_linked: true, history: [] }] },
  '/freshness': { recommended: 'B', scheduled: 'A', agrees: false, reason: 'fresher',
    freshness: [{ muscle: 'Chest', score: 30, state: 'fatigued', days_since: 1, detrained: false },
                { muscle: 'Back', score: 100, state: 'fresh', days_since: null, detrained: true }], day_scores: [] },
  '/mesocycle': { week: 2, total_weeks: 5, phase: 'accumulation', focus: 'ramp' },
  '/habits': { habits: [] },
  '/quests/library': { categories: [{ key: 'mind', label: 'Mind', habits: [
      { id: 'read-10', name: 'Read 10 pages', about: 'A book, not a feed.', stat: 'mind', xp: 10, auto: false, added: false, image: 'https://images.unsplash.com/photo-z' },
      { id: 'sleep-8', name: 'Sleep 8 hours', about: 'From your watch.', stat: 'recovery', xp: 15, auto: true, added: true }] }] },
  '/quests/stats': { level: { level: 3, xp: 420, level_start: 300, next_level_at: 600, into_level: 120, level_span: 300 },
    streak: 4, best_streak: 6, shields: 1, hard_mode: true, weakest_stat: 'Recovery',
    stats: [{ stat: 'strength', label: 'Strength', score: 90 }, { stat: 'fuel', label: 'Fuel', score: null }, { stat: 'mind', label: 'Mind', score: 40 }],
    calendars: [{ name: 'Walk', stat: 'recovery', days: [{ date: '2026-08-16', status: 'done' }, { date: '2026-08-15', status: null }] }],
    history: [], milestones: [], program: {},
    tiles: { streak: 4, best_streak: 6, xp: 420, perfect_days: 2, ticks: 30 }, achievements_unlocked: 1,
    achievements: [{ id: 'first', icon: '✓', name: 'First tick', how: 'x', unlocked: true, on: '2026-08-01' },
                   { id: 'streak7', icon: '7', name: 'One week', how: 'y', unlocked: false, on: null }] },
  '/quests': { date: '2026-08-16', items: [], possible: 0, earned: 0, streak: 0, shields: 0, hard_mode: false,
    paused: false, pause: null, upcoming_pause: null, program: { started: false, length: 66 },
    level: { level: 1, xp: 0, level_start: 0, next_level_at: 100, into_level: 0, level_span: 100 },
    habits: [{ name: 'Walk', stat: 'recovery', kind: 'auto', rule: 'steps_at_least', target: 8000, xp: 10, days: [0,1,2,3,4,5,6], start_week: 3, status: 'active' }] }, '/goals_data': { goals: [] }, '/records': { best: [], recent_prs: [] },
  '/measurements': { series: {}, latest: {} }, '/photos': { photos: [] },
  '/achievements': { badges: [] }, '/chart_data': { weight: [], volume: [], exercises: {} },
  '/cardio': { types: ['Run'], today: [], recent: [] },
  '/recipes': { recipes: [{ id: 'r', name: 'Bhurji', servings: 2, per_serving: { calories: 400, protein_g: 25, carbs_g: 8, fat_g: 28 } }] },
};
const fetch = async (url) => {
  const key = url.split('?')[0];
  return { ok: true, status: 200, json: async () => MOCK[key] || {}, blob: async () => mock() };
};

const sandbox = {
  document: doc, window: { addEventListener() {}, matchMedia: () => ({ matches: false }) },
  navigator: { serviceWorker: { register: async () => {} }, vibrate() {}, mediaDevices: {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  fetch, setTimeout: (f) => { try { f(); } catch (e) {} }, clearTimeout() {}, setInterval() {}, clearInterval() {},
  performance: { now: () => 0 }, requestAnimationFrame() {}, AbortController: function(){ this.abort=()=>{}; this.signal={}; },
  URL: { createObjectURL: () => 'blob:x', revokeObjectURL() {} }, alert() {}, confirm: () => true, prompt: () => null,
  console, Math, Date, JSON, Object, Array, Number, String, Boolean, parseInt, parseFloat, isNaN, Promise, Symbol,
  encodeURIComponent, decodeURIComponent,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(js, sandbox);

(async () => {
  const fns = ['loadFuel', 'loadDashboard', 'loadMoney', 'loadStatsView', 'loadCardio', 'loadWater',
               'loadWorkout', 'loadFreshness', 'offerPasskey', 'closeDemo', 'loadRecipes', 'openRecipe',
               'loadQuestStats', 'openQuests'];
  let failed = false;
  for (const name of fns) {
    try {
      if (typeof sandbox[name] === 'function') { await sandbox[name](); }
      else { console.error('MISSING fn:', name); failed = true; }
    } catch (e) {
      console.error(`RUNTIME ERROR in ${name}(): ${e.name}: ${e.message}`);
      failed = true;
    }
  }
  if (failed) process.exit(1);
  console.log('UI smoke OK — all render functions ran without ReferenceError');
})();
