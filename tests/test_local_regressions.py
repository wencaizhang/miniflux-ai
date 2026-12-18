"""验证代理、Webhook、配置热加载和正文更新的回归场景。"""

import hashlib
import hmac
import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest

from common import config as config_module
from core import image_extract, proxy_base
from core.image_download import fetch_image
from core.image_extract import encode_src, proxy_url
from core.image_prefetch import _migrate_old_proxy_urls, _rewrite_entry_images
from myapp import app

_PNG = b'\x89PNG\r\n\x1a\nmock-image'
_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
_PUBLIC_URL = 'https://images.example/photo.png'


def test_download_checks_each_redirect_and_uses_validated_address(monkeypatch):
    """验证重定向经过独立校验，连接地址与 HTTP、TLS 主机名各自正确。

    :param pytest.MonkeyPatch monkeypatch: 记录目标校验并提供固定 IP。
    :return None: 所有连接使用已校验地址、被拒目标无网络请求时通过。
    """
    checked = []
    sent = []

    def resolve(url, domains):
        """记录当前跳转目标并模拟允许与拒绝。

        :param str url: 待检查的当前目标。
        :param list[str] domains: 本次请求的白名单。
        :return tuple[str, ...]: 固定的测试地址或空结果。
        """
        checked.append((url, domains))
        return () if 'blocked.example' in url else ('8.8.8.8',)

    def respond(request):
        """模拟同一图床的正常跳转及后续拒绝的目标。

        :param httpx2.Request request: 客户端生成的请求。
        :return httpx2.Response: 模拟的远端重定向。
        """
        sent.append(request)
        target = '/next.png' if len(sent) == 1 else 'https://blocked.example/image.png'
        return httpx2.Response(302, headers={'location': target})

    monkeypatch.setattr('core.image_download.resolve_image_addresses', resolve)
    with httpx2.Client(transport=httpx2.MockTransport(respond)) as client:
        assert fetch_image(client, _PUBLIC_URL, ['images.example'], 1024) is None

    assert checked == [
        (_PUBLIC_URL, ['images.example']),
        ('https://images.example/next.png', ['images.example']),
        ('https://blocked.example/image.png', ['images.example']),
    ]
    assert [str(request.url) for request in sent] == [
        'https://8.8.8.8/photo.png', 'https://8.8.8.8/next.png',
    ]
    assert all(request.headers['host'] == 'images.example' for request in sent)
    assert all(request.extensions['sni_hostname'] == 'images.example' for request in sent)


@pytest.mark.parametrize(('content_type', 'data', 'expected'), [
    ('image/svg+xml', _SVG, None),
    ('image/png', _SVG, None),
    ('application/octet-stream', _PNG, (_PNG, 'image/png')),
])
def test_download_uses_raster_signature(monkeypatch, content_type, data, expected):
    """验证下载不会按上游声明把 SVG 当作可同源返回的图片。

    :param pytest.MonkeyPatch monkeypatch: 固定图片下载目标的 IP。
    :param str content_type: 图床声明的响应类型。
    :param bytes data: 图床返回的内容。
    :param tuple | None expected: 允许返回的栅格内容，或拒绝后的空结果。
    :return None: 识别结果符合预期时通过。
    """
    monkeypatch.setattr('core.image_download.resolve_image_addresses', lambda *_: ('8.8.8.8',))
    response = httpx2.Response(200, headers={'content-type': content_type}, content=data)
    with httpx2.Client(transport=httpx2.MockTransport(Mock(return_value=response))) as client:
        assert fetch_image(client, _PUBLIC_URL, None, 1024) == expected


@pytest.mark.parametrize(('filename', 'data', 'status', 'mime'), [
    ('photo.svg', _SVG, 'placeholder', 'image/gif'),
    ('photo.png', _SVG, 'placeholder', 'image/gif'),
    ('photo.png', _PNG, 'hit', 'image/png'),
])
def test_proxy_rechecks_existing_cache(monkeypatch, tmp_path, filename, data, status, mime):
    """验证旧缓存也经过内容识别，返回的图片附有浏览器安全响应头。

    :param pytest.MonkeyPatch monkeypatch: 隔离配置、缓存和图片网络请求。
    :param Path tmp_path: 本次测试的缓存目录。
    :param str filename: 已有缓存文件的文件名。
    :param bytes data: 已有缓存内容。
    :param str status: 期望的代理结果。
    :param str mime: 期望的响应媒体类型。
    :return None: 代理只从缓存返回合法栅格内容时通过。
    """
    path = tmp_path / filename
    path.write_bytes(data)
    cache = Mock()
    cache.get.return_value = (str(path), path.suffix)
    monkeypatch.setattr('myapp.images.get_config', lambda: SimpleNamespace(image_prefetch_mode='on'))
    monkeypatch.setattr('myapp.images.host_allowed', lambda *_: True)
    monkeypatch.setattr('myapp.images.get_cache', lambda _: cache)
    downloader = Mock(return_value=None)
    monkeypatch.setattr('myapp.images.fetch_image', downloader)

    response = app.test_client().get('/proxy', query_string={'src': encode_src(_PUBLIC_URL)})

    assert response.headers['X-Proxy-Status'] == status
    assert response.mimetype == mime
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert 'sandbox' in response.headers['Content-Security-Policy']
    cache.put.assert_not_called()
    assert downloader.call_count == (1 if status == 'placeholder' else 0)


def test_webhook_requires_configured_secret_and_valid_signature(monkeypatch):
    """验证关闭和拒绝路径不构造 Miniflux 客户端，合法签名可派发任务。

    :param pytest.MonkeyPatch monkeypatch: 提供测试密钥并替换外部客户端。
    :return None: 禁用、无签名和有效签名分支均符合预期时通过。
    """
    settings = SimpleNamespace(
        miniflux_webhook_secret='',
        miniflux_base_url='https://miniflux.example',
        miniflux_api_key='test-key',
        llm_max_workers=1,
    )
    monkeypatch.setattr('myapp.ai_summary.get_config', lambda: settings)
    miniflux_client = Mock()
    processor = Mock()
    monkeypatch.setattr('myapp.ai_summary.miniflux.Client', miniflux_client)
    monkeypatch.setattr('myapp.ai_summary.process_entry', processor)
    endpoint = '/api/miniflux-ai'
    client = app.test_client()
    payload = json.dumps({'feed': {'id': 1}, 'entries': [{'id': 2}]}).encode()

    assert client.post(endpoint, data=payload, content_type='application/json').status_code == 404
    settings.miniflux_webhook_secret = 'test-secret'
    assert client.post(endpoint, data=payload, content_type='application/json').status_code == 403
    miniflux_client.assert_not_called()

    signature = hmac.new(b'test-secret', payload, hashlib.sha256).hexdigest()
    response = client.post(
        endpoint, data=payload, content_type='application/json',
        headers={'X-Miniflux-Signature': signature},
    )
    assert response.status_code == 200
    processor.assert_called_once_with(miniflux_client.return_value, {'id': 2, 'feed': {'id': 1}})


def test_config_keeps_valid_snapshot_until_new_version_passes(monkeypatch, tmp_path):
    """验证无效配置不会污染已发布的快照，有效更新可以继续加载。

    :param pytest.MonkeyPatch monkeypatch: 隔离全局配置状态。
    :param Path tmp_path: 保存多版本配置的临时目录。
    :return None: 自动和显式重载都保留有效快照时通过。
    """
    path = tmp_path / 'config.yml'
    path.write_text('llm: {model: old}\n')
    monkeypatch.setattr(config_module, 'CONFIG_PATH', str(path))
    monkeypatch.setattr(config_module, '_instance', None)
    monkeypatch.setattr(config_module, '_failed_version', config_module._UNSET_VERSION)

    previous = config_module.get_config()
    path.write_text('llm: {model: invalid, extra_params: text}\n')
    with pytest.raises(config_module.ConfigError):
        previous.ensure_fresh()
    assert previous.llm_model == 'old'
    assert previous.llm_extra_params == {}
    assert config_module.get_config() is previous
    with pytest.raises(config_module.ConfigError):
        config_module.get_config(reload=True)
    assert config_module.get_config() is previous

    path.write_text('llm: {model: valid, extra_params: {temperature: 0}}\n')
    current = config_module.get_config()
    assert current.llm_model == 'valid'
    assert current.llm_extra_params == {'temperature': 0}
    assert previous.llm_model == 'old'


class _MemoryMiniflux:
    """用独立快照模拟 Miniflux 的条目读取、分页和整体正文替换。"""

    def __init__(self, entries):
        """初始化条目数据和一次性写入失败标记。

        :param dict[int, dict] entries: 按 ID 存储的模拟条目。
        :return None: 初始化测试客户端。
        """
        self.entries = entries
        self.fail_once = None
        self.pages = []

    def get_entry(self, entry_id):
        """读取一条独立快照。

        :param int entry_id: 条目 ID。
        :return dict: 条目副本。
        """
        return self.entries[entry_id].copy()

    def update_entry(self, entry_id, *, content):
        """模拟 Miniflux 对正文的整体替换。

        :param int entry_id: 条目 ID。
        :param str content: 需要保存的完整正文。
        :return None: 写入成功。
        :raises OSError: 模拟一次短暂的写入失败。
        """
        if self.fail_once == entry_id:
            self.fail_once = None
            raise OSError('模拟写入异常')
        self.entries[entry_id]['content'] = content

    def get_entries(self, *, order, direction, limit, before_entry_id=None):
        """返回一页 ID 降序的条目快照。

        :param str order: 排序字段。
        :param str direction: 排序方向。
        :param int limit: 最大条目数。
        :param int | None before_entry_id: 排他式分页游标。
        :return dict: 包含当前页的模拟响应。
        """
        assert (order, direction) == ('id', 'desc')
        self.pages.append(before_entry_id)
        ids = [key for key in sorted(self.entries, reverse=True) if before_entry_id is None or key < before_entry_id]
        return {'entries': [self.get_entry(key) for key in ids[:limit]]}


def test_summary_and_prefetch_keep_each_others_changes(monkeypatch, tmp_path):
    """模拟等待 LLM 时预热先写入，以及摘要完成后再次预热。

    :param pytest.MonkeyPatch monkeypatch: 替换 LLM 及代理前缀。
    :param Path tmp_path: 日报摘要写入目录。
    :return None: 代理地址、AI 摘要和日报缓存均被保留时通过。
    """
    processor = import_module('core.process_entries')
    agent = {'title': 'AI 摘要', 'prompt': '总结', 'style_block': False}
    config = SimpleNamespace(agents={'summary': agent}, enabled_agents={'summary': agent})
    entry = {
        'id': 1, 'title': '文章', 'url': 'https://site.example', 'created_at': '2026-12-18',
        'content': f'<img src="{_PUBLIC_URL}">', 'feed': {'category': {'title': '订阅源'}},
    }
    client = _MemoryMiniflux({1: entry.copy()})
    settings = {'attrs': ['src'], 'domains': None}
    monkeypatch.setattr(image_extract, '_PROXY_BASE', 'https://proxy.example')
    monkeypatch.setattr(processor, 'ENTRIES_FILE', str(tmp_path / 'entries.json'))
    monkeypatch.setattr(processor, 'get_config', lambda: config)

    def generate(prompt, content):
        """模拟 LLM 推理期间，另一项任务已更新原正文的图片。

        :param str prompt: AI 任务提示词。
        :param str content: 开始推理时的正文快照。
        :return str: 模拟生成的摘要。
        """
        assert content == entry['content']
        assert _rewrite_entry_images(client, 1, settings)
        return '模拟结果'

    monkeypatch.setattr(processor, 'get_ai_result', generate)
    assert processor.process_entry(client, entry)
    assert client.entries[1]['content'].startswith('AI 摘要')
    assert proxy_url(_PUBLIC_URL) in client.entries[1]['content']
    assert json.loads((tmp_path / 'entries.json').read_text())[0]['content'] == '模拟结果'

    monkeypatch.setattr(image_extract, '_PROXY_BASE', 'https://new-proxy.example')
    assert _rewrite_entry_images(client, 1, settings, proxy_only=True)
    assert client.entries[1]['content'].startswith('AI 摘要')
    assert proxy_url(_PUBLIC_URL) in client.entries[1]['content']


def test_migration_paginates_and_retries_partial_failure(monkeypatch, tmp_path):
    """验证跨页迁移、混合前缀以及更新失败后的再次执行。

    :param pytest.MonkeyPatch monkeypatch: 隔离分页大小、代理前缀和完成标记。
    :param Path tmp_path: 存放迁移标记的目录。
    :return None: 全部页成功后才记录迁移完成时通过。
    """
    base = 'https://new-proxy.example'
    monkeypatch.setattr(image_extract, '_PROXY_BASE', base)
    monkeypatch.setattr(proxy_base, 'LAST_FILE', str(tmp_path / 'migration.txt'))
    monkeypatch.setattr('core.image_prefetch._MIGRATION_PAGE_SIZE', 2)
    current_src = proxy_url('https://images.example/current.png')
    legacy_src = 'https://old-proxy.example/proxy?src=' + encode_src(_PUBLIC_URL)
    html = f'<img src="{current_src}"><img src="{legacy_src}"><img src="{_PUBLIC_URL}">'
    client = _MemoryMiniflux({key: {'id': key, 'content': html} for key in (1, 2, 3)})
    client.fail_once = 2
    settings = {'attrs': ['src'], 'domains': None}

    assert _migrate_old_proxy_urls(client, settings, base) == 2
    assert client.pages == [None, 2, 1]
    assert proxy_base.get_last() == ''
    assert legacy_src in client.entries[2]['content']
    assert legacy_src not in client.entries[1]['content']

    assert _migrate_old_proxy_urls(client, settings, base) == 1
    assert proxy_base.get_last() == base
    for entry in client.entries.values():
        assert legacy_src not in entry['content']
        assert proxy_url(_PUBLIC_URL) in entry['content']
        assert f'src="{_PUBLIC_URL}"' in entry['content']
    assert _migrate_old_proxy_urls(client, settings, base) is None
