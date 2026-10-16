import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import server


def domain_with_targets(targets):
    domain = server.ET.Element("domain")
    devices = server.ET.SubElement(domain, "devices")
    for target in targets:
        disk = server.ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
        server.ET.SubElement(disk, "source", {"file": f"/managed/{target}.qcow2"})
        server.ET.SubElement(disk, "target", {"dev": target, "bus": "virtio"})
    return domain


class DiskCreationTests(unittest.TestCase):
    def test_create_valid_disk_within_fixed_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_enforce_capacity") as capacity,
                patch.object(server, "_qemu_img") as qemu_img,
                patch.object(server, "_virtual_bytes", return_value=server.GIB),
            ):
                result = server.disk_create("scratch", 1)
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["name"], "scratch")
        self.assertEqual(result["virtual_bytes"], server.GIB)
        self.assertEqual(Path(result["path"]).parent, disks)
        capacity.assert_called_once_with([(disks / "scratch.qcow2", server.GIB)])
        self.assertEqual(
            qemu_img.call_args.args,
            ("create", "-f", "qcow2", str(disks / "scratch.qcow2"), "1G"),
        )

    def test_create_rejects_reserved_names_invalid_sizes_and_capacity_overflow(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_qemu_img") as qemu_img,
            ):
                with self.assertRaisesRegex(ValueError, "reservado"):
                    server.disk_create("lab-test", 1)
                for size in (0, 33):
                    with self.subTest(size=size), self.assertRaises(ValueError):
                        server.disk_create("scratch", size)
                with patch.object(server, "_enforce_capacity", side_effect=RuntimeError("over cap")):
                    with self.assertRaisesRegex(RuntimeError, "over cap"):
                        server.disk_create("scratch", 1)
        qemu_img.assert_not_called()

    def test_create_is_idempotent_for_an_existing_disk_of_the_same_size(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            (disks / "scratch.qcow2").touch()
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_virtual_bytes", return_value=server.GIB),
                patch.object(server, "_qemu_img") as qemu_img,
            ):
                result = server.disk_create("scratch", 1)
        self.assertEqual(result["status"], "already-exists")
        qemu_img.assert_not_called()

    def test_create_refuses_an_existing_disk_with_a_different_size(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            (disks / "scratch.qcow2").touch()
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_virtual_bytes", return_value=2 * server.GIB),
            ):
                with self.assertRaisesRegex(RuntimeError, "outro tamanho"):
                    server.disk_create("scratch", 1)


class DiskAttachmentTests(unittest.TestCase):
    def test_attach_chooses_first_free_virtio_data_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            disk = disks / "scratch.qcow2"
            disk.touch()
            domain = domain_with_targets(["vda", "vdb"])
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_attached_disks", return_value=[("vda", Path("/managed/vda.qcow2"))]),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                result = server.disk_attach("scratch")
        self.assertEqual(result, {"status": "attached", "name": "scratch", "target": "vdc"})
        added = next(
            item
            for item in domain.findall("devices/disk")
            if item.find("source") is not None and item.find("source").get("file") == str(disk)
        )
        self.assertEqual(added.find("target").get("dev"), "vdc")
        self.assertEqual(added.find("driver").get("type"), "qcow2")
        write_domain.assert_called_once_with(domain)

    def test_attach_is_idempotent_and_refuses_when_all_virtio_targets_are_occupied(self):
        with tempfile.TemporaryDirectory() as temporary:
            disks = Path(temporary) / "disks"
            disks.mkdir()
            disk = disks / "scratch.qcow2"
            disk.touch()
            duplicate_domain = domain_with_targets(["vda", "vdb"])
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=duplicate_domain),
                patch.object(server, "_attached_disks", return_value=[("vdc", disk)]),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                self.assertEqual(server.disk_attach("scratch")["status"], "already-attached")
                write_domain.assert_not_called()

            full_domain = domain_with_targets(["vd" + letter for letter in "abcdefghijklmnopqrstuvwxyz"])
            with (
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=full_domain),
                patch.object(server, "_attached_disks", return_value=[]),
            ):
                with self.assertRaisesRegex(RuntimeError, "alvos virtio permitidos"):
                    server.disk_attach("scratch")

    def test_detach_rejects_invalid_target_and_removes_requested_data_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vm = root / "vm"
            disks = root / "disks"
            vm.mkdir()
            disks.mkdir()
            system = vm / "system.qcow2"
            data = disks / "data.qcow2"
            system.touch()
            data.touch()
            domain = server.ET.Element("domain")
            devices = server.ET.SubElement(domain, "devices")
            for target, path in (("vda", system), ("vdb", data)):
                disk = server.ET.SubElement(devices, "disk", {"device": "disk"})
                server.ET.SubElement(disk, "source", {"file": str(path)})
                server.ET.SubElement(disk, "target", {"dev": target})
            with (
                patch.object(server, "VM_DIR", vm),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "ROOT_DISK", system),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                with self.assertRaises(ValueError):
                    server.disk_detach("vda")
                result = server.disk_detach("vdb")
            self.assertEqual(result, {"status": "detached", "target": "vdb"})
            targets_left = {
                item.find("target").get("dev")
                for item in devices.findall("disk")
                if item.find("target") is not None
            }
            self.assertNotIn("vdb", targets_left)
            self.assertIn("vda", targets_left)
            write_domain.assert_called_once_with(domain)

    def test_detach_refuses_root_disk_even_if_it_is_mislabeled_as_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            vm = Path(temporary) / "vm"
            vm.mkdir()
            system = vm / "system.qcow2"
            system.touch()
            domain = server.ET.Element("domain")
            devices = server.ET.SubElement(domain, "devices")
            disk = server.ET.SubElement(devices, "disk", {"device": "disk"})
            server.ET.SubElement(disk, "source", {"file": str(system)})
            server.ET.SubElement(disk, "target", {"dev": "vdb"})
            with (
                patch.object(server, "VM_DIR", vm),
                patch.object(server, "DISKS_DIR", vm / "disks"),
                patch.object(server, "ROOT_DISK", system),
                patch.object(server, "_require_off"),
                patch.object(server, "_domain_xml", return_value=domain),
                patch.object(server, "_write_domain_xml") as write_domain,
            ):
                with self.assertRaisesRegex(RuntimeError, "sistema não pode"):
                    server.disk_detach("vdb")
            write_domain.assert_not_called()

    def test_detach_refuses_unmanaged_disk_source(self):
        domain = domain_with_targets(["vdb"])
        with (
            patch.object(server, "_require_off"),
            patch.object(server, "_domain_xml", return_value=domain),
            patch.object(server, "_managed_disk_path", side_effect=RuntimeError("outside")),
        ):
            with self.assertRaisesRegex(RuntimeError, "outside"):
                server.disk_detach("vdb")


class DiskDeletionTests(unittest.TestCase):
    def test_delete_refuses_attached_disks_and_snapshot_references(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state"
            disks = state / "disks"
            snapshots = state / "snapshots"
            disks.mkdir(parents=True)
            snapshots.mkdir()
            disk = disks / "scratch.qcow2"
            disk.touch()
            with (
                patch.object(server, "STATE", state),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "SNAPSHOTS_DIR", snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vdb", disk)]),
            ):
                with self.assertRaisesRegex(RuntimeError, "Desanexe o disco"):
                    server.disk_delete("scratch")
            self.assertTrue(disk.exists())

            (snapshots / "keep-me").mkdir()
            (snapshots / "keep-me" / "snapshot.json").write_text(
                json.dumps({"disks": [{"source": "disks/scratch.qcow2"}]})
            )
            with (
                patch.object(server, "STATE", state),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "SNAPSHOTS_DIR", snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[]),
            ):
                with self.assertRaisesRegex(RuntimeError, "snapshot keep-me"):
                    server.disk_delete("scratch")
            self.assertTrue(disk.exists())

    def test_delete_removes_only_an_unattached_disk_without_snapshot_references(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state"
            disks = state / "disks"
            snapshots = state / "snapshots"
            disks.mkdir(parents=True)
            snapshots.mkdir()
            disk = disks / "scratch.qcow2"
            disk.touch()
            with (
                patch.object(server, "STATE", state),
                patch.object(server, "DISKS_DIR", disks),
                patch.object(server, "SNAPSHOTS_DIR", snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[]),
            ):
                result = server.disk_delete("scratch")
            self.assertEqual(result, {"status": "deleted", "name": "scratch"})
            self.assertFalse(disk.exists())


class SnapshotTests(unittest.TestCase):
    @contextmanager
    def patched_layout(self, state, vm, disks, snapshots):
        with (
            patch.object(server, "STATE", state),
            patch.object(server, "VM_DIR", vm),
            patch.object(server, "DISKS_DIR", disks),
            patch.object(server, "SNAPSHOTS_DIR", snapshots),
        ):
            yield

    def make_layout(self, root):
        state = root / "state"
        vm = state / "vm"
        disks = state / "disks"
        snapshots = state / "snapshots"
        for path in (vm, disks, snapshots):
            path.mkdir(parents=True, exist_ok=True)
        return state, vm, disks, snapshots

    def test_snapshot_create_copies_attached_disks_and_records_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            source = vm / "system.qcow2"
            source.touch()

            def copy_disk(*args, **_kwargs):
                Path(args[-1]).write_bytes(b"snapshot copy")

            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vda", source)]),
                patch.object(server, "_virtual_bytes", return_value=123),
                patch.object(server, "_enforce_capacity") as capacity,
                patch.object(server, "_qemu_img", side_effect=copy_disk) as qemu_img,
            ):
                result = server._snapshot_create("baseline", "before edits")

            metadata = json.loads((snapshots / "baseline" / "snapshot.json").read_text())
            self.assertEqual(result, metadata)
            self.assertEqual(metadata["description"], "before edits")
            self.assertEqual(metadata["disks"][0]["target"], "vda")
            self.assertEqual(metadata["disks"][0]["source"], "vm/system.qcow2")
            self.assertEqual((snapshots / "baseline" / "vda.qcow2").read_bytes(), b"snapshot copy")
            self.assertEqual(qemu_img.call_count, 1)
            capacity.assert_called_once()

    def test_snapshot_create_removes_partial_files_after_conversion_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            source = vm / "system.qcow2"
            source.touch()

            def partial_failure(*args, **_kwargs):
                Path(args[-1]).write_text("partial")
                raise RuntimeError("conversion failed")

            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vda", source)]),
                patch.object(server, "_virtual_bytes", return_value=100),
                patch.object(server, "_enforce_capacity"),
                patch.object(server, "_qemu_img", side_effect=partial_failure),
            ):
                with self.assertRaisesRegex(RuntimeError, "conversion failed"):
                    server._snapshot_create("broken")
            self.assertFalse((snapshots / "broken").exists())

    def test_snapshot_create_requires_offline_vm_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off", side_effect=RuntimeError("VM running")),
                patch.object(server, "_attached_disks") as attached,
            ):
                with self.assertRaisesRegex(RuntimeError, "VM running"):
                    server._snapshot_create("baseline")
            attached.assert_not_called()

            (snapshots / "baseline").mkdir()
            with self.patched_layout(state, vm, disks, snapshots), patch.object(server, "_require_off"):
                with self.assertRaisesRegex(RuntimeError, "Já existe"):
                    server._snapshot_create("baseline")

    def test_snapshot_restore_rejects_copy_paths_outside_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            target = vm / "system.qcow2"
            target.touch()
            folder = snapshots / "baseline"
            folder.mkdir()
            (folder / "snapshot.json").write_text(
                json.dumps({"disks": [{"target": "vda", "copy": "../outside.qcow2"}]})
            )
            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vda", target)]),
                patch.object(server, "_qemu_img") as qemu_img,
            ):
                with self.assertRaisesRegex(RuntimeError, "ausente ou inválido"):
                    server.snapshot_restore("baseline")
            qemu_img.assert_not_called()
            self.assertEqual(target.read_bytes(), b"")

    def test_snapshot_restore_restores_disk_and_preserves_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            target = vm / "system.qcow2"
            target.write_text("current disk")
            folder = snapshots / "baseline"
            folder.mkdir()
            copy = folder / "vda.qcow2"
            copy.write_text("saved disk")
            (folder / "snapshot.json").write_text(
                json.dumps({"disks": [{"target": "vda", "copy": "vda.qcow2"}]})
            )

            def restore_copy(*args, **_kwargs):
                Path(args[-1]).write_text("restored disk")

            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vda", target)]),
                patch.object(server, "_qemu_img", side_effect=restore_copy),
            ):
                result = server.snapshot_restore("baseline")
            self.assertEqual(result["status"], "restored")
            self.assertEqual(target.read_text(), "restored disk")
            self.assertTrue(copy.exists())

    def test_snapshot_restore_refuses_different_attached_disk_layout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            folder = snapshots / "baseline"
            folder.mkdir()
            (folder / "snapshot.json").write_text(
                json.dumps({"disks": [{"target": "vda", "copy": "vda.qcow2"}]})
            )
            current = [("vda", Path("/vm/root.qcow2")), ("vdb", Path("/vm/data.qcow2"))]
            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=current),
                patch.object(server, "_qemu_img") as qemu_img,
            ):
                with self.assertRaisesRegex(RuntimeError, "diferem do snapshot"):
                    server.snapshot_restore("baseline")
            qemu_img.assert_not_called()

    def test_snapshot_restore_cleans_staged_files_if_any_conversion_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            disk_a, disk_b = vm / "a.qcow2", disks / "b.qcow2"
            disk_a.write_text("original a")
            disk_b.write_text("original b")
            folder = snapshots / "baseline"
            folder.mkdir()
            (folder / "vda.qcow2").write_text("snapshot a")
            (folder / "vdb.qcow2").write_text("snapshot b")
            (folder / "snapshot.json").write_text(
                json.dumps({"disks": [
                    {"target": "vda", "copy": "vda.qcow2"},
                    {"target": "vdb", "copy": "vdb.qcow2"},
                ]})
            )
            calls = 0

            def fail_second_copy(*args, **_kwargs):
                nonlocal calls
                calls += 1
                Path(args[-1]).write_text("partial restored")
                if calls == 2:
                    raise RuntimeError("second conversion failed")

            with (
                self.patched_layout(state, vm, disks, snapshots),
                patch.object(server, "_require_off"),
                patch.object(server, "_attached_disks", return_value=[("vda", disk_a), ("vdb", disk_b)]),
                patch.object(server, "_qemu_img", side_effect=fail_second_copy),
            ):
                with self.assertRaisesRegex(RuntimeError, "second conversion failed"):
                    server.snapshot_restore("baseline")

            self.assertEqual(disk_a.read_text(), "original a")
            self.assertEqual(disk_b.read_text(), "original b")
            self.assertEqual(list(vm.glob("*.restore-*")), [])
            self.assertEqual(list(disks.glob("*.restore-*")), [])

    def test_snapshot_delete_is_idempotent_for_missing_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, vm, disks, snapshots = self.make_layout(root)
            with self.patched_layout(state, vm, disks, snapshots), patch.object(server, "_require_off"):
                result = server.snapshot_delete("missing")
            self.assertEqual(result, {"status": "not-found", "snapshot": "missing"})


if __name__ == "__main__":
    unittest.main()
