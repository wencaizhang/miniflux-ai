"""解析图片代理前缀，避免写死局域网 IP。

默认写入一个稳定的占位域名：
  http://feeds-proxy.invalid/proxy?src=...
条目正文存这个地址，浏览器读取时由 gateway 的 nginx 用 sub_filter 把它
改写成同源相对路径 /proxy?src=...（见 nginx/nginx.conf 的 /miniflux/ 块）。
这样换电脑、换局域网 IP、换域名都不需要改正文、不需要迁移。

优先级：
  1. config.yml 的 image_prefetch.proxy_base_url（显式配置，例如固定域名/Tailscale 地址）
  2. 内置占位域名 PLACEHOLDER_BASE（由 nginx 在响应时改写）

data/proxy_base_migrated.txt 记录已完成历史迁移的地址；前缀变了（例如从旧 IP
切到占位域名，或显式配置换了域名）时，预热会自动迁移历史正文，只改地址不下载。
"""
import os
from urllib.parse import urlparse

# 仅供存储的占位前缀：.invalid 是保留 TLD，永远不会被真正访问；
# nginx 会在 /miniflux/ 的响应里把它替换成 /proxy。
# 改这里时必须同步改 nginx/nginx.conf 里的 sub_filter。
PLACEHOLDER_BASE = 'http://feeds-proxy.invalid'

# 旧标记可能只完成了第一页，升级后用新文件重新扫描一次。
LAST_FILE = 'data/proxy_base_migrated.txt'


def normalize(base):
    """规整代理前缀，兼容旧部署使用的协议相对地址。

    :param str | None base: 配置或迁移记录中的代理前缀。
    :return str: 合法前缀，非法时为空字符串。
    """
    base = (base or '').strip().rstrip('/')
    if not base:
        return ''
    parsed = urlparse(base)
    if not parsed.netloc or (parsed.scheme not in ('http', 'https') and not base.startswith('//')):
        return ''
    return base


def _read(path):
    try:
        with open(path, encoding='utf-8') as f:
            return normalize(f.read())
    except OSError:
        return ''


def resolve(config):
    """当前应使用的代理前缀：显式配置优先，否则用 nginx 可改写的占位域名。"""
    explicit = normalize(getattr(config, 'image_prefetch_proxy_base', '') or '')
    if explicit:
        return explicit
    return PLACEHOLDER_BASE


def get_last():
    return _read(LAST_FILE)


def set_last(base):
    """原子写入已经完成历史迁移的代理前缀。

    :param str base: 当前代理前缀。
    :return None: 校验通过并写入后返回。
    :raises OSError: 完成标记写入失败。
    :side effect: 创建目录并替换磁盘上的完成标记。
    """
    normalized = normalize(base)
    if not normalized:
        return
    os.makedirs(os.path.dirname(LAST_FILE), exist_ok=True)
    tmp = LAST_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as file:
            file.write(normalized)
        os.replace(tmp, LAST_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
