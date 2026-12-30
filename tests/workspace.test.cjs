const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

const assets = join(__dirname, '..', 'campus_tools', 'static');
const read = name => readFileSync(join(assets, name), 'utf8');
const markup = read('index.html');

function workspace() {
  let spec;
  let clipboard = '';
  const sandbox = vm.createContext({
    Vue: { createApp(options) { spec = options; return { mount() {} }; } },
    navigator: { clipboard: { async writeText(text) { clipboard = text; } } },
    setTimeout: () => 0,
    clearTimeout() {},
    confirm: () => false,
    fetch: async () => assert.fail('A test attempted to contact a remote service'),
  });
  for (const [, file] of markup.matchAll(/<script src="\/([\w.-]+\.js)"/g)) {
    vm.runInContext(read(file), sandbox, { filename: file });
  }
  const model = spec.data();
  for (const [key, method] of Object.entries(spec.methods)) model[key] = method.bind(model);
  for (const [key, get] of Object.entries(spec.computed)) {
    Object.defineProperty(model, key, { get: get.bind(model) });
  }
  return { model, clipboard: () => clipboard, marks: vm.runInContext('Gradebook', sandbox) };
}

async function importDemo(model) {
  model.classroom = { authenticated: true, account: 'demo-student' };
  model.requestJson = async path => {
    assert.equal(path, '/api/classrooms/grades');
    return {
      courses: [
        { id: 'one', semester: [2025, 1], name: '测试课一', teacher: '甲', credit: 4, score: 90 },
        { id: 'two', semester: [2025, 1], name: '测试课二', teacher: '乙', credit: 1, score: '优秀' },
      ],
    };
  };
  await model.openPanel('gpa');
  assert.equal(model.gpa.error, '');
  assert.equal(model.gpa.loaded, true);
}

test('each template event points to an existing method or a field assignment', () => {
  const { model } = workspace();
  const events = [...markup.matchAll(/@[\w.:-]+="(\w+)([^"]*)"/g)];
  assert.ok(events.length > 20);
  for (const [, name, rest] of events) {
    if (rest.includes('=') && !rest.startsWith('(')) assert.ok(name in model, name);
    else assert.equal(typeof model[name], 'function', name);
  }
  for (const [, url] of markup.matchAll(/(?:src|href)="\/([^"]+)"/g)) {
    assert.ok(read(url).length > 0, url);
  }
});

test('the grade scale handles text, numeric grades, exclusions and course names', () => {
  const { marks } = workspace();
  assert.equal(marks.pointsOf(90), 3.81);
  assert.equal(marks.pointsOf(60), 1);
  assert.equal(marks.pointsOf(59), 0);
  assert.equal(marks.pointsOf('优秀'), 4);
  assert.equal(marks.pointsOf('缓考'), null);
  assert.equal(marks.isPolicyCourse({ name: '形势与政策（秋）' }), true);
  assert.equal(marks.isPolicyCourse({ course_code: 'DEMO' }), false);
});

test('the transcript can be filtered, edited, extended, and restored', async () => {
  const { model } = workspace();
  await importDemo(model);
  assert.equal(model.gradeTotals.avgGpaText, '3.8480');
  assert.equal(model.visibleTerms[0].displayCourses.length, 2);
  model.gpa.searchQuery = '乙';
  assert.equal(model.visibleTerms[0].displayCourses[0].id, 'two');
  model.gpa.searchQuery = '';
  const course = model.gpa.courses[0];
  model.beginMarkEdit(course);
  model.gpa.editingValue = '100';
  model.finishMarkEdit(course);
  assert.equal(model.gradeTotals.avgGpaText, '4.0000');
  model.gpa.draft.name = '模拟课';
  assert.ok(model.addForecast());
  assert.equal(model.gradeTotals.totalCourses, 3);
  assert.equal(model.gradesChanged, true);
  model.restoreTranscript();
  assert.equal(model.gradeTotals.avgGpaText, '3.8480');
  assert.equal(model.gradesChanged, false);
});

test('exported totals contain no account, teacher or course details', async () => {
  const { model, clipboard } = workspace();
  await importDemo(model);
  assert.equal(await model.copyTotals(), true);
  assert.match(clipboard(), /3\.8480/);
  assert.doesNotMatch(clipboard(), /demo-student|测试课|甲|乙/);
});

test('preview mode cannot submit and leaving clears the in-memory password', () => {
  const { model } = workspace();
  model.syncReviews({ authenticated: true, phase: 'ready', items: [], can_submit: false });
  assert.equal(model.canConfirmReviews, false);
  model.evaluation.password = 'dummy';
  model.pauseReviewUpdates();
  assert.equal(model.evaluation.password, '');
});

test('booking helper page events, assets, default trigger time, and brand isolation hold', () => {
  const bookingHtml = read('booking.html');
  assert.match(bookingHtml, /约座小帮手/);
  assert.doesNotMatch(bookingHtml, /seatsniper/i);
  assert.doesNotMatch(bookingHtml, /Campus Study Tools/i);
  assert.match(bookingHtml, /<svg[^>]*class="helper-logo"/);
  assert.doesNotMatch(bookingHtml, /06:30:08/);
  assert.doesNotMatch(bookingHtml, /start_time/);

  let spec;
  const sandbox = vm.createContext({
    Vue: { createApp(options) { spec = options; return { mount() {} }; } },
    setTimeout: () => 0,
    clearTimeout() {},
    confirm: () => false,
    fetch: async () => assert.fail('A test attempted to contact a remote service'),
  });
  for (const [, file] of bookingHtml.matchAll(/<script src="\/([\w.-]+\.js)"/g)) {
    vm.runInContext(read(file), sandbox, { filename: file });
  }
  const model = spec.data();
  for (const [key, method] of Object.entries(spec.methods)) model[key] = method.bind(model);
  for (const [key, get] of Object.entries(spec.computed)) {
    Object.defineProperty(model, key, { get: get.bind(model) });
  }
  assert.ok(!('start_time' in model.form));

  const events = [...bookingHtml.matchAll(/@[\w.:-]+="(\w+)([^"]*)"/g)];
  assert.ok(events.length > 15);
  for (const [, name, rest] of events) {
    if (rest.includes('=') && !rest.startsWith('(')) assert.ok(name in model, name);
    else assert.equal(typeof model[name], 'function', name);
  }
  for (const [, url] of bookingHtml.matchAll(/(?:src|href)="\/([^"]+)"/g)) {
    assert.ok(read(url).length > 0, url);
  }
});
