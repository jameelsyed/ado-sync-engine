"""Every azure-devops call the gateway makes, checked against the client class the library really uses.

A call that does not exist, or that is made with arguments the library does not accept, fails here, offline,
instead of during a live run."""
import importlib
import inspect
import re
from types import SimpleNamespace as NS

import pytest

from adosync.ado_gateway import AzureDevOpsGateway
from adosync.errors import AdoError


def client_class():
    from azure.devops.released.client_factory import ClientFactory
    path = re.search(r"get_client\('([^']+)'\)", inspect.getsource(ClientFactory.get_work_item_tracking_client)).group(1)
    module, _, name = path.rpartition(".")
    return getattr(importlib.import_module(module), name)


# (method, positional arguments, keyword arguments), exactly as ado_gateway.py calls them
CALLS = [
    ("query_by_wiql", ("wiql",), {"time_precision": True, "top": None}),
    ("get_work_items", ([1, 2],), {"fields": ["System.Id"], "error_policy": "omit"}),
    ("create_work_item", ("document", "project", "Enhancement"), {}),
    ("update_work_item", ("document", 5), {}),
    ("get_work_item_types", ("project",), {}),
    ("get_work_item_type_states", ("project", "Enhancement"), {}),
    ("get_work_item_type_fields_with_references", ("project", "Enhancement"), {}),
    ("get_root_nodes", ("project",), {"depth": 12}),
    ("get_fields", ("project",), {}),
    ("get_comments", ("project", 5), {"top": 200, "continuation_token": None, "include_deleted": False,
                                      "expand": "renderedText", "order": "asc"}),
    ("add_comment", ("request", "project", 5), {}),
    ("update_comment", ("request", "project", 5, 9), {}),
]


@pytest.mark.parametrize("name,args,kwargs", CALLS, ids=[c[0] for c in CALLS])
def test_the_library_client_offers_this_call_with_these_arguments(name, args, kwargs):
    cls = client_class()
    assert hasattr(cls, name), f"{cls.__module__} has no method {name}"
    inspect.signature(getattr(cls, name)).bind(None, *args, **kwargs)        # raises TypeError on a bad argument


def test_the_model_classes_the_gateway_builds_exist_in_the_clients_version():
    models = AzureDevOpsGateway("https://dev.azure.com/x", "P", "pat")._models()
    for name in ("Wiql", "JsonPatchOperation", "CommentCreate", "CommentUpdate"):
        assert hasattr(models, name), f"{models.__name__} has no {name}"
    assert models.JsonPatchOperation(op="add", path="/fields/System.Title", value="x").path == "/fields/System.Title"
    assert models.CommentCreate(text="<p>x</p>").text == "<p>x</p>"


# ---- tolerance for client versions that name calls differently --------------------------------------------------
def gateway_with(**methods):
    gw = AzureDevOpsGateway("https://dev.azure.com/x", "P", "pat", sleep=lambda s: None)
    gw._client = NS(**methods)
    return gw


def test_field_types_are_read_with_whichever_method_the_version_offers():
    row = NS(reference_name="Custom.ExternalADOWorkItemAssignedTo", type="string", is_identity=False, read_only=False)
    older = gateway_with(get_fields=lambda project: [row])
    newer = gateway_with(get_work_item_fields=lambda project: [row])
    for gw in (older, newer):
        assert gw.field_info() == {"Custom.ExternalADOWorkItemAssignedTo": {"type": "string", "is_identity": False, "read_only": False}}
    with pytest.raises(AdoError, match="offers none of"):
        gateway_with().field_info()


def test_comments_are_added_with_the_call_the_version_offers():
    made = {}
    reply = NS(id=7, text="<p>x</p>", created_by=None, version=1)

    def old_add(request, project, item_id):
        made["old"] = (request.text, project, item_id)
        return reply

    def new_add(request, project, item_id, format):
        made["new"] = (request.text, format)
        return reply

    assert gateway_with(add_comment=old_add).add_comment(5, "<p>hi</p>").id == 7
    assert made["old"] == ("<p>hi</p>", "P", 5)
    assert gateway_with(add_work_item_comment=new_add).add_comment(5, "<p>hi</p>").id == 7
    assert made["new"] == ("<p>hi</p>", "Html")
    updated = gateway_with(update_comment=lambda request, project, item_id, comment_id: reply)
    assert updated.update_comment(5, 9, "<p>edit</p>").id == 7


def test_the_real_gateway_implements_everything_the_sync_expects_of_a_gateway():
    from adosync.interfaces import AdoGateway
    expected = [n for n, v in vars(AdoGateway).items() if callable(v) and not n.startswith("_")]
    assert expected, "the interface lists no methods"
    assert [n for n in expected if not hasattr(AzureDevOpsGateway, n)] == []


def test_the_read_only_gateway_exposes_only_reads_and_all_of_them_exist_on_the_real_gateway():
    from adosync.readonly import ReadOnlyGateway
    exposed = [n for n, v in vars(ReadOnlyGateway).items() if callable(v) and not n.startswith("_")]
    assert [n for n in exposed if not hasattr(AzureDevOpsGateway, n)] == []
    assert not any(n.startswith(("create", "update", "add", "delete")) for n in exposed)
