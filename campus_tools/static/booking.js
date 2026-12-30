/* 约座小帮手 — 前端逻辑（接入内置自动识别与早间定时执行，无密码落盘）。 */
(() => {
  const { createApp } = Vue;

  const SLOT_PRESETS = [
    '08:00', '09:00', '10:00', '11:00', '12:00', '13:00', '14:00',
    '15:00', '16:00', '17:00', '18:00', '19:00', '20:00', '21:00', '22:00',
  ];

  const TASK_LABELS = {
    scheduled: '等待触发',
    running: '执行中',
    succeeded: '预约成功',
    failed: '未成功',
    uncertain: '结果待核对',
    cancelled: '已取消',
  };

  const ORDER_LABELS = {
    RESVE: '已预约',
    RESERVE: '已预约',
    CHECK_IN: '履约中',
    COMPLETE: '已履约',
    CANCEL: '已取消',
    INCOMPLETE: '早退',
    MISS: '失约',
    AWAY: '暂离',
    ORDER: '处理中',
  };

  function defaultBookingDate() {
    const bjNow = new Date(Date.now() + 8 * 3600 * 1000);
    bjNow.setUTCDate(bjNow.getUTCDate() + 1);
    return bjNow.toISOString().slice(0, 10);
  }

  function normalizeOption(item) {
    if (Array.isArray(item)) {
      return { id: String(item[0]), name: String(item[1] ?? item[0]) };
    }
    if (item && typeof item === 'object') {
      const id = item.id ?? item.buildingId ?? item.roomId ?? item.value;
      const name = item.name ?? item.label ?? item.roomName ?? id;
      return { id: String(id ?? ''), name: String(name ?? '') };
    }
    return null;
  }

  function extractSeats(layoutData) {
    const rawLayout = layoutData && typeof layoutData.layout === 'object' ? layoutData.layout : {};
    const seats = [];
    for (const [posKey, cell] of Object.entries(rawLayout)) {
      if (!cell || typeof cell !== 'object') continue;
      if (cell.type !== 'seat' || cell.id === undefined || cell.id === null) continue;
      const numericPos = Number(posKey);
      const row = Number.isFinite(numericPos) ? Math.floor(numericPos / 1000) : 0;
      const col = Number.isFinite(numericPos) ? numericPos % 1000 : 0;
      const status = String(cell.status || '').toUpperCase();
      seats.push({
        id: Number(cell.id),
        name: String(cell.name || cell.id),
        free: status === 'FREE',
        status,
        row,
        col,
      });
    }
    seats.sort((a, b) => (a.row - b.row) || (a.col - b.col) || a.name.localeCompare(b.name, 'zh-CN'));
    return seats;
  }

  const blankClickCap = () => ({
    mode: '',
    token: '',
    count: 1,
    wordImage: '',
    bgImage: '',
    points: [],
    overlay: [],
    error: '',
  });

  createApp({
    data() {
      return {
        me: { authed: false, password_required: false, user_id: '' },
        accessPassword: '',
        authError: '',
        tab: 'auto',
        toast: null,
        toastTimer: null,
        pollTimer: null,
        slotPresets: SLOT_PRESETS,
        catalog: [],
        caps: {
          configured: false,
          can_submit: false,
          auto_solver_available: false,
          default_start_time: '',
          timezone: 'UTC+8',
        },
        session: {
          authenticated: false,
          account: '',
        },
        form: {
          account: '',
          password: '',
          date: defaultBookingDate(),
          campus: '',
          room_name: '',
          seat_no: '',
          seat_id: '',
          start_value: '08:00',
          end_value: '22:00',
          display_width: '',
          display_height: '',
        },
        formError: '',
        lastResult: null,
        tasks: [],
        login: {
          account: '',
          password: '',
          manual: false,
          captchaId: '',
          captchaImage: '',
          answer: '',
        },
        loginError: '',
        browse: {
          date: defaultBookingDate(),
          buildings: [],
          buildingId: '',
          rooms: [],
          roomId: '',
          roomName: '',
          pendingCampus: '',
          pendingRoom: '',
          seats: [],
          seatId: '',
          seatName: '',
          starts: [],
          startId: '',
          ends: [],
          endId: '',
        },
        browseError: '',
        clickCap: blankClickCap(),
        orders: [],
        ordersError: '',
        busy: {
          auth: false,
          schedule: false,
          run: false,
          tasks: false,
          login: false,
          captcha: false,
          browse: false,
          click: false,
          reserve: false,
          orders: false,
        },
      };
    },
    computed: {
      formRooms() {
        const hit = this.catalog.find(c => c.name === this.form.campus);
        return hit ? hit.rooms : [];
      },
    },
    methods: {
      notify(msg, kind = '') {
        this.toast = { msg, kind };
        clearTimeout(this.toastTimer);
        this.toastTimer = setTimeout(() => { this.toast = null; }, 3400);
      },
      async requestJson(path, opts = {}) {
        const headers = { ...(opts.headers || {}) };
        if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
        const resp = await fetch(path, { credentials: 'include', ...opts, headers });
        let body = {};
        try { body = await resp.json(); } catch { /* empty */ }
        if (resp.status === 401 && this.me.authed && !path.startsWith('/api/booking/')) {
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
      displaySizePayload() {
        const w = this.form.display_width === '' ? null : Number(this.form.display_width);
        const h = this.form.display_height === '' ? null : Number(this.form.display_height);
        return { display_width: w || null, display_height: h || null };
      },
      taskLabel(status) { return TASK_LABELS[status] || status; },
      taskTarget(task) {
        if (task.room_name && task.seat_no) return `${task.room_name} · ${task.seat_no}`;
        if (task.room_name) return task.room_name;
        return task.seat_id ? `ID ${task.seat_id}` : '—';
      },
      onFormCampusChange() {
        if (!this.formRooms.includes(this.form.room_name)) this.form.room_name = '';
        this.form.seat_id = '';
      },
      onFormRoomChange() {
        this.form.seat_id = '';
      },
      targetPayload() {
        const seatId = Number(this.form.seat_id);
        return {
          seat_id: Number.isInteger(seatId) && seatId > 0 ? seatId : null,
          campus: this.form.campus || '',
          room_name: this.form.room_name || '',
          seat_no: this.form.seat_no || '',
        };
      },
      hasValidTarget() {
        const seatId = Number(this.form.seat_id);
        return (Number.isInteger(seatId) && seatId > 0) || (!!this.form.room_name && !!this.form.seat_no);
      },
      taskTone(status) {
        if (status === 'succeeded') return 'ok';
        if (status === 'failed') return 'err';
        if (status === 'uncertain') return 'warn';
        if (status === 'running' || status === 'scheduled') return 'info';
        return '';
      },
      orderLabel(stat) { return ORDER_LABELS[String(stat || '').toUpperCase()] || stat || '未知'; },
      orderTone(stat) {
        const s = String(stat || '').toUpperCase();
        if (s === 'RESVE' || s === 'RESERVE' || s === 'CHECK_IN' || s === 'COMPLETE') return 'ok';
        if (s === 'MISS' || s === 'INCOMPLETE') return 'err';
        if (s === 'ORDER' || s === 'AWAY') return 'warn';
        return '';
      },
      canCancelOrder(stat) {
        const s = String(stat || '').toUpperCase();
        return s === 'RESVE' || s === 'RESERVE';
      },
      formatTime(iso) {
        return String(iso || '').replace('T', ' ').replace('+08:00', '').slice(0, 16);
      },
      async bootstrap() {
        try {
          this.me = await this.requestJson('/api/me');
          if (this.me.authed) {
            await Promise.all([this.loadCapabilities(), this.loadCatalog(), this.loadStatus(), this.loadTasks()]);
            if (this.session.authenticated) await this.loadFilters();
          }
        } catch (e) {
          this.authError = e.message;
        }
      },
      async unlock() {
        if (this.busy.auth) return;
        this.busy.auth = true;
        this.authError = '';
        try {
          await this.requestJson('/api/login', {
            method: 'POST',
            body: JSON.stringify({ password: this.accessPassword }),
          });
          await this.bootstrap();
        } catch (e) {
          this.authError = e.message;
        } finally {
          this.accessPassword = '';
          this.busy.auth = false;
        }
      },
      async switchTab(next) {
        this.tab = next;
        if (next === 'auto') {
          await this.loadTasks();
        } else if (next === 'browse' && this.session.authenticated && !this.browse.buildings.length) {
          await this.loadFilters();
        } else if (next === 'orders' && this.session.authenticated) {
          await this.loadOrders();
        }
      },
      async loadCatalog() {
        try {
          const data = await this.requestJson('/api/booking/catalog');
          this.catalog = Array.isArray(data.campuses) ? data.campuses : [];
          if (!this.form.campus && this.catalog.length) {
            this.form.campus = this.catalog[0].name;
          }
        } catch { /* ignore */ }
      },
      async pickCatalogRoom(campusName, roomName) {
        this.form.campus = campusName;
        this.form.room_name = roomName;
        this.form.seat_id = '';
        this.browse.pendingCampus = campusName;
        this.browse.pendingRoom = roomName;
        if (!this.session.authenticated) {
          this.notify(`已选择「${roomName}」，登录后将自动加载座位图`, 'ok');
          return;
        }
        await this.openPendingRoom();
      },
      async openPendingRoom() {
        const campus = this.browse.pendingCampus;
        const roomName = this.browse.pendingRoom;
        if (!campus || !roomName || !this.browse.buildings.length) return;
        const building = this.browse.buildings.find(b => b.name === campus)
          || this.browse.buildings.find(b => b.name.includes(campus) || campus.includes(b.name));
        if (!building) return;
        this.browse.buildingId = building.id;
        await this.loadRooms();
        const match = this.browse.rooms.find(r => r.name === roomName)
          || this.browse.rooms.find(r => r.name.includes(roomName));
        if (match) {
          this.browse.pendingCampus = '';
          this.browse.pendingRoom = '';
          await this.selectRoom(match.id, match.name);
        }
      },
      async loadCapabilities() {
        try {
          const data = await this.requestJson('/api/booking/capabilities');
          this.caps = data;
        } catch { /* ignore */ }
      },
      async loadStatus() {
        try {
          const data = await this.requestJson('/api/booking/status');
          this.session.authenticated = !!data.authenticated;
          this.session.account = data.account || '';
          if (data.account && !this.form.account) this.form.account = data.account;
        } catch { /* ignore */ }
      },
      async loadTasks() {
        clearTimeout(this.pollTimer);
        this.busy.tasks = true;
        try {
          const data = await this.requestJson('/api/booking/tasks');
          this.tasks = Array.isArray(data.tasks) ? data.tasks : [];
          if (this.tasks.some(t => t.status === 'scheduled' || t.status === 'running')) {
            this.pollTimer = setTimeout(() => this.loadTasks(), 2000);
          }
        } catch { /* ignore */ } finally {
          this.busy.tasks = false;
        }
      },
      async scheduleBooking() {
        if (this.busy.schedule) return;
        this.formError = '';
        if (!this.form.account || !this.form.password) {
          this.formError = '定时预约需要填写学号与密码';
          return;
        }
        if (!this.hasValidTarget()) {
          this.formError = '请选择自习室并填写座位号，或在可选参数中填写座位 ID';
          return;
        }
        this.busy.schedule = true;
        try {
          const payload = {
            account: this.form.account,
            password: this.form.password,
            date: this.form.date,
            ...this.targetPayload(),
            start_value: this.form.start_value,
            end_value: this.form.end_value,
            ...this.displaySizePayload(),
          };
          const task = await this.requestJson('/api/booking/tasks', {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          this.form.password = '';
          this.notify(`已创建定时任务 ${task.task_id}，触发时间 ${this.formatTime(task.trigger_at)}`, 'ok');
          await this.loadTasks();
        } catch (e) {
          this.formError = e.message;
        } finally {
          this.busy.schedule = false;
        }
      },
      async runNow() {
        if (this.busy.run) return;
        this.formError = '';
        this.lastResult = null;
        if (!this.hasValidTarget()) {
          this.formError = '请选择自习室并填写座位号，或在可选参数中填写座位 ID';
          return;
        }
        if (!this.session.authenticated && (!this.form.account || !this.form.password)) {
          this.formError = '请先填写学号与密码，或在选座浏览中登录';
          return;
        }
        this.busy.run = true;
        try {
          const res = await this.requestJson('/api/booking/pipeline/run', {
            method: 'POST',
            body: JSON.stringify({
              account: this.form.account,
              password: this.form.password,
              date: this.form.date,
              ...this.targetPayload(),
              start_value: this.form.start_value,
              end_value: this.form.end_value,
              ...this.displaySizePayload(),
            }),
          });
          this.lastResult = res;
          if (res.authenticated) {
            this.session.authenticated = true;
            this.session.account = res.account || this.form.account;
          }
          this.notify(res.message, res.ok ? 'ok' : (res.uncertain ? '' : 'err'));
        } catch (e) {
          this.formError = e.message;
        } finally {
          this.form.password = '';
          this.busy.run = false;
        }
      },
      async cancelTask(taskId) {
        try {
          await this.requestJson(`/api/booking/tasks/${taskId}`, { method: 'DELETE' });
          this.notify('任务已取消', 'ok');
          await this.loadTasks();
        } catch (e) {
          this.notify(e.message, 'err');
        }
      },
      async disconnectSession() {
        try {
          await this.requestJson('/api/booking/session', { method: 'DELETE' });
        } catch { /* ignore */ }
        this.session.authenticated = false;
        this.session.account = '';
        this.browse.buildings = [];
        this.browse.rooms = [];
        this.browse.seats = [];
        this.browse.seatId = '';
        this.browse.starts = [];
        this.browse.ends = [];
        this.clickCap = blankClickCap();
        this.orders = [];
        this.notify('已退出预约账号（未取消已有定时任务）');
      },
      async autoLogin() {
        if (this.busy.login) return;
        this.busy.login = true;
        this.loginError = '';
        try {
          const data = await this.requestJson('/api/booking/login/auto', {
            method: 'POST',
            body: JSON.stringify({ account: this.login.account, password: this.login.password }),
          });
          this.session.authenticated = true;
          this.session.account = data.account || this.login.account;
          if (!this.form.account) this.form.account = this.session.account;
          this.notify(`登录成功（识别码：${data.recognized_code}）`, 'ok');
          await this.loadFilters();
        } catch (e) {
          this.loginError = e.message;
        } finally {
          this.login.password = '';
          this.busy.login = false;
        }
      },
      async toggleManualLogin() {
        this.login.manual = !this.login.manual;
        if (this.login.manual && !this.login.captchaImage) await this.fetchLoginCaptcha();
      },
      async fetchLoginCaptcha() {
        this.busy.captcha = true;
        this.loginError = '';
        try {
          const data = await this.requestJson('/api/booking/login/captcha', { method: 'POST' });
          this.login.captchaId = data.captcha_id;
          this.login.captchaImage = data.image;
        } catch (e) {
          this.loginError = e.message;
        } finally {
          this.busy.captcha = false;
        }
      },
      async manualLogin() {
        if (this.busy.login) return;
        this.busy.login = true;
        this.loginError = '';
        try {
          const data = await this.requestJson('/api/booking/login', {
            method: 'POST',
            body: JSON.stringify({
              account: this.login.account,
              password: this.login.password,
              captcha_id: this.login.captchaId,
              answer: this.login.answer,
            }),
          });
          this.session.authenticated = true;
          this.session.account = data.account || this.login.account;
          this.login.answer = '';
          if (!this.form.account) this.form.account = this.session.account;
          this.notify('登录成功', 'ok');
          await this.loadFilters();
        } catch (e) {
          this.loginError = e.message;
        } finally {
          this.login.password = '';
          this.busy.login = false;
        }
      },
      async loadFilters() {
        this.busy.browse = true;
        this.browseError = '';
        try {
          const resp = await this.requestJson('/api/booking/filters');
          const data = resp.data || {};
          this.browse.buildings = (data.buildings || []).map(normalizeOption).filter(x => x && x.id);
          if (this.browse.pendingRoom) {
            await this.openPendingRoom();
          } else if (!this.browse.buildingId && this.browse.buildings.length) {
            this.browse.buildingId = this.browse.buildings[0].id;
            await this.loadRooms();
          }
        } catch (e) {
          this.browseError = e.message;
        } finally {
          this.busy.browse = false;
        }
      },
      async onBrowseDateChange() {
        this.browse.seats = [];
        this.browse.seatId = '';
        this.browse.starts = [];
        this.browse.ends = [];
        if (this.browse.buildingId) await this.loadRooms();
      },
      async loadRooms() {
        if (!this.browse.buildingId || !this.browse.date) return;
        this.busy.browse = true;
        this.browseError = '';
        this.browse.roomId = '';
        this.browse.seats = [];
        this.browse.seatId = '';
        try {
          const data = await this.requestJson(
            `/api/booking/buildings/${encodeURIComponent(this.browse.buildingId)}/rooms?date=${encodeURIComponent(this.browse.date)}`,
          );
          this.browse.rooms = (data.rooms || []).map(r => ({
            id: String(r.roomId ?? r.id ?? ''),
            name: String(r.room ?? r.name ?? r.roomName ?? ''),
            free: r.free,
          })).filter(r => r.id);
        } catch (e) {
          this.browseError = e.message;
        } finally {
          this.busy.browse = false;
        }
      },
      async selectRoom(roomId, roomName = '') {
        this.browse.roomId = roomId;
        const found = this.browse.rooms.find(r => String(r.id) === String(roomId));
        this.browse.roomName = roomName || (found ? found.name : '');
        this.browse.seatId = '';
        this.browse.starts = [];
        this.browse.ends = [];
        this.clickCap = blankClickCap();
        this.busy.browse = true;
        this.browseError = '';
        try {
          const resp = await this.requestJson(
            `/api/booking/rooms/${encodeURIComponent(roomId)}/layout?date=${encodeURIComponent(this.browse.date)}`,
          );
          this.browse.seats = extractSeats(resp.data);
        } catch (e) {
          this.browseError = e.message;
        } finally {
          this.busy.browse = false;
        }
      },
      async selectSeat(seat) {
        this.browse.seatId = seat.id;
        this.browse.seatName = seat.name;
        this.browse.starts = [];
        this.browse.startId = '';
        this.browse.ends = [];
        this.browse.endId = '';
        this.clickCap = blankClickCap();
        try {
          const data = await this.requestJson(
            `/api/booking/seats/${seat.id}/times?date=${encodeURIComponent(this.browse.date)}`,
          );
          this.browse.starts = data.starts || [];
          if (this.browse.starts.length) {
            this.browse.startId = this.browse.starts[0].id;
            await this.loadEndTimes();
          }
        } catch (e) {
          this.browseError = e.message;
        }
      },
      async loadEndTimes() {
        if (!this.browse.seatId || !this.browse.startId) return;
        this.browse.ends = [];
        this.browse.endId = '';
        try {
          const data = await this.requestJson(
            `/api/booking/seats/${this.browse.seatId}/times?date=${encodeURIComponent(this.browse.date)}&start_id=${encodeURIComponent(this.browse.startId)}`,
          );
          this.browse.ends = data.ends || [];
          if (this.browse.ends.length) {
            this.browse.endId = this.browse.ends[this.browse.ends.length - 1].id;
          }
        } catch (e) {
          this.browseError = e.message;
        }
      },
      selectedSlotValue(list, id) {
        const hit = (list || []).find(item => String(item.id) === String(id));
        return hit ? String(hit.value) : '';
      },
      applyToAuto() {
        this.form.date = this.browse.date;
        this.form.seat_id = this.browse.seatId;
        this.form.seat_no = this.browse.seatName || '';
        const b = this.browse.buildings.find(item => String(item.id) === String(this.browse.buildingId));
        if (b && b.name) this.form.campus = b.name;
        if (this.browse.roomName) this.form.room_name = this.browse.roomName;
        const startVal = this.selectedSlotValue(this.browse.starts, this.browse.startId);
        const endVal = this.selectedSlotValue(this.browse.ends, this.browse.endId);
        if (startVal) this.form.start_value = startVal;
        if (endVal) this.form.end_value = endVal;
        if (this.session.account && !this.form.account) this.form.account = this.session.account;
        this.tab = 'auto';
        this.notify('已填入自动约座表单', 'ok');
      },
      async autoVerifyAndReserve() {
        if (this.busy.reserve) return;
        this.busy.reserve = true;
        this.clickCap = blankClickCap();
        try {
          const cap = await this.requestJson('/api/booking/captcha/auto', {
            method: 'POST',
            body: JSON.stringify(this.displaySizePayload()),
          });
          const nat = cap.natural_size || [320, 160];
          const overlay = (cap.points || []).map(p => ({
            left: `${(p.x / nat[0]) * 100}%`,
            top: `${(p.y / nat[1]) * 100}%`,
          }));
          this.clickCap = {
            mode: 'auto',
            token: cap.token,
            count: cap.count,
            wordImage: cap.word_image,
            bgImage: cap.bg_image,
            points: cap.points || [],
            overlay,
            error: cap.verified ? '' : (cap.reason || '点选未通过'),
          };
          if (!cap.verified) {
            this.notify(this.clickCap.error, 'err');
            return;
          }
          const resp = await this.requestJson('/api/booking/reserve', {
            method: 'POST',
            body: JSON.stringify({
              seat_id: Number(this.browse.seatId),
              date: this.browse.date,
              start_id: this.browse.startId,
              end_id: this.browse.endId,
              captcha_token: cap.token,
            }),
          });
          const msg = (resp.data && resp.data.message) || (resp.ok ? '预约成功' : '预约未成功');
          this.notify(msg, resp.ok ? 'ok' : 'err');
          if (resp.ok) await this.loadOrders();
        } catch (e) {
          this.clickCap.error = e.message;
          this.notify(e.message, 'err');
        } finally {
          this.busy.reserve = false;
        }
      },
      async startManualClick() {
        this.busy.click = true;
        this.clickCap = blankClickCap();
        try {
          const cap = await this.requestJson('/api/booking/captcha', { method: 'POST' });
          this.clickCap = {
            mode: 'manual',
            token: cap.token,
            count: Number(cap.count || 1),
            wordImage: cap.word_image,
            bgImage: cap.bg_image,
            points: [],
            overlay: [],
            error: '',
          };
        } catch (e) {
          this.browseError = e.message;
        } finally {
          this.busy.click = false;
        }
      },
      recordClickPoint(event) {
        if (this.clickCap.mode !== 'manual') return;
        if (this.clickCap.points.length >= this.clickCap.count) return;
        const img = event.currentTarget;
        const rect = img.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const rx = event.clientX - rect.left;
        const ry = event.clientY - rect.top;
        const size = this.displaySizePayload();
        const scaleW = size.display_width || img.naturalWidth || rect.width;
        const scaleH = size.display_height || img.naturalHeight || rect.height;
        const x = Math.round((rx / rect.width) * scaleW * 10) / 10;
        const y = Math.round((ry / rect.height) * scaleH * 10) / 10;
        this.clickCap.points.push({ x, y });
        this.clickCap.overlay.push({
          left: `${(rx / rect.width) * 100}%`,
          top: `${(ry / rect.height) * 100}%`,
        });
      },
      resetClickPoints() {
        this.clickCap.points = [];
        this.clickCap.overlay = [];
        this.clickCap.error = '';
      },
      async submitManualClick() {
        if (this.busy.reserve || this.clickCap.points.length !== this.clickCap.count) return;
        this.busy.reserve = true;
        this.clickCap.error = '';
        try {
          const chk = await this.requestJson('/api/booking/captcha/check', {
            method: 'POST',
            body: JSON.stringify({
              captcha_token: this.clickCap.token,
              points: this.clickCap.points,
            }),
          });
          if (!chk.verified) {
            this.clickCap.error = '点选校验未通过，请重新获取验证码';
            return;
          }
          const resp = await this.requestJson('/api/booking/reserve', {
            method: 'POST',
            body: JSON.stringify({
              seat_id: Number(this.browse.seatId),
              date: this.browse.date,
              start_id: this.browse.startId,
              end_id: this.browse.endId,
              captcha_token: this.clickCap.token,
            }),
          });
          const msg = (resp.data && resp.data.message) || (resp.ok ? '预约成功' : '预约未成功');
          this.notify(msg, resp.ok ? 'ok' : 'err');
          this.clickCap = blankClickCap();
          if (resp.ok) await this.loadOrders();
        } catch (e) {
          this.clickCap.error = e.message;
        } finally {
          this.busy.reserve = false;
        }
      },
      async loadOrders() {
        this.busy.orders = true;
        this.ordersError = '';
        try {
          const data = await this.requestJson('/api/booking/reservations?page=1&page_size=20');
          this.orders = Array.isArray(data.reservations) ? data.reservations : [];
        } catch (e) {
          this.ordersError = e.message;
        } finally {
          this.busy.orders = false;
        }
      },
      async cancelOrder(reservationId) {
        if (!confirm(`确认取消预约 #${reservationId}？`)) return;
        try {
          const resp = await this.requestJson(`/api/booking/reservations/${reservationId}`, { method: 'DELETE' });
          this.notify((resp.data && resp.data.message) || '已提交取消请求', resp.ok ? 'ok' : 'err');
          await this.loadOrders();
        } catch (e) {
          this.notify(e.message, 'err');
        }
      },
    },
    mounted() {
      this.bootstrap();
    },
  }).mount('#app');
})();
