import unittest
from unittest.mock import Mock, patch

import server


class DomainTemplateTests(unittest.TestCase):
    def test_domain_profile_uses_fixed_resources_and_loopback_only_ssh_forward(self):
        domain = server._domain_template()
        devices = domain.find("devices")
        self.assertIsNotNone(devices)
        self.assertEqual(domain.findtext("name"), server.VM_NAME)
        self.assertEqual(domain.findtext("memory"), str(server.MAX_MEMORY_MIB))
        self.assertEqual(domain.find("memory").get("unit"), "MiB")
        self.assertEqual(domain.findtext("currentMemory"), str(server.MAX_MEMORY_MIB))
        self.assertEqual(domain.findtext("vcpu"), str(server.VCPU_COUNT))
        self.assertEqual(domain.find("os/type").get("arch"), "x86_64")
        self.assertEqual(domain.find("os/type").get("machine"), "q35")

        interface = devices.find("interface[@type='user']")
        self.assertIsNotNone(interface)
        self.assertEqual(interface.find("backend").get("type"), "passt")
        self.assertEqual(interface.find("mac").get("address"), server.LAB_MAC)
        forward = interface.find("portForward")
        self.assertEqual(forward.get("address"), "127.0.0.1")
        self.assertEqual(forward.get("proto"), "tcp")
        self.assertEqual(forward.find("range").get("start"), str(server.SSH_PORT))
        self.assertEqual(forward.find("range").get("to"), "22")

    def test_template_separates_seed_disk_from_user_cdrom(self):
        with patch.object(server, "SEED_ISO", server.Path("/tmp/lab-seed.iso")):
            domain = server._domain_template()
        devices = domain.find("devices")
        seed = next(
            item
            for item in devices.findall("disk")
            if item.find("source") is not None
            and item.find("source").get("file") == "/tmp/lab-seed.iso"
        )
        cdrom = devices.find("disk[@device='cdrom']")
        self.assertEqual(seed.find("driver").get("type"), "raw")
        self.assertIsNotNone(seed.find("readonly"))
        self.assertEqual(seed.find("target").get("dev"), "vdc")
        self.assertEqual(cdrom.find("target").get("dev"), "sdb")
        self.assertIsNone(cdrom.find("source"))


class LifecycleTests(unittest.TestCase):
    def test_start_of_running_domain_waits_for_ssh_when_requested(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", return_value="running"),
            patch.object(server, "_ssh_ready") as ssh_ready,
            patch.object(server, "_virsh") as virsh,
        ):
            result = server.lab_start()
        self.assertEqual(result, {"status": "already-running", "state": "running", "ssh_ready": True})
        ssh_ready.assert_called_once_with(180)
        virsh.assert_not_called()

    def test_start_of_off_domain_starts_libvirt_then_checks_ssh(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", return_value="shut off"),
            patch.object(server, "_virsh") as virsh,
            patch.object(server, "_ssh_ready") as ssh_ready,
        ):
            result = server.lab_start()
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["ssh"], f"{server.SSH_HOST}:{server.SSH_PORT}")
        virsh.assert_called_once_with("start", server.VM_NAME, timeout=120)
        ssh_ready.assert_called_once_with(180)

    def test_start_can_skip_ssh_wait_for_machine_readable_control(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", return_value="shut off"),
            patch.object(server, "_virsh"),
            patch.object(server, "_ssh_ready") as ssh_ready,
        ):
            result = server.lab_start(wait_for_ssh=False)
        self.assertFalse(result["ssh_ready"])
        ssh_ready.assert_not_called()

    def test_shutdown_returns_already_off_without_sending_acpi(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", return_value="shutoff"),
            patch.object(server, "_virsh") as virsh,
        ):
            self.assertEqual(server.lab_shutdown(), {"status": "already-off"})
        virsh.assert_not_called()

    def test_shutdown_uses_acpi_and_reports_guest_poweroff(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", side_effect=["running", "shut off"]),
            patch.object(server, "_virsh") as virsh,
        ):
            result = server.lab_shutdown()
        self.assertEqual(result, {"status": "shutoff", "method": "acpi"})
        virsh.assert_called_once_with("shutdown", server.VM_NAME, timeout=30)

    def test_shutdown_bounds_timeout_and_reports_a_vm_that_stays_running(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_domain_state", return_value="running"),
            patch.object(server, "_virsh"),
            patch.object(server.time, "monotonic", side_effect=[0, 1]),
        ):
            result = server.lab_shutdown(timeout_seconds=0)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["state"], "running")

    def test_force_stop_cuts_power_only_when_running(self):
        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_is_running", return_value=False),
            patch.object(server, "_virsh") as virsh,
        ):
            self.assertEqual(server.lab_force_stop(), {"status": "already-off"})
        virsh.assert_not_called()

        with (
            patch.object(server, "_require_provisioned"),
            patch.object(server, "_is_running", return_value=True),
            patch.object(server, "_virsh") as virsh,
        ):
            result = server.lab_force_stop()
        self.assertEqual(result["status"], "stopped")
        self.assertIn("warning", result)
        virsh.assert_called_once_with("destroy", server.VM_NAME, timeout=30)


class FakeChannel:
    def __init__(self, stdout_chunks=(), stderr_chunks=(), exit_code=0, complete=True):
        self.stdout_chunks = list(stdout_chunks)
        self.stderr_chunks = list(stderr_chunks)
        self.exit_code = exit_code
        self.complete = complete
        self.command = None
        self.closed = False
        self.timeout = None

    def settimeout(self, timeout):
        self.timeout = timeout

    def exec_command(self, command):
        self.command = command

    def recv_ready(self):
        return bool(self.stdout_chunks)

    def recv_stderr_ready(self):
        return bool(self.stderr_chunks)

    def recv(self, _size):
        return self.stdout_chunks.pop(0)

    def recv_stderr(self, _size):
        return self.stderr_chunks.pop(0)

    def exit_status_ready(self):
        return self.complete and not self.stdout_chunks and not self.stderr_chunks

    def recv_exit_status(self):
        return self.exit_code

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, channel):
        self.channel = channel
        self.closed = False
        self.transport = Mock()
        self.transport.open_session.return_value = channel

    def get_transport(self):
        return self.transport

    def close(self):
        self.closed = True


class GuestExecutionTests(unittest.TestCase):
    def test_command_validation_happens_before_any_vm_or_ssh_access(self):
        invalid = ("", "   ", "x\x00y", "x" * 100_001)
        with patch.object(server, "_is_running") as is_running, patch.object(server, "_ssh_client") as ssh:
            for command in invalid:
                with self.subTest(length=len(command)), self.assertRaises(ValueError):
                    server.guest_exec(command)
        is_running.assert_not_called()
        ssh.assert_not_called()

    def test_command_is_refused_when_vm_is_off(self):
        with patch.object(server, "_is_running", return_value=False), patch.object(server, "_ssh_client") as ssh:
            with self.assertRaisesRegex(RuntimeError, "precisa estar ligada"):
                server.guest_exec("id")
        ssh.assert_not_called()

    def test_returns_guest_exit_code_stdout_and_stderr_and_closes_ssh(self):
        channel = FakeChannel([b"guest output\n"], [b"guest warning\n"], exit_code=7)
        client = FakeClient(channel)
        with patch.object(server, "_is_running", return_value=True), patch.object(server, "_ssh_client", return_value=client):
            result = server.guest_exec("printf guest", timeout_seconds=15)
        self.assertEqual(result["exit_code"], 7)
        self.assertEqual(result["stdout"], "guest output\n")
        self.assertEqual(result["stderr"], "guest warning\n")
        self.assertFalse(result["timed_out"])
        self.assertFalse(result["stdout_truncated"])
        self.assertEqual(channel.command, "printf guest")
        self.assertEqual(channel.timeout, 0.2)
        client.transport.open_session.assert_called_once_with(timeout=10)
        self.assertTrue(channel.closed)
        self.assertTrue(client.closed)

    def test_exact_output_limit_is_not_misreported_as_truncated(self):
        limit = 2 * 1024 * 1024
        channel = FakeChannel([b"x" * 32_768 for _ in range(limit // 32_768)])
        client = FakeClient(channel)
        with patch.object(server, "_is_running", return_value=True), patch.object(server, "_ssh_client", return_value=client):
            result = server.guest_exec("large output")
        self.assertEqual(len(result["stdout"].encode()), limit)
        self.assertFalse(result["stdout_truncated"])

    def test_output_over_limit_is_capped_and_marked_truncated(self):
        limit = 2 * 1024 * 1024
        channel = FakeChannel([b"x" * 32_768 for _ in range(limit // 32_768 + 1)])
        client = FakeClient(channel)
        with patch.object(server, "_is_running", return_value=True), patch.object(server, "_ssh_client", return_value=client):
            result = server.guest_exec("too much output")
        self.assertEqual(len(result["stdout"].encode()), limit)
        self.assertTrue(result["stdout_truncated"])

    def test_command_timeout_returns_partial_output_and_marks_timeout(self):
        channel = FakeChannel([b"partial"], complete=False)
        client = FakeClient(channel)
        with (
            patch.object(server, "_is_running", return_value=True),
            patch.object(server, "_ssh_client", return_value=client),
            patch.object(server.time, "monotonic", side_effect=[0, 2]),
        ):
            result = server.guest_exec("slow command", timeout_seconds=1)
        self.assertIsNone(result["exit_code"])
        self.assertEqual(result["stdout"], "partial")
        self.assertTrue(result["timed_out"])
        self.assertTrue(channel.closed)
        self.assertTrue(client.closed)


if __name__ == "__main__":
    unittest.main()
