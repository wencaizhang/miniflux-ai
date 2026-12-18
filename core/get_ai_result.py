import threading
import time

from markdownify import markdownify as md

from common.config import get_config
from common.logger import logger

# ---------------- LLM 客户端缓存（懒加载） ----------------
# openai SDK 加载 +48MB / 891 模块，google-genai 加载 +47MB / 372 模块。
# 两个都顶层 import 会白占近 100MB 常驻内存，而实际配置里只会用其中一个。
# 所以这里改成：只有真正调用对应 provider 时才 import 并创建 client。
#
# 实测（python:3.14-alpine）：
#   from google import genai       → +372 modules, +47 MB
#   from openai import OpenAI      → +891 modules, +48 MB
#
# 注意：openai provider 现在不再依赖 openai SDK，而是直接用 httpx2 调 /chat/completions。
# 我们只用到 client.chat.completions.create 这一个 API，却要背 31MB 的 SDK
# （其中 types/ 19MB + resources/ 8.7MB，全是 pydantic 响应模型）。
# 代价：失去 SDK 的自动重试/streaming/错误分类，但本文件从未使用这些能力。

_client_lock = threading.Lock()
_client_cache = {'key': None, 'client': None}


def _client_signature(config):
    return (config.llm_provider or 'openai', config.llm_base_url, config.llm_api_key)


def _normalize_base_url(base_url):
    """config 里的 base_url 约定带 /v1，这里只负责去掉多余斜杠。"""
    return (base_url or '').rstrip('/')


def get_llm_client(config=None):
    """按需创建 LLM client。只有用到哪个 provider 才 import 哪个 SDK。"""
    config = config or get_config()
    sig = _client_signature(config)
    with _client_lock:
        if _client_cache['key'] != sig:
            provider = config.llm_provider or 'openai'

            if provider == 'openai':
                # 不再用 openai SDK：只存配置，请求在 _openai_chat 里用 httpx2 发。
                client = {
                    'base_url': _normalize_base_url(config.llm_base_url),
                    'api_key': config.llm_api_key,
                }
            elif provider == 'gemini':
                try:
                    from google import genai
                    from google.genai import types
                except ImportError as e:
                    raise ImportError(
                        '当前镜像未安装 google-genai 依赖。若确实要用 gemini，'
                        '请用 INSTALL_GEMINI=1 重建镜像：\n'
                        '  docker compose build --build-arg INSTALL_GEMINI=1 miniflux_ai'\
                        '\n  docker compose up -d miniflux_ai\n'
                        f'原始错误: {e}'
                    ) from e
                client = genai.Client(
                    http_options=types.HttpOptions(base_url=config.llm_base_url),
                    api_key=config.llm_api_key,
                )
            else:
                raise ValueError(f'不支持的 llm.provider: {config.llm_provider}')

            _client_cache['key'] = sig
            _client_cache['client'] = client
            logger.info(f'LLM client (re)created: provider={provider} base_url={config.llm_base_url}')
        return _client_cache['client']


# ---------------- 运行时 RPM 限流 ----------------
# 原实现用 ratelimit 库的 @limits 装饰器，把 RPM 写死在 import 时。
# 现在改成滑动窗口，每次调用读当前配置，改 RPM 立即生效，且省掉一个依赖。

_rate_lock = threading.Lock()
_call_times = []


def _acquire_rate_slot(rpm):
    if not rpm or rpm <= 0:
        return
    window = 60.0
    while True:
        with _rate_lock:
            now = time.monotonic()
            while _call_times and now - _call_times[0] > window:
                _call_times.pop(0)
            if len(_call_times) < rpm:
                _call_times.append(now)
                return
            wait = window - (now - _call_times[0])
        time.sleep(min(max(wait, 0.01), window))


# ---------------- OpenAI 兼容 provider（httpx2 直接调用） ----------------

def _openai_chat(client, config, messages):
    """调 POST {base_url}/chat/completions，替代 openai SDK 的 chat.completions.create。

    对应原 SDK 调用:
        client.chat.completions.create(model=..., messages=..., timeout=..., **extra)
    并取 completion.choices[0].message.content。
    """
    import httpx2

    url = client['base_url'] + '/chat/completions'
    headers = {'Content-Type': 'application/json'}
    if client['api_key']:
        headers['Authorization'] = f"Bearer {client['api_key']}"

    timeout = config.llm_timeout or 60
    payload = {
        'model': config.llm_model,
        'messages': messages,
        **config.llm_extra_params,
    }

    resp = httpx2.post(
        url,
        headers=headers,
        json=payload,
        timeout=timeout,
        # 本地模型/中转常带 307 跳转，openai SDK 默认会跟随，这里保持一致
        follow_redirects=True,
    )
    # 原 SDK 对非 2xx 会抛异常；这里显式检查，并把服务端错误体带进日志便于排查
    if resp.status_code // 100 != 2:
        raise RuntimeError(
            f'LLM HTTP {resp.status_code} from {url}: {resp.text[:500]}'
        )

    data = resp.json()
    try:
        return data['choices'][0]['message']['content']
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(
            f'LLM 响应缺少 choices[0].message.content，原始响应: {str(data)[:500]}'
        ) from e


# ---------------- 主入口 ----------------

def get_ai_result(prompt: str, request: str):
    config = get_config()
    client = get_llm_client(config)

    if config.llm_max_length and len(request) > config.llm_max_length:
        request = request[: config.llm_max_length]

    _acquire_rate_slot(config.llm_RPM)

    provider = config.llm_provider or 'openai'

    if provider == 'gemini':
        from google.genai import types
        try:
            if '${content}' in prompt:
                instruction = ['You are a helpful assistant.']
                contents = prompt.replace('${content}', md(request))
            else:
                instruction = [prompt]
                contents = 'The following is the input content:\n---\n ' + md(request)

            response = client.models.generate_content(
                model=config.llm_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=instruction,
                    **config.llm_extra_params,
                ),
            )
            return response.text
        except Exception as e:
            logger.error(f'Error in get_ai_result (Gemini): {e}')
            raise
    else:
        if '${content}' in prompt:
            messages = [
                {'role': 'system', 'content': 'You are a helpful assistant.'},
                {'role': 'user', 'content': prompt.replace('${content}', md(request))},
            ]
        else:
            messages = [
                {'role': 'system', 'content': prompt},
                {'role': 'user', 'content': 'The following is the input content:\n---\n ' + md(request)},
            ]

        try:
            return _openai_chat(client, config, messages)
        except Exception as e:
            logger.error(f'Error in get_ai_result (OpenAI): {e}')
            raise
