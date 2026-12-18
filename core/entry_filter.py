"""条目过滤：决定某个 agent 要不要处理这条 entry。

匹配规则见 core/feed_match.py（与 image_prefetch 共用同一套，
不再各自实现 fnmatch，免得两处语义分叉）。

保留的原有行为（不要动）：
  1. 正文已经以某个 agent 的标题块开头 → 不再处理（避免重复套娃、重复烧 token）
  2. allow_list 优先于 deny_list；两者都为 None（或省略）→ 全部参与
  3. 兼容旧参数名 whitelist / blacklist
  4. 内部回灌源（日报/源健康）永远不处理
  5. agents.<name>.enabled 显式设为 false 的任务不处理（缺省视为启用）
"""

from core.feed_match import feed_matches, is_internal_feed


def agent_enabled(agent):
    """代理配置是否启用；agent 可以是 (name, data) 或 data。"""
    data = agent[1] if isinstance(agent, tuple) else agent
    return (data or {}).get('enabled', True) is not False


def filter_entry(config, agent, entry):
    if not agent_enabled(agent):
        return False
    start_with_list = [name[1]['title'] for name in config.agents.items()]
    style_block = [name[1]['style_block'] for name in config.agents.items()]
    [start_with_list.append('<blockquote>') for i in style_block if i]

    # Todo Compatible with whitelist/blacklist parameter, to be removed
    allow_list = agent[1].get('allow_list') if agent[1].get('allow_list') is not None else agent[1].get('whitelist')
    deny_list = agent[1]['deny_list'] if agent[1].get('deny_list') is not None else agent[1].get('blacklist')

    feed = entry.get('feed') or {}

    # Always block internal URLs regardless of agent config
    if is_internal_feed(feed):
        return False

    # filter, if not content starts with start flag
    if not entry['content'].startswith(tuple(start_with_list)):

        # filter, if in allow_list
        if allow_list is not None:
            if feed_matches(feed, allow_list):
                return True

        # filter, if not in deny_list
        elif deny_list is not None:
            if feed_matches(feed, deny_list):
                return False
            else:
                return True

        # filter, if allow_list and deny_list are both None
        elif allow_list is None and deny_list is None:
            return True

    return False
