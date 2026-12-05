import re
from html.parser import HTMLParser

import pytest
from client_fixtures import full_review, statistics_review, stopped_review
from fakes import demo_source

from mirqab.config import Config
from mirqab.models import LlmExplanations
from mirqab.pipeline import build_review
from mirqab.report_html import html_filename, render_html, write_html
from mirqab.state import StateStore

HOSTILE = "</pre><script>alert(1)</script><img src=x onerror=alert(2)>"


@pytest.fixture(scope="module")
def full():
    return full_review()


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[str] = []
        self.ids: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += attrs
        self.ids += [v for k, v in attrs if k == "id" and v]


def parsed(page: str) -> Tags:
    tags = Tags()
    tags.feed(page)
    return tags


def demo():
    return build_review(demo_source(), Config(), StateStore(":memory:"))


def test_hostile_text_is_escaped_everywhere():
    review = demo()
    f = review.findings[1]
    f.statement.query = f"SELECT 1 /* {HOSTILE} */"
    f.statement.caller = f"SELECT on {HOSTILE}"
    f.reason = HOSTILE
    f.candidate_index = f"CREATE INDEX x ON t (a) -- {HOSTILE}"
    review.database = HOSTILE
    review.hygiene.unused[0].index.name = HOSTILE
    review.llm = LlmExplanations(model=HOSTILE, overview=HOSTILE)
    page = render_html(review)
    tags = parsed(page)
    assert "script" not in tags.tags and "img" not in tags.tags
    assert not any(k.startswith("on") for k, _ in tags.attrs)
    assert "&lt;/pre&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script" not in page and "</pre><script>" not in page
    assert page.count("<pre") == page.count("</pre>")


def test_every_section_is_present_and_linked_from_the_contents(full):
    page = render_html(full)
    ids = parsed(page).ids
    for section in ("summary", "contents", "findings", "followups", "indexes", "details"):
        assert section in ids
    for f in full.findings:
        assert f"finding-{f.rank}" in ids and f'href="#finding-{f.rank}"' in page
    links = set(re.findall(r'href="#([^"]+)"', page))
    assert links <= set(ids)
    contents = page.split('id="contents"', 1)[1].split("</nav>", 1)[0]
    assert contents.index('href="#summary"') < contents.index('href="#findings"') < contents.index('href="#indexes"')
    assert page.index('id="summary"') < page.index('id="contents"') < page.index('id="findings"')


def test_a_finding_has_problem_numbers_sql_tests_ddl_and_saving(full):
    confirmed = next(f for f in full.findings if f.trial and f.trial.status == "confirmed")
    page = render_html(full)
    section = page.split(f'id="finding-{confirmed.rank}"', 1)[1].split("</section>", 1)[0]
    for heading in ("The numbers", "What is wrong", "Proposed change", "What the tests showed",
                    "Expected on production", "Statement"):
        assert f">{heading}<" in section
    assert '<pre class="ddl"><code>CREATE INDEX CONCURRENTLY' in section
    assert '<pre class="sql"><code>' in section
    assert "Blocks per call" in section and "Tested on staging" in section


def test_index_hygiene_is_tables(full):
    page = render_html(full)
    section = page.split('id="indexes"', 1)[1].split("</section>", 1)[0]
    h = full.hygiene
    expected = [f"Unused indexes ({len(h.unused)}", f"Duplicate indexes ({len(h.duplicates)})",
                f"Invalid indexes ({len(h.invalid)})", f"Foreign keys without an index ({len(h.fk_missing)})"]
    for heading in expected:
        assert f"<h3>{heading}" in section
    assert section.count("<table") >= len(expected)
    for ix in h.unused:
        assert ix.index.name.split("_")[0] in section


def test_drop_candidates_table_when_the_planner_checked_them():
    from test_hide_check import FakeHypopg, review_with

    review, _ = review_with(FakeHypopg())
    page = render_html(review)
    assert "<h3>Drop candidates checked by the production planner (" in page
    assert "safe to drop" in page


def test_the_page_is_self_contained_and_themed(full):
    for review in (full, statistics_review(), stopped_review()):
        page = render_html(review)
        assert page.startswith("<!doctype html>") and "<title>" in page
        tags = parsed(page)
        assert not {"script", "link", "iframe", "img", "object", "embed"} & set(tags.tags)
        for pattern in ("src=", 'href="http', "href='http", "url(", "@import", "//fonts.", "<base"):
            assert pattern not in page
        assert all(v is None or v.startswith("#") for k, v in tags.attrs if k == "href")
        assert "@media (prefers-color-scheme: dark)" in page and "@media print" in page
        assert '<meta name="viewport"' in page


def test_tables_scroll_on_small_screens(full):
    page = render_html(full)
    assert page.count('<div class="table-wrap">') == page.count("<table")
    assert re.search(r"\.table-wrap \{[^}]*overflow-x: auto", page)


def test_stopped_review_says_why():
    review = stopped_review()
    page = render_html(review)
    assert "Review stopped" in page and "pg_stat_statements" in page


def test_file_name_and_write(tmp_path, full):
    assert html_filename(full) == "mirqab-shop-2026-11-22-details.html"
    full_copy = full_review()
    full_copy.database = "my db/../x"
    assert html_filename(full_copy) == "mirqab-my-db-..-x-2026-11-22-details.html"
    path = write_html(full, tmp_path / "a" / "b.html")
    assert path.read_text(encoding="utf-8") == render_html(full)
