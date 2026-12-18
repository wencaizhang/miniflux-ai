"""协调本进程内摘要、翻译和图片预热对同一条目的正文更新。"""

from threading import Lock

# 固定锁数量，避免随已处理的条目数量增长。锁内只读取和更新对应正文。
_entry_locks = tuple(Lock() for _ in range(256))


def update_entry_content(client, entry_id, transform):
    """在锁内读取最新条目并应用正文改动。

    :param miniflux.Client client: 读写同一 Miniflux 实例的客户端。
    :param int entry_id: 待更新的条目 ID。
    :param Callable[[dict], str] transform: 根据最新条目生成完整正文的函数。
    :return bool: 正文实际写入时返回 True。
    :raises miniflux.ClientError: 读取或更新条目失败。
    :side effect: 读取 Miniflux 条目，必要时写入正文。
    """
    with _entry_locks[entry_id % len(_entry_locks)]:
        entry = client.get_entry(entry_id)
        current_content = entry.get('content') or ''
        new_content = transform(entry)
        if new_content == current_content:
            return False
        client.update_entry(entry_id, content=new_content)
        return True
