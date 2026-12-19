"""Controlled Root-child entity create in inventory mode."""

import asyncio

import httpx2
import pytest
from fastmcp import Client
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from glpi_mcp.glpi_client import AmbiguousWriteError
from glpi_mcp.inventory import CONTENT_TRUST
from glpi_mcp.inventory import inventory_methods_for_path
from glpi_mcp.models import GlpiConfig
from glpi_mcp.root_entity import create_root_child_entity
from glpi_mcp.root_entity import created_id
from glpi_mcp.root_entity import normalize_entity_name
from glpi_mcp.tools import common
from glpi_mcp.tools import register_tools
from tests.test_inventory import inventory_config

TOOL = "glpi_create_root_child_entity"
ENTITY = "Administration/Entity"


def create_config(**kwargs) -> GlpiConfig:
    return inventory_config(allow_root_entity_create=True, **kwargs)


def entity_row(entity_id: int, name: str, parent_id: int | None = 0) -> dict:
    row: dict = {"id": entity_id, "name": name}
    if entity_id != 0:
        row["parent"] = {"id": parent_id}
    return row


def seed_tree(glpi, rows: list[dict], *, root_name: str = "Root entity") -> None:
    glpi.routes[("GET", glpi.path(f"{ENTITY}/0"))] = []
    glpi.routes[("GET", glpi.path(ENTITY))] = []
    glpi.get(f"{ENTITY}/0", payload={"id": 0, "name": root_name})
    last = max(len(rows) - 1, 0)
    glpi.get(
        ENTITY,
        payload=rows,
        headers={"Content-Range": f"0-{last}/{len(rows)}"},
    )


def write_requests(glpi) -> list:
    return [
        request
        for request in glpi.api_requests()
        if request.method in {"POST", "PATCH", "PUT", "DELETE"}
    ]


def fail_readback(glpi, entity_id: int, error_factory) -> None:
    """Raise a transport error on GET of the created entity."""
    path = glpi.path(f"{ENTITY}/{entity_id}")

    def handler(request: httpx2.Request):
        if request.method == "GET" and request.url.path == path:
            glpi.handle(request)
            raise error_factory(request)
        return glpi.handle(request)

    glpi.transport = httpx2.MockTransport(handler)


def delay_readback(glpi, entity_id: int, delay: float) -> None:
    """Make GET of the created entity exceed the client timeout."""
    path = glpi.path(f"{ENTITY}/{entity_id}")

    async def handler(request: httpx2.Request):
        if request.method == "GET" and request.url.path == path:
            await asyncio.sleep(delay)
        return glpi.handle(request)

    glpi.transport = httpx2.MockTransport(handler)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Branch  ", "Branch"),
        ("Café", "Café"),
    ],
)
def test_normalize_entity_name_strips_and_keeps_printable(raw, expected):
    assert normalize_entity_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "bad>name", "line\nbreak", "x" * 256],
)
def test_normalize_entity_name_rejects_invalid(raw):
    with pytest.raises(ValueError, match="Entity name"):
        normalize_entity_name(raw)


def test_generic_entity_writes_stay_closed_when_opted_in():
    assert "post" not in (inventory_methods_for_path(ENTITY) or ())
    assert "patch" not in (inventory_methods_for_path(f"{ENTITY}/0") or ())


async def test_tool_hidden_unless_inventory_opt_in(client_for, config):
    async with client_for(config) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert TOOL not in names

    async with client_for(inventory_config()) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert TOOL not in names

    async with client_for(
        config.model_copy(update={"allow_root_entity_create": True})
    ) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert TOOL not in names

    async with client_for(create_config()) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert TOOL in names


async def test_read_only_mode_hides_create_tool(client_for):
    async with client_for(create_config(read_only_mode=True), read_only=True) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert TOOL not in names


async def test_successful_create_reads_back_and_verifies_parent(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity"), entity_row(2, "Home")])
    glpi.post(ENTITY, status=201, payload={"id": 9, "href": f"/{ENTITY}/9"})
    glpi.get(
        f"{ENTITY}/9",
        payload=entity_row(9, "Branch Office", 0),
    )
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "  Branch Office  "})

    data = result.data
    assert data["created"] is True
    assert data["id"] == 9
    assert data["visibility_verified"] is True
    assert data["id_verified"] is True
    assert data["parent_verified"] is True
    assert data["ready_for_asset_placement"] is True
    assert data["content_trust"] == CONTENT_TRUST
    [posted] = glpi.sent("POST", ENTITY)
    assert posted.body == {"name": "Branch Office", "parent": {"id": 0}}
    assert glpi.sent("GET", f"{ENTITY}/9")


async def test_duplicate_root_child_is_refused_without_write(client_for, glpi):
    seed_tree(
        glpi,
        [entity_row(0, "Root entity"), entity_row(4, "Branch Office")],
    )
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="already exists"):
            await client.call_tool(TOOL, {"name": "branch office"})
    assert not glpi.sent("POST", ENTITY)


async def test_same_name_under_nested_entity_is_allowed(client_for, glpi):
    seed_tree(
        glpi,
        [
            entity_row(0, "Root entity"),
            entity_row(2, "Home"),
            entity_row(5, "Lab", parent_id=2),
        ],
    )
    glpi.post(ENTITY, status=201, payload={"id": 11, "href": f"/{ENTITY}/11"})
    glpi.get(f"{ENTITY}/11", payload=entity_row(11, "Lab", 0))
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Lab"})
    assert result.data["id"] == 11
    assert glpi.sent("POST", ENTITY)


async def test_pagination_collects_every_visible_entity(client_for, glpi):
    first = [entity_row(0, "Root entity")] + [
        entity_row(index, f"Child {index}") for index in range(1, 100)
    ]
    second = [entity_row(100, "Child 100")]
    glpi.get(f"{ENTITY}/0", payload={"id": 0, "name": "Root entity"})
    glpi.get(
        ENTITY,
        payload=first,
        headers={"Content-Range": "0-99/101"},
    )
    glpi.get(
        ENTITY,
        payload=second,
        headers={"Content-Range": "100-100/101"},
    )
    glpi.post(ENTITY, status=201, payload={"id": 200, "href": f"/{ENTITY}/200"})
    glpi.get(f"{ENTITY}/200", payload=entity_row(200, "Paged Child", 0))
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Paged Child"})
    assert result.data["created"] is True
    starts = [request.param("start") for request in glpi.sent("GET", ENTITY)]
    assert starts[:2] == ["0", "100"]


async def test_missing_root_refuses_create(client_for, glpi):
    glpi.get(f"{ENTITY}/0", status=404, payload={"detail": "not found"})
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="Root entity"):
            await client.call_tool(TOOL, {"name": "Branch"})
    assert not glpi.sent("POST", ENTITY)


async def test_invalid_name_is_a_tool_error(client_for, glpi):
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="Error creating Root child entity"):
            await client.call_tool(TOOL, {"name": "   "})
        with pytest.raises(ToolError, match="must not contain"):
            await client.call_tool(TOOL, {"name": "A>B"})
    assert not glpi.api_requests()


async def test_missing_content_range_refuses_create(client_for, glpi):
    glpi.get(f"{ENTITY}/0", payload={"id": 0, "name": "Root entity"})
    glpi.get(ENTITY, payload=[entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="Content-Range"):
            await client.call_tool(TOOL, {"name": "Branch"})
    assert not glpi.sent("POST", ENTITY)


async def test_incomplete_page_refuses_create(client_for, glpi):
    glpi.get(f"{ENTITY}/0", payload={"id": 0, "name": "Root entity"})
    glpi.get(
        ENTITY,
        payload=[entity_row(0, "Root entity")],
        headers={"Content-Range": "0-0/3"},
    )
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match=r"incomplete|short page|reported total"):
            await client.call_tool(TOOL, {"name": "Branch"})
    assert not glpi.sent("POST", ENTITY)


async def test_row_without_parent_refuses_create(client_for, glpi):
    glpi.get(f"{ENTITY}/0", payload={"id": 0, "name": "Root entity"})
    glpi.get(
        ENTITY,
        payload=[{"id": 0, "name": "Root entity"}, {"id": 3, "name": "Mystery"}],
        headers={"Content-Range": "0-1/2"},
    )
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="without a parent"):
            await client.call_tool(TOOL, {"name": "Branch"})
    assert not glpi.sent("POST", ENTITY)


async def test_readback_failure_is_distinct_from_verified_create(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 15, "href": f"/{ENTITY}/15"})
    glpi.get(f"{ENTITY}/15", status=403, payload={"detail": "forbidden"})
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Hidden Child"})
    data = result.data
    assert data["created"] is True
    assert data["id"] == 15
    assert data["visibility_verified"] is False
    assert data["id_verified"] is False
    assert data["ready_for_asset_placement"] is False
    assert "could not read it back" in data["message"]
    assert data["content_trust"] == CONTENT_TRUST
    assert len(glpi.sent("POST", ENTITY)) == 1


async def test_dry_run_sends_zero_write_requests(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config(dry_run_mode=True)) as client:
        result = await client.call_tool(TOOL, {"name": "Dry Branch"})
    data = result.data
    assert data["dry_run"] is True
    assert data["method"] == "POST"
    assert data["endpoint"] == ENTITY
    assert data["payload"] == {"name": "Dry Branch", "parent": {"id": 0}}
    assert write_requests(glpi) == []
    assert not glpi.sent("POST", ENTITY)


async def test_generic_entity_post_still_denied_when_opted_in(client_for, glpi):
    glpi.post(ENTITY, status=201, payload={"id": 9})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match="inventory mode"):
            await client.call_tool(
                "glpi_create_item",
                {"path": ENTITY, "payload": {"name": "branch"}},
            )
        with pytest.raises(ToolError, match="inventory mode"):
            await client.call_tool(
                "glpi_update_item",
                {"path": ENTITY, "item_id": 1, "payload": {"name": "renamed"}},
            )
    assert not glpi.sent("POST", ENTITY)
    assert not glpi.sent("PATCH", f"{ENTITY}/1")


async def test_retry_after_success_does_not_create_again(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 9, "href": f"/{ENTITY}/9"})
    glpi.get(f"{ENTITY}/9", payload=entity_row(9, "Once", 0))
    async with client_for(create_config()) as client:
        first = await client.call_tool(TOOL, {"name": "Once"})
        seed_tree(
            glpi,
            [entity_row(0, "Root entity"), entity_row(9, "Once")],
        )
        with pytest.raises(ToolError, match="already exists"):
            await client.call_tool(TOOL, {"name": "Once"})
    assert first.data["id"] == 9
    assert len(glpi.sent("POST", ENTITY)) == 1


async def test_ambiguous_write_recovers_without_second_post(
    client_for, glpi, monkeypatch
):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.get(f"{ENTITY}/21", payload=entity_row(21, "Maybe", 0))

    async def boom(*_args, **_kwargs):
        seed_tree(
            glpi,
            [entity_row(0, "Root entity"), entity_row(21, "Maybe")],
        )
        raise AmbiguousWriteError("POST Administration/Entity outcome unknown")

    monkeypatch.setattr(common, "write", boom)
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Maybe"})
    assert result.data["created"] is True
    assert result.data["id"] == 21
    assert result.data["recovered_from_ambiguous_write"] is True
    assert result.data["visibility_verified"] is True
    assert not glpi.sent("POST", ENTITY)


async def test_read_only_execution_guard(glpi):
    bare = FastMCP("bare")
    register_tools(bare, create_config(read_only_mode=True), glpi.transport)
    async with Client(bare) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert TOOL not in names
    with pytest.raises(ValueError, match="Read-only"):
        await create_root_child_entity(
            create_config(read_only_mode=True), glpi.transport, "Nope"
        )
    assert write_requests(glpi) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"id": 0},
        {"id": -4},
        {"id": True},
        {"id": False},
        {"result": {"id": 0}},
        {"result": {"id": True}},
    ],
)
def test_created_id_rejects_invalid_values(payload):
    assert created_id(payload) is None


def test_created_id_accepts_positive_child_id():
    assert created_id({"id": 12}) == 12
    assert created_id({"result": {"id": 12}}) == 12


async def test_readback_timeout_preserves_created_id(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 12, "href": f"/{ENTITY}/12"})
    glpi.get(f"{ENTITY}/12", payload=entity_row(12, "Timeout Child", 0))
    delay_readback(glpi, 12, 0.3)
    async with client_for(create_config(timeout=0.1)) as client:
        result = await client.call_tool(TOOL, {"name": "Timeout Child"})
    data = result.data
    assert data["created"] is True
    assert data["id"] == 12
    assert data["visibility_verified"] is False
    assert data["ready_for_asset_placement"] is False
    assert "could not read it back" in data["message"]
    assert len(glpi.sent("POST", ENTITY)) == 1


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda request: httpx2.ReadTimeout("timed out", request=request),
        lambda request: httpx2.ConnectError("connection lost", request=request),
    ],
)
async def test_readback_transport_error_preserves_created_id(
    client_for, glpi, error_factory
):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 12, "href": f"/{ENTITY}/12"})
    fail_readback(glpi, 12, error_factory)
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Transport Child"})
    data = result.data
    assert data["created"] is True
    assert data["id"] == 12
    assert data["visibility_verified"] is False
    assert data["ready_for_asset_placement"] is False
    assert len(glpi.sent("POST", ENTITY)) == 1


async def test_readback_id_mismatch_is_not_ready(client_for, glpi):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": 12, "href": f"/{ENTITY}/12"})
    glpi.get(f"{ENTITY}/12", payload=entity_row(99, "Mismatch Child", 0))
    async with client_for(create_config()) as client:
        result = await client.call_tool(TOOL, {"name": "Mismatch Child"})
    data = result.data
    assert data["created"] is True
    assert data["id"] == 12
    assert data["id_verified"] is False
    assert data["ready_for_asset_placement"] is False
    assert len(glpi.sent("POST", ENTITY)) == 1


@pytest.mark.parametrize("bad_id", [0, -3, True, False])
async def test_invalid_created_id_does_not_place_or_repost(client_for, glpi, bad_id):
    seed_tree(glpi, [entity_row(0, "Root entity")])
    glpi.post(ENTITY, status=201, payload={"id": bad_id})
    async with client_for(create_config()) as client:
        with pytest.raises(ToolError, match=r"created entity id|not visible"):
            await client.call_tool(TOOL, {"name": "Bad Id Child"})

    assert len(glpi.sent("POST", ENTITY)) == 1


def test_allow_root_entity_create_from_env(monkeypatch):
    from glpi_mcp.glpi_client import get_glpi_config_from_env

    monkeypatch.setenv("GLPI_URL", "https://glpi.test")
    monkeypatch.setenv("GLPI_CLIENT_ID", "client")
    monkeypatch.setenv("GLPI_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GLPI_USERNAME", "glpi")
    monkeypatch.setenv("GLPI_PASSWORD", "glpi")
    monkeypatch.setenv("ALLOW_ROOT_ENTITY_CREATE", "true")
    assert get_glpi_config_from_env().allow_root_entity_create is True
    assert get_glpi_config_from_env().inventory_mode is False
