use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    env,
    fs::{self, File, OpenOptions},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::{Component, Path, PathBuf},
};
pub const GIB: u64 = 1 << 30;
#[cfg(not(feature = "kvm-smoke"))]
pub const VM: &str = "ubuntu-lab";
#[cfg(feature = "kvm-smoke")]
pub const VM: &str = "ubuntu-lab-rc-smoke";
#[cfg(not(feature = "kvm-smoke"))]
pub const PORT: u16 = 2222;
#[cfg(feature = "kvm-smoke")]
pub const PORT: u16 = 32222;
pub const URI: &str = "qemu:///session";
pub const ROOT: &str = "vm/system.qcow2";
pub const SEED: &str = "vm/cloud-init.iso";
pub const DATA: &str = "disks/lab-test.qcow2";
#[derive(Clone)]
pub struct Config(pub PathBuf);
impl Config {
    pub fn init() -> Result<Self> {
        let home = PathBuf::from(env::var_os("HOME").context("HOME")?);
        let root = env::var_os("QEMU_LAB_HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".local/share/qemu-lab"));
        ensure!(
            root.is_absolute() && root.parent().is_some(),
            "QEMU_LAB_HOME inválido"
        );
        #[cfg(any(feature = "kvm-smoke", feature = "test-driver"))]
        ensure!(
            env::var_os("QEMU_LAB_HOME").is_some() && root != home.join(".local/share/qemu-lab"),
            "use a disposable home"
        );
        let cfg = Self(root);
        cfg.prepare()?;
        // Configure libvirt before starting Tokio or any other threads.
        unsafe {
            env::set_var("XDG_RUNTIME_DIR", cfg.0.join("runtime"));
            libc::umask(0o077);
        }
        virt::error::clear_error_callback();
        Ok(cfg)
    }
    pub fn prepare(&self) -> Result<()> {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&self.0)?;
        ensure!(self.0.canonicalize()? == self.0, "invalid root");
        for dir in [
            "runtime",
            "images",
            "vm",
            "disks",
            "snapshots",
            "imports",
            "exports",
            "ssh",
            "tmp",
        ] {
            let path = self.path(dir)?;
            if !path.exists() {
                fs::DirBuilder::new()
                    .mode(0o700)
                    .recursive(true)
                    .create(&path)?;
            }
            ensure!(path.is_dir());
        }
        Ok(())
    }
    pub fn path(&self, relative: impl AsRef<Path>) -> Result<PathBuf> {
        let mut p = self.0.clone();
        ensure!(p.canonicalize()? == p, "root changed");
        for comp in relative.as_ref().components() {
            ensure!(matches!(comp, Component::Normal(_)), "invalid path");
            p.push(comp);
            match p.symlink_metadata() {
                Ok(m) => ensure!(!m.is_symlink(), "symlink refused"),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
            }
        }
        Ok(p)
    }
    pub fn lock(&self, name: &str) -> Result<File> {
        let f = OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.path(name)?)?;
        f.try_lock().context("Laboratório ocupado")?;
        Ok(f)
    }
    pub fn meta(&self) -> Result<Value> {
        let p = self.path("lab.json")?;
        if !p.try_exists()? {
            return Ok(json!({}));
        }
        let v: Value = serde_json::from_reader(File::open(p)?)?;
        ensure!(v.is_object(), "lab.json inválido");
        Ok(v)
    }
    pub fn snapshots(&self) -> Result<Vec<Value>> {
        let mut out = vec![];
        for entry in fs::read_dir(self.path("snapshots")?)? {
            let e = entry?;
            if !e.file_type()?.is_dir() {
                continue;
            }
            let name = e.file_name();
            let n = name.to_str().context("snapshot name")?;
            if n.starts_with('.') {
                continue;
            }
            valid(n, 64)?;
            let p = self.path(format!("snapshots/{n}/snapshot.json"))?;
            if p.is_file() {
                let v: Value = serde_json::from_reader(File::open(p)?)?;
                ensure!(v["name"] == n && v["disks"].is_array());
                out.push(v);
            }
        }
        out.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
        Ok(out)
    }
}
pub fn valid(s: &str, len: usize) -> Result<()> {
    ensure!(
        s.len() <= len
            && s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
            && s.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c)),
        "Nome inválido"
    );
    Ok(())
}
pub fn atomic(p: &Path, v: &Value) -> Result<()> {
    let dir = p.parent().context("parent")?;
    let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
    tmp.as_file()
        .set_permissions(std::os::unix::fs::PermissionsExt::from_mode(0o600))?;
    serde_json::to_writer_pretty(&mut tmp, v)?;
    tmp.as_file().sync_all()?;
    tmp.persist(p)?;
    File::open(dir)?.sync_all()?;
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{PermissionsExt, symlink};
    #[test]
    fn names_and_paths() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let c = Config(dir.path().into());
        c.prepare()?;
        for len in [64, 128] {
            for bad in ["", "..", "x/ab", "über", "_abc", "\n", "x\0", "a ", ".foo"] {
                assert!(valid(bad, len).is_err());
            }
            assert!(valid(&"a".repeat(len + 1), len).is_err());
            valid(&"a".repeat(len), len)?;
            valid("a.b-_9", len)?;
        }
        symlink("/tmp", c.path("disks/bad")?)?;
        for path in ["disks/bad/sub.qcow2", "../x", "/tmp/a"] {
            assert!(c.path(path).is_err());
        }
        Ok(())
    }
    #[test]
    fn private_atomic_metadata_and_process_lock() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let c = Config(dir.path().into());
        c.prepare()?;
        let file = c.path("lab.json")?;
        for v in ["[]", "null", "not-json"] {
            fs::write(&file, v)?;
            assert!(c.meta().is_err());
        }
        let v = json!({"version":1});
        atomic(&file, &v)?;
        assert_eq!(c.meta()?, v);
        assert_eq!(file.metadata()?.permissions().mode() & 0o777, 0o600);
        let lock = c.lock("test.lock")?;
        assert!(c.lock("test.lock").is_err());
        drop(lock);
        c.lock("test.lock")?;
        Ok(())
    }
}
