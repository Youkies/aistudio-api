
function app() {
  return {
    view: 'chat', sidebarOpen: false, configOpen: false, openSelect: null,
    stats: {},
    accounts: [], summary: {}, readiness: {}, identityReady: true, enrollmentReady: true,
    runtimeTarget: 0, runtimeReady: 0, enrollmentConcurrency: 1,
    accountsLoading: false, loggingIn: '', batchBusy: false, authRequired: false,
    accountsPoll: null,
    requests: [], reqTotals: {}, reqCapacity: 0, reqBodies: false,
    reqLoading: false, reqAuto: true, reqPoll: null,
    reqFilter: { text: '', outcome: 'all' },
    reqFilters: [
      { id: 'all', label: '全部' },
      { id: 'success', label: '成功' },
      { id: 'error', label: '错误' },
      { id: 'rate_limited', label: '429' },
    ],
    accountFilter: { text: '', status: 'all' },
    accountFilters: [
      { id: 'all', label: '全部' },
      { id: 'active', label: '已激活' },
      { id: 'ready', label: '热池中' },
      { id: 'enrolling', label: '登录中' },
      { id: 'candidate', label: '候选' },
      { id: 'unprovisioned', label: '未登录' },
      { id: 'problem', label: '异常' },
    ],
    models: [], model: '',
    auth: { token: '', managementKey: '' },
    authEnabled: false,
    msgs: [], draft: '', selectedImages: [], busy: false,
    cfg: { thinking: 'high', stream: 'on', temperature: 1.0, topP: 0.95, maxTokens: 32768, safety: 'on' },
    toast: { show: false, msg: '', t: null },
    bulkModal: { open: false, text: '', proxy: '', parsed: null, result: null, busy: false, autoLogin: true },
    editModal: { open: false, busy: false, account_id: '', email: '', password: '', totp_secret: '', recovery_email: '', proxy_url: '', note: '', enabled: true },

    async init() {
      await this.checkAuth();
      this.loadFromCache();
      this.loadModels();
      this.loadStats();
      this.loadAccounts();
      this.loadReadiness();
      this.$watch('cfg', () => this.saveToCache(), { deep: true });
      this.$watch('model', () => this.saveToCache());
      this.$watch('auth.token', () => this.saveToCache());
      this.$watch('auth.managementKey', () => this.saveToCache());
      document.addEventListener('click', () => this.openSelect = null);
    },

    async checkAuth() {
      try {
        const res = await fetch('/auth/check');
        const data = await res.json();
        this.authEnabled = data.auth_enabled;

        if (this.authEnabled) {
          const token = localStorage.getItem('asp_api_token');
          if (!token) {
            window.location.href = '/static/login.html';
            return;
          }
          // 验证 token 是否有效
          const verifyRes = await fetch('/health', {
            headers: { 'Authorization': `Bearer ${token}` }
          });
          if (!verifyRes.ok) {
            localStorage.removeItem('asp_api_token');
            window.location.href = '/static/login.html';
            return;
          }
          this.auth.token = token;
        }
      } catch (e) {
        console.error('Auth check failed', e);
      }
    },

    logout() {
      localStorage.removeItem('asp_api_token');
      this.auth.token = '';
      window.location.href = '/static/login.html';
    },
    loadFromCache() {
      try {
        const msgs = localStorage.getItem('asp_msgs');
        if (msgs) this.msgs = JSON.parse(msgs);
        const cfg = localStorage.getItem('asp_cfg');
        if (cfg) Object.assign(this.cfg, JSON.parse(cfg));
        const model = localStorage.getItem('asp_model');
        if (model) this.model = model;
        const models = localStorage.getItem('asp_models');
        if (models) this.models = JSON.parse(models);
        const token = localStorage.getItem('asp_api_token');
        if (token) this.auth.token = token;
        const managementKey = localStorage.getItem('asp_management_key');
        if (managementKey) this.auth.managementKey = managementKey;
      } catch (e) { console.error('Cache load error', e); }
    },
    saveToCache() {
      try {
        localStorage.setItem('asp_msgs', JSON.stringify(this.msgs));
        localStorage.setItem('asp_cfg', JSON.stringify(this.cfg));
        localStorage.setItem('asp_model', this.model);
        localStorage.setItem('asp_models', JSON.stringify(this.models));
        if (this.auth.token.trim()) localStorage.setItem('asp_api_token', this.auth.token.trim());
        else localStorage.removeItem('asp_api_token');
        if (this.auth.managementKey.trim()) localStorage.setItem('asp_management_key', this.auth.managementKey.trim());
        else localStorage.removeItem('asp_management_key');
      } catch (e) { console.error('Cache save error', e); }
    },
    clearCache() {
      if (!confirm('确定要清理本地缓存（聊天历史和配置）吗？')) return;
      localStorage.removeItem('asp_msgs');
      localStorage.removeItem('asp_cfg');
      localStorage.removeItem('asp_model');
      localStorage.removeItem('asp_models');
      location.reload();
    },
    go(v) {
      this.view = v; this.sidebarOpen = false;
      if (v !== 'accounts' && this.accountsPoll) { clearInterval(this.accountsPoll); this.accountsPoll = null }
      if (v !== 'requests' && this.reqPoll) { clearInterval(this.reqPoll); this.reqPoll = null }
      if (v === 'dashboard') { this.loadStats(); this.loadReadiness(); this.loadAccounts() }
      if (v === 'accounts') this.loadAccounts();
      if (v === 'requests') this.loadRequests();
    },
    newChat() { this.msgs = []; this.saveToCache(); this.showToast('已创建新对话') },
    showToast(m) { this.toast.msg = m; this.toast.show = true; if (this.toast.t) clearTimeout(this.toast.t); this.toast.t = setTimeout(() => this.toast.show = false, 3000) },
    toggleSelect(k, e) { e.stopPropagation(); this.openSelect = this.openSelect === k ? null : k },
    selectOpt(k, model, val) { this[model] = val; this.openSelect = null },
    authHeaders(headers = {}) {
      const next = { ...headers };
      const token = this.auth.token.trim();
      if (token && !next.Authorization && !next.authorization) next.Authorization = `Bearer ${token}`;
      return next;
    },
    async apiFetch(url, options = {}) {
      const res = await fetch(url, { ...options, headers: this.authHeaders(options.headers || {}) });
      if (res.status === 401) this.showToast('鉴权失败，请检查 API Token');
      return res;
    },
    renderMarkdown(text) {
      if (!text) return '';
      let html = text;

      // 1. 预处理数学公式，防止被 Marked 误解析
      const mathBlocks = [];
      // 处理块级公式 $$...$$
      html = html.replace(/\$\$([\s\S]+?)\$\$/g, (match, formula) => {
        const id = `__MATH_BLOCK_${mathBlocks.length}__`;
        try {
          mathBlocks.push({ id, html: katex.renderToString(formula.trim(), { displayMode: true, throwOnError: false }) });
          return id;
        } catch (e) { return match; }
      });
      // 处理行内公式 $...$
      html = html.replace(/\$([^\$\n]+?)\$/g, (match, formula) => {
        const id = `__MATH_INLINE_${mathBlocks.length}__`;
        try {
          mathBlocks.push({ id, html: katex.renderToString(formula.trim(), { displayMode: false, throwOnError: false }) });
          return id;
        } catch (e) { return match; }
      });

      // 2. 配置 Marked 并解析
      if (typeof marked !== 'undefined') {
        marked.setOptions({
          highlight: function (code, lang) {
            if (typeof hljs !== 'undefined' && lang && hljs.getLanguage(lang)) {
              try { return hljs.highlight(code, { language: lang }).value; } catch (e) { }
            }
            return code;
          },
          breaks: true,
          gfm: true
        });
        html = marked.parse(html);
      }

      // 3. 将公式替换回来
      mathBlocks.forEach(item => {
        html = html.replace(item.id, item.html);
      });

      // 4. 清洗并返回
      if (typeof DOMPurify !== 'undefined') {
        return DOMPurify.sanitize(html, { ADD_TAGS: ["math", "style"], ADD_ATTR: ["style"] });
      }
      return html;
    },

    async loadModels() { try { const r = await this.apiFetch('/v1/models'); const d = await r.json(); this.models = d.data || []; if (!this.model && this.models.length) this.model = this.models[0].id; this.saveToCache(); } catch (e) { } },
    async loadStats() { try { const r = await this.apiFetch('/stats'); const d = await r.json(); this.stats = d.models || {} } catch (e) { } },
    async loadReadiness() { try { const r = await fetch('/ready'); this.readiness = await r.json() } catch (e) { } },

    // ===== 账号管理 =====
    async adminFetch(url, options = {}) {
      const headers = this.authHeaders(options.headers || {});
      const key = this.auth.managementKey.trim();
      if (key) headers['X-Management-Key'] = key;
      const res = await fetch(url, { ...options, headers });
      this.authRequired = res.status === 401;
      return res;
    },
    async retryAuth() {
      this.saveToCache();
      await this.loadAccounts();
      if (!this.authRequired) this.showToast('鉴权通过');
    },
    async adminJson(url, options = {}) {
      const res = await this.adminFetch(url, options);
      let data = null;
      try { data = await res.json() } catch (e) { data = null }
      if (!res.ok) throw new Error(this.errorMessage(data, res.status));
      return data;
    },
    errorMessage(data, status) {
      const detail = data && data.detail;
      if (typeof detail === 'string') return detail;
      if (detail && typeof detail.message === 'string') return detail.message;
      return `请求失败 (${status})`;
    },
    async loadAccounts() {
      this.accountsLoading = true;
      try {
        const d = await this.adminJson('/admin/accounts');
        this.accounts = d.accounts || [];
        this.summary = d.summary || {};
        this.identityReady = d.identity_ready !== false;
        this.enrollmentReady = d.enrollment_ready !== false;
        this.runtimeTarget = d.runtime_target || 0;
        this.runtimeReady = d.runtime_ready || 0;
        this.enrollmentConcurrency = d.enrollment_concurrency || 1;
        this.syncAccountsPoll();
      } catch (e) { if (!this.authRequired) this.showToast(e.message) }
      finally { this.accountsLoading = false }
    },

    get filteredAccounts() {
      const q = this.accountFilter.text.trim().toLowerCase();
      return this.accounts.filter(a => {
        if (!this.matchesFilter(a, this.accountFilter.status)) return false;
        if (!q) return true;
        return [a.email, a.note, a.account_id, a.proxy_url]
          .some(v => (v || '').toLowerCase().includes(q));
      });
    },
    matchesFilter(a, status) {
      if (status === 'all') return true;
      if (status === 'ready') return a.runtime_status === 'ready';
      if (status === 'enrolling') return a.job_state === 'queued' || a.job_state === 'running';
      if (status === 'problem') return ['failed', 'unavailable', 'unregistered', 'invalid'].includes(a.runtime_status) || a.job_error;
      return a.lifecycle === status;
    },
    countByFilter(status) { return this.accounts.filter(a => this.matchesFilter(a, status)).length },
    get accountsByUsage() {
      return [...this.accounts]
        .filter(a => (a.usage.requests || 0) > 0)
        .sort((x, y) => (y.usage.requests || 0) - (x.usage.requests || 0));
    },
    get totalReqs() { return Object.values(this.stats).reduce((s, v) => s + (v.requests || 0), 0) },
    get totalRL() { return Object.values(this.stats).reduce((s, v) => s + (v.rate_limited || 0), 0) },
    get totalSuccess() { return Object.values(this.stats).reduce((s, v) => s + (v.success || 0), 0) },
    get totalErrors() { return Object.values(this.stats).reduce((s, v) => s + (v.errors || 0), 0) },
    get successRate() {
      const total = this.totalReqs;
      return total ? `${Math.round((this.totalSuccess / total) * 100)}%` : '—';
    },

    shortId(id) { return !id ? '' : (id.length <= 20 ? id : `${id.slice(0, 12)}…${id.slice(-6)}`) },
    lifecycleLabel(v) { return { active: '已激活', candidate: '候选', unprovisioned: '未登录' }[v] || v },
    lifecycleBadge(v) { return v === 'active' ? 'badge-green' : v === 'candidate' ? 'badge-amber' : 'badge-gray' },
    runtimeLabel(v) {
      return {
        ready: '热池运行中', cooldown: '冷却中', cold: '冷池等待', failed: '失败',
        unavailable: '不可用', not_provisioned: '无 Profile', unregistered: '未注册', invalid: '数据异常',
      }[v] || v;
    },
    runtimeBadge(v) {
      if (v === 'ready') return 'badge-green';
      if (v === 'cooldown') return 'badge-amber';
      if (['failed', 'unavailable', 'unregistered', 'invalid'].includes(v)) return 'badge-red';
      return 'badge-gray';
    },
    jobLabel(a) {
      const state = { queued: '排队中', running: '登录中', succeeded: '登录成功', failed: '登录失败', cancelled: '已取消' }[a.job_state] || a.job_state;
      return a.job_error ? `${state}·${a.job_error}` : state;
    },
    issueLabel(reason) {
      return {
        separator_not_found: '找不到分隔符',
        invalid_email: '邮箱格式错误',
        missing_password: '缺少密码',
        duplicate_email: '重复账号',
        line_too_long: '该行过长',
        too_many_lines: '超出行数上限',
        invalid_input: '输入无效',
      }[reason] || reason;
    },
    async copy(text) {
      if (!text) return;
      try { await navigator.clipboard.writeText(text); this.showToast('已复制') }
      catch (e) { this.showToast('复制失败') }
    },

    openBulkModal() {
      this.bulkModal = { open: true, text: '', proxy: '', parsed: null, result: null, busy: false, autoLogin: true };
    },
    async previewBulk() {
      this.bulkModal.busy = true;
      try {
        this.bulkModal.result = null;
        this.bulkModal.parsed = await this.adminJson('/admin/accounts/parse', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: this.bulkModal.text, default_proxy_url: this.bulkModal.proxy || null }),
        });
      } catch (e) { this.showToast(e.message) }
      finally { this.bulkModal.busy = false }
    },
    async importBulk() {
      this.bulkModal.busy = true;
      try {
        const d = await this.adminJson('/admin/accounts/import', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: this.bulkModal.text,
            default_proxy_url: this.bulkModal.proxy || null,
            auto_login: this.bulkModal.autoLogin,
          }),
        });
        this.bulkModal.result = d;
        this.bulkModal.parsed = null;
        this.showToast(this.bulkModal.autoLogin
          ? `新增 ${d.created}，更新 ${d.updated}，已排队登录 ${d.queued}`
          : `新增 ${d.created}，更新 ${d.updated}，失败 ${d.failed}`);
        await this.loadAccounts();
      } catch (e) { this.showToast(e.message) }
      finally { this.bulkModal.busy = false }
    },

    openEditModal(a) {
      this.editModal = {
        open: true, busy: false,
        account_id: a.account_id, email: a.email || '',
        password: a.password || '', totp_secret: a.totp_secret || '',
        recovery_email: a.recovery_email || '', proxy_url: a.proxy_url || '',
        note: a.note || '', enabled: a.enabled !== false,
      };
    },
    async saveEdit() {
      this.editModal.busy = true;
      try {
        await this.adminJson(`/admin/accounts/${this.editModal.account_id}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            password: this.editModal.password,
            totp_secret: this.editModal.totp_secret || null,
            recovery_email: this.editModal.recovery_email || null,
            proxy_url: this.editModal.proxy_url || null,
            note: this.editModal.note || null,
            enabled: this.editModal.enabled,
          }),
        });
        this.editModal.open = false;
        this.showToast('已保存');
        await this.loadAccounts();
      } catch (e) { this.showToast(e.message) }
      finally { this.editModal.busy = false }
    },
    async loginAccount(a) {
      if (this.loggingIn) return;
      this.loggingIn = a.account_id;
      try {
        const d = await this.adminJson(`/admin/accounts/${a.account_id}/login`, { method: 'POST' });
        this.showToast(`已提交登录任务：${d.email}`);
        await this.loadAccounts();
      } catch (e) { this.showToast(e.message) }
      finally { this.loggingIn = '' }
    },
    get pendingLoginCount() {
      return this.accounts.filter(a => a.has_credentials && a.enabled
        && a.lifecycle !== 'active' && a.job_state !== 'queued' && a.job_state !== 'running').length;
    },
    async loginBatch() {
      const n = this.pendingLoginCount;
      if (!n || this.batchBusy) return;
      if (!confirm(`为 ${n} 个还没有 Profile 的账号排队登录？每次最多 ${this.enrollmentConcurrency} 个同时开浏览器，其余排队等待。`)) return;
      this.batchBusy = true;
      try {
        const d = await this.adminJson('/admin/accounts/login-batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
        this.showToast(`已排队 ${d.queued}，跳过 ${d.skipped}，失败 ${d.failed}`);
        await this.loadAccounts();
      } catch (e) { this.showToast(e.message) }
      finally { this.batchBusy = false }
    },
    loginStatusLabel(s) {
      return ({
        queued: '已排队', disabled: '已停用，未排队', already_running: '已有登录任务在跑',
        already_active: '已有 Profile，跳过', unavailable: '登录服务不可用', invalid: '凭据不合法',
        failed: '提交失败',
      })[s] || s;
    },
    async loadRequests() {
      this.reqLoading = true;
      try {
        const d = await this.adminJson('/admin/requests?limit=300');
        this.requests = d.records || [];
        this.reqTotals = d.totals || {};
        this.reqCapacity = d.capacity || 0;
        this.reqBodies = !!d.bodies_enabled;
        this.syncRequestsPoll();
      } catch (e) { if (!this.authRequired) this.showToast(e.message) }
      finally { this.reqLoading = false }
    },
    get filteredRequests() {
      const q = this.reqFilter.text.trim().toLowerCase();
      return this.requests.filter(r => {
        if (this.reqFilter.outcome !== 'all' && r.outcome !== this.reqFilter.outcome) return false;
        if (!q) return true;
        return [r.model, r.account_id, r.error_message, r.error_type, r.path]
          .some(v => (v || '').toLowerCase().includes(q));
      });
    },
    outcomeLabel(v) { return { success: '成功', error: '错误', rate_limited: '429' }[v] || '进行中' },
    outcomeBadge(v) {
      if (v === 'success') return 'badge-green';
      if (v === 'error') return 'badge-red';
      if (v === 'rate_limited') return 'badge-amber';
      return 'badge-gray';
    },
    fmtTime(s) { if (!s) return '—'; try { return new Date(s).toLocaleTimeString() } catch (e) { return s } },
    syncRequestsPoll() {
      const wanted = this.view === 'requests' && this.reqAuto;
      if (wanted && !this.reqPoll) {
        this.reqPoll = setInterval(() => this.loadRequests(), 5000);
      } else if (!wanted && this.reqPoll) {
        clearInterval(this.reqPoll);
        this.reqPoll = null;
      }
    },
    syncAccountsPoll() {
      // Enrollment runs in the background, so the card list has to keep itself
      // fresh while any job is queued or running.
      const wanted = this.view === 'accounts' && (this.summary.jobs_pending || 0) > 0;
      if (wanted && !this.accountsPoll) {
        this.accountsPoll = setInterval(() => this.loadAccounts(), 5000);
      } else if (!wanted && this.accountsPoll) {
        clearInterval(this.accountsPoll);
        this.accountsPoll = null;
      }
    },
    async deleteAccount(a) {
      if (!confirm(`确定删除 ${a.email || a.account_id} 的凭据？未登录的账号会连同注册记录一起删除。`)) return;
      try {
        await this.adminJson(`/admin/accounts/${a.account_id}?purge=true`, { method: 'DELETE' });
        this.showToast('已删除');
        await this.loadAccounts();
      } catch (e) { this.showToast(e.message) }
    },

    resizeTa() { const el = this.$refs.ta; el.style.height = 'auto'; el.style.height = Math.min(el.scrollHeight, 200) + 'px' },
    scrollDown() { setTimeout(() => { const el = document.getElementById('chat-scroll'); if (el) el.scrollTop = el.scrollHeight }, 50) },

    async handleImageUpload(e) {
      const files = Array.from(e.target.files);
      for (const f of files) {
        if (!f.type.startsWith('image/')) continue;
        const reader = new FileReader();
        reader.onload = (ev) => this.selectedImages.push(ev.target.result);
        reader.readAsDataURL(f);
      }
      e.target.value = '';
    },
    removeImage(idx) { this.selectedImages.splice(idx, 1) },

    async send() {
      const t = this.draft.trim(); const imgs = [...this.selectedImages]; if (!t && !imgs.length) return; if (this.busy || !this.model) return;
      this.msgs.push({ role: 'user', content: t, images: imgs }); this.draft = ''; this.selectedImages = []; this.busy = true; this.resizeTa(); this.scrollDown(); this.saveToCache();

      // 生图模型走 /v1/images/edits (支持原始图片编辑)
      if (this.model.includes('image')) {
        try {
          const formData = new FormData();
          formData.append('model', this.model);
          formData.append('prompt', t);
          formData.append('size', '1024x1024');
          // 如果有选中的图片，转换为 File 对象传给 edit 接口（支持多张）
          for (let i = 0; i < imgs.length; i++) {
            const response = await fetch(imgs[i]);
            const blob = await response.blob();
            const file = new File([blob], `image_${i}.png`, { type: 'image/png' });
            formData.append('image', file);
          }
          const r = await this.apiFetch('/v1/images/edits', { method: 'POST', body: formData });
          if (!r.ok) { let e = r.statusText; try { const d = await r.json(); if (d.detail) e = JSON.stringify(d.detail) } catch (x) { }; this.msgs.push({ role: 'assistant', content: '', error: `Error ${r.status}: ${e}` }) }
          else {
            const d = await r.json(); const imgs = d.data || []; let content = ''; imgs.forEach(img => { if (img.b64_json) content += `![image](data:image/png;base64,${img.b64_json})\n`; else if (img.url) content += `![image](${img.url})\n`; if (img.revised_prompt) content += img.revised_prompt + '\n' });
            this.msgs.push({ role: 'assistant', content: content || '(无响应内容)', showThinking: false })
          }
        }
        catch (e) { this.msgs.push({ role: 'assistant', content: '', error: e.message }) }
        finally { this.busy = false; this.scrollDown(); this.saveToCache() }
        return;
      }

      const messages = this.msgs.map(m => {
        if (m.images && m.images.length) {
          const parts = [{ type: 'text', text: m.content || '' }];
          m.images.forEach(img => parts.push({ type: 'image_url', image_url: { url: img } }));
          return { role: m.role, content: parts };
        }
        return { role: m.role, content: m.content };
      });

      const body = { model: this.model, messages };
      if (this.cfg.temperature !== 1) body.temperature = this.cfg.temperature;
      if (this.cfg.topP !== 1) body.top_p = this.cfg.topP;
      if (this.cfg.maxTokens !== 8192) body.max_tokens = this.cfg.maxTokens;
      if (this.cfg.stream === 'on') body.stream = true;
      if (this.cfg.thinking !== 'off') body.thinking = this.cfg.thinking;
      this.saveToCache();
      if (this.cfg.safety === 'off') body.safety_off = true;

      try {
        const r = await this.apiFetch('/v1/chat/completions', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        if (!r.ok) { let e = r.statusText; try { const d = await r.json(); if (d.detail) e = JSON.stringify(d.detail) } catch (x) { }; this.msgs.push({ role: 'assistant', content: '', error: `Error ${r.status}: ${e}` }) }
        else if (this.cfg.stream === 'on') {
          const reader = r.body.getReader(); const dec = new TextDecoder(); this.msgs.push({ role: 'assistant', content: '', thinking: '', showThinking: false }); const idx = this.msgs.length - 1; let buf = '';
          while (true) {
            const { done, value } = await reader.read(); if (done) break; buf += dec.decode(value, { stream: true }); const lines = buf.split('\n'); buf = lines.pop();
            for (const ln of lines) {
              if (ln.startsWith('data: ') && ln !== 'data: [DONE]') {
                try {
                  const d = JSON.parse(ln.slice(6)); const delta = d.choices?.[0]?.delta || {};
                  const c = delta.content; if (c) this.msgs[idx].content += c;
                  const th = delta.reasoning_content || delta.thinking || delta.reasoning; if (th) this.msgs[idx].thinking += th;
                } catch (e) { }
              }
            }
            this.scrollDown()
          }
          this.saveToCache();
        } else {
          const d = await r.json(); const msg = d.choices?.[0]?.message || {};
          this.msgs.push({ role: 'assistant', content: msg.content || '(无响应内容)', thinking: msg.reasoning_content || msg.thinking || msg.reasoning || '', showThinking: false })
        }
      }
      catch (e) { this.msgs.push({ role: 'assistant', content: '', error: e.message }) }
      finally { this.busy = false; this.scrollDown(); this.saveToCache() }
    },

    fmtDate(s) { if (!s) return '-'; try { return new Date(s).toLocaleString() } catch (e) { return s } }
  }
}
