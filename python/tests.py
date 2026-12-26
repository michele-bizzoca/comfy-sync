#!/usr/bin/env python3
"""Regression tests for the model and extension catalog synchronizers.

Use isolated temporary workspaces, synthetic XLSX catalogs and mocked network,
Git and installation operations to exercise CLI behavior and safety guarantees.
"""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook

import extensions
import models


class WorkspaceTestCase(unittest.TestCase):
    """Reusable isolated workspace and XLSX/CLI helpers."""

    def setUp(self):
        super().setUp()
        # Register cleanup immediately so failed assertions cannot leave fixtures behind.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    @staticmethod
    def write_workbook(path, headers, rows):
        """Create a real XLSX fixture and close the workbook after saving."""
        workbook = Workbook()
        try:
            sheet = workbook.active
            sheet.append(headers)
            for row in rows:
                sheet.append(row)
            workbook.save(path)
        finally:
            workbook.close()

    @staticmethod
    def invoke(module, argv):
        """Capture both CLI output streams and return the exit status and combined text."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = module.main(argv)
        return status, output.getvalue()


class ModelTests(WorkspaceTestCase):
    """Test model manifests, sync modes, transfers and credential handling."""

    def setUp(self):
        super().setUp()
        # Use synthetic credentials and restore the caller's environment after each test.
        credentials = patch.dict(os.environ, {"TOKEN_CA": "test-token", "TOKEN_HF": "test-token"})
        credentials.start()
        self.addCleanup(credentials.stop)
        self.root = self.base / "comfy-models"
        self.root.mkdir()
        self.manifest = self.base / "models.xlsx"
        self.data = b"good"
        self.row = [
            "Model", "1", "model.bin", len(self.data),
            hashlib.sha256(self.data).hexdigest(),
            "checkpoints", "https://huggingface.co/test/resolve/main/model.bin", "X",
        ]
        self.write(self.row)
        self.target = self.root / "checkpoints/model.bin"
        self.target.parent.mkdir()
        self.extra = self.root / "extra.bin"
        self.extra.write_bytes(b"extra")

    def write(self, *rows, headers=models.FIELDS):
        # The row fixture retains its historical order, not the XLSX header order.
        order = (0, 1, 5, 2, 3, 4, 6, 7)
        values = (
            [row[index] if index < len(row) else None for index in order] if row else []
            for row in rows
        )
        self.write_workbook(self.manifest, headers, values)

    def call(self, *args):
        return self.invoke(
            models, [*args, "--database", str(self.manifest), "--directory", str(self.root)]
        )

    def fake_download(self, model, root, connections=4, progress=None):
        """Simulate successful publication without network access."""
        target = root.joinpath(*model.path.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.data)

    @staticmethod
    def mock_http(handler):
        """Route synchronous HTTP traffic to an in-process fake server."""
        import httpx

        # Capture the real constructor before patching it to avoid recursive calls.
        original_client = httpx.Client
        transport = httpx.MockTransport(handler)

        def client_factory(*args, **kwargs):
            return original_client(*args, transport=transport, **kwargs)

        return patch.object(httpx, "Client", side_effect=client_factory)

    def test_http_range_download_and_no_range_fallback(self):
        """Exercise both HTTP transfer strategies with a synthetic server."""
        import httpx

        model = next(iter(models.load_manifest(self.manifest).values()))
        for supports_ranges in (True, False):
            with self.subTest(supports_ranges=supports_ranges):
                requests = []

                def serve(request):
                    byte_range = request.headers.get("range")
                    requests.append(byte_range)
                    if byte_range == "bytes=0-0":
                        if supports_ranges:
                            return httpx.Response(
                                206,
                                headers={
                                    "content-range": "bytes 0-0/4",
                                    "etag": '"stable"',
                                },
                                stream=httpx.ByteStream(b"g"),
                            )
                        return httpx.Response(200, stream=httpx.ByteStream(self.data))
                    if byte_range == "bytes=0-3":
                        self.assertEqual(request.headers.get("if-range"), '"stable"')
                        return httpx.Response(
                            206,
                            headers={
                                "content-range": "bytes 0-3/4",
                                "etag": '"stable"',
                            },
                            stream=httpx.ByteStream(self.data),
                        )
                    self.assertIsNone(byte_range)
                    return httpx.Response(200, stream=httpx.ByteStream(self.data))

                with self.mock_http(serve):
                    models.download(model, self.root, connections=2)
                self.assertEqual(self.target.read_bytes(), self.data)
                self.assertEqual(
                    requests,
                    ["bytes=0-0", "bytes=0-3"]
                    if supports_ranges else ["bytes=0-0", None],
                )
                self.target.unlink()

    def test_http_resume_with_strong_etag(self):
        """Reuse a completed range when the remote entity still matches."""
        import httpx

        model = next(iter(models.load_manifest(self.manifest).values()))
        temporary, metadata, _ = (
            self.root.joinpath(*relative.parts)
            for relative in models.partial_paths(model.path)
        )
        # Seed the payload and metadata as if a previous run completed the only range.
        temporary.write_bytes(self.data)
        metadata.write_text(json.dumps({
            "identity": {
                "hash": model.sha256,
                "size": model.size,
                "url_hash": hashlib.sha256(model.url.encode()).hexdigest(),
            },
            "etag": '"stable"',
            "total": len(self.data),
            "completed": [0],
        }))
        requests = []

        def serve(request):
            requests.append(request.headers.get("range"))
            return httpx.Response(
                206,
                headers={"content-range": "bytes 0-0/4", "etag": '"stable"'},
                stream=httpx.ByteStream(b"g"),
            )

        with self.mock_http(serve):
            models.download(model, self.root, connections=1)
        self.assertEqual(requests, ["bytes=0-0"])
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse(temporary.exists())
        self.assertFalse(metadata.exists())

    def test_http_segment_retries_invalid_range_response(self):
        """Retry a failed segment without waiting for real backoff delays."""
        import httpx

        model = next(iter(models.load_manifest(self.manifest).values()))
        ranges = []

        def serve(request):
            byte_range = request.headers.get("range")
            ranges.append(byte_range)
            if byte_range == "bytes=0-0":
                return httpx.Response(
                    206,
                    headers={"content-range": "bytes 0-0/4", "etag": '"stable"'},
                    stream=httpx.ByteStream(b"g"),
                )
            if ranges.count("bytes=0-3") == 1:
                return httpx.Response(503)
            return httpx.Response(
                206,
                headers={"content-range": "bytes 0-3/4", "etag": '"stable"'},
                stream=httpx.ByteStream(self.data),
            )

        # Assert retry timing without actually sleeping.
        with self.mock_http(serve), patch.object(models.time, "sleep") as sleep:
            models.download(model, self.root, connections=1)
        sleep.assert_called_once_with(1)
        self.assertEqual(ranges, ["bytes=0-0", "bytes=0-3", "bytes=0-3"])
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_initial_and_final_summaries_include_matches(self):
        self.target.write_bytes(self.data)
        code, output = self.call("update")
        self.assertEqual(code, 0, output)
        self.assertIn("1 matches, 0 downloads, 1 deletions", output)
        self.assertIn("1 matches, 0 downloads completed", output)

    def test_smallest_models_download_first(self):
        larger = self.row.copy()
        larger[0], larger[2] = "Larger", "larger.bin"
        payload = b"more bytes"
        larger[3], larger[4] = len(payload), hashlib.sha256(payload).hexdigest()
        self.write(larger, self.row)
        order = []

        def download(model, root, connections, progress):
            order.append(model.path.name)
            target = root.joinpath(*model.path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.data if model.path.name == "model.bin" else payload)

        with patch.object(models, "download", side_effect=download):
            code, output = self.call("update", "--parallel-downloads", "1")
        self.assertEqual(code, 0, output)
        self.assertEqual(order, ["model.bin", "larger.bin"])
        self.assertFalse(self.extra.exists())

    def test_failed_transfer_preserves_partial(self):
        model = next(iter(models.load_manifest(self.manifest).values()))

        def transfer(_model, temp, _state, _scratch, _connections, _progress):
            temp.write_bytes(b"partial")
            raise models.DownloadError("connection interrupted")

        with patch.object(models, "transfer", side_effect=transfer):
            with self.assertRaisesRegex(models.DownloadError, "connection interrupted"):
                models.download(model, self.root)
        self.assertTrue(self.target.with_name("model.bin.part").is_file())
        self.assertFalse(self.target.exists())

    def test_case_insensitive_headers_preserve_values(self):
        row = self.row.copy()
        row[0] = 'MyModel'
        row[1] = 'V1-Beta'
        row[2] = 'Model.BIN'
        row[4] = row[4].upper()
        row[5] = 'CheckPoints'
        row[6] = 'https://huggingface.co/Test/resolve/Main/Model.BIN'
        row[7] = 'x'
        self.write(row, headers=[field.upper() for field in models.FIELDS])
        model = next(iter(models.load_manifest(self.manifest).values()))
        self.assertEqual((model.name, model.version), ('MyModel', 'V1-Beta'))
        self.assertEqual(str(model.path), 'CheckPoints/Model.BIN')
        self.assertEqual(model.url, row[6])
        self.assertEqual(model.sha256, row[4].lower())
        self.assertTrue(model.enabled)
        self.assertEqual(self.call('check')[0], 0)

    def test_blank_rows_and_numeric_cells(self):
        row = self.row.copy()
        row[1] = 2.5
        row[3] = 4
        row[7] = None
        self.write([], row, [' '])
        model = next(iter(models.load_manifest(self.manifest).values()))
        self.assertEqual(model.version, '2.5')
        self.assertEqual(model.size, 4)
        self.assertFalse(model.enabled)

    def test_case_insensitive_descriptive_duplicate_allowed(self):
        first = self.row.copy()
        first[1] = 'V1-Beta'
        second = first.copy()
        second[0] = 'mODEL'
        second[1] = 'v1-beta'
        second[2] = 'MODEL.BIN'
        second[7] = ''
        self.write(first, second)
        code, out = self.call('check')
        self.assertEqual(code, 0)
        self.assertEqual(len(models.load_manifest(self.manifest)), 2)

    def test_placeholder_identity_in_distinct_folders(self):
        first = self.row.copy()
        first[0] = first[1] = first[6] = '?'
        second = first.copy()
        second[5] = 'other'
        self.write(first, second)
        self.assertEqual(self.call('check')[0], 0)
        self.assertEqual(len(models.load_manifest(self.manifest)), 2)

    def test_unknown_link_sync(self):
        row = self.row.copy()
        row[6] = '?'
        self.write(row)
        with patch.object(models, 'download') as download:
            code, out = self.call('update')
            self.assertEqual(code, 1)
            self.assertIn('checkpoints/model.bin', out)
            self.assertIn('missing download link', out)
            self.assertTrue(self.extra.exists())
            self.target.write_bytes(self.data)
            self.assertEqual(self.call('update')[0], 0)
            download.assert_not_called()

    def test_update_continues_after_missing_link(self):
        missing = self.row.copy()
        missing[6] = '?'
        other = self.row.copy()
        other[0], other[2] = 'Other', 'other.bin'
        self.write(missing, other)
        with patch.object(models, 'download', side_effect=self.fake_download):
            code, output = self.call('update')
        self.assertEqual(code, 1, output)
        self.assertTrue((self.target.parent / 'other.bin').is_file())
        self.assertFalse(self.target.exists())
        self.assertTrue(self.extra.exists())
        self.assertIn('missing download link', output)

    def test_update_continues_after_failed_deletion(self):
        second = self.root / 'second.bin'
        second.touch()
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == self.extra:
                raise PermissionError('refused')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'unlink', unlink), patch.object(
            models, 'download', side_effect=self.fake_download
        ):
            code, output = self.call('update')
        self.assertEqual(code, 1, output)
        self.assertTrue(self.extra.exists())
        self.assertFalse(second.exists())
        self.assertTrue(self.target.exists())
        self.assertIn('delete extra.bin', output)

    def test_unknown_link_disabled(self):
        row = self.row.copy()
        row[6] = '?'
        row[7] = ''
        self.write(row)
        with patch.object(models, 'download') as download:
            self.assertEqual(self.call('update')[0], 0)
            download.assert_not_called()

    def test_case_sensitive_physical_paths(self):
        second = self.row.copy()
        second[0] = 'Other'
        second[2] = 'Model.bin'
        self.write(self.row, second)
        self.assertEqual(len(models.load_manifest(self.manifest)), 2)
        self.assertEqual(self.call('check')[0], 0)

    def test_duplicate_header_ignoring_case(self):
        headers = list(models.FIELDS)
        headers[-1] = 'NAME'
        self.write(self.row, headers=headers)
        self.assertEqual(self.call('check')[0], 1)

    def test_default_and_dry_run(self):
        code, out = self.call('--dry-run')
        self.assertEqual(code, 0)
        self.assertIn('UPDATE', out)
        self.assertIn('DOWNLOAD', out)
        self.assertIn('DELETE', out)
        self.assertTrue(self.extra.exists())
        self.assertFalse(self.target.exists())

    def test_add(self):
        with patch.object(models, 'download', self.fake_download):
            self.assertEqual(self.call('add')[0], 0)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertTrue(self.extra.exists())

    def test_remove(self):
        self.assertEqual(self.call('remove')[0], 0)
        self.assertFalse(self.extra.exists())
        self.assertFalse(self.target.exists())

    def test_sync(self):
        with patch.object(models, 'download', self.fake_download):
            self.assertEqual(self.call()[0], 0)
        self.assertFalse(self.extra.exists())
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_verify(self):
        # Equal-size corruption is detected by verify, not by normal add planning.
        self.target.write_bytes(b'evil')
        self.assertNotIn('DOWNLOAD', self.call('add', '--dry-run')[1])
        with patch.object(models, 'download') as download:
            code, out = self.call('verify')
            download.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn('SHA-256 mismatch', out)
        self.assertIn('EXTRA', out)
        self.assertEqual(self.target.read_bytes(), b'evil')
        self.assertTrue(self.extra.exists())

    def test_verify_clean(self):
        self.target.write_bytes(self.data)
        self.extra.unlink()
        code, out = self.call('verify')
        self.assertEqual(code, 0)
        self.assertIn('1 valid', out)

    def test_verify_missing(self):
        code, out = self.call('verify')
        self.assertEqual(code, 1)
        self.assertIn('(missing)', out)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.extra.exists())

    def test_verify_skip_sha(self):
        self.target.write_bytes(b'evil')
        self.extra.unlink()
        with patch.object(models, 'sha256') as sha:
            code, out = self.call('verify', '--skip-sha')
            self.assertEqual(code, 0, out)
            self.assertIn('1 valid', out)
            self.target.write_bytes(b'shorter')
            code, out = self.call('verify', '--skip-sha')
            self.assertEqual(code, 1, out)
            self.assertIn('size mismatch', out)
            self.target.unlink()
            self.extra.write_bytes(b'extra')
            code, out = self.call('verify', '--skip-sha')
            self.assertEqual(code, 1, out)
            self.assertIn('(missing)', out)
            self.assertIn('EXTRA    extra.bin', out)
            sha.assert_not_called()

    def test_verify_only_models(self):
        self.target.write_bytes(self.data)
        self.extra.unlink()
        sidecar = self.row.copy()
        sidecar[2] = 'metadata.json'
        self.write(self.row, sidecar)
        (self.root / 'notes.txt').write_text('notes')
        (self.root / 'preview.png').write_bytes(b'preview')
        code, out = self.call('verify', '--only-models')
        self.assertEqual(code, 0, out)
        self.assertIn('1 valid', out)
        for name in ('metadata.json', 'notes.txt', 'preview.png'):
            self.assertNotIn(name, out)
        self.assertEqual(self.call('verify')[0], 1)
        extra = self.root / 'extra.SAFETENSORS'
        extra.write_bytes(b'extra')
        code, out = self.call('verify', '--only-models')
        self.assertEqual(code, 1, out)
        self.assertIn('EXTRA    extra.SAFETENSORS', out)
        self.target.write_bytes(b'evil')
        code, out = self.call('verify', '--only-models')
        self.assertEqual(code, 1, out)
        self.assertIn('SHA-256 mismatch', out)

    def test_verify_only_models_skip_sha_and_dry_run(self):
        self.target.write_bytes(b'evil')
        self.extra.unlink()
        sidecar = self.row.copy()
        sidecar[2] = 'metadata.json'
        self.write(self.row, sidecar)
        (self.root / 'notes.txt').write_text('notes')
        with patch.object(models, 'sha256') as sha:
            code, out = self.call('verify', '--only-models', '--skip-sha')
            self.assertEqual(code, 0, out)
            self.assertIn('1 valid', out)
            code, out = self.call('verify', '--only-models', '--skip-sha', '--dry-run')
            self.assertEqual(code, 0, out)
            self.assertIn('1 files to verify', out)
            self.assertNotIn('notes.txt', out)
            self.assertNotIn('metadata.json', out)
            sha.assert_not_called()

    def test_verify_options_rejected_in_other_modes(self):
        for option in ('--skip-sha', '--only-models'):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.call('add', option)
                self.assertEqual(error.exception.code, 2)

    def test_verify_dry_run_missing(self):
        with patch.object(models, 'problem') as problem, patch.object(models, 'sha256') as sha:
            code, out = self.call('verify', '--dry-run')
            problem.assert_not_called()
            sha.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn('MISSING  checkpoints/model.bin', out)
        self.assertIn('EXTRA    extra.bin', out)
        self.assertIn('0 files to verify', out)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.extra.exists())

    def test_verify_dry_run_present(self):
        self.target.write_bytes(b'evil')
        with patch.object(models, 'problem') as problem, patch.object(models, 'sha256') as sha, patch.object(models, 'download') as download:
            code, out = self.call('verify', '--dry-run')
            problem.assert_not_called()
            sha.assert_not_called()
            download.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn('VERIFY (DRY RUN)', out)
        self.assertIn('VERIFY   checkpoints/model.bin', out)
        self.assertIn('1 files to verify', out)
        self.assertNotIn('SHA-256 mismatch', out)
        self.assertEqual(self.target.read_bytes(), b'evil')
        self.assertTrue(self.extra.exists())

    def test_failed_download_deletes_extras_first(self):
        with patch.object(models, "download", side_effect=ValueError("failure")):
            code, output = self.call("update")
        self.assertEqual(code, 1, output)
        self.assertFalse(self.extra.exists())
        self.assertFalse(self.target.exists())

    def test_bad_manifest(self):
        for rows in ([], [self.row, self.row], [self.row[:5]+['../escape', *self.row[6:]]]):
            self.write(*rows)
            self.assertEqual(self.call('remove')[0], 1)
            self.assertTrue(self.extra.exists())

    def test_download_atomic(self):
        """Preserve an existing target until replacement bytes pass validation."""
        model = next(iter(models.load_manifest(self.manifest).values()))
        self.target.write_bytes(b"old")

        def transfer(payload):
            def write_partial(_model, temp, _state, _scratch, _connections, _progress):
                temp.write_bytes(payload)
            return write_partial

        with patch.object(models, "transfer", side_effect=transfer(b"bad!")):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                models.download(model, self.root)
        self.assertEqual(self.target.read_bytes(), b"old")

        with patch.object(models, "transfer", side_effect=transfer(self.data)):
            models.download(model, self.root)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_direct_download_validates_bytes(self):
        model = next(iter(models.load_manifest(self.manifest).values()))

        def transfer(_model, temp, _state, _scratch, _connections, _progress):
            temp.write_bytes(self.data)

        with patch.object(models, "transfer", side_effect=transfer):
            models.download(model, self.root)
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_zip_downloads_select_by_size_and_hash(self):
        """Select archive members by content rather than their names."""
        model = next(iter(models.load_manifest(self.manifest).values()))
        cases = [
            ([("nested/unrelated-name.bin", self.data)], True),
            ([("wrong.bin", self.data)], True),
            ([("a/evil.bin", b"evil"), ("b/model.bin", self.data)], True),
            ([("model.bin", b"evil")], False),
            ([("model.bin", b"oversize")], False),
        ]
        for entries, valid in cases:
            with self.subTest(entries=entries):
                archive = io.BytesIO()
                with ZipFile(archive, "w") as bundle:
                    for name, payload in entries:
                        bundle.writestr(name, payload)
                self.target.write_bytes(b"old")

                def transfer(_model, temp, _state, _scratch, _connections, _progress):
                    temp.write_bytes(archive.getvalue())

                with patch.object(models, "transfer", side_effect=transfer):
                    if valid:
                        models.download(model, self.root)
                    else:
                        with self.assertRaises(ValueError):
                            models.download(model, self.root)
                self.assertEqual(self.target.read_bytes(), self.data if valid else b"old")
                self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_composite_identity_and_blank_version(self):
        first = self.row.copy()
        first[1] = ''
        second = first.copy()
        second[2] = 'other.bin'
        self.write(first, second)
        self.assertEqual(len(models.load_manifest(self.manifest)), 2)

    def test_symlink(self):
        (self.root / 'link').symlink_to(self.manifest)
        self.assertEqual(self.call('remove')[0], 1)
        self.assertTrue(self.extra.exists())

    def automatic_layout(self):
        """Construct a workspace for testing automatic path discovery."""
        script_dir = self.base / 'model-sync' / 'python'
        script_dir.mkdir(parents=True)
        db = self.base / 'comfy-db-personal'
        db.mkdir()
        xlsx_path = db / 'model-db.xlsx'
        xlsx_path.write_bytes(self.manifest.read_bytes())
        return script_dir / 'model_sync.py', db, xlsx_path

    def auto_call(self, script, *args):
        """Invoke the model CLI using a simulated script location."""
        out = io.StringIO()
        with patch.object(models, '__file__', str(script)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = models.main(list(args))
        return status, out.getvalue()

    def test_automatic_paths(self):
        script, db, _ = self.automatic_layout()
        (db / 'README.md').write_text('ignored')
        (self.base / 'comfy-db-file').write_text('not a directory')
        (db / 'nested.xlsx').mkdir()
        (db / '~$model-db.xlsx').touch()
        code, out = self.auto_call(script, 'update', '--dry-run')
        self.assertEqual(code, 0, out)
        self.assertIn('DOWNLOAD', out)
        self.assertIn('DELETE', out)
        self.assertTrue(self.extra.exists())

    def test_missing_database(self):
        script, db, path = self.automatic_layout()
        path.unlink()
        db.rmdir()
        code, out = self.auto_call(script, 'remove')
        self.assertEqual(code, 1)
        self.assertIn('found 0', out)
        self.assertTrue(self.extra.exists())

    def test_multiple_databases(self):
        script, _, _ = self.automatic_layout()
        (self.base / 'comfy-db-other').mkdir()
        code, out = self.auto_call(script, 'remove')
        self.assertEqual(code, 1)
        self.assertIn('found 2', out)
        self.assertTrue(self.extra.exists())

    def test_missing_xlsx(self):
        script, _, path = self.automatic_layout()
        path.unlink()
        code, out = self.auto_call(script, 'remove')
        self.assertEqual(code, 1)
        self.assertIn('model-db.xlsx', out)
        self.assertTrue(self.extra.exists())

    def test_multiple_xlsxs(self):
        script, db, _ = self.automatic_layout()
        (db / 'other.xlsx').write_bytes(self.manifest.read_bytes())
        code, out = self.auto_call(script, 'remove', '--dry-run')
        self.assertEqual(code, 0, out)
        self.assertTrue(self.extra.exists())

    def test_explicit_xlsx_overrides_discovery(self):
        script, db, _ = self.automatic_layout()
        (db / 'other.xlsx').write_bytes(self.manifest.read_bytes())
        code, out = self.auto_call(script, '--database', str(self.manifest), '--dry-run')
        self.assertEqual(code, 0, out)

    def test_explicit_models_dir_overrides_default(self):
        script, _, _ = self.automatic_layout()
        other = self.base / 'other-models'
        code, out = self.auto_call(script, '--directory', str(other), '--dry-run')
        self.assertEqual(code, 0, out)
        self.assertIn(str(other), out)
        self.assertFalse(other.exists())

    def test_missing_default_models_dir(self):
        script, _, _ = self.automatic_layout()
        self.root.rename(self.base / 'moved-models')
        code, out = self.auto_call(script, 'update')
        self.assertEqual(code, 1)
        self.assertIn('default models directory', out)
        self.assertFalse(self.root.exists())

    def test_token_file_and_environment_precedence(self):
        script, folder, _ = self.automatic_layout()
        (folder / "token-db.env").write_text(
            '# credentials\nTOKEN_CA=ca-file\nTOKEN_HF="hf-file"\n'
        )
        with patch.object(models, "__file__", str(script)), patch.dict(
            os.environ, {"TOKEN_CA": "ca-env"}, clear=True
        ):
            self.assertEqual(models.auth_token("https://civitai.com/api/download/1"), "ca-env")
            self.assertEqual(models.auth_token("https://huggingface.co/test"), "hf-file")
            self.assertIsNone(models.auth_token("https://example.com/test"))
        with patch.object(models, "__file__", str(script)), patch.dict(
            os.environ, {}, clear=True
        ):
            self.assertEqual(models.auth_token("https://civitai.red/api/download/1"), "ca-file")

    def test_token_parser_accepts_duplicates_and_generic_variables(self):
        script, folder, _ = self.automatic_layout()
        (folder / "token-db.env").write_text(
            'OTHER_KEY=any value\nexport TOKEN_CA=first\nTOKEN_CA="second"\n'
        )
        with patch.object(models, "__file__", str(script)), patch.dict(
            os.environ, {}, clear=True
        ):
            tokens = models.load_token_file(script.parent.parent)
            self.assertEqual(tokens["OTHER_KEY"], "any value")
            self.assertEqual(tokens["TOKEN_CA"], "second")
            self.assertEqual(models.auth_token("https://www.civitai.red/api/download/1"), "second")

    def test_redirect_strips_cross_origin_authorization(self):
        """Retain credentials only across redirects within the original origin."""
        class Response:
            def __init__(self, status, headers=None):
                self.status_code = status
                self.headers = headers or {}
                self.closed = False

            def close(self):
                self.closed = True

        class Client:
            def __init__(self, responses):
                self.responses = iter(responses)
                self.requests = []

            def build_request(self, method, url, headers):
                return method, url, dict(headers)

            def send(self, request, stream):
                self.requests.append(request)
                return next(self.responses)

        # A CDN redirect must retain Range but drop the bearer credential.
        redirected = Response(302, {"location": "https://cdn.example.org/file"})
        final = Response(200)
        client = Client([redirected, final])
        headers = {"Authorization": "Bearer secret", "Range": "bytes=0-0"}
        self.assertIs(models.stream(client, "https://civitai.red/file", headers), final)
        self.assertTrue(redirected.closed)
        self.assertEqual(client.requests[0][2]["Authorization"], "Bearer secret")
        self.assertNotIn("Authorization", client.requests[1][2])
        self.assertEqual(client.requests[1][2]["Range"], "bytes=0-0")

        same_origin = Client([Response(302, {"location": "/another"}), Response(200)])
        models.stream(same_origin, "https://civitai.red/file", headers)
        self.assertEqual(same_origin.requests[1][2]["Authorization"], "Bearer secret")

    def test_authentication_restricted_to_known_hosts(self):
        for url, expected in (
            ("https://civitai.com/models/1", "TOKEN_CA"),
            ("https://www.civitai.red/models/1", "TOKEN_CA"),
            ("https://huggingface.co/test", "TOKEN_HF"),
            ("https://example.com/test", None),
            ("https://civitai.com.evil.example/test", None),
        ):
            with self.subTest(url=url):
                self.assertEqual(models.token_key(url), expected)

    def test_missing_token_file_is_optional(self):
        script, _, _ = self.automatic_layout()
        with patch.object(models, '__file__', str(script)), patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(models.auth_token('https://huggingface.co/test'))
            (self.base / 'token-db-local').mkdir()
            self.assertIsNone(models.auth_token('https://huggingface.co/test'))

    def test_ambiguous_token_dirs_refused_before_mutation(self):
        script, _, _ = self.automatic_layout()
        (self.base / 'comfy-db-one').mkdir()
        (self.base / 'comfy-db-two').mkdir()
        with patch.dict(os.environ, {}, clear=True), patch.object(models, 'download') as download:
            code, out = self.auto_call(script, 'update')
            self.assertEqual(code, 1)
            self.assertIn('found 3', out)
            download.assert_not_called()
            self.assertTrue(self.extra.exists())
            self.assertEqual(self.auto_call(script, 'update', '--dry-run')[0], 1)

    def test_malformed_token_file_does_not_leak_secret(self):
        script, folder, _ = self.automatic_layout()
        (folder / "token-db.env").write_text(
            "TOKEN_HF=secret-one\nINVALID-NAME=secret-two\n"
        )
        with patch.dict(os.environ, {}, clear=True):
            code, output = self.auto_call(script, "update")
        self.assertEqual(code, 1)
        self.assertIn("line 2", output)
        self.assertNotIn("secret-", output)
        self.assertTrue(self.extra.exists())

    def test_disabled_model_sync(self):
        self.target.write_bytes(self.data)
        self.write(self.row[:-1] + [''])
        with patch.object(models, 'download') as download:
            code, out = self.call('update', '--dry-run')
            self.assertEqual(code, 0, out)
            self.assertIn('DELETE   checkpoints/model.bin', out)
            self.assertTrue(self.target.exists())
            self.assertEqual(self.call('update')[0], 0)
            download.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.extra.exists())

    def test_disabled_model_add(self):
        self.write(self.row[:-1] + [''])
        with patch.object(models, 'download') as download:
            self.assertEqual(self.call('add')[0], 0)
            self.assertFalse(self.target.exists())
            self.target.write_bytes(self.data)
            self.assertEqual(self.call('add')[0], 0)
            download.assert_not_called()
        self.assertTrue(self.target.exists())
        self.assertTrue(self.extra.exists())

    def test_disabled_model_remove(self):
        self.target.write_bytes(self.data)
        self.write(self.row[:-1] + [''])
        self.assertEqual(self.call('remove')[0], 0)
        self.assertFalse(self.target.exists())

    def test_disabled_model_verify(self):
        self.target.write_bytes(self.data)
        self.extra.unlink()
        self.write(self.row[:-1] + [''])
        with patch.object(models, 'sha256') as sha:
            code, out = self.call('verify')
            self.assertEqual(code, 1)
            self.assertIn('EXTRA    checkpoints/model.bin', out)
            code, out = self.call('verify', '--dry-run')
            self.assertEqual(code, 0)
            self.assertIn('EXTRA    checkpoints/model.bin', out)
            sha.assert_not_called()
        self.target.unlink()
        self.assertEqual(self.call('verify')[0], 0)

    def test_enabled_marker_cases_and_empty(self):
        for value, expected in [('X', True), ('x', True), ('', False)]:
            with self.subTest(value=value):
                self.write(self.row[:-1] + [value])
                model = next(iter(models.load_manifest(self.manifest).values()))
                self.assertEqual(model.enabled, expected)
                self.assertEqual(self.call('check')[0], 0)

    def test_enabled_rejects_other_markers(self):
        for value in ('true', 'false', '1', '0', 'XX', 'yes'):
            with self.subTest(value=value):
                self.write(self.row[:-1] + [value])
                code, out = self.call('update')
                self.assertEqual(code, 1)
                self.assertIn('enabled must be X', out)
                self.assertTrue(self.extra.exists())

    def test_enabled_validation_and_uniqueness(self):
        for rows in ([self.row[:-1] + ['maybe']], [self.row, self.row[:-1] + ['']]):
            self.write(*rows)
            self.assertEqual(self.call('remove')[0], 1)
            self.assertTrue(self.extra.exists())

    def test_mixed_catalog(self):
        disabled = ['Other', '1', 'other.bin', *self.row[3:-1], '']
        self.write(self.row, disabled)
        other = self.target.parent / 'other.bin'
        other.write_bytes(self.data)
        with patch.object(models, 'download', self.fake_download):
            self.assertEqual(self.call('update')[0], 0)
        self.assertTrue(self.target.exists())
        self.assertFalse(other.exists())

    def test_legacy_personal_prompts_compile_and_record(self):
        from openpyxl import load_workbook
        headers = models.FIELDS + ('Prompt 1', 'My Prompt 1', 'My Prompt 12')
        url = self.row[6]
        self.write_workbook(self.manifest, headers,
                            [[None, None, None, None, None, None, url, 'X',
                              None, 'my custom prompt', 'another prompt']])
        metadata = dict(name=self.row[0], version=self.row[1], folder=self.row[5],
                        filename=self.row[2], size=self.row[3], hash=self.row[4],
                        enable='', **{'prompt 1': 'author prompt'})
        with patch.object(models, 'compile_model', return_value=metadata):
            self.assertEqual(self.call('compile')[0], 0)
        self.target.write_bytes(self.data)
        self.assertEqual(self.call('record')[0], 0)
        workbook = load_workbook(self.manifest, read_only=True)
        try:
            rows = iter(workbook.active.values)
            header = next(rows)
            row = next(dict(zip(header, values)) for values in rows
                       if values[header.index('Filename')] == self.row[2])
            self.assertEqual(row['Prompt 1'], 'author prompt')
            self.assertNotIn('My Prompt 1', header)
            self.assertNotIn('My Prompt 12', header)
        finally:
            workbook.close()

    def test_compile_adds_strength_and_numbered_prompt_columns(self):
        from openpyxl import load_workbook
        url = self.row[6]
        headers = models.FIELDS + ('Prompt 1', 'My Prompt')
        self.write_workbook(self.manifest, headers, [
            [None] * 6 + [url, 'X', None, 'first custom prompt'],
            [None] * 6 + [url + '?variant=2', '', None, 'second custom prompt'],
            ['Existing', '1', 'loras', 'existing.safetensors',
             self.row[3], self.row[4], url, '', None, None],
        ])
        metadata = dict(name='Example', version='1', folder='loras',
                        filename='first.safetensors', size=self.row[3], hash=self.row[4],
                        enable='', strength=0.7)
        metadata.update({f'prompt {i}': f'author {i}' for i in range(1, 5)})
        second = dict(metadata, filename='second.safetensors', strength=0)
        with patch.object(models, 'compile_model', side_effect=[metadata, second]):
            self.assertEqual(self.call('compile')[0], 0)
        workbook = load_workbook(self.manifest, read_only=True)
        try:
            rows = iter(workbook.active.values)
            header = next(rows)
            self.assertEqual(header[7:], ('Enable', 'Strength') +
                             tuple(f'Prompt {i}' for i in range(1, 5)) + ('My Prompt',))
            first_row, second_row, existing_row = [dict(zip(header, values)) for values in rows]
            self.assertEqual(first_row['Strength'], 0.7)
            self.assertEqual(second_row['Strength'], 0)
            self.assertEqual(existing_row['Strength'], 1)
            self.assertIsNone(existing_row['Prompt 4'])
            self.assertEqual(second_row['Prompt 4'], 'author 4')
            self.assertEqual(second_row['My Prompt'], 'second custom prompt')
        finally:
            workbook.close()

    def test_model_header_after_blank_rows(self):
        from openpyxl import load_workbook

        workbook = load_workbook(self.manifest)
        workbook.active.insert_rows(1, amount=2)
        workbook.active.insert_cols(1)
        workbook.active['A2'] = '   '
        workbook.save(self.manifest)
        workbook.close()

        self.assertEqual(self.call('check')[0], 0)
        self.assertEqual(self.call('compile')[0], 0)
        workbook = load_workbook(self.manifest)
        try:
            self.assertIsNone(workbook.active['I1'].value)
            self.assertEqual(workbook.active['J3'].value, 'Strength')
        finally:
            workbook.close()
        self.target.write_bytes(self.data)
        self.assertEqual(self.call('record', 'checkpoints')[0], 0)

    def test_scoped_remove_only_deletes_extras_in_the_requested_folder(self):
        self.target.write_bytes(self.data)
        nested_extra = self.target.parent / 'nested/extra.bin'
        nested_extra.parent.mkdir()
        nested_extra.write_bytes(b'extra')
        self.assertEqual(self.call('remove', 'Checkpoints')[0], 0)
        self.assertFalse(nested_extra.exists())
        self.assertTrue(self.target.exists())
        self.assertTrue(self.extra.exists())

    def test_scoped_compile_resolves_rows_with_an_unknown_folder(self):
        from openpyxl import load_workbook

        url = self.row[6]
        headers = models.FIELDS + models.OPTIONAL_FIELDS
        self.write_workbook(self.manifest, headers, [
            ['Model', '1', 'checkpoints', 'model.bin', self.row[3], self.row[4], url, 'X'],
            [None, None, None, None, None, None, url + '?unknown'],
            [None, None, 'loras', None, None, None, url + '?outside'],
        ])
        metadata = dict(name='Resolved', version='1', folder='loras',
                        filename='resolved.bin', size=self.row[3], hash=self.row[4], enable='')
        with patch.object(models, 'compile_model', return_value=metadata) as compile_model:
            self.assertEqual(self.call('compile', 'checkpoints', '--dry-run')[0], 0)
            compile_model.assert_not_called()
            self.assertEqual(self.call('compile', 'checkpoints')[0], 0)
        compile_model.assert_called_once_with(url + '?unknown')
        workbook = load_workbook(self.manifest, read_only=True)
        try:
            _, _, resolved, outside = list(workbook.active.values)
            self.assertEqual(resolved[2:4], ('loras', 'resolved.bin'))
            self.assertEqual(outside[2:4], ('loras', None))
        finally:
            workbook.close()

    def test_scoped_update_compiles_unknown_rows_but_downloads_only_matching_models(self):
        url = self.row[6]
        self.write_workbook(self.manifest, models.FIELDS, [
            [None, None, None, None, None, None, url + '?inside', 'X'],
            [None, None, None, None, None, None, url + '?outside', 'X'],
        ])
        metadata = dict(name='Resolved', version='1', filename='model.bin',
                        size=self.row[3], hash=self.row[4], enable='')
        with (
            patch.object(models, 'compile_model', side_effect=[
                dict(metadata, folder='checkpoints'), dict(metadata, folder='loras'),
            ]),
            patch.object(models, 'download', side_effect=self.fake_download) as download,
        ):
            self.assertEqual(self.call('update', 'checkpoints')[0], 0)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse((self.root / 'loras').exists())
        self.assertTrue(self.extra.exists())
        self.assertEqual(len(models.load_manifest(self.manifest)), 2)

    def test_record_models(self):
        """Preserve known metadata, omit absent files and measure new files."""
        old = self.row.copy()
        old[7] = ''
        missing = self.row.copy()
        missing[2] = 'missing.bin'
        self.write(old, missing)
        # Recording an existing path preserves its catalog hash and size.
        self.target.write_bytes(b'changed')
        self.assertEqual(self.call('record')[0], 0)
        catalog = models.load_manifest(self.manifest)
        self.assertEqual(len(catalog), 2)
        known = catalog[models.PurePosixPath('checkpoints/model.bin')]
        self.assertTrue(known.enabled)
        self.assertEqual((known.name, known.version, known.size, known.sha256, known.url),
                         (old[0], old[1], int(old[3]), old[4], old[6]))
        new = catalog[models.PurePosixPath('extra.bin')]
        self.assertEqual((new.name, new.version, new.url), ('?', '?', '?'))
        self.assertEqual(new.size, len(b'extra'))
        self.assertEqual(new.sha256, hashlib.sha256(b'extra').hexdigest())
        self.assertTrue(new.enabled)
        self.assertEqual(self.target.read_bytes(), b'changed')

    def test_record_new_and_empty_database(self):
        self.manifest.unlink()
        self.assertEqual(self.call('record')[0], 0)
        self.extra.unlink()
        self.assertEqual(self.call('record')[0], 0)
        self.assertEqual(models.load_manifest(self.manifest, allow_empty=True), {})
        self.assertEqual(self.call('record')[0], 0)

    def test_record_dry_run(self):
        original = self.manifest.read_bytes()
        with patch.object(models, 'sha256') as sha:
            self.assertEqual(self.call('record', '--dry-run')[0], 0)
            sha.assert_not_called()
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_check_valid_without_models(self):
        self.write(self.row, ['Other', '1', 'other.bin', *self.row[3:-1], ''])
        with patch.object(models, 'scan') as scan, patch.object(models, 'download') as download, patch.object(models, 'auth_token') as token:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = models.main(['check', '--database', str(self.manifest)])
            self.assertEqual(code, 0)
            self.assertIn('2 entries, 1 enabled, 1 disabled', out.getvalue())
            scan.assert_not_called()
            download.assert_not_called()
            token.assert_not_called()
        self.assertTrue(self.extra.exists())

    def test_check_invalid(self):
        self.write(self.row, self.row)
        code, out = self.call('check')
        self.assertEqual(code, 1)
        self.assertIn('duplicate Folder + Filename', out)
        self.assertTrue(self.extra.exists())

    def test_check_dry_run_does_nothing(self):
        out = io.StringIO()
        with patch.object(models, 'resolve_defaults') as defaults, patch.object(models, 'load_manifest') as load, patch.object(models, 'scan') as scan:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(models.main(['check', '--dry-run']), 0)
                self.assertEqual(models.main(['check', '--dry-run', '--database', '/missing.xlsx']), 0)
            defaults.assert_not_called()
            load.assert_not_called()
            scan.assert_not_called()
        self.assertEqual(out.getvalue(), '')


class ExtensionTests(WorkspaceTestCase):
    """Test extension manifests, safe Git operations and requirements."""

    def setUp(self):
        super().setUp()
        self.root = self.base / "custom_nodes"
        self.root.mkdir()
        self.xlsx = self.base / "extension-db.xlsx"
        self.row = ["Example", "https://github.com/example/node.git", "a" * 40]
        self.write(self.row)

    def write(self, *rows, header=("Name", "Link", "Commit")):
        self.write_workbook(self.xlsx, header, rows)

    def call(self, *args):
        return self.invoke(
            extensions, [*args, "--database", str(self.xlsx), "--directory", str(self.root)]
        )

    def test_summary_before_plan(self):
        code, output = self.call("update", "--dry-run")
        self.assertEqual(code, 0, output)
        summary = "0 matches, 1 installations (1 new, 0 replacements), 0 deletions"
        self.assertIn(summary, output)
        self.assertLess(output.index(summary), output.index("INSTALL Example"))

    def test_check(self):
        self.assertEqual(self.call('check')[0], 0)

    def test_optional_extension_commit(self):
        self.write([*self.row[:2], None])
        with patch.object(extensions, 'git', return_value='b' * 40 + '\tHEAD') as git:
            self.assertEqual(self.call('check')[0], 0)
            git.assert_not_called()
            with patch.object(extensions, 'install') as install:
                self.assertEqual(self.call('add')[0], 0)
                self.assertEqual(install.call_args.args[0].commit, 'b' * 40)
            git.assert_called_once_with(self.root, 'ls-remote', '--exit-code', '--', self.row[1], 'HEAD')
        self.assertEqual(extensions.load_manifest(self.xlsx)['Example'].commit, '')

    def test_unresolved_extension_head(self):
        self.write([*self.row[:2], None])
        with patch.object(extensions, 'git', return_value=''), patch.object(extensions, 'install') as install:
            self.assertEqual(self.call('update')[0], 1)
            install.assert_not_called()

    def test_extension_header_after_blank_rows(self):
        self.write_workbook(self.xlsx, (), [
            ['   '],
            [None, *extensions.FIELDS],
            [None, 'Example', 'https://github.com/example/example.git', ''],
        ])
        self.assertIn('Example', extensions.load_manifest(self.xlsx))

    def test_header_order(self):
        self.write(self.row[::-1], header=('Commit', 'Link', 'Name'))
        self.assertEqual(self.call('check')[0], 0)

    def test_invalid_rows(self):
        for row in (['../escape', *self.row[1:]], ['a/b', *self.row[1:]],
                    ['Example', 'http://example.org/repo', self.row[2]],
                    ['Example', 'https://user@example.org/repo', self.row[2]],
                    ['Example', self.row[1], 'main'],
                    ['Example', self.row[1], '=1+1'],
                    [*self.row, 'unexpected']):
            with self.subTest(row=row):
                self.write(row)
                self.assertEqual(self.call('check')[0], 1)

    def test_duplicate(self):
        self.write(self.row, ['example', *self.row[1:]])
        self.assertEqual(self.call('check')[0], 1)

    def test_empty_manifest(self):
        self.write()
        self.assertEqual(self.call('update')[0], 1)

    def test_bad_header(self):
        self.write(self.row, header=('Name', 'URL', 'Commit'))
        self.assertEqual(self.call('check')[0], 1)

    def test_dry_run(self):
        with patch.object(extensions, 'install') as install:
            code, out = self.call('update', '--dry-run')
            self.assertEqual(code, 0)
            self.assertIn('INSTALL Example', out)
            install.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_verify_missing(self):
        self.assertEqual(self.call('verify')[0], 1)
        self.assertEqual(self.call('verify', '--dry-run')[0], 0)

    def test_symlink_refused(self):
        (self.root / 'Example').symlink_to(self.base)
        self.assertEqual(self.call('update')[0], 1)

    def test_nonrepo_preserved(self):
        extra = self.root / 'unknown'
        extra.mkdir()
        (extra / 'data').write_text('keep')
        self.assertEqual(self.call('remove')[0], 1)
        self.assertTrue((extra / 'data').exists())

    def test_add_preserves_extra(self):
        extra = self.root / 'unknown'
        extra.mkdir()
        with patch.object(extensions, 'install') as install:
            self.assertEqual(self.call('add')[0], 0)
            install.assert_called_once()
        self.assertTrue(extra.exists())

    def test_failed_install_after_eager_deletion(self):
        """Report pending work when installation fails after extras are deleted."""
        extra = self.root / "unknown"
        extra.mkdir()
        with patch.object(extensions, "clean"), patch.object(
            extensions, "install", side_effect=RuntimeError("failed")
        ):
            code, output = self.call("update")
        self.assertEqual(code, 1, output)
        self.assertFalse(extra.exists())
        self.assertIn("installations pending", output)

    def test_update_continues_after_extension_errors(self):
        self.write([*self.row[:2], None], ['Broken', *self.row[1:]],
                   ['Good', *self.row[1:]], ['Last', *self.row[1:]])
        extra = self.root / 'unsafe'
        extra.mkdir()
        (extra / 'data').touch()
        installed, requirements = [], []

        def install(extension, root):
            if extension.name == 'Broken':
                raise RuntimeError('clone failed')
            installed.append(extension.name)
            target = root / extension.name
            target.mkdir()
            (target / 'requirements.txt').touch()

        def pip(extension, root, python):
            requirements.append(extension.name)
            if extension.name == 'Good':
                raise RuntimeError('pip failed')

        with patch.object(extensions, 'git', return_value=''), patch.object(
            extensions, 'install', side_effect=install
        ), patch.object(extensions, 'install_requirements', side_effect=pip):
            code, output = self.call('update')
        self.assertEqual(code, 1, output)
        self.assertEqual(installed, ['Good', 'Last'])
        self.assertEqual(requirements, ['Good', 'Last'])
        self.assertTrue((extra / 'data').exists())
        self.assertIn('4 errors', output)

    def test_builtin_preserved(self):
        builtin = self.root / 'websocket_image_save.py'
        builtin.write_text('keep')
        self.assertEqual(self.call('remove')[0], 0)
        self.assertTrue(builtin.exists())

    def test_dirty_repo_refused(self):
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        with patch.object(extensions, 'git', side_effect=[' M file']):
            with self.assertRaises(ValueError):
                extensions.clean(target)

    def local_repo(self, path):
        path.mkdir()
        subprocess.run(['git', 'init', '-q', str(path)], check=True)
        (path / '.gitignore').write_text('__pycache__/\nlocal.json\n')
        (path / 'node.py').write_text('original')
        subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(path), '-c', 'user.name=Test',
                        '-c', 'user.email=test@example.org', 'commit', '-qm', 'initial'],
                       check=True)
        return path

    def test_ignored_files_do_not_block_replacement(self):
        target = self.local_repo(self.root / 'Example')
        cache = target / '__pycache__'
        cache.mkdir()
        (cache / 'node.pyc').write_bytes(b'cache')
        (target / 'local.json').write_text('settings')
        extensions.clean(target, allow_ignored=True)
        with self.assertRaisesRegex(ValueError, 'ignored local files'):
            extensions.clean(target)
        stage = self.local_repo(self.base / 'stage')
        extensions.preserve_ignored(target, stage)
        self.assertEqual((stage / 'local.json').read_text(), 'settings')
        self.assertEqual((stage / '__pycache__/node.pyc').read_bytes(), b'cache')
        extensions.clean(stage, allow_ignored=True)
        (target / 'node.py').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'local changes'):
            extensions.clean(target, allow_ignored=True)

    def test_ignored_file_collision_preserves_original(self):
        target = self.local_repo(self.root / 'Example')
        (target / 'local.json').write_text('local settings')
        stage = self.local_repo(self.base / 'stage')
        (stage / 'local.json').write_text('upstream settings')
        with self.assertRaisesRegex(ValueError, 'conflicts with new checkout'):
            extensions.preserve_ignored(target, stage)
        self.assertEqual((target / 'local.json').read_text(), 'local settings')
        self.assertEqual((stage / 'local.json').read_text(), 'upstream settings')

    def test_update_replaces_repo_with_ignored_files(self):
        target = self.local_repo(self.root / 'Example')
        (target / 'local.json').write_text('settings')
        actual_git = extensions.git

        def fake_git(path, *args):
            if args[0] == 'clone':
                self.local_repo(Path(args[-1]))
                return ''
            if args[0] in ('fetch', 'checkout'):
                return ''
            if args[0] == 'rev-parse':
                return self.row[2]
            if args[:2] == ('remote', 'get-url'):
                return self.row[1]
            return actual_git(path, *args)

        with patch.object(extensions, 'git', side_effect=fake_git), patch.object(
            extensions, 'problem', return_value='commit mismatch'
        ):
            code, output = self.call('update')
        self.assertEqual(code, 0, output)
        self.assertEqual((target / 'local.json').read_text(), 'settings')
        self.assertIn('PRESERVED 1 ignored files', output)

    def test_origin_normalization(self):
        self.assertEqual(extensions.origin(self.row[1]), extensions.origin(self.row[1][:-4]))

    def test_commit_mismatch(self):
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        ext = extensions.load_manifest(self.xlsx)['Example']
        with patch.object(extensions, 'git', side_effect=[ext.url, 'b' * 40]):
            self.assertEqual(extensions.problem(ext, target), 'commit mismatch')

    def test_matching_repo(self):
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        ext = extensions.load_manifest(self.xlsx)['Example']
        with patch.object(extensions, 'git', side_effect=[ext.url, ext.commit, '']):
            self.assertIsNone(extensions.problem(ext, target))

    def test_record(self):
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        (self.root / 'nonrepo').mkdir()
        with patch.object(extensions, 'git', side_effect=[self.row[1], self.row[2]]):
            self.assertEqual(self.call('record')[0], 0)
        model = extensions.load_manifest(self.xlsx)['Example']
        self.assertEqual((model.name, model.url, model.commit), tuple(self.row))

    def test_record_dry_run(self):
        original = self.xlsx.read_bytes()
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        with patch.object(extensions, 'git', side_effect=[self.row[1], self.row[2]]):
            self.assertEqual(self.call('record', '--dry-run')[0], 0)
        self.assertEqual(self.xlsx.read_bytes(), original)

    def test_record_new_database(self):
        self.xlsx.unlink()
        target = self.root / 'Example'
        target.mkdir()
        (target / '.git').mkdir()
        with patch.object(extensions, 'git', side_effect=[self.row[1], self.row[2]]):
            self.assertEqual(self.call('record')[0], 0)
        self.assertTrue(self.xlsx.is_file())

    def test_requirements_python(self):
        """Use the configured interpreter and extension working directory for pip."""
        target = self.root / 'Example'
        target.mkdir()
        requirements = target / 'requirements.txt'
        requirements.touch()
        explicit = self.base / 'other-venv' / 'bin' / 'python'
        default = Path(extensions.__file__).resolve().parent.parent.parent / 'comfy-venv' / 'bin' / 'python'
        for options, expected in (([], default), (['--python', str(explicit)], explicit)):
            with self.subTest(options=options), patch.object(extensions, 'problem', return_value='missing'), patch.object(extensions, 'clean'), patch.object(extensions, 'install'), patch.object(extensions, 'run_bounded', return_value=subprocess.CompletedProcess([], 0)) as run:
                self.assertEqual(self.call('add', *options)[0], 0)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], [
                    str(expected), '-m', 'pip', '--no-input', 'install', '-r', str(requirements)
                ])
                self.assertEqual(run.call_args.kwargs['cwd'], target)
                self.assertEqual(run.call_args.kwargs['timeout'], 900)

    def test_missing_python_fails_requirements(self):
        target = self.root / 'Example'
        target.mkdir()
        (target / 'requirements.txt').touch()
        with patch.object(extensions, 'problem', return_value='missing'), patch.object(extensions, 'clean'), patch.object(extensions, 'install'):
            code, out = self.call('add', '--python', str(self.base / 'missing-python'))
        self.assertEqual(code, 1)
        self.assertIn('missing-python', out)

    def test_check_dry_run(self):
        with patch.object(extensions, 'load_manifest') as load:
            self.assertEqual(extensions.main(['check', '--dry-run']), 0)
            load.assert_not_called()

if __name__ == "__main__":
    unittest.main()
