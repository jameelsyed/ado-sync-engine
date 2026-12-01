import pytest

from adosync.config import parse_client
from adosync.errors import ConfigError
from adosync.mapping import identity_text
from conftest import CLIENT, merge

TAG = "AXIA Sync"
FIELD = "Custom.ExternalADOWorkItemAssignedTo"
LT, LI = "Custom.ExternalADOTenant", "Custom.ExternalADOWorkItemId"


def tagged(w, item_id, assignee=None, **fields):
    fields.setdefault("System.Tags", TAG)
    fields.setdefault("System.Title", f"Item {item_id}")
    fields.setdefault("System.Description", "<p>d</p>")
    fields.setdefault("System.State", "Active")
    if assignee is not None:
        fields["System.AssignedTo"] = assignee
    return w.client.add(item_id, "Enhancement", **fields)


def person(name, email):
    return {"displayName": name, "uniqueName": email, "id": "guid"}


MAP = {"inbound": {"fields": {"System.AssignedTo": FIELD}}}


# ---- conversion -------------------------------------------------------------------------------------------
def test_a_person_is_written_as_text_in_the_chosen_format():
    p = person("Jerrod Jones", "jerrod.jones@hmmusa.com")
    assert identity_text(p) == "Jerrod Jones"
    assert identity_text(p, "display_name_email") == "Jerrod Jones <jerrod.jones@hmmusa.com>"
    assert identity_text(p, "email") == "jerrod.jones@hmmusa.com"
    assert identity_text("Jerrod Jones <jerrod.jones@hmmusa.com>", "display_name") == "Jerrod Jones"      # string form
    assert identity_text("Jerrod Jones <jerrod.jones@hmmusa.com>", "email") == "jerrod.jones@hmmusa.com"
    assert identity_text("Just A Name", "email") == "Just A Name"
    assert identity_text(None) == "" and identity_text("") == ""


# ---- config -------------------------------------------------------------------------------------------------
def test_the_assignee_may_be_mapped_into_a_custom_field_but_never_into_an_identity_field():
    assert parse_client(merge(CLIENT, MAP), "t").inbound_fields["System.AssignedTo"] == FIELD
    with pytest.raises(ConfigError, match="cannot be a destination"):
        parse_client(merge(CLIENT, {"inbound": {"fields": {"System.AssignedTo": "System.AssignedTo"}}}), "t")
    with pytest.raises(ConfigError, match="cannot be a destination"):
        parse_client(merge(CLIENT, {"inbound": {"fields": {"Custom.X": "System.CreatedBy"}}}), "t")
    with pytest.raises(ConfigError, match="not allowed"):
        parse_client(merge(CLIENT, {"outbound": {"enabled": True, "fields": {"System.AssignedTo": "Custom.Y"}}}), "t")
    with pytest.raises(ConfigError, match="identity_format"):
        parse_client(merge(CLIENT, {"inbound": {"identity_format": "nickname"}}), "t")


# ---- engine -------------------------------------------------------------------------------------------------
def test_the_clients_assignee_is_copied_as_text_on_create(world):
    w = world(**MAP)
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.engine.run(mode="live")
    item = next(iter(w.axia.items.values()))
    assert item.get(FIELD) == "Jerrod Jones"
    assert "System.AssignedTo" not in item.fields                         # the real Axia assignee is never touched


def test_a_reassignment_in_the_client_updates_the_field(world):
    w = world(**MAP)
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.engine.run(mode="live")
    w.client.touch(1, **{"System.AssignedTo": person("Shun Matsushita", "shun@hmmusa.com")})
    report = w.engine.run(mode="live")
    item = next(iter(w.axia.items.values()))
    assert item.get(FIELD) == "Shun Matsushita" and report.counts["update"] == 1
    op, _, fields = w.axia.writes[-1]
    assert fields == {FIELD: "Shun Matsushita"}


def test_an_unassigned_client_item_clears_the_field(world):
    w = world(**MAP)
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.engine.run(mode="live")
    w.client.touch(1, **{"System.AssignedTo": None})
    w.engine.run(mode="live")
    assert next(iter(w.axia.items.values())).get(FIELD) == ""


def test_an_unchanged_assignee_causes_no_write(world):
    w = world(**MAP)
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.engine.run(mode="live")
    writes = len(w.axia.writes)
    w.client.touch(1, **{"System.Title": "Item 1"})
    w.engine.run(mode="live")
    assert len(w.axia.writes) == writes


def test_the_format_setting_changes_what_is_written(world):
    w = world(inbound={"fields": {"System.AssignedTo": FIELD}, "identity_format": "display_name_email"})
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.engine.run(mode="live")
    assert next(iter(w.axia.items.values())).get(FIELD) == "Jerrod Jones <jerrod.jones@hmmusa.com>"


def test_an_existing_value_in_the_same_format_is_not_rewritten(world):
    w = world(**MAP)
    tagged(w, 1, person("Jerrod Jones", "jerrod.jones@hmmusa.com"))
    w.axia.add(500, "Enhancement", **{LT: "T1", LI: 1, "System.Title": "Item 1", "System.Tags": TAG, FIELD: "Jerrod Jones",
                                      "System.Description": "Synced from T1 work item #1 (Enhancement) <br><br><p>d</p>"})
    report = w.engine.run(mode="dry_run")
    changes = [a.changes for a in report.actions if a.kind == "update"]
    assert not any(FIELD in c for c in changes)


# ---- audit preflight -----------------------------------------------------------------------------------------
def test_preflight_refuses_an_identity_destination_but_allows_a_text_field(world, axia_cfg):
    from adosync.audit import run_audit
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    w = build(world, **MAP)
    for t in ("Enhancement", "Task"):
        w.client.desc[t] = {**w.client.desc[t], "fields": w.client.desc[t]["fields"] + ["System.AssignedTo"]}
        w.axia.desc[t] = {**w.axia.desc[t], "fields": w.axia.desc[t]["fields"] + [FIELD]}
    hino(w, 1)
    w.axia.field_meta = {FIELD: {"type": "string", "is_identity": False, "read_only": False}}
    ok = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    assert not ok.fatal and not ok.blocked_types
    w.axia.field_meta = {FIELD: {"type": "identity", "is_identity": True, "read_only": False}}
    bad = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    assert bad.fatal or bad.blocked_types
    assert any("identity field" in c.message for c in bad.checks if c.level == "FAIL")
