#!/usr/bin/env bash
# Build btmtk.ko against a kernel.org release, for the CI kernel matrix.
#
# usage: build-against-kernel.sh <kernel-version> <tarball-sha256> [workdir]
#
# Downloads linux-<version>.tar.xz, checks it against the given SHA-256,
# configures it with the MediaTek Bluetooth USB driver enabled, runs
# `make modules_prepare`, and then builds this module out of tree.
#
# A prepared tree has no Module.symvers, so modpost cannot resolve the kernel
# symbols the module imports. KBUILD_MODPOST_WARN=1 turns those into warnings.
# This proves that the source compiles and links into a .ko for that kernel;
# it does not prove that the imported symbols exist there.
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
	echo "usage: $0 <kernel-version> <tarball-sha256> [workdir]" >&2
	exit 2
fi

version="$1"
sha256="$2"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="${3:-${RUNNER_TEMP:-${TMPDIR:-/var/tmp}}/mt7925-kernel-build}"

if [[ ! "$version" =~ ^([0-9]+)\.[0-9]+(\.[0-9]+)?$ ]]; then
	echo "error: '$version' is not a kernel release such as 6.12.121" >&2
	exit 2
fi
major="${BASH_REMATCH[1]}"

tarball="linux-$version.tar.xz"
url="https://cdn.kernel.org/pub/linux/kernel/v$major.x/$tarball"
kdir="$work/linux-$version"

mkdir -p "$work"
if [[ ! -f "$work/$tarball" ]]; then
	curl --fail --silent --show-error --location --retry 3 \
		--output "$work/$tarball.part" "$url"
	mv "$work/$tarball.part" "$work/$tarball"
fi
echo "$sha256  $work/$tarball" | sha256sum --check --quiet -

rm -rf "$kdir"
tar -C "$work" -xf "$work/$tarball"

jobs="$(nproc)"
make -C "$kdir" -s defconfig
# BT_HCIBTUSB_MTK selects BT_MTK. The module needs both: without BT_MTK,
# btmtk.h supplies inline stubs that btmtk.c would redefine, and without
# BT_HCIBTUSB_MTK the USB recovery path is compiled out.
"$kdir/scripts/config" --file "$kdir/.config" \
	--enable USB --module BT --module BT_HCIBTUSB --enable BT_HCIBTUSB_MTK
make -C "$kdir" -s olddefconfig
grep -E '^CONFIG_BT_MTK=[ym]$' "$kdir/.config"
grep -E '^CONFIG_BT_HCIBTUSB_MTK=y$' "$kdir/.config"
# Both settings must build. Linux 6.4 only declares hdev->dump with
# CONFIG_DEV_COREDUMP, and defconfig leaves it off there.
grep -E '^(# )?CONFIG_DEV_COREDUMP[= ]' "$kdir/.config" || echo "CONFIG_DEV_COREDUMP is not set"
make -C "$kdir" -s -j"$jobs" modules_prepare

prepared="$(make -C "$kdir" -s kernelrelease)"
if [[ "$prepared" != "$version"* ]]; then
	echo "error: prepared tree reports $prepared, expected $version" >&2
	exit 1
fi

make -C "$kdir" M="$repo" clean
make -C "$kdir" M="$repo" -j"$jobs" KBUILD_MODPOST_WARN=1 modules

ko="$repo/btmtk.ko"
if [[ ! -f "$ko" ]]; then
	echo "error: $ko was not produced" >&2
	exit 1
fi

# The module must have been built for this kernel and must contain the USB
# path. Read the strings directly so the check does not depend on kmod.
if ! grep -a -q "vermagic=$prepared " "$ko"; then
	echo "error: btmtk.ko vermagic does not name $prepared" >&2
	exit 1
fi
if ! grep -a -q "btmtk_usb_setup" "$ko"; then
	echo "error: btmtk.ko has no USB setup path; CONFIG_BT_HCIBTUSB_MTK was not applied" >&2
	exit 1
fi

echo "ok: btmtk.ko builds against Linux $prepared"
make -C "$kdir" M="$repo" clean
