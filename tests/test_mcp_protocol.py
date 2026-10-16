import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import anyio
from mcp.client.session import ClientSession
from mcp.shared.message import SessionMessage
import mcp.server.mcpserver.server as sdk_mcpserver

import server


class MCPProtocolIntegrationTests(unittest.TestCase):
    def test_initialize_and_list_tools_return_the_public_contract(self):
        expected_tools = {
            "lab_status",
            "lab_provision",
            "lab_start",
            "lab_shutdown",
            "lab_force_stop",
            "guest_exec",
            "disk_create",
            "disk_attach",
            "disk_detach",
            "disk_delete",
            "snapshot_create",
            "snapshot_list",
            "snapshot_restore",
            "snapshot_delete",
            "iso_attach",
            "iso_eject",
            "guest_upload",
            "guest_download",
        }

        async def protocol_round_trip():
            client_send, server_receive = anyio.create_memory_object_stream[SessionMessage](0)
            server_send, client_receive = anyio.create_memory_object_stream[SessionMessage](0)
            @asynccontextmanager
            async def in_memory_stdio():
                yield server_receive, server_send

            with patch.object(sdk_mcpserver, "stdio_server", in_memory_stdio):
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(server.MCP.run_stdio_async)
                    async with ClientSession(client_receive, client_send) as session:
                        initialized = await session.initialize()
                        listed = await session.list_tools()
                    task_group.cancel_scope.cancel()
            return initialized, listed

        async def bounded_round_trip():
            with anyio.fail_after(20):
                return await protocol_round_trip()

        initialized, listed = anyio.run(bounded_round_trip)
        tools = {tool.name: tool for tool in listed.tools}
        self.assertEqual(initialized.server_info.name, "qemu-lab")
        self.assertEqual(set(tools), expected_tools)

        guest_exec_schema = tools["guest_exec"].input_schema
        self.assertIn("command", guest_exec_schema["properties"])
        self.assertIn("command", guest_exec_schema["required"])
        self.assertIn("timeout_seconds", guest_exec_schema["properties"])


if __name__ == "__main__":
    unittest.main()
