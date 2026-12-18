"""为图片预热和代理下载经过地址校验的栅格图片。"""

import httpx2

from common.logger import logger
from core.image_extract import resolve_image_addresses

_USER_AGENT = 'Mozilla/5.0 (compatible; miniflux-ai-image-prefetch/1.0)'
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5


def image_http_client(timeout):
    """创建图片专用客户端，调用方负责关闭。

    :param float timeout: 单次网络操作的超时时间（秒）。
    :return httpx2.Client: 用于直连已校验 IP 的客户端。
    """
    # 同一 IP 可能承载多个域名，禁用空闲连接复用以保证每次使用正确的 TLS 主机名。
    return httpx2.Client(
        timeout=timeout,
        trust_env=False,
        limits=httpx2.Limits(max_keepalive_connections=0),
    )


def raster_mime(data):
    """根据文件签名确定可从应用同源返回的栅格格式。

    :param bytes data: 下载或缓存中的图片内容。
    :return str | None: 识别出的媒体类型，未知格式或 SVG 返回 None。
    """
    for signature, mime in (
        (b'\x89PNG\r\n\x1a\n', 'image/png'),
        (b'\xff\xd8\xff', 'image/jpeg'),
        (b'GIF87a', 'image/gif'),
        (b'GIF89a', 'image/gif'),
        (b'BM', 'image/bmp'),
        (b'\x00\x00\x01\x00', 'image/x-icon'),
        (b'II*\x00', 'image/tiff'),
        (b'MM\x00*', 'image/tiff'),
    ):
        if data.startswith(signature):
            return mime
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    if data[4:8] == b'ftyp' and data[8:12] in (b'avif', b'avis'):
        return 'image/avif'
    return None


def _open_image_response(client, target, addresses):
    """尝试连接已校验的地址，保留 HTTP Host 与 TLS 校验主机名。

    :param httpx2.Client client: 图片专用客户端。
    :param httpx2.URL target: 本次请求的原始目标。
    :param tuple[str, ...] addresses: 已通过校验的连接地址。
    :return httpx2.Response | None: 待关闭的流式响应，或连接失败。
    :raises httpx2.HTTPError: 建连以外的 HTTP 错误。
    :side effect: 发起 HTTP 请求。
    """
    for address in addresses:
        request = httpx2.Request(
            'GET',
            target.copy_with(host=address),
            headers={'Host': target.netloc, 'User-Agent': _USER_AGENT},
            extensions={'sni_hostname': target.raw_host.decode('ascii')},
        )
        try:
            return client.send(request, stream=True, follow_redirects=False)
        except (httpx2.ConnectError, httpx2.ConnectTimeout):
            # 部分容器只有单栈出网，失败后仍可尝试同一轮解析出的其他地址。
            continue
    return None


def fetch_image(client, url, domains, max_bytes):
    """下载图片并校验每一跳的域名和连接地址。

    :param httpx2.Client client: 图片专用客户端。
    :param str url: 原始图片地址。
    :param list[str] | None domains: 所有跳转均须满足的可选白名单。
    :param int max_bytes: 解码后允许读取的最大字节数。
    :return tuple[bytes, str] | None: 栅格图片与可信媒体类型，失败时返回 None。
    :side effect: 进行 DNS 解析和有限次数的网络请求。
    """
    try:
        target = httpx2.URL(url)
        for _ in range(_MAX_REDIRECTS + 1):
            addresses = resolve_image_addresses(str(target), domains)
            if not addresses:
                return None

            response = _open_image_response(client, target, addresses)
            if response is None:
                return None
            try:
                if response.status_code in _REDIRECT_CODES and response.headers.get('location'):
                    target = target.join(response.headers['location'])
                    continue
                if response.status_code != 200:
                    return None

                declared_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                if declared_type == 'image/svg+xml':
                    return None
                if declared_type and declared_type != 'application/octet-stream' and not declared_type.startswith('image/'):
                    return None

                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > max_bytes:
                        return None
                    data.extend(chunk)
                mime = raster_mime(data)
                return (bytes(data), mime) if mime else None
            finally:
                response.close()
    except (httpx2.HTTPError, httpx2.InvalidURL, OSError, ValueError) as error:
        logger.debug('图片请求失败：%s', type(error).__name__)
    return None
