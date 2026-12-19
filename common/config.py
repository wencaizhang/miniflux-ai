"""读取 YAML 配置，展开环境变量，并管理配置校验与热加载。"""

import errno
import os
import re
import tempfile
import threading

from yaml import safe_load, YAMLError

from common.logger import logger

CONFIG_PATH = os.environ.get('MINIFLUX_AI_CONFIG', 'config.yml')


class ConfigError(ValueError):
    """配置文件读取或校验失败，兼容按 ValueError 捕获的调用方。"""


# 形如 ${VAR} 的占位符，替换成同名环境变量。
# 只认大写字母/数字/下划线，避免误伤正文里可能出现的 ${...}（如 prompt、正则）。
# 支持回退到默认值：${VAR:-默认值}。
_ENV_PATTERN = re.compile(r'\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}')


def resolve_env_reference(name, default):
    """查询环境变量的取值和来源，空环境变量与缺省环境变量使用同一回退规则。

    :param str name: 变量名。
    :param str | None default: YAML 中声明的默认值。
    :return tuple: 取值及来源，来源为 environment、default 或 missing。
    """
    value = os.environ.get(name)
    if value:
        return value, 'environment'
    if default is not None:
        return default, 'default'
    return None, 'missing'


def _expand_env(text):
    """把 YAML 文本里的 ${VAR} / ${VAR:-默认} 替换成环境变量。

    必须在 safe_load 之前做：PyYAML 对带引号和不带引号的 ${FOO}
    都只是原样当字符串，不会自己插值（已实测）。

    引用了一个既没设置、也没默认值的变量时直接报错，
    而不是静默变成空串 —— 否则 api_key 变空只会表现为一堆 401，很难查。

    :param str text: 插值前的 YAML 文本。
    :return str: 展开引用后的文本。
    :raises ConfigError: 变量未设置且缺少默认值。
    """
    def repl(match):
        """展开单个引用。

        :param re.Match match: 含变量名和默认值的匹配结果。
        :return str: 环境值或默认值。
        :raises ConfigError: 变量无可用值。
        """
        name, default = match.groups()
        value, source = resolve_env_reference(name, default)
        if source == 'missing':
            raise ConfigError(
                f'config.yml 引用了未设置的环境变量: {name}'
                f'（请在 .env 中设置，或用 ${{{name}:-默认值}} 给出默认）')
        return value

    return _ENV_PATTERN.sub(repl, text)


class Config:
    """保存经过校验的运行配置及对应的磁盘版本。"""

    def __init__(self, path=None):
        """从指定路径读取并校验配置。

        :param str | os.PathLike | None path: 配置文件路径，缺省时使用 CONFIG_PATH。
        :return None: 成功时初始化配置实例。
        :raises ConfigError: 无法加载有效配置。
        :side effect: 读取配置文件及所引用的环境变量。
        """
        self.path = path or CONFIG_PATH
        self.reload()

    # ---------------- 读取 / 热加载 ----------------

    @staticmethod
    def _file_version(stat):
        """记录文件版本，检测内容更新和编辑器的原子替换。

        :param os.stat_result stat: 实际配置文件的元数据。
        :return tuple[int, ...]: 文件身份、时间与大小。
        """
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size

    def _current_version(self):
        """检查磁盘上当前的配置版本。

        :return tuple[int, ...] | None: 文件版本，文件缺失时返回 None。
        :raises OSError: 配置文件状态读取失败。
        """
        try:
            return self._file_version(os.stat(self.path))
        except FileNotFoundError:
            return None

    def reload(self):
        """解析并发布完整配置；失败时保留当前配置。

        :return Config: 完整更新后的配置对象。
        :raises ConfigError: 文件读取或配置校验失败。
        :side effect: 读取磁盘配置，校验成功后替换实例状态。
        """
        try:
            with open(self.path, encoding='utf8') as file:
                raw = file.read()
                version = self._file_version(os.fstat(file.fileno()))
        except FileNotFoundError as error:
            raise ConfigError(f'配置文件不存在: {self.path}') from error
        except (OSError, UnicodeError) as error:
            raise ConfigError(f'无法读取配置文件：{self.path}') from error

        try:
            data = safe_load(_expand_env(raw))
        except YAMLError as error:
            raise ConfigError(f'YAML 解析失败: {error}') from error
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ConfigError('config.yml 顶层必须是 mapping')

        # 使用独立对象解析，字段校验失败时不会破坏正在使用的快照。
        candidate = type(self).__new__(type(self))
        candidate.path = self.path
        candidate._c = data
        candidate._version = version
        try:
            candidate._parse()
        except ConfigError:
            raise
        except (TypeError, ValueError, AttributeError, OverflowError) as error:
            raise ConfigError('配置字段的值或类型无效，请检查填写内容') from error
        self.__dict__ = candidate.__dict__
        return self

    def ensure_fresh(self):
        """按磁盘版本刷新当前配置。

        :return bool: 成功加载新版本时返回 True。
        :raises ConfigError: 新版配置校验失败。
        :raises OSError: 配置文件状态读取失败。
        :side effect: 成功时替换当前配置。
        """
        if self._current_version() == self._version:
            return False
        self.reload()
        return True

    def to_dict(self):
        """当前完整配置的副本（供管理面板展示）。"""
        import copy
        return copy.deepcopy(self._c)

    # ---------------- 字段解析 ----------------

    def _parse(self):
        c = self._c
        self.log_level = c.get('log_level', 'INFO')

        self.miniflux_base_url = self.get_config_value('miniflux', 'base_url', None)
        self.miniflux_api_key = self.get_config_value('miniflux', 'api_key', None)
        self.miniflux_webhook_secret = self.get_config_value('miniflux', 'webhook_secret', None)
        self.miniflux_schedule_interval = self.get_config_value('miniflux', 'schedule_interval', None)

        self.llm_provider = self.get_config_value('llm', 'provider', 'openai')
        self.llm_base_url = self.get_config_value('llm', 'base_url', None)
        self.llm_api_key = self.get_config_value('llm', 'api_key', None)
        self.llm_model = self.get_config_value('llm', 'model', None)
        self.llm_max_length = self.get_config_value('llm', 'max_length', None)
        self.llm_timeout = self.get_config_value('llm', 'timeout', 60)
        self.llm_max_workers = self.get_config_value('llm', 'max_workers', 4)
        self.llm_RPM = self.get_config_value('llm', 'RPM', 1000)
        self.llm_extra_params = self.get_config_value('llm', 'extra_params', {})
        if self.llm_extra_params is None:
            self.llm_extra_params = {}
        if not isinstance(self.llm_extra_params, dict):
            raise ConfigError('llm.extra_params 必须是 mapping')

        self.ai_news_url = self.get_config_value('ai_news', 'url', None)
        self.ai_news_schedule = self.get_config_value('ai_news', 'schedule', None)
        self.ai_news_prompts = self.get_config_value('ai_news', 'prompts', None)
        daily_enabled = self.get_config_value('ai_news', 'enabled', None)
        # 旧配置仍以时间列表判定启停。显式关闭时保留时间供重新启用。
        self.ai_news_enabled = bool(self.ai_news_schedule) if daily_enabled is None else daily_enabled
        if not isinstance(self.ai_news_enabled, bool):
            raise ConfigError('ai_news.enabled 必须是布尔值')
        if daily_enabled is True and (
            not isinstance(self.ai_news_schedule, list) or not self.ai_news_schedule
            or any(not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', str(slot)) for slot in self.ai_news_schedule)
        ):
            raise ConfigError('开启定时日报时，请至少填写一个有效的生成时间')

        self.feeds_status_enabled = self.get_config_value('feeds_status', 'enabled', False)
        self.feeds_status_url = self.get_config_value('feeds_status', 'url', self.ai_news_url)
        self.feeds_status_schedule = self.get_config_value('feeds_status', 'schedule', '09:00')

        agents = self._c.get('agents')
        if agents is None:
            agents = {}
        if not isinstance(agents, dict):
            raise ConfigError('agents 必须是 mapping')
        for name, agent in agents.items():
            if not isinstance(agent, dict):
                raise ConfigError(f'agents.{name} 必须是 mapping')
            # 缺省视为启用，兼容旧配置；显式关闭时保留提示词和规则。
            if 'enabled' in agent and not isinstance(agent['enabled'], bool):
                raise ConfigError(f'agents.{name}.enabled 必须是布尔值')
        self.agents = agents

        # ---- 图片预热 ----
        ip = self._c.get('image_prefetch') or {}
        if not isinstance(ip, dict):
            raise ConfigError('image_prefetch 必须是 mapping')

        mode = str(ip.get('mode', 'off') or 'off').strip().lower()
        if mode not in ('off', 'on'):
            # 旧草案里有个 preview 档，已废弃；写成它时直接报错比静默降级好
            raise ConfigError(
                f'image_prefetch.mode 只能是 off / on，当前为 {mode!r}')
        self.image_prefetch_mode = mode

        attrs = ip.get('image_attrs')
        if attrs is not None and not isinstance(attrs, list):
            raise ConfigError('image_prefetch.image_attrs 必须是列表')
        self.image_prefetch_attrs = attrs

        feeds = ip.get('feeds') or {}
        if not isinstance(feeds, dict):
            raise ConfigError('image_prefetch.feeds 必须是 mapping')
        # 注意：allow_list 必须整体省略（值为 null）表示「全部生效」。
        # 写成空数组 [] 不是 None，会变成「一个都不生效」—— 与 agents 同一个坑。
        self.image_prefetch_feeds_allow = feeds.get('allow_list')
        self.image_prefetch_feeds_deny = feeds.get('deny_list')

        # 是否连已读条目一起预热。默认 False：
        # 已读会越积越多，每次定时预热重扫历史是浪费。
        # 想补历史时手动开一次跑完再关（或用面板的「补预热已读」）。
        self.image_prefetch_include_read = bool(ip.get('include_read', False))

        domains = ip.get('image_domains')
        if domains is not None and not isinstance(domains, list):
            raise ConfigError('image_prefetch.image_domains 必须是列表')
        self.image_prefetch_domains = domains

        # 改写时写在最前面的协议相对地址，如 "//10.15.64.46:9080"。
        # 必填（mode=on 时），因为相对路径会被 Miniflux 绝对化（实测）。
        # 协议相对形式 //host:port 是实测唯一不被 Miniflux 改写的写法。
        self.image_prefetch_proxy_base = ip.get('proxy_base_url', '') or ''

        storage = ip.get('storage') or {}
        if not isinstance(storage, dict):
            raise ConfigError('image_prefetch.storage 必须是 mapping')
        self.image_prefetch_dir = storage.get('dir', '/app/data/image-cache')

        from core.image_cache import _parse_size  # 避免顶层循环导入
        self.image_prefetch_max_size = _parse_size(storage.get('max_size'), 2 * 1024 ** 3)
        self.image_prefetch_max_age_days = int(storage.get('max_age_days', 30) or 0)
        # 旧配置需显式开启，避免升级后意外删除现有图片。
        cleanup = storage.get('cleanup_read', False)
        days = storage.get('read_retention_days', 1)
        if not isinstance(cleanup, bool):
            raise ConfigError('image_prefetch.storage.cleanup_read 必须为布尔值')
        if type(days) is not int or days < 0:
            raise ConfigError('image_prefetch.storage.read_retention_days 必须为非负整数')
        self.image_prefetch_cleanup_read = cleanup
        self.image_prefetch_read_retention_days = days

        self.image_prefetch_workers = int(ip.get('workers', 8) or 8)
        self.image_prefetch_timeout = float(ip.get('timeout', 15) or 15)
        self.image_prefetch_max_bytes = _parse_size(ip.get('max_bytes'), 20 * 1024 ** 2)

    @property
    def enabled_agents(self):
        """返回参与处理的代理，显式 enabled: false 的任务只保留配置。"""
        return {name: agent for name, agent in self.agents.items() if agent.get('enabled', True) is not False}

    def get_config_value(self, section, key, default=None):
        return self._c.get(section, {}).get(key, default)


# ---------------- 全局单例 ----------------

_instance = None
_lock = threading.Lock()
_UNSET_VERSION = object()
_failed_version = _UNSET_VERSION


def get_config(reload=False):
    """获取最近一次校验通过的配置快照。

    :param bool reload: 是否立即加载磁盘版本并向调用方报告错误。
    :return Config: 配置快照。
    :raises ConfigError: 初次加载或显式重载失败。
    :side effect: 文件有更新时读取并校验；自动重载失败后继续使用旧快照。
    """
    global _instance, _failed_version
    with _lock:
        if _instance is None or reload:
            _instance = Config()
            _failed_version = _UNSET_VERSION
            return _instance

        try:
            version = _instance._current_version()
            if version != _instance._version and version != _failed_version:
                try:
                    _instance = Config(_instance.path)
                except ConfigError:
                    # 对同一个无效版本只记录一次，避免轮询和请求重复刷日志。
                    _failed_version = version
                    logger.warning('配置热加载失败，继续使用上一次有效配置')
                else:
                    _failed_version = _UNSET_VERSION
        except OSError as error:
            logger.warning('无法读取配置文件状态：%s', type(error).__name__)
        return _instance


def save_config_text(text):
    """校验原始文本和实际运行配置，校验成功后原子写入并热加载。

    :param str text: 待保存的 YAML 内容。
    :return Config: 热加载后的应用配置。
    :raises ConfigError: YAML、环境变量、字段结构或写入操作有误。
    """
    try:
        parsed = safe_load(text)
    except YAMLError as e:
        raise ConfigError(f'YAML 解析失败: {e}')
    if parsed is not None and not isinstance(parsed, dict):
        raise ConfigError('config.yml 顶层必须是 mapping')

    # 容器里 CONFIG_PATH 可能是符号链接（/app/config.yml -> /app/config/config.yml）。
    # 必须先 realpath 解析到真实文件再写，否则 os.replace 会把符号链接本身替换掉，
    # 变成容器层里的普通文件，宿主机就再也看不到修改了。
    target = os.path.realpath(CONFIG_PATH)
    target_dir = os.path.dirname(target) or '.'
    try:
        mode = os.stat(target).st_mode & 0o777
    except OSError:
        mode = 0o644

    # 临时文件与目标同目录，确保先通过校验再替换正式文件。
    try:
        fd, tmp = tempfile.mkstemp(dir=target_dir, prefix='.config-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf8') as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            Config(path=tmp)
            os.chmod(tmp, mode)
            try:
                os.replace(tmp, target)
            except OSError as error:
                if error.errno != errno.EBUSY:
                    raise
                # 旧部署的单文件挂载点无法原子替换，原地写入已经校验过的文本。
                with open(CONFIG_PATH, 'r+', encoding='utf8') as file:
                    file.write(text)
                    file.truncate()
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as error:
        raise ConfigError(f'写入 {CONFIG_PATH} 失败: {error}') from error

    return get_config(reload=True)
