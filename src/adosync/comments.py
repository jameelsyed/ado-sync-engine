"""Helpers for copying comments from a client org to Axia. One direction only: client to Axia."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from .mapping import render_template
from .models import Comment, parse_ts
from .timezones import get_zone

MARKER = re.compile(r"\[adosync (?P<tenant>[^\s\]]+) (?P<item>\d+):(?P<cid>\d+) v(?P<ver>\d+)\]")
# The header the earlier sync wrote, which carries the client item id and comment id:
# "This comment was automatically migrated from HMM-USA (Work Item #23691, Comment 22115024)<br>Original comment created by ..."
LEGACY_MARKER = re.compile(r"automatically migrated from (?P<tenant>\S+) \(Work Item #(?P<item>\d+), Comment (?P<cid>\d+)\)")
LEGACY_DATE = re.compile(r"Original comment created by (?P<author>.*?) at (?P<when>\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2})")
MENTION = re.compile(r"<a\b[^>]*data-vss-mention[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
DEFAULT_HEADER = "Copied from {tenant}, comment by {author} on {created}"


@dataclass
class CommentPlan:
    kind: str                       # add | update
    source: Comment
    html: str
    axia_comment_id: int | None = None


def plain(text: str) -> str:
    """Comparable form of a comment: no tags, no entities, single spaces, lower case."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split()).lower()


def clean_html(text: str) -> str:
    """@mentions become plain names (the people do not exist in the Axia org). Images and attachments are flagged."""
    out = MENTION.sub(lambda m: m.group(1), text or "")
    if re.search(r"<img\b|_apis/wit/attachments", out, re.IGNORECASE):
        out += "<p><i>(This comment contained an image or attachment that was not copied.)</i></p>"
    return out


def marker_text(tenant: str, item_id: int, comment: Comment) -> str:
    return f"[adosync {tenant} {item_id}:{comment.id} v{comment.version}]"


def legacy_date(created: str, timezone: str = "UTC") -> str:
    return parse_ts(created).astimezone(get_zone(timezone)).strftime("%m/%d/%Y %H:%M:%S") if created else ""


def build_comment_html(tenant: str, item_id: int, comment: Comment, header_template: str = "",
                       style: str = "adosync", timezone: str = "UTC") -> str:
    if style == "legacy":                      # exactly the earlier sync's header, so old and new copies look alike
        return (f"This comment was automatically migrated from {html.escape(tenant)} (Work Item #{item_id}, Comment {comment.id})"
                f"<br>Original comment created by {html.escape(comment.author or 'unknown')} at "
                f"{legacy_date(comment.created, timezone)}<br><br>" + clean_html(comment.text))
    created = parse_ts(comment.created).strftime("%Y-%m-%d %H:%M UTC") if comment.created else ""
    header = render_template(header_template or DEFAULT_HEADER, {
        "tenant": html.escape(tenant), "author": html.escape(comment.author or "unknown"),
        "created": created, "comment_id": str(comment.id)})
    marker = html.escape(marker_text(tenant, item_id, comment))
    return (f'<p><i>{header}</i> <span style="color:#888888;font-size:11px;">{marker}</span></p>'
            + clean_html(comment.text))


def legacy_copies(axia_comments: list[Comment], tenant: str, item_id: int) -> dict[int, Comment]:
    """Client comment id -> Axia comment, for copies made by the earlier sync (read from its header)."""
    found: dict[int, Comment] = {}
    for c in axia_comments:
        if c.is_deleted:
            continue
        m = LEGACY_MARKER.search(html.unescape(c.text or ""))
        if m and m.group("tenant") == tenant and int(m.group("item")) == item_id:
            found[int(m.group("cid"))] = c
    return found


def mirrored_copies(axia_comments: list[Comment], tenant: str, item_id: int) -> dict[int, tuple[Comment, int]]:
    """Client comment id -> (Axia comment, version copied), from our marker or the earlier sync's header."""
    found: dict[int, tuple[Comment, int]] = {cid: (c, 1) for cid, c in legacy_copies(axia_comments, tenant, item_id).items()}
    for c in axia_comments:
        if c.is_deleted:
            continue
        for m in MARKER.finditer(html.unescape(c.text or "")):
            if m.group("tenant") == tenant and int(m.group("item")) == item_id:
                found[int(m.group("cid"))] = (c, int(m.group("ver")))
    return found


MIN_TEXT_MATCH = 8      # shorter comments ("ok", "thanks") are never matched by text, to avoid false matches


def classify(tenant: str, item_id: int, client_comments: list[Comment], axia_comments: list[Comment],
             match_text: bool = True) -> list[tuple[Comment, str, Comment | None]]:
    """Each usable client comment (oldest first) with its status in Axia:
    marker = copied by this tool, legacy = copied by the earlier sync (found by its comment id),
    text = an earlier copy with the same text only, new = not in Axia yet. The audit and the sync both use this, so their numbers always agree."""
    mirrored = mirrored_copies(axia_comments, tenant, item_id)
    earlier = legacy_copies(axia_comments, tenant, item_id)
    axia_plain = [(c, plain(c.text)) for c in axia_comments if not c.is_deleted]
    out: list[tuple[Comment, str, Comment | None]] = []
    for c in sorted((c for c in client_comments if not c.is_deleted and plain(c.text)),
                    key=lambda c: (c.created or "", c.id)):
        if c.id in mirrored:
            only_legacy = c.id in earlier and mirrored[c.id][0] is earlier[c.id]
            out.append((c, "legacy" if only_legacy else "marker", mirrored[c.id][0]))
            continue
        text = plain(c.text)
        hit = next((a for a, ap in axia_plain if text in ap), None) if match_text and len(text) >= MIN_TEXT_MATCH else None
        out.append((c, "text", hit) if hit is not None else (c, "new", None))
    return out


def plan_copies(tenant: str, item_id: int, client_comments: list[Comment], axia_comments: list[Comment],
                update_edited: bool, header_template: str = "", match_text: bool = True,
                style: str = "adosync", timezone: str = "UTC") -> tuple[list[CommentPlan], int]:
    """What to add or update, plus how many comments were already copied. Oldest comment first."""
    mirrored = mirrored_copies(axia_comments, tenant, item_id)
    plans: list[CommentPlan] = []
    already = 0
    for c, status, axia in classify(tenant, item_id, client_comments, axia_comments, match_text):
        if status == "new":
            plans.append(CommentPlan("add", c, build_comment_html(tenant, item_id, c, header_template, style, timezone)))
        elif status == "marker" and update_edited and c.version > mirrored[c.id][1]:
            plans.append(CommentPlan("update", c, build_comment_html(tenant, item_id, c, header_template, style, timezone),
                                     axia.id))
        else:
            already += 1
    return plans, already
