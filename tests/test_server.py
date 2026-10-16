import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class StorageAccountingTests(unittest.TestCase):
    def test_base_image_is_excluded_but_vm_and_snapshot_disks_are_counted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = root / "images"
            vm = root / "vm"
            disks = root / "disks"
            snapshots = root / "snapshots"
            for folder in (base, vm, disks, snapshots / "before-change"):
                folder.mkdir(parents=True, exist_ok=True)
            base_image = base / "ubuntu.img"
            system_disk = vm / "system.qcow2"
            test_disk = disks / "lab-test.qcow2"
            snapshot_disk = snapshots / "before-change" / "vda.qcow2"
            for path in (base_image, system_disk, test_disk, snapshot_disk):
                path.touch()

            with (
                patch.object(server, "BASE_DIR", base),
                patch.object(server, "VM_DIR", vm),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "SNAPSHOTS_DIR", snapshots),
            ):
                self.assertCountEqual(
                    server._managed_qcow_files(), [system_disk, test_disk, snapshot_disk]
                )


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_smbios_and_mac_are_stable_when_applied_twice(self):
        domain = server._domain_template()

        server._set_bootstrap_config(domain)
        server._set_bootstrap_config(domain)

        entries = domain.findall("sysinfo/system/entry[@name='serial']")
        interfaces = domain.findall("devices/interface[@type='user']")
        seed_disks = [
            disk for disk in domain.findall("devices/disk")
            if disk.find("source") is not None
            and disk.find("source").get("file") == str(server.SEED_ISO)
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].text, "ds=nocloud")
        self.assertEqual(domain.find("os/smbios").get("mode"), "sysinfo")
        self.assertEqual(len(interfaces), 1)
        self.assertEqual(interfaces[0].find("mac").get("address"), server.LAB_MAC)
        self.assertEqual(len(seed_disks), 1)
        self.assertEqual(seed_disks[0].find("target").get("dev"), "vdc")
        self.assertIsNotNone(seed_disks[0].find("readonly"))

    def test_seed_disk_is_not_treated_as_a_guest_data_disk(self):
        domain = server._domain_template()

        with patch.object(server, "_managed_disk_path", side_effect=Path):
            attached = server._attached_disks(domain)

        self.assertEqual(attached, [("vda", server.ROOT_DISK)])

    def test_seed_includes_matching_dhcp_network_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            (state / "tmp").mkdir(parents=True)
            (state / "vm").mkdir()
            ssh_dir = state / "ssh"
            ssh_dir.mkdir()
            key_path = ssh_dir / "id_ed25519"
            key_path.write_text("test private key placeholder")
            key_path.with_suffix(".pub").write_text(
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest qemu-lab-mcp\n"
            )
            captured = {}

            def fake_run(argv, **kwargs):
                cwd = Path(kwargs["cwd"])
                captured["network_config"] = (cwd / "network-config").read_text()
                captured["user_data"] = (cwd / "user-data").read_text()
                captured["meta_data"] = (cwd / "meta-data").read_text()
                captured["argv"] = argv
                output = Path(argv[argv.index("-output") + 1])
                output.touch()
                return None

            with (
                patch.object(server, "STATE", state),
                patch.object(server, "SEED_ISO", state / "vm" / "cloud-init.iso"),
                patch.object(server, "KEY_PATH", key_path),
                patch.object(server, "_ensure_dirs"),
                patch.object(server, "_make_ssh_key"),
                patch.object(server, "_run", side_effect=fake_run),
                patch.object(server.shutil, "which", side_effect=lambda name: None if name == "cloud-localds" else "/usr/bin/xorriso"),
            ):
                server._make_cloud_init_iso()

            self.assertTrue((state / "vm" / "cloud-init.iso").is_file())
            self.assertIn(server.LAB_MAC, captured["network_config"])
            self.assertIn("dhcp4: true", captured["network_config"])
            self.assertIn("network-config", captured["argv"])
            self.assertIn("name: lab", captured["user_data"])
            self.assertIn("sudo: ['ALL=(ALL) NOPASSWD:ALL']", captured["user_data"])
            self.assertIn("ssh_pwauth: false", captured["user_data"])
            self.assertIn("disable_root: true", captured["user_data"])
            self.assertIn("openssh-server", captured["user_data"])
            self.assertIn("ssh-ed25519", captured["user_data"])
            self.assertIn(f"instance-id: qemu-lab-{server.VM_NAME}", captured["meta_data"])


if __name__ == "__main__":
    unittest.main()
