#!/usr/bin/env python3
"""MCP server for one fixed, unprivileged qemu:///session laboratory VM."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import paramiko
from mcp.server.mcpserver import MCPServer

logging.getLogger("paramiko").setLevel(logging.CRITICAL)


VM_NAME = "ubuntu-lab"
LIBVIRT_URI = "qemu:///session"
GIB = 1024**3
MAX_VIRTUAL_BYTES = 64 * GIB
MAX_MEMORY_MIB = 2560
VCPU_COUNT = 2
OS_DISK_GIB = 16
DATA_DISK_GIB = 16
SSH_HOST = "127.0.0.1"
SSH_PORT = 2222
GUEST_USER = "lab"
LAB_MAC = "52:54:00:51:4d:43"
IMPORT_LIMIT_BYTES = 8 * GIB
TRANSFER_TOTAL_LIMIT_BYTES = 16 * GIB
RELEASE_URL = "https://cloud-images.ubuntu.com/minimal/releases/resolute/release/"
IMAGE_FILENAME = "ubuntu-26.04-minimal-cloudimg-amd64.img"
CHECKSUM_FILENAME = "SHA256SUMS"
MCP = MCPServer("qemu-lab")

HOME = Path.home()
CODE_DIR = Path(__file__).resolve().parent
PASST_BIN = CODE_DIR / "bin" / "passt"
STATE = Path(os.environ.get("QEMU_LAB_HOME", HOME / ".local/share/qemu-lab")).expanduser()
if not STATE.is_absolute():
    STATE = (HOME / STATE).resolve()
else:
    STATE = STATE.resolve()
RUNTIME = STATE / "runtime"
BASE_DIR = STATE / "images"
VM_DIR = STATE / "vm"
DISKS_DIR = STATE / "disks"
SNAPSHOTS_DIR = STATE / "snapshots"
IMPORTS_DIR = STATE / "imports"
EXPORTS_DIR = STATE / "exports"
SSH_DIR = STATE / "ssh"
KEY_PATH = SSH_DIR / "id_ed25519"
KNOWN_HOSTS = SSH_DIR / "known_hosts"
ROOT_DISK = VM_DIR / "system.qcow2"
SEED_ISO = VM_DIR / "cloud-init.iso"
METADATA_FILE = STATE / "lab.json"

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_TRANSFER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _ensure_dirs() -> None:
    for path in (
        STATE,
        RUNTIME,
        BASE_DIR,
        VM_DIR,
        DISKS_DIR,
        SNAPSHOTS_DIR,
        IMPORTS_DIR,
        EXPORTS_DIR,
        SSH_DIR,
        STATE / "tmp",
    ):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.chmod(0o700)
        except OSError:
            pass


def _host_env() -> dict[str, str]:
    _ensure_dirs()
    env = os.environ.copy()
    # libvirt's session daemon normally creates its runtime under /run/user/$UID.
    # The MCP stays within its own user-owned runtime directory instead.
    env["XDG_RUNTIME_DIR"] = str(RUNTIME)
    env["PATH"] = f"{CODE_DIR / 'bin'}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["LC_ALL"] = "C"
    return env


def _which(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Dependência ausente no host: {name}")
    return found


def _run(
    argv: list[str],
    *,
    timeout: int = 120,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    if not argv:
        raise ValueError("Comando vazio")
    try:
        result = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=_host_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Comando não encontrado: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Comando excedeu {timeout}s: {Path(argv[0]).name}") from exc
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        raise RuntimeError(f"{Path(argv[0]).name} falhou ({result.returncode}): {detail}")
    return result


def _virsh(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    _which("virsh")
    result = _run([_which("virsh"), "-c", LIBVIRT_URI, *args], timeout=timeout, check=check)
    if not check and result.returncode and "runtime directory" in (result.stderr + result.stdout).lower():
        raise RuntimeError(
            "libvirt de sessão não iniciou no runtime do laboratório. "
            "Verifique se a sessão permite processos libvirt não privilegiados."
        )
    return result


def _qemu_img(*args: str, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    return _run([_which("qemu-img"), *args], timeout=timeout)


def _ensure_connection() -> None:
    _virsh("uri", timeout=20)


def _check_host_prerequisites() -> None:
    missing = []
    for name in ("virsh", "qemu-img", "qemu-system-x86_64", "ssh-keygen"):
        if not shutil.which(name):
            missing.append(name)
    if not Path("/dev/kvm").exists() or not os.access("/dev/kvm", os.R_OK | os.W_OK):
        missing.append("/dev/kvm acessível (leitura/gravação)")
    if not (PASST_BIN.is_file() and os.access(PASST_BIN, os.X_OK)) and not shutil.which("passt"):
        missing.append("passt")
    if not shutil.which("cloud-localds") and not shutil.which("xorriso"):
        missing.append("cloud-localds ou xorriso")
    if missing:
        raise RuntimeError("Pré-requisitos de provisionamento ausentes: " + ", ".join(missing))
    _ensure_connection()


def _domain_exists() -> bool:
    result = _virsh("dominfo", VM_NAME, timeout=20, check=False)
    if result.returncode == 0:
        return True
    detail = (result.stderr + result.stdout).lower()
    if "failed to connect" in detail or "runtime directory" in detail or "failed to get domain" not in detail:
        # Probe separately: a libvirt connection error must not look like an absent VM.
        _ensure_connection()
    return False


def _domain_xml() -> ET.Element:
    raw = _virsh("dumpxml", VM_NAME, timeout=30).stdout
    return ET.fromstring(raw)


def _write_domain_xml(root: ET.Element) -> None:
    _ensure_dirs()
    xml_path = STATE / "tmp" / f"domain-{os.getpid()}.xml"
    ET.indent(root, space="  ")
    xml_path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    try:
        _virsh("define", str(xml_path), timeout=30)
    finally:
        xml_path.unlink(missing_ok=True)


def _domain_state() -> str:
    if not _domain_exists():
        return "not-provisioned"
    return _virsh("domstate", VM_NAME, timeout=20).stdout.strip().lower()


def _is_running() -> bool:
    return _domain_state() in {"running", "blocked", "paused", "in shutdown", "pmsuspended"}


def _require_provisioned() -> None:
    _ensure_connection()
    if not _domain_exists():
        raise RuntimeError("A VM ainda não foi provisionada. Execute lab_provision primeiro.")


def _require_off() -> None:
    _require_provisioned()
    state = _domain_state()
    if state not in {"shut off", "shutoff", "not-provisioned"}:
        raise RuntimeError(f"Esta operação exige a VM desligada; estado atual: {state}.")


def _load_meta() -> dict[str, Any]:
    if not METADATA_FILE.exists():
        return {}
    try:
        meta = json.loads(METADATA_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("O arquivo de estado do laboratório está inválido.") from exc
    if not isinstance(meta, dict):
        raise RuntimeError("O arquivo de estado do laboratório está inválido.")
    return meta


def _save_meta(meta: dict[str, Any]) -> None:
    temp = METADATA_FILE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.chmod(0o600)
    os.replace(temp, METADATA_FILE)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _qemu_info(path: Path) -> dict[str, Any]:
    result = _qemu_img("info", "--output=json", str(path), timeout=60)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"qemu-img retornou metadados inválidos para {path.name}.") from exc


def _virtual_bytes(path: Path) -> int:
    return int(_qemu_info(path)["virtual-size"])


def _managed_qcow_files() -> list[Path]:
    candidates: list[Path] = []
    # The downloaded Ubuntu template is not a VM disk or snapshot.
    for folder in (VM_DIR, DISKS_DIR, SNAPSHOTS_DIR):
        if folder.exists():
            candidates.extend(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in {".qcow2", ".img"})
    return candidates


def _accounted_bytes(extra: list[tuple[Path, int]] | None = None) -> int:
    total = 0
    for path in _managed_qcow_files():
        try:
            total += _virtual_bytes(path)
        except RuntimeError:
            # Never silently ignore an unrecognized managed disk image.
            raise RuntimeError(f"Não foi possível contabilizar a imagem {path}.")
    for _, size in extra or []:
        total += size
    return total


def _enforce_capacity(extra: list[tuple[Path, int]] | None = None, remove: list[Path] | None = None) -> None:
    total = _accounted_bytes(extra)
    for path in remove or []:
        if path.exists():
            total -= _virtual_bytes(path)
    if total > MAX_VIRTUAL_BYTES:
        raise RuntimeError(
            f"Operação excederia o teto de 64 GiB de capacidade virtual: "
            f"{total / GIB:.2f} GiB contabilizados."
        )


def _release_paths() -> tuple[str, str]:
    root = RELEASE_URL
    return root + CHECKSUM_FILENAME, root + IMAGE_FILENAME


def _download(url: str, destination: Path, max_bytes: int) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "qemu-lab-mcp/0.1"})
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(destination.name + f".part-{os.getpid()}")
    temp.unlink(missing_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=30) as response, temp.open("wb") as stream:
            final_host = urllib.parse.urlparse(response.geturl()).hostname
            if final_host != "cloud-images.ubuntu.com":
                raise RuntimeError("A URL do download saiu do domínio oficial de imagens Ubuntu.")
            length = response.headers.get("Content-Length")
            if length and int(length) > max_bytes:
                raise RuntimeError("Arquivo remoto excede o limite de download esperado.")
            count = 0
            for block in iter(lambda: response.read(1024 * 1024), b""):
                count += len(block)
                if count > max_bytes:
                    raise RuntimeError("Arquivo remoto excedeu o limite de download esperado.")
                stream.write(block)
        os.replace(temp, destination)
        return response.headers.get("Last-Modified", "")
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def _fetch_image() -> tuple[Path, str, str, str]:
    checksum_url, image_url = _release_paths()
    with urllib.request.urlopen(checksum_url, timeout=30) as response:
        final_host = urllib.parse.urlparse(response.geturl()).hostname
        if final_host != "cloud-images.ubuntu.com":
            raise RuntimeError("O checksum não veio do domínio oficial de imagens Ubuntu.")
        checksum_text = response.read(1024 * 1024).decode("utf-8", errors="strict")
        checksum_modified = response.headers.get("Last-Modified", "")
    expected: str | None = None
    for line in checksum_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and Path(parts[-1].lstrip("*" )).name == IMAGE_FILENAME:
            expected = parts[0].lower()
            break
    if not expected or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError(f"{IMAGE_FILENAME} não foi encontrado no arquivo oficial SHA256SUMS.")
    image_path = BASE_DIR / f"ubuntu-{expected}.img"
    downloaded = False
    if image_path.exists():
        actual = _file_sha256(image_path)
        if actual != expected:
            raise RuntimeError("A imagem Ubuntu já armazenada não corresponde ao SHA256 oficial.")
        modified = checksum_modified
    else:
        modified = _download(image_url, image_path, 3 * GIB)
        downloaded = True
        actual = _file_sha256(image_path)
        if actual != expected:
            image_path.unlink(missing_ok=True)
            raise RuntimeError("SHA256 da imagem Ubuntu não confere; download descartado.")
    try:
        info = _qemu_info(image_path)
    except Exception:
        if downloaded:
            image_path.unlink(missing_ok=True)
        raise
    if info.get("format") != "qcow2":
        image_path.unlink(missing_ok=True)
        raise RuntimeError("A imagem oficial baixada não está em formato qcow2.")
    return image_path, expected, modified or checksum_modified, str(info.get("virtual-size", ""))


def _make_ssh_key() -> None:
    _ensure_dirs()
    if KEY_PATH.exists():
        if KEY_PATH.stat().st_mode & 0o077:
            KEY_PATH.chmod(0o600)
        if not KEY_PATH.with_suffix(".pub").exists():
            pub = _run([_which("ssh-keygen"), "-y", "-f", str(KEY_PATH)], timeout=20).stdout.strip()
            KEY_PATH.with_suffix(".pub").write_text(pub + "\n", encoding="ascii")
        return
    _run(
        [_which("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", "qemu-lab-mcp", "-f", str(KEY_PATH)],
        timeout=20,
    )
    KEY_PATH.chmod(0o600)
    KEY_PATH.with_suffix(".pub").chmod(0o644)


def _make_cloud_init_iso() -> None:
    _ensure_dirs()
    _make_ssh_key()
    public_key = KEY_PATH.with_suffix(".pub").read_text(encoding="ascii").strip()
    if "\n" in public_key or not public_key.startswith("ssh-ed25519 "):
        raise RuntimeError("A chave SSH local não tem o formato Ed25519 esperado.")
    temp_dir = Path(tempfile.mkdtemp(prefix="cloudinit-", dir=STATE / "tmp"))
    try:
        (temp_dir / "user-data").write_text(
            "#cloud-config\n"
            "users:\n"
            "  - default\n"
            "  - name: lab\n"
            "    gecos: Laboratory User\n"
            "    primary_group: lab\n"
            "    groups: [sudo]\n"
            "    shell: /bin/bash\n"
            "    lock_passwd: true\n"
            "    sudo: ['ALL=(ALL) NOPASSWD:ALL']\n"
            f"    ssh_authorized_keys: ['{public_key}']\n"
            "ssh_pwauth: false\n"
            "disable_root: true\n"
            "package_update: true\n"
            "packages:\n"
            "  - openssh-server\n",
            encoding="utf-8",
        )
        (temp_dir / "meta-data").write_text(
            f"instance-id: qemu-lab-{VM_NAME}\nlocal-hostname: {VM_NAME}\n", encoding="utf-8"
        )
        (temp_dir / "network-config").write_text(
            "version: 2\n"
            "ethernets:\n"
            "  lab0:\n"
            "    match:\n"
            f"      macaddress: \"{LAB_MAC}\"\n"
            "    dhcp4: true\n"
            "    dhcp6: false\n",
            encoding="utf-8",
        )
        cloud_localds = shutil.which("cloud-localds")
        temp_iso = temp_dir / "cloud-init.iso"
        if cloud_localds:
            _run(
                [cloud_localds, "-v", "--network-config", str(temp_dir / "network-config"),
                 str(temp_iso), str(temp_dir / "user-data"), str(temp_dir / "meta-data")],
                timeout=60,
            )
        elif shutil.which("xorriso"):
            _run(
                [shutil.which("xorriso") or "xorriso", "-as", "mkisofs", "-output", str(temp_iso),
                 "-volid", "cidata", "-joliet", "-rock", "user-data", "meta-data", "network-config"],
                cwd=temp_dir,
                timeout=60,
            )
        else:
            raise RuntimeError("Instale cloud-image-utils (cloud-localds) ou xorriso no host.")
        os.replace(temp_iso, SEED_ISO)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _domain_template() -> ET.Element:
    domain = ET.Element("domain", {"type": "kvm"})
    ET.SubElement(domain, "name").text = VM_NAME
    ET.SubElement(domain, "memory", {"unit": "MiB"}).text = str(MAX_MEMORY_MIB)
    ET.SubElement(domain, "currentMemory", {"unit": "MiB"}).text = str(MAX_MEMORY_MIB)
    ET.SubElement(domain, "vcpu", {"placement": "static"}).text = str(VCPU_COUNT)
    sysinfo = ET.SubElement(domain, "sysinfo", {"type": "smbios"})
    system = ET.SubElement(sysinfo, "system")
    ET.SubElement(system, "entry", {"name": "serial"}).text = "ds=nocloud"
    ET.SubElement(domain, "os", {"firmware": "efi"})
    os_node = domain.find("os")
    assert os_node is not None
    ET.SubElement(os_node, "type", {"arch": "x86_64", "machine": "q35"}).text = "hvm"
    ET.SubElement(os_node, "smbios", {"mode": "sysinfo"})
    features = ET.SubElement(domain, "features")
    ET.SubElement(features, "acpi")
    ET.SubElement(features, "apic")
    ET.SubElement(domain, "cpu", {"mode": "host-model", "check": "partial"})
    ET.SubElement(domain, "clock", {"offset": "utc"})
    for event, action in (("on_poweroff", "destroy"), ("on_reboot", "restart"), ("on_crash", "destroy")):
        ET.SubElement(domain, event).text = action
    devices = ET.SubElement(domain, "devices")
    rootdisk = ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
    ET.SubElement(rootdisk, "driver", {"name": "qemu", "type": "qcow2"})
    ET.SubElement(rootdisk, "source", {"file": str(ROOT_DISK)})
    ET.SubElement(rootdisk, "target", {"dev": "vda", "bus": "virtio"})
    ET.SubElement(rootdisk, "boot", {"order": "1"})
    _append_cdrom(devices, None, "sdb")
    iface = ET.SubElement(devices, "interface", {"type": "user"})
    ET.SubElement(iface, "mac", {"address": LAB_MAC})
    ET.SubElement(iface, "backend", {"type": "passt"})
    port_forward = ET.SubElement(iface, "portForward", {"proto": "tcp", "address": "127.0.0.1"})
    ET.SubElement(port_forward, "range", {"start": str(SSH_PORT), "to": "22"})
    ET.SubElement(iface, "model", {"type": "virtio"})
    ET.SubElement(devices, "serial", {"type": "pty"}).append(ET.Element("target", {"port": "0"}))
    ET.SubElement(devices, "console", {"type": "pty"}).append(ET.Element("target", {"type": "serial", "port": "0"}))
    _set_bootstrap_config(domain)
    return domain


def _append_seed_disk(devices: ET.Element, path: Path, target: str) -> ET.Element:
    disk = ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
    ET.SubElement(disk, "driver", {"name": "qemu", "type": "raw"})
    ET.SubElement(disk, "source", {"file": str(path)})
    ET.SubElement(disk, "target", {"dev": target, "bus": "virtio"})
    ET.SubElement(disk, "readonly")
    return disk


def _set_bootstrap_config(domain: ET.Element) -> None:
    """Ensure NoCloud is selected and the seed DHCP config matches the NIC."""
    sysinfo = domain.find("sysinfo")
    if sysinfo is None:
        sysinfo = ET.Element("sysinfo", {"type": "smbios"})
        os_node = domain.find("os")
        domain.insert(list(domain).index(os_node) if os_node is not None else len(domain), sysinfo)
    else:
        sysinfo.set("type", "smbios")
    system = sysinfo.find("system")
    if system is None:
        system = ET.SubElement(sysinfo, "system")
    serial = system.find("entry[@name='serial']")
    if serial is None:
        serial = ET.SubElement(system, "entry", {"name": "serial"})
    serial.text = "ds=nocloud"

    os_node = domain.find("os")
    if os_node is not None:
        smbios = os_node.find("smbios")
        if smbios is None:
            ET.SubElement(os_node, "smbios", {"mode": "sysinfo"})
        else:
            smbios.set("mode", "sysinfo")

    devices = domain.find("devices")
    if devices is not None:
        interface = next((node for node in devices.findall("interface") if node.get("type") == "user"), None)
        if interface is not None:
            mac = interface.find("mac")
            if mac is None:
                mac = ET.SubElement(interface, "mac")
            mac.set("address", LAB_MAC)

        seed_path = SEED_ISO.resolve()
        seed_disk = next(
            (
                node for node in devices.findall("disk")
                if (source := node.find("source")) is not None
                and source.get("file")
                and Path(source.get("file", "")).resolve() == seed_path
            ),
            None,
        )
        if seed_disk is None:
            seed_disk = _append_seed_disk(devices, SEED_ISO, "vdc")
        seed_disk.set("type", "file")
        seed_disk.set("device", "disk")
        for child in list(seed_disk):
            seed_disk.remove(child)
        ET.SubElement(seed_disk, "driver", {"name": "qemu", "type": "raw"})
        ET.SubElement(seed_disk, "source", {"file": str(SEED_ISO)})
        ET.SubElement(seed_disk, "target", {"dev": "vdc", "bus": "virtio"})
        ET.SubElement(seed_disk, "readonly")


def _append_cdrom(devices: ET.Element, path: Path | None, target: str) -> ET.Element:
    disk = ET.SubElement(devices, "disk", {"type": "file", "device": "cdrom"})
    ET.SubElement(disk, "driver", {"name": "qemu", "type": "raw"})
    if path is not None:
        ET.SubElement(disk, "source", {"file": str(path)})
    ET.SubElement(disk, "target", {"dev": target, "bus": "sata"})
    ET.SubElement(disk, "readonly")
    return disk


def _managed_disk_path(path_text: str) -> Path:
    path = Path(path_text).resolve()
    roots = (VM_DIR.resolve(), DISKS_DIR.resolve())
    if not any(path == root or root in path.parents for root in roots):
        raise RuntimeError("O domínio referencia disco fora da área gerenciada pelo laboratório.")
    if path.suffix.lower() != ".qcow2" or not path.is_file():
        raise RuntimeError("O domínio referencia arquivo de disco ausente ou fora do formato esperado.")
    return path


def _attached_disks(root: ET.Element | None = None) -> list[tuple[str, Path]]:
    domain = root if root is not None else _domain_xml()
    result: list[tuple[str, Path]] = []
    devices = domain.find("devices")
    if devices is None:
        return result
    for disk in devices.findall("disk"):
        if disk.get("device") != "disk":
            continue
        source = disk.find("source")
        target = disk.find("target")
        if source is None or target is None or not source.get("file") or not target.get("dev"):
            raise RuntimeError("O domínio contém uma definição de disco não reconhecida.")
        if Path(source.get("file", "")).resolve() == SEED_ISO.resolve():
            continue
        result.append((target.get("dev", ""), _managed_disk_path(source.get("file", ""))))
    return sorted(result)


def _snapshot_metadata_path(name: str) -> Path:
    _validate_name(name)
    return SNAPSHOTS_DIR / name / "snapshot.json"


def _validate_name(name: str) -> None:
    if not SAFE_NAME.fullmatch(name) or name in {".", ".."}:
        raise ValueError("Use um nome de 1 a 64 caracteres: letras, números, ponto, hífen e sublinhado.")


def _snapshot_create(name: str, description: str = "") -> dict[str, Any]:
    _validate_name(name)
    _require_off()
    target_dir = SNAPSHOTS_DIR / name
    if target_dir.exists():
        raise RuntimeError(f"Já existe um snapshot chamado {name}.")
    disks = _attached_disks()
    if not disks:
        raise RuntimeError("A VM não tem discos para copiar.")
    disk_sizes = [(path, _virtual_bytes(path)) for _, path in disks]
    _enforce_capacity([(target_dir, size) for _, size in disk_sizes])
    target_dir.mkdir(mode=0o700, parents=True)
    created: list[Path] = []
    try:
        mapping: list[dict[str, Any]] = []
        for target, source in disks:
            copy_path = target_dir / f"{target}.qcow2"
            _qemu_img("convert", "-p", "-O", "qcow2", str(source), str(copy_path), timeout=3600)
            created.append(copy_path)
            mapping.append({
                "target": target,
                "source": str(source.relative_to(STATE)),
                "copy": copy_path.name,
                "virtual_bytes": _virtual_bytes(copy_path),
            })
        meta = {
            "name": name,
            "description": description[:500],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "disks": mapping,
        }
        (target_dir / "snapshot.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta
    except Exception:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise


def _ssh_client(timeout: int = 10) -> paramiko.SSHClient:
    if not KEY_PATH.exists():
        raise RuntimeError("Chave SSH do laboratório ausente; reprovisione a VM.")
    client = paramiko.SSHClient()
    if KNOWN_HOSTS.exists():
        client.load_host_keys(str(KNOWN_HOSTS))
    # The initial key is pinned into a private known_hosts file on first SSH access.
    # Connections are loopback-only and the guest is the only configured forward.
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            SSH_HOST,
            port=SSH_PORT,
            username=GUEST_USER,
            key_filename=str(KEY_PATH),
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
    except Exception:
        client.close()
        raise
    client.save_host_keys(str(KNOWN_HOSTS))
    KNOWN_HOSTS.chmod(0o600)
    return client


def _ssh_ready(timeout: int = 180) -> bool:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            # Wait for the SSH identification line before starting Paramiko's
            # threaded transport; early boot connections otherwise produce noisy
            # protocol-banner tracebacks while cloud-init is still running.
            with socket.create_connection((SSH_HOST, SSH_PORT), timeout=3) as probe:
                probe.settimeout(3)
                if not probe.recv(256).startswith(b"SSH-"):
                    time.sleep(2)
                    continue
            client = _ssh_client(timeout=5)
            client.close()
            return True
        except Exception as exc:
            last = exc
            time.sleep(2)
    raise RuntimeError(f"A VM iniciou, mas SSH não ficou disponível em {timeout}s: {last}")


def _transfer_name(name: str) -> None:
    if not SAFE_TRANSFER_NAME.fullmatch(name) or name in {".", ".."}:
        raise ValueError("Use um nome simples de arquivo, sem diretórios ou caracteres especiais.")


def _transfer_usage() -> int:
    return sum(p.stat().st_size for folder in (IMPORTS_DIR, EXPORTS_DIR) for p in folder.iterdir() if p.is_file())


def _guest_path(path: str) -> str:
    if not path.startswith("/") or "\x00" in path or "\n" in path or "\r" in path:
        raise ValueError("O caminho no guest deve ser absoluto e não conter controles.")
    if len(path) > 2048:
        raise ValueError("Caminho no guest excede 2048 caracteres.")
    return path


def _disk_for_name(name: str) -> Path:
    _validate_name(name)
    path = (DISKS_DIR / f"{name}.qcow2").resolve()
    if DISKS_DIR.resolve() not in path.parents:
        raise RuntimeError("Caminho de disco fora do laboratório.")
    return path


@MCP.tool()
def lab_status() -> dict[str, Any]:
    """Mostra estado da VM, requisitos do host e o uso do teto virtual de 64 GiB."""
    _ensure_dirs()
    prereqs = {
        name: bool(shutil.which(name))
        for name in ("virsh", "qemu-img", "qemu-system-x86_64", "cloud-localds", "xorriso", "ssh-keygen")
    }
    prereqs["passt"] = bool((PASST_BIN.is_file() and os.access(PASST_BIN, os.X_OK)) or shutil.which("passt"))
    prereqs["/dev/kvm"] = Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)
    try:
        _ensure_connection()
        connected = True
        state = _domain_state()
        domain = None
        autostart = None
        if state != "not-provisioned":
            xml = _domain_xml()
            mem_node = xml.find("memory")
            mem = int(mem_node.text or 0) if mem_node is not None else 0
            unit = mem_node.get("unit", "KiB").lower() if mem_node is not None else "kib"
            memory_mib = int(mem / {"b": 1024**2, "kib": 1024, "mib": 1, "gib": 1 / 1024}.get(unit, 1024))
            vcpus = xml.findtext("vcpu")
            domain = {"vcpus": int(vcpus or 0), "memory_mib": memory_mib}
            info = _virsh("dominfo", VM_NAME, timeout=20).stdout
            autostart_line = next((line.split(":", 1)[1].strip().lower() for line in info.splitlines()
                                   if line.split(":", 1)[0].strip().lower() == "autostart"), "")
            autostart = autostart_line == "enable"
    except Exception as exc:
        connected = False
        state = "libvirt-unavailable"
        domain = {"error": str(exc)}
        autostart = None
    try:
        accounted = _accounted_bytes()
    except Exception as exc:
        accounted = None
        accounting_error = str(exc)
    else:
        accounting_error = None
    meta = _load_meta()
    snapshots = sorted(p.name for p in SNAPSHOTS_DIR.iterdir() if p.is_dir() and (p / "snapshot.json").exists())
    blockers = []
    if not prereqs["/dev/kvm"]:
        blockers.append("/dev/kvm ausente: QEMU KVM não poderá iniciar.")
    if not prereqs["passt"]:
        blockers.append("passt ausente: rede NAT e encaminhamento localhost não poderão iniciar.")
    if not (prereqs["cloud-localds"] or prereqs["xorriso"]):
        blockers.append("cloud-localds ou xorriso ausente: não é possível criar mídia cloud-init.")
    if not connected:
        blockers.append("libvirt qemu:///session indisponível neste processo.")
    return {
        "vm": VM_NAME,
        "state": state,
        "libvirt_connected": connected,
        "prerequisites": prereqs,
        "blockers": blockers,
        "profile": {"vcpus": VCPU_COUNT, "memory_mib": MAX_MEMORY_MIB, "os_disk_gib": OS_DISK_GIB,
                    "initial_test_disk_gib": DATA_DISK_GIB, "disk_snapshot_virtual_cap_gib": 64},
        "domain": domain,
        "image": {"version": meta.get("image_version"), "sha256": meta.get("image_sha256"),
                  "release_last_modified": meta.get("image_last_modified")},
        "virtual_storage_bytes": accounted,
        "virtual_storage_gib": round(accounted / GIB, 3) if accounted is not None else None,
        "virtual_storage_limit_gib": 64,
        "accounting_error": accounting_error,
        "snapshots": snapshots,
        "paths": {"imports": str(IMPORTS_DIR), "exports": str(EXPORTS_DIR)},
        "autostart": autostart,
    }


@MCP.tool()
def lab_provision(update_image: bool = False) -> dict[str, Any]:
    """Provisiona de modo idempotente a VM fixa Ubuntu Minimal Resolute amd64; update_image renova a base explicitamente."""
    _ensure_dirs()
    _check_host_prerequisites()
    domain_exists = _domain_exists()
    if domain_exists and not update_image:
        state = _load_meta()
        if not ROOT_DISK.exists() or not state.get("image_sha256"):
            raise RuntimeError("Existe um domínio incompleto; não vou sobrescrever seus discos automaticamente.")
        if _is_running():
            raise RuntimeError("A VM já existe e está ligada. Desligue antes de validar/reprovisionar.")
        base = Path(state.get("base_image", "")).resolve()
        if not base.is_file() or _file_sha256(base) != state["image_sha256"]:
            raise RuntimeError("Imagem-base provisionada ausente ou com SHA256 divergente.")
        _make_cloud_init_iso()
        domain = _domain_xml()
        _set_bootstrap_config(domain)
        _write_domain_xml(domain)
        _virsh("autostart", "--disable", VM_NAME, timeout=30)
        return {"status": "already-provisioned", "vm": VM_NAME, "image_sha256": state["image_sha256"]}
    if domain_exists and update_image:
        _require_off()
        meta = _load_meta()
        if not meta.get("image_sha256") or not ROOT_DISK.exists():
            raise RuntimeError("A VM existente não tem metadados completos para atualização segura.")
        new_base, new_sha, modified, virtual_size_text = _fetch_image()
        if new_sha == meta["image_sha256"]:
            return {"status": "already-current", "vm": VM_NAME, "image_sha256": new_sha}
        previous_bases = [p for p in BASE_DIR.glob("*.img") if p.is_file()]
        new_base_size = _virtual_bytes(new_base)
        # Preserve every attached disk as a restorable offline snapshot before changing the boot base.
        snapshot_name = f"before-image-update-{new_sha[:8]}-{int(time.time())}"
        disks = _attached_disks()
        added = sum(_virtual_bytes(path) for _, path in disks)
        _enforce_capacity([(SNAPSHOTS_DIR / snapshot_name, added)], remove=previous_bases)
        snapshot_meta = _snapshot_create(snapshot_name, "Automatic disk copy before explicit Ubuntu image update")
        new_root = ROOT_DISK.with_suffix(".update.qcow2")
        new_root.unlink(missing_ok=True)
        _qemu_img("create", "-f", "qcow2", "-F", "qcow2", "-b", str(new_base), str(new_root),
                  f"{OS_DISK_GIB}G", timeout=120)
        os.replace(new_root, ROOT_DISK)
        meta.update({"image_version": IMAGE_FILENAME, "image_sha256": new_sha,
                     "image_last_modified": modified, "base_image": str(new_base),
                     "image_virtual_size_bytes": int(virtual_size_text),
                     "updated_at": datetime.now(timezone.utc).isoformat(),
                     "pre_update_snapshot": snapshot_meta["name"]})
        _save_meta(meta)
        for old_base in previous_bases:
            if old_base != new_base:
                old_base.unlink(missing_ok=True)
        return {"status": "updated", "vm": VM_NAME, "image_sha256": new_sha,
                "preserved_snapshot": snapshot_name}
    if ROOT_DISK.exists() or any(DISKS_DIR.glob("*.qcow2")):
        raise RuntimeError("Há arquivos de VM sem domínio registrado; revise o estado manualmente antes de provisionar.")
    _make_ssh_key()
    base, digest, modified, virtual_size_text = _fetch_image()
    base_size = _virtual_bytes(base)
    _enforce_capacity([(ROOT_DISK, OS_DISK_GIB * GIB), (DISKS_DIR / "lab-test.qcow2", DATA_DISK_GIB * GIB)])
    root_temp = ROOT_DISK.with_suffix(".new.qcow2")
    data_disk = DISKS_DIR / "lab-test.qcow2"
    try:
        _qemu_img("create", "-f", "qcow2", "-F", "qcow2", "-b", str(base), str(root_temp),
                  f"{OS_DISK_GIB}G", timeout=120)
        _qemu_img("create", "-f", "qcow2", str(data_disk), f"{DATA_DISK_GIB}G", timeout=120)
        os.replace(root_temp, ROOT_DISK)
        _make_cloud_init_iso()
        _save_meta({
            "vm": VM_NAME,
            "image_version": IMAGE_FILENAME,
            "image_sha256": digest,
            "image_last_modified": modified,
            "image_virtual_size_bytes": int(virtual_size_text),
            "base_image": str(base),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "profile": {"vcpus": VCPU_COUNT, "memory_mib": MAX_MEMORY_MIB,
                        "os_disk_gib": OS_DISK_GIB, "test_disk_gib": DATA_DISK_GIB},
        })
        domain = _domain_template()
        devices = domain.find("devices")
        assert devices is not None
        data = ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
        ET.SubElement(data, "driver", {"name": "qemu", "type": "qcow2"})
        ET.SubElement(data, "source", {"file": str(data_disk)})
        ET.SubElement(data, "target", {"dev": "vdb", "bus": "virtio"})
        _write_domain_xml(domain)
        _virsh("autostart", "--disable", VM_NAME, timeout=30)
    except Exception:
        # Do not destroy a domain or files after an ambiguous libvirt result.
        if not _domain_exists():
            root_temp.unlink(missing_ok=True)
            ROOT_DISK.unlink(missing_ok=True)
            data_disk.unlink(missing_ok=True)
            METADATA_FILE.unlink(missing_ok=True)
        raise
    return {"status": "provisioned", "vm": VM_NAME, "image_sha256": digest,
            "image_last_modified": modified, "base_virtual_size_bytes": base_size,
            "autostart": False, "qemu_uri": LIBVIRT_URI}


@MCP.tool()
def lab_start(wait_for_ssh: bool = True) -> dict[str, Any]:
    """Inicia a VM e, por padrão, aguarda o SSH local ficar disponível."""
    _require_provisioned()
    state = _domain_state()
    if state in {"running", "blocked", "paused"}:
        if wait_for_ssh:
            _ssh_ready(180)
        return {"status": "already-running", "state": state, "ssh_ready": wait_for_ssh}
    _virsh("start", VM_NAME, timeout=120)
    if wait_for_ssh:
        _ssh_ready(180)
    return {"status": "started", "ssh": f"{SSH_HOST}:{SSH_PORT}", "ssh_ready": wait_for_ssh}


@MCP.tool()
def lab_shutdown(timeout_seconds: int = 120) -> dict[str, Any]:
    """Solicita desligamento normal pela ACPI e espera a VM desligar."""
    _require_provisioned()
    timeout_seconds = max(1, min(int(timeout_seconds), 600))
    state = _domain_state()
    if state in {"shut off", "shutoff"}:
        return {"status": "already-off"}
    _virsh("shutdown", VM_NAME, timeout=30)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        state = _domain_state()
        if state in {"shut off", "shutoff"}:
            return {"status": "shutoff", "method": "acpi"}
        time.sleep(1)
    return {"status": "timeout", "state": _domain_state(), "message": "A VM continua ligada; use lab_force_stop se necessário."}


@MCP.tool()
def lab_force_stop() -> dict[str, Any]:
    """Corta a alimentação da VM imediatamente, equivalente a remover energia."""
    _require_provisioned()
    if not _is_running():
        return {"status": "already-off"}
    _virsh("destroy", VM_NAME, timeout=30)
    return {"status": "stopped", "method": "power-cut", "warning": "Dados não sincronizados no guest podem se perder."}


@MCP.tool()
def guest_exec(command: str, timeout_seconds: int = 120) -> dict[str, Any]:
    """Executa um comando shell dentro do guest como lab com sudo sem senha disponível."""
    if not command.strip() or len(command) > 100_000 or "\x00" in command:
        raise ValueError("Comando vazio, grande demais ou com NUL.")
    if not _is_running():
        raise RuntimeError("A VM precisa estar ligada para executar comandos.")
    timeout_seconds = max(1, min(int(timeout_seconds), 900))
    client = _ssh_client(timeout=10)
    channel = client.get_transport().open_session(timeout=10)  # type: ignore[union-attr]
    channel.settimeout(0.2)
    try:
        channel.exec_command(command)
        deadline = time.monotonic() + timeout_seconds
        stdout = bytearray()
        stderr = bytearray()
        out_truncated = err_truncated = False
        limit = 2 * 1024 * 1024
        while True:
            progressed = False
            if channel.recv_ready():
                chunk = channel.recv(32768)
                progressed = bool(chunk)
                available = limit - len(stdout)
                if available:
                    stdout.extend(chunk[:available])
                if len(chunk) > available:
                    out_truncated = True
            if channel.recv_stderr_ready():
                chunk = channel.recv_stderr(32768)
                progressed = progressed or bool(chunk)
                available = limit - len(stderr)
                if available:
                    stderr.extend(chunk[:available])
                if len(chunk) > available:
                    err_truncated = True
            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                break
            if time.monotonic() >= deadline:
                channel.close()
                return {"exit_code": None, "stdout": stdout.decode(errors="replace"),
                        "stderr": stderr.decode(errors="replace"), "timed_out": True,
                        "stdout_truncated": out_truncated, "stderr_truncated": err_truncated}
            if not progressed:
                time.sleep(0.03)
        return {"exit_code": channel.recv_exit_status(), "stdout": stdout.decode(errors="replace"),
                "stderr": stderr.decode(errors="replace"), "timed_out": False,
                "stdout_truncated": out_truncated, "stderr_truncated": err_truncated}
    finally:
        channel.close()
        client.close()


@MCP.tool()
def disk_create(name: str, size_gib: int) -> dict[str, Any]:
    """Cria um disco de teste qcow2 no laboratório, sem conectar a nenhum dispositivo do host."""
    _require_off()
    _validate_name(name)
    if name in {"system", "lab-test"}:
        raise ValueError("Este nome é reservado pelo laboratório.")
    size_gib = int(size_gib)
    if size_gib < 1 or size_gib > 32:
        raise ValueError("O tamanho deve ser de 1 a 32 GiB.")
    path = _disk_for_name(name)
    if path.exists():
        current = _virtual_bytes(path)
        if current == size_gib * GIB:
            return {"status": "already-exists", "name": name, "virtual_bytes": current}
        raise RuntimeError("Já existe um disco com esse nome e outro tamanho.")
    _enforce_capacity([(path, size_gib * GIB)])
    _qemu_img("create", "-f", "qcow2", str(path), f"{size_gib}G", timeout=120)
    return {"status": "created", "name": name, "path": str(path), "virtual_bytes": _virtual_bytes(path)}


@MCP.tool()
def disk_attach(name: str) -> dict[str, Any]:
    """Anexa um disco gerenciado à VM desligada."""
    _require_off()
    path = _disk_for_name(name)
    if not path.is_file():
        raise RuntimeError("Disco não encontrado; crie-o primeiro com disk_create.")
    root = _domain_xml()
    attached = _attached_disks(root)
    if any(existing.resolve() == path.resolve() for _, existing in attached):
        return {"status": "already-attached", "name": name}
    devices = root.find("devices")
    if devices is None:
        raise RuntimeError("XML do domínio sem seção devices.")
    used = {
        target.get("dev")
        for disk in devices.findall("disk")
        if (target := disk.find("target")) is not None and target.get("dev")
    }
    target = next((f"vd{letter}" for letter in "bcdefghijklmnopqrstuvwxyz" if f"vd{letter}" not in used), None)
    if not target:
        raise RuntimeError("Todos os alvos virtio permitidos estão ocupados.")
    disk = ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
    ET.SubElement(disk, "driver", {"name": "qemu", "type": "qcow2"})
    ET.SubElement(disk, "source", {"file": str(path)})
    ET.SubElement(disk, "target", {"dev": target, "bus": "virtio"})
    _write_domain_xml(root)
    return {"status": "attached", "name": name, "target": target}


@MCP.tool()
def disk_detach(target: str) -> dict[str, Any]:
    """Desanexa um disco de teste pelo alvo virtio, apenas com a VM desligada."""
    _require_off()
    if not re.fullmatch(r"vd[b-z]", target):
        raise ValueError("Só é permitido desanexar discos de dados virtio vdb–vdz.")
    root = _domain_xml()
    devices = root.find("devices")
    if devices is None:
        raise RuntimeError("XML do domínio sem seção devices.")
    for disk in devices.findall("disk"):
        dev = disk.find("target")
        if disk.get("device") == "disk" and dev is not None and dev.get("dev") == target:
            source = disk.find("source")
            if source is None or not source.get("file"):
                raise RuntimeError("Disco não gerenciado; recusa de desanexação.")
            _managed_disk_path(source.get("file", ""))
            if Path(source.get("file", "")).resolve() == ROOT_DISK.resolve():
                raise RuntimeError("O disco do sistema não pode ser removido da VM.")
            devices.remove(disk)
            _write_domain_xml(root)
            return {"status": "detached", "target": target}
    return {"status": "not-attached", "target": target}


@MCP.tool()
def disk_delete(name: str) -> dict[str, Any]:
    """Apaga um disco de teste desanexado, se nenhum snapshot ainda depender dele."""
    _require_off()
    path = _disk_for_name(name)
    if not path.exists():
        return {"status": "not-found", "name": name}
    if any(existing.resolve() == path.resolve() for _, existing in _attached_disks()):
        raise RuntimeError("Desanexe o disco antes de apagá-lo.")
    rel = str(path.relative_to(STATE))
    for folder in SNAPSHOTS_DIR.iterdir():
        metadata = folder / "snapshot.json"
        if metadata.exists():
            saved = json.loads(metadata.read_text(encoding="utf-8"))
            if any(disk.get("source") == rel for disk in saved.get("disks", [])):
                raise RuntimeError(f"O snapshot {folder.name} ainda contém uma cópia deste disco.")
    path.unlink()
    return {"status": "deleted", "name": name}


@MCP.tool()
def snapshot_create(name: str, description: str = "") -> dict[str, Any]:
    """Cria uma cópia integral offline dos discos atuais; snapshots são manuais e persistem até apagados."""
    return _snapshot_create(name, description)


@MCP.tool()
def snapshot_list() -> list[dict[str, Any]]:
    """Lista snapshots preservados e os alvos de disco que cada um contém."""
    _ensure_dirs()
    result = []
    for folder in sorted(SNAPSHOTS_DIR.iterdir()):
        metadata = folder / "snapshot.json"
        if metadata.is_file():
            result.append(json.loads(metadata.read_text(encoding="utf-8")))
    return result


@MCP.tool()
def snapshot_restore(name: str) -> dict[str, Any]:
    """Restaura cópias de snapshot sobre os discos atuais, mantendo o snapshot original."""
    _require_off()
    metadata_path = _snapshot_metadata_path(name)
    if not metadata_path.is_file():
        raise RuntimeError(f"Snapshot {name} não encontrado.")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    current = dict(_attached_disks())
    expected_targets = {str(item["target"]) for item in metadata.get("disks", [])}
    if set(current) != expected_targets:
        raise RuntimeError("Os discos anexados diferem do snapshot; reconecte-os antes de restaurar.")
    replacements: list[tuple[Path, Path]] = []
    try:
        for item in metadata["disks"]:
            copy = (metadata_path.parent / str(item["copy"])).resolve()
            if metadata_path.parent.resolve() not in copy.parents or not copy.is_file():
                raise RuntimeError("Arquivo de snapshot ausente ou inválido.")
            target = _managed_disk_path(str(current[item["target"]]))
            temp = target.with_name(target.name + f".restore-{os.getpid()}")
            temp.unlink(missing_ok=True)
            # Track the path before conversion so a partially written file is
            # removed if qemu-img fails.
            replacements.append((temp, target))
            _qemu_img("convert", "-p", "-O", "qcow2", str(copy), str(temp), timeout=3600)
        # Files are replaced only after every snapshot disk has been copied successfully.
        for temp, target in replacements:
            os.replace(temp, target)
    except Exception:
        for temp, _ in replacements:
            temp.unlink(missing_ok=True)
        raise
    return {"status": "restored", "snapshot": name, "disks_restored": sorted(expected_targets)}


@MCP.tool()
def snapshot_delete(name: str) -> dict[str, Any]:
    """Apaga explicitamente um snapshot preservado da área do laboratório."""
    _require_off()
    metadata_path = _snapshot_metadata_path(name)
    if not metadata_path.is_file():
        return {"status": "not-found", "snapshot": name}
    shutil.rmtree(metadata_path.parent)
    return {"status": "deleted", "snapshot": name}


@MCP.tool()
def iso_attach(filename: str) -> dict[str, Any]:
    """Anexa uma ISO importada à unidade de CD-ROM da VM desligada."""
    _require_off()
    _transfer_name(filename)
    if not filename.lower().endswith(".iso"):
        raise ValueError("O arquivo precisa terminar em .iso.")
    path = (IMPORTS_DIR / filename).resolve()
    if IMPORTS_DIR.resolve() not in path.parents or not path.is_file():
        raise RuntimeError("A ISO precisa existir dentro da pasta imports do laboratório.")
    if path.stat().st_size > IMPORT_LIMIT_BYTES:
        raise RuntimeError("A ISO excede o limite de importação de 8 GiB.")
    root = _domain_xml()
    devices = root.find("devices")
    assert devices is not None
    # The sdb CD-ROM is reserved for user media; cloud-init uses a read-only virtio disk.
    cdroms = [d for d in devices.findall("disk") if d.get("device") == "cdrom"]
    cdrom = next(
        (d for d in cdroms if d.find("target") is not None and d.find("target").get("dev") == "sdb"),
        None,
    )
    if cdrom is None:
        cdrom = _append_cdrom(devices, path, "sdb")
    else:
        source = cdrom.find("source")
        if source is None:
            source = ET.SubElement(cdrom, "source")
        source.set("file", str(path))
        source.attrib.pop("dev", None)
    # Make the attached ISO the next boot target; restore the system disk on eject.
    for disk in devices.findall("disk"):
        boot = disk.find("boot")
        if disk is cdrom:
            if boot is None:
                ET.SubElement(disk, "boot", {"order": "1"})
            else:
                boot.set("order", "1")
        elif disk.get("device") == "disk" and (
            (source := disk.find("source")) is not None
            and Path(source.get("file", "")).resolve() == ROOT_DISK.resolve()
        ):
            if boot is None:
                ET.SubElement(disk, "boot", {"order": "2"})
            else:
                boot.set("order", "2")
    _write_domain_xml(root)
    return {"status": "attached", "filename": filename}


@MCP.tool()
def iso_eject() -> dict[str, Any]:
    """Ejeta a ISO de mídia do CD-ROM sdb; mantém a seed cloud-init intacta."""
    _require_off()
    root = _domain_xml()
    devices = root.find("devices")
    assert devices is not None
    cdroms = [d for d in devices.findall("disk") if d.get("device") == "cdrom"]
    cdrom = next(
        (d for d in cdroms if d.find("target") is not None and d.find("target").get("dev") == "sdb"),
        None,
    )
    if cdrom is None:
        return {"status": "already-empty"}
    source = cdrom.find("source")
    if source is None or not source.get("file"):
        return {"status": "already-empty"}
    path = Path(source.get("file", "")).resolve()
    if IMPORTS_DIR.resolve() not in path.parents:
        raise RuntimeError("O CD-ROM contém mídia fora da pasta imports; recusa de ejeção.")
    cdrom.remove(source)
    boot = cdrom.find("boot")
    if boot is not None:
        cdrom.remove(boot)
    for disk in devices.findall("disk"):
        source = disk.find("source")
        if disk.get("device") == "disk" and source is not None and Path(source.get("file", "")).resolve() == ROOT_DISK.resolve():
            boot = disk.find("boot")
            if boot is not None:
                boot.set("order", "1")
    _write_domain_xml(root)
    return {"status": "ejected", "filename": path.name}


@MCP.tool()
def guest_upload(filename: str, destination: str) -> dict[str, Any]:
    """Envia um arquivo da pasta imports para um caminho absoluto dentro do guest."""
    if not _is_running():
        raise RuntimeError("A VM precisa estar ligada para transferir arquivos.")
    _transfer_name(filename)
    destination = _guest_path(destination)
    raw_source = IMPORTS_DIR / filename
    source = raw_source.resolve()
    if IMPORTS_DIR.resolve() not in source.parents or not raw_source.is_file() or raw_source.is_symlink():
        raise RuntimeError("O arquivo precisa estar diretamente na pasta imports.")
    if source.stat().st_size > IMPORT_LIMIT_BYTES:
        raise RuntimeError("O arquivo excede o limite individual de transferência de 8 GiB.")
    if _transfer_usage() > TRANSFER_TOTAL_LIMIT_BYTES:
        raise RuntimeError("A soma de imports e exports excede o limite de 16 GiB.")
    client = _ssh_client()
    try:
        sftp = client.open_sftp()
        try:
            sftp.put(str(source), destination)
        finally:
            sftp.close()
    finally:
        client.close()
    return {"status": "uploaded", "filename": filename, "destination": destination,
            "bytes": source.stat().st_size}


@MCP.tool()
def guest_download(source: str, filename: str) -> dict[str, Any]:
    """Baixa um arquivo do guest para exports, sem aceitar caminho de host arbitrário."""
    if not _is_running():
        raise RuntimeError("A VM precisa estar ligada para transferir arquivos.")
    source = _guest_path(source)
    _transfer_name(filename)
    destination = (EXPORTS_DIR / filename).resolve()
    if EXPORTS_DIR.resolve() not in destination.parents:
        raise RuntimeError("Destino fora da pasta exports.")
    client = _ssh_client()
    try:
        sftp = client.open_sftp()
        try:
            attrs = sftp.stat(source)
            if attrs.st_size > IMPORT_LIMIT_BYTES:
                raise RuntimeError("O arquivo do guest excede o limite de exportação de 8 GiB.")
            if _transfer_usage() + attrs.st_size > TRANSFER_TOTAL_LIMIT_BYTES:
                raise RuntimeError("A soma de imports e exports excederia o limite de 16 GiB.")
            temp = destination.with_name(destination.name + f".part-{os.getpid()}")
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    sftp.getfo(source, stream)
                os.replace(temp, destination)
            finally:
                temp.unlink(missing_ok=True)
        finally:
            sftp.close()
    finally:
        client.close()
    return {"status": "downloaded", "source": source, "filename": filename,
            "bytes": destination.stat().st_size, "path": str(destination)}


def main() -> None:
    _ensure_dirs()
    MCP.run(transport="stdio")


if __name__ == "__main__":
    main()
