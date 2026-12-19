"""核对 Miniflux 全部有效文章的图片引用，筛选可安全淘汰的已读缓存。"""

from datetime import datetime

from core.image_cache import url_hash
from core.image_extract import DEFAULT_IMAGE_ATTRS, extract_images


def _is_expired_time(value, cutoff):
    """判断文章变更时间是否可视为已超保留期。

    :param str | None value: 条目 changed_at 原始字符串。
    :param float cutoff: 可清理的最晚变更时间戳（秒）。
    :return bool: 时间可信、带时区且早于等于 cutoff 时为真。
    """
    if not value or not isinstance(value, str):
        return False
    try:
        changed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return False
    # 缺少可信时间或时间早于纪元时保护引用，避免误用发布时间或坏数据。
    return bool(changed.tzinfo) and 0 < changed.timestamp() <= cutoff


def expired_image_hashes(client, attrs, cutoff):
    """仅返回所有引用均已读且超过保留期的图片哈希。

    :param miniflux.Client client: 当前用户的客户端。
    :param list[str] attrs: 用户配置的图片属性，清理时会补全默认属性。
    :param float cutoff: 可清理的最晚变更时间戳（秒）。
    :return set[str]: 可删除的缓存键。
    :side effect: 分页请求文章正文，不修改文章或缓存。
    :raises Exception: 请求失败或数据不完整时中止整轮筛选。

    注意：只扫描当前 API Key 用户的全部有效条目（含隐藏订阅源/分类），
    不覆盖其他用户或已被 Miniflux 清除的文章；清理前请确认单用户部署。
    """
    expired, protected = set(), set()
    attrs = list(dict.fromkeys([*DEFAULT_IMAGE_ATTRS, *attrs]))
    total = None
    offset = last_id = 0

    # 两种状态一起按 ID 升序读取，翻页期间标记已读不会改变分页位置。
    while total is None or offset < total:
        page = client.get_entries(status=['unread', 'read'], order='id',
                                  direction='asc', limit=500, offset=offset)
        if total is None:
            total = page['total']
        entries = page['entries']
        if (type(total) is not int or total < 0 or page['total'] != total
                or not isinstance(entries, list) or offset + len(entries) > total
                or (not entries and offset < total)):
            raise ValueError('文章分页不完整或总数变化')

        for entry in entries:
            entry_id = entry.get('id')
            status = entry.get('status')
            content = entry.get('content')
            if (not isinstance(entry_id, int) or entry_id <= last_id
                    or status not in ('read', 'unread') or not isinstance(content, str)):
                raise ValueError('文章重复、乱序或正文状态异常')
            last_id = entry_id

            # 缺少可信时间或时间无法解析时保护该文章的所有引用，避免误用发布时间。
            target = protected
            if status == 'read' and _is_expired_time(entry.get('changed_at'), cutoff):
                target = expired

            # 不套用预热源及域名过滤，其他来源也可能引用相同的原图或代理地址。
            urls, _ = extract_images(content, base_url=entry.get('url'), attrs=attrs,
                                     record_hits=False)
            target.update(url_hash(url) for url in urls)
        offset += len(entries)

    return expired - protected
