import pytest

from adosync.comments import MARKER, build_comment_html, clean_html, mirrored_copies, plain, plan_copies
from adosync.errors import AdoError
from adosync.models import Comment
from adosync.state import SqliteStateStore
from adosync.engine import SyncEngine

TAG = "AXIA Sync"
LI = "Custom.ExternalADOWorkItemId"
LT = "Custom.ExternalADOTenant"


def tagged(w, item_id, **fields):
    fields.setdefault("System.Tags", TAG)
    fields.setdefault("System.Title", f"Item {item_id}")
    fields.setdefault("System.Description", "<p>d</p>")
    fields.setdefault("System.State", "Active")
    return w.client.add(item_id, "Enhancement", **fields)


def on(world, **comments):
    return world(comments={"inbound": True, **comments})


def axia_comments(w):
    return [c for lst in w.axia.comments.values() for c in lst]


# ---- helpers ------------------------------------------------------------------------------------------------
def test_mentions_become_plain_names_and_images_are_flagged():
    text = '<div>Hi <a href="#" data-vss-mention="version:2.0,abc">@Shun</a> see <img src="_apis/wit/attachments/1"></div>'
    out = clean_html(text)
    assert "data-vss-mention" not in out and "@Shun" in out and "image or attachment that was not copied" in out
    assert "not copied" not in clean_html("<p>plain</p>")


def test_header_marker_and_original_text():
    c = Comment(id=4567, text="<p>Looks good</p>", author="Shun Matsushita", created="2026-11-12T14:03:00.000Z", modified="", version=2)
    html = build_comment_html("HMM-USA", 23916, c)
    assert "Copied from HMM-USA, comment by Shun Matsushita on 2026-11-12 14:03 UTC" in html
    assert "[adosync HMM-USA 23916:4567 v2]" in html and html.endswith("<p>Looks good</p>")
    m = MARKER.search(html)
    assert (m["tenant"], m["item"], m["cid"], m["ver"]) == ("HMM-USA", "23916", "4567", "2")


def test_plan_copies_skips_deleted_empty_and_already_copied():
    mk = lambda i, text="<p>x</p>", v=1, d=False: Comment(i, text, "A", f"2026-11-0{i}T10:00:00.000Z", "", v, d)
    client = [mk(3), mk(1), mk(2, "<p> </p>"), mk(4, d=True), mk(5)]
    existing = [Comment(90, build_comment_html("T1", 7, mk(1)), "svc", "", "")]
    plans, already = plan_copies("T1", 7, client, existing, update_edited=False)
    assert [p.source.id for p in plans] == [3, 5] and already == 1                  # oldest first
    assert plain("<p>Hello&nbsp;<b>World</b></p>") == "hello world"


def test_other_tenants_and_other_items_are_not_confused():
    c = Comment(1, "<p>x</p>", "A", "2026-11-01T10:00:00.000Z", "")
    mine = Comment(90, build_comment_html("T1", 7, c), "svc", "", "")
    assert 1 in mirrored_copies([mine], "T1", 7)
    assert mirrored_copies([mine], "OTHER", 7) == {} and mirrored_copies([mine], "T1", 8) == {}


# ---- engine ------------------------------------------------------------------------------------------------
def test_comments_are_off_by_default(world):
    w = world()
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>hello</p>")
    w.engine.run(mode="live")
    assert axia_comments(w) == []


def test_all_history_is_copied_oldest_first_with_header_and_marker(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 20, "<p>first</p>", author="Shun")          # higher id but created earlier
    w.client.put_comment(1, 10, "<p>second</p>", author="Jerrod")       # lower id but created later
    report = w.engine.run(mode="live")
    copies = axia_comments(w)
    assert len(copies) == 2 and "first" in copies[0].text and "second" in copies[1].text   # order follows creation time
    assert "comment by Shun" in copies[0].text and "[adosync T1 1:20 v1]" in copies[0].text
    assert report.comment_counts["create"] == 2 and report.counts["create"] == 1           # item counts stay separate
    assert "comments copied=2" in report.summary_line()


def test_nothing_is_ever_written_to_the_client(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>from the client</p>")
    w.axia.put_comment(5001, 1, "<p>internal Huron discussion, never to leave Axia</p>")
    w.engine.run(mode="live")
    w.engine.run(mode="live")
    assert w.client.writes == []
    assert all(c.id == 11 for c in w.client.comments[1])                        # client side untouched
    assert not any("internal Huron" in c.text for c in w.client.comments[1])


def test_second_run_does_not_duplicate(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>a</p>")
    w.engine.run(mode="live")
    second = w.engine.run(mode="live")
    assert len(axia_comments(w)) == 1 and second.comment_counts["create"] == 0
    assert second.comment_counts["already copied"] == 1


def test_no_duplicates_even_if_local_state_is_lost(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>a</p>")
    w.engine.run(mode="live")
    w.store = SqliteStateStore(":memory:")                                       # state file lost
    w.engine.store = w.store
    w.engine.run(mode="live")
    assert len(axia_comments(w)) == 1                                            # markers inside Axia are the source of truth


def test_a_new_comment_on_an_unchanged_item_is_still_copied(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>a</p>")
    w.engine.run(mode="live")
    w.client.put_comment(1, 12, "<p>later reply</p>")
    w.client.touch(1)                                                            # item changes, fields do not
    report = w.engine.run(mode="live")
    assert report.counts["skip"] == 1 and report.comment_counts["create"] == 1
    assert len(axia_comments(w)) == 2


def test_edited_client_comments_update_the_copy_only_when_enabled(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>v1</p>")
    w.engine.run(mode="live")
    w.client.comments[1][0].text, w.client.comments[1][0].version = "<p>v2 edited</p>", 2
    w.engine.run(mode="live")
    assert "v1" in axia_comments(w)[0].text                                      # not updated: setting is off
    w2 = on(world, update_edited=True)
    tagged(w2, 1)
    w2.client.put_comment(1, 11, "<p>v1</p>")
    w2.engine.run(mode="live")
    w2.client.comments[1][0].text, w2.client.comments[1][0].version = "<p>v2 edited</p>", 2
    r = w2.engine.run(mode="live")
    assert "v2 edited" in axia_comments(w2)[0].text and r.comment_counts["update"] == 1
    assert len(axia_comments(w2)) == 1


def test_deleted_client_comments_are_not_copied_and_existing_copies_stay(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>kept</p>")
    w.client.put_comment(1, 12, "<p>deleted early</p>", deleted=True)
    w.engine.run(mode="live")
    assert len(axia_comments(w)) == 1
    w.client.comments[1][0].is_deleted = True                                    # deleted later in the client
    w.engine.run(mode="live")
    assert len(axia_comments(w)) == 1                                            # the record in Axia is preserved


def test_dry_run_lists_comments_and_writes_nothing(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>hello there</p>")
    report = w.engine.run(mode="dry_run")
    assert w.axia.writes == [] and axia_comments(w) == []
    assert report.comment_counts["create"] == 1 and "hello there" in [a for a in report.actions if a.entity == "comment"][0].changes["comment"][1]


def test_a_failed_comment_write_holds_the_watermark_and_is_retried(world):
    w = on(world)
    tagged(w, 1)
    w.client.put_comment(1, 11, "<p>a</p>")
    w.axia.fail_comment_add = True
    report = w.engine.run(mode="live")
    assert report.status == "partial" and report.counts["error"] == 1
    assert w.store.get_watermark("T1", "inbound") is None
    w.axia.fail_comment_add = False
    again = w.engine.run(mode="live")
    assert again.status == "ok" and len(axia_comments(w)) == 1


def test_full_rescan_rechecks_items_without_rewriting_unchanged_fields(world):
    w = on(world)
    tagged(w, 1, **{"System.ChangedDate": "2026-11-01T10:00:00.000Z"})
    tagged(w, 2, **{"System.ChangedDate": "2026-11-05T10:00:00.000Z"})      # moves the saved position well past item 1
    w.engine.run(mode="live")
    w.client.comments.setdefault(1, []).append(Comment(11, "<p>late</p>", "A", "2026-11-02T10:00:00.000Z", ""))
    quiet = w.engine.run(mode="live")                                         # item 1 is behind the saved position
    assert quiet.comment_counts["create"] == 0
    full = w.engine.run(mode="live", full_rescan=True)
    assert full.comment_counts["create"] == 1 and full.counts["update"] == 0


# ---- earlier copies made by another tool (for example the old sync) -------------------------------------------
def test_a_comment_already_in_axia_with_the_same_text_is_not_copied_again(world):
    w = on(world)
    tagged(w, 1)
    w.axia.add(777, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1", "System.Tags": TAG,
                                      "System.Description": "x"})
    w.client.put_comment(1, 11, "<p>Please confirm the cutover window for January</p>")
    w.client.put_comment(1, 12, "<p>ok</p>")                                     # too short to match by text
    w.axia.put_comment(777, 500, "<div>Shun wrote: Please confirm the cutover window for January</div>")
    report = w.engine.run(mode="live")
    texts = [c.text for c in w.axia.comments[777]]
    assert len(texts) == 2 and any("<p>ok</p>" in t for t in texts)              # only the short one was added
    assert report.comment_counts["create"] == 1 and report.comment_counts["already copied"] == 1


def test_text_matching_can_be_switched_off(world):
    w = on(world, skip_if_same_text_exists=False)
    tagged(w, 1)
    w.axia.add(777, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1", "System.Tags": TAG, "System.Description": "x"})
    w.client.put_comment(1, 11, "<p>Please confirm the cutover window for January</p>")
    w.axia.put_comment(777, 500, "<div>Please confirm the cutover window for January</div>")
    w.engine.run(mode="live")
    assert len(w.axia.comments[777]) == 2


# ---- read-only audit comparison -----------------------------------------------------------------------------
def test_audit_sizes_the_comment_copy_without_writing(world, axia_cfg):
    from adosync.audit import run_audit
    from adosync.audit_report import summary_lines
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    w = build(world, comments={"inbound": True})
    hino(w, 1)
    hino(w, 2)
    hino(w, 3)                                                                   # no Axia item yet
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1"})
    w.axia.add(501, "Enhancement", **{LT: "T1", LI: 2, "System.Title": "Item 2"})
    w.client.put_comment(1, 11, "<p>Marked copy already exists</p>")
    w.axia.comments[500] = [Comment(900, build_comment_html("T1", 1, w.client.comments[1][0]), "svc", "", "")]
    w.client.put_comment(2, 21, "<p>An older tool copied this comment</p>")
    w.client.put_comment(2, 22, "<p>Brand new comment to copy</p>")
    w.axia.put_comment(501, 901, "<div>Shun: An older tool copied this comment</div>")
    w.client.put_comment(3, 31, "<p>On an item that is not in Axia yet</p>")
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    rows = {c.hino_id: c for c in r.comment_rows}
    assert (rows[1].by_marker, rows[1].by_text, rows[1].to_copy) == (1, 0, 0)
    assert (rows[2].by_marker, rows[2].by_text, rows[2].to_copy) == (0, 1, 1)
    assert "An older tool copied" in rows[2].sample_axia_start
    assert r.comments_on_missing == 1 and r.missing[0].comment_count == 1
    text = "\n".join(summary_lines(r, w.cfg))
    assert "Hino has 3 across 2 items" in text and "1 with our marker" in text and "1 with the same text only" in text
    assert "0 copied by the earlier sync" in text
    assert "would add: 1" in text and "Comments on Hino items not yet in Axia: 1" in text
    assert w.client.writes == [] and w.axia.writes == []


def test_audit_can_skip_the_comment_comparison(world, axia_cfg):
    from adosync.audit import run_audit
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    w = build(world)
    hino(w, 1)
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1"})
    calls = []
    original = w.client.get_comments
    w.client.get_comments = lambda i: (calls.append(i), original(i))[1]
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia), check_comments=False)
    assert calls == [] and r.comments_checked is False and r.comment_rows == []


# ---- robustness against differences between library versions ---------------------------------------------------
def test_gateway_reads_comment_objects_that_lack_optional_fields():
    from types import SimpleNamespace as NS
    from adosync.ado_gateway import AzureDevOpsGateway
    bare = NS(id=7, text="<p>hi</p>")                                       # no rendered_text, author, dates, version
    c = AzureDevOpsGateway._comment(bare)
    assert (c.id, c.text, c.author, c.created, c.version, c.is_deleted) == (7, "<p>hi</p>", "", "", 1, False)
    full = NS(id=8, text="raw", rendered_text="<p>rendered</p>", created_by=NS(display_name="Shun"), version=3,
              created_date=None, modified_date=None, is_deleted=False)
    assert AzureDevOpsGateway._comment(full).text == "<p>rendered</p>" and AzureDevOpsGateway._comment(full).author == "Shun"
    md = NS(id=9, text="line one\nline <two>", format="markdown")           # markdown without rendered HTML
    assert AzureDevOpsGateway._comment(md).text == "line one<br>line &lt;two&gt;"


def test_a_problem_in_the_comment_comparison_never_stops_the_audit(world, axia_cfg):
    from adosync.audit import run_audit
    from adosync.audit_report import summary_lines
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    w = build(world)
    hino(w, 1)
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1"})
    w.client.get_comments = lambda i: (_ for _ in ()).throw(AttributeError("'Comment' object has no attribute 'x'"))
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    assert not r.fatal and len(r.matched) == 1 and r.comments_checked is False
    assert any("could not finish" in n for n in r.notes)
    assert "could not finish" in "\n".join(summary_lines(r, w.cfg))


# ---- the earlier sync's comment header (taken from the real audit report) --------------------------------------
OLD_HEADER = ("This comment was automatically migrated from HMM-USA (Work Item #23691, Comment 22115024)"
              "<br>Original comment created by Angie Stanfield at 12/11/2025 14:10:50<br><br>")


def test_legacy_style_reproduces_the_earlier_syncs_header_exactly():
    c = Comment(22115024, "<div>Meeting scheduled today</div>", "Angie Stanfield", "2025-12-11T14:10:50.000Z", "")
    out = build_comment_html("HMM-USA", 23691, c, style="legacy", timezone="UTC")
    assert out == OLD_HEADER + "<div>Meeting scheduled today</div>"
    eastern = build_comment_html("HMM-USA", 23691, c, style="legacy", timezone="America/New_York")
    assert "at 12/11/2025 09:10:50<br>" in eastern                      # the same moment, written in Eastern time


def test_copies_made_by_the_earlier_sync_are_recognized_by_comment_id():
    from adosync.comments import legacy_copies
    old = Comment(900, OLD_HEADER + "<div>text as saved by the old sync</div>", "svc", "", "")
    assert list(legacy_copies([old], "HMM-USA", 23691)) == [22115024]
    assert legacy_copies([old], "OTHER", 23691) == {} and legacy_copies([old], "HMM-USA", 1) == {}
    assert 22115024 in mirrored_copies([old], "HMM-USA", 23691)


def test_legacy_copies_are_not_duplicated_and_new_ones_use_the_same_header(world):
    w = on(world, style="legacy", timezone="UTC")
    tagged(w, 1)
    w.axia.add(777, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1", "System.Tags": TAG, "System.Description": "x"})
    w.client.comments[1] = [Comment(11, "<div>Original wording</div>", "Angie Stanfield", "2025-12-11T14:10:50.000Z", "")]
    w.axia.comments[777] = [Comment(900, "This comment was automatically migrated from T1 (Work Item #1, Comment 11)<br>"
                                    "Original comment created by Angie Stanfield at 12/11/2025 14:10:50<br><br>"
                                    "<div>Differently saved wording</div>", "svc", "", "")]
    w.client.put_comment(1, 12, "<div>A newer comment</div>", author="Shun")
    report = w.engine.run(mode="live")
    texts = [c.text for c in w.axia.comments[777]]
    assert len(texts) == 2 and report.comment_counts["create"] == 1 and report.comment_counts["already copied"] == 1
    assert texts[1].startswith("This comment was automatically migrated from T1 (Work Item #1, Comment 12)<br>Original comment created by Shun at ")
    assert len(w.engine.run(mode="live").actions) and sum(len(v) for v in w.axia.comments.values()) == 2   # no duplicates


def test_audit_reads_the_time_zone_the_earlier_sync_used(world, axia_cfg):
    from adosync.audit import run_audit
    from adosync.audit_report import summary_lines
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    w = build(world, comments={"inbound": True, "style": "legacy"})
    hino(w, 1)
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1"})
    w.client.comments[1] = [Comment(11, "<p>one comment</p>", "Angie Stanfield", "2025-12-11T14:10:50.000Z", ""),
                            Comment(12, "<p>another</p>", "Shun", "2026-01-21T19:13:53.000Z", "")]
    w.axia.comments[500] = [
        Comment(900, "This comment was automatically migrated from T1 (Work Item #1, Comment 11)<br>Original comment created by "
                     "Angie Stanfield at 12/11/2025 09:10:50<br><br><p>one comment</p>", "svc", "", ""),
        Comment(901, "This comment was automatically migrated from T1 (Work Item #1, Comment 12)<br>Original comment created by "
                     "Shun at 01/21/2026 14:13:53<br><br><p>another</p>", "svc", "", "")]
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    assert r.legacy_pairs == 2 and r.legacy_author_matches == 2
    assert r.legacy_date_votes["America/New_York"] == 2 and r.legacy_date_votes["UTC"] == 0
    assert r.comment_rows[0].by_legacy == 2 and r.comment_rows[0].to_copy == 0
    assert "header date matches Hino's time in: America/New_York 2" in "\n".join(summary_lines(r, w.cfg))


# ---- tags, type differences, and creation-only fields -------------------------------------------------------------
def test_client_tags_are_copied_on_create_and_added_later_but_never_removed(world):
    w = world(inbound={"copy_tags": True})
    tagged(w, 1, **{"System.Tags": "AXIA Sync; FIN; OPS"})
    w.engine.run(mode="live")
    item = next(iter(w.axia.items.values()))
    assert item.get("System.Tags") == "AXIA Sync; FIN; OPS"
    w.axia.touch(item.id, **{"System.Tags": "AXIA Sync; FIN; DEV"})                  # Axia added DEV, dropped OPS
    w.client.touch(1, **{"System.Tags": "AXIA Sync; FIN; OPS; SCM"})                 # Hino adds the tag SCM
    w.engine.run(mode="live")
    assert w.axia.items[item.id].get("System.Tags") == "AXIA Sync; FIN; DEV; OPS; SCM"   # DEV kept, OPS and SCM added


def test_tags_are_not_copied_unless_enabled(world):
    w = world()
    tagged(w, 1, **{"System.Tags": "AXIA Sync; FIN"})
    w.engine.run(mode="live")
    assert next(iter(w.axia.items.values())).get("System.Tags") == "AXIA Sync"


def test_a_linked_item_of_another_type_is_kept_not_an_error(world):
    w = world()
    w.cfg.types = {"Request": "Request"}
    w.cfg.states = {"Request": {}}
    w.client.add(1, "Request", **{"System.Tags": TAG, "System.Title": "Renamed in Hino", "System.Description": "<p>d</p>",
                                  "System.State": "Active"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "old", "System.Tags": TAG})
    report = w.engine.run(mode="live")
    assert report.status == "ok" and report.counts["error"] == 0 and report.counts["warnings"] == 1
    assert w.axia.items[500].type == "Enhancement" and w.axia.items[500].get("System.Title") == "Renamed in Hino"
    assert w.store.get_watermark("T1", "inbound") is not None                          # the run still advances


def test_type_mismatch_can_be_made_an_error(world):
    w = world(inbound={"type_mismatch": "error"})
    w.cfg.types = {"Request": "Request"}
    w.cfg.states = {"Request": {}}
    w.client.add(1, "Request", **{"System.Tags": TAG, "System.Title": "t", "System.Description": "d"})
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "old", "System.Tags": TAG})
    report = w.engine.run(mode="live")
    assert report.counts["error"] == 1 and w.store.get_watermark("T1", "inbound") is None


def test_create_only_fields_are_set_once_and_then_left_to_axia(world):
    prio = "Microsoft.VSTS.Common.Priority"
    w = world(inbound={"fields": {prio: prio}, "create_only_fields": [prio, "System.State"]},
              states={"Enhancement": {"Active": "Active", "Done": "Closed"}})
    tagged(w, 1, **{prio: 2, "System.State": "Active"})
    w.engine.run(mode="live")
    item = next(iter(w.axia.items.values()))
    assert item.get(prio) == 2 and item.state == "Active"
    w.axia.touch(item.id, **{prio: 4, "System.State": "Ready for Prod"})              # Axia re-prioritized and progressed
    w.client.touch(1, **{prio: 1, "System.State": "Done", "System.Title": "Renamed"})
    w.engine.run(mode="live")
    after = w.axia.items[item.id]
    assert after.get(prio) == 4 and after.state == "Ready for Prod"                  # left alone
    assert after.get("System.Title") == "Renamed"                                     # other fields still follow the client


def test_new_config_options_are_validated():
    from adosync.config import parse_client
    from conftest import CLIENT, merge
    for over, text in [({"comments": {"style": "fancy"}}, "comments.style"),
                       ({"comments": {"style": "legacy", "update_edited": True}}, "needs style adosync"),
                       ({"comments": {"timezone": "Mars/Base"}}, "could not be loaded"),
                       ({"inbound": {"type_mismatch": "maybe"}}, "type_mismatch"),
                       ({"inbound": {"create_only_fields": ["System.Nope"]}}, "create_only_fields")]:
        with pytest.raises(Exception, match=text):
            parse_client(merge(CLIENT, over), "t")
