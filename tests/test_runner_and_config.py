from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from adosync.config import load_all, parse_client
from adosync.errors import AdoSyncError, AuthError, ConfigError, SecretMissing
from adosync.health import evaluate
from adosync.mapping import diff_fields, map_inbound, norm
from adosync.models import WorkItem, fmt_ts, parse_ts
from adosync.runner import run_all
from adosync.secrets import EnvSecretProvider
from adosync.state import SqliteStateStore
from adosync import wiql
from conftest import CLIENT, merge
from fakes import FakeGateway


def test_sample_configs_load():
    axia, clients = load_all(Path(__file__).parent.parent / "config")
    assert [c.tenant for c in clients] == ["HMM-USA"]
    assert clients[0].mode == "dry_run" and axia.tag == "AXIA Sync"


@pytest.mark.parametrize("override, fragment", [
    ({"inbound": {"fields": {"System.AssignedTo": "System.AssignedTo"}}}, "cannot be a destination"),
    ({"inbound": {"fields": {"System.State": "System.State"}}}, "states"),
    ({"mode": "yolo"}, "mode must be"),
    ({"inbound": {"description_prefix": "x", "fields": {"System.Title": "System.Title"}}}, "description_prefix needs"),
    ({"inbound": {"description_footer": True}}, "replaced by description_prefix"),
    ({"inbound": {"source_url_template": "https://x/edit/"}}, "must contain {id}"),
    ({"outbound": {"enabled": True, "fields": {"System.Title": "Custom.X"}}}, "inbound and outbound"),
    ({"outbound": {"enabled": True, "fields": {}}}, "outbound.fields is empty"),
    ({"states": {"Bug": {"New": "New"}}}, "not in 'types'"),
])
def test_config_validation_rejects_bad_input(override, fragment):
    data = merge(CLIENT, override)
    if "fields" in override.get("inbound", {}):
        data["inbound"]["fields"] = override["inbound"]["fields"]
    with pytest.raises(ConfigError) as err:
        parse_client(data, "bad.yaml")
    assert fragment in str(err.value)


def test_wiql_quotes_values_and_builds_clauses():
    text = wiql.changed_items("O'Brien", ["Enhancement", "Task"], "AXIA Sync", "2026-11-01T00:00:00.000Z", "[A] = 1")
    assert "'O''Brien'" in text and "IN ('Enhancement', 'Task')" in text
    assert "[System.Tags] CONTAINS 'AXIA Sync'" in text and "[System.ChangedDate] > '2026-11-01" in text
    assert "([A] = 1)" in text and text.endswith("ORDER BY [System.ChangedDate] ASC")
    link = wiql.by_link("Custom.ExternalADOTenant", "Custom.ExternalADOWorkItemId", "HMM-USA", 24620)
    assert "[Custom.ExternalADOWorkItemId] = 24620" in link


def test_timestamps_handle_seven_digit_fractions():
    assert parse_ts("2026-11-23T22:10:27.4033333Z") == datetime(2026, 11, 23, 22, 10, 27, 403333, tzinfo=timezone.utc)
    assert fmt_ts(parse_ts("2026-11-23T17:10:27.403-05:00")) == "2026-11-23T22:10:27.403Z"


def test_diff_normalizes_types():
    assert diff_fields({"p": 2, "t": "x "}, {"p": "2", "t": "x"}) == {}
    assert diff_fields({"p": 3}, {"p": 2}) == {"p": (2, 3)}
    assert norm(None) == "" and norm(2.0) == "2"


def test_mapping_is_stable_and_prefix_applies():
    cfg = parse_client(merge(CLIENT, {"inbound": {"title_prefix": "Hino - ", "description_prefix": ""}}), "t")
    item = WorkItem(1, "Enhancement", {"System.Title": "A", "System.State": "Active", "System.Description": "d"})
    a = map_inbound(item, cfg, [], "")
    b = map_inbound(item, cfg, [], "")
    assert a.fields["System.Title"] == "Hino - A" and a.payload_hash() == b.payload_hash()


def test_env_secret_provider(monkeypatch, tmp_path):
    assert EnvSecretProvider.var_name("pat-hmm-usa") == "PAT_HMM_USA"
    monkeypatch.setenv("PAT_ONE", "abc")
    (tmp_path / ".env").write_text("PAT_TWO=def\n# comment\n")
    provider = EnvSecretProvider(tmp_path / ".env")
    assert provider.get("pat-one") == "abc" and provider.get("pat-two") == "def"
    with pytest.raises(SecretMissing):
        provider.get("pat-missing")


def test_health_flags_never_run_stale_and_failed():
    cfg = parse_client(CLIENT, "t")
    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    ok = {"status": "ok", "mode": "live", "started_utc": "2026-11-25T10:00:00.000Z",
          "finished_utc": "2026-11-25T10:01:00.000Z", "message": ""}
    assert evaluate(cfg, None, now) == (False, "never run")
    assert evaluate(cfg, ok, now)[0] is True
    assert evaluate(cfg, dict(ok, finished_utc="2026-11-24T10:00:00.000Z"), now)[0] is False
    assert evaluate(cfg, dict(ok, status="auth_error", message="PAT expired"), now)[0] is False


def test_classify_separates_auth_transient_other():
    from adosync.ado_gateway import classify
    assert classify(Exception("TF400813: not authorized")) == "auth"
    assert classify(Exception("HTTP 429 Too Many Requests")) == "transient"
    assert classify(Exception("field does not exist")) == "other"


def test_state_store_roundtrip():
    store = SqliteStateStore(":memory:")
    store.put_link("T", 5, 50, "h1", 3)
    store.set_outbound_hash("T", 5, 50, "o1")
    link = store.get_link("T", 5)
    assert (link.axia_id, link.inbound_hash, link.outbound_hash) == (50, "h1", "o1")
    store.put_link("T", 5, 50, "h2", 4)
    assert store.get_link("T", 5).outbound_hash == "o1"      # inbound update keeps the outbound hash


def test_run_all_isolates_clients(axia_cfg, monkeypatch):
    monkeypatch.setenv("ADOSYNC_ALLOW_LIVE", "yes")
    a = parse_client(merge(CLIENT, {"tenant": "A", "client": {"pat_secret": "pat-a"}}), "a")
    b = parse_client(merge(CLIENT, {"tenant": "B", "client": {"pat_secret": "pat-b"}}), "b")
    c = parse_client(merge(CLIENT, {"tenant": "C", "client": {"pat_secret": "pat-c"}}), "c")
    gateways = {"pat-axia": FakeGateway("axia"), "pat-a": FakeGateway("a"), "pat-b": FakeGateway("b")}
    gateways["pat-a"].raise_on_find = AuthError("A token expired")
    gateways["pat-b"].add(1, "Enhancement", **{"System.Tags": "AXIA Sync", "System.Title": "x", "System.State": "Active"})

    def factory(org, secrets):
        if org.pat_secret == "pat-c":
            raise SecretMissing("Secret 'pat-c' not found")
        return gateways[org.pat_secret]

    store = SqliteStateStore(":memory:")
    reports = run_all(axia_cfg, [a, b, c], None, store, mode="live", gateway_factory=factory)
    assert {r.tenant: r.status for r in reports} == {"A": "auth_error", "B": "ok", "C": "config_error"}
    assert store.last_run("C")["status"] == "config_error"
    assert len(gateways["pat-axia"].items) == 1


def test_run_all_respects_only_and_enabled(axia_cfg):
    a = parse_client(merge(CLIENT, {"tenant": "A"}), "a")
    b = parse_client(merge(CLIENT, {"tenant": "B", "enabled": False}), "b")
    store = SqliteStateStore(":memory:")
    factory = lambda org, secrets: FakeGateway(org.pat_secret)
    assert [r.tenant for r in run_all(axia_cfg, [a, b], None, store, mode="dry_run", gateway_factory=factory)] == ["A"]
    assert run_all(axia_cfg, [a, b], None, store, mode="dry_run", only=["B"], gateway_factory=factory) == []


def test_unexpected_exception_in_one_client_does_not_stop_the_others(axia_cfg):
    a = parse_client(merge(CLIENT, {"tenant": "A", "client": {"pat_secret": "pat-a"}}), "a")
    b = parse_client(merge(CLIENT, {"tenant": "B", "client": {"pat_secret": "pat-b"}}), "b")

    def factory(org, secrets):
        if org.pat_secret == "pat-a":
            raise RuntimeError("boom")
        return FakeGateway(org.pat_secret)

    reports = run_all(axia_cfg, [a, b], None, SqliteStateStore(":memory:"), mode="dry_run", gateway_factory=factory)
    assert {r.tenant: r.status for r in reports} == {"A": "failed", "B": "ok"}


def test_gateway_builds_without_network_and_makes_patch_documents():
    from adosync.ado_gateway import AzureDevOpsGateway
    gw = AzureDevOpsGateway("https://dev.azure.com/example", "My Project", "fake-pat")
    doc = gw._document({"System.Title": "T", "Custom.ExternalADOWorkItemId": 24620, "Skip.Me": None})
    assert [(d.op, d.path, d.value) for d in doc] == [
        ("add", "/fields/System.Title", "T"), ("add", "/fields/Custom.ExternalADOWorkItemId", 24620)]
    assert gw.item_url(5) == "https://dev.azure.com/example/My%20Project/_workitems/edit/5"


def test_live_mode_is_locked_unless_unlocked(axia_cfg, monkeypatch):
    from adosync.errors import LiveLocked
    a = parse_client(merge(CLIENT, {"tenant": "A"}), "a")       # config says live
    factory = lambda org, secrets: FakeGateway(org.pat_secret)
    store = SqliteStateStore(":memory:")
    monkeypatch.delenv("ADOSYNC_ALLOW_LIVE", raising=False)
    with pytest.raises(LiveLocked):
        run_all(axia_cfg, [a], None, store, gateway_factory=factory)
    with pytest.raises(LiveLocked):
        run_all(axia_cfg, [a], None, store, mode="live", gateway_factory=factory)
    assert run_all(axia_cfg, [a], None, store, mode="dry_run", gateway_factory=factory)[0].status == "ok"
    monkeypatch.setenv("ADOSYNC_ALLOW_LIVE", "yes")
    assert run_all(axia_cfg, [a], None, store, gateway_factory=factory)[0].status == "ok"


def test_a_blocked_write_is_never_swallowed_by_the_gateway():
    from adosync.ado_gateway import AzureDevOpsGateway
    from adosync.errors import WriteBlocked
    gw = AzureDevOpsGateway("https://dev.azure.com/example", "P", "fake-pat", sleep=lambda s: None)

    def direct():
        raise WriteBlocked("blocked PATCH")

    def wrapped():
        try:
            raise WriteBlocked("blocked PATCH")
        except WriteBlocked as inner:
            raise RuntimeError("library wrapper") from inner

    for fn in (direct, wrapped):
        with pytest.raises(WriteBlocked):
            gw._call(fn)


def test_paths_are_normalized_and_area_membership_is_case_insensitive():
    from adosync.config import in_area, norm_path
    assert norm_path("/AX/Clients/Hino/ ") == "AX\\Clients\\Hino"
    assert norm_path("\\AX\\ Clients \\Hino\\") == "AX\\Clients\\Hino"
    assert in_area("ax\\clients\\hino", "AX\\Clients\\Hino") and in_area("AX\\Clients\\Hino\\Sub", "AX\\Clients\\Hino")
    assert not in_area("AX\\Clients\\HinoExtra", "AX\\Clients\\Hino") and not in_area("AX\\Other", "AX\\Clients\\Hino")
    assert in_area("anything", "")


@pytest.mark.parametrize("ref", ["System.AreaPath", "System.IterationPath"])
def test_placement_fields_cannot_be_mapped_from_the_client(ref):
    data = merge(CLIENT, {})
    data["inbound"]["fields"] = {"System.Title": "System.Title", ref: ref}
    with pytest.raises(ConfigError, match="axia_defaults"):
        parse_client(data, "bad.yaml")


def test_two_clients_cannot_share_one_area_path(tmp_path):
    import yaml
    (tmp_path / "clients").mkdir()
    (tmp_path / "axia.yaml").write_text(yaml.safe_dump({
        "org_url": "https://dev.azure.com/a", "project": "AX", "pat_secret": "pat-axia", "tag": "AXIA Sync",
        "link_fields": {"tenant": "Custom.T", "id": "Custom.I"}}))
    for name in ("one", "two"):
        (tmp_path / "clients" / f"{name}.yaml").write_text(yaml.safe_dump(merge(CLIENT, {"tenant": name.upper()})))
    with pytest.raises(ConfigError, match="share the Axia area path"):
        load_all(tmp_path)


def test_placement_in_axia_yaml_is_rejected_with_guidance():
    from adosync.config import parse_axia
    base = {"org_url": "https://dev.azure.com/a", "project": "AX", "pat_secret": "p", "tag": "t",
            "link_fields": {"tenant": "a", "id": "b"}}
    assert parse_axia(base).tag == "t"
    with pytest.raises(ConfigError, match="each client file"):
        parse_axia(dict(base, defaults={"iteration_path": "AX\\Backlog"}))


def test_bad_yaml_gives_a_readable_error(tmp_path):
    (tmp_path / "clients").mkdir()
    (tmp_path / "axia.yaml").write_text('defaults:\n  iteration_path: "AX\\Backlog"\n')
    with pytest.raises(ConfigError, match="single quotes"):
        load_all(tmp_path)


def test_a_setting_in_the_wrong_place_stops_the_config_with_a_hint():
    data = merge(CLIENT, {})
    data["copy_tags"] = True                                     # belongs under inbound
    with pytest.raises(ConfigError) as err:
        parse_client(data, "hmm-usa.yaml")
    assert "unknown setting 'copy_tags'" in str(err.value) and "belongs under 'inbound'" in str(err.value)


def test_a_misspelled_setting_is_reported():
    data = merge(CLIENT, {"inbound": {"copy_tag": True}, "comments": {"inbond": True}})
    with pytest.raises(ConfigError) as err:
        parse_client(data, "x.yaml")
    text = str(err.value)
    assert "inbound.copy_tag" in text and "comments.inbond" in text
