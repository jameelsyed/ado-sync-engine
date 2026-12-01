from adosync.errors import AuthError

TAG = "AXIA Sync"
LINK_T, LINK_I = "Custom.ExternalADOTenant", "Custom.ExternalADOWorkItemId"


def tagged(w, item_id, item_type="Enhancement", **fields):
    fields.setdefault("System.Tags", TAG)
    fields.setdefault("System.Title", f"Item {item_id}")
    fields.setdefault("System.Description", "<p>body</p>")
    return w.client.add(item_id, item_type, **fields)


def test_dry_run_writes_nothing_and_reports_unmapped_states(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    tagged(w, 2, **{"System.State": "Weird"})
    report = w.engine.run(mode="dry_run")
    assert w.axia.writes == [] and w.client.writes == []
    assert report.counts["create"] == 2
    assert report.unmapped_states == {"Enhancement|Weird": 1}
    assert w.store.get_watermark("T1", "inbound") is None
    assert w.store.get_link("T1", 1) is None


def test_live_create_sets_link_tag_state_and_footer(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active", "System.Title": "Fix print"})
    report = w.engine.run(mode="live")
    assert report.status == "ok" and report.counts["create"] == 1
    created = next(i for i in w.axia.items.values())
    assert created.get(LINK_T) == "T1" and created.get(LINK_I) == 1
    assert created.get("System.Tags") == TAG
    assert created.get("System.Title") == "Fix print"
    assert created.state == "Active"
    assert "Synced from T1 work item #1" in created.get("System.Description")
    link = w.store.get_link("T1", 1)
    assert link.axia_id == created.id and link.inbound_hash


def test_second_run_is_a_no_op(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live")
    writes_after_first = len(w.axia.writes)
    report = w.engine.run(mode="live")
    assert len(w.axia.writes) == writes_after_first
    assert report.counts["skip"] == 1 and report.counts["create"] == 0


def test_update_sends_only_changed_fields(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live")
    w.client.touch(1, **{"System.Title": "Renamed"})
    w.engine.run(mode="live")
    op, _, fields = w.axia.writes[-1]
    assert op == "update" and fields == {"System.Title": "Renamed"}


def test_existing_axia_link_is_adopted_not_duplicated(world):
    w = world()
    tagged(w, 24620, **{"System.State": "Active"})
    w.axia.add(777, "Enhancement", **{LINK_T: "T1", LINK_I: 24620, "System.Title": "old title",
                                      "System.Tags": TAG, "System.State": "Active"})
    report = w.engine.run(mode="live")
    assert len(w.axia.items) == 1                         # nothing created
    assert report.counts["update"] == 1
    assert w.store.get_link("T1", 24620).axia_id == 777


def test_duplicate_links_become_an_error_without_stopping_the_run(world):
    w = world()
    tagged(w, 1)
    tagged(w, 2)
    w.axia.add(10, "Enhancement", **{LINK_T: "T1", LINK_I: 1})
    w.axia.add(11, "Enhancement", **{LINK_T: "T1", LINK_I: 1})
    report = w.engine.run(mode="live")
    assert report.status == "partial"
    assert report.counts["error"] == 1 and report.counts["create"] == 1
    assert w.store.get_watermark("T1", "inbound") is None   # held back so the item is retried


def test_create_skip_states_avoid_backfilling_closed_items(world):
    w = world(inbound={"create_skip_client_states": ["Closed"]})
    tagged(w, 1, **{"System.State": "Closed"})
    tagged(w, 2, **{"System.State": "Active"})
    report = w.engine.run(mode="live")
    assert report.counts["create"] == 1 and report.counts["skip"] == 1
    assert w.store.get_link("T1", 1) is None


def test_unmapped_state_still_syncs_other_fields(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live")
    w.client.touch(1, **{"System.State": "Weird", "System.Title": "Changed"})
    report = w.engine.run(mode="live")
    axia_item = next(iter(w.axia.items.values()))
    assert axia_item.get("System.Title") == "Changed" and axia_item.state == "Active"
    assert report.unmapped_states == {"Enhancement|Weird": 1}


def test_state_failure_is_a_warning_and_is_retried_next_run(world):
    w = world()
    w.axia.fail_state_for = {"Closed"}
    tagged(w, 1, **{"System.State": "Done"})
    first = w.engine.run(mode="live")
    assert first.counts["warnings"] == 1 and first.counts["create"] == 1
    assert w.store.get_link("T1", 1).inbound_hash is None
    w.axia.fail_state_for = set()
    second = w.engine.run(mode="live")
    assert next(iter(w.axia.items.values())).state == "Closed"
    assert second.counts["warnings"] == 0
    assert w.store.get_link("T1", 1).inbound_hash


def test_watermark_advances_and_old_items_are_not_requeried(world):
    w = world()
    tagged(w, 1, **{"System.ChangedDate": "2026-11-01T10:00:00.000Z"})
    w.engine.run(mode="live")
    assert w.store.get_watermark("T1", "inbound") == "2026-11-01T10:00:00.000Z"
    called = []
    original = w.client.find_changed
    w.client.find_changed = lambda *a, **k: (called.append(a[2]), original(*a, **k))[1]
    w.engine.run(mode="live")
    assert called == ["2026-11-01T09:50:00.000Z"]          # watermark minus the 10 minute overlap


def test_parent_path_is_flattened_into_the_description(world):
    w = world()
    w.client.add(1, "Enhancement", **{"System.Title": "Program"})
    w.client.add(2, "Phase", **{"System.Title": "Phase 1", "System.Parent": 1})
    w.client.add(3, "Workstream", **{"System.Title": "WS 1.2", "System.Parent": 2})
    tagged(w, 4, "Task", **{"System.Parent": 3, "System.State": "Active"})
    w.engine.run(mode="live")
    description = next(iter(w.axia.items.values())).get("System.Description")
    assert "Enhancement: Program &gt; Phase: Phase 1 &gt; Workstream: WS 1.2" in description


def test_outbound_sends_only_whitelisted_fields_and_does_not_echo(world):
    w = world(outbound={"enabled": True, "fields": {"Custom.SupportEffortforecast": "Custom.EffortForecast"}})
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live", direction="inbound")
    axia_item = next(iter(w.axia.items.values()))
    w.axia.touch(axia_item.id, **{"Custom.SupportEffortforecast": "M", "System.Title": "Axia only edit"})
    report = w.engine.run(mode="live", direction="outbound")
    assert report.counts["update"] == 1
    op, client_id, fields = w.client.writes[-1]
    assert client_id == 1 and fields == {"Custom.EffortForecast": "M"}
    assert w.client.items[1].get("System.Title") == "Item 1"       # Axia edits never leak to the client
    again = w.engine.run(mode="live", direction="outbound")
    assert again.counts["skip"] == 1 and len(w.client.writes) == 1


def test_outbound_dry_run_writes_nothing(world):
    w = world(outbound={"enabled": True, "fields": {"Custom.SupportEffortforecast": "Custom.EffortForecast"}})
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live", direction="inbound")
    axia_item = next(iter(w.axia.items.values()))
    w.axia.touch(axia_item.id, **{"Custom.SupportEffortforecast": "L"})
    report = w.engine.run(mode="dry_run", direction="outbound")
    assert report.counts["update"] == 1 and w.client.writes == []


def test_auth_failure_is_reported_and_recorded(world):
    w = world()
    w.client.raise_on_find = AuthError("PAT expired")
    report = w.engine.run(mode="live")
    assert report.status == "auth_error" and "PAT expired" in report.message
    assert w.store.last_run("T1")["status"] == "auth_error"


def test_hook_can_change_the_mapped_result(world):
    w = world(hook="adosync.hooks.example:demo_hook")
    tagged(w, 1, **{"System.Title": "Hello", "System.State": "Active"})
    w.engine.run(mode="live")
    assert next(iter(w.axia.items.values())).get("System.Title") == "[T1] Hello"


# ---- placement: area path identifies the client, iteration is a landing default -------------------
def test_new_items_land_in_the_client_area_and_default_iteration(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live")
    created = next(iter(w.axia.items.values()))
    assert created.get("System.AreaPath") == "AX\\Clients\\T1"
    assert created.get("System.IterationPath") == "AX\\Backlog"


def test_dry_run_shows_where_the_item_would_land(world):
    w = world()
    tagged(w, 1)
    report = w.engine.run(mode="dry_run")
    changes = report.actions[0].changes
    assert changes["System.AreaPath"][1] == "AX\\Clients\\T1" and changes["System.IterationPath"][1] == "AX\\Backlog"


def test_each_client_uses_its_own_area_and_iteration(world):
    a = world(axia_defaults={"area_path": "AX\\Clients\\Hino", "iteration_path": "AX\\Hino Backlog"})
    b = world(axia_defaults={"area_path": "AX\\Clients\\Nyron", "iteration_path": "AX\\Nyron Backlog"})
    for w in (a, b):
        tagged(w, 1)
        w.engine.run(mode="live")
    got_a = next(iter(a.axia.items.values()))
    got_b = next(iter(b.axia.items.values()))
    assert (got_a.get("System.AreaPath"), got_a.get("System.IterationPath")) == ("AX\\Clients\\Hino", "AX\\Hino Backlog")
    assert (got_b.get("System.AreaPath"), got_b.get("System.IterationPath")) == ("AX\\Clients\\Nyron", "AX\\Nyron Backlog")


def test_live_create_is_refused_without_a_client_area_path(world):
    w = world(axia_defaults={"area_path": ""})
    tagged(w, 1)
    report = w.engine.run(mode="live")
    assert w.axia.items == {} and report.counts["error"] == 1
    assert "area_path" in report.actions[0].message
    dry = w.engine.run(mode="dry_run")
    assert dry.counts["create"] == 1                       # a dry run still reports, without placement


def test_updates_never_move_an_existing_item(world):
    w = world()
    tagged(w, 1, **{"System.State": "Active"})
    w.engine.run(mode="live")
    item = next(iter(w.axia.items.values()))
    w.axia.touch(item.id, **{"System.AreaPath": "AX\\Other", "System.IterationPath": "AX\\Sprint 12"})
    w.client.touch(1, **{"System.Title": "Renamed"})
    w.engine.run(mode="live")
    after = w.axia.items[item.id]
    assert after.get("System.AreaPath") == "AX\\Other" and after.get("System.IterationPath") == "AX\\Sprint 12"
    assert after.get("System.Title") == "Renamed"
    assert all("System.AreaPath" not in f and "System.IterationPath" not in f for op, _, f in w.axia.writes if op == "update")


# ---- many client types onto fewer Axia types (Hino: Ticket and Bug become Enhancement, Request stays Request) ----
def remap(w):
    w.cfg.types = {"Ticket": "Enhancement", "Request": "Request", "Bug": "Enhancement"}
    w.cfg.states = {"Ticket": {"Active": "Active"}, "Bug": {"Active": "Active"}, "Request": {}}
    return w


def test_two_client_types_can_share_one_axia_type(world):
    w = remap(world())
    tagged(w, 1, "Ticket", **{"System.State": "Active", "System.Title": "T"})
    tagged(w, 2, "Bug", **{"System.State": "Active", "System.Title": "B"})
    tagged(w, 3, "Request", **{"System.State": "Open", "System.Title": "R"})
    report = w.engine.run(mode="live")
    by_link = {i.get(LINK_I): i for i in w.axia.items.values()}
    assert [by_link[n].type for n in (1, 2, 3)] == ["Enhancement", "Enhancement", "Request"]
    assert "(Bug)" in by_link[2].get("System.Description") and "(Ticket)" in by_link[1].get("System.Description")
    assert by_link[1].state == "Active" and by_link[2].state == "Active"
    assert report.unmapped_states == {"Request|Open": 1}
    assert w.engine.run(mode="live").counts["skip"] == 3                  # second run changes nothing


def test_state_maps_are_kept_apart_per_client_type(world):
    w = remap(world())
    w.cfg.states["Bug"] = {"Active": "Active", "Fixed": "Closed"}
    tagged(w, 1, "Ticket", **{"System.State": "Fixed"})
    tagged(w, 2, "Bug", **{"System.State": "Fixed"})
    report = w.engine.run(mode="dry_run")
    assert report.unmapped_states == {"Ticket|Fixed": 1}                   # only Bug knows the state "Fixed"


# ---- the existing Hino convention: "{Sync} " title prefix and the migrated-from description prefix ----------
HINO_CONVENTION = {
    "title_prefix": "{Sync} ",
    "description_prefix": 'This work item was automatically migrated from {tenant} <a href="{source_url}">'
                          '(Work Item #{id})</a><br><br>',
    "source_url_template": "https://hmm-usa.visualstudio.com/HMM%20D365%20Managed%20Services/_workitems/edit/{id}/",
}
BODY = '<div><p style="box-sizing:border-box;">Planned upgrade support.</p></div>'


def test_the_hino_convention_is_reproduced_exactly(world):
    w = world(inbound=HINO_CONVENTION, states={"Enhancement": {"Active": "Active"}})
    w.cfg.tenant = "HMM-USA"
    tagged(w, 23916, **{"System.Title": "Hino - Upgrade 10.0.49 Support Assistance - October 4 Start",
                        "System.Description": BODY, "System.State": "Active"})
    w.engine.run(mode="live")
    created = next(iter(w.axia.items.values()))
    assert created.get("System.Title") == "{Sync} Hino - Upgrade 10.0.49 Support Assistance - October 4 Start"
    assert created.get("System.Description") == (
        'This work item was automatically migrated from HMM-USA <a href="https://hmm-usa.visualstudio.com/'
        'HMM%20D365%20Managed%20Services/_workitems/edit/23916/">(Work Item #23916)</a><br><br>' + BODY)


def test_an_item_already_written_in_the_convention_needs_no_change(world):
    w = world(inbound=HINO_CONVENTION, states={"Enhancement": {"Active": "Active"}})
    w.cfg.tenant = "HMM-USA"
    tagged(w, 23916, **{"System.Title": "Upgrade support", "System.Description": BODY, "System.State": "Active"})
    prefix = ('This work item was automatically migrated from HMM-USA <a href="https://hmm-usa.visualstudio.com/'
              'HMM%20D365%20Managed%20Services/_workitems/edit/23916/">(Work Item #23916)</a><br><br>')
    w.axia.add(777, "Enhancement", **{LINK_T: "HMM-USA", LINK_I: 23916, "System.Title": "{Sync} Upgrade support",
                                      "System.Description": prefix + BODY, "System.Tags": TAG, "System.State": "Active"})
    report = w.engine.run(mode="dry_run")
    assert report.counts["skip"] == 1 and report.counts["update"] == 0 and w.axia.writes == []


def test_the_title_prefix_is_never_doubled_and_titles_stay_within_the_limit(world):
    w = world(inbound=HINO_CONVENTION)
    tagged(w, 1, **{"System.Title": "{Sync} already prefixed"})
    tagged(w, 2, **{"System.Title": "x" * 400})
    w.engine.run(mode="live")
    titles = sorted(i.get("System.Title") for i in w.axia.items.values())
    assert "{Sync} already prefixed" in titles and all(len(t) <= 255 for t in titles)
    assert not any(t.startswith("{Sync} {Sync}") for t in titles)


def test_html_whitespace_differences_are_not_treated_as_changes(world):
    from adosync.mapping import diff_fields
    assert diff_fields({"d": "<p>a</p>\n  <p>b</p>"}, {"d": "<p>a</p> <p>b</p>"}) == {}
    assert diff_fields({"d": "<p>a</p>"}, {"d": "<p>b</p>"}) != {}
