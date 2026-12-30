/* 本人期末教评。只在内存中编辑；切页或刷新不重放登录、读取或提交。 */
const FeedbackPanel = (() => {
  const phases = {
    login: '正在验证', idle: '验证成功', reading: '正在读取问卷', ready: '答案预览',
    running: '正在提交', stopping: '正在停止', stopped: '已停止', finished: '处理结束', error: '读取或处理未完成',
  };
  const states = {
    ready: '可预览', blocked: '需核对', pending: '未提交', sending: '提交中', checking: '核对中', success: '成功', failed: '失败',
    skipped: '已排除', unknown: '待核对', stopped: '已停止',
  };
  const newPanel = () => ({
    account: '', password: '', auto: false, data: {}, busy: '', error: '', timer: null, expiry: null, dirty: false,
  });
  // 兼容升级期间仍返回旧版预览的服务。
  function fallbackInputs(item, data) {
    const titles = item.questions || data.questions || [];
    const ratings = data.ratings || ['非常赞同', '赞同', '比较赞同', '不太赞同', '很不赞同'];
    const hours = data.hours || ['0-2', '3-5', '6-9', '10-14', '大于15'];
    const fields = Array.from({ length: item.kind === 'lab' ? 15 : 14 }, (_, i) =>
      ({ type: 'rating', title: titles[i], options: ratings }));
    if (item.kind !== 'lab') fields.push({ type: 'hours', title: titles[fields.length], options: hours });
    fields.push({ type: 'feedback', title: titles[fields.length] || '反馈' });
    return fields;
  }
  const computed = {
    isOwnWorkspace() { return !this.viewerId || this.viewerId === this.me.user_id; },
    reviewState() { return this.evaluation.data; },
    reviewInProgress() { return ['login', 'reading', 'running', 'stopping'].includes(this.reviewState.phase); },
    reviewHeadline() { return phases[this.reviewState.phase] || '期末教评'; },
    editableReviews() {
      return this.reviewState.phase === 'ready' ? this.reviewState.items.filter(item => item.state === 'ready') : [];
    },
    chosenReviews() { return this.editableReviews.filter(item => item.included); },
    canConfirmReviews() {
      return this.reviewState.can_submit && !this.evaluation.busy && !this.evaluation.error && this.chosenReviews.length > 0 &&
        this.chosenReviews.every(item => this.unansweredCount(item) === 0);
    },
  };
  const methods = {
    surveyTypeLabel(item) {
      return ({ theory: '理论课', lab: '实验课', sports: '体育课', custom: '新问卷' })[item.kind] || '理论课';
    },
    unansweredCount(item) {
      if (!item.fields?.length || item.fields.length !== item.answers?.length) return 1;
      return item.fields.filter((field, i) => {
        const value = item.answers[i];
        if (typeof value !== 'string') return true;
        if (field.type === 'feedback') return !value.trim() || value.length > 3000 || /[\0\uD800-\uDFFF]/u.test(value);
        return !['rating', 'hours'].includes(field.type) || !field.options.includes(value);
      }).length;
    },
    hoursLabel(item) {
      const i = item.fields.findIndex(field => field.type === 'hours');
      return i >= 0 && item.answers[i] ? ' · 每周 ' + item.answers[i] + ' 小时' : '';
    },
    reviewStatusLabel(item) { return states[item.state] || '待核对'; },
    forgetReviews() {
      const e = this.evaluation;
      clearTimeout(e.timer);
      clearTimeout(e.expiry);
      e.password = e.account = '';
      e.data = {};
      this.evaluation = newPanel();
    },
    pauseReviewUpdates() {
      clearTimeout(this.evaluation.timer);
      this.evaluation.password = this.evaluation.account = '';
    },
    syncReviews(data) {
      const e = this.evaluation;
      // A GET on returning to this tab must not discard local edits to the same preview.
      if (data.phase === 'ready' && data.preview_id && data.preview_id === e.data.preview_id) {
        data.items = e.data.items;
      } else {
        e.dirty = false;
        if (data.phase === 'ready') {
          for (const item of data.items) {
            item.included = item.state === 'ready' && item.kind !== 'custom';
            if (item.state === 'ready' && !item.fields) item.fields = fallbackInputs(item, data);
          }
        }
      }
      e.data = data;
      if (data.authenticated) e.account = '';
      clearTimeout(e.expiry);
      if (data.authenticated) {
        e.expiry = setTimeout(() => {
          if (e !== this.evaluation) return;
          const active = this.reviewInProgress || e.busy === 'start';
          this.forgetReviews();
          this.evaluation.error = active ? '状态长时间未更新，请先刷新状态或在官网核对。' : '评教会话已超时，请重新验证账号。';
          if (!active) this.evaluation.data = { available: true, can_submit: data.can_submit };
        }, (data.expires_in || 600) * 1000);
      }
    },
    async reviewAction(action, body) {
      const e = this.evaluation;
      if (!this.isOwnWorkspace || e.busy) return;
      clearTimeout(e.timer);
      e.busy = action;
      e.error = '';
      const path = action === 'disconnect' ? 'session' : action;
      const method = action === 'disconnect' ? 'DELETE' : ['session', 'status'].includes(action) ? 'GET' : 'POST';
      try {
        const data = await this.requestJson('/api/evaluations/' + path, { method, body: body && JSON.stringify(body) });
        if (this.evaluation !== e) return;
        if (action === 'disconnect') {
          this.forgetReviews();
          this.evaluation.data = data;
        } else {
          this.syncReviews(data);
        }
        return data;
      } catch (err) {
        if (this.evaluation !== e) return;
        if (err.status === 410) {
          this.forgetReviews();
          this.evaluation.data.available = true;
          this.evaluation.error = '评教会话已结束，请重新验证。如有在途提交，请先在官网核对。';
        } else if (action === 'start' && ![400, 403, 409].includes(err.status)) {
          // A lost response must never turn a second click into a retry.
          this.forgetReviews();
          this.evaluation.error = '未能确认操作结果，请先刷新状态或到官网核对，勿重复提交。';
        } else {
          e.error = err.status ? err.message : '网络连接中断，请刷新状态。';
        }
      } finally {
        e.busy = '';
        if (e === this.evaluation && this.tab === 'evaluations' && this.reviewInProgress && !e.error) {
          e.timer = setTimeout(() => this.reviewAction('status'), 1200);
        }
      }
    },
    async connectFeedback() {
      const e = this.evaluation;
      if (e.busy || !e.data.available || !this.isOwnWorkspace) return;
      const request = this.reviewAction('login', { account: e.account.trim(), password: e.password, auto: e.auto });
      e.password = '';
      const data = await request;
      // 自动模式由服务端直接开始扫描和提交，这里不能再触发第二次查询。
      if (e === this.evaluation && data?.authenticated && !data.auto && this.tab === 'evaluations') {
        await this.reviewAction('preview');
      }
    },
    reloadReviews() {
      if (this.evaluation.dirty && !confirm('重新查询会丢弃本页的修改，是否继续？')) return;
      return this.reviewAction('preview');
    },
    toggleReviewSelection() {
      const include = this.editableReviews.length !== this.chosenReviews.length;
      for (const item of this.editableReviews) item.included = include;
      this.evaluation.dirty = true;
    },
    confirmReviews() {
      if (!this.canConfirmReviews) return;
      const items = this.chosenReviews.map(({ id, answers }) => ({ id, answers }));
      if (!confirm(`确认已按真实情况核对每份答案（含学习时长），向学校提交选中的 ${items.length} 份期末教评？提交后可能无法修改。`)) return;
      return this.reviewAction('start', { preview_id: this.reviewState.preview_id, confirmed: true, items });
    },
  };
  return { newPanel, computed, methods };
})();
