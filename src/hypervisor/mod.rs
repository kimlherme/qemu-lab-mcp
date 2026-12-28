use crate::config::*;
use anyhow::{Context, Result};
use serde_json::{Value, json};
use std::{collections::HashMap, env, fs, path::Path, sync::Mutex};
use virt::{connect::Connect, domain::Domain, error::ErrorNumber};

#[derive(Default)]
pub struct Hypervisor(Mutex<Option<Connect>>);
pub struct Connection(Connect);
impl Drop for Connection {
    fn drop(&mut self) {
        let _ = self.0.close();
    }
}
impl Drop for Hypervisor {
    fn drop(&mut self) {
        if let Ok(Some(c)) = self.0.get_mut().map(Option::as_mut) {
            let _ = c.close();
        }
    }
}
impl Hypervisor {
    pub fn connect(&self) -> Result<Connection> {
        let mut slot = self.0.lock().map_err(|_| anyhow::anyhow!("libvirt lock"))?;
        if let Some(c) = slot.as_ref()
            && c.is_alive().unwrap_or(false)
        {
            return Ok(Connection(c.clone()));
        }
        if let Some(mut old) = slot.take() {
            let _ = old.close();
        }
        let uri = if cfg!(feature = "test-driver") {
            "test:///default"
        } else {
            URI
        };
        let c = Connect::open(Some(uri))?;
        #[cfg(feature = "test-driver")]
        if let Ok(path) = std::env::var("LAB_TEST_DOMAIN") {
            let initial = Domain::lookup_by_name(&c, "test")?;
            if initial.is_active()? {
                initial.destroy()?;
            }
            initial.undefine()?;
            if !path.is_empty() {
                let xml = std::fs::read_to_string(path)?;
                Domain::define_xml(&c, &xml)?;
            }
        }
        *slot = Some(c.clone());
        Ok(Connection(c))
    }
}
impl Connection {
    pub fn lookup(&self) -> Result<Option<Domain>> {
        let name = if cfg!(feature = "test-driver") {
            "test"
        } else {
            VM
        };
        match Domain::lookup_by_name(&self.0, name) {
            Ok(d) => Ok(Some(d)),
            Err(e) if matches!(e.code(), ErrorNumber::NoDomain) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }
    pub fn domain(&self) -> Result<Domain> {
        self.lookup()?.context("VM não provisionada")
    }
    pub fn define(&self, xml: &str) -> Result<Domain> {
        Ok(Domain::define_xml(&self.0, xml)?)
    }
}
pub fn state(d: &Domain) -> Result<&'static str> {
    Ok(match d.get_state()?.0 {
        1 => "running",
        2 => "blocked",
        3 => "paused",
        4 => "in shutdown",
        5 => "shut off",
        6 => "crashed",
        7 => "pmsuspended",
        _ => "unknown",
    })
}
pub fn executable(name: &str) -> bool {
    use std::os::unix::fs::PermissionsExt;
    env::split_paths(&env::var_os("PATH").unwrap_or_default()).any(|p| {
        p.join(name)
            .metadata()
            .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    })
}
pub fn status(cfg: &Config, hv: &Hypervisor, job: &crate::job::Job) -> Result<Value> {
    let mut prereq = json!({});
    for n in [
        "virsh",
        "qemu-img",
        "qemu-system-x86_64",
        "cloud-localds",
        "xorriso",
        "ssh-keygen",
        "passt",
    ] {
        prereq[n] = json!(executable(n));
    }
    prereq["/dev/kvm"] = json!(
        fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open("/dev/kvm")
            .is_ok()
    );
    let mut blockers = Vec::<String>::new();
    for n in ["/dev/kvm", "passt", "qemu-img"] {
        if prereq[n] != true {
            blockers.push(format!("{n} ausente"));
        }
    }
    if prereq["cloud-localds"] != true && prereq["xorriso"] != true {
        blockers.push("cloud-localds ou xorriso ausente".into());
    }
    let mut active = HashMap::new();
    let query = (|| -> Result<_> {
        let Some(d) = hv.connect()?.lookup()? else {
            return Ok(("not-provisioned", Value::Null, Value::Null));
        };
        let info = d.get_info()?;
        if !cfg.path(ROOT)?.is_file() {
            blockers.push("Disco do sistema ausente: vm/system.qcow2".into());
        }
        let xml = xmltree::Element::parse(d.get_xml_desc(0)?.as_bytes())?;
        if let Some(dev) = xml.get_child("devices") {
            for disk in dev
                .children
                .iter()
                .filter_map(|n| n.as_element())
                .filter(|n| n.name == "disk")
            {
                if let Some(file) = disk
                    .get_child("source")
                    .and_then(|s| s.attributes.get("file"))
                {
                    let p = Path::new(file);
                    if p.starts_with(&cfg.0) && !p.is_file() && p != cfg.0.join(ROOT) {
                        blockers.push(format!("Arquivo ausente: {}", p.display()));
                    }
                    if d.is_active()?
                        && let Some(target) = disk
                            .get_child("target")
                            .and_then(|t| t.attributes.get("dev"))
                        && let Ok(b) = d.get_block_info(target, 0)
                        && b.capacity > 0
                    {
                        active.insert(p.to_owned(), b.capacity);
                    }
                }
            }
        }
        Ok((
            state(&d)?,
            json!({"vcpus":info.nr_virt_cpu,"memory_mib":info.max_mem/1024}),
            json!(d.get_autostart()?),
        ))
    })();
    let connected = query.is_ok();
    let (state, domain, autostart) = query.unwrap_or_else(|_| {
        blockers.push("libvirt qemu:///session indisponível neste processo.".into());
        (
            "libvirt-unavailable",
            json!({"error":"libvirt indisponível"}),
            Value::Null,
        )
    });
    if cfg.path("transaction.json")?.exists() {
        blockers.push("Transação pendente. Recuperação necessária antes do boot.".into());
    }
    let meta = cfg.meta()?;
    let snapshots: Vec<_> = cfg
        .snapshots()?
        .into_iter()
        .map(|s| s["name"].clone())
        .collect();
    let usage = job.account(cfg, &mut active);
    let error = usage
        .as_ref()
        .err()
        .map(|_| "Não foi possível contabilizar as imagens");
    let bytes = usage.ok();
    Ok(
        json!({"vm":VM,"state":state,"libvirt_connected":connected,"prerequisites":prereq,"blockers":blockers,
 "profile":{"vcpus":2,"memory_mib":2560,"os_disk_gib":16,"initial_test_disk_gib":16,"disk_snapshot_virtual_cap_gib":64},
 "domain":domain,"autostart":autostart,"image":{"version":meta["image_version"],"sha256":meta["image_sha256"],"release_last_modified":meta["image_last_modified"]},
 "virtual_storage_bytes":bytes,"virtual_storage_gib":bytes.map(|n|(n as f64/GIB as f64*1000.).round()/1000.),"virtual_storage_limit_gib":64,"accounting_error":error,"snapshots":snapshots,
 "paths":{"imports":cfg.path("imports")?,"exports":cfg.path("exports")?}}),
    )
}
