#!/bin/bash
# Compile independent stripped controls from local, reviewed source snapshots.
# The only project tool run here generates PentaZen's C headers. No engine is run.
set -euo pipefail
rapfi=$(realpath -e "${1:?Rapfi source directory}")
penta=$(realpath -e "${2:?PentaZen src directory}")
cresto=$(realpath -e "${3:?Cresto src directory}")
out=$(realpath -e "${4:?Output directory containing the Rapfi GCC builds}")
test -f "$out/search-O2.o"
for name in penta-static penta-O2 penta-clang rapfi-clang cresto-static cresto-O2 mixed.o common.so; do
    if [ -e "$out/$name" ]; then echo "Already present: $name" >&2; exit 1; fi
done
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
cp -R "$penta" src
cp -R "$cresto" cresto
cp -R "$rapfi" Rapfi
for key in f s; do
    rule=FREESTYLE
    if [ "$key" = s ]; then rule=STANDARD; fi
    sed "s/TARGET_RULE/$rule/g" src/pattern/main.cpp |
        g++ -std=c++17 -O2 -include cstdint -Isrc/pattern src/pattern/line.cpp -x c++ - -o pattern
    ./pattern > "src/pattern_15$key.h"
done
flags=(-O2 -DNDEBUG -include cstdint -std=c++17 -pthread -s)
g++ "${flags[@]}" src/*.cpp -o "$out/penta-O2"
g++ "${flags[@]}" -static src/*.cpp -o "$out/penta-static"
clang++ "${flags[@]}" src/*.cpp -o "$out/penta-clang"

mkdir objects
(
    cd objects
    # Match the benchmark build. These executables are for static analysis only.
    find ../cresto -name '*.cpp' -print0 | xargs -0 -P 4 -n 1 g++ -O2 -DNDEBUG -I../cresto -std=c++20 \
        -DCRESTO_VERSION='"0.1.0"' -DCRESTO_MAX_NODES_PER_MOVE=0 -DCRESTO_MAX_TIME_PER_MOVE_MS=0 -c
    g++ ./*.o -pthread -s -o "$out/cresto-O2"
    g++ ./*.o -pthread -s -static -o "$out/cresto-static"
    ld -r -o "$out/mixed.o" ./*.o "$out/search-O2.o"
)
cp -L /usr/lib/x86_64-linux-gnu/libsqlite3.so.0 "$out/common.so"

CC=clang CXX=clang++ cmake -S Rapfi -B clang -GNinja -DCMAKE_BUILD_TYPE=Release \
    "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -DNDEBUG" -DUSE_AVX512=OFF -DUSE_VNNI=OFF \
    -DUSE_SSE=ON -DUSE_AVX2=ON -DUSE_BMI2=ON -DNO_COMMAND_MODULES=ON
cmake --build clang --target rapfi -j 4
strip -o "$out/rapfi-clang" clang/pbrain-rapfi
