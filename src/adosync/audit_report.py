"""Writes the audit results to an Excel workbook, a text summary, and a states suggestion file.
Reads nothing from Azure DevOps. Writes only local files in the output folder."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .audit import AuditResult, suggest_states
from .config import ClientConfig

HEADER_FILL = PatternFill("solid", fgColor="2F1A3A")
HEADER_FONT = Font(bold=True, color="FFFFFF")
LEVEL_FILL = {"OK": "DFF2E1", "WARN": "FFF2CC", "FAIL": "F8D7DA"}


def _short(value: Any, limit: int = 220) -> str:
    text = "" if value is None else str(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def _sheet(wb: Workbook, title: str, headers: list[str], rows: list[list[Any]], widths: list[int] | None = None,
           link_cols: tuple[int, ...] = ()) -> None:
    ws = wb.create_sheet(title)
    ws.append(headers)
    for cell in ws[1]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for row in rows:
        ws.append(row)
    for col in link_cols:                                    # 1-based columns holding URLs
        for r in range(2, ws.max_row + 1):
            cell = ws.cell(row=r, column=col)
            if cell.value:
                cell.hyperlink = str(cell.value)
                cell.font = Font(color="0563C1", underline="single")
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"
    for i, w in enumerate(widths or [], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")


def cfg_link_id(cfg: ClientConfig, item) -> str:
    """The link id field is on the item itself; find whichever custom link id column was fetched."""
    for ref in item.fields:
        if ref.endswith("ExternalADOWorkItemId"):
            return ref
    return "Custom.ExternalADOWorkItemId"


def summary_lines(r: AuditResult, cfg: ClientConfig, http_counts: dict[str, int] | None = None,
                  blocked: int = 0) -> list[str]:
    lines = [f"READ-ONLY AUDIT: {cfg.tenant}",
             "No changes were made to either Azure DevOps organization.", ""]
    for c in r.checks:
        if c.level != "OK":
            lines.append(f"  [{c.level}] {c.area}: {c.message}")
    if r.fatal:
        lines += ["", "Stopped. Fix the items marked FAIL, then run the audit again."]
    elif r.preflight_only:
        if r.blocked_types:
            lines.append(f"  Types a full audit would leave out because of FAIL checks: {', '.join(sorted(r.blocked_types))}")
        lines += ["", "Preflight only: no work items were read, so there are no counts yet.",
                  "Run the full audit to see matched, missing, and orphan items."]
    else:
        if r.blocked_types:
            lines.append(f"  Types left out of the analysis because of FAIL checks: {', '.join(sorted(r.blocked_types))}")
        n_changes = sum(1 for m in r.matched if m.changes)
        lines += [
            f"Axia area path for this client: {r.area_path or '(not set)'}   Default iteration for new items: {r.iteration_path or '(not set)'}",
            f"Client items tagged '{cfg.selector_tag}': {r.hino_total}  " +
            ", ".join(f"{t} {n}" for t, n in sorted(r.hino_by_type.items())),
            f"  Linked and found in Axia (matched): {len(r.matched)}",
            f"      of which a live sync would change something: {n_changes}",
            f"      of which already identical: {len(r.matched) - n_changes}",
            f"  Tagged but NOT in Axia (a live sync would create these): "
            f"{sum(1 for m in r.missing if not m.skip_reason)}"
            + (f"  (+{sum(1 for m in r.missing if m.skip_reason)} held back by create_skip_client_states)"
               if any(m.skip_reason for m in r.missing) else ""),
            f"      of which have a possible existing Axia match by title: {sum(1 for m in r.missing if m.hints)}",
            f"  Tagged but of a type the mapping ignores: {len(r.unmapped_type)}",
            f"Axia items linked to {cfg.tenant}: {r.axia_linked_total}",
            f"  Outside the client's Axia area path: {len(r.outside_area) if r.area_path else 'not checked (no area path set)'}",
            f"  Pointing at a client item that is not in the tagged set: {len(r.orphans)}",
            f"  Duplicate links (two Axia items for one client item): {len(r.duplicates)}",
            f"  Unreadable link ids: {len(r.bad_links)}",
            f"Axia items carrying the sync tag with no client link at all: {len(r.axia_tagged_unlinked)}",
        ]
        if r.matched:
            tag_counts = Counter(m.tag_check for m in r.matched)
            lines.append("Tags on matched items, client against Axia: " +
                         ", ".join(f"{k} {tag_counts[k]}" for k in ("same", "Axia has extra", "client has extra", "differs")
                                   if tag_counts[k]))
        if r.convention:
            n = len(r.convention)
            lines += [
                f"Title convention (prefix '{cfg.title_prefix}'): {sum(c.title_ok for c in r.convention)} of {n} matched "
                f"Axia titles equal what this config would write",
                "  Prefix actually seen on matched Axia titles: " +
                ", ".join(f"'{p}' x{k}" for p, k in r.observed_title_prefixes.most_common(4)),
            ]
            if cfg.description_prefix:
                lines.append(f"Description convention: {sum(c.description_prefix_ok for c in r.convention)} of {n} matched "
                             f"Axia descriptions start with the prefix this config would write")
        if r.matched and any(m.description_check for m in r.matched):
            lost = [m for m in r.matched if m.description_check in ("Axia has more", "differs")]
            if "System.Description" in cfg.create_only_fields:
                lines.append(f"Descriptions are set at creation only (create_only_fields), so existing ones are never rewritten. "
                             f"{len(lost)} of {len(r.matched)} Axia descriptions hold content that differs from the client, and stay as they are")
            elif lost:
                lines.append(f"Descriptions a live sync would replace with different content: {len(lost)} of {len(r.matched)} "
                             f"(Matched sheet, column Description Vs Client)")
            else:
                lines.append("Descriptions: Axia matches the client on every matched item, so a sync only adds the prefix")
        if r.matched:
            different = [m for m in r.matched if not m.type_ok]
            if different:
                lines.append(f"Linked items whose Axia type differs from the mapping: {len(different)} "
                             f"({'the sync keeps their existing type' if cfg.type_mismatch == 'keep' else 'the sync would stop on these'})")
        if r.comments_checked:
            tot = lambda f: sum(getattr(c, f) for c in r.comment_rows)
            lines += [
                f"Comments on matched items: Hino has {tot('hino_total')} across {len(r.comment_rows)} items. "
                f"Already in Axia: {tot('by_legacy')} copied by the earlier sync (same comment id), {tot('by_marker')} with our marker, "
                f"{tot('by_text')} with the same text only. A live comment copy would add: {tot('to_copy')}.",
                f"Comments on Hino items not yet in Axia: {r.comments_on_missing} (copied when those items are created)"]
            if r.legacy_pairs:
                votes = ", ".join(f"{z} {n}" for z, n in r.legacy_date_votes.most_common(3)) or "none matched"
                lines.append(f"  Earlier copies: author matches {r.legacy_author_matches} of {r.legacy_pairs}; header date matches "
                             f"Hino's time in: {votes} (of {r.legacy_pairs}). Set comments.timezone to the best match.")
                if r.skipped_zones:
                    lines.append(f"  Zones not compared because the time zone database is missing: {', '.join(r.skipped_zones)}. "
                                 "Run: pip install tzdata")
        if cfg.title_prefix:
            lines.append(f"Axia items whose title starts with '{cfg.title_prefix.strip()}' but have no client link: "
                         f"{len(r.looks_synced_unlinked)}")
        unmapped = sorted({(t, s) for (t, s) in r.state_inventory if s and s not in cfg.states.get(t, {})
                           and t in cfg.types})
        lines.append(f"Client states with no mapping yet: {len(unmapped)}")
        for note in r.notes:
            lines.append(f"  Note: {note}")
    if http_counts is not None:
        lines += ["", "Requests sent: " + ", ".join(f"{k} {v}" for k, v in sorted(http_counts.items())) +
                  f".  Blocked write attempts: {blocked}."]
    return lines


def write_workbook(r: AuditResult, cfg: ClientConfig, out_dir: str | Path, http_counts: dict[str, int] | None = None,
                   blocked: int = 0) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H%M")
    path = out / f"{cfg.tenant} Sync Audit Report {stamp}.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    for line in summary_lines(r, cfg, http_counts, blocked):
        ws.append([line])
    ws.column_dimensions["A"].width = 130
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"].font = Font(bold=True, color="1B5E20")
    ws.append([])
    ws.append(["Sheets: Preflight, Matched, Planned Changes, Missing in Axia, Orphan Links, Unmapped Types, "
               "Duplicates and Bad Links, State Pairs, Outside Client Area, Convention Check, Comments Check, Axia Tagged Unlinked. Long text is shortened to 220 characters."])

    pf = wb.create_sheet("Preflight")
    pf.append(["Level", "Area", "Check result"])
    for c in pf[1]:
        c.fill, c.font = HEADER_FILL, HEADER_FONT
    for c in r.checks:
        pf.append([c.level, c.area, c.message])
        pf.cell(row=pf.max_row, column=1).fill = PatternFill("solid", fgColor=LEVEL_FILL[c.level])
    for col, w in zip("ABC", (8, 16, 130)):
        pf.column_dimensions[col].width = w

    if not r.fatal:
        _sheet(wb, "Matched",
               ["Client ID", "Client Type", "Client State", "Client Title", "Axia ID", "Axia Type", "Axia State",
                "Axia Title", "Expected Axia Type", "Type OK", "State Mapped To", "State Check", "Title Same",
                "Fields A Sync Would Change", "Problem", "Axia Area Path", "Axia Iteration Path", "In Client Area",
                "Client Tags", "Axia Tags", "Tag Check", "Description Vs Client", "Client Link", "Axia Link"],
               [[m.hino.id, m.hino.type, m.hino.state, _short(m.hino.title), m.axia.id, m.axia.type, m.axia.state,
                 _short(m.axia.title), m.expected_type, "yes" if m.type_ok else "NO", m.state_target or "",
                 m.state_status, "yes" if m.title_same else "no", ", ".join(m.changes) or "(none)", m.error,
                 m.axia_area, m.axia_iteration,
                 "" if m.in_client_area is None else ("yes" if m.in_client_area else "NO"),
                 m.client_tags, m.axia_tags, m.tag_check, m.description_check, m.hino_url, m.axia_url] for m in r.matched],
               [10, 14, 16, 40, 10, 14, 16, 40, 16, 8, 16, 18, 10, 40, 40, 30, 24, 12, 24, 24, 16, 18, 30, 30],
               link_cols=(23, 24))

        detail = []
        for m in r.matched:
            for ref, (old, new) in m.changes.items():
                detail.append([m.hino.id, m.axia.id, ref, _short(old), _short(new)])
        _sheet(wb, "Planned Changes", ["Client ID", "Axia ID", "Field", "Axia Value Now", "Value After A Live Sync"],
               detail, [10, 10, 34, 60, 60])

        _sheet(wb, "Missing in Axia",
               ["Client ID", "Client Type", "Client State", "Client Title", "Created", "Changed", "Area Path",
                "Parent Path", "Would Be Created As", "Would Land In Area", "Would Land In Iteration", "Mapped State",
                "State Has No Mapping", "Held Back By Config",
                "Possible Existing Axia Item", "Match Score", "Possible Match Title", "Possible Match State",
                "Client Link", "Possible Match Link"],
               [[m.hino.id, m.hino.type, m.hino.state, _short(m.hino.title), m.hino.get("System.CreatedDate"),
                 m.hino.changed, m.hino.get("System.AreaPath"), " > ".join(m.parent_path), m.axia_type,
                 m.land_area, m.land_iteration, m.mapped_state or "", m.unmapped_state or "", m.skip_reason,
                 m.hints[0][0].id if m.hints else "", m.hints[0][1] if m.hints else "",
                 _short(m.hints[0][0].title) if m.hints else "", m.hints[0][0].state if m.hints else "",
                 m.comment_count if r.comments_checked else "",
                 m.hino_url, m.hints[0][2] if m.hints else ""] for m in r.missing],
               [10, 14, 16, 44, 22, 22, 28, 40, 16, 28, 24, 16, 16, 30, 14, 10, 40, 16, 12, 30, 30], link_cols=(20, 21))

        _sheet(wb, "Orphan Links",
               ["Axia ID", "Axia Type", "Axia State", "Axia Title", "Points At Client ID", "Why It Is Here",
                "Axia Link"],
               [[o.axia.id, o.axia.type, o.axia.state, _short(o.axia.title), o.hino_id, o.reason, o.axia_url]
                for o in r.orphans], [10, 14, 16, 44, 16, 70, 30], link_cols=(7,))

        _sheet(wb, "Unmapped Types", ["Client ID", "Client Type", "Client State", "Client Title", "Note", "Client Link"],
               [[i.id, i.type, i.state, _short(i.title), note, url] for i, url, note in r.unmapped_type],
               [10, 14, 16, 44, 80, 30], link_cols=(6,))

        dup_rows = [[hid, a.id, a.type, a.state, _short(a.title)] for hid, items in sorted(r.duplicates.items())
                    for a in items]
        dup_rows += [["(unreadable)", a.id, a.type, a.state, _short(a.title)] for a in r.bad_links]
        _sheet(wb, "Duplicates and Bad Links", ["Client ID In Link", "Axia ID", "Axia Type", "Axia State", "Axia Title"],
               dup_rows, [18, 10, 14, 16, 60])

        sug = suggest_states(r, cfg)
        pair_rows = []
        for (ctype, cstate, astate), n in sorted(r.state_pairs.items()):
            current = cfg.states.get(ctype, {}).get(cstate, "")
            pair_rows.append([ctype, cstate, astate, n, current,
                              "ambiguous" if sug.get(ctype, {}).get(cstate, ("", 0, False))[2] else ""])
        for (ctype, cstate), n in sorted(r.state_inventory.items()):
            if not any(k[0] == ctype and k[1] == cstate for k in r.state_pairs):
                pair_rows.append([ctype, cstate, "(no matched item yet)", n, cfg.states.get(ctype, {}).get(cstate, ""), ""])
        _sheet(wb, "State Pairs",
               ["Client Type", "Client State", "Axia State Seen On Matched Items", "Items", "Configured Mapping", "Note"],
               pair_rows, [14, 20, 30, 8, 20, 12])

        _sheet(wb, "Outside Client Area", ["Axia ID", "Axia Type", "Axia State", "Axia Title", "Axia Area Path",
                                           "Linked Client ID", "Axia Link"],
               [[a.id, a.type, a.state, _short(a.title), a.get("System.AreaPath"), a.get(cfg_link_id(cfg, a)) or "", url]
                for a, url in r.outside_area], [10, 14, 16, 44, 40, 16, 30], link_cols=(7,))

        _sheet(wb, "Convention Check",
               ["Client ID", "Axia ID", "Title As Expected", "Axia Title Now", "Title This Config Would Write",
                "Description Starts As Expected", "Axia Description Starts With", "Prefix This Config Would Write"],
               [[c.hino_id, c.axia_id, "yes" if c.title_ok else "NO", _short(c.actual_title, 300),
                 _short(c.expected_title, 300), "yes" if c.description_prefix_ok else "NO",
                 _short(c.actual_description_start, 400), _short(c.expected_description_prefix, 400)]
                for c in r.convention], [10, 10, 12, 50, 50, 14, 70, 70])

        _sheet(wb, "Comments Check",
               ["Client ID", "Axia ID", "Client Comments", "Axia Comments", "Copied By Earlier Sync (same id)",
                "Copied By Our Marker", "In Axia With Same Text Only", "A Live Sync Would Copy",
                "Axia Comment That Matched By Text (start)"],
               [[c.hino_id, c.axia_id, c.hino_total, c.axia_total, c.by_legacy, c.by_marker, c.by_text, c.to_copy,
                 _short(c.sample_axia_start, 300)] for c in r.comment_rows], [10, 10, 14, 14, 18, 14, 18, 18, 90])

        seen_unlinked: set[int] = set()
        unlinked_rows = []
        for a, url in r.axia_tagged_unlinked:
            seen_unlinked.add(a.id)
            unlinked_rows.append([a.id, a.type, a.state, _short(a.title), "carries the sync tag, no client link", url])
        for a, url in r.looks_synced_unlinked:
            if a.id not in seen_unlinked:
                unlinked_rows.append([a.id, a.type, a.state, _short(a.title),
                                      f"title starts with '{cfg.title_prefix.strip()}', no client link", url])
        _sheet(wb, "Axia Tagged Unlinked", ["Axia ID", "Axia Type", "Axia State", "Axia Title", "Why Listed", "Axia Link"],
               unlinked_rows, [10, 14, 16, 60, 44, 30], link_cols=(6,))
    wb.save(path)
    return path


def write_state_suggestions(r: AuditResult, cfg: ClientConfig, out_dir: str | Path) -> Path | None:
    sug = suggest_states(r, cfg)
    if not sug:
        return None
    lines = ["# SUGGESTION ONLY. Built from item pairs the old sync already linked. Review every line.",
             "# Paste into the states section of the client config only after you agree with it.", "states:"]
    for ctype, mapping in sug.items():
        lines.append(f"  {ctype}:")
        for cstate, (astate, n, ambiguous) in mapping.items():
            flag = "   # AMBIGUOUS: more than one Axia state seen, decide by hand" if ambiguous else ""
            lines.append(f'    "{cstate}": "{astate}"   # seen on {n} item(s){flag}'.rstrip())
    path = Path(out_dir) / f"{cfg.tenant} States Suggestion {datetime.now().strftime('%Y-%m-%d %H%M')}.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
