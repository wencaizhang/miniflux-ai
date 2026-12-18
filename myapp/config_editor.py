"""生成管理面板配置快照和引用预览，按字段更新 YAML 并保留注释。"""

import hashlib
import io
import json
from collections.abc import Mapping
from difflib import SequenceMatcher

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq
from ruamel.yaml.error import YAMLError
from yaml import safe_load
from yaml.error import YAMLError as SafeYAMLError

from common.config import ConfigError, _ENV_PATTERN, resolve_env_reference

# 字段与变量必须成对匹配，避免借用普通字段读取任意容器环境变量。
# 密钥字段只返回配置状态。
_PREVIEW_REFERENCES = (
    ('llm', 'model', 'LLM_MODEL', True),
    ('llm', 'base_url', 'LLM_BASE_URL', True),
    ('llm', 'api_key', 'LLM_API_KEY', False),
    ('miniflux', 'api_key', 'MINIFLUX_API_KEY', False),
    ('miniflux', 'webhook_secret', 'MINIFLUX_WEBHOOK_SECRET', False),
    ('image_prefetch', 'proxy_base_url', 'PROXY_BASE_URL', True),
)


def _reference_previews(values):
    """为已知环境变量引用提供只读表单预览。

    :param dict | None values: 尚未插值的 YAML 配置。
    :return dict: 以字段路径为键的来源、状态和可公开展示的值。
    """
    previews = {}
    for group, field, variable, show_value in _PREVIEW_REFERENCES:
        section = (values or {}).get(group)
        raw = section.get(field) if isinstance(section, dict) else None
        match = _ENV_PATTERN.fullmatch(raw) if isinstance(raw, str) else None
        if not match or match[1] != variable:
            continue
        resolved, source = resolve_env_reference(variable, match[2])
        preview = {'source': source, 'configured': bool(resolved)}
        if show_value:
            preview['value'] = resolved
        previews[f'{group}.{field}'] = preview
    return previews


def config_snapshot(text):
    """生成可编辑快照，附上受限的引用预览供表单显示。

    :param str text: 原始 YAML 文件内容。
    :return dict: 原始文本、文件修订号、表单值和引用预览。
    """
    try:
        values = safe_load(text)
        if not isinstance(values, dict):
            values = {} if values is None else None
        # 日期等 YAML 专有类型仍保留在文件中，表单可以将其作为文本显示。
        values = json.loads(json.dumps(values, default=str, allow_nan=False))
    except (SafeYAMLError, TypeError, ValueError, RecursionError):
        values = None

    return {
        'text': text,
        'revision': hashlib.sha256(text.encode('utf8')).hexdigest(),
        'values': values,
        'references': _reference_previews(values),
    }


def apply_config_changes(text, changes):
    """更新表单改动涉及的键，并保留其他字段、注释和引用。

    :param str text: 保存前的原始 YAML。
    :param list[dict] changes: 按顺序执行的字段替换或删除操作。
    :return str: 可继续交给现有保存流程的 YAML。
    :raises ConfigError: 文件无法解析或字段路径不适合表单编辑。
    """
    if not isinstance(changes, list) or not changes:
        raise ConfigError('没有可保存的字段修改')

    yaml = YAML()
    yaml.version = (1, 1)
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    try:
        document = yaml.load(text)
        if document is None:
            document = {}
        if not isinstance(document, Mapping):
            raise ConfigError('YAML 顶层必须是键值映射')

        for change in changes:
            path = change.get('path') if isinstance(change, dict) else None
            if not isinstance(path, list) or not path or not all(
                isinstance(key, str) and key for key in path
            ):
                raise ConfigError('字段路径无效')
            if 'value' not in change and change.get('remove') is not True:
                raise ConfigError('字段修改缺少内容')

            node = document
            for key in path[:-1]:
                # 可视化编辑缺省章节时按需创建节点，其他章节原样保留。
                if key not in node or node[key] is None:
                    node[key] = {}
                node = node[key]
                if getattr(getattr(node, 'anchor', None), 'value', None):
                    raise ConfigError('此字段使用 YAML 锚点，请在 YAML 源码中编辑：' + '.'.join(path))
                if not isinstance(node, Mapping):
                    raise ConfigError('字段不是键值映射，请在 YAML 源码中编辑：' + '.'.join(path))
            if change.get('remove') is True:
                node.pop(path[-1], None)
                continue
            value = change['value']
            current = node.get(path[-1])
            if (
                isinstance(current, CommentedSeq) and not current.anchor.value
                and isinstance(value, list)
                and all(isinstance(item, str) for item in current)
                and all(isinstance(item, str) for item in value)
            ):
                # 保留未改动列表项的引号和行内注释，倒序应用避免移动尚未修改的索引。
                for action, start, end, new_start, new_end in reversed(
                    SequenceMatcher(a=current, b=value, autojunk=False).get_opcodes()
                ):
                    if action != 'equal':
                        current[start:end] = value[new_start:new_end]
            else:
                node[path[-1]] = value

        output = io.StringIO()
        yaml.dump(document, output)
        result = output.getvalue()
        # 以 YAML 1.1 写出以兼容 PyYAML 的布尔值语义，普通配置省略文档头。
        directive = '%YAML 1.1\n---\n'
        if result.startswith(directive) and not text.startswith(('%', '---')):
            result = result[len(directive):]
        return result
    except (YAMLError, RecursionError) as error:
        raise ConfigError('该配置无法使用表单保存，请在 YAML 源码中编辑') from error
