// Keep every old inode reachable until the commit marker is durable.
// Recovery is repeatable even when interrupted during the rollback itself.
use crate::{config::*, job::Job};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File},
    path::{Path, PathBuf},
};

#[derive(Serialize, Deserialize)]
struct Journal {
    directory: String,
    targets: Vec<PathBuf>,
    committed: bool,
}

fn sync(p: &Path) -> Result<()> {
    File::open(p)?.sync_all()?;
    Ok(())
}
fn destination(cfg: &Config, relative: &Path) -> Result<PathBuf> {
    let path = cfg.path(relative)?;
    ensure!(
        relative == Path::new("lab.json")
            || relative == Path::new(ROOT)
            || (relative.parent() == Some(Path::new("disks"))
                && relative.extension().is_some_and(|s| s == "qcow2"))
    );
    ensure!(path.is_file());
    Ok(path)
}
pub fn recover(cfg: &Config) -> Result<()> {
    let record = cfg.path("transaction.json")?;
    if !record.try_exists()? {
        return Ok(());
    }
    let j: Journal = serde_json::from_reader(File::open(&record)?)?;
    ensure!(
        j.directory.starts_with(".tmp")
            && j.directory
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'.')
            && j.directory.len() > 4
    );
    let dir = cfg.path(format!("tmp/{}", j.directory))?;
    if !j.committed {
        for (i, rel) in j.targets.iter().enumerate() {
            let to = destination(cfg, rel)?;
            let old = dir.join(format!("old-{i}"));
            ensure!(old.symlink_metadata()?.is_file());
            let temp = dir.join(format!("rollback-{i}"));
            if temp.try_exists()? {
                fs::remove_file(&temp)?;
            }
            fs::hard_link(old, &temp)?;
            fs::rename(temp, &to)?;
            sync(to.parent().context("parent")?)?;
        }
    }
    fs::remove_file(record)?;
    sync(&cfg.0)?;
    fs::remove_dir_all(dir)?;
    Ok(())
}
impl Job {
    pub fn publish(
        &self,
        cfg: &Config,
        tmp: tempfile::TempDir,
        changes: Vec<(PathBuf, PathBuf)>,
    ) -> Result<()> {
        let record = cfg.path("transaction.json")?;
        ensure!(!record.try_exists()? && !changes.is_empty());
        ensure!(tmp.path().parent() == Some(cfg.path("tmp")?.as_path()));
        let mut j = Journal {
            directory: tmp
                .path()
                .file_name()
                .and_then(|s| s.to_str())
                .context("tmp")?
                .into(),
            targets: vec![],
            committed: false,
        };
        for (i, (from, to)) in changes.iter().enumerate() {
            self.check()?;
            let rel = to.strip_prefix(&cfg.0)?;
            ensure!(from.parent() == Some(tmp.path()) && destination(cfg, rel)? == *to);
            sync(from)?;
            fs::hard_link(to, tmp.path().join(format!("old-{i}")))?;
            j.targets.push(rel.to_path_buf());
        }
        sync(tmp.path())?;
        sync(&cfg.path("tmp")?)?;
        let result = atomic(&record, &serde_json::to_value(&j)?);
        if record.try_exists()? {
            let _ = tmp.keep();
        }
        result?;
        let result = (|| -> Result<()> {
            for (from, to) in &changes {
                self.check()?;
                fs::rename(from, to)?;
                sync(to.parent().context("parent")?)?;
                #[cfg(feature = "test-driver")]
                if std::env::var_os("LAB_CRASH_AFTER_FIRST").is_some() {
                    std::process::exit(86);
                }
                self.checkpoint("publish")?;
            }
            self.check()?;
            j.committed = true;
            atomic(&record, &serde_json::to_value(&j)?)
        })();
        recover(cfg)?;
        result
    }
}

#[cfg(test)]
#[path = "transaction_tests.rs"]
mod tests;
