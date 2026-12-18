"""接收经过签名验证的 Miniflux Webhook 并派发条目处理。"""

import concurrent.futures
import hashlib
import hmac

import miniflux
from flask import abort, jsonify, request

from common.config import get_config
from common.logger import logger
from core import process_entry
from myapp import app


@app.route('/api/miniflux-ai', methods=['POST'])
def miniflux_ai():
    """校验 Webhook 签名，并处理事件中的条目。

    :return Response: 处理结果；Webhook 未启用时返回 404，签名无效时返回 403。
    :side effect: 使用服务端凭据向 Miniflux 写入摘要或翻译结果。
    """
    config = get_config()
    webhook_secret = config.miniflux_webhook_secret
    if not webhook_secret:
        abort(404)

    payload = request.get_data()
    signature = request.headers.get('X-Miniflux-Signature', '')
    expected = hmac.new(webhook_secret.encode(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode('ascii'), signature.encode('utf8')):
        abort(403)

    event = request.get_json()
    if not isinstance(event, dict) or not isinstance(event.get('feed'), dict):
        abort(400)
    entries = event.get('entries')
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        abort(400)

    client = miniflux.Client(config.miniflux_base_url, api_key=config.miniflux_api_key)
    logger.info('收到 Miniflux Webhook：%s 条条目', len(entries))

    with concurrent.futures.ThreadPoolExecutor(max_workers=config.llm_max_workers) as executor:
        futures = [
            executor.submit(process_entry, client, {**entry, 'feed': event['feed']})
            for entry in entries
        ]
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except Exception:
                logger.exception('处理 Webhook 条目失败')

    return jsonify({'status': 'ok'})
