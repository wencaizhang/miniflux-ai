import collections
import logging
import threading

from common.logger import logger

# 保留最近 N 行日志，供管理面板查看（容器 stdout 里翻日志要 docker logs，不方便）
_MAX_LINES = 300
_buffer = collections.deque(maxlen=_MAX_LINES)
_lock = threading.Lock()


class RingBufferHandler(logging.Handler):
    """把日志塞进内存 ring buffer，管理面板通过 /admin/api/logs 读取。"""

    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with _lock:
            _buffer.append(msg)


def install():
    """在 logger 上装 ring buffer。幂等。"""
    for h in logger.handlers:
        if isinstance(h, RingBufferHandler):
            return
    handler = RingBufferHandler()
    if logger.handlers and logger.handlers[0].formatter:
        handler.setFormatter(logger.handlers[0].formatter)
    logger.addHandler(handler)


def snapshot(limit=_MAX_LINES):
    with _lock:
        return list(_buffer)[-limit:]
