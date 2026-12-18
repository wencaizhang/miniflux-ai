"""图片预热/代理的回归测试。

重点盯 README「实测发现的两个坑」：
  坑 1  str(soup) 不等于原文（attribute 重排）→ 只断言「地址被换」，不断言「全文相等」
  坑 2  改写不是幂等的 → 必须验证重跑不套娃

跑法：docker exec -w /app miniflux_ai python -m pytest tests/test_image_prefetch.py -q
（或直接 python tests/test_image_prefetch.py，内置了简易 runner）
"""
import os
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.image_cache import ImageCache, _parse_size  # noqa: E402
from core.image_extract import (  # noqa: E402
    already_rewritten,
    decode_src,
    encode_src,
    extract_images,
    host_allowed,
    is_rewritten,
    normalize_url,
    proxy_url,
    rewrite_images,
)
from core.image_prefetch import _match_any  # noqa: E402


# ---------------- 地址编解码 ----------------

def test_encode_decode_roundtrip():
    for url in [
        'https://image.woshipm.com/a.jpg',
        'https://x.com/a.png?w=100&h=200#frag',
        'https://x.com/中文路径.jpg',
    ]:
        assert decode_src(encode_src(url)) == url


def test_decode_invalid_returns_none():
    assert decode_src('') is None
    assert decode_src('!!!not-base64!!!') is None


def test_proxy_url_shape():
    from core.image_extract import set_proxy_base
    set_proxy_base('')          # 相对路径模式
    assert proxy_url('https://x.com/a.jpg').startswith('/proxy?src=')
    set_proxy_base('//10.0.0.1:9080')   # 协议相对模式（生产用）
    assert proxy_url('https://x.com/a.jpg').startswith('//10.0.0.1:9080/proxy?src=')
    set_proxy_base('')


def test_is_rewritten_respects_current_base():
    """is_rewritten 必须按当前前缀判定，否则改前缀后旧条目永远修不回来。"""
    from core.image_extract import set_proxy_base
    set_proxy_base('http://10.0.0.1:9080')
    try:
        assert is_rewritten('http://10.0.0.1:9080/proxy?src=abc')
        # 旧前缀不算「已完成」，否则不会被重写
        assert not is_rewritten('//10.0.0.1:9080/proxy?src=abc')
        assert not is_rewritten('https://x.com/a.jpg')
        assert not is_rewritten(None)
    finally:
        set_proxy_base('')


def test_migrate_old_prefix_without_nesting():
    """proxy_base_url 变了以后重跑：旧前缀应被换成新前缀，且不能套娃。"""
    from core.image_extract import set_proxy_base
    from core.image_extract import extract_original

    set_proxy_base('//10.0.0.1:9080')
    o1, n1 = rewrite_images('<img src="https://ok.com/a.jpg">', domains=None)
    assert n1 == 1 and '//10.0.0.1:9080/proxy?src=' in o1

    # 换前缀
    set_proxy_base('http://10.0.0.1:9080')
    try:
        old_val = '//10.0.0.1:9080/proxy?src=' + encode_src('https://ok.com/a.jpg')
        assert extract_original(old_val) == 'https://ok.com/a.jpg'

        o2, n2 = rewrite_images(o1, domains=None)
        assert n2 == 1, '旧前缀未被迁移'
        assert o2.count('/proxy?src=') == 1, '套娃了'
        assert 'http://10.0.0.1:9080/proxy?src=' in o2
        # 再跑一次必须稳定
        o3, n3 = rewrite_images(o2, domains=None)
        assert n3 == 0 and o3 == o2
    finally:
        set_proxy_base('')


def test_is_rewritten():
    assert is_rewritten('/proxy?src=abc')
    assert not is_rewritten('https://x.com/a.jpg')
    assert not is_rewritten(None)


def test_rewrite_with_proxy_base_no_nesting():
    """带前缀改写也必须幂等。"""
    from core.image_extract import set_proxy_base
    set_proxy_base('//10.0.0.1:9080')
    try:
        html = '<img src="https://ok.com/a.jpg">'
        o1, n1 = rewrite_images(html, domains=None)
        o2, n2 = rewrite_images(o1, domains=None)
        assert n1 == 1 and n2 == 0
        assert '//10.0.0.1:9080/proxy?src=' in o1
        assert '//10.0.0.1:9080/proxy?src=//10.0.0.1' not in o2
    finally:
        set_proxy_base('')


# ---------------- URL 归一与过滤 ----------------

def test_normalize_relative_and_protocol_relative():
    assert normalize_url('/att/1.jpg', 'https://bbs.example.com/p/1') == \
        'https://bbs.example.com/att/1.jpg'
    assert normalize_url('//cdn.x.com/a.png', 'https://bbs.example.com/p/1') == \
        'https://cdn.x.com/a.png'


def test_normalize_rejects_non_http():
    for bad in ['data:image/gif;base64,AAA', 'javascript:void(0)', 'about:blank', '']:
        assert normalize_url(bad) is None


def test_host_allowed():
    """验证白名单匹配后仍须检查解析得到的地址。

    :return None: 域名规则和公网限制符合预期时通过。
    """
    pats = ['*.hdslb.com', 'image.woshipm.com']
    public = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('8.8.8.8', 0))]
    with patch('core.image_extract.socket.getaddrinfo', return_value=public):
        assert host_allowed('https://i2.hdslb.com/a.jpg', pats)
        assert host_allowed('https://hdslb.com/a.jpg', pats)
        assert host_allowed('https://image.woshipm.com/a.jpg', pats)
        assert not host_allowed('https://evil.com/a.jpg', pats)
        assert not host_allowed('https://notwoshipm.com/a.jpg', pats)
        assert host_allowed('https://anything.com/a.jpg', None)

    private = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 0))]
    with patch('core.image_extract.socket.getaddrinfo', return_value=public + private):
        assert not host_allowed('https://i2.hdslb.com/a.jpg', pats)


def test_host_allowed_blacklist_blocks_private():
    """黑名单模式（domains 为 None 或 []）：公网放行，内网一律拦住。

    这是 SSRF 防线的主用例——/proxy?src= 是公开端点，
    任何人能构造内网地址让服务端替他请求，必须挡住。
    """
    for pats in (None, []):
        assert host_allowed('https://8.8.8.8/a.jpg', pats)

        # 内网 IP 字面量
        assert not host_allowed('http://192.168.1.1/admin', pats)
        assert not host_allowed('http://10.0.0.5/x', pats)
        assert not host_allowed('http://172.16.3.9/x', pats)
        assert not host_allowed('http://127.0.0.1:8080/admin', pats)
        # 云元数据服务（169.254.0.0/16，拿云凭证的经典靶子）
        assert not host_allowed('http://169.254.169.254/latest/meta-data', pats)
        # IPv6 回环与私有
        assert not host_allowed('http://[::1]/x', pats)
        assert not host_allowed('http://[fd00::1]/x', pats)
        # 0.0.0.0
        assert not host_allowed('http://0.0.0.0/x', pats)


def test_host_allowed_blacklist_blocks_private_hostname():
    """内网主机名不查 DNS 就拒（.local/.internal/localhost），
    避免依赖 DNS 解析失败这种不稳定的兜底。"""
    for bad in ('http://localhost/x', 'http://foo.internal/x',
                'http://printer.local/x', 'http://my-nas.lan/x'):
        assert not host_allowed(bad, None), bad


def test_host_allowed_dns_failure_is_denied():
    """验证 DNS 查询失败时拒绝该域名。

    :return None: DNS 无结果时通过。
    """
    with patch('core.image_extract.socket.getaddrinfo', side_effect=socket.gaierror):
        assert not host_allowed('https://nonexistent-xyz-abc.invalid/a.jpg', None)


def test_ip_is_public_handles_ipv6_fake_ip():
    """IPv6 fake-ip（2001:2::/48）不应崩，且按 fake-ip 例外放行。

    回归：之前拿 IPv6 与 IPv4 的 198.18/15 做 <= 比较会抛 TypeError，
    DNS 同时返回 IPv4+IPv6 fake-ip 时 /proxy 返回 500。
    """
    import ipaddress

    from core.image_extract import _ip_is_public

    assert _ip_is_public(ipaddress.ip_address('198.18.0.106')) is True
    assert _ip_is_public(ipaddress.ip_address('2001:2::24')) is True
    # 真正的 IPv6 内网仍被拒
    assert _ip_is_public(ipaddress.ip_address('fd00::1')) is False
    assert _ip_is_public(ipaddress.ip_address('::1')) is False


# ---------------- 订阅源匹配（包含匹配） ----------------

# 真实数据（2026-12 实测）：RSSHub 场景下 feed_url 与 site_url 完全不同域。
RSSHUB_FEED = 'http://host.docker.internal:1200/woshipm/popular'
RSSHUB_SITE = 'https://www.woshipm.com'
BILI_FEED = 'http://host.docker.internal:1200/bilibili/user/video/258893457'
BILI_SITE = 'https://space.bilibili.com/258893457'


def test_match_any_substring():
    """核心诉求：只写订阅地址里的一小段就能命中。

    之所以不用 fnmatch：fnmatch 是 glob 全等，写 `woshipm` 完全不命中，
    用户会以为「配了但没生效」，是静默失败。
    """
    assert _match_any(RSSHUB_FEED, ['woshipm'])
    assert _match_any(RSSHUB_FEED, ['1200/woshipm'])
    assert _match_any(RSSHUB_FEED, ['host.docker.internal:1200'])
    assert not _match_any(RSSHUB_FEED, ['bilibili'])
    assert _match_any(RSSHUB_FEED, ['bilibili', 'woshipm'])   # 多选一
    assert not _match_any('', ['woshipm'])
    assert not _match_any(RSSHUB_FEED, [''])


def test_match_any_case_insensitive():
    """URL 大小写不敏感，`WoShipm` / `WOSHIPM` 都应该命中。"""
    assert _match_any(RSSHUB_FEED, ['WoShipm'])
    assert _match_any(RSSHUB_FEED, ['WOSHIPM'])


def test_match_any_keeps_glob_compat():
    """写了 glob 元字符就按 glob 走，不把 `*` 当普通字符做子串查。

    这样老的 `https://x.com/*` 写法不会因为改成包含匹配而失效。
    """
    assert _match_any('https://x.com/feed', ['https://x.com/*'])
    assert not _match_any('https://y.com/feed', ['https://x.com/*'])
    # 不带元字符时 `*` 不存在，走纯子串
    assert not _match_any('https://x.com/feed', ['y.com'])


def test_feed_allowed_uses_feed_url_not_site_url():
    """验证 RSSHub 订阅地址、站点地址及手工收集源的预热规则。

    :return None: 用户规则生效且仅系统生成源被内置排除时通过。
    """
    from core.image_prefetch import feed_allowed

    config = SimpleNamespace(image_prefetch_feeds_allow=['woshipm'], image_prefetch_feeds_deny=None)
    entry_rsshub = {'feed': {'feed_url': RSSHUB_FEED, 'site_url': RSSHUB_SITE}}
    entry_bili = {'feed': {'feed_url': BILI_FEED, 'site_url': BILI_SITE}}

    assert feed_allowed(config, entry_rsshub)
    assert not feed_allowed(config, entry_bili)
    config.image_prefetch_feeds_allow = ['https://www.woshipm.com']
    assert feed_allowed(config, entry_rsshub)

    config.image_prefetch_feeds_allow = None
    config.image_prefetch_feeds_deny = ['bilibili']
    assert feed_allowed(config, entry_rsshub)
    assert not feed_allowed(config, entry_bili)

    config.image_prefetch_feeds_deny = None
    collected = {'feed': {'feed_url': 'http://miniflux_ai/rss/collected', 'site_url': 'https://collected.miniflux'}}
    assert feed_allowed(config, collected)
    for feed_url, site_url in (
        ('http://miniflux_ai/rss/ai-news', 'https://ai-news.miniflux'),
        ('http://miniflux_ai/rss/feeds-status', 'https://feeds-status.miniflux'),
    ):
        assert not feed_allowed(config, {'feed': {'feed_url': feed_url, 'site_url': site_url}})


# ---------------- 提取 ----------------

def test_extract_multiple_attrs_all_collected():
    """src 和 data-src 都算命中（「两个都下，靠 hash 去重」的设计前提）。"""
    html = ('<img src="https://x.com/a.jpg" data-src="https://x.com/b.jpg" '
            'data-original="https://x.com/c.jpg">')
    urls, hits = extract_images(html, domains=None)
    assert urls == ['https://x.com/a.jpg', 'https://x.com/b.jpg', 'https://x.com/c.jpg']
    assert set(hits) == {'src', 'data-src', 'data-original'}


def test_extract_dedupes_same_url_in_two_attrs():
    """同一张图出现在 src 和 data-src 里只算一次 —— 这就是「跳过重复下载」。"""
    html = '<img src="https://x.com/same.jpg" data-src="https://x.com/same.jpg">'
    urls, _ = extract_images(html, domains=None)
    assert urls == ['https://x.com/same.jpg']


def test_extract_drops_data_uri_placeholder():
    html = '<img src="data:image/gif;base64,R0lGOD" data-src="https://x.com/real.jpg">'
    urls, _ = extract_images(html, domains=None)
    assert urls == ['https://x.com/real.jpg']


def test_extract_respects_domain_whitelist():
    html = '<img src="https://ok.com/a.jpg"><img src="https://evil.com/b.jpg">'
    public = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('8.8.8.8', 0))]
    with patch('core.image_extract.socket.getaddrinfo', return_value=public):
        urls, _ = extract_images(html, domains=['ok.com'])
    assert urls == ['https://ok.com/a.jpg']


# ---------------- 改写（坑 1 + 坑 2） ----------------

def test_rewrite_replaces_src():
    html = '<img src="https://ok.com/a.jpg">'
    out, n = rewrite_images(html, domains=None)
    assert n == 1
    assert '/proxy?src=' in out
    assert 'https://ok.com/a.jpg' not in out.split('<img')[1]


def test_rewrite_is_idempotent_no_nesting():
    """坑 2：重跑不得套娃成 /proxy?src=/proxy?src=..."""
    html = '<img src="https://ok.com/a.jpg">'
    o1, n1 = rewrite_images(html, domains=None)
    o2, n2 = rewrite_images(o1, domains=None)
    o3, n3 = rewrite_images(o2, domains=None)
    assert (n1, n2, n3) == (1, 0, 0)
    assert o1 == o2 == o3
    assert '/proxy?src=/proxy' not in o3


def test_rewrite_returns_original_when_nothing_changes():
    """没改动就返回原字符串，避免 bs4 无谓的属性重排（坑 1）。"""
    html = '<img src="data:image/gif;base64,AAA">'
    out, n = rewrite_images(html, domains=None)
    assert n == 0
    assert out == html


def test_rewrite_does_not_assert_byte_equality():
    """坑 1：改写后 attributes 可能被重排，只能断言语义，不能断言全文相等。"""
    html = '<img loading="lazy" src="https://ok.com/a.jpg" alt="x">'
    out, _ = rewrite_images(html, domains=None)
    # 地址被换掉了（语义正确）
    assert '/proxy?src=' in out
    # 但不要写 assert out == '<img loading="lazy" src="/proxy...">' 这种断言
    assert 'alt="x"' in out


def test_already_rewritten():
    assert already_rewritten('<img src="/proxy?src=abc">')
    assert not already_rewritten('<img src="https://ok.com/a.jpg">')
    assert not already_rewritten('')


# ---------------- 缓存 ----------------

def test_parse_size():
    assert _parse_size('2G') == 2 * 1024 ** 3
    assert _parse_size('20MB') == 20 * 1024 ** 2
    assert _parse_size('512K') == 512 * 1024
    assert _parse_size(1048576) == 1048576
    assert _parse_size(None, 99) == 99
    assert _parse_size('garbage', 77) == 77


def test_cache_put_get_and_dedupe():
    d = tempfile.mkdtemp()
    c = ImageCache(d)
    c.put('https://x.com/a.jpg', b'abc', 'image/jpeg')
    c.put('https://x.com/a.jpg', b'abc', 'image/jpeg')   # 同 URL 重复写
    assert c.stats()['files'] == 1
    assert c.has('https://x.com/a.jpg')
    path, ext = c.get('https://x.com/a.jpg')
    assert os.path.exists(path) and ext == '.jpg'


def test_cache_lru_eviction():
    c = ImageCache(tempfile.mkdtemp(), max_size=1000, max_age_days=0)
    for i in range(5):
        c.put(f'https://x.com/{i}.jpg', b'x' * 300)
        time.sleep(0.01)
    removed, freed = c.evict()
    assert removed == 2
    assert c.stats()['bytes'] <= 1000
    # 保留最新写入的
    assert c.has('https://x.com/4.jpg')


def test_cache_index_persists_across_instances():
    """索引必须落盘。曾经 put() 忘了存索引 → 图片在盘上、索引空，
    容器一重启全成孤儿（实测踩过）。"""
    d = tempfile.mkdtemp()
    c1 = ImageCache(d)
    c1.put('https://x.com/a.jpg', b'abc', 'image/jpeg')

    # 模拟进程重启：同一目录新建一个实例
    c2 = ImageCache(d)
    assert c2.has('https://x.com/a.jpg'), '重启后索引丢失'
    assert c2.stats()['files'] == 1


def test_cache_rebuilds_index_from_disk():
    """索引文件被删掉时，应该扫盘重建，而不是把已下载的图当垃圾。"""
    d = tempfile.mkdtemp()
    c1 = ImageCache(d)
    c1.put('https://x.com/a.jpg', b'abcdef', 'image/jpeg')
    c1.put('https://x.com/b.png', b'12345678', 'image/png')

    os.unlink(os.path.join(d, 'index.json'))

    c2 = ImageCache(d)
    assert c2.stats()['files'] == 2, '未从磁盘重建索引'
    assert c2.has('https://x.com/a.jpg')
    assert c2.has('https://x.com/b.png')


def test_cache_clear():
    c = ImageCache(tempfile.mkdtemp())
    c.put('https://x.com/a.jpg', b'abc')
    c.clear()
    assert c.stats()['files'] == 0


# ---------------- 简易 runner（不依赖 pytest） ----------------

if __name__ == '__main__':
    failed = []
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith('test_') and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f'  ok   {name}')
        except AssertionError as e:
            failed.append(name)
            print(f'  FAIL {name}: {e}')
        except Exception as e:
            failed.append(name)
            print(f'  ERR  {name}: {type(e).__name__}: {e}')
    print(f'\n{len(tests) - len(failed)}/{len(tests)} passed')
    sys.exit(1 if failed else 0)
