from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET

from cli_anything.zotero.core import analysis, catalog, discovery, docx as docx_mod, docx_static, docx_zoterify, imports as imports_mod, jsbridge, notes as notes_mod, rendering
from cli_anything.zotero.tests._helpers import create_sample_environment, fake_zotero_http_server, sample_pdf_bytes
from cli_anything.zotero.tests import _sqlite_fixture as zotero_sqlite
from cli_anything.zotero.utils import openai_api, zotero_http, zotero_paths


def write_docx_with_document_xml(path: Path, body_xml: str) -> None:
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("word/document.xml", document_xml)


def write_docx_with_zotero_bookmark_fields(path: Path, *, citation_count: int = 1, bibliography_count: int = 1) -> None:
    paragraphs: list[str] = []
    custom_props: list[str] = []
    pid = 2
    for idx in range(citation_count):
        bookmark = f"ZOTERO_BREF_cite{idx}"
        paragraphs.append(
            f"""
            <w:p>
              <w:r><w:t>Claim </w:t></w:r>
              <w:bookmarkStart w:id="{idx}" w:name="{bookmark}"/>
              <w:r><w:t>(Ritchie et al., 2015)</w:t></w:r>
              <w:bookmarkEnd w:id="{idx}"/>
            </w:p>
            """
        )
        custom_props.append(
            f"""
            <property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="{pid}" name="{bookmark}_1">
              <vt:lpwstr>ZOTERO_ITEM CSL_CITATION {{&quot;citationItems&quot;:[{{&quot;id&quot;:1}}]}}</vt:lpwstr>
            </property>
            """
        )
        pid += 1
    for idx in range(bibliography_count):
        bookmark = f"ZOTERO_BREF_bibl{idx}"
        paragraphs.append(
            f"""
            <w:p>
              <w:bookmarkStart w:id="{citation_count + idx}" w:name="{bookmark}"/>
              <w:r><w:t>Ritchie, M. E. (2015). Test title.</w:t></w:r>
              <w:bookmarkEnd w:id="{citation_count + idx}"/>
            </w:p>
            """
        )
        custom_props.append(
            f"""
            <property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="{pid}" name="{bookmark}_1">
              <vt:lpwstr>ZOTERO_BIBL {{&quot;uncited&quot;:[],&quot;omitted&quot;:[],&quot;custom&quot;:[]}} CSL_BIBLIOGRAPHY</vt:lpwstr>
            </property>
            """
        )
        pid += 1

    write_docx_with_document_xml(path, "".join(paragraphs))
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "docProps/custom.xml",
            (
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
                'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
                + "".join(custom_props)
                + "</Properties>"
            ),
        )


class PathDiscoveryTests(unittest.TestCase):
    def test_build_environment_uses_active_profile_and_data_dir_pref(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir).resolve())
            runtime_env = zotero_paths.build_environment(
                explicit_profile_dir=str(env["profile_root"]),
                explicit_executable=str(env["executable"]),
            )
            self.assertEqual(runtime_env.profile_dir, env["profile_dir"])
            self.assertEqual(runtime_env.data_dir, env["data_dir"])
            self.assertEqual(runtime_env.version, '11.0')

    def test_build_environment_accepts_env_profile_dir_pointing_to_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            with mock.patch.dict("os.environ", {"ZOTERO_PROFILE_DIR": str(env["profile_dir"])}, clear=False):
                runtime_env = zotero_paths.build_environment(
                    explicit_executable=str(env["executable"]),
                    explicit_data_dir=str(env["data_dir"]),
                )
            self.assertEqual(runtime_env.profile_dir, env["profile_dir"])

    def test_build_environment_falls_back_to_home_zotero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            profile_root = Path(tmpdir) / "AppData" / "Roaming" / "Zotero" / "Zotero"
            profile_dir = profile_root / "Profiles" / "test.default"
            profile_dir.mkdir(parents=True, exist_ok=True)
            (profile_root / "profiles.ini").write_text("[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/test.default\nDefault=1\n", encoding="utf-8")
            (profile_dir / "prefs.js").write_text("", encoding="utf-8")
            home = Path(tmpdir) / "Home"
            (home / "Zotero").mkdir(parents=True, exist_ok=True)
            with mock.patch("cli_anything.zotero.utils.zotero_paths.Path.home", return_value=home):
                runtime_env = zotero_paths.build_environment(explicit_profile_dir=str(profile_root))
            self.assertEqual(runtime_env.data_dir, home / "Zotero")

    def test_ensure_local_api_enabled_writes_user_js(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            path = zotero_paths.ensure_local_api_enabled(env["profile_dir"])
            self.assertIsNotNone(path)
            self.assertIn('extensions.zotero.httpServer.localAPI.enabled', path.read_text(encoding="utf-8"))

    def test_build_plugin_xpi_preserves_installed_plugin(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            installed_path = zotero_paths.plugin_xpi_path(env['profile_dir'])
            installed_path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(installed_path, 'w') as zf:
                zf.writestr('manifest.json', json.dumps({'version': '1.2.1'}))
            installed_bytes = installed_path.read_bytes()
            output_dir = env['profile_dir'] / 'cli-bridge'
            output_dir.mkdir(parents=True, exist_ok=True)
            stale_xpi = output_dir / 'cli-bridge-1.2.2.xpi'
            stale_xpi.write_bytes(b'stale')
            xpi_path = zotero_paths.build_plugin_xpi(output_dir)

            with zipfile.ZipFile(xpi_path) as zf:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

            zotero_app = manifest["applications"]["zotero"]
            self.assertEqual(manifest['version'], '1.3.0')
            self.assertEqual(xpi_path, output_dir / 'cli-bridge-1.3.0.xpi')
            self.assertFalse(stale_xpi.exists())
            self.assertEqual(installed_path.read_bytes(), installed_bytes)
            self.assertEqual(zotero_paths.installed_plugin_version(env['profile_dir']), '1.2.1')
            self.assertEqual(zotero_paths.bundled_plugin_version(), '1.3.0')
            self.assertTrue(zotero_paths.plugin_update_available(env['profile_dir']))
            self.assertEqual(zotero_app['strict_min_version'], '11.0')
            self.assertEqual(zotero_app['strict_max_version'], '11.*')
            # Zotero 11 Extension.sys.mjs rejects manifests without applications.zotero.update_url.
            self.assertEqual(
                zotero_app['update_url'],
                'https://raw.githubusercontent.com/jexxl/cli-anything-zotero/main/update.json',
            )
            update_manifest = Path(__file__).resolve().parents[3] / 'update.json'
            self.assertTrue(update_manifest.is_file())
            update_data = json.loads(update_manifest.read_text(encoding='utf-8'))
            self.assertEqual(update_data['addons'][zotero_paths.PLUGIN_ADDON_ID]['updates'], [])

    def test_plugin_registration_and_disabled_flags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            profile_dir = env['profile_dir']
            self.assertIsNone(zotero_paths.plugin_registration(profile_dir))
            self.assertFalse(zotero_paths.plugin_app_disabled(profile_dir))
            self.assertFalse(zotero_paths.plugin_user_disabled(profile_dir))

            (profile_dir / 'extensions.json').write_text('not json', encoding='utf-8')
            self.assertIsNone(zotero_paths.plugin_registration(profile_dir))

            ext_payload = {
                'addons': [
                    {'id': 'other@example.com', 'appDisabled': True, 'userDisabled': True},
                    {'id': zotero_paths.PLUGIN_ADDON_ID, 'appDisabled': True, 'userDisabled': False},
                ]
            }
            (profile_dir / 'extensions.json').write_text(json.dumps(ext_payload), encoding='utf-8')
            self.assertEqual(zotero_paths.plugin_registration(profile_dir)['id'], zotero_paths.PLUGIN_ADDON_ID)
            self.assertTrue(zotero_paths.plugin_app_disabled(profile_dir))
            self.assertFalse(zotero_paths.plugin_user_disabled(profile_dir))

            ext_payload['addons'][1] = {'id': zotero_paths.PLUGIN_ADDON_ID, 'appDisabled': False, 'userDisabled': True}
            (profile_dir / 'extensions.json').write_text(json.dumps(ext_payload), encoding='utf-8')
            self.assertFalse(zotero_paths.plugin_app_disabled(profile_dir))
            self.assertTrue(zotero_paths.plugin_user_disabled(profile_dir))

    def test_doctor_surfaces_app_disabled_and_user_disabled(self):
        from cli_anything.zotero.core import doctor as doctor_mod

        class FakeBridge:
            def __init__(self, active=False):
                self._active = active

            def bridge_endpoint_active(self):
                return self._active

            def execute_js_http_required(self, *args, **kwargs):
                return {'ok': True, 'data': {'ok': True, 'value': 'cli-bridge-ok', 'version': '11.0'}}

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            profile_dir = env['profile_dir']
            xpi = zotero_paths.plugin_xpi_path(profile_dir)
            xpi.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(xpi, 'w') as zf:
                zf.writestr('manifest.json', json.dumps({'version': zotero_paths.bundled_plugin_version()}))
            runtime = discovery.build_runtime_context(
                data_dir=str(env['data_dir']),
                profile_dir=str(profile_dir),
                executable=str(env['executable']),
            )

            (profile_dir / 'extensions.json').write_text(
                json.dumps({'addons': [{'id': zotero_paths.PLUGIN_ADDON_ID, 'appDisabled': True, 'userDisabled': False}]}),
                encoding='utf-8',
            )
            payload = doctor_mod.run_doctor(runtime, FakeBridge(active=False))
            self.assertFalse(payload['ready'])
            self.assertFalse(payload['checks']['plugin']['ok'])
            self.assertTrue(payload['checks']['plugin']['app_disabled'])
            self.assertFalse(payload['checks']['plugin']['user_disabled'])
            self.assertTrue(any('disabled CLI Bridge' in s for s in payload['next_steps']))
            warning = doctor_mod.plugin_version_warning(runtime)
            self.assertEqual(warning['warning'], 'plugin_incompatible')

            (profile_dir / 'extensions.json').write_text(
                json.dumps({'addons': [{'id': zotero_paths.PLUGIN_ADDON_ID, 'appDisabled': False, 'userDisabled': True}]}),
                encoding='utf-8',
            )
            payload_user = doctor_mod.run_doctor(runtime, FakeBridge(active=False))
            self.assertFalse(payload_user['checks']['plugin']['ok'])
            self.assertTrue(payload_user['checks']['plugin']['user_disabled'])
            self.assertTrue(any('switched off' in s for s in payload_user['next_steps']))

            payload_lag = doctor_mod.run_doctor(runtime, FakeBridge(active=True))
            self.assertFalse(payload_lag['checks']['plugin']['user_disabled'])
            self.assertTrue(payload_lag['checks']['plugin']['ok'])

    def test_find_executable_returns_none_when_unresolved(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch("cli_anything.zotero.utils.zotero_paths.shutil.which", return_value=None):
                with mock.patch("pathlib.Path.exists", return_value=False):
                    self.assertIsNone(zotero_paths.find_executable(env={}))


class DocxCitationInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        def fixture_live(runtime, operation, **params):
            sqlite_path = runtime.environment.data_dir / "zotero.sqlite"
            if operation == "libraries":
                return zotero_sqlite.fetch_libraries(sqlite_path)
            if operation == "items" and params.get("ref") is not None:
                return zotero_sqlite.resolve_item(
                    sqlite_path,
                    params["ref"],
                    library_id=int(params.get("libraryID") or 1),
                    trash=str(params.get("trash") or "exclude"),
                )
            raise AssertionError(f"Unexpected catalog operation: {operation}")

        patcher = mock.patch.object(catalog, "_live", side_effect=fixture_live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_inspect_citations_detects_endnote_fields_and_static_text(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "endnote.docx"
            write_docx_with_document_xml(
                path,
                """
                <w:p>
                  <w:r><w:fldChar w:fldCharType="begin"/></w:r>
                  <w:r><w:instrText xml:space="preserve"> ADDIN EN.CITE.DATA </w:instrText></w:r>
                  <w:r><w:fldChar w:fldCharType="end"/></w:r>
                </w:p>
                <w:p><w:r><w:t>Prior work (Ritchie et al., 2015) supports this claim.</w:t></w:r></w:p>
                """,
            )

            report = docx_mod.inspect_citations(path)

        self.assertIn("endnote", report["systems"])
        self.assertIn("static-text", report["systems"])
        self.assertEqual(report["field_counts"]["endnote"], 1)
        self.assertIn("(Ritchie et al., 2015)", report["static_citation_samples"])
        self.assertTrue(any("EndNote fields are present" in note for note in report["notes"]))

    def test_inspect_citations_detects_zotero_and_csl_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "zotero.docx"
            write_docx_with_document_xml(
                path,
                """
                <w:p><w:fldSimple w:instr=" ADDIN ZOTERO_ITEM CSL_CITATION {&quot;citationItems&quot;:[]} ">
                  <w:r><w:t>(Sample, 2026)</w:t></w:r>
                </w:fldSimple></w:p>
                <w:p><w:r><w:instrText xml:space="preserve"> ADDIN CSL_CITATION </w:instrText></w:r></w:p>
                """,
            )

            report = docx_mod.inspect_citations(path)

        self.assertEqual(report["field_counts"]["zotero"], 1)
        self.assertEqual(report["field_counts"]["csl"], 1)
        self.assertEqual(report["field_count"], 2)

    def test_inspect_citations_detects_zotero_bookmark_fields_saved_by_libreoffice(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "zotero-bookmark.docx"
            write_docx_with_document_xml(
                path,
                """
                <w:p>
                  <w:r><w:t>Claim </w:t></w:r>
                  <w:bookmarkStart w:id="0" w:name="ZOTERO_BREF_abc123"/>
                  <w:r><w:t>(Ritchie et al., 2015)</w:t></w:r>
                  <w:bookmarkEnd w:id="0"/>
                </w:p>
                """,
            )
            with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "docProps/custom.xml",
                    """
                    <Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
                      xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
                      <property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="ZOTERO_BREF_abc123_2">
                        <vt:lpwstr> {&quot;citationItems&quot;:[{&quot;id&quot;:3952}]}</vt:lpwstr>
                      </property>
                      <property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="3" name="ZOTERO_BREF_abc123_1">
                        <vt:lpwstr>ZOTERO_ITEM CSL_CITATION</vt:lpwstr>
                      </property>
                    </Properties>
                    """,
                )

            report = docx_mod.inspect_citations(path)

        self.assertEqual(report["field_counts"]["zotero"], 1)
        self.assertEqual(report["field_count"], 1)
        self.assertEqual(report["fields"][0]["field_type"], "bookmark")
        self.assertIn("ZOTERO_ITEM CSL_CITATION", report["fields"][0]["instruction"])
        self.assertIn("static-text", report["systems"])

    def test_inspect_placeholders_detects_zotero_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "placeholders.docx"
            write_docx_with_document_xml(
                path,
                """
                <w:p><w:r><w:t>First claim {{zotero:REG12345}}.</w:t></w:r></w:p>
                <w:p><w:r><w:t>Cluster {{ zotero:REG12345, GROUPKEY }} and invalid {{zotero:not a key}}.</w:t></w:r></w:p>
                """,
            )

            report = docx_mod.inspect_placeholders(path)

        self.assertEqual(report["placeholder_count"], 3)
        self.assertEqual(report["citation_count"], 3)
        self.assertEqual(report["unique_keys"], ["GROUPKEY", "REG12345"])
        self.assertEqual(report["duplicate_keys"], ["REG12345"])
        self.assertEqual(report["invalid_placeholders"][0]["raw"], "{{zotero:not a key}}")

    def test_validate_placeholders_resolves_real_zotero_items(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            path = Path(tmpdir) / "validate.docx"
            write_docx_with_document_xml(
                path,
                """
                <w:p><w:r><w:t>Known {{zotero:REG12345}} and missing {{zotero:NOITEM99}}.</w:t></w:r></w:p>
                """,
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            report = docx_mod.validate_placeholders(runtime, path)

        self.assertFalse(report["ok"])
        self.assertEqual(report["valid_count"], 1)
        self.assertEqual(report["missing_keys"], ["NOITEM99"])
        self.assertEqual(report["items"][0]["key"], "REG12345")
        self.assertEqual(report["items"][0]["title"], "Sample Title")

    def test_render_static_citations_replaces_placeholders_and_appends_bibliography(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "static.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}} and pair {{zotero:REG12345,GROUPKEY}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            with fake_zotero_http_server(sqlite_path=env["sqlite_path"], data_dir=env["data_dir"]) as server:
                runtime.environment.port = server["port"]
                runtime.local_api_available = True
                payload = docx_static.render_static_citations(runtime, source, output, library_id=None, overwrite=True)

            document_xml = zipfile.ZipFile(output).read("word/document.xml").decode("utf-8")

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "static")
        self.assertEqual(payload["placeholder_count"], 2)
        self.assertEqual(payload["bibliography_count"], 2)
        self.assertEqual(payload["inspection"]["field_count"], 0)
        self.assertIn("(REG12345 citation)", document_xml)
        self.assertIn("(REG12345 citation; GROUPKEY citation)", document_xml)
        self.assertIn("REG12345 bibliography", document_xml)
        self.assertIn("GROUPKEY bibliography", document_xml)
        self.assertNotIn("{{zotero:", document_xml)

    def test_render_static_citations_launches_zotero_for_local_api(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "static.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            runtime.local_api_available = False
            with fake_zotero_http_server(sqlite_path=env["sqlite_path"], data_dir=env["data_dir"]) as server:
                runtime.environment.port = server["port"]
                with mock.patch(
                    "cli_anything.zotero.core.discovery.launch_zotero",
                    return_value={"connector_ready": True, "local_api_ready": True},
                ) as launch:
                    payload = docx_static.render_static_citations(runtime, source, output, library_id=None, overwrite=True)

        launch.assert_called_once()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["zotero_startup"]["attempted"])
        self.assertEqual(payload["inspection"]["field_count"], 0)

    def test_render_static_citations_retries_transient_local_api_startup_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "static.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            runtime.local_api_available = True

            with (
                mock.patch(
                    "cli_anything.zotero.core.docx_static.rendering.citation_item",
                    side_effect=[RuntimeError("Local API returned HTTP 500 for /api/users/0/items/REG12345"), {"citation": "(Retried, 2026)"}],
                ) as citation,
                mock.patch(
                    "cli_anything.zotero.core.docx_static.rendering.bibliography_item",
                    return_value={"bibliography": "Retried bibliography."},
                ),
                mock.patch("cli_anything.zotero.core.docx_static.time.sleep"),
            ):
                payload = docx_static.render_static_citations(runtime, source, output, library_id=None, overwrite=True)

        self.assertTrue(payload["ok"])
        self.assertEqual(citation.call_count, 2)
        self.assertEqual(payload["rendered_placeholders"][0]["citation"], "(Retried, 2026)")

    def test_zoterify_preflight_reports_ready_when_placeholders_are_valid(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            path = Path(tmpdir) / "ready.docx"
            write_docx_with_document_xml(
                path,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}} and group {{zotero:GROUPKEY}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            report = docx_mod.zoterify_preflight(runtime, path, check_external=False)

        self.assertTrue(report["ok"])
        self.assertTrue(report["ready"])
        self.assertEqual(report["checks"]["placeholders"]["citation_count"], 2)
        self.assertEqual(report["checks"]["placeholders"]["missing_keys"], [])
        self.assertTrue(report["checks"]["external"]["skipped"])

    def test_zoterify_preflight_blocks_missing_zotero_items(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            path = Path(tmpdir) / "missing.docx"
            write_docx_with_document_xml(
                path,
                '<w:p><w:r><w:t>Missing {{zotero:NOITEM99}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            report = docx_mod.zoterify_preflight(runtime, path, check_external=False)

        self.assertFalse(report["ok"])
        self.assertFalse(report["ready"])
        self.assertEqual(report["checks"]["placeholders"]["missing_keys"], ["NOITEM99"])
        self.assertTrue(any("resolve to local Zotero items" in note for note in report["notes"]))

    def test_prepare_zotero_import_document_writes_transfer_markers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "transfer.docx"
            write_docx_with_document_xml(
                source,
                (
                    '<w:p><w:r><w:t>Known {{zotero:REG12345}} and group {{zotero:GROUPKEY}}.</w:t></w:r></w:p>'
                    '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>'
                ),
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            report = docx_mod.prepare_zotero_import_document(runtime, source, output, check_external=False)

            document_xml = zipfile.ZipFile(output).read("word/document.xml").decode("utf-8")
            rels_xml = zipfile.ZipFile(output).read("word/_rels/document.xml.rels").decode("utf-8")
            placeholder_count = docx_mod.inspect_placeholders(output)["placeholder_count"]
            root = ET.fromstring(document_xml)
            body_children = list(root.find("w:body", {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}))

        self.assertTrue(report["ok"])
        self.assertEqual(report["citation_count"], 2)
        self.assertIn("ZOTERO_TRANSFER_DOCUMENT", document_xml)
        self.assertIn("ITEM CSL_CITATION", document_xml)
        self.assertIn("DOCUMENT_PREFERENCES", document_xml)
        self.assertIn("http://www.zotero.org/styles/apa", document_xml)
        self.assertIn("https://www.zotero.org/", rels_xml)
        self.assertNotIn("ns0:Relationships", rels_xml)
        self.assertEqual(placeholder_count, 0)
        self.assertIn("sectPr", body_children[-1].tag)
        self.assertNotIn("sectPr", body_children[-2].tag)
        self.assertEqual("ZOTERO_TRANSFER_DOCUMENT", "".join(body_children[0].itertext()))
        self.assertIn("DOCUMENT_PREFERENCES", "".join(body_children[1].itertext()))
        self.assertNotIn("ITEM CSL_CITATION", "".join(body_children[1].itertext()))

    def test_prepare_zotero_import_document_normalizes_short_style_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "transfer.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            report = docx_mod.prepare_zotero_import_document(runtime, source, output, style="apa", check_external=False)
            document_xml = zipfile.ZipFile(output).read("word/document.xml").decode("utf-8")

        self.assertEqual(report["style"], "http://www.zotero.org/styles/apa")
        self.assertIn('style id="http://www.zotero.org/styles/apa"', document_xml)
        self.assertIn('&lt;pref name="fieldType" value="ReferenceMark"', document_xml)
        self.assertNotIn('name="noteType"', document_xml)

    def test_build_zoterify_working_docx_replaces_placeholders_with_note_links(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "working.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}} and pair {{zotero:REG12345,GROUPKEY}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            payload = docx_zoterify.build_working_docx(runtime, source, output, library_id=None)
            document_xml = zipfile.ZipFile(output).read("word/document.xml").decode("utf-8")
            rels_xml = zipfile.ZipFile(output).read("word/_rels/document.xml.rels").decode("utf-8")

        self.assertEqual(payload["placeholder_count"], 2)
        self.assertEqual([entry["keys"] for entry in payload["placeholders"]], [["REG12345"], ["REG12345", "GROUPKEY"]])
        self.assertIn("https://www.zotero.org/?", rels_xml)
        self.assertIn("ZOTERO_CLI_PLACEHOLDER_", document_xml)
        self.assertNotIn("{{zotero:", document_xml)

    def test_zoterify_probe_reports_bridge_inactive_without_applescript_fallback(self):
        class InactiveBridge:
            port = 23119

            def bridge_endpoint_active(self):
                return False

        payload = docx_zoterify.zoterify_probe(InactiveBridge())

        self.assertFalse(payload["ready"])
        self.assertFalse(payload["bridge"]["active"])
        self.assertIn("zotero-cli app install-plugin", payload["bridge"]["next_step"])

    def test_zoterify_doctor_reports_optional_workflow_requirements(self):
        class InactiveBridge:
            port = 23119

            def bridge_endpoint_active(self):
                return False

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            payload = docx_zoterify.zoterify_doctor(runtime, InactiveBridge())

        self.assertFalse(payload["installation_ready"])
        self.assertEqual(payload["workflow"], "optional LibreOffice-backed dynamic DOCX citations")
        self.assertIn("python -m pip install -U cli-anything-zotero", payload["upgrade_steps"])
        self.assertIn("cli_bridge_plugin", payload["requirements"])
        self.assertIn("libreoffice", payload["requirements"])
        self.assertIn("zotero_libreoffice_integration", payload["requirements"])
        self.assertIsNone(payload["probe"])

    def test_zoterify_document_sends_structured_payload_to_bridge(self):
        class RecordingBridge:
            port = 23119

            def __init__(self, output_path):
                self.code = ""
                self.output_path = output_path

            def bridge_endpoint_active(self):
                return True

            def execute_js_http_required(self, code, *, wait_seconds=3):
                self.code = code
                write_docx_with_zotero_bookmark_fields(self.output_path, citation_count=2, bibliography_count=1)
                return {
                    "ok": True,
                    "data": {
                        "ready": True,
                        "converted": True,
                        "field_count": 2,
                        "citation_field_count": 2,
                        "bibliography_field_count": 1,
                        "document_data_written": True,
                        "updated": True,
                    },
                    "error": None,
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "zotero.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}} and group {{zotero:GROUPKEY}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            bridge = RecordingBridge(output)

            payload = docx_zoterify.zoterify_document(runtime, bridge, source, output, open_document=False)

        self.assertTrue(payload["ok"])
        self.assertTrue(payload["ready_for_user"])
        self.assertEqual(payload["backend"], "libreoffice")
        self.assertEqual(payload["converted_placeholders"], 2)
        self.assertEqual(payload["citation_fields"], 2)
        self.assertEqual(payload["bibliography_fields"], 1)
        self.assertTrue(payload["has_zotero_fields"])
        self.assertFalse(payload["saved"])
        self.assertEqual(payload["bibliography"], "auto")
        self.assertEqual(payload["bridge"]["field_count"], 2)
        self.assertIn("convertPlaceholdersToFields", bridge.code)
        self.assertIn('"fieldType": "Bookmark"', bridge.code)
        self.assertIn('"bibliography": {"mode": "auto"', bridge.code)
        self.assertIn('"itemID": 1', bridge.code)
        self.assertIn('"itemID": 5', bridge.code)
        self.assertIn("currentDoc = false", bridge.code)
        self.assertIn("currentCommandPromise = Promise.resolve()", bridge.code)

    def test_zoterify_document_writes_debug_artifacts_only_when_requested(self):
        class RecordingBridge:
            port = 23119

            def __init__(self, output_path):
                self.output_path = output_path

            def bridge_endpoint_active(self):
                return True

            def execute_js_http_required(self, code, *, wait_seconds=3):
                write_docx_with_zotero_bookmark_fields(self.output_path, citation_count=1, bibliography_count=1)
                return {
                    "ok": True,
                    "data": {
                        "ready": True,
                        "converted": True,
                        "field_count": 1,
                        "document_data_written": True,
                        "updated": True,
                    },
                    "error": None,
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "final.docx"
            debug_dir = Path(tmpdir) / "debug"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )

            payload = docx_zoterify.zoterify_document(
                runtime,
                RecordingBridge(output),
                source,
                output,
                open_document=False,
                debug_dir=debug_dir,
            )

            self.assertEqual(payload["artifacts"]["output"], str(output))
            self.assertEqual(payload["artifacts"]["debug_dir"], str(debug_dir))
            self.assertTrue((debug_dir / "01-placeholder-map.json").exists())
            self.assertTrue((debug_dir / "02-bridge-result.json").exists())
            self.assertTrue((debug_dir / "03-inspect-citations.json").exists())

    def test_zoterify_document_warms_up_libreoffice_connection_and_retries(self):
        class WarmingBridge:
            port = 23119

            def __init__(self, output_path):
                self.output_path = output_path
                self.calls = 0

            def bridge_endpoint_active(self):
                return True

            def execute_js_http_required(self, code, *, wait_seconds=3):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "ok": True,
                        "data": {
                            "ready": False,
                            "converted": False,
                            "error": "can't access property \"beginTransaction\", _lastDataListener is undefined",
                        },
                        "error": None,
                    }
                write_docx_with_zotero_bookmark_fields(self.output_path, citation_count=1, bibliography_count=1)
                return {
                    "ok": True,
                    "data": {
                        "ready": True,
                        "converted": True,
                        "field_count": 2,
                        "citation_field_count": 1,
                        "bibliography_field_count": 1,
                        "document_data_written": True,
                        "updated": True,
                    },
                    "error": None,
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "final.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            bridge = WarmingBridge(output)

            with (
                mock.patch.object(docx_zoterify, "_working_output_path", return_value=output),
                mock.patch.object(docx_zoterify, "_open_in_libreoffice", return_value={"attempted": True, "ok": True}),
                mock.patch.object(
                    docx_zoterify,
                    "_warm_up_libreoffice_zotero_connection",
                    return_value={"attempted": True, "ok": True, "method": "test-refresh"},
                ) as warmup,
                mock.patch.object(docx_zoterify, "_save_active_libreoffice_document", return_value={"attempted": True, "ok": True}),
                mock.patch.object(docx_zoterify.time, "sleep"),
            ):
                payload = docx_zoterify.zoterify_document(runtime, bridge, source, output, open_document=True)

        self.assertTrue(payload["ok"])
        self.assertEqual(bridge.calls, 2)
        warmup.assert_called_once()
        self.assertEqual(payload["libreoffice_warmup"]["method"], "test-refresh")
        self.assertTrue(payload["has_zotero_fields"])

    def test_zoterify_document_launches_zotero_for_bridge_endpoint(self):
        class DelayedBridge:
            port = 23119

            def __init__(self, output_path):
                self.output_path = output_path
                self.active_calls = 0

            def bridge_endpoint_active(self):
                self.active_calls += 1
                return self.active_calls >= 2

            def execute_js_http_required(self, code, *, wait_seconds=3):
                write_docx_with_zotero_bookmark_fields(self.output_path, citation_count=1, bibliography_count=1)
                return {
                    "ok": True,
                    "data": {
                        "ready": True,
                        "converted": True,
                        "field_count": 2,
                        "citation_field_count": 1,
                        "bibliography_field_count": 1,
                        "document_data_written": True,
                        "updated": True,
                    },
                    "error": None,
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            source = Path(tmpdir) / "source.docx"
            output = Path(tmpdir) / "final.docx"
            write_docx_with_document_xml(
                source,
                '<w:p><w:r><w:t>Known {{zotero:REG12345}}.</w:t></w:r></w:p>',
            )
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            bridge = DelayedBridge(output)

            with mock.patch(
                "cli_anything.zotero.core.discovery.launch_zotero",
                return_value={"connector_ready": True, "local_api_ready": False},
            ) as launch:
                payload = docx_zoterify.zoterify_document(runtime, bridge, source, output, open_document=False)

        launch.assert_called_once()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["zotero_startup"]["attempted"])
        self.assertTrue(payload["has_zotero_fields"])

    def test_normalize_custom_properties_for_word_preserves_zotero_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "zotero.docx"
            write_docx_with_zotero_bookmark_fields(path, citation_count=1, bibliography_count=1)
            before = zipfile.ZipFile(path).read("docProps/custom.xml").decode("utf-8")

            docx_zoterify._normalize_custom_properties_for_word(path)

            after = zipfile.ZipFile(path).read("docProps/custom.xml").decode("utf-8")
            report = docx_mod.inspect_citations(path)

        self.assertIn("&quot;", before)
        self.assertNotIn("&quot;", after)
        self.assertEqual(report["field_counts"]["zotero"], 2)
        self.assertTrue(any("CSL_BIBLIOGRAPHY" in field["instruction"] for field in report["fields"]))


class SQLiteInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.env = create_sample_environment(Path(self.tmpdir.name))

    def test_fetch_libraries(self):
        libraries = zotero_sqlite.fetch_libraries(self.env["sqlite_path"])
        self.assertEqual(len(libraries), 2)
        self.assertEqual([entry["type"] for entry in libraries], ["user", "group"])
        self.assertEqual(libraries[1]["groupID"], 42)
        self.assertEqual(libraries[1]["groupName"], "Sample Group")

    def test_readonly_connection_uses_sqlite_locking_and_query_only(self):
        with closing(zotero_sqlite.connect_readonly(self.env["sqlite_path"])) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM items")

    def test_fetch_collections_and_tree(self):
        collections = zotero_sqlite.fetch_collections(self.env["sqlite_path"], library_id=1)
        self.assertIn("Sample Collection", [entry["collectionName"] for entry in collections])
        tree = zotero_sqlite.build_collection_tree(collections)
        self.assertIn("Sample Collection", [entry["collectionName"] for entry in tree])

    def test_resolve_item_flattens_fields_and_includes_creators_tags(self):
        item = zotero_sqlite.resolve_item(self.env["sqlite_path"], "REG12345")
        self.assertEqual(item["title"], "Sample Title")
        self.assertNotIn("fields", item)
        self.assertEqual(item["url"], "https://example.com/paper")
        self.assertEqual(item["creators"][0]["lastName"], "Lovelace")
        self.assertEqual(item["tags"][0]["name"], "sample-tag")

    def test_fetch_item_children_and_attachments(self):
        children = zotero_sqlite.fetch_item_children(self.env["sqlite_path"], "REG12345")
        self.assertEqual(len(children), 2)
        attachments = zotero_sqlite.fetch_item_attachments(self.env["sqlite_path"], "REG12345")
        self.assertEqual(len(attachments), 1)
        resolved = zotero_sqlite.resolve_attachment_real_path(attachments[0], self.env["data_dir"])
        self.assertTrue(str(resolved).endswith("paper.pdf"))

        linked_attachments = zotero_sqlite.fetch_item_attachments(self.env["sqlite_path"], "REG67890")
        self.assertEqual(len(linked_attachments), 1)
        linked_resolved = zotero_sqlite.resolve_attachment_real_path(linked_attachments[0], self.env["data_dir"])
        self.assertEqual(linked_resolved, "C:\\Users\\Public\\linked.pdf")

    def test_duplicate_key_resolution_requires_library_context(self):
        with self.assertRaises(zotero_sqlite.AmbiguousReferenceError):
            zotero_sqlite.resolve_item(self.env["sqlite_path"], "DUPITEM1")
        with self.assertRaises(zotero_sqlite.AmbiguousReferenceError):
            zotero_sqlite.resolve_collection(self.env["sqlite_path"], "DUPCOLL1")
        with self.assertRaises(zotero_sqlite.AmbiguousReferenceError):
            zotero_sqlite.resolve_saved_search(self.env["sqlite_path"], "DUPSEARCH")

        user_item = zotero_sqlite.resolve_item(self.env["sqlite_path"], "DUPITEM1", library_id=1)
        group_item = zotero_sqlite.resolve_item(self.env["sqlite_path"], "DUPITEM1", library_id=2)
        self.assertEqual(user_item["title"], "User Duplicate Title")
        self.assertEqual(group_item["title"], "Group Duplicate Title")

        group_collection = zotero_sqlite.resolve_collection(self.env["sqlite_path"], "DUPCOLL1", library_id=2)
        self.assertEqual(group_collection["collectionName"], "Group Duplicate Collection")

        group_search = zotero_sqlite.resolve_saved_search(self.env["sqlite_path"], "DUPSEARCH", library_id=2)
        self.assertEqual(group_search["savedSearchName"], "Group Duplicate Search")

    def test_cross_library_unique_key_still_resolves_without_session_context(self):
        group_item = zotero_sqlite.resolve_item(self.env["sqlite_path"], "GROUPKEY")
        self.assertEqual(group_item["libraryID"], 2)
        group_collection = zotero_sqlite.resolve_collection(self.env["sqlite_path"], "GCOLLAAA")
        self.assertEqual(group_collection["libraryID"], 2)

    def test_fetch_saved_searches_and_tags(self):
        searches = zotero_sqlite.fetch_saved_searches(self.env["sqlite_path"], library_id=1)
        self.assertEqual(searches[0]["savedSearchName"], "Important")
        tags = zotero_sqlite.fetch_tags(self.env["sqlite_path"], library_id=1)
        self.assertEqual(tags[0]["name"], "sample-tag")
        items = zotero_sqlite.fetch_tag_items(self.env["sqlite_path"], "sample-tag", library_id=1)
        self.assertGreaterEqual(len(items), 1)

    def test_find_collections_and_items_and_notes(self):
        collections = zotero_sqlite.find_collections(self.env["sqlite_path"], "collection", library_id=1, limit=10)
        self.assertGreaterEqual(len(collections), 2)
        self.assertIn("Archive Collection", [entry["collectionName"] for entry in collections])

        fuzzy_items = zotero_sqlite.find_items_by_title(self.env["sqlite_path"], "Sample", library_id=1, limit=10)
        self.assertEqual(fuzzy_items[0]["key"], "REG12345")
        exact_items = zotero_sqlite.find_items_by_title(self.env["sqlite_path"], "Sample Title", library_id=1, exact_title=True, limit=10)
        self.assertEqual(exact_items[0]["itemID"], 1)

        notes = zotero_sqlite.fetch_item_notes(self.env["sqlite_path"], "REG12345")
        self.assertEqual(notes[0]["typeName"], "note")
        self.assertEqual(notes[0]["noteText"], "Example note")

    def test_trash_visibility_ancestor_state_and_pdf_state(self):
        with closing(sqlite3.connect(self.env["sqlite_path"])) as conn:
            conn.execute("INSERT INTO deletedItems VALUES (4, '2026-09-01 10:00:00')")
            conn.execute("INSERT INTO itemTypes VALUES (4, 'annotation', NULL, 1)")
            conn.execute("INSERT INTO items VALUES (9, 4, '2026-01-01', '2026-01-02', '2026-01-02', 1, 'ANNOTKEY', 1, 1)")
            conn.execute("INSERT INTO itemAnnotations VALUES (9, 8, 1, '', 'Text', '', '#ffd400', '1', '1', '{}', 0)")
            conn.commit()

        self.assertIsNone(zotero_sqlite.resolve_item(self.env["sqlite_path"], "REG67890"))
        trashed = zotero_sqlite.resolve_item(self.env["sqlite_path"], "REG67890", trash="only")
        self.assertEqual(
            (trashed["deleted"], trashed["dateDeleted"], trashed["ancestorDeleted"], trashed["effectiveDeleted"]),
            (True, "2026-09-01 10:00:00", False, True),
        )
        child = zotero_sqlite.fetch_item_attachments(self.env["sqlite_path"], "REG67890", trash="only")[0]
        self.assertFalse(child["deleted"])
        self.assertTrue(child["ancestorDeleted"])
        self.assertTrue(child["effectiveDeleted"])
        annotation = zotero_sqlite.resolve_item(self.env["sqlite_path"], "ANNOTKEY", trash="only")
        self.assertFalse(annotation["deleted"])
        self.assertTrue(annotation["ancestorDeleted"])
        self.assertTrue(annotation["effectiveDeleted"])

        collections = {row["key"]: row for row in zotero_sqlite.fetch_collections(self.env["sqlite_path"], library_id=1)}
        self.assertEqual(
            (collections["COLLAAAA"]["itemCount"], collections["COLLAAAA"]["activeItemCount"], collections["COLLAAAA"]["trashedItemCount"]),
            (1, 1, 1),
        )
        self.assertEqual(len(zotero_sqlite.fetch_tag_items(self.env["sqlite_path"], "sample-tag", library_id=1)), 1)
        self.assertEqual(len(zotero_sqlite.fetch_tag_items(self.env["sqlite_path"], "sample-tag", library_id=1, trash="include")), 2)

        with closing(sqlite3.connect(self.env["sqlite_path"])) as conn:
            conn.execute("INSERT INTO deletedItems VALUES (2, '2026-09-01 10:01:00')")
            conn.commit()
        parent = zotero_sqlite.resolve_item(self.env["sqlite_path"], "REG12345")
        self.assertFalse(parent["hasPdf"])
        self.assertTrue(parent["hasTrashedPdf"])
        self.assertEqual([row["key"] for row in zotero_sqlite.fetch_item_children(self.env["sqlite_path"], "REG12345")], ["NOTEKEY"])
        trashed_children = zotero_sqlite.fetch_item_children(self.env["sqlite_path"], "REG12345", trash="only")
        self.assertEqual([row["key"] for row in trashed_children], ["ATTACHKEY"])

    def test_direct_sqlite_writes_are_disabled(self):
        with self.assertRaisesRegex(RuntimeError, "Direct writes"):
            zotero_sqlite.connect_writable(self.env["sqlite_path"])


class HttpUtilityTests(unittest.TestCase):
    def test_build_runtime_context_reports_unavailable_services(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            with (
                mock.patch.object(zotero_http, "connector_is_available", return_value=(False, "unavailable")),
                mock.patch.object(zotero_http, "local_api_is_available", return_value=(False, "unavailable")),
            ):
                runtime = discovery.build_runtime_context(
                    data_dir=str(env["data_dir"]),
                    profile_dir=str(env["profile_dir"]),
                    executable=str(env["executable"]),
                )
            self.assertFalse(runtime.connector_available)
            self.assertFalse(runtime.local_api_available)

    def test_catalog_style_list_parses_csl(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            styles = catalog.list_styles(runtime)
            self.assertEqual(styles[0]["title"], "Sample Style")

    def test_wait_for_endpoint_requires_explicit_ready_status(self):
        with mock.patch.object(zotero_http, "request", return_value=zotero_http.HttpResponse(403, {}, "")):
            ready = zotero_http.wait_for_endpoint(
                23191,
                "/api/",
                timeout=0.01,
                poll_interval=0.001,
                headers={"Zotero-API-Version": zotero_http.LOCAL_API_VERSION},
            )
        self.assertFalse(ready)

        with mock.patch.object(zotero_http, "request", return_value=zotero_http.HttpResponse(200, {}, "")):
            ready = zotero_http.wait_for_endpoint(
                23191,
                "/api/",
                timeout=0.01,
                poll_interval=0.001,
                headers={"Zotero-API-Version": zotero_http.LOCAL_API_VERSION},
            )
        self.assertTrue(ready)

    def test_launch_zotero_raises_when_executable_is_unresolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            runtime.environment.executable = None
            with self.assertRaisesRegex(RuntimeError, "could not be resolved"):
                discovery.launch_zotero(runtime)

    def test_launch_zotero_opens_macos_app_bundle_from_inner_executable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            app_bundle = Path(tmpdir) / "Applications" / "Zotero.app"
            executable = app_bundle / "Contents" / "MacOS" / "zotero"
            executable.parent.mkdir(parents=True)
            executable.write_text("", encoding="utf-8")
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(executable),
            )
            runtime.environment.local_api_enabled_configured = True

            with mock.patch("sys.platform", "darwin"):
                with mock.patch("cli_anything.zotero.core.discovery.subprocess.Popen") as popen:
                    with mock.patch("cli_anything.zotero.core.discovery.zotero_http.wait_for_endpoint", side_effect=[True, True]) as wait:
                        popen.return_value.pid = 123
                        payload = discovery.launch_zotero(runtime)

            popen.assert_called_once_with(["open", str(app_bundle)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(wait.call_count, 2)
            self.assertTrue(payload["connector_ready"])
            self.assertTrue(payload["local_api_ready"])

    def test_ensure_local_api_ready_launches_zotero_when_unavailable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            runtime.local_api_available = False

            with mock.patch(
                "cli_anything.zotero.core.discovery.launch_zotero",
                return_value={"connector_ready": True, "local_api_ready": True},
            ) as launch:
                payload = discovery.ensure_local_api_ready(runtime)

        launch.assert_called_once()
        self.assertTrue(payload["ok"])
        self.assertTrue(runtime.local_api_available)

    def test_ensure_bridge_endpoint_ready_launches_zotero_and_waits_for_bridge(self):
        class DelayedBridge:
            def __init__(self):
                self.calls = 0

            def bridge_endpoint_active(self):
                self.calls += 1
                return self.calls >= 3

        with tempfile.TemporaryDirectory() as tmpdir:
            env = create_sample_environment(Path(tmpdir))
            runtime = discovery.build_runtime_context(
                data_dir=str(env["data_dir"]),
                profile_dir=str(env["profile_dir"]),
                executable=str(env["executable"]),
            )
            bridge = DelayedBridge()

            with mock.patch(
                "cli_anything.zotero.core.discovery.launch_zotero",
                return_value={"connector_ready": True, "local_api_ready": False},
            ) as launch:
                payload = discovery.ensure_bridge_endpoint_ready(runtime, bridge, wait_timeout=1, poll_interval=0.01)

        launch.assert_called_once()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["endpoint_active"])


class ImportCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.env = create_sample_environment(Path(self.tmpdir.name))
        self.server_context = fake_zotero_http_server(
            sqlite_path=self.env["sqlite_path"], data_dir=self.env["data_dir"]
        )
        self.server = self.server_context.__enter__()
        self.addCleanup(self.server_context.__exit__, None, None, None)
        self.runtime = discovery.build_runtime_context(
            data_dir=str(self.env["data_dir"]),
            profile_dir=str(self.env["profile_dir"]),
            executable=str(self.env["executable"]),
        )
        self.runtime.environment.port = self.server["port"]
        self.runtime.connector_available = True

    def test_enable_local_api_reports_idempotent_state(self):
        payload = imports_mod.enable_local_api(self.runtime)
        self.assertTrue(payload["enabled"])
        self.assertFalse(payload["already_enabled"])
        self.assertTrue(Path(payload["user_js_path"]).exists())

        refreshed = discovery.build_runtime_context(
            data_dir=str(self.env["data_dir"]),
            profile_dir=str(self.env["profile_dir"]),
            executable=str(self.env["executable"]),
        )
        second = imports_mod.enable_local_api(refreshed)
        self.assertTrue(second["already_enabled"])

    def test_import_json_uses_session_collection_and_tags(self):
        json_path = Path(self.tmpdir.name) / "items.json"
        json_path.write_text('[{"itemType": "journalArticle", "title": "Imported"}]', encoding="utf-8")

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_items") as save_items:
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session") as update_session:
                    payload = imports_mod.import_json(
                        self.runtime,
                        json_path,
                        tags=["alpha", "beta"],
                        collection_ref="COLLAAAA",
                    )

        save_items.assert_called_once()
        submitted_items = save_items.call_args.args[1]
        self.assertEqual(submitted_items[0]["title"], "Imported")
        self.assertTrue(submitted_items[0]["id"].startswith("cli-anything-zotero-"))
        update_session.assert_called_once()
        self.assertEqual(update_session.call_args.kwargs["target"], "C1")
        self.assertEqual(update_session.call_args.kwargs["tags"], ["alpha", "beta"])
        self.assertEqual(payload["submitted_count"], 1)
        self.assertEqual(payload["target"]["treeViewID"], "C1")
        self.assertTrue(payload["ok"])

    def test_import_file_posts_raw_text_and_explicit_tree_view_target(self):
        ris_path = Path(self.tmpdir.name) / "sample.ris"
        ris_path.write_text("TY  - JOUR\nTI  - Imported Title\nER  - \n", encoding="utf-8")

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch("cli_anything.zotero.utils.zotero_http.connector_import_text", return_value=[{"title": "Imported Title"}]) as import_text:
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session") as update_session:
                    payload = imports_mod.import_file(
                        self.runtime,
                        ris_path,
                        collection_ref="C1",
                        tags=["imported"],
                    )

        import_text.assert_called_once()
        self.assertIn("Imported Title", import_text.call_args.args[1])
        update_session.assert_called_once()
        self.assertEqual(update_session.call_args.kwargs["target"], "C1")
        self.assertEqual(payload["imported_count"], 1)
        self.assertTrue(payload["ok"])

    def test_import_json_strips_inline_attachments_and_uploads_local_pdf(self):
        pdf_path = Path(self.tmpdir.name) / "inline.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("inline"))
        json_path = Path(self.tmpdir.name) / "items.json"
        json_path.write_text(
            '[{"itemType": "journalArticle", "title": "Imported", "attachments": [{"path": "%s"}]}]' % str(pdf_path).replace("\\", "\\\\"),
            encoding="utf-8",
        )

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_items") as save_items:
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                        payload = imports_mod.import_json(
                            self.runtime,
                            json_path,
                            collection_ref="C1",
                            attachment_timeout=91,
                        )

        submitted_items = save_items.call_args.args[1]
        self.assertNotIn("attachments", submitted_items[0])
        self.assertEqual(payload["attachment_summary"]["created_count"], 1)
        self.assertEqual(payload["status"], "success")
        save_attachment.assert_called_once()
        self.assertEqual(save_attachment.call_args.kwargs["parent_item_id"], submitted_items[0]["id"])
        self.assertEqual(save_attachment.call_args.kwargs["timeout"], 91)
        self.assertTrue(save_attachment.call_args.kwargs["url"].startswith("file:///"))
        self.assertTrue(save_attachment.call_args.kwargs["content"].startswith(b"%PDF-"))

    def test_import_json_url_attachment_uses_delay_and_default_timeout(self):
        json_path = Path(self.tmpdir.name) / "items.json"
        with fake_zotero_http_server() as server:
            json_path.write_text(
                json.dumps(
                    [
                        {
                            "itemType": "journalArticle",
                            "title": "Imported URL",
                            "attachments": [
                                {
                                    "url": f"http://127.0.0.1:{server['port']}/downloads/wrong-content-type.pdf",
                                    "delay_ms": 10,
                                }
                            ],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.object(self.runtime, "connector_available", True):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_items"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                        with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                            with mock.patch("cli_anything.zotero.core.imports.time.sleep") as sleep:
                                payload = imports_mod.import_json(
                                    self.runtime,
                                    json_path,
                                    collection_ref="C1",
                                    attachment_timeout=47,
                                )

        sleep.assert_called_once_with(0.01)
        save_attachment.assert_called_once()
        self.assertEqual(save_attachment.call_args.kwargs["timeout"], 47)
        self.assertEqual(payload["attachment_summary"]["created_count"], 1)

    def test_import_json_duplicate_inline_attachments_are_skipped(self):
        pdf_path = Path(self.tmpdir.name) / "duplicate.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("duplicate"))
        json_path = Path(self.tmpdir.name) / "items.json"
        json_path.write_text(
            json.dumps(
                [
                    {
                        "itemType": "journalArticle",
                        "title": "Imported Duplicate",
                        "attachments": [
                            {"path": str(pdf_path)},
                            {"path": str(pdf_path)},
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_items"):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                        payload = imports_mod.import_json(self.runtime, json_path, collection_ref="C1")

        save_attachment.assert_called_once()
        self.assertEqual(payload["attachment_summary"]["created_count"], 1)
        self.assertEqual(payload["attachment_summary"]["skipped_count"], 1)
        self.assertEqual(payload["attachment_results"][1]["status"], "skipped_duplicate")

    def test_import_json_rejects_invalid_inline_attachment_schema(self):
        json_path = Path(self.tmpdir.name) / "invalid-attachments.json"
        json_path.write_text(
            json.dumps(
                [
                    {
                        "itemType": "journalArticle",
                        "title": "Broken",
                        "attachments": [{"path": "a.pdf", "url": "https://example.com/a.pdf"}],
                    }
                ]
            ),
            encoding="utf-8",
        )
        with mock.patch.object(self.runtime, "connector_available", True):
            with self.assertRaises(RuntimeError):
                imports_mod.import_json(self.runtime, json_path)

    def test_import_file_manifest_partial_success_records_attachment_failures(self):
        ris_path = Path(self.tmpdir.name) / "sample.ris"
        ris_path.write_text("TY  - JOUR\nTI  - Imported Title\nER  - \n", encoding="utf-8")
        pdf_path = Path(self.tmpdir.name) / "manifest.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("manifest"))
        manifest_path = Path(self.tmpdir.name) / "attachments.json"
        manifest_path.write_text(
            json.dumps(
                [
                    {
                        "index": 0,
                        "attachments": [
                            {"path": str(pdf_path)},
                            {"path": str(Path(self.tmpdir.name) / "missing.pdf")},
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch(
                "cli_anything.zotero.utils.zotero_http.connector_import_text",
                return_value=[{"id": "imported-1", "title": "Imported Title"}],
            ):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                        payload = imports_mod.import_file(
                            self.runtime,
                            ris_path,
                            collection_ref="C1",
                            attachments_manifest=manifest_path,
                        )

        save_attachment.assert_called_once()
        self.assertEqual(payload["status"], "partial_success")
        self.assertEqual(payload["attachment_summary"]["created_count"], 1)
        self.assertEqual(payload["attachment_summary"]["failed_count"], 1)
        self.assertIn("Attachment file not found", payload["attachment_results"][1]["error"])

    def test_import_file_manifest_title_mismatch_marks_attachment_failure(self):
        ris_path = Path(self.tmpdir.name) / "sample.ris"
        ris_path.write_text("TY  - JOUR\nTI  - Imported Title\nER  - \n", encoding="utf-8")
        pdf_path = Path(self.tmpdir.name) / "manifest.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("manifest"))
        manifest_path = Path(self.tmpdir.name) / "attachments.json"
        manifest_path.write_text(
            json.dumps(
                [
                    {
                        "index": 0,
                        "expected_title": "Different Title",
                        "attachments": [{"path": str(pdf_path)}],
                    }
                ]
            ),
            encoding="utf-8",
        )

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch(
                "cli_anything.zotero.utils.zotero_http.connector_import_text",
                return_value=[{"id": "imported-1", "title": "Imported Title"}],
            ):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                        payload = imports_mod.import_file(
                            self.runtime,
                            ris_path,
                            collection_ref="C1",
                            attachments_manifest=manifest_path,
                        )

        save_attachment.assert_not_called()
        self.assertEqual(payload["status"], "partial_success")
        self.assertIn("title mismatch", payload["attachment_results"][0]["error"])

    def test_import_file_manifest_index_out_of_range_and_missing_connector_id_fail_cleanly(self):
        ris_path = Path(self.tmpdir.name) / "sample.ris"
        ris_path.write_text("TY  - JOUR\nTI  - Imported Title\nER  - \n", encoding="utf-8")
        pdf_path = Path(self.tmpdir.name) / "manifest.pdf"
        pdf_path.write_bytes(sample_pdf_bytes("manifest"))
        manifest_path = Path(self.tmpdir.name) / "attachments.json"
        manifest_path.write_text(
            json.dumps(
                [
                    {"index": 1, "attachments": [{"path": str(pdf_path)}]},
                    {"index": 0, "attachments": [{"path": str(pdf_path)}]},
                ]
            ),
            encoding="utf-8",
        )

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch(
                "cli_anything.zotero.utils.zotero_http.connector_import_text",
                return_value=[{"title": "Imported Title"}],
            ):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_save_attachment") as save_attachment:
                        payload = imports_mod.import_file(
                            self.runtime,
                            ris_path,
                            collection_ref="C1",
                            attachments_manifest=manifest_path,
                        )

        save_attachment.assert_not_called()
        self.assertEqual(payload["attachment_summary"]["failed_count"], 2)
        self.assertIn("index 1", payload["attachment_results"][0]["error"])
        self.assertIn("did not include a connector id", payload["attachment_results"][1]["error"])

    def test_import_json_rejects_invalid_json(self):
        json_path = Path(self.tmpdir.name) / "bad.json"
        json_path.write_text("{not-valid", encoding="utf-8")
        with mock.patch.object(self.runtime, "connector_available", True):
            with self.assertRaises(RuntimeError):
                imports_mod.import_json(self.runtime, json_path)

    def test_import_requires_connector(self):
        json_path = Path(self.tmpdir.name) / "items.json"
        json_path.write_text("[]", encoding="utf-8")
        with mock.patch.object(self.runtime, "connector_available", False):
            with self.assertRaises(RuntimeError):
                imports_mod.import_json(self.runtime, json_path)

    def test_normalize_doi_strips_url_and_punctuation(self):
        self.assertEqual(
            imports_mod.normalize_doi("https://doi.org/10.1038/s41592-024-02201-0."),
            "10.1038/s41592-024-02201-0",
        )
        self.assertEqual(imports_mod.normalize_doi("doi:10.1/abc"), "10.1/abc")

    def test_split_bibtex_entries(self):
        content = "@article{a, title={A},}\n\n@article{b, title={B},}\n"
        entries = imports_mod._split_bibtex_entries(content)
        self.assertEqual(len(entries), 2)
        self.assertIn("@article{a", entries[0])
        self.assertIn("@article{b", entries[1])
        self.assertEqual(imports_mod._count_bibtex_entries(content), 2)

    def test_application_import_payload_rejects_empty_success(self):
        payload = imports_mod._application_import_payload({"ok": True, "data": None, "error": None})
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "EMPTY_RESULT")

    def test_application_import_payload_reads_structured_success(self):
        payload = imports_mod._application_import_payload(
            {"ok": True, "data": {"ok": True, "key": "ABCDEFGH", "title": "Paper"}, "error": None}
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["key"], "ABCDEFGH")

    def test_format_bridge_error_never_returns_empty_object(self):
        from cli_anything.zotero.core import jsbridge

        self.assertEqual(jsbridge._format_bridge_error({}), "unknown bridge error")
        self.assertEqual(jsbridge._format_bridge_error({"error": "boom"}), "boom")
        self.assertEqual(jsbridge._format_bridge_error(None), "unknown bridge error")

    def test_import_doi_falls_back_to_crossref_bibtex(self):
        class FakeBridge:
            def find_items_by_doi(self, doi, *, library_id=1, limit=20):
                return {"ok": True, "data": [], "error": None}

            def import_from_doi(self, doi, *, collection_key=None, tags=None, library_id=1):
                return {
                    "ok": True,
                    "data": {
                        "ok": False,
                        "code": "TRANSLATOR_EMPTY",
                        "error": "No items returned from any translator",
                    },
                    "error": None,
                }

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch(
                "cli_anything.zotero.core.imports.fetch_crossref_bibtex",
                return_value="@article{X, title={Fallback Title}, DOI={10.1038/s41592-024-02201-0}}",
            ):
                with mock.patch(
                    "cli_anything.zotero.utils.zotero_http.connector_import_text",
                    return_value=[{"key": "FALLBACK1", "title": "Fallback Title"}],
                ) as import_text:
                    with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session") as update_session:
                        payload = imports_mod.import_doi(
                            self.runtime,
                            FakeBridge(),
                            "https://doi.org/10.1038/s41592-024-02201-0",
                            collection_key="COLLAAAA",
                            tags=["virtual-cell"],
                        )

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "crossref-bibtex")
        self.assertEqual(payload["key"], "FALLBACK1")
        self.assertEqual(payload["status"], "success")
        import_text.assert_called_once()
        self.assertEqual(import_text.call_args.kwargs.get("content_type"), "text/x-bibtex")
        update_session.assert_called_once()
        self.assertEqual(update_session.call_args.kwargs["tags"], ["virtual-cell"])

    def test_import_doi_dedupes_existing_library_item(self):
        class FakeBridge:
            def find_items_by_doi(self, doi, *, library_id=1, limit=20):
                return {
                    "ok": True,
                    "data": [{"key": "EXISTING1", "title": "Already Here", "DOI": doi}],
                    "error": None,
                }

            def add_to_collection(self, item_key, collection_key, *, library_id=1):
                return {"ok": True, "data": "added", "error": None}

            def manage_tags(self, item_key, add_tags, remove_tags, *, library_id=1):
                return {"ok": True, "data": "tagged", "error": None}

            def import_from_doi(self, *args, **kwargs):
                raise AssertionError("translator should not run when dedupe hits")

        payload = imports_mod.import_doi(
            self.runtime,
            FakeBridge(),
            "10.1038/s41592-024-02201-0",
            collection_key="COLLAAAA",
            tags=["t1"],
            dedupe=True,
            if_exists="file",
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "already_exists")
        self.assertEqual(payload["key"], "EXISTING1")
        self.assertEqual(payload["source"], "library-dedupe")
        self.assertTrue(payload.get("modified"))

    def test_result_helpers_and_doctor_shape(self):
        from cli_anything.zotero.core import doctor as doctor_mod
        from cli_anything.zotero.core.results import exit_code_for, result_payload

        ok_payload = result_payload(action="x", ok=True, status="success", code="OK")
        self.assertEqual(exit_code_for(ok_payload), 0)
        bad = result_payload(action="x", ok=False, status="error", code="E", error="nope")
        self.assertEqual(exit_code_for(bad), 1)
        partial = result_payload(action="x", ok=True, status="partial_success")
        self.assertEqual(exit_code_for(partial), 1)

        class FakeBridge:
            def bridge_endpoint_active(self):
                return False

            def execute_js_http_required(self, *args, **kwargs):
                return {"ok": False, "data": None, "error": "down"}

        payload = doctor_mod.run_doctor(self.runtime, FakeBridge())
        self.assertEqual(payload["action"], "app_doctor")
        self.assertIn("checks", payload)
        self.assertIn("next_steps", payload)
        self.assertIn("write_ready", payload)

    def test_pdf_source_and_arxiv_helpers(self):
        from cli_anything.zotero.core import add as add_mod
        from cli_anything.zotero.core import pdf_fetch

        self.assertEqual(pdf_fetch.parse_sources("zotero,arxiv"), ["zotero", "arxiv"])
        self.assertEqual(pdf_fetch.extract_arxiv_id("https://arxiv.org/abs/2602.02093v1"), "2602.02093")
        self.assertEqual(add_mod.normalize_arxiv_id("arXiv:2602.02093"), "2602.02093")
        self.assertTrue(pdf_fetch.arxiv_pdf_urls("10.48550/arXiv.2602.02093")[0].endswith("2602.02093.pdf"))
        with self.assertRaises(ValueError):
            pdf_fetch.parse_sources("scihub")

    def test_fetch_pdf_already_has_pdf_short_circuit(self):
        from cli_anything.zotero.core import pdf_fetch

        class FakeBridge:
            def find_pdf(self, *args, **kwargs):
                raise AssertionError("should not call find_pdf")

        with mock.patch(
            "cli_anything.zotero.core.catalog.get_item",
            return_value={"key": "ABCDEFGH", "title": "T", "DOI": "10.1/x", "hasPdf": True},
        ):
            payload = pdf_fetch.fetch_pdf_for_item(self.runtime, FakeBridge(), "ABCDEFGH")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["code"], "ALREADY_HAS_PDF")

    def test_add_doi_wraps_import(self):
        from cli_anything.zotero.core import add as add_mod

        class FakeBridge:
            pass

        with mock.patch(
            "cli_anything.zotero.core.imports.import_doi",
            return_value={
                "ok": True,
                "status": "success",
                "code": "IMPORTED",
                "key": "NEWITEM1",
                "title": "Paper",
                "DOI": "10.1/xyz",
                "source": "crossref-bibtex",
            },
        ):
            payload = add_mod.add_doi(self.runtime, FakeBridge(), "10.1/xyz", fetch_pdf=False)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "add_doi")
        self.assertEqual(payload["key"], "NEWITEM1")
        self.assertNotIn("import_result", payload)

    def test_csl_json_conversion(self):
        from cli_anything.zotero.core.csl import csl_item_to_connector, normalize_import_json_payload

        csl = {
            "type": "article-journal",
            "title": "Hello CSL",
            "DOI": "10.1/csl",
            "author": [{"family": "Doe", "given": "Jane"}],
            "issued": {"date-parts": [[2024, 1, 2]]},
            "container-title": "Nature Methods",
        }
        item = csl_item_to_connector(csl)
        self.assertEqual(item["itemType"], "journalArticle")
        self.assertEqual(item["DOI"], "10.1/csl")
        self.assertEqual(item["date"], "2024-1-2")
        items, fmt = normalize_import_json_payload([csl])
        self.assertEqual(fmt, "csl-json")
        self.assertEqual(items[0]["title"], "Hello CSL")

    def test_merge_dry_run_preview(self):
        from cli_anything.zotero.core import hygiene

        seen = {"code": ""}

        class FakeBridge:
            def execute_js(self, code, **kwargs):
                # dry-run uses preview JS, not trash JS
                seen["code"] = code
                return {
                    "ok": True,
                    "data": {
                        "ok": True,
                        "keep": {"key": "KEEPKEY1", "title": "Keep", "tags": ["a"], "attachments": [], "notes": [], "collections": []},
                        "others": [
                            {
                                "key": "OTHERKEY",
                                "title": "Other",
                                "tags": ["b"],
                                "nAttachments": 1,
                                "nNotes": 0,
                                "attachments": [{"key": "ATT1", "title": "pdf"}],
                                "notes": [],
                                "collections": [{"key": "C1", "name": "Col"}],
                            }
                        ],
                        "missing": [],
                        "will": {
                            "move_attachments": 1,
                            "move_notes": 0,
                            "add_tags": ["b"],
                            "add_collections": [{"key": "C1", "name": "Col"}],
                            "trash_items": ["OTHERKEY"],
                        },
                    },
                    "error": None,
                }

        payload = hygiene.merge_items(FakeBridge(), "KEEPKEY1", ["OTHERKEY"], dry_run=True)
        self.assertIn("summarize", seen["code"])
        self.assertNotIn("deleted = true", seen["code"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(payload["summary"]["move_attachments"], 1)
        self.assertIn("b", payload["summary"]["add_tags"])

    def test_merge_uses_one_native_atomic_call(self):
        from cli_anything.zotero.core import hygiene

        calls = []

        class FakeBridge:
            def execute_js(self, code, **kwargs):
                calls.append(code)
                if len(calls) == 1:
                    return {"ok": True, "data": {"ok": True, "keep": {"key": "KEEPKEY1"}, "others": [{"key": "OTHERKEY"}], "missing": [], "will": {}}}
                return {"ok": True, "data": {"ok": True, "code": "MERGED", "keep": "KEEPKEY1", "merged": ["OTHERKEY"]}}

        payload = hygiene.merge_items(FakeBridge(), "KEEPKEY1", ["OTHERKEY"], dry_run=False)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(calls), 2)
        self.assertIn("Zotero.Items.merge(keep, others)", calls[1])
        self.assertNotIn("deleted = true", calls[1])

    def test_duplicates_normalizers_and_clustering(self):
        from cli_anything.zotero.core import duplicates, hygiene

        self.assertEqual(
            duplicates.normalize_title(r"Ni\~{n}o's <i>Model</i> for {Caf\'e} Studies"),
            "ninos model for cafe studies",
        )
        self.assertEqual(
            duplicates.normalize_doi("https://doi.org/https://doi.org/10.1000/ABC.123)."),
            "10.1000/abc.123",
        )
        self.assertEqual(
            imports_mod.normalize_doi("https://doi.org/https://doi.org/10.48550/arXiv.2602.02093."),
            "10.48550/arXiv.2602.02093",
        )
        self.assertFalse(duplicates.looks_like_doi("not-a-doi"))

        records = [
            {
                "key": "ITEM0001",
                "title": "Transitive Paper Title",
                "DOI": "https://doi.org/10.1000/trans",
                "creators": ["Smith"],
                "year": 2024,
                "numAttachments": 0,
                "numPdfAttachments": 0,
                "citationKey": "smith2024a",
                "citationKeyPinned": True,
            },
            {
                "key": "ITEM0002",
                "title": "Different Preprint Title",
                "DOI": "https://doi.org/https://doi.org/10.1000/trans",
                "creators": ["Smith"],
                "year": 2023,
                "numAttachments": 2,
                "numPdfAttachments": 1,
                "citationKey": "smith2023b",
                "citationKeyPinned": True,
            },
            {
                "key": "ITEM0003",
                "title": "Transitive Paper Title!",
                "DOI": "",
                "creators": ["Smith"],
                "year": 2025,
                "numAttachments": 1,
                "numPdfAttachments": 1,
                "citationKey": "smith2025",
                "citationKeyPinned": False,
            },
            {
                "key": "NOAUTH01",
                "title": "Same Title No Creator",
                "DOI": "",
                "creators": [],
                "year": 2024,
            },
            {
                "key": "NOAUTH02",
                "title": "Same Title No Creator",
                "DOI": "",
                "creators": [],
                "year": 2024,
            },
        ]
        clusters_tol1 = duplicates.cluster_records(records, year_tolerance=1)
        self.assertEqual(len(clusters_tol1), 1)
        cluster = clusters_tol1[0]
        self.assertEqual(cluster["count"], 3)
        self.assertTrue(cluster["citation_key_conflict"])
        self.assertEqual(cluster["pinned_citation_keys"], ["smith2023b", "smith2024a"])
        self.assertEqual(cluster["keep_suggestion"], "ITEM0002")
        self.assertEqual(cluster["match_reason"], ["doi", "title+creator+year"])

        clusters_tol0 = duplicates.cluster_records(records, year_tolerance=0)
        self.assertEqual(clusters_tol0[0]["count"], 2)

        hygiene_zotero = hygiene.find_duplicates(self.runtime, by="zotero")
        self.assertFalse(hygiene_zotero["ok"])
        self.assertEqual(hygiene_zotero["code"], "USE_BRIDGE")

    def test_duplicates_find_fails_loudly_and_reports_clusters(self):
        from cli_anything.zotero.core import duplicates

        class FakeBridge:
            def __init__(self, response):
                self._response = response

            def execute_js(self, code, **kwargs):
                if isinstance(self._response, Exception):
                    raise self._response
                return self._response

        self.assertEqual(
            duplicates.find_duplicates(FakeBridge(RuntimeError("boom")))["code"],
            "BRIDGE_ERROR",
        )
        self.assertEqual(
            duplicates.find_duplicates(FakeBridge({"ok": False, "error": "down"}))["code"],
            "BRIDGE_ERROR",
        )
        self.assertEqual(
            duplicates.find_duplicates(FakeBridge({"ok": True, "data": "bad"}))["code"],
            "BRIDGE_BAD_PAYLOAD",
        )
        empty_scan = duplicates.find_duplicates(
            FakeBridge(
                {
                    "ok": True,
                    "data": {
                        "ok": True,
                        "scanned": 0,
                        "libraryTopLevel": 10,
                        "libraryAllItems": 15,
                        "items": [],
                    },
                }
            )
        )
        self.assertFalse(empty_scan["ok"])
        self.assertEqual(empty_scan["code"], "EMPTY_SCAN")

        ok_payload = duplicates.find_duplicates(
            FakeBridge(
                {
                    "ok": True,
                    "data": {
                        "ok": True,
                        "scanned": 2,
                        "libraryTopLevel": 2,
                        "libraryAllItems": 2,
                        "bbt": True,
                        "items": [
                            {"key": "DUP00001", "title": "Paper A", "DOI": "10.1000/a", "creators": ["Doe"], "year": 2024},
                            {"key": "DUP00002", "title": "Paper A", "DOI": "https://doi.org/10.1000/a", "creators": ["Doe"], "year": 2024},
                        ],
                    },
                }
            )
        )
        self.assertTrue(ok_payload["ok"])
        self.assertEqual(ok_payload["group_count"], 1)
        self.assertEqual(ok_payload["count"], 2)
        self.assertEqual(ok_payload["groups"][0]["setID"], 1)

    def test_docx_cite_rejects_bad_mode(self):
        from cli_anything.zotero.core import docx_pipeline

        payload = docx_pipeline.cite_document(
            self.runtime,
            object(),
            "x.docx",
            "y.docx",
            mode="nope",
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "INVALID_MODE")

    def test_audit_log_roundtrip(self):
        from cli_anything.zotero.core import audit as audit_mod
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"ZOTERO_CLI_AUDIT_DIR": tmp}):
                entry = audit_mod.log_event("add_doi", ok=True, status="success", code="IMPORTED", key="ABCDEFGH")
                self.assertEqual(entry["action"], "add_doi")
                self.assertTrue(Path(tmp, "audit.jsonl").is_file())
                rows = audit_mod.tail(5)
                self.assertEqual(rows[-1]["key"], "ABCDEFGH")

    def test_write_audit_records_intent_and_result(self):
        from cli_anything.zotero.core import audit as audit_mod
        from cli_anything.zotero.zotero_cli import _audited_write

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"ZOTERO_CLI_AUDIT_DIR": tmp}, clear=False):
                @_audited_write("test_write")
                def operation(*, key):
                    return 0

                self.assertEqual(operation(key="ABCDEFGH"), 0)
                rows = audit_mod.tail(5)
        self.assertEqual([row["status"] for row in rows], ["intent", "success"])
        self.assertEqual(rows[0]["key"], "ABCDEFGH")

    def test_add_url_routes_doi(self):
        from cli_anything.zotero.core import add as add_mod

        with mock.patch(
            "cli_anything.zotero.core.add.add_doi",
            return_value={"ok": True, "action": "add_doi", "key": "D1", "status": "success"},
        ) as mocked:
            payload = add_mod.add_url(self.runtime, object(), "https://doi.org/10.1038/s41586-021-03819-2")
        mocked.assert_called_once()
        self.assertEqual(payload["action"], "add_url")
        self.assertEqual(payload["url_kind"], "doi")

    def test_import_file_splits_multi_entry_bibtex(self):
        bib_path = Path(self.tmpdir.name) / "multi.bib"
        bib_path.write_text(
            "@article{a, title={One},}\n@article{b, title={Two},}\n",
            encoding="utf-8",
        )
        calls = []

        def fake_import(port, content, *, session_id=None, content_type="text/plain", timeout=120):
            calls.append(content)
            title = "One" if "One" in content else "Two"
            return [{"key": f"K{len(calls)}", "title": title}]

        with mock.patch.object(self.runtime, "connector_available", True):
            with mock.patch(
                "cli_anything.zotero.utils.zotero_http.connector_import_text",
                side_effect=fake_import,
            ):
                with mock.patch("cli_anything.zotero.utils.zotero_http.connector_update_session"):
                    payload = imports_mod.import_file(
                        self.runtime,
                        bib_path,
                        collection_ref="C1",
                        tags=["split"],
                    )

        self.assertEqual(payload["status"], "success")
        self.assertTrue(payload.get("split_bib"))
        self.assertEqual(payload["imported_count"], 2)
        self.assertEqual(len(calls), 2)


class WorkflowCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.env = create_sample_environment(Path(self.tmpdir.name))
        self.server_context = fake_zotero_http_server(
            sqlite_path=self.env["sqlite_path"], data_dir=self.env["data_dir"]
        )
        self.server = self.server_context.__enter__()
        self.addCleanup(self.server_context.__exit__, None, None, None)
        self.runtime = discovery.build_runtime_context(
            data_dir=str(self.env["data_dir"]),
            profile_dir=str(self.env["profile_dir"]),
            executable=str(self.env["executable"]),
        )
        self.runtime.environment.port = self.server["port"]
        self.runtime.connector_available = True

    def test_collection_find_and_item_find(self):
        collections = catalog.find_collections(self.runtime, "sample", limit=10)
        self.assertEqual(collections[0]["key"], "COLLAAAA")

        with mock.patch.object(self.runtime, "local_api_available", False):
            items = catalog.find_items(self.runtime, "Sample", limit=10, library_id=None)
        self.assertEqual(items[0]["key"], "REG12345")
        self.assertEqual(set(items[0]), set(catalog._ITEM_SUMMARY_FIELDS))
        self.assertFalse(items[0]["isAttachment"])

        exact = catalog.find_items(self.runtime, "Sample Title", exact_title=True, limit=10, library_id=None)
        self.assertEqual(exact[0]["itemID"], 1)

    def test_live_catalog_returns_bridge_data(self):
        def live_read(operation, **params):
            data = [{"libraryID": 1, "type": "user"}] if operation == "libraries" else [{
                "itemID": 9,
                "key": "LIVEITEM",
                "libraryID": 1,
                "typeName": "journalArticle",
                "title": "Live",
                "creators": [],
                "abstractNote": "Abstract",
                "hasPdf": False,
                "isAttachment": False,
                "isNote": False,
                "isAnnotation": False,
                "deleted": False,
                "noteContent": None,
            }]
            return {"ok": True, "data": data}

        with mock.patch.object(jsbridge.JSBridgeClient, "catalog_read", side_effect=live_read):
            items = catalog.list_items(self.runtime, limit=1)
        self.assertEqual(set(items[0]), set(catalog._ITEM_SUMMARY_FIELDS))
        self.assertEqual(items[0]["creators"], [])
        self.assertFalse(items[0]["hasPdf"])

    def test_all_catalog_item_lists_return_fixed_summaries(self):
        routes = (
            catalog.collection_items(self.runtime, "COLLAAAA"),
            catalog.item_children(self.runtime, "REG12345"),
            catalog.item_notes(self.runtime, "REG12345"),
            catalog.item_attachments(self.runtime, "REG67890"),
            catalog.search_items(self.runtime, "GSEARCHKEY", library_id=2),
            catalog.tag_items(self.runtime, "sample-tag"),
        )
        for items in routes:
            self.assertTrue(items)
            self.assertEqual(set(items[0]), set(catalog._ITEM_SUMMARY_FIELDS))

    def test_collection_scoped_item_find(self):
        items = catalog.find_items(self.runtime, "Sample", collection_ref="COLLAAAA", limit=5, library_id=None)
        self.assertEqual(items[0]["key"], "REG12345")

    def test_item_find_accepts_quick_search_scope(self):
        items = catalog.find_items(self.runtime, "Sample", limit=5, search_scope="fields", library_id=None)
        self.assertEqual(items[0]["key"], "REG12345")

    def test_item_find_searches_note_content_by_default(self):
        items = catalog.find_items(self.runtime, "Example note", limit=5, library_id=None)
        self.assertEqual(items[0]["key"], "NOTEKEY")
        self.assertEqual(items[0]["notePreview"], "Example note")
        scoped = catalog.find_items(self.runtime, "Example note", collection_ref="COLLAAAA", limit=5, library_id=None)
        self.assertEqual(scoped[0]["key"], "NOTEKEY")

    def test_catalog_requires_running_zotero(self):
        self.runtime.connector_available = False
        with self.assertRaisesRegex(RuntimeError, "Zotero must be running"):
            catalog.find_items(self.runtime, "Sample", limit=5)

    def test_live_catalog_hides_trashed_item(self):
        with closing(sqlite3.connect(self.env["sqlite_path"])) as conn:
            conn.execute("INSERT INTO deletedItems VALUES (4, '2026-09-01 10:00:00')")
            conn.commit()

        def live_read(operation, **params):
            data = [{"libraryID": 1, "type": "user"}] if operation == "libraries" else []
            return {"ok": True, "data": data}

        with mock.patch.object(jsbridge.JSBridgeClient, "catalog_read", side_effect=live_read):
            self.assertEqual(catalog.find_items(self.runtime, "Second Item", limit=5), [])

    def test_group_library_local_api_scope_and_search_routes(self):
        self.assertEqual(catalog.local_api_scope(self.runtime, 1), "/api/users/0")
        self.assertEqual(catalog.local_api_scope(self.runtime, 2), "/api/groups/42")

        items = catalog.find_items(
            self.runtime,
            "Group",
            collection_ref="GCOLLAAA",
            limit=5,
            library_id=2,
        )
        self.assertEqual(items[0]["libraryID"], 2)

        payload = catalog.search_items(self.runtime, "GSEARCHKEY", library_id=2)
        self.assertIn("GROUPKEY", [item["key"] for item in payload])

    def test_item_notes_and_note_get(self):
        item_notes = catalog.item_notes(self.runtime, "REG12345")
        self.assertEqual(len(item_notes), 1)
        self.assertEqual(item_notes[0]["notePreview"], "Example note")
        self.assertNotIn("noteText", item_notes[0])

        note = notes_mod.get_note(self.runtime, "NOTEKEY")
        self.assertEqual(note["noteText"], "Example note")
        self.assertEqual(notes_mod.get_item_notes(self.runtime, "REG12345")[0]["noteText"], "Example note")

    def test_note_add_builds_child_note_payload(self):
        js_response = {"ok": True, "data": {"key": "NEWNOTE1", "itemID": 9999, "title": "Sample Title"}}
        parent = {"itemID": 1, "key": "REG12345", "libraryID": 1, "typeName": "journalArticle"}
        with mock.patch.object(notes_mod, "get_item", return_value=parent), mock.patch.object(
            jsbridge.JSBridgeClient, "execute_js", return_value=js_response
        ) as exec_js:
            payload = notes_mod.add_note(
                self.runtime,
                "REG12345",
                text="# Heading\n\nA **bold** note",
                fmt="markdown",
            )
        exec_js.assert_called_once()
        js_code = exec_js.call_args.args[0]
        self.assertIn("setNote(", js_code)
        self.assertIn("<h1>", js_code)
        self.assertEqual(payload["parentItemKey"], "REG12345")
        self.assertEqual(payload["key"], "NEWNOTE1")
        self.assertEqual(payload["action"], "note_add")

    def test_bridge_item_lists_apply_trash_visibility(self):
        client = jsbridge.JSBridgeClient(port=23119)
        response = {"ok": True, "data": []}
        with mock.patch.object(client, "execute_js", return_value=response) as execute:
            client.search_annotations("", trash="only")
        code = execute.call_args.args[0]
        self.assertIn("function deletionState", code)
        self.assertIn("deletionState(a).effectiveDeleted", code)
        with self.assertRaises(ValueError):
            client.search_fulltext("query", trash="invalid")

    def test_catalog_js_does_not_create_duplicate_fields_or_aliases(self):
        client = jsbridge.JSBridgeClient(port=23119)
        with mock.patch.object(client, "execute_js", return_value={"ok": True, "data": []}) as execute:
            client.catalog_read("items", libraryID=1)
        code = execute.call_args.args[0]
        self.assertNotIn("fields:data", code)
        self.assertIn("delete data.itemType", code)
        self.assertIn("delete data.parentItem", code)
        self.assertIn("delete data.note", code)
        self.assertNotIn("collectionName:c.name, name:c.name", code)
        self.assertNotIn("savedSearchName:s.name, name:s.name", code)
        self.assertIn("new Zotero.Search()", code)
        self.assertIn("'quicksearch-' + input.searchScope", code)
        self.assertIn("descendants.push", code)
        self.assertIn("rows.filter(r => !r.deleted)", code)
        self.assertIn("searches.filter(s => !s.deleted)", code)

    def test_bridge_serializes_write_payloads_and_trash_lifecycle(self):
        client = jsbridge.JSBridgeClient(port=23119)
        response = {"ok": True, "data": {"ok": True}}
        value = "quote ' slash \\ newline\n\u2028"
        with mock.patch.object(client, "execute_js", return_value=response) as execute:
            client.update_item_fields("REG12345", {"title": value}, item_type="book")
            update_code = execute.call_args.args[0]
            self.assertIn(r"\u2028", update_code)
            self.assertNotIn("\u2028", update_code)
            self.assertIn(json.dumps("quote ' slash \\ newline\n", ensure_ascii=False)[:-1], update_code)
            self.assertIn('"itemType": "book"', update_code)
            self.assertLess(update_code.index("item.setType(typeID)"), update_code.index("item.setField(field, value)"))
            self.assertIn("Item types can only be changed between regular item types", update_code)
            client.trash_item("REG12345")
            self.assertIn("Zotero.Items.trashTx", execute.call_args.args[0])
            client.restore_item("REG12345")
            self.assertIn("deleted = false", execute.call_args.args[0])
            self.assertIn("ANCESTOR_TRASHED", execute.call_args.args[0])
            self.assertIn("getNotes(true).concat(obj.getAttachments(true))", execute.call_args.args[0])
            client.erase_item("REG12345")
            self.assertIn("eraseTx", execute.call_args.args[0])
            client.list_trash()
            self.assertIn("Zotero.Items.getDeleted", execute.call_args.args[0])
            self.assertIn("Zotero.Collections.getDeleted", execute.call_args.args[0])
            self.assertIn("Zotero.Searches.getDeleted", execute.call_args.args[0])
            client.list_trash(object_type="collection")
            self.assertIn("objectType === 'collection'", execute.call_args.args[0])
            with self.assertRaisesRegex(ValueError, "Unsupported trash object type"):
                client.list_trash(object_type="note")
            client.empty_trash()
            self.assertIn("Zotero.Searches.erase", execute.call_args.args[0])
            self.assertIn("Zotero.Collections.erase", execute.call_args.args[0])
            self.assertIn("Zotero.Items.emptyTrash", execute.call_args.args[0])
            client.delete_collection("COLLAAAA", delete_items=True)
            self.assertIn("col.deleted = true", execute.call_args.args[0])
            self.assertIn("if (col.deleted)", execute.call_args.args[0])
            self.assertIn("saveTx({deleteItems:true})", execute.call_args.args[0])
            self.assertNotIn("eraseTx", execute.call_args.args[0])

    def test_harden_std_streams_handles_non_utf8_and_utf8(self):
        from cli_anything.zotero import zotero_cli

        class FakeStream:
            def __init__(self, encoding, tty):
                self.encoding = encoding
                self._tty = tty
                self.calls = []

            def isatty(self):
                return self._tty

            def reconfigure(self, **kwargs):
                self.calls.append(kwargs)

        piped = FakeStream("cp1252", False)
        tty = FakeStream("cp1252", True)
        with (
            mock.patch.object(zotero_cli.sys, "stdout", piped),
            mock.patch.object(zotero_cli.sys, "stderr", tty),
            mock.patch.dict("os.environ", {}, clear=False),
        ):
            import os

            os.environ.pop("PYTHONIOENCODING", None)
            zotero_cli._harden_std_streams()
        self.assertEqual(piped.calls, [{"encoding": "utf-8", "errors": "backslashreplace"}])
        self.assertEqual(tty.calls, [{"errors": "backslashreplace"}])

        piped_chosen = FakeStream("cp1252", False)
        utf8_stream = FakeStream("utf-8", False)
        with (
            mock.patch.object(zotero_cli.sys, "stdout", piped_chosen),
            mock.patch.object(zotero_cli.sys, "stderr", utf8_stream),
            mock.patch.dict("os.environ", {"PYTHONIOENCODING": "cp1252"}, clear=False),
        ):
            zotero_cli._harden_std_streams()
        self.assertEqual(piped_chosen.calls, [{"errors": "backslashreplace"}])
        self.assertEqual(utf8_stream.calls, [])

    def test_fetch_pdf_does_not_pass_item_key_as_doi(self):
        from cli_anything.zotero.core import pdf_fetch

        class FakeBridge:
            def find_pdf(self, *args, **kwargs):
                return {"ok": True, "data": "NOT_FOUND: none"}

        with (
            mock.patch(
                "cli_anything.zotero.core.catalog.get_item",
                return_value={"key": "NOKEYDOI", "title": "No DOI", "DOI": "", "hasPdf": False},
            ),
            mock.patch.object(pdf_fetch, "cascade_download_pdf", return_value=(None, [])) as cascade,
        ):
            payload = pdf_fetch.fetch_pdf_for_item(self.runtime, FakeBridge(), "NOKEYDOI")
        self.assertFalse(payload["ok"])
        self.assertIsNone(cascade.call_args.kwargs["doi"])

    def test_semantic_load_vectors_uses_bound_parameters(self):
        from cli_anything.zotero.core import semantic

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE embeddings (item_key TEXT, chunk_id INTEGER, chunk_text TEXT, language TEXT)")
            conn.execute("CREATE TABLE vectors_f32 (item_key TEXT, chunk_id INTEGER, vector BLOB)")
            vec = semantic._encode_f32_vector([1.0, 0.0])
            conn.execute("INSERT INTO embeddings VALUES (?, 0, 'hello', ?)", ("KEY1", "en"))
            conn.execute("INSERT INTO vectors_f32 VALUES (?, 0, ?)", ("KEY1", vec))
            conn.execute("INSERT INTO embeddings VALUES (?, 0, 'other', ?)", ("KEY2", "en' OR '1'='1"))
            conn.execute("INSERT INTO vectors_f32 VALUES (?, 0, ?)", ("KEY2", vec))
            rows = semantic._load_f32_vectors(conn, language="en' OR '1'='1", exclude_key="NO'MATCH")
            self.assertEqual([row[0] for row in rows], ["KEY2"])
        finally:
            conn.close()

    def test_batch_parse_validate_and_run_ops(self):
        from cli_anything.zotero.core import batch

        note_path = Path(self.tmpdir.name) / "summary.md"
        note_path.write_text("# Title\n\nBody", encoding="utf-8")

        lines = [
            "",
            "# comment",
            json.dumps({"op": "tag", "key": "AAAA1111", "add": "reviewed"}),
            json.dumps({"op": "tag", "keys": ["BBBB2222", "CCCC3333"], "remove": ["unread"]}),
            json.dumps({"op": "update", "key": "AAAA1111", "fields": {"year": 2025}, "type": "book"}),
            json.dumps({"op": "note", "key": "AAAA1111", "file": "summary.md"}),
            json.dumps({"op": "add-doi", "doi": "10.1000/test", "tags": ["t1"], "fetch_pdf": False}),
            json.dumps({"op": "add-pmid", "pmid": 123456, "fetch_pdf": False}),
        ]
        ops, errors = batch.parse_lines(lines, base_dir=Path(self.tmpdir.name))
        self.assertEqual(errors, [])
        self.assertEqual(len(ops), 6)
        self.assertEqual(ops[2]["fields"], {"year": "2025"})
        self.assertEqual(ops[2]["type"], "book")
        self.assertEqual(ops[3]["format"], "markdown")

        bad_ops, bad_errors = batch.parse_lines([
            "not-json",
            "[]",
            json.dumps({"op": "update", "key": "AAAA1111"}),
            json.dumps({"op": "update", "key": "AAAA1111", "fields": {"ok": True}}),
            json.dumps({"op": "note", "key": "AAAA1111", "text": "a", "file": "summary.md"}),
            json.dumps({"op": "add-pmid", "pmid": True}),
            json.dumps({"op": "tag", "key": "bad", "add": ["x"]}),
        ], base_dir=Path(self.tmpdir.name))
        self.assertEqual(bad_ops, [])
        self.assertEqual(len(bad_errors), 7)

        self.assertEqual(batch.parse_keys(["AAAA1111 # note", "", "BBBB2222", "AAAA1111"]), ["AAAA1111", "BBBB2222"])
        with self.assertRaises(batch.BatchLineError):
            batch.parse_keys(["INVALID"])

        class FakeBridge:
            def __init__(self):
                self.tag_calls = []

            def manage_tags_many(self, chunk, *, library_id=1):
                self.tag_calls.append((chunk, library_id))
                return {
                    "ok": True,
                    "data": [
                        {"key": e["key"], "ok": e["key"] != "CCCC3333", "changed": True, "title": "T", "error": "missing"}
                        for e in chunk
                    ],
                }

            def update_item_fields(self, key, fields, *, item_type=None, library_id=1):
                return {"ok": True, "data": f"OK: {key} {item_type}"}

            def add_child_note(self, key, note_html, *, library_id=1):
                return {"ok": True, "data": {"key": "NOTE0001", "itemID": 9, "title": "T"}}

            def import_from_pmid(self, pmid, *, collection_key=None, tags=None, library_id=1):
                return {"ok": True, "data": {"ok": True, "key": "PMID0001", "title": "PubMed"}}

        bridge = FakeBridge()
        progress_rows = []
        with mock.patch(
            "cli_anything.zotero.core.add.add_doi",
            return_value={"ok": True, "status": "success", "code": "IMPORTED", "key": "DOI00001", "title": "D"},
        ):
            rows = batch.run_batch(ops, runtime=self.runtime, bridge=bridge, library_id=2, progress=progress_rows.append)
        self.assertEqual(len(bridge.tag_calls), 1)
        self.assertEqual(len(bridge.tag_calls[0][0]), 3)
        self.assertEqual(bridge.tag_calls[0][1], 2)
        self.assertEqual(len(progress_rows), 7)
        summary = batch.summarize(rows)
        self.assertEqual(summary["status"], "partial_success")
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["succeeded"], 6)

        stopped = batch.run_batch(ops, runtime=self.runtime, bridge=bridge, stop_on_error=True)
        self.assertEqual(stopped[-1]["status"], "skipped")
        self.assertEqual(batch.summarize(stopped)["skipped"], 4)

        chunk_bridge = FakeBridge()
        many_keys = [f"K{i:07d}" for i in range(batch.TAG_CHUNK + 5)]
        tag_payload = batch.tag_items(chunk_bridge, many_keys, ["a"], [], library_id=1)
        self.assertEqual(len(chunk_bridge.tag_calls), 2)
        self.assertTrue(tag_payload["ok"])
        self.assertEqual(tag_payload["total"], batch.TAG_CHUNK + 5)

        isolated_bridge = FakeBridge()
        with mock.patch.object(isolated_bridge, "update_item_fields", side_effect=RuntimeError("boom")):
            iso_rows = batch.run_batch([ops[2], ops[3]], runtime=self.runtime, bridge=isolated_bridge)
        self.assertFalse(iso_rows[0]["ok"])
        self.assertIn("RuntimeError: boom", iso_rows[0]["error"])
        self.assertTrue(iso_rows[1]["ok"])

    def test_item_context_aggregates_exports_and_links(self):
        with mock.patch.object(self.runtime, "local_api_available", True):
            with mock.patch("cli_anything.zotero.core.rendering.export_item", side_effect=[{"content": "@article{sample}"}, {"content": '{"id":"sample"}'}]):
                payload = analysis.build_item_context(
                    self.runtime,
                    "REG12345",
                    include_notes=True,
                    include_bibtex=True,
                    include_csljson=True,
                    include_links=True,
                )
        self.assertEqual(payload["links"]["doi_url"], "https://doi.org/10.1000/sample")
        self.assertIn("bibtex", payload["exports"])
        self.assertIn("Notes:", payload["prompt_context"])

    def test_item_analyze_requires_api_key_and_uses_openai(self):
        with mock.patch.dict("os.environ", {"OPENAI_API_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                analysis.analyze_item(self.runtime, "REG12345", question="Summarize", model="gpt-test")

        with mock.patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}, clear=False):
            with mock.patch("cli_anything.zotero.core.analysis.build_item_context", return_value={"item": {"key": "REG12345"}, "prompt_context": "Title: Sample"}):
                with mock.patch("cli_anything.zotero.utils.openai_api.create_text_response", return_value={"response_id": "resp_123", "answer": "Analysis", "raw": {}}) as create_response:
                    payload = analysis.analyze_item(self.runtime, "REG12345", question="Summarize", model="gpt-test")
        create_response.assert_called_once()
        self.assertEqual(payload["answer"], "Analysis")

    def test_rendering_uses_group_library_local_api_scope(self):
        with mock.patch.object(self.runtime, "local_api_available", True):
            with mock.patch("cli_anything.zotero.utils.zotero_http.local_api_get_text", return_value="TY  - JOUR\nER  - \n") as get_text:
                export_payload = rendering.export_item(self.runtime, "GROUPKEY", "ris", library_id=2)
        self.assertEqual(export_payload["libraryID"], 2)
        self.assertIn("/api/groups/42/items/GROUPKEY", get_text.call_args.args[1])


class OpenAIUtilityTests(unittest.TestCase):
    def test_extract_text_from_response_payload(self):
        payload = {
            "id": "resp_1",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "Hello world"},
                    ],
                }
            ],
        }
        result = openai_api._extract_text(payload)
        self.assertEqual(result, "Hello world")
