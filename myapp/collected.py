"""手工收集订阅源：把 data/app/collected.json 渲染成 RSS。

与 /rss/ai-news（读 data/ai_news.json）、/rss/feeds-status（读快照）同一模式：
文件是数据源，路由只负责把它变成 Miniflux 能抓的 RSS。

收集动作在宿主机上完成（scripts/collect.py 或手工编辑 JSON），
所以这里只读不写 —— 渲染绝不能改数据，否则 Miniflux 每抓一次就把内容吃掉。
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import markdown
from feedgen.feed import FeedGenerator

from common import logger
from myapp import app

# 与 docker-compose.yml 的挂载目标一致（./data/app 整目录挂到 /app/data）。
# 代码里其它数据文件也是相对路径，相对 WORKDIR=/app。
COLLECTED_FILE = Path('data/collected.json')

# 这两个常量同时被 scripts/collect.py 的说明引用，改这里不影响推送脚本，
# 但会把 URL 白名单写进条目里，供阅读器正常展示。
FEED_ID = 'https://collected.miniflux'
FEED_TITLE = '📥 手工收集'
FEED_LINK = 'https://collected.miniflux'

MAX_ENTRIES_IN_FEED = 100


def load_entries() -> list:
    """读收集数据。任何异常都退化成空列表 —— 数据坏了不能让阅读器整页挂掉。"""
    try:
        raw = COLLECTED_FILE.read_text(encoding='utf-8')
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.error(f'读取 {COLLECTED_FILE} 失败: {e}')
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f'{COLLECTED_FILE} 不是合法 JSON，本次按空源输出: {e}')
        return []

    entries = data.get('entries') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        logger.error(f'{COLLECTED_FILE} 结构异常，期望 {{"entries": [...]}}')
        return []

    return [e for e in entries if isinstance(e, dict) and e.get('url')]


def render_content(entry: dict) -> str:
    """正文为空时给一段引导，避免阅读器里一片空白。"""
    content = (entry.get('content') or '').strip()
    if content:
        # 推送脚本不区分 markdown/html，这里统一按 markdown 渲染：
        # 纯 HTML 经 markdown 处理会原样保留标签，两种输入都能正确显示。
        return markdown.markdown(content, extensions=['fenced_code', 'tables'])

    url = entry['url']
    return (
        f'<p>这条只保存了链接，没有正文。</p>'
        f'<p><a href="{url}">{url}</a></p>'
    )


def parse_dt(value: str):
    """解析 ISO8601。失败返回 None 由调用方兜底，不能让一条坏数据毁掉整个 feed。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@app.route('/rss/collected', methods=['GET'])
def miniflux_collected():
    entries = load_entries()

    fg = FeedGenerator()
    fg.id(FEED_ID)
    fg.title(FEED_TITLE)
    fg.subtitle('手工收集的文章，通过 scripts/collect.py 推送')
    fg.author({'name': 'miniflux-ai'})
    fg.link(href=FEED_LINK, rel='self')

    # 按发布时间倒序，只输出最近 N 条。
    # 这个源会随收集不断变长，但 Miniflux 只需要看到新增的那几条，
    # 老条目它早就存过了 —— 全量输出只是白白拖慢每次抓取。
    entries.sort(key=lambda e: e.get('published_at') or e.get('added_at') or '', reverse=True)

    newest = None
    for entry in entries[:MAX_ENTRIES_IN_FEED]:
        url = entry['url']
        published = parse_dt(entry.get('published_at')) or parse_dt(entry.get('added_at')) or datetime.now(timezone.utc)

        fe = fg.add_entry()
        # id 用 URL 本身：Miniflux 靠它去重，所以同一篇文章重复推送不会产生两条。
        # 不要用时间戳，那样每次推送都会变成新条目。
        fe.id(url)
        fe.link(href=url)
        fe.title(entry.get('title') or url)
        fe.description(render_content(entry))
        fe.published(published)
        fe.updated(published)

        if newest is None or published > newest:
            newest = published

    if newest:
        fg.updated(newest)

    return fg.rss_str(pretty=True)
