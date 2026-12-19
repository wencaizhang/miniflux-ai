"""管理台页面、会话和业务接口，统一校验管理员权限。"""

import hmac
import json
import os
import threading
import time
from datetime import timedelta
from functools import wraps

from flask import request, jsonify, Response, send_from_directory, session

from common.config import get_config, save_config_text, ConfigError, CONFIG_PATH
from common.logger import logger, apply_log_level
from myapp import app
from myapp.config_editor import apply_config_changes, config_snapshot
from core.feed_match import is_internal_feed
from core.jobs import trigger_job, jobs_snapshot, next_run_times

# ---------------- 鉴权 ----------------
# ADMIN_TOKEN 通过环境变量注入；不设置则只允许本机访问（容器内判断较粗，靠端口绑定兜底）
ADMIN_TOKEN = os.environ.get('ADMIN_TOKEN', '').strip()
# 设为 1/true/yes/on 可完全关闭登录校验（危险，公网暴露时不要开）。
ADMIN_AUTH_DISABLED = os.environ.get('ADMIN_AUTH_DISABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')

# 管理面板的人工登录走 Miniflux 用户名/密码，登录态用 Flask 签名 session cookie 保存。
# secret 优先用 ADMIN_SESSION_SECRET；没设就复用 ADMIN_TOKEN（令牌换了会话自然失效）。
app.secret_key = os.environ.get('ADMIN_SESSION_SECRET', '').strip() or ADMIN_TOKEN or os.urandom(32)
app.permanent_session_lifetime = timedelta(days=30)


def _client_tokens():
    """命令行/脚本用的机器令牌：只认 Header / Bearer，不再从 Cookie 认 token。"""
    tokens = []
    token = request.headers.get('X-Admin-Token', '').strip()
    if token:
        tokens.append(token)
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        bearer = auth[7:].strip()
        if bearer:
            tokens.append(bearer)
    return tokens


def _is_authenticated():
    if ADMIN_AUTH_DISABLED:
        return True
    if session.get('admin_uid'):
        return True
    if ADMIN_TOKEN:
        return any(hmac.compare_digest(t, ADMIN_TOKEN) for t in _client_tokens())
    return False


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _is_authenticated():
            return fn(*args, **kwargs)
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401

    return wrapper


@app.route('/admin/api/session', methods=['GET'])
def admin_session():
    if not _is_authenticated():
        return jsonify({'ok': False, 'authenticated': False}), 401
    return jsonify({
        'ok': True,
        'authenticated': True,
        'username': session.get('admin_user'),
    })


@app.route('/admin/api/login', methods=['POST'])
def admin_login():
    import miniflux as mf

    payload = request.get_json(silent=True) or {}
    username = payload.get('username')
    password = payload.get('password')
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
        return jsonify({'ok': False, 'error': '请输入用户名和密码'}), 400
    username = username.strip()

    config = get_config()
    try:
        client = mf.Client(config.miniflux_base_url, username=username, password=password)
        me = client.me()
    except Exception:
        logger.warning(f'管理面板登录失败：{username}')
        return jsonify({'ok': False, 'error': '用户名或密码错误'}), 401

    if not me.get('is_admin'):
        return jsonify({'ok': False, 'error': '需要 Miniflux 管理员账号'}), 403

    session.clear()
    session.permanent = True
    session['admin_uid'] = me.get('id')
    session['admin_user'] = me.get('username')
    logger.info(f'管理面板登录成功：{me.get("username")}')
    return jsonify({'ok': True, 'username': me.get('username'), 'is_admin': me.get('is_admin')})


@app.route('/admin/api/logout', methods=['POST'])
def admin_logout():
    session.clear()
    return jsonify({'ok': True})


# ---------------- 工具 ----------------

def _mask(value):
    if not value or not isinstance(value, str):
        return value
    if len(value) <= 8:
        return '*' * len(value)
    return value[:4] + '*' * 8 + value[-4:]


def _read_entries_meta():
    """entries.json 里积累的摘要条数与最后时间。"""
    path = 'data/entries.json'
    try:
        with open(path, 'r', encoding='utf8') as f:
            data = json.load(f)
        if not isinstance(data, list):
            return {'count': 0, 'latest': None, 'size': None}
        latest = None
        for item in data:
            if isinstance(item, dict) and item.get('datetime'):
                if latest is None or item['datetime'] > latest:
                    latest = item['datetime']
        return {
            'count': len(data),
            'latest': latest,
            'size': os.path.getsize(path),
        }
    except FileNotFoundError:
        return {'count': 0, 'latest': None, 'size': 0}
    except Exception as e:
        return {'count': 0, 'latest': None, 'error': str(e)}


def _read_ai_news_meta():
    try:
        with open('data/ai_news.json', 'r', encoding='utf8') as f:
            content = json.load(f)
        return {'pending': bool(content), 'length': len(content) if isinstance(content, str) else 0}
    except Exception:
        return {'pending': False, 'length': 0}


def _read_feeds_status_meta():
    try:
        from services.feeds_status_service import load_feeds_status_state
        state = load_feeds_status_state()
        snap = state.get('latest_snapshot') or {}
        return {
            'generated_at': snap.get('generated_at'),
            'failed_count': len(snap.get('failed_feeds') or []),
        }
    except Exception as e:
        return {'error': str(e)}


# ---------------- API ----------------


@app.route('/admin/api/status', methods=['GET'])
@require_auth
def admin_status():
    config = get_config()
    return jsonify({
        'ok': True,
        'llm': {
            'provider': config.llm_provider,
            'base_url': config.llm_base_url,
            'model': config.llm_model,
            'rpm': config.llm_RPM,
            'max_workers': config.llm_max_workers,
        },
        'miniflux': {
            'base_url': config.miniflux_base_url,
            'schedule_interval': config.miniflux_schedule_interval,
            'webhook_secret_set': bool(config.miniflux_webhook_secret),
        },
        'entries': _read_entries_meta(),
        'ai_news': _read_ai_news_meta(),
        'feeds_status': _read_feeds_status_meta(),
        'image_cache': _image_cache_meta(config),
        'image_prefetch_target': {
            'include_read': config.image_prefetch_include_read,
            'allow': config.image_prefetch_feeds_allow,
            'deny': config.image_prefetch_feeds_deny,
            'domains': config.image_prefetch_domains,
        },
        'jobs': jobs_snapshot(),
        'next_runs': next_run_times(),
        'agents': list((config.agents or {}).keys()),
        'enabled_agents': list(config.enabled_agents.keys()),
    })


def _image_cache_meta(config):
    """图片缓存现状：命中数、真实占用、各属性命中计数。"""
    try:
        from core.image_cache import get_cache
        from core.image_extract import attr_hit_stats
        cache = get_cache(config)
        st = cache.stats()
        return {
            'mode': getattr(config, 'image_prefetch_mode', 'off'),
            'files': st['files'],
            'mb': round(st['bytes'] / 1024 / 1024, 1),
            'max_mb': round(getattr(config, 'image_prefetch_max_size', 0) / 1024 / 1024, 1),
            'max_age_days': getattr(config, 'image_prefetch_max_age_days', 0),
            'read_cleanup': (cache.last_read_cleanup or '等待首次检查')
                            if getattr(config, 'image_prefetch_cleanup_read', False) else '已关闭',
            'attr_hits': attr_hit_stats(),
            'dir': getattr(config, 'image_prefetch_dir', None),
        }
    except Exception as e:
        return {'error': f'{type(e).__name__}: {e}'}


@app.route('/admin/api/image-cache/clear', methods=['POST'])
@require_auth
def admin_clear_image_cache():
    """清空图片缓存（只删文件，不改写已经写进正文的代理地址）。"""
    try:
        from core.image_cache import get_cache
        cache = get_cache(get_config())
        before = cache.stats()
        cache.clear()
        logger.info(
            f'管理面板清空图片缓存：{before["files"]} 个文件，'
            f'{before["bytes"] / 1024 / 1024:.1f} MB')
        return jsonify({'ok': True, 'removed_files': before['files'],
                        'freed_mb': round(before['bytes'] / 1024 / 1024, 1)})
    except Exception as e:
        return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500


_config_write_lock = threading.Lock()


def _read_config_text():
    """读取配置文件，首次配置尚未创建时返回空文本。

    :return str: 原始 YAML 内容。
    :raises OSError: 文件存在但无法读取。
    """
    try:
        with open(CONFIG_PATH, 'r', encoding='utf8') as f:
            return f.read()
    except FileNotFoundError:
        return ''


@app.route('/admin/api/config', methods=['GET'])
@require_auth
def admin_get_config():
    """读取编辑器所需的原始内容、修订号和环境变量引用预览。

    :return Response: 配置快照 JSON。
    """
    return jsonify(ok=True, path=CONFIG_PATH, **config_snapshot(_read_config_text()))


@app.route('/admin/api/config', methods=['POST'])
@require_auth
def admin_save_config():
    """校验并保存表单改动或 YAML 文本；保存成功后备份旧版本并热加载。

    :return Response: 保存结果、最新快照或具体错误。
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(ok=False, error='配置请求格式错误'), 400

    with _config_write_lock:
        previous = _read_config_text()
        revision = payload.get('revision')
        changes = payload.get('changes')

        # 比较载入时的修订号，避免两个管理页面先后提交时覆盖另一方的修改。
        if (revision is not None or changes is not None) and revision != config_snapshot(previous)['revision']:
            return jsonify(ok=False, error='配置已被其他操作修改，请重新载入后再保存'), 409

        try:
            text = apply_config_changes(previous, changes) if changes is not None else payload.get('text')
            if not isinstance(text, str) or not text.strip():
                return jsonify(ok=False, error='配置内容为空'), 400
            config = save_config_text(text)
        except ConfigError as error:
            return jsonify(ok=False, error=str(error)), 400

        # 从内存备份已替换的版本，避免校验失败时覆盖上一次有效备份。
        backup_path = None
        if previous:
            try:
                path = '/app/data/config-bak/config.yml.bak'
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'w', encoding='utf8') as f:
                    f.write(previous)
                backup_path = path
            except OSError as error:
                logger.warning(f'配置备份失败（配置已保存）: {error}')

        apply_log_level(config.log_level)
        logger.info('config.yml 已通过管理面板更新并热加载')

    return jsonify(
        ok=True,
        message='已保存并热加载',
        backup=backup_path,
        agents=list((config.agents or {}).keys()),
        llm_model=config.llm_model,
        **config_snapshot(text),
    )


@app.route('/admin/api/test/llm', methods=['POST'])
@require_auth
def admin_test_llm():
    from core.get_ai_result import get_ai_result
    start = time.time()
    try:
        result = get_ai_result('你是一个测试助手，请只回答两个字：正常', '测试连通的极短请求')
        return jsonify({
            'ok': True,
            'elapsed_ms': int((time.time() - start) * 1000),
            'reply': (result or '')[:200],
        })
    except Exception as e:
        return jsonify({
            'ok': False,
            'error': f'{type(e).__name__}: {e}',
            'elapsed_ms': int((time.time() - start) * 1000),
        }), 500


@app.route('/admin/api/test/miniflux', methods=['POST'])
@require_auth
def admin_test_miniflux():
    import miniflux as mf
    config = get_config()
    start = time.time()
    try:
        client = mf.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)
        me = client.me()
        return jsonify({
            'ok': True,
            'elapsed_ms': int((time.time() - start) * 1000),
            'user': me.get('username'),
            'is_admin': me.get('is_admin'),
        })
    except Exception as e:
        return jsonify({
            'ok': False,
            'error': f'{type(e).__name__}: {e}',
            'elapsed_ms': int((time.time() - start) * 1000),
        }), 500


def _miniflux_client():
    import miniflux as mf
    config = get_config()
    return mf.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)


@app.route('/admin/api/config/feeds', methods=['GET'])
@require_auth
def admin_config_feeds():
    """异步界面按需调用，从当前 Miniflux 实例读取可配置的订阅源。

    查询参数 scope=image_prefetch 时，按预热任务使用的规则返回目标源。

    :return Response: 用于规则选择的标题和订阅地址，连接失败时返回 502。
    """
    try:
        feeds = _miniflux_client().get_feeds()
    except Exception as error:
        logger.warning('读取配置编辑器的订阅源失败：%s', type(error).__name__)
        return jsonify(ok=False, error='无法读取 Miniflux 订阅源，请检查连接后重试'), 502

    if request.args.get('scope') == 'image_prefetch':
        from core.image_prefetch import feed_allowed

        config = get_config()
        # 与扫描文章时采用同一套匹配规则，包含内置订阅源的排除逻辑。
        feeds = [feed for feed in feeds if feed_allowed(config, {'feed': feed})]
    else:
        feeds = [feed for feed in feeds if not is_internal_feed(feed)]

    return jsonify(ok=True, feeds=[
        {'title': feed.get('title') or feed['feed_url'], 'url': feed['feed_url']}
        for feed in feeds if feed.get('feed_url')
    ])


@app.route('/admin/api/user', methods=['GET'])
@require_auth
def admin_get_user():
    try:
        me = _miniflux_client().me()
        return jsonify({
            'ok': True,
            'id': me.get('id'),
            'username': me.get('username'),
            'is_admin': me.get('is_admin'),
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500


@app.route('/admin/api/user/username', methods=['POST'])
@require_auth
def admin_update_username():
    payload = request.get_json(silent=True) or {}
    username = payload.get('username')
    if not isinstance(username, str) or not username.strip():
        return jsonify({'ok': False, 'error': '用户名不能为空'}), 400
    username = username.strip()
    try:
        client = _miniflux_client()
        me = client.me()
        old = me.get('username')
        user = client.update_user(me['id'], username=username)
        if session.get('admin_uid') == me['id']:
            session['admin_user'] = username
        logger.info(f'管理面板修改 Miniflux 用户名：{old} → {username}')
        return jsonify({
            'ok': True,
            'username': user.get('username', username),
            'message': f'用户名已修改：{old} → {username}',
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/admin/api/user/password', methods=['POST'])
@require_auth
def admin_update_password():
    payload = request.get_json(silent=True) or {}
    password = payload.get('password')
    if not isinstance(password, str) or not password:
        return jsonify({'ok': False, 'error': '密码不能为空'}), 400
    try:
        client = _miniflux_client()
        me = client.me()
        client.update_user(me['id'], password=password)
        logger.info('管理面板修改了 Miniflux 登录密码')
        return jsonify({'ok': True, 'message': '密码已修改'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/admin/api/trigger/<name>', methods=['POST'])
@require_auth
def admin_trigger(name):
    import miniflux as mf
    from core import fetch_unread_entries, generate_daily_news
    from services.feeds_status_service import generate_feeds_status, resolve_feeds_status_url

    config = get_config()
    client = mf.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)

    if name == 'summary':
        ok, msg = trigger_job('summary', fetch_unread_entries, config, client)
    elif name == 'daily_news':
        # 手动触发保留 entries.json，不把累积的历史摘要清掉
        ok, msg = trigger_job('daily_news', generate_daily_news, client, clear_entries=False)
    elif name == 'feeds_status':
        ok, msg = trigger_job(
            'feeds_status', generate_feeds_status, client, config.feeds_status_url
        )
    elif name == 'image_prefetch':
        from core.image_prefetch import prefetch_images
        ok, msg = trigger_job('image_prefetch', prefetch_images, config, client)
    else:
        return jsonify({'ok': False, 'error': f'未知任务: {name}'}), 404

    body = {'ok': ok, 'message': msg}
    if not ok:
        job = jobs_snapshot().get(name) or {}
        if job.get('progress'):
            body['progress'] = job['progress']
    return jsonify(body), (200 if ok else 409)


@app.route('/admin/api/diagnose', methods=['GET'])
@require_auth
def admin_diagnose():
    """诊断：列出当前所有未读，以及它们为什么会被/不会被处理。"""
    import miniflux as mf
    from core.entry_filter import filter_entry
    from core.feed_match import is_internal_feed

    config = get_config()
    try:
        client = mf.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)
        data = client.get_entries(status=['unread'], limit=1000)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'读取 Miniflux 失败: {e}'}), 500

    entries = data['entries']
    # 诊断只统计启用中的任务，关闭的任务不应显示为「会处理」。
    # 诊断只统计启用中的任务；已有摘要仍按所有任务标题识别，关闭的任务不会误计为「会处理」。
    agents = list(config.enabled_agents.items())
    agent_titles = [a[1]['title'] for a in config.agents.items()]

    by_site = {}
    to_process = 0
    details = []

    for entry in entries:
        feed = entry['feed']
        site = feed['site_url']
        # 用 feed_url 做键：RSSHub 场景下同一 site_url 可能对应多个不同订阅，
        # 而且用户心里的「这个源」就是 feeds.txt 里填的地址。
        key = f"{feed.get('feed_url') or site}"
        bucket = by_site.setdefault(key, {
            'feed_url': key, 'site': site,
            'unread': 0, 'will_process': 0, 'has_summary': 0, 'builtin_deny': 0,
        })
        bucket['unread'] += 1

        has_summary = entry['content'].startswith(tuple(agent_titles))
        is_builtin = is_internal_feed(feed)
        will = any(filter_entry(config, a, entry) for a in agents)

        if has_summary:
            bucket['has_summary'] += 1
        if is_builtin:
            bucket['builtin_deny'] += 1
        if will:
            bucket['will_process'] += 1
            to_process += 1

        if len(details) < 50:
            reason = (
                '已有摘要' if has_summary else
                ('内部 feed（自动生成，不处理）' if is_builtin else
                 ('命中 deny_list' if not will else '将处理'))
            )
            details.append({
                'id': entry['id'],
                'title': entry['title'][:60],
                'site': site,
                'feed_url': feed.get('feed_url'),
                'will_process': will,
                'reason': reason,
            })

    return jsonify({
        'ok': True,
        'unread_total': len(entries),
        'will_process': to_process,
        'agents': list((config.agents or {}).keys()),
        'enabled_agents': list(config.enabled_agents.keys()),
        'by_site': list(sorted(
            by_site.values(), key=lambda x: -x['unread'])),
        'sample': details,
    })


@app.route('/admin/api/logs', methods=['GET'])
@require_auth
def admin_logs():
    """返回最近日志。容器里日志走 stdout，这里给一个内存 ring buffer 更直观。"""
    from myapp.logbuffer import snapshot
    return jsonify({'ok': True, 'lines': snapshot()})


# ---------------- 页面 ----------------

@app.route('/admin', methods=['GET'])
@app.route('/', methods=['GET'])
def admin_page():
    with open(os.path.join(os.path.dirname(__file__), 'admin.html'), 'r', encoding='utf8') as f:
        html = f.read()
    return Response(html, mimetype='text/html')


@app.route('/admin/assets/config-editor.js', methods=['GET'])
def admin_config_editor_asset():
    """提供配置表单脚本，脚本本身不包含任何配置数据。

    :return Response: JavaScript 文件响应。
    """
    return send_from_directory(os.path.dirname(__file__), 'admin_config.js', mimetype='text/javascript')
