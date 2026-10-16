import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import server


class FakeSFTP:
    def __init__(self, download_data=b"guest file", reported_size=None):
        self.download_data = download_data
        self.reported_size = len(download_data) if reported_size is None else reported_size
        self.put_calls = []
        self.getfo_calls = []
        self.closed = False

    def put(self, source, destination):
        self.put_calls.append((source, destination))

    def stat(self, source):
        return SimpleNamespace(st_size=self.reported_size)

    def getfo(self, source, stream):
        self.getfo_calls.append((source, stream))
        stream.write(self.download_data)

    def close(self):
        self.closed = True


class FakeSSHClient:
    def __init__(self, sftp):
        self.sftp = sftp
        self.closed = False

    def open_sftp(self):
        return self.sftp

    def close(self):
        self.closed = True


class TransferAccountingTests(unittest.TestCase):
    def test_transfer_usage_counts_files_in_imports_and_exports_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            (imports / "one.bin").write_bytes(b"123")
            (exports / "two.bin").write_bytes(b"4567")
            (imports / "folder").mkdir()
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
            ):
                self.assertEqual(server._transfer_usage(), 7)

    def test_upload_copies_only_a_regular_file_from_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            source = imports / "source.tar"
            source.write_bytes(b"upload bytes")
            sftp = FakeSFTP()
            client = FakeSSHClient(sftp)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client", return_value=client),
            ):
                result = server.guest_upload("source.tar", "/home/lab/source.tar")
            self.assertEqual(result["status"], "uploaded")
            self.assertEqual(result["bytes"], len(b"upload bytes"))
            self.assertEqual(sftp.put_calls, [(str(source), "/home/lab/source.tar")])
            self.assertTrue(sftp.closed)
            self.assertTrue(client.closed)

    def test_upload_rejects_symlink_and_invalid_names_without_opening_ssh(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            outside = root / "outside.bin"
            outside.write_bytes(b"secret")
            (imports / "linked.bin").symlink_to(outside)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client") as ssh,
            ):
                with self.assertRaisesRegex(RuntimeError, "diretamente na pasta imports"):
                    server.guest_upload("linked.bin", "/tmp/linked.bin")
                for name in ("../outside.bin", "not a name.bin"):
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        server.guest_upload(name, "/tmp/file")
                with self.assertRaises(ValueError):
                    server.guest_upload("linked.bin", "relative/path")
            ssh.assert_not_called()

    def test_upload_enforces_individual_and_combined_transfer_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            oversized = imports / "large.bin"
            with oversized.open("wb") as stream:
                stream.truncate(server.IMPORT_LIMIT_BYTES + 1)
            (imports / "small.bin").write_bytes(b"x")
            with (exports / "large-export.bin").open("wb") as stream:
                stream.truncate(server.IMPORT_LIMIT_BYTES + 1)
            client = FakeSSHClient(FakeSFTP())
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client", return_value=client),
            ):
                with self.assertRaisesRegex(RuntimeError, "limite individual"):
                    server.guest_upload("large.bin", "/tmp/large.bin")
                with self.assertRaisesRegex(RuntimeError, "soma de imports e exports"):
                    server.guest_upload("small.bin", "/tmp/small.bin")
            self.assertFalse(client.closed)

    def test_download_writes_to_exports_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            sftp = FakeSFTP(download_data=b"exported")
            client = FakeSSHClient(sftp)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client", return_value=client),
            ):
                result = server.guest_download("/tmp/result.bin", "result.bin")
            destination = exports / "result.bin"
            self.assertEqual(destination.read_bytes(), b"exported")
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(result["bytes"], len(b"exported"))
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sftp.getfo_calls[0][0], "/tmp/result.bin")
            self.assertTrue(sftp.closed)
            self.assertTrue(client.closed)
            self.assertEqual(list(exports.glob("*.part-*")), [])

    def test_download_refuses_invalid_output_name_before_ssh(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client") as ssh,
            ):
                for name in ("../outside", "bad name", "nested/file"):
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        server.guest_download("/tmp/file", name)
                with self.assertRaises(ValueError):
                    server.guest_download("relative/path", "file")
            ssh.assert_not_called()

    def test_download_refuses_guest_file_over_limit_and_preserves_exports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            sftp = FakeSFTP(reported_size=server.IMPORT_LIMIT_BYTES + 1)
            client = FakeSSHClient(sftp)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client", return_value=client),
            ):
                with self.assertRaisesRegex(RuntimeError, "limite de exportação"):
                    server.guest_download("/tmp/huge.bin", "huge.bin")
            self.assertEqual(list(exports.iterdir()), [])
            self.assertEqual(sftp.getfo_calls, [])
            self.assertTrue(sftp.closed)
            self.assertTrue(client.closed)

    def test_download_enforces_combined_limit_before_streaming(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports, exports = root / "imports", root / "exports"
            imports.mkdir()
            exports.mkdir()
            with (imports / "large.bin").open("wb") as stream:
                stream.truncate(server.TRANSFER_TOTAL_LIMIT_BYTES - 2)
            sftp = FakeSFTP(download_data=b"123", reported_size=3)
            client = FakeSSHClient(sftp)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "EXPORTS_DIR", exports),
                patch.object(server, "_is_running", return_value=True),
                patch.object(server, "_ssh_client", return_value=client),
            ):
                with self.assertRaisesRegex(RuntimeError, "soma de imports e exports"):
                    server.guest_download("/tmp/file", "file.bin")
            self.assertEqual(sftp.getfo_calls, [])
            self.assertEqual(list(exports.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
