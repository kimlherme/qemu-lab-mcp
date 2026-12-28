#!/usr/bin/env bash
# Run from the build host only. Build the test variants before the production executable.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mkdir -p reports
python3 scripts/coverage.py >reports/coverage.md
exec 9>reports/check.lock
flock -n 9
source scripts/remote-env.sh
test "$(df -Pk . | awk 'NR==2{print $4}')" -gt 8388608
test "$(df -Pk /tmp | awk 'NR==2{print $4}')" -gt 5242880
{ rustc -Vv; cargo -V; pkg-config --modversion libvirt; qemu-img --version; } >reports/versions.txt
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v >reports/python.log 2>&1
uv pip install asyncssh==2.25.0
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings 2>&1 | tee reports/lint.log
cargo test --workspace --locked 2>&1 | tee reports/rust.log
cargo build --release --locked --features test-driver
cp target/release/qemu-lab-mcp target/driver
cargo build --release --locked --features kvm-smoke
cp target/release/qemu-lab-mcp target/kvm-smoke
cargo build --release --locked --bin qemu-lab-mcp
python3 scripts/contract.py target/driver 2>reports/contract.err
python3 scripts/disks.py target/driver >reports/disks.log 2>&1
python3 scripts/provision.py target/driver >reports/provision.log 2>&1
.venv/bin/python scripts/limits.py target/driver >reports/limits.log 2>&1
cargo bench --locked --bench mcp_stdio 2>&1 | tee reports/bench.log
readelf -d target/release/qemu-lab-mcp >reports/elf.txt
if grep -E 'RPATH|RUNPATH' reports/elf.txt; then exit 1; fi
sha256sum target/release/qemu-lab-mcp target/kvm-smoke target/driver
