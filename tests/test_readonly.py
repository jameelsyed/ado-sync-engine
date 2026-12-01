import json
from pathlib import Path

import pytest
import requests

from adosync.readonly import ReadOnlyGateway, RequestLog, WriteBlocked, install_guard, is_allowed

WIQL = "https://dev.azure.com/org/proj/_apis/wit/wiql?api-version=7.1"


def body(query):
    return json.dumps({"query": query}).encode()


@pytest.mark.parametrize("method,url,payload,expected", [
    ("GET", "https://dev.azure.com/org/_apis/wit/workitems?ids=1,2", None, True),
    ("OPTIONS", "https://dev.azure.com/org/_apis", None, True),
    ("HEAD", "https://dev.azure.com/org", None, True),
    ("POST", WIQL, body("SELECT [System.Id] FROM WorkItems"), True),
    ("POST", WIQL, body("  select [System.Id] from WorkItems"), True),
    ("POST", WIQL, body("DELETE FROM WorkItems"), False),
    ("POST", WIQL, b"not json", False),
    ("POST", "https://dev.azure.com/org/proj/_apis/wit/workitems/$Task?api-version=7.1", body("SELECT"), False),
    ("POST", "https://dev.azure.com/org/_apis/wit/workitemsbatch", body("SELECT"), False),
    ("PATCH", "https://dev.azure.com/org/_apis/wit/workitems/5", b"[]", False),
    ("PUT", "https://dev.azure.com/org/x", b"", False),
    ("DELETE", "https://dev.azure.com/org/_apis/wit/workitems/5", None, False),
])
def test_is_allowed(method, url, payload, expected):
    assert is_allowed(method, url, payload) is expected


def test_guard_blocks_writes_before_they_leave_the_machine(monkeypatch):
    sent = []

    def fake_send(self, request, **kwargs):
        sent.append((request.method, request.url))
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setattr(requests.Session, "send", fake_send)
    log = RequestLog()
    uninstall = install_guard(log)
    try:
        session = requests.Session()
        session.send(requests.Request("GET", "https://dev.azure.com/org/_apis/wit/workitems?ids=1").prepare())
        session.send(requests.Request("POST", WIQL, data=body("SELECT [System.Id] FROM WorkItems")).prepare())
        for verb in ("PATCH", "PUT", "DELETE"):
            with pytest.raises(WriteBlocked):
                session.send(requests.Request(verb, "https://dev.azure.com/org/_apis/wit/workitems/5", data=b"x").prepare())
        with pytest.raises(WriteBlocked):
            session.send(requests.Request("POST", "https://dev.azure.com/org/proj/_apis/wit/workitems/$Task", data=b"[]").prepare())
    finally:
        uninstall()
    assert [m for m, _ in sent] == ["GET", "POST"]            # blocked requests never reached the network
    assert log.blocked == 4 and log.counts["GET"] == 1 and log.counts["POST (WIQL query)"] == 1


def test_guard_can_be_removed(monkeypatch):
    original = requests.Session.send
    uninstall = install_guard(RequestLog())
    assert requests.Session.send is not original
    uninstall()
    assert requests.Session.send is original


def test_request_log_writes_a_file_without_credentials(tmp_path):
    log = RequestLog()
    log.add("GET", "https://dev.azure.com/org/_apis/wit/workitems?ids=1,2,3", True)
    log.add("PATCH", "https://dev.azure.com/org/_apis/wit/workitems/9", False)
    path = tmp_path / "log.txt"
    log.write(path)
    text = path.read_text()
    assert "ALLOWED  GET" in text and "BLOCKED  PATCH" in text and "Authorization" not in text


def test_read_only_gateway_has_no_write_methods():
    ro = ReadOnlyGateway(object())
    for name in ("create_item", "update_item", "create_work_item", "update_work_item", "delete_item"):
        assert not hasattr(ro, name)


def test_audit_source_files_never_mention_write_calls_or_the_sync_engine():
    """Tripwire: if someone adds a write path or imports the engine into the audit, this fails."""
    root = Path(__file__).parent.parent
    forbidden = ["create_item", "update_item", "create_work_item", "update_work_item", "delete_work_item",
                 "SyncEngine", "SqliteStateStore", "run_all", "put_link", "set_watermark",
                 "add_comment", "update_comment", "delete_comment", "add_work_item_comment"]
    for rel in ("src/adosync/audit.py", "src/adosync/audit_report.py", "src/adosync/readonly.py", "readonly_audit.py"):
        text = (root / rel).read_text(encoding="utf-8")
        for word in forbidden:
            assert word not in text, f"{rel} mentions {word}"
