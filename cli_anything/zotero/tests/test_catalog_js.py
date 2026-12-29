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
