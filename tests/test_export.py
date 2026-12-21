"""Runs export.py against a local mock of the okdata API. No network, no real key."""
from __future__ import annotations

import csv
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
os.environ["NO_PROXY"] = "*"  # keep requests on this machine even with a system proxy

import export  # noqa: E402
from mock_okdata import TEST_KEY, MockOkdata, error, ok  # noqa: E402

PRICES = {"wechat_mp.search.accounts": "0.58", "wechat_mp.list.account_articles": "0.04", "wechat_mp.get.article": "0.02",
          "wechat_mp.metrics.article": "0.02"}


def article(i: int) -> dict:
    return {"id": f"a{i}", "url": f"https://mp.weixin.qq.com/s/a{i}", "type": "article", "title": f"第{i}篇：测试/标题",
            "text": f"摘要{i}", "published_at": f"2026-11-0{i}T08:00:00Z", "author": {"id": "gh_x", "name": "测试号"},
            "metrics": {"likes": i, "views": 100 * i}}


class ExportTest(unittest.TestCase):
    def setUp(self) -> None:
        pages = {None: ok("list", items=[article(1), article(2)], next_cursor="p2", amount="0.04"),
                 "p2": ok("list", items=[article(3)], amount="0.04")}
        self.api = MockOkdata({
            "/v1/wechat_mp/list/account_articles": lambda q: (200, pages[q.get("cursor")]),
            "/v1/wechat_mp/get/article": lambda q: (404, error("not_found")) if q["url"].endswith("a3")
            else (200, ok("get", item={"text": f"全文 {q['url']}"}, amount="0.02")),
            "/v1/wechat_mp/search/accounts": lambda q: (200, ok("search", items=[{"id": "gh_x", "name": "测试号"}], amount="0.058")),
            "/v1/wechat_mp/metrics/article": lambda q: (200, ok("metrics", item={
                "id": q["url"][-2:], "metrics": {"views": 5000, "likes": 50, "shares": 7, "comments": 3, "favorites": 9}, "ext": {"recommends": 12}}, amount="0.02")),
        }, prices=PRICES)
        export.API = self.api.url
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "out"

    def tearDown(self) -> None:
        self.api.close()
        self.tmp.cleanup()

    def run_export(self, *argv: str, key: str = TEST_KEY) -> tuple[int, str]:
        os.environ["OKDATA_API_KEY"] = key
        err = io.StringIO()
        with redirect_stderr(err):
            code = export.main(list(argv))
        return code, err.getvalue()

    def test_exports_markdown_and_index(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--pages", "3", "--out", str(self.out))
        self.assertEqual(code, 0, log)
        files = sorted(p.name for p in self.out.glob("*.md"))
        self.assertEqual(len(files), 3)
        first = (self.out / files[0]).read_text(encoding="utf-8")
        self.assertIn("全文 https://mp.weixin.qq.com/s/a1", first)
        self.assertNotIn("/", files[0])  # the slash in the title did not become a folder
        with (self.out / "index.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["likes"] for r in rows], ["1", "2", "3"])
        self.assertIn("全文没取到（not_found", log)  # a failed article is reported, not fatal
        self.assertIn("实际花费 $0.12", log)  # 2 list pages + 2 articles
        paid = self.api.paid()
        self.assertTrue(all(r["headers"]["authorization"] == f"Bearer {TEST_KEY}" for r in paid))
        self.assertEqual(len({r["headers"]["idempotency-key"] for r in paid}), len(paid))

    def test_full_text_does_not_repeat_the_title(self) -> None:
        post = {"title": "标题", "url": "https://mp.weixin.qq.com/s/a1", "author": {"id": "gh_x", "name": None}}
        md = export.to_markdown(post, "标题\n\n标题\n\n人民日报 2026-12-21\n\n正文", "gh_x")
        self.assertEqual(md.count("标题"), 2)  # front matter and heading only
        self.assertIn("# 标题\n\n人民日报 2026-12-21\n\n正文\n", md)
        self.assertIn('account: "gh_x"', md)  # the list left the name empty

    def test_metrics_reads_each_articles_numbers(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--pages", "3", "--no-full", "--metrics", "--out", str(self.out))
        self.assertEqual(code, 0, log)
        rows = list(csv.DictReader((self.out / "index.csv").read_text(encoding="utf-8-sig").splitlines()))
        self.assertEqual({(r["views"], r["likes"], r["recommends"], r["shares"], r["comments"], r["favorites"]) for r in rows},
                         {("5000", "50", "12", "7", "3", "9")})
        self.assertEqual(sum(r["path"] == "/v1/wechat_mp/metrics/article" for r in self.api.paid()), 3)

    def test_without_metrics_no_metrics_calls(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--pages", "3", "--no-full", "--out", str(self.out))
        self.assertEqual(code, 0, log)
        self.assertFalse(any(r["path"] == "/v1/wechat_mp/metrics/article" for r in self.api.paid()))

    def test_second_run_skips_saved_articles(self) -> None:
        self.run_export("--account", "gh_x", "--out", str(self.out))
        before = len([r for r in self.api.paid() if r["path"].endswith("/get/article")])
        code, log = self.run_export("--account", "gh_x", "--out", str(self.out))
        after = len([r for r in self.api.paid() if r["path"].endswith("/get/article")])
        self.assertEqual(code, 0)
        self.assertEqual(after - before, 1)  # only the one whose full text failed last time
        self.assertIn("跳过（已存在）", log)

    def test_dry_run_prints_cost_and_calls_nothing_paid(self) -> None:
        code, log = self.run_export("--name", "测试号", "--pages", "2", "--dry-run", key="")
        self.assertEqual(code, 0)
        self.assertIn("最多花 $1.06", log)  # 0.58 search + 2 x 0.04 + 20 x 0.02
        self.assertEqual(self.api.paid(), [])

    def test_prices_follow_a_renamed_endpoint(self) -> None:
        # The catalog lists the article list under a newer id; ours is kept in previousIds.
        self.api.prices = {k: v for k, v in PRICES.items() if k != "wechat_mp.list.account_articles"}
        self.api.prices["wechat_mp.list.account_articles_v2"] = "0.05"
        self.api.previous = {"wechat_mp.list.account_articles_v2": ["wechat_mp.list.account_articles"]}
        code, log = self.run_export("--account", "gh_x", "--pages", "2", "--no-full", "--dry-run", key="")
        self.assertEqual(code, 0)
        self.assertIn("最多花 $0.10", log)  # 2 x 0.05, not the built-in fallback

    def test_budget_blocks_big_runs(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--pages", "10", "--budget", "0.5", "--out", str(self.out))
        self.assertEqual(code, 3)
        self.assertIn("超过预算", log)
        self.assertEqual(self.api.paid(), [])

    def test_missing_key_points_to_sign_up(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--out", str(self.out), key="")
        self.assertEqual(code, 2)
        self.assertIn("src=gh-wechat-article-export", log)

    def test_search_by_name(self) -> None:
        code, log = self.run_export("--name", "测试号", "--pages", "1", "--no-full", "--out", str(self.out), "--budget", "2")
        self.assertEqual(code, 0, log)
        self.assertIn("--account gh_x", log)
        self.assertEqual(self.api.paid()[0]["query"]["query"], "测试号")

    def test_wrong_key_is_explained(self) -> None:
        code, log = self.run_export("--account", "gh_x", "--out", str(self.out), key="okd_wrong")
        self.assertEqual(code, 1)
        self.assertIn("unauthorized", log)
        self.assertIn("不扣费", log)


class HostileDataTest(unittest.TestCase):
    """Titles, dates and balances the script must not trust."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def serve(self, items: list, get=None) -> MockOkdata:
        api = MockOkdata({
            "/v1/wechat_mp/list/account_articles": lambda q: (200, ok("list", items=items, amount="0.04")),
            "/v1/wechat_mp/get/article": get or (lambda q: (200, ok("get", item={"text": "全文"}, amount="0.02"))),
            "/v1/wechat_mp/metrics/article": lambda q: (200, ok("metrics", item={"metrics": {"views": 5000}}, amount="0.02")),
        }, prices=PRICES)
        export.API = api.url
        self.addCleanup(api.close)
        return api

    def run_export(self, *argv: str) -> tuple:
        os.environ["OKDATA_API_KEY"] = TEST_KEY
        err = io.StringIO()
        with redirect_stderr(err):
            code = export.main(["--account", "gh_x", "--out", str(self.out), *argv])
        return code, err.getvalue()

    def test_dates_cannot_escape_the_output_folder(self) -> None:
        self.serve([{**article(1), "published_at": "../../escape"}, {**article(2), "published_at": 20261101}])
        code, log = self.run_export("--pages", "1")
        self.assertEqual(code, 0, log)
        written = sorted(p.name for p in self.out.iterdir())
        self.assertEqual(len([n for n in written if n.startswith("undated-")]), 2)
        self.assertFalse((Path(self.tmp.name) / "escape").exists())

    def test_same_day_same_title_do_not_collide(self) -> None:
        twin = {**article(1), "url": "https://mp.weixin.qq.com/s/other"}
        self.serve([article(1), twin])
        self.run_export("--pages", "1")
        self.assertEqual(len(list(self.out.glob("*.md"))), 2)

    def test_formula_like_titles_are_neutralised_in_the_index(self) -> None:
        self.serve([{**article(1), "title": "=HYPERLINK(\"http://x\")"}])
        self.run_export("--pages", "1")
        with (self.out / "index.csv").open(encoding="utf-8-sig") as f:
            self.assertTrue(next(csv.DictReader(f))["title"].startswith("'="))

    def test_budget_stop_still_writes_the_index_it_paid_for(self) -> None:
        # One page can hold far more than 10 articles; the run stops at the budget halfway down it.
        self.serve([article(i % 9 + 1) | {"id": f"a{i}", "url": f"https://mp.weixin.qq.com/s/a{i}", "title": f"第{i}篇"}
                    for i in range(25)])
        code, log = self.run_export("--pages", "1", "--no-full", "--metrics", "--budget", "0.5")
        self.assertEqual(code, 1)
        with (self.out / "index.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertGreater(len(rows), 10)
        self.assertEqual(rows[0]["views"], "5000")

    def test_empty_balance_stops_instead_of_writing_summaries(self) -> None:
        api = self.serve([article(1), article(2), article(3)], get=lambda q: (402, error("insufficient_balance", retry="after_fix")))
        code, log = self.run_export("--pages", "1")
        self.assertEqual(code, 1)
        self.assertIn("余额不够", log)
        self.assertEqual(len([r for r in api.paid() if r["path"].endswith("/get/article")]), 1)


class SlugTest(unittest.TestCase):
    def test_slug_keeps_chinese_and_drops_path_characters(self) -> None:
        self.assertEqual(export.slug('a/b:c*?"<>| 中文 标题'), "a-b-c-中文-标题")
        self.assertEqual(export.slug("..."), "untitled")


if __name__ == "__main__":
    unittest.main()
