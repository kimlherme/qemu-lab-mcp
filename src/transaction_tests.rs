use super::*;
use serde_json::json;
use std::time::{Duration, Instant};

#[test]
fn restart_reverts_whole_set_and_commit_preserves_new_set() -> Result<()> {
    let home = tempfile::tempdir()?;
    let cfg = Config(home.path().into());
    cfg.prepare()?;
    let job = Job {
        ct: Default::default(),
        end: Instant::now() + Duration::from_secs(30),
    };
    let tmp = tempfile::tempdir_in(cfg.path("tmp")?)?;
    let mut changes = vec![];
    for (i, name) in [ROOT, DATA].iter().enumerate() {
        let target = cfg.path(name)?;
        fs::write(&target, [i as u8])?;
        fs::hard_link(&target, tmp.path().join(format!("old-{i}")))?;
        let from = tmp.path().join(i.to_string());
        fs::write(&from, [9])?;
        changes.push((from, target));
    }
    let dir = tmp.keep();
    atomic(
        &cfg.path("transaction.json")?,
        &json!({"directory":dir.file_name().unwrap().to_str(),"targets":[ROOT,DATA],"committed":false}),
    )?;
    fs::rename(&changes[0].0, &changes[0].1)?;
    let restarted = Config(home.path().into());
    recover(&restarted)?;
    recover(&restarted)?;
    assert_eq!(fs::read(cfg.path(ROOT)?)?, [0]);
    assert_eq!(fs::read(cfg.path(DATA)?)?, [1]);
    let tmp = tempfile::tempdir_in(cfg.path("tmp")?)?;
    for (i, (from, _)) in changes.iter_mut().enumerate() {
        *from = tmp.path().join(i.to_string());
        fs::write(&from, [9])?;
    }
    job.publish(&cfg, tmp, changes)?;
    for name in [ROOT, DATA] {
        assert_eq!(fs::read(cfg.path(name)?)?, [9]);
    }
    Ok(())
}
