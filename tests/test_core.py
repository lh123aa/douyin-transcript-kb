# -*- coding: utf-8 -*-
"""纯函数与落盘逻辑的回归测试（不联网、不跑模型）。

跑法：python -m unittest discover -s tests -v
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import douyin_kb as kb  # noqa: E402


class FakeCC:
    def convert(self, t):
        return t


def video(aid, title, likes=100, create_time=1700000000, chars=10):
    return {
        "aweme_id": aid,
        "desc": title,
        "likes": likes,
        "collects": 1,
        "comments": 2,
        "duration_ms": 60000,
        "create_time": create_time,
        "paras": ["字" * chars],
    }


class TestResolveTarget(unittest.TestCase):
    def test_user_url(self):
        u = "https://www.douyin.com/user/MS4wLjABAAAAqdHMdeHjfGm3Iw8gUVR2H950Y2d62z75vebh25HH36Pj4t8O_6OObEyZic80FxkP"
        self.assertEqual(kb.resolve_target(u)[0], "user")

    def test_user_url_with_query(self):
        u = "https://www.douyin.com/user/MS4wLjABAAAA1234567890abc?from_tab_name=main"
        kind, val = kb.resolve_target(u)
        self.assertEqual((kind, val), ("user", "MS4wLjABAAAA1234567890abc"))

    def test_video_url(self):
        self.assertEqual(kb.resolve_target("https://www.douyin.com/video/7703851728407481609"),
                         ("video", "7703851728407481609"))

    def test_share_text_with_link(self):
        text = "3.14 复制打开抖音，看看【光羽的平行世界】的作品 https://www.douyin.com/video/7703851728407481609 好看"
        self.assertEqual(kb.resolve_target(text)[0], "video")

    def test_bare_sec_uid(self):
        self.assertEqual(kb.resolve_target("MS4wLjABAAAAqdHMdeHjfGm3")[0], "user")

    def test_no_link(self):
        with self.assertRaises(SystemExit):
            kb.resolve_target("没有链接的一段话")


class TestNaming(unittest.TestCase):
    def test_safe_strips_illegal(self):
        self.assertEqual(kb.safe('a/b:c*d?e"f<g>h|i'), "a_b_c_d_e_f_g_h_i")

    def test_safe_truncates(self):
        self.assertLessEqual(len(kb.safe("标题" * 80)), 50)

    def test_safe_empty(self):
        self.assertEqual(kb.safe("///"), "untitled")

    def test_unique_name_collision(self):
        used = set()
        n1 = kb.unique_name("01-同一个标题.md", used, "7703851728407481609")
        n2 = kb.unique_name("01-同一个标题.md", used, "7716468880654273807")
        n3 = kb.unique_name("01-同一个标题.md", used, "7716468880654273807")
        self.assertEqual(len({n1, n2, n3}), 3)
        self.assertTrue(n2.endswith("273807.md"))   # 撞名时补视频ID尾号
        self.assertNotEqual(n2, n3)


class TestText(unittest.TestCase):
    def test_normalize_small_comma(self):
        self.assertEqual(kb.normalize("你好﹐世界"), "你好，世界")

    def test_normalize_halfwidth_comma(self):
        self.assertEqual(kb.normalize("先做产品,再做流量"), "先做产品，再做流量")

    def test_normalize_leading_punct(self):
        self.assertEqual(kb.normalize("，、。开头"), "开头")

    def test_paragraphs_split_by_gap(self):
        rows = [{"start": 0.0, "end": 1.0, "text": "第一句"},
                {"start": 5.0, "end": 6.0, "text": "第二句"}]
        out = kb.paragraphs(rows, FakeCC(), gap=1.2)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], "第一句")

    def test_paragraphs_merge_close(self):
        rows = [{"start": 0.0, "end": 1.0, "text": "第一句"},
                {"start": 1.2, "end": 2.0, "text": "第二句"}]
        self.assertEqual(kb.paragraphs(rows, FakeCC(), gap=1.2), ["第一句第二句"])

    def test_paragraphs_strip_bullets(self):
        rows = [{"start": 0.0, "end": 1.0, "text": "- 然后开会给他们看"},
                {"start": 1.1, "end": 2.0, "text": "— 然后再定"}]
        self.assertEqual(kb.paragraphs(rows, FakeCC(), gap=1.2), ["然后开会给他们看然后再定"])


class TestDurationAndState(unittest.TestCase):
    def test_duration_formats(self):
        self.assertEqual(kb._duration_seconds({"duration": "14:21"}), 861)
        self.assertEqual(kb._duration_seconds({"duration": 728084}), 728)
        self.assertEqual(kb._duration_seconds({"duration": "861"}), 861)
        self.assertEqual(kb._duration_seconds({"duration": ""}), 0)

    def test_load_state_migrates(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"videos": {"1": {"duration": "14:21", "paras": ["x"]}}}, f)
            st = kb.load_state(p)
            self.assertEqual(st["schema"], kb.STATE_SCHEMA)
            self.assertEqual(st["videos"]["1"]["duration_ms"], 861000)

    def test_load_state_missing_file(self):
        st = kb.load_state(os.path.join(tempfile.gettempdir(), "no-such-state-xyz.json"))
        self.assertEqual(st["videos"], {})


class TestRender(unittest.TestCase):
    def test_same_title_both_kept(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"sec_uid": "MS4wTEST", "videos": {
                "7001": video("7001", "同一个标题", likes=200),
                "7002": video("7002", "同一个标题", likes=100),
            }}
            n, chars = kb.render(d, "测试账号", st)
            files = sorted(os.listdir(os.path.join(d, "01-原文文案")))
            self.assertEqual(n, 2)
            self.assertEqual(len(files), 2)
            self.assertNotEqual(files[0], files[1])
            self.assertEqual(chars, 20)

    def test_rerender_keeps_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"sec_uid": "MS4wTEST", "videos": {"7001": video("7001", "标题A")}}
            kb.render(d, "测试账号", st)
            p = os.path.join(d, "01-原文文案", os.listdir(os.path.join(d, "01-原文文案"))[0])
            before = os.stat(p).st_mtime_ns
            time.sleep(0.02)
            kb.render(d, "测试账号", st)
            self.assertEqual(os.stat(p).st_mtime_ns, before)

    def test_stale_file_removed_after_success(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"sec_uid": "MS4wTEST", "videos": {
                "7001": video("7001", "标题A"), "7002": video("7002", "标题B")}}
            kb.render(d, "测试账号", st)
            md = os.path.join(d, "01-原文文案")
            self.assertEqual(len(os.listdir(md)), 2)
            del st["videos"]["7002"]
            kb.render(d, "测试账号", st)
            self.assertEqual(len(os.listdir(md)), 1)
            with open(os.path.join(d, "_state", "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
            self.assertEqual(len(man), 1)

    def test_manifest_and_index(self):
        with tempfile.TemporaryDirectory() as d:
            st = {"sec_uid": "MS4wTEST", "videos": {
                "7001": video("7001", "高赞", likes=900),
                "7002": video("7002", "低赞", likes=1)}}
            kb.render(d, "测试账号", st)
            with open(os.path.join(d, "00-视频清单.md"), encoding="utf-8") as f:
                idx = f.read()
            self.assertIn("MS4wTEST", idx)
            self.assertLess(idx.index("高赞"), idx.index("低赞"))
            with open(os.path.join(d, "_state", "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
            self.assertTrue(man[0].startswith("01-"))


class TestAtomicWrite(unittest.TestCase):
    def test_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.md")
            kb.atomic_write(p, "hello")
            self.assertEqual(open(p, encoding="utf-8").read(), "hello")
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".tmp")], [])


class TestAutoCookie(unittest.TestCase):
    """cookie 失效时自动续期一次（不发真请求）。"""

    def setUp(self):
        self._client = kb.Client
        self._get = kb.get_cookie
        self._env = os.environ.pop("DOUYIN_KB_NO_AUTO_COOKIE", None)

    def tearDown(self):
        kb.Client = self._client
        kb.get_cookie = self._get
        os.environ.pop("DOUYIN_KB_NO_AUTO_COOKIE", None)
        if self._env is not None:
            os.environ["DOUYIN_KB_NO_AUTO_COOKIE"] = self._env

    def _install(self, new_ck):
        calls = {"refresh": 0}

        class FakeCli:
            last_status = 403

            def __init__(self, ck):
                self.ck = ck
                self.closed = False

            async def close(self):
                self.closed = True

        def fake_get(refresh, path):
            calls["refresh"] += 1
            return new_ck

        kb.Client = FakeCli
        kb.get_cookie = fake_get

        async def fn(cli):
            return "ok" if cli.ck.get("sessionid") == "new" else None

        return FakeCli, fn, calls

    def test_refresh_recovers(self):
        old, new = {"sessionid": "old"}, {"sessionid": "new"}
        FakeCli, fn, calls = self._install(new)
        cli, ck, res = asyncio.run(kb.retry_with_fresh_cookie(FakeCli(old), old, "x.json", fn))
        self.assertEqual(res, "ok")
        self.assertEqual(ck, new)
        self.assertEqual(calls["refresh"], 1)

    def test_no_session_does_not_retry(self):
        old = {"sessionid": "old"}
        FakeCli, fn, calls = self._install({"ttwid": "anon"})
        cli, ck, res = asyncio.run(kb.retry_with_fresh_cookie(FakeCli(old), old, "x.json", fn))
        self.assertIsNone(cli)
        self.assertIsNone(res)
        self.assertEqual(ck, old)

    def test_env_disables_auto_refresh(self):
        os.environ["DOUYIN_KB_NO_AUTO_COOKIE"] = "1"
        old = {"sessionid": "old"}
        FakeCli, fn, calls = self._install({"sessionid": "new"})
        cli, ck, res = asyncio.run(kb.retry_with_fresh_cookie(FakeCli(old), old, "x.json", fn))
        self.assertIsNone(res)
        self.assertEqual(calls["refresh"], 0)


class TestGetCookie(unittest.TestCase):
    """本地 cookie 没登录态时，应先去 9333 找登录态，而不是直接认命只抓一页。"""

    def test_anonymous_file_prefers_cdp_login(self):
        saved = {}
        with unittest.mock.patch.object(kb, "load_cookie", lambda p: {"ttwid": "anon"}), \
             unittest.mock.patch.object(kb, "cookie_from_cdp", lambda: {"sessionid": "s1", "ttwid": "t"}), \
             unittest.mock.patch.object(kb, "save_cookie", lambda ck, p: saved.update(ck)):
            ck = kb.get_cookie(False, "x.json")
        self.assertEqual(ck.get("sessionid"), "s1")
        self.assertEqual(saved.get("sessionid"), "s1")

    def test_anonymous_file_kept_when_no_browser(self):
        with unittest.mock.patch.object(kb, "load_cookie", lambda p: {"ttwid": "anon"}), \
             unittest.mock.patch.object(kb, "cookie_from_cdp", lambda: {}):
            ck = kb.get_cookie(False, "x.json")
        self.assertEqual(ck, {"ttwid": "anon"})


class TestPrioritize(unittest.TestCase):
    def test_pinned_video_goes_first(self):
        items = [{"aweme_id": "a"}, {"aweme_id": "b"}, {"aweme_id": "c"}]
        out = [x["aweme_id"] for x in kb.prioritize(items, "c")]
        self.assertEqual(out, ["c", "a", "b"])

    def test_no_pin_keeps_order(self):
        items = [{"aweme_id": "a"}, {"aweme_id": "b"}]
        self.assertEqual(kb.prioritize(items), items)


class TestAdopt(unittest.TestCase):
    def test_parse_meta_and_paras(self):
        text = ("---\n视频ID: 123\n标题: 你好：世界\n点赞: 8.5万\n---\n\n"
                "# 你好\n\n## 全文\n\n第一段。\n\n第二段。\n\n## 金句\n\n不该进来\n")
        meta, body = kb.parse_meta(text)
        self.assertEqual(meta["视频ID"], "123")
        self.assertEqual(meta["标题"], "你好：世界")
        self.assertEqual(kb.body_paras(body), ["第一段。", "第二段。"])

    def test_parse_count(self):
        self.assertEqual(kb.parse_count("8.5万"), 85000)
        self.assertEqual(kb.parse_count("142,755"), 142755)
        self.assertEqual(kb.parse_count("1.2k"), 1200)
        self.assertEqual(kb.parse_count(""), 0)


class TestMergeOnline(unittest.TestCase):
    def test_keeps_paras_and_fills_meta(self):
        vids = {"1": {"aweme_id": "1", "desc": "旧标题", "likes": 85000, "collects": 0, "paras": ["正文"]}}
        items = [{"aweme_id": "1", "desc": "新标题", "likes": 143000, "collects": 1200,
                  "comments": 30, "duration_ms": 861000, "create_time": 1700000000,
                  "play_url": "http://x", "is_image": False}]
        self.assertEqual(kb.merge_online(vids, items), 1)
        self.assertEqual(vids["1"]["paras"], ["正文"])
        self.assertEqual(vids["1"]["likes"], 143000)
        self.assertEqual(vids["1"]["collects"], 1200)
        self.assertEqual(vids["1"]["desc"], "新标题")

    def test_skips_new_items(self):
        vids = {}
        items = [{"aweme_id": "2", "likes": 5, "paras": None}]
        self.assertEqual(kb.merge_online(vids, items), 0)
        self.assertEqual(vids, {})


if __name__ == "__main__":
    unittest.main()
