#!/bin/sh
# Build a stripped Linux CPU reference. Do not call the resulting binary.
set -eu
source_dir=$(realpath -e "${1:?Pass a source directory}")
output=$(realpath -m "${2:?Pass a new output directory}")
mkdir "$output"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
src="$work/src"
cp -R "$source_dir" "$src"
build="$work/build"
cmake -S "$src" -B "$build" -GNinja -DCMAKE_BUILD_TYPE=Release \
    -DUSE_BACKEND=EIGEN -DNO_GIT_REVISION=1 -DUSE_AVX2=ON
cmake --build "$build" --target katago -j 2
strip -o "$output/katagomo-linux" "$build/katago"
