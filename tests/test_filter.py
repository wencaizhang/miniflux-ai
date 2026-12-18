"""验证 AI 任务的订阅源过滤规则。"""

import unittest
from yaml import safe_load
from core.entry_filter import filter_entry

test_config = '''
{
  "test_style_block": {
    "agents": {
      "test": {
        "title": "🌐AI 翻译",
        "style_block": true,
        "allow_list": ,
        "deny_list": 
      }
    }
  },
  "test_allow_list": {
    "agents": {
      "test": {
        "title": "🌐AI 翻译",
        "style_block": false,
        "allow_list": [
          "https://9to5mac.com/",
          "https://home.kpmg/*"
        ],
        "deny_list": 
      }
    }
  },
  "test_deny_list": {
    "agents": {
      "test": {
        "title": "🌐AI 翻译",
        "style_block": false,
        "allow_list": ,
        "deny_list": [
          "https://9to5mac.com/",
          "https://home.kpmg/cn/zh/home/insights.html"
        ]
      }
    }
  },
  "test_None": {
    "agents": {
      "test": {
        "title": "🌐AI 翻译",
        "style_block": false,
        "allow_list": ,
        "deny_list": 
      }
    }
  }
}
'''

test_entries = '''
{
  "test_style_block":
    {
        "entry":
          {
            "content": '<blockquote>\n  <p><strong>🌐AI 翻译：</strong>已处理</p>\n</blockquote><br/>原文',
            "feed":
              {
                "site_url": "https://weibo.com/1906286443/OAih1wghK",
              },
          },
      "result": False,
    },
  "test_allow_list":
    {
        "entry":
          {
            "content": '123',
            "feed":
              {
                "site_url": "https://home.kpmg/cn/zh/home/insights.html",
              },
          },
      "result": True,
    },
  "test_deny_list":
    {
        "entry":
          {
            "content": '123',
            "feed":
              {
                "site_url": "https://weibo.com/1906286443/OAih1wghK",
              },
          },
      "result": True,
    },
  "test_None":
    {
        "entry":
          {
            "content": '123',
            "feed":
              {
                "site_url": "https://weibo.com/1906286443/OAih1wghK",
              },
          },
      "result": True,
    },
}

'''

configs = safe_load(test_config)
entries = safe_load(test_entries)


class _Cfg:
    """filter_entry 要的是 config.agents 属性，旧测试却传了 dict。

    这导致该测试长期 AttributeError 失败（改动前已如此，用 git stash 验过），
    等于从未真正跑过。这里补一个最小适配器，让用例真的能验证过滤行为。
    """

    def __init__(self, agents):
        self.agents = agents


class MyTestCase(unittest.TestCase):
    def test_entry_filter(self):
        for name, agent in configs.items():
            entry = entries[name]
            cfg = _Cfg(agent['agents'])
            result = filter_entry(cfg, list(agent['agents'].items())[0], entry['entry'])
            self.assertEqual(result, entry['result'], name)

    def test_feed_url_substring(self):
        """按订阅地址包含匹配：RSSHub 场景下写一小段就能命中。"""
        cfg = _Cfg({'t': {'title': 'X:', 'style_block': False,
                          'allow_list': ['woshipm']}})
        agent = ('t', cfg.agents['t'])
        entry = {
            'content': 'hello',
            'feed': {
                'feed_url': 'http://host.docker.internal:1200/woshipm/popular',
                'site_url': 'https://www.woshipm.com',
            },
        }
        self.assertTrue(filter_entry(cfg, agent, entry))

        # 别的源不命中
        entry['feed'] = {
            'feed_url': 'http://host.docker.internal:1200/bilibili/user/video/1',
            'site_url': 'https://space.bilibili.com/1',
        }
        self.assertFalse(filter_entry(cfg, agent, entry))

    def test_site_url_still_works(self):
        """旧配置写 site_url 仍然生效（不改坏现有 config.yml）。

        真实数据：阮一峰站的 site_url 是 http://www.ruanyifeng.com/blog/，
        而配置里写的是 https://www.ruanyifeng.com/* ——
        协议不同 + 带 /* 后缀，旧 fnmatch 全等匹配下不命中。
        现在写域名主体就能命中。
        """
        cfg = _Cfg({'t': {'title': 'X:', 'style_block': False,
                          'allow_list': ['ruanyifeng']}})
        agent = ('t', cfg.agents['t'])
        entry = {
            'content': 'hello',
            'feed': {
                'feed_url': 'https://www.ruanyifeng.com/blog/atom.xml',
                'site_url': 'http://www.ruanyifeng.com/blog/',
            },
        }
        self.assertTrue(filter_entry(cfg, agent, entry))

    def test_internal_feed_always_blocked(self):
        """内部回灌源无论如何都不能被 LLM 处理。"""
        cfg = _Cfg({'t': {'title': 'X:', 'style_block': False,
                          'allow_list': None, 'deny_list': None}})
        agent = ('t', cfg.agents['t'])
        for fu, su in [
            ('http://miniflux_ai/rss/ai-news', 'https://ai-news.miniflux'),
            ('http://miniflux_ai/rss/feeds-status', 'https://feeds-status.miniflux'),
        ]:
            entry = {'content': 'x', 'feed': {'feed_url': fu, 'site_url': su}}
            self.assertFalse(filter_entry(cfg, agent, entry), fu)


    def test_collected_feed_is_eligible(self):
        """验证手工收集源可按常规配置参与 AI 处理。

        :return None: 过滤结果与配置一致时通过。
        """
        cfg = _Cfg({'t': {'title': 'X:', 'style_block': False, 'allow_list': ['collected']}})
        entry = {'content': '文章正文', 'feed': {'feed_url': 'http://miniflux_ai/rss/collected'}}
        self.assertTrue(filter_entry(cfg, ('t', cfg.agents['t']), entry))


if __name__ == '__main__':
    unittest.main()
