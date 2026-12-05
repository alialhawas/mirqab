import copy
import hashlib
import re
from html import unescape
from html.parser import HTMLParser
from importlib import resources

import pytest
from client_fixtures import full_review, statistics_review, stopped_review

from mirqab import report_deck as D
from mirqab.models import LlmExplanations, OtherUser
from mirqab.report_deck import (
    axis_max,
    axis_ticks,
    bar_width,
    deck_filename,
    funnel_bar,
    render_deck,
    write_deck,
)

TEMPLATE_SHA256 = "fd1aaf954d31ded78db2587eacca24c65f6cf519ade88b2af805cb978d7524a3"
HOSTILE = "</text><script>alert(1)</script><img src=x onerror=alert(2)>"
SECTION = re.compile(r"<section ([^>]*)>(.*?)</section>", re.DOTALL)
SVG = re.compile(r'<svg class="dg"([^>]*)>(.*?)</svg>', re.DOTALL)
FORBIDDEN = ("fill=", "stroke=", "font-family=", "style=", "<marker")


@pytest.fixture(scope="module")
def full():
    return full_review()


def attr(attrs: str, name: str) -> str | None:
    match = re.search(rf'{name}="([^"]*)"', attrs)
    return unescape(match.group(1)) if match else None


def slides(page: str) -> list[tuple[str, str]]:
    main = page.split('<main class="deck"', 1)[1].split("</main>", 1)[0]
    return SECTION.findall(main)


def body_slides(found):
    return [(a, b) for a, b in found if "slide body" in a and "overview" not in a]


def assert_valid_deck(review) -> list[tuple[str, str]]:
    page = render_deck(review)
    found = slides(page)
    assert 3 <= len(found) <= D.MAX_SLIDES
    assert "slide cover active" in found[0][0] and "slide terminus" in found[-1][0]
    assert sum("active" in a for a, _ in found) == 1
    for attrs, _ in found:
        station = attr(attrs, "data-station")
        assert station and len(station) <= D.STATION_MAX
    lines = D.plan(review)
    assert [attr(a, "data-section") for a, _ in found if attr(a, "data-section")] == [name for name, _ in lines]
    assert attr(found[0][0], "data-section") == lines[0][0]
    for _, body in found:
        for head, inner in SVG.findall(body):
            for bad in FORBIDDEN:
                assert bad not in head + inner
            box = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)" width="([\d.]+)" height="([\d.]+)"', head)
            assert box and box.group(1) == box.group(3) and box.group(2) == box.group(4)
            assert inner.count('class="dg-here"') <= 1
    bodies = body_slides(found)
    with_svg = [("<svg" in b) for _, b in bodies]
    assert sum(with_svg) * 2 >= len(bodies)
    assert not any(not a and not b for a, b in zip(with_svg, with_svg[1:], strict=False))
    return found


def test_the_template_is_vendored_unchanged_and_ships_in_the_package():
    data = resources.files("mirqab").joinpath("templates", "slideify.html").read_bytes()
    assert hashlib.sha256(data).hexdigest() == TEMPLATE_SHA256


def test_only_the_slides_and_the_title_differ_from_the_template(full):
    template, page = D.template(), render_deck(full)
    for tag in ("style", "script"):
        pattern = re.compile(rf"<{tag}>.*?</{tag}>", re.DOTALL)
        assert pattern.findall(page) == pattern.findall(template)
    head_t, head_p = (x.split('<main class="deck"', 1)[0] for x in (template, page))
    assert re.sub(r"<title>[^<]*</title>", "", head_p) == re.sub(r"<title>[^<]*</title>", "", head_t)
    assert "<title>Mirqab review: shop · 2026-11-22</title>" in head_p
    assert page.split("</main>", 1)[1] == template.split("</main>", 1)[1]
    assert '<html lang="en" dir="ltr">' in page and "fonts.googleapis.com" in page


def test_the_full_review_deck_follows_the_slideify_rules(full):
    found = assert_valid_deck(full)
    stations = [attr(a, "data-station") for a, _ in found]
    assert stations[:3] == ["shop review", "Where the time goes", "The route"]
    assert stations[-1] == "Terminus"
    assert [name for name, _ in D.plan(full)] == ["The review", "Findings", "Indexes", "Next"]
    assert sum(1 for s in stations if re.match(r"\d+ ", s)) == len(full.findings)


def test_the_deck_points_to_the_full_report(full):
    page = render_deck(full)
    assert "mirqab-shop-2026-11-22-details.html" in page.replace("<wbr>", "")
    assert deck_filename(full) == "mirqab-shop-2026-11-22-slides.html"


def test_a_stopped_review_and_one_without_findings_still_make_a_short_valid_deck():
    found = assert_valid_deck(stopped_review())
    assert len(found) == 3
    assert "stopped" in found[0][1]
    empty = full_review()
    empty.findings, empty.other_users = [], []
    empty.hygiene = type(empty.hygiene)()
    found = assert_valid_deck(empty)
    assert [attr(a, "data-station") for a, _ in found] == ["shop review", "The route", "Terminus"]
    assert "No statement of shop crossed the review thresholds" in found[0][1]


def test_one_finding(full):
    review = copy.deepcopy(full)
    review.findings = review.findings[:1]
    found = assert_valid_deck(review)
    assert [name for name, _ in D.plan(review)][:2] == ["The review", "Findings"]
    assert "One statement takes" in found[1][1]


def test_more_findings_than_fit_go_into_one_table_slide(full):
    review = copy.deepcopy(full)
    many = []
    for i in range(25):
        f = copy.deepcopy(full.findings[i % len(full.findings)])
        f.rank = i + 1
        many.append(f)
    review.findings = many
    found = assert_valid_deck(review)
    assert len(found) == D.MAX_SLIDES
    names = [name for name, _ in D.plan(review)]
    assert names[1:3] == ["Findings 1–6", "Findings 7–12"] and len(names) <= 6
    table = next(b for a, b in found if attr(a, "data-station") == "More findings")
    assert "<table" in table and "more in the full report" in table
    chart = next(b for a, b in found if attr(a, "data-station") == "Where the time goes")
    assert f"{25 - D.BAR_ROWS + 1} more" in chart


def test_findings_without_an_estimate_draw_the_funnel_and_with_one_the_before_after(full):
    review = statistics_review()
    assert_valid_deck(review)
    patterns = {f.rank: D.finding_slide(review, f).pattern for f in review.findings}
    for f in review.findings:
        expected = "D9" if D.blocks_estimate(f) is not None else "D11"
        assert patterns[f.rank].startswith(expected)
    f = copy.deepcopy(full.findings[0])
    f.index_projection = f.option_projection = None
    if f.statistics is not None:
        f.statistics.projection = None
    assert D.finding_slide(full, f).pattern.startswith("D11")


def test_hostile_text_is_escaped_in_the_rail_and_inside_svg_text():
    review = full_review()
    f = review.findings[0]
    f.statement.caller = f"SELECT on {HOSTILE}"
    f.tables = [HOSTILE, "orders"]
    f.reason = HOSTILE
    f.headline = HOSTILE
    f.option = HOSTILE
    f.candidate_index = f"CREATE INDEX x ON {HOSTILE} (a)"
    review.database = HOSTILE
    review.source_name = HOSTILE
    review.hygiene.unused[0].index.name = HOSTILE
    review.hygiene.invalid[0].table_name = HOSTILE
    review.other_users = [OtherUser(HOSTILE, 3.0, 1.0, [], 0)]
    review.llm = LlmExplanations(model=HOSTILE, overview=HOSTILE)
    page = render_deck(review)
    assert_valid_deck(review)
    template = D.template()
    assert page.count("<script") == template.count("<script")
    assert "<img" not in page and "onerror=alert" not in page.replace("onerror=alert(2)&gt;", "")

    class Tags(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags, self.attrs = [], []

        def handle_starttag(self, tag, attrs):
            self.tags.append(tag)
            self.attrs += attrs

    tags = Tags()
    tags.feed(page)
    assert "img" not in tags.tags and tags.tags.count("script") == 1
    assert not any(k.startswith("on") for k, _ in tags.attrs)
    svgs = "".join(inner for _, body in slides(page) for _, inner in SVG.findall(body))
    assert "&lt;/text&gt;&lt;script&gt;" in svgs


def test_long_names_are_shortened_on_stations_and_in_full_in_the_note(full):
    review = copy.deepcopy(full)
    long = "ContactSocialIdentitiesWithAVeryLongName"
    review.findings[0].tables = [long, "Contacts"]
    found = assert_valid_deck(review)
    finding = next((a, b) for a, b in found if attr(a, "data-station").startswith("1 "))
    assert attr(finding[0], "data-station") == D.shorten(f"1 {long}", D.STATION_MAX)
    assert f"{long}, Contacts" in finding[1]
    chart = next(b for a, b in found if attr(a, "data-station") == "Where the time goes")
    assert long not in chart


@pytest.mark.parametrize(("value", "top"), [(5.03, 10), (1.7, 2), (0.45, 0.5), (2.2, 2.5), (31842, 50000),
                                            (4, 5), (1, 1), (0, 1)])
def test_axis_max_is_the_next_round_number(value, top):
    assert axis_max(value) == pytest.approx(top)


def test_bar_lengths_follow_the_patterns_formula():
    assert bar_width(1.70, 2.0, 760) == pytest.approx(646)
    assert bar_width(0.45, 2.0, 760) == pytest.approx(171)
    assert axis_ticks(2.0) == pytest.approx([0, 0.5, 1.0, 1.5, 2.0])
    assert axis_ticks(10) == pytest.approx([0, 2, 4, 6, 8, 10])
    assert funnel_bar(2000, 2000) == (260, 720, False)
    x, w, small = funnel_bar(62, 2000)
    assert (x, w, small) == (pytest.approx(608.84), pytest.approx(22.32), False)


def test_an_extreme_ratio_keeps_the_small_value_visible_and_labelled():
    x, w, small = funnel_bar(0.62, 31842)
    assert small and w == 6 and x == 617
    review = full_review()
    f = review.findings[0]
    f.statement.rows = f.statement.calls * 0.62
    f.statement.shared_blks_hit = f.statement.calls * 31842
    f.statement.shared_blks_read = 0
    f.index_projection = f.option_projection = None
    if f.statistics is not None:
        f.statistics.projection = None
    body = D.finding_slide(review, f).body
    assert ">0.62</text>" in body and "smallest visible width" in body


def test_write_deck(tmp_path, full):
    path = write_deck(full, tmp_path / "out" / deck_filename(full))
    assert path.read_text(encoding="utf-8") == render_deck(full)
