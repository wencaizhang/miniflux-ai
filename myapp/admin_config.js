/* 管理台配置表单：按实际配置规则生成控件，跟踪字段修改并与 YAML 源码共用保存流程。 */

const config = { saved: null, busy: false, mode: 'visual', group: 'miniflux', agent: '', changes: new Map() };
const scheduleHint = '修改定时安排后需重启 miniflux_ai 生效。';
const configGroups = [
  ['miniflux', 'Miniflux 连接', scheduleHint, [
    ['base_url', 'Miniflux 地址', 'text', '容器之间通常使用服务名和内部端口。'],
    ['schedule_interval', '未读轮询间隔', 'interval', '自动间隔会根据 Webhook 签名密钥的配置决定。'],
    ['api_key', 'API 密钥', 'secret'],
    ['webhook_secret', 'Webhook 签名密钥', 'secret'],
  ]],
  ['llm', 'AI 模型', '设置接口、模型和请求限制。', [
    ['provider', '服务商', 'choice', '', ['openai', 'gemini']],
    ['model', '模型名称', 'text', '填写服务商提供的模型 ID。'],
    ['base_url', '接口地址', 'text'],
    ['api_key', 'API 密钥', 'secret'],
    ['max_length', '正文长度上限', 'integer', '', '字符'],
    ['timeout', '请求超时', 'number', '', '秒'],
    ['max_workers', '并发请求数', 'integer', '', '个'],
    ['RPM', '请求频率上限', 'integer', '', '次/分钟'],
    ['extra_params', '扩展请求参数', 'json', '可选。填写 JSON 对象，用于传递服务商的额外参数。'],
  ]],
  ['agents', '摘要与翻译', '编辑提示词、正文样式及订阅源匹配规则。'],
  ['ai_news', 'AI 日报', scheduleHint, [
    ['enabled', '每天生成 AI 日报', 'switch', '关闭后保留已设的生成时间。'],
    ['url', '日报 RSS 服务地址', 'text'],
    ['schedule', '每天生成时间', 'times', '按容器时区执行。'],
    ['prompts.greeting', '问候语提示词', 'textarea'],
    ['prompts.summary', '日报总览提示词', 'textarea'],
    ['prompts.summary_block', '新闻分类提示词', 'textarea'],
  ]],
  ['image_prefetch', '图片预热', '控制预热范围、下载和缓存。开启后会按规则改写文章内的图片地址。', [
    ['mode', '图片预热', 'switch', '', ['off', 'on']],
    ['include_read', '同时处理已读文章', 'switch'],
    ['feeds.allow_list', '参与预热的订阅源', 'allow'],
    ['feeds.deny_list', '排除的订阅源', 'feeds', '参与范围选为全部时生效，支持自定义匹配规则。'],
    ['image_attrs', '识别图片的 HTML 属性', 'list', '例如 src、data-src。'],
    ['image_domains', '图片域名范围', 'domains', '指定域名时可填写公网域名，例如 *.example.com。'],
    ['proxy_base_url', '图片代理地址', 'text'],
    ['storage.dir', '缓存目录', 'text'],
    ['storage.max_size', '缓存容量上限', 'size', '留空使用默认值 2 GB。', ['2', 'GB']],
    ['storage.max_age_days', '按天清理缓存', 'retention', '关闭后仍按容量和已读清理设置执行。'],
    ['storage.cleanup_read', '自动清理已读图片', 'switch', '随预热执行，未读文章共用的图片会保留。'],
    ['storage.read_retention_days', '已读图片保留天数', 'integer', '从已读文章最近变更起算，默认 1 天，填 0 表示下次预热即可清理。', '天'],
    ['workers', '下载并发数', 'integer', '', '个'],
    ['timeout', '单张图片超时', 'number', '', '秒'],
    ['max_bytes', '单张图片大小上限', 'size', '留空使用默认值 20 MB。', ['20', 'MB']],
  ]],
  ['feeds_status', '订阅源检查', scheduleHint, [
    ['enabled', '每天检查订阅源', 'switch'],
    ['schedule', '每天检查时间', 'time'],
    ['url', '状态 RSS 服务地址', 'text', '留空时可省略此项，以沿用日报服务地址。'],
  ]],
  ['system', '系统', '调整应用日志级别。', [
    ['log_level', '日志级别', 'choice', '', ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']],
  ]],
];
const agentFields = [
  ['enabled', '启用此任务', 'switch', '关闭后不再用此提示词处理文章，提示词和规则会保留。'],
  ['title', '正文标题', 'text'],
  ['style_block', '正文呈现', 'toggle', '', [false, true], ['Markdown 排版', '引用块']],
  ['prompt', '处理提示词', 'textarea', '提示词决定任务如何生成正文。'],
  ['allow_list', '参与处理的订阅源', 'allow'],
  ['deny_list', '排除的订阅源', 'feeds', '参与范围选为全部时生效，支持自定义匹配规则。'],
];

/**
 * 创建表单元素，所有来自配置的数据均通过文本属性写入。
 * @param {string} tag 元素名
 * @param {string} [className] 样式类
 * @param {string} [label] 元素文字
 * @returns {HTMLElement} 新元素
 */
function cfgNode(tag, className = '', label = '') {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = label;
  if (tag === 'button') node.type = 'button';
  return node;
}

/**
 * 按路径查找配置键；代理名称可能包含点，因此始终按数组传递。
 * @param {object} source 原始配置
 * @param {string[]} path 字段路径
 * @returns {*} 当前值，缺省时为 undefined
 */
function rawConfigValue(source, path) {
  return path.reduce((node, key) => node && Object.hasOwn(node, key) ? node[key] : undefined, source);
}

/**
 * 合并表单中尚未保存的单项值和代理新增操作。
 * @param {string[]} path 字段路径
 * @returns {*} 当前草稿值
 */
function draftConfigValue(path) {
  const change = config.changes.get(JSON.stringify(path));
  if (change) return change.value;
  if (path[0] === 'agents' && path.length > 2) {
    const agent = config.changes.get(JSON.stringify(path.slice(0, 2)));
    if (agent) return rawConfigValue(agent.value, path.slice(2));
  }
  return rawConfigValue(config.saved?.values, path);
}

/** @returns {boolean} 当前配置是否有未保存的修改 */
function isDirty() {
  if (!config.saved) return false;
  return config.changes.size > 0 || $('cfg-text').value !== config.saved.text;
}

/**
 * 同步保存按钮、编辑模式和表单可用状态。
 * @returns {void}
 */
function updateConfig() {
  const dirty = isDirty();
  const state = config.busy ? '处理中' : !config.saved ? '未载入' : dirty ? '未保存' : '已同步';
  if ($('cfg-state').textContent !== state) $('cfg-state').textContent = state;
  $('cfg-state').dataset.tone = dirty ? 'warn' : config.saved ? 'ok' : '';
  $('btn-save').disabled = config.busy || !dirty;
  $('btn-reload').disabled = config.busy;
  $('cfg-fieldset').disabled = config.busy;
  const groupToggle = $('cfg-group-switch').querySelector('.cfg-switch');
  if (groupToggle) groupToggle.disabled = config.busy;
  $('cfg-text').readOnly = config.busy;
  $('cfg-visual-mode').disabled = config.busy || !config.saved?.values;
  $('cfg-source-mode').disabled = config.busy || !config.saved;
  $('cfg-visual-mode').setAttribute('aria-pressed', String(config.mode === 'visual'));
  $('cfg-source-mode').setAttribute('aria-pressed', String(config.mode === 'source'));
  $('cfg-loading').hidden = !!config.saved;
  $('cfg-source').hidden = !config.saved || config.mode !== 'source';
  $('cfg-visual').hidden = !config.saved?.values || config.mode !== 'visual';
  for (const button of $('cfg-nav').children) {
    button.dataset.edited = String([...config.changes.values()].some(change => change.group === button.dataset.group));
  }
}

/**
 * 记录一项变更与校验结果；恢复原值时自动去掉该项草稿。
 * @param {string[]} path 字段路径
 * @param {*} value 待保存值，undefined 表示删除
 * @param {string} [error] 校验错误
 * @param {string} [control] 对应输入控件标识
 * @returns {void}
 */
function changeConfig(path, value, error = '', control = '') {
  const key = JSON.stringify(path);
  const original = rawConfigValue(config.saved.values, path);
  if (!error && JSON.stringify(original) === JSON.stringify(value)) config.changes.delete(key);
  else config.changes.set(key, { path, value, error, control, group: config.group });
  updateConfig();
}

/**
 * 匹配配置支持的环境变量引用，保留变量名和缺省值。
 * @param {*} value 待比较的表单值
 * @returns {boolean} 是否为完整环境变量引用
 */
function isConfigReference(value) {
  return typeof value === 'string' && /^\$\{[A-Z_][A-Z0-9_]*(?::-[^}]*)?\}$/.test(value);
}

/**
 * 生成环境变量字段的显示值和来源说明，密钥只展示是否已配置。
 * @param {string[]} path 字段路径
 * @param {string} reference 已保存的完整引用
 * @param {boolean} secret 是否为密钥字段
 * @returns {{value: string, status: string, source: string}} 预览文本和来源
 */
function configReferencePreview(path, reference, secret) {
  const name = reference.match(/^\$\{([A-Z_][A-Z0-9_]*)/)[1];
  const preview = config.saved.references?.[path.join('.')];
  const source = '环境变量 · ' + name;
  if (!preview) return { value: '', status: '由环境变量提供', source };
  if (preview.source === 'missing') return { value: '', status: '变量未设置', source };
  const description = preview.source === 'default' ? '默认值 · ' + name : source;
  return {
    value: secret ? '' : preview.value ?? '',
    status: preview.configured ? '已配置' : '未配置',
    source: description,
  };
}

/**
 * 添加一项下拉选择。
 * @param {HTMLSelectElement} select 目标控件
 * @param {string} value 选项值
 * @param {string} label 选项文字
 * @returns {void}
 */
function cfgOption(select, value, label) {
  const option = cfgNode('option', '', label);
  option.value = value;
  select.append(option);
}

/**
 * 在输入框右侧显示固定单位，并让辅助技术同时读出单位与字段说明。
 * @param {HTMLInputElement} input 已设置标识及说明的输入框
 * @param {string} unit 固定显示的计量单位
 * @returns {HTMLElement} 带单位的输入控件
 */
function configInputWithUnit(input, unit) {
  const suffix = cfgNode('span', 'cfg-input-unit', unit);
  suffix.id = input.id + '-unit';
  input.setAttribute('aria-describedby', suffix.id + ' ' + input.getAttribute('aria-describedby'));

  const control = cfgNode('div', 'cfg-unit-control');
  control.append(input, suffix);
  return control;
}

/**
 * 构建原生键盘可操作的开关，状态由复选框提供。
 * @param {string} id 控件标识
 * @param {boolean} checked 初始启用状态
 * @param {Function} onChange 更新配置草稿的回调
 * @returns {HTMLInputElement} 可关联标签的开关
 */
function configSwitch(id, checked, onChange) {
  const input = cfgNode('input', 'cfg-switch');
  input.type = 'checkbox';
  input.id = id;
  input.setAttribute('role', 'switch');
  input.checked = checked;
  input.addEventListener('change', () => onChange(input.checked));
  return input;
}

/**
 * 渲染轮询间隔的预设和自定义值，继续使用原有的分钟数配置。
 * @param {HTMLElement} field 字段容器
 * @param {string} id 下拉框标识
 * @param {*} value 当前草稿
 * @param {*} savedValue 已保存的间隔
 * @param {Function} commit 草稿更新回调
 * @returns {void}
 */
function renderConfigInterval(field, id, value, savedValue, commit) {
  const presets = ['1', '5', '15', '30'];
  const savedAuto = savedValue == null || savedValue === 0;
  const mode = cfgNode('select', 'cfg-input');
  mode.id = id;
  mode.setAttribute('aria-describedby', id + '-hint ' + id + '-error');
  cfgOption(mode, 'auto', '自动');
  presets.forEach(minutes => cfgOption(mode, minutes, minutes + ' 分钟'));
  cfgOption(mode, 'custom', '自定义');
  mode.value = value == null || value === 0 ? 'auto' : presets.includes(String(value)) ? String(value) : 'custom';

  const amount = cfgNode('input', 'cfg-input');
  amount.id = id + '-custom';
  amount.inputMode = 'numeric';
  amount.value = mode.value === 'custom' ? value : '';
  amount.setAttribute('aria-label', '自定义轮询间隔');
  amount.setAttribute('aria-describedby', id + '-error');
  const custom = configInputWithUnit(amount, '分钟');
  custom.hidden = mode.value !== 'custom';

  /** @returns {void} 校验自定义间隔并更新草稿。 */
  const update = () => {
    const raw = amount.value.trim();
    const minutes = Number(raw);
    const valid = isConfigReference(raw) || (Number.isSafeInteger(minutes) && minutes > 0);
    commit(valid && !isConfigReference(raw) ? minutes : raw, valid ? '' : '请输入大于 0 的分钟数。');
  };
  mode.addEventListener('change', () => {
    custom.hidden = mode.value !== 'custom';
    if (custom.hidden) {
      commit(mode.value === 'auto' ? savedAuto ? savedValue : undefined : Number(mode.value));
    } else {
      update();
      amount.focus();
    }
  });
  amount.addEventListener('input', update);
  field.append(mode, custom);
}

/**
 * 渲染按天清理开关。关停时写入 0，省略天数时使用服务默认 30 天。
 * @param {HTMLElement} field 字段容器
 * @param {HTMLLabelElement} label 开关标签
 * @param {string} id 开关标识
 * @param {*} value 当前草稿
 * @param {*} savedValue 已保存的保留天数
 * @param {Function} commit 草稿更新回调
 * @returns {void}
 */
function renderConfigRetention(field, label, id, value, savedValue, commit) {
  const amount = cfgNode('input', 'cfg-input');
  amount.id = id + '-days';
  amount.inputMode = 'numeric';
  amount.placeholder = '30';
  amount.value = value == null || Number(value) <= 0 ? Number(savedValue) > 0 ? savedValue : '' : value;
  amount.setAttribute('aria-describedby', id + '-error');
  const days = cfgNode('label', 'field', '缓存保留时长');
  days.htmlFor = amount.id;
  days.append(configInputWithUnit(amount, '天'));

  /** @returns {void} 校验启用后的保留天数并更新草稿。 */
  const update = () => {
    const raw = amount.value.trim();
    if (!raw) return commit(undefined);
    const count = Number(raw);
    const valid = Number.isSafeInteger(count) && count > 0;
    commit(valid ? count : raw, valid ? '' : '请输入大于 0 的天数。');
  };
  // 缺省使用 30 天，显式 null 与 0 都表示关闭按天清理。
  const enabled = value === undefined || !(Number(value) <= 0);
  const toggle = configSwitch(id, enabled, checked => {
    days.hidden = !checked;
    if (checked) update();
    else commit(savedValue !== undefined && Number(savedValue) <= 0 ? savedValue : 0);
  });
  toggle.setAttribute('aria-describedby', id + '-hint ' + id + '-error');
  label.classList.add('cfg-switch-line');
  label.append(toggle);
  days.hidden = !enabled;
  amount.addEventListener('input', update);
  field.append(days);
}

const sizeUnits = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4 };
const sizeNumber = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;
const sizeDisplay = new Intl.NumberFormat('en-US', { useGrouping: false, maximumSignificantDigits: 17 });

/**
 * 统一换算旧配置中的字节数、短单位和完整单位。
 * @param {string|number} value YAML 中的容量
 * @returns {number|null} 换算后的字节数，特殊写法返回 null
 */
function configSizeBytes(value) {
  if (typeof value === 'number') return value;
  if (typeof value !== 'string') return null;
  const match = value.trim().match(/^(.*?)\s*([KMGT]B?|B)?$/i);
  if (!match || !sizeNumber.test(match[1])) return null;
  if (!match[2] && !/^[+-]?\d+$/.test(match[1])) return null;
  const suffix = match[2]?.toUpperCase() || 'B';
  const bytes = Number(match[1]) * sizeUnits[suffix.endsWith('B') ? suffix : suffix + 'B'];
  return Number.isFinite(bytes) ? bytes : null;
}

/**
 * 按字段的固定单位显示容量，修改时组合为服务支持的 YAML 值。
 * @param {HTMLElement} field 表单字段
 * @param {string} id 数值控件标识
 * @param {*} value 当前草稿值
 * @param {*} savedValue 原始 YAML 值
 * @param {string[]} defaults 缺省数值与单位
 * @param {boolean} hasError 当前草稿是否校验失败
 * @param {function} commit 更新草稿并显示校验结果的回调
 * @returns {boolean} 是否需要改用 YAML 源码编辑
 */
function renderConfigSize(field, id, value, savedValue, defaults, hasError, commit) {
  const amount = cfgNode('input', 'cfg-input');
  amount.id = id;
  amount.inputMode = 'decimal';
  amount.setAttribute('aria-describedby', id + '-hint ' + id + '-error');
  const [defaultAmount, unit] = defaults;
  const multiplier = sizeUnits[unit];
  amount.placeholder = defaultAmount;

  const currentBytes = hasError ? null : configSizeBytes(value);
  if (!hasError && value != null && currentBytes === null) {
    amount.value = isConfigReference(value) ? '由环境变量提供' : '使用自定义配置';
    amount.readOnly = true;
    amount.classList.add('cfg-inherited');
    field.append(amount);
    return true;
  }

  // 保留无效草稿原文，旧容量换算后也无需改写已保存的 YAML。
  amount.value = hasError ? value : currentBytes === null ? '' : sizeDisplay.format(currentBytes / multiplier);
  /** @returns {void} 校验容量后更新草稿，留空时恢复默认设置。 */
  const updateSize = () => {
    const raw = amount.value.trim().replace(',', '.');
    if (!raw) return commit(savedValue == null ? savedValue : undefined);
    const bytes = Number(raw) * multiplier;
    if (!sizeNumber.test(raw) || bytes < 0 || (bytes > 0 && bytes < 1) || !Number.isSafeInteger(Math.trunc(bytes))) {
      return commit(amount.value, '请输入有效的容量，最小单位为字节。');
    }
    commit(bytes === configSizeBytes(savedValue) ? savedValue : raw + unit);
  };
  amount.addEventListener('input', updateSize);

  field.append(configInputWithUnit(amount, unit));
  return false;
}

/**
 * 按需从真实 Miniflux 加载订阅源，勾选后写入现有的订阅地址匹配规则。
 * @param {string} label 所在规则组名称
 * @param {Function} getRules 读取当前规则的回调
 * @param {Function} selectFeed 更新勾选状态对应规则的回调
 * @returns {{node: HTMLDetailsElement, refresh: Function}} 选择器与校准勾选状态的方法
 */
function configFeedPicker(label, getRules, selectFeed) {
  const node = cfgNode('details', 'cfg-feed-picker');
  const summary = cfgNode('summary', '', '从 Miniflux 选择订阅源');
  const search = cfgNode('input', 'cfg-input');
  search.type = 'search';
  const searchLabel = cfgNode('label', 'field', '搜索订阅源');
  searchLabel.append(search);
  const status = cfgNode('p', 'hint');
  status.setAttribute('role', 'status');
  const results = cfgNode('div', 'cfg-feed-results');
  results.setAttribute('role', 'group');
  results.setAttribute('aria-label', label + ' · Miniflux 订阅源');
  const retry = cfgNode('button', 'button quiet', '重试');
  retry.hidden = true;
  node.append(summary, searchLabel, status, results, retry);
  let feeds;
  let loading = false;

  /** @returns {void} 根据当前规则校准勾选，保留键盘所在的选项。 */
  const refresh = () => {
    const rules = new Set(getRules());
    for (const checkbox of results.querySelectorAll('input')) checkbox.checked = rules.has(checkbox.value);
  };
  /** @returns {void} 按标题或地址过滤已加载的订阅源。 */
  const renderResults = () => {
    if (!feeds) return;
    const query = search.value.trim().toLocaleLowerCase();
    const matches = feeds.filter(({ title, url }) => (title + ' ' + url).toLocaleLowerCase().includes(query));
    results.replaceChildren();
    for (const { title, url } of matches.slice(0, 80)) {
      const row = cfgNode('label', 'cfg-feed-option');
      const checkbox = cfgNode('input');
      checkbox.type = 'checkbox';
      checkbox.value = url;
      checkbox.addEventListener('change', () => selectFeed(url, checkbox.checked));
      const name = cfgNode('span', '', title);
      name.append(cfgNode('small', 'hint', url));
      row.append(checkbox, name);
      results.append(row);
    }
    status.textContent = !matches.length ? '没有找到订阅源。'
      : matches.length > 80 ? '匹配 ' + matches.length + ' 个，继续输入可缩小范围。' : matches.length + ' 个订阅源';
    refresh();
  };
  /** @returns {Promise<void>} 异步读取订阅源并反馈连接错误，保留现有规则。 */
  const load = async () => {
    if (feeds || loading) return;
    loading = true;
    retry.hidden = true;
    status.textContent = '正在读取订阅源…';
    try {
      const data = await api('/config/feeds');
      feeds = [...new Map(data.feeds.map(feed => [feed.url, feed])).values()]
        .sort((left, right) => left.title.localeCompare(right.title, 'zh-CN'));
      renderResults();
    } catch (error) {
      if (error.name !== 'AbortError') {
        status.textContent = error.message;
        retry.hidden = false;
      }
    } finally {
      loading = false;
    }
  };
  node.addEventListener('toggle', () => { if (node.open) load(); });
  retry.addEventListener('click', load);
  search.addEventListener('input', renderResults);
  return { node, refresh };
}

/**
 * 生成列表编辑器；允许列表显式区分全部、按规则匹配和全部跳过。
 * @param {HTMLElement} region 列表容器
 * @param {string} id 字段控件标识
 * @param {string} label 字段名称
 * @param {string} kind 列表类型
 * @param {*} value 当前配置值
 * @param {Function} commit 记录字段草稿及错误
 * @param {boolean} [invalidDraft] 是否需要恢复未填写完成的规则范围
 * @returns {void}
 */
function renderConfigList(region, id, label, kind, value, commit, invalidDraft = false) {
  const hasScope = kind === 'allow';
  const isDomains = kind === 'domains';
  const isTime = kind === 'times';
  let values = Array.isArray(value) ? [...value] : [];
  let scope = isDomains ? values.length || invalidDraft ? 'match' : 'all'
    : !hasScope || values.length ? 'match' : value == null ? 'all' : 'none';
  const list = cfgNode('div', 'cfg-list');
  const add = cfgNode('button', 'button cfg-add', isTime ? '添加时间' : isDomains ? '添加域名' : '添加一项');
  const picker = (hasScope || kind === 'feeds') ? configFeedPicker(label, () => values, (url, checked) => {
    if (checked && !values.includes(url)) {
      const blank = values.indexOf('');
      if (blank < 0) values.push(url);
      else values[blank] = url;
    } else if (!checked) {
      values = values.filter(rule => rule !== url);
      if (hasScope && !values.length) values.push('');
    }
    sync();
    renderRows();
  }) : null;

  const sync = () => {
    const invalid = values.some(item => !String(item).trim() ||
      (isTime && !isConfigReference(item) && !/^([01]\d|2[0-3]):[0-5]\d$/.test(item)));
    const error = scope !== 'match' ? '' : isDomains && !values.some(item => String(item).trim())
      ? '请至少填写一个允许的图片域名。'
      : !invalid ? '' : isTime ? '请填写完整的 24 小时时间。' : '请填写每项内容，或移除空白项。';
    commit(scope === 'all' ? null : scope === 'none' ? [] : [...values], error);
    picker?.refresh();
  };

  const renderRows = (focusIndex) => {
    list.replaceChildren();
    list.hidden = add.hidden = scope !== 'match';
    if (picker) picker.node.hidden = scope !== 'match';
    if (scope !== 'match') return;
    values.forEach((value, index) => {
      const row = cfgNode('div', 'cfg-list-row');
      const input = cfgNode('input', 'cfg-input');
      input.value = value ?? '';
      input.type = isTime && !isConfigReference(value) ? 'time' : 'text';
      input.setAttribute('aria-label', label + ' · 第 ' + (index + 1) + ' 项');
      input.addEventListener('input', () => {
        values[index] = input.value.trim();
        sync();
      });
      const remove = cfgNode('button', 'button quiet', '移除');
      remove.setAttribute('aria-label', '移除' + label + '第 ' + (index + 1) + ' 项');
      remove.addEventListener('click', () => {
        values.splice(index, 1);
        if (hasScope && values.length === 0) values.push('');
        sync();
        renderRows(Math.min(index, values.length - 1));
      });
      row.append(input, remove);
      list.append(row);
    });
    if (focusIndex !== undefined) (list.children[focusIndex]?.firstChild || add).focus();
  };

  if (hasScope || isDomains) {
    const select = cfgNode('select', 'cfg-input');
    select.id = id;
    cfgOption(select, 'all', isDomains ? '允许公网图床' : '全部订阅源（应用排除规则）');
    cfgOption(select, 'match', isDomains ? '仅允许指定域名' : '只匹配下方规则的订阅源');
    if (hasScope) cfgOption(select, 'none', '不处理任何订阅源');
    select.value = scope;
    select.addEventListener('change', () => {
      scope = select.value;
      if (scope === 'match' && values.length === 0) values.push('');
      sync();
      renderRows();
    });
    region.append(select);
  } else {
    add.id = id;
  }

  add.addEventListener('click', () => {
    values.push('');
    sync();
    renderRows(values.length - 1);
  });
  region.append(list, add);
  if (picker) region.append(picker.node);
  renderRows();
}

/**
 * 根据字段类型生成输入控件，记录只修改过的值。
 * @param {string[]} parent 字段父路径
 * @param {Array} definition 字段定义
 * @returns {HTMLElement} 可插入表单的字段区域
 */
function configField(parent, definition) {
  const [key, label, kind, hint = '', settings, labels] = definition;
  const path = [...parent, ...key.split('.')];
  const id = 'cfg-field-' + encodeURIComponent(JSON.stringify(path));
  const legacy = parent[0] === 'agents' && key === 'allow_list' ? [...parent, 'whitelist']
    : parent[0] === 'agents' && key === 'deny_list' ? [...parent, 'blacklist'] : null;
  const current = draftConfigValue(path);
  const value = current ?? (legacy ? draftConfigValue(legacy) : current);
  const savedValue = rawConfigValue(config.saved.values, path);
  const pending = config.changes.get(JSON.stringify(path));
  const reference = ['text', 'secret'].includes(kind) && isConfigReference(savedValue) ? savedValue : null;
  const preview = reference && configReferencePreview(path, reference, kind === 'secret');
  const isInherited = reference !== null && value === reference;
  const required = (parent[0] === 'agents' && ['title', 'prompt', 'style_block'].includes(key))
    || (parent[0] === 'ai_news' && key.startsWith('prompts.') && Boolean(draftConfigValue(['ai_news', 'schedule'])?.length));
  const field = cfgNode('div', 'cfg-field');
  const numeric = kind === 'integer' || kind === 'number';
  const isList = ['list', 'allow', 'times', 'feeds', 'domains'].includes(kind);
  const editableList = isList && (value == null || Array.isArray(value));
  const inputLabel = cfgNode(editableList && !['allow', 'domains'].includes(kind) ? 'p' : 'label', 'cfg-label', label);
  inputLabel.id = id + '-label';
  const detail = cfgNode('p', 'hint', hint);
  const invalid = cfgNode('p', 'hint inline-error');
  if (isList || ['textarea', 'json'].includes(kind)) field.classList.add('span-all');
  if (inputLabel.tagName === 'LABEL') inputLabel.htmlFor = id;
  else {
    field.setAttribute('role', 'group');
    field.setAttribute('aria-labelledby', inputLabel.id);
  }
  detail.id = id + '-hint';
  invalid.id = id + '-error';
  invalid.hidden = true;
  field.append(inputLabel);

  const showError = (error) => {
    invalid.textContent = error;
    invalid.hidden = !error;
    const control = field.querySelector('.cfg-input, .cfg-switch, button');
    if (control) {
      control.setAttribute('aria-invalid', String(!!error));
      if (editableList) control.setAttribute('aria-describedby', detail.textContent ? detail.id + ' ' + invalid.id : invalid.id);
    }
    if (kind === 'interval' || kind === 'retention') {
      field.querySelector('.cfg-unit-control input')?.setAttribute('aria-invalid', String(!!error));
    }
  };
  const commit = (next, error = '') => {
    // 旧白名单会在 allow_list 为空时生效，显式选「全部」也必须清除旧规则。
    if (legacy && key === 'allow_list' && rawConfigValue(config.saved.values, legacy) != null) {
      if (next === null) changeConfig(legacy, undefined);
      else config.changes.delete(JSON.stringify(legacy));
    }
    // 空域名列表显式采用公网模式，撤销草稿时保留原先省略或 null 的写法。
    const nextValue = kind === 'domains' && next === null
      ? savedValue == null ? savedValue : []
      : next;
    changeConfig(path, nextValue, error, id);
    showError(error);
  };

  /**
   * 校验手动填写的纯文本，并将结果写入当前字段草稿。
   * @param {string} text 待覆盖环境变量的文本
   * @returns {void}
   */
  const commitManual = (text) => {
    const error = /\$\{[A-Z_][A-Z0-9_]*(?::-[^}]*)?\}/.test(text)
      ? '环境变量引用可在 YAML 源码中设置。'
      : !text.trim() && !['webhook_secret', 'proxy_base_url'].includes(key) ? '请填写' + label + '。' : '';
    commit(text, error);
  };

  if (editableList) {
    renderConfigList(field, id, label, kind, value, commit, Boolean(pending?.error));
  } else if (kind === 'interval') {
    renderConfigInterval(field, id, value, savedValue, commit);
  } else if (['retention', 'switch'].includes(kind) && isConfigReference(value)) {
    const input = cfgNode('input', 'cfg-input cfg-inherited');
    input.id = id;
    input.value = '由环境变量提供';
    input.readOnly = true;
    detail.textContent = '此项可在 YAML 源码中编辑。';
    input.setAttribute('aria-describedby', detail.id);
    field.append(input);
  } else if (kind === 'retention') {
    renderConfigRetention(field, inputLabel, id, value, savedValue, commit);
  } else if (kind === 'switch') {
    const options = settings || [false, true];
    const fallback = parent[0] === 'ai_news' && Boolean(rawConfigValue(config.saved.values, ['ai_news', 'schedule'])?.length);
    // 处理任务缺省视为启用（与后端 enabled_agents 一致），其余开关仍用各自的缺省规则。
    const checked = raw => raw == null ? (parent[0] === 'agents' ? true : fallback) : settings ? String(raw).trim().toLowerCase() === options[1] : Boolean(raw);
    const toggle = configSwitch(id, checked(value), enabled => {
      commit(enabled === checked(savedValue) ? savedValue : options[Number(enabled)]);
    });
    if (hint) toggle.setAttribute('aria-describedby', detail.id);
    inputLabel.classList.add('cfg-switch-line');
    inputLabel.append(toggle);
  } else if (kind === 'size') {
    if (renderConfigSize(field, id, value, savedValue, settings, Boolean(pending?.error), commit)) {
      detail.textContent = '此项可在 YAML 源码中编辑。';
    }
  } else {
    let input;
    if (kind === 'choice' || kind === 'toggle') {
      input = cfgNode('select', 'cfg-input');
      const options = settings || [false, true];
      if (!required || value == null) cfgOption(input, '', required ? '请选择' : '使用默认值');
      if (value != null && !options.includes(value)) cfgOption(input, 'current', String(value));
      options.forEach((choice, index) => cfgOption(input, String(index), labels?.[index] ?? (choice ? choice === true ? '启用' : String(choice) : '关闭')));
      input.value = value == null ? '' : options.includes(value) ? String(options.indexOf(value)) : 'current';
      input.addEventListener('change', () => commit(input.value === '' ? undefined : input.value === 'current' ? value : options[Number(input.value)]));
    } else {
      input = cfgNode(['textarea', 'json'].includes(kind) ? 'textarea' : 'input', 'cfg-input');
      input.value = kind === 'json' && value != null && !pending?.error ? JSON.stringify(value, null, 2) : value ?? '';
      if (kind === 'time' && !isConfigReference(value)) input.type = 'time';
      if (isInherited) {
        input.value = preview.value || preview.status;
        input.readOnly = true;
        input.classList.add('cfg-inherited');
      } else if (kind === 'secret') {
        input.type = 'password';
        input.autocomplete = 'off';
      }
      if (numeric) input.inputMode = kind === 'integer' ? 'numeric' : 'decimal';
      if (isList) {
        input.readOnly = true;
        detail.textContent = '此项使用特殊 YAML 写法，请切换到 YAML 源码编辑。';
      }
      input.addEventListener('input', () => {
        const text = input.value;
        if (reference) return commitManual(text);
        if (kind === 'json') {
          if (!text.trim()) return commit(undefined);
          try {
            const data = JSON.parse(text);
            if (data && typeof data === 'object' && !Array.isArray(data)) return commit(data);
          } catch {}
          return commit(text, '请填写有效的 JSON 对象。');
        }
        if (kind === 'time') {
          const valid = !text || isConfigReference(text) || /^([01]\d|2[0-3]):[0-5]\d$/.test(text);
          return commit(text || undefined, valid ? '' : '请使用 24 小时时间格式。');
        }
        if (numeric) {
          const raw = text.trim();
          if (!raw || isConfigReference(raw)) return commit(raw || undefined);
          const number = Number(raw);
          const zeroAllowed = ['schedule_interval', 'storage.max_age_days', 'storage.read_retention_days'].includes(key);
          const valid = Number.isFinite(number) && (zeroAllowed ? number >= 0 : number > 0) &&
            (kind === 'number' || Number.isSafeInteger(number));
          const limit = zeroAllowed ? '非负' : '正';
          return commit(valid ? number : raw, valid ? '' : '请输入' + limit + (kind === 'integer' ? '整数。' : '数。'));
        }
        commit(text || undefined, required && !text.trim() ? '此项不能为空。' : '');
      });
    }
    input.id = id;
    if (required) input.required = true;
    if (reference) {
      detail.textContent = isInherited ? preview.source
        : kind === 'secret' ? '保存后，手动输入的密钥将写入 YAML。'
        : '保存后，使用此处填写的值。';
    }
    input.setAttribute('aria-describedby', detail.textContent ? detail.id + ' ' + invalid.id : invalid.id);

    if (kind === 'secret' && !isInherited) {
      const row = cfgNode('div', 'cfg-list-row');
      const reveal = cfgNode('button', 'button', '显示');
      reveal.setAttribute('aria-label', '显示' + label);
      reveal.setAttribute('aria-controls', id);
      reveal.addEventListener('click', () => {
        const show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        reveal.textContent = show ? '隐藏' : '显示';
        reveal.setAttribute('aria-label', reveal.textContent + label);
      });
      row.append(input, reveal);
      field.append(row);
    } else {
      field.append(numeric && settings ? configInputWithUnit(input, settings) : input);
    }
  }

  if (reference) {
    const action = isInherited ? '手动填写' : '恢复引用';
    const switchMode = cfgNode('button', 'button quiet cfg-source-action', action);
    switchMode.id = id + '-source';
    switchMode.setAttribute('aria-label', action + ' · ' + label);
    switchMode.addEventListener('click', () => {
      // 回到已保存的引用会清除该字段草稿，其他字段保持各自的编辑状态。
      if (isInherited) commitManual(preview.value);
      else commit(reference);
      field.replaceWith(configField(parent, definition));
      $(isInherited ? id : switchMode.id).focus();
      if (isInherited) $(id).select();
    });
    const source = cfgNode('div', 'cfg-source-row');
    source.append(detail, switchMode);
    field.append(source);
  } else if (detail.textContent) {
    field.append(detail);
  }
  field.append(invalid);
  showError(config.changes.get(JSON.stringify(path))?.error || '');
  return field;
}

/** @returns {string[]} 处理任务名称，包含草稿新增并排除草稿删除 */
function configAgentNames() {
  const names = new Set(Object.keys(config.saved?.values?.agents || {}));
  for (const { path, value } of config.changes.values()) {
    if (path[0] === 'agents' && path.length === 2) {
      if (value === undefined) names.delete(path[1]);
      else names.add(path[1]);
    }
  }
  return [...names];
}

/**
 * 显示代理选择、添加及删除操作，已有代理的自定义键仍由 YAML 保存。
 * @param {HTMLElement} region 代理分组容器
 * @returns {void}
 */
function renderConfigAgents(region) {
  const names = configAgentNames();
  if (!names.includes(config.agent)) config.agent = names[0] || '';
  const controls = cfgNode('div', 'cfg-agents');
  const select = cfgNode('select', 'cfg-input');
  select.id = 'cfg-agent';
  const label = cfgNode('label', 'field', '处理任务');
  label.htmlFor = select.id;
  if (!names.length) cfgOption(select, '', '暂无处理任务');
  names.forEach(name => cfgOption(select, name, name));
  select.disabled = !names.length;
  select.value = config.agent;
  select.addEventListener('change', () => {
    config.agent = select.value;
    renderConfigGroup();
    $('cfg-agent').focus();
  });
  label.append(select);

  const actions = cfgNode('div', 'actions cfg-agent-actions');
  const add = cfgNode('button', 'button', '添加处理任务');
  const addition = cfgNode('div', 'cfg-agent-actions cfg-list');
  addition.id = 'cfg-agent-addition';
  addition.hidden = true;
  const nameField = cfgNode('label', 'field', '任务名称');
  const nameInput = cfgNode('input', 'cfg-input');
  const confirmAdd = cfgNode('button', 'button cfg-add', '加入草稿');
  const nameError = cfgNode('p', 'hint inline-error');
  nameError.id = 'cfg-agent-add-error';
  nameError.setAttribute('role', 'status');
  nameInput.setAttribute('aria-describedby', nameError.id);
  nameField.append(nameInput);
  addition.append(nameField, confirmAdd, nameError);
  add.setAttribute('aria-expanded', 'false');
  add.setAttribute('aria-controls', addition.id);
  add.addEventListener('click', () => {
    addition.hidden = !addition.hidden;
    add.setAttribute('aria-expanded', String(!addition.hidden));
    if (!addition.hidden) nameInput.focus();
  });
  confirmAdd.addEventListener('click', () => {
    const name = nameInput.value.trim();
    if (!name || names.includes(name)) {
      nameError.textContent = name ? '已存在同名处理任务。' : '请输入任务名称。';
      nameInput.focus();
      return;
    }
    changeConfig(['agents', name], { title: name + '：', style_block: false, prompt: '请简明概述文章的主要内容。' });
    config.agent = name;
    renderConfigGroup();
    $('cfg-agent').focus();
  });
  actions.append(add);

  if (config.agent) {
    const remove = cfgNode('button', 'button quiet', '移除当前任务');
    remove.addEventListener('click', () => {
      const name = config.agent;
      if (!window.confirm('移除处理任务「' + name + '」？保存配置后生效。')) return;
      for (const [key, { path }] of config.changes) {
        if (path[0] === 'agents' && path[1] === name) config.changes.delete(key);
      }
      changeConfig(['agents', name], undefined);
      renderConfigGroup();
      if (!$('cfg-agent').disabled) $('cfg-agent').focus();
      else region.querySelector('button').focus();
    });
    actions.append(remove);
  }
  controls.append(label, actions, addition);
  region.append(controls);
}

/**
 * 显示当前分组，换组和切换处理任务时从草稿恢复字段。
 * @param {boolean} [focus] 是否将焦点移到分组标题并使其可见
 * @returns {void} 渲染结果写入配置表单，并按需移动焦点和滚动位置
 */
function renderConfigGroup(focus = false) {
  const [key, title, hint, definitions] = configGroups.find(entry => entry[0] === config.group);
  $('cfg-group-title').textContent = title;
  $('cfg-group-hint').textContent = hint;
  const headerSwitch = $('cfg-group-switch');
  headerSwitch.replaceChildren();
  headerSwitch.hidden = true;
  $('cfg-category').value = key;
  for (const button of $('cfg-nav').children) {
    if (button.dataset.group === key) button.setAttribute('aria-current', 'true');
    else button.removeAttribute('aria-current');
  }

  const region = $('cfg-fieldset');
  region.replaceChildren();
  if (key === 'agents') renderConfigAgents(region);
  const fields = key === 'agents' ? config.agent ? agentFields : [] : definitions;
  const path = key === 'agents' ? ['agents', config.agent] : key === 'system' ? [] : [key];
  const grid = cfgNode('div', 'cfg-fields');
  let target = grid;
  for (const [index, field] of fields.entries()) {
    const control = configField(path, field);
    if (index === 0 && field[2] === 'switch') {
      const settings = cfgNode('details', 'cfg-advanced span-all cfg-section-settings');
      const toggle = control.querySelector('.cfg-switch');
      settings.open = key === 'agents' || (toggle?.checked ?? true);
      // 处理任务缺省启用；图片预热缺省关闭，不能因为读取不到开关就收起设置。
      const openSettings = bool => key === 'agents' || bool;
      if (toggle) {
        // 将同一个开关移到标题旁，沿用字段的草稿提交和设置展开逻辑。
        const switchTarget = cfgNode('label', 'cfg-group-switch-target');
        const caption = cfgNode('span', 'cfg-group-switch-label', key === 'agents' ? '启用此任务' : field[1]);
        toggle.setAttribute('aria-label', key === 'agents' ? '启用此任务' : field[1]);
        toggle.setAttribute('aria-describedby', 'cfg-group-hint');
        if (field[3]) $('cfg-group-hint').textContent = hint + field[3];
        toggle.addEventListener('change', () => { settings.open = openSettings(toggle.checked); });
        switchTarget.append(toggle, caption);
        headerSwitch.append(switchTarget);
        headerSwitch.hidden = false;
      } else {
        // 环境变量引用仍在正文显示来源和源码编辑提示。
        grid.append(control);
      }
      target = cfgNode('div', 'cfg-fields');
      settings.append(cfgNode('summary', '', title + '设置'), target);
      grid.append(settings);
    } else if (field[0] === 'extra_params') {
      const advanced = cfgNode('details', 'cfg-advanced span-all');
      advanced.open = !!draftConfigValue(['llm', 'extra_params']);
      advanced.append(cfgNode('summary', '', '高级参数'), control);
      target.append(advanced);
    } else {
      target.append(control);
    }
  }
  region.append(grid);
  updateConfig();
  if (focus) {
    const heading = $('cfg-group-title');
    // 从固定的分组导航换组时，让用户从新表单的开头继续。
    heading.scrollIntoView({ block: 'nearest' });
    heading.focus({ preventScroll: true });
  }
}

/**
 * 切换编辑方式前处理现有草稿，避免两种编辑内容互相覆盖。
 * @param {'source'|'visual'} mode 目标方式
 * @returns {void}
 */
function setConfigMode(mode) {
  if (config.mode === mode) return;
  if (isDirty()) {
    feedback('cfg-feedback', '请先保存或重新载入配置，再切换编辑方式。', 'err');
    return;
  }
  config.mode = mode;
  feedback('cfg-feedback', '');
  updateConfig();
}

/**
 * 使用服务返回的文件作为新的保存基准，清空旧草稿。
 * @param {object} snapshot 配置文件及结构化视图
 * @returns {void}
 */
function acceptConfig(snapshot) {
  $('cfg-text').value = snapshot.text || '';
  config.saved = { ...snapshot, text: $('cfg-text').value };
  config.changes.clear();
  if (!snapshot.values) config.mode = 'source';
  if (snapshot.path) $('cfg-source-path').textContent = snapshot.path;
  if (snapshot.values) renderConfigGroup();
  updateConfig();
}

/**
 * 退出会话时清空配置、表单和源码中的数据。
 * @returns {void}
 */
function resetConfig() {
  config.saved = null;
  config.busy = false;
  config.mode = 'visual';
  config.group = 'miniflux';
  config.agent = '';
  config.changes.clear();
  $('cfg-text').value = '';
  $('cfg-source-path').textContent = 'config.yml';
  $('cfg-fieldset').replaceChildren();
  $('cfg-group-switch').replaceChildren();
  $('cfg-group-switch').hidden = true;
  updateConfig();
}

/**
 * 从服务读取配置；读取失败时保留旧草稿。
 * @returns {Promise<void>} 载入结束
 */
async function loadConfig() {
  if (!session || config.busy) return;
  const owner = session;
  config.busy = true;
  feedback('cfg-feedback', '');
  $('cfg-loading').textContent = '正在读取配置…';
  updateConfig();

  try {
    const data = await api('/config');
    acceptConfig(data);
    if (!data.values) feedback('cfg-feedback', '此配置只能在 YAML 源码中编辑。');
  } catch (error) {
    if (error.name !== 'AbortError') {
      $('cfg-loading').textContent = '暂未读取配置，请重新载入。';
      feedback('cfg-feedback', '载入失败 · ' + error.message, 'err');
    }
  } finally {
    if (session === owner) {
      config.busy = false;
      updateConfig();
    }
  }
}

/**
 * 提交当前编辑方式的修改，保存失败时保留草稿。
 * @returns {Promise<void>} 保存结束
 */
async function saveConfig() {
  if (!session || config.busy || !isDirty()) return;
  const changes = [...config.changes.values()];
  const invalid = changes.find(change => change.error);
  if (invalid) {
    config.group = invalid.group;
    if (invalid.group === 'agents') config.agent = invalid.path[1];
    renderConfigGroup();
    feedback('cfg-feedback', '请修正标出的字段后再保存。', 'err');
    const control = $(invalid.control);
    if (control?.closest('details')) control.closest('details').open = true;
    const numeric = control?.closest('.cfg-field')?.querySelector('.cfg-unit-control input');
    (numeric?.getClientRects().length ? numeric : control)?.focus();
    return;
  }

  const dailyPath = ['ai_news', 'enabled'];
  const dailySchedule = draftConfigValue(['ai_news', 'schedule']);
  const dailyChanged = changes.some(({ path }) => path[0] === 'ai_news' && ['enabled', 'schedule'].includes(path[1]));
  const dailyEnabled = draftConfigValue(dailyPath) ?? Boolean(rawConfigValue(config.saved.values, ['ai_news', 'schedule'])?.length);
  if (dailyChanged && dailyEnabled === true && !dailySchedule?.length) {
    config.group = 'ai_news';
    renderConfigGroup();
    const add = $('cfg-field-' + encodeURIComponent(JSON.stringify(['ai_news', 'schedule'])));
    if (add?.closest('details')) add.closest('details').open = true;
    feedback('cfg-feedback', '开启定时日报时，请至少填写一个生成时间。', 'err');
    add?.focus();
    return;
  }

  const owner = session;
  const body = { revision: config.saved.revision };
  if (config.mode === 'source') body.text = $('cfg-text').value;
  else {
    body.changes = changes.map(({ path, value }) => value === undefined ? { path, remove: true } : { path, value });
    // 在关闭状态下配置首个时间时，显式保留关闭，避免旧版的列表推断意外启动任务。
    if (dailyChanged && dailyEnabled === false && dailySchedule?.length && draftConfigValue(dailyPath) == null) {
      body.changes.push({ path: dailyPath, value: false });
    }
  }
  const scheduleChanged = config.mode === 'source' || changes.some(({ path }) =>
    ['miniflux.schedule_interval', 'ai_news.enabled', 'ai_news.schedule', 'ai_news.url', 'feeds_status.enabled', 'feeds_status.schedule', 'feeds_status.url'].includes(path.join('.')),
  );

  config.busy = true;
  $('btn-save').textContent = '保存中…';
  feedback('cfg-feedback', '');
  updateConfig();

  try {
    const data = await api('/config', { method: 'POST', body });
    acceptConfig(data);
    const message = [data.message || '已保存', scheduleChanged ? scheduleHint : '', data.backup ? '备份位于 ' + data.backup : ''].filter(Boolean);
    feedback('cfg-feedback', message.join(' · '), 'ok');
    refreshStatus();
  } catch (error) {
    if (error.name !== 'AbortError') {
      feedback('cfg-feedback', '保存失败 · ' + error.message, 'err');
      $('cfg-feedback').focus({ preventScroll: true });
    }
  } finally {
    $('btn-save').textContent = '保存配置';
    if (session === owner) {
      config.busy = false;
      updateConfig();
    }
  }
}

/**
 * 注册分组、编辑方式、保存及重载操作。
 * @returns {void}
 */
function initConfigEditor() {
  for (const [key, label] of configGroups) {
    const button = cfgNode('button', 'button quiet', label);
    button.dataset.group = key;
    button.addEventListener('click', () => {
      config.group = key;
      renderConfigGroup(true);
    });
    $('cfg-nav').append(button);
    cfgOption($('cfg-category'), key, label);
  }

  $('cfg-category').addEventListener('change', event => {
    config.group = event.target.value;
    renderConfigGroup();
  });
  $('cfg-visual-mode').addEventListener('click', () => setConfigMode('visual'));
  $('cfg-source-mode').addEventListener('click', () => setConfigMode('source'));
  $('cfg-text').addEventListener('input', updateConfig);
  $('btn-save').addEventListener('click', saveConfig);
  $('btn-reload').addEventListener('click', () => {
    if (!isDirty()) return loadConfig();
    $('reload-dialog').returnValue = '';
    $('reload-dialog').showModal();
  });
  $('reload-dialog').addEventListener('close', () => {
    if ($('reload-dialog').returnValue === 'reload') loadConfig();
  });
  updateConfig();
}
