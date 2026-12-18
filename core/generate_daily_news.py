import json
import time

from common import logger, get_config
from core.get_ai_result import get_ai_result


def generate_daily_news(miniflux_client, clear_entries=True):
    """生成日报。

    clear_entries=False 时保留 entries.json（手动触发用，避免把累积的历史摘要清掉）。
    定时任务仍用 True，保持原行为。
    """
    config = get_config()
    logger.info(f'Generating daily news (clear_entries={clear_entries})')
    # fetch entries.json
    # 用 _load_entries 而非裸 json.load：文件损坏时会隔离保留原文件，
    # 不会静默当作“没有数据”（旧实现只打一行 warning 就 return，问题很容易被忽略）。
    from core.process_entries import _load_entries, _save_entries
    entries = _load_entries()

    if not entries:
        logger.info('No entries to generate daily news')
        return []

    try:
        if not config.ai_news_prompts:
            logger.error('ai_news.prompts 未配置，跳过日报生成')
            return []

        contents = '\n'.join([i['content'] for i in entries])
        # greeting
        greeting = get_ai_result(config.ai_news_prompts['greeting'], time.strftime('%B %d, %Y at %I:%M %p'))
        # summary_block
        summary_block = get_ai_result(config.ai_news_prompts['summary_block'], contents)
        # summary
        summary = get_ai_result(config.ai_news_prompts['summary'], summary_block)

        response_content = greeting + '\n\n### 🌐Summary\n' + summary + '\n\n### 📝News\n' + summary_block

        logger.info('Generated daily news successfully')

        with open('data/ai_news.json', 'w') as f:
            json.dump(response_content, f, indent=4, ensure_ascii=False)

        # trigger miniflux feed refresh
        feeds = miniflux_client.get_feeds()
        ai_news_feed_id = next((item['id'] for item in feeds if 'Newsᴬᴵ for you' in item['title']), None)

        if ai_news_feed_id:
            miniflux_client.refresh_feed(ai_news_feed_id)
            logger.debug('Successfully refreshed the ai_news feed in Miniflux!')
    
    except Exception as e:
        logger.error(f'Error generating daily news: {e}')
    
    finally:
        if clear_entries:
            try:
                # 原子写入，避免清空操作被中断后留下半个 JSON
                _save_entries([])
                logger.info('Cleared entries.json')
            except Exception as e:
                logger.error(f'Failed to clear entries.json: {e}')
        else:
            logger.info('保留 entries.json（手动触发模式）')