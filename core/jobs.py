import threading
import time
import traceback
from datetime import datetime

from common.logger import logger

# ---------------- 手动触发任务管理 ----------------
# 管理面板点「立即执行」时不应该阻塞 HTTP 请求（跑一轮摘要可能要几分钟）。
# 这里用后台线程跑，并维护每个任务的运行状态供前端轮询。


class Job:
    def __init__(self, name, label):
        self.name = name
        self.label = label
        self.running = False
        self.last_start = None
        self.last_end = None
        self.last_result = None
        self.last_detail = None
        self.last_error = None
        self.progress = None
        self.run_count = 0

    def snapshot(self):
        return {
            'name': self.name,
            'label': self.label,
            'running': self.running,
            'last_start': self.last_start,
            'last_end': self.last_end,
            'last_result': self.last_result,
            'last_detail': self.last_detail,
            'last_error': self.last_error,
            'progress': self.progress,
            'run_count': self.run_count,
        }


JOBS = {
    'summary': Job('summary', '抓取并生成摘要'),
    'daily_news': Job('daily_news', '生成 AI 日报'),
    'feeds_status': Job('feeds_status', '检查订阅源状态'),
    'image_prefetch': Job('image_prefetch', '图片预热'),
}

_job_lock = threading.Lock()


def _runner(job, func, *args, **kwargs):
    try:
        logger.info(f'[manual] 开始执行: {job.label}')
        result = func(*args, **kwargs)
        if isinstance(result, dict):
            # 结构化结果直接存，前端好展示
            job.last_result = result
            job.last_detail = result
        else:
            job.last_result = result if result is None else str(result)[:500]
            job.last_detail = None
        job.last_error = None
        logger.info(f'[manual] 执行完成: {job.label} -> {result}')
    except Exception as e:
        job.last_error = f'{type(e).__name__}: {e}'
        job.last_result = None
        job.last_detail = None
        logger.error(f'[manual] 执行失败: {job.label} -> {e}')
        logger.error(traceback.format_exc())
    finally:
        job.running = False
        job.progress = None
        job.last_end = datetime.now().isoformat(timespec='seconds')


def trigger_job(name, func, *args, **kwargs):
    """启动一个后台任务。同一个任务不允许并发，返回 (ok, message)。"""
    job = JOBS.get(name)
    if job is None:
        return False, f'未知任务: {name}'

    with _job_lock:
        if job.running:
            return False, f'{job.label} 正在执行中，请稍候'
        job.running = True
        job.last_start = datetime.now().isoformat(timespec='seconds')
        job.last_error = None
        job.progress = None
        job.run_count += 1

    threading.Thread(
        target=_runner,
        args=(job, func) + args,
        kwargs=kwargs,
        daemon=True,
        name=f'job-{name}',
    ).start()
    return True, f'{job.label} 已开始执行'


def jobs_snapshot():
    return {name: job.snapshot() for name, job in JOBS.items()}


def set_job_progress(name, payload):
    """更新正在运行任务的实时进度（仅后台手动触发的任务生效）。"""
    job = JOBS.get(name)
    if job is None:
        return
    with _job_lock:
        if job.running:
            job.progress = payload


# ---------------- 下次定时任务倒计时 ----------------


def _parse_hhmm(text):
    try:
        h, m = str(text).split(':')
        return int(h), int(m)
    except (ValueError, AttributeError):
        return None


def next_run_times():
    """根据当前配置算出各定时任务下次执行时间。"""
    from common.config import get_config

    config = get_config()
    now = datetime.now()
    out = {}

    def next_for_hhmm_list(values):
        best = None
        for value in values or []:
            hm = _parse_hhmm(value)
            if not hm:
                continue
            target = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
            if target <= now:
                from datetime import timedelta
                target = target + timedelta(days=1)
            if best is None or target < best:
                best = target
        return best

    ai_next = next_for_hhmm_list(config.ai_news_schedule) if config.ai_news_enabled else None
    if ai_next:
        out['ai_news'] = ai_next.isoformat(timespec='seconds')

    if config.feeds_status_enabled:
        fs_next = next_for_hhmm_list([config.feeds_status_schedule])
        if fs_next:
            out['feeds_status'] = fs_next.isoformat(timespec='seconds')

    interval = config.miniflux_schedule_interval
    if interval:
        from datetime import timedelta
        out['summary_poll_minutes'] = int(interval)
        out['summary_next'] = (now + timedelta(minutes=int(interval))).isoformat(timespec='seconds')

    return out
