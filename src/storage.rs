use crate::{config::*, hypervisor::Connection, job::Job};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    fs::{self, File},
    os::fd::AsRawFd,
    path::{Path, PathBuf},
    process::Command,
};
use xmltree::{Element, XMLNode};

pub type Disks = BTreeMap<String, PathBuf>;
pub fn attr<'a>(e: &'a Element, k: &str) -> &'a str {
    e.attributes.get(k).map(String::as_str).unwrap_or("")
}
pub fn child<'a>(e: &'a Element, node: &str, k: &str) -> &'a str {
    e.get_child(node).map(|c| attr(c, k)).unwrap_or("")
}
pub fn put<'a>(e: &'a mut Element, node: &str, attrs: &[(&str, &str)]) -> &'a mut Element {
    if e.get_child(node).is_none() {
        e.children.push(XMLNode::Element(Element::new(node)));
    }
    let t = e.get_mut_child(node).unwrap();
    for (k, v) in attrs {
        t.attributes.insert(k.to_string(), v.to_string());
    }
    t
}
pub fn define(conn: &Connection, xml: &Element) -> Result<()> {
    let mut out = Vec::new();
    xml.write(&mut out)?;
    let name = xml
        .get_child("name")
        .and_then(|n| n.get_text())
        .context("domain name")?;
    ensure!(name == VM || (cfg!(feature = "test-driver") && name == "test"));
    conn.define(&String::from_utf8(out)?)?
        .set_autostart(false)?;
    Ok(())
}
fn target_ok(t: &str) -> bool {
    matches!(t.as_bytes(), [b'v', b'd', b'a'..=b'z'])
}
pub fn attached(cfg: &Config, xml: &Element) -> Result<Disks> {
    let mut disks = Disks::new();
    for d in xml
        .get_child("devices")
        .context("devices")?
        .children
        .iter()
        .filter_map(XMLNode::as_element)
        .filter(|d| d.name == "disk" && attr(d, "device") == "disk")
    {
        let path = Path::new(child(d, "source", "file"));
        let p = cfg.path(path.strip_prefix(&cfg.0)?)?;
        if p == cfg.0.join(SEED) {
            continue;
        }
        let target = child(d, "target", "dev");
        ensure!(
            target_ok(target)
                && p.is_file()
                && p.extension().is_some_and(|x| x == "qcow2")
                && (p.starts_with(cfg.0.join("disks")) || p.starts_with(cfg.0.join("vm"))),
            "disco não gerenciado ou ausente"
        );
        ensure!(
            !disks.values().any(|v| v == &p) && disks.insert(target.to_owned(), p).is_none(),
            "disk collision"
        );
    }
    Ok(disks)
}
fn target_free(dev: &Element, t: &str) -> bool {
    !dev.children
        .iter()
        .filter_map(XMLNode::as_element)
        .any(|d| d.name == "disk" && child(d, "target", "dev") == t)
}
pub fn add_disk(dev: &mut Element, path: &Path, t: &str, seed: bool) -> Result<()> {
    ensure!(target_free(dev, t));
    let mut d = Element::new("disk");
    d.attributes.insert("type".into(), "file".into());
    d.attributes.insert("device".into(), "disk".into());
    put(
        &mut d,
        "driver",
        &[
            ("name", "qemu"),
            ("type", if seed { "raw" } else { "qcow2" }),
        ],
    );
    put(
        &mut d,
        "source",
        &[("file", path.to_str().context("path")?)],
    );
    put(&mut d, "target", &[("dev", t), ("bus", "virtio")]);
    if seed {
        put(&mut d, "readonly", &[]);
    }
    if t == "vda" {
        put(&mut d, "boot", &[("order", "1")]);
    }
    dev.children.push(XMLNode::Element(d));
    Ok(())
}
fn media(cfg: &Config, dev: &mut Element, filename: Option<&str>) -> Result<Value> {
    let index = dev.children.iter().position(|n| {
        n.as_element().is_some_and(|d| {
            d.name == "disk" && attr(d, "device") == "cdrom" && child(d, "target", "dev") == "sdb"
        })
    });
    let mut cd = if let Some(i) = index {
        dev.children.remove(i).as_element().unwrap().clone()
    } else {
        ensure!(target_free(dev, "sdb"));
        Element::parse(r#"<disk type="file" device="cdrom"><driver name="qemu" type="raw"/><target dev="sdb" bus="sata"/><readonly/></disk>"#.as_bytes())?
    };
    let file = child(&cd, "source", "file").to_owned();
    let result = if let Some(f) = filename {
        valid(f, 128)?;
        let p = cfg.path(format!("imports/{f}"))?;
        ensure!(
            f.to_ascii_lowercase().ends_with(".iso")
                && p.is_file()
                && p.metadata()?.len() <= 8 * GIB
        );
        cd.attributes.insert("type".into(), "file".into());
        cd.take_child("source");
        put(&mut cd, "source", &[("file", p.to_str().context("path")?)]);
        put(&mut cd, "boot", &[("order", "1")]);
        json!({"status":"attached","filename":f})
    } else {
        if file.is_empty() {
            return Ok(json!({"status":"already-empty"}));
        }
        let relative = Path::new(&file).strip_prefix(&cfg.0)?;
        let p = cfg.path(relative)?;
        ensure!(p.parent() == Some(cfg.0.join("imports").as_path()));
        cd.take_child("source");
        cd.take_child("boot");
        json!({"status":"ejected","filename":p.file_name().and_then(|f|f.to_str())})
    };
    for d in dev.children.iter_mut().filter_map(XMLNode::as_mut_element) {
        if d.name == "disk" && Path::new(child(d, "source", "file")) == cfg.0.join(ROOT) {
            put(
                d,
                "boot",
                &[("order", if filename.is_some() { "2" } else { "1" })],
            );
        }
    }
    dev.children.push(XMLNode::Element(cd));
    Ok(result)
}
pub fn capacity(total: u64, remove: u64, extra: u64) -> Result<()> {
    ensure!(
        total
            .checked_sub(remove)
            .and_then(|n| n.checked_add(extra))
            .is_some_and(|n| n <= 64 * GIB),
        "64 GiB"
    );
    Ok(())
}
impl Job {
    pub fn create_image(&self, p: &Path, size: u64, base: Option<&Path>) -> Result<()> {
        ensure!(!p.try_exists()?);
        let mut cmd = Command::new("qemu-img");
        cmd.args(["create", "-f", "qcow2"]);
        if let Some(b) = base {
            cmd.args(["-F", "qcow2", "-b"]).arg(b);
        }
        self.run(cmd.arg(p).arg(size.to_string()), 120)?;
        ensure!(self.size(p)? == size);
        Ok(())
    }
    fn copy_image(&self, source: &Path, dest: &Path, size: u64) -> Result<()> {
        self.check()?;
        let info = self.info(source)?;
        ensure!(info["virtual-size"] == size && size <= 64 * GIB);
        let standalone = |v: &Value| {
            v.get("backing-filename").is_none()
                && v.pointer("/format-specific/data/data-file").is_none()
        };
        let mut cloned = false;
        if standalone(&info) {
            let from = File::open(source)?;
            let to = File::create_new(dest)?;
            // Linux FICLONE. The kernel rejects cross-device and unsupported copies.
            cloned = unsafe { libc::ioctl(to.as_raw_fd(), 0x40049409, from.as_raw_fd()) } == 0;
            if !cloned {
                fs::remove_file(dest)?;
            }
        }
        self.checkpoint("copy")?;
        if !cloned {
            self.run(
                Command::new("qemu-img")
                    .args(["convert", "-f", "qcow2", "-O", "qcow2"])
                    .arg(source)
                    .arg(dest),
                3450,
            )?;
        }
        self.check()?;
        let copy = self.info(dest)?;
        ensure!(standalone(&copy) && copy["virtual-size"] == size);
        self.run(
            Command::new("qemu-img")
                .arg("compare")
                .arg(source)
                .arg(dest),
            3450,
        )?;
        File::open(dest)?.sync_all()?;
        self.checkpoint("validate")
    }
    pub fn snapshot(&self, cfg: &Config, disks: &Disks, name: &str, desc: &str) -> Result<Value> {
        valid(name, 64)?;
        ensure!(!disks.is_empty());
        let to = cfg.path(format!("snapshots/{name}"))?;
        ensure!(!to.try_exists()?);
        let mut sizes = HashMap::new();
        let total = self.account(cfg, &mut sizes)?;
        let mut extra = 0;
        for p in disks.values() {
            let size = *sizes.get(p).context("unknown disk")?;
            capacity(total, 0, size)?;
            extra += size;
            capacity(total, 0, extra)?;
        }
        let tmp = tempfile::tempdir_in(cfg.path("tmp")?)?;
        let mut mapping = vec![];
        for (t, p) in disks {
            let copy = format!("{t}.qcow2");
            self.copy_image(p, &tmp.path().join(&copy), sizes[p])?;
            mapping.push(json!({"target":t,"source":p.strip_prefix(&cfg.0)?,"copy":copy,"virtual_bytes":sizes[p]}));
        }
        let v = json!({"name":name,"description":desc.chars().take(500).collect::<String>(),"created_at":chrono::Utc::now().to_rfc3339(),"disks":mapping});
        atomic(&tmp.path().join("snapshot.json"), &v)?;
        self.check()?;
        fs::rename(tmp.path(), &to)?;
        File::open(cfg.path("snapshots")?)?.sync_all()?;
        Ok(v)
    }
    fn restore(&self, cfg: &Config, disks: &Disks, name: &str, meta: &Value) -> Result<Value> {
        let items = meta["disks"].as_array().context("snapshot disks")?;
        ensure!(items.len() == disks.len() && !items.is_empty() && meta["name"] == name);
        let mut sizes = HashMap::new();
        let total = self.account(cfg, &mut sizes)?;
        let mut remove = 0;
        let mut add = 0;
        let mut sources = BTreeMap::new();
        for item in items {
            let t = item["target"].as_str().context("target")?;
            let dest = disks.get(t).context("layout")?;
            ensure!(
                item["source"] == json!(dest.strip_prefix(&cfg.0)?)
                    && item["copy"] == format!("{t}.qcow2")
            );
            let p = cfg.path(format!("snapshots/{name}/{t}.qcow2"))?;
            let n = *sizes.get(&p).context("snapshot size")?;
            ensure!(item["virtual_bytes"] == n && sources.insert(t, (p, n)).is_none());
            remove += sizes[dest];
            add += n;
        }
        capacity(total, remove, add)?;
        let tmp = tempfile::tempdir_in(cfg.path("tmp")?)?;
        let mut changes = vec![];
        for (t, (source, n)) in sources {
            let staged = tmp.path().join(t);
            self.copy_image(&source, &staged, n)?;
            changes.push((staged, disks[t].clone()));
        }
        self.publish(cfg, tmp, changes)?;
        Ok(
            json!({"status":"restored","snapshot":name,"disks_restored":disks.keys().collect::<Vec<_>>()}),
        )
    }
    pub fn storage(
        &self,
        cfg: &Config,
        conn: &Connection,
        op: &str,
        args: &Value,
    ) -> Result<Value> {
        let d = conn.domain()?;
        ensure!(super::hypervisor::state(&d)? == "shut off");
        let mut xml = Element::parse(d.get_xml_desc(2)?.as_bytes())?;
        let disks = attached(cfg, &xml)?;
        let dev = xml.get_mut_child("devices").context("devices")?;
        let name = args["name"].as_str().unwrap_or("");
        if op.starts_with("iso_") {
            let v = media(
                cfg,
                dev,
                args["filename"].as_str().filter(|_| op == "iso_attach"),
            )?;
            if v["status"] != "already-empty" {
                if let Some(os) = xml.get_mut_child("os") {
                    os.children
                        .retain(|n| n.as_element().is_none_or(|e| e.name != "boot"));
                }
                define(conn, &xml)?;
            }
            return Ok(v);
        }
        if op == "disk_detach" {
            let t = args["target"].as_str().context("target")?;
            ensure!(target_ok(t) && t != "vda");
            if let Some(p) = disks.get(t) {
                ensure!(*p != cfg.path(ROOT)?);
                dev.children.retain(|n| {
                    !n.as_element()
                        .is_some_and(|d| d.name == "disk" && child(d, "target", "dev") == t)
                });
                define(conn, &xml)?;
                return Ok(json!({"status":"detached","target":t}));
            }
            ensure!(target_free(dev, t));
            return Ok(json!({"status":"not-attached","target":t}));
        }
        valid(name, 64)?;
        let p = cfg.path(format!("disks/{name}.qcow2"))?;
        let snapshot = cfg.path(format!("snapshots/{name}"))?;
        match op {
            "disk_create" => {
                ensure!(!matches!(name, "system" | "lab-test"));
                let gib = args["size_gib"].as_u64().context("size")?;
                ensure!((1..=32).contains(&gib));
                let size = gib * GIB;
                if p.try_exists()? {
                    ensure!(self.size(&p)? == size);
                    return Ok(json!({"status":"already-exists","name":name,"virtual_bytes":size}));
                }
                capacity(self.account(cfg, &mut HashMap::new())?, 0, size)?;
                let tmp = tempfile::tempdir_in(cfg.path("tmp")?)?;
                let temp = tmp.path().join("disk");
                self.create_image(&temp, size, None)?;
                self.check()?;
                fs::hard_link(temp, &p)?;
                Ok(json!({"status":"created","name":name,"path":p,"virtual_bytes":size}))
            }
            "disk_attach" => {
                ensure!(p.is_file());
                self.size(&p)?;
                if disks.values().any(|v| v == &p) {
                    return Ok(json!({"status":"already-attached","name":name}));
                }
                let t = (b'b'..=b'z')
                    .map(|c| format!("vd{}", c as char))
                    .find(|t| target_free(dev, t))
                    .context("virtio full")?;
                add_disk(dev, &p, &t, false)?;
                define(conn, &xml)?;
                Ok(json!({"status":"attached","target":t,"name":name}))
            }
            "disk_delete" => {
                if !p.try_exists()? {
                    return Ok(json!({"status":"not-found","name":name}));
                }
                ensure!(!disks.values().any(|v| v == &p));
                let rel = json!(p.strip_prefix(&cfg.0)?);
                for s in cfg.snapshots()? {
                    for item in s["disks"].as_array().context("metadata")? {
                        ensure!(item["source"].is_string() && item["source"] != rel);
                    }
                }
                fs::remove_file(p)?;
                Ok(json!({"status":"deleted","name":name}))
            }
            "snapshot_create" => self.snapshot(
                cfg,
                &disks,
                name,
                args["description"].as_str().unwrap_or(""),
            ),
            "snapshot_restore" | "snapshot_delete" => {
                let path = cfg.path(format!("snapshots/{name}/snapshot.json"))?;
                if op == "snapshot_delete" {
                    if !path.is_file() {
                        return Ok(json!({"status":"not-found","snapshot":name}));
                    }
                    fs::remove_dir_all(snapshot)?;
                    return Ok(json!({"status":"deleted","snapshot":name}));
                }
                self.restore(
                    cfg,
                    &disks,
                    name,
                    &serde_json::from_reader(File::open(path)?)?,
                )
            }
            _ => bail!("unknown operation"),
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};
    #[test]
    fn virtual_capacity() -> Result<()> {
        capacity(60 * GIB, 0, 4 * GIB)?;
        assert!(capacity(64 * GIB, 0, 1).is_err());
        capacity(64 * GIB, GIB, GIB)?;
        assert!(capacity(u64::MAX, 0, 1).is_err());
        Ok(())
    }
    #[test]
    fn media_boot_order_and_full_bus() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let c = Config(tmp.path().into());
        c.prepare()?;
        let mut dev = Element::new("devices");
        for b in b'a'..=b'z' {
            let t = format!("vd{}", b as char);
            add_disk(
                &mut dev,
                &c.path(if b == b'a' { ROOT } else { DATA })?,
                &t,
                false,
            )?;
            assert!(!target_free(&dev, &t));
        }
        fs::write(c.path("imports/test.iso")?, b"iso")?;
        media(&c, &mut dev, Some("test.iso"))?;
        assert_eq!(child(dev.get_child("disk").unwrap(), "boot", "order"), "2");
        media(&c, &mut dev, None)?;
        assert_eq!(child(dev.get_child("disk").unwrap(), "boot", "order"), "1");
        let cd = dev.children.last_mut().unwrap().as_mut_element().unwrap();
        put(cd, "source", &[("file", "/outside.iso")]);
        assert!(media(&c, &mut dev, None).is_err());
        Ok(())
    }
    #[test]
    fn accounting_and_failed_copy() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let c = Config(tmp.path().into());
        c.prepare()?;
        let j = Job {
            ct: Default::default(),
            end: Instant::now() + Duration::from_secs(20),
        };
        fs::write(c.path("images/not-counted.img")?, b"base")?;
        fs::write(c.path(ROOT)?, b"bad")?;
        assert!(j.account(&c, &mut HashMap::new()).is_err());
        fs::remove_file(c.path(ROOT)?)?;
        j.create_image(&c.path(ROOT)?, 1 << 20, None)?;
        let disks = Disks::from([("vda".to_owned(), c.path(ROOT)?)]);
        j.snapshot(&c, &disks, "saved", "")?;
        assert_eq!(j.account(&c, &mut HashMap::new())?, 2 << 20);
        let v = c.snapshots()?.remove(0);
        fs::write(c.path("snapshots/saved/vda.qcow2")?, b"bad")?;
        assert!(j.restore(&c, &disks, "saved", &v).is_err());
        assert_eq!(j.size(&c.path(ROOT)?)?, 1 << 20);
        j.ct.cancel();
        assert!(j.snapshot(&c, &disks, "cancel", "").is_err());
        assert!(!c.path("snapshots/cancel")?.exists());
        assert_eq!(fs::read_dir(c.path("tmp")?)?.count(), 0);
        Ok(())
    }
}
