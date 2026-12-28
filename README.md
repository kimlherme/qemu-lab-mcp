# QEMU Lab MCP 1.0.0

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

## Rust server

The default binary uses RMCP over stdio, native libvirt, russh and SFTP.
It creates private directories on startup. Provisioning and boot require explicit calls.
The original Python 0.1.0 server remains the compatibility reference and rollback option.

Use a private absolute lab path without symlink components. The server sets its session runtime to
`$QEMU_LAB_HOME/runtime`. The first loopback SSH connection pins the guest host key. A changed key
fails closed. The optional `guest_exec.output_limit_bytes` argument accepts 1 through 2097152 per
stream. A timeout does not guarantee termination of the guest process. Commands are never replayed.

Mutations take a nonblocking per-lab file lock. Transfers have a separate exclusive reservation
across processes. Status remains available during a transfer. Concurrent incompatible requests can
return a busy error. After an interrupted restore or update, keep the VM off. The next Rust mutation
recovers the entire set before proceeding. A pending `transaction.json` blocks a safe rollback to Python.
Do not use an external VM launcher during maintenance, run multiple writers, or manually remove the journal.
Disk snapshots are independent of the base image. They do not include firmware NVRAM or SSH state.
Explicit image updates preserve the prior base cache and create a pre-update disk snapshot.

## Requirements

The host needs:

- Linux with KVM available to the user running the server.
- libvirt and QEMU, including `qemu-img`, and `qemu-system-x86_64`.
- A working `qemu:///session` connection and OVMF firmware.
- `passt` available in the server process's `PATH`.
- `ssh-keygen` and either `cloud-localds` or `xorriso`.
- Rust 1.91.1 and libvirt development files on the build machine.
- The Python fallback and integration tests use Python 3.11+, uv and virsh.

Exact package names vary by Linux distribution. The server can use a local `bin/passt` executable when present; otherwise it looks for `passt` on `PATH`.

## Install and run

```sh
git clone https://github.com/kimlherme/qemu-lab-mcp.git
cd qemu-lab-mcp
cargo build --release --locked --bin qemu-lab-mcp
./target/release/qemu-lab-mcp
```

The server communicates over stdio and is intended to be launched by an MCP client. For Codex, add a server entry to the MCP configuration, preserving any existing configuration:

```toml
[mcp_servers.qemu-lab]
command = "/absolute/path/to/qemu-lab-mcp/target/release/qemu-lab-mcp"
args = []
tool_timeout_sec = 3600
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

Run the full build on a dedicated Debian trixie amd64 host with Rust, uv, ssh-keygen and
pkg-config. The private apt tree stays under the build account's cache. The benchmark needs
loopback port 2222 and temporary space for synthetic images. Never run it on a live lab.

```sh
scripts/remote-deps.sh
scripts/remote-check.sh
```

The `test-driver` and `kvm-smoke` features are for isolated tests only. Never install either variant
as the production MCP. The latter uses domain `ubuntu-lab-rc-smoke` and port 32222.
The script `scripts/kvm-smoke.py` requires a separate, empty libvirt session, real KVM and network access.

For rollback, stop the Rust writer after journal recovery, restore the original command
`.venv/bin/python` with the absolute path to `server.py` as its argument, and reload the client.
Keep the previous environment and timeouts. Verify the 18 tools and run only `lab_status` first.

The Python unit suite runs without KVM, libvirt, SSH, or internet access:

```sh
uv run python -m unittest discover -s tests -v
```

Coverage includes safety and path validation, storage and transfer limits, VM lifecycle behavior, mocked provisioning, disks, snapshots, ISO operations, file transfers, and MCP initialize/tool-list handling over in-memory stdio streams.

## License

This repository does not yet declare a license for the QEMU Lab MCP code. The upstream `passt` project is licensed separately; see its upstream project for its license and source. Do not assume that the absence of a repository license grants permission to reuse the QEMU Lab MCP code.
