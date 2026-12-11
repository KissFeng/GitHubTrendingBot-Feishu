"""digest 模块离线测试：不访问网络、不调用模型。"""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import digest


def repo(name, gained=10):
    return {"name": name, "url": f"https://github.com/{name}", "description": "d",
            "language": "Python", "stars": 1000, "today_stars": gained}


class HistoryStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = digest.History(Path(self.tmp.name) / "h.db")

    def tearDown(self):
        self.hist.db.close()
        self.tmp.cleanup()

    def rec(self, day, *names, source="daily"):
        self.hist.record(day, [{"repo": n, "source": source} for n in names])

    def test_new_continuing_returning_and_streak(self):
        self.rec("2026-12-01", "a/old")
        self.rec("2026-12-08", "a/cont")
        self.rec("2026-12-09", "a/cont")
        daily = [repo("a/new"), repo("A/Cont"), repo("a/old")]
        items, stale = digest.classify_items(daily, [], self.hist, "2026-12-10")
        by = {i["repo"]["name"]: i for i in items}
        self.assertEqual(by["a/new"]["status"], "new")
        self.assertEqual(by["A/Cont"]["status"], "continuing")   # 大小写不敏感
        self.assertEqual(by["A/Cont"]["days"], 3)
        self.assertEqual(by["a/old"]["status"], "returning")
        self.assertFalse(stale)

    def test_short_gap_is_still_continuing(self):
        self.rec("2026-12-08", "a/x")
        items, _ = digest.classify_items([repo("a/x")], [], self.hist, "2026-12-10")
        self.assertEqual(items[0]["status"], "continuing")

    def test_stale_list_detected(self):
        self.rec("2026-12-09", "a/x", "a/y")
        _, stale = digest.classify_items([repo("a/y"), repo("a/x")], [], self.hist, "2026-12-10")
        self.assertTrue(stale)

    def test_weekly_only_adds_unseen_and_caps(self):
        self.rec("2026-12-01", "w/seen", source="weekly")
        weekly = [repo("d/one"), repo("w/seen")] + [repo(f"w/n{k}", k) for k in range(20)]
        items, _ = digest.classify_items([repo("d/one")], weekly, self.hist, "2026-12-10")
        wk = [i for i in items if i["source"] == "weekly"]
        names = {i["repo"]["name"] for i in wk}
        self.assertEqual(len(wk), digest.MAX_WEEKLY_NEW)
        self.assertNotIn("w/seen", names)
        self.assertNotIn("d/one", names)
        self.assertIn("w/n19", names)  # 按周增星排序

    def test_rerun_same_day_is_idempotent(self):
        self.rec("2026-12-10", "a/x")
        items, _ = digest.classify_items([repo("a/x")], [], self.hist, "2026-12-10")
        self.assertEqual(items[0]["status"], "new")


class ReleaseFilterTests(unittest.TestCase):
    def rel(self, tag, pre=False, day="2026-12-10"):
        return {"tag_name": tag, "prerelease": pre, "draft": False,
                "published_at": f"{day}T00:00:00Z", "html_url": "u"}

    def test_skips_prerelease_and_unstable_tags(self):
        rels = [self.rel(t) for t in ["v1.0.0", "v1.1.0-nightly.1", "rust-v0.9.0-alpha.2",
                                       "v2.0.0-rc.1", "v0.74.0-preview.0", "v3.0.0-beta.1"]]
        rels.append(self.rel("v1.0.1", pre=True))
        self.assertEqual([r["tag_name"] for r in digest.stable_releases(rels)], ["v1.0.0"])

    def test_tag_regex_and_package_names_with_dev_substring(self):
        rels = [self.rel("deepagents==0.7.49"), self.rel("deepagents-code==0.2.20"),
                self.rel("langchain-quickjs==0.4.1")]
        got = digest.stable_releases(rels, r"^deepagents==")
        self.assertEqual([r["tag_name"] for r in got], ["deepagents==0.7.49"])


class CardTests(unittest.TestCase):
    def item(self, name, status, cat="coding", source="daily", days=1):
        return {"repo": repo(name), "status": status, "source": source, "rank": 1, "days": days,
                "last_seen": "2026-11-01", "tags": ["🆕 新项目"],
                "analysis": {"category": cat, "description": "描述 <b>", "highlight": "亮点"}}

    def test_sections_and_escaping(self):
        items = [self.item("a/new", "new"), self.item("a/w", "new", "agent", "weekly"),
                 self.item("a/ret", "returning"), self.item("a/c", "continuing", days=5)]
        updates = [{"repo": "o/r", "tags": ["v2"], "url": "u", "summary": "大更新", "major": True},
                   {"repo": "o/s", "tags": ["v1"], "url": "u", "summary": "", "major": False}]
        card = digest.build_card("2026-12-10", items, False, updates, "m", 15)
        text = digest.card_to_text(card)
        for s in ["🔔 关注项目更新", "🔥", "其他发版", "🆕 新上榜", "🤖 AI 应用", "🧩 AI 编程工具",
                  "📅 来自周榜", "↩️ 回榜", "上次在榜 11-01", "🔁 持续在榜", "第 5 天", "12-10"]:
            self.assertIn(s, text)
        self.assertNotIn("<b>", text)
        # 分类顺序：agent 在 coding 之前
        self.assertLess(text.index("🤖 AI 应用"), text.index("🧩 AI 编程工具"))
        json.dumps(card)

    def test_compact_drops_highlights(self):
        card = digest.build_card("2026-12-10", [self.item("a/n", "new")], False, [], "m", 1,
                                 compact=True)
        self.assertNotIn("💡", digest.card_to_text(card))

    def test_empty_day(self):
        card = digest.build_card("2026-12-10", [self.item("a/c", "continuing")], True, [], "m", 1)
        text = digest.card_to_text(card)
        self.assertIn("没有新面孔", text)
        self.assertIn("可能没有更新", text)


class TagTests(unittest.TestCase):
    def test_age_and_release_tags(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        tags = digest.make_tags({"created_at": "2023-01-01T00:00:00Z"},
                                [{"tag_name": "v9", "published_at": "2026-12-08T00:00:00Z"}], now)
        self.assertEqual(tags, ["🕰 3 年老项目", "🚀 2 天前发布 v9"])
        self.assertEqual(digest.make_tags({"created_at": "2026-12-01T00:00:00Z"}, [], now),
                         ["🆕 新项目"])

    def test_parse_json_with_fences(self):
        self.assertEqual(digest.parse_json('```json\n{"a": 1}\n```'), {"a": 1})


if __name__ == "__main__":
    unittest.main()
