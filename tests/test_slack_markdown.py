"""PER-362: Slack messages render Markdown.

Replies and room posts go as a ``markdown`` block with a plain ``text`` fallback; approval
prompts, their edits and a block-error retry go through ``blocks.to_mrkdwn``. Golden tests per
converter rule, then mixed reply shapes, then the channel's payloads over the fake Slack API.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from test_slack_channel import BOB, World, make, submitter

from resonant.gateway.channel import ApprovalPrompt
from resonant.gateway.slack import blocks
from resonant.gateway.slack.blocks import fallback, format_markdown, format_text, to_mrkdwn
from resonant.gateway.slack.channel import split_markdown
from resonant.gateway.slack.client import SlackCallError
from resonant.gateway.slack.fixtures import check_blocks
from resonant.store.db import utcnow

LINK_BASE = "https://dash.example.com"


@pytest.fixture
async def w(db: sqlite3.Connection) -> AsyncIterator[World]:
    world = make(db, link_base=LINK_BASE)
    await world.slack.start(submitter(world))
    yield world
    await world.slack.stop()


# --- to_mrkdwn: one golden per rule ------------------------------------------------------------


@pytest.mark.parametrize(
    ("md", "mrkdwn"),
    [
        ("**bold** and __bold__", "*bold* and *bold*"),
        ("*italic* and _italic_", "_italic_ and _italic_"),
        ("~~gone~~", "~gone~"),
        ("see [the docs](https://example.com/a?b=1&c=2)",
         "see <https://example.com/a?b=1&amp;c=2|the docs>"),
        ("[**bold** label](https://example.com)", "<https://example.com|bold label>"),
        ("[a|b](https://example.com)", "<https://example.com|a/b>"),
        ("[wiki](https://en.example.org/Foo_(bar))", "<https://en.example.org/Foo_(bar)|wiki>"),
        ("# Status", "*Status*"),
        ("### **Deploy** done ###", "*Deploy done*"),
        ("- one\n* two\n+ three", "• one\n• two\n• three"),
        ("- top\n  - nested\n    - deeper", "• top\n  • nested\n    • deeper"),
        ("1. first\n2. second", "1. first\n2. second"),
        ("> quoted **fact**", "> quoted *fact*"),
        ("---", "———"),
        ("a `**code** <x>` b", "a `**code** &lt;x&gt;` b"),
        ("```python\nif a < b and **c**:\n```", "```\nif a &lt; b and **c**:\n```"),
        ("```\nnever closed", "```\nnever closed\n```"),
        ("1 < 2 & 3 > 2", "1 &lt; 2 &amp; 3 &gt; 2"),
        ("hi <@U123> in <#C123|general> <!here> <https://example.com|ok>",
         "hi <@U123> in <#C123|general> <!here> <https://example.com|ok>"),
        ("**[R12](https://d.example/#/runs/R12)** passed",
         "*<https://d.example/#/runs/R12|R12>* passed"),
        ("scope=*, action=* and 2 * 3 * 4", "scope=*, action=* and 2 * 3 * 4"),
        ("snake_case_name stays", "snake_case_name stays"),
        ("***both*** and *[x](https://e.example)*", "*_both_* and _<https://e.example|x>_"),
        ("# Title with [l](https://u.example) and **b**",
         "*Title with <https://u.example|l> and b*"),
        ("[x](https://a.example/a|b)", "<https://a.example/a%7Cb|x>"),
        ("<!-- c --> <#not a channel>", "&lt;!-- c --&gt; &lt;#not a channel&gt;"),
        ("| a | b |\n|---|--:|\n| **x** | 1 |\n| longer | 22 |",
         "```\na      | b\n-------+---\nx      | 1\nlonger | 22\n```"),
    ],
)  # fmt: skip
def test_to_mrkdwn_rule(md: str, mrkdwn: str) -> None:
    assert to_mrkdwn(md) == mrkdwn


# --- mixed reply shapes (as the brain writes them; neutral names) -----------------------------

STATUS_REPLY = """**R12 is green.** CI passed on https://github.com/acme/app/pull/164.

- **Tests:** 312 passed
- **Review:** LGTM from bob
- Next: merge when alice says go"""

STATUS_MRKDWN = """*<https://dash.example.com#/runs/R12|R12> is green.* CI passed on \
<https://github.com/acme/app/pull/164|PR #164>.

• *Tests:* 312 passed
• *Review:* LGTM from bob
• Next: merge when alice says go"""

TABLE_REPLY = """## Orders this week

| Day | Orders |
|-----|-------:|
| Mon | **12** |
| Tue | 9 |

Up ~~5%~~ **8%** on last week. Details in [the sheet](https://example.com/s?id=1&tab=2)."""

TABLE_MRKDWN = """*Orders this week*

```
Day | Orders
----+-------
Mon | 12
Tue | 9
```

Up ~5%~ *8%* on last week. Details in <https://example.com/s?id=1&amp;tab=2|the sheet>."""

CODE_REPLY = """<@U2BOB> the deploy failed at the migration step:

```sql
ALTER TABLE orders ADD COLUMN note text; -- <fails>
```

1. Revert with `git revert abc123`
2. Rerun R7"""

CODE_MRKDWN = """<@U2BOB> the deploy failed at the migration step:

```
ALTER TABLE orders ADD COLUMN note text; -- &lt;fails&gt;
```

1. Revert with `git revert abc123`
2. Rerun <https://dash.example.com#/runs/R7|R7>"""


@pytest.mark.parametrize(
    ("md", "mrkdwn"),
    [(STATUS_REPLY, STATUS_MRKDWN), (TABLE_REPLY, TABLE_MRKDWN), (CODE_REPLY, CODE_MRKDWN)],
)
def test_mixed_replies(md: str, mrkdwn: str) -> None:
    assert format_text(md, LINK_BASE) == mrkdwn
    # no Markdown left that mrkdwn would show literally
    assert "**" not in format_text(md, LINK_BASE).replace("`**", "")


# --- format_markdown and the fallback --------------------------------------------------------


def test_format_markdown_links_prs_and_runs_but_not_code_or_links() -> None:
    md = (
        "R12 opened https://github.com/acme/app/pull/164; "
        "`R13 https://github.com/acme/app/pull/165` and [R14](https://x.example/R14) stay\n"
        "```\nR15\n```"
    )
    assert format_markdown(md, LINK_BASE) == (
        "[R12](https://dash.example.com#/runs/R12) opened "
        "[PR #164](https://github.com/acme/app/pull/164); "
        "`R13 https://github.com/acme/app/pull/165` and [R14](https://x.example/R14) stay\n"
        "```\nR15\n```"
    )
    assert format_markdown("R7 done") == "R7 done"  # no link_base: run codes stay plain


def test_fallback_strips_markdown_and_keeps_mentions() -> None:
    md = "# Done\n**R12** is *green*: [PR #3](https://x.example/3) for <@U2BOB> & co\n- `a < b`"
    assert fallback(md) == "Done\nR12 is green: PR #3 for <@U2BOB> &amp; co\n• a &lt; b"


def test_fallback_clips_without_cutting_a_token_or_entity() -> None:
    assert fallback("x" * 4000) == "x" * 2999 + "…"
    assert fallback("x" * 2995 + " <@U2BOB> tail") == "x" * 2995 + "…"
    assert fallback("x" * 2997 + "&&") == "x" * 2997 + "…"


# --- the fake checks blocks ------------------------------------------------------------------


def test_fake_checks_markdown_blocks() -> None:
    check_blocks("chat.postMessage", [{"type": "markdown", "text": "**hi**"}])
    for bad, error in [
        ([{"type": "markdown"}], "invalid_blocks"),
        ([{"type": "nope"}], "invalid_blocks"),
        ({"type": "markdown"}, "invalid_blocks_format"),
        ([{"type": "markdown", "text": "x" * 12_001}], "msg_blocks_too_long"),
    ]:
        with pytest.raises(SlackCallError, match=error):
            check_blocks("chat.update", bad)


# --- the channel ------------------------------------------------------------------------------


async def test_reply_is_a_markdown_block_with_a_plain_fallback(w: World) -> None:
    reply = (
        "**Shipped.** See [the notes](https://example.com/n) for <@U1ALICE>:\n\n"
        "- a\n- b\n\n| k | v |\n|---|---|\n| x | 1 |"
    )
    await w.slack.send("bob", reply)
    (post,) = w.web.posts
    assert post.blocks == [{"type": "markdown", "text": reply}]
    assert post.text == "Shipped. See the notes for <@U1ALICE>:\n\n• a\n• b\n\nk | v\n--+--\nx | 1"
    assert "**" not in post.text and "](" not in post.text
    assert (post.unfurl_links, post.unfurl_media) == (False, False)


async def test_room_post_is_a_markdown_block_and_never_unfurls(w: World) -> None:
    await w.slack.post_room("digest", "**3 orders** today, R12 green")
    (post,) = w.web.posts
    assert post.markdown == "**3 orders** today, [R12](https://dash.example.com#/runs/R12) green"
    assert post.text == "3 orders today, R12 green"
    assert (post.unfurl_links, post.unfurl_media) == (False, False)


async def test_caller_blocks_get_the_plain_fallback_and_stay_as_they_are(w: World) -> None:
    rich = [{"type": "header", "text": {"type": "plain_text", "text": "Daily"}}]
    await w.slack.post_room("digest", "**Daily**: 3 orders", blocks=rich)
    (post,) = w.web.posts
    assert post.blocks == rich and post.text == "Daily: 3 orders"
    assert post.unfurl_media is None  # caller blocks keep their old arguments


async def test_unthreaded_room_send_keeps_the_mention_token_in_the_block(
    db: sqlite3.Connection,
) -> None:
    world = make(db, unthreaded="room:digest")
    await world.slack.start(submitter(world))
    await world.slack.send("bob", "**done**")
    (post,) = world.web.posts
    assert post.markdown == f"<@{BOB}> **done**" and post.text == f"<@{BOB}> done"
    await world.slack.stop()


async def test_a_long_reply_splits_into_markdown_posts(w: World) -> None:
    para = "word " * 400
    await w.slack.send("bob", "\n\n".join([para.strip()] * 8))  # ~16,000 characters
    assert len(w.web.posts) == 2
    for post in w.web.posts:
        assert post.markdown is not None and len(post.markdown) <= blocks.MD_MAX
        assert len(post.text) <= blocks.FALLBACK_MAX


async def test_a_refused_markdown_block_posts_converted_mrkdwn(
    w: World, db: sqlite3.Connection
) -> None:
    w.web.fail("chat.postMessage", SlackCallError("chat.postMessage", "invalid_blocks"))
    ref = await w.slack.send("bob", "**R12** is green: [log](https://example.com/l?a=1&b=2)")
    (post,) = w.web.posts
    assert post.blocks is None
    assert (
        post.text
        == "*<https://dash.example.com#/runs/R12|R12>* is green: <https://example.com/l?a=1&amp;b=2|log>"
    )
    assert ref.ref.endswith(post.ts)
    # any other failure raises, with no retry
    w.web.fail("chat.postMessage", SlackCallError("chat.postMessage", "not_in_channel"))
    with pytest.raises(Exception, match="not_in_channel"):
        await w.slack.send("bob", "again")
    assert len(w.web.posts) == 1


async def test_approval_prompt_and_its_edit_render_through_the_converter(w: World) -> None:
    prompt = ApprovalPrompt(
        approval_id="ap-unknown",  # not in the store: the sweep edits it as expired
        code="K4",
        summary="merge **PR #164** in [acme/app](https://github.com/acme/app)",
        effect="write",
        level="L2",
        expires_at=utcnow() + timedelta(minutes=30),
    )
    await w.slack.request_approval("bob", prompt)
    (post,) = w.web.posts
    assert post.buttons and "**" not in post.text and "**" not in str(post.blocks)
    section = post.blocks[0]["text"]["text"] if post.blocks else ""
    assert (
        section == "[K4] merge *PR #164* in <https://github.com/acme/app|acme/app>? Reply yes / no"
    )
    assert (post.unfurl_links, post.unfurl_media) == (False, False)
    assert await w.slack.sweep_prompts() == 1
    (edit,) = w.web.updates
    assert "**" not in edit["text"] and "*PR #164*" in edit["text"]
    assert edit["blocks"][0]["text"]["text"] == section


def test_pathological_input_converts_fast() -> None:
    # a run of backticks once backtracked for tens of seconds
    for md in [
        "`" * 12_000, "*a" * 6_000, "**" * 6_000, "[a](" * 3_000, "_a " * 4_000,
        "[a" * 50_000, "*a " * 35_000, "**a " * 25_000, "# a" + " " * 60_000 + "b",
    ]:  # fmt: skip
        start = time.monotonic()
        to_mrkdwn(format_markdown(md, LINK_BASE))
        fallback(md)
        assert time.monotonic() - start < 2, md[:8]


def test_broadcast_pings_become_plain_text() -> None:
    md = "<!channel> <!everyone> <!subteam^S1|@devs> <!subteam^S2> but <!here> and <@U2BOB>"
    out = format_markdown(md)
    assert out == "@channel @everyone @devs @subteam but <!here> and <@U2BOB>"
    assert format_text(md) == out  # the mrkdwn path gets the same neutral text


def test_a_long_line_is_only_escaped() -> None:
    line = "x" * 5_000 + " **b** <x>"
    assert to_mrkdwn(line) == "x" * 5_000 + " **b** &lt;x&gt;"


def test_split_markdown_closes_and_reopens_a_fence() -> None:
    code = "\n".join(f"line {i:05d} " + "y" * 40 for i in range(400))  # ~21,000 characters
    parts = split_markdown(f"Here:\n\n```\n{code}\n```\n\nDone.")
    assert len(parts) == 2
    assert all(len(p) <= blocks.MD_MAX for p in parts)
    assert parts[0].endswith("\n``` (1/2)") and parts[1].startswith("```\n")
    for part in parts:
        body = part.rsplit(" (", 1)[0]
        assert sum(1 for ln in body.split("\n") if ln.startswith("```")) % 2 == 0
