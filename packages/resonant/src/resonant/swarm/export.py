"""What a finished swarm publishes (PER-394), built by code. Pure.

- :func:`board_md`: ``board.md``, every post of the swarm's board (id, time, author, kind,
  reply-to, body), oldest first. Bodies are quoted, so a post can't add a heading of its own.
- :func:`index_row`: the swarm's one line in ``swarms/INDEX.md``, in the format that file
  documents (``| YYYY-MM-DD | slug | goal | arch | status | [link](folder/) |``).
- :func:`markdown_html` and :func:`page_html`: ``index.html``, one self-contained page with two
  tabs (Takeaways and Board) rendered from the Markdown. Everything the swarm wrote is escaped;
  the tabs are CSS only, the page loads nothing (a ``Content-Security-Policy`` with no
  script or remote source) and a link is kept only when it is ``http(s)`` or relative.
- :func:`readme_md`: the swarm folder's ``README.md``: goal, architecture, caps and what was
  used, members, outcome (the sections ``infra/results/validate.py`` checks for).
- :func:`fallback_takeaways`: ``takeaways.md`` when no synthesis wrote one (cancelled, out of
  budget, or it failed).
- :func:`report_text`: the one text the swarm's thread gets at the end.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from resonant.store.runs import Run
from resonant.store.swarms import Post, Swarm
from resonant.swarm import prompts
from resonant.swarm.args import fmt_minutes, fmt_tokens
from resonant.swarm.verify import Verdict, claim_line, flat, headline_section, said

INDEX_FILE = "swarms/INDEX.md"
GOAL_ROW_MAX = 120
SUMMARY_MAX = 300


def board_md(code: str, goal: str, posts: Sequence[Post], tz: ZoneInfo) -> str:
    """``board.md``: every post, oldest first."""
    lines = [
        f"# Board of {code}",
        "",
        f"Goal: {flat(goal, prompts.GOAL_MAX)}",
        "",
        f"Every post on the swarm's board, oldest first ({len(posts)} "
        f"post{'' if len(posts) == 1 else 's'}).",
    ]
    if not posts:
        lines += ["", "Nobody posted."]
    for p in posts:
        when = p.created_at.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
        head = f"## #{p.id} · {when} · {p.run_code} · {p.kind}"
        if p.reply_to is not None:
            head += f" · reply to #{p.reply_to}"
        body = p.body.replace("\r\n", "\n").replace("\r", "\n").strip() or "(empty)"
        lines += ["", head, "", *[f"> {x}" if x else ">" for x in body.split("\n")]]
    return "\n".join(lines) + "\n"


def index_row(swarm: Swarm, status: str) -> str:
    """The swarm's INDEX line (no newline). ``status``: ``done`` or ``stopped``."""
    date = swarm.slug[:10]
    short = re.sub(r"[^a-z0-9-]+", "-", swarm.slug[11:].lower()).strip("-") or "swarm"
    goal = flat(swarm.goal, GOAL_ROW_MAX).replace("|", "/") or "research"
    link = f"[{swarm.slug}]({swarm.slug}/)"
    return f"| {date} | {short} | {goal} | {swarm.arch} | {status} | {link} |"


def add_row(index: str, row: str) -> str:
    """``index`` with ``row`` appended as its last line (a missing final newline added)."""
    if index and not index.endswith("\n"):
        index += "\n"
    return f"{index}{row}\n"


# --- Markdown to HTML (the subset the swarm's files use) ------------------------------------

_LINK = re.compile(r"\[([^\]\n]{1,300})\]\(([^)\s]{1,500})\)")
_CODE = re.compile(r"`([^`\n]{1,500})`")
_BOLD = re.compile(r"\*\*([^*\n]{1,500})\*\*")
_EM = re.compile(r"(?<![\w*])\*([^*\n]{1,500})\*(?![\w*])")
_SAFE_URL = re.compile(r"(?:https?://[^\s\"'<>]+|[A-Za-z0-9_./#-][^\s\"'<>:]*)")
_LIST = re.compile(r"^\s*(?:[-*+]|(\d{1,3})[.)])\s+(.*)$")
_HEAD = re.compile(r"^(#{1,6})\s+(.*)$")
_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def _inline(text: str) -> str:
    """One line of Markdown as HTML: escaped first, then code, links, bold and italics."""
    codes: list[str] = []

    def keep(m: re.Match[str]) -> str:
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\0{len(codes) - 1}\0"

    text = _CODE.sub(keep, text)
    links: list[str] = []

    def link(m: re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        if not _SAFE_URL.fullmatch(url):
            return m.group(0)
        links.append(f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">'
                     f"{html.escape(label)}</a>")  # fmt: skip
        return f"\1{len(links) - 1}\1"

    text = html.escape(_LINK.sub(link, text), quote=False)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _EM.sub(r"<em>\1</em>", text)
    text = re.sub("\1(\\d+)\1", lambda m: links[int(m.group(1))], text)
    return re.sub("\0(\\d+)\0", lambda m: codes[int(m.group(1))], text)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def markdown_html(md: str) -> str:
    """The Markdown the swarm writes (headings, paragraphs, lists, quotes, fenced code and
    tables) as HTML. Anything else is a paragraph; nothing is ever passed through raw."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    para: list[str] = []
    i = 0

    def flush() -> None:
        if para:
            out.append("<p>" + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            flush()
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            out.append("<pre><code>" + html.escape("\n".join(body)) + "</code></pre>")
            i += 1
            continue
        if not line.strip():
            flush()
        elif m := _HEAD.match(line):
            flush()
            n = len(m.group(1))
            out.append(f"<h{n}>{_inline(m.group(2).strip())}</h{n}>")
        elif line.lstrip().startswith(">"):
            flush()
            quoted: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                quoted.append(lines[i].lstrip()[1:].removeprefix(" "))
                i += 1
            out.append("<blockquote>" + "<br>".join(_inline(x) for x in quoted)
                       + "</blockquote>")  # fmt: skip
            continue
        elif first := _LIST.match(line):
            flush()
            ordered = bool(first.group(1))
            items: list[str] = []
            while i < len(lines) and (li := _LIST.match(lines[i])):
                items.append(f"<li>{_inline(li.group(2))}</li>")
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue
        elif line.lstrip().startswith("|") and i + 1 < len(lines) and _RULE.match(lines[i + 1]):
            flush()
            head = "".join(f"<th>{_inline(c)}</th>" for c in _cells(line))
            rows: list[str] = []
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in _cells(lines[i]))
                            + "</tr>")  # fmt: skip
                i += 1
            out.append(f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody>"
                       "</table>")  # fmt: skip
            continue
        else:
            para.append(line.strip())
        i += 1
    flush()
    return "\n".join(out)


_STYLE = """
:root{--bg:#fbfaf7;--fg:#1d1c1a;--muted:#6b675f;--line:#e3dfd6;--accent:#8a4b2a}
@media (prefers-color-scheme:dark){:root{--bg:#171614;--fg:#ece9e3;--muted:#a39e94;
--line:#34312c;--accent:#e0a47c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:17px/1.6 Georgia,"Iowan Old Style",serif}
main{max-width:46rem;margin:0 auto;padding:2rem 1rem 4rem}
h1,h2,h3{line-height:1.25}h1{font-size:1.9rem}h2{font-size:1.3rem;margin-top:2rem}
.meta{color:var(--muted);font:14px/1.4 system-ui,sans-serif}
.tabs>input{position:absolute;opacity:0}
.tabs>label{display:inline-block;padding:.4rem .9rem;margin-right:.3rem;cursor:pointer;
font:15px system-ui,sans-serif;border-bottom:2px solid transparent;color:var(--muted)}
.tabs>input:checked+label{border-color:var(--accent);color:var(--fg)}
.tabs>input:focus-visible+label{outline:2px solid var(--accent)}
.panel{display:none;border-top:1px solid var(--line);padding-top:1rem}
#t1:checked~#p1,#t2:checked~#p2{display:block}
blockquote{margin:.5rem 0 1rem;padding:.1rem 1rem;border-left:3px solid var(--line)}
pre{overflow:auto;padding:.8rem;border:1px solid var(--line);font-size:14px}
code{font-family:ui-monospace,Menlo,monospace;font-size:.9em}
table{border-collapse:collapse;display:block;overflow-x:auto}
th,td{border:1px solid var(--line);padding:.3rem .6rem;text-align:left}
a{color:var(--accent)}
"""


def page_html(title: str, subtitle: str, takeaways: str, board: str) -> str:
    """``index.html``: the two tabs, self-contained (module docstring)."""
    csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
        f"<title>{html.escape(title)}</title>\n<style>{_STYLE}</style>\n</head>\n<body>\n<main>\n"
        f'<h1>{html.escape(title)}</h1>\n<p class="meta">{html.escape(subtitle)}</p>\n'
        '<div class="tabs">\n<input type="radio" name="tab" id="t1" checked>'
        '<label for="t1">Takeaways</label>\n<input type="radio" name="tab" id="t2">'
        '<label for="t2">Board</label>\n'
        f'<section class="panel" id="p1">\n{markdown_html(takeaways)}\n</section>\n'
        f'<section class="panel" id="p2">\n{markdown_html(board)}\n</section>\n'
        "</div>\n</main>\n</body>\n</html>\n"
    )


# --- README, fallback takeaways, report -----------------------------------------------------


@dataclass(frozen=True)
class Used:
    seconds: float
    tokens: int
    usd: float


def used_text(used: Used) -> str:
    return f"{fmt_minutes(used.seconds / 60)}, {fmt_tokens(used.tokens)} tokens, ${used.usd:.2f}"


def _role(run: Run) -> str:
    return {"sublead": "sub-lead"}.get(run.role or "", run.role or "member")


def readme_md(
    swarm: Swarm,
    members: Sequence[Run],
    used: Used,
    tz: ZoneInfo,
    *,
    outcome: str,
    stop: str,
) -> str:
    """The swarm folder's ``README.md``."""
    caps = prompts.caps_text(swarm.max_seconds, swarm.stop_at, swarm.max_tokens, swarm.max_usd, tz)
    start = swarm.started_at or swarm.created_at
    rows = [
        f"| {m.code} | {_role(m)} | {m.model or 'default'} | {m.status.replace('_', ' ')} | "
        f"{flat(m.summary or m.last_note or '', SUMMARY_MAX).replace('|', '/') or '-'} |"
        for m in members
    ]
    return "\n".join([
        f"# {swarm.slug}",
        "",
        f"Research swarm {swarm.code}, started {stamp(start, tz)}.",
        "",
        "## Goal",
        "",
        flat(swarm.goal, prompts.GOAL_MAX),
        "",
        "## Architecture",
        "",
        f"{swarm.arch}, {swarm.max_agents} agent{'' if swarm.max_agents == 1 else 's'} "
        f"(explorers on {swarm.explorer_model or 'the default model'}, lead model "
        f"{swarm.lead_model or 'the default model'}).",
        "",
        "## Caps",
        "",
        f"- Caps: {caps}",
        f"- Used: {used_text(used)}",
        f"- Stopped: {stop}",
        "",
        "## Members",
        "",
        "| agent | role | model | status | summary |",
        "|-------|------|-------|--------|---------|",
        *rows,
        "",
        "## Outcome",
        "",
        outcome or "See takeaways.md.",
        "",
        "Files: `takeaways.md` (what was found, each claim tagged by its rerun), "
        "`verification.json`, `board.md`, `index.html` (both as one page), `experiments/`, "
        "`results/`.",
    ]) + "\n"  # fmt: skip


def outcome_of(takeaways: str) -> str:
    """The first paragraph of ``takeaways.md`` after its title (the README's outcome)."""
    para: list[str] = []
    for line in takeaways.splitlines():
        if line.startswith("#"):
            if para:
                break
            continue
        if not line.strip():
            if para:
                break
            continue
        para.append(line.strip())
    return flat(" ".join(para), 600)


def fallback_takeaways(
    swarm: Swarm,
    verdicts: Sequence[Verdict],
    members: Sequence[Run],
    *,
    why: str,
    skipped: str | None,
) -> str:
    """``takeaways.md`` with no synthesis (``why``): the goal, the headline claims as they
    stand, and what each member last said."""
    said = [
        f"- {m.code} ({_role(m)}): {flat(m.summary or m.last_note or '', SUMMARY_MAX)}"
        for m in members
        if (m.summary or m.last_note) and m.role not in ("verifier", "synthesis")
    ]
    findings = [f"- {claim_line(v)}" for v in verdicts] or ["- No results records were written."]
    return "\n".join([
        f"# Takeaways of {swarm.code}",
        "",
        f"No synthesis was written: {why}. These are the swarm's headline results records and "
        "what its members last said, as they stand.",
        "",
        "## Goal",
        "",
        flat(swarm.goal, prompts.GOAL_MAX),
        "",
        headline_section(verdicts, skipped).rstrip(),
        "",
        "## Findings",
        "",
        *findings,
        "",
        "## What was tried",
        "",
        *(said or ["- Nothing was reported."]),
    ]) + "\n"  # fmt: skip


STOP_WORDS = {
    **prompts.STOP_WORDS,
    "cancelled": "it was cancelled",
}


@dataclass(frozen=True)
class Links:
    folder: str | None = None
    page: str | None = None
    infra_pr: str | None = None
    artifacts: Sequence[tuple[str, str]] = ()  # (what, url)
    artifacts_skipped: str | None = None


def report_text(
    swarm: Swarm,
    *,
    stop: str | None,
    agents: int,
    used: Used,
    top: Sequence[str],
    links: Links,
    notes: Sequence[str],
    lead: Sequence[str] = (),
) -> str:
    """The swarm's one end text: how it stopped and what it used, its three strongest
    takeaways, where everything is, and what didn't happen. ``lead`` (PER-395: a tournament's
    winner) comes right after the first line."""
    reason = STOP_WORDS.get(stop or "", stop or "done")
    state = "stopped" if stop == "cancelled" else "done"
    lines = [
        f"{swarm.code} {state} ({reason}): {agents} agent{'' if agents == 1 else 's'}, "
        f"{used_text(used)}."
    ]
    lines += [said(x, 300) for x in lead]
    if top:
        lines.append("Takeaways:")
        lines += [f"{n}. {said(t, 220)}" for n, t in enumerate(top, 1)]
    if links.folder:
        lines.append(f"Repo: {links.folder}")
    if links.page:
        lines.append(f"Page: {links.page}")
    if links.infra_pr:
        lines.append(f"Infra PR: {links.infra_pr}")
    if links.artifacts:
        lines.append("Artifacts: " + ", ".join(f"{w} {u}" for w, u in links.artifacts))
    elif links.artifacts_skipped:
        lines.append(f"Artifacts skipped: {links.artifacts_skipped}.")
    lines += [said(n, 300) for n in notes]
    return "\n".join(lines)


def stamp(now: datetime, tz: ZoneInfo) -> str:
    return now.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
