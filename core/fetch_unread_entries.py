import concurrent.futures
import time
import traceback

from common.logger import logger
from core.process_entries import process_entry


def fetch_unread_entries(config, miniflux_client):
    """抓取未读并跑 agent。

    返回处理统计 dict，供管理面板展示“到底处理了多少条、为什么跳过”。
    """
    entries = miniflux_client.get_entries(status=['unread'], limit=1000)
    total = len(entries['entries'])
    start_time = time.time()

    if total == 0:
        logger.info('No new entries')
        return {
            'unread_total': 0, 'processed': 0, 'skipped': 0,
            'reason': 'Miniflux 里没有未读条目',
            'elapsed': 0,
        }

    logger.info(f'Get unread entries: {total}')

    # 先预判哪些会被过滤，好给出“为什么没变化”的明确解释。
    # 分成两类统计，因为它们的含义完全不同，混成一句会让人误以为“没生成摘要”：
    #   has_summary  —— 之前已经处理过，摘要就在正文开头（条目仍保持未读，方便回看）
    #   denied       —— 命中 deny_list / 内置黑名单，本来就不处理（例如 bilibili 无正文）
    from core.entry_filter import filter_entry
    # 关闭的任务不会写入正文；其既有标题块仍应识别为「已有处理」。
    agent_titles = [a[1]['title'] for a in config.agents.items()]
    candidates = []
    skipped_summary = []
    skipped_denied = []
    for entry in entries['entries']:
        if any(filter_entry(config, agent, entry) for agent in config.enabled_agents.items()):
            candidates.append(entry)
            continue
        # 区分“之前处理过”与“配置上就不处理”
        if entry['content'].startswith(tuple(agent_titles)):
            skipped_summary.append(entry['id'])
        else:
            skipped_denied.append(entry['id'])

    logger.info(
        f'需处理: {len(candidates)} 条, 跳过: {len(skipped_summary) + len(skipped_denied)} 条'
        f'（已有摘要 {len(skipped_summary)} 条，命中 deny_list {len(skipped_denied)} 条）'
    )

    ok_count = 0
    fail_count = 0
    if candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=config.llm_max_workers) as executor:
            futures = [executor.submit(process_entry, miniflux_client, entry) for entry in candidates]
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                    ok_count += 1
                except Exception as e:
                    fail_count += 1
                    logger.error(traceback.format_exc())
                    logger.error('generated an exception: %s' % e)

    elapsed = round(time.time() - start_time, 1)
    if ok_count > 0:
        logger.info(f'Done: 成功 {ok_count} 条, 失败 {fail_count} 条, 耗时 {elapsed}s')

    n_summary = len(skipped_summary)
    n_denied = len(skipped_denied)

    # 文案说明：已有摘要的条目**故意保持未读**。
    # 不标已读是因为 status 是你在阅读器里区分“我读过”和“AI 处理过”的唯一依据，
    # 标了就读不清了。所以这里要把原因写清楚，否则会让人以为摘要没生成。
    # 长度控制在一行内（面板里是一行小字），详细解释放在“诊断未读状态”面板。
    if candidates:
        reason = (
            f'{total} 条未读：{len(candidates)} 条待处理 · '
            f'{n_summary} 条已有摘要 · {n_denied} 条命中 deny_list'
        )
    else:
        parts = []
        if n_summary:
            parts.append(f'{n_summary} 条已有摘要（正文开头的“AI 摘要：”，仍保持未读供你回看）')
        if n_denied:
            parts.append(f'{n_denied} 条命中 deny_list 不处理')
        reason = f'{total} 条未读本轮无变化：' + ' · '.join(parts)

    return {
        'unread_total': total,
        'processed': ok_count,
        'failed': fail_count,
        'skipped': n_summary + n_denied,
        'skipped_summary': n_summary,
        'skipped_denied': n_denied,
        'reason': reason,
        'elapsed': elapsed,
    }
