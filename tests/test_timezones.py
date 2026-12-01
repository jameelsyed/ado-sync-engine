import zoneinfo

import pytest

from adosync import timezones
from adosync.config import parse_client
from adosync.errors import ConfigError
from conftest import CLIENT, merge


def no_zone_database(monkeypatch):
    def fail(name):
        raise zoneinfo.ZoneInfoNotFoundError(name)
    monkeypatch.setattr(timezones, "ZoneInfo", fail)


def test_utc_works_even_without_a_time_zone_database(monkeypatch):
    no_zone_database(monkeypatch)
    assert timezones.get_zone("UTC").utcoffset(None).total_seconds() == 0
    assert parse_client(merge(CLIENT, {"comments": {"timezone": "UTC"}}), "t").comments_timezone == "UTC"


def test_other_zones_give_a_clear_instruction_when_the_database_is_missing(monkeypatch):
    no_zone_database(monkeypatch)
    with pytest.raises(ConfigError, match="pip install tzdata"):
        timezones.get_zone("America/New_York")
    with pytest.raises(ConfigError, match="comments.timezone"):
        parse_client(merge(CLIENT, {"comments": {"timezone": "America/New_York"}}), "t")


def test_a_misspelled_zone_is_rejected():
    with pytest.raises(ConfigError, match="could not be loaded"):
        timezones.get_zone("Mars/Base")


def test_the_audit_skips_zones_it_cannot_load_and_says_so(world, axia_cfg, monkeypatch):
    from adosync.audit import run_audit
    from adosync.audit_report import summary_lines
    from adosync.models import Comment
    from adosync.readonly import ReadOnlyGateway
    from test_audit import build, hino
    no_zone_database(monkeypatch)
    w = build(world, comments={"inbound": True, "style": "legacy"})
    hino(w, 1)
    w.axia.add(500, "Enhancement", **{"Custom.ExternalADOTenant": "T1", "Custom.ExternalADOWorkItemId": 1, "System.Title": "Item 1"})
    w.client.comments[1] = [Comment(11, "<p>one comment here</p>", "Angie", "2025-12-11T14:10:50.000Z", "")]
    w.axia.comments[500] = [Comment(900, "This comment was automatically migrated from T1 (Work Item #1, Comment 11)<br>"
                                    "Original comment created by Angie at 12/11/2025 14:10:50<br><br><p>one comment here</p>", "svc", "", "")]
    r = run_audit(w.cfg, axia_cfg, ReadOnlyGateway(w.client), ReadOnlyGateway(w.axia))
    assert r.legacy_date_votes["UTC"] == 1 and "America/New_York" in r.skipped_zones
    assert "pip install tzdata" in "\n".join(summary_lines(r, w.cfg))
