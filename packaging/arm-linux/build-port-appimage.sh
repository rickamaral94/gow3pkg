#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Port AppImage packer used when the nixport host repository's scripts/build-port-appimage.sh
# is not available (it is no longer published in zFitness/nixport; build.sh falls back to this
# file). Same contract as the host's packer, as far as packaging/arm-linux/build.sh and
# deploy.sh rely on it:
#
#   build-port-appimage.sh <AppDir> <output.AppImage>
#
#   1. glibc ceiling: no ELF in the AppDir may need a GLIBC_x.y symbol version above
#      NXP_MAX_GLIBC (the rootfs's glibc; build.sh derives it from the sysroot).
#   2. exclusion list: libraries the host rootfs provides (driver, display, audio, glibc)
#      must not be in the AppDir.
#   3. AppImage type 2: the official AppImage type2-runtime for aarch64, then a squashfs of the
#      AppDir appended at the runtime's end (the offset deploy.sh and the host extract from).
#
# The runtime is downloaded once to .local-deps/appimage/ and checked against
# SPARTAN_APPIMAGE_RUNTIME_SHA256; SPARTAN_APPIMAGE_RUNTIME points at a local copy instead.
set -euo pipefail
appdir=${1:?usage: build-port-appimage.sh <AppDir> <output.AppImage>}
output=${2:?usage: build-port-appimage.sh <AppDir> <output.AppImage>}
here=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(cd -- "$here/../.." && pwd)
die() { echo "build-port-appimage: $*" >&2; exit 1; }
[[ -x $appdir/AppRun ]] || die "$appdir/AppRun missing or not executable"

# ---- runtime -------------------------------------------------------------------------------
runtime_url=${SPARTAN_APPIMAGE_RUNTIME_URL:-https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-aarch64}
runtime_sha=${SPARTAN_APPIMAGE_RUNTIME_SHA256:-}
runtime=${SPARTAN_APPIMAGE_RUNTIME:-}
if [[ -z $runtime ]]; then
    runtime=$root/.local-deps/appimage/runtime-aarch64
    if [[ ! -s $runtime ]]; then
        mkdir -p "$(dirname "$runtime")"
        curl -fsSL --retry 3 -o "$runtime.part" "$runtime_url"
        mv "$runtime.part" "$runtime"
    fi
fi
[[ -s $runtime ]] || die "runtime not found: $runtime"
if [[ -n $runtime_sha ]]; then
    echo "$runtime_sha  $runtime" | sha256sum -c --quiet - || die "runtime checksum mismatch ($runtime)"
fi
# Type 2 magic: "AI" 0x02 at offset 8 of the runtime's ELF header.
magic=$(od -An -tx1 -j8 -N3 "$runtime" | tr -d ' \n')
[[ $magic == 414902 ]] || die "runtime has no AppImage type 2 magic (got $magic)"
elf_machine=$(od -An -tu2 -j18 -N2 "$runtime" | tr -d ' \n')
[[ $elf_machine == 183 ]] || die "runtime is not aarch64 (e_machine $elf_machine)"

# ---- glibc ceiling -------------------------------------------------------------------------
readelf_tool=$(command -v llvm-readelf || command -v readelf || true)
[[ -n $readelf_tool ]] || die "readelf not found"
if [[ -n ${NXP_MAX_GLIBC:-} ]]; then
    over=""
    while IFS= read -r -d '' file; do
        [[ $(head -c4 "$file" | od -An -tx1 | tr -d ' \n') == 7f454c46 ]] || continue
        while read -r version; do
            if [[ $(printf '%s\n%s\n' "$version" "$NXP_MAX_GLIBC" | sort -V | tail -n1) != "$NXP_MAX_GLIBC" ]]; then
                over="$over ${file#$appdir/}:GLIBC_$version"
            fi
        done < <("$readelf_tool" -V "$file" 2>/dev/null | grep -o 'GLIBC_[0-9][0-9.]*' | sed 's/^GLIBC_//' | sort -u)
    done < <(find "$appdir" -type f -print0)
    [[ -z $over ]] || die "glibc ceiling $NXP_MAX_GLIBC exceeded:$over"
    echo "    glibc ceiling $NXP_MAX_GLIBC: OK"
fi

# ---- exclusion list (the same one build.sh bundles against) --------------------------------
excluded='^(ld-linux.*|libc|libm|libdl|librt|libpthread|libresolv|libutil|libnsl|libanl|libvulkan|libGL|libGLX|libGLdispatch|libEGL|libOpenGL|libgbm|libdrm.*|libX11|libX11-xcb|libxcb.*|libXau|libXdmcp|libXext|libXfixes|libXrender|libXi|libXcursor|libXrandr|libwayland-.*|libasound|libudev|libpulse.*|libfontconfig|libfreetype|libOpenCL|libva.*|libvdpau|libvpl|libnvidia-.*|libcuda|libz|libXss|libxkbcommon.*)\.so'
while IFS= read -r -d '' lib; do
    name=$(basename -- "$lib")
    [[ $name =~ $excluded ]] && die "host-provided library in the package: ${lib#$appdir/}"
done < <(find "$appdir" -name '*.so*' -print0)

# ---- squashfs + runtime --------------------------------------------------------------------
command -v mksquashfs >/dev/null || die "mksquashfs not found (squashfs-tools)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# gzip: the compression every squashfs reader supports (the runtime, unsquashfs, the host).
mksquashfs "$appdir" "$work/image.squashfs" -root-owned -noappend -comp gzip -quiet >/dev/null
mkdir -p "$(dirname "$output")"
cat "$runtime" "$work/image.squashfs" > "$output.part"
chmod 755 "$output.part"
mv "$output.part" "$output"
echo "    AppImage: $output (runtime $(stat -c%s "$runtime") bytes + squashfs $(stat -c%s "$work/image.squashfs") bytes)"
