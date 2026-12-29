import json
import shutil
import subprocess
from unittest import mock

import pytest

from cli_anything.zotero.core.jsbridge import JSBridgeClient


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
@pytest.mark.parametrize('kind', ['collection', 'item'])
@pytest.mark.parametrize('count', [0, 1, 2])
def test_catalog_reads_zotero_11_selection(kind, count):
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.catalog_read('selection', kind=kind)
    code = execute.call_args.args[0]
    selected = [{'key': f'KEY{i}', 'libraryID': 1} for i in range(count)]
    script = '''
        const selected = SELECTED;
        const Zotero = {getActiveZoteroPane: () => ({
            getSelectedItems: () => selected,
            getSelectedCollections: () => selected,
            getSelectedCollection: () => { throw Error('Removed in Zotero 10'); }
        })};
    '''.replace('SELECTED', json.dumps(selected)) + '\n(async () => {' + code + '''
        })().then(rows => console.log(JSON.stringify(rows)))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == selected


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
def test_catalog_selection_handles_missing_library_window():
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.catalog_read('selection', kind='item')
    code = execute.call_args.args[0]
    script = (
        'const Zotero = {getActiveZoteroPane: () => null};\n'
        '(async () => {' + code + '})()'
        '.then(res => console.log(JSON.stringify(res)))'
        '.catch(error => { console.error(error); process.exitCode = 1; });'
    )
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'ok': False, 'error': 'No active Zotero library window.'}


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
@pytest.mark.parametrize(('params', 'expected'), [
    ({'collectionRef': 'COLLECTION'}, [1, 6, 4, 2, 3, 5]),
    ({'parentRef': '1'}, [4, 2, 3]),
    ({'parentRef': '2'}, []),
    ({'parentRef': '3'}, [5]),
    ({'parentRef': '4'}, []),
    ({'parentRef': '5'}, []),
])
def test_catalog_reads_mixed_item_types(params, expected):
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.catalog_read('items', libraryID=1, **params)
    code = execute.call_args.args[0]
    fixture = '''
        const items = [null, 'regular', 'url', 'file', 'note', 'annotation', 'url']
            .map((type, id) => type && ({
                id, key: String(id), libraryID: 1,
                isRegularItem: () => type === 'regular',
                isAttachment: () => ['url', 'file'].includes(type),
                isFileAttachment: () => type === 'file',
                isNote: () => type === 'note',
                isAnnotation: () => type === 'annotation',
                getField: () => '',
                getNote: () => 'A note',
                getFilePathAsync: async () => null,
                toJSON: () => ({itemType: type}),
                getAttachments() {
                    if (!this.isRegularItem()) throw Error('Not a regular item');
                    return [2, 3];
                },
                getNotes() {
                    if (!this.isRegularItem()) throw Error('Not a regular item');
                    return [4];
                },
                getAnnotations(includeTrashed) {
                    if (!this.isFileAttachment()) {
                        throw Error('getAnnotations() can only be called on file attachments');
                    }
                    if (!includeTrashed) throw Error('Expected includeTrashed');
                    return [items[5]];
                }
            }));
        const Zotero = {
            Items: {get: id => items[id]},
            Collections: {getByLibraryAndKey: () => ({
                libraryID: 1, getChildItems: () => [1, 6]
            })}
        };
    '''
    script = fixture + '\n(async () => {' + code + '''
        })().then(rows => console.log(JSON.stringify(rows.map(row => row.itemID))))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
def test_duplicates_fetch_items_js_public_api():
    from cli_anything.zotero.core import duplicates

    code = duplicates.fetch_items_js(1)
    script = '''
        const attPdf = {deleted: false, attachmentContentType: 'application/pdf'};
        const attTrashed = {deleted: true, attachmentContentType: 'application/pdf'};
        const attOther = {deleted: false, attachmentContentType: 'text/html'};
        const attachments = {10: attPdf, 11: attTrashed, 12: attOther};
        const items = [
            {
                id: 1, key: 'REG00001', itemType: 'journalArticle', deleted: false,
                isRegularItem: () => true,
                getCreators: () => [{lastName: 'Smith'}],
                getAttachments: () => [10, 11, 12],
                getField: field => ({
                    title: 'Alpha',
                    DOI: '',
                    date: 'ca. 1995-1996',
                    extra: 'DOI: 10.1000/extra\\nCitation Key: smith1995'
                }[field] || '')
            },
            {
                id: 2, key: 'DEL00001', itemType: 'journalArticle', deleted: true,
                isRegularItem: () => true
            },
            {
                id: 3, key: 'ATT00001', itemType: 'attachment', deleted: false,
                isRegularItem: () => false
            },
            {
                id: 4, key: 'BBT00001', itemType: 'journalArticle', deleted: false,
                isRegularItem: () => true,
                getCreators: () => [{name: 'Org Name'}],
                getAttachments: () => [],
                getField: field => ({
                    title: 'Beta',
                    DOI: '10.1000/beta',
                    date: '429 BCE',
                    extra: ''
                }[field] || '')
            }
        ];
        const Zotero = {
            Items: {
                getAll: async (lib, onlyTopLevel) => onlyTopLevel ? items : items.concat(Object.values(attachments)),
                get: id => attachments[id] || null
            },
            Date: {
                strToDate: val => val.includes('1995') ? {year: '1995'} : {year: 'not-a-year'}
            },
            BetterBibTeX: {
                KeyManager: {
                    get: id => id === 4 ? {citationKey: 'orgAuto'} : null
                }
            }
        };
    ''' + '\n(async () => {' + code + '''
        })().then(res => console.log(JSON.stringify(res)))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload['ok'] is True
    assert payload['scanned'] == 2
    assert payload['libraryTopLevel'] == 4
    assert payload['bbt'] is True
    first, second = payload['items']
    assert first['DOI'] == '10.1000/extra'
    assert first['year'] == 1995
    assert first['numAttachments'] == 3
    assert first['numPdfAttachments'] == 1
    assert first['citationKey'] == 'smith1995'
    assert first['citationKeyPinned'] is True
    assert second['year'] is None
    assert second['citationKey'] == 'orgAuto'
    assert second['citationKeyPinned'] is False


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
@pytest.mark.parametrize(('trash', 'expected'), [
    ('exclude', ['active-file-note']),
    ('include', ['active-file-note', 'trashed-file-note', 'note-on-trashed-file']),
    ('only', ['trashed-file-note', 'note-on-trashed-file']),
])
def test_get_annotations_uses_file_attachments_and_trash_filter(trash, expected):
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.get_annotations('PARENT01', trash=trash)
    code = execute.call_args.args[0]
    script = '''
        const objects = {
            1: {
                id: 1, key: 'PARENT01', deleted: false, parentItemID: null,
                isAttachment: () => false,
                getAttachments: includeTrashed => {
                    if (!includeTrashed) throw Error('Expected getAttachments(true)');
                    return [2, 3, 4];
                }
            },
            2: {
                id: 2, deleted: false, parentItemID: 1,
                isFileAttachment: () => true,
                getAnnotations: includeTrashed => {
                    if (!includeTrashed) throw Error('Expected getAnnotations(true)');
                    return [
                        {deleted: false, parentItemID: 2, annotationType: 'highlight', annotationText: 'active-file-note'},
                        {deleted: true, parentItemID: 2, annotationType: 'highlight', annotationText: 'trashed-file-note'}
                    ];
                }
            },
            3: {
                id: 3, deleted: false, parentItemID: 1,
                isFileAttachment: () => false,
                getAnnotations: () => { throw Error('Non-file attachment should be skipped'); }
            },
            4: {
                id: 4, deleted: true, parentItemID: 1,
                isFileAttachment: () => true,
                getAnnotations: includeTrashed => {
                    if (!includeTrashed) throw Error('Expected getAnnotations(true)');
                    return [
                        {deleted: false, parentItemID: 4, annotationType: 'note', annotationText: 'note-on-trashed-file'}
                    ];
                }
            }
        };
        const Zotero = {
            Items: {
                get: id => objects[id] || null,
                getByLibraryAndKey: (lib, key) => key === 'PARENT01' ? objects[1] : null
            }
        };
    ''' + '\n(async () => {' + code + '''
        })().then(res => console.log(JSON.stringify(res.annotations.map(a => a.text))))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
def test_delete_collection_rejects_already_trashed():
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.delete_collection('COLL0001', delete_items=True)
    code = execute.call_args.args[0]
    script = '''
        let saved = false;
        const col = {key: 'COLL0001', deleted: true, saveTx: async () => { saved = true; }};
        const Zotero = {Collections: {getByLibraryAndKey: () => col}};
        (async () => {''' + code + '''})()
            .then(res => console.log(JSON.stringify({res, saved})))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload['res']['code'] == 'ALREADY_TRASHED'
    assert payload['saved'] is False


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
def test_manage_tags_many_handles_missing_unchanged_and_changed():
    client = JSBridgeClient()
    entries = [
        {'key': 'MISS0001', 'add': ['x'], 'remove': []},
        {'key': 'SAME0001', 'add': ['x'], 'remove': []},
        {'key': 'CHNG0001', 'add': ['x'], 'remove': ['old']},
    ]
    with mock.patch.object(client, 'execute_js') as execute:
        client.manage_tags_many(entries, library_id=2)
    code = execute.call_args.args[0]
    script = '''
        const saved = [];
        const items = {
            SAME0001: {
                addTag: () => {}, removeTag: () => {}, hasChanged: () => false,
                saveTx: async () => { saved.push('SAME0001'); }, getField: () => 'Same'
            },
            CHNG0001: {
                addTag: () => {}, removeTag: () => {}, hasChanged: () => true,
                saveTx: async () => { saved.push('CHNG0001'); }, getField: () => 'Changed'
            }
        };
        const Zotero = {Items: {getByLibraryAndKey: (lib, key) => lib === 2 ? (items[key] || null) : null}};
        (async () => {''' + code + '''})()
            .then(res => console.log(JSON.stringify({res, saved})))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload['saved'] == ['CHNG0001']
    assert payload['res'][0]['ok'] is False
    assert payload['res'][1] == {'key': 'SAME0001', 'ok': True, 'changed': False, 'title': 'Same'}
    assert payload['res'][2] == {'key': 'CHNG0001', 'ok': True, 'changed': True, 'title': 'Changed'}


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js is required to execute bridge JavaScript')
@pytest.mark.parametrize(('parent_key', 'expected_code'), [
    ('MISS0001', 'ITEM_NOT_FOUND'),
    ('NOTE0001', 'NOT_REGULAR_ITEM'),
    ('REG00001', None),
])
def test_add_child_note_validates_parent(parent_key, expected_code):
    client = JSBridgeClient()
    with mock.patch.object(client, 'execute_js') as execute:
        client.add_child_note(parent_key, '<p>Hello</p>', library_id=1)
    code = execute.call_args.args[0]
    script = '''
        class FakeItem {
            constructor(type) { this.type = type; this.key = 'NEWNOTE1'; this.id = 42; }
            setNote(html) { this.html = html; }
            async saveTx() { this.saved = true; }
        }
        const parents = {
            NOTE0001: {id: 2, isRegularItem: () => false, getField: () => 'Note'},
            REG00001: {id: 1, isRegularItem: () => true, getField: () => 'Paper Title'}
        };
        const Zotero = {
            Item: FakeItem,
            Items: {getByLibraryAndKey: (lib, key) => parents[key] || null}
        };
        (async () => {''' + code + '''})()
            .then(res => console.log(JSON.stringify(res)))
            .catch(error => { console.error(error); process.exitCode = 1; });
    '''
    result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    if expected_code is None:
        assert payload == {'key': 'NEWNOTE1', 'itemID': 42, 'title': 'Paper Title'}
    else:
        assert payload['ok'] is False
        assert payload['code'] == expected_code
