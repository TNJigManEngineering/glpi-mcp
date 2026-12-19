"""Controlled creation of direct children of the GLPI Root entity.

Inventory mode keeps generic ``Administration/Entity`` writes closed. When an
operator opts in, one dedicated tool may create a Root child after validating
the name, proving Root is visible, and paging the visible entity list.
"""

from __future__ import annotations

import unicodedata
from typing import Any

import httpx2

from glpi_mcp.glpi_client import AmbiguousWriteError
from glpi_mcp.glpi_client import GlpiAPIError
from glpi_mcp.glpi_client import GlpiClient
from glpi_mcp.models import GlpiConfig
from glpi_mcp.tools import common

ROOT_ENTITY_ID = 0
ENTITY_COLLECTION = "Administration/Entity"
ENTITY_NAME_MAX_LENGTH = 255
ENTITY_LIST_PAGE_SIZE = 100
# Completename joins ancestors with this separator; a name must not contain it.
COMPLETENAME_SEPARATOR = ">"
# Readback happens after a successful create. Transport failures must not hide
# the created id or trigger another POST.
READBACK_ERRORS = (
    GlpiAPIError,
    ValueError,
    TimeoutError,
    httpx2.HTTPError,
    httpx2.InvalidURL,
)


def root_child_create_enabled(config: GlpiConfig) -> bool:
    """Whether the dedicated Root-child create tool may be registered."""
    return (
        config.inventory_mode
        and config.allow_root_entity_create
        and not config.read_only_mode
    )


def normalize_entity_name(name: str) -> str:
    """Validate and normalize a caller-supplied entity name.

    Raises:
        ValueError: If the name is empty, too long, not printable, or contains
            the GLPI completename separator.
    """
    if not isinstance(name, str):
        raise ValueError("Entity name must be a string.")
    normalized = unicodedata.normalize("NFC", name).strip()
    if not normalized:
        raise ValueError("Entity name must not be empty.")
    if len(normalized) > ENTITY_NAME_MAX_LENGTH:
        raise ValueError(
            f"Entity name must be at most {ENTITY_NAME_MAX_LENGTH} characters."
        )
    if not normalized.isprintable():
        raise ValueError("Entity name must contain only printable characters.")
    if COMPLETENAME_SEPARATOR in normalized:
        raise ValueError(
            "Entity name must not contain '>' because GLPI uses that character "
            "in completename paths."
        )
    return normalized


def names_match(left: str, right: str) -> bool:
    """Case-insensitive comparison after the same normalization as input."""
    return (
        unicodedata.normalize("NFC", left).strip().casefold()
        == unicodedata.normalize("NFC", right).strip().casefold()
    )


def is_entity_id(value: Any, *, allow_root: bool = False) -> bool:
    """Whether ``value`` is a real GLPI entity id.

    ``bool`` is a subclass of ``int``, so ``True`` and ``False`` are rejected.
    Root id 0 is valid only when ``allow_root`` is set.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    if allow_root:
        return value >= ROOT_ENTITY_ID
    return value > ROOT_ENTITY_ID


def entity_parent_id(row: dict[str, Any]) -> int | None:
    """Read a High-Level API parent reference, if present."""
    parent = row.get("parent")
    if isinstance(parent, dict):
        parent_id = parent.get("id")
        if is_entity_id(parent_id, allow_root=True):
            return parent_id
        return None
    if is_entity_id(parent, allow_root=True):
        return parent
    return None


def parse_entity_row(row: Any) -> dict[str, Any]:
    """Require a usable entity listing row.

    Raises:
        ValueError: If the row is incomplete.
    """
    if not isinstance(row, dict):
        raise ValueError("GLPI returned an entity row that is not an object.")
    entity_id = row.get("id")
    name = row.get("name")
    if not is_entity_id(entity_id, allow_root=True):
        raise ValueError("GLPI returned an entity without a numeric id.")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"GLPI returned entity {entity_id} without a name.")
    parsed = {"id": entity_id, "name": name, "parent_id": entity_parent_id(row)}
    if entity_id != ROOT_ENTITY_ID and parsed["parent_id"] is None:
        raise ValueError(
            f"GLPI returned entity {entity_id} without a parent id; "
            "the visible tree is incomplete."
        )
    return parsed


async def list_visible_entities(glpi: GlpiClient) -> list[dict[str, Any]]:
    """Page through every entity the current profile can see.

    Fail closed when GLPI omits Content-Range, paging cannot finish, or a row
    is incomplete. GLPI ``total`` is the visible count, so a hidden sibling
    cannot be detected here.

    Raises:
        ValueError: If the visible list cannot be proven complete.
    """
    start = 0
    expected_total: int | None = None
    collected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    while True:
        page = await glpi.collection(
            ENTITY_COLLECTION, start=start, limit=ENTITY_LIST_PAGE_SIZE
        )
        if page.total is None:
            raise ValueError(
                "GLPI did not report a Content-Range total for the entity list. "
                "Refusing to create an entity without a complete visible tree."
            )
        if expected_total is None:
            expected_total = page.total
        elif page.total != expected_total:
            raise ValueError(
                "The entity list total changed while paging. "
                "Refusing to create an entity from an inconsistent snapshot."
            )
        if not page.rows:
            if start < expected_total:
                raise ValueError(
                    "The entity list ended before the reported total. "
                    "Refusing to create an entity from an incomplete view."
                )
            break
        for raw in page.rows:
            parsed = parse_entity_row(raw)
            if parsed["id"] in seen_ids:
                raise ValueError(
                    f"The entity list repeated id {parsed['id']} while paging."
                )
            seen_ids.add(parsed["id"])
            collected.append(parsed)
        start += len(page.rows)
        if start >= expected_total:
            break
        if len(page.rows) < ENTITY_LIST_PAGE_SIZE and start < expected_total:
            raise ValueError(
                "The entity list returned a short page before the reported "
                "total. Refusing to create an entity from an incomplete view."
            )

    if expected_total is None or len(collected) != expected_total:
        raise ValueError(
            "The visible entity list is incomplete "
            f"({len(collected)} rows, reported total {expected_total})."
        )
    return collected


def find_root(entities: list[dict[str, Any]]) -> dict[str, Any]:
    """Return Root from a complete visible list.

    Raises:
        ValueError: If Root id 0 is not in the list.
    """
    for entity in entities:
        if entity["id"] == ROOT_ENTITY_ID:
            return entity
    raise ValueError(
        "Root entity (id 0) is not visible to this GLPI profile. "
        "Refusing to create a child that the connector cannot place."
    )


def root_child_name_conflict(
    entities: list[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    """Return a visible Root child (or Root) whose name matches ``name``."""
    for entity in entities:
        is_root = entity["id"] == ROOT_ENTITY_ID
        is_root_child = entity["parent_id"] == ROOT_ENTITY_ID
        if (is_root or is_root_child) and names_match(entity["name"], name):
            return entity
    return None


def created_id(result: Any) -> int | None:
    """Read the new id from a create envelope or GLPI body.

    Root id 0, negative ids and booleans are not valid created children.
    """
    if not isinstance(result, dict):
        return None
    entity_id = result.get("id")
    if is_entity_id(entity_id):
        return entity_id
    nested = result.get("result")
    if isinstance(nested, dict) and is_entity_id(nested.get("id")):
        return nested["id"]
    return None


def create_payload(name: str) -> dict[str, Any]:
    """High-Level API body for a direct child of Root."""
    return {"name": name, "parent": {"id": ROOT_ENTITY_ID}}


async def read_root(glpi: GlpiClient) -> dict[str, Any]:
    """Prove Root is visible by reading it directly.

    Raises:
        ValueError: If Root cannot be read or the body is incomplete.
    """
    try:
        root = await glpi.get(f"{ENTITY_COLLECTION}/{ROOT_ENTITY_ID}")
    except GlpiAPIError as exc:
        raise ValueError(
            "Root entity (id 0) is not visible to this GLPI profile "
            f"(HTTP {exc.status}). Refusing to create a Root child."
        ) from exc
    parsed = parse_entity_row(root)
    if parsed["id"] != ROOT_ENTITY_ID:
        raise ValueError("GLPI did not return Root entity id 0.")
    return parsed


async def recover_after_ambiguous_write(
    glpi: GlpiClient, name: str
) -> dict[str, Any] | None:
    """Look for a Root child created by a write whose outcome is unknown."""
    entities = await list_visible_entities(glpi)
    find_root(entities)
    matches = [
        entity
        for entity in entities
        if entity["parent_id"] == ROOT_ENTITY_ID and names_match(entity["name"], name)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = [entity["id"] for entity in matches]
        raise ValueError(
            f"Several Root children are named {name!r} (IDs {ids}). "
            "Do not retry create; inspect the entity tree in GLPI."
        )
    return None


async def verify_created_entity(
    glpi: GlpiClient, entity_id: int, name: str
) -> dict[str, Any]:
    """Read back a created entity and check id, name and Root parent."""
    item = await glpi.get(f"{ENTITY_COLLECTION}/{entity_id}")
    parsed = parse_entity_row(item)
    id_ok = parsed["id"] == entity_id
    name_ok = names_match(parsed["name"], name)
    parent_ok = parsed["parent_id"] == ROOT_ENTITY_ID
    return {
        "entity": item if isinstance(item, dict) else parsed,
        "visibility_verified": id_ok,
        "id_verified": id_ok,
        "parent_verified": parent_ok,
        "name_verified": name_ok,
        "parsed": parsed,
    }


def success_envelope(
    *,
    entity_id: int,
    name: str,
    verification: dict[str, Any] | None,
    recovered: bool = False,
) -> dict[str, Any]:
    """Describe a create whose GLPI write succeeded."""
    envelope: dict[str, Any] = {
        "created": True,
        "id": entity_id,
        "name": name,
        "parent_id": ROOT_ENTITY_ID,
        "endpoint": ENTITY_COLLECTION,
        "recovered_from_ambiguous_write": recovered,
    }
    if verification is None:
        envelope.update(
            {
                "visibility_verified": False,
                "id_verified": False,
                "parent_verified": False,
                "ready_for_asset_placement": False,
                "message": (
                    f"Entity {entity_id} was created under Root, but the "
                    "connector could not read it back. Do not place assets "
                    "in it until an operator confirms the profile can see it."
                ),
            }
        )
        return envelope

    envelope["entity"] = verification["entity"]
    envelope["visibility_verified"] = verification["visibility_verified"]
    envelope["id_verified"] = verification["id_verified"]
    envelope["parent_verified"] = verification["parent_verified"]
    envelope["name_verified"] = verification["name_verified"]
    ready = (
        verification["id_verified"]
        and verification["parent_verified"]
        and verification["name_verified"]
    )
    envelope["ready_for_asset_placement"] = ready
    if ready:
        envelope["message"] = (
            f"Created Root child {entity_id} and verified its id and parent."
        )
    else:
        envelope["message"] = (
            f"Entity {entity_id} was created, but readback did not confirm "
            "the expected id, Root parent or name. Do not place assets in it "
            "until an operator inspects the entity in GLPI."
        )
    return envelope


async def create_root_child_entity(
    config: GlpiConfig,
    transport: httpx2.AsyncBaseTransport | None,
    name: str,
) -> dict[str, Any]:
    """Create one direct child of Root after fail-closed preflight checks."""
    if not config.inventory_mode:
        raise ValueError(
            "Root-child entity create is available only in inventory mode."
        )
    if not config.allow_root_entity_create:
        raise ValueError(
            "Root-child entity create is disabled. Set "
            "ALLOW_ROOT_ENTITY_CREATE=true to opt in."
        )
    if config.read_only_mode:
        raise ValueError("Read-only mode refuses entity creation.")

    normalized = normalize_entity_name(name)
    payload = create_payload(normalized)

    async with GlpiClient(config, transport=transport) as glpi:
        await read_root(glpi)
        entities = await list_visible_entities(glpi)
        find_root(entities)
        conflict = root_child_name_conflict(entities, normalized)
        if conflict is not None:
            raise ValueError(
                f"A visible Root-level entity named {conflict['name']!r} "
                f"already exists (id {conflict['id']}). Refusing to create "
                "a duplicate."
            )

        recovered = False
        try:
            created = await common.write(
                config,
                transport,
                "POST",
                ENTITY_COLLECTION,
                payload,
                "create",
                name=normalized,
                parent_id=ROOT_ENTITY_ID,
            )
        except AmbiguousWriteError:
            recovered_row = await recover_after_ambiguous_write(glpi, normalized)
            if recovered_row is None:
                raise
            created = {"id": recovered_row["id"]}
            recovered = True

        if config.dry_run_mode:
            return created

        entity_id = created_id(created)
        if entity_id is None:
            recovered_row = await recover_after_ambiguous_write(glpi, normalized)
            if recovered_row is None:
                raise ValueError(
                    "GLPI accepted the create but did not return an id, and "
                    "the new Root child is not visible. Do not retry until "
                    "the entity tree is inspected in GLPI."
                )
            entity_id = recovered_row["id"]
            recovered = True

        if not is_entity_id(entity_id):
            raise ValueError(
                "GLPI did not return a usable created entity id. "
                "Do not retry until the entity tree is inspected in GLPI."
            )

        try:
            verification = await verify_created_entity(glpi, entity_id, normalized)
        except READBACK_ERRORS:
            return success_envelope(
                entity_id=entity_id,
                name=normalized,
                verification=None,
                recovered=recovered,
            )
        return success_envelope(
            entity_id=entity_id,
            name=normalized,
            verification=verification,
            recovered=recovered,
        )
