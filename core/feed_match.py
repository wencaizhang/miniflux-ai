"""订阅源匹配规则（agents 与 image_prefetch 共用，避免两套语义分叉）。

历史包袱：
  - 最初 agents 用 `fnmatch(site_url, pattern)`（glob 全等）
  - image_prefetch 抄了同一套，README 里还强调「语义必须完全一致」

那套规则的实践问题（真实数据验证）：
  1. 只认 site_url。用 RSSHub 时 feed_url 才是用户心里的「这个源」：
         feed_url = http://host.docker.internal:1200/woshipm/popular
         site_url = https://www.woshipm.com
     想按 RSSHub 前缀批量过滤做不到。
  2. fnmatch 是全等匹配，不带 `*` 就完全不命中，且不报错 —— 静默失败。
     实测 `https://www.ruanyifeng.com/*` 对 site_url
     `http://www.ruanyifeng.com/blog/`（http 且带 /blog/）不命中，
     而配置作者以为自己配好了。
  3. 写成裸词 `woshipm` 这种「只写一部分」的诉求，fnmatch 下命中的是零个源。

现在的规则：
  - 字段：feed_url（订阅地址）与 site_url 任一命中即可
  - 方式：子串包含，不区分大小写
  - 兼容：pattern 里带 glob 元字符（* ? [）时按 fnmatch 走，
          老的 `https://x.com/*` 写法不会失效
"""

import fnmatch

# 内部回灌源，任何 agent / 预热任务都不得处理。
# 手工收集源提供原始内容，需要正常参与摘要、翻译与预热。
BUILTIN_DENY_PATTERNS = [
    'ai-news.miniflux',
    'feeds-status.miniflux',
]

_GLOB_CHARS = ('*', '?', '[')


def match_pattern(haystack, pattern):
    """单个 pattern 对单个字符串的匹配。"""
    hay = (haystack or '').lower()
    p = str(pattern).strip().lower()
    if not hay or not p:
        return False
    if any(ch in p for ch in _GLOB_CHARS):
        return fnmatch.fnmatch(hay, p)
    return p in hay


def match_any(haystack, patterns):
    """haystack 命中任一 pattern。"""
    if not patterns:
        return False
    return any(match_pattern(haystack, p) for p in patterns)


def feed_matches(feed, patterns):
    """按 feed 字典匹配：feed_url 与 site_url 任一命中即算命中。"""
    if not patterns:
        return False
    feed = feed or {}
    return (
        match_any(feed.get('feed_url'), patterns)
        or match_any(feed.get('site_url'), patterns)
    )


def is_internal_feed(feed):
    """识别需要跳过的 AI 日报与订阅源健康报告。

    :param dict feed: 含订阅地址和站点地址的订阅源。
    :return bool: 命中内置生成源时返回 True。
    """
    return feed_matches(feed, BUILTIN_DENY_PATTERNS)
