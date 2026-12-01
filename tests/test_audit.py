from openpyxl import load_workbook

from adosync.audit import run_audit, suggest_states
from adosync.audit_report import summary_lines, write_state_suggestions, write_workbook
from adosync.engine import SyncEngine
from adosync.readonly import ReadOnlyGateway
from adosync.state import SqliteStateStore
from fakes import FakeGateway

TAG = "AXIA Sync"
LT, LI = "Custom.ExternalADOTenant", "Custom.ExternalADOWorkItemId"
AREA, OTHER_AREA = "AX\\Clients\\T1", "AX\\Clients\\Other"


def describe(types_states):
    base = ["System.Title", "System.Description", "System.State", "System.AreaPath", LT, LI]
    return {t: {"states": s, "custom_fields": [LT, LI], "fields": base} for t, s in types_states.items()}


def build(world, **over):
    w = world(**over)
    w.client.desc = None
    w.client.desc = describe({"Enhancement": ["New", "Active", "Done"], "Task": ["New", "Active", "Done"]})
    w.axia.desc = describe({"Enhancement": ["New", "Active", "Closed"], "Task": ["Proposed", "Active", "Closed"]})
    w.axia.paths = {"areas": {"AX", "AX\\Clients", "AX\\Clients\\T1", "AX\\Clients\\Other"},
                    "iterations": {"AX", "AX\\Backlog"}}
    w.ro_client, w.ro_axia = ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia)
    return w


def hino(w, item_id, item_type="Enhancement", **fields):
    fields.setdefault("System.Tags", TAG)
    fields.setdefault("System.Title", f"Item {item_id}")
    fields.setdefault("System.Description", "<p>d</p>")
    return w.client.add(item_id, item_type, **fields)


def scenario(world):
    w = build(world, states={"Enhancement": {"Active": "Active", "Done": "Closed"}})
    hino(w, 1, **{"System.State": "Active", "System.Title": "Fix print"})                 # matched, identical-ish
    hino(w, 2, **{"System.State": "Active", "System.Title": "Rework landed cost setup"})  # missing, has hint
    hino(w, 3, **{"System.State": "Done", "System.Title": "Old thing"})                   # matched, differs
    hino(w, 4, "Phase", **{"System.State": "Active", "System.Title": "Phase 1"})          # tagged, type ignored
    w.client.add(98, "Enhancement", **{"System.Title": "No longer tagged", "System.Tags": "other"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Fix print", "System.Tags": TAG,
                                      "System.State": "Active", "System.Description": "<p>d</p>"})
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 3, "System.Title": "Old thing (edited)", "System.Tags": TAG,
                                      "System.State": "Active"})
    w.axia.add(502, "Enhancement", **{LT: "T1", LI: 98, "System.Title": "Orphan A", "System.Tags": TAG})
    w.axia.add(503, "Enhancement", **{LT: "T1", LI: 97, "System.Title": "Orphan B", "System.Tags": TAG})
    w.axia.add(504, "Enhancement", **{"System.Title": "Rework landed cost set up", "System.State": "New"})   # unlinked, similar title
    w.axia.add(505, "Enhancement", **{"System.Title": "Half made", "System.Tags": TAG})                      # tagged, no link
    w.axia.add(506, "Enhancement", **{LT: "OTHER", LI: 1, "System.Title": "Other client", "System.Tags": TAG})
    for i in (500, 501, 502, 503, 504, 505):
        w.axia.items[i].fields["System.AreaPath"] = AREA
    w.axia.items[501].fields["System.AreaPath"] = OTHER_AREA          # linked to this client but filed elsewhere
    # decoys that belong to another client: must never be suggested or listed for this one
    w.axia.add(507, "Enhancement", **{"System.Title": "Rework landed cost setup", "System.AreaPath": OTHER_AREA})
    w.axia.add(508, "Enhancement", **{"System.Title": "Someone else's half made", "System.Tags": TAG,
                                      "System.AreaPath": OTHER_AREA})
    return w


def test_audit_never_writes(world, axia_cfg):
    w = scenario(world)
    run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert w.client.writes == [] and w.axia.writes == []


def test_audit_classifies_everything(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert not r.fatal
    assert r.hino_total == 4 and r.hino_by_type == {"Enhancement": 3, "Phase": 1}
    assert sorted(m.hino.id for m in r.matched) == [1, 3]
    assert [m.hino.id for m in r.missing] == [2]
    assert [i.id for i, _, _ in r.unmapped_type] == [4]
    reasons = {o.hino_id: o.reason for o in r.orphans}
    assert "no longer has the tag" in reasons[98] and "not found" in reasons[97]
    assert [a.id for a, _ in r.axia_tagged_unlinked] == [505]
    assert r.axia_linked_total == 4


def test_missing_item_gets_a_title_hint(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    hint = r.missing[0].hints[0]
    assert hint[0].id == 504 and hint[1] >= 0.9
    off = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia, title_hints=False)
    assert off.missing[0].hints == []


def test_planned_changes_equal_what_the_engine_dry_run_would_do(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    engine = SyncEngine(axia_cfg, w.cfg, w.client, w.axia, SqliteStateStore(":memory:"))
    report = engine.run(mode="dry_run")
    engine_changes = {a.client_id: a.changes for a in report.actions if a.kind == "update"}
    audit_changes = {m.hino.id: m.changes for m in r.matched if m.changes}
    assert audit_changes == engine_changes and audit_changes
    created = {a.client_id for a in report.actions if a.kind == "create"}
    assert created == {m.hino.id for m in r.missing}


def test_match_rows_report_state_and_title_checks(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    rows = {m.hino.id: m for m in r.matched}
    assert rows[1].state_status == "same" and rows[1].title_same
    assert rows[3].state_status == "differs" and rows[3].state_target == "Closed" and not rows[3].title_same


def test_type_mismatch_is_flagged_as_a_problem(world, axia_cfg):
    w = build(world)
    hino(w, 1)
    w.axia.add(500, "Task", **{LT: "T1", LI: 1, "System.Title": "x"})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert r.matched[0].type_ok is False and "keeps the existing type" in r.matched[0].error
    w2 = build(world, inbound={"type_mismatch": "error"})
    hino(w2, 1)
    w2.axia.add(500, "Task", **{LT: "T1", LI: 1, "System.Title": "x"})
    r2 = run_audit(w2.cfg, axia_cfg, w2.ro_client, w2.ro_axia)
    assert "would stop" in r2.matched[0].error


def test_duplicate_links_are_reported(world, axia_cfg):
    w = build(world)
    hino(w, 1)
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1})
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 1})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert list(r.duplicates) == [1] and len(r.duplicates[1]) == 2


def test_one_failing_type_is_left_out_and_the_rest_is_audited(world, axia_cfg):
    w = scenario(world)
    w.axia.desc["Task"]["fields"] = ["System.Title"]              # Task lacks link fields and description in Axia
    hino(w, 20, "Task", **{"System.State": "Active", "System.Title": "A task"})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert not r.fatal and list(r.blocked_types) == ["Task"]
    assert sorted(m.hino.id for m in r.matched) == [1, 3]                       # Enhancements still analyzed
    assert [m.hino.id for m in r.missing] == [2]
    task_rows = [(i.id, note) for i, _, note in r.unmapped_type if i.type == "Task"]
    assert task_rows and "excluded because a preflight check failed" in task_rows[0][1]
    fails = " ".join(c.message for c in r.checks if c.level == "FAIL")
    assert "Custom.ExternalADOTenant" in fails
    assert "Task" in "\n".join(summary_lines(r, w.cfg))


def test_when_every_type_fails_the_audit_stops(world, axia_cfg):
    w = build(world)
    for t in ("Enhancement", "Task"):
        w.axia.desc[t]["fields"] = ["System.Title"]
    hino(w, 1)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert r.fatal and r.matched == [] and r.hino_total == 0


def test_a_connection_failure_is_always_fatal(world, axia_cfg):
    from adosync.errors import AuthError

    class Refusing(FakeGateway):
        def describe(self, only=None):
            raise AuthError("token rejected")

    w = build(world)
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(Refusing("c")), w.ro_axia)
    assert r.fatal and any("token" in c.message.lower() for c in r.checks if c.level == "FAIL")


def test_invalid_state_target_blocks_only_that_type(world, axia_cfg):
    w = build(world, states={"Enhancement": {"Active": "Nonsense"}})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert not r.fatal and list(r.blocked_types) == ["Enhancement"]
    assert any("Nonsense" in c.message for c in r.checks)


def test_preflight_only_reads_nothing_else(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia, preflight_only=True)
    assert not r.fatal and r.hino_total == 0 and r.matched == []
    text = "\n".join(summary_lines(r, w.cfg))
    assert "no work items were read" in text and "Linked and found in Axia" not in text


def test_state_suggestions_come_from_observed_pairs(world, axia_cfg):
    w = build(world, states={"Enhancement": {}})
    for i, (hs, as_) in enumerate([("Active", "Active"), ("Active", "Active"), ("Active", "New"), ("Done", "Closed")], 1):
        hino(w, i, **{"System.State": hs})
        w.axia.add(500 + i, "Enhancement", **{LT: "T1", LI: i, "System.State": as_, "System.Title": f"Item {i}"})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    sug = suggest_states(r, w.cfg)["Enhancement"]
    assert sug["Active"] == ("Active", 2, True) and sug["Done"] == ("Closed", 1, False)


def test_report_files_are_written(world, axia_cfg, tmp_path):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    path = write_workbook(r, w.cfg, tmp_path, {"GET": 12, "POST (WIQL query)": 4}, 0)
    wb = load_workbook(path)
    assert wb.sheetnames == ["Summary", "Preflight", "Matched", "Planned Changes", "Missing in Axia", "Orphan Links",
                             "Unmapped Types", "Duplicates and Bad Links", "State Pairs", "Outside Client Area",
                             "Convention Check", "Comments Check", "Axia Tagged Unlinked"]
    assert wb["Missing in Axia"].max_row == 2 and wb["Matched"].max_row == 3
    summary = "\n".join(summary_lines(r, w.cfg, {"GET": 12}, 0))
    assert "No changes were made" in summary and "Blocked write attempts: 0" in summary
    assert write_state_suggestions(r, w.cfg, tmp_path).exists()


def test_searches_are_limited_to_the_client_area_path(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert [a.id for a, _ in r.axia_tagged_unlinked] == [505]          # decoy 508 belongs to another client
    assert r.missing[0].hints[0][0].id == 504                           # decoy 507 has a perfect title but is filed elsewhere
    assert all(h[0].id != 507 for h in r.missing[0].hints)
    assert any("under area path" in n for n in r.notes)


def test_linked_items_outside_the_client_area_are_reported(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    rows = {m.hino.id: m for m in r.matched}
    assert rows[1].in_client_area is True and rows[3].in_client_area is False
    assert [a.id for a, _ in r.outside_area] == [501]
    assert "Outside the client's Axia area path: 1" in "\n".join(summary_lines(r, w.cfg))


def test_missing_items_show_where_they_would_land(world, axia_cfg):
    w = scenario(world)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert r.missing[0].land_area == AREA and r.missing[0].land_iteration == "AX\\Backlog"


def test_a_wrong_area_path_is_flagged_but_does_not_stop_the_audit(world, axia_cfg):
    w = build(world, axia_defaults={"area_path": "AX\\Clients\\Hinoo"})
    hino(w, 1)
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    placement = [c for c in r.checks if c.area == "Placement" and c.level == "FAIL"]
    assert placement and "Hinoo" in placement[0].message and "Closest existing paths" in placement[0].message
    assert not r.fatal and r.hino_total == 1


def test_missing_placement_settings_are_warnings(world, axia_cfg):
    w = build(world, axia_defaults={"area_path": "", "iteration_path": ""})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    msgs = " ".join(c.message for c in r.checks if c.level == "WARN")
    assert "axia_defaults.area_path" in msgs and "default iteration" in msgs
    assert not r.fatal


def test_without_an_area_path_searches_cover_the_whole_project(world, axia_cfg):
    w = scenario(world)
    w.cfg = __import__("conftest").parse_client(__import__("conftest").merge(__import__("conftest").CLIENT,
                                                {"axia_defaults": {"area_path": ""}}), "t")
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert {a.id for a, _ in r.axia_tagged_unlinked} == {505, 508}
    assert r.outside_area == [] and any("whole project" in n for n in r.notes)


def test_type_check_follows_the_many_to_one_mapping(world, axia_cfg):
    w = build(world)
    w.cfg.types = {"Ticket": "Enhancement", "Request": "Request", "Bug": "Enhancement"}
    w.cfg.states = {"Ticket": {}, "Request": {}, "Bug": {}}
    for t in ("Ticket", "Request", "Bug"):
        w.client.desc[t] = w.client.desc["Enhancement"]
    w.axia.desc["Request"] = w.axia.desc["Enhancement"]
    hino(w, 1, "Bug")
    hino(w, 2, "Request")
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1"})   # Bug -> Enhancement: correct
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 2, "System.Title": "Item 2"})   # Request -> should be a Request
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    rows = {m.hino.id: m for m in r.matched}
    assert rows[1].type_ok and rows[1].expected_type == "Enhancement"
    assert not rows[2].type_ok and rows[2].expected_type == "Request" and "keeps the existing type" in rows[2].error
    assert "Linked items whose Axia type differs from the mapping: 1 (the sync keeps their existing type)" in "\n".join(summary_lines(r, w.cfg))


PFX = 'Migrated from {tenant} <a href="{source_url}">(Work Item #{id})</a><br><br>'
CONV = {"title_prefix": "{Sync} ", "description_prefix": PFX,
        "source_url_template": "https://c.visualstudio.com/P/_workitems/edit/{id}/"}


def expected_description(item_id, body="<p>d</p>"):
    return (f'Migrated from T1 <a href="https://c.visualstudio.com/P/_workitems/edit/{item_id}/">'
            f'(Work Item #{item_id})</a><br><br>{body}')


def test_convention_check_compares_existing_items_with_what_the_config_would_write(world, axia_cfg):
    w = build(world, inbound=CONV)
    hino(w, 1, **{"System.Title": "One", "System.State": "Active"})
    hino(w, 2, **{"System.Title": "Two", "System.State": "Active"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "{Sync} One", "System.Tags": TAG,
                                      "System.Description": expected_description(1), "System.AreaPath": AREA})
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 2, "System.Title": "[Sync] Two", "System.Tags": TAG,
                                      "System.Description": "<p>no prefix</p>", "System.AreaPath": AREA})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    rows = {c.hino_id: c for c in r.convention}
    assert rows[1].title_ok and rows[1].description_prefix_ok
    assert not rows[2].title_ok and not rows[2].description_prefix_ok
    assert rows[2].expected_title == "{Sync} Two" and rows[2].actual_title == "[Sync] Two"
    assert dict(r.observed_title_prefixes) == {"{Sync} ": 1, "[Sync] ": 1}
    text = "\n".join(summary_lines(r, w.cfg))
    assert "1 of 2 matched Axia titles equal" in text and "1 of 2 matched Axia descriptions start with" in text


def test_synced_looking_items_without_a_link_are_listed_and_prefix_is_ignored_in_title_hints(world, axia_cfg):
    w = build(world, inbound=CONV)
    hino(w, 2, **{"System.Title": "Rework landed cost setup", "System.State": "Active"})        # missing in Axia
    w.axia.add(600, "Enhancement", **{"System.Title": "{Sync} Rework landed cost setup", "System.AreaPath": AREA})
    w.axia.add(601, "Enhancement", **{"System.Title": "Plain item", "System.AreaPath": AREA})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert [a.id for a, _ in r.looks_synced_unlinked] == [600]
    hint = r.missing[0].hints[0]
    assert hint[0].id == 600 and hint[1] >= 0.95            # the {Sync} prefix does not weaken the match


def test_tag_comparison_shows_whether_axia_tags_are_copied_from_the_client(world, axia_cfg):
    w = build(world)
    hino(w, 1, **{"System.Tags": "AXIA Sync; FIN"})
    hino(w, 2, **{"System.Tags": "AXIA Sync"})
    hino(w, 3, **{"System.Tags": "AXIA Sync; OPS"})
    hino(w, 4, **{"System.Tags": "AXIA Sync; FIN"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Tags": "AXIA Sync; FIN"})          # copied
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 2, "System.Tags": "AXIA Sync; DEV"})          # Axia added DEV
    w.axia.add(502, "Enhancement", **{LT: "T1", LI: 3, "System.Tags": "AXIA Sync"})               # client tag missing in Axia
    w.axia.add(503, "Enhancement", **{LT: "T1", LI: 4, "System.Tags": "AXIA Sync; DEV"})          # differs both ways
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    checks = {m.hino.id: m.tag_check for m in r.matched}
    assert checks == {1: "same", 2: "Axia has extra", 3: "client has extra", 4: "differs"}
    assert "Tags on matched items, client against Axia: same 1, Axia has extra 1, client has extra 1, differs 1" in \
        "\n".join(summary_lines(r, w.cfg))


def test_description_check_shows_when_a_sync_would_replace_axia_content(world, axia_cfg):
    w = build(world, inbound=CONV)
    for i in (1, 2, 3):
        hino(w, i, **{"System.Description": "<p>The client text</p>"})
    pfx = lambda i: expected_description(i, "")
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Description": "<p>The client text</p>"})                  # no prefix yet
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 2, "System.Description": pfx(2) + "<p>The client text</p>"})          # already prefixed
    w.axia.add(502, "Enhancement", **{LT: "T1", LI: 3, "System.Description": "<p>The client text</p><p>Axia notes</p>"})   # extra content
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    got = {m.hino.id: m.description_check for m in r.matched}
    assert got == {1: "same", 2: "same", 3: "Axia has more"}
    assert "Descriptions a live sync would replace with different content: 1 of 3" in "\n".join(summary_lines(r, w.cfg))
    w.axia.items[502].fields["System.Description"] = "<p>Completely different</p>"
    r2 = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert {m.hino.id: m.description_check for m in r2.matched}[3] == "differs"


def test_summary_says_descriptions_stay_when_they_are_create_only(world, axia_cfg):
    w = build(world, inbound={**CONV, "create_only_fields": ["System.Description"]})
    hino(w, 1, **{"System.Description": "<p>The client text</p>"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Description": "<p>The client text</p><p>Axia notes</p>"})
    r = run_audit(w.cfg, axia_cfg, w.ro_client, w.ro_axia)
    assert "System.Description" not in r.matched[0].changes
    text = "\n".join(summary_lines(r, w.cfg))
    assert "never rewritten" in text and "1 of 1 Axia descriptions hold content that differs" in text
    assert "would replace" not in text
