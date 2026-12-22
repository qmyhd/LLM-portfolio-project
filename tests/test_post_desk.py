"""The Discord post desk tool (.claude/skills/discord-posts). All text here is invented."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".claude/skills/discord-posts/scripts/desk.py"
spec = importlib.util.spec_from_file_location("post_desk", SCRIPT)
desk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desk)

KIT = """title: Test day
file: test-all-2099-01-05

=== market-news | Example beats
note: The paste had the wrong revenue.
---
### $EXMP earnings
- Revenue $4.2B vs $4.0B expected.

Good quarter, but priced in.

=== trading-picks | Levels
---
### $EXMP levels
Support is $80 and resistance is $95.
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(desk, "home", lambda: tmp_path)
    monkeypatch.setattr(desk, "OUT", tmp_path / "out")
    return tmp_path


def write(folder, text=KIT):
    f = folder / "kit.txt"
    f.write_text(text, encoding="utf-8")
    return f


def keys(text):
    return {h[0] for h in desk.hits(text)}


def test_parse_kit(folder):
    kit = desk.parse_kit(write(folder))
    assert kit["date"] == "2099-01-05"
    assert [m["channel"] for m in kit["messages"]] == ["market-news", "trading-picks"]
    assert kit["messages"][0]["text"].startswith("### $EXMP earnings")
    assert kit["messages"][0]["text"].endswith("priced in.")


def test_build_keeps_notes_out_of_the_copied_text(folder):
    desk.cmd_build(type("A", (), {"kit": str(write(folder))}))
    page = (folder / "out" / "test-all-2099-01-05.html").read_text(encoding="utf-8")
    pre = page.split('<pre id="market-news-1">')[1].split("</pre>")[0]
    assert "wrong revenue" in page and "wrong revenue" not in pre
    assert len(desk.drafts()) == 2


def test_over_the_limit_is_not_built(folder):
    with pytest.raises(SystemExit):
        desk.cmd_build(type("A", (), {"kit": str(write(folder, KIT + "x" * 2001))}))
    assert not (folder / "out").exists()


@pytest.mark.parametrize(
    "text,key",
    [
        ("$EXMP is $88 at 2:15 p.m. ET.", "clock"),
        ("$EXMP $88.10 (-6.4%)", "daymove"),
        ("**My take:** priced in.", "mytake"),
        ("**Why it matters:** rates.", "label"),
        ("- Source: the release", "check"),
        ("I couldn't confirm the launch.", "meta"),
        ("The daily chart (image) shows a range.", "image"),
        ("- Alex: long over $90\n- Alex: stop at $85", "prefix"),
    ],
)
def test_lint_catches(text, key):
    assert key in keys(text)


def test_lint_leaves_good_posts_alone():
    assert not keys("### $EXMP levels\n- SPY: support is $700.\n- QQQ: support is $650.\n\nPersonally, would wait for $80.")
    assert not keys("- Alex: long over $90\n- Sam: short under $85")


def test_match_and_compare():
    ds = [{"date": "2099-01-05", "text": "### Example earnings\n- Revenue was $4.2B against $4.0B expected.\n**Price, 2:15 p.m. ET:** $88.10"}]
    post = {"t": "2099-01-05 18:00", "content": "### Example earnings\n- Revenue was $4.2B against $4.0B expected.\nWould wait for $80 (sus guide)"}
    other = {"t": "2099-01-05 18:00", "content": "Something else entirely about rates and the dollar today"}
    assert desk.match([post, other], ds) == {0: [post]}
    c = desk.compare(ds[0]["text"], post["content"])
    assert c["cut"] == ["**Price, 2:15 p.m. ET:** $88.10"]
    assert c["added"] == ["Would wait for $80 (sus guide)"]
    assert c["edited"] == []


def test_a_post_cannot_come_from_a_later_draft():
    ds = [{"date": "2099-01-06", "text": "Revenue was $4.2B against $4.0B expected."}]
    assert desk.match([{"t": "2099-01-05 18:00", "content": ds[0]["text"]}], ds) == {}


def test_rows_from_connector_result():
    wrapped = '{"result": "Data below.\\n<untrusted>\\n[{\\"message_id\\":\\"1\\",\\"content\\":\\"a }] b\\"}]\\n</untrusted>"}'
    assert desk.rows_from(wrapped)[0]["content"] == "a }] b"
    assert desk.rows_from("no rows here") == []
