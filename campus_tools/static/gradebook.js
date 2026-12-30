/* GPA 计算与模拟（4.0 抛物线算法；成绩仅存内存，不落本地存储）。 */
const Gradebook = (() => {
  const LETTER_POINTS = Object.freeze({
    A: 4,
    B: 3,
    C: 2,
    D: 1,
    E: 0,
    P: 3,
    NP: 0,
    F: 0,
  });

  const MARK_VALUES = Object.freeze({
    A: 95,
    B: 85,
    C: 75,
    D: 65,
    E: 55,
    P: 85,
    NP: 55,
    F: 55,
  });

  const MARK_LABELS = Object.freeze({
    '优秀': 'A',
    '良好': 'B',
    '中等': 'C',
    '及格': 'D',
    '不及格': 'E',
    '合格': 'P',
    '不合格': 'NP',
    '通过': 'P',
    '未通过': 'NP',
    '优': 'A',
    '良': 'B',
    '中': 'C',
    '退课': 'W',
    '缓考': 'I',
    '免修': 'EX',
  });

  const EXEMPT_MARKS = new Set(['W', 'I', 'EX']);
  const SPECIAL_MARKS = new Set([...Object.keys(LETTER_POINTS), 'W', 'I', 'EX', 'DEL']);

  const TRANSCRIPT_NAMES = Object.freeze({
    allPassingScores: '全部及格成绩',
    schemeScores: '方案成绩',
    coursePropertyScores: '课程属性成绩',
    allTermScores: '历年成绩',
  });

  function canonicalMark(score) {
    if (typeof score !== 'string') {
      if (typeof score === 'number' && Number.isFinite(score)) return String(score);
      return '';
    }
    const trimmed = score.trim();
    const upper = trimmed.toUpperCase();
    return MARK_LABELS[upper] || MARK_LABELS[trimmed] || upper;
  }

  function acceptsMark(score) {
    const normalized = canonicalMark(score);
    if (!normalized) return false;
    if (SPECIAL_MARKS.has(normalized)) return true;
    const numeric = Number(normalized);
    return !Number.isNaN(numeric) && numeric >= 0 && numeric <= 100;
  }

  function percentPoints(score) {
    if (score < 60) return 0;
    const gpa = 4 - 3 * (100 - score) ** 2 / 1600;
    return Math.round((gpa + 1e-12) * 100) / 100;
  }

  function pointsOf(score) {
    const normalized = canonicalMark(score);
    if (!normalized) return null;
    const numeric = Number(normalized);
    if (!Number.isNaN(numeric)) {
      if (numeric < 0 || numeric > 100) return null;
      return percentPoints(numeric);
    }
    if (EXEMPT_MARKS.has(normalized) || normalized === 'DEL') return null;
    if (Object.prototype.hasOwnProperty.call(LETTER_POINTS, normalized)) {
      return LETTER_POINTS[normalized];
    }
    return null;
  }

  function hasPoints(score) {
    return pointsOf(score) !== null;
  }

  function numericEquivalent(score) {
    const normalized = canonicalMark(score);
    if (!normalized) return null;
    const numeric = Number(normalized);
    if (!Number.isNaN(numeric)) return numeric;
    if (Object.prototype.hasOwnProperty.call(MARK_VALUES, normalized)) {
      return MARK_VALUES[normalized];
    }
    return null;
  }

  function weightedAverage(courses) {
    let creditTotal = 0.0;
    let gpaTotal = 0.0;
    for (const info of courses || []) {
      const gpa = pointsOf(info.score);
      if (gpa === null) continue;
      const credit = Number(info.credit);
      if (!Number.isFinite(credit) || credit <= 0) continue;
      gpaTotal += gpa * credit;
      creditTotal += credit;
    }
    return gpaTotal / creditTotal;
  }

  function percentOf(gpa) {
    const inner = Math.max(0, (6400 - 1600 * gpa) / 3);
    return 100 - Math.sqrt(inner);
  }

  function formatPoints(score) {
    const normalized = canonicalMark(score);
    if (normalized === 'W') return '退课';
    if (normalized === 'I') return '缓考';
    if (normalized === 'EX') return '免修';
    const gpa = pointsOf(score);
    if (gpa === null) return '-';
    return gpa.toFixed(2);
  }

  function formatEquivalent(gpa) {
    if (!Number.isFinite(gpa)) return '--.-';
    return percentOf(Number(gpa)).toFixed(1);
  }

  function markRank(course) {
    const gpa = pointsOf(course.score);
    if (gpa !== null) {
      // 优先按真实单科绩点降序（优秀 4.00 排在 98/3.99 之前，84/3.52 排在 良好 3.00 之前），
      // 同绩点时再按等效百分分值区分（100 > 99 > 优秀）。
      const eq = numericEquivalent(course.score);
      const tie = (eq !== null && !Number.isNaN(eq)) ? eq : 0;
      return gpa * 1000 + tie;
    }
    switch (canonicalMark(course.score)) {
      case 'EX': return -2;
      case 'I': return -3;
      case 'W': return -4;
      default: return -5;
    }
  }

  function attainedRatio(score) {
    const gpa = pointsOf(score);
    if (gpa === null || gpa < 1) return 100;
    return 100 * (gpa - 1.0) / 3;
  }

  function hasFullPoints(score) {
    const gpa = pointsOf(score);
    return gpa !== null && gpa >= 4;
  }

  function termNumbers(course) {
    if (Array.isArray(course.semester) && course.semester.length >= 2) {
      return [Number(course.semester[0]) || 0, Number(course.semester[1]) || 0];
    }
    return [0, 0];
  }

  function termId(course) {
    const [y, t] = termNumbers(course);
    return `${String(y).padStart(4, '0')}-${String(t).padStart(2, '0')}-${course.semester_label || ''}`;
  }

  function termCaption(year, term) {
    const y = Number(year);
    const t = Number(term);
    if (!Number.isInteger(y) || y <= 0) return '未分学期';
    const fullYear = y < 100 ? 2000 + y : y;
    const season = ({ 1: '秋', 2: '春', 3: '暑' })[t] || `第${t}学期`;
    return `${fullYear}-${fullYear + 1}学年 ${season}`;
  }

  function abbreviatedTerm(label, semester) {
    const [y, t] = Array.isArray(semester) ? semester : [0, 0];
    if (Number.isInteger(y) && y >= 1990 && t >= 1) {
      const y1 = String(y % 100).padStart(2, '0');
      const y2 = String((y + 1) % 100).padStart(2, '0');
      const season = ({ 1: '秋', 2: '春', 3: '暑' })[t] || `第${t}学期`;
      return `${y1}-${y2} ${season}`;
    }
    return String(label || '未分学期').replace(/20(\d{2})-20(\d{2})学年\s*/, '$1-$2 ');
  }

  function isPolicyCourse(course) {
    if (!course) return false;
    const name = String(course.name || '');
    return name.includes('形势与政策');
  }

  function yearCaption(course) {
    const [y] = termNumbers(course);
    if (y >= 1990) return `${y}-${y + 1}`;
    const m = String(course.semester_label || '').match(/(\d{4}-\d{4})/);
    return m ? m[1] : '';
  }

  function collectTerms(courses) {
    const map = new Map();
    for (const info of courses || []) {
      const key = termId(info);
      if (!map.has(key)) {
        map.set(key, {
          key,
          semester: termNumbers(info),
          label: info.semester_label || termCaption(...termNumbers(info)),
          courses: [],
        });
      }
      map.get(key).courses.push(info);
    }
    return [...map.values()].sort((a, b) => a.key.localeCompare(b.key));
  }

  function suggestedTerm() {
    const now = new Date();
    const month = now.getMonth() + 1;
    const year = now.getFullYear();
    if (month >= 9) return [year, 1];
    if (month <= 2) return [year - 1, 1];
    if (month <= 7) return [year - 1, 2];
    return [year - 1, 3];
  }

  function copyRecord(c) {
    return {
      ...c,
      semester: [...termNumbers(c)],
      credit: Number(c.credit),
      score: String(c.score ?? ''),
      original_score: String(c.original_score ?? c.score ?? ''),
      included: c.included !== false,
      is_user_created: !!c.is_user_created,
      unpassed: !!c.unpassed,
    };
  }

  function creditLabel(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) return '0';
    return Number.isInteger(num) ? String(num) : String(Number(num.toFixed(2)));
  }

  function pointBand(gpa) {
    if (gpa === null || !Number.isFinite(gpa)) return 'muted';
    if (gpa >= 3.7) return 'great';
    if (gpa >= 3.2) return 'good';
    if (gpa >= 2.2) return 'mid';
    if (gpa > 0) return 'low';
    return 'fail';
  }

  function markBand(score) {
    const norm = canonicalMark(score);
    if (EXEMPT_MARKS.has(norm)) return 'muted';
    const num = Number(norm);
    if (!Number.isNaN(num) && num === 100) return 'perfect';
    return pointBand(pointsOf(score));
  }

  const newBook = () => {
    const [year, term] = suggestedTerm();
    return {
      busy: '',
      error: '',
      account: '',
      source: '',
      unpassedChecked: false,
      queriedAt: '',
      loaded: false,
      courses: [],
      originalCourses: [],
      filterType: 'ALL',
      filterYear: 'ALL',
      selectedSemesters: [],
      collapsedSemesters: [],
      searchQuery: '',
      includeUnpassed: true,
      adding: false,
      addError: '',
      draft: {
        year: String(year),
        term,
        name: '',
        type: '必修',
        credit: '2',
        score: '90',
      },
      editingId: '',
      editingValue: '',
      nextCustomId: 1,
    };
  };

  const computed = {
    subjectCategories() {
      const seen = new Set();
      for (const c of this.gpa.courses) {
        if (c.type) seen.add(c.type);
      }
      const priority = ['必修', '选修', '限选', '任选', '实践'];
      return [...seen].sort((a, b) => {
        const ia = priority.indexOf(a);
        const ib = priority.indexOf(b);
        if (ia !== -1 || ib !== -1) return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
        return a.localeCompare(b, 'zh-CN');
      });
    },
    studyYears() {
      const years = new Set();
      for (const c of this.gpa.courses) {
        const y = yearCaption(c);
        if (y) years.add(y);
      }
      return [...years].sort((a, b) => b.localeCompare(a));
    },
    hasFailedMarks() {
      return this.gpa.courses.some(c => c.unpassed);
    },
    termOptions() {
      return collectTerms(this.gpa.courses).map(group => ({
        key: group.key,
        semester: group.semester,
        label: group.label,
        shortLabel: abbreviatedTerm(group.label, group.semester),
        courseCount: group.courses.length,
      }));
    },
    policyCourses() {
      return this.gpa.courses.filter(isPolicyCourse);
    },
    includesPolicy() {
      return this.policyCourses.some(c => c.included);
    },
    filteredRecords() {
      const g = this.gpa;
      const picked = Array.isArray(g.selectedSemesters) && g.selectedSemesters.length
        ? new Set(g.selectedSemesters)
        : null;
      return g.courses.filter(c => {
        if (!g.includeUnpassed && c.unpassed) return false;
        if (g.filterType !== 'ALL' && c.type !== g.filterType) return false;
        if (g.filterYear !== 'ALL' && yearCaption(c) !== g.filterYear) return false;
        if (picked && !picked.has(termId(c))) return false;
        return true;
      });
    },
    countedRecords() {
      return this.filteredRecords.filter(c => c.included);
    },
    gradesChanged() {
      const g = this.gpa;
      if (g.courses.length !== g.originalCourses.length) return true;
      return g.courses.some(c => c.is_user_created || !c.included || c.score !== c.original_score);
    },
    gradeFiltersActive() {
      const g = this.gpa;
      return g.filterType !== 'ALL'
        || g.filterYear !== 'ALL'
        || (Array.isArray(g.selectedSemesters) && g.selectedSemesters.length > 0)
        || !g.includeUnpassed;
    },
    averageTitle() {
      const picked = this.gpa.selectedSemesters || [];
      if (!picked.length) return '总绩点';
      if (picked.length === 1) {
        const hit = this.termOptions.find(s => s.key === picked[0]);
        return hit ? `单学期绩点（${hit.shortLabel}）` : '所选学期绩点';
      }
      return `所选 ${picked.length} 个学期绩点`;
    },
    gradeTotals() {
      const active = this.countedRecords;
      const avgGpa = weightedAverage(active);
      let totalCredits = 0;
      let countedCourses = 0;
      for (const c of active) {
        if (hasPoints(c.score) && c.credit > 0) {
          totalCredits += c.credit;
          countedCourses += 1;
        }
      }
      const baselineGpa = weightedAverage(this.gpa.originalCourses);
      const changed = this.gradesChanged || this.gradeFiltersActive;
      const delta = (changed && Number.isFinite(avgGpa) && Number.isFinite(baselineGpa))
        ? avgGpa - baselineGpa : null;
      return {
        avgGpa,
        avgGpaText: Number.isFinite(avgGpa) ? avgGpa.toFixed(4) : '-.----',
        equivScoreText: formatEquivalent(avgGpa),
        totalCredits: Number(totalCredits.toFixed(2)),
        totalCreditsText: creditLabel(totalCredits),
        countedCourses,
        visibleCourses: this.filteredRecords.length,
        totalCourses: this.gpa.courses.length,
        tone: pointBand(avgGpa),
        baselineGpaText: Number.isFinite(baselineGpa) ? baselineGpa.toFixed(4) : '-.----',
        delta,
        deltaText: delta === null ? '' : (Math.abs(delta) < 0.00005 ? '±0.0000' : `${delta > 0 ? '+' : ''}${delta.toFixed(4)}`),
      };
    },
    timeline() {
      const groups = collectTerms(this.filteredRecords);
      const accumulated = [];
      return groups.map(group => {
        const activeInTerm = group.courses.filter(c => c.included);
        accumulated.push(...activeInTerm);
        const termGpa = weightedAverage(activeInTerm);
        const cumGpa = weightedAverage(accumulated);
        const credits = activeInTerm
          .filter(c => hasPoints(c.score) && c.credit > 0)
          .reduce((sum, c) => sum + c.credit, 0);
        return {
          key: group.key,
          semester: group.semester,
          label: group.label,
          courseCount: group.courses.length,
          activeCount: activeInTerm.length,
          creditsText: creditLabel(credits),
          termGpa,
          termGpaText: Number.isFinite(termGpa) ? termGpa.toFixed(4) : '-.----',
          termScoreText: formatEquivalent(termGpa),
          termTone: pointBand(termGpa),
          cumGpa,
          cumGpaText: Number.isFinite(cumGpa) ? cumGpa.toFixed(4) : '-.----',
          cumTone: pointBand(cumGpa),
        };
      });
    },
    termSections() {
      const groups = collectTerms(this.filteredRecords).reverse();
      return groups.map(group => {
        const sorted = group.courses.slice().sort((a, b) => {
          const va = markRank(a);
          const vb = markRank(b);
          if (va !== vb) return vb - va;
          return String(a.name || '').localeCompare(String(b.name || ''), 'zh-CN');
        });
        const active = sorted.filter(c => c.included);
        const avgGpa = weightedAverage(active);
        const credits = active
          .filter(c => hasPoints(c.score) && c.credit > 0)
          .reduce((sum, c) => sum + c.credit, 0);
        return {
          key: group.key,
          semester: group.semester,
          label: group.label,
          shortLabel: abbreviatedTerm(group.label, group.semester),
          courseCount: sorted.length,
          activeCount: active.length,
          creditsText: creditLabel(credits),
          avgGpa,
          avgGpaText: Number.isFinite(avgGpa) ? avgGpa.toFixed(4) : '-.----',
          equivScoreText: formatEquivalent(avgGpa),
          tone: pointBand(avgGpa),
          courses: sorted,
        };
      });
    },
    visibleTerms() {
      const kw = String(this.gpa.searchQuery || '').trim().toLowerCase();
      if (!kw) {
        return this.termSections.map(group => ({
          ...group,
          displayCourses: group.courses,
        }));
      }
      return this.termSections
        .map(group => ({
          ...group,
          displayCourses: group.courses.filter(c => {
            const hay = `${c.name || ''} ${c.english_name || ''} ${c.course_code || ''} ${c.teacher || ''} ${c.type || ''} ${c.score || ''}`.toLowerCase();
            return hay.includes(kw);
          }),
        }))
        .filter(group => group.displayCourses.length > 0);
    },
    termsFolded() {
      const groups = this.termSections;
      if (!groups.length) return false;
      const collapsed = new Set(this.gpa.collapsedSemesters || []);
      return groups.every(g => collapsed.has(g.key));
    },
  };

  const methods = {
    transcriptCaption(source) {
      return TRANSCRIPT_NAMES[source] || '教务成绩';
    },
    showCredits(credit) {
      return creditLabel(credit);
    },
    displayPoints(score) {
      return formatPoints(score);
    },
    recordTone(course) {
      if (!course.included) return 'muted';
      return markBand(course.score);
    },
    progressWidth(course) {
      if (!course.included) return '0%';
      const gpa = pointsOf(course.score);
      if (gpa === null) return '0%';
      if (gpa <= 0) return '100%';
      return `${Math.max(8, Math.round(attainedRatio(course.score)))}%`;
    },
    fullCredit(course) {
      return !!course.included && hasFullPoints(course.score);
    },
    failedRecord(course) {
      if (!course.included) return false;
      const gpa = pointsOf(course.score);
      return gpa !== null && gpa <= 0;
    },
    policyRecord(course) {
      return isPolicyCourse(course);
    },
    termSelected(key) {
      return (this.gpa.selectedSemesters || []).includes(key);
    },
    includeAllTerms() {
      this.gpa.selectedSemesters = [];
    },
    chooseTerm(key) {
      const g = this.gpa;
      const allKeys = this.termOptions.map(s => s.key);
      if (!g.selectedSemesters.length) {
        g.selectedSemesters = allKeys.length > 1 ? [key] : [];
        return;
      }
      const idx = g.selectedSemesters.indexOf(key);
      if (idx !== -1) {
        g.selectedSemesters.splice(idx, 1);
      } else {
        g.selectedSemesters.push(key);
        if (allKeys.length > 0 && allKeys.every(k => g.selectedSemesters.includes(k))) {
          g.selectedSemesters = [];
        }
      }
    },
    termSelection(group) {
      if (!group || !group.courses.length) return 'none';
      const checked = group.courses.filter(c => c.included).length;
      if (checked === 0) return 'none';
      if (checked === group.courses.length) return 'all';
      return 'partial';
    },
    toggleTermCredits(group) {
      if (!group || !group.courses.length) return;
      const next = this.termSelection(group) !== 'all';
      for (const c of group.courses) c.included = next;
    },
    isFolded(key) {
      if (String(this.gpa.searchQuery || '').trim()) return false;
      return (this.gpa.collapsedSemesters || []).includes(key);
    },
    foldTerm(key) {
      const list = this.gpa.collapsedSemesters;
      const idx = list.indexOf(key);
      if (idx !== -1) list.splice(idx, 1);
      else list.push(key);
    },
    foldAllTerms() {
      if (this.termsFolded) {
        this.gpa.collapsedSemesters = [];
      } else {
        this.gpa.collapsedSemesters = this.termSections.map(g => g.key);
      }
    },
    revealTerm(key) {
      const list = this.gpa.collapsedSemesters;
      const idx = list.indexOf(key);
      if (idx !== -1) list.splice(idx, 1);
      if (typeof document === 'undefined') return;
      const scrollWhenReady = () => {
        const el = document.querySelector(`[data-gpa-semester="${key.replace(/"/g, '\\"')}"]`);
        el?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
      };
      if (typeof this.$nextTick === 'function') this.$nextTick(scrollWhenReady);
      else scrollWhenReady();
    },
    togglePolicyCredits() {
      const list = this.policyCourses;
      if (!list.length) return;
      const next = !this.includesPolicy;
      for (const c of list) c.included = next;
    },
    async copyTotals() {
      const s = this.gradeTotals;
      const lines = [
        `${this.averageTitle}：${s.avgGpaText}（折合 ${s.equivScoreText} 分，有效学分 ${s.totalCreditsText}，计入 ${s.countedCourses} 门）`,
      ];
      for (const row of this.timeline) {
        lines.push(`${row.label}：当期 ${row.termGpaText}（${row.creditsText} 学分）｜累计 ${row.cumGpaText}`);
      }
      const text = lines.join('\n');
      try {
        if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          await navigator.clipboard.writeText(text);
          this.notifyUser?.('已复制绩点汇总到剪贴板', 'ok');
          return true;
        }
      } catch { /* fall through */ }
      this.notifyUser?.('当前浏览器不支持自动复制，请手动选取复制', 'err');
      return false;
    },
    clearGradebook() {
      this.gpa = newBook();
    },
    async showTranscript({ requestCaptcha = true } = {}) {
      if (!this.classroom.authenticated && (!this.classroom.initialized || (requestCaptcha && !this.classroom.captchaImage))) {
        await this.restorePortal({ requestCaptcha });
      }
      if (this.tab === 'gpa' && this.classroom.authenticated) {
        await this.fetchTranscript();
      }
    },
    async fetchTranscript({ force = false } = {}) {
      const g = this.gpa;
      const c = this.classroom;
      if (!c.authenticated || g.busy) return;
      if (!force && g.loaded && g.account === c.account) return;
      if (force && this.gradesChanged && typeof confirm === 'function'
          && !confirm('重新抓取将覆盖当前的模拟修改，是否继续？')) {
        return;
      }
      const context = this.currentViewId();
      g.busy = 'loading';
      g.error = '';
      try {
        const data = await this.requestJson('/api/classrooms/grades');
        if (context !== this.currentViewId() || g !== this.gpa) return;
        const courses = (data.courses || []).map(copyRecord);
        g.account = data.account || c.account || '';
        g.source = data.source || 'allPassingScores';
        g.unpassedChecked = !!data.unpassed_checked;
        g.queriedAt = data.queried_at || '';
        g.courses = courses;
        g.originalCourses = courses.map(copyRecord);
        g.loaded = true;
        g.filterType = 'ALL';
        g.filterYear = 'ALL';
        g.selectedSemesters = [];
        g.collapsedSemesters = [];
        g.searchQuery = '';
        g.includeUnpassed = true;
        g.editingId = '';
        g.editingValue = '';
        g.adding = false;
        g.addError = '';
        // 默认新增课程的学年学期跟随最新学期
        const latest = collectTerms(courses).at(-1);
        if (latest && latest.semester[0] >= 1990) {
          g.draft.year = String(latest.semester[0]);
          g.draft.term = latest.semester[1] || 1;
        }
      } catch (e) {
        if (e.stale || context !== this.currentViewId() || g !== this.gpa) return;
        g.error = e.message;
        if (e.status === 409) {
          c.authenticated = false;
          c.captcha = c.captchaImage = '';
          g.loaded = false;
          g.account = '';
          try {
            this.syncPortal(await this.requestJson('/api/classrooms/captcha', { method: 'POST' }));
          } catch (refreshError) {
            if (!refreshError.stale) g.error += '；请刷新验证码后重新登录';
          }
        }
      } finally {
        if (context === this.currentViewId() && g === this.gpa) g.busy = '';
      }
    },
    beginMarkEdit(course) {
      if (this.gpa.busy) return;
      this.gpa.editingId = course.id;
      this.gpa.editingValue = String(course.score ?? '');
    },
    endMarkEdit() {
      this.gpa.editingId = '';
      this.gpa.editingValue = '';
    },
    applyMark(courseId, rawScore) {
      const g = this.gpa;
      const idx = g.courses.findIndex(c => c.id === courseId);
      if (idx === -1) return false;
      const trimmed = String(rawScore ?? '').trim();
      if (!acceptsMark(trimmed)) {
        this.notifyUser?.('请输入 0–100 的成绩，或 优秀/良好/中等/及格/不及格/合格/不合格/A–F/P/NP/W/I/EX/DEL', 'err');
        return false;
      }
      const normalized = canonicalMark(trimmed);
      if (normalized === 'DEL') {
        g.courses.splice(idx, 1);
        return true;
      }
      // 保留中文等级文本（如 优秀/合格/缓考），英文字母统一大写，数字规范化
      const isChineseAlias = Object.prototype.hasOwnProperty.call(MARK_LABELS, trimmed);
      const numeric = Number(normalized);
      let display;
      if (isChineseAlias) display = trimmed;
      else if (!Number.isNaN(numeric)) display = Number.isInteger(numeric) ? String(numeric) : String(Number(numeric.toFixed(2)));
      else display = normalized;
      g.courses[idx].score = display;
      return true;
    },
    finishMarkEdit(course) {
      if (this.gpa.editingId !== course.id) return;
      const raw = this.gpa.editingValue;
      this.gpa.editingId = '';
      this.gpa.editingValue = '';
      if (raw.trim() === String(course.score ?? '').trim()) return;
      this.applyMark(course.id, raw);
    },
    undoMark(course) {
      course.score = course.original_score;
      course.included = true;
      if (this.gpa.editingId === course.id) this.endMarkEdit();
    },
    removeRecord(courseId) {
      const idx = this.gpa.courses.findIndex(c => c.id === courseId);
      if (idx !== -1) this.gpa.courses.splice(idx, 1);
      if (this.gpa.editingId === courseId) this.endMarkEdit();
    },
    restoreTranscript() {
      const g = this.gpa;
      g.courses = g.originalCourses.map(copyRecord);
      g.filterType = 'ALL';
      g.filterYear = 'ALL';
      g.selectedSemesters = [];
      g.collapsedSemesters = [];
      g.searchQuery = '';
      g.includeUnpassed = true;
      g.editingId = '';
      g.editingValue = '';
      g.addError = '';
    },
    toggleCourseForm() {
      this.gpa.adding = !this.gpa.adding;
      this.gpa.addError = '';
    },
    addForecast() {
      const g = this.gpa;
      const d = g.draft;
      g.addError = '';
      const yearStr = String(d.year || '').trim();
      const yearMatch = yearStr.match(/^(\d{4})(?:-\d{4})?$/);
      const shortYearMatch = yearStr.match(/^(\d{2})$/);
      let startYear = 0;
      if (yearMatch) startYear = Number(yearMatch[1]);
      else if (shortYearMatch) startYear = 2000 + Number(shortYearMatch[1]);
      if (!Number.isInteger(startYear) || startYear < 1990 || startYear > 2100) {
        g.addError = '学年请填写四位起始年份（如 2025）';
        return false;
      }
      const term = Number(d.term);
      if (!Number.isInteger(term) || term < 1 || term > 3) {
        g.addError = '学期请选择 1（秋）、2（春）或 3（暑）';
        return false;
      }
      const name = String(d.name || '').trim();
      if (!name) {
        g.addError = '请填写课程名称';
        return false;
      }
      const credit = Number(String(d.credit || '').trim());
      if (!Number.isFinite(credit) || credit <= 0 || credit > 50) {
        g.addError = '学分需为大于 0 的数字（支持小数，如 2.5）';
        return false;
      }
      const scoreRaw = String(d.score || '').trim();
      if (!acceptsMark(scoreRaw) || canonicalMark(scoreRaw) === 'DEL') {
        g.addError = '请输入有效成绩（如 90、85.5、优秀、良好、合格、W 等）';
        return false;
      }
      const isChineseAlias = Object.prototype.hasOwnProperty.call(MARK_LABELS, scoreRaw);
      const norm = canonicalMark(scoreRaw);
      const num = Number(norm);
      const displayScore = isChineseAlias ? scoreRaw
        : (!Number.isNaN(num) ? (Number.isInteger(num) ? String(num) : String(Number(num.toFixed(2)))) : norm);
      const label = termCaption(startYear, term);
      const id = `custom-${g.nextCustomId++}`;
      const newCourse = {
        id,
        course_code: '',
        seq: '',
        name,
        english_name: '',
        type: String(d.type || '必修').trim() || '必修',
        credit: Number(credit.toFixed(2)),
        score: displayScore,
        original_score: displayScore,
        semester: [startYear, term],
        semester_code: `${startYear}-${startYear + 1}-${term}`,
        semester_label: label,
        teacher: '',
        exam_type: '',
        unpassed: pointsOf(displayScore) === 0,
        included: true,
        is_user_created: true,
        source: 'manual',
      };
      g.courses.unshift(newCourse);
      if (g.selectedSemesters.length) {
        const key = termId(newCourse);
        if (!g.selectedSemesters.includes(key)) g.selectedSemesters.push(key);
      }
      d.name = '';
      g.adding = false;
      return true;
    },
  };

  return {
    LETTER_POINTS,
    MARK_VALUES,
    MARK_LABELS,
    canonicalMark,
    acceptsMark,
    percentPoints,
    pointsOf,
    hasPoints,
    numericEquivalent,
    weightedAverage,
    percentOf,
    formatPoints,
    formatEquivalent,
    markRank,
    attainedRatio,
    hasFullPoints,
    collectTerms,
    termCaption,
    abbreviatedTerm,
    isPolicyCourse,
    newBook,
    computed,
    methods,
  };
})();
