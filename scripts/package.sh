#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
test "$(git branch --show-current)" = v1-rust
git diff --quiet HEAD
mkdir -p artifacts
dest=$(mktemp -d "$PWD/artifacts/package.XXXXXX")
git bundle create "$dest/v1-rust.bundle" refs/heads/v1-rust
git bundle verify "$dest/v1-rust.bundle"
cp target/release/qemu-lab-mcp target/kvm-smoke "$dest/"
mkdir "$dest/reports"
cp reports/{coverage.md,bench.json,bench.log,contract.json,disks.log,provision.log,limits.log,python.log,rust.log,lint.log,versions.txt,elf.txt} "$dest/reports/"
git rev-parse HEAD >"$dest/revision"
cd "$dest"
sha256sum qemu-lab-mcp kvm-smoke v1-rust.bundle revision reports/* >SHA256SUMS
tar czf ../qemu-lab-1.0.0.tar.gz SHA256SUMS qemu-lab-mcp kvm-smoke v1-rust.bundle revision reports
sha256sum ../qemu-lab-1.0.0.tar.gz
