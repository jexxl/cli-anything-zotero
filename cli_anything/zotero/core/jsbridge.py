"""Zotero JavaScript execution bridge.

Two transport modes (auto-selected):
1. HTTP mode (preferred): POST to /cli-bridge/eval on Zotero's HTTP server.
   Zero UI, instant response, returns structured data.
   The endpoint is registered automatically by the CLI Bridge Zotero plugin.

2. AppleScript mode (deprecated, macOS-only fallback): GUI automation of
   Zotero's "Run JavaScript" dialog. Used only when the plugin is not
   installed and the platform is macOS.

Requirements: Zotero 11 running with the CLI Bridge plugin installed.
              Install via: zotero-cli app install-plugin

Usage::

    # Preferred: explicit port from runtime discovery
    bridge = JSBridgeClient(port=runtime.environment.port)
    bridge.search_fulltext("NAFLD", library_id=1)

    # Backward-compatible: uses default port 23119
    from cli_anything.zotero.core.jsbridge import execute_js
    execute_js("return Zotero.version")
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import warnings
from typing import Any

_DEFAULT_PORT = 23119
_RESULT_FILE = os.path.join(tempfile.gettempdir(), "zotero-cli-result.json")

_LOCALE = os.environ.get("ZOTERO_LOCALE", "en")


def _js(value: Any) -> str:
    """Serialize Python values as JavaScript literals without hand escaping."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

_DELETION_STATE_JS = (
    "function deletionState(i) { "
    "var p = i && i.parentItemID ? Zotero.Items.get(i.parentItemID) : null; "
    "var gp = p && p.parentItemID ? Zotero.Items.get(p.parentItemID) : null; "
    "var deleted = !!(i && i.deleted); "
    "var ancestorDeleted = !!((p && p.deleted) || (gp && gp.deleted)); "
    "return {deleted: deleted, ancestorDeleted: ancestorDeleted, effectiveDeleted: deleted || ancestorDeleted}; "
    "} "
)


def _trash_js(mode: str, value: str) -> str:
    if mode not in ("exclude", "include", "only"):
        raise ValueError(f"Unsupported trash mode: {mode}")
    effective = f"deletionState({value}).effectiveDeleted"
    return {"exclude": f"!{effective}", "include": "true", "only": effective}[mode]

_MENU_PATHS = {
    "en": 'click menu item "Run JavaScript" of menu "Developer" of menu item "Developer" of menu "Tools" of menu bar 1',
    "zh": 'click menu item "Run JavaScript" of menu "开发者" of menu item "开发者" of menu "工具" of menu bar 1',
}

# Registration JS — adds the /cli-bridge/eval HTTP endpoint to Zotero
_REGISTER_JS = (
    "var ep = function() {}; "
    "ep.prototype = {supportedMethods: ['POST'], supportedDataTypes: ['text/plain'], "
    "permitBookmarklet: false, "
    "init: async function(options) { "
    "try { var result = await eval('(async () => {' + options.data + '})()'); "
    "return [200, 'application/json', JSON.stringify(result)]; "
    "} catch(e) { return [500, 'application/json', JSON.stringify({error: e.message})]; } "
    "}}; "
    "Zotero.Server.Endpoints['/cli-bridge/eval'] = ep; "
    "return 'registered';"
)


# ── Private transport helpers ────────────────────────────────────────

def _check_applescript_platform() -> None:
    if sys.platform != "darwin":
        raise RuntimeError(
            "AppleScript is not available on this platform. "
            "Install the CLI Bridge plugin: zotero-cli app install-plugin"
        )


def _bridge_url(port: int) -> str:
    return f"http://localhost:{port}/cli-bridge/eval"


def _bridge_endpoint_active(port: int) -> bool:
    try:
        req = urllib.request.Request(
            _bridge_url(port),
            data=b"return 'ping';",
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _format_bridge_error(err: Any) -> str:
    """Normalize bridge/plugin error payloads into a non-empty string."""
    if err is None:
        return "unknown bridge error"
    if isinstance(err, str):
        text = err.strip()
        return text or "unknown bridge error"
    if isinstance(err, dict):
        for key in ("error", "message", "raw", "name"):
            value = err.get(key)
            if value:
                return str(value)
        try:
            dumped = json.dumps(err, ensure_ascii=False)
        except Exception:
            dumped = str(err)
        return dumped if dumped and dumped != "{}" else "unknown bridge error"
    return str(err)


def _execute_http(code: str, *, port: int, timeout: int = 30) -> dict:
    try:
        req = urllib.request.Request(
            _bridge_url(port),
            data=code.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = body
            return {"ok": True, "data": data, "error": None}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body)
        except json.JSONDecodeError:
            return {"ok": False, "data": None, "error": body or f"HTTP {e.code}"}
        # Plugin may return {error, name, stack, raw} — keep structured fields
        message = _format_bridge_error(err if isinstance(err, dict) else {"error": err})
        payload: dict[str, Any] = {"ok": False, "data": None, "error": message}
        if isinstance(err, dict):
            if err.get("name"):
                payload["error_name"] = err.get("name")
            if err.get("stack"):
                payload["error_stack"] = err.get("stack")
            if err.get("raw") and err.get("raw") != message:
                payload["error_raw"] = err.get("raw")
        return payload
    except TimeoutError as e:
        return {"ok": False, "data": None, "error": f"timed out: {e}"}
    except Exception as e:
        # urllib timeout often surfaces as URLError/timeout subclass
        msg = str(e)
        if "timed out" in msg.lower() or "timeout" in msg.lower():
            return {"ok": False, "data": None, "error": f"timed out: {msg}"}
        return {"ok": False, "data": None, "error": msg}


def _execute_applescript(code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
    _check_applescript_platform()

    if capture and os.path.exists(_RESULT_FILE):
        os.remove(_RESULT_FILE)

    js_code = _inject_result_capture(code) if capture else code
    escaped = js_code.replace("\\", "\\\\").replace('"', '\\"')

    menu_click = _MENU_PATHS.get(_LOCALE, _MENU_PATHS["en"])

    applescript = f'''
tell application "Zotero" to activate
delay 0.5
-- Close any existing Run JavaScript window first
tell application "System Events"
    tell process "zotero"
        set winNames to name of every window
        repeat with w in winNames
            if w contains "JavaScript" or w contains "javascript" then
                keystroke "w" using command down
                delay 0.3
            end if
        end repeat
    end tell
end tell
delay 0.3
tell application "System Events"
    tell process "zotero"
        {menu_click}
    end tell
end tell
delay 1.5
tell application "System Events"
    keystroke "a" using command down
    delay 0.3
    set the clipboard to "{escaped}"
    keystroke "v" using command down
    delay 0.5
    keystroke "r" using command down
end tell
delay {wait_seconds}
tell application "System Events"
    tell process "zotero"
        keystroke "w" using command down
    end tell
end tell
'''
    try:
        subprocess.run(
            ["osascript", "-e", applescript],
            capture_output=True, text=True, timeout=wait_seconds + 15,
        )
        if capture:
            return _read_result()
        return {"ok": True, "error": None}
    except subprocess.TimeoutExpired:
        return {"ok": False, "data": None, "error": "AppleScript timed out"}
    except Exception as e:
        return {"ok": False, "data": None, "error": str(e)}


def _inject_result_capture(code: str) -> str:
    safe_path = _RESULT_FILE.replace("\\", "/")
    return (
        f"var __r = await (async () => {{ {code} }})(); "
        f"await Zotero.File.putContentsAsync('{safe_path}', JSON.stringify(__r)); "
        f"return __r;"
    )


def _read_result() -> dict:
    try:
        with open(_RESULT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        os.remove(_RESULT_FILE)
        return {"ok": True, "data": data, "error": None}
    except FileNotFoundError:
        return {"ok": True, "data": None, "error": None}
    except json.JSONDecodeError:
        try:
            with open(_RESULT_FILE, "r", encoding="utf-8") as f:
                raw = f.read()
            os.remove(_RESULT_FILE)
            return {"ok": True, "data": raw, "error": None}
        except Exception as e:
            return {"ok": True, "data": None, "error": f"JSON decode error: {e}"}


# ── Client class ─────────────────────────────────────────────────────

class JSBridgeClient:
    """A JS Bridge client bound to a specific Zotero HTTP port.

    All JS Bridge operations go through ``execute_js``, which uses the port
    established at construction time.  This ensures Connector, Local API,
    and JS Bridge always talk to the same Zotero instance.
    """

    def __init__(self, port: int = _DEFAULT_PORT) -> None:
        self.port = port

    # ── Core ──────────────────────────────────────────────────────

    def bridge_endpoint_active(self) -> bool:
        return _bridge_endpoint_active(self.port)

    def ensure_bridge(self) -> dict:
        if self.bridge_endpoint_active():
            return {"ok": True, "data": "HTTP bridge already active", "error": None}

        if sys.platform == "darwin":
            warnings.warn(
                "AppleScript bridge registration is deprecated. "
                "Install the CLI Bridge plugin instead: "
                "zotero-cli app install-plugin",
                DeprecationWarning,
                stacklevel=2,
            )
            _execute_applescript(_REGISTER_JS, wait_seconds=4, capture=True)
            if self.bridge_endpoint_active():
                return {"ok": True, "data": "HTTP bridge registered via AppleScript (deprecated)", "error": None}
            return {"ok": False, "data": None, "error": "Failed to register HTTP bridge"}

        return {
            "ok": False,
            "data": None,
            "error": (
                "JS Bridge endpoint not available. "
                "Install the CLI Bridge plugin: zotero-cli app install-plugin, "
                "then restart Zotero."
            ),
        }

    def execute_js(self, code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
        """Execute JavaScript in Zotero via HTTP bridge (or AppleScript fallback)."""
        if self.bridge_endpoint_active():
            return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

        reg = self.ensure_bridge()
        if reg["ok"] and self.bridge_endpoint_active():
            return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

        if sys.platform == "darwin":
            return _execute_applescript(code, wait_seconds=wait_seconds, capture=capture)

        return reg

    def execute_js_http_required(self, code: str, *, wait_seconds: int = 3) -> dict:
        """Execute JavaScript only through the installed HTTP bridge plugin.

        DOCX zoterify uses this stricter path because GUI fallback cannot safely
        drive Zotero's word-processor integration state.
        """
        if not self.bridge_endpoint_active():
            return {
                "ok": False,
                "data": None,
                "error": (
                    "CLI Bridge endpoint is not active. Run: zotero-cli app install-plugin, "
                    "restart Zotero, then verify with: zotero-cli app plugin-status"
                ),
            }
        return _execute_http(code, port=self.port, timeout=max(wait_seconds, 10))

    def catalog_read(self, operation: str, **params: Any) -> dict:
        """Read live Zotero catalog data without opening zotero.sqlite externally."""
        js = "var input = " + _js({"operation": operation, **params}) + "; " + r"""
            function effectiveDeleted(i) {
                var p = i && i.parentItemID ? Zotero.Items.get(i.parentItemID) : null;
                var gp = p && p.parentItemID ? Zotero.Items.get(p.parentItemID) : null;
                return !!(i && (i.deleted || (p && p.deleted) || (gp && gp.deleted)));
            }
            function visible(i) {
                var deleted = effectiveDeleted(i);
                return input.trash === 'include' || (input.trash === 'only' ? deleted : !deleted);
            }
            async function itemRow(i) {
                var data = i.toJSON();
                var typeName = data.itemType;
                delete data.itemType;
                delete data.parentItem;
                delete data.note;
                var p = i.parentItemID ? Zotero.Items.get(i.parentItemID) : null;
                var gp = p && p.parentItemID ? Zotero.Items.get(p.parentItemID) : null;
                var path = null;
                if (i.isAttachment()) {
                    try { path = await i.getFilePathAsync(); } catch (e) {}
                }
                var collections = (i.getCollections ? i.getCollections() : []).map(id => {
                    var c = Zotero.Collections.get(id);
                    return c ? {collectionID:c.id, key:c.key, collectionName:c.name} : {collectionID:id};
                });
                var hasPdf = i.isRegularItem() && i.getAttachments(true).some(id => {
                    var a = Zotero.Items.get(id);
                    return a && !effectiveDeleted(a) && a.attachmentContentType === 'application/pdf';
                });
                var hasTrashedPdf = i.isRegularItem() && i.getAttachments(true).some(id => {
                    var a = Zotero.Items.get(id);
                    return a && effectiveDeleted(a) && a.attachmentContentType === 'application/pdf';
                });
                var noteContent = i.isNote() ? i.getNote() : null;
                var noteText = noteContent ? noteContent.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim() : null;
                return Object.assign({}, data, {
                    itemID:i.id, key:i.key, libraryID:i.libraryID, itemTypeID:i.itemTypeID,
                    typeName:typeName, title:i.getField('title') || '', DOI:i.getField('DOI') || '',
                    date:i.getField('date') || '', dateAdded:i.dateAdded, dateModified:i.dateModified,
                    creators:data.creators || [],
                    tags:(data.tags || []).map(t => ({name:t.tag || t.name || String(t), type:t.type || 0})),
                    collections:collections, parentItemID:i.parentItemID || null, parentKey:p ? p.key : null,
                    isAttachment:i.isAttachment(), isNote:i.isNote(), isAnnotation:i.isAnnotation(),
                    deleted:!!i.deleted,
                    ancestorDeleted:!!((p && p.deleted) || (gp && gp.deleted)),
                    effectiveDeleted:effectiveDeleted(i), hasPdf:hasPdf, hasTrashedPdf:hasTrashedPdf,
                    contentType:i.isAttachment() ? i.attachmentContentType : null,
                    attachmentPath:i.isAttachment() ? i.attachmentPath : null,
                    resolvedPath:path, linkMode:i.isAttachment() ? i.attachmentLinkMode : null,
                    noteContent:noteContent, noteText:noteText, notePreview:noteText ? noteText.substring(0, 240) : null
                });
            }
            async function itemRows(items) {
                var rows = [];
                for (var i of items.filter(Boolean)) if (visible(i)) rows.push(await itemRow(i));
                return rows;
            }
            function resolveItem(ref, libraryID) {
                if (ref === null || ref === undefined) return null;
                var item = /^\d+$/.test(String(ref)) ? Zotero.Items.get(Number(ref))
                    : Zotero.Items.getByLibraryAndKey(libraryID, String(ref));
                return item && item.libraryID === libraryID ? item : null;
            }
            function resolveCollection(ref, libraryID) {
                if (ref === null || ref === undefined) return null;
                var col = /^\d+$/.test(String(ref)) ? Zotero.Collections.get(Number(ref))
                    : Zotero.Collections.getByLibraryAndKey(libraryID, String(ref));
                return col && col.libraryID === libraryID ? col : null;
            }
            if (input.operation === 'selection') {
                var pane = Zotero.getActiveZoteroPane();
                if (!pane) return {ok:false, error:'No active Zotero library window.'};
                var selected = input.kind === 'item' ? pane.getSelectedItems() : pane.getSelectedCollections();
                return selected.filter(Boolean).map(o => ({key:o.key, libraryID:o.libraryID}));
            }
            if (input.operation === 'libraries') {
                return Zotero.Libraries.getAll().map(l => ({
                    libraryID:l.libraryID, type:l.libraryType, name:l.name, editable:!!l.editable,
                    filesEditable:!!l.filesEditable, version:l.libraryVersion, lastSync:l.lastSync,
                    groupID:l.libraryType === 'group' ? Zotero.Groups.getGroupIDFromLibraryID(l.libraryID) : null
                }));
            }
            if (input.operation === 'collections') {
                var cols = Zotero.Collections.getByLibrary(input.libraryID, true, true);
                var rows = cols.map(c => {
                    var items = c.getChildItems(true, true).map(id => Zotero.Items.get(id)).filter(Boolean);
                    var active = items.filter(i => !effectiveDeleted(i)).length;
                    var trashed = items.length - active;
                    return {collectionID:c.id, key:c.key, collectionName:c.name,
                        parentCollectionID:c.parentID || null, parentKey:c.parentKey || null,
                        libraryID:c.libraryID, version:c.version, deleted:!!c.deleted,
                        activeItemCount:active, trashedItemCount:trashed, itemCount:active};
                });
                if (input.ref !== undefined && input.ref !== null) {
                    var col = resolveCollection(input.ref, input.libraryID);
                    return col ? rows.find(r => r.collectionID === col.id) || null : null;
                }
                rows = rows.filter(r => !r.deleted);
                if (input.query) rows = rows.filter(r => r.collectionName.toLowerCase().includes(String(input.query).toLowerCase()));
                return rows.slice(0, input.limit || rows.length);
            }
            if (input.operation === 'items') {
                var items;
                if (input.ref !== undefined && input.ref !== null) {
                    var item = resolveItem(input.ref, input.libraryID);
                    return item && visible(item) ? await itemRow(item) : null;
                }
                if (input.parentRef !== undefined && input.parentRef !== null) {
                    var parent = resolveItem(input.parentRef, input.libraryID);
                    if (!parent) return [];
                    var ids = parent.isFileAttachment() ? parent.getAnnotations(true).map(a => a.id)
                        : parent.isRegularItem() ? parent.getNotes(true).concat(parent.getAttachments(true)) : [];
                    items = ids.map(id => Zotero.Items.get(id));
                } else if (input.collectionRef !== undefined && input.collectionRef !== null) {
                    var collection = resolveCollection(input.collectionRef, input.libraryID);
                    if (!collection) return [];
                    items = collection.getChildItems(true, true).map(id => Zotero.Items.get(id));
                    var descendants = [];
                    for (var scopedItem of items.filter(Boolean)) {
                        var attachmentIDs = scopedItem.isRegularItem() ? scopedItem.getAttachments(true) : [];
                        descendants.push(...(scopedItem.isRegularItem() ? scopedItem.getNotes(true) : []), ...attachmentIDs);
                        for (var attachmentID of attachmentIDs) {
                            var attachment = Zotero.Items.get(attachmentID);
                            if (attachment && attachment.isFileAttachment()) descendants.push(...attachment.getAnnotations(true).map(a => a.id));
                        }
                    }
                    items.push(...descendants.map(id => Zotero.Items.get(id)));
                } else {
                    items = await Zotero.Items.getAll(input.libraryID, false, true, false);
                }
                if (input.tag) {
                    var tagName = /^\d+$/.test(String(input.tag)) ? Zotero.Tags.getName(Number(input.tag)) : String(input.tag);
                    items = items.filter(i => i.hasTag(tagName));
                }
                if (input.query) {
                    var q = String(input.query).toLowerCase();
                    if (input.exact) {
                        items = items.filter(i => (i.getField('title') || '').toLowerCase() === q);
                    } else {
                        var quicksearch = new Zotero.Search();
                        quicksearch.libraryID = input.libraryID;
                        quicksearch.addCondition('quicksearch-' + input.searchScope, 'contains', String(input.query));
                        var matches = new Set(await quicksearch.search());
                        items = items.filter(i => matches.has(i.id));
                    }
                }
                var rows = await itemRows(items);
                return rows.slice(0, input.limit || rows.length);
            }
            if (input.operation === 'searches') {
                var searches = Zotero.Searches.getByLibrary(input.libraryID).map(s => ({
                    savedSearchID:s.id, key:s.key, savedSearchName:s.name,
                    libraryID:s.libraryID, version:s.version, deleted:!!s.deleted,
                    conditions:Object.values(s.getConditions())
                }));
                if (input.ref === undefined || input.ref === null) return searches.filter(s => !s.deleted);
                var search = /^\d+$/.test(String(input.ref)) ? Zotero.Searches.get(Number(input.ref))
                    : Zotero.Searches.getByLibraryAndKey(input.libraryID, String(input.ref));
                return search ? searches.find(s => s.savedSearchID === search.id) || null : null;
            }
            if (input.operation === 'search_items') {
                var search = /^\d+$/.test(String(input.ref)) ? Zotero.Searches.get(Number(input.ref))
                    : Zotero.Searches.getByLibraryAndKey(input.libraryID, String(input.ref));
                if (!search) return null;
                return await itemRows((await search.search()).map(id => Zotero.Items.get(id)));
            }
            if (input.operation === 'tags') {
                var items = await Zotero.Items.getAll(input.libraryID, false, true, false);
                var counts = new Map();
                for (var item of items.filter(visible)) for (var tag of item.getTags()) {
                    var name = tag.tag || String(tag); counts.set(name, (counts.get(name) || 0) + 1);
                }
                return [...counts].sort((a,b) => Zotero.localeCompare(a[0], b[0])).map(([name,count]) => ({name:name, itemCount:count}));
            }
            return {ok:false, code:'UNSUPPORTED_READ', error:'Unsupported catalog operation: ' + input.operation};
        """
        return self.execute_js(js, wait_seconds=20)

    # ── Item operations ───────────────────────────────────────────

    def attach_pdf(self, item_key: str, pdf_path: str, *, library_id: int = 1) -> dict:
        abs_path = os.path.abspath(pdf_path)
        if not os.path.isfile(abs_path):
            return {"ok": False, "error": f"File not found: {abs_path}"}
        js = (
            f"var key = {_js(item_key)}; var item = Zotero.Items.getByLibraryAndKey({library_id}, key); "
            "if (!item) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Item not found: ' + key}; } "
            f"var att = await Zotero.Attachments.importFromFile({{file: {_js(abs_path)}, parentItemID: item.id}}); "
            f"return 'OK: ' + att.key + ' attached to ' + item.getField('title').substring(0,60);"
        )
        return self.execute_js(js, wait_seconds=4)

    def find_pdf(self, item_key: str, *, library_id: int = 1, timeout: int = 30) -> dict:
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, {_js(item_key)}); "
            "if (!item) { return 'ERROR: item not found'; } "
            f"var att = await Zotero.Attachments.addAvailablePDF(item); "
            f"return att ? 'FOUND: ' + att.key : 'NOT_FOUND: no PDF available for ' + item.getField('title').substring(0,60);"
        )
        result = self.execute_js(js, wait_seconds=timeout)

        if result.get("ok") or (result.get("error") and "timed out" not in str(result.get("error", "")).lower()):
            return result

        check_js = (
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, {_js(item_key)}); "
            "if (!item) { return 'ERROR: item not found'; } "
            f"var aids = item.getAttachments(); "
            f"for (var id of aids) {{ var a = Zotero.Items.get(id); "
            f"  if (a && a.attachmentContentType === 'application/pdf') "
            f"    return 'FOUND: ' + a.key; }} "
            f"return 'TIMEOUT: PDF lookup timed out after {timeout}s and no PDF attachment found yet. "
            f"Zotero may still be downloading — retry shortly or check Zotero manually.';"
        )
        return self.execute_js(check_js, wait_seconds=10)

    def update_item_fields(
        self,
        item_key: str,
        fields_dict: dict[str, str],
        *,
        item_type: str | None = None,
        library_id: int = 1,
    ) -> dict:
        if not fields_dict and not item_type:
            return {"ok": False, "error": "No fields or item type provided"}
        js = (
            f"var input = {_js({'key': item_key, 'fields': fields_dict, 'itemType': item_type})}; "
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, input.key); "
            "if (!item) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Item not found: ' + input.key}; } "
            "if ('itemType' in input.fields || 'itemTypeID' in input.fields) "
            "  return {ok:false, code:'INVALID_FIELD', error:'Use --type to change the item type'}; "
            "if (input.itemType) { "
            "  var typeID = Zotero.ItemTypes.getID(input.itemType); "
            "  if (!typeID) return {ok:false, code:'INVALID_ITEM_TYPE', error:'Unknown item type: ' + input.itemType}; "
            "  var typeName = Zotero.ItemTypes.getName(typeID); "
            "  if (!item.isRegularItem() || ['attachment','note','annotation'].includes(typeName)) "
            "    return {ok:false, code:'INVALID_ITEM_TYPE_CHANGE', error:'Item types can only be changed between regular item types'}; "
            "  for (var field of Object.keys(input.fields)) { "
            "    var fieldID = Zotero.ItemFields.getID(field); "
            "    if (!fieldID || !Zotero.ItemFields.isValidForType(fieldID, typeID)) "
            "      return {ok:false, code:'INVALID_FIELD', error:'Field is not valid for ' + typeName + ': ' + field}; "
            "  } "
            "  item.setType(typeID); "
            "} "
            "for (var [field, value] of Object.entries(input.fields)) item.setField(field, value); "
            f"await item.saveTx(); "
            f"return 'OK: updated ' + item.getField('title').substring(0,60) + "
            f"  (input.itemType ? ' (type: ' + item.itemType + '; incompatible fields may have been removed)' : '');"
        )
        return self.execute_js(js, wait_seconds=4)

    def manage_tags(self, item_key: str, add_tags: list[str], remove_tags: list[str], *, library_id: int = 1) -> dict:
        if not add_tags and not remove_tags:
            return {"ok": False, "error": "No tags to add or remove"}
        js = (
            f"var input = {_js({'key': item_key, 'add': add_tags, 'remove': remove_tags})}; "
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, input.key); "
            "if (!item) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Item not found: ' + input.key}; } "
            "for (var tag of input.add) item.addTag(tag); for (var tag of input.remove) item.removeTag(tag); "
            f"await item.saveTx(); "
            f"return 'OK: tags updated for ' + item.getField('title').substring(0,60);"
        )
        return self.execute_js(js, wait_seconds=4)

    def manage_tags_many(self, entries: list[dict], *, library_id: int = 1) -> dict:
        """Add or remove tags on multiple items in one bridge call.

        Args:
            entries: Items formatted as ``{"key": str, "add": [str], "remove": [str]}``.
            library_id: Target Zotero library ID.

        Returns:
            Bridge transport envelope whose ``data`` holds one result dict per entry.
        """
        payload = [
            {'key': str(e['key']), 'add': list(e.get('add') or []), 'remove': list(e.get('remove') or [])}
            for e in entries
        ]
        js = (
            f"var LIB = {int(library_id)}; var entries = {_js(payload)}; var out = []; "
            "for (var e of entries) { try { "
            "  var item = Zotero.Items.getByLibraryAndKey(LIB, e.key); "
            "  if (!item) { out.push({key: e.key, ok: false, error: 'item not found'}); continue; } "
            "  for (var t of e.add) { item.addTag(t); } "
            "  for (var t of e.remove) { item.removeTag(t); } "
            "  var changed = item.hasChanged(); "
            "  if (changed) { await item.saveTx(); } "
            "  out.push({key: e.key, ok: true, changed: changed, "
            "    title: (item.getField('title') || '').substring(0, 60)}); "
            "} catch (err) { out.push({key: e.key, ok: false, error: String(err && err.message || err)}); } } "
            "return out;"
        )
        return self.execute_js(js, wait_seconds=max(10, len(payload) // 2))

    def add_child_note(self, item_key: str, note_html: str, *, library_id: int = 1) -> dict:
        """Create a child note attached to a regular item via the JS bridge.

        Args:
            item_key: Parent regular item key.
            note_html: Rendered HTML note content.
            library_id: Target Zotero library ID.

        Returns:
            Bridge transport envelope with created note key, itemID, and parent title.
        """
        js = (
            f"var key = {_js(item_key)}; var parent = Zotero.Items.getByLibraryAndKey({int(library_id)}, key); "
            "if (!parent) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Parent item not found: ' + key}; } "
            "if (!parent.isRegularItem()) { return {ok:false, code:'NOT_REGULAR_ITEM', "
            "  error:'Child notes can only be attached to top-level bibliographic items'}; } "
            "var note = new Zotero.Item('note'); "
            f"note.libraryID = {int(library_id)}; "
            "note.parentItemID = parent.id; "
            f"note.setNote({_js(note_html)}); "
            "await note.saveTx(); "
            "return {key: note.key, itemID: note.id, title: (parent.getField('title') || '').substring(0, 60)};"
        )
        return self.execute_js(js, wait_seconds=5)

    def trash_item(self, item_key: str, *, library_id: int = 1) -> dict:
        js = (
            f"var key = {_js(item_key)}; var item = Zotero.Items.getByLibraryAndKey({library_id}, key); "
            "if (!item) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Item not found: ' + key}; } "
            "await Zotero.Items.trashTx(item.id); "
            "return {ok:true, action:'item_trash', key:item.key, deleted:true};"
        )
        return self.execute_js(js, wait_seconds=4)

    def restore_item(self, item_key: str, *, library_id: int = 1) -> dict:
        return self.restore_trash_object("item", item_key, library_id=library_id)

    def restore_trash_object(self, object_type: str, key: str, *, library_id: int = 1) -> dict:
        resolvers = {
            "item": "Zotero.Items.getByLibraryAndKey",
            "collection": "Zotero.Collections.getByLibraryAndKey",
            "search": "Zotero.Searches.getByLibraryAndKey",
        }
        if object_type not in resolvers:
            raise ValueError(f"Unsupported trash object type: {object_type}")
        js = (
            f"var objectType = {_js(object_type)}; var key = {_js(key)}; "
            f"var obj = {resolvers[object_type]}({library_id}, key); "
            "if (!obj) return {ok:false, code:'OBJECT_NOT_FOUND', error:objectType + ' not found: ' + key}; "
            "if (!obj.deleted) return {ok:false, code:'NOT_TRASHED', error:objectType + ' is not directly in trash: ' + key}; "
            "var ancestor = obj, deletedAncestor = null; "
            "while (objectType === 'item' && ancestor.parentItemID) { ancestor = Zotero.Items.get(ancestor.parentItemID); if (ancestor && ancestor.deleted) { deletedAncestor = ancestor; break; } } "
            "while (objectType === 'collection' && ancestor.parentID) { ancestor = Zotero.Collections.get(ancestor.parentID); if (ancestor && ancestor.deleted) { deletedAncestor = ancestor; break; } } "
            "if (deletedAncestor) return {ok:false, code:'ANCESTOR_TRASHED', error:'Restore the parent first: ' + deletedAncestor.key, parentKey:deletedAncestor.key}; "
            "var toRestore = [obj]; "
            "if (objectType === 'item' && obj.isRegularItem()) { var childIDs = obj.getNotes(true).concat(obj.getAttachments(true)); toRestore.push(...Zotero.Items.get(childIDs)); } "
            "if (objectType === 'collection') { var descendantIDs = obj.getDescendents(false, 'collection', true).map(c => c.id); toRestore.push(...Zotero.Collections.get(descendantIDs)); } "
            "var restored = 0; await Zotero.DB.executeTransaction(async () => { for (var candidate of toRestore) { if (candidate.deleted) { candidate.deleted = false; await candidate.save(); restored++; } } }); "
            "return {ok:true, action:'trash_restore', objectType:objectType, key:obj.key, deleted:false, restored:restored};"
        )
        return self.execute_js(js, wait_seconds=4)

    def erase_item(self, item_key: str, *, library_id: int = 1) -> dict:
        js = (
            f"var key = {_js(item_key)}; var item = Zotero.Items.getByLibraryAndKey({library_id}, key); "
            "if (!item) { return {ok:false, code:'ITEM_NOT_FOUND', error:'Item not found: ' + key}; } "
            "await item.eraseTx(); return {ok:true, action:'item_erase', key:key};"
        )
        return self.execute_js(js, wait_seconds=4)

    def list_trash(self, *, object_type: str = "all", library_id: int = 1) -> dict:
        if object_type not in {"all", "item", "collection", "search"}:
            raise ValueError(f"Unsupported trash object type: {object_type}")
        js = (
            f"var objectType = {_js(object_type)}, rows = []; "
            f"if (objectType === 'all' || objectType === 'item') {{ var ids = await Zotero.Items.getDeleted({library_id}, true); "
            "var objects = await Zotero.Items.getAsync(ids); rows.push(...objects.map(i => ({objectType:'item', key:i.key, "
            "itemType:Zotero.ItemTypes.getName(i.itemTypeID), title:i.getField('title'), deleted:!!i.deleted}))); } "
            f"if (objectType === 'all' || objectType === 'collection') {{ var ids = await Zotero.Collections.getDeleted({library_id}, true); "
            "var objects = await Zotero.Collections.getAsync(ids); rows.push(...objects.map(c => ({objectType:'collection', key:c.key, name:c.name, deleted:!!c.deleted}))); } "
            f"if (objectType === 'all' || objectType === 'search') {{ var ids = await Zotero.Searches.getDeleted({library_id}, true); "
            "var objects = await Zotero.Searches.getAsync(ids); rows.push(...objects.map(s => ({objectType:'search', key:s.key, name:s.name, deleted:!!s.deleted}))); } "
            "return {ok:true, action:'trash_list', count:rows.length, objects:rows};"
        )
        return self.execute_js(js, wait_seconds=8)

    def empty_trash(self, *, library_id: int = 1) -> dict:
        js = (
            f"var searchIDs = await Zotero.Searches.getDeleted({library_id}, true); "
            f"var collectionIDs = await Zotero.Collections.getDeleted({library_id}, true); "
            "await Zotero.Searches.erase(searchIDs); await Zotero.Collections.erase(collectionIDs); "
            f"var itemCount = await Zotero.Items.emptyTrash({library_id}); await Zotero.purgeDataObjects(); "
            "return {ok:true, action:'trash_empty', count:itemCount + collectionIDs.length + searchIDs.length, "
            "erased:{items:itemCount, collections:collectionIDs.length, searches:searchIDs.length}};"
        )
        return self.execute_js(js, wait_seconds=30)

    def find_duplicates(
        self,
        *,
        limit: int = 50,
        library_id: int = 1,
        year_tolerance: int = 1,
        timeout: int = 60,
    ) -> dict:
        """Find duplicate clusters using public Zotero APIs only."""
        from cli_anything.zotero.core import duplicates as duplicates_mod

        return duplicates_mod.find_duplicates(
            self,
            library_id=library_id,
            limit=limit,
            year_tolerance=year_tolerance,
            timeout=timeout,
        )

    def get_annotations(self, item_key: str, *, library_id: int = 1, trash: str = "exclude") -> dict:
        trash_filter = _trash_js(trash, "a")
        js = (
            _DELETION_STATE_JS +
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, {_js(item_key)}); "
            "if (!item) { return 'ERROR: item not found'; } "
            f"if (item.isAttachment && item.isAttachment()) {{ "
            f"  var parent = Zotero.Items.get(item.parentItemID); "
            f"  if (!parent) {{ return 'ERROR: attachment has no parent item'; }} "
            f"  item = parent; "
            f"}} "
            f"var attIDs = item.getAttachments(true); "
            f"var allAnnots = []; "
            f"for (var aid of attIDs) {{ "
            f"  var att = Zotero.Items.get(aid); "
            f"  if (att && att.isFileAttachment && att.isFileAttachment()) {{ "
            f"    try {{ var annots = att.getAnnotations(true); "
            f"      allAnnots = allAnnots.concat(annots.filter(a => {trash_filter}).map(a => ({{...deletionState(a), type: a.annotationType, "
            f"        text: (a.annotationText || '').substring(0, 200), "
            f"        comment: a.annotationComment || '', color: a.annotationColor || '', "
            f"        page: a.annotationPageLabel || ''}})));  "
            f"    }} catch(e) {{}} "
            f"  }} "
            f"}} "
            f"return {{count: allAnnots.length, annotations: allAnnots}};"
        )
        return self.execute_js(js, wait_seconds=5)

    # ── Import operations ─────────────────────────────────────────

    @staticmethod
    def _build_post_import_js(collection_key: str | None, tags: list[str] | None, library_id: int) -> str:
        parts: list[str] = []
        if collection_key:
            parts.append(
                f"var col = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
                f"if (col) {{ item.addToCollection(col.id); }}"
            )
        if tags:
            for t in tags:
                parts.append(f"item.addTag({_js(t)});")
        if collection_key or tags:
            parts.append("await item.saveTx();")
        return " ".join(parts)

    def import_from_doi(self, doi: str, *, collection_key: str | None = None, tags: list[str] | None = None, library_id: int = 1) -> dict:
        """Import by DOI via Zotero Translate.Search.

        Returns a transport envelope ``{ok, data, error}``. On HTTP success,
        ``data`` is a structured payload::

            {ok, code?, key?, title?, DOI?, source?, error?}

        Callers should inspect ``data.ok`` (application-level), not only transport ``ok``.
        """
        doi_js = _js(doi)
        post_import_js = self._build_post_import_js(collection_key, tags, library_id)
        js = (
            "try { "
            f"var translate = new Zotero.Translate.Search(); "
            f"translate.setIdentifier({{DOI: {doi_js}}}); "
            f"var translators = await translate.getTranslators(); "
            f"if (!translators || !translators.length) {{ "
            f"  return {{ok:false, code:'NO_TRANSLATOR', error:'No DOI translators available', DOI:{doi_js}}}; "
            f"}} "
            f"translate.setTranslator(translators); "
            f"var items = await translate.translate({{libraryID: {library_id}}}); "
            f"if (!items || !items.length) {{ "
            f"  return {{ok:false, code:'TRANSLATOR_EMPTY', error:'No items returned from any translator', DOI:{doi_js}}}; "
            f"}} "
            f"var item = items[0]; "
            f"{post_import_js} "
            f"return {{ok:true, code:'IMPORTED', key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || {doi_js}, source:'zotero-translator'}}; "
            "} catch (e) { "
            "  return {ok:false, code:'TRANSLATOR_ERROR', error: (e && (e.message || e.toString && e.toString()) || String(e)), "
            "          name: e && e.name || null, stack: e && e.stack ? String(e.stack).slice(0,500) : null}; "
            "}"
        )
        return self.execute_js(js, wait_seconds=45)

    def import_from_pmid(self, pmid: str, *, collection_key: str | None = None, tags: list[str] | None = None, library_id: int = 1) -> dict:
        pmid_js = _js(pmid)
        post_import_js = self._build_post_import_js(collection_key, tags, library_id)
        js = (
            "try { "
            f"var translate = new Zotero.Translate.Search(); "
            f"translate.setIdentifier({{PMID: {pmid_js}}}); "
            f"var translators = await translate.getTranslators(); "
            f"if (!translators || !translators.length) {{ "
            f"  return {{ok:false, code:'NO_TRANSLATOR', error:'No PMID translators available', PMID:{pmid_js}}}; "
            f"}} "
            f"translate.setTranslator(translators); "
            f"var items = await translate.translate({{libraryID: {library_id}}}); "
            f"if (!items || !items.length) {{ "
            f"  return {{ok:false, code:'TRANSLATOR_EMPTY', error:'No items returned from any translator', PMID:{pmid_js}}}; "
            f"}} "
            f"var item = items[0]; "
            f"{post_import_js} "
            f"return {{ok:true, code:'IMPORTED', key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || '', source:'zotero-translator'}}; "
            "} catch (e) { "
            "  return {ok:false, code:'TRANSLATOR_ERROR', error: (e && (e.message || e.toString && e.toString()) || String(e)), "
            "          name: e && e.name || null, stack: e && e.stack ? String(e.stack).slice(0,500) : null}; "
            "}"
        )
        return self.execute_js(js, wait_seconds=45)

    def find_items_by_doi(self, doi: str, *, library_id: int = 1, limit: int = 20) -> dict:
        """Search library items by DOI field (via Zotero.Search)."""
        js = (
            f"var s = new Zotero.Search(); "
            f"s.libraryID = {library_id}; "
            f"s.addCondition('DOI', 'is', {_js(doi)}); "
            f"var ids = await s.search(); "
            f"var items = await Zotero.Items.getAsync(ids); "
            f"return items.filter(i => i.isRegularItem() && !i.deleted).slice(0, {int(limit)}).map(i => ({{"
            f"key: i.key, title: i.getField('title'), DOI: i.getField('DOI'), "
            f"date: i.getField('date')"
            f"}}));"
        )
        return self.execute_js(js, wait_seconds=10)

    def list_items_missing_pdf(self, collection_key: str, *, library_id: int = 1) -> dict:
        """Return regular items in a collection that lack a PDF attachment."""
        js = (
            f"var c = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!c) { return {ok:false, error:'collection not found'}; } "
            "var ids = c.getChildItems(true); "
            "var items = ids.map(id => Zotero.Items.get(id)).filter(i => i && !i.deleted && i.isRegularItem && i.isRegularItem()); "
            "var missing = []; "
            "for (var item of items) { "
            "  var aids = item.getAttachments(); "
            "  var hasPdf = false; "
            "  for (var aid of aids) { "
            "    var a = Zotero.Items.get(aid); "
            "    if (a && !a.deleted && a.attachmentContentType === 'application/pdf') { hasPdf = true; break; } "
            "  } "
            "  if (!hasPdf) { "
            "    missing.push({key: item.key, title: item.getField('title'), DOI: item.getField('DOI') || ''}); "
            "  } "
            "} "
            "return {ok:true, total: items.length, missing: missing, missing_count: missing.length};"
        )
        return self.execute_js(js, wait_seconds=15)

    # ── Search operations ─────────────────────────────────────────

    def search_fulltext(self, query: str, *, limit: int = 10, library_id: int = 1, trash: str = "exclude") -> dict:
        trash_filter = _trash_js(trash, "i")
        js = (
            _DELETION_STATE_JS +
            f"var s = new Zotero.Search(); "
            f"s.libraryID = {library_id}; "
            f"s.addCondition('fulltextContent', 'contains', {_js(query)}); "
            f"var ids = await s.search(); "
            f"var items = await Zotero.Items.getAsync(ids); "
            f"return items.filter(i => {trash_filter}).slice(0, {limit}).map(i => ({{...deletionState(i), key: i.key, title: i.getField('title'), date: i.getField('date')}}));"
        )
        return self.execute_js(js, wait_seconds=8)

    def search_annotations(self, query: str = "", *, colors: list[str] | None = None, limit: int = 20, library_id: int = 1, trash: str = "exclude") -> dict:
        if query:
            search_cond = f"s.addCondition('annotationText', 'contains', {_js(query)});"
        else:
            search_cond = "s.addCondition('itemType', 'is', 'annotation');"

        color_filter = "true"
        if colors:
            color_list = _js(colors)
            color_filter = f"{color_list}.includes(a.annotationColor)"
        trash_filter = _trash_js(trash, "a")

        js = (
            _DELETION_STATE_JS +
            f"var s = new Zotero.Search(); s.libraryID = {library_id}; "
            f"{search_cond} "
            f"var ids = await s.search(); "
            f"var annots = await Zotero.Items.getAsync(ids); "
            f"var filtered = annots.filter(a => {color_filter} && {trash_filter}); "
            f"return filtered.slice(0, {limit}).map(a => {{ "
            f"var parent = Zotero.Items.get(a.parentItemID); "
            f"var grandparent = parent ? Zotero.Items.get(parent.parentItemID) : null; "
            f"var title = grandparent ? grandparent.getField('title').substring(0,60) : (parent ? parent.getField('title').substring(0,60) : ''); "
            f"return {{...deletionState(a), type: a.annotationType, text: (a.annotationText || '').substring(0,200), "
            f"comment: a.annotationComment || '', color: a.annotationColor || '', "
            f"page: a.annotationPageLabel || '', parentTitle: title}}; }});"
        )
        return self.execute_js(js, wait_seconds=8)

    # ── Collection operations ─────────────────────────────────────

    def add_to_collection(self, item_key: str, collection_key: str, *, library_id: int = 1) -> dict:
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, {_js(item_key)}); "
            "if (!item) { return 'ERROR: item not found'; } "
            f"var col = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!col) { return 'ERROR: collection not found'; } "
            f"item.addToCollection(col.id); "
            f"await item.saveTx(); "
            f"return 'OK: added ' + item.getField('title').substring(0,60) + ' to ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=5)

    def move_to_collection(
        self,
        item_key: str,
        collection_key: str,
        *,
        from_keys: list[str] | None = None,
        all_other_collections: bool = False,
        library_id: int = 1,
    ) -> dict:
        payload = _js({"item": item_key, "target": collection_key, "sources": from_keys or []})
        js = (
            f"var input = {payload}; var item = Zotero.Items.getByLibraryAndKey({library_id}, input.item); "
            f"var target = Zotero.Collections.getByLibraryAndKey({library_id}, input.target); "
            "if (!item || !target) return {ok:false, code:'NOT_FOUND', error:'Item or collection not found'}; "
            "await Zotero.DB.executeTransaction(async function () { item.addToCollection(target.id); "
            + (
                "for (var id of item.getCollections()) if (id !== target.id) item.removeFromCollection(id); "
                if all_other_collections
                else "for (var key of input.sources) { var c = Zotero.Collections.getByLibraryAndKey(item.libraryID, key); if (c && c.id !== target.id) item.removeFromCollection(c.id); } "
            )
            + "await item.save(); }); return {ok:true, action:'item_move_to_collection', key:item.key, collection:target.key};"
        )
        return self.execute_js(js, wait_seconds=8)

    def remove_from_collection(self, item_key: str, collection_key: str, *, library_id: int = 1) -> dict:
        js = (
            f"var item = Zotero.Items.getByLibraryAndKey({library_id}, {_js(item_key)}); "
            "if (!item) { return 'ERROR: item not found'; } "
            f"var col = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!col) { return 'ERROR: collection not found'; } "
            f"item.removeFromCollection(col.id); "
            f"await item.saveTx(); "
            f"return 'OK: removed ' + item.getField('title').substring(0,50) + ' from ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=4)

    def create_collection(self, name: str, *, parent_key: str | None = None, library_id: int = 1) -> dict:
        parent_js = ""
        if parent_key:
            parent_js = (
                f"var parent = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(parent_key)}); "
                f"if (parent) {{ col.parentID = parent.id; }} "
            )
        js = (
            f"var col = new Zotero.Collection(); "
            f"col.name = {_js(name)}; "
            f"col.libraryID = {library_id}; "
            f"{parent_js}"
            f"await col.saveTx(); "
            f"return {{key: col.key, id: col.id, name: col.name, libraryID: {library_id}}};"
        )
        return self.execute_js(js, wait_seconds=4)

    def delete_collection(self, collection_key: str, *, delete_items: bool = False, library_id: int = 1) -> dict:
        js = (
            f"var col = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!col) return {ok:false, code:'COLLECTION_NOT_FOUND', error:'Collection not found'}; "
            "if (col.deleted) return {ok:false, code:'ALREADY_TRASHED', error:'Collection is already in trash: ' + col.key}; "
            f"col.deleted = true; await col.saveTx({{deleteItems:{str(delete_items).lower()}}}); "
            "return {ok:true, action:'collection_trash', key:col.key, deleted:true};"
        )
        return self.execute_js(js, wait_seconds=4)

    def update_collection(self, collection_key: str, *, name: str | None = None, parent_key: str | None = None, library_id: int = 1) -> dict:
        set_lines = ""
        if name:
            set_lines += f"col.name = {_js(name)}; "
        if parent_key:
            set_lines += (
                f"var parent = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(parent_key)}); "
                f"if (parent) {{ col.parentID = parent.id; }} "
            )
        if not set_lines:
            return {"ok": False, "data": None, "error": "No changes specified (use --name or --parent)"}
        js = (
            f"var col = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!col) { return 'ERROR: collection not found'; } "
            f"{set_lines}"
            f"await col.saveTx(); "
            f"return 'OK: updated collection ' + col.name;"
        )
        return self.execute_js(js, wait_seconds=4)

    def collection_stats(self, collection_key: str, *, library_id: int = 1) -> dict:
        js = (
            f"var c = Zotero.Collections.getByLibraryAndKey({library_id}, {_js(collection_key)}); "
            "if (!c) { return 'ERROR: collection not found'; } "
            f"var ids = c.getChildItems(true); "
            f"var items = ids.map(id => Zotero.Items.get(id)).filter(i => i && !i.isAttachment() && !i.isNote()); "
            f"var total = items.length; "
            f"var withPDF = items.filter(i => i.getAttachments().some(aid => {{ "
            f"var a = Zotero.Items.get(aid); return a && a.attachmentContentType === 'application/pdf'; }})).length; "
            f"var years = {{}}; var journals = {{}}; "
            f"items.forEach(i => {{ var y = (i.getField('date') || '').substring(0,4); if (y) years[y] = (years[y]||0) + 1; "
            f"var j = i.getField('publicationTitle') || ''; if (j) journals[j] = (journals[j]||0) + 1; }}); "
            f"return {{total: total, withPDF: withPDF, noPDF: total - withPDF, byYear: years, "
            f"topJournals: Object.entries(journals).sort((a,b)=>b[1]-a[1]).slice(0,10).map(e=>({{journal:e[0],count:e[1]}}))}};"
        )
        return self.execute_js(js, wait_seconds=8)

    def find_pdfs_in_collection(
        self,
        collection_key: str,
        *,
        library_id: int = 1,
        timeout_per_item: int = 45,
        limit: int | None = None,
    ) -> dict:
        """Find PDFs for items missing attachments, one item at a time.

        Avoids a single long-lived JS call that times out on larger collections.
        Returns a transport envelope whose ``data`` is a progress summary.
        """
        listed = self.list_items_missing_pdf(collection_key, library_id=library_id)
        if not listed.get("ok"):
            return listed
        payload = listed.get("data")
        if not isinstance(payload, dict) or payload.get("ok") is False:
            err = None
            if isinstance(payload, dict):
                err = payload.get("error")
            return {
                "ok": False,
                "data": None,
                "error": err or listed.get("error") or "failed to list items missing PDFs",
            }
        missing = list(payload.get("missing") or [])
        if limit is not None:
            missing = missing[: max(0, int(limit))]

        details: list[dict[str, Any]] = []
        found = 0
        for entry in missing:
            key = entry.get("key")
            title = (entry.get("title") or "")[:60]
            if not key:
                details.append({"key": None, "title": title, "status": "ERROR", "error": "missing item key"})
                continue
            result = self.find_pdf(key, library_id=library_id, timeout=timeout_per_item)
            status = "ERROR"
            message = None
            att_key = None
            if result.get("ok"):
                data = result.get("data")
                text = data if isinstance(data, str) else str(data)
                if isinstance(text, str) and text.startswith("FOUND:"):
                    status = "FOUND"
                    found += 1
                    att_key = text.split("FOUND:", 1)[-1].strip()
                elif isinstance(text, str) and text.startswith("NOT_FOUND"):
                    status = "NOT_FOUND"
                    message = text
                elif isinstance(text, str) and text.startswith("TIMEOUT"):
                    status = "TIMEOUT"
                    message = text
                else:
                    status = "UNKNOWN"
                    message = text
            else:
                message = result.get("error") or "find_pdf failed"
                if message and "timed out" in str(message).lower():
                    status = "TIMEOUT"
            details.append(
                {
                    "key": key,
                    "title": title,
                    "DOI": entry.get("DOI") or "",
                    "status": status,
                    "attachment_key": att_key,
                    "message": message,
                }
            )

        summary = {
            "ok": True,
            "collection": collection_key,
            "total_in_collection": payload.get("total"),
            "checked": len(missing),
            "found": found,
            "not_found": sum(1 for d in details if d["status"] == "NOT_FOUND"),
            "timeouts": sum(1 for d in details if d["status"] == "TIMEOUT"),
            "errors": sum(1 for d in details if d["status"] == "ERROR"),
            "details": details,
            "strategy": "per-item",
            "timeout_per_item": timeout_per_item,
        }
        return {"ok": True, "data": summary, "error": None}

    # ── Misc ──────────────────────────────────────────────────────

    def trigger_sync(self) -> dict:
        js = "await Zotero.Sync.Runner.sync(); return 'Sync completed';"
        return self.execute_js(js, wait_seconds=30)


# ── Backward-compatible module-level API ─────────────────────────────
#
# These free functions create a default client using ZOTERO_HTTP_PORT
# or 23119.  New code should prefer JSBridgeClient(port=...) directly.

def _default_port() -> int:
    env_port = os.environ.get("ZOTERO_HTTP_PORT", "").strip()
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass
    return _DEFAULT_PORT


def bridge_endpoint_active() -> bool:
    return _bridge_endpoint_active(_default_port())


def ensure_bridge() -> dict:
    return JSBridgeClient(_default_port()).ensure_bridge()


def execute_js(code: str, *, wait_seconds: int = 3, capture: bool = True) -> dict:
    return JSBridgeClient(_default_port()).execute_js(code, wait_seconds=wait_seconds, capture=capture)
