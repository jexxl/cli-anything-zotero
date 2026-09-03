from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from cli_anything.zotero.core import jsbridge
from cli_anything.zotero.core.discovery import RuntimeContext

SEARCH_SCOPES = ("titleCreatorYear", "fields", "everything")
TRASH_MODES = ("exclude", "include", "only")
_ITEM_SUMMARY_FIELDS = (
    "itemID", "key", "libraryID", "typeName", "title", "creators", "date", "dateAdded", "DOI",
    "abstractNote", "hasPdf", "isAttachment", "isNote", "isAnnotation", "parentKey", "notePreview",
    "contentType", "resolvedPath", "annotationText", "annotationComment", "annotationPageLabel",
    "deleted", "ancestorDeleted", "effectiveDeleted",
)


def _item_summaries(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{field: item.get(field) for field in _ITEM_SUMMARY_FIELDS} for item in items]


def _live(runtime: RuntimeContext, operation: str, **params: Any) -> Any:
    if not runtime.connector_available:
        raise RuntimeError("Zotero must be running to read the library")
    result = jsbridge.JSBridgeClient(port=runtime.environment.port).catalog_read(operation, **params)
    if not result.get("ok"):
        raise RuntimeError(result.get("error") or "Zotero JS Bridge read failed")
    data = result.get("data")
    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(data.get("error") or "Zotero catalog read failed")
    return data


def resolve_library_id(runtime: RuntimeContext, library_ref: str | int | None) -> int | None:
    if library_ref is None:
        return None
    text = str(library_ref).strip()
    if text.upper().startswith("L"):
        text = text[1:]
    library = next((row for row in list_libraries(runtime) if str(row["libraryID"]) == text), None)
    if not library:
        raise RuntimeError(f"Library not found: {library_ref}")
    return int(library["libraryID"])


def default_library(runtime: RuntimeContext, library_id: int | None = None) -> int:
    current_library_id = resolve_library_id(runtime, library_id)
    if current_library_id is not None:
        return current_library_id
    user = next((row for row in list_libraries(runtime) if row.get("type") == "user"), None)
    library_id = int(user["libraryID"]) if user else None
    if library_id is None:
        raise RuntimeError("No Zotero libraries found")
    return library_id


def local_api_scope(runtime: RuntimeContext, library_id: int) -> str:
    library = next((row for row in list_libraries(runtime) if int(row["libraryID"]) == int(library_id)), None)
    if not library:
        raise RuntimeError(f"Library not found: {library_id}")
    if library["type"] == "user":
        return "/api/users/0"
    if library["type"] == "group":
        if library.get("groupID") is None:
            raise RuntimeError(f"Group ID not found for library: {library_id}")
        return f"/api/groups/{int(library['groupID'])}"
    raise RuntimeError(f"Unsupported library type for Zotero Local API: {library['type']}")


def list_libraries(runtime: RuntimeContext) -> list[dict[str, Any]]:
    return _live(runtime, "libraries") or []


def list_collections(runtime: RuntimeContext, library_id: int | None = None) -> list[dict[str, Any]]:
    return _live(runtime, "collections", libraryID=default_library(runtime, library_id)) or []


def find_collections(runtime: RuntimeContext, query: str, *, limit: int = 20, library_id: int | None = None) -> list[dict[str, Any]]:
    return _live(runtime, "collections", libraryID=default_library(runtime, library_id), query=query, limit=limit) or []


def collection_tree(runtime: RuntimeContext, library_id: int | None = None) -> list[dict[str, Any]]:
    collections = list_collections(runtime, library_id=library_id)
    children: dict[int | None, list[dict[str, Any]]] = {}
    for collection in collections:
        children.setdefault(collection.get("parentCollectionID"), []).append(collection)

    def build(parent_id: int | None) -> list[dict[str, Any]]:
        return [{**row, "children": build(row["collectionID"])} for row in children.get(parent_id, [])]

    return build(None)


def get_collection(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None) -> dict[str, Any]:
    if ref is None:
        raise RuntimeError("Collection reference required")
    library_id = resolve_library_id(runtime, library_id)
    library_ids = [library_id] if library_id is not None else [int(row["libraryID"]) for row in list_libraries(runtime)]
    matches = [
        found for candidate in library_ids
        if (found := _live(runtime, "collections", libraryID=candidate, ref=ref))
    ]
    if not matches:
        raise RuntimeError(f"Collection not found: {ref}")
    if len(matches) > 1:
        raise RuntimeError(f"Collection reference is ambiguous across libraries: {ref}. Specify --library.")
    return matches[0]


def collection_items(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None, *, trash: str = "exclude") -> list[dict[str, Any]]:
    collection = get_collection(runtime, ref, library_id=library_id)
    items = _live(runtime, "items", libraryID=int(collection["libraryID"]), collectionRef=collection["key"], trash=trash) or []
    return _item_summaries(items)


def get_selected(runtime: RuntimeContext, kind: str, library_id: int | None = None) -> dict[str, Any]:
    """Read a single GUI selection, then resolve it by its own library and key."""
    if kind not in {"item", "collection"}:
        raise ValueError(f"Unsupported selection: {kind}")
    selected = _live(runtime, "selection", kind=kind)
    if not selected:
        raise RuntimeError(f"No {kind} selected in Zotero. Select one or provide an ID/key.")
    if len(selected) != 1:
        raise RuntimeError(f"Multiple {kind}s selected in Zotero. Select exactly one or provide an ID/key.")
    selected = selected[0]
    if library_id is not None and resolve_library_id(runtime, library_id) != int(selected["libraryID"]):
        raise RuntimeError("GUI selection is outside the specified library.")
    getter = get_item if kind == "item" else get_collection
    return getter(runtime, selected["key"], library_id=int(selected["libraryID"]))


def list_items(runtime: RuntimeContext, library_id: int | None = None, limit: int | None = None, *, trash: str = "exclude") -> list[dict[str, Any]]:
    items = _live(runtime, "items", libraryID=default_library(runtime, library_id), limit=limit, trash=trash) or []
    return _item_summaries(items)


def find_items(
    runtime: RuntimeContext,
    query: str,
    *,
    collection_ref: str | None = None,
    limit: int = 20,
    exact_title: bool = False,
    search_scope: str = "fields",
    library_id: int | None = None,
    trash: str = "exclude",
) -> list[dict[str, Any]]:
    if search_scope not in SEARCH_SCOPES:
        raise ValueError(f"Unsupported item search scope: {search_scope}")

    collection = None
    if collection_ref:
        collection = get_collection(runtime, collection_ref, library_id=library_id)
    library_id = int(collection["libraryID"]) if collection else default_library(runtime, library_id)

    items = _live(
        runtime,
        "items",
        libraryID=library_id,
        collectionRef=collection["key"] if collection else None,
        query=query,
        exact=exact_title,
        searchScope=search_scope,
        limit=limit,
        trash=trash,
    ) or []
    return _item_summaries(items)


def get_item(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None) -> dict[str, Any]:
    if ref is None:
        raise RuntimeError("Item reference required")
    library_id = resolve_library_id(runtime, library_id)
    library_ids = [library_id] if library_id is not None else [int(row["libraryID"]) for row in list_libraries(runtime)]
    matches = [
        found for candidate in library_ids
        if (found := _live(runtime, "items", libraryID=candidate, ref=ref, trash="include"))
    ]
    if not matches:
        raise RuntimeError(f"Item not found: {ref}")
    if len(matches) > 1:
        raise RuntimeError(f"Item reference is ambiguous across libraries: {ref}. Specify --library.")
    return matches[0]


def item_children(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None, *, trash: str = "exclude", detail: bool = False) -> list[dict[str, Any]]:
    item = get_item(runtime, ref, library_id=library_id)
    children = _live(runtime, "items", libraryID=int(item["libraryID"]), parentRef=item["key"], trash=trash) or []
    return children if detail else _item_summaries(children)


def item_notes(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None, *, trash: str = "exclude", detail: bool = False) -> list[dict[str, Any]]:
    item = get_item(runtime, ref, library_id=library_id)
    notes = [row for row in item_children(runtime, item["key"], library_id=int(item["libraryID"]), trash=trash, detail=True) if row.get("isNote")]
    return notes if detail else _item_summaries(notes)


def item_attachments(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None, *, trash: str = "exclude", detail: bool = False) -> list[dict[str, Any]]:
    item = get_item(runtime, ref, library_id=library_id)
    attachments = [row for row in item_children(runtime, item["key"], library_id=int(item["libraryID"]), trash=trash, detail=True) if row.get("isAttachment")]
    return attachments if detail else _item_summaries(attachments)


def item_file(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None) -> dict[str, Any]:
    item = get_item(runtime, ref, library_id=library_id)
    target = item
    if item["typeName"] != "attachment":
        attachments = item_attachments(runtime, item["key"], library_id=int(item["libraryID"]), trash="include", detail=True)
        if not attachments:
            raise RuntimeError(f"No attachment file found for item: {item['key']}")
        target = attachments[0]
    resolved_path = target.get("resolvedPath")
    return {
        "itemID": target["itemID"],
        "key": target["key"],
        "title": target.get("title", ""),
        "contentType": target.get("contentType"),
        "path": target.get("attachmentPath"),
        "resolvedPath": resolved_path,
        "exists": bool(resolved_path and Path(resolved_path).exists()),
    }


def list_searches(runtime: RuntimeContext, library_id: int | None = None) -> list[dict[str, Any]]:
    return _live(runtime, "searches", libraryID=default_library(runtime, library_id)) or []


def get_search(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None) -> dict[str, Any]:
    if ref is None:
        raise RuntimeError("Search reference required")
    library_id = default_library(runtime, library_id)
    search = _live(runtime, "searches", libraryID=library_id, ref=ref)
    if not search:
        raise RuntimeError(f"Saved search not found: {ref}")
    return search


def search_items(runtime: RuntimeContext, ref: str | int | None, library_id: int | None = None, *, trash: str = "exclude") -> list[dict[str, Any]]:
    search = get_search(runtime, ref, library_id=library_id)
    items = _live(runtime, "search_items", libraryID=int(search["libraryID"]), ref=search["key"], trash=trash) or []
    return _item_summaries(items)


def list_tags(runtime: RuntimeContext, library_id: int | None = None, *, trash: str = "exclude") -> list[dict[str, Any]]:
    return _live(runtime, "tags", libraryID=default_library(runtime, library_id), trash=trash) or []


def tag_items(runtime: RuntimeContext, tag_ref: str | int, library_id: int | None = None, *, trash: str = "exclude") -> list[dict[str, Any]]:
    items = _live(runtime, "items", libraryID=default_library(runtime, library_id), tag=tag_ref, trash=trash) or []
    return _item_summaries(items)


def list_styles(runtime: RuntimeContext) -> list[dict[str, Any]]:
    styles_dir = runtime.environment.styles_dir
    if not styles_dir.exists():
        return []
    styles: list[dict[str, Any]] = []
    for path in sorted(styles_dir.glob("*.csl")):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            styles.append({"path": str(path), "id": None, "title": path.stem, "valid": False})
            continue
        style_id = None
        title = None
        for element in root.iter():
            tag = element.tag.split("}", 1)[-1]
            if tag == "id" and style_id is None:
                style_id = (element.text or "").strip() or None
            if tag == "title" and title is None:
                title = (element.text or "").strip() or None
        styles.append({"path": str(path), "id": style_id, "title": title or path.stem, "valid": True})
    return styles
