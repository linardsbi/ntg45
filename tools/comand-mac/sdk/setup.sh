#!/bin/sh
# Build a freestanding little-endian SH4 C compiler on macOS with Command Line Tools.
set -eu
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
prefix=$root/target/comand-mac/sdk-toolchain
work=$root/target/comand-mac/sdk-toolchain-build
mkdir -p "$prefix/bin" "$work"
cd "$work"
export PATH="$prefix/bin:$PATH" LC_ALL=C CC=clang CXX=clang++

fetch() {
    archive=${1##*/}
    source=${archive%.tar.*}
    if [ ! -f "$archive" ]; then
        curl -fL --retry 3 "https://ftp.gnu.org/gnu/$1" -o "$archive.part"
        mv "$archive.part" "$archive"
    fi
    printf '%s  %s\n' "$2" "$archive" | shasum -a 256 -c -
    if [ ! -f "$source/.unpacked" ]; then
        nice -n 10 tar -xf "$archive"
        touch "$source/.unpacked"
    fi
}

build() {
    echo "Building $*"
    nice -n 10 make -j4 MAKEINFO=true "$@" >"$1.log" 2>&1 || {
        tail -n 40 "$1.log" >&2
        echo "See $PWD/$1.log" >&2
        exit 1
    }
}

fetch binutils/binutils-2.44.tar.xz ce2017e059d63e67ddb9240e9d4ec49c2893605035cd60e92ad53177f4377237
mkdir -p build-bin
(
    cd build-bin
    export CFLAGS="-O1 -g0 -Wno-error=implicit-function-declaration" CXXFLAGS="-O1 -g0"
    [ -f Makefile ] || ../binutils-2.44/configure --target=sh-elf --prefix="$prefix" \
        --disable-nls --disable-werror --disable-gdb --disable-sim --disable-gprofng \
        --disable-gprof --without-zstd --disable-install-libbfd --with-system-zlib
    build all-binutils all-gas all-ld
    build install-binutils install-gas install-ld
)

fetch gcc/gcc-14.2.0/gcc-14.2.0.tar.xz a7b39bc69cbf9e25826c5a60ab26477001f7c08d85cec04bc0e29cabed6f3cc9
fetch gmp/gmp-6.3.0.tar.xz a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898
fetch mpfr/mpfr-4.2.1.tar.xz 277807353a6726978996945af13e52829e3abd7a9a5b7fb2793894e18f1fcbb2
fetch mpc/mpc-1.3.1.tar.gz ab642492f5cf882b74aa0cb730cd410a81edcdbec895183ce930e706c1c759b8
for dep in gmp-6.3.0 mpfr-4.2.1 mpc-1.3.1; do
    [ -d "gcc-14.2.0/${dep%%-*}" ] || ln -s "../$dep" "gcc-14.2.0/${dep%%-*}"
done

mkdir -p build-gcc
(
    cd build-gcc
    export CFLAGS="-O0 -g0 -Wno-error=implicit-function-declaration" CXXFLAGS="-O0 -g0"
    # Limit the assembler to SH4 except for GCC's separate SH4A cache helper.
    [ -f Makefile ] || ../gcc-14.2.0/configure --target=sh-elf --prefix="$prefix" \
        --with-cpu=sh4 --with-endian=little --with-multilib-list=m4,m4-nofpu \
        --with-specs='%{!D__FORCE_SH4A__:%{m4-nofpu:-Wa,--isa=sh4-nofpu} %{m4:-Wa,--isa=sh4}}' \
        --without-headers --with-newlib --enable-languages=c --disable-bootstrap \
        --disable-shared --disable-nls --disable-werror --with-system-zlib --without-zstd \
        --without-isl --disable-lto --disable-libssp --disable-libquadmath --disable-libgomp \
        --disable-libatomic --disable-libsanitizer --disable-plugin --disable-libstdcxx \
        --enable-checking=release
    build all-gcc
    build install-gcc
    build all-target-libgcc
    build install-target-libgcc
)

# A 64-bit divide requires the target runtime, so this also tests libgcc selection.
for cpu in m4 m4-nofpu; do
    sh-elf-gcc -ml "-$cpu" -ffreestanding -Os -nostdlib -Wl,-e,_entry,-Ttext,0x10000 \
        -o "$cpu.elf" -x c - -lgcc <<'C'
#include <stdint.h>
uint64_t entry(uint64_t a, uint64_t b) { return a / b; }
C
    sh-elf-objdump -f "$cpu.elf" | grep 'file format elf32-shl'
    sh-elf-readelf -h "$cpu.elf" | grep "Flags:.* sh${cpu#m}$"
    sh-elf-nm "$cpu.elf" | grep ' T _entry$'
done
echo "Installed $prefix/bin/sh-elf-gcc"
