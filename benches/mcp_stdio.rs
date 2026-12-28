use std::process::Command;
fn main() {
    let result = Command::new(".venv/bin/python")
        .arg("scripts/bench.py")
        .status()
        .expect("benchmark client");
    assert!(result.success());
}
