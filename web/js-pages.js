/* 页面组件（ConnectPage … SettingsPage）与滚动辅助 —— 依赖 js-core.js，先于 js-app.js 加载 */

/* ========== 删除失败的补救路径 ==========
   回收站不可用（网络盘 / exFAT 等没有 $RECYCLE.BIN 的卷）时 send2trash 必然失败，
   服务端只回 409 —— 用户报的"web 端删不了"就是卡在这里：
   客户端原先只有"移至回收站"一条路，于是永远删不掉。
   这里给出两条明确出路：永久删除（不可恢复）或仅从媒体库移除。
   **绝不静默降级成永久删除**，必须由用户在弹层里主动选。 */
function deleteErrorIsOffline(reason) {
  return String(reason || '').indexOf('未连接') >= 0;
}

function deleteErrorIsInUse(reason) {
  const text = String(reason || '');
  return text.indexOf('正在被占用') >= 0
    || text.indexOf('0x80270028') >= 0
    || text.indexOf('WinError 32') >= 0
    || text.indexOf('另一个程序正在使用') >= 0;
}

/** 删除失败时弹出补救选择；retry(ids, mode) 由调用方给出对应端点的调用方式。 */
function showDeleteFallback(root, ids, reason, retry, onSuccess) {
  if (!ids || !ids.length) return;
  if (deleteErrorIsOffline(reason)) {
    alert('删除失败：' + reason + '\n\n该磁盘当前未连接，请先连接磁盘后重试。');
    return;
  }
  if (deleteErrorIsInUse(reason)) {
    alert('删除失败：' + reason + '\n\n请先关闭正在播放的视频、转码任务或其他占用该文件的程序后重试。');
    return;
  }
  const what = ids.length === 1 ? '该文件' : '选中的 ' + ids.length + ' 个';
  // 标题里已经写了"回收站不可用"，去掉原因自带的前缀避免"回收站不可用：无法移至回收站：…"
  const shortReason = String(reason || '')
    .replace(/^无法(?:移至回收站|永久删除)[:：]?\s*/, '');
  root.showSheet('回收站不可用：' + shortReason, [
    { label: '永久删除' + what + '（不可恢复）', icon: 'mdi-delete-forever',
      danger: true, action: () => runDeleteWithMode(root, ids, 'delete', retry, onSuccess) },
    { label: '仅从媒体库移除（磁盘文件保留）', icon: 'mdi-playlist-remove',
      action: () => runDeleteWithMode(root, ids, 'record', retry, onSuccess) },
  ]);
}

/** 用指定 mode 重试删除，并把结果交回调用方收敛列表状态。 */
async function runDeleteWithMode(root, ids, mode, retry, onSuccess) {
  try {
    const res = await retry(ids, mode);
    const done = (res && res.deleted) ? res.deleted : ids;
    if (onSuccess) onSuccess(done);
    if (res && res.failed && res.failed.length) {
      alert('仍有 ' + res.failed.length + ' 个未删除：\n'
        + res.failed.map(x => x.reason).join('\n'));
    }
  } catch (e) {
    alert('删除失败: ' + e.message);
  }
}

/* ========== Connect Page ========== */
const ConnectPage = {
  template: `
    <div class="connect-box">
      <div class="logo"><span class="mdi mdi-movie-open-star"></span></div>
      <h2>影视资源管理器</h2>
      <p v-if="!autoFailed">正在自动检测服务器…</p>
      <p v-else>未能自动连接到服务器，<br>请手动输入地址后重试。</p>
      <div v-if="autoFailed" class="input-group">
        <label>服务器地址</label>
        <input v-model="inputUrl" placeholder="例如 192.168.1.100:19527"
          @keyup.enter="test" autocomplete="off" autocorrect="off" spellcheck="false">
      </div>
      <button v-if="autoFailed" class="btn btn-primary" @click="test" :disabled="testing || !inputUrl.trim()">
        <span v-if="testing" class="mdi mdi-loading mdi-spin"></span>
        <span v-else class="mdi mdi-wifi"></span>
        {{ testing ? '连接中...' : '连接' }}
      </button>
      <div v-if="statusMsg" class="connect-status" :class="statusOk ? 'ok' : 'err'">
        <span v-if="statusOk" class="mdi mdi-check-circle"></span>
        <span v-else class="mdi mdi-alert-circle"></span>
        {{ statusMsg }}

      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['connected'],
  data() { return {
    inputUrl: this.serverUrl ? this.serverUrl.replace(/^https?:\/\//, '') : '',
    testing: false, statusMsg: '', statusOk: false,
    autoFailed: false,
  };},
  methods: {
    async autoDetect() {
      const origin = window.location.origin;
      if (!origin || origin === 'null') { this.autoFailed = true; return; }
      try {
        await api(origin, '/api/health');
        this.$emit('connected', origin);
      } catch(e) {
        this.inputUrl = origin.replace(/^https?:\/\//, '');
        this.autoFailed = true;
      }
    },
    async test() {
      let url = this.inputUrl.trim();
      if (!url) return;
      if (!url.startsWith('http://') && !url.startsWith('https://')) url = 'http://' + url;
      this.testing = true; this.statusMsg = ''; this.statusOk = false;
      try {
        await api(url, '/api/health');
        this.statusOk = true;
        this.statusMsg = '连接成功！';
        setTimeout(() => this.$emit('connected', url), 600);
      } catch (e) {
        this.statusMsg = '连接失败：' + e.message;
      } finally { this.testing = false; }
    }
  },
  mounted() { this.autoDetect(); }
};

/* =============================================================
 * 下拉刷新 Mixin（报告 §1 优化5 / §3 优化3）
 *   竖直锁定 + 松手判定（Gesture.attachPullToRefresh），
 *   指示器跟手：拖动中直写高度（绕过 Vue 响应式），三态文案。
 *   页面模板需含 <div class="ptr-indicator" ref="ptr" ...>。
 * ============================================================= */
const PTRPageMixin = {
  data() { return { ptrReady: false }; },
  computed: {
    ptrText() {
      if (this.refreshing) return '刷新中...';
      return this.ptrReady ? '松手刷新' : '下拉刷新';
    },
  },
  methods: {
    _ptrProgress(dy, state) {
      this.ptrReady = state === 'ready';
      const el = this.$refs.ptr;
      if (!el) return;
      if (state === 'trigger') {
        // 触发刷新：高度交给 .active 类（refreshing=true）控制，
        // 必须清掉跟手阶段写入的内联 height/transition，否则指示器卡在 44px
        el.style.transition = '';
        el.style.height = '';
        return;
      }
      if (dy > 0) {
        // 拖动跟手：rAF 式直写，不进 Vue 响应式（报告 §6 规则6）
        el.style.transition = 'none';
        el.style.height = Math.min(44, dy * 0.5).toFixed(0) + 'px';
      } else {
        el.style.transition = '';
        el.style.height = '';
      }
    },
    _attachPTR() {
      const main = document.querySelector('.app-main');
      if (!main || this._ptrDestroy) return;
      this._ptrDestroy = Gesture.attachPullToRefresh(main, {
        isBusy: () => this.refreshing,
        onProgress: (dy, state) => this._ptrProgress(dy, state),
        onTrigger: () => this.refresh(),
      });
    },
  },
  beforeUnmount() {
    if (this._ptrDestroy) { this._ptrDestroy(); this._ptrDestroy = null; }
  },
};

/* ========== 媒体库模块级视图状态（跨路由保留） ========== */
let _unitsViewMode = localStorage.getItem('units_view_mode') || 'flat'; // 'flat' | 'tree'
let _treeCache = null;
let _treeCacheServer = '';
let _treeCurrentStack = []; // [{ rootId, rootName, path, label }]

/* 将 /api/units 列表按 library_root_name 分组，并尽量保留已有的折叠状态 */
function _groupUnitsByRoot(units, prevRoots) {
  const openMap = {};
  if (Array.isArray(prevRoots)) {
    for (const g of prevRoots) openMap[g.name] = g.open;
  }
  const map = {};
  for (const u of units || []) {
    const key = u.library_root_name || '其他';
    if (!map[key]) {
      map[key] = {
        name: key,
        volumePresent: u.volume_present !== false,
        units: [],
        open: Object.prototype.hasOwnProperty.call(openMap, key) ? openMap[key] : true,
      };
    }
    if (u.volume_present === false) map[key].volumePresent = false;
    map[key].units.push(u);
  }
  return Object.values(map);
}

/* ========== Units Page ========== */
const UnitsPage = {
  mixins: [PTRPageMixin],
  template: `
    <div class="page">
      <div class="ptr-indicator" ref="ptr" :class="{ active: refreshing, ready: ptrReady }">
        <span class="mdi" :class="refreshing ? 'mdi-loading mdi-spin' : (ptrReady ? 'mdi-arrow-up' : 'mdi-arrow-down')"></span>
        {{ ptrText }}
      </div>
      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="roots.length === 0">
        <div class="empty-state">
          <span class="mdi mdi-folder-open-outline"></span>
          <p>暂无资源单元<br>请在桌面端添加媒体库目录并扫描</p>
        </div>
      </template>
      <template v-else>
        <!-- 搜索 + 视图切换（全部平铺 / 按目录） -->
        <div class="units-toolbar">
          <div class="search-bar units-search">
            <span class="mdi mdi-magnify"></span>
            <input v-model="searchQuery" type="text" class="search-input"
              placeholder="搜索单元名或路径（如日期文件夹）...">
            <button v-if="searchQuery" class="search-clear" @click="searchQuery = ''">
              <span class="mdi mdi-close"></span></button>
          </div>
          <div class="view-mode-switch" role="tablist" aria-label="浏览模式">
            <button type="button" class="view-mode-btn" :class="{ active: viewMode === 'flat' }"
              data-view-mode="flat" @click="setViewMode('flat')">平铺</button>
            <button type="button" class="view-mode-btn" :class="{ active: viewMode === 'tree' }"
              data-view-mode="tree" @click="setViewMode('tree')">按目录</button>
          </div>
        </div>
        <div v-if="searching && viewMode === 'flat'" class="search-summary">
          找到 {{ matchedUnitCount }} 个单元
        </div>
        <div v-if="searching && viewMode === 'flat' && matchedUnitCount === 0" class="empty-state">
          <span class="mdi mdi-magnify-close"></span>
          <p>没有匹配的单元<br>试试更短的关键词，或搜索路径里的日期文件夹</p>
        </div>

        <!-- 按目录浏览模式 -->
        <template v-if="viewMode === 'tree' && !searching">
          <div v-if="treeLoading" class="loading-dots"><span></span><span></span><span></span></div>
          <template v-else>
            <div v-if="treeStack.length > 0" class="tree-breadcrumb">
              <button type="button" class="crumb-btn" @click="jumpTreeRoot()">
                <span class="mdi mdi-home-outline"></span> 根目录
              </button>
              <template v-for="(crumb, idx) in treeStack" :key="crumb.path">
                <span class="crumb-sep">/</span>
                <button type="button" class="crumb-btn"
                  :class="{ current: idx === treeStack.length - 1 }"
                  @click="jumpTreeTo(idx)">{{ crumb.label }}</button>
              </template>
            </div>

            <div v-for="section in displayedTreeSections" :key="section.key" class="root-group"
              :data-root="section.name">
              <div class="root-header" @click="toggleTreeSection(section)">
                <span class="mdi mdi-folder-multiple-outline"></span>
                <h3>{{ section.name }}<span v-if="section.volumePresent === false" class="offline-badge">离线</span></h3>
                <span class="count">{{ section.categories.length }} 目录 · {{ section.units.length }} 单元</span>
                <span v-if="treeStack.length === 0" class="mdi mdi-chevron-down mdi-chevron"
                  :class="{ open: section.open }"></span>
              </div>
              <div v-if="section.open || treeStack.length > 0" class="root-units">
                <div class="unit-grid">
                  <div v-for="cat in section.categories" :key="cat.path" class="category-card"
                    :data-cat-path="cat.path" @click="enterCategory(section.rootId, section.rootName, cat)">
                    <div class="cover category-cover">
                      <img v-if="cat.cover_file_id" :src="coverUrl(cat.cover_file_id)" loading="lazy" decoding="async" :alt="cat.display_name">
                      <span v-else class="mdi mdi-folder-outline cat-fallback-icon"></span>
                      <span class="cat-badge"><span class="mdi mdi-folder"></span> {{ cat.unit_count }}</span>
                    </div>
                    <div class="info">
                      <div class="info-row">
                        <div class="info-text">
                          <div class="name">{{ cat.display_name }}<span v-if="cat.rule_type === 'force_container'" class="rule-badge">拆分</span><span v-if="cat.volume_present === false" class="offline-badge">离线</span></div>
                          <div class="meta">{{ cat.unit_count }} 个单元 · {{ cat.total_files }} 个文件<span v-if="cat.total_size"> · {{ formatSize(cat.total_size) }}</span></div>
                        </div>
                        <button class="card-more" @click.stop="openCategoryMenu(cat)" title="目录规则">
                          <span class="mdi mdi-dots-horizontal"></span>
                        </button>
                      </div>
                    </div>
                  </div>

                  <div v-for="u in section.units" :key="u.id" class="unit-card"
                    :data-unit-id="u.id">
                    <div class="cover">
                      <img v-if="u.cover_file_id" :src="coverUrl(u.cover_file_id)" loading="lazy" decoding="async" :alt="u.name"
                        @load="onCoverLoad(u.id)" @error="onCoverError(u.id)">
                      <span v-if="!u.cover_file_id || coverFailed[u.id]" class="mdi mdi-folder-image"></span>
                    </div>
                    <div class="info">
                      <div class="info-row">
                        <div class="info-text">
                          <div class="name"><span v-if="u.is_starred" class="star-icon">⭐ </span>{{ u.name }}<span v-if="u.is_loose" class="loose-badge">散落</span><span v-if="u.volume_present === false" class="offline-badge">离线</span></div>
                          <div class="meta">{{ u.file_count }} 个文件 · {{ formatSize(u.total_size) }}</div>
                          <time v-if="u.content_modified_at || u.created_at" class="card-date" :datetime="u.content_modified_at || u.created_at">{{ formatDate(u.content_modified_at || u.created_at) }}</time>
                        </div>
                        <button class="card-more" @click.stop="openUnitMenu(u)" title="更多操作"><span class="mdi mdi-dots-horizontal"></span></button>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </template>

        <!-- 全部平铺模式（搜索时也走平铺，跨层级即时命中） -->
        <template v-else>
          <div v-for="{ group, units } in displayedGroups" :key="group.name" class="root-group"
            :data-root="group.name">
            <div class="root-header" @click="toggleRoot(group)">
              <span class="mdi mdi-folder"></span>
              <h3>{{ group.name }}<span v-if="group.volumePresent === false" class="offline-badge">离线</span></h3>
              <span class="count">{{ units.length }} 个单元</span>
              <span class="mdi mdi-chevron-down mdi-chevron" :class="{ open: group.open || searching }"></span>
            </div>
            <div v-if="group.open || searching" class="root-units">
              <div class="sort-bar">
                <span class="spacer"></span>
                <button class="sort-btn" :class="{ active: sortBy === 'size' }" @click.stop="setSort('size')">
                  <span class="mdi" :class="sortIcon('size')"></span> 大小
                </button>
                <button class="sort-btn" :class="{ active: sortBy === 'date' }" @click.stop="setSort('date')">
                  <span class="mdi" :class="sortIcon('date')"></span> 日期
                </button>
              </div>
              <div class="unit-grid">
                <div v-for="u in units" :key="u.id" class="unit-card"
                  :data-unit-id="u.id">
                  <div class="cover">
                    <img v-if="u.cover_file_id" :src="coverUrl(u.cover_file_id)" loading="lazy" decoding="async" :alt="u.name"
                      @load="onCoverLoad(u.id)" @error="onCoverError(u.id)">
                    <span v-if="!u.cover_file_id || coverFailed[u.id]" class="mdi mdi-folder-image"></span>
                  </div>
                  <div class="info">
                    <div class="info-row">
                      <div class="info-text">
                        <div class="name"><span v-if="u.is_starred" class="star-icon">⭐ </span>{{ u.name }}<span v-if="u.is_loose" class="loose-badge">散落</span><span v-if="u.volume_present === false" class="offline-badge">离线</span></div>
                        <div v-if="u.relative_dir" class="unit-rel-path" :title="u.path">{{ u.relative_dir }}</div>
                        <div class="meta">{{ u.file_count }} 个文件 · {{ formatSize(u.total_size) }}</div>
                        <time v-if="u.content_modified_at || u.created_at" class="card-date" :datetime="u.content_modified_at || u.created_at">{{ formatDate(u.content_modified_at || u.created_at) }}</time>
                        <div v-if="searching && !u.relative_dir" class="unit-path" :title="u.path">{{ parentPath(u) }}</div>
                      </div>
                      <button class="card-more" @click.stop="openUnitMenu(u)" title="更多操作"><span class="mdi mdi-dots-horizontal"></span></button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>
      </template>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() {
    const hasCache = Array.isArray(_unitsCache) && _unitsCacheServer === this.serverUrl;
    const hasTreeCache = Array.isArray(_treeCache) && _treeCacheServer === this.serverUrl;
    return {
      loading: !hasCache,
      roots: hasCache ? _unitsCache : [],
      coverFailed: {},
      searchQuery: '',
      sortBy: localStorage.getItem('unit_sort_by') || 'name',
      sortOrder: localStorage.getItem('unit_sort_order') || 'asc',
      refreshing: false,
      viewMode: _unitsViewMode,
      treeLoading: false,
      treeRoots: hasTreeCache ? _treeCache : [],
      treeStack: _treeCurrentStack.slice(),
      treeOpenMap: {},
    };
  },
  computed: {
    query() { return this.searchQuery.trim().toLowerCase(); },
    searching() { return this.query.length > 0; },
    // 缩略图加载只更新图片状态，不再触发各组重复过滤和排序。
    displayedGroups() {
      return this.roots.map(group => ({ group, units: this.sortedUnits(this.unitsOf(group)) }))
        .filter(entry => !this.searching || entry.units.length > 0);
    },
    /** 搜索命中的单元总数（跨分组）；未搜索时就是全部 */
    matchedUnitCount() {
      return this.displayedGroups.reduce((n, entry) => n + entry.units.length, 0);
    },
    displayedTreeSections() {
      if (!this.treeRoots.length) return [];
      if (this.treeStack.length === 0) {
        return this.treeRoots.map(r => ({
          key: 'root-' + r.id,
          rootId: r.id,
          rootName: r.name,
          name: r.name,
          volumePresent: r.volume_present !== false,
          open: Object.prototype.hasOwnProperty.call(this.treeOpenMap, 'root-' + r.id)
            ? this.treeOpenMap['root-' + r.id] : true,
          categories: r.categories || [],
          units: this.sortedUnits(r.units || []),
        }));
      }
      const cur = this.treeStack[this.treeStack.length - 1];
      const found = this.findCategoryNode(cur.rootId, cur.path);
      if (!found) return [];
      return [{
        key: 'cat-' + found.path,
        rootId: cur.rootId,
        rootName: cur.rootName,
        name: found.display_name,
        volumePresent: found.volume_present !== false,
        open: true,
        categories: found.categories || [],
        units: this.sortedUnits(found.units || []),
      }];
    },
  },
  methods: {
    /** 搜索匹配：单元名或所在路径 —— 本库单元名不带日期，
     *  用户常按 "9.15" 这种父目录找，所以 path 也要参与匹配 */
    matchUnit(u) {
      if (!this.searching) return true;
      const q = this.query;
      return (u.name || '').toLowerCase().includes(q)
        || (u.path || '').toLowerCase().includes(q);
    },
    unitsOf(group) {
      return this.searching
        ? group.units.filter(u => this.matchUnit(u))
        : group.units;
    },
    /** 单元所在目录（搜索时用来区分同名文件夹） */
    parentPath(u) {
      const p = u.path || '';
      const cut = Math.max(p.lastIndexOf('\\'), p.lastIndexOf('/'));
      return cut > 0 ? p.slice(0, cut) : p;
    },
    setViewMode(mode) {
      if (mode !== 'flat' && mode !== 'tree') return;
      this.viewMode = mode;
      _unitsViewMode = mode;
      localStorage.setItem('units_view_mode', mode);
      if (mode === 'tree') {
        this.loadTree(false);
      }
    },
    async loadTree(force) {
      if (!force && Array.isArray(_treeCache) && _treeCacheServer === this.serverUrl && this.treeRoots.length) {
        return;
      }
      this.treeLoading = !this.treeRoots.length;
      try {
        const data = await api(this.serverUrl, '/api/units/tree');
        if (this._unmounted) return;
        this.treeRoots = data.roots || [];
        _treeCache = this.treeRoots;
        _treeCacheServer = this.serverUrl;
        if (this.treeStack.length > 0) {
          const last = this.treeStack[this.treeStack.length - 1];
          if (!this.findCategoryNode(last.rootId, last.path)) {
            this.treeStack = [];
            _treeCurrentStack = [];
          }
        }
      } catch (e) {
        // 保留旧缓存
      } finally {
        this.treeLoading = false;
      }
    },
    findCategoryNode(rootId, targetPath) {
      const root = this.treeRoots.find(r => r.id === rootId);
      if (!root) return null;
      const walk = (list) => {
        for (const node of list || []) {
          if (node.path === targetPath) return node;
          const hit = walk(node.categories);
          if (hit) return hit;
        }
        return null;
      };
      return walk(root.categories);
    },
    toggleTreeSection(section) {
      if (this.treeStack.length > 0) return;
      this.treeOpenMap[section.key] = !section.open;
    },
    enterCategory(rootId, rootName, cat) {
      const next = this.treeStack.concat([{
        rootId,
        rootName,
        path: cat.path,
        label: cat.display_name,
      }]);
      this.treeStack = next;
      _treeCurrentStack = next.slice();
    },
    jumpTreeRoot() {
      this.treeStack = [];
      _treeCurrentStack = [];
    },
    jumpTreeTo(idx) {
      const next = this.treeStack.slice(0, idx + 1);
      this.treeStack = next;
      _treeCurrentStack = next.slice();
    },
    openCategoryMenu(cat) {
      const items = [
        { label: '锁定为整单元（合并其下子目录）', icon: 'mdi-folder-zip-outline',
          action: () => this.applyFolderRule(cat.path, 'force_unit') },
        { label: '保持为分类目录（禁止自动合并）', icon: 'mdi-folder-multiple-outline',
          action: () => this.applyFolderRule(cat.path, 'force_container') },
      ];
      if (cat.rule_type) {
        items.push({ label: '恢复自动识别', icon: 'mdi-restore',
          action: () => this.clearFolderRule(cat.path) });
      }
      this.$root.showSheet(cat.display_name, items);
    },
    openUnitMenu(u) {
      const items = [
        { label: u.is_starred ? '取消收藏' : '收藏', icon: u.is_starred ? 'mdi-star-off' : 'mdi-star-outline',
          action: () => this.toggleStar(u) },
        { label: '重命名显示名', icon: 'mdi-rename-outline',
          action: () => this.renameUnit(u) },
        { label: '合并到其他单元…', icon: 'mdi-call-merge',
          action: () => this.openMergeSheet(u) },
        { label: '拆分为子单元', icon: 'mdi-call-split',
          action: () => this.splitUnit(u) },
      ];
      if (!u.is_loose) {
        items.push({ label: '拆分为分类目录（按子目录识别）', icon: 'mdi-folder-open-outline',
          action: () => this.applyFolderRule(u.path, 'force_container') });
      }
      if (u.rule_type) {
        items.push({ label: '恢复自动识别', icon: 'mdi-restore',
          action: () => this.clearFolderRule(u.path) });
      }
      items.push(
        { label: '移出媒体库（保留文件）', icon: 'mdi-eye-off-outline',
          action: () => this.excludeUnit(u) },
        { label: u.is_loose ? '删除本层散落文件' : '删除文件夹', icon: 'mdi-delete-outline', danger: true,
          action: () => this.deleteUnit(u) },
      );
      this.$root.showSheet(u.name, items);
    },
    async applyFolderRule(folderPath, ruleType) {
      const tip = ruleType === 'force_unit'
        ? '将该目录及其全部子目录锁定为同一个资源单元并重新扫描？'
        : '将该目录保持为分类目录（不再自动合并子目录）并重新扫描？';
      if (!confirm(tip)) return;
      try {
        const res = await api(this.serverUrl, '/api/units/folder-rules', {
          method: 'POST',
          body: JSON.stringify({ path: folderPath, rule_type: ruleType }),
        });
        if (this.$root.toast) this.$root.toast(res.message || '规则已保存');
        await this.refresh();
      } catch (e) {
        alert('设置目录规则失败: ' + e.message);
      }
    },
    async clearFolderRule(folderPath) {
      if (!confirm('恢复该目录为自动识别并重新扫描？')) return;
      try {
        const res = await api(this.serverUrl, '/api/units/folder-rules', {
          method: 'DELETE',
          body: JSON.stringify({ path: folderPath }),
        });
        if (this.$root.toast) this.$root.toast(res.message || '已恢复自动识别');
        await this.refresh();
      } catch (e) {
        alert('恢复自动识别失败: ' + e.message);
      }
    },
    openUnit(id) {
      const main = document.querySelector('.app-main');
      if (main) _unitsScrollTop = main.scrollTop;
      this.$router.push('/units/' + id);
    },
    toggleRoot(group) { group.open = !group.open; },
    coverUrl(fid) { return fid ? mediaUrl(this.serverUrl, '/api/files/' + fid + '/thumbnail') : ''; },
    onCoverLoad(id) {
      if (this.coverFailed[id]) delete this.coverFailed[id];
    },
    onCoverError(id) { this.coverFailed[id] = true; },
    formatSize(bytes) {
      if (!bytes) return '';
      const units = ['B', 'KB', 'MB', 'GB'];
      let i = 0; let size = bytes;
      while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
      return size.toFixed(i > 0 ? 1 : 0) + ' ' + units[i];
    },
    formatDate(iso) {
      if (!iso) return '';
      const d = new Date(iso);
      return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0');
    },
    async toggleStar(unit) {
      try {
        const ep = unit.is_starred ? 'unstar' : 'star';
        await api(this.serverUrl, '/api/units/' + unit.id + '/' + ep, { method: 'POST' });
        unit.is_starred = !unit.is_starred;
        // 强制触发 Vue 响应式更新
        const ri = this.roots.findIndex(g => g.units.includes(unit));
        if (ri >= 0) {
          const ui = this.roots[ri].units.indexOf(unit);
          if (ui >= 0) this.roots[ri].units[ui] = { ...unit };
        }
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
      } catch (e) { alert('操作失败: ' + e.message); }
    },

    /** 删除整个文件夹（资源单元）或散落文件：移至回收站 + 删库记录，与桌面端一致。 */
    async deleteUnit(unit) {
      let msg = unit.is_loose
        ? '确定仅将「' + unit.name + '」本层的 ' + (unit.file_count || 0) + ' 个散落文件移至回收站？\n\n（所有子文件夹将被完整保留）'
        : '确定将文件夹「' + unit.name + '」移至回收站？';
      if (!unit.is_loose && unit.file_count > 0) msg += '\n\n该文件夹包含 ' + unit.file_count + ' 个文件。';
      msg += '\n（文件进入系统回收站，可手动恢复）';
      if (!confirm(msg)) return;
      const drop = () => {
        for (const g of this.roots) g.units = g.units.filter(x => x.id !== unit.id);
        // 组内清空后整组消失，避免留下一个空标题
        this.roots = this.roots.filter(g => g.units.length > 0);
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
      };
      try {
        await api(this.serverUrl, '/api/units/' + unit.id, { method: 'DELETE' });
        drop();
      } catch (e) {
        showDeleteFallback(this.$root, [unit.id], e.message,
          (ids, mode) => api(this.serverUrl,
            '/api/units/' + ids[0] + '?mode=' + mode, { method: 'DELETE' }),
          drop);
      }
    },

    /** 管理类操作（Web 与桌面端同步）：改名 / 移出媒体库 */
    async renameUnit(unit) {
      const name = prompt('新的单元显示名（只改库里名字，不动磁盘目录）:', unit.name);
      if (name === null) return;
      const trimmed = name.trim();
      if (!trimmed) { alert('名称不能为空'); return; }
      try {
        await api(this.serverUrl, '/api/units/' + unit.id + '/rename', {
          method: 'POST', body: JSON.stringify({ name: trimmed }),
        });
        unit.name = trimmed;
        this.roots = this.roots.map(g => ({ ...g, units: [...g.units] }));
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
      } catch (e) { alert('重命名失败: ' + e.message); }
    },

    async excludeUnit(unit) {
      if (!confirm('将「' + unit.name + '」移出媒体库？\n\n磁盘文件不会删除，可在桌面端「已排除文件夹」里恢复。')) return;
      try {
        await api(this.serverUrl, '/api/units/' + unit.id + '/exclude', { method: 'POST' });
        for (const g of this.roots) g.units = g.units.filter(x => x.id !== unit.id);
        this.roots = this.roots.filter(g => g.units.length > 0);
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
      } catch (e) { alert('移出失败: ' + e.message); }
    },

    /** 合并：把当前单元并入用户选中的另一个单元（目标保留，当前变子目录） */
    openMergeSheet(unit) {
      const candidates = [];
      for (const g of this.roots) {
        for (const other of g.units) {
          if (other.id !== unit.id) candidates.push(other);
        }
      }
      if (candidates.length === 0) { alert('没有可合并的其他单元'); return; }
      const items = candidates.slice(0, 30).map(other => ({
        label: other.name,
        icon: 'mdi-folder-arrow-right-outline',
        action: () => this.mergeInto(unit, other),
      }));
      this.$root.showSheet('把「' + unit.name + '」并入…', items);
    },

    async mergeInto(child, parent) {
      if (!confirm('将「' + child.name + '」合并进「' + parent.name + '」？\n\n只合并媒体库记录，不移动磁盘文件；磁盘内容保持不变。')) return;
      try {
        const data = await api(this.serverUrl, '/api/units/merge', {
          method: 'POST',
          body: JSON.stringify({ parent_id: parent.id, child_ids: [child.id] }),
        });
        if (this.$root.toast) this.$root.toast(data.message || '合并完成');
        await this.refresh();
      } catch (e) { alert('合并失败: ' + e.message); }
    },

    async splitUnit(unit) {
      if (!confirm('把「' + unit.name + '」拆回按目录自动判定的子单元？')) return;
      try {
        const data = await api(this.serverUrl, '/api/units/' + unit.id + '/split', { method: 'POST' });
        if (this.$root.toast) this.$root.toast(data.message || '拆分完成');
        await this.refresh();
      } catch (e) { alert('拆分失败: ' + e.message); }
    },

    setSort(field) {
      if (this.sortBy === field) {
        if (this.sortOrder === 'desc') {
          this.sortBy = 'name';
          this.sortOrder = 'asc';
        } else {
          this.sortOrder = 'desc';
        }
      } else {
        this.sortBy = field;
        this.sortOrder = 'asc';
      }
      localStorage.setItem('unit_sort_by', this.sortBy);
      localStorage.setItem('unit_sort_order', this.sortOrder);
    },
    sortIcon(field) {
      if (this.sortBy !== field) return 'mdi-unfold-more-horizontal';
      return this.sortOrder === 'asc' ? 'mdi-sort-ascending' : 'mdi-sort-descending';
    },
    sortedUnits(units) {
      const arr = [...units];
      if (this.sortBy === 'size') {
        arr.sort((a, b) => {
          if (a.is_starred !== b.is_starred) return a.is_starred ? -1 : 1;
          return this.sortOrder === 'asc'
            ? (a.total_size || 0) - (b.total_size || 0) : (b.total_size || 0) - (a.total_size || 0);
        });
      } else if (this.sortBy === 'date') {
        arr.sort((a, b) => {
          if (a.is_starred !== b.is_starred) return a.is_starred ? -1 : 1;
          // 内容真实日期优先；旧数据无值时回退导入时间
          const da = a.content_modified_at || a.created_at || '';
          const db = b.content_modified_at || b.created_at || '';
          return this.sortOrder === 'asc' ? da.localeCompare(db) : db.localeCompare(da);
        });
      }
      return arr;
    },
    async refresh() {
      if (this.refreshing) return;
      this.refreshing = true;
      try {
        const data = await api(this.serverUrl, '/api/units');
        this.roots = _groupUnitsByRoot(data.units || [], this.roots);
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
        _treeCache = null;
        if (this.viewMode === 'tree') {
          await this.loadTree(true);
        }
      } catch(e) {
        // 刷新失败，保持当前数据
      } finally {
        this.refreshing = false;
      }
    },
    _bindScrollAndGestures() {
      // 双重 $nextTick 确保 DOM 布局完成后恢复滚动位置
      this.$nextTick(() => this.$nextTick(() => {
        if (this._unmounted) return;
        if (_unitsScrollTop > 0) {
          const target = _unitsScrollTop;
          _unitsScrollTop = 0;
          const main = document.querySelector('.app-main');
          if (main) {
            main.scrollTop = target;
            requestAnimationFrame(() => {
              if (!this._unmounted && main.scrollTop < target) main.scrollTop = target;
            });
          }
        }
      }));
      this.$nextTick(() => {
        if (this._unmounted) return;
        // 下拉刷新：竖直锁定 + 松手判定 + 跟手指示器（报告 §1 优化5 / §3 优化3）
        this._attachPTR();
        // 单击打开：touchend 直判，规避 iOS 10+ 忽略 user-scalable=no 造成的
        // 双击缩放歧义/点击延迟；位移、时长、多指三重过滤与滑动/长按不冲突
        if (!this._tapDestroy && this.$el) {
          this._tapDestroy = Gesture.attachFastTap(this.$el, {
            selector: '.unit-card',
            exclude: 'button, a, input, select, textarea',
            onTap: (el) => this.openUnit(parseInt(el.dataset.unitId, 10)),
          });
        }
      });
    },
  },
  async mounted() {
    this._unmounted = false;
    const hasCache = !this.loading && this.roots.length > 0;
    if (hasCache) {
      // 命中缓存：首帧即渲染完整列表，立即可滚动且不经历 loading-dots 高度坍塌（避免 iOS 滚动冻结）
      this._bindScrollAndGestures();
      if (this.viewMode === 'tree') {
        this.loadTree(true);
      }
      try {
        const data = await api(this.serverUrl, '/api/units');
        if (this._unmounted) return;
        this.roots = _groupUnitsByRoot(data.units || [], this.roots);
        _unitsCache = this.roots;
        _unitsCacheServer = this.serverUrl;
      } catch (e) {
        // 后台静默刷新失败时保留缓存列表
      }
      return;
    }

    this.$emit('loading', true);
    try {
      const data = await api(this.serverUrl, '/api/units');
      if (this._unmounted) return;
      this.roots = _groupUnitsByRoot(data.units || [], this.roots);
      _unitsCache = this.roots;
      _unitsCacheServer = this.serverUrl;
    } catch(e) {
      if (this._unmounted) return;
      this.roots = [];
    } finally {
      if (this._unmounted) return;
      this.loading = false;
      this.$emit('loading', false);
      if (this.viewMode === 'tree') {
        this.loadTree(true);
      }
      this._bindScrollAndGestures();
    }
  },
  beforeUnmount() {
    this._unmounted = true;
    if (this._ptrDestroy) { this._ptrDestroy(); this._ptrDestroy = null; }
    if (this._tapDestroy) { this._tapDestroy(); this._tapDestroy = null; }
  }
};

/* ========== Unit Files Page ========== */
const UnitFilesPage = {
  mixins: [PTRPageMixin],
  template: `
    <div class="page" style="padding:0 0 calc(var(--tab-height) + var(--safe-bottom) + 12px) 0">
      <div class="ptr-indicator" ref="ptr" :class="{ active: refreshing, ready: ptrReady }">
        <span class="mdi" :class="refreshing ? 'mdi-loading mdi-spin' : (ptrReady ? 'mdi-arrow-up' : 'mdi-arrow-down')"></span>
        {{ ptrText }}
      </div>
      <div v-if="loading" class="loading-dots" style="padding-top:40px"><span></span><span></span><span></span></div>
      <template v-else>
        <div class="feed-header">
          <h2>{{ unitName }}</h2>
          <div class="feed-header-actions">
            <span v-if="files.length" class="count">{{ filteredFiles.length }} / {{ files.length }} 个文件</span>
            <button type="button" class="sort-btn upload-btn" :disabled="uploading" @click="openUploadPicker">
              <span class="mdi" :class="uploading ? 'mdi-loading mdi-spin' : 'mdi-upload'"></span>
              {{ uploading ? '上传中…' : '上传文件' }}
            </button>
            <button class="sort-btn" :class="{ active: selectMode }" @click="toggleSelectMode">
              <span class="mdi" :class="selectMode ? 'mdi-close' : 'mdi-checkbox-multiple-marked-outline'"></span> {{ selectMode ? '取消' : '管理' }}
            </button>
            <button class="sort-btn" :class="{ active: sortBy === 'size' }" @click="setSort('size')">
              <span class="mdi" :class="sortIcon('size')"></span> 大小
            </button>
            <button class="sort-btn" :class="{ active: sortBy === 'date' }" @click="setSort('date')">
              <span class="mdi" :class="sortIcon('date')"></span> 日期
            </button>
          </div>
        </div>
        <input ref="uploadInput" class="upload-input" type="file" multiple hidden
          accept="image/*,video/*,.heic,.heif,.cr2,.nef,.arw,.dng,.orf,.rw2,.pef,.raf,.3fr,.x3f"
          @change="uploadFiles">
        <p v-if="uploadNotice" class="upload-result" role="status">{{ uploadNotice }}</p>
        <div v-if="files.length === 0" class="empty-state">
          <span class="mdi mdi-file-image-outline"></span>
          <p>该单元暂无媒体文件</p>
        </div>
        <template v-else>
        <div class="search-bar" v-if="files.length > 0">
          <span class="mdi mdi-magnify"></span>
          <input v-model="searchQuery" type="text" placeholder="搜索文件名..." class="search-input">
          <button v-if="searchQuery" class="search-clear" @click="searchQuery = ''"><span class="mdi mdi-close"></span></button>
        </div>
        <div class="subdir-filter-bar" v-if="subDirs.length >= 2">
          <button type="button" class="subdir-chip" :class="{ active: activeSubdir === null }"
            data-subdir="__all__" @click="selectSubdir(null)">
            全部 ({{ files.length }})
          </button>
          <button type="button" v-for="sd in subDirs" :key="sd.key" class="subdir-chip"
            :class="{ active: activeSubdir === sd.key }"
            :data-subdir="sd.key" @click="selectSubdir(sd.key)">
            {{ sd.label }} ({{ sd.count }})
          </button>
        </div>
        <div class="tag-filter-bar" v-if="allTags.length > 0">
          <button v-for="t in allTags" :key="t.id" class="tag-chip"
            :class="{ active: activeTagIds.includes(t.id) }"
            @click="toggleTag(t.id)"
            :style="activeTagIds.includes(t.id) ? { background: t.color || '#888', borderColor: t.color || '#888' } : {}">
            {{ t.name }}
          </button>
        </div>
        <div class="feed-grid">
          <div v-for="f in visibleFiles" :key="f.id" class="feed-item"
            :class="{ selected: selectMode && selectedIds.has(f.id) }"
            :data-file-id="f.id">
            <div class="thumb-wrap">
              <img :src="thumbUrl(f.id)" loading="lazy" decoding="async"
                @load="onImgLoad(f.id)" @error="onImgError($event, f.id)"
                :alt="f.filename"
                :class="{ loaded: loaded.has(f.id) }">
              <span v-if="!loaded.has(f.id)" class="fallback-icon">
                <span class="mdi" :class="f.media_type === 'video' ? 'mdi-filmstrip-box-multiple' : 'mdi-file-image-outline'"></span>
              </span>
              <span v-if="f.media_type === 'video'" class="vid-badge"><span class="mdi mdi-play"></span></span>
              <span v-if="f.media_type === 'video' && f.duration_ms" class="dur-badge">{{ fmtDuration(f.duration_ms) }}</span>
              <span v-if="selectMode" class="select-mark">
                <span class="mdi" :class="selectedIds.has(f.id) ? 'mdi-check-circle' : 'mdi-circle-outline'"></span>
              </span>
            </div>
            <div class="file-info">
              <div class="info-row">
                <div class="info-text">
                  <div class="name">{{ f.filename }}</div>
                  <div class="meta">{{ formatSize(f.size_bytes) }}</div>
                </div>
                <button v-if="!selectMode" class="card-more" @click.stop="$root.showSheet(f.filename, [
                  { label: '设为单元封面', icon: 'mdi-image-outline',
                    action: () => setAsCover(f) },
                  { label: '管理标签', icon: 'mdi-tag-multiple-outline',
                    action: () => manageFileTags(f) },
                  { label: '多选管理', icon: 'mdi-checkbox-multiple-marked-outline',
                    action: () => enterSelectMode(f.id) },
                  { label: '删除文件', icon: 'mdi-delete-outline', danger: true,
                    action: () => deleteFile(f) }
                ])" title="更多操作"><span class="mdi mdi-dots-horizontal"></span></button>
              </div>
            </div>
          </div>
        </div>
        <div v-if="hasMoreFiles" class="load-more-bar" ref="loadMoreSentinel">
          <button type="button" class="btn btn-secondary load-more-btn" @click="loadMoreFiles">
            加载更多（还有 {{ sortedFiles.length - visibleFiles.length }} 个）
          </button>
        </div>
        </template>
      </template>

      <!-- 多选操作栏（仅选择模式下出现）；spacer 让最后一个卡片不被浮层遮住 -->
      <div v-if="selectMode" class="select-bar-spacer"></div>
      <div v-if="selectMode" class="select-bar">
        <button class="select-bar-btn" @click="toggleSelectAll">
          <span class="mdi" :class="allSelected ? 'mdi-checkbox-blank-outline' : 'mdi-checkbox-multiple-marked-outline'"></span>
          {{ allSelected ? '取消全选' : '全选' }}
        </button>
        <span class="select-bar-count">已选 {{ selectedIds.size }}</span>
        <button class="select-bar-btn danger" :disabled="selectedIds.size === 0 || deleting" @click="deleteSelected">
          <span class="mdi" :class="deleting ? 'mdi-loading mdi-spin' : 'mdi-delete-outline'"></span>
          删除
        </button>
      </div>
      <div v-if="tagFile" class="pin-dialog-overlay" @click.self="closeFileTags" @keydown.esc.prevent.stop="closeFileTags">
        <div ref="tagDialog" class="pin-dialog file-tags-dialog" role="dialog" aria-modal="true"
          aria-labelledby="file-tags-title" tabindex="-1" @keydown.tab="trapTagFocus">
          <h3 id="file-tags-title">管理标签</h3>
          <p class="file-tags-name">{{ tagFile.filename }}</p>
          <div v-if="allTags.length" class="file-tags-list">
            <label v-for="tag in allTags" :key="tag.id" class="file-tag-option">
              <input type="checkbox" v-model="draftTagIds" :value="tag.id" :disabled="tagsSaving">
              <span class="tag-dot" :style="{ background: tag.color || 'var(--accent)' }"></span>
              <span>{{ tag.name }}</span>
            </label>
          </div>
          <p v-else class="file-tags-empty">还没有标签，可在设置中创建。</p>
          <p v-if="tagError" class="file-tags-error" role="alert">{{ tagError }}</p>
          <div class="pin-actions">
            <button class="btn btn-secondary" @click="closeFileTags" :disabled="tagsSaving">取消</button>
            <button class="btn btn-primary" @click="saveFileTags" :disabled="tagsSaving || !allTags.length">{{ tagsSaving ? '保存中…' : '保存' }}</button>
          </div>
        </div>
      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() { return {
    loading: true, unitName: '', files: [], loaded: new Set(), errored: new Set(),
    subDirs: [], activeSubdir: null, renderLimit: 120,
    sortBy: localStorage.getItem('file_sort_by') || 'name',
    sortOrder: localStorage.getItem('file_sort_order') || 'asc',
    searchQuery: '',
    refreshing: false,
    allTags: [],
    activeTagIds: [],
    tagMapping: {},
    tagFile: null, draftTagIds: [], tagsSaving: false, tagError: '',
    // 文件管理（多选删除）
    selectMode: false,
    selectedIds: new Set(),
    deleting: false,
    uploading: false,
    uploadNotice: '',
  }},
  computed: {
    allSelected() {
      return this.sortedFiles.length > 0
        && this.sortedFiles.every(f => this.selectedIds.has(f.id));
    },
    filteredFiles() {
      let result = this.files;
      if (this.activeSubdir !== null) {
        result = result.filter(f => (f.sub_dir || '') === this.activeSubdir);
      }
      if (this.searchQuery) {
        const q = this.searchQuery.toLowerCase();
        result = result.filter(f => f.filename.toLowerCase().includes(q));
      }
      if (this.activeTagIds.length > 0) {
        result = result.filter(f => {
          const ftags = this.tagMapping[f.id] || [];
          return this.activeTagIds.every(tid => ftags.includes(tid));
        });
      }
      return result;
    },
    sortedFiles() {
      const arr = [...this.filteredFiles];
      if (this.sortBy === 'size') {
        arr.sort((a, b) => this.sortOrder === 'asc'
          ? (a.size_bytes || 0) - (b.size_bytes || 0) : (b.size_bytes || 0) - (a.size_bytes || 0));
      } else if (this.sortBy === 'date') {
        arr.sort((a, b) => {
          const da = a.created_at || '', db = b.created_at || '';
          return this.sortOrder === 'asc' ? da.localeCompare(db) : db.localeCompare(da);
        });
      }
      return arr;
    },
    visibleFiles() {
      return this.sortedFiles.slice(0, this.renderLimit);
    },
    hasMoreFiles() {
      return this.sortedFiles.length > this.visibleFiles.length;
    },
  },
  watch: {
    searchQuery() { this.renderLimit = 120; },
    activeSubdir() { this.renderLimit = 120; },
    sortBy() { this.renderLimit = 120; },
    sortOrder() { this.renderLimit = 120; },
    '$route.params.id'(newId, oldId) {
      if (!newId || newId === oldId) return;
      this.activeSubdir = null;
      this.searchQuery = '';
      this.activeTagIds = [];
      this.uploadNotice = '';
      this.renderLimit = 120;
      this.loading = true;
      this.loadFiles(newId).catch(() => { this.files = []; }).finally(() => {
        if (!this._unmounted) this.loading = false;
      });
    },
  },
  methods: {
    openUploadPicker() {
      if (this.uploading || !this.$refs.uploadInput) return;
      this.$refs.uploadInput.value = '';
      this.$refs.uploadInput.click();
    },
    async uploadFiles(event) {
      const picked = Array.from((event.target && event.target.files) || []);
      if (!picked.length || this.uploading) return;
      const form = new FormData();
      picked.forEach(file => form.append('files', file, file.name));
      form.append('sub_dir', this.activeSubdir === null ? '' : this.activeSubdir);
      this.uploading = true;
      this.uploadNotice = '';
      try {
        const id = this.$route.params.id;
        const result = await api(this.serverUrl, '/api/units/' + id + '/files/upload', {
          method: 'POST', body: form,
        });
        const failed = Array.isArray(result.failed) ? result.failed : [];
        this.uploadNotice = '已上传 ' + (result.uploaded || 0) + ' 个文件'
          + (failed.length ? '，失败 ' + failed.length + ' 个：'
            + failed.map(item => item.filename + '（' + item.reason + '）').join('、') : '');
        try {
          await this.loadFiles(id);
        } catch (e) {
          this.uploadNotice += '，列表刷新失败：' + (e.message || '请求失败');
        }
      } catch (e) {
        this.uploadNotice = '上传失败：' + (e.message || '请求失败');
      } finally {
        this.uploading = false;
        if (event.target) event.target.value = '';
      }
    },
    /* ---- 文件管理：删除（移至回收站，与桌面端一致） ---- */

    /** 删除单个文件（移至回收站）。方法名不能带下划线前缀：
     *  Vue 3 渲染代理不暴露 `_` 开头的 key，模板里会抛 ReferenceError。 */
    async deleteFile(file) {
      if (!confirm('确定将「' + file.filename + '」移至回收站？\n（文件进入系统回收站，可手动恢复）')) return;
      try {
        await api(this.serverUrl, '/api/files/' + file.id, { method: 'DELETE' });
        this.afterDelete([file.id]);
      } catch (e) {
        showDeleteFallback(this.$root, [file.id], e.message,
          (ids, mode) => api(this.serverUrl,
            '/api/files/' + ids[0] + '?mode=' + mode, { method: 'DELETE' }),
          (done) => this.afterDelete(done));
      }
    },

    enterSelectMode(fileId) {
      this.selectMode = true;
      if (fileId != null) this.selectedIds.add(fileId);
    },

    toggleSelectMode() {
      this.selectMode = !this.selectMode;
      if (!this.selectMode) this.selectedIds.clear();
    },

    toggleSelect(file) {
      if (this.selectedIds.has(file.id)) this.selectedIds.delete(file.id);
      else this.selectedIds.add(file.id);
    },

    toggleSelectAll() {
      if (this.allSelected) this.selectedIds.clear();
      else this.sortedFiles.forEach(f => this.selectedIds.add(f.id));
    },

    /** 删除成功后的本地状态收敛：列表、勾选、选择模式一起更新。 */
    afterDelete(ids) {
      const done = new Set(ids || []);
      this.files = this.files.filter(f => !done.has(f.id));
      done.forEach(id => this.selectedIds.delete(id));
      if (this.selectedIds.size === 0) this.selectMode = false;
    },

    /** 批量删除请求（mode 由调用方决定：trash / delete / record）。 */
    sendBatchDelete(ids, mode) {
      return api(this.serverUrl, '/api/files/batch-delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file_ids: ids, mode: mode }),
      });
    },

    /** 批量删除选中文件（服务端逐条返回成功/失败，成功项立即从列表移除）。
     *  回收站不可用时不是"报个错就完"，而是给出永久删除 / 仅移除记录的出路。 */
    async deleteSelected() {
      const ids = Array.from(this.selectedIds);
      if (!ids.length) return;
      const label = ids.length === 1 ? '该文件' : '选中的 ' + ids.length + ' 个文件';
      if (!confirm('确定将' + label + '移至回收站？\n（文件进入系统回收站，可手动恢复）')) return;
      this.deleting = true;
      try {
        const res = await this.sendBatchDelete(ids, 'trash');
        this.afterDelete(res.deleted || []);
        const failed = res.failed || [];
        if (failed.length) {
          showDeleteFallback(
            this.$root, failed.map(x => x.file_id), failed[0].reason,
            (fids, mode) => this.sendBatchDelete(fids, mode),
            (done) => this.afterDelete(done));
        }
      } catch (e) {
        showDeleteFallback(this.$root, ids, e.message,
          (fids, mode) => this.sendBatchDelete(fids, mode),
          (done) => this.afterDelete(done));
      } finally {
        this.deleting = false;
      }
    },

    thumbUrl(id) { return mediaUrl(this.serverUrl, '/api/files/' + id + '/thumbnail'); },
    onImgLoad(id) { this.loaded.add(id); },
    onImgError(e, id) { this.errored.add(id); },
    formatSize(bytes) {
      if (!bytes) return '';
      const units = ['B', 'KB', 'MB', 'GB'];
      let i = 0; let size = bytes;
      while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
      return size.toFixed(i > 0 ? 1 : 0) + ' ' + units[i];
    },
    fmtDuration(ms) {
      if (!ms || ms <= 0) return '';
      const totalSec = Math.floor(ms / 1000);
      const min = Math.floor(totalSec / 60);
      const sec = totalSec % 60;
      return min + ':' + (sec < 10 ? '0' : '') + sec;
    },
    preview(file) {
      const main = document.querySelector('.app-main');
      if (main) _fileScrollTop = main.scrollTop;
      _fileScrollAnchor = file.id;  // 锚定文件 ID，优先于像素值恢复
      // 使用排序后的列表，确保预览中左右滑动顺序与文件夹排序一致
      const sorted = this.sortedFiles;
      const idx = sorted.indexOf(file);
      this.$router.push({
        path: '/preview/' + file.id,
        state: { files: JSON.parse(JSON.stringify(sorted)), fileIndex: idx },
      });
    },
    async setAsCover(f) {
      const uid = this.$route.params.id;
      try {
        await api(this.serverUrl, '/api/units/' + uid + '/cover', {
          method: 'POST', body: JSON.stringify({ file_id: f.id }),
        });
        if (this.$root.toast) this.$root.toast('已设为单元封面');
        else alert('已设为单元封面');
      } catch (e) { alert('设置封面失败: ' + e.message); }
    },

    manageFileTags(file) {
      this.tagFile = file;
      this.draftTagIds = [...(this.tagMapping[file.id] || [])];
      this.tagError = '';
      this.$nextTick(() => {
        const dialog = this.$refs.tagDialog;
        if (dialog) (dialog.querySelector('input, button') || dialog).focus();
      });
    },
    closeFileTags() {
      if (this.tagsSaving) return;
      const fileId = this.tagFile && this.tagFile.id;
      this.tagFile = null;
      this.$nextTick(() => {
        const button = this.$el.querySelector('[data-file-id="' + fileId + '"] .card-more');
        if (button) button.focus();
      });
    },
    trapTagFocus(event) {
      const controls = [...this.$refs.tagDialog.querySelectorAll('input:not(:disabled), button:not(:disabled)')];
      if (!controls.length) { event.preventDefault(); return; }
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault(); first.focus();
      }
    },
    async saveFileTags() {
      if (!this.tagFile || this.tagsSaving) return;
      const fileId = this.tagFile.id;
      const tagIds = [...this.draftTagIds];
      this.tagsSaving = true;
      this.tagError = '';
      try {
        await api(this.serverUrl, '/api/tags/by-file/' + fileId, {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(tagIds),
        });
        this.tagMapping[fileId] = tagIds;
        this.tagsSaving = false;
        this.closeFileTags();
      } catch (e) { this.tagError = '更新标签失败: ' + e.message; }
      finally { this.tagsSaving = false; }
    },

    setSort(field) {
      if (this.sortBy === field) {
        if (this.sortOrder === 'desc') {
          // 第三下：回到默认（名称排序）
          this.sortBy = 'name';
          this.sortOrder = 'asc';
        } else {
          this.sortOrder = 'desc';
        }
      } else {
        this.sortBy = field;
        this.sortOrder = 'asc';
      }
      localStorage.setItem('file_sort_by', this.sortBy);
      localStorage.setItem('file_sort_order', this.sortOrder);
    },
    sortIcon(field) {
      if (this.sortBy !== field) return 'mdi-unfold-more-horizontal';
      return this.sortOrder === 'asc' ? 'mdi-sort-ascending' : 'mdi-sort-descending';
    },
    selectSubdir(key) {
      this.activeSubdir = key;
      this.renderLimit = 120;
    },
    loadMoreFiles() {
      this.renderLimit += 120;
    },
    toggleTag(tagId) {
      const idx = this.activeTagIds.indexOf(tagId);
      if (idx >= 0) this.activeTagIds.splice(idx, 1);
      else this.activeTagIds.push(tagId);
      this.renderLimit = 120;
    },
    async refresh() {
      if (this.refreshing) return;
      this.refreshing = true;
      try {
        const id = this.$route.params.id;
        await this.loadFiles(id);
      } catch(e) {
        // refresh failed
      } finally {
        this.refreshing = false;
      }
    },
    async loadFiles(id) {
      const [data, tagsData, mapData] = await Promise.all([
        api(this.serverUrl, '/api/units/' + id + '/files'),
        api(this.serverUrl, '/api/tags'),
        api(this.serverUrl, '/api/tags/mapped-files?unit_id=' + encodeURIComponent(id)),
      ]);
      this.unitName = data.unit_name || '';
      this.files = data.files || [];
      this.subDirs = Array.isArray(data.sub_dirs) ? data.sub_dirs : [];
      if (this.activeSubdir !== null && !this.subDirs.some(s => s.key === this.activeSubdir)) {
        this.activeSubdir = null;
      }
      this.allTags = tagsData.tags || [];
      this.tagMapping = Object.fromEntries(Object.entries(mapData.mappings || {})
        .map(([id, tags]) => [id, tags.map(tag => tag.id)]));
      this.activeTagIds = this.activeTagIds.filter(id => this.allTags.some(tag => tag.id === id));
    },
  },
  async mounted() {
    this._unmounted = false;
    if (!_fileScrollAnchor && _fileScrollTop === 0) {
      const main = document.querySelector('.app-main');
      if (main) main.scrollTop = 0;
    }
    this.$emit('loading', true);
    try {
      const id = this.$route.params.id;
      await this.loadFiles(id);
    } catch(e) {
      if (this._unmounted) return;
      this.files = [];
    } finally {
      if (this._unmounted) return;
      this.loading = false;
      this.$emit('loading', false);
      // 恢复滚动位置：优先用文件 id 锚定，降级用像素值
      this.$nextTick(() => this.$nextTick(() => {
        if (this._unmounted) return;
        _restoreFileScroll();
      }));
      this.$nextTick(() => {
        if (this._unmounted) return;
        if (this.hasMoreFiles && typeof IntersectionObserver !== 'undefined') {
          this._moreObserver = new IntersectionObserver((entries) => {
            if (entries.some(e => e.isIntersecting) && this.hasMoreFiles) {
              this.loadMoreFiles();
            }
          }, { rootMargin: '200px' });
          const sentinel = this.$refs.loadMoreSentinel;
          if (sentinel) this._moreObserver.observe(sentinel);
        }
        // 下拉刷新：竖直锁定 + 松手判定 + 跟手指示器（报告 §1 优化5 / §3 优化3）
        this._attachPTR();
        // 单击打开预览：同 UnitsPage 的 fast-tap 范式（touchend 直判，
        // 与滚动/长按/多指互斥；卡片内 card-more 按钮走原生 click）
        this._tapDestroy = Gesture.attachFastTap(this.$el, {
          selector: '.feed-item',
          exclude: 'button, a, input, select, textarea',
          onTap: (el) => {
            const id = parseInt(el.dataset.fileId, 10);
            // 选择模式下点击 = 勾选/取消，不再进入预览
            if (this.selectMode) {
              const picked = this.files.find((x) => x.id === id);
              if (picked) this.toggleSelect(picked);
              return;
            }
            const f = this.sortedFiles.find((x) => x.id === id);
            if (f) this.preview(f);
          },
        });
      });
    }
  },
  beforeUnmount() {
    this._unmounted = true;
    if (this._moreObserver) { this._moreObserver.disconnect(); this._moreObserver = null; }
    if (this._ptrDestroy) { this._ptrDestroy(); this._ptrDestroy = null; }
    if (this._tapDestroy) { this._tapDestroy(); this._tapDestroy = null; }
    this.selectMode = false;
    this.selectedIds.clear();
  }
};

/* ========== Preview Page ========== */
/* 浏览器通常无法原生解码的容器：命中后走服务端按需转码（MKV/AVI 等）。 */
const UNSUPPORTED_VIDEO_EXTS = [
  'mkv', 'avi', 'flv', 'ts', 'mts', 'm2ts', 'vob', 'mpg', 'mpeg', 'wmv', 'asf', 'rmvb', 'rm', 'ogv',
];
let _webmSupported = null;
function _browserSupportsWebm() {
  if (_webmSupported !== null) return _webmSupported;
  try {
    const v = document.createElement('video');
    _webmSupported = !!(v && v.canPlayType && (
      v.canPlayType('video/webm; codecs="vp9"') || v.canPlayType('video/webm; codecs="vp8"')
    ));
  } catch (e) {
    _webmSupported = false;
  }
  return _webmSupported;
}
function _isUnsupportedVideoExt(ext) {
  if (!ext) return false;
  if (UNSUPPORTED_VIDEO_EXTS.includes(ext)) return true;
  if (ext === 'webm') return !_browserSupportsWebm();
  return false;
}
const PreviewPage = {
  template: `
    <div class="preview-overlay" :class="{ 'can-rotate': pageFullscreen && landscapeVideo }"
      @contextmenu.prevent @gesturestart.prevent @gesturechange.prevent>
      <!-- 背景层：下滑退出拖动中随进度渐变透明，透出列表页（报告 §6 G_CLOSE / demo 范式） -->
      <div class="preview-backdrop" ref="backdrop"></div>
      <div class="preview-frame">
      <div class="preview-sheet" ref="sheet">
      <div class="preview-top">
        <button class="preview-back" @click="goBack"><span class="mdi mdi-arrow-left"></span></button>
        <span style="font-size:14px;color:rgba(255,255,255,.7);margin-left:8px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ filename }}</span>
      </div>
      <div class="preview-content" ref="content">
        <template v-if="mediaType === 'image'">
          <img ref="mediaEl" :src="streamUrl" :alt="filename"
            class="gesture-follow" :class="{ dragging: navSwiping, zoomed: zoomed }">
          <div class="image-nav-hint" v-if="fileList.length > 1">
            <span class="mdi mdi-chevron-left" @click.stop="navigateToFile(fileIndex - 1)"></span>
            <span class="pos">{{ fileIndex + 1 }} / {{ fileList.length }}</span>
            <span class="mdi mdi-chevron-right" @click.stop="navigateToFile(fileIndex + 1)"></span>
          </div>
          <div class="gesture-zone"></div>
        </template>
        <template v-else-if="mediaType === 'video'">
          <video ref="videoEl" preload="metadata" playsinline webkit-playsinline
            @timeupdate="onTimeUpdate" @loadedmetadata="onMeta" @resize="onVideoResize"
            @emptied="landscapeVideo = false"
            @play="onPlay" @pause="onPause" @ended="onPause"
            @waiting="onWaiting" @canplay="buffering = false" @playing="buffering = false"
            @error="onVideoError"
            @click.stop @contextmenu.prevent :src="streamUrl" :poster="posterUrl"
  class="gesture-follow" :class="{ dragging: navSwiping }"></video>

          <!-- 加载/缓冲/失败反馈：旧版黑屏且无任何提示，用户以为卡死 -->
          <div v-if="formatWarning && !transcoding" class="format-warning">
            <span class="mdi mdi-information-outline"></span> {{ formatWarning }}
          </div>
          <!-- 转码进度：MKV/AVI 等浏览器不支持的容器由服务端按需转成 MP4 -->
          <div class="video-status transcode" v-if="mediaType === 'video' && transcoding">
            <span class="mdi mdi-filmstrip-box-multiple"></span>
            <p>{{ transcodeMessage || '正在转码为可播放格式…' }}</p>
            <div class="transcode-bar"><span :style="{ width: transcodeProgress + '%' }"></span></div>
            <small>{{ transcodeProgress }}% · 首次播放需要一点时间，之后会直接使用缓存</small>
          </div>
          <div class="video-status" v-if="!transcoding && buffering && !videoError" role="status">
            <span class="mdi mdi-loading mdi-spin"></span>
            <span>缓冲中…</span>
          </div>
          <div class="video-status error" v-if="mediaType === 'video' && !transcoding && videoError">
            <span class="mdi mdi-alert-circle-outline"></span>
            <p>{{ videoError }}</p>
            <div class="transcode-actions">
              <button class="video-retry" @click.stop="retryVideo">重试</button>
              <button class="video-retry" v-if="!videoTranscoded" @click.stop="startTranscode(true)">转码后播放</button>
            </div>
          </div>

          <!-- Gesture Zone：触摸事件由 js-gesture 引擎在 mounted 统一接管（报告 §6） -->
          <div class="gesture-zone" :class="{ 'seek-active': gestureSwiping }"></div>

          <!-- Gesture Feedback：外层跟随手指，内层 bubble 负责 scale 入场（报告 §3 优化1） -->
          <div class="gesture-feedback" ref="feedback" :class="{ show: gestureShowFeedback, preview: gesturePreview }">
            <div class="bubble">
              <span v-if="gestureSwiping" class="icon mdi" :class="gestureSeekDir > 0 ? 'mdi-fast-forward' : 'mdi-rewind'"></span>
              <span v-else-if="gestureSide === 'right'" class="icon mdi mdi-fast-forward"></span>
              <span v-else-if="gestureSide === 'left'" class="icon mdi mdi-rewind"></span>
              <span v-if="gestureSwiping" class="label">{{ gestureSeekLabel }}</span>
              <span v-else-if="gestureSide" class="label">{{ gestureSide === 'right' ? '2x 快进' : '2x 快退' }}</span>
            </div>
          </div>

          <!-- Speed Menu -->
          <div v-if="speedMenuOpen" class="speed-menu">
            <button v-for="r in speedOptions" :key="r" :class="{ active: playbackRate === r }" @click.stop="setSpeed(r)">{{ r }}x</button>
          </div>

          <!-- Quality Menu：播放器内直接选画质；进入时的默认值来自「设置 → 播放与预览」 -->
          <div v-if="qualityMenuOpen" class="speed-menu quality-menu">
            <button v-for="opt in qualityChoices" :key="opt.value"
                    :class="{ active: opt.current }"
                    @click.stop="setQuality(opt.value)">{{ opt.label }}</button>
          </div>

          <!-- Controls Bar -->
          <div class="controls-bar" :class="{ hidden: controlsHidden && playing }" @click.stop @touchstart="keepControlsVisible">
            <button class="ctrl-btn" :aria-label="playing ? '暂停' : '播放'" @click="togglePlay">
              <span class="mdi" :class="playing ? 'mdi-pause' : 'mdi-play'"></span>
            </button>
            <span class="time">{{ fmtTime(currentTime) }}</span>
            <div class="progress-wrap" :class="{ dragging: seeking }"
              @click="onSeek"
              @touchstart.prevent="onSeekStart" @touchmove.prevent="onSeekMove" @touchend="onSeekEnd"
              @mousedown.prevent="onSeekMouseDown">
              <div class="progress-track">
                <div class="progress-fill" :style="{ width: progressPct + '%' }">
                  <div class="progress-thumb"></div>
                </div>
              </div>
              <!-- 仅拖拽中显示的预览时间（修复常驻第三个时间数字问题） -->
              <div class="progress-seek-hint" v-if="seeking" :style="{ left: seekHintPct + '%' }">{{ fmtTime(seekHintTime) }}</div>
            </div>
            <span class="time dur">{{ fmtTime(duration) }}</span>
            <button class="ctrl-btn ctrl-btn-text" @click.stop="toggleQualityMenu" title="播放画质">
              <span class="speed-text">{{ qualityLabel }}</span>
            </button>
            <button class="ctrl-btn ctrl-btn-text" @click.stop="toggleSpeedMenu">
              <span class="speed-text">{{ playbackRate }}x</span>
            </button>
            <button class="ctrl-btn" :aria-label="fullscreenActive ? '退出全屏' : '全屏'" @click="toggleFullscreen">
              <span class="mdi" :class="fullscreenActive ? 'mdi-fullscreen-exit' : 'mdi-fullscreen'"></span>
            </button>
          </div>
        </template>

          <!-- Navigation feedback toast -->
          <div class="nav-feedback" :class="{ show: !!navigateFeedback }">{{ navigateFeedback }}</div>

      </div>
      </div>
      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() {
    return {
      filename: '', mediaType: 'image', streamUrl: '',
      fileList: [], fileIndex: -1,
      // Video state
      playing: false, currentTime: 0, duration: 0, progressPct: 0,
      playbackRate: 1, speedMenuOpen: false, controlsHidden: false,
      hideTimer: null, speedOptions: [0.5, 1, 1.25, 1.5, 2],
      // 手势离散状态（连续变换由引擎回调直写 style，报告 §6 规则6）
      gestureSide: '', gestureSwiping: false,
      gestureSeekDir: 0, gestureSeekLabel: '',
      gestureShowFeedback: false, gesturePreview: false,
      // 双击（单击立即执行 + 双击回退控制条，报告 §1 优化2）
      lastTapTime: 0, preTapControlsHidden: false,
      // Seek state
      seeking: false, seekHintPct: 0, seekHintTime: 0,
      // Navigation swipe state
      navigateFeedback: '',
      navigateFeedbackTimer: null,
      posterUrl: '',
      buffering: false, videoError: '',
      pageFullscreen: false, nativeFullscreen: false, landscapeVideo: false,
      transcoding: false, transcodeProgress: 0, transcodeMessage: '',
      transcodeTimer: null, videoTranscoded: false,
      _transcodeStarting: false,
      // 播放画质：默认值来自「设置 → 播放与预览」，播放器内可临时切换。
      // 切换只影响本次播放，不写回设置（设置页才是持久化入口）。
      // activeQuality=null 表示当前播的是原文件（未转码）。
      transcodeQuality: 1080, activeQuality: null, qualityMenuOpen: false,
      transcodeHeightOptions: [0, 480, 720, 1080, 1440, 2160],
      _navigating: false,
      navSwiping: false,
      zoomed: false,
    };
  },
  computed: {
    fullscreenActive() { return this.pageFullscreen || this.nativeFullscreen; },
    videoEl() { return this.$refs.videoEl; },
    /** 浏览器原生不支持的容器：自动转码；这里只解释当前状态 */
    formatWarning() {
      const ext = this.videoExt;
      if (this.videoTranscoded) return '';
      if (!ext || !_isUnsupportedVideoExt(ext)) return '';
      return '该格式（.' + ext + '）浏览器无法直接播放，正在转码为 MP4。';
    },
    videoExt() {
      const m = /\.([a-z0-9]+)(?:\?.*)?$/i.exec(this.filename || '');
      return m ? m[1].toLowerCase() : '';
    },
    /** 当前生效的画质（0=原画）。转码进行中时就是本次请求的目标画质，
     *  转码完成后才由 activeQuality 反映"实际在播的流"。 */
    qualityCurrent() {
      if (this.transcoding) return Number(this.transcodeQuality) || 0;
      return this.activeQuality === null || this.activeQuality === undefined
        ? 0 : Number(this.activeQuality) || 0;
    },
    qualityChoices() {
      const current = this.qualityCurrent;
      return (this.transcodeHeightOptions || []).map((v) => ({
        value: v, label: this._qualityLabel(v), current: Number(v) === current,
      }));
    },
    qualityLabel() {
      return this._qualityLabel(this.qualityCurrent);
    },
  },
  methods: {
    goBack() {
      // Clear history state so fresh load doesn't retain stale file list
      if (history.state && history.state.files) {
        history.replaceState(null, '');
      }
      this.$router.back();
    },
    /* ---- Tap / Double-tap ----
     * 报告 §1 优化2：单击立即执行（消除 350ms 延迟与 startHideTimer 竞态，
     * 修复"单击无法呼出控制条"）；双击窗口内第二击先还原控制条再执行双击动作，
     * 净效果 = 播放切换 + 控制条复位。 */
    _handleTap() {
      const now = Date.now();
      if (now - this.lastTapTime < G_TOKENS.TAP_WINDOW) {
        this.lastTapTime = 0;
        this.controlsHidden = this.preTapControlsHidden; // 回退第一次单击的效果
        this.onDoubleTap();
        return;
      }
      this.preTapControlsHidden = this.controlsHidden;
      this.lastTapTime = now;
      this.onSingleTap();
    },
    onSingleTap() {
      if (this.mediaType === 'video') {
        this.controlsHidden = !this.controlsHidden;
        this.speedMenuOpen = false;
        this.qualityMenuOpen = false;
        // 显示且正在播放才启动自动隐藏；隐藏即取消计时（报告 §1 优化2）
        if (!this.controlsHidden && this.playing) this.startHideTimer();
        else if (this.controlsHidden && this.hideTimer) { clearTimeout(this.hideTimer); this.hideTimer = null; }
      }
    },
    onDoubleTap() {
      if (this.mediaType === 'image') { this._toggleImageZoom(); }
      else if (this.mediaType === 'video') { this.togglePlay(); }
    },
    /* ---- Image Zoom（双击 + 捏合，报告 §1 修复1）----
     * 缩放状态统一存于 _zoom {scale,x,y}，双击与捏合共用一套状态与复位逻辑；
     * 平移范围按 显示尺寸×(s−1)/2 夹紧；连续变换直写 style（报告 §6 规则6） */
    _setZoom(scale, x, y, animate) {
      const el = this._mediaEl(); if (!el) return;
      const T = G_TOKENS;
      const s = Math.max(1, Math.min(T.ZOOM_PINCH_MAX, scale));
      const maxX = el.clientWidth * (s - 1) / 2;
      const maxY = el.clientHeight * (s - 1) / 2;
      this._zoom = {
        scale: s,
        x: Math.max(-maxX, Math.min(maxX, x)),
        y: Math.max(-maxY, Math.min(maxY, y)),
      };
      this.zoomed = s > 1.05;
      if (animate) {
        el.style.transition = 'transform ' + T.SPRING_MS + 'ms ' + T.SPRING_EASE;
        this._zoomAnim = (this._zoomAnim || 0) + 1;
        const token = this._zoomAnim;
        setTimeout(() => {
          // 手势进行中不打断（避免恢复 class 过渡导致后续跟手卡顿）
          if (token === this._zoomAnim && !this._pinch && this._mode !== 'pan') {
            el.style.transition = '';
          }
        }, T.SPRING_MS + 40);
      } else {
        el.style.transition = 'none';
      }
      el.style.transform = 'translate(' + this._zoom.x.toFixed(1) + 'px,' +
        this._zoom.y.toFixed(1) + 'px) scale(' + s.toFixed(4) + ')';
    },
    _resetZoom() {
      this._zoom = { scale: 1, x: 0, y: 0 };
      this.zoomed = false;
      this._pinch = null;
      this.$nextTick(() => {
        const el = this._mediaEl();
        if (el) { el.style.transition = ''; el.style.transform = ''; }
      });
    },
    _toggleImageZoom() {
      // 双击：未放大 → 放大到 ZOOM_MAX（2.5，原 1.8 偏小）；已放大 → 复位
      if (this._zoom && this._zoom.scale > 1.05) this._setZoom(1, 0, 0, true);
      else this._setZoom(G_TOKENS.ZOOM_MAX, 0, 0, true);
    },
    /* 放大态单指平移（替代切文件/下滑退出，任一轴锁定均路由至此） */
    _panStart(c) { this._pan = { x: this._zoom.x, y: this._zoom.y }; },
    _panMove(c) {
      this._setZoom(this._zoom.scale, this._pan.x + c.dx, this._pan.y + c.dy, false);
    },
    _panEnd() { /* 保持当前位置 */ },
    /* 双指捏合缩放：以初始中点为锚点，缩放与平移一步到位 */
    _pinchStart(e) {
      if (this.mediaType !== 'image' || !e.touches || e.touches.length !== 2) return;
      const a = e.touches[0], b = e.touches[1];
      this._pinch = {
        d0: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
        s0: this._zoom.scale,
        pan0: { x: this._zoom.x, y: this._zoom.y },
        mid0: { x: (a.clientX + b.clientX) / 2, y: (a.clientY + b.clientY) / 2 },
      };
      if (e.cancelable) e.preventDefault();
    },
    _pinchMove(e) {
      const p = this._pinch;
      if (!p || !e.touches || e.touches.length < 2) return;
      const el = this._mediaEl(); if (!el) return;
      const a = e.touches[0], b = e.touches[1];
      const d = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1;
      const s = p.s0 * d / p.d0;
      const mid = { x: (a.clientX + b.clientX) / 2, y: (a.clientY + b.clientY) / 2 };
      const k = s / p.s0;
      // 缩放焦点修复（报告 §1 捏合兼容）：transform-origin 是元素布局中心 L，
      // 点位映射 V(e) = L + t + s·(e − L)。要让捏合中心的内容点缩放前后不动，
      // 需求解 t1 = m1 − k·(m0 − t0) − (1 − k)·L。
      // 旧实现漏掉 (1−k)·L 项，缩放焦点整体偏移 → 视图总是跑向右下角。
      // L = 当前视觉中心 − 当前平移（getBoundingClientRect 含缩放，中心需扣回）。
      const rect = el.getBoundingClientRect();
      const Lx = rect.left + rect.width / 2 - this._zoom.x;
      const Ly = rect.top + rect.height / 2 - this._zoom.y;
      const x = mid.x - k * (p.mid0.x - p.pan0.x) - (1 - k) * Lx;
      const y = mid.y - k * (p.mid0.y - p.pan0.y) - (1 - k) * Ly;
      this._setZoom(s, x, y, false);
      if (e.cancelable) e.preventDefault();
    },
    _pinchEnd(e) {
      if (!this._pinch) return;
      if (!e.touches || e.touches.length < 2) {
        this._pinch = null;
        // 缩得太小直接回弹复位；否则夹紧平移后保持（双击/捏合状态互通）
        if (this._zoom.scale < G_TOKENS.ZOOM_RESET_BELOW) this._setZoom(1, 0, 0, true);
        else this._setZoom(this._zoom.scale, this._zoom.x, this._zoom.y, false);
      }
    },
    /* ---- Playback ---- */
    togglePlay() {
      const v = this.videoEl;
      if (!v || this.transcoding || this.videoError) return;
      if (!v.paused) { v.pause(); return; }
      const p = v.play();
      if (p && p.catch) p.catch(() => { if (v.paused) this.buffering = false; });
    },
    onTimeUpdate() {
      if (!this.videoEl || this.seeking) return;
      this.currentTime = this.videoEl.currentTime;
      this.duration = this.videoEl.duration || 0;
      this.progressPct = this.duration ? (this.currentTime / this.duration) * 100 : 0;
    },
    onMeta() {
      if (this.videoEl) this.duration = this.videoEl.duration || 0;
      this.onVideoResize();
    },
    onVideoResize() {
      const v = this.videoEl;
      this.landscapeVideo = !!(v && v.videoHeight > 0 && v.videoWidth > v.videoHeight);
    },
    onWaiting() {
      const v = this.videoEl;
      this.buffering = !!(v && !v.paused && !v.ended && v.readyState < v.HAVE_FUTURE_DATA);
    },
    onPlay() {
      this.playing = true;
      this.onWaiting();
      this.startHideTimer();
    },
    onPause() {
      this.playing = false;
      this.buffering = false;
      // 暂停时控制条必须常驻（旧逻辑只在 playing 时启动 4.5s 自动隐藏，
      // 暂停后控制条会被上一次计时器藏掉，用户找不到播放键）。
      this.controlsHidden = false;
      if (this.hideTimer) { clearTimeout(this.hideTimer); this.hideTimer = null; }
    },
    onVideoError() {
      // 转码期间 video 仍挂着旧源，错误是预期内的；进度层会盖住它。
      if (this.transcoding) return;
      this.buffering = false;
      const err = this.videoEl && this.videoEl.error;
      const code = err ? err.code : 0;
      if (code === 4) {
        this.videoError = this.videoTranscoded
          ? '转码后的视频仍无法播放，可能是视频损坏'
          : '浏览器不支持该视频格式或编码，可尝试「转码后播放」';
      } else if (code === 2) {
        this.videoError = '视频加载失败，请检查数据盘是否已连接';
      } else {
        this.videoError = '视频播放失败，请重试';
      }
    },
    retryVideo() {
      if (!this.videoEl) return;
      this.videoError = '';
      this.onPause();
      const url = new URL(this.streamUrl, window.location.href);
      url.searchParams.set('_r', Date.now());
      this.streamUrl = url.href;
    },
    /* ---- 按需转码（MKV/AVI 等浏览器不支持的容器）----
     * 后端 /api/transcode/start 幂等；转码缓存按 file_id+size+mtime+画质 命中，
     * 首次播放等一次，之后直接读 MP4 缓存。进度靠 1s 轮询 status。
     * forceTranscode=true 时即使容器原生支持也转（用户主动选了画质）。 */
    _prepareVideoSource(forceTranscode = false) {
      this._stopTranscodePoll();
      this.videoTranscoded = false;
      this.transcoding = false;
      this.transcodeProgress = 0;
      this.transcodeMessage = '';
      if (this.mediaType !== 'video') return;
      const unsupported = _isUnsupportedVideoExt(this.videoExt);
      const target = Number(this.transcodeQuality) || 0;
      // 原生容器 + 原画：直接播原文件（不要为了切画质把 mp4 白转一遍）；
      // 只有容器不支持，或用户明确要更低画质时才走转码。
      if (unsupported || (forceTranscode && target > 0)) {
        // 先让 video 标签挂着（可能立刻报错），转码层盖住错误并显示进度。
        this.transcoding = true;
        this.startTranscode(false);
      } else {
        // 原生支持的容器：直接读原文件，画质标记为「原画」
        this.activeQuality = null;
      }
    },
    async loadTranscodeQuality() {
      try {
        const s = await api(this.serverUrl, '/api/settings');
        const h = Number(s && s.transcode_max_height);
        if (Number.isFinite(h) && h >= 0) this.transcodeQuality = h;
        const opts = s && s.transcode_height_options;
        if (Array.isArray(opts) && opts.length) {
          this.transcodeHeightOptions = opts.map((v) => Number(v)).filter((v) => Number.isFinite(v));
        }
      } catch (e) {
        // 旧版服务端没有这些字段：沿用默认 1080p
      }
    },
    _qualityLabel(value) {
      const v = Number(value) || 0;
      if (v === 0) return '原画';
      if (v >= 2160) return '4K';
      return v + 'p';
    },
    toggleQualityMenu() {
      this.qualityMenuOpen = !this.qualityMenuOpen;
      if (!this.qualityMenuOpen) return;
      this.speedMenuOpen = false;
      this.controlsHidden = false;
      this.keepControlsVisible();
    },
    async setQuality(value) {
      this.qualityMenuOpen = false;
      const next = Number(value) || 0;
      // 必须和「当前实际在播的画质」比（原文件 = 0），不能只比 activeQuality：
      // 直接播原文件时 activeQuality 为 null，点「原画」会被误判成换了画质。
      if (this.qualityCurrent === next) return;
      this.transcodeQuality = next;
      // 切画质必须重新取流：换 key 后缓存命中会立刻切换，未命中则起转码
      this.playing = false;
      this.currentTime = 0;
      this.duration = 0;
      this.progressPct = 0;
      this.videoError = '';
      this._prepareVideoSource(true);
    },
    async startTranscode(force = false) {
      if (this._transcodeStarting) return;
      const fileId = Number(this.$route.params.id);
      if (!fileId) return;
      this._transcodeStarting = true;
      if (this.videoEl) this.videoEl.pause();
      this.onPause();
      this.transcoding = true;
      this.videoError = '';
      this.transcodeProgress = 0;
      this.transcodeMessage = '正在准备转码…';
      try {
        const res = await api(this.serverUrl, '/api/transcode/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            file_id: fileId, force: !!force, max_height: this.transcodeQuality,
          }),
        });
        if (res.status === 'done') {
          this._useTranscodedStream();
          return;
        }
        this.transcodeMessage = res.message || '正在转码…';
        this._pollTranscode();
      } catch (e) {
        this.transcoding = false;
        const msg = String((e && e.message) || e || '');
        if (msg.includes('ffmpeg') || msg.includes('503')) {
          this.videoError = '服务端缺少 ffmpeg，无法转码；可在桌面端打开该文件。';
        } else if (msg.includes('扫描') || msg.includes('查重') || msg.includes('409')) {
          this.videoError = '当前有扫描/查重任务在进行，稍后再试转码。';
        } else {
          this.videoError = '转码启动失败：' + msg;
        }
      } finally {
        this._transcodeStarting = false;
      }
    },
    _pollTranscode() {
      this._stopTranscodePoll();
      const fileId = Number(this.$route.params.id);
      const tick = async () => {
        try {
          const st = await api(this.serverUrl,
            '/api/transcode/status?file_id=' + fileId + '&max_height=' + this.transcodeQuality);
          if (!this.transcoding) return;
          this.transcodeProgress = Math.max(0, Math.min(100, Number(st.progress) || 0));
          if (st.message) this.transcodeMessage = st.message;
          if (st.status === 'done') {
            this._stopTranscodePoll();
            this._useTranscodedStream();
          } else if (st.status === 'failed' || st.status === 'canceled') {
            this._stopTranscodePoll();
            this.transcoding = false;
            this.videoError = st.message || (st.status === 'canceled' ? '转码已取消' : '转码失败');
          }
        } catch (e) {
          // 网络瞬断不终止轮询；连续失败由用户重试。
        }
      };
      this._transcodeDelayTimer = setTimeout(() => {
        this._transcodeDelayTimer = null;
        if (!this.transcoding) return;
        tick();
        this.transcodeTimer = setInterval(tick, 1000);
      }, 200);
    },
    _stopTranscodePoll() {
      if (this._transcodeDelayTimer) {
        clearTimeout(this._transcodeDelayTimer);
        this._transcodeDelayTimer = null;
      }
      if (this.transcodeTimer) {
        clearInterval(this.transcodeTimer);
        this.transcodeTimer = null;
      }
    },
    _useTranscodedStream() {
      const fileId = Number(this.$route.params.id);
      this.transcoding = false;
      this.videoTranscoded = true;
      this.videoError = '';
      this.activeQuality = this.transcodeQuality;
      this.onPause();
      const url = mediaUrl(this.serverUrl,
        '/api/transcode/stream?file_id=' + fileId + '&max_height=' + this.transcodeQuality);
      if (this.streamUrl === url && this.videoEl) this.videoEl.load();
      else this.streamUrl = url;
    },
    /* ---- Gestures（统一手势管线，报告 §6 状态机）----
     * 引擎（js-gesture.createZone）负责：identifier 跟踪、多指中止、
     * 方向锁定（|主轴|≥|副轴|×1.15）、touchcancel=中止、速度采样。
     * 本组件只按锁定后的轴路由到四条语义管线：
     *   h      → 播放中=快进(seek) / 暂停或图片=切文件(nav)
     *   v-down → 下滑退出预览(close，报告 §6 G_CLOSE，本次合并 demo 交互)
     *   v-up   → 无语义（报告 §1：竖直向上不产生动作）
     *   longpress → 左右半屏 2x 快进 / rAF 连续倒放
     */
    _gCanStart(target) {
      // 报告 §6 规则4：控件区不参与手势，保证播放/暂停/进度条等基础操作
      return !target.closest('.controls-bar, .speed-menu, .preview-top, .image-nav-hint');
    },
    _gOnLock(axis, c) {
      this._mode = null;
      // 图片放大态：单指拖动 = 平移（替代切文件/下滑退出，报告 §1 捏合兼容）
      if (this.mediaType === 'image' && this.zoomed && axis !== 'longpress') {
        this._mode = 'pan'; this._panStart(c); return;
      }
      if (axis === 'h') {
        if (this.mediaType === 'video' && this.playing) {
          this._mode = 'seek'; this._seekStart(c);
        } else if (this.fileList.length >= 2) {
          this._mode = 'nav'; this._navStart(c);
        }
      } else if (axis === 'v-down') {
        this._mode = 'close'; this._closeStart(c);
      }
      // 'v-up'：无动作；'longpress' 由 onLongPress 处理
    },
    _gOnMove(c) {
      if (this._mode === 'seek') this._seekMove(c);
      else if (this._mode === 'nav') this._navMove(c);
      else if (this._mode === 'close') this._closeMove(c);
      else if (this._mode === 'pan') this._panMove(c);
    },
    _gOnEnd(c) {
      if (this._lpActive) { this._endLongPress(); this._lpActive = false; return; }
      if (this._mode === 'seek') { this._seekEnd(c); }
      else if (this._mode === 'nav') { this._navEnd(c); }
      else if (this._mode === 'close') { this._closeEnd(c); }
      else if (this._mode === 'pan') { this._panEnd(); }
      this._mode = null;
    },
    _gOnCancel() {
      // touchcancel / 多指 / 二次按下 ≡ 中止 + 回弹（报告 §2 优化5、§6 规则2）
      if (this._mode === 'seek') this._seekCancel();
      else if (this._mode === 'nav') this._navSpringBack();
      else if (this._mode === 'close') this._closeSpringBack();
      this._mode = null;
      if (this._lpActive) { this._endLongPress(); this._lpActive = false; }
      this.gestureSwiping = false; this.gestureSeekDir = 0; this.gestureSeekLabel = '';
      this.navSwiping = false;
    },

    /* -- 长按：预反馈(250ms) → 激活(450ms)；报告 §1 优化3 / §4 优化3 -- */
    _setGestureSide(c) {
      this.gestureSide = c.x > c.width / 2 ? 'right' : 'left';
    },
    _onLongPressPreview(c) {
      if (!(this.mediaType === 'video' && this.playing)) return;
      this._setGestureSide(c);
      this.gesturePreview = true;      // 低透明度预告（报告 §1 优化3）
      this.gestureShowFeedback = true;
    },
    _onLongPress(c) {
      if (!(this.mediaType === 'video' && this.playing)) return;
      this._lpActive = true;
      this._setGestureSide(c);
      this.gesturePreview = false;
      this.gestureShowFeedback = true;
      this.controlsHidden = true;
      if (this.videoEl) {
        if (this.gestureSide === 'right') {
          this.videoEl.playbackRate = 2;         // 2x 快进
        } else {
          // 左侧：暂停 + 节流步进倒放（iOS AVPlayer seek 异步，高频改 currentTime 会卡死画面）
          this._lpWasPlaying = !this.videoEl.paused;
          this.videoEl.pause();
          if (this._scrubTimer) { clearInterval(this._scrubTimer); this._scrubTimer = 0; }
          const stepBack = () => {
            const v = this.videoEl;
            if (!v || v.seeking) return;
            const nextTime = Math.max(0, v.currentTime - 0.36);
            if (typeof v.fastSeek === 'function') v.fastSeek(nextTime);
            else v.currentTime = nextTime;
            if (nextTime <= 0 && this._scrubTimer) {
              clearInterval(this._scrubTimer);
              this._scrubTimer = 0;
            }
          };
          stepBack();
          this._scrubTimer = setInterval(stepBack, 180);
        }
      }
    },
    _onLongPressCancel() { this._endLongPress(); this._lpActive = false; }, // 长按转滑动
    _endLongPress() {
      if (this._scrubRAF) { cancelAnimationFrame(this._scrubRAF); this._scrubRAF = 0; }
      if (this._scrubTimer) { clearInterval(this._scrubTimer); this._scrubTimer = 0; }
      if (this.videoEl) this.videoEl.playbackRate = this.playbackRate;
      if (this._lpWasPlaying && this.videoEl && this.videoEl.paused) this.videoEl.play().catch(() => {});
      this._lpWasPlaying = false;
      this.gestureShowFeedback = false; this.gesturePreview = false;
      this.gestureSide = '';
      this.startHideTimer();
    },

    /* -- 横滑快进（播放态）：分段系数 + 节流提交 + fling（报告 §2 优化2/3）-- */
    _seekStart(c) {
      this.navSwiping = false;
      this.gestureSwiping = true;
      this.gestureSeekDir = 0; this.gestureSeekLabel = '';
      this.gestureShowFeedback = true;
      this._seek = {
        videoTime: this.videoEl ? this.videoEl.currentTime : 0,
        w: c.width,
        lastCommit: 0, commitTimer: 0, pendingTarget: null,
      };
      this._feedbackAt(c);
    },
    _seekSeconds(dx, w) {
      // 报告 §6 G_SEEK_COEF：0.1 / 0.25 / 0.5 s/px 分段累计（25%、50% 宽度分界）
      const T = G_TOKENS;
      const a = Math.abs(dx);
      const L1 = w * T.SEEK_SEG1, L2 = w * T.SEEK_SEG2;
      let s = Math.min(a, L1) * T.SEEK_COEF[0];
      if (a > L1) s += (Math.min(a, L2) - L1) * T.SEEK_COEF[1];
      if (a > L2) s += (a - L2) * T.SEEK_COEF[2];
      return dx > 0 ? s : -s;
    },
    _seekMove(c) {
      const dur = this.videoEl ? (this.videoEl.duration || 0) : 0;
      if (!(dur > 0 && this.videoEl)) return;
      this.gestureSeekDir = c.dx > 0 ? 1 : -1;
      const rel = this._seekSeconds(c.dx, this._seek.w);
      const target = Math.max(0, Math.min(dur, this._seek.videoTime + rel));
      this.gestureSeekLabel = (c.dx > 0 ? '+' : '-') + Math.round(Math.abs(rel)) + 's';
      this._feedbackAt(c);
      // 报告 §2 优化3：move 只更新 label/预览，currentTime 节流 ≥150ms 提交（Range 流防卡顿）
      const T = G_TOKENS;
      const now = performance.now();
      const due = now - this._seek.lastCommit >= T.SEEK_THROTTLE;
      if (due) {
        this._seek.lastCommit = now;
        this.videoEl.currentTime = target;
        this._seek.pendingTarget = null;
      } else {
        this._seek.pendingTarget = target;
        if (!this._seek.commitTimer) {
          this._seek.commitTimer = setTimeout(() => {
            this._seek.commitTimer = 0;
            if (this._seek.pendingTarget != null && this.videoEl) {
              this.videoEl.currentTime = this._seek.pendingTarget;
              this._seek.pendingTarget = null;
            }
          }, T.SEEK_THROTTLE - (now - this._seek.lastCommit));
        }
      }
    },
    _seekEnd(c) {
      const dur = this.videoEl ? (this.videoEl.duration || 0) : 0;
      if (dur > 0 && this.videoEl) {
        // 松手提交 + fling 补偿（报告 §2 优化2；速度不足 0.5px/ms 不补偿）
        const T = G_TOKENS;
        const fling = Math.abs(c.vx) >= T.NAV_FLING_V
          ? Math.max(-T.SEEK_FLING_CAP, Math.min(T.SEEK_FLING_CAP, c.vx * T.SEEK_FLING)) : 0;
        const target = this._seek.videoTime + this._seekSeconds(c.dx, this._seek.w) + fling;
        this.videoEl.currentTime = Math.max(0, Math.min(dur, target));
      }
      this._seekCancel();
      this.startHideTimer();
    },
    _seekCancel() {
      if (this._seek && this._seek.commitTimer) { clearTimeout(this._seek.commitTimer); this._seek.commitTimer = 0; }
      // 先隐藏反馈再清内容，避免 fadeout 期间闪烁（原实现同款处理）
      this.gestureShowFeedback = false; this.gesturePreview = false;
      this._feedbackReset();
      this.gestureSwiping = false; this.gestureSeekDir = 0; this.gestureSeekLabel = '';
    },

    /* -- 反馈气泡：跟随手指（报告 §3 优化1）-- */
    _feedbackAt(c) {
      const el = this.$refs.feedback;
      if (el) {
        el.style.transition = 'none';
        el.style.transform = 'translate(-50%, -50%) translateX(' +
          Math.max(-80, Math.min(80, c.dx)).toFixed(1) + 'px)';
      }
    },
    _feedbackReset() {
      const el = this.$refs.feedback;
      if (el) { el.style.transition = ''; el.style.transform = 'translate(-50%, -50%)'; }
    },

    /* -- 横滑切文件（暂停视频/图片）：阻尼跟手 + 双阈值松手（报告 §2 优化1、§4 优化1）-- */
    _mediaEl() { return this.$refs.videoEl || this.$refs.mediaEl || null; },
    _navStart(c) {
      this._snapFinishNav();   // 上一段切换动画未结束又开始：立即定格（连续快滑不丢手势）
      this.navSwiping = true;
      this._nav = {
        w: c.width,
        atFirst: this.fileIndex <= 0,
        atLast: this.fileIndex >= this.fileList.length - 1,
        showedHint: false,
      };
    },
    _navOffset(dx) {
      // 报告 §4 优化1：f(x)=L0+(|x|−L0)×0.35（替代 ±40px 硬 clamp"死墙"）；
      // 边界再加 ×0.3 阻力（报告 §2 优化4）
      const T = G_TOKENS;
      const L0 = this._nav.w * T.NAV_DAMP_START_RATIO;
      const atEdge = (dx > 0 && this._nav.atFirst) || (dx < 0 && this._nav.atLast);
      const off = gDamp(Math.abs(dx), L0, T.NAV_DAMP_FACTOR,
                        this._nav.w * T.NAV_DAMP_MAX_RATIO, atEdge);
      return dx > 0 ? off : -off;
    },
    _navMove(c) {
      const el = this._mediaEl(); if (!el) return;
      el.style.transition = 'none';
      const scale = this.zoomed ? ' scale(1.8)' : '';
      el.style.transform = 'translateX(' + this._navOffset(c.dx).toFixed(1) + 'px)' + scale;
      // 边界拖动中即时提示（替代"松手才 toast"，报告 §2 优化4）
      const atEdge = (c.dx > 0 && this._nav.atFirst) || (c.dx < 0 && this._nav.atLast);
      if (atEdge && !this._nav.showedHint && Math.abs(c.dx) > 30) {
        this._nav.showedHint = true;
        this.showNavFeedback(this._nav.atFirst ? '已是第一个文件' : '已是最后一个文件');
      }
    },
    _navEnd(c) {
      const T = G_TOKENS;
      this.navSwiping = false;
      const dist = Math.abs(c.dx);
      // 距离阈值：22% 宽度，限制在 [72, 120]px（报告 §6 G_NAV_COMMIT）
      const commitDist = Math.max(T.NAV_COMMIT_MIN,
        Math.min(T.NAV_COMMIT_CAP, this._nav.w * T.NAV_COMMIT_RATIO));
      const flingMin = Math.min(T.NAV_FLING_DIST_CAP,
        Math.max(36, this._nav.w * T.NAV_FLING_DIST_RATIO));
      const atEdge = (c.dx > 0 && this._nav.atFirst) || (c.dx < 0 && this._nav.atLast);
      // 双阈值：距离达标，或快速甩动（报告 §2 优化1）
      const shouldCommit = !atEdge && this.fileList.length >= 2 &&
        (dist >= commitDist || (Math.abs(c.vx) >= T.NAV_FLING_V && dist >= flingMin));
      if (shouldCommit) this._navSlideTo(c.dx < 0 ? 1 : -1);  // 左滑 → 下一张
      else this._navSpringBack();
    },
    _mediaTransformX(px) {
      // 横滑切文件仅在未放大时启用（放大态走 pan 管线），不再拼接缩放
      const el = this._mediaEl(); if (!el) return;
      el.style.transform = px ? 'translateX(' + px + 'px)' : '';
    },
    _navSpringBack() {
      const el = this._mediaEl(); if (!el) return;
      // G_SPRING：320ms spring 曲线回弹（报告 §4 优化2）
      el.style.transition = 'transform ' + G_TOKENS.SPRING_MS + 'ms ' + G_TOKENS.SPRING_EASE;
      this._mediaTransformX(0);
      // 回弹结束后清掉内联样式，交还 class（避免 zoomed 态内联 transform 残留）
      this._navAnim = (this._navAnim || 0) + 1;
      const token = this._navAnim;
      setTimeout(() => {
        if (token !== this._navAnim) return;
        if (this._zoom && this._zoom.scale === 1 && !this._pinch) {
          el.style.transform = ''; // 未放大才清空，避免覆盖捏合缩放状态
        }
        el.style.transition = ''; el.style.opacity = '';
      }, G_TOKENS.SPRING_MS + 40);
    },
    _navSlideTo(dir) {
      // dir=1 下一张：旧内容左出 → 新内容右侧 30% 滑入（报告 §3 优化2）
      const T = G_TOKENS;
      const el = this._mediaEl(); if (!el) return;
      this._navigating = true;
      this._navAnim = (this._navAnim || 0) + 1;
      const token = this._navAnim;
      el.style.transition =
        'transform ' + T.COMMIT_MS + 'ms ' + T.COMMIT_EASE + ', opacity ' + T.COMMIT_MS + 'ms';
      el.style.transform = 'translateX(' + (dir * -60) + '%)';
      el.style.opacity = '0.4';
      setTimeout(() => {
        if (token !== this._navAnim) return;
        this._applyFile(this.fileIndex + dir);
        this.$nextTick(() => {
          const nel = this._mediaEl();
          if (!nel || token !== this._navAnim) return;
          nel.style.transition = 'none';
          nel.style.transform = 'translateX(' + (dir * 30) + '%)';
          nel.style.opacity = '1';
          void nel.offsetWidth; // reflow 后再起飞，保证过渡生效
          nel.style.transition =
            'transform ' + G_TOKENS.SPRING_MS + 'ms ' + G_TOKENS.SPRING_EASE;
          nel.style.transform = 'translateX(0)';
          setTimeout(() => {
            if (token !== this._navAnim) return;
            nel.style.transition = ''; nel.style.transform = ''; nel.style.opacity = '';
            this._navigating = false;
          }, G_TOKENS.SPRING_MS + 40);
        });
      }, T.COMMIT_MS + 10);
    },
    _snapFinishNav() {
      if (this._navigating) {
        this._navAnim = (this._navAnim || 0) + 1; // 使未完成的动画定时器失效
        const el = this._mediaEl();
        if (el) { el.style.transition = ''; el.style.transform = ''; el.style.opacity = ''; }
        this._navigating = false;
      }
    },

    /* -- 下滑退出预览（报告 §6 G_CLOSE，demo 已验证范式并入正式端）-- */
    _closeStart(c) {
      this._close = { h: c.height, offset: 0 };
    },
    _closeMove(c) {
      const T = G_TOKENS;
      const d = Math.max(0, c.dy);   // 仅响应向下滑动
      const L0 = this._close.h * T.CLOSE_DAMP_START_RATIO;
      this._close.offset = gDamp(d, L0, T.CLOSE_DAMP_FACTOR,
                                 this._close.h * T.CLOSE_MAX_RATIO, false);
      const p = Math.min(1, this._close.offset / (this._close.h * 0.6));
      const sheet = this.$refs.sheet, bd = this.$refs.backdrop;
      if (sheet) {
        sheet.style.transition = 'none';
        sheet.style.transform = 'translate3d(0,' + this._close.offset.toFixed(1) + 'px,0) scale(' +
          (1 - p * 0.06).toFixed(4) + ')';
        sheet.style.borderRadius = (18 * p).toFixed(1) + 'px';
      }
      // 背景 1 → 0 渐变透明，透出列表页（报告 §3 优化1 / demo 范式）
      if (bd) { bd.style.transition = 'none'; bd.style.opacity = Math.max(0, 1 - p * 1.2).toFixed(3); }
    },
    _closeEnd(c) {
      const T = G_TOKENS;
      // 双阈值：位移 ≥28% 屏高，或甩动 ≥0.55px/ms 且 ≥15% 屏高（报告 §6 G_CLOSE）
      const shouldClose = this._close.offset >= this._close.h * T.CLOSE_DIST_RATIO ||
        (c.vy >= T.CLOSE_VEL && this._close.offset >= this._close.h * T.CLOSE_VEL_MIN_RATIO);
      if (shouldClose) this._closeCommit();
      else this._closeSpringBack();
    },
    _closeSpringBack() {
      const sheet = this.$refs.sheet, bd = this.$refs.backdrop;
      if (sheet) {
        sheet.style.transition = 'transform ' + G_TOKENS.SPRING_MS + 'ms ' + G_TOKENS.SPRING_EASE +
          ', border-radius ' + G_TOKENS.SPRING_MS + 'ms';
        sheet.style.transform = 'translate3d(0,0,0)';
        sheet.style.borderRadius = '0px';
      }
      if (bd) {
        bd.style.transition = 'opacity ' + G_TOKENS.SPRING_MS + 'ms ease';
        bd.style.opacity = '1';
      }
    },
    _closeCommit() {
      const T = G_TOKENS;
      if (this.videoEl) this.videoEl.pause();
      const sheet = this.$refs.sheet, bd = this.$refs.backdrop;
      if (sheet) {
        sheet.style.transition = 'transform ' + T.COMMIT_MS + 'ms ' + T.COMMIT_EASE;
        sheet.style.transform = 'translate3d(0,110%,0) scale(1)';
      }
      if (bd) {
        bd.style.transition = 'opacity ' + T.COMMIT_MS + 'ms ease';
        bd.style.opacity = '0';
      }
      setTimeout(() => this.goBack(), T.COMMIT_MS + 40);
    },
    /* ---- Speed ---- */
    toggleSpeedMenu() {
      this.speedMenuOpen = !this.speedMenuOpen;
      if (!this.speedMenuOpen) return;
      this.qualityMenuOpen = false;  // 两个弹出菜单互斥，避免叠在一起
      this.controlsHidden = false;
    },
    setSpeed(r) { this.playbackRate = r; if (this.videoEl) this.videoEl.playbackRate = r; this.speedMenuOpen = false; this.startHideTimer(); },
    /* ---- Fullscreen ---- */
    async toggleFullscreen() {
      const el = this.$el;
      if (this.pageFullscreen) {
        this.pageFullscreen = false;
        this.startHideTimer();
        return;
      }
      try {
        if (this.nativeFullscreen) {
          const exit = document.exitFullscreen || document.webkitExitFullscreen;
          if (exit) await exit.call(document);
        } else {
          const request = el.requestFullscreen || el.webkitRequestFullscreen;
          if (request) await request.call(el);
          else this.pageFullscreen = true;
        }
      } catch (e) {
        // iPhone 等不支持容器全屏时，保留网页控件与手势。
        if (el.isConnected && this.mediaType === 'video' && !this.nativeFullscreen) this.pageFullscreen = true;
      }
      if (el.isConnected) this.startHideTimer();
    },
    onFullscreenChange() {
      const active = (document.fullscreenElement || document.webkitFullscreenElement) === this.$el;
      if (active === this.nativeFullscreen) return;
      this.nativeFullscreen = active;
      const orientation = screen.orientation;
      const v = this.videoEl;
      if (active && v && v.videoHeight > v.videoWidth && orientation && orientation.lock) {
        orientation.lock('portrait-primary').catch(() => {});
      } else if (!active && orientation && orientation.unlock) {
        orientation.unlock();
      }
      this.startHideTimer();
    },
    onPreviewKeydown(e) {
      if (e.key === 'Escape' && this.pageFullscreen) this.toggleFullscreen();
    },
    isRotatedFullscreen() {
      return this.pageFullscreen && this.landscapeVideo && this._portraitViewport.matches;
    },
    /* ---- Seek ---- */
    getSeekBar() { return this.$el ? this.$el.querySelector('.progress-wrap') : null; },
    _commitBarSeek(target) {
      if (!this.videoEl) return;
      this.videoEl.currentTime = target;
      this._barSeekLast = performance.now();
      this._barSeekPending = null;
    },
    _flushBarSeek() {
      if (this._barSeekTimer) { clearTimeout(this._barSeekTimer); this._barSeekTimer = 0; }
      if (this._barSeekPending != null && this.videoEl) {
        this._commitBarSeek(this._barSeekPending);
      }
    },
    seekAt(point, commitNow = true) {
      const dur = this.duration || (this.videoEl && isFinite(this.videoEl.duration) ? this.videoEl.duration : 0);
      if (!this.videoEl || !dur) return;
      const bar = this.getSeekBar();
      if (!bar) return;
      const rect = bar.getBoundingClientRect();
      const fraction = this.isRotatedFullscreen()
        ? (point.clientY - rect.top) / rect.height : (point.clientX - rect.left) / rect.width;
      const pct = Math.max(0, Math.min(1, fraction));
      const target = pct * dur;
      this.progressPct = pct * 100;
      this.seekHintPct = pct * 100;
      this.seekHintTime = target;
      if (commitNow) {
        if (this._barSeekTimer) { clearTimeout(this._barSeekTimer); this._barSeekTimer = 0; }
        this._commitBarSeek(target);
        return;
      }
      const T = G_TOKENS;
      const now = performance.now();
      const elapsed = now - (this._barSeekLast || 0);
      if (elapsed >= T.SEEK_THROTTLE) {
        this._commitBarSeek(target);
      } else {
        this._barSeekPending = target;
        if (!this._barSeekTimer) {
          this._barSeekTimer = setTimeout(() => {
            this._barSeekTimer = 0;
            if (this._barSeekPending != null) this._commitBarSeek(this._barSeekPending);
          }, Math.max(16, T.SEEK_THROTTLE - elapsed));
        }
      }
    },
    onSeek(e) { this.seekAt(e, true); },
    onSeekStart(e) {
      this.seeking = true;
      this.seekAt(e.changedTouches?.[0] || e, true);
    },
    onSeekMove(e) {
      if (!this.seeking) return;
      this.seekAt(e.changedTouches?.[0] || e, false);
    },
    onSeekEnd() { this._flushBarSeek(); this.seeking = false; this.startHideTimer(); },
    /* ---- Mouse drag (desktop) ---- */
    onSeekMouseDown(e) {
      this.seeking = true;
      this.seekAt(e, true);
      const onMove = (ev) => { ev.preventDefault(); if (this.seeking) this.seekAt(ev, false); };
      const onUp = () => {
        this._flushBarSeek();
        this.seeking = false; this.startHideTimer();
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        this._seekHandlers = null;
      };
      this._seekHandlers = { onMove, onUp };
      document.addEventListener('mousemove', onMove);
      document.addEventListener('mouseup', onUp);
    },
    /* ---- Navigation（横滑切文件的状态更新；触摸部分已上移至 _nav* 管线）---- */
    _releaseVideo() {
      const v = this.$refs.videoEl;
      if (!v) return;
      try {
        v.pause();
        v.removeAttribute('src');
        v.load();
      } catch (e) {}
    },
    _applyFile(newIndex) {
      const file = this.fileList[newIndex];
      if (!file) return false;
      this._releaseVideo();
      this.fileIndex = newIndex;
      // Update back-button scroll anchor to this file
      _fileScrollAnchor = file.id;
      this.filename = file.filename;
      this.mediaType = file.media_type || 'image';
      this.landscapeVideo = false;
      if (this.mediaType !== 'video') this.pageFullscreen = false;
      const extMatch = /\.([a-z0-9]+)(?:\?.*)?$/i.exec(this.filename || '');
      const nextExt = extMatch ? extMatch[1].toLowerCase() : '';
      const skipRaw = this.mediaType === 'video' && _isUnsupportedVideoExt(nextExt);
      this.streamUrl = skipRaw ? '' : mediaUrl(this.serverUrl, '/api/files/' + file.id + '/stream');
      this.posterUrl = mediaUrl(this.serverUrl, '/api/files/' + file.id + '/thumbnail');
      // Reset zoom and video state when switching
      this._resetZoom();
      this.onPause();
      this.currentTime = 0;
      this.duration = 0;
      this.progressPct = 0;
      this.videoError = '';
      this._stopTranscodePoll();
      this.transcoding = false;
      this.videoTranscoded = false;
      this.activeQuality = null;
      this.transcodeProgress = 0;
      this.transcodeMessage = '';
      this._prepareVideoSource();
      // Update URL without reload — deep-clone to avoid Vue reactive proxy $el
      history.replaceState({ files: JSON.parse(JSON.stringify(this.fileList)), fileIndex: newIndex }, '', '#/preview/' + file.id);
      return true;
    },
    /* 供图片左右箭头按钮调用（对外接口保持不变） */
    navigateToFile(newIndex) {
      if (this._navigating) return;
      if (newIndex < 0 || newIndex >= this.fileList.length) {
        this.showNavFeedback(newIndex < 0 ? '已是第一个文件' : '已是最后一个文件');
        return;
      }
      this._navigating = true;
      if (this._applyFile(newIndex)) setTimeout(() => { this._navigating = false; }, 300);
      else this._navigating = false;
    },
    showNavFeedback(msg) {
      this.navigateFeedback = msg;
      if (this.navigateFeedbackTimer) clearTimeout(this.navigateFeedbackTimer);
      this.navigateFeedbackTimer = setTimeout(() => { this.navigateFeedback = ''; }, 800);
    },
    /* ---- Controls auto-hide ----
     * G_HIDE_DELAY=4.5s（报告 §6 Token 表）；仅在播放中自动隐藏 */
    startHideTimer(delay) {
      if (this.hideTimer) clearTimeout(this.hideTimer);
      this.controlsHidden = false;
      if (this.playing) {
        this.hideTimer = setTimeout(() => {
        this.controlsHidden = true; this.speedMenuOpen = false; this.qualityMenuOpen = false;
      }, delay || 4500);
      }
    },
    keepControlsVisible() {
      if (this.hideTimer) clearTimeout(this.hideTimer);
    },
    /* ---- Utils ---- */
    fmtTime(t) {
      if (!t || !isFinite(t)) return '0:00';
      const m = Math.floor(t / 60); const s = Math.floor(t % 60);
      return m + ':' + (s < 10 ? '0' : '') + s;
    },
  },
  async mounted() {
    this.$emit('loading', true);
    this._portraitViewport = window.matchMedia('(orientation: portrait)');
    document.addEventListener('fullscreenchange', this.onFullscreenChange);
    document.addEventListener('webkitfullscreenchange', this.onFullscreenChange);
    document.addEventListener('keydown', this.onPreviewKeydown);
    // 统一手势引擎：绑定在常驻的 .preview-content 上（事件委托，
    // 媒体类型切换无需重绑），触摸 + 鼠标同一管线（报告 §6 / §5）
    this.$nextTick(() => {
      const content = this.$refs.content;
      if (!content) return;
      // 图片捏合缩放（双指）：独立于引擎的单手势管线——引擎遇多指会中止
      // 当前手势，两指距离/中点由这里跟踪（报告 §1 修复1）
      this._zoom = { scale: 1, x: 0, y: 0 };
      this._pinch = null;
      this._pinchHandlers = {
        start: (e) => this._pinchStart(e),
        move: (e) => this._pinchMove(e),
        end: (e) => this._pinchEnd(e),
      };
      content.addEventListener('touchstart', this._pinchHandlers.start, { passive: false });
      content.addEventListener('touchmove', this._pinchHandlers.move, { passive: false });
      content.addEventListener('touchend', this._pinchHandlers.end, { passive: false });
      content.addEventListener('touchcancel', this._pinchHandlers.end, { passive: false });
      if (!this._destroyGesture) {
        this._destroyGesture = Gesture.createZone(content, {
          canStart: (t) => this._gCanStart(t),
          pointMapper: () => {
            if (!this.isRotatedFullscreen()) return null;
            // 把竖屏上的触点换算到顺时针旋转后的播放器坐标。
            const rect = content.getBoundingClientRect();
            return (x, y) => [y - rect.top, rect.right - x];
          },
          onLock: (axis, c) => this._gOnLock(axis, c),
          onMove: (c) => this._gOnMove(c),
          onEnd: (c) => this._gOnEnd(c),
          onCancel: () => this._gOnCancel(),
          onTap: () => this._handleTap(),
          onLongPressPreview: (c) => this._onLongPressPreview(c),
          onLongPress: (c) => this._onLongPress(c),
          onLongPressCancel: () => this._onLongPressCancel(),
        });
      }
    });
    try {
      // 从 router state 恢复文件列表（用于图片切换）
      if (history.state && history.state.files) {
        this.fileList = history.state.files || [];
        this.fileIndex = history.state.fileIndex ?? -1;
      }
      const id = this.$route.params.id;
      // 先用列表里已有的元数据立刻起播（少一个 RTT）：旧实现在 await
      // 文件详情返回前不设 src，弱网/大库下每次进预览都多等一整圈。
      const known = this.fileList.find(f => String(f.id) === String(id))
        || (this.fileIndex >= 0 ? this.fileList[this.fileIndex] : null);
      if (known && String(known.id) === String(id)) {
        this.filename = known.filename || '';
        this.mediaType = known.media_type || 'image';
        const skipRaw = this.mediaType === 'video' && _isUnsupportedVideoExt(this.videoExt);
        this.streamUrl = skipRaw ? '' : mediaUrl(this.serverUrl, '/api/files/' + id + '/stream');
        this.posterUrl = mediaUrl(this.serverUrl, '/api/files/' + id + '/thumbnail');
      }
      // 画质默认值来自设置；与文件详情并行取，避免多一个 RTT
      const [data] = await Promise.all([
        api(this.serverUrl, '/api/files/' + id),
        this.loadTranscodeQuality(),
      ]);
      this.filename = data.filename || this.filename;
      this.mediaType = data.media_type || this.mediaType || 'image';
      const skipRaw = this.mediaType === 'video' && _isUnsupportedVideoExt(this.videoExt);
      this.streamUrl = skipRaw ? '' : mediaUrl(this.serverUrl, '/api/files/' + id + '/stream');
      this.posterUrl = mediaUrl(this.serverUrl, '/api/files/' + id + '/thumbnail');
      this._prepareVideoSource();
      // 如果 fileIndex 没设置，从 fileList 中查找匹配
      if (this.fileIndex < 0 && this.fileList.length) {
        this.fileIndex = this.fileList.findIndex(f => f.id == id);
      }
    } catch(e) {
      this.filename = '加载失败';
    } finally { this.$emit('loading', false); }
  },
  beforeUnmount() {
    document.removeEventListener('fullscreenchange', this.onFullscreenChange);
    document.removeEventListener('webkitfullscreenchange', this.onFullscreenChange);
    document.removeEventListener('keydown', this.onPreviewKeydown);
    if (this.nativeFullscreen && screen.orientation && screen.orientation.unlock) screen.orientation.unlock();
    if (this._destroyGesture) { this._destroyGesture(); this._destroyGesture = null; }
    if (this._pinchHandlers && this.$refs.content) {
      const c = this.$refs.content;
      c.removeEventListener('touchstart', this._pinchHandlers.start);
      c.removeEventListener('touchmove', this._pinchHandlers.move);
      c.removeEventListener('touchend', this._pinchHandlers.end);
      c.removeEventListener('touchcancel', this._pinchHandlers.end);
      this._pinchHandlers = null;
    }
    if (this.hideTimer) clearTimeout(this.hideTimer);
    this._stopTranscodePoll();
    this._releaseVideo();
    if (this._scrubRAF) cancelAnimationFrame(this._scrubRAF);
    if (this._scrubTimer) clearInterval(this._scrubTimer);
    if (this._barSeekTimer) clearTimeout(this._barSeekTimer);
    if (this._seek && this._seek.commitTimer) clearTimeout(this._seek.commitTimer);
    if (this.navigateFeedbackTimer) clearTimeout(this.navigateFeedbackTimer);
    if (this._seekHandlers) {
      document.removeEventListener('mousemove', this._seekHandlers.onMove);
      document.removeEventListener('mouseup', this._seekHandlers.onUp);
      this._seekHandlers = null;
    }
  }
};

/* ========== Dedup Page ========== */
/* ========== 查重页跨路由状态（模块级） ==========
   查重 / 人脸重扫是**服务端后台任务**，而页面组件会随路由切换被卸载重建：
   运行态、进度、当前 Tab、已展开的分组只要放在组件 data 里，切走再回来就全丢 ——
   实测报障：① 点了开始查重后切到单元页，回来进度条消失（只剩风扇在转）；
   ② 在「疑似相关」点进详情返回，跳回「疑似重复」且分组收起。
   与 _unitsScrollTop / _fileScrollTop 同一思路：状态放模块级，mount 时恢复。 */
let _dedupLevel = 'duplicate';              // 上次停留的 Tab
let _dedupExpanded = {};                    // { level: { anchor_unit_id: true } }
let _dedupScrollTop = {};                   // { level: 像素值 }
let _dedupRun = {                           // 服务端任务在本页的镜像
  taskId: null, phase: '', progress: null,
  running: false, scanning: false, scanProgress: null, summary: '',
};

function _dedupExpandedMap(level) {
  if (!_dedupExpanded[level]) _dedupExpanded[level] = {};
  return _dedupExpanded[level];
}

/* ========== 查重页 ========== */
const DedupPage = {
  template: `
    <div class="page">
      <!-- 一键查重：与桌面端一致，先为未索引文件算哈希（MD5/视频帧/人脸）再比对 -->
      <div class="dedup-run">
        <div class="dedup-run-text">
          <div class="run-title">一键查重</div>
          <div class="run-sub">{{ runSub }}</div>
        </div>
        <button class="btn btn-primary dedup-run-btn" :disabled="running" @click="startDedup">
          <span class="mdi" :class="running ? 'mdi-loading mdi-spin' : 'mdi-compare'"></span>
          {{ running ? '查重中…' : '开始查重' }}
        </button>
      </div>

      <!-- 运行参数：人脸阈值可临时覆盖，精查让"同演员"线索基于全片而不是中间一帧 -->
      <div class="dedup-opts">
        <label class="dedup-opt">
          <span>人脸线索阈值</span>
          <select v-model.number="faceThreshold" :disabled="running">
            <option :value="0.363">0.363 官方（线索最多）</option>
            <option :value="0.45">0.45 推荐</option>
            <option :value="0.5">0.50 更严</option>
            <option :value="0.6">0.60 最严</option>
          </select>
        </label>
        <label class="dedup-opt dedup-opt-check">
          <input type="checkbox" v-model="refineFaces" :disabled="running">
          <span>精查疑似同演员视频（多帧重扫，约 2~3 分钟）</span>
        </label>
      </div>

      <!-- 旧策略人脸数据：提示补扫（改了抽帧策略后必须重扫才准） -->
      <div v-if="faceStatus && faceStatus.videos_pending > 0" class="face-scan-hint">
        <span class="mdi mdi-account-search-outline"></span>
        <div class="face-scan-text">
          还有 <b>{{ faceStatus.videos_pending }}</b> 个视频的人脸是旧策略扫的
          （只取中间一帧，正脸不在中点就漏检）。
        </div>
        <button class="btn btn-secondary face-scan-btn" :disabled="running || scanning"
          @click="startFaceScan('all')">
          {{ scanning ? '补扫中…' : '补扫全部（约 ' + estMinutes(faceStatus.videos_pending) + ' 分钟）' }}
        </button>
      </div>
      <div v-if="scanProgress" class="run-progress">
        <div class="run-progress-bar" :style="{ width: scanPercent + '%' }"></div>
      </div>

      <div v-if="running && runProgress" class="run-progress">
        <div class="run-progress-bar" :style="{ width: runPercent + '%' }"></div>
      </div>

      <div class="dedup-tabs">
        <button v-for="t in tabs" :key="t.key" class="dedup-tab"
          :class="{ active: level === t.key }" @click="setLevel(t.key)">
          {{ t.label }}<span class="tab-count">{{ t.count }}</span>
        </button>
      </div>

      <!-- 旧规则的结论：升级后还没重算时把新旧数字混在一起会误导（实测踩到
           旧 match_count=46 配 33 个文件的单元，界面显示"46/33 个文件重叠"） -->
      <div v-if="counts.stale > 0" class="stale-hint">
        <span class="mdi mdi-alert-outline"></span>
        <div class="stale-text">
          <template v-if="staleRecomputableCount > 0">
            有 <b>{{ staleRecomputableCount }}</b> 条活跃单元结果是用<b>旧规则</b>算出来的，下面的数字不可当真。
            <span v-if="staleOutsideScopeCount > 0">另有 {{ staleOutsideScopeCount }} 条涉及已排除或合并单元，当前重算不会覆盖。</span>
          </template>
          <template v-else>
            有 <b>{{ counts.stale }}</b> 条旧规则结果涉及已排除或合并单元，当前重算不会覆盖。
          </template>
        </div>
        <button v-if="staleRecomputableCount > 0" class="btn btn-primary stale-btn" :disabled="running" @click="startDedup">
          {{ running ? '重算中…' : '立即重算' }}
        </button>
      </div>

      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="groups.length === 0">
        <div class="empty-state">
          <span class="mdi" :class="level === 'duplicate' ? 'mdi-check-circle-outline' : emptyIcon"
            :style="{ color: level === 'duplicate' ? 'var(--green)' : 'var(--amber)' }"></span>
          <p>{{ emptyText }}</p>
        </div>
      </template>
      <template v-else>
        <!-- 二级分组：按左侧单元折叠（"左边相同、右边不同"成百条线索 → 几十个文件夹） -->
        <div v-for="g in groups" :key="g.anchor_unit_id" class="dedup-group">
          <div class="dedup-group-head" @click="toggleGroup(g)">
            <img v-if="g.anchor_cover_file_id" class="group-cover"
              :src="coverUrl(g.anchor_cover_file_id)" loading="lazy"
              @error="markCoverFailed(g.anchor_cover_file_id)">
            <div v-else class="group-cover group-cover-empty">
              <span class="mdi mdi-folder-outline"></span>
            </div>
            <div class="group-body">
              <div class="group-name">
                <span class="unit-link" @click.stop="goUnit(g.anchor_unit_id)"
                  :title="'打开文件夹：' + g.anchor_unit_name">{{ g.anchor_unit_name }}</span>
              </div>
              <div class="group-sub">
                {{ g.pair_count }} 对<span v-if="g.match_types"> · {{ typeLabels(g.match_types) }}</span><span
                  v-if="g.stale" class="group-stale"> · 含旧规则结果</span>
              </div>
            </div>
            <span class="mdi group-chevron"
              :class="expanded[g.anchor_unit_id] ? 'mdi-chevron-up' : 'mdi-chevron-down'"></span>
          </div>
          <div v-if="expanded[g.anchor_unit_id]" class="group-children">
            <div v-if="!children[g.anchor_unit_id]" class="loading-dots"><span></span><span></span><span></span></div>
            <template v-else>
              <div v-for="r in children[g.anchor_unit_id]" :key="r.id" class="card card-child"
                :class="{ 'card-related': r.match_level === 'related', 'card-stale': r.stale }"
                @click="$router.push('/dedup/' + r.id)">
                <div class="card-row">
                  <div class="card-icon" :class="iconClass(r)">
                    <span class="mdi" :class="iconName(r)"></span>
                  </div>
                  <div class="card-body">
                    <div class="card-title">
                      <span class="unit-link" @click.stop="goUnit(r.unit_a_id)">{{ r.unit_a_name }}</span>
                      <span class="pair-arrow-text">↔</span>
                      <span class="unit-link" @click.stop="goUnit(r.unit_b_id)">{{ r.unit_b_name }}</span>
                    </div>
                    <div class="card-sub">
                      <span class="lvl-badge" :class="badgeClass(r)">{{ badgeLabel(r) }}</span>
                      <span>{{ subLabel(r) }}</span>
                    </div>
                  </div>
                  <div class="card-meta">
                    <div class="count" :class="metaClass(r)">{{ metaValue(r) }}</div>
                    <div class="label">{{ metaLabel(r) }}</div>
                  </div>
                </div>
              </div>
            </template>
          </div>
        </div>
        <button v-if="hasMore" class="btn btn-secondary more-btn" @click="loadMore">加载更多分组</button>
        <button class="btn btn-secondary more-btn" @click="toggleAll">
          {{ allExpanded ? '全部收起' : '全部展开' }}
        </button>
      </template>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() { return {
    loading: true, level: 'duplicate', page: 1, total: 0,
    groups: [], children: {}, expanded: {}, coverFailed: {},
    counts: { duplicate: 0, related: 0, face_only: 0, total: 0, stale: 0, stale_recomputable: null },
    running: false, runPhase: '', runProgress: null, runSummary: '',
    scanning: false, scanProgress: null,
    faceThreshold: 0.45, refineFaces: true,
    faceStatus: null,
    tabs: [
      { key: 'duplicate', label: '疑似重复', count: 0 },
      { key: 'related', label: '疑似相关', count: 0 },
      { key: 'face', label: '同演员', count: 0 },
    ],
  };},
  computed: {
    staleRecomputableCount() {
      const value = this.counts.stale_recomputable;
      return value == null ? Number(this.counts.stale || 0) : Number(value || 0);
    },
    staleOutsideScopeCount() {
      return Math.max(0, Number(this.counts.stale || 0) - this.staleRecomputableCount);
    },
    hasMore() { return this.groups.length < this.total; },
    allExpanded() {
      return this.groups.length > 0
        && this.groups.every(g => this.expanded[g.anchor_unit_id]);
    },
    runPercent() {
      if (!this.runProgress || !this.runProgress[1]) return 0;
      return Math.min(100, Math.round(this.runProgress[0] / this.runProgress[1] * 100));
    },
    scanPercent() {
      if (!this.scanProgress || !this.scanProgress[1]) return 0;
      return Math.min(100, Math.round(this.scanProgress[0] / this.scanProgress[1] * 100));
    },
    runSub() {
      if (this.running) {
        if (this.runPhase === 'indexing' && this.runProgress) {
          return '正在计算哈希 ' + this.runProgress[0] + ' / ' + this.runProgress[1];
        }
        if (this.runPhase === 'faces' && this.runProgress) {
          return '正在精查视频人脸 ' + this.runProgress[0] + ' / ' + this.runProgress[1];
        }
        if (this.runPhase === 'comparing' && this.runProgress) {
          return '正在比对 ' + this.runProgress[0] + ' / ' + this.runProgress[1] + ' 对';
        }
        return '任务已提交，等待开始…';
      }
      return this.runSummary || '对所有资源单元比对重复与疑似相关';
    },
    emptyText() {
      if (this.level === 'duplicate') return '暂无重复结果';
      if (this.level === 'related') return '暂无疑似相关单元';
      return '暂无疑似同演员线索';
    },
    emptyIcon() {
      return this.level === 'related' ? 'mdi-account-search-outline' : 'mdi-account-outline';
    },
  },
  methods: {
    /** 当前分组列表对应的 level / evidence 查询参数（单一来源） */
    queryParams() {
      if (this.level === 'duplicate') return { level: 'duplicate', evidence: '' };
      if (this.level === 'face') return { level: 'related', evidence: 'face' };
      return { level: 'related', evidence: 'file' };
    },
    minFiles(r) {
      return Math.max(1, Math.min(r.total_files_a || 0, r.total_files_b || 0));
    },
    /** 子集重复：文件几乎全在另一边里，杰卡德被"多出来的文件"压低 */
    isSubset(r) {
      return r.match_level === 'duplicate'
        && (r.overlap_ratio || 0) >= 0.85 && (r.similarity_score || 0) < 0.8;
    },
    badgeLabel(r) {
      if (r.stale) return '旧规则结果';
      if (r.match_level === 'related') {
        return r.evidence_kind === 'face' ? '同演员' : '部分重叠';
      }
      return this.isSubset(r) ? '子集重复' : '整单元重复';
    },
    badgeClass(r) {
      if (r.stale) return 'stale';
      if (r.match_level === 'related') {
        return r.evidence_kind === 'face' ? 'face' : 'related';
      }
      return 'duplicate';
    },
    subLabel(r) {
      if (r.stale) return '升级前算出的结论，请重新查重后再看数字';
      if (r.evidence_kind === 'face' && r.match_level === 'related') {
        return r.face_hint_count + ' 处人脸线索 · 无文件重叠 · 不建议删除';
      }
      return r.match_count + ' / ' + this.minFiles(r) + ' 个文件重叠'
        + (r.match_level === 'related' ? ' · 不建议删除' : '');
    },
    /** 关键数字：重复看杰卡德、子集重复与部分重叠看"重叠文件数"、同演员看线索条数
     *  —— 不再出现无意义的 0%（人脸线索的杰卡德恒为 0）。旧规则的数字一律显"待重算"。 */
    metaValue(r) {
      if (r.stale) return '待重算';
      if (r.match_level === 'related' && r.evidence_kind === 'face') {
        return String(r.face_hint_count);
      }
      if (r.match_level === 'duplicate' && !this.isSubset(r)) {
        return Math.round((r.similarity_score || 0) * 100) + '%';
      }
      return r.match_count + '/' + this.minFiles(r);
    },
    metaLabel(r) {
      if (r.stale) return '旧规则';
      if (r.match_level === 'related' && r.evidence_kind === 'face') return '人脸线索';
      if (r.match_level === 'duplicate' && !this.isSubset(r)) return '杰卡德';
      return '文件重叠';
    },
    metaClass(r) {
      if (r.stale) return 'is-stale';
      if (r.match_level === 'related') return 'is-related';
      if (this.isSubset(r)) return 'is-subset';
      return 'is-duplicate';
    },
    iconClass(r) {
      if (r.stale) return 'gray';
      if (r.match_level === 'related') {
        return r.evidence_kind === 'face' ? 'amber' : 'amber';
      }
      return this.isSubset(r) ? 'amber' : 'red';
    },
    iconName(r) {
      if (r.stale) return 'mdi-history';
      if (r.match_level === 'related') {
        return r.evidence_kind === 'face'
          ? 'mdi-account-multiple-outline' : 'mdi-content-duplicate';
      }
      return this.isSubset(r) ? 'mdi-content-copy' : 'mdi-compare-arrows';
    },
    typeLabels(types) {
      const map = { md5: '内容相同', phash: '画面相似', dhash: '结构相似',
                    video: '视频帧匹配', face: '人脸相似' };
      return String(types || '').split(',').filter(Boolean)
        .map(t => map[t] || t).join(' · ');
    },
    /** 单元名 → 直接进入该单元的文件浏览页（@click.stop 防止触发卡片/折叠） */
    goUnit(id) { if (id) this.$router.push('/units/' + id); },
    coverUrl(fid) {
      if (this.coverFailed[fid]) return '';
      return fid ? mediaUrl(this.serverUrl, '/api/files/' + fid + '/thumbnail') : '';
    },
    setLevel(key) {
      if (this.level === key) return;
      this.level = key;
      _dedupLevel = key;          // 跨路由记住：看完详情返回还停在同一个 Tab
      this.reset();
      this.load(true);
    },
    reset() {
      this.groups = [];
      this.children = {};
      this.expanded = {};
      this.page = 1;
      this.total = 0;
    },
    /** 恢复上次所在 Tab 的展开分组（子项要重新拉：组件重建后缓存已没了） */
    async restoreExpanded() {
      const saved = _dedupExpandedMap(this.level);
      const anchors = Object.keys(saved).filter(id => saved[id]);
      if (anchors.length === 0) return;
      this.expanded = { ...saved };
      for (const id of anchors) {
        if (this.groups.some(g => String(g.anchor_unit_id) === String(id))) {
          await this.loadChildren(id);
        }
      }
    },
    /** 恢复列表滚动位置（分组是异步展开的，交给重试逻辑慢慢校准） */
    restoreScroll() {
      const target = _dedupScrollTop[this.level] || 0;
      if (!target) return;
      _dedupScrollTop[this.level] = 0;    // 用完即清：从 Tab 重新进来时回到顶部
      _restoreDedupScroll(target);
    },
    async loadCounts() {
      try {
        const c = await api(this.serverUrl, '/api/dedup/counts');
        this.counts = c;
        this.tabs[0].count = c.duplicate || 0;
        this.tabs[1].count = c.related || 0;
        this.tabs[2].count = c.face_only || 0;
      } catch (e) { /* 计数失败不影响列表 */ }
    },
    async loadFaceStatus() {
      try {
        this.faceStatus = await api(this.serverUrl, '/api/dedup/face-scan/status');
      } catch (e) { this.faceStatus = null; }
    },
    async load(reset) {
      this.loading = reset;
      const p = this.queryParams();
      try {
        const url = '/api/dedup/groups?unresolved_only=true'
          + '&level=' + p.level + (p.evidence ? '&evidence=' + p.evidence : '')
          + '&page=' + this.page + '&per_page=50';
        const data = await api(this.serverUrl, url);
        const rows = data.groups || [];
        this.groups = reset ? rows : this.groups.concat(rows);
        this.total = data.total || 0;
      } catch (e) {
        if (reset) this.reset();
      } finally {
        this.loading = false;
        this.$emit('loading', false);
      }
    },
    loadMore() {
      this.page += 1;
      this.load(false);
    },
    async toggleGroup(g) {
      const id = g.anchor_unit_id;
      const saved = _dedupExpandedMap(this.level);
      if (this.expanded[id]) {
        this.expanded[id] = false;
        saved[id] = false;
        return;
      }
      this.expanded[id] = true;
      saved[id] = true;
      await this.loadChildren(id);
    },
    /** 拉一个分组的子项（已加载过就直接用缓存；空结果也算已加载） */
    async loadChildren(id) {
      if (Array.isArray(this.children[id])) return;
      this.children[id] = null;                  // null = 加载中（模板判空）
      const p = this.queryParams();
      try {
        const data = await api(this.serverUrl, '/api/dedup/results?unresolved_only=true'
          + '&level=' + p.level + (p.evidence ? '&evidence=' + p.evidence : '')
          + '&unit_a_id=' + id + '&per_page=100');
        this.children[id] = data.results || [];
      } catch (e) {
        this.children[id] = [];
        alert('加载分组失败：' + e.message);
      }
    },
    toggleAll() {
      const saved = _dedupExpandedMap(this.level);
      if (this.allExpanded) {
        this.expanded = {};
        Object.keys(saved).forEach(k => { saved[k] = false; });
        return;
      }
      this.groups.forEach(g => this.toggleGroup(g));
    },
    markCoverFailed(id) {
      this.coverFailed[id] = true;
    },
    readStoredThreshold() {
      try {
        const v = parseFloat(localStorage.getItem('dsh_dedup_face_threshold'));
        if (v > 0 && v <= 1) this.faceThreshold = v;
        const r = localStorage.getItem('dsh_dedup_refine_faces');
        if (r === '0') this.refineFaces = false;
      } catch (e) { /* 隐私模式等：用默认值 */ }
    },
    async refresh() {
      await this.loadCounts();
      await this.loadFaceStatus();
      this.page = 1;
      await this.load(true);
    },
    estMinutes(n) {
      // 单帧约 82ms（长边 1280），默认每视频 10 帧
      return Math.max(1, Math.round(n * 10 * 0.082 / 60));
    },
    async startDedup() {
      if (this.running) return;
      if (!confirm('对所有资源单元执行查重？\n'
        + '（会先为未索引文件计算哈希/人脸，耗时可能较长）'
        + (this.refineFaces ? '\n并精查疑似同演员的视频（约 2~3 分钟）' : ''))) return;
      let unitIds = [];
      try {
        const data = await api(this.serverUrl, '/api/units');
        unitIds = (data.units || []).map(u => u.id);
      } catch (e) {
        alert('获取资源单元失败：' + e.message);
        return;
      }
      if (unitIds.length < 2) { alert('至少需要 2 个资源单元才能查重'); return; }

      this.persistOptions();
      this.running = true;
      this.runPhase = 'queued';
      this.runProgress = null;
      this.runSummary = '';
      _dedupRun.taskId = null;    // 还没拿到 task_id：别让 mount 误接手上一个任务
      this.syncRunState();
      try {
        const res = await api(this.serverUrl, '/api/dedup/run', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            unit_ids: unitIds,
            index_first: true,
            face_similarity_threshold: this.faceThreshold,
            refine_faces: this.refineFaces,
          }),
        });
        this.pollTask(res.task_id);
      } catch (e) {
        this.running = false;
        alert('查重启动失败：' + e.message);
      }
    },
    persistOptions() {
      try {
        localStorage.setItem('dsh_dedup_face_threshold', String(this.faceThreshold));
        localStorage.setItem('dsh_dedup_refine_faces', this.refineFaces ? '1' : '0');
      } catch (e) { /* 忽略 */ }
    },
    /* ---- 运行态跨路由镜像 ----
       任务在服务端跑，进度却由页面轮询得到：把这份状态同步到模块级，
       切走再回来（组件重建）才知道"还在跑、跑到哪了"。 */
    syncRunState() {
      _dedupRun.phase = this.runPhase;
      _dedupRun.progress = this.runProgress;
      _dedupRun.running = this.running;
      _dedupRun.scanning = this.scanning;
      _dedupRun.scanProgress = this.scanProgress;
      _dedupRun.summary = this.runSummary;
    },
    /** 把模块级运行态搬回组件 data，并按需重启轮询 */
    applyRunState() {
      this.running = !!_dedupRun.running;
      this.scanning = !!_dedupRun.scanning;
      this.runPhase = _dedupRun.phase || '';
      this.runProgress = _dedupRun.progress || null;
      this.scanProgress = _dedupRun.scanProgress || null;
      this.runSummary = _dedupRun.summary || '';
      const id = _dedupRun.taskId;
      if (!id) return;
      if (this.running) this.pollTask(id);
      else if (this.scanning) this.pollFaceScan(id);
    },
    /** mount 时接手仍在跑的任务：先看本会话的记忆，再看服务端（整页刷新/换设备） */
    async adoptRunState() {
      if (_dedupRun.taskId && (_dedupRun.running || _dedupRun.scanning)) {
        this.applyRunState();
        return;
      }
      try {
        const t = await api(this.serverUrl, '/api/dedup/active-task');
        if (!t || !t.task_id) return;
        const isFace = t.kind === 'face';
        _dedupRun.taskId = t.task_id;
        _dedupRun.running = !isFace;
        _dedupRun.scanning = isFace;
        _dedupRun.phase = t.phase || '';
        _dedupRun.progress = isFace ? null : (t.progress || null);
        _dedupRun.scanProgress = isFace ? (t.progress || null) : null;
        this.applyRunState();
      } catch (e) { /* 旧版服务端没有该端点：忽略即可 */ }
    },
    pollTask(taskId) {
      if (this._timer) clearInterval(this._timer);
      _dedupRun.taskId = taskId;
      const tick = async () => {
        let t;
        try {
          t = await api(this.serverUrl, '/api/dedup/run/' + taskId);
        } catch (e) {
          // 服务端重启后任务表丢了（404）→ 停止轮询；网络抖动留给下一轮
          if (/不存在|404/.test(e.message || '')) this.stopPolling();
          return;
        }
        this.runPhase = t.phase || t.status;
        this.runProgress = t.progress || null;
        this.syncRunState();
        if (t.status === 'completed') {
          this.stopPolling();
          const r = t.result || {};
          this.runSummary = '完成：重复 ' + (r.duplicates_found || 0) + ' 组 · 疑似相关 '
            + (r.related_found || 0) + ' 对 · 同演员 ' + (r.face_only_found || 0)
            + ' 对（耗时 ' + (r.elapsed_seconds || 0) + 's）';
          this.syncRunState();
          await this.refresh();
        } else if (t.status === 'failed') {
          this.stopPolling();
          alert('查重失败：' + (t.error || '未知错误'));
        }
      };
      tick();                                   // 立刻拉一次：回到页面就能看到进度
      this._timer = setInterval(tick, 1000);
    },
    stopPolling() {
      if (this._timer) { clearInterval(this._timer); this._timer = null; }
      this.running = false;
      this.runProgress = null;
      this.runPhase = '';
      this.syncRunState();
    },
    async startFaceScan(scope) {
      if (this.scanning) return;
      const n = this.faceStatus ? this.faceStatus.videos_pending : 0;
      if (!confirm('按定间隔多帧重扫 ' + n + ' 个视频的人脸？\n'
        + '完成后会自动重新查重一次（预计 ' + this.estMinutes(n) + ' 分钟）。')) return;
      this.scanning = true;
      this.scanProgress = null;
      _dedupRun.taskId = null;
      this.syncRunState();
      try {
        const res = await api(this.serverUrl, '/api/dedup/face-scan', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scope: scope, run_dedup: true }),
        });
        this.pollFaceScan(res.task_id);
      } catch (e) {
        this.scanning = false;
        alert('人脸重扫启动失败：' + e.message);
      }
    },
    pollFaceScan(taskId) {
      if (this._scanTimer) clearInterval(this._scanTimer);
      _dedupRun.taskId = taskId;
      const tick = async () => {
        let t;
        try {
          t = await api(this.serverUrl, '/api/dedup/run/' + taskId);
        } catch (e) {
          if (/不存在|404/.test(e.message || '')) this.stopScanPolling();
          return;
        }
        this.scanProgress = t.progress || null;
        this.syncRunState();
        if (t.status === 'completed') {
          this.stopScanPolling();
          const r = t.result || {};
          this.runSummary = '人脸重扫完成：' + (r.scanned || 0) + ' 个视频 / '
            + (r.faces || 0) + ' 条人脸向量'
            + (r.dedup ? '，重复 ' + r.dedup.duplicates_found + ' 组 / 疑似相关 '
                + r.dedup.related_found + ' 对 / 同演员 ' + r.dedup.face_only_found + ' 对' : '');
          this.syncRunState();
          await this.refresh();
        } else if (t.status === 'failed') {
          this.stopScanPolling();
          alert('人脸重扫失败：' + (t.error || '未知错误'));
        }
      };
      tick();
      this._scanTimer = setInterval(tick, 1000);
    },
    stopScanPolling() {
      if (this._scanTimer) { clearInterval(this._scanTimer); this._scanTimer = null; }
      this.scanning = false;
      this.scanProgress = null;
      this.syncRunState();
    },
  },
  async mounted() {
    this.$emit('loading', true);
    this.readStoredThreshold();
    // 恢复上次的 Tab + 接上仍在跑的任务 —— 必须在首次 load 之前，
    // 否则先按「疑似重复」拉一遍列表，返回详情的用户会看到闪回
    this.level = _dedupLevel || 'duplicate';
    await this.adoptRunState();
    await this.loadCounts();
    await this.loadFaceStatus();
    await this.load(true);
    await this.restoreExpanded();
    this.restoreScroll();
    this.$emit('loading', false);
  },
  beforeUnmount() {
    const main = document.querySelector('.app-main');
    if (main) _dedupScrollTop[this.level] = main.scrollTop;
    // 只停本地轮询：任务在服务端继续跑，_dedupRun 保留运行态供返回时接手
    if (this._timer) { clearInterval(this._timer); this._timer = null; }
    if (this._scanTimer) { clearInterval(this._scanTimer); this._scanTimer = null; }
  }
};

/* ========== Dedup Detail Page ========== */
const DedupDetailPage = {
  template: `
    <div class="page">
      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="detail">
        <div class="dedup-header" :class="{ 'is-related': isRelated, 'is-face-only': isFaceOnly }">
          <div class="score" :class="{ related: isRelated }">
            {{ headerScore }}
          </div>
          <div class="units">
            <span class="unit-link" @click="goUnit(detail.unit_a.id)">{{ detail.unit_a.name }}</span>
            <span class="pair-arrow-text">↔</span>
            <span class="unit-link" @click="goUnit(detail.unit_b.id)">{{ detail.unit_b.name }}</span>
          </div>
          <div class="match-info">
            {{ overlapText }}<span v-if="detail.match_count">
              · 杰卡德 {{ (detail.similarity_score * 100).toFixed(1) }}%</span><span
              v-if="faceHints.length"> · 人脸线索 {{ faceHints.length }} 对</span>
          </div>
          <div v-if="isSubset" class="subset-note">
            两个单元<b>并非完全相同</b>：只有 {{ detail.match_count }} 个文件重叠，
            各含 {{ detail.total_files_a }} / {{ detail.total_files_b }} 个文件。
            若要清理，请只删除任一侧这 {{ detail.match_count }} 个文件，<b>不要整目录删除</b>。
          </div>
          <div v-if="detail.stale" class="stale-note">
            <span class="mdi mdi-alert-outline"></span>
            这条结果是<b>升级前的旧规则</b>算出来的，下面的匹配明细与比例不可当真。
            回到查重页点「开始查重」重算一次即可。
          </div>
          <div v-if="isFaceOnly" class="related-note">
            这两个单元只在人脸维度相似（同一演员的不同作品，0 个文件重叠），
            它们<b>不是重复</b>，已单独归入「同演员」，<b>不建议删除</b>。
          </div>
          <div v-else-if="isRelated" class="related-note">
            这两个单元有同场景 / 部分文件重叠的迹象，但未达「重复」标准，
            仅供了解，<b>不建议删除</b>。
          </div>
          <div v-if="!detail.is_resolved" class="resolve-actions">
            <button v-if="!isStale" class="btn btn-primary" :disabled="merging"
              @click="openMergeSheet">
              <span class="mdi mdi-merge"></span> {{ merging ? '合并中…' : '合并文件夹' }}
            </button>
            <template v-if="!isRelated">
              <button class="btn btn-success" @click="resolve('keep_a')">保留 A</button>
              <button class="btn btn-primary" @click="resolve('keep_b')">保留 B</button>
            </template>
            <button class="btn btn-secondary" @click="resolve('whitelist')">白名单</button>
            <button class="btn btn-secondary" @click="resolve('ignore')">暂时忽略</button>
          </div>
          <div v-else style="margin-top:12px;font-size:13px;color:var(--text-secondary)">
            已处理：{{ resolutionLabel(detail.resolution) }}
          </div>
        </div>

        <h3 class="section-title">匹配文件（计入判定）</h3>
        <div class="match-grid">
          <div v-for="m in countedMatches" :key="m.id" class="match-card">
            <div class="thumb-pair">
              <img v-if="!failedThumbs[m.file_a_id]" class="thumb"
                :src="thumbUrl(m.file_a_id)" loading="lazy" decoding="async"
                @error="onThumbError(m.file_a_id)" @click="openPreview(m.file_a_id)">
              <span v-else class="thumb thumb-empty">
                <span class="mdi mdi-image-off-outline"></span>
              </span>
              <span class="mdi mdi-swap-horizontal pair-arrow"></span>
              <img v-if="!failedThumbs[m.file_b_id]" class="thumb"
                :src="thumbUrl(m.file_b_id)" loading="lazy" decoding="async"
                @error="onThumbError(m.file_b_id)" @click="openPreview(m.file_b_id)">
              <span v-else class="thumb thumb-empty">
                <span class="mdi mdi-image-off-outline"></span>
              </span>
            </div>
            <div class="pair-names">
              <span class="fname" :title="m.file_a_name">{{ m.file_a_name }}</span>
              <span class="pair-arrow-text">↔</span>
              <span class="fname" :title="m.file_b_name">{{ m.file_b_name }}</span>
            </div>
            <div class="pair-meta">
              <span class="tag" :class="m.match_type">{{ typeLabel(m.match_type) }}</span>
              <span class="pair-score">{{ scoreText(m) }}</span>
            </div>
          </div>
        </div>
        <div v-if="countedMatches.length === 0" class="empty-state" style="padding:20px">
          <p>无匹配文件详情</p>
        </div>

        <template v-if="faceHints.length">
          <h3 class="section-title face-toggle" @click="showHints = !showHints">
            <span class="mdi" :class="showHints ? 'mdi-chevron-up' : 'mdi-chevron-down'"></span>
            同演员线索 {{ faceHints.length }} 对（未计入重复判定，点击{{ showHints ? '收起' : '展开' }}）
          </h3>
          <template v-if="showHints">
            <div class="match-grid">
              <div v-for="m in faceHints" :key="'f' + m.id" class="match-card hint-card">
                <div class="thumb-pair">
                  <img v-if="!failedThumbs[m.file_a_id]" class="thumb"
                    :src="thumbUrl(m.file_a_id)" loading="lazy" decoding="async"
                    @error="onThumbError(m.file_a_id)" @click="openPreview(m.file_a_id)">
                  <span v-else class="thumb thumb-empty">
                    <span class="mdi mdi-image-off-outline"></span>
                  </span>
                  <span class="mdi mdi-account-multiple-outline pair-arrow"></span>
                  <img v-if="!failedThumbs[m.file_b_id]" class="thumb"
                    :src="thumbUrl(m.file_b_id)" loading="lazy" decoding="async"
                    @error="onThumbError(m.file_b_id)" @click="openPreview(m.file_b_id)">
                  <span v-else class="thumb thumb-empty">
                    <span class="mdi mdi-image-off-outline"></span>
                  </span>
                </div>
                <div class="pair-names">
                  <span class="fname" :title="m.file_a_name">{{ m.file_a_name }}</span>
                  <span class="pair-arrow-text">↔</span>
                  <span class="fname" :title="m.file_b_name">{{ m.file_b_name }}</span>
                </div>
                <div class="pair-meta">
                  <span class="tag face">人脸相似</span>
                  <span class="pair-score">{{ faceScoreText(m) }}</span>
                </div>
              </div>
            </div>
            <div class="face-hint-note">
              人脸相似只说明是同一个人，不能说明是同一份文件，请人工判断。
              「多帧吻合」表示在该视频的多个时间点都检出同一张脸，比单帧更可信。
            </div>
          </template>
        </template>

        <!-- 两侧独有文件：related / face 级没有"成对"网格可看全貌，
             这里把两边的文件都摊开，支持多选批量删除（回收站） -->
        <template v-if="(isRelated || isFaceOnly) && sideFiles.length">
          <h3 class="section-title side-files-title">
            <span>两侧文件 {{ sideFiles.length }} 个</span>
            <button v-if="!manageMode" class="btn btn-secondary manage-btn" @click="startManage">
              <span class="mdi mdi-check-circle-outline"></span> 管理
            </button>
            <button v-else class="btn btn-secondary manage-btn" @click="manageMode = false">取消</button>
          </h3>
          <div class="side-grid">
            <div v-for="f in sideFiles" :key="f.side + '-' + f.file_id" class="side-card"
              :class="{ selected: manageSelected[f.file_id] }"
              @click="manageMode ? toggleManage(f.file_id) : openPreview(f.file_id)">
              <img v-if="!failedThumbs[f.file_id]" class="thumb" :src="thumbUrl(f.file_id)"
                loading="lazy" decoding="async" @error="onThumbError(f.file_id)">
              <span v-else class="thumb thumb-empty">
                <span class="mdi mdi-image-off-outline"></span>
              </span>
              <div class="side-name" :title="f.filename">{{ f.filename }}</div>
              <span v-if="manageMode" class="mdi side-check"
                :class="manageSelected[f.file_id] ? 'mdi-checkbox-marked-circle' : 'mdi-checkbox-blank-circle-outline'"></span>
              <span v-else class="side-tag" :class="f.side">{{ f.side === 'a' ? 'A' : 'B' }}</span>
            </div>
          </div>
          <div v-if="manageMode" class="select-bar" style="position:static;margin:10px 0">
            <span>已选 {{ manageCount }}</span>
            <div style="display:flex;gap:8px">
              <button class="btn btn-secondary" @click="toggleManageAll">
                {{ manageCount === sideFiles.length ? '全不选' : '全选' }}
              </button>
              <button class="btn btn-success" :disabled="!manageCount" @click="deleteSelectedSide">
                移入回收站
              </button>
            </div>
          </div>
          <div class="face-hint-note">
            这些文件在两侧**没有**匹配对（各只出现一边）。删除走回收站，可恢复；
            全部处理完后可用上方「暂时忽略」收尾。
          </div>
        </template>
      </template>
      <template v-else>
        <div class="empty-state"><p>查重结果不存在</p></div>
      </template>

      <!-- 逐文件微调模态：勾选 = 该文件移入回收站；未勾选的匹配对 = 两份都保留（移动） -->
      <div v-if="showTune" class="pin-dialog-overlay" @click.self="showTune = false">
        <div class="pin-dialog tune-dialog">
          <h3>微调合并（保留 {{ tuneKeepName }}）</h3>
          <div class="tune-legend">
            <span><b>勾选</b> = 移入回收站</span>
            <span><b>不勾</b> = {{ tuneKeep === 'a' ? 'A' : 'B' }} 侧文件将移动到 {{ tuneKeepName }}</span>
          </div>
          <div class="tune-list">
            <label v-for="t in tuneItems" :key="t.file_id" class="tune-item"
              :class="{ 'is-unmatched': !t.is_matched }">
              <img v-if="!failedThumbs[t.file_id]" class="thumb" :src="thumbUrl(t.file_id)"
                loading="lazy" decoding="async" @error="onThumbError(t.file_id)">
              <span v-else class="thumb thumb-empty"><span class="mdi mdi-image-off-outline"></span></span>
              <span class="tune-name" :title="t.name">{{ t.name }}</span>
              <span v-if="!t.is_matched" class="tune-move-tag">将移动</span>
              <input type="checkbox" :disabled="!t.is_matched" v-model="t.trashed">
            </label>
          </div>
          <div class="tune-stats">回收站 {{ tuneTrashCount }} 个 · 移动 {{ tuneMoveCount }} 个</div>
          <div v-if="tuneMoveCount !== tuneItems.length" class="tune-warn">
            独有文件固定移动保留；只想保留两份的<b>重复对</b>，取消勾选即可。
          </div>
          <div class="pin-actions">
            <button class="btn" @click="showTune = false">取消</button>
            <button class="btn btn-primary" :disabled="merging" @click="submitTune">
              {{ merging ? '合并中…' : '确认合并' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() { return {
    loading: true, detail: null, showHints: false, failedThumbs: {},
    merging: false,            // 合并请求执行中（禁用按钮）
    showTune: false,           // 逐文件微调模态
    tuneKeep: 'a',             // 微调时选择的保留侧
    tuneItems: [],             // 被并入侧文件清单（trashed=勾选进回收站）
    manageMode: false,         // related/face 两侧文件多选模式
    manageSelected: {},        // { file_id: true }
  };},
  computed: {
    isRelated() { return !!this.detail && this.detail.match_level === 'related'; },
    /** 只有人脸线索（0 个文件重叠）：杰卡德恒为 0，不能按"相似度"展示 */
    isFaceOnly() { return !!this.detail && this.detail.evidence_kind === 'face'; },
    /** 两侧独有文件摊平（related/face 的"两侧文件"区用） */
    sideFiles() {
      if (!this.detail) return [];
      const a = (this.detail.unmatched_a || []).map(f => ({ ...f, side: 'a' }));
      const b = (this.detail.unmatched_b || []).map(f => ({ ...f, side: 'b' }));
      return a.concat(b);
    },
    manageCount() { return Object.keys(this.manageSelected).length; },
    tuneKeepName() {
      if (!this.detail) return '';
      return this.tuneKeep === 'a' ? this.detail.unit_a.name : this.detail.unit_b.name;
    },
    tuneTrashCount() { return this.tuneItems.filter(t => t.trashed).length; },
    tuneMoveCount() { return this.tuneItems.length - this.tuneTrashCount; },
    /** 子集重复：文件几乎全在另一边里，杰卡德被"多出来的文件"压低 */
    isSubset() {
      return !!this.detail && this.detail.match_level === 'duplicate'
        && (this.detail.overlap_ratio || 0) >= 0.85
        && (this.detail.similarity_score || 0) < 0.8;
    },
    minFiles() {
      if (!this.detail) return 1;
      return Math.max(1, Math.min(this.detail.total_files_a || 0,
                                  this.detail.total_files_b || 0));
    },
    /** 旧规则结论：比例/包含度都是旧口径，不展示成结论 */
    isStale() { return !!this.detail && this.detail.stale === true; },
    headerScore() {
      if (this.isStale) return '旧规则';
      if (this.isFaceOnly) return '同演员';
      if (this.isRelated) return '疑似相关';
      if (this.isSubset) return (this.detail.match_count || 0) + '/' + this.minFiles;
      return Math.round((this.detail.similarity_score || 0) * 100) + '%';
    },
    overlapText() {
      if (this.isStale) return '数据待重算';
      if (this.isFaceOnly) return '无文件重叠';
      return '文件重叠 ' + (this.detail.match_count || 0) + '/' + this.minFiles;
    },
    matches() { return (this.detail && this.detail.file_matches) || []; },
    /** 人脸行是"线索"不是"证据"：服务端 is_hint 标记优先，旧数据按 match_type 兜底 */
    faceHints() { return this.matches.filter(m => m.is_hint || m.match_type === 'face'); },
    countedMatches() { return this.matches.filter(m => !(m.is_hint || m.match_type === 'face')); },
  },
  methods: {
    typeLabel(t) {
      const map = { md5: '内容相同', phash: '画面相似', dhash: '结构相似',
                    video: '视频帧匹配', face: '人脸相似' };
      return map[t] || t;
    },
    /** 缩略图：<img> 带不了 Authorization 头，走 mediaUrl 的 ?token= 回退 */
    thumbUrl(fid) {
      if (!fid) return '';
      return mediaUrl(this.serverUrl, '/api/files/' + fid + '/thumbnail');
    },
    onThumbError(fid) {
      this.failedThumbs[fid] = true;
    },
    openPreview(fid) {
      if (fid) this.$router.push('/preview/' + fid);
    },
    scoreText(m) {
      if (m.match_type === 'md5') return '内容完全相同';
      const s = Number(m.similarity_score);
      if (!isFinite(s) || s <= 0) return '';
      // phash/dhash 的分数是"归一化相似度"，md5 恒为 1
      return '相似度 ' + Math.round(s * 100) + '%';
    },
    faceScoreText(m) {
      const s = Number(m.similarity_score);
      const parts = [];
      if (isFinite(s) && s > 0) parts.push('相似度 ' + Math.round(s * 100) + '%');
      if ((m.frame_support || 1) >= 2) parts.push('多帧吻合 ' + m.frame_support + ' 帧');
      else parts.push('单帧线索');
      return parts.join(' · ');
    },
    resolutionLabel(r) {
      const map = { keep_a: '保留 A', keep_b: '保留 B', whitelist: '加入白名单',
                    ignore: '暂时忽略', merge: '合并', pending: '待处理' };
      return map[r] || r;
    },
    async resolve(action) {
      try {
        await api(this.serverUrl, '/api/dedup/results/' + this.$route.params.id + '/resolve', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ resolution: action }),
        });
        this.detail.is_resolved = true;
        this.detail.resolution = action;
      } catch(e) { alert('操作失败：' + e.message); }
    },
    /** 单元名 → 直接进入该单元的文件浏览页 */
    goUnit(id) { if (id) this.$router.push('/units/' + id); },

    // ---- 一键合并 ----
    openMergeSheet() {
      this.$root.showSheet('合并重复单元', [
        { label: '保留 A（' + this.detail.unit_a.name + '）', icon: 'mdi-folder-move-outline',
          action: () => this.confirmMerge('a') },
        { label: '保留 B（' + this.detail.unit_b.name + '）', icon: 'mdi-folder-move-outline',
          action: () => this.confirmMerge('b') },
        { label: '逐文件微调…', icon: 'mdi-format-list-checks',
          action: () => this.openTune('a') },
      ]);
    },
    /** 分级确认文案：duplicate 删"重复"；related 警示"画面相似内容可能不同"；face 纯移动 */
    mergeSummary(keep, retainCount) {
      const keptName = keep === 'a' ? this.detail.unit_a.name : this.detail.unit_b.name;
      const otherName = keep === 'a' ? this.detail.unit_b.name : this.detail.unit_a.name;
      const unmatched = keep === 'a' ? (this.detail.unmatched_b || []) : (this.detail.unmatched_a || []);
      const moveCount = unmatched.length + retainCount;
      if (this.isFaceOnly) {
        return `将把「${otherName}」中全部 ${moveCount} 个文件移动到「${keptName}」，不会删除任何文件。`;
      }
      const trashN = this.countedMatches.length - retainCount;
      if (this.isRelated) {
        return `将把「${otherName}」中 ${moveCount} 个独有文件移动到「${keptName}」，` +
          `${trashN} 个画面相似文件移入回收站。\n\n注意：画面相似 ≠ 内容相同，` +
          `如不确定请取消后用「逐文件微调」保留两份。`;
      }
      return `将把「${otherName}」中 ${moveCount} 个独有文件移动到「${keptName}」，` +
        `${trashN} 个重复文件移入回收站（可在回收站恢复）。`;
    },
    confirmMerge(keep) {
      const text = this.mergeSummary(keep, 0);
      if (!confirm(text + '\n\n确认合并？')) return;
      this.doMerge(keep, []);
    },
    /** 微调：被并入侧文件清单。matched 默认勾选（=回收站）；unmatched 固定移动 */
    openTune(keep) {
      this.tuneKeep = keep;
      const otherSide = keep === 'a' ? 'b' : 'a';
      const items = [];
      for (const m of this.countedMatches) {
        const fid = otherSide === 'b' ? m.file_b_id : m.file_a_id;
        const name = otherSide === 'b' ? m.file_b_name : m.file_a_name;
        items.push({ file_id: fid, name, is_matched: true, trashed: true });
      }
      const unmatched = otherSide === 'b'
        ? (this.detail.unmatched_b || []) : (this.detail.unmatched_a || []);
      for (const f of unmatched) {
        items.push({ file_id: f.file_id, name: f.filename, is_matched: false, trashed: false });
      }
      // 去重（同一文件可能出现在多条匹配里？后端一对一配对不会，但防御一下）
      const seen = {};
      this.tuneItems = items.filter(t => (seen[t.file_id] ? false : (seen[t.file_id] = true)));
      this.showTune = true;
    },
    submitTune() {
      // retain_matches = matched 中未勾选的（两份都保留）被并入侧文件 ID
      const retain = this.tuneItems
        .filter(t => t.is_matched && !t.trashed)
        .map(t => t.file_id);
      this.showTune = false;
      this.doMerge(this.tuneKeep, retain);
    },
    async doMerge(keep, retain) {
      this.merging = true;
      try {
        const res = await api(this.serverUrl,
          '/api/dedup/results/' + this.$route.params.id + '/merge', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ keep, retain_matches: retain }),
        });
        if (res.success) {
          let msg = '合并完成：移动 ' + res.moved_count + ' 个文件'
            + (res.trashed_count ? '，' + res.trashed_count + ' 个移入回收站' : '');
          if (res.renamed && res.renamed.length) {
            msg += '；' + res.renamed.length + ' 个因重名自动改名（'
              + res.renamed.slice(0, 3).map(r => r.original + ' → ' + r.renamed).join('、')
              + (res.renamed.length > 3 ? ' 等' : '') + '）';
          }
          if (res.merged_dir_removed) msg += '；空文件夹已删除';
          alert(msg);
        } else {
          const lines = (res.failed || []).slice(0, 5)
            .map(f => '· ' + f.filename + '：' + f.reason).join('\n');
          alert('有 ' + (res.failed || []).length + ' 个文件处理失败（其余已生效，可重试）：\n' + lines);
        }
        await this.reload();
      } catch(e) { alert('合并失败：' + e.message); }
      finally { this.merging = false; }
    },
    async reload() {
      try {
        this.detail = await api(this.serverUrl,
          '/api/dedup/results/' + this.$route.params.id);
      } catch(e) { /* 保持旧数据 */ }
    },

    // ---- related / face 两侧文件多选删除 ----
    startManage() {
      this.manageMode = true;
      this.manageSelected = {};
    },
    toggleManage(fid) {
      if (this.manageSelected[fid]) delete this.manageSelected[fid];
      else this.manageSelected[fid] = true;
      // 触发响应式：整对象替换
      this.manageSelected = { ...this.manageSelected };
    },
    toggleManageAll() {
      if (this.manageCount === this.sideFiles.length) this.manageSelected = {};
      else {
        const sel = {};
        for (const f of this.sideFiles) sel[f.file_id] = true;
        this.manageSelected = sel;
      }
    },
    async deleteSelectedSide() {
      const ids = Object.keys(this.manageSelected).map(Number);
      if (!ids.length) return;
      if (!confirm('将选中的 ' + ids.length + ' 个文件移入回收站？')) return;
      try {
        const res = await api(this.serverUrl, '/api/files/batch-delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ file_ids: ids, mode: 'trash' }),
        });
        if (res.failed && res.failed.length) {
          alert('有 ' + res.failed.length + ' 个删除失败：\n'
            + res.failed.slice(0, 5).map(f => '· ' + f.reason).join('\n'));
        }
        this.manageMode = false;
        this.manageSelected = {};
        await this.reload();
      } catch(e) { alert('删除失败：' + e.message); }
    }
  },
  async mounted() {
    this.$emit('loading', true);
    try {
      this.detail = await api(this.serverUrl, '/api/dedup/results/' + this.$route.params.id);
    } catch(e) { this.detail = null; }
    finally { this.loading = false; this.$emit('loading', false); }
  }
};

/* ========== Heic Page ========== */
/* ========== HEIC 页跨路由状态（模块级） ==========
   与查重页同理：转换跑在**服务端后台线程**，页面组件却会随路由卸载重建。
   检查结果、勾选、选项、运行进度放模块级，切走再回来（或整页刷新）都能接上，
   否则用户只能靠风扇判断"还在不在转"。 */
let _heicScan = null;                       // 上次检查结果（含 items）
let _heicSelected = {};                     // { '小写路径': true }
let _heicOpts = null;                       // 上次选的转换选项
let _heicRun = {                            // 服务端任务在本页的镜像
  taskId: null, phase: '', progress: null, running: false, summary: '', cancelled: false,
};

/* ========== HEIC 检查与转换页 ========== */
const HeicPage = {
  template: `
    <div class="page">
      <div class="dedup-run">
        <div class="dedup-run-text">
          <div class="run-title">HEIC 检查与转换</div>
          <div class="run-sub">{{ runSub }}</div>
        </div>
        <button class="btn btn-secondary heic-scan-btn" :disabled="running"
          @click="scan()">
          <span class="mdi" :class="scanning ? 'mdi-loading mdi-spin' : 'mdi-file-search-outline'"></span>
          {{ scanning ? '检查中…' : '检查媒体库' }}
        </button>
        <button class="btn btn-primary dedup-run-btn" :disabled="running || selectedCount === 0"
          @click="startConvert">
          <span class="mdi" :class="running ? 'mdi-loading mdi-spin' : 'mdi-image-sync-outline'"></span>
          {{ running ? '转换中…' : '转换选中 (' + selectedCount + ')' }}
        </button>
      </div>

      <div v-if="warnings.length" class="heic-warn">
        <span class="mdi mdi-alert-outline"></span>
        <div class="heic-warn-text">
          <div v-for="(w, i) in warnings" :key="i">{{ w }}</div>
        </div>
      </div>

      <div v-if="running && runProgress" class="run-progress">
        <div class="run-progress-bar" :style="{ width: runPercent + '%' }"></div>
      </div>

      <div class="dedup-opts">
        <label class="dedup-opt">
          <span>JPG 质量</span>
          <select v-model.number="opts.quality" :disabled="running">
            <option :value="95">95 推荐</option>
            <option :value="90">90</option>
            <option :value="85">85 体积更小</option>
            <option :value="100">100 最大</option>
          </select>
        </label>
        <label class="dedup-opt">
          <span>源文件</span>
          <select v-model="opts.source_action" :disabled="running">
            <option value="trash">移至回收站（推荐）</option>
            <option value="delete">永久删除（不可恢复）</option>
            <option value="keep">保留源 HEIC</option>
          </select>
        </label>
        <label class="dedup-opt">
          <span>同名冲突</span>
          <select v-model="opts.on_conflict" :disabled="running">
            <option value="skip">跳过（两边都保留）</option>
            <option value="rename">自动改名</option>
            <option value="overwrite">覆盖</option>
          </select>
        </label>
        <label class="dedup-opt dedup-opt-check">
          <input type="checkbox" v-model="opts.reindex" :disabled="running">
          <span>转换后重算哈希/人脸</span>
        </label>
        <label class="dedup-opt dedup-opt-check">
          <input type="checkbox" v-model="opts.fix_broken" :disabled="running">
          <span>修复旧版无法解码的哈希</span>
        </label>
      </div>

      <div v-if="running" class="heic-actions">
        <button class="btn btn-primary" :disabled="cancelling" @click="cancel()">
          <span class="mdi mdi-stop-circle-outline"></span>取消转换
        </button>
      </div>

      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="!items.length">
        <div class="empty-state">
          <span class="mdi mdi-image-check-outline"></span>
          <p>还没有检查结果<br>点「检查媒体库」找出全部 HEIC 文件</p>
        </div>
      </template>
      <template v-else>
        <div class="heic-toolbar">
          <span class="heic-count">共 {{ items.length }} 个 · 已选 {{ selectedCount }}</span>
          <span class="spacer"></span>
          <button class="sort-btn" @click="selectAll(true)">全选</button>
          <button class="sort-btn" @click="selectAll(false)">全不选</button>
        </div>
        <div v-for="it in items" :key="it.path" class="card heic-row"
          :data-path="it.path" :data-status="statusOf(it)">
          <div class="card-row">
            <div class="heic-check">
              <input type="checkbox" :checked="!!selected[it.key]"
                :disabled="!it.exists || !it.volume_ok" @change="toggle(it)">
            </div>
            <div class="card-body">
              <div class="card-title">{{ it.filename }}</div>
              <div class="card-sub">
                <span class="lvl-badge" :class="statusClass(it)">{{ statusText(it) }}</span>
                <span>{{ it.unit_name || parentOf(it.path) }}</span>
              </div>
            </div>
            <div class="card-meta">
              <div class="count">{{ fmtSize(it.size_bytes) }}</div>
              <div class="label">{{ it.has_perceptual_hash ? '哈希正常' : '哈希缺失' }}</div>
            </div>
          </div>
        </div>
      </template>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() { return {
    loading: false,
    scanning: false,
    items: [],
    selected: {},
    selectedCount: 0,
    warnings: [],
    opts: { quality: 95, source_action: 'trash', on_conflict: 'skip',
            reindex: true, fix_broken: true },
    running: false,
    cancelling: false,
    runPhase: '',
    runProgress: null,
    runSummary: '',
    status: {},
  };},
  computed: {
    runPercent() {
      if (!this.runProgress || !this.runProgress[1]) return 0;
      return Math.min(100, Math.round(this.runProgress[0] / this.runProgress[1] * 100));
    },
    runSub() {
      if (this.running) {
        if (this.runPhase && this.runProgress) {
          return this.phaseLabel(this.runPhase) + ' ' + this.runProgress[0]
            + ' / ' + this.runProgress[1];
        }
        return this.phaseLabel(this.runPhase) || '任务已提交，等待开始…';
      }
      return this.runSummary || '找出媒体库里全部 HEIC 并批量转换为 JPG';
    },
  },
  methods: {
    phaseLabel(phase) {
      const map = { converting: '正在转换', source: '正在处理源文件',
                    db: '正在同步媒体库', indexing: '正在重算哈希/人脸' };
      return map[phase] || '';
    },
    parentOf(path) {
      const parts = String(path || '').split(/[\\\\/]/);
      parts.pop();
      return parts.join('/') || path;
    },
    fmtSize(n) {
      let size = Number(n || 0);
      if (size < 1024) return size + ' B';
      size = size / 1024;
      if (size < 1024) return size.toFixed(1) + ' KB';
      size = size / 1024;
      if (size < 1024) return size.toFixed(1) + ' MB';
      return (size / 1024).toFixed(2) + ' GB';
    },
    statusText(it) {
      const st = this.statusOf(it);
      if (st === 'converted') return '已转换';
      if (st === 'skipped') return '已跳过';
      if (st === 'failed') return '失败';
      if (!it.volume_ok) return '磁盘未连接';
      if (!it.exists) return '文件已丢失';
      if (!it.has_perceptual_hash) return '待重算哈希';
      return it.in_library ? '待转换' : '未入库';
    },
    statusOf(it) {
      return this.status[it.key] || '';
    },
    statusClass(it) {
      const st = this.statusOf(it);
      if (st === 'converted') return 'duplicate';
      if (st === 'failed') return 'duplicate';
      if (st === 'skipped') return 'related';
      if (!it.volume_ok || !it.exists) return 'related';
      return 'face';
    },
    toggle(it) {
      const next = Object.assign({}, this.selected);
      if (next[it.key]) delete next[it.key];
      else next[it.key] = true;
      this.selected = next;
      this.selectedCount = Object.keys(next).length;
      _heicSelected = next;
    },
    selectAll(checked) {
      const next = {};
      if (checked) {
        this.items.forEach(it => {
          if (it.exists && it.volume_ok) next[it.key] = true;
        });
      }
      this.selected = next;
      this.selectedCount = Object.keys(next).length;
      _heicSelected = next;
    },
    applyScan(data) {
      const items = (data.items || []).map(it => Object.assign({}, it, {
        key: String(it.path).toLowerCase(),
      }));
      this.items = items;
      this.warnings = [];
      if (data.skipped_volume_roots && data.skipped_volume_roots.length) {
        this.warnings.push('磁盘未连接，已跳过：' + data.skipped_volume_roots.join('、')
          + '（插回磁盘后重新检查）');
      }
      if (data.broken_hash_count) {
        this.warnings.push(data.broken_hash_count + ' 个 HEIC 的感知哈希/人脸是空的'
          + '（旧版解不开 HEIC），勾选「修复旧版无法解码的哈希」可一并修复');
      }
      if (data.invalid_header) {
        this.warnings.push(data.invalid_header + ' 个文件扩展名是 HEIC 但内容不是'
          + '（多为改名的 JPEG），已跳过');
      }
      if (data.missing_count) {
        this.warnings.push(data.missing_count + ' 条库记录在磁盘上已找不到');
      }
      // 默认全选可转换项；沿用上次勾选（返回页面时不该丢掉用户的勾选）
      const saved = _heicSelected || {};
      const next = {};
      items.forEach(it => {
        if (it.exists && it.volume_ok && saved[it.key]) next[it.key] = true;
      });
      if (Object.keys(next).length === 0) {
        items.forEach(it => {
          if (it.exists && it.volume_ok) next[it.key] = true;
        });
      }
      this.selected = next;
      this.selectedCount = Object.keys(next).length;
      _heicSelected = next;
      _heicScan = data;
    },
    async scan() {
      if (this.scanning || this.running) return;
      this.scanning = true;
      this.$emit('loading', true);
      try {
        const data = await api(this.serverUrl, '/api/heic/scan');
        this.applyScan(data);
      } catch (e) {
        alert('检查失败：' + e.message);
      } finally {
        this.scanning = false;
        this.$emit('loading', false);
      }
    },
    async startConvert() {
      if (this.running || this.selectedCount === 0) return;
      if (this.opts.source_action === 'delete'
          && !confirm('你选择了「永久删除」源 HEIC 文件，删除后无法从回收站恢复。\\n确定继续吗？')) {
        return;
      }
      const paths = this.items.filter(it => this.selected[it.key]).map(it => it.path);
      if (!paths.length) return;
      this.$emit('loading', true);
      try {
        const res = await api(this.serverUrl, '/api/heic/convert', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ paths: paths, options: this.opts }),
        });
        _heicOpts = Object.assign({}, this.opts);
        this.running = true;
        this.cancelling = false;
        this.runSummary = '';
        this.pollTask(res.task_id);
      } catch (e) {
        alert('转换启动失败：' + e.message);
      } finally {
        this.$emit('loading', false);
      }
    },
    async cancel() {
      if (!this.running || this.cancelling) return;
      this.cancelling = true;
      try {
        await api(this.serverUrl, '/api/heic/cancel', { method: 'POST' });
      } catch (e) { this.cancelling = false; }
    },
    pollTask(taskId) {
      if (this._timer) clearInterval(this._timer);
      _heicRun.taskId = taskId;
      _heicRun.running = true;
      const tick = async () => {
        let t;
        try {
          t = await api(this.serverUrl, '/api/heic/run/' + taskId);
        } catch (e) {
          // 服务端重启后任务表丢了（404）→ 停止轮询；网络抖动留给下一轮
          if (/不存在|404/.test(e.message || '')) this.stopPolling();
          return;
        }
        this.runPhase = t.phase || '';
        this.runProgress = t.progress || null;
        this.syncRunState();
        if (t.status === 'completed') {
          this.stopPolling();
          const r = t.result || {};
          this.applyItems(r.items || []);
          this.runSummary = '完成：成功 ' + (r.converted || 0) + ' · 跳过 '
            + (r.skipped || 0) + ' · 失败 ' + (r.failed || 0)
            + '；源文件移除 ' + (r.sources_removed || 0) + ' / 保留 '
            + (r.sources_kept || 0)
            + (r.reindexed ? '；重算 ' + r.reindexed : '')
            + (r.cancelled ? '（已取消）' : '')
            + '（耗时 ' + (r.elapsed_seconds || 0) + 's）';
          this.syncRunState();
          await this.scan();
        } else if (t.status === 'failed') {
          this.stopPolling();
          alert('HEIC 转换失败：' + (t.error || '未知错误'));
        }
      };
      tick();
      this._timer = setInterval(tick, 1000);
    },
    applyItems(list) {
      const next = Object.assign({}, this.status);
      list.forEach(i => { next[String(i.path).toLowerCase()] = i.status; });
      this.status = next;
    },
    stopPolling() {
      if (this._timer) { clearInterval(this._timer); this._timer = null; }
      this.running = false;
      this.cancelling = false;
      this.runProgress = null;
      this.runPhase = '';
      this.syncRunState();
    },
    syncRunState() {
      _heicRun.phase = this.runPhase;
      _heicRun.progress = this.runProgress;
      _heicRun.running = this.running;
      _heicRun.summary = this.runSummary;
    },
    applyRunState() {
      this.running = !!_heicRun.running;
      this.runPhase = _heicRun.phase || '';
      this.runProgress = _heicRun.progress || null;
      this.runSummary = _heicRun.summary || '';
      if (_heicRun.taskId && this.running) this.pollTask(_heicRun.taskId);
    },
    async adoptRunState() {
      if (_heicRun.taskId && _heicRun.running) {
        this.applyRunState();
        return;
      }
      try {
        const t = await api(this.serverUrl, '/api/heic/active-task');
        if (!t || !t.task_id) return;
        _heicRun.taskId = t.task_id;
        _heicRun.running = true;
        _heicRun.phase = t.phase || '';
        _heicRun.progress = t.progress || null;
        this.applyRunState();
      } catch (e) { /* 旧版服务端没有该端点：忽略 */ }
    },
  },
  async mounted() {
    if (_heicOpts) this.opts = Object.assign({}, this.opts, _heicOpts);
    await this.adoptRunState();
    if (_heicScan) {
      // 返回页面：先渲染上次结果，再按服务端最新状态刷新一遍
      this.applyScan(_heicScan);
    }
    await this.scan();
  },
  beforeUnmount() {
    // 只停本地轮询：任务在服务端继续跑，_heicRun 保留运行态供返回时接手
    if (this._timer) { clearInterval(this._timer); this._timer = null; }
  },
};

/* ========== Messages Page ========== */
const MessagesPage = {
  template: `
    <div class="page" style="padding:0">
      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="messages.length === 0">
        <div class="empty-state">
          <span class="mdi mdi-inbox-outline"></span>
          <p>暂无消息</p>
        </div>
      </template>
      <template v-else>
        <div class="msg-bar">
          <div class="msg-filters">
            <button class="sort-btn msg-filter-btn" :class="{ active: filterMode === 'all' }"
              @click="filterMode = 'all'">全部 ({{ messages.length }})</button>
            <button class="sort-btn msg-filter-btn" :class="{ active: filterMode === 'unread' }"
              @click="filterMode = 'unread'">未读 ({{ unreadCount }})</button>
          </div>
          <span class="spacer"></span>
          <div class="msg-actions">
            <button class="sort-btn msg-read-all" :disabled="unreadCount === 0"
              :title="unreadCount === 0 ? '没有未读消息' : '把全部消息标记为已读'"
              @click="markAllRead">
              <span class="mdi mdi-email-open-outline"></span> 全部已读
            </button>
            <button class="sort-btn msg-delete-read" :disabled="readCount === 0 || deletingRead"
              :title="readCount === 0 ? '没有已读消息' : '删除所有已读消息'"
              @click="deleteReadMessages">
              <span class="mdi mdi-delete-sweep-outline"></span> 删除已读
            </button>
          </div>
        </div>
        <div v-if="filteredMessages.length === 0" class="empty-state">
          <span class="mdi mdi-email-check-outline"></span>
          <p>暂无未读消息</p>
        </div>
        <div v-for="m in filteredMessages" :key="m.id"
          class="msg-item" :class="{ unread: !m.is_read }"
          @click="markRead(m)">
          <span class="mdi" :class="iconFor(m.msg_type)" :style="{color: colorFor(m.msg_type)}"></span>
          <div class="msg-body">
            <h4>{{ m.title }}</h4>
            <p>{{ m.body }}</p>
          </div>
          <div class="msg-meta">
            <div class="msg-time">{{ timeAgo(m.created_at) }}</div>
            <button class="msg-del-btn" title="删除消息" aria-label="删除消息"
              @click.stop="deleteOne(m)">
              <span class="mdi mdi-close"></span>
            </button>
          </div>
        </div>
      </template>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading', 'unread'],
  data() { return { loading: true, messages: [], filterMode: 'all', deletingRead: false }; },
  computed: {
    unreadCount() { return this.messages.filter(m => !m.is_read).length; },
    readCount() { return this.messages.filter(m => m.is_read).length; },
    filteredMessages() {
      return this.filterMode === 'unread'
        ? this.messages.filter(m => !m.is_read)
        : this.messages;
    },
  },
  methods: {
    iconFor(t) {
      if (t === 'dedup_alert') return 'mdi-alert-circle-outline';
      if (t === 'warning') return 'mdi-alert-outline';
      if (t === 'error') return 'mdi-close-circle-outline';
      return 'mdi-information-outline';
    },
    colorFor(t) {
      if (t === 'dedup_alert') return 'var(--accent)';
      if (t === 'warning') return 'var(--accent)';
      if (t === 'error') return 'var(--red)';
      return 'var(--blue)';
    },
    timeAgo(ts) {
      if (!ts) return '';
      const d = new Date(ts);
      const now = new Date();
      const diff = now - d;
      if (diff < 60000) return '刚刚';
      if (diff < 3600000) return Math.floor(diff / 60000) + '分钟前';
      if (diff < 86400000) return Math.floor(diff / 3600000) + '小时前';
      return d.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' });
    },
    async markRead(m) {
      if (!m.is_read) {
        try {
          await api(this.serverUrl, `/api/messages/${m.id}/read`, { method: 'POST' });
          m.is_read = true;
          this.$emit('unread');
        } catch(e) {}
      }
    },
    /** 一键已读：后端早有 /api/messages/read-all，Web 端一直没入口，
     *  积压几十条时只能一条条点开（实测报障）。 */
    async markAllRead() {
      if (this.unreadCount === 0) return;
      try {
        await api(this.serverUrl, '/api/messages/read-all', { method: 'POST' });
        this.messages.forEach(m => { m.is_read = true; });
        this.$emit('unread', 0);          // 顶栏/底栏角标同步清零
      } catch (e) {
        alert('标记失败：' + e.message);
      }
    },
    async deleteReadMessages() {
      if (this.readCount === 0 || this.deletingRead) return;
      this.deletingRead = true;
      try {
        await api(this.serverUrl, '/api/messages/read', { method: 'DELETE' });
        this.messages = this.messages.filter(m => !m.is_read);
        this.$emit('unread', this.unreadCount);
      } catch (e) {
        alert('删除失败：' + e.message);
      } finally {
        this.deletingRead = false;
      }
    },
    async deleteOne(m) {
      try {
        await api(this.serverUrl, '/api/messages/' + m.id, { method: 'DELETE' });
        this.messages = this.messages.filter(item => item.id !== m.id);
        this.$emit('unread', this.unreadCount);
      } catch (e) {
        alert('删除失败：' + e.message);
      }
    }
  },
  async mounted() {
    this.$emit('loading', true);
    try {
      const data = await api(this.serverUrl, '/api/messages');
      this.messages = data.messages || [];
      this.$emit('unread', data.unread_count || 0);
    } catch(e) {
      this.messages = [];
    } finally { this.loading = false; this.$emit('loading', false); }
  }
};

/* ========== Settings Page ========== */
/* ========== 目录选择器（服务端文件系统） ==========
   为什么需要：浏览器拿不到服务端原生文件夹对话框，而便携版又要"自动选择
   文件路径"——只能由服务端 /api/library/browse 提供目录树，前端把它画出来。
   媒体库页与设置页共用这一个组件。 */
const FolderPicker = {
  template: `
    <div class="folder-picker">
      <div class="fp-bar">
        <button class="sort-btn" @click="goUp" :disabled="!parent">
          <span class="mdi mdi-arrow-up"></span> 上级
        </button>
        <span class="fp-path">{{ path || '选择磁盘' }}</span>
        <button class="sort-btn" @click="$emit('close')">
          <span class="mdi mdi-close"></span> 关闭
        </button>
      </div>

      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <div v-else-if="error" class="fp-error">
        <span class="mdi mdi-alert-circle-outline"></span> {{ error }}
      </div>
      <template v-else>
        <template v-if="!path">
          <button v-for="v in volumes" :key="v.path" class="fp-entry" @click="enter(v.path)">
            <span class="mdi mdi-harddisk"></span>
            <span class="fp-name">{{ v.path }}<span v-if="v.label"> ({{ v.label }})</span></span>
            <span class="fp-free">{{ fmtSize(v.free) }} 可用</span>
          </button>
          <div v-if="!volumes.length" class="fp-empty">没有检测到可用磁盘</div>
        </template>
        <template v-else>
          <button v-for="e in entries" :key="e.path" class="fp-entry" @click="enter(e.path)">
            <span class="mdi" :class="e.is_media_dir ? 'mdi-folder-image' : 'mdi-folder'"></span>
            <span class="fp-name">{{ e.name }}</span>
            <span v-if="e.media_count" class="fp-badge">{{ e.media_count }} 个媒体</span>
            <span v-else-if="e.is_media_dir" class="fp-badge">含媒体</span>
          </button>
          <div v-if="!entries.length" class="fp-empty">（没有子文件夹）</div>
          <div class="fp-actions">
            <button class="btn btn-primary" @click="$emit('picked', path)">
              <span class="mdi mdi-check"></span> 选择「{{ pathName }}」
            </button>
          </div>
        </template>
      </template>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['picked', 'close'],
  data() { return {
    path: '', parent: null, entries: [], volumes: [],
    error: '', loading: false,
  };},
  computed: {
    pathName() {
      const parts = String(this.path || '').replace(/[\\\\/]+$/, '').split(/[\\\\/]/);
      return parts[parts.length - 1] || this.path;
    },
  },
  methods: {
    fmtSize(n) {
      let size = Number(n || 0);
      if (size < 1024) return size + ' B';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' KB';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' MB';
      return (size / 1024).toFixed(2) + ' GB';
    },
    async loadVolumes() {
      this.loading = true;
      this.error = '';
      try {
        const data = await api(this.serverUrl, '/api/library/volumes');
        this.volumes = data.volumes || [];
      } catch (e) {
        this.error = '读取磁盘列表失败: ' + e.message;
      } finally {
        this.loading = false;
      }
    },
    async enter(path) {
      this.loading = true;
      this.error = '';
      try {
        const data = await api(this.serverUrl,
          '/api/library/browse?path=' + encodeURIComponent(path));
        this.path = data.path || path;
        this.parent = data.parent || null;
        this.entries = data.entries || [];
        if (data.error) this.error = data.error;
      } catch (e) {
        this.error = '无法打开目录: ' + e.message;
      } finally {
        this.loading = false;
      }
    },
    goUp() {
      if (this.parent) this.enter(this.parent);
      else { this.path = ''; this.entries = []; this.parent = null; this.loadVolumes(); }
    },
  },
  mounted() { this.loadVolumes(); },
};

/* ========== 媒体库页跨路由状态（模块级） ==========
   扫描是**服务端后台任务**，页面组件会随路由卸载重建（与查重/HEIC 同理）。
   任务 id 与进度放模块级，切走再回来/整页刷新都能靠 active-task 接上。 */
let _libraryRun = {
  taskId: null, running: false, phase: '', progress: null, summary: '', error: '',
};
let _libraryRoots = null;        // 上次加载的根列表（避免每次进页面都闪空白）

/* ========== 媒体库页 ==========
   便携版没有桌面 GUI，"添加媒体文件夹 / 扫描 / 修盘符" 全部由这一页承担。 */
const LibraryPage = {
  template: `
    <div class="page">
      <!-- 数据位置：便携版最要紧的一条信息（数据到底在哪块盘上） -->
      <div class="card data-root-card" style="cursor:default">
        <div class="card-row">
          <div class="card-icon blue"><span class="mdi mdi-harddisk"></span></div>
          <div class="card-body">
            <div class="card-title">数据目录</div>
            <div class="card-sub">{{ settings.data_root || '（未设置，使用程序目录）' }}</div>
            <div class="card-sub muted">
              数据库 {{ settings.db_path }} · 缩略图 {{ settings.thumbnail_cache_dir }}
            </div>
          </div>
          <div class="card-meta">
            <div class="count">{{ fmtSize(settings.db_bytes) }}</div>
            <div class="label">数据库</div>
          </div>
        </div>
        <!-- 发现多个数据根时不许自动猜（可能选到旧副本），给出一键接管 -->
        <div v-if="(features.data_root_candidates || []).length" class="cand-list">
          <div class="cand-title">发现 {{ features.data_root_candidates.length }} 个数据根，选择一个接管：</div>
          <div v-for="c in features.data_root_candidates" :key="c" class="cand-row">
            <span class="cand-path">{{ c }}</span>
            <button class="btn btn-primary" @click="adoptCandidate(c)" :disabled="busy">接管</button>
          </div>
          <div class="settings-hint">接管不会复制或覆盖数据，只把程序指向这份数据（接管前自动备份一次数据库）。</div>
        </div>
      </div>

      <div v-if="remapSuggest.suggestions.length" class="cand-list" style="padding:12px 16px">
        <div class="cand-title">
          <span class="mdi mdi-harddisk-plus-outline"></span>
          检测到盘符可能变了（{{ remapSuggest.message }}）
        </div>
        <div v-for="(s, i) in remapSuggest.suggestions" :key="i" class="cand-row" style="flex-wrap:wrap;gap:8px">
          <div style="flex:1;min-width:0">
            <div class="cand-path">{{ s.old_prefix }} → {{ s.new_prefix }}</div>
            <div class="settings-hint">
              影响 {{ s.roots.length }} 个根 · {{ s.total_rows }} 行路径
              <span v-if="s.blocking" style="color:var(--danger,#ef4444)"> · 有冲突，不可执行</span>
            </div>
          </div>
          <button class="btn btn-primary" @click="applyRemapSuggestion(s)"
                  :disabled="remapBusy || s.blocking">改库</button>
        </div>
        <div class="settings-hint">只改数据库里的路径（改前自动备份），不动磁盘文件；可重复执行。</div>
      </div>

      <div v-if="notice" class="lib-notice">
        <span class="mdi mdi-information-outline"></span>
        <div class="lib-notice-text">
          <div>{{ notice }}</div>
          <div v-if="suggestion" class="lib-notice-actions">
            <button class="btn btn-primary" @click="applySuggestion" :disabled="busy">
              改库（{{ suggestion.old }} → {{ suggestion.new }}）
            </button>
            <button class="btn" @click="suggestion = null">忽略</button>
          </div>
        </div>
      </div>

      <div v-if="run.running" class="run-progress-wrap">
        <div class="run-progress"><div class="run-progress-bar" :style="{ width: runPercent + '%' }"></div></div>
        <div class="run-progress-text">{{ runText }}</div>
        <button class="sort-btn" @click="cancelScan">取消</button>
      </div>
      <div v-else-if="run.summary" class="lib-summary">{{ run.summary }}</div>

      <!-- 媒体库根列表 -->
      <div class="section-title">
        媒体库
        <span class="spacer"></span>
        <button class="sort-btn" @click="loadRoots" :disabled="busy">
          <span class="mdi mdi-refresh"></span> 刷新
        </button>
      </div>

      <div v-if="loading" class="loading-dots"><span></span><span></span><span></span></div>
      <template v-else-if="!roots.length">
        <div class="empty-state">
          <span class="mdi mdi-folder-plus-outline"></span>
          <p>还没有媒体库<br>点下面的「选择文件夹」添加一个</p>
        </div>
      </template>
      <div v-for="r in roots" :key="r.id" class="card lib-root" :class="{ broken: !r.reachable }">
        <div class="card-row">
          <div class="card-icon" :class="r.reachable ? 'green' : 'red'">
            <span class="mdi" :class="r.reachable ? 'mdi-folder-check' : 'mdi-folder-alert'"></span>
          </div>
          <div class="card-body">
            <div class="card-title">{{ r.path }}</div>
            <div class="card-sub">
              <span>{{ r.unit_count }} 个单元</span>
              <span v-if="!r.reachable" class="lib-bad">· {{ r.reason_text }}</span>
            </div>
          </div>
          <div class="lib-root-actions">
            <button v-if="r.reachable" class="sort-btn" @click="scanRoot(r)" :disabled="busy">
              <span class="mdi mdi-magnify-scan"></span> 扫描
            </button>
            <button class="sort-btn danger" @click="removeRoot(r)" :disabled="busy">
              <span class="mdi mdi-delete-outline"></span>
            </button>
          </div>
        </div>
        <!-- 不可达根：列出候选位置，一键改库 -->
        <div v-if="!r.reachable && r.candidates && r.candidates.length" class="lib-candidates">
          <div class="lib-candidates-title">找到可能的原位置：</div>
          <button v-for="c in r.candidates" :key="c.path" class="fp-entry"
            @click="repairRoot(r, c.path)" :disabled="busy">
            <span class="mdi mdi-folder-search-outline"></span>
            <span class="fp-name">{{ c.path }}</span>
            <span class="fp-badge">
              {{ c.kind === 'same_relative' ? '同级结构一致' : '目录名一致' }}
              · {{ c.media_count }} 个媒体
            </span>
          </button>
        </div>
        <div v-else-if="!r.reachable" class="lib-candidates">
          <div class="lib-candidates-title">没有找到候选位置，请插入数据盘后刷新重试。</div>
        </div>
      </div>

      <!-- 添加媒体库 -->
      <div class="section-title">添加媒体库</div>
      <div v-if="!pickerOpen" class="lib-add">
        <button class="btn btn-primary" @click="pickerOpen = true" :disabled="busy">
          <span class="mdi mdi-folder-plus-outline"></span> 选择文件夹
        </button>
      </div>
      <folder-picker v-else :server-url="serverUrl"
        @picked="onPicked" @close="pickerOpen = false"></folder-picker>
      <div v-if="pickedPath" class="lib-picked">
        <div class="lib-picked-path">{{ pickedPath }}</div>
        <button class="btn btn-primary" @click="scanPath(pickedPath)" :disabled="busy">
          <span class="mdi mdi-plus"></span> 添加并扫描
        </button>
        <button class="btn" @click="addRootOnly(pickedPath)" :disabled="busy">只添加</button>
      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['loading'],
  data() { return {
    roots: _libraryRoots || [],
    settings: {},
    features: {},
    loading: false,
    busy: false,
    pickerOpen: false,
    pickedPath: '',
    notice: '',
    suggestion: null,
    // 盘符变化的一键改库建议（/api/library/remap/suggest：已跑过 dry-run）
    remapSuggest: { suggestions: [], message: '' },
    remapBusy: false,
    run: Object.assign({}, _libraryRun),
    _timer: null,
    _mounted: true,
  };},
  computed: {
    runPercent() {
      if (!this.run.progress || !this.run.progress[1]) return 0;
      return Math.min(100, Math.round(this.run.progress[0] / this.run.progress[1] * 100));
    },
    runText() {
      const map = { queued: '排队中…', scanning: '正在扫描…', done: '完成' };
      let text = map[this.run.phase] || '处理中…';
      if (this.run.progress) text += ' ' + this.run.progress[0] + ' / ' + this.run.progress[1];
      return text;
    },
  },
  methods: {
    fmtSize(n) {
      let size = Number(n || 0);
      if (size < 1024) return size + ' B';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' KB';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' MB';
      return (size / 1024).toFixed(2) + ' GB';
    },
    async loadRoots() {
      this.loading = true;
      try {
        const data = await api(this.serverUrl, '/api/library/roots');
        this.roots = data.roots || [];
        _libraryRoots = this.roots;
      } catch (e) {
        this.notice = '读取媒体库失败: ' + e.message;
      } finally { this.loading = false; }
      await this.loadRemapSuggest();
    },
    /** 读改库建议：有不可达的根时，后端已把“旧卷根 → 新卷根”归并并跑过 dry-run。 */
    async loadRemapSuggest() {
      const broken = (this.roots || []).some((r) => r.reachable === false);
      if (!broken) {
        this.remapSuggest = { suggestions: [], message: '' };
        return;
      }
      try {
        this.remapSuggest = await api(this.serverUrl, '/api/library/remap/suggest');
      } catch (e) { /* 旧版服务端无该端点 */ }
    },
    async applyRemapSuggestion(s) {
      if (!confirm('把库里的旧路径改写为新路径？\n\n  ' + s.old_prefix + '\n  → ' + s.new_prefix
          + '\n\n影响 ' + s.roots.length + ' 个根 / ' + s.total_rows + ' 行路径。\n'
          + '只改数据库记录（改前自动备份），不移动/删除任何文件。确定继续？')) return;
      this.remapBusy = true;
      try {
        const res = await api(this.serverUrl, '/api/library/remap', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ old_prefix: s.old_prefix, new_prefix: s.new_prefix,
                                 dry_run: false }),
        });
        if (!res.success) {
          this.notice = '改库失败: ' + (res.error || '存在冲突，请先处理重复记录');
          return;
        }
        this.notice = '改库完成（已备份）：' + JSON.stringify(res.updated || {})
          + (res.thumbnail_meta ? ' · 同步缩略图 meta ' + res.thumbnail_meta + ' 条' : '');
        await this.loadRoots();
      } catch (e) {
        this.notice = '改库失败: ' + e.message;
      } finally {
        this.remapBusy = false;
      }
    },
    async loadSettings() {
      try {
        this.settings = await api(this.serverUrl, '/api/settings');
        if (this.settings.data_root_status === 'missing_expected') {
          this.notice = '未找到数据盘上的数据目录（期望: '
            + (this.settings.expected_data_root || '未知') + '）。'
            + '当前显示的可能是空库，请插入数据盘后重启，或在设置里指定数据目录。';
        }
      } catch (e) { /* 旧版服务端无该端点：忽略 */ }
      try {
        this.features = await api(this.serverUrl, '/api/features');
        if ((this.features.data_root_candidates || []).length
            && !this.settings.data_root) {
          this.notice = '程序目录里没有数据，但在磁盘上发现了 '
            + this.features.data_root_candidates.length
            + ' 个数据根。请在下面的「数据目录」卡片里选择要接管的那一个。';
        }
      } catch (e) { /* 忽略 */ }
    },
    async adoptCandidate(path) {
      if (!confirm('接管这份数据？\n' + path
          + '\n\n不会复制或覆盖数据，只把程序指向它（接管前会自动备份一次数据库）。')) {
        return;
      }
      this.busy = true;
      this.notice = '';
      try {
        const res = await api(this.serverUrl, '/api/settings/data-root', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: path, mode: 'adopt' }),
        });
        this.notice = res.message || '已接管';
        if (res.restart_required) this.notice += '（需重启程序）';
        await this.loadSettings();
        await this.loadRoots();
      } catch (e) {
        this.notice = '接管失败: ' + e.message;
      } finally {
        this.busy = false;
      }
    },
    onPicked(path) {
      this.pickedPath = path;
      this.pickerOpen = false;
    },
    async addRootOnly(path) {
      this.busy = true;
      try {
        const res = await api(this.serverUrl, '/api/library/roots', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: path }),
        });
        if (res.needs_remap) {
          this.notice = res.message;
          this.suggestion = { old: res.old_path, new: path };
          return false;
        }
        this.notice = res.message || '已添加';
        this.pickedPath = '';
        await this.loadRoots();
        return true;
      } catch (e) {
        this.notice = '添加失败: ' + e.message;
        return false;
      } finally { this.busy = false; }
    },
    async removeRoot(r) {
      if (!confirm('从媒体库中移除：\\n' + r.path
        + '\\n\\n只会删除库里的记录与单元列表，磁盘上的文件不会被删除。\\n'
        + '确定继续？')) return;
      this.busy = true;
      try {
        await api(this.serverUrl, '/api/library/roots/' + r.id, { method: 'DELETE' });
        await this.loadRoots();
      } catch (e) {
        this.notice = '移除失败: ' + e.message;
      } finally { this.busy = false; }
    },
    async scanRoot(r) { await this.scanPath(r.path, r.id); },
    async scanPath(path, rootId) {
      this.busy = true;
      this.notice = '';
      try {
        const body = rootId ? { root_id: rootId } : { path: path };
        const res = await api(this.serverUrl, '/api/library/scan', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        this.run = { taskId: res.task_id, running: true, phase: 'queued',
                     progress: [0, 0], summary: '', error: '' };
        this.syncRun();
        this.poll();
      } catch (e) {
        this.notice = '扫描启动失败: ' + e.message;
      } finally { this.busy = false; }
    },
    syncRun() {
      _libraryRun = Object.assign({}, this.run);
    },
    applyTask(t) {
      this.run.taskId = t.task_id;
      this.run.phase = t.phase || '';
      this.run.progress = t.progress || null;
      this.run.error = t.error || '';
      this.run.running = (t.status === 'queued' || t.status === 'running');
      if (t.status === 'completed') {
        const r = t.result || {};
        this.run.summary = '扫描完成：' + (r.total_files || 0) + ' 个文件 · '
          + (r.new_files || 0) + ' 新增 · ' + (r.updated_files || 0) + ' 更新'
          + ((r.stale_files || 0) ? (' · ' + r.stale_files + ' 条失效记录已清理') : '');
      } else if (t.status === 'failed') {
        this.run.summary = '';
        if (t.result && t.result.needs_remap) {
          this.notice = t.error || '媒体库路径可能已变化';
          this.suggestion = { old: t.result.old_path, new: t.result.path };
        } else {
          this.notice = t.error || '扫描失败';
        }
      } else if (t.status === 'cancelled') {
        this.run.summary = '扫描已取消';
      }
      this.syncRun();
    },
    async poll() {
      if (!this.run.taskId) return;
      try {
        const t = await api(this.serverUrl, '/api/library/scan/' + this.run.taskId);
        this.applyTask(t);
        if (this.run.running) {
          this._timer = setTimeout(() => { if (this._mounted) this.poll(); }, 1200);
        } else {
          await this.loadRoots();
        }
      } catch (e) {
        this.run.running = false;
        this.syncRun();
      }
    },
    async cancelScan() {
      try { await api(this.serverUrl, '/api/library/scan/cancel', { method: 'POST' }); }
      catch (e) { this.notice = '取消失败: ' + e.message; }
    },
    async repairRoot(root, newPrefix) {
      if (!confirm('把库里失效的旧路径\\n  ' + root.path + '\\n改写为\\n  ' + newPrefix
        + '\\n\\n只改数据库记录（改前自动备份），不移动/删除任何文件。确定继续？')) return;
      this.busy = true;
      try {
        const res = await api(this.serverUrl, '/api/library/remap', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ old_prefix: root.path, new_prefix: newPrefix,
                                 dry_run: false }),
        });
        if (!res.success) {
          this.notice = '改库失败: ' + (res.error || '存在冲突，请先删除重复的媒体库');
          return;
        }
        const u = res.updated || {};
        this.notice = '路径已修复：媒体库 ' + (u.library_roots || 0)
          + ' 条 / 单元 ' + (u.units || 0) + ' 条 / 文件 ' + (u.files || 0)
          + ' 条 / 缩略图 ' + (res.thumbnail_meta || 0) + ' 条';
        await this.loadRoots();
      } catch (e) {
        this.notice = '改库失败: ' + e.message;
      } finally { this.busy = false; }
    },
    async applySuggestion() {
      const s = this.suggestion;
      if (!s) return;
      this.suggestion = null;
      await this.repairRoot({ path: s.old }, s.new);
    },
    async reattach() {
      try {
        const t = await api(this.serverUrl, '/api/library/scan/active-task');
        if (t && t.task_id) {
          this.run.taskId = t.task_id;
          this.applyTask(t);
          this.poll();
          return true;
        }
      } catch (e) { /* 忽略 */ }
      return false;
    },
  },
  async mounted() {
    this._mounted = true;
    await Promise.all([this.loadRoots(), this.loadSettings()]);
    // 页面切走再回来：接上仍在跑的服务端任务（否则只能靠风扇判断）
    if (!this.run.running || !this.run.taskId) {
      await this.reattach();
    } else {
      this.poll();
    }
  },
  beforeUnmount() {
    this._mounted = false;
    if (this._timer) clearTimeout(this._timer);
    this.syncRun();   // 任务在服务端继续跑，本地镜像留到下个实例
  },
};

const SettingsPage = {
  template: `
    <div class="page">
      <div class="card" style="cursor:default">
        <div class="card-row">
          <div class="card-icon blue"><span class="mdi mdi-server"></span></div>
          <div class="card-body">
            <div class="card-title">服务器地址</div>
            <div class="card-sub">{{ serverUrl }}</div>
          </div>
        </div>
      </div>
      <div class="setting-item" @click="disconnect">
        <span class="label">断开连接</span>
        <span class="mdi mdi-logout" style="color:var(--red);font-size:20px"></span>
      </div>
      <div class="setting-item" v-if="hasPin" @click="changePin">
        <span class="label"><span class="mdi mdi-lock-outline" style="font-size:16px;margin-right:6px"></span>访问密码已启用</span>
        <span class="mdi mdi-pencil-outline" style="color:var(--accent);font-size:20px"></span>
      </div>
      <div class="setting-item" v-else @click="changePin">
        <span class="label"><span class="mdi mdi-lock-open-outline" style="font-size:16px;margin-right:6px"></span>设置访问密码</span>
        <span class="mdi mdi-chevron-right"></span>
      </div>
      <!-- HEIC 检查与转换：属于"工具"而不是导航目的地，所以不占底部 Tab，
           从设置里进（正在转换时这里会提示，免得用户不知道风扇为什么在转） -->
      <div class="setting-item heic-entry" @click="openHeic">
        <span class="label"><span class="mdi mdi-image-sync-outline" style="font-size:16px;margin-right:6px"></span>HEIC 检查与转换<span
          v-if="heicRunning" class="heic-running">转换中…</span></span>
        <span class="mdi mdi-chevron-right"></span>
      </div>

      <!-- 标签管理：与桌面端「工具 → 管理标签」同一能力（Web 只做增删，分配标签在文件卡片） -->
      <div class="setting-item" @click="toggleTags">
        <span class="label"><span class="mdi mdi-tag-multiple-outline" style="font-size:16px;margin-right:6px"></span>标签管理</span>
        <span class="mdi" :class="showTags ? 'mdi-chevron-up' : 'mdi-chevron-right'"></span>
      </div>
      <div v-if="showTags" class="settings-block">
        <div v-if="tagsLoading" class="settings-row">正在读取…</div>
        <div v-else-if="tags.length === 0" class="settings-row">还没有标签，点下面「新建标签」</div>
        <div v-for="t in tags" :key="t.id" class="settings-row">
          <span class="settings-key">
            <span class="tag-dot" :style="{ background: t.color || 'var(--accent)' }"></span>{{ t.name }}
          </span>
          <span class="settings-val">
            <button class="btn btn-small" @click.stop="deleteTag(t)">删除</button>
          </span>
        </div>
        <div class="settings-actions">
          <button class="btn btn-small" @click.stop="addTag">
            <span class="mdi mdi-tag-plus-outline"></span> 新建标签
          </button>
        </div>
      </div>

      <!-- 已排除文件夹：与桌面端「工具 → 管理已排除文件夹」同一能力 -->
      <div class="setting-item" @click="toggleExcluded">
        <span class="label"><span class="mdi mdi-folder-off-outline" style="font-size:16px;margin-right:6px"></span>已排除文件夹</span>
        <span class="mdi" :class="showExcluded ? 'mdi-chevron-up' : 'mdi-chevron-right'"></span>
      </div>
      <div v-if="showExcluded" class="settings-block">
        <div v-if="excludedLoading" class="settings-row">正在读取…</div>
        <div v-else-if="excludedUnits.length === 0" class="settings-row">没有已排除的文件夹</div>
        <div v-for="u in excludedUnits" :key="u.id" class="settings-row">
          <span class="settings-key">{{ u.name }}</span>
          <span class="settings-val">
            {{ reasonText(u.exclude_reason) }}
            <button class="btn btn-small" @click="restoreExcluded(u)">恢复</button>
          </span>
        </div>
      </div>

      <!-- 播放与预览：Web 端转码画质（与桌面「设置 → 播放与预览」同一配置） -->
      <div class="setting-item" @click="togglePlayback">
        <span class="label"><span class="mdi mdi-play-circle-outline" style="font-size:16px;margin-right:6px"></span>播放与预览</span>
        <span class="mdi" :class="showPlayback ? 'mdi-chevron-up' : 'mdi-chevron-right'"></span>
      </div>
      <div v-if="showPlayback" class="settings-block">
        <div class="settings-row">
          <span class="settings-key">Web 播放画质</span>
          <span class="settings-val quality-options">
            <button v-for="opt in qualityOptions" :key="opt.value"
                    :class="transcodeQuality === opt.value ? 'btn btn-small btn-primary' : 'btn btn-small'"
                    :disabled="transcodeSaving"
                    @click.stop="setTranscodeQuality(opt.value)">{{ opt.label }}</button>
          </span>
        </div>
        <div class="settings-hint">
          只影响 Web/手机播放 MKV、AVI 等需要转码的格式；默认 1080p，只降不升。
          桌面端播放器始终读原文件。切换后新播放/重转会按新画质生成缓存。
        </div>
        <div v-if="transcodeSaving" class="settings-hint">正在保存…</div>
      </div>

      <!-- 数据位置：便携版核心设置（数据放哪块盘） -->
      <div class="setting-item" @click="toggleDataSection">
        <span class="label"><span class="mdi mdi-harddisk" style="font-size:16px;margin-right:6px"></span>数据位置</span>
        <span class="mdi" :class="showData ? 'mdi-chevron-up' : 'mdi-chevron-right'"></span>
      </div>
      <div v-if="showData" class="settings-block">
        <!-- 能力清单：便携版与桌面档是同一套代码，差异只在"包里放了什么"，
             这里如实列出缺失的可选能力，避免用户以为是 bug -->
        <div class="settings-row" v-if="(settings.capability_notes || []).length">
          <span class="settings-key">功能能力</span>
          <span class="settings-val">
            <div v-for="n in settings.capability_notes" :key="n" class="cap-note">· {{ n }}</div>
          </span>
        </div>
        <!-- 手机访问地址：平板上的浏览器自己算不出服务端局域网 IP，必须服务端给 -->
        <div class="settings-row">
          <span class="settings-key">手机访问</span>
          <span class="settings-val">
            <template v-if="settings.loopback_only">
              当前只监听本机（{{ settings.api_host }}），手机连不上 —— 请去掉
              <code>--host 127.0.0.1</code> 重启（默认监听 0.0.0.0）
            </template>
            <template v-else>
              <div v-for="(u, i) in (settings.lan_urls || [])" :key="u" class="lan-url">
                <span>{{ u }}</span>
                <span v-if="i === 0" class="lan-tag">本机</span>
                <span v-else class="lan-tag">手机用这个</span>
              </div>
              <div class="settings-hint">
                手机需与平板在同一 WiFi；打不开时检查首次启动的防火墙弹窗（要勾「专用网络」并允许访问）
              </div>
            </template>
          </span>
        </div>
        <div class="settings-row">
          <span class="settings-key">数据目录</span>
          <span class="settings-val">{{ settings.data_root || '（未设置：程序目录）' }}</span>
        </div>
        <div class="settings-row">
          <span class="settings-key">数据库</span>
          <span class="settings-val">{{ settings.db_path }} · {{ fmtSize(settings.db_bytes) }}</span>
        </div>
        <div class="settings-row">
          <span class="settings-key">缩略图缓存</span>
          <span class="settings-val">{{ settings.thumbnail_cache_dir }} ·
            {{ settings.thumbnail_cache_files }} 个文件 · {{ fmtSize(settings.thumbnail_cache_bytes) }}</span>
        </div>
        <div class="settings-row">
          <span class="settings-key">转码缓存</span>
          <span class="settings-val">
            {{ settings.transcode_cache_files || 0 }} 个视频 · {{ fmtSize(settings.transcode_cache_bytes || 0) }} / 上限 {{ transcodeCacheCapLabel }}
          </span>
        </div>
        <div class="settings-row">
          <span class="settings-key">转码缓存上限</span>
          <span class="settings-val cache-cap-options">
            <button v-for="opt in transcodeCacheOptions" :key="opt.value"
                    :class="transcodeCacheMaxGb === opt.value ? 'btn btn-small btn-primary' : 'btn btn-small'"
                    :disabled="transcodeCacheSaving"
                    @click.stop="setTranscodeCacheCap(opt.value)">{{ opt.label }}</button>
          </span>
        </div>
        <div v-if="settings.data_root_status === 'missing_expected'" class="settings-row warn">
          <span class="mdi mdi-alert-outline"></span>
          <span>未找到数据盘（期望 {{ settings.expected_data_root || '未知' }}），当前是空库。
            插回数据盘后重启，或点上方「选择数据盘上的数据」接管。</span>
        </div>
        <div class="settings-actions">
          <button class="btn btn-primary" @click="openSetup">
            <span class="mdi mdi-harddisk-plus-outline"></span> 选择数据盘上的数据（接管）
          </button>
          <button class="btn" @click="migrateDataRoot">
            <span class="mdi mdi-content-save-move-outline"></span> 迁移 / 复制到别的盘
          </button>
          <button class="btn" @click="changeThumbDir">
            <span class="mdi mdi-image-multiple-outline"></span> 修改缩略图目录
          </button>
          <button class="btn" @click="clearThumbCache">
            <span class="mdi mdi-delete-sweep-outline"></span> 清理缩略图缓存
          </button>
          <button class="btn" :disabled="transcodeCacheSaving" @click="clearTranscodeCache">
            <span class="mdi mdi-movie-remove-outline"></span> 清理转码缓存
          </button>
          <button class="btn" @click="pickerMode = 'mark'">
            <span class="mdi mdi-folder-plus-outline"></span> 手动标记资源单元
          </button>
        </div>
        <div v-if="pickerMode" class="settings-picker">
          <div class="settings-row">
            <span class="settings-key">{{ pickerTitle }}</span>
          </div>
          <folder-picker :server-url="serverUrl" @picked="onDirPicked" @close="pickerMode = ''"></folder-picker>
        </div>
        <div v-if="migrateMsg" class="settings-row">{{ migrateMsg }}</div>
      </div>
      <div class="setting-item" @click="showAbout = !showAbout">
        <span class="label">关于</span>
        <span class="mdi mdi-chevron-right"></span>
      </div>
      <div v-if="showAbout" style="padding:16px;font-size:13px;color:var(--text-secondary);line-height:1.6">
        影视资源管理器 Web 端 v{{ (features.build && features.build.version) || '0.1.0' }}<br>
        <template v-if="features.build">
          运行方式：{{ features.build.frozen ? '打包版（便携包）' : '源码运行' }}
          <template v-if="features.build.built_at"> · 构建于 {{ features.build.built_at }}</template><br>
        </template>
        通过浏览器访问桌面端媒体库<br>
        支持浏览、预览、查重和消息通知
      </div>

      <!-- 修改密码弹窗 -->
      <div v-if="showPinDialog" class="pin-dialog-overlay" @click.self="showPinDialog = false">
        <div class="pin-dialog">
          <h3>{{ hasPin ? '修改访问密码' : '设置访问密码' }}</h3>
          <div v-if="hasPin" class="pin-field">
            <label>当前密码</label>
            <input type="password" v-model="pinOld" maxlength="4" placeholder="输入当前4位密码" autocomplete="off">
          </div>
          <div class="pin-field">
            <label>新密码</label>
            <input type="password" v-model="pinNew" maxlength="4" placeholder="留空则取消密码" autocomplete="off">
          </div>
          <div class="pin-field">
            <label>确认新密码</label>
            <input type="password" v-model="pinConfirm" maxlength="4" placeholder="再次输入新密码" autocomplete="off">
          </div>
          <div v-if="pinChangeError" class="pin-error">{{ pinChangeError }}</div>
          <div class="pin-actions">
            <button class="btn" @click="showPinDialog = false">取消</button>
            <button class="btn btn-primary" @click="submitChangePin" :disabled="pinChanging">
              {{ pinChanging ? '保存中...' : '保存' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  `,
  props: ['serverUrl'],
  emits: ['disconnected'],
  data() { return {
    showAbout: false,
    pinEnabled: false,
    showPinDialog: false,
    pinOld: '',
    pinNew: '',
    pinConfirm: '',
    pinChanging: false,
    pinChangeError: '',
    heicRunning: false,
    // 数据位置（便携版核心）
    showData: false,
    showExcluded: false,
    excludedLoading: false,
    excludedUnits: [],
    // 播放画质（Web 端按需转码）
    showPlayback: false,
    transcodeQuality: 1080,
    transcodeSaving: false,
    transcodeCacheMaxGb: 5,
    transcodeCacheSaving: false,
    // 标签管理（与桌面端同一能力）
    showTags: false,
    tagsLoading: false,
    tags: [],
    settings: {},
    features: {},
    pickerMode: '',
    migrateMsg: '',
    migrating: false,
  };},
  computed: {
    hasPin() { return this.pinEnabled; },
    qualityOptions() {
      return [
        { value: 0, label: '原画' },
        { value: 480, label: '480p' },
        { value: 720, label: '720p' },
        { value: 1080, label: '1080p' },
        { value: 1440, label: '1440p' },
        { value: 2160, label: '4K' },
      ];
    },
    transcodeCacheOptions() {
      const opts = Array.isArray(this.settings.transcode_cache_gb_options) && this.settings.transcode_cache_gb_options.length
        ? this.settings.transcode_cache_gb_options
        : [0, 2, 5, 10, 20, 50];
      return opts.map(v => {
        const num = Number(v);
        return { value: num, label: num <= 0 ? '不限' : num + ' GB' };
      });
    },
    transcodeCacheCapLabel() {
      const cap = Number(this.transcodeCacheMaxGb || 0);
      return cap <= 0 ? '不限' : cap + ' GB';
    },
  },
  methods: {
    fmtSize(n) {
      let size = Number(n || 0);
      if (size < 1024) return size + ' B';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' KB';
      size /= 1024;
      if (size < 1024) return size.toFixed(1) + ' MB';
      return (size / 1024).toFixed(2) + ' GB';
    },
    toggleDataSection() {
      this.showData = !this.showData;
      if (this.showData) this.loadSettings();
    },

    togglePlayback() {
      this.showPlayback = !this.showPlayback;
      if (this.showPlayback) this.loadSettings();
    },

    async setTranscodeQuality(value) {
      if (this.transcodeSaving || this.transcodeQuality === value) return;
      this.transcodeSaving = true;
      try {
        const res = await api(this.serverUrl, '/api/settings/transcode', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ max_height: value }),
        });
        this.transcodeQuality = value;
        this.settings.transcode_max_height = value;
        if (res && res.message) this.migrateMsg = res.message;
      } catch (e) {
        alert('保存播放画质失败: ' + e.message);
      } finally {
        this.transcodeSaving = false;
      }
    },

    reasonText(reason) {
      return ({ user: '手动排除', missing: '磁盘不可达', empty: '空目录' })[reason] || (reason || '已排除');
    },

    async toggleExcluded() {
      this.showExcluded = !this.showExcluded;
      if (!this.showExcluded) return;
      this.excludedLoading = true;
      try {
        const data = await api(this.serverUrl, '/api/units/excluded');
        this.excludedUnits = data.units || [];
      } catch (e) {
        this.excludedUnits = [];
      } finally {
        this.excludedLoading = false;
      }
    },

    async restoreExcluded(unit) {
      if (!confirm('恢复「' + unit.name + '」到媒体库？')) return;
      try {
        await api(this.serverUrl, '/api/units/' + unit.id + '/restore', { method: 'POST' });
        this.excludedUnits = this.excludedUnits.filter(x => x.id !== unit.id);
      } catch (e) { alert('恢复失败: ' + e.message); }
    },

    async toggleTags() {
      this.showTags = !this.showTags;
      if (!this.showTags) return;
      await this.loadTags();
    },

    async loadTags() {
      this.tagsLoading = true;
      try {
        const data = await api(this.serverUrl, '/api/tags');
        this.tags = data.tags || [];
      } catch (e) {
        this.tags = [];
      } finally {
        this.tagsLoading = false;
      }
    },

    async addTag() {
      const name = prompt('新标签名称');
      if (!name || !name.trim()) return;
      try {
        await api(this.serverUrl,
          '/api/tags?name=' + encodeURIComponent(name.trim()), { method: 'POST' });
        await this.loadTags();
      } catch (e) { alert('新建失败: ' + e.message); }
    },

    async deleteTag(tag) {
      if (!confirm('删除标签「' + tag.name + '」？文件本身不会被删除。')) return;
      try {
        await api(this.serverUrl, '/api/tags/' + tag.id, { method: 'DELETE' });
        this.tags = this.tags.filter(t => t.id !== tag.id);
      } catch (e) { alert('删除失败: ' + e.message); }
    },

    async loadSettings() {
      try {
        this.settings = await api(this.serverUrl, '/api/settings');
        const height = Number(this.settings.transcode_max_height);
        if (Number.isFinite(height)) this.transcodeQuality = height;
        const maxGb = Number(this.settings.transcode_cache_max_gb);
        if (Number.isFinite(maxGb)) this.transcodeCacheMaxGb = maxGb;
      } catch (e) { /* 旧版服务端无该端点 */ }
      try {
        // “关于”里要看版本/构建时间：平板上跑的包是不是旧的，一眼就能判断
        this.features = await api(this.serverUrl, '/api/features');
      } catch (e) { /* 旧版服务端 */ }
    },
    migrateDataRoot() {
      this.migrateMsg = '';
      this.pickerMode = 'data';
    },
    changeThumbDir() {
      this.migrateMsg = '';
      this.pickerMode = 'thumb';
    },
    async clearThumbCache() {
      if (!confirm('清空缩略图缓存？下次浏览会重新生成（大库会慢一阵）。')) return;
      try {
        const res = await api(this.serverUrl, '/api/settings/clear-thumbnail-cache', { method: 'POST' });
        alert(res.message || '缩略图缓存已清理');
        await this.loadSettings();
      } catch (e) { alert('清理失败: ' + e.message); }
    },
    async setTranscodeCacheCap(value) {
      if (this.transcodeCacheSaving || this.transcodeCacheMaxGb === value) return;
      this.transcodeCacheSaving = true;
      try {
        const res = await api(this.serverUrl, '/api/settings/transcode', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ max_cache_gb: value }),
        });
        this.transcodeCacheMaxGb = value;
        this.settings.transcode_cache_max_gb = value;
        if (res && res.message) this.migrateMsg = res.message;
        await this.loadSettings();
      } catch (e) {
        alert('保存转码缓存上限失败: ' + e.message);
      } finally {
        this.transcodeCacheSaving = false;
      }
    },
    async clearTranscodeCache() {
      if (!confirm('清空转码缓存？下次播放非浏览器直放格式时会自动重新转码（不影响原视频）。')) return;
      this.transcodeCacheSaving = true;
      try {
        const res = await api(this.serverUrl, '/api/settings/clear-transcode-cache', { method: 'POST' });
        this.migrateMsg = (res && res.message) || '转码缓存已清理';
        alert(this.migrateMsg);
        await this.loadSettings();
      } catch (e) {
        alert('清理失败: ' + e.message);
      } finally {
        this.transcodeCacheSaving = false;
      }
    },
    pickerTitle() {
      if (this.pickerMode === 'data') return '迁移数据到';
      if (this.pickerMode === 'mark') return '标记为资源单元';
      return '缩略图目录改为';
    },
    async onDirPicked(path) {
      const mode = this.pickerMode;
      this.pickerMode = '';
      if (!path) return;
      if (mode === 'mark') {
        if (!confirm('把该目录标记为资源单元？\n' + path
            + '\n\n只影响媒体库识别，不移动任何文件。')) return;
        try {
          const res = await api(this.serverUrl, '/api/units/mark', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ folder_path: path }),
          });
          this.migrateMsg = res.message || ('已标记：' + path);
        } catch (e) {
          this.migrateMsg = '标记失败: ' + e.message;
        }
        return;
      }
      // 选数据位置时先探测：该目录是不是"已经有一份数据"（电脑迁到移动硬盘、
      // 插到平板接着用）。已有数据只能"接管"，绝不能用迁移把这份数据覆盖掉。
      let probe = null;
      if (mode === 'data') {
        try {
          probe = await api(this.serverUrl,
            '/api/settings/data-root/probe?path=' + encodeURIComponent(path));
        } catch (e) { /* 探测失败就按普通迁移走，服务端还有二次拦截 */ }
      }
      let body = { path: path, mode: 'copy' };
      if (mode === 'data' && probe && probe.is_data_root) {
        if (probe.is_current) {
          this.migrateMsg = '这就是当前正在使用的数据目录，无需操作';
          return;
        }
        if (!confirm('该目录里已经有一份数据：\n' + path
            + '\n\n单元 ' + probe.units + ' 个 / 文件 ' + probe.files
            + ' 个（接管前会自动备份一次数据库）\n\n'
            + '【确定】= 接管这份数据（不复制、不覆盖）\n'
            + '【取消】= 什么都不做')) return;
        body = { path: path, mode: 'adopt' };
      } else {
        if (!confirm((mode === 'data' ? '把数据（数据库/缩略图/访问密码）复制到：\n'
                      : '把缩略图缓存目录改为：\n') + path
          + (mode === 'data' ? '\n\n需要重启程序后生效（源数据保留）。' : '')
          + '\n\n确定继续？')) return;
      }
      this.migrating = true;
      // 复制缩略图可能要一两分钟：先给出明确状态，否则用户以为没反应就关页面
      this.migrateMsg = body.mode === 'adopt'
        ? '正在接管该目录里的数据…' : '正在复制数据（缩略图多时需一两分钟），请不要关闭页面…';
      try {
        const endpoint = mode === 'data'
          ? '/api/settings/data-root' : '/api/settings/thumbnail-cache';
        const res = await api(this.serverUrl, endpoint, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        this.migrateMsg = (res.message || '完成')
          + (res.restart_required ? '（需重启程序）' : '');
        await this.loadSettings();
      } catch (e) {
        this.migrateMsg = '失败: ' + e.message;
      } finally { this.migrating = false; }
    },
    openHeic() { this.$router.push('/heic'); },
    /** 跳数据目录向导（选盘符/接管/新建都在那里做）。 */
    openSetup() { this.$router.push('/setup'); },
    disconnect() {
      if (confirm('确定断开连接？')) this.$emit('disconnected');
    },
    changePin() {
      this.pinOld = '';
      this.pinNew = '';
      this.pinConfirm = '';
      this.pinChangeError = '';
      this.showPinDialog = true;
    },
    async submitChangePin() {
      if (this.pinNew.length > 4) { this.pinChangeError = '密码最长4位'; return; }
      if (this.hasPin && !this.pinOld) { this.pinChangeError = '请输入当前密码'; return; }
      if (this.pinNew && this.pinNew !== this.pinConfirm) { this.pinChangeError = '两次输入不一致'; return; }
      this.pinChanging = true;
      this.pinChangeError = '';
      try {
        const res = await api(this.serverUrl, '/api/auth/change-pin', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ old_pin: this.pinOld, new_pin: this.pinNew }),
        });
        this.pinEnabled = res.pin_required || false;
        this.showPinDialog = false;
        if (this.pinEnabled) {
          // 服务端已使全部令牌失效：清除本地令牌并回到锁屏（用新密码进入）
          setAuthToken(this.serverUrl, '');
          window.dispatchEvent(new CustomEvent('media-auth-expired', { detail: { server: this.serverUrl } }));
        }
        // 取消密码（pin_required=false）时服务端不再要求鉴权：
        // 若也清令牌+锁屏，会永久卡在锁屏（verify 恒 400「未配置访问密码」）
      } catch (e) {
        this.pinChangeError = e.message || '修改失败';
      } finally {
        this.pinChanging = false;
      }
    },
  },
  async mounted() {
    try {
      const auth = await api(this.serverUrl, '/api/auth/status');
      this.pinEnabled = auth.pin_required || false;
    } catch (e) { this.pinEnabled = false; }
    // 服务端可能正在转换（本页只是入口）：先看本会话镜像，再问一次服务端
    this.heicRunning = !!_heicRun.running;
    if (!this.heicRunning) {
      try {
        const t = await api(this.serverUrl, '/api/heic/active-task');
        this.heicRunning = !!(t && t.task_id);
      } catch (e) { /* 旧版服务端无该端点：忽略 */ }
    }
    this.loadSettings();
  }
};

/* 恢复文件列表滚动位置：优先锚定到文件 id，降级像素值 */
function _restoreFileScroll() {
  const main = document.querySelector('.app-main');
  if (!main) return;
  if (_fileScrollAnchor) {
    // 尝试定位到锚定文件的缩略图
    const items = document.querySelectorAll('.feed-item');
    for (const item of items) {
      const img = item.querySelector('img');
      if (img) {
        const src = img.getAttribute('src') || '';
        const m = src.match(/\/files\/(\d+)\/thumbnail/);
        if (m && parseInt(m[1]) === _fileScrollAnchor) {
          item.scrollIntoView({ block: 'start' });
          // 校正 header 遮挡偏移
          const header = document.querySelector('.feed-header');
          if (header) main.scrollTop -= header.offsetHeight + 8;
          _fileScrollAnchor = null;
          _fileScrollTop = 0;
          return;
        }
      }
    }
  }
  // 降级：像素值恢复 + 多次重试微调（图片懒加载可能导致布局偏移）
  if (_fileScrollTop > 0) {
    const target = _fileScrollTop;
    main.scrollTop = target;
    let retries = 0;
    const adjust = () => {
      if (main.scrollTop < target && retries < 5) {
        main.scrollTop = target;
        retries++;
        requestAnimationFrame(adjust);
      }
    };
    requestAnimationFrame(adjust);
    _fileScrollTop = 0;
  }
  _fileScrollAnchor = null;
}

/* 恢复查重列表滚动位置：分组子项是异步加载的，展开后高度会变，故多次微调 */
function _restoreDedupScroll(target) {
  const main = document.querySelector('.app-main');
  if (!main || !target) return;
  main.scrollTop = target;
  let retries = 0;
  const adjust = () => {
    if (main.scrollTop < target && retries < 8) {
      main.scrollTop = target;
      retries++;
      requestAnimationFrame(adjust);
    }
  };
  requestAnimationFrame(adjust);
}

