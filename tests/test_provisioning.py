import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import server


class ProvisioningTests(unittest.TestCase):
    def make_layout(self, temporary):
        state = Path(temporary) / "state"
        base_dir = state / "images"
        vm_dir = state / "vm"
        disks_dir = state / "disks"
        snapshots_dir = state / "snapshots"
        imports_dir = state / "imports"
        exports_dir = state / "exports"
        ssh_dir = state / "ssh"
        runtime = state / "runtime"
        for path in (base_dir, vm_dir, disks_dir, snapshots_dir, imports_dir, exports_dir, ssh_dir, runtime):
            path.mkdir(parents=True, exist_ok=True)
        mapping = {
            "STATE": state,
            "BASE_DIR": base_dir,
            "VM_DIR": vm_dir,
            "DISKS_DIR": disks_dir,
            "SNAPSHOTS_DIR": snapshots_dir,
            "IMPORTS_DIR": imports_dir,
            "EXPORTS_DIR": exports_dir,
            "SSH_DIR": ssh_dir,
            "RUNTIME": runtime,
            "ROOT_DISK": vm_dir / "system.qcow2",
            "SEED_ISO": vm_dir / "cloud-init.iso",
            "METADATA_FILE": state / "lab.json",
            "KEY_PATH": ssh_dir / "id_ed25519",
            "KNOWN_HOSTS": ssh_dir / "known_hosts",
        }
        return mapping

    def patch_layout(self, stack, mapping):
        for name, value in mapping.items():
            stack.enter_context(patch.object(server, name, value))

    def test_initial_provision_creates_fixed_disks_domain_seed_and_disables_autostart(self):
        with tempfile.TemporaryDirectory() as temporary:
            mapping = self.make_layout(temporary)
            base = mapping["BASE_DIR"] / "ubuntu-base.img"
            base.touch()
            qemu_calls = []
            written_domain = []

            def create_image(*args, **_kwargs):
                qemu_calls.append(args)
                Path(args[-2]).touch()

            def make_seed():
                mapping["SEED_ISO"].touch()

            with ExitStack() as stack:
                self.patch_layout(stack, mapping)
                stack.enter_context(patch.object(server, "_ensure_dirs"))
                stack.enter_context(patch.object(server, "_check_host_prerequisites"))
                stack.enter_context(patch.object(server, "_domain_exists", return_value=False))
                stack.enter_context(patch.object(server, "_make_ssh_key"))
                stack.enter_context(
                    patch.object(
                        server,
                        "_fetch_image",
                        return_value=(base, "a" * 64, "release-date", "2048"),
                    )
                )
                stack.enter_context(patch.object(server, "_virtual_bytes", return_value=2048))
                stack.enter_context(patch.object(server, "_enforce_capacity"))
                stack.enter_context(patch.object(server, "_qemu_img", side_effect=create_image))
                stack.enter_context(patch.object(server, "_make_cloud_init_iso", side_effect=make_seed))
                stack.enter_context(
                    patch.object(server, "_write_domain_xml", side_effect=lambda domain: written_domain.append(domain))
                )
                virsh = stack.enter_context(patch.object(server, "_virsh"))
                result = server.lab_provision()

            self.assertEqual(result["status"], "provisioned")
            self.assertEqual(result["autostart"], False)
            self.assertEqual(result["qemu_uri"], "qemu:///session")
            self.assertTrue(mapping["ROOT_DISK"].exists())
            self.assertTrue((mapping["DISKS_DIR"] / "lab-test.qcow2").exists())
            self.assertTrue(mapping["SEED_ISO"].exists())
            metadata = json.loads(mapping["METADATA_FILE"].read_text())
            self.assertEqual(metadata["image_sha256"], "a" * 64)
            self.assertEqual(metadata["profile"]["vcpus"], server.VCPU_COUNT)
            self.assertEqual(len(qemu_calls), 2)
            domain = written_domain[0]
            disks = domain.findall("devices/disk")
            targets = {disk.find("target").get("dev") for disk in disks if disk.find("target") is not None}
            self.assertEqual(targets, {"vda", "vdb", "vdc", "sdb"})
            virsh.assert_called_once_with("autostart", "--disable", server.VM_NAME, timeout=30)

    def test_initial_provision_cleans_unregistered_partial_disks_after_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            mapping = self.make_layout(temporary)
            base = mapping["BASE_DIR"] / "ubuntu-base.img"
            base.touch()

            def fail_create(*args, **_kwargs):
                Path(args[-2]).touch()
                raise RuntimeError("qemu create failed")

            with ExitStack() as stack:
                self.patch_layout(stack, mapping)
                stack.enter_context(patch.object(server, "_ensure_dirs"))
                stack.enter_context(patch.object(server, "_check_host_prerequisites"))
                stack.enter_context(patch.object(server, "_domain_exists", return_value=False))
                stack.enter_context(patch.object(server, "_make_ssh_key"))
                stack.enter_context(
                    patch.object(server, "_fetch_image", return_value=(base, "a" * 64, "", "2048"))
                )
                stack.enter_context(patch.object(server, "_virtual_bytes", return_value=2048))
                stack.enter_context(patch.object(server, "_enforce_capacity"))
                stack.enter_context(patch.object(server, "_qemu_img", side_effect=fail_create))
                with self.assertRaisesRegex(RuntimeError, "qemu create failed"):
                    server.lab_provision()

            self.assertFalse(mapping["ROOT_DISK"].exists())
            self.assertFalse((mapping["VM_DIR"] / "system.new.qcow2").exists())
            self.assertFalse((mapping["DISKS_DIR"] / "lab-test.qcow2").exists())
            self.assertFalse(mapping["METADATA_FILE"].exists())

    def test_existing_vm_is_validated_without_downloading_a_new_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            mapping = self.make_layout(temporary)
            mapping["ROOT_DISK"].touch()
            base = mapping["BASE_DIR"] / "ubuntu-base.img"
            base.touch()
            domain = server._domain_template()
            with ExitStack() as stack:
                self.patch_layout(stack, mapping)
                stack.enter_context(patch.object(server, "_ensure_dirs"))
                stack.enter_context(patch.object(server, "_check_host_prerequisites"))
                stack.enter_context(patch.object(server, "_domain_exists", return_value=True))
                stack.enter_context(
                    patch.object(
                        server,
                        "_load_meta",
                        return_value={"image_sha256": "b" * 64, "base_image": str(base)},
                    )
                )
                stack.enter_context(patch.object(server, "_is_running", return_value=False))
                stack.enter_context(patch.object(server, "_file_sha256", return_value="b" * 64))
                stack.enter_context(patch.object(server, "_make_cloud_init_iso"))
                stack.enter_context(patch.object(server, "_domain_xml", return_value=domain))
                stack.enter_context(patch.object(server, "_set_bootstrap_config"))
                stack.enter_context(patch.object(server, "_write_domain_xml"))
                virsh = stack.enter_context(patch.object(server, "_virsh"))
                fetch = stack.enter_context(patch.object(server, "_fetch_image"))
                result = server.lab_provision()
            self.assertEqual(result, {"status": "already-provisioned", "vm": server.VM_NAME, "image_sha256": "b" * 64})
            fetch.assert_not_called()
            virsh.assert_called_once_with("autostart", "--disable", server.VM_NAME, timeout=30)

    def test_existing_running_vm_and_incomplete_metadata_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            mapping = self.make_layout(temporary)
            mapping["ROOT_DISK"].touch()
            with ExitStack() as stack:
                self.patch_layout(stack, mapping)
                stack.enter_context(patch.object(server, "_ensure_dirs"))
                stack.enter_context(patch.object(server, "_check_host_prerequisites"))
                stack.enter_context(patch.object(server, "_domain_exists", return_value=True))
                stack.enter_context(patch.object(server, "_load_meta", return_value={"image_sha256": "c" * 64}))
                stack.enter_context(patch.object(server, "_is_running", return_value=True))
                with self.assertRaisesRegex(RuntimeError, "já existe e está ligada"):
                    server.lab_provision()

            with ExitStack() as stack:
                self.patch_layout(stack, mapping)
                stack.enter_context(patch.object(server, "_ensure_dirs"))
                stack.enter_context(patch.object(server, "_check_host_prerequisites"))
                stack.enter_context(patch.object(server, "_domain_exists", return_value=True))
                stack.enter_context(patch.object(server, "_load_meta", return_value={}))
                with self.assertRaisesRegex(RuntimeError, "domínio incompleto"):
                    server.lab_provision()


if __name__ == "__main__":
    unittest.main()
