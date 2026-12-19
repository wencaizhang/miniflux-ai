"""验证已读清理的时间边界、跨页共享保护和磁盘索引一致性。"""

from unittest.mock import Mock

import pytest

from core.image_cache import ImageCache, url_hash
from core.image_extract import proxy_url
from core.read_cleanup import expired_image_hashes


def article(number, status, *urls):
    """构造恰好位于清理时间边界的文章。

    :param int number: 文章编号。
    :param str status: 阅读状态。
    :param str urls: 文章内的图片地址，可传多个。
    :return dict: 模拟的接口条目。
    """
    return dict(id=number, status=status, url='https://example.org/',
                changed_at='2026-01-01T00:00:00Z',
                content=''.join(f'<img src="{url}">' for url in urls))


def test_shared_across_pages(tmp_path):
    """验证未读、刚读及时间未知的文章可保护共享图片。

    :param pathlib.Path tmp_path: 临时缓存目录。
    :return None: 断言实际删除数量及重载后的缓存状态。
    :side effect: 在临时目录写入并删除测试图片。
    """
    old, shared, recent, unknown = urls = [f'https://example.org/{n}.jpg' for n in range(4)]
    client = Mock()
    client.get_entries.side_effect = [
        dict(total=4, entries=[article(1, 'read', *urls)]),
        dict(total=4, entries=[
            article(2, 'unread', proxy_url(shared)),
            dict(article(3, 'read', recent), changed_at='2026-01-01T00:00:01Z'),
            dict(article(4, 'read', unknown), changed_at=None),
        ]),
    ]
    keys = expired_image_hashes(client, [], 1767225600)
    assert keys == {url_hash(old)}
    assert client.get_entries.call_args.kwargs['offset'] == 1

    cache = ImageCache(tmp_path)
    for url in urls:
        cache.put(url, b'jpg')
    assert cache.evict_read(keys) == (1, 3)
    assert cache.evict_read(keys) == (0, 0)

    restored = ImageCache(tmp_path)
    assert not restored.has(old)
    assert all(restored.has(url) for url in urls[1:])


def test_invalid_changed_at_protects(tmp_path):
    """验证畸形 changed_at 不会报错，而是保护该文章的所有引用。

    :param pathlib.Path tmp_path: 临时缓存目录。
    :return None: 断言不抛异常且只清理时间可信的旧已读图片。
    """
    old, malformed, naive = [f'https://example.org/{n}.jpg' for n in range(3)]
    client = Mock()
    client.get_entries.return_value = dict(total=3, entries=[
        article(1, 'read', old),
        dict(article(2, 'read', malformed), changed_at='not-a-date'),
        dict(article(3, 'read', naive), changed_at='2026-01-01T00:00:00'),
    ])
    assert expired_image_hashes(client, [], 1767225600) == {url_hash(old)}


def test_evict_read_missing_file(tmp_path):
    """验证磁盘文件已不存在时仍清掉索引残留，且重复调用无副作用。

    :param pathlib.Path tmp_path: 临时缓存目录。
    :return None: 断言索引被删除、重载后状态一致。
    """
    url = 'https://example.org/gone.jpg'
    cache = ImageCache(tmp_path)
    cache.put(url, b'jpg')
    key = url_hash(url)
    (tmp_path / key[:2] / (key + '.jpg')).unlink()

    assert cache.evict_read({key}) == (1, 3)
    assert cache.evict_read({key}) == (0, 0)
    assert not ImageCache(tmp_path).has(url)


@pytest.mark.parametrize('page', [
    dict(total=2, entries=[]),
    dict(total=3, entries=[article(2, 'unread')]),
    dict(total=2, entries=[article(1, 'read')]),
    TimeoutError(),
])
def test_incomplete_scan(page):
    """验证分页异常时不会返回部分删除名单。

    :param dict | Exception page: 错误的下一页或请求异常。
    :return None: 断言整轮筛选中止。
    """
    client = Mock()
    client.get_entries.side_effect = [
        dict(total=2, entries=[article(1, 'read', '/a.jpg')]), page,
    ]
    with pytest.raises((ValueError, TimeoutError)):
        expired_image_hashes(client, [], 1767225600)


@pytest.mark.parametrize('enabled, failure', [(False, False), (True, False), (True, True)])
def test_cleanup_in_prefetch(tmp_path, monkeypatch, enabled, failure):
    """验证预热开关、即时清理及请求失败时的独立容量淘汰。

    :param pathlib.Path tmp_path: 隔离的缓存目录。
    :param pytest.MonkeyPatch monkeypatch: 隔离代理配置和缓存实例。
    :param bool enabled: 是否开启已读清理。
    :param bool failure: 是否模拟清理扫描失败。
    :return None: 检查预热统计与实际缓存文件。
    :side effect: 在临时目录读写图片缓存。
    """
    from types import SimpleNamespace
    from core import image_prefetch

    config = SimpleNamespace(image_prefetch_mode='on', image_prefetch_cleanup_read=enabled,
                             image_prefetch_read_retention_days=0)
    cache = ImageCache(tmp_path, max_size=1 if failure else 100)
    url = 'https://example.org/test.jpg'
    cache.put(url, b'jpg')
    monkeypatch.setattr(image_prefetch, 'get_cache', Mock(return_value=cache))
    monkeypatch.setattr(image_prefetch, 'resolve_proxy_base', Mock(return_value=''))
    monkeypatch.setattr(image_prefetch, 'set_proxy_base', Mock())
    monkeypatch.setattr(image_prefetch, '_migrate_old_proxy_urls', Mock(return_value=None))
    client = Mock()
    client.get_entries.side_effect = [
        dict(entries=[]),
        TimeoutError() if failure else dict(entries=[article(1, 'read', url)], total=1),
    ]

    result = image_prefetch.prefetch_images(config, client)
    assert result['ok']
    assert client.get_entries.call_count == 1 + int(enabled)
    assert result.get('read_evicted', 0) == int(enabled and not failure)
    assert result['evicted'] == int(failure)
    assert cache.has(url) == (not enabled)


def test_editor_retention(tmp_path):
    """确认后台保存零天不回退到默认一天，且拒绝负值。

    :param pathlib.Path tmp_path: 临时配置目录。
    :return None: 校验编辑器输出及运行时解析结果。
    :side effect: 写入隔离的 YAML 文件。
    """
    from common.config import Config, ConfigError
    from myapp.config_editor import apply_config_changes

    path = tmp_path / 'config.yml'
    path.write_text('image_prefetch: {}\n')
    assert not Config(path).image_prefetch_cleanup_read
    assert Config(path).image_prefetch_read_retention_days == 1

    path.write_text(apply_config_changes(path.read_text(), [
        dict(path=['image_prefetch', 'storage', 'cleanup_read'], value=True),
        dict(path=['image_prefetch', 'storage', 'read_retention_days'], value=0),
    ]))
    assert Config(path).image_prefetch_cleanup_read
    assert Config(path).image_prefetch_read_retention_days == 0

    path.write_text('image_prefetch: {storage: {read_retention_days: -1}}')
    with pytest.raises(ConfigError):
        Config(path)
