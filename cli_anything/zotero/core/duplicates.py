"""Duplicate detection over live Zotero data using public APIs only.

Replaces calls to the private ``Zotero.Duplicates._findDuplicates()`` method,
which can silently resolve to an empty result set on newer Zotero versions.
Item fields are fetched over the JS bridge and clustered in Python so the
matching rules can be unit tested without a running Zotero instance.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from itertools import combinations
from typing import Any

from cli_anything.zotero.core.results import result_payload

_HTML_TAG = re.compile(r'<[^>]+>')
# Keep the base letter attached without inserting a word break for LaTeX accents.
_LATEX_ACCENT = re.compile(r'\\[`\'\^"~=.uvHtcdbr]\s*\{?\s*([a-zA-Z])\s*\}?')
_LATEX_CMD = re.compile(r'\\[a-zA-Z@]+\s*')
_APOSTROPHE = re.compile(r"['\u2018\u2019\u02bc]")
_NON_WORD = re.compile(r'[^\w\s]', re.UNICODE)
_UNDERSCORE = re.compile(r'_+')
_WHITESPACE = re.compile(r'\s+')
_DOI_SHAPE = re.compile(r'^10\.\d{4,9}/\S+$')
_DOI_EXTRACT = re.compile(r'10\.\d{4,9}/\S+')

FETCH_ITEMS_JS = """
var LIB = {library_id};
var all = await Zotero.Items.getAll(LIB, true, false, false);
var everything = await Zotero.Items.getAll(LIB, false, false, false);
var km = null;
try {{ km = (Zotero.BetterBibTeX && Zotero.BetterBibTeX.KeyManager) ? Zotero.BetterBibTeX.KeyManager : null; }}
catch (e) {{ km = null; }}
var recs = [];
for (var it of all) {{
  if (!it || !it.isRegularItem || !it.isRegularItem()) continue;
  if (it.deleted) continue;
  var creators = [];
  try {{ creators = (it.getCreators() || []).map(function (c) {{ return c.lastName || c.name || ''; }}).filter(Boolean); }} catch (e) {{}}
  var nAtt = 0, nPdf = 0;
  try {{
    var aids = it.getAttachments() || [];
    nAtt = aids.length;
    for (var ai = 0; ai < aids.length; ai++) {{
      var a = Zotero.Items.get(aids[ai]);
      if (a && !a.deleted && a.attachmentContentType === 'application/pdf') nPdf++;
    }}
  }} catch (e) {{}}
  var extra = ''; try {{ extra = it.getField('extra') || ''; }} catch (e) {{}}
  var doi = ''; try {{ doi = it.getField('DOI') || ''; }} catch (e) {{}}
  if (!doi && extra) {{
    var dm = /(?:^|\\n)\\s*DOI\\s*:\\s*(\\S+)/i.exec(extra);
    if (dm) doi = dm[1];
  }}
  var date = ''; try {{ date = it.getField('date') || ''; }} catch (e) {{}}
  var year = null;
  try {{
    var pd = Zotero.Date.strToDate(date);
    var parsed = pd && pd.year !== undefined ? parseInt(pd.year, 10) : NaN;
    if (Number.isFinite(parsed)) year = parsed;
  }} catch (e) {{}}
  var ck = null, pinned = false;
  var km_ = /(?:^|\\n)\\s*Citation Key\\s*:\\s*([^\\s\\n]+)/i.exec(extra);
  if (km_) {{ ck = km_[1]; pinned = true; }}
  if (km) {{ try {{ var kr = km.get(it.id); if (kr && kr.citationKey && !ck) ck = kr.citationKey; }} catch (e) {{}} }}
  recs.push({{ key: it.key, itemType: it.itemType, title: it.getField('title') || '',
    date: date, year: year, DOI: doi, creators: creators.slice(0, 12),
    numAttachments: nAtt, numPdfAttachments: nPdf,
    citationKey: ck, citationKeyPinned: pinned }});
}}
return {{ ok: true, scanned: recs.length, libraryTopLevel: all.length,
  libraryAllItems: everything.length, bbt: !!km, items: recs }};
"""


def _strip_diacritics(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text)
    return ''.join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_title(value: str | None) -> str:
    """Fold a title string into a normalized comparison token.

    Args:
        value: Raw item title.

    Returns:
        Lowercased ASCII-folded title token with markup and punctuation removed.
    """
    text = value or ''
    text = _HTML_TAG.sub(' ', text)
    text = text.replace('$', ' ')
    text = _LATEX_ACCENT.sub(r'\1', text)
    text = _LATEX_CMD.sub(' ', text)
    text = text.replace('{', '').replace('}', '')
    text = _APOSTROPHE.sub('', text)
    text = _strip_diacritics(text)
    text = text.lower()
    text = _NON_WORD.sub(' ', text)
    text = _UNDERSCORE.sub(' ', text)
    return _WHITESPACE.sub(' ', text).strip()


def normalize_doi(value: str | None) -> str:
    """Extract and lowercase a bare DOI token from any resolver format.

    Args:
        value: Raw DOI field or resolver URL.

    Returns:
        Lowercased bare DOI with trailing punctuation removed, or empty string.
    """
    text = (value or '').strip().lower()
    if not text:
        return ''
    match = _DOI_EXTRACT.search(text)
    if match:
        text = match.group(0)
    return text.rstrip(' .),;')


def normalize_surname(value: str | None) -> str:
    """Fold a creator surname into a normalized comparison token.

    Args:
        value: Raw surname or corporate author name.

    Returns:
        Lowercased diacritic-stripped surname token.
    """
    text = _strip_diacritics(value or '').lower()
    text = _NON_WORD.sub(' ', text)
    return _WHITESPACE.sub(' ', text).strip()


def looks_like_doi(value: str) -> bool:
    """Return True when a normalized DOI string matches DOI syntax.

    Args:
        value: Normalized DOI string.

    Returns:
        Whether the value has valid ``10.<registrant>/<suffix>`` shape.
    """
    return bool(_DOI_SHAPE.match(value))


def fetch_items_js(library_id: int) -> str:
    """Build the bridge JavaScript snippet that fetches duplicate-scan fields.

    Args:
        library_id: Zotero library ID to inspect.

    Returns:
        JavaScript source using only public Zotero APIs.
    """
    return FETCH_ITEMS_JS.format(library_id=int(library_id))


class _UnionFind:
    def __init__(self, size: int) -> None:
        self._parent = list(range(size))

    def find(self, index: int) -> int:
        while self._parent[index] != index:
            self._parent[index] = self._parent[self._parent[index]]
            index = self._parent[index]
        return index

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[max(ra, rb)] = min(ra, rb)


def _surnames(record: dict[str, Any]) -> set[str]:
    return {
        normalize_surname(name)
        for name in (record.get('creators') or [])
        if normalize_surname(name)
    }


def _year(record: dict[str, Any]) -> int | None:
    value = record.get('year')
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip('-').isdigit():
        return int(value.strip())
    match = re.search(r'\b(1[6-9]\d{2}|20\d{2}|21\d{2})\b', str(record.get('date') or ''))
    return int(match.group(1)) if match else None


def _keep_rank(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        0 if record.get('citationKeyPinned') else 1,
        0 if (record.get('numPdfAttachments') or 0) > 0 else 1,
        -(record.get('numAttachments') or 0),
        str(record.get('date') or ''),
        str(record.get('key') or ''),
    )


def cluster_records(
    records: list[dict[str, Any]],
    *,
    year_tolerance: int = 1,
    min_title_chars: int = 8,
) -> list[dict[str, Any]]:
    """Cluster item records into duplicate groups using DOI and title rules.

    Two records merge when they share a valid normalized DOI, or when they
    share a normalized title of at least ``min_title_chars`` characters, at
    least one normalized creator surname, and parseable years within
    ``year_tolerance``.

    Args:
        records: Item summary dicts fetched from Zotero.
        year_tolerance: Maximum allowed year difference for title matching.
        min_title_chars: Minimum normalized title length for title matching.

    Returns:
        List of duplicate cluster dicts sorted by size descending.
    """
    total = len(records)
    if total < 2:
        return []

    uf = _UnionFind(total)
    reasons: dict[int, set[str]] = defaultdict(set)
    match_tokens: dict[int, set[str]] = defaultdict(set)

    by_doi: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        doi = normalize_doi(record.get('DOI'))
        if doi and looks_like_doi(doi):
            by_doi[doi].append(index)
    for doi, members in by_doi.items():
        if len(members) < 2:
            continue
        for other in members[1:]:
            uf.union(members[0], other)
        for member in members:
            reasons[member].add('doi')
            match_tokens[member].add(f'doi:{doi}')

    by_title: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(records):
        title = normalize_title(record.get('title'))
        if len(title) >= min_title_chars:
            by_title[title].append(index)
    for title, members in by_title.items():
        if len(members) < 2:
            continue
        for left, right in combinations(members, 2):
            if not (_surnames(records[left]) & _surnames(records[right])):
                continue
            year_left, year_right = _year(records[left]), _year(records[right])
            if year_left is None or year_right is None:
                continue
            if abs(year_left - year_right) > year_tolerance:
                continue
            uf.union(left, right)
            for member in (left, right):
                reasons[member].add('title+creator+year')
                match_tokens[member].add(f'title:{title}')

    grouped: dict[int, list[int]] = defaultdict(list)
    for index in range(total):
        grouped[uf.find(index)].append(index)

    clusters: list[dict[str, Any]] = []
    for members in grouped.values():
        if len(members) < 2:
            continue
        member_records = sorted((records[i] for i in members), key=_keep_rank)
        cluster_reasons: set[str] = set()
        tokens: set[str] = set()
        for i in members:
            cluster_reasons |= reasons[i]
            tokens |= match_tokens[i]
        pinned_keys = sorted(
            {
                str(r.get('citationKey'))
                for r in member_records
                if r.get('citationKeyPinned') and r.get('citationKey')
            }
        )
        all_keys = sorted(
            {str(r.get('citationKey')) for r in member_records if r.get('citationKey')}
        )
        clusters.append(
            {
                'match': min(tokens) if tokens else '',
                'match_tokens': sorted(tokens),
                'match_reason': sorted(cluster_reasons),
                'count': len(member_records),
                'keep_suggestion': member_records[0].get('key'),
                'citation_keys': all_keys,
                'pinned_citation_keys': pinned_keys,
                'citation_key_conflict': len(pinned_keys) > 1,
                'years': sorted({y for y in (_year(r) for r in member_records) if y is not None}),
                'total_attachments': sum(int(r.get('numAttachments') or 0) for r in member_records),
                'items': member_records,
            }
        )

    clusters.sort(key=lambda c: (-c['count'], str(c.get('keep_suggestion') or '')))
    return clusters


def find_duplicates(
    bridge: Any,
    *,
    library_id: int = 1,
    limit: int = 50,
    year_tolerance: int = 1,
    timeout: int = 60,
) -> dict[str, Any]:
    """Find duplicate clusters via the JS bridge using public Zotero APIs.

    Bridge errors, malformed payloads, and empty scans of non-empty libraries
    return ``ok=False`` so failures cannot masquerade as a clean library.

    Args:
        bridge: JS bridge client exposing ``execute_js``.
        library_id: Zotero library ID to scan.
        limit: Maximum number of duplicate groups to return (0 for unlimited).
        year_tolerance: Maximum allowed year difference for title matching.
        timeout: Bridge execution timeout in seconds.

    Returns:
        Structured ``item_duplicates`` result payload.
    """
    try:
        transport = bridge.execute_js(fetch_items_js(library_id), wait_seconds=timeout)
    except Exception as exc:  # noqa: BLE001
        return result_payload(
            action='item_duplicates',
            ok=False,
            status='error',
            code='BRIDGE_ERROR',
            error=f'JS bridge call failed: {exc}',
            by='zotero',
        )

    if not transport.get('ok'):
        return result_payload(
            action='item_duplicates',
            ok=False,
            status='error',
            code='BRIDGE_ERROR',
            error=transport.get('error') or 'JS bridge returned a transport failure',
            by='zotero',
        )

    data = transport.get('data')
    if not isinstance(data, dict) or not data.get('ok') or not isinstance(data.get('items'), list):
        return result_payload(
            action='item_duplicates',
            ok=False,
            status='error',
            code='BRIDGE_BAD_PAYLOAD',
            error=(
                'JS bridge returned an unusable payload for the duplicate scan: '
                f'{str(data)[:300]}'
            ),
            by='zotero',
        )

    records: list[dict[str, Any]] = [r for r in data['items'] if isinstance(r, dict)]
    scanned = int(data.get('scanned') or len(records))
    library_top_level = int(data.get('libraryTopLevel') or 0)
    library_all_items = int(data.get('libraryAllItems') or 0)

    if scanned == 0 and (library_top_level > 0 or library_all_items > 0):
        return result_payload(
            action='item_duplicates',
            ok=False,
            status='error',
            code='EMPTY_SCAN',
            error=(
                f'Duplicate scan examined 0 items but library {library_id} holds '
                f'{library_top_level} top-level / {library_all_items} total items. '
                'Refusing to report a clean library on an empty scan.'
            ),
            by='zotero',
            scanned=0,
            library_top_level=library_top_level,
            library_all_items=library_all_items,
        )

    clusters = cluster_records(records, year_tolerance=year_tolerance)
    truncated = len(clusters) > limit > 0
    reported = clusters[:limit] if limit and limit > 0 else clusters

    flat_items: list[dict[str, Any]] = []
    for set_id, cluster in enumerate(reported, start=1):
        cluster['setID'] = set_id
        for record in cluster['items']:
            record['setID'] = set_id
            flat_items.append(record)

    return result_payload(
        action='item_duplicates',
        ok=True,
        status='success',
        code='OK',
        by='zotero',
        source='bridge',
        scanned=scanned,
        library_top_level=library_top_level,
        library_all_items=library_all_items,
        bbt_available=bool(data.get('bbt')),
        match_rules=['doi', 'title+creator+year'],
        year_tolerance=year_tolerance,
        group_count=len(reported),
        total_group_count=len(clusters),
        truncated=truncated,
        count=len(flat_items),
        items=flat_items,
        groups=reported,
    )
