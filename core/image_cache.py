"""图片缓存：落盘、索引、LRU 淘汰。

设计要点（与 README「图片预热方案」对应）：

1. **文件名 = 内容地址的 hash**。同一张图在多个属性/多处引用只存一份。
2. **按 hash 前两位分桶**，避免单目录几万个文件（ext4/xfs 都怕这个）。
3. **LRU 是周转池，不是仓库**：靠 max_size / max_age_days 自动淘汰，
   不靠人工删。这是 Wallabag 方案「只进不出」的解法。

索引用一个 JSON 文件（image-cache/index.json），而不是每次扫描目录：
   - 扫描目录在几万文件时启动就要几秒，且无法得知 atime（很多挂载禁用 atime）
   - 索引随写随更新，进程重启后仍能继续淘汰
索引损坏时的兜底：当作空索引重建（只丢淘汰准确性，不丢文件本身）。
"""
import hashlib
import json
import os
import tempfile
import threading
import time

from common.logger import logger

# 索引里每条记录： {hash: {"size": int, "atime": float, "ext": str}}


def _parse_size(value, default=2 * 1024 ** 3):
    """把 "2G" / "512M" / 1048576 这类写法解析成字节数。"""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().upper()
    units = {'B': 1, 'K': 1024, 'KB': 1024, 'M': 1024 ** 2, 'MB': 1024 ** 2,
             'G': 1024 ** 3, 'GB': 1024 ** 3, 'T': 1024 ** 4, 'TB': 1024 ** 4}
    for unit in sorted(units, key=len, reverse=True):
        if text.endswith(unit):
            try:
                return int(float(text[:-len(unit)]) * units[unit])
            except ValueError:
                return default
    try:
        return int(text)
    except ValueError:
        return default


def url_hash(url):
    """图片内容的地址 hash。不含查询参数差异以外的归一化，保持简单可预测。"""
    return hashlib.sha256(url.encode('utf8')).hexdigest()


def guess_ext(url, content_type=None):
    """确定缓存文件扩展名，优先使用识别出的图片类型。

    :param str url: 原图地址，用于回退到 URL 后缀。
    :param str | None content_type: 图片媒体类型。
    :return str: 带点的文件扩展名。
    """
    ct = (content_type or '').lower()
    for needle, ext in (
        ('jpeg', '.jpg'), ('jpg', '.jpg'), ('png', '.png'), ('gif', '.gif'),
        ('webp', '.webp'), ('avif', '.avif'), ('bmp', '.bmp'),
        ('x-icon', '.ico'), ('tiff', '.tiff'),
    ):
        if needle in ct:
            return ext
    path = url.split('?', 1)[0].split('#', 1)[0]
    _, dot, tail = path.rpartition('.')
    if dot and 1 <= len(tail) <= 5 and tail.isalnum():
        return '.' + tail.lower()
    return '.bin'  # 未知就用 .bin，返回时靠 Content-Type 决定渲染


class ImageCache:
    """本地图片缓存。线程安全（预热是多线程并发写的）。"""

    def __init__(self, root, max_size=2 * 1024 ** 3, max_age_days=30):
        self.root = root
        self.max_size = max_size
        self.max_age_seconds = int(max_age_days) * 86400
        self._lock = threading.Lock()
        self._index = {}
        self.last_read_cleanup = None
        self._index_path = os.path.join(root, 'index.json')
        os.makedirs(root, exist_ok=True)
        self._load_index()

    # ---------------- 索引 ----------------

    def _load_index(self):
        try:
            with open(self._index_path, 'r', encoding='utf8') as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get('items'), dict):
                self._index = data['items']
        except FileNotFoundError:
            self._index = {}
            # 索引不在但分桶目录里有文件 —— 典型场景：旧版本 put() 忘了存索引，
            # 导致图片在盘上、索引为空（等于全部作废）。这里直接重建，避免重下。
            rebuilt = self.rebuild_index()
            if rebuilt:
                logger.info(f'图片缓存索引缺失，已根据磁盘文件重建 {rebuilt} 条')
        except (json.JSONDecodeError, OSError) as e:
            # 索引坏了不影响读图：文件还在，只是淘汰时会当作未记录
            logger.warning(f'图片缓存索引损坏，尝试根据磁盘重建: {e}')
            self._index = {}
            rebuilt = self.rebuild_index()
            if rebuilt:
                logger.info(f'图片缓存索引已重建 {rebuilt} 条')

    def rebuild_index(self):
        """扫描分桶目录，按文件名（hash）+ mtime 重建索引。

        size/atime 用磁盘真实值；url 字段丢失（文件名只有 hash）。
        这只影响淘汰排序和面板展示，不影响读图——读图只需 hash → 路径。
        """
        rebuilt = {}
        try:
            for bucket in sorted(os.listdir(self.root)):
                bucket_path = os.path.join(self.root, bucket)
                if not os.path.isdir(bucket_path) or len(bucket) != 2:
                    continue
                for name in os.listdir(bucket_path):
                    base, dot, ext = name.rpartition('.')
                    if not dot or not base or name.startswith('.'):
                        continue
                    full = os.path.join(bucket_path, name)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    rebuilt[base] = {
                        'size': st.st_size,
                        'atime': st.st_mtime,
                        'ext': '.' + ext,
                    }
        except OSError as e:
            logger.warning(f'扫描图片缓存目录失败: {e}')
            return 0
        if rebuilt:
            self._index = rebuilt
            self._save_index()
        return len(rebuilt)

    def _save_index(self):
        """原子写索引。注意这里不是 bind mount，可以正常 os.replace。"""
        try:
            fd, tmp = tempfile.mkstemp(dir=self.root, prefix='.index-', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf8') as f:
                json.dump({'items': self._index}, f)
            os.replace(tmp, self._index_path)
        except OSError as e:
            logger.warning(f'图片缓存索引写入失败: {e}')

    # ---------------- 路径 ----------------

    def path_for(self, h, ext='.bin'):
        """按 hash 前两位分桶，如 root/ab/abcdef....jpg"""
        return os.path.join(self.root, h[:2], h + ext)

    def _find_existing(self, h):
        """按 hash 找已存在的文件（扩展名可能不确定，索引里记着）。"""
        item = self._index.get(h)
        if item and item.get('ext'):
            candidate = self.path_for(h, item['ext'])
            if os.path.exists(candidate):
                return candidate
        return None

    # ---------------- 读写 ----------------

    def has(self, url):
        return self._find_existing(url_hash(url)) is not None

    def get(self, url):
        """返回 (path, ext) 或 (None, None)。会更新 atime（LRU 依据）。"""
        h = url_hash(url)
        with self._lock:
            path = self._find_existing(h)
            if not path:
                return None, None
            item = self._index.get(h) or {}
            item['atime'] = time.time()
            self._index[h] = item
        return path, item.get('ext') or '.bin'

    def put(self, url, data, content_type=None):
        """写入一张图。返回落盘路径；失败返回 None。"""
        h = url_hash(url)
        ext = guess_ext(url, content_type)
        final = self.path_for(h, ext)
        try:
            os.makedirs(os.path.dirname(final), exist_ok=True)
            # 先写临时文件再 replace：避免并发读到半截文件
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(final), prefix='.img-', suffix='.tmp')
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            os.replace(tmp, final)
        except OSError as e:
            logger.error(f'图片写入失败 {url}: {e}')
            return None

        with self._lock:
            old = self._index.get(h)
            self._index[h] = {
                'size': len(data),
                'atime': time.time(),
                'ext': ext,
                'url': url,
            }
            # 同 hash 但扩展名变了（理论上不会发生），删掉旧文件
            if old and old.get('ext') and old['ext'] != ext:
                try:
                    os.unlink(self.path_for(h, old['ext']))
                except OSError:
                    pass
            # 索引必须落盘 —— 不存就会出现「文件在磁盘、索引空」：
            # 容器一重启 has()/get() 全查不到，已下载的图全成孤儿（实测踩过）。
            self._save_index()
        return final

    def delete(self, url):
        h = url_hash(url)
        with self._lock:
            item = self._index.pop(h, None)
        if item and item.get('ext'):
            try:
                os.unlink(self.path_for(h, item['ext']))
            except OSError:
                pass
        self._save_index()

    # ---------------- 统计 ----------------

    def stats(self):
        files = 0
        size = 0
        with self._lock:
            for h, item in self._index.items():
                path = self.path_for(h, item.get('ext') or '.bin')
                try:
                    size += os.path.getsize(path)
                    files += 1
                except OSError:
                    pass
        return {'files': files, 'bytes': size}

    # ---------------- LRU 淘汰 ----------------

    def evict_read(self, hashes):
        """批量删除仅由过期已读文章引用的图片。

        :param set[str] hashes: 已通过完整引用检查的图片哈希。
        :return tuple[int, int]: 实际删除文件数和释放字节数。
        :side effect: 删除磁盘文件，更新内存索引并一次性落盘。
        """
        removed = freed = 0
        with self._lock:
            for key in hashes.intersection(self._index):
                item = self._index[key]
                try:
                    os.unlink(self.path_for(key, item.get('ext') or '.bin'))
                except FileNotFoundError:
                    # 文件已不存在（上次删后索引未落盘），照常清掉索引残留，避免下轮重复告警。
                    pass
                except OSError as exc:
                    # 保留索引，以便下轮重试。
                    logger.warning(f'已读图片删除失败: {exc}')
                    continue
                del self._index[key]
                removed += 1
                freed += item.get('size', 0)

            if removed:
                self._save_index()
        return removed, freed

    def evict(self):
        """按 LRU + 年龄淘汰。返回 (删除数, 释放字节)。"""
        now = time.time()
        removed = 0
        freed = 0

        with self._lock:
            items = list(self._index.items())

            # 1) 先删超龄的
            for h, item in items:
                if self.max_age_seconds <= 0:
                    break
                if now - item.get('atime', 0) > self.max_age_seconds:
                    if self._remove_one(h, item):
                        removed += 1
                        freed += item.get('size', 0)

            # 2) 再按 atime 从旧到新删，直到总量回到水位以下
            total = sum(i.get('size', 0) for i in self._index.values())
            if total > self.max_size:
                for h, item in sorted(self._index.items(), key=lambda kv: kv[1].get('atime', 0)):
                    if total <= self.max_size:
                        break
                    if self._remove_one(h, item):
                        removed += 1
                        freed += item.get('size', 0)
                        total -= item.get('size', 0)

        if removed:
            self._save_index()
            logger.info(f'图片缓存 LRU 淘汰 {removed} 个文件，释放 {freed / 1024 / 1024:.1f} MB')
        return removed, freed

    def _remove_one(self, h, item):
        """调用方需持有锁。"""
        self._index.pop(h, None)
        path = self.path_for(h, item.get('ext') or '.bin')
        try:
            os.unlink(path)
            return True
        except OSError:
            return False

    def clear(self):
        """清空全部缓存（管理面板按钮）。"""
        with self._lock:
            for h, item in list(self._index.items()):
                try:
                    os.unlink(self.path_for(h, item.get('ext') or '.bin'))
                except OSError:
                    pass
            self._index = {}
        self._save_index()


# ---------------- 全局单例（按配置懒建） ----------------

_cache = None
_cache_key = None
_cache_lock = threading.Lock()


def get_cache(config=None):
    """按当前配置取缓存单例。配置里的存储参数变了会重建实例。"""
    global _cache, _cache_key
    if config is None:
        from common.config import get_config
        config = get_config()

    key = (
        getattr(config, 'image_prefetch_dir', '/app/data/image-cache'),
        getattr(config, 'image_prefetch_max_size', 2 * 1024 ** 3),
        getattr(config, 'image_prefetch_max_age_days', 30),
    )
    with _cache_lock:
        if _cache is None or key != _cache_key:
            _cache = ImageCache(key[0], key[1], key[2])
            _cache_key = key
        return _cache
