root="$HOME/.cache/qemu-lab-build/root"
lib="$root/usr/lib/x86_64-linux-gnu"
export PATH="$HOME/.cargo/bin:$root/usr/bin:$PATH" CARGO_BUILD_JOBS=4
export PKG_CONFIG_SYSROOT_DIR="$root" PKG_CONFIG_PATH="$lib/pkgconfig"
export LIBRARY_PATH="$lib" LD_LIBRARY_PATH="$lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
pkg-config --modversion libvirt
virsh -c test:///default list --all
qemu-img --version
