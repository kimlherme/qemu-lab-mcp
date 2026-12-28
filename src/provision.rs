use crate::{
    config::*,
    hypervisor::{Connection, executable, state},
    job::Job,
    storage::*,
};
use anyhow::{Context, Result, bail, ensure};
use reqwest::{
    blocking::{Client, Response},
    header::LAST_MODIFIED,
    redirect::Policy,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{Read, Write},
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};
use xmltree::{Element, XMLNode};

const URL: &str = "https://cloud-images.ubuntu.com/minimal/releases/resolute/release/";
const IMAGE: &str = "ubuntu-26.04-minimal-cloudimg-amd64.img";
const MAC: &str = "52:54:00:51:4d:43";
const TEMPLATE: &str = r#"<domain type="kvm">
<name/><memory unit="MiB">2560</memory><currentMemory unit="MiB">2560</currentMemory><vcpu placement="static">2</vcpu>
<sysinfo type="smbios"><system><entry name="serial">ds=nocloud</entry></system></sysinfo>
<os firmware="efi"><type arch="x86_64" machine="q35">hvm</type><smbios mode="sysinfo"/></os>
<features><acpi/><apic/></features><cpu mode="host-model" check="partial"/><clock offset="utc"/>
<on_poweroff>destroy</on_poweroff><on_reboot>restart</on_reboot><on_crash>destroy</on_crash>
<devices>
<disk type="file" device="cdrom"><driver name="qemu" type="raw"/><target dev="sdb" bus="sata"/><readonly/></disk>
<interface type="user"><mac/><backend type="passt"/><portForward proto="tcp" address="127.0.0.1"><range to="22"/></portForward><model type="virtio"/></interface>
<serial type="pty"><target port="0"/></serial><console type="pty"><target type="serial" port="0"/></console>
</devices></domain>"#;
fn template(c: &Config) -> Result<Element> {
    let mut xml = Element::parse(TEMPLATE.as_bytes())?;
    #[cfg(feature = "test-driver")]
    xml.attributes.insert("type".into(), "test".into());
    xml.get_mut_child("name")
        .unwrap()
        .children
        .push(XMLNode::Text(
            if cfg!(feature = "test-driver") {
                "test"
            } else {
                VM
            }
            .into(),
        ));
    let dev = xml.get_mut_child("devices").unwrap();
    let interface = dev.get_mut_child("interface").unwrap();
    put(interface, "mac", &[("address", MAC)]);
    put(
        interface.get_mut_child("portForward").unwrap(),
        "range",
        &[("start", &PORT.to_string())],
    );
    add_disk(dev, &c.path(ROOT)?, "vda", false)?;
    add_disk(dev, &c.path(DATA)?, "vdb", false)?;
    add_disk(dev, &c.path(SEED)?, "vdc", true)?;
    Ok(xml)
}
fn bootstrap(c: &Config, xml: &mut Element) -> Result<()> {
    let sys = put(xml, "sysinfo", &[("type", "smbios")]);
    let system = put(sys, "system", &[]);
    system.children.retain(|e| {
        !e.as_element()
            .is_some_and(|n| n.name == "entry" && attr(n, "name") == "serial")
    });
    system.children.push(XMLNode::Element(Element::parse(
        b"<entry name='serial'>ds=nocloud</entry>".as_slice(),
    )?));
    put(
        xml.get_mut_child("os").context("os")?,
        "smbios",
        &[("mode", "sysinfo")],
    );
    let dev = xml.get_mut_child("devices").context("devices")?;
    let interface = dev
        .children
        .iter_mut()
        .filter_map(XMLNode::as_mut_element)
        .find(|e| e.name == "interface" && attr(e, "type") == "user")
        .context("user net")?;
    put(interface, "mac", &[("address", MAC)]);
    let seed = c.path(SEED)?;
    dev.children.retain(|e| {
        !e.as_element()
            .is_some_and(|d| d.name == "disk" && Path::new(child(d, "source", "file")) == seed)
    });
    add_disk(dev, &seed, "vdc", true)
}
fn official(url: &reqwest::Url) -> bool {
    url.scheme() == "https" && url.host_str() == Some("cloud-images.ubuntu.com")
}
fn request(client: &Client, file: &str, limit: u64) -> Result<(Response, String)> {
    let r = client
        .get(format!("{URL}{file}"))
        .send()?
        .error_for_status()?;
    ensure!(official(r.url()) && r.content_length().unwrap_or_default() <= limit);
    let modified = r
        .headers()
        .get(LAST_MODIFIED)
        .and_then(|s| s.to_str().ok())
        .unwrap_or_default()
        .to_owned();
    Ok((r, modified))
}
impl Job {
    fn hash(&self, mut input: impl Read, mut output: impl Write, max: u64) -> Result<String> {
        let mut hash = Sha256::new();
        let mut buf = vec![0; 262144];
        let mut bytes = 0;
        loop {
            self.check()?;
            let n = input.read(&mut buf)?;
            if n == 0 {
                break;
            }
            bytes += n as u64;
            ensure!(bytes <= max);
            hash.update(&buf[..n]);
            output.write_all(&buf[..n])?;
        }
        Ok(format!("{:x}", hash.finalize()))
    }
    fn fetch(&self, c: &Config) -> Result<(PathBuf, String, String, u64)> {
        #[cfg(feature = "test-driver")]
        if let Some(file) = std::env::var_os("LAB_TEST_IMAGE") {
            let digest = self.hash(File::open(&file)?, std::io::sink(), 3 * GIB)?;
            let (dest, size) = self.cache(c, &digest, || Ok(File::open(file)?))?;
            return Ok((dest, digest, "fixture".into(), size));
        }
        let client = Client::builder()
            .timeout(Duration::from_secs(600))
            .connect_timeout(Duration::from_secs(20))
            .redirect(Policy::custom(|a| {
                if official(a.url()) && a.previous().len() < 5 {
                    a.follow()
                } else {
                    a.error("invalid redirect")
                }
            }))
            .build()?;
        let (sums, mut modified) = request(&client, "SHA256SUMS", 1 << 20)?;
        let mut text = String::new();
        sums.take((1 << 20) + 1).read_to_string(&mut text)?;
        ensure!(text.len() <= 1 << 20);
        let digest = text
            .lines()
            .find_map(|line| {
                let mut fields = line.split_whitespace();
                let hex = fields.next()?;
                let file = fields
                    .next()?
                    .trim_start_matches('*')
                    .trim_start_matches("./");
                (file == IMAGE && hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
                    .then(|| hex.to_lowercase())
            })
            .context("checksum")?;
        let (dest, size) = self.cache(c, &digest, || {
            let (response, mtime) = request(&client, IMAGE, 3 * GIB)?;
            if !mtime.is_empty() {
                modified = mtime;
            }
            Ok(response)
        })?;
        Ok((dest, digest, modified, size))
    }
    fn cache<R: Read>(
        &self,
        c: &Config,
        digest: &str,
        download: impl FnOnce() -> Result<R>,
    ) -> Result<(PathBuf, u64)> {
        let dest = c.path(format!("images/ubuntu-{digest}.img"))?;
        let size = if dest.try_exists()? {
            ensure!(self.hash(File::open(&dest)?, std::io::sink(), 3 * GIB)? == digest);
            self.size(&dest)?
        } else {
            let response = download()?;
            let mut temp = tempfile::NamedTempFile::new_in(c.path("images")?)?;
            ensure!(self.hash(response, &mut temp, 3 * GIB)? == digest);
            temp.as_file().sync_all()?;
            let size = self.size(temp.path())?;
            ensure!(size <= 16 * GIB);
            temp.persist_noclobber(&dest)?;
            size
        };
        ensure!(size <= 16 * GIB);
        Ok((dest, size))
    }
    fn seed(&self, c: &Config) -> Result<()> {
        let key = c.path("ssh/id_ed25519")?;
        let public = c.path("ssh/id_ed25519.pub")?;
        if !key.try_exists()? {
            ensure!(!public.try_exists()?);
            self.run(
                Command::new("ssh-keygen")
                    .args(["-q", "-t", "ed25519", "-N", "", "-C", "qemu-lab-mcp", "-f"])
                    .arg(&key),
                20,
            )?;
        }
        fs::set_permissions(&key, fs::Permissions::from_mode(0o600))?;
        let value = String::from_utf8(
            self.run(
                Command::new("ssh-keygen")
                    .args(["-y", "-P", "", "-f"])
                    .arg(&key),
                20,
            )?,
        )?;
        let value = value.trim();
        ensure!(value.starts_with("ssh-ed25519 ") && !value.contains(['\n', '\r']));
        if !public.try_exists()? {
            fs::write(public, format!("{value}\n"))?;
        }
        let tmp = tempfile::tempdir_in(c.path("tmp")?)?;
        let dir = tmp.path();
        fs::write(
            dir.join("user-data"),
            format!(
                "#cloud-config\nusers:\n  - default\n  - name: lab\n    groups: [sudo]\n    shell: /bin/bash\n    lock_passwd: true\n    sudo: ['ALL=(ALL) NOPASSWD:ALL']\n    ssh_authorized_keys: [{}]\nssh_pwauth: false\ndisable_root: true\npackage_update: true\npackages: [openssh-server]\n",
                serde_json::to_string(value)?
            ),
        )?;
        fs::write(
            dir.join("meta-data"),
            format!("instance-id: qemu-lab-{VM}\nlocal-hostname: {VM}\n"),
        )?;
        fs::write(
            dir.join("network-config"),
            format!(
                "version: 2\nethernets:\n  lab0:\n    match:\n      macaddress: '{MAC}'\n    dhcp4: true\n    dhcp6: false\n"
            ),
        )?;
        if executable("cloud-localds") {
            self.run(
                Command::new("cloud-localds").current_dir(dir).args([
                    "--network-config",
                    "network-config",
                    "seed.iso",
                    "user-data",
                    "meta-data",
                ]),
                60,
            )?;
        } else {
            self.run(
                Command::new("xorriso").current_dir(dir).args([
                    "-as",
                    "mkisofs",
                    "-output",
                    "seed.iso",
                    "-volid",
                    "cidata",
                    "-joliet",
                    "-rock",
                    "user-data",
                    "meta-data",
                    "network-config",
                ]),
                60,
            )?;
        }
        fs::rename(dir.join("seed.iso"), c.path(SEED)?)?;
        Ok(())
    }
    pub fn provision(&self, c: &Config, conn: &Connection, update: bool) -> Result<Value> {
        let root = c.path(ROOT)?;
        let data = c.path(DATA)?;
        let metadata = c.path("lab.json")?;
        if let Some(d) = conn.lookup()? {
            ensure!(state(&d)? == "shut off" && root.is_file());
            let mut meta = c.meta()?;
            let old = meta["image_sha256"].as_str().context("incomplete")?;
            ensure!(old.len() == 64 && old.bytes().all(|v| v.is_ascii_hexdigit()));
            let mut xml = Element::parse(d.get_xml_desc(2)?.as_bytes())?;
            let disks = attached(c, &xml)?;
            ensure!(disks.get("vda") == Some(&root));
            if !update {
                let base = c.path(format!("images/ubuntu-{old}.img"))?;
                ensure!(
                    meta["base_image"] == json!(base)
                        && self.hash(File::open(base)?, std::io::sink(), 3 * GIB)? == old
                );
                bootstrap(c, &mut xml)?;
                self.seed(c)?;
                define(conn, &xml)?;
                return Ok(json!({"status":"already-provisioned","vm":VM,"image_sha256":old}));
            }
            let (base, digest, modified, size) = self.fetch(c)?;
            if digest == old {
                return Ok(json!({"status":"already-current","vm":VM,"image_sha256":old}));
            }
            let name = format!(
                "before-image-update-{}-{}",
                &digest[..8],
                chrono::Utc::now().timestamp()
            );
            self.snapshot(
                c,
                &disks,
                &name,
                "Automatic disk copy before explicit Ubuntu image update",
            )?;
            capacity(
                self.account(c, &mut Default::default())?,
                self.size(&root)?,
                16 * GIB,
            )?;
            let tmp = tempfile::tempdir_in(c.path("tmp")?)?;
            let new = tmp.path().join("root");
            self.create_image(&new, 16 * GIB, Some(&base))?;
            meta.as_object_mut().context("metadata")?.extend(json!({"image_version":IMAGE,"image_sha256":digest,"image_last_modified":modified,"base_image":base,"image_virtual_size_bytes":size,"updated_at":chrono::Utc::now().to_rfc3339(),"pre_update_snapshot":name}).as_object().unwrap().clone());
            let new_meta = tmp.path().join("metadata");
            atomic(&new_meta, &meta)?;
            self.publish(c, tmp, vec![(new, root), (new_meta, metadata)])?;
            return Ok(
                json!({"status":"updated","vm":VM,"image_sha256":digest,"preserved_snapshot":name}),
            );
        }
        ensure!(
            !root.try_exists()?
                && !metadata.try_exists()?
                && !c.path(SEED)?.try_exists()?
                && fs::read_dir(c.path("disks")?)?.next().is_none(),
            "incomplete lab"
        );
        ensure!(
            cfg!(feature = "test-driver")
                || Path::new("/dev/kvm").exists()
                    && executable("passt")
                    && executable("qemu-system-x86_64")
                    && executable("qemu-img")
                    && executable("ssh-keygen")
                    && (executable("cloud-localds") || executable("xorriso"))
        );
        capacity(self.account(c, &mut Default::default())?, 0, 32 * GIB)?;
        let (base, digest, modified, size) = self.fetch(c)?;
        let tmp = tempfile::tempdir_in(c.path("tmp")?)?;
        let os = tmp.path().join("system");
        let test = tmp.path().join("data");
        self.create_image(&os, 16 * GIB, Some(&base))?;
        self.create_image(&test, 16 * GIB, None)?;
        let xml = template(c)?;
        self.seed(c)?;
        let result = (|| -> Result<()> {
            fs::hard_link(os, &root)?;
            fs::hard_link(test, &data)?;
            atomic(
                &metadata,
                &json!({"vm":VM,"image_version":IMAGE,"image_sha256":digest,"image_last_modified":modified,"base_image":base,"image_virtual_size_bytes":size,"created_at":chrono::Utc::now().to_rfc3339(),"profile":{"vcpus":2,"memory_mib":2560,"os_disk_gib":16,"test_disk_gib":16}}),
            )?;
            self.check()?;
            #[cfg(feature = "test-driver")]
            ensure!(
                std::env::var_os("LAB_FAIL_DEFINE").is_none(),
                "injected failure"
            );
            define(conn, &xml)
        })();
        if result.is_err() && conn.lookup()?.is_none() {
            for p in [root, data, metadata, c.path(SEED)?] {
                if p.try_exists()? {
                    fs::remove_file(p)?;
                }
            }
            bail!("provision failed")
        }
        result?;
        Ok(
            json!({"status":"provisioned","vm":VM,"image_sha256":digest,"image_last_modified":modified,"base_virtual_size_bytes":size,"autostart":false,"qemu_uri":URI}),
        )
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};
    #[test]
    fn profile_and_seed() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let c = Config(dir.path().into());
        c.prepare()?;
        let mut xml = template(&c)?;
        for name in [ROOT, DATA, SEED] {
            File::create(c.path(name)?)?;
        }
        for _ in 0..2 {
            bootstrap(&c, &mut xml)?;
            let dev = xml.get_child("devices").unwrap();
            assert_eq!(child(&xml, "memory", "unit"), "MiB");
            assert_eq!(xml.get_child("memory").unwrap().get_text().unwrap(), "2560");
            assert_eq!(xml.get_child("vcpu").unwrap().get_text().unwrap(), "2");
            let iface = dev.get_child("interface").unwrap();
            assert_eq!(child(iface, "mac", "address"), MAC);
            assert_eq!(child(iface, "portForward", "address"), "127.0.0.1");
            assert_eq!(child(iface, "backend", "type"), "passt");
            assert_eq!(attached(&c, &xml)?.len(), 2);
            assert_eq!(
                dev.children
                    .iter()
                    .filter_map(XMLNode::as_element)
                    .filter(
                        |d| child(d, "target", "dev") == "vdc" && d.get_child("readonly").is_some()
                    )
                    .count(),
                1
            );
            assert_eq!(
                xml.get_child("sysinfo")
                    .unwrap()
                    .get_child("system")
                    .unwrap()
                    .children
                    .len(),
                1
            );
        }
        let dev = xml.get_mut_child("devices").unwrap();
        add_disk(dev, Path::new("/outside.qcow2"), "vdd", false)?;
        assert!(attached(&c, &xml).is_err());
        Ok(())
    }
    #[test]
    fn invalid_downloads_and_cache_persistence() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let c = Config(tmp.path().into());
        c.prepare()?;
        let j = Job {
            ct: Default::default(),
            end: Instant::now() + Duration::from_secs(10),
        };
        let hash = format!("{:x}", Sha256::digest(b"bad"));
        assert!(j.cache(&c, &hash, || Ok(&b"different"[..])).is_err());
        assert!(j.cache(&c, &hash, || Ok(&b"bad"[..])).is_err());
        assert_eq!(fs::read_dir(c.path("images")?)?.count(), 0);
        let p = c.path(format!("images/ubuntu-{hash}.img"))?;
        fs::write(&p, b"bad")?;
        assert!(
            j.cache(&c, &hash, || -> Result<File> { panic!("cache miss") })
                .is_err()
        );
        assert!(p.is_file());
        Ok(())
    }
    #[test]
    fn image_origin_hash_and_bound() -> Result<()> {
        for (url, allow) in [
            (URL, true),
            ("http://cloud-images.ubuntu.com/", false),
            ("https://cloud-images.ubuntu.com.invalid/", false),
        ] {
            assert_eq!(official(&reqwest::Url::parse(url)?), allow);
        }
        let j = Job {
            ct: Default::default(),
            end: Instant::now() + Duration::from_secs(1),
        };
        assert_eq!(
            j.hash(&b"abc"[..], std::io::sink(), 3)?,
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert!(j.hash(&b"abc"[..], std::io::sink(), 2).is_err());
        Ok(())
    }
}
