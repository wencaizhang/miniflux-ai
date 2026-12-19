"""从条目 HTML 里提取图片地址，并把它们改写成图片代理地址。

实测约束（README「实测发现的两个坑」）：

1. **`str(soup)` 不等于原文**：346 条里 338 条会因为 attribute 顺序重排而字节不同。
   语义无损，但不要写「改写结果等于原文」这类断言。
2. **改写不是幂等的**：不改防护会套娃成 `/proxy?src=/proxy?src=https://...`，
   而且不报错、只静默产生坏链接。所以每处 MUST 判断 `is_rewritten()`。

另外这里刻意**不做**「把懒加载属性合并进 src 后删掉原属性」那类清洗：
正文里除图片地址外的所有东西都原样保留，出问题好定位，也避免破坏站点自己的排版。
"""
import base64
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup

# 预设的懒加载属性名。实测 2851 张图里除 src 外命中为 0，
# 清单保留是因为成本极低，且管理面板会显示每个属性的命中数——
# 两周后仍是 0 的就是可删的死代码，用数据决定而不是凭感觉。
DEFAULT_IMAGE_ATTRS = [
    'src',
    'data-src',
    'data-original',
    'data-lazy-src',
    'data-actualsrc',
    'file',        # phpwind 常见
    'zoomfile',    # phpwind 附件大图
]

PROXY_PATH = '/proxy'

# 改写时写在最前面的「协议相对基础地址」，由 config 注入，如 "//10.15.64.46:9080".
#
# 实测三种写法（结论已按实测修正）：
#   /proxy?src=X                       → 存成 https://<文章域名>/proxy?src=X   ❌
#   //host:9080/proxy?src=X            → 存成 https://host:9080/proxy?src=X      ❌（它总是补 https）
#   http://host:9080/proxy?src=X       → 原样保留                              ✅
#                                         前提：必须关掉 MEDIA_PROXY_MODE
#
# 默认空字符串时退化为相对路径，只适用于「页面和代理同源」的场景，
# 在 Miniflux + Nextflux 下不可用。
_PROXY_BASE = ''

# 属性命中计数（面板展示用）。key=属性名，value=累计提取到的地址数。
_attr_hits = {}
_hits_lock = __import__('threading').Lock()


def attr_hit_stats():
    with _hits_lock:
        return dict(_attr_hits)


def record_attr_hits(attrs):
    """记录一次提取命中了哪些属性（供面板展示，判断哪些属性是死代码）。"""
    with _hits_lock:
        for a in attrs:
            _attr_hits[a] = _attr_hits.get(a, 0) + 1


# ---------------- 地址编解码 ----------------

def encode_src(url):
    """把原图 URL 编成 base64url，放进 /proxy?src= 参数。

    为什么要完整编码 URL 而不是只存 hash：
    正文被改写后，原始地址只存在于这个参数里。若只存 hash 再查表，
    缓存被清空（或换机器）后就彻底失联，无法还原、也无法重新下载。
    """
    return base64.urlsafe_b64encode(url.encode('utf8')).decode('ascii').rstrip('=')


def decode_src(value):
    """encode_src 的逆操作。失败返回 None（调用方按坏请求处理）。"""
    if not value:
        return None
    padded = value + '=' * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf8')
    except (ValueError, UnicodeDecodeError):
        return None


def set_proxy_base(base):
    """设置改写的地址前缀（由 config 的 image_prefetch.proxy_base_url 注入）。

    base 为空 → 退化为相对路径 /proxy?src=...
    base 如 "//10.15.64.46:9080" → 写成 //10.15.64.46:9080/proxy?src=...
    """
    global _PROXY_BASE
    _PROXY_BASE = (base or '').rstrip('/')


def proxy_url(url):
    return f'{_PROXY_BASE}{PROXY_PATH}?src={encode_src(url)}'


def is_rewritten(value):
    """是否已经是「当前配置下」的代理地址。幂等防护的关键。

    注意判定必须带上当前 _PROXY_BASE：
    只有前缀与当前配置一致才算完成。否则改了 proxy_base_url 后重跑，
    旧前缀的地址会被当成「已完成」跳过，变成永远修不回来的脏数据
    （实测踩过：//host → http://host 时 310 条被跳过）。

    同时也要能识别「不是当前前缀、但确实是代理地址」的旧值，
    让 rewrite_images 能把他覆写成新前缀。
    """
    if not isinstance(value, str):
        return False
    current = f'{_PROXY_BASE}{PROXY_PATH}?src='
    return value.startswith(current)


def is_any_proxy_url(value):
    """是否是任意形式的代理地址（不管前缀对不对）——用于识别需重写的旧值。"""
    if not isinstance(value, str):
        return False
    return f'{PROXY_PATH}?src=' in value


# ---------------- URL 归一与过滤 ----------------

def normalize_url(url, base_url=None):
    """相对路径按条目原文链接补全；返回绝对 URL 或 None（不可用）。"""
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    # data: / about: / javascript: 一律不要（data: 是占位图）
    low = url.lower()
    if low.startswith(('data:', 'about:', 'javascript:', 'blob:')):
        return None
    if low.startswith('//'):
        scheme = urlparse(base_url or 'http://x').scheme or 'http'
        return f'{scheme}:{url}'
    absolute = urljoin(base_url, url) if base_url else url
    parsed = urlparse(absolute)
    if parsed.scheme not in ('http', 'https'):
        return None
    return absolute


# 绝对不会是图床的内网/保留地址后缀。hostname 字面量直接拒绝，不用查 DNS。
_PRIVATE_SUFFIXES = ('.local', '.localhost', '.internal', '.lan', '.home.arpa')
_PRIVATE_HOSTNAMES = ('localhost', 'localhost.localdomain')

_FAKE_IP_NETWORKS = {
    4: ipaddress.ip_network('198.18.0.0/15'),
    6: ipaddress.ip_network('2001:2::/48'),
}


def _ip_is_public(ip):
    """判断地址是否可用于下载，兼容本地透明代理的 fake-IP 网段。

    :param IPv4Address | IPv6Address ip: 解析得到的 IP 地址。
    :return bool: 普通公网地址或受支持的 fake-IP 时为真。
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip in _FAKE_IP_NETWORKS[ip.version] or (
        ip.is_global and not ip.is_multicast and not ip.is_reserved
        and not getattr(ip, 'is_site_local', False)
    )


def resolve_image_addresses(url, patterns):
    """校验一个下载目标并解析可直接用于连接的地址。

    :param str url: 当前请求或重定向目标的绝对 URL。
    :param list[str] | None patterns: 可选图片域名白名单。
    :return tuple[str, ...]: 去重后的可连接地址；校验失败时为空。
    :side effect: 对非 IP 字面量执行 DNS 查询。所有结果都须通过公网检查。
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower().rstrip('.')
        if parsed.scheme not in ('http', 'https') or parsed.username is not None:
            return ()
        if not host or '%' in host or host in _PRIVATE_HOSTNAMES or host.endswith(_PRIVATE_SUFFIXES):
            return ()
        if patterns and not _matches_image_domain(host, patterns):
            return ()
        port = parsed.port

        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        else:
            # fake-IP 例外只接受本机 DNS 为域名分配的地址。
            mapped = getattr(literal, 'ipv4_mapped', None) or literal
            if mapped in _FAKE_IP_NETWORKS[mapped.version]:
                return ()
            addresses = [literal]

        if any(not _ip_is_public(address) for address in addresses):
            return ()
        return tuple(dict.fromkeys(map(str, addresses)))
    except (OSError, ValueError):
        return ()


def _matches_image_domain(host, patterns):
    """判断规范化域名是否匹配白名单。

    :param str host: 小写主机名。
    :param list[str] patterns: 精确或后缀匹配规则。
    :return bool: 是否命中任一规则。
    """
    for pattern in patterns:
        value = str(pattern).strip().lower().rstrip('.')
        if value.startswith('*.'):
            suffix = value[2:]
            if host == suffix or host.endswith('.' + suffix):
                return True
        elif value.startswith('.'):
            if host.endswith(value):
                return True
        elif value and host == value:
            return True
    return False


def host_allowed(url, patterns):
    """判断图片地址是否满足域名规则及公网约束。

    :param str url: 待检验的图片 URL。
    :param list[str] | None patterns: 可选白名单。
    :return bool: 至少有一个允许的连接地址时为真。
    :side effect: 可能查询 DNS。
    """
    return bool(resolve_image_addresses(url, patterns))


# ---------------- 提取 ----------------

def extract_images(html, base_url=None, attrs=None, domains=None, *, pending_only=False, record_hits=True):
    """提取图片地址，并保留首次出现的顺序。

    :param str html: 条目正文。
    :param str | None base_url: 补全相对地址时使用的文章 URL。
    :param list[str] | None attrs: 待检查的图片属性。
    :param list[str] | None domains: 可选域名限制。
    :param bool record_hits: 清理扫描关闭计数，避免重复累计预热属性命中。
    :param bool pending_only: 跳过已使用当前前缀的图片。
    :return tuple[list[str], list[str]]: 去重后的图片地址与命中的属性名。
    :side effect: 更新属性命中统计，配置域名限制时可能查询 DNS。
    """
    attrs = attrs or DEFAULT_IMAGE_ATTRS
    if not html:
        return [], []

    soup = BeautifulSoup(html, 'html.parser')
    seen = []
    seen_set = set()
    hit_attrs = []

    for img in soup.find_all('img'):
        for attr in attrs:
            raw = img.get(attr)
            if not raw or not isinstance(raw, str):
                continue
            if pending_only and is_rewritten(raw):
                continue
            # 旧前缀的代理地址 → 取回原始外链，否则会把代理地址当成要下载的目标
            candidate = extract_original(raw)
            url = normalize_url(candidate, base_url)
            if not url:
                continue
            if domains is not None and not host_allowed(url, domains):
                continue
            hit_attrs.append(attr)
            if url not in seen_set:
                seen_set.add(url)
                seen.append(url)

    if record_hits and hit_attrs:
        record_attr_hits(hit_attrs)
    return seen, hit_attrs


# ---------------- 改写 ----------------

def extract_original(value):
    """从任意形式的代理地址里取回原始外链；不是代理地址就原样返回。

    用于「proxy_base_url 改了，旧前缀需要更新」的场景：
    不能把旧代理地址当作真外链再包一层（那就是套娃）。
    """
    if not isinstance(value, str) or PROXY_PATH + '?src=' not in value:
        return value
    m = re.search(re.escape(PROXY_PATH) + r'\?src=([A-Za-z0-9_-]+)', value)
    if not m:
        return value
    original = decode_src(m.group(1))
    return original or value


def rewrite_images(html, base_url=None, attrs=None, domains=None, *, proxy_only=False):
    """将图片地址改写为当前代理前缀，保留其他正文内容。

    :param str html: 原始正文。
    :param str | None base_url: 补全相对图片地址所用的文章 URL。
    :param list[str] | None attrs: 需要处理的图片属性。
    :param list[str] | None domains: 可选图片域名白名单。
    :param bool proxy_only: 迁移时只处理已经代理过的图片。
    :return tuple[str, int]: 新正文及实际改写的属性数。
    :side effect: 可能查询图片域名。
    """
    attrs = attrs or DEFAULT_IMAGE_ATTRS
    if not html:
        return html, 0

    soup = BeautifulSoup(html, 'html.parser')
    changed = 0

    for img in soup.find_all('img'):
        for attr in attrs:
            raw = img.get(attr)
            if not raw or not isinstance(raw, str):
                continue
            if is_rewritten(raw) or (proxy_only and not is_any_proxy_url(raw)):
                continue
            # 旧前缀的代理地址：先取回原始 URL，避免二次套娃
            candidate = extract_original(raw)
            url = normalize_url(candidate, base_url)
            if not url:
                continue
            if domains is not None and not host_allowed(url, domains):
                continue
            new_value = proxy_url(url)
            if new_value != raw:
                img[attr] = new_value
                changed += 1

    if changed == 0:
        # 没改动就返回原字符串，避免 bs4 无谓的属性重排
        return html, 0
    return str(soup), changed


def already_rewritten(html, attrs=None):
    """正文里是否已经是**当前前缀**的代理地址（用于判断该条目是否已处理完）。

    必须用 is_rewritten（带前缀），不能用 is_any_proxy_url——
    否则改了 proxy_base_url 后，旧前缀的条目会被当成已完成，永远不修复。
    """
    if not html:
        return False
    attrs = attrs or DEFAULT_IMAGE_ATTRS
    soup = BeautifulSoup(html, 'html.parser')
    for img in soup.find_all('img'):
        for attr in attrs:
            if is_rewritten(img.get(attr)):
                return True
    return False
