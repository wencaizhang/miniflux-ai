"""扫描目标条目、预热图片缓存，并迁移或更新 Miniflux 正文里的代理地址。"""

import concurrent.futures
import threading
import time
import traceback

from common.logger import logger
from core.entry_content import update_entry_content
from core.feed_match import (
    BUILTIN_DENY_PATTERNS,
    feed_matches,
    is_internal_feed,
    match_any,
)
from core.image_cache import get_cache
from core.image_download import fetch_image, image_http_client
from core.image_extract import (
    DEFAULT_IMAGE_ATTRS,
    extract_images,
    is_any_proxy_url,
    rewrite_images,
    set_proxy_base,
)
from core.read_cleanup import expired_image_hashes
from core.proxy_base import get_last, resolve as resolve_proxy_base, set_last

# 内部自建 feed 一律不预热。
# 语义与 entry_filter 共用同一份（core/feed_match.py），不再各自维护。
BUILTIN_DENY_LIST = BUILTIN_DENY_PATTERNS

# ---------------- 配置读取（都从 config 对象取，热加载自动生效） ----------------

def _cfg(config):
    """归并图片预热及代理共享的运行参数。

    :param Config config: 当前运行配置。
    :return dict: 图片下载、扫描与改写参数。
    """
    return {
        'mode': (getattr(config, 'image_prefetch_mode', 'off') or 'off').lower(),
        'attrs': getattr(config, 'image_prefetch_attrs', None) or DEFAULT_IMAGE_ATTRS,
        'domains': getattr(config, 'image_prefetch_domains', None),
        'workers': int(getattr(config, 'image_prefetch_workers', 8) or 8),
        'timeout': float(getattr(config, 'image_prefetch_timeout', 15) or 15),
        'max_bytes': int(getattr(config, 'image_prefetch_max_bytes', 20 * 1024 * 1024)),
        'allow': getattr(config, 'image_prefetch_feeds_allow', None),
        'deny': getattr(config, 'image_prefetch_feeds_deny', None),
        # 是否连已读条目一起预热。默认 False：已读条目会越积越多，
        # 每次定时预热都重扫历史是浪费。想补历史时手动开一次跑完再关。
        'include_read': bool(getattr(config, 'image_prefetch_include_read', False)),
    }


def enabled(config=None):
    if config is None:
        from common.config import get_config
        config = get_config()
    return _cfg(config)['mode'] == 'on'


# 兼容旧引用名（测试/面板可能从本模块导入）
_match_any = match_any


# ---------------- 实时进度（供管理面板/CLI 轮询） ----------------

def _report_progress(**payload):
    """把当前阶段写进 jobs 的任务快照；非手动触发（定时任务）会被忽略。"""
    try:
        from core.jobs import set_job_progress
        set_job_progress('image_prefetch', payload)
    except Exception:
        pass


def feed_allowed(config, entry):
    """条目粒度：按订阅地址（feed_url）包含匹配，site_url 也算。

    规则实现在 core/feed_match.py，与 agents 的 filter_entry 共用，
    保证「agents 的 allow_list」与「image_prefetch 的 allow_list」语义一致。
    """
    c = _cfg(config)
    feed = entry.get('feed') or {}

    # 内置黑名单：内部回灌源绝不能预热（否则日报/健康监控的图会被改写）
    if is_internal_feed(feed):
        return False

    allow = c['allow']
    deny = c['deny']

    if allow is not None:
        return feed_matches(feed, allow)
    if deny is not None:
        return not feed_matches(feed, deny)
    return True


# 同一时间只允许一个预热在跑，避免并发修改全局代理前缀。
_run_lock = threading.Lock()
_MIGRATION_PAGE_SIZE = 1000


def _rewrite_entry_images(client, entry_id, settings, *, proxy_only=False):
    """基于锁内读到的正文更新条目的图片代理地址。

    :param miniflux.Client client: Miniflux 客户端。
    :param int entry_id: 条目 ID。
    :param dict settings: 与预热任务一致的设置。
    :param bool proxy_only: 仅更新已有的代理地址时设为 True。
    :return bool: 正文是否改写。
    :raises miniflux.ClientError: Miniflux 读写失败。
    :side effect: 读取最新正文，必要时更新条目。
    """
    def rewrite_latest(entry):
        """生成最新正文的图片地址改动。

        :param dict entry: Miniflux 最新条目。
        :return str: 改写后的正文。
        :side effect: 配置域名限制时可能查询 DNS。
        """
        html, _ = rewrite_images(
            entry.get('content') or '',
            base_url=entry.get('url'),
            attrs=settings['attrs'],
            domains=settings['domains'],
            proxy_only=proxy_only,
        )
        return html

    return update_entry_content(client, entry_id, rewrite_latest)


def _migrate_old_proxy_urls(client, settings, base):
    """分页迁移历史代理地址，全部成功后才记录当前前缀。

    :param miniflux.Client client: Miniflux 客户端。
    :param dict settings: 图片改写设置。
    :param str base: 当前代理前缀。
    :return int | None: 实际迁移的条目数，版本已完成时返回 None。
    :side effect: 读取并更新条目；失败后保留旧完成标记，下一轮可重试。
    """
    last = get_last()
    if not base or last == base:
        return None

    changed = 0
    failed = 0
    page = {'order': 'id', 'direction': 'desc', 'limit': _MIGRATION_PAGE_SIZE}
    while True:
        try:
            entries = client.get_entries(**page)['entries']
            if not entries:
                break
            next_id = min(entry['id'] for entry in entries)
            if next_id >= page.get('before_entry_id', float('inf')):
                raise ValueError('Miniflux 返回的条目分页游标未前进')
        except Exception:
            logger.exception('[图片预热] 历史条目分页读取失败，下轮重试')
            return changed

        # 使用唯一 ID 游标，避免新条目插入时因分页偏移而漏读。
        page['before_entry_id'] = next_id
        for entry in entries:
            if not is_any_proxy_url(entry.get('content') or ''):
                continue
            try:
                changed += _rewrite_entry_images(client, entry['id'], settings, proxy_only=True)
            except Exception:
                failed += 1
                logger.exception('[图片预热] 迁移条目 %s 失败', entry['id'])

    if failed:
        logger.warning('[图片预热] 历史条目迁移完成 %s 条、失败 %s 条，下轮重试', changed, failed)
    else:
        try:
            set_last(base)
        except OSError:
            logger.exception('[图片预热] 无法保存迁移完成标记，下轮重试')
        else:
            logger.info('[图片预热] 代理前缀 %s → %s，迁移历史条目 %s 条', last or '未记录', base, changed)
    return changed


def prefetch_images(config=None, miniflux_client=None, include_read=None):
    """下载目标文章的图片，并把正文中的地址改写到代理。

    :param Config | None config: 预热配置，缺省时读取当前配置。
    :param miniflux.Client | None miniflux_client: 条目客户端，缺省时由配置创建。
    :param bool | None include_read: 本轮是否额外扫描已读条目。
    :return dict: 预热的下载、改写数量与执行状态。
    :side effect: 更新 Miniflux 正文、图片缓存及迁移完成标记。
    """
    from common.config import get_config
    config = config or get_config()

    if not _run_lock.acquire(blocking=False):
        return {'ok': False, 'reason': '已有预热任务在运行'}

    start = time.time()
    try:
        c = _cfg(config)
        if c['mode'] != 'on':
            return {
                'ok': True, 'processed': 0, 'downloaded': 0, 'skipped': 0,
                'reason': 'image_prefetch.mode 不是 on，已跳过',
                'elapsed': 0,
            }

        if miniflux_client is None:
            import miniflux
            miniflux_client = miniflux.Client(
                config.miniflux_base_url, api_key=config.miniflux_api_key)

        # 先迁移，再抓取用于预热的正文，避免重复计划已经迁移的图片。
        base = resolve_proxy_base(config)
        set_proxy_base(base)
        migrated = _migrate_old_proxy_urls(miniflux_client, c, base)

        unread_entries = miniflux_client.get_entries(status=['unread'], limit=1000)['entries']
        read_entries = []
        want_read = c['include_read'] if include_read is None else bool(include_read)
        if want_read:
            # 已读单独拉一次再合并。Miniflux 的 status 支持传列表，
            # 但分两次拉语义最明确，也不会因为多值行为差异而出意外。
            read_entries = miniflux_client.get_entries(status=['read'], limit=1000)['entries']
        entries = unread_entries + read_entries
        cache = get_cache(config)

        total_entries = len(entries)
        candidates = [e for e in entries if feed_allowed(config, e)]

        logger.info(
            f'[图片预热] 待扫 {total_entries} 条'
            f'（未读 {len(unread_entries)} + 已读 {len(read_entries)}），'
            f'命中源范围 {len(candidates)} 条，'
            f'并发 {c["workers"]}，域名限制 '
            f'{("白名单 %d 条" % len(c["domains"])) if c["domains"] else "黑名单（仅挡内网）"}'
        )

        stats = {
            'unread_total': len(unread_entries),
            'read_total': len(read_entries),
            'include_read': want_read,
            'entries_in_scope': len(candidates),
            'entries_rewritten': 0,
            'entries_no_image': 0,
            'urls_found': 0,
            'urls_unique': 0,
            'downloaded': 0,
            'cache_hit': 0,
            'failed': 0,
            'skipped_domain': 0,
            'elapsed': 0,
        }

        # 先把所有条目的图地址收集齐，全局去重后再下 —— 同图跨条目只下一次
        plan = []
        all_urls = []
        seen = set()
        for entry in candidates:
            html = entry.get('content') or ''
            urls, _ = extract_images(
                html, base_url=entry.get('url'), attrs=c['attrs'], domains=c['domains'],
                pending_only=True,
            )
            stats['urls_found'] += len(urls)
            if not urls:
                stats['entries_no_image'] += 1
                continue
            plan.append(entry)
            for u in urls:
                if u not in seen:
                    seen.add(u)
                    all_urls.append(u)

        stats['urls_unique'] = len(all_urls)

        # 缓存已有的直接跳过（这就是「地址一样就跳过重复下载」）
        to_fetch = []
        for u in all_urls:
            if cache.has(u):
                stats['cache_hit'] += 1
            else:
                to_fetch.append(u)

        base_summary = (
            f'待扫 {total_entries} 条（未读 {len(unread_entries)} + 已读 {len(read_entries)}），'
            f'命中源范围 {len(candidates)} 条，'
            f'需下载 {len(to_fetch)} 张（缓存命中 {stats["cache_hit"]}）'
        )
        stats['to_fetch'] = len(to_fetch)

        def report_progress(stage, detail=None, **extra):
            payload = {
                'stage': stage,
                'summary': base_summary,
                'detail': detail,
                'unread_total': len(unread_entries),
                'read_total': len(read_entries),
                'entries_in_scope': len(candidates),
                'urls_found': stats['urls_found'],
                'urls_unique': stats['urls_unique'],
                'to_fetch': len(to_fetch),
                'cache_hit': stats['cache_hit'],
                'downloaded': stats['downloaded'],
                'failed': stats['failed'],
                'elapsed': round(time.time() - start, 1),
            }
            payload.update(extra)
            _report_progress(**payload)

        report_progress('downloading' if to_fetch else 'rewriting')

        if to_fetch:
            logger.info(f'[图片预热] 需下载 {len(to_fetch)} 张（缓存命中 {stats["cache_hit"]}）')
            done = 0
            last_report = time.time()

            with image_http_client(c['timeout']) as http:
                with concurrent.futures.ThreadPoolExecutor(max_workers=c['workers']) as pool:
                    futures = {
                        pool.submit(fetch_image, http, u, c['domains'], c['max_bytes']): u
                        for u in to_fetch
                    }
                    for future in concurrent.futures.as_completed(futures):
                        url = futures[future]
                        try:
                            fetched = future.result()
                        except Exception:
                            logger.error(traceback.format_exc())
                            stats['failed'] += 1
                        else:
                            if fetched and cache.put(url, *fetched):
                                stats['downloaded'] += 1
                            else:
                                stats['failed'] += 1
                        done += 1
                        now = time.time()
                        if done % 20 == 0 or done == len(to_fetch) or now - last_report >= 1.0:
                            last_report = now
                            report_progress(
                                'downloading',
                                f'已下载 {stats["downloaded"]}/{len(to_fetch)}（失败 {stats["failed"]}）',
                                done=done,
                            )

        # 下载完再改写正文：没下成功的图也改写，
        # 因为 /proxy 未命中时还会现拉一次（mode=on），比留外链好
        if plan:
            report_progress('rewriting', f'改写正文 0/{len(plan)}')
        for idx, entry in enumerate(plan, 1):
            try:
                if _rewrite_entry_images(miniflux_client, entry['id'], c):
                    stats['entries_rewritten'] += 1
            except Exception as e:
                logger.error(f'[图片预热] 改写条目 {entry.get("id")} 失败: {e}')
                stats['failed'] += 1
            if idx % 10 == 0 or idx == len(plan):
                report_progress('rewriting', f'改写正文 {idx}/{len(plan)}')

        cleanup_summary = ''
        if getattr(config, 'image_prefetch_cleanup_read', False):
            try:
                cutoff = start - config.image_prefetch_read_retention_days * 86400
                hashes = expired_image_hashes(miniflux_client, c['attrs'], cutoff)
                count, size = cache.evict_read(hashes)
                stats['read_evicted'] = count
                stats['read_freed_bytes'] = size
                cleanup_summary = f'已读清理 {count} 张，释放 {size / 1024 ** 2:.2f} MB'
            except Exception as exc:
                # 引用检查失败不能阻断原有容量和超龄淘汰。
                logger.warning(f'已读图片清理未完成: {exc}')
                cleanup_summary = '已读清理未完成，详见日志'
            cache.last_read_cleanup = cleanup_summary

        # 每跑一轮顺手淘汰一次，保证容量不会无声涨上去
        removed, freed = cache.evict()
        stats['evicted'] = removed
        stats['freed_mb'] = round(freed / 1024 / 1024, 1)
        stats['elapsed'] = round(time.time() - start, 1)
        stats['proxy_base'] = base
        if migrated is not None:
            stats['migrated'] = migrated
        stats['ok'] = True
        stats['reason'] = (
            f'{stats["entries_in_scope"]} 条在范围内 · '
            f'改写 {stats["entries_rewritten"]} 条 · '
            f'下载 {stats["downloaded"]} 张 · 命中缓存 {stats["cache_hit"]} 张 · '
            f'失败 {stats["failed"]}'
        )
        if cleanup_summary:
            stats['reason'] += ' · ' + cleanup_summary
        logger.info(f'[图片预热] 完成：{stats["reason"]}（{stats["elapsed"]}s）')
        return stats

    except Exception as e:
        logger.error(f'[图片预热] 任务异常: {e}')
        logger.error(traceback.format_exc())
        return {'ok': False, 'error': f'{type(e).__name__}: {e}',
                'elapsed': round(time.time() - start, 1)}
    finally:
        _run_lock.release()
