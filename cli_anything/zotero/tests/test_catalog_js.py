import json
import shutil
import subprocess
from unittest import mock

import pytest

from cli_anything.zotero.core.jsbridge import JSBridgeClient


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
