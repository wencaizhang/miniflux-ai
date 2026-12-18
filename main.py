import concurrent.futures
import time
import traceback

import miniflux
import schedule

from common import get_config, logger, apply_log_level
from services.feeds_status_service import ensure_miniflux_feed, generate_feeds_status, resolve_feeds_status_url
from myapp import app
from core import fetch_unread_entries, generate_daily_news


def wait_for_miniflux(config):
    """启动时等 Miniflux 可用。注意这里每次都会用当前配置重建 client。"""
    while True:
        try:
            client = miniflux.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)
            client.me()
            logger.info('Successfully connected to Miniflux!')
            return client
        except Exception as e:
            logger.error('Cannot connect to Miniflux: %s' % e)
            time.sleep(3)


def resolve_ai_news_url(config=None):
    config = config or get_config()
    if not config.ai_news_url:
        return None
    return config.ai_news_url.rstrip('/') + '/rss/ai-news'


def _run_fetch(config, client):
    """定时轮询入口：每次执行读当前配置（interval 改了下一轮生效）。"""
    fetch_unread_entries(get_config(), client)


def _reload_config_safely():
    """定时线程里尝试热加载，配置坏了不能把调度搞挂。"""
    try:
        config = get_config()
        apply_log_level(config.log_level)
        return config
    except Exception as e:
        logger.error(f'配置重载失败，继续用旧配置: {e}')
        return get_config()


def my_schedule():
    config = get_config()
    apply_log_level(config.log_level)
    client = wait_for_miniflux(config)

    # 首轮立即跑一次未读抓取
    if config.miniflux_schedule_interval:
        interval = config.miniflux_schedule_interval
    else:
        interval = 15 if config.miniflux_webhook_secret else 1
    schedule.every(interval).minutes.do(_run_fetch, config, client)

    # 图片预热：每轮摘要轮询后跟着跑一次。
    # 不单独开定时：预热本来就是「读前把图先拉好」，
    # 跟摘要在同一个节奏上最自然，也不会因为用户改 interval 而脱节。
    # mode=off 时任务内部会直接返回，不会产生任何网络请求。
    def _run_image_prefetch():
        from core.image_prefetch import prefetch_images
        cfg = get_config()
        if getattr(cfg, 'image_prefetch_mode', 'off') != 'on':
            return
        prefetch_images(cfg, client)

    if interval:
        # 必须赶在 schedule.run_all() 之前注册：否则启动时不会跑首轮，
        # 要等一整个 interval（默认 15 分钟）才第一次预热。
        schedule.every(interval).minutes.do(_run_image_prefetch)
        if getattr(config, 'image_prefetch_mode', 'off') == 'on':
            logger.info(f'图片预热已启用，跟随摘要轮询每 {interval} 分钟执行一次')

    # 首轮立即跑一次未读抓取 + 图片预热
    schedule.run_all()

    # 日报 / 订阅源状态：注册时用启动配置，但任务内部都会重新 get_config()
    if config.ai_news_enabled:
        ensure_miniflux_feed(client, resolve_ai_news_url(config), 'ai_news')
        for ai_schedule in config.ai_news_schedule:
            schedule.every().day.at(ai_schedule).do(generate_daily_news, client)
            logger.info(f'Successfully added the ai_news schedule: {ai_schedule}')

    if config.feeds_status_enabled:
        ensure_miniflux_feed(client, resolve_feeds_status_url(config.feeds_status_url), 'feeds_status')
        schedule.every().day.at(config.feeds_status_schedule).do(
            generate_feeds_status,
            client,
            config.feeds_status_url,
        )
        logger.info(f'Successfully added the feeds_status schedule: {config.feeds_status_schedule}')

    logger.info('调度器已启动，配置变更会自动热加载（定时任务注册项需重启才会调整）')

    while True:
        try:
            schedule.run_pending()
            time.sleep(1)
        except Exception as e:
            logger.error(f'An error occurred in the schedule loop: {e}')
            logger.error(traceback.format_exc())
            time.sleep(30)


def my_flask():
    config = get_config()
    logger.info(f'Starting admin panel on 0.0.0.0:80 (config: {config.path})')
    # threaded=True 让 webhook 和手动触发互不阻塞
    app.run(host='0.0.0.0', port=80, threaded=True)


if __name__ == '__main__':
    config = get_config()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        # 管理面板始终开启（不再依赖是否有 webhook/schedule 配置）
        executor.submit(my_flask)
        executor.submit(my_schedule)
