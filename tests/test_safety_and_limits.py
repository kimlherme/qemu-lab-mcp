import hashlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class NameAndPathValidationTests(unittest.TestCase):
    def test_lab_names_accept_safe_ascii_and_the_documented_maximum(self):
        for name in ("disk1", "snapshot_1", "before-change.v2", "a" * 64):
            with self.subTest(name=name):
                server._validate_name(name)

    def test_lab_names_reject_empty_traversal_unicode_and_overlong_names(self):
        for name in ("", ".", "..", "../host", "a/b", "white space", "á", "a" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                server._validate_name(name)

    def test_transfer_names_reject_paths_and_control_characters(self):
        for name in ("", ".", "..", "../outside.iso", "dir/file", "bad name", "a\nfile"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                server._transfer_name(name)

    def test_guest_paths_must_be_absolute_and_free_of_line_controls(self):
        self.assertEqual(server._guest_path("/tmp/file with spaces"), "/tmp/file with spaces")
        for path in ("relative", "", "/tmp/a\x00b", "/tmp/a\nb", "/tmp/a\rb", "/" + "x" * 2048):
            with self.subTest(path=repr(path)), self.assertRaises(ValueError):
                server._guest_path(path)

    def test_disk_name_symlink_cannot_escape_the_managed_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            disks = root / "disks"
            disks.mkdir()
            outside = root / "outside.qcow2"
            outside.touch()
            (disks / "escape.qcow2").symlink_to(outside)
            with patch.object(server, "DISKS_DIR", disks):
                with self.assertRaisesRegex(RuntimeError, "fora do laboratório"):
                    server._disk_for_name("escape")

    def test_managed_disk_path_accepts_only_existing_qcow2_inside_lab_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vm = root / "vm"
            disks = root / "disks"
            vm.mkdir()
            disks.mkdir()
            valid = disks / "data.qcow2"
            valid.touch()
            outside = root / "outside.qcow2"
            outside.touch()
            missing = disks / "missing.qcow2"
            with (
                patch.object(server, "VM_DIR", vm),
                patch.object(server, "DISKS_DIR", disks),
            ):
                self.assertEqual(server._managed_disk_path(str(valid)), valid)
                for path in (outside, missing, valid.with_suffix(".img")):
                    with self.subTest(path=path), self.assertRaises(RuntimeError):
                        server._managed_disk_path(str(path))

    def test_guest_disk_parser_skips_seed_and_rejects_unmanaged_host_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vm = root / "vm"
            disks = root / "disks"
            vm.mkdir()
            disks.mkdir()
            system = vm / "system.qcow2"
            data = disks / "data.qcow2"
            seed = vm / "cloud-init.iso"
            for path in (system, data, seed):
                path.touch()
            domain = server.ET.Element("domain")
            devices = server.ET.SubElement(domain, "devices")
            for target, path in (("vda", system), ("vdb", data), ("vdc", seed)):
                disk = server.ET.SubElement(devices, "disk", {"device": "disk"})
                server.ET.SubElement(disk, "source", {"file": str(path)})
                server.ET.SubElement(disk, "target", {"dev": target})
            with (
                patch.object(server, "VM_DIR", vm),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "SEED_ISO", seed),
            ):
                self.assertEqual(server._attached_disks(domain), [("vda", system), ("vdb", data)])

                bad_domain = server.ET.Element("domain")
                bad_devices = server.ET.SubElement(bad_domain, "devices")
                bad_disk = server.ET.SubElement(bad_devices, "disk", {"device": "disk"})
                server.ET.SubElement(bad_disk, "source", {"file": str(root / "outside.qcow2")})
                server.ET.SubElement(bad_disk, "target", {"dev": "vdb"})
                with self.assertRaisesRegex(RuntimeError, "fora da área gerenciada"):
                    server._attached_disks(bad_domain)


class StorageLimitTests(unittest.TestCase):
    def test_accounting_adds_virtual_sizes_and_pending_capacity(self):
        first, second, extra = Path("first.qcow2"), Path("second.qcow2"), Path("new.qcow2")
        with (
            patch.object(server, "_managed_qcow_files", return_value=[first, second]),
            patch.object(server, "_virtual_bytes", side_effect=[10, 20]),
        ):
            self.assertEqual(server._accounted_bytes([(extra, 30)]), 60)

    def test_unknown_disk_metadata_fails_closed_in_accounting(self):
        with (
            patch.object(server, "_managed_qcow_files", return_value=[Path("broken.qcow2")]),
            patch.object(server, "_virtual_bytes", side_effect=RuntimeError("bad image")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Não foi possível contabilizar"):
                server._accounted_bytes()

    def test_capacity_limit_allows_exact_limit_and_rejects_one_byte_over(self):
        with patch.object(server, "MAX_VIRTUAL_BYTES", 10):
            with patch.object(server, "_accounted_bytes", return_value=10):
                server._enforce_capacity()
            with patch.object(server, "_accounted_bytes", return_value=11):
                with self.assertRaisesRegex(RuntimeError, "64 GiB"):
                    server._enforce_capacity()

    def test_capacity_removal_is_subtracted_before_the_limit_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            old_disk = Path(temporary) / "old.qcow2"
            old_disk.touch()
            with (
                patch.object(server, "MAX_VIRTUAL_BYTES", 10),
                patch.object(server, "_accounted_bytes", return_value=12),
                patch.object(server, "_virtual_bytes", return_value=2),
            ):
                server._enforce_capacity(remove=[old_disk])


class HostCommandTests(unittest.TestCase):
    def test_run_passes_an_argument_vector_without_a_shell_and_returns_output(self):
        result = subprocess.CompletedProcess(["virsh", "list"], 0, "domains\n", "")
        with (
            patch.object(server, "_host_env", return_value={"PATH": "/usr/bin"}),
            patch.object(server.subprocess, "run", return_value=result) as run,
        ):
            actual = server._run(["virsh", "list"], timeout=7)

        self.assertEqual(actual.stdout, "domains\n")
        self.assertEqual(run.call_args.args[0], ["virsh", "list"])
        self.assertEqual(run.call_args.kwargs["timeout"], 7)
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_run_converts_missing_commands_and_timeouts_to_runtime_errors(self):
        with (
            patch.object(server, "_host_env", return_value={}),
            patch.object(server.subprocess, "run", side_effect=FileNotFoundError),
        ):
            with self.assertRaisesRegex(RuntimeError, "Comando não encontrado"):
                server._run(["missing-binary"])
        with (
            patch.object(server, "_host_env", return_value={}),
            patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("qemu-img", 3)),
        ):
            with self.assertRaisesRegex(RuntimeError, "excedeu 3s"):
                server._run(["qemu-img", "info"], timeout=3)

    def test_run_reports_command_failure_and_can_return_nonzero_when_requested(self):
        result = subprocess.CompletedProcess(["virsh"], 1, "", "libvirt failed")
        with (
            patch.object(server, "_host_env", return_value={}),
            patch.object(server.subprocess, "run", return_value=result),
        ):
            with self.assertRaisesRegex(RuntimeError, r"falhou \(1\): libvirt failed"):
                server._run(["virsh"])
            self.assertEqual(server._run(["virsh"], check=False).returncode, 1)


class DownloadSafetyTests(unittest.TestCase):
    class Response:
        def __init__(self, body: bytes, url: str, headers: dict[str, str] | None = None):
            self._stream = io.BytesIO(body)
            self._url = url
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, size=-1):
            return self._stream.read(size)

        def geturl(self):
            return self._url

    def test_download_accepts_only_official_final_host_and_atomically_writes_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "ubuntu.img"
            body = b"image data"
            response = self.Response(body, "https://cloud-images.ubuntu.com/file", {"Last-Modified": "today"})
            with patch.object(server.urllib.request, "urlopen", return_value=response):
                modified = server._download("https://cloud-images.ubuntu.com/file", destination, 100)
            self.assertEqual(destination.read_bytes(), body)
            self.assertEqual(modified, "today")
            self.assertEqual(list(Path(temporary).glob("*.part-*")), [])

    def test_download_rejects_redirects_outside_ubuntu_and_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "ubuntu.img"
            response = self.Response(b"not trusted", "https://attacker.example/image")
            with patch.object(server.urllib.request, "urlopen", return_value=response):
                with self.assertRaisesRegex(RuntimeError, "saiu do domínio oficial"):
                    server._download("https://cloud-images.ubuntu.com/image", destination, 100)
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(temporary).glob("*.part-*")), [])

    def test_download_rejects_declared_and_streamed_sizes_over_the_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "ubuntu.img"
            declared = self.Response(b"x", "https://cloud-images.ubuntu.com/image", {"Content-Length": "4"})
            with patch.object(server.urllib.request, "urlopen", return_value=declared):
                with self.assertRaisesRegex(RuntimeError, "excede o limite"):
                    server._download("https://cloud-images.ubuntu.com/image", destination, 3)
            streamed = self.Response(b"four", "https://cloud-images.ubuntu.com/image")
            with patch.object(server.urllib.request, "urlopen", return_value=streamed):
                with self.assertRaisesRegex(RuntimeError, "excedeu o limite"):
                    server._download("https://cloud-images.ubuntu.com/image", destination, 3)
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(temporary).glob("*.part-*")), [])

    def test_fetch_image_checks_official_sha256_and_qcow2_format(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = b"signed release image bytes"
            digest = hashlib.sha256(image).hexdigest()
            checksums = f"{digest} *{server.IMAGE_FILENAME}\n".encode()
            response = self.Response(checksums, "https://cloud-images.ubuntu.com/SHA256SUMS")

            def save_download(_url, destination, _max_bytes):
                destination.write_bytes(image)
                return "download-date"

            with (
                patch.object(server, "BASE_DIR", base),
                patch.object(server, "_release_paths", return_value=("https://cloud-images.ubuntu.com/SHA256SUMS", "https://cloud-images.ubuntu.com/image")),
                patch.object(server.urllib.request, "urlopen", return_value=response),
                patch.object(server, "_download", side_effect=save_download),
                patch.object(server, "_qemu_info", return_value={"format": "qcow2", "virtual-size": 123}),
            ):
                path, actual_digest, modified, virtual_size = server._fetch_image()

            self.assertEqual(path.read_bytes(), image)
            self.assertEqual(actual_digest, digest)
            self.assertEqual(modified, "download-date")
            self.assertEqual(virtual_size, "123")

    def test_fetch_image_discards_a_download_with_a_wrong_sha256(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = b"tampered image"
            checksums = f"{'0' * 64} {server.IMAGE_FILENAME}\n".encode()
            response = self.Response(checksums, "https://cloud-images.ubuntu.com/SHA256SUMS")

            def save_download(_url, destination, _max_bytes):
                destination.write_bytes(image)
                return ""

            with (
                patch.object(server, "BASE_DIR", base),
                patch.object(server, "_release_paths", return_value=("https://cloud-images.ubuntu.com/SHA256SUMS", "https://cloud-images.ubuntu.com/image")),
                patch.object(server.urllib.request, "urlopen", return_value=response),
                patch.object(server, "_download", side_effect=save_download),
            ):
                with self.assertRaisesRegex(RuntimeError, "SHA256.*não confere"):
                    server._fetch_image()
            self.assertEqual(list(base.iterdir()), [])

    def test_fetch_image_discards_a_download_that_is_not_qcow2(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = b"checksum-valid but wrong format"
            digest = hashlib.sha256(image).hexdigest()
            checksums = f"{digest} {server.IMAGE_FILENAME}\n".encode()
            response = self.Response(checksums, "https://cloud-images.ubuntu.com/SHA256SUMS")

            def save_download(_url, destination, _max_bytes):
                destination.write_bytes(image)
                return ""

            with (
                patch.object(server, "BASE_DIR", base),
                patch.object(server, "_release_paths", return_value=("https://cloud-images.ubuntu.com/SHA256SUMS", "https://cloud-images.ubuntu.com/image")),
                patch.object(server.urllib.request, "urlopen", return_value=response),
                patch.object(server, "_download", side_effect=save_download),
                patch.object(server, "_qemu_info", return_value={"format": "raw"}),
            ):
                with self.assertRaisesRegex(RuntimeError, "formato qcow2"):
                    server._fetch_image()
            self.assertEqual(list(base.iterdir()), [])

    def test_fetch_image_keeps_a_valid_cached_image_if_qemu_info_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = b"cached release image"
            digest = hashlib.sha256(image).hexdigest()
            image_path = base / f"ubuntu-{digest}.img"
            image_path.write_bytes(image)
            checksums = f"{digest} {server.IMAGE_FILENAME}\n".encode()
            response = self.Response(checksums, "https://cloud-images.ubuntu.com/SHA256SUMS")
            with (
                patch.object(server, "BASE_DIR", base),
                patch.object(server, "_release_paths", return_value=("https://cloud-images.ubuntu.com/SHA256SUMS", "https://cloud-images.ubuntu.com/image")),
                patch.object(server.urllib.request, "urlopen", return_value=response),
                patch.object(server, "_download") as download,
                patch.object(server, "_qemu_info", side_effect=RuntimeError("qemu-img unavailable")),
            ):
                with self.assertRaisesRegex(RuntimeError, "qemu-img unavailable"):
                    server._fetch_image()
            self.assertEqual(image_path.read_bytes(), image)
            download.assert_not_called()


class StateFileTests(unittest.TestCase):
    def test_metadata_file_accepts_only_a_json_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            metadata = Path(temporary) / "lab.json"
            with patch.object(server, "METADATA_FILE", metadata):
                self.assertEqual(server._load_meta(), {})
                metadata.write_text('{"vm":"ubuntu-lab"}')
                self.assertEqual(server._load_meta(), {"vm": "ubuntu-lab"})
                metadata.write_text("[1, 2, 3]")
                with self.assertRaisesRegex(RuntimeError, "arquivo de estado.*inválido"):
                    server._load_meta()
                metadata.write_text("{")
                with self.assertRaisesRegex(RuntimeError, "arquivo de estado.*inválido"):
                    server._load_meta()

    def test_metadata_save_is_atomic_private_and_round_trips(self):
        with tempfile.TemporaryDirectory() as temporary:
            metadata = Path(temporary) / "lab.json"
            with patch.object(server, "METADATA_FILE", metadata):
                server._save_meta({"vm": "ubuntu-lab", "image_sha256": "abc"})
                self.assertEqual(server._load_meta(), {"image_sha256": "abc", "vm": "ubuntu-lab"})
            self.assertEqual(metadata.stat().st_mode & 0o777, 0o600)
            self.assertFalse(metadata.with_suffix(".json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
