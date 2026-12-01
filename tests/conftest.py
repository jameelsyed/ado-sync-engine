from __future__ import annotations

import copy

import pytest

from adosync.config import parse_axia, parse_client
from adosync.engine import SyncEngine
from adosync.state import SqliteStateStore
from fakes import FakeGateway

AXIA = {"org_url": "https://dev.azure.com/axia", "project": "AX", "pat_secret": "pat-axia",
        "tag": "AXIA Sync", "link_fields": {"tenant": "Custom.ExternalADOTenant", "id": "Custom.ExternalADOWorkItemId"}}

CLIENT = {
    "tenant": "T1", "mode": "live",
    "client": {"org_url": "https://dev.azure.com/c", "project": "CP", "pat_secret": "pat-t1"},
    "selector": {"tag": "AXIA Sync"},
    "types": {"Enhancement": "Enhancement", "Task": "Task"},
    "states": {"Enhancement": {"Active": "Active", "Done": "Closed"}, "Task": {"Active": "Active"}},
    "axia_defaults": {"area_path": "AX\\Clients\\T1", "iteration_path": "AX\\Backlog"},
    "inbound": {"fields": {"System.Title": "System.Title", "System.Description": "System.Description"},
                "description_prefix": "Synced from {tenant} work item #{id} ({type}) {parent_path}<br><br>", "parent_path": True},
}


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


@pytest.fixture
def axia_cfg():
    return parse_axia(AXIA)


@pytest.fixture
def make_cfg():
    return lambda **over: parse_client(merge(CLIENT, over), "test")


@pytest.fixture
def world(axia_cfg, make_cfg):
    """Build gateways, store, and engine; returns a simple namespace."""
    class W:
        pass

    def build(**over):
        w = W()
        w.cfg = make_cfg(**over)
        w.client = FakeGateway("client", 100)
        w.axia = FakeGateway("axia", 5000)
        w.store = SqliteStateStore(":memory:")
        w.engine = SyncEngine(axia_cfg, w.cfg, w.client, w.axia, w.store)
        return w
    return build
