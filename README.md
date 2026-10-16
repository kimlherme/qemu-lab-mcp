# QEMU Lab MCP

A local, unprivileged [Model Context Protocol](https://modelcontextprotocol.io/) server for provisioning and controlling one fixed Ubuntu virtual machine through libvirt's `qemu:///session` connection.

The lab profile is fixed at 2 vCPUs, up to 2,560 MiB of RAM, a 16 GiB Ubuntu system disk, and a 16 GiB data disk. The VM is not configured to start automatically with the host. It uses libvirt's `passt` user-mode networking, and SSH is forwarded only to `127.0.0.1` on the host.

## Features

- Idempotent provisioning from the official Ubuntu Minimal cloud image, with SHA-256 verification.
- VM status, start, graceful shutdown, and force-stop operations.
- Guest command execution over SSH as the `lab` user (`sudo -n` is available inside the guest).
- Create, attach, detach, and delete virtual disks within the lab storage directory.
- Manual snapshots and restore operations while the VM is stopped.
- Attach and eject ISO images from the lab imports directory.
- Upload and download files through dedicated `imports/` and `exports/` directories.
- A conservative 64 GiB virtual-storage budget. Snapshots count by the full virtual size of the disk they copy.

The MCP server does not expose arbitrary host command execution, host block devices, or arbitrary host paths. Destructive snapshot restore and delete operations run directly without a second confirmation.

## Requirements

The host needs:

- Linux with KVM available to the user running the server.
- libvirt and QEMU, including `virsh`, `qemu-img`, and `qemu-system-x86_64`.
- A working `qemu:///session` connection and OVMF firmware.
- `passt` available in the server process's `PATH`.
- `ssh-keygen` and either `cloud-localds` or `xorriso`.
- Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

Exact package names vary by Linux distribution. The server can use a local `bin/passt` executable when present; otherwise it looks for `passt` on `PATH`.

## Install and run

```sh
git clone https://github.com/<OWNER>/qemu-lab-mcp.git
cd qemu-lab-mcp
uv sync --frozen
uv run python server.py
```

The server communicates over stdio and is intended to be launched by an MCP client. For Codex, add a server entry to the MCP configuration, preserving any existing configuration:

```toml
[mcp_servers.qemu-lab]
command = "uv"
args = ["--directory", "/absolute/path/to/qemu-lab-mcp", "run", "python", "server.py"]
```

Restart or reload the MCP client after changing its configuration. The first `lab_provision` call downloads the Ubuntu Minimal image, verifies it against the official release checksums, and creates the VM. Requesting an image update is explicit; the existing disks are preserved before the base image is changed.

## Tools

| Area | Tools |
| --- | --- |
| VM lifecycle | `lab_status`, `lab_provision`, `lab_start`, `lab_shutdown`, `lab_force_stop` |
| Guest and transfers | `guest_exec`, `guest_upload`, `guest_download` |
| Virtual disks | `disk_create`, `disk_attach`, `disk_detach`, `disk_delete` |
| Snapshots | `snapshot_create`, `snapshot_list`, `snapshot_restore`, `snapshot_delete` |
| ISO media | `iso_attach`, `iso_eject` |

`guest_exec` runs commands inside the Ubuntu guest as `lab`; it does not run commands on the host. Uploads and ISO files must be placed under the lab's `imports/` directory. Downloads are written under `exports/`. Individual transfers are limited to 8 GiB, with a combined transfer-storage limit of 16 GiB.

Snapshots are full qcow2 copies and require the VM to be stopped. They remain until explicitly deleted. Restoring a snapshot preserves the snapshot itself. Stopping the VM does not delete or restore disks.

## Lab data

By default, VM state is stored under `~/.local/share/qemu-lab/`, including disks, snapshots, SSH keys, image cache, and import/export files. Set `QEMU_LAB_HOME` to use a different absolute path. Keep this directory private; it contains the SSH private key used by the MCP server.

## Tests

The unit suite runs without KVM, libvirt, SSH, or internet access:

```sh
uv run python -m unittest discover -s tests -v
```

Coverage includes safety and path validation, storage and transfer limits, VM lifecycle behavior, mocked provisioning, disks, snapshots, ISO operations, file transfers, and MCP initialize/tool-list handling over in-memory stdio streams.

## License

This repository does not yet declare a license for the QEMU Lab MCP code. The upstream `passt` project is licensed separately; see its upstream project for its license and source. Do not assume that the absence of a repository license grants permission to reuse the QEMU Lab MCP code.
