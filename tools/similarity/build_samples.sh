#!/bin/sh
# Only compile and inspect the resulting files.
set -eu
source_dir=$(realpath -e "${1:?Pass a source directory}")
output=$(realpath -m "${2:?Pass a new output directory}")
mkdir "$output"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
src="$work/src"
cp -R "$source_dir" "$src"
for variant in O2 O3 edited; do
    flags="-$variant -DNDEBUG"
    if [ "$variant" = edited ]; then
        # Change time allocation in the private copy and reorder functions at link time.
        sed -i 's/float XShift = 50/float XShift = 36/;s/basic + openingBonus/basic * (1 + openingBonus)/' "$src/search/timecontrol.cpp"
        flags="-O2 -DNDEBUG -ffunction-sections -Wl,--sort-section=name"
    fi
    build="$work/$variant"
    cmake -S "$src" -B "$build" -GNinja -DCMAKE_BUILD_TYPE=Release \
        "-DCMAKE_CXX_FLAGS_RELEASE=$flags" -DUSE_AVX512=OFF -DUSE_VNNI=OFF \
        -DUSE_SSE=ON -DUSE_AVX2=ON -DUSE_BMI2=ON -DNO_COMMAND_MODULES=ON
    cmake --build "$build" -j 2
    strip -o "$output/rapfi-$variant" "$build/pbrain-rapfi"
    if [ "$variant" != edited ]; then
        ld -r -o "$output/search-$variant.o" "$build"/CMakeFiles/rapfi.dir/search/ab/*.o \
            "$build"/CMakeFiles/rapfi.dir/search/*.o
    fi
done
