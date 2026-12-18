"""生成并合并文章的 AI 摘要与翻译，持久化日报所用的摘要。"""

import json
import markdown
import os
import shutil
import tempfile
import threading
import time

from common.config import get_config
from common.logger import logger
from core.entry_content import update_entry_content
from core.entry_filter import filter_entry
from core.get_ai_result import get_ai_result

file_lock = threading.Lock()

# 运行时数据都在 /app/data（docker-compose 把 ./data/app 整目录挂过来），
# 路径相对 WORKDIR=/app。
ENTRIES_FILE = 'data/entries.json'

# 宿主机持久化的备份目录（宿主机 ./data/app/config-bak 就在挂载目录里）。
# 存在就往这里备份，否则退化为同目录 .bak。
BACKUP_DIR = 'data/config-bak'


def _pick_backup_path():
    """选个能活过容器重建的备份路径。"""
    if os.path.isdir(BACKUP_DIR) and os.access(BACKUP_DIR, os.W_OK):
        return os.path.join(BACKUP_DIR, 'entries.json.bak')
    return ENTRIES_FILE + '.bak'


def _quarantine_corrupt(reason):
    """把损坏的 entries.json 改名保留，返回新文件名（失败返回 None）。

    设计原则：宁可多留一个垃圾文件，也不能静默丢掉历史摘要。
    之前的实现直接 data = []，文件坏了就默默把几百条摘要覆盖成空。
    """
    if not os.path.exists(ENTRIES_FILE):
        return None
    target = f'{ENTRIES_FILE}.corrupt-{int(time.time())}'
    try:
        os.rename(ENTRIES_FILE, target)
        logger.error(
            f'{ENTRIES_FILE} 读取失败（{reason}），已另存为 {target} 并从空列表重建。\n'
            f'  人工恢复：检查 {target} 是否可修复（例如尾部残留字符、截断），\n'
            f'  确认无误后改回 {ENTRIES_FILE} 再重启容器。'
        )
        return target
    except OSError as e:
        logger.error(f'{ENTRIES_FILE} 损坏且无法另存（{reason}）: {e}')
        return None


def _load_entries():
    """读取 entries.json，文件缺失返回空列表，损坏则隔离后返回空列表。"""
    try:
        with open(ENTRIES_FILE, 'r') as file:
            data = json.load(file)
    except FileNotFoundError:
        # 首次运行，正常情况，不需要告警
        return []
    except json.JSONDecodeError as e:
        _quarantine_corrupt(f'JSON 解析失败: {e}')
        return []
    except OSError as e:
        _quarantine_corrupt(f'文件读取失败: {e}')
        return []
    # 必须是 list：旧版本/手工填入的 {} 会让调用方 data.append() 直接抛 AttributeError，
    # 进而中断整轮摘要处理。这里按损坏处理（隔离 + 重建空列表）。
    if not isinstance(data, list):
        _quarantine_corrupt(f'顶层类型应为 list，实际是 {type(data).__name__}')
        return []
    return data


def _save_entries(data):
    """写入 entries.json，尽量保证不把原文件写坏。

    两种策略：
    1. 优先生成同目录临时文件后 rename（原子）。entries.json 在目录挂载
       ./data/app:/app/data 里，同目录 rename 正常工作。
    2. 回退为直接覆写（兼容老的「单文件 bind mount」部署，挂载点不能 rename，
       会报 EBUSY），写前先把现有文件复制一份——万一写到一半被中断，
       至少还有上一版可用，而不是得到一个半截 JSON。

    备份位置：优先写到 data/config-bak/（宿主机 ./data/app/config-bak，
    容器重建也不丢）；否则写到同目录下的 entries.json.bak（现在同目录也是
    目录挂载，同样会落到宿主机）。
    """
    d = os.path.dirname(os.path.abspath(ENTRIES_FILE))
    os.makedirs(d, exist_ok=True)
    # mkstemp 默认 0600；保留原文件权限（新文件用 0644），
    # 否则在 Linux 宿主机上容器 uid 与宿主机 uid 不一致时会读不了。
    try:
        mode = os.stat(ENTRIES_FILE).st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.entries-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(data, file, indent=4, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())  # 确保落盘后再替换
        os.chmod(tmp, mode)
        os.replace(tmp, ENTRIES_FILE)
        return
    except OSError:
        # 老的单文件 bind mount 上 os.replace 会 EBUSY，走回退路径
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ---- 回退路径：先备份再直写 ----
    if os.path.exists(ENTRIES_FILE):
        bak = _pick_backup_path()
        try:
            shutil.copy2(ENTRIES_FILE, bak)
        except OSError as e:
            logger.warning(f'写入前备份 entries.json 失败（继续尝试写入）: {e}')

    with open(ENTRIES_FILE, 'w') as file:
        json.dump(data, file, indent=4, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())


def process_entry(miniflux_client, entry):
    """为条目生成 AI 内容，并基于 Miniflux 的最新正文合并。

    :param miniflux.Client miniflux_client: 读写条目的客户端。
    :param dict entry: 由定时任务、手动任务或 Webhook 提供的条目快照。
    :return bool: 是否成功写入新的 AI 内容。
    :raises OSError: 日报摘要写入失败。
    :raises miniflux.ClientError: 读写 Miniflux 条目失败。
    :side effect: 请求 LLM、更新 Miniflux 正文并保存日报摘要。
    """
    config = get_config()
    blocks = []
    summary = None

    # 慢速的 LLM 请求在正文锁外执行，避免阻塞图片预热。
    for agent in config.enabled_agents.items():
        if not filter_entry(config, agent, entry):
            continue

        settings = agent[1]
        try:
            response = get_ai_result(settings['prompt'], entry['content'])
        except Exception:
            logger.exception('条目 %s 的 %s 任务失败', entry['id'], agent[0])
            continue
        if not response:
            continue
        logger.info('任务 %s 条目 %s 结果：%.20s', agent[0], entry['id'], response)

        title = settings['title']
        if settings['style_block']:
            inline = response.replace('\n', '').replace('\r', '')
            blocks.append(f'<blockquote>\n  <p><strong>{title}</strong> {inline}\n</p>\n</blockquote><br/>')
        else:
            blocks.append(f'{title}{markdown.markdown(response)}<hr><br />')

        if agent[0] == 'summary':
            summary = {
                'datetime': entry['created_at'],
                'category': entry['feed']['category']['title'],
                'title': entry['title'],
                'content': response,
                'url': entry['url'],
            }

    if not blocks:
        return False

    def prepend_blocks(latest):
        """在最新正文上追加 AI 内容，并跳过其他任务已写入的结果。

        :param dict latest: 锁内重新读取的 Miniflux 条目。
        :return str: 合并后的正文，或已处理的原正文。
        """
        current = latest.get('content') or ''
        updated_entry = {**entry, **latest, 'content': current}
        if not any(filter_entry(config, agent, updated_entry) for agent in config.enabled_agents.items()):
            return current
        return ''.join(blocks) + current

    updated = update_entry_content(miniflux_client, entry['id'], prepend_blocks)
    if updated and summary:
        with file_lock:
            data = _load_entries()
            data.append(summary)
            _save_entries(data)
    return updated
