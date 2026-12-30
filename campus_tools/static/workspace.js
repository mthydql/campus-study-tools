/* Campus Study Tools — minimal frontend for empty classrooms, GPA simulator, and evaluations. */
(() => {
  const { createApp } = Vue;

  const blankPortal = () => ({
    initialized: false,
    authenticated: false,
    account: '',
    password: '',
    captcha: '',
    captchaImage: '',
    metadata: null,
    filters: { term: '', campus: '', building: '', week: 1, weekday: 1, start: 1, end: 2, page: 1 },
    result: null,
    busy: '',
    error: '',
  });

  createApp({
    data() {
      return {
        me: { authed: false, password_required: false, user_id: '' },
        viewerId: '',
        tab: 'classrooms',
        accessPassword: '',
        authError: '',
        busy: { login: false },
        toast: null,
        toastTimer: null,
        viewId: 0,
        classroom: blankPortal(),
        gpa: Gradebook.newBook(),
        evaluation: FeedbackPanel.newPanel(),
      };
    },
    computed: {
      ...Gradebook.computed,
      ...FeedbackPanel.computed,
    },
    methods: {
      currentViewId() { return this.viewId; },
      notifyUser(msg, kind = '') {
        this.toast = { msg, kind };
        clearTimeout(this.toastTimer);
        this.toastTimer = setTimeout(() => { this.toast = null; }, 3200);
      },
      async requestJson(path, opts = {}) {
        const headers = { ...(opts.headers || {}) };
        if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
        const resp = await fetch(path, { credentials: 'include', ...opts, headers });
        let body = {};
        try { body = await resp.json(); } catch { /* empty */ }
        if (resp.status === 401 && this.me.authed) {
          this.me.authed = false;
          this.authError = '会话已过期，请重新验证';
        }
        if (!resp.ok) {
          const err = new Error(body.detail || `请求失败 (${resp.status})`);
          err.status = resp.status;
          err.data = body;
          throw err;
        }
        return body;
      },
      async loadWorkspace() {
        try {
          this.me = await this.requestJson('/api/me');
          this.viewerId = this.me.user_id || '';
          if (this.me.authed) await this.restorePortal({ requestCaptcha: true });
        } catch (e) {
          this.authError = e.message;
        }
      },
      async unlockTools() {
        if (this.busy.login) return;
        this.busy.login = true;
        this.authError = '';
        try {
          await this.requestJson('/api/login', { method: 'POST', body: JSON.stringify({ password: this.accessPassword }) });
          await this.loadWorkspace();
        } catch (e) {
          this.authError = e.message;
        } finally {
          this.accessPassword = '';
          this.busy.login = false;
        }
      },
      async lockTools() {
        this.viewId += 1;
        try {
          await this.requestJson('/api/logout', { method: 'POST' });
        } catch {
          this.notifyUser('未能确认退出，请重试。', 'err');
          return;
        }
        this.classroom = blankPortal();
        this.clearGradebook();
        this.forgetReviews();
        this.tab = 'classrooms';
        this.me.authed = false;
        if (!this.me.password_required) {
          await this.loadWorkspace();
        }
      },
      async openPanel(next) {
        if (this.tab === 'evaluations' && next !== 'evaluations') this.pauseReviewUpdates();
        this.tab = next;
        if (next === 'classrooms' && !this.classroom.initialized) {
          await this.restorePortal({ requestCaptcha: true });
        } else if (next === 'gpa') {
          await this.showTranscript({ requestCaptcha: true });
        } else if (next === 'evaluations') {
          await this.reviewAction('session');
        }
      },
      syncPortal(data) {
        const c = this.classroom;
        c.initialized = true;
        c.authenticated = !!data.authenticated;
        if (data.account) c.account = data.account;
        if (data.captcha) c.captchaImage = data.captcha;
        if (data.metadata) {
          c.metadata = data.metadata;
          const m = data.metadata;
          if (!c.filters.term && m.current_term) c.filters.term = m.current_term;
          if (!c.filters.campus && m.campuses?.length) c.filters.campus = m.campuses[0].value;
          if (m.current_week) c.filters.week = m.current_week;
          if (m.weekday) c.filters.weekday = m.weekday;
        }
      },
      async restorePortal({ requestCaptcha = false } = {}) {
        const c = this.classroom;
        c.error = '';
        try {
          const data = await this.requestJson('/api/classrooms/session');
          this.syncPortal(data);
          if (!c.authenticated && requestCaptcha) await this.renewChallenge();
        } catch (e) {
          c.error = e.message;
        }
      },
      async renewChallenge() {
        const c = this.classroom;
        c.busy = 'captcha';
        c.error = '';
        try {
          this.syncPortal(await this.requestJson('/api/classrooms/captcha', { method: 'POST' }));
        } catch (e) {
          c.error = e.message;
        } finally {
          c.busy = '';
        }
      },
      async connectPortal() {
        const c = this.classroom;
        c.busy = 'login';
        c.error = '';
        try {
          const data = await this.requestJson('/api/classrooms/login', {
            method: 'POST',
            body: JSON.stringify({ account: c.account, password: c.password, captcha: c.captcha }),
          });
          c.captcha = '';
          this.syncPortal(data);
          this.notifyUser('教务登录成功', 'ok');
        } catch (e) {
          c.error = e.message;
          if (e.status === 400) await this.renewChallenge().catch(() => {});
        } finally {
          c.password = '';
          c.busy = '';
        }
      },
      async leavePortal() {
        const c = this.classroom;
        c.busy = 'logout';
        try {
          await this.requestJson('/api/classrooms/session', { method: 'DELETE' });
          this.classroom = blankPortal();
          this.clearGradebook();
          await this.renewChallenge().catch(() => {});
        } finally {
          c.busy = '';
        }
      },
      async searchRooms(page = 1) {
        const c = this.classroom;
        c.busy = 'query';
        c.error = '';
        try {
          c.result = await this.requestJson('/api/classrooms/query', {
            method: 'POST',
            body: JSON.stringify({ ...c.filters, page }),
          });
        } catch (e) {
          c.error = e.message;
        } finally {
          c.busy = '';
        }
      },
      ...Gradebook.methods,
      ...FeedbackPanel.methods,
    },
    mounted() {
      this.loadWorkspace();
    },
  }).mount('#app');
})();
