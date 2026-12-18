import logging

logger = logging.getLogger('miniflux_ai')
logger.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s - %(filename)s - %(levelname)s - %(message)s')
console = logging.StreamHandler()
console.setFormatter(formatter)
logger.addHandler(console)


def apply_log_level(level_name):
    """配置热加载后同步调整日志级别。

    只改 logger 自身级别，不动 handler：handler 一旦被抬到 WARNING，
    管理面板的 ring buffer 就再也收不到 INFO 了（之前踩过）。
    """
    level = getattr(logging, str(level_name or 'INFO').upper(), logging.INFO)
    logger.setLevel(level)
    # 注意：logger 的 propagate 默认 True，但 root 可能没 handler；
    # 我们自己的 console handler 始终保持 NOTSET，由 logger 级别统一控。
    for handler in logger.handlers:
        if handler.level != logging.NOTSET:
            handler.setLevel(logging.NOTSET)
