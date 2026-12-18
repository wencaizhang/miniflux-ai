"""在网关的同源 /proxy 路由提供经过校验的图片缓存与下载。"""

import time

from flask import Response, redirect, request

from common.config import get_config
from common.logger import logger
from core.image_cache import get_cache
from core.image_download import fetch_image, image_http_client, raster_mime
from core.image_extract import decode_src, host_allowed
from core.image_prefetch import _cfg
from myapp import app

_PLACEHOLDER = bytes.fromhex(
    '47494638396101000100800000ffffff'
    '00000021f90401000000002c00000000'
    '010001000002024401003b'
)

_last_evict = 0.0
_EVICT_INTERVAL = 300


def _image_response(data, mime, status, cache_control):
    """用可信媒体类型返回图片，并限制独立文档的浏览器权限。

    :param bytes data: 图片字节。
    :param str mime: 由内容识别得到的栅格图片类型。
    :param str status: 代理命中状态。
    :param str cache_control: 缓存策略。
    :return Response: 带图片安全响应头的 Flask 响应。
    """
    response = Response(data, mimetype=mime)
    response.headers['Cache-Control'] = cache_control
    response.headers['X-Proxy-Status'] = status
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return response


def _placeholder_response():
    """返回短期缓存的透明占位图。

    :return Response: 透明 GIF 响应。
    """
    return _image_response(_PLACEHOLDER, 'image/gif', 'placeholder', 'public, max-age=60')


@app.route('/proxy', methods=['GET'])
def image_proxy():
    """解析原图地址，优先提供缓存，按配置下载或回退。

    :return Response: 栅格图片、占位图或关闭预热时的原图重定向。
    :side effect: 可查询 DNS、下载图片、写入缓存并触发淘汰。
    """
    url = decode_src(request.args.get('src', ''))
    if not url:
        return _placeholder_response()

    config = get_config()
    settings = _cfg(config)
    if not host_allowed(url, settings['domains']):
        return _placeholder_response()

    cache = get_cache(config)
    path, ext = cache.get(url)
    success_cache_control = 'public, max-age=604800, immutable'
    if path:
        try:
            with open(path, 'rb') as file:
                data = file.read(settings['max_bytes'] + 1)
            # 旧缓存只记录扩展名，须重新识别内容，避免旧 SVG 被继续同源返回。
            mime = raster_mime(data) if ext != '.svg' and len(data) <= settings['max_bytes'] else None
            if mime:
                return _image_response(data, mime, 'hit', success_cache_control)
        except OSError as error:
            logger.warning('[图片代理] 读取缓存失败：%s', error)

    if settings['mode'] != 'on':
        return redirect(url, code=302)

    with image_http_client(settings['timeout']) as client:
        fetched = fetch_image(client, url, settings['domains'], settings['max_bytes'])
    if fetched is None:
        return _placeholder_response()

    data, mime = fetched
    cache.put(url, data, mime)

    # 按间隔淘汰，避免每次代理请求都扫描缓存索引。
    global _last_evict
    now = time.monotonic()
    if now - _last_evict > _EVICT_INTERVAL:
        _last_evict = now
        try:
            cache.evict()
        except OSError as error:
            logger.warning('[图片代理] 淘汰失败：%s', error)

    return _image_response(data, mime, 'miss', success_cache_control)
