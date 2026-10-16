import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class ISOOperationsTests(unittest.TestCase):
    def make_domain(self, root_disk, seed_iso):
        with (
            patch.object(server, "ROOT_DISK", root_disk),
            patch.object(server, "SEED_ISO", seed_iso),
        ):
            return server._domain_template()

    def test_attach_uses_only_imported_iso_and_sets_boot_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports = root / "imports"
            imports.mkdir()
            root_disk = root / "vm" / "system.qcow2"
            root_disk.parent.mkdir()
            root_disk.touch()
            seed = root / "vm" / "cloud-init.iso"
            seed.touch()
            media = imports / "installer.iso"
            media.write_bytes(b"iso data")
            domain = self.make_domain(root_disk, seed)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "ROOT_DISK", root_disk),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                result = server.iso_attach("installer.iso")

            self.assertEqual(result, {"status": "attached", "filename": "installer.iso"})
            devices = domain.find("devices")
            cdrom = next(
                disk for disk in devices.findall("disk")
                if disk.get("device") == "cdrom" and disk.find("target").get("dev") == "sdb"
            )
            root_entry = next(
                disk for disk in devices.findall("disk")
                if disk.get("device") == "disk" and disk.find("source").get("file") == str(root_disk)
            )
            seed_entry = next(
                disk for disk in devices.findall("disk")
                if disk.get("device") == "disk" and disk.find("source").get("file") == str(seed)
            )
            self.assertEqual(cdrom.find("source").get("file"), str(media))
            self.assertEqual(cdrom.find("boot").get("order"), "1")
            self.assertEqual(root_entry.find("boot").get("order"), "2")
            self.assertIsNotNone(seed_entry.find("readonly"))
            self.assertEqual(seed_entry.find("target").get("dev"), "vdc")
            write_domain.assert_called_once_with(domain)

    def test_attach_rejects_unimported_path_and_symlink_escape_before_editing_domain(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports = root / "imports"
            imports.mkdir()
            outside = root / "outside.iso"
            outside.touch()
            (imports / "escape.iso").symlink_to(outside)
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml") as domain_xml,
            ):
                with self.assertRaisesRegex(RuntimeError, "pasta imports"):
                    server.iso_attach("escape.iso")
                with self.assertRaises(ValueError):
                    server.iso_attach("../outside.iso")
                with self.assertRaises(ValueError):
                    server.iso_attach("document.txt")
            domain_xml.assert_not_called()

    def test_eject_removes_user_media_and_restores_system_boot_without_touching_seed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports = root / "imports"
            imports.mkdir()
            root_disk = root / "vm" / "system.qcow2"
            root_disk.parent.mkdir()
            root_disk.touch()
            seed = root / "vm" / "cloud-init.iso"
            seed.touch()
            media = imports / "installer.iso"
            media.touch()
            domain = self.make_domain(root_disk, seed)
            devices = domain.find("devices")
            cdrom = next(disk for disk in devices.findall("disk") if disk.get("device") == "cdrom")
            server.ET.SubElement(cdrom, "source", {"file": str(media)})
            server.ET.SubElement(cdrom, "boot", {"order": "1"})
            root_entry = next(
                disk for disk in devices.findall("disk")
                if disk.get("device") == "disk" and disk.find("source").get("file") == str(root_disk)
            )
            server.ET.SubElement(root_entry, "boot", {"order": "2"})

            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "ROOT_DISK", root_disk),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                result = server.iso_eject()

            self.assertEqual(result, {"status": "ejected", "filename": "installer.iso"})
            self.assertIsNone(cdrom.find("source"))
            self.assertIsNone(cdrom.find("boot"))
            self.assertEqual(root_entry.find("boot").get("order"), "1")
            self.assertTrue(seed.exists())
            self.assertEqual(
                sum(1 for disk in devices.findall("disk") if disk.find("source") is not None and disk.find("source").get("file") == str(seed)),
                1,
            )
            write_domain.assert_called_once_with(domain)

    def test_eject_refuses_media_outside_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            imports = root / "imports"
            imports.mkdir()
            outside = root / "outside.iso"
            outside.touch()
            root_disk = root / "system.qcow2"
            root_disk.touch()
            domain = self.make_domain(root_disk, root / "seed.iso")
            cdrom = next(disk for disk in domain.find("devices").findall("disk") if disk.get("device") == "cdrom")
            server.ET.SubElement(cdrom, "source", {"file": str(outside)})
            with (
                patch.object(server, "IMPORTS_DIR", imports),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                with self.assertRaisesRegex(RuntimeError, "fora da pasta imports"):
                    server.iso_eject()
            write_domain.assert_not_called()

    def test_eject_is_idempotent_when_no_media_is_attached(self):
        domain = self.make_domain(Path("/tmp/root.qcow2"), Path("/tmp/cloud-init.iso"))
        with (
            patch.object(server, "_require_off"),
            patch.object(server, "_domain_xml", return_value=domain),
            patch.object(server, "_write_domain_xml") as write_domain,
        ):
            self.assertEqual(server.iso_eject(), {"status": "already-empty"})
        write_domain.assert_not_called()


if __name__ == "__main__":
    unittest.main()
