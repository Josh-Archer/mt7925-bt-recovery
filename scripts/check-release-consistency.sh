#!/usr/bin/env bash
# Check that one release version is named everywhere it is written down.
#
# usage: check-release-consistency.sh [tag]
#
# Compares PACKAGE_VERSION in dkms.conf with VERSION in btmtk.c and with every
# source path and `dkms -v` argument in README.md. Given a tag (v0.2.1 or
# refs/tags/v0.2.1), the tag must name that version too.
#
# REPO_ROOT overrides the tree to check; the tests use it.
set -euo pipefail

if [[ $# -gt 1 ]]; then
	echo "usage: $0 [tag]" >&2
	exit 2
fi

root="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
tag="${1:-}"
failed=0

fail() {
	echo "error: $*" >&2
	failed=1
}

mapfile -t dkms < <(sed -n 's/^PACKAGE_VERSION="\([^"]*\)"$/\1/p' "$root/dkms.conf")
if [[ ${#dkms[@]} -ne 1 ]]; then
	echo "error: dkms.conf must set PACKAGE_VERSION exactly once" >&2
	exit 1
fi
version="${dkms[0]}"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
	echo "error: dkms.conf PACKAGE_VERSION '$version' is not MAJOR.MINOR.PATCH" >&2
	exit 1
fi

mapfile -t module < <(sed -n 's/^#define[[:space:]]\{1,\}VERSION[[:space:]]\{1,\}"\([^"]*\)"$/\1/p' "$root/btmtk.c")
if [[ ${#module[@]} -ne 1 ]]; then
	fail "btmtk.c must define VERSION exactly once"
elif [[ "${module[0]}" != "$version" ]]; then
	fail "btmtk.c VERSION is ${module[0]}, dkms.conf PACKAGE_VERSION is $version"
fi

# DKMS keys an install by name and version, so a stale README path or -v
# argument installs the wrong tree or fails outright.
mapfile -t readme < <(
	grep -oE '(/usr/src/mt7925-bt-recovery-|-m mt7925-bt-recovery -v )[0-9]+(\.[0-9]+)*' "$root/README.md" |
		grep -oE '[0-9]+(\.[0-9]+)*$' | sort -u
)
if [[ ${#readme[@]} -eq 0 ]]; then
	fail "README.md names no version in its install steps"
fi
for found in "${readme[@]}"; do
	if [[ "$found" != "$version" ]]; then
		fail "README.md names version $found, dkms.conf PACKAGE_VERSION is $version"
	fi
done

if [[ -n "$tag" ]]; then
	tag="${tag#refs/tags/}"
	if [[ "$tag" != "v$version" ]]; then
		fail "tag $tag does not match v$version from dkms.conf"
	fi
fi

if [[ $failed -ne 0 ]]; then
	exit 1
fi
echo "ok: version $version is consistent${tag:+ with tag $tag}"
