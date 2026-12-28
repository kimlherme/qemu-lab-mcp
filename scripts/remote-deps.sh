#!/usr/bin/env bash
set -euo pipefail
umask 077
base="$HOME/.cache/qemu-lab-build"
mkdir -p "$base"/{lists/partial,archives/partial,root,empty}
cd "$base"
printf '%s\n' 'deb [arch=amd64 signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://deb.debian.org/debian trixie main' >sources.list
opts=(-o Dir::Etc::sourcelist="$base/sources.list" -o Dir::Etc::sourceparts="$base/empty"
      -o Dir::State::lists="$base/lists" -o Dir::Cache="$base" -o Dir::Cache::archives="$base/archives"
      -o Dir::State::extended_states="$base/extended_states" -o Dir::Log="$base"
      -o Debug::NoLocking=true -o Acquire::Languages=none)
exec 9>apt.lock
flock 9
apt-get "${opts[@]}" update --error-on=any
apt-get "${opts[@]}" --no-install-recommends --download-only -y install libvirt-dev libvirt0 libvirt-clients qemu-utils xorriso
for deb in archives/*.deb; do dpkg-deb -x "$deb" root; done
for link in root/usr/lib/x86_64-linux-gnu/libvirt.so{,.0}; do
  [[ -f "$link" && "$(realpath "$link")" == "$base/root/"* ]]
done
