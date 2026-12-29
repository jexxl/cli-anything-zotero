from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import click
from click.testing import CliRunner

from cli_anything.zotero.core import catalog, imports, jsbridge
from cli_anything.zotero.tests._helpers import create_sample_environment, fake_zotero_http_server, sample_pdf_bytes
from cli_anything.zotero.zotero_cli import cli, dispatch, emit_js
from cli_anything.zotero.tests.test_core import write_docx_with_document_xml


REPO_ROOT = Path(__file__).resolve().parents[4]


def resolve_cli() -> list[str]:
    force_installed = os.environ.get("CLI_ANYTHING_FORCE_INSTALLED", "").strip() == "1"
    installed = shutil.which("zotero-cli") or shutil.which("cli-anything-zotero")
    if installed:
        return [installed]
    scripts_dir = Path(sysconfig.get_path("scripts"))
    for candidate in (
        scripts_dir / "zotero-cli.exe",
        scripts_dir / "zotero-cli",
        scripts_dir / "cli-anything-zotero.exe",
        scripts_dir / "cli-anything-zotero",
    ):
        if candidate.exists():
            return [str(candidate)]
    if force_installed:
        raise RuntimeError("zotero-cli not found in PATH. Install it with: py -m pip install -e .")
    return [sys.executable, "-m", "cli_anything.zotero"]


def uses_module_fallback(cli_base: list[str]) -> bool:
    return len(cli_base) >= 3 and cli_base[1] == "-m"


class CliEntrypointTests(unittest.TestCase):
    CLI_BASE = resolve_cli()

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.env_paths = create_sample_environment(Path(self.tmpdir.name))
        self.server_context = fake_zotero_http_server(
            sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]
        )
        self.server = self.server_context.__enter__()
        self.addCleanup(self.server_context.__exit__, None, None, None)
        port_patch = mock.patch.dict("os.environ", {"ZOTERO_HTTP_PORT": str(self.server["port"])})
        port_patch.start()
        self.addCleanup(port_patch.stop)

    def run_cli(self, args, input_text=None, extra_env=None, real_process=False):
        env = os.environ.copy()
        if uses_module_fallback(self.CLI_BASE):
            env["PYTHONPATH"] = str(REPO_ROOT / "zotero" / "agent-harness") + os.pathsep + env.get("PYTHONPATH", "")
        env["ZOTERO_PROFILE_DIR"] = str(self.env_paths["profile_dir"])
        env["ZOTERO_DATA_DIR"] = str(self.env_paths["data_dir"])
        env["ZOTERO_EXECUTABLE"] = str(self.env_paths["executable"])
        env["ZOTERO_HTTP_PORT"] = str(self.server["port"])
        env["CLI_ANYTHING_ZOTERO_STATE_DIR"] = str(Path(self.tmpdir.name) / "state")
        if extra_env:
            env.update(extra_env)
        if real_process:
            return subprocess.run(self.CLI_BASE + args, input=input_text, capture_output=True, text=True, env=env)
        result = CliRunner().invoke(cli, args, input=input_text, env=env, catch_exceptions=False)
        return subprocess.CompletedProcess(args, result.exit_code, result.stdout, result.stderr)

    def test_help_renders_groups(self):
        result = self.run_cli(["--help"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("Commands:", result.stdout)
        self.assertNotIn("All commands:", result.stdout)
        self.assertIn("collection", result.stdout)
        self.assertIn("docx", result.stdout)
        self.assertIn("item", result.stdout)
        self.assertIn("import", result.stdout)
        self.assertIn("note", result.stdout)
        self.assertNotIn("session", cli.commands)
        self.assertNotIn("repl", cli.commands)
        self.assertIn("--library", result.stdout)

    def test_stateless_selection_and_explicit_library(self):
        state_dir = Path(self.tmpdir.name) / "state"
        state_dir.mkdir()
        state_path = state_dir / "session.json"
        old_state = '{"current_library":999,"current_item":"OLDITEM","current_collection":"OLDCOLL"}'
        state_path.write_text(old_state, encoding="utf-8")
        selected = []
        real_read = jsbridge.JSBridgeClient.catalog_read

        def read(bridge, operation, **params):
            if operation == "selection":
                return {"ok": True, "data": selected}
            return real_read(bridge, operation, **params)

        runner = CliRunner()
        env = {
            "ZOTERO_PROFILE_DIR": str(self.env_paths["profile_dir"]),
            "ZOTERO_DATA_DIR": str(self.env_paths["data_dir"]),
            "ZOTERO_EXECUTABLE": str(self.env_paths["executable"]),
            "CLI_ANYTHING_ZOTERO_STATE_DIR": str(state_dir),
        }
        with mock.patch.object(jsbridge.JSBridgeClient, "catalog_read", read):
            for kind, key in (("item", "GROUPKEY"), ("collection", "GCOLLAAA")):
                selected[:] = [{"key": key, "libraryID": 2}]
                result = runner.invoke(cli, ["--json", kind, "get"], env=env)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(json.loads(result.output)["key"], key)
                self.assertEqual(json.loads(result.output)["libraryID"], 2)

                result = runner.invoke(cli, ["--library", "1", "--json", kind, "get"], env=env)
                self.assertNotEqual(result.exit_code, 0)
                self.assertIn("outside the specified library", str(result.exception))

                for selection, message in (([], "No "), ([selected[0], selected[0]], "Multiple ")):
                    selected[:] = selection
                    result = runner.invoke(cli, ["--json", kind, "get"], env=env)
                    self.assertNotEqual(result.exit_code, 0)
                    self.assertIn(message, str(result.exception))

            # Explicit keys ignore both GUI selection and the old session file.
            result = runner.invoke(cli, ["--json", "item", "get", "REG12345"], env=env)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(json.loads(result.output)["key"], "REG12345")
            result = runner.invoke(cli, ["--library", "L2", "item", "list", "--json"], env=env)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertTrue(all(item["libraryID"] == 2 for item in json.loads(result.output)))
            result = runner.invoke(cli, ["--json", "item", "list"], env=env)
            self.assertTrue(all(item["libraryID"] == 1 for item in json.loads(result.output)))
            result = runner.invoke(cli, ["--library", "999", "item", "list"], env=env)
            self.assertNotEqual(result.exit_code, 0)
            for args in (["item", "notes"], ["collection", "items"], ["note", "add"], ["item", "trash"]):
                self.assertNotEqual(runner.invoke(cli, args, env=env).exit_code, 0)
            self.assertIn("Commands:", runner.invoke(cli, [], env=env).output)
            self.assertEqual(state_path.read_text(encoding="utf-8"), old_state)

        for kind in ("item", "collection"):
            getter = catalog.get_item if kind == "item" else catalog.get_collection
            with mock.patch.object(catalog, "list_libraries", return_value=[{"libraryID": 1}, {"libraryID": 2}]), mock.patch.object(catalog, "_live", return_value={"key": "SAMEKEY"}):
                with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                    getter(mock.Mock(), "SAMEKEY")
                self.assertEqual(getter(mock.Mock(), "SAMEKEY", library_id=2)["key"], "SAMEKEY")

    def test_explicit_library_reaches_writes_and_import_target(self):
        with mock.patch.object(jsbridge.JSBridgeClient, "trash_item", return_value={"ok": True, "data": "OK"}) as trash:
            result = self.run_cli(["--library", "L2", "--json", "item", "trash", "GROUPKEY"])
            self.assertEqual(result.returncode, 0, result.stdout)
            trash.assert_called_once_with("GROUPKEY", library_id=2)
        runtime = mock.Mock(connector_available=True)
        with mock.patch.object(catalog, "list_libraries", return_value=[{"libraryID": 1, "type": "user"}, {"libraryID": 2, "type": "group"}]):
            self.assertEqual(imports._resolve_target(runtime, None)["treeViewID"], "L1")
            self.assertEqual(imports._resolve_target(runtime, None, library_id=2)["treeViewID"], "L2")

    def test_all_cli_commands_and_options_have_help(self):
        pending: list[tuple[str, click.Command]] = [("zotero-cli", cli)]
        while pending:
            path, command = pending.pop()
            for option in command.params:
                if isinstance(option, click.Option) and not option.hidden:
                    self.assertTrue(option.help, f"Missing option help: {path} {'/'.join(option.opts)}")
            if isinstance(command, click.Group):
                ctx = click.Context(command)
                pending.extend(
                    (f"{path} {name}", child)
                    for name in command.list_commands(ctx)
                    if (child := command.get_command(ctx, name)) is not None
                )
            else:
                self.assertTrue(command.help, f"Missing command help: {path}")

    def test_item_update_help_warns_about_type_conversion(self):
        result = self.run_cli(["item", "update", "--help"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        help_text = " ".join(result.stdout.split())
        self.assertIn("metadata fields or change", help_text)
        self.assertIn("May remove incompatible fields", help_text)

    def test_version_option_reports_package_version(self):
        result = self.run_cli(["--version"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("1.3.0", result.stdout)

    def test_dispatch_uses_requested_prog_name(self):
        result = dispatch(["--help"], prog_name="zotero-cli")
        self.assertEqual(result, 0)

    def test_collection_read_failure_returns_nonzero(self):
        message = 'getAnnotations() can only be called on file attachments'
        with (
            mock.patch.object(catalog, 'collection_items', side_effect=RuntimeError(message)),
            mock.patch('click.echo') as echo,
        ):
            code = dispatch(['--json', 'collection', 'items', 'Z22PTVVE'])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(echo.call_args.args[0]), {'error': message})

        result = self.run_cli(['--json', 'collection', 'items', 'MISSING'], real_process=True)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('Collection not found', json.loads(result.stdout)['error'])

    def test_emit_js_treats_legacy_error_strings_as_failure(self):
        with mock.patch("cli_anything.zotero.zotero_cli.emit") as emit:
            code = emit_js(None, {"ok": True, "data": "ERROR: item MISSING not found"})
        self.assertEqual(code, 1)
        self.assertEqual(emit.call_args.args[1]["code"], "ERROR")

    def test_emit_js_normalizes_write_result_contract(self):
        with mock.patch("click.echo") as echo:
            code = emit_js(None, {"ok": True, "data": {"ok": True, "key": "ITEMKEY"}}, action="item_update")

        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(echo.call_args.args[0]),
            {"action": "item_update", "ok": True, "status": "success", "key": "ITEMKEY"},
        )

    def test_item_get_includes_trashed_exact_match(self):
        conn = sqlite3.connect(self.env_paths["sqlite_path"])
        try:
            conn.execute("INSERT INTO deletedItems VALUES (4, '2026-09-01 10:00:00')")
            conn.commit()
        finally:
            conn.close()

        root_args = [
            "--json",
            "--data-dir", str(self.env_paths["data_dir"]),
            "--profile-dir", str(self.env_paths["profile_dir"]),
            "--executable", str(self.env_paths["executable"]),
        ]
        with mock.patch.dict("os.environ", {"CLI_ANYTHING_ZOTERO_STATE_DIR": str(Path(self.tmpdir.name) / "state")}, clear=False):
            with mock.patch("click.echo") as echo:
                self.assertEqual(dispatch(root_args + ["item", "get", "REG67890"]), 0)
        self.assertTrue(json.loads(echo.call_args.args[0])["effectiveDeleted"])

    def test_force_installed_mode_requires_real_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.dict("os.environ", {"CLI_ANYTHING_FORCE_INSTALLED": "1"}, clear=False):
                with mock.patch("shutil.which", return_value=None):
                    with mock.patch("sysconfig.get_path", return_value=tmpdir):
                        with self.assertRaises(RuntimeError):
                            resolve_cli()


    def test_docx_inspect_citations_reports_field_systems(self):
        docx_path = Path(self.tmpdir.name) / "citations.docx"
        write_docx_with_document_xml(
            docx_path,
            """
            <w:p>
              <w:r><w:instrText xml:space="preserve"> ADDIN EN.CITE </w:instrText></w:r>
              <w:r><w:t>[1]</w:t></w:r>
            </w:p>
            """,
        )

        result = self.run_cli(["--json", "docx", "inspect-citations", str(docx_path)])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["field_counts"]["endnote"], 1)
        self.assertIn("static-text", payload["systems"])

    def test_docx_inspect_placeholders_reports_zotero_keys(self):
        docx_path = Path(self.tmpdir.name) / "placeholders.docx"
        write_docx_with_document_xml(
            docx_path,
            '<w:p><w:r><w:t>Claim {{zotero:REG12345, GROUPKEY}}.</w:t></w:r></w:p>',
        )

        result = self.run_cli(["--json", "docx", "inspect-placeholders", str(docx_path)])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["citation_count"], 2)
        self.assertEqual(payload["unique_keys"], ["GROUPKEY", "REG12345"])

    def test_docx_validate_placeholders_reports_missing_keys(self):
        docx_path = Path(self.tmpdir.name) / "validate.docx"
        write_docx_with_document_xml(
            docx_path,
            '<w:p><w:r><w:t>Known {{zotero:REG12345}} and missing {{zotero:NOITEM99}}.</w:t></w:r></w:p>',
        )

        result = self.run_cli(["--json", "docx", "validate-placeholders", str(docx_path)])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["valid_count"], 1)
        self.assertEqual(payload["missing_keys"], ["NOITEM99"])

    def test_docx_zoterify_preflight_can_skip_external_checks(self):
        docx_path = Path(self.tmpdir.name) / "ready.docx"
        write_docx_with_document_xml(
            docx_path,
            '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
        )

        result = self.run_cli(["--json", "docx", "zoterify-preflight", "--skip-external-checks", str(docx_path)])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ready"])
        self.assertTrue(payload["checks"]["external"]["skipped"])
        self.assertEqual(payload["checks"]["placeholders"]["citation_count"], 1)

    def test_docx_prepare_zotero_import_writes_output_file(self):
        docx_path = Path(self.tmpdir.name) / "ready.docx"
        output_path = Path(self.tmpdir.name) / "transfer.docx"
        write_docx_with_document_xml(
            docx_path,
            '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
        )

        result = self.run_cli(
            [
                "--json",
                "docx",
                "prepare-zotero-import",
                "--experimental",
                "--skip-external-checks",
                "--output",
                str(output_path),
                str(docx_path),
            ]
        )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["output"], str(output_path))
        self.assertEqual(payload["citation_count"], 1)
        self.assertTrue(output_path.exists())

    def test_install_plugin_builds_separate_installer(self):
        bridge = mock.Mock()
        bridge.execute_js.return_value = {'ok': True, 'data': 'OK: cli-bridge@cli-anything.dev'}
        for active, method in ((False, 'manual'), (True, 'automatic')):
            with self.subTest(active=active), mock.patch(
                'cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge
            ):
                bridge.reset_mock()
                bridge.bridge_endpoint_active.return_value = active
                result = self.run_cli(['--json', 'app', 'install-plugin'])
                self.assertEqual(result.returncode, 0, msg=result.stderr)
                payload = json.loads(result.stdout)
                installer = Path(payload['plugin_path'])
                self.assertEqual(payload['method'], method)
                self.assertTrue(installer.is_file())
                self.assertEqual(installer.parent, self.env_paths['profile_dir'] / 'cli-bridge')
                self.assertFalse((self.env_paths['profile_dir'] / 'extensions').exists())
                if active:
                    self.assertIn(json.dumps(str(installer)), bridge.execute_js.call_args.args[0])
                else:
                    bridge.execute_js.assert_not_called()
                    self.assertIn('Install manually', payload['message'])
                    self.assertIn('Tools > Plugins', payload['message'])

    def test_app_check_update_is_removed(self):
        help_result = self.run_cli(['app', '--help'])
        self.assertEqual(help_result.returncode, 0, msg=help_result.stderr)
        self.assertNotIn('check-update', help_result.stdout)

        call_result = self.run_cli(['app', 'check-update'])
        self.assertNotEqual(call_result.returncode, 0)

    def test_app_plugin_status_reports_disabled_flags(self):
        import zipfile

        profile_dir = self.env_paths['profile_dir']
        xpi = profile_dir / 'extensions' / 'cli-bridge@cli-anything.dev.xpi'
        xpi.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(xpi, 'w') as zf:
            zf.writestr('manifest.json', json.dumps({'version': '1.3.0'}))

        bridge = mock.Mock()
        bridge.bridge_endpoint_active.return_value = False
        for app_disabled, user_disabled, phrase in (
            (True, False, 'disabled CLI Bridge'),
            (False, True, 'switched off'),
        ):
            with self.subTest(app_disabled=app_disabled, user_disabled=user_disabled), mock.patch(
                'cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge
            ):
                (profile_dir / 'extensions.json').write_text(
                    json.dumps({'addons': [{'id': 'cli-bridge@cli-anything.dev', 'appDisabled': app_disabled, 'userDisabled': user_disabled}]}),
                    encoding='utf-8',
                )
                result = self.run_cli(['--json', 'app', 'plugin-status'])
                self.assertEqual(result.returncode, 0, msg=result.stderr)
                payload = json.loads(result.stdout)
                self.assertFalse(payload['ready'])
                self.assertEqual(payload['plugin']['app_disabled'], app_disabled)
                self.assertEqual(payload['plugin']['user_disabled'], user_disabled)
                self.assertIn(phrase, payload['next_step'])

    def test_item_duplicates_defaults_to_zotero_and_propagates_errors(self):
        help_result = self.run_cli(['item', 'duplicates', '--help'])
        self.assertEqual(help_result.returncode, 0, msg=help_result.stderr)
        self.assertIn('--year-tolerance', help_result.stdout)
        self.assertIn('zotero', help_result.stdout)

        bridge = mock.Mock()
        bridge.find_duplicates.return_value = {
            'action': 'item_duplicates',
            'ok': True,
            'status': 'success',
            'code': 'OK',
            'by': 'zotero',
            'count': 0,
            'group_count': 0,
            'items': [],
            'groups': [],
        }
        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            ok_result = self.run_cli(['--json', 'item', 'duplicates', '--year-tolerance', '0', '--limit', '10'])
        self.assertEqual(ok_result.returncode, 0, msg=ok_result.stderr)
        bridge.find_duplicates.assert_called_once_with(limit=10, library_id=1, year_tolerance=0)

        bridge.find_duplicates.return_value = {
            'action': 'item_duplicates',
            'ok': False,
            'status': 'error',
            'code': 'EMPTY_SCAN',
            'error': 'empty scan',
        }
        with (
            mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge),
            mock.patch('cli_anything.zotero.zotero_cli.current_library_id', return_value=1),
            mock.patch('click.echo') as echo,
        ):
            err_code = dispatch(['--json', 'item', 'duplicates'])
        self.assertEqual(err_code, 1)
        self.assertEqual(json.loads(echo.call_args.args[0])['code'], 'EMPTY_SCAN')

    def test_batch_command_validation_dry_run_stdin_and_progress(self):
        help_result = self.run_cli(['batch', '--help'])
        self.assertEqual(help_result.returncode, 0, msg=help_result.stderr)
        self.assertIn('--dry-run', help_result.stdout)
        self.assertIn('--jsonl-progress', help_result.stdout)

        bridge = mock.Mock()
        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            dry = self.run_cli(
                ['--json', 'batch', '-', '--op', 'tag', '--dry-run'],
                input_text='{"key": "ABCD1234", "add": ["reviewed"]}\n',
            )
        self.assertEqual(dry.returncode, 0, msg=dry.stderr)
        dry_payload = json.loads(dry.stdout)
        self.assertEqual(dry_payload['code'], 'DRY_RUN')
        self.assertEqual(dry_payload['total'], 1)
        bridge.manage_tags_many.assert_not_called()

        with (
            mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge),
            mock.patch('cli_anything.zotero.core.audit.log_event'),
            mock.patch('click.open_file', return_value=mock.MagicMock(__enter__=lambda s: mock.Mock(read=lambda: '{"key":"BAD","add":["x"]}\n'), __exit__=lambda *a: False)),
            mock.patch('click.echo') as echo,
        ):
            bad_code = dispatch(['--json', 'batch', 'bad.jsonl', '--op', 'tag'])
        self.assertEqual(bad_code, 1)
        self.assertEqual(json.loads(echo.call_args.args[0])['code'], 'INVALID_INPUT')
        bridge.manage_tags_many.assert_not_called()

        bridge.manage_tags_many.return_value = {
            'ok': True,
            'data': [{'key': 'ABCD1234', 'ok': True, 'changed': True, 'title': 'Paper'}],
        }
        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            run = self.run_cli(
                ['--json', 'batch', '-', '--jsonl-progress'],
                input_text='{"op": "tag", "key": "ABCD1234", "add": ["reviewed"]}\n',
            )
        self.assertEqual(run.returncode, 0, msg=run.stderr)
        first_line, rest = run.stdout.split('\n', 1)
        self.assertEqual(json.loads(first_line)['key'], 'ABCD1234')
        self.assertEqual(json.loads(rest)['succeeded'], 1)

    def test_item_tag_single_and_multi_key_modes(self):
        bridge = mock.Mock()
        bridge.manage_tags.return_value = {'ok': True, 'data': 'OK: tags updated for Sample'}
        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            single = self.run_cli(['--json', 'item', 'tag', 'ABCD1234', '--add', 'reviewed'])
        self.assertEqual(single.returncode, 0, msg=single.stderr)
        single_payload = json.loads(single.stdout)
        self.assertEqual(single_payload['action'], 'item_tag')
        self.assertEqual(single_payload['result'], 'OK: tags updated for Sample')
        bridge.manage_tags.assert_called_once_with('ABCD1234', ['reviewed'], [], library_id=1)

        bridge.manage_tags_many.return_value = {
            'ok': True,
            'data': [
                {'key': 'ABCD1234', 'ok': True, 'changed': True, 'title': 'A'},
                {'key': 'EFGH5678', 'ok': True, 'changed': False, 'title': 'B'},
            ],
        }
        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            multi = self.run_cli(['--json', 'item', 'tag', 'ABCD1234', 'EFGH5678', '--add', 'reviewed'])
        self.assertEqual(multi.returncode, 0, msg=multi.stderr)
        multi_payload = json.loads(multi.stdout)
        self.assertEqual(multi_payload['total'], 2)
        self.assertEqual(multi_payload['changed'], 1)

        with mock.patch('cli_anything.zotero.zotero_cli.current_bridge', return_value=bridge):
            from_stdin = self.run_cli(
                ['--json', 'item', 'tag', '--keys-from', '-', '--add', 'reviewed'],
                input_text='ABCD1234\n# comment\nEFGH5678\n',
            )
        self.assertEqual(from_stdin.returncode, 0, msg=from_stdin.stderr)
        self.assertEqual(json.loads(from_stdin.stdout)['total'], 2)

    def test_docx_doctor_reports_optional_requirements(self):
        result = self.run_cli(["--json", "docx", "doctor"])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["workflow"], "optional LibreOffice-backed dynamic DOCX citations")
        self.assertIn("requirements", payload)
        self.assertIn("cli_bridge_plugin", payload["requirements"])
        self.assertIn("libreoffice", payload["requirements"])
        self.assertIn("zotero_libreoffice_integration", payload["requirements"])
        self.assertIn("upgrade_steps", payload)

    def test_docx_insert_citations_alias_exists_for_ai_workflows(self):
        result = self.run_cli(["docx", "insert-citations", "--help"])

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("--bibliography", result.stdout)
        self.assertIn("--debug-dir", result.stdout)

        doctor = self.run_cli(["docx", "doctor", "--help"])
        self.assertEqual(doctor.returncode, 0, msg=doctor.stderr)
        self.assertIn("dynamic DOCX citation requirements", doctor.stdout)

        render = self.run_cli(["docx", "render-citations", "--help"])
        self.assertEqual(render.returncode, 0, msg=render.stderr)
        self.assertIn("static citation", render.stdout)

    def test_docx_render_citations_writes_static_docx(self):
        docx_path = Path(self.tmpdir.name) / "ready.docx"
        output_path = Path(self.tmpdir.name) / "static.docx"
        write_docx_with_document_xml(
            docx_path,
            '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
        )
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                [
                    "--json",
                    "docx",
                    "render-citations",
                    "--output",
                    str(output_path),
                    str(docx_path),
                ],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "static")
        self.assertEqual(payload["bibliography_count"], 1)
        self.assertTrue(output_path.exists())
        document_xml = zipfile.ZipFile(output_path).read("word/document.xml").decode("utf-8")
        self.assertIn("REG12345 citation", document_xml)

    def test_export_bib_items_writes_output_file(self):
        output_path = Path(self.tmpdir.name) / "refs.bib"
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                [
                    "--json",
                    "export",
                    "bib",
                    "--items",
                    "REG12345",
                    "--output",
                    str(output_path),
                ],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["item_count"], 1)
        self.assertEqual(payload["output"], str(output_path))
        self.assertIn("@article{reg12345}", output_path.read_text(encoding="utf-8"))

    def test_export_bib_collection_writes_output_file(self):
        output_path = Path(self.tmpdir.name) / "collection.bib"
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                [
                    "--json",
                    "export",
                    "bib",
                    "--collection",
                    "GCOLLAAA",
                    "--output",
                    str(output_path),
                ],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["item_count"], 1)
        self.assertIn("@article{groupkey}", output_path.read_text(encoding="utf-8"))


    def test_app_status_json(self):
        result = self.run_cli(["--json", "app", "status"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"data_dir_exists": true', result.stdout)
        self.assertNotIn("sqlite_path", result.stdout)

    def test_app_enable_local_api_json(self):
        result = self.run_cli(["--json", "app", "enable-local-api"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"enabled": true', result.stdout)
        self.assertIn('"already_enabled": false', result.stdout)

    def test_collection_list_json(self):
        result = self.run_cli(["--json", "collection", "list"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("Sample Collection", result.stdout)

    def test_collection_find_json(self):
        result = self.run_cli(["--json", "collection", "find", "sample"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("COLLAAAA", result.stdout)

    def test_item_get_json(self):
        result = self.run_cli(["--json", "item", "get", "REG12345"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("Sample Title", result.stdout)

    def test_item_find_and_notes_json(self):
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "item", "find", "Sample", "--collection", "COLLAAAA"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("REG12345", result.stdout)

        notes_result = self.run_cli(["--json", "item", "notes", "REG12345"])
        self.assertEqual(notes_result.returncode, 0, msg=notes_result.stderr)
        self.assertIn("Example note", notes_result.stdout)

    def test_note_get_and_add(self):
        result = self.run_cli(["--json", "note", "get", "NOTEKEY"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("Example note", result.stdout)

        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            add_result = self.run_cli(
                ["--json", "note", "add", "REG12345", "--text", "A new note", "--format", "text"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(add_result.returncode, 0, msg=add_result.stderr)
        self.assertIn('"action": "note_add"', add_result.stdout)

    def test_item_context_and_analyze(self):
        result = self.run_cli(["--json", "item", "context", "REG12345", "--include-notes", "--include-links"])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"prompt_context"', result.stdout)
        self.assertIn('"doi_url"', result.stdout)

        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            analyze_result = self.run_cli(
                ["--json", "item", "analyze", "REG12345", "--question", "Summarize", "--model", "gpt-test"],
                extra_env={
                    "OPENAI_API_KEY": "test-key",
                    "CLI_ANYTHING_ZOTERO_OPENAI_URL": f"http://127.0.0.1:{server['port']}/v1/responses",
                },
            )
        self.assertEqual(analyze_result.returncode, 0, msg=analyze_result.stderr)
        self.assertIn('"answer": "Analysis text"', analyze_result.stdout)


    def test_group_library_routes_use_group_scope(self):
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            extra_env = {"ZOTERO_HTTP_PORT": str(server["port"])}
            find_result = self.run_cli(
                ["--library", "L2", "--json", "item", "find", "Group", "--collection", "GCOLLAAA"],
                extra_env=extra_env,
            )
            self.assertEqual(find_result.returncode, 0, msg=find_result.stderr)
            self.assertIn("GROUPKEY", find_result.stdout)

            export_result = self.run_cli(["--library", "L2", "--json", "item", "export", "GROUPKEY", "--format", "ris"], extra_env=extra_env)
            self.assertEqual(export_result.returncode, 0, msg=export_result.stderr)
            self.assertIn("GROUPKEY", export_result.stdout)

            citation_result = self.run_cli(
                ["--library", "L2", "--json", "item", "citation", "GROUPKEY", "--style", "apa", "--locale", "en-US"],
                extra_env=extra_env,
            )
            self.assertEqual(citation_result.returncode, 0, msg=citation_result.stderr)
            self.assertIn("citation", citation_result.stdout)

            bibliography_result = self.run_cli(
                ["--library", "L2", "--json", "item", "bibliography", "GROUPKEY", "--style", "apa", "--locale", "en-US"],
                extra_env=extra_env,
            )
            self.assertEqual(bibliography_result.returncode, 0, msg=bibliography_result.stderr)
            self.assertIn("bibliography", bibliography_result.stdout)

            search_result = self.run_cli(["--library", "L2", "--json", "search", "items", "GSEARCHKEY"], extra_env=extra_env)
            self.assertEqual(search_result.returncode, 0, msg=search_result.stderr)
            self.assertIn("GROUPKEY", search_result.stdout)

        get_paths = [entry["path"] for entry in server["calls"] if entry["method"] == "GET"]
        self.assertTrue(any("/api/groups/42/items/GROUPKEY?format=ris" in path for path in get_paths))
        self.assertTrue(any("/api/groups/42/items/GROUPKEY?format=json&include=citation" in path for path in get_paths))
        self.assertTrue(any("/api/groups/42/items/GROUPKEY?format=json&include=bib" in path for path in get_paths))
        self.assertTrue(any(entry["method"] == "POST" and entry["path"].startswith("/cli-bridge/eval") for entry in server["calls"]))

    def test_import_file_subprocess(self):
        import_path = Path(self.tmpdir.name) / "sample.ris"
        import_path.write_text("TY  - JOUR\nTI  - Imported Sample\nER  - \n", encoding="utf-8")
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "import", "file", str(import_path), "--collection", "COLLAAAA", "--tag", "alpha"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"action": "import_file"', result.stdout)
        self.assertIn('"treeViewID": "C1"', result.stdout)

    def test_import_json_subprocess(self):
        import_path = Path(self.tmpdir.name) / "items.json"
        import_path.write_text('[{"itemType": "journalArticle", "title": "Imported JSON"}]', encoding="utf-8")
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "import", "json", str(import_path), "--collection", "COLLAAAA", "--tag", "beta"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"action": "import_json"', result.stdout)
        self.assertIn('"submitted_count": 1', result.stdout)

    def test_import_json_subprocess_with_inline_file_attachment(self):
        pdf_path = Path(self.tmpdir.name) / "inline.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("subprocess-inline"))
        import_path = Path(self.tmpdir.name) / "items-with-attachment.json"
        title = "Imported JSON Attachment"
        import_path.write_text(
            json.dumps(
                [
                    {
                        "itemType": "journalArticle",
                        "title": title,
                        "attachments": [{"path": str(pdf_path)}],
                    }
                ]
            ),
            encoding="utf-8",
        )
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "import", "json", str(import_path), "--collection", "COLLAAAA"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"created_count": 1', result.stdout)

        find_result = self.run_cli(["--json", "item", "find", title, "--exact-title"])
        self.assertEqual(find_result.returncode, 0, msg=find_result.stderr)
        imported_items = json.loads(find_result.stdout)
        self.assertTrue(imported_items)
        imported_item_id = str(imported_items[0]["itemID"])

        attachments_result = self.run_cli(["--json", "item", "attachments", imported_item_id])
        self.assertEqual(attachments_result.returncode, 0, msg=attachments_result.stderr)
        attachments = json.loads(attachments_result.stdout)
        self.assertTrue(attachments)
        self.assertTrue(attachments[0].get("resolvedPath", "").endswith(".pdf"))

        file_result = self.run_cli(["--json", "item", "file", imported_item_id])
        self.assertEqual(file_result.returncode, 0, msg=file_result.stderr)
        item_file = json.loads(file_result.stdout)
        self.assertTrue(item_file.get("exists"))
        self.assertTrue(item_file.get("resolvedPath", "").endswith(".pdf"))

    def test_import_json_subprocess_with_url_attachment(self):
        title = "Imported URL Attachment"
        import_path = Path(self.tmpdir.name) / "items-with-url.json"
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            import_path.write_text(
                json.dumps(
                    [
                        {
                            "itemType": "journalArticle",
                            "title": title,
                            "attachments": [{"url": f"http://127.0.0.1:{server['port']}/downloads/sample.pdf"}],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            result = self.run_cli(
                ["--json", "import", "json", str(import_path), "--collection", "COLLAAAA"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
            attachment_calls = [entry for entry in server["calls"] if entry["path"].startswith("/connector/saveAttachment")]

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"created_count": 1', result.stdout)
        self.assertEqual(len(attachment_calls), 1)
        self.assertEqual(attachment_calls[0]["metadata"]["url"], f"http://127.0.0.1:{server['port']}/downloads/sample.pdf")

    def test_import_file_subprocess_with_attachment_manifest(self):
        ris_path = Path(self.tmpdir.name) / "manifest-import.ris"
        ris_path.write_text("TY  - JOUR\nTI  - Imported Manifest Attachment\nER  - \n", encoding="utf-8")
        pdf_path = Path(self.tmpdir.name) / "manifest.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("manifest"))
        manifest_path = Path(self.tmpdir.name) / "attachments-manifest.json"
        manifest_path.write_text(
            json.dumps([{"index": 0, "attachments": [{"path": str(pdf_path)}]}]),
            encoding="utf-8",
        )
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                [
                    "--json",
                    "import",
                    "file",
                    str(ris_path),
                    "--collection",
                    "COLLAAAA",
                    "--attachments-manifest",
                    str(manifest_path),
                ],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"created_count": 1', result.stdout)

    def test_import_json_subprocess_partial_success_returns_nonzero(self):
        pdf_path = Path(self.tmpdir.name) / "partial.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("partial"))
        missing_path = Path(self.tmpdir.name) / "missing.pdf"
        import_path = Path(self.tmpdir.name) / "partial-items.json"
        import_path.write_text(
            json.dumps(
                [
                    {
                        "itemType": "journalArticle",
                        "title": "Imported Partial",
                        "attachments": [
                            {"path": str(pdf_path)},
                            {"path": str(missing_path)},
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "import", "json", str(import_path), "--collection", "COLLAAAA"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
                real_process=True,
            )
        self.assertEqual(result.returncode, 1, msg=result.stderr)
        self.assertIn('"status": "partial_success"', result.stdout)
        self.assertIn('"failed_count": 1', result.stdout)

    def test_import_json_subprocess_duplicate_attachment_is_idempotent(self):
        pdf_path = Path(self.tmpdir.name) / "duplicate.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("duplicate"))
        import_path = Path(self.tmpdir.name) / "duplicate-items.json"
        import_path.write_text(
            json.dumps(
                [
                    {
                        "itemType": "journalArticle",
                        "title": "Imported Duplicate Attachment",
                        "attachments": [{"path": str(pdf_path)}, {"path": str(pdf_path)}],
                    }
                ]
            ),
            encoding="utf-8",
        )
        with fake_zotero_http_server(sqlite_path=self.env_paths["sqlite_path"], data_dir=self.env_paths["data_dir"]) as server:
            result = self.run_cli(
                ["--json", "import", "json", str(import_path), "--collection", "COLLAAAA"],
                extra_env={"ZOTERO_HTTP_PORT": str(server["port"])},
            )
            attachment_calls = [entry for entry in server["calls"] if entry["path"].startswith("/connector/saveAttachment")]
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('"skipped_count": 1', result.stdout)
        self.assertEqual(len(attachment_calls), 1)

    def test_collection_writes_no_longer_offer_direct_sqlite_mode(self):
        for command in (["collection", "create", "--help"], ["item", "add-to-collection", "--help"], ["item", "move-to-collection", "--help"]):
            result = self.run_cli(command)
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertNotIn("--experimental", result.stdout)

        item_help = self.run_cli(["item", "--help"])
        trash_help = self.run_cli(["trash", "--help"])
        trash_list_help = self.run_cli(["trash", "list", "--help"])
        self.assertNotIn("--trash", self.run_cli(["item", "get", "--help"]).stdout)
        for command in (["collection", "list", "--help"], ["collection", "find", "--help"], ["collection", "tree", "--help"], ["collection", "get", "--help"]):
            self.assertNotIn("--trash", self.run_cli(command).stdout)
        self.assertIn("--trash", self.run_cli(["collection", "items", "--help"]).stdout)
        self.assertIn("trash", item_help.stdout)
        self.assertIn("restore", item_help.stdout)
        self.assertIn("erase", item_help.stdout)
        self.assertNotIn("delete", item_help.stdout)
        self.assertIn("empty", trash_help.stdout)
        self.assertIn("list", trash_help.stdout)
        self.assertIn("restore", trash_help.stdout)
        self.assertIn("[all|item|collection|search]", trash_list_help.stdout)
        self.assertIn("[default:", trash_list_help.stdout)
        self.assertIn("all]", trash_list_help.stdout)
