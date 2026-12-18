"""验证配置表单保存对原始 YAML 的往返兼容性。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yaml import safe_load

from common.config import Config, ConfigError, _expand_env
from core.jobs import next_run_times
from myapp.config_editor import apply_config_changes, config_snapshot


class ConfigEditorTest(unittest.TestCase):
    """覆盖注释、自定义配置、环境变量引用及来源范围语义。"""

    def test_patch_preserves_unedited_fields_and_comments(self):
        """修改标量及追加规则后保留其他键和已有规则的行内注释。"""
        text = (
            '# 部署备注\nllm:\n  api_key: "${LLM_API_KEY}"\n  RPM: 20\n'
            'agents:\n  summary:\n    allow_list:\n      - "example" # 保留该注释\n'
            '    extra:\n      keep: true\n'
        )
        result = apply_config_changes(text, [
            {'path': ['llm', 'RPM'], 'value': 30},
            {'path': ['agents', 'summary', 'allow_list'], 'value': ['example', 'source']},
        ])
        expected = safe_load(text)
        expected['llm']['RPM'] = 30
        expected['agents']['summary']['allow_list'].append('source')
        self.assertEqual(safe_load(result), expected)
        self.assertIn('# 部署备注', result)
        self.assertIn('"example" # 保留该注释', result)
        self.assertEqual(config_snapshot(result)['values']['llm']['api_key'], '${LLM_API_KEY}')

    def test_empty_scope_and_time_string_are_preserved(self):
        """空允许列表表示跳过全部，定时时间保留字符串类型。"""
        text = 'image_prefetch:\n  mode: "on"\n  feeds:\n    allow_list: null\n'
        result = apply_config_changes(text, [
            {'path': ['image_prefetch', 'feeds', 'allow_list'], 'value': []},
            {'path': ['feeds_status', 'schedule'], 'value': '21:15'},
        ])
        data = safe_load(result)
        self.assertEqual(data['image_prefetch']['mode'], 'on')
        self.assertEqual(data['image_prefetch']['feeds']['allow_list'], [])
        self.assertEqual(data['feeds_status']['schedule'], '21:15')

    def test_reference_previews_only_disclose_approved_values(self):
        """覆盖环境值、默认值、未设置状态，以及字段与变量的预览范围。"""
        text = (
            'llm:\n  model: "${LLM_MODEL:-fallback}"\n  base_url: "${LLM_BASE_URL}"\n'
            '  api_key: "${LLM_API_KEY}"\n'
            'miniflux:\n  api_key: "${MINIFLUX_API_KEY}"\n'
            '  webhook_secret: "${MINIFLUX_WEBHOOK_SECRET:-}"\n'
            'image_prefetch:\n  proxy_base_url: "${LLM_API_KEY}"\n'
        )
        with patch.dict(os.environ, {'LLM_MODEL': 'live-model', 'LLM_API_KEY': 'private-token'}, clear=True):
            snapshot = config_snapshot(text)
            self.assertEqual(snapshot['references']['llm.model']['value'], 'live-model')
            self.assertEqual(_expand_env('${LLM_MODEL:-fallback}'), 'live-model')
            os.environ['LLM_MODEL'] = ''
            fallback = config_snapshot(text)['references']['llm.model']
            self.assertEqual(fallback, {'value': 'fallback', 'source': 'default', 'configured': True})
            self.assertEqual(_expand_env('${LLM_MODEL:-fallback}'), 'fallback')
        previews = snapshot['references']
        self.assertEqual(previews['llm.base_url']['source'], 'missing')
        self.assertEqual(previews['llm.api_key'], {'source': 'environment', 'configured': True})
        self.assertEqual(previews['miniflux.webhook_secret'], {'source': 'default', 'configured': False})
        self.assertNotIn('image_prefetch.proxy_base_url', previews)
        self.assertNotIn('private-token', str(snapshot))
        self.assertEqual(snapshot['values']['llm']['model'], '${LLM_MODEL:-fallback}')

    def test_nested_anchor_uses_source_editor(self):
        """拒绝在表单中更新共享映射，防止同时修改其他别名。"""
        with self.assertRaises(ConfigError):
            apply_config_changes('base: &shared { RPM: 20 }\nllm: *shared\n', [
                {'path': ['llm', 'RPM'], 'value': 30},
            ])

    def test_daily_switch_preserves_legacy_schedule_and_preview(self):
        """旧时间表继续生效，显式暂停后保留时间并隐藏下次运行时间。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yml'
            legacy = 'ai_news:\n  schedule: ["08:00", "21:00"]\n'
            path.write_text(legacy, encoding='utf8')
            config = Config(path)
            with patch('common.config.get_config', return_value=config):
                self.assertTrue(config.ai_news_enabled)
                self.assertIn('ai_news', next_run_times())

                paused = apply_config_changes(legacy, [
                    {'path': ['ai_news', 'enabled'], 'value': False},
                ])
                path.write_text(paused, encoding='utf8')
                config.reload()
                self.assertFalse(config.ai_news_enabled)
                self.assertEqual(config.ai_news_schedule, ['08:00', '21:00'])
                self.assertNotIn('ai_news', next_run_times())

                path.write_text('ai_news: {enabled: true, schedule: []}', encoding='utf8')
                with self.assertRaisesRegex(ConfigError, '至少填写一个有效的生成时间'):
                    config.reload()


if __name__ == '__main__':
    unittest.main()
