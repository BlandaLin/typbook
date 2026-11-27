import json

import pytest

from typbook.domain.models import CleanAuditRecord
from typbook.translator.postclean import postclean


def test_protect_before_rewriting_and_replay_audit():
    text = (
        '他  说:"看「内文」"... 然 后(离开);是吗?! '
        "数值 -3.14 与 +3.14，1907–1912，Lenin's Political Science Quarterly "
        "https://example.com/a.b?x=1，editor+zh@example.org [^a.2] [注 12] ¹。"
    )
    cleaned, events = postclean(text, book_id="b", paragraph_id="p7", page=4, stage="draft")
    assert cleaned.startswith("他说：“看‘内文’”…… 然后（离开）；是吗？！")
    for protected in [
        "-3.14",
        "+3.14",
        "1907–1912",
        "Lenin's Political Science Quarterly",
        "https://example.com/a.b?x=1",
        "editor+zh@example.org",
        "[^a.2]",
        "[注 12]",
        "¹",
    ]:
        assert protected in cleaned
    assert [r.rule for r in events] == ["ellipsis", "punctuation", "quotes", "han_spaces"]
    previous = text
    for event in events:
        assert isinstance(event, CleanAuditRecord)
        assert event.before_text == previous and event.before_text != event.after_text
        assert json.loads(event.evidence_json) == {"paragraph_id": "p7", "stage": "draft"}
        assert (event.book_id, event.page) == ("b", 4)
        previous = event.after_text
    assert previous == cleaned
    assert postclean(cleaned) == (cleaned, [])


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("中 see https://example.com/a?x=1!文", "中 see https://example.com/a?x=1!文"),
        ("中文(Political Science Quarterly)", "中文（Political Science Quarterly）"),
        ("中......文...末", "中……文……末"),
        ("他说\"外层'内层'结束\"。", "他说“外层‘内层’结束”。"),
        ("Western text: can't, really... (yes!)", "Western text: can't, really... (yes!)"),
        ("中，See A, B; C! 完。", "中，See A, B; C！ 完。"),
        ("源(https://example.com/a(b))见注[1]。", "源（https://example.com/a(b)）见注[1]。"),
        (
            "他说:原文。[^12]之后，短注。[^*]旁注。[^†][^‡][^§]",
            "他说：原文。[^12]之后，短注。[^*]旁注。[^†][^‡][^§]",
        ),
        ("原\ufdd00\ufdd1文 A. B 汉 字", "原\ufdd00\ufdd1文 A. B 汉字"),
    ],
)
def test_context_and_placeholder_collisions(source, expected):
    assert postclean(source)[0] == expected
