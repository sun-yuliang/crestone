#!/bin/bash
# Build a pinned source archive in a new WSL 2 directory.
set -euo pipefail
export LC_ALL=C TZ=UTC
umask 022
test "$(uname -m)" = x86_64
archive=$(realpath -e "${1:?Pass the Cresto source tarball}")
mkdir "${2:?Pass a new build directory}"
cd "$2"
mkdir src
tar -xf "$archive" -C src
sha256sum "$archive" src/src/eval/light/*weights.h src/src/eval/light/kernel_model.h src/src/eval/order_weights.h

# Match int64_t across Windows and Linux. Keep the two players within the
# sandbox budget, and reserve stdout for protocol responses.
cd src/src
grep -Fq 'const auto value = std::max(0LL, raw' eval/light/readout.cpp
sed -i 's/const auto value = std::max(0LL, raw/const std::int64_t value = std::max(0LL, raw/' eval/light/readout.cpp
grep -Fq 'engine_.set_memory_limit(bytes);' protocol/gomocup.cpp
test "$(grep -Fc 'write_search_message(output_,' protocol/gomocup.cpp)" = 2
sed -i -e '/^#include <istream>/a #include <iostream>' \
    -e 's/engine_\.set_memory_limit(bytes);/engine_.set_memory_limit(std::min<std::uint64_t>(bytes, 544ULL << 20));/' \
    -e 's/write_search_message(output_,/write_search_message(std::clog,/g' protocol/gomocup.cpp

# Test the actual merged limits, independently of the rounded protocol log.
grep -Fq 'return Search::search(position, adjusted, callbacks, &table_);' engine.cpp
sed -i -e '1i #include <cstdlib>\n#include <iostream>' \
    -e '/return Search::search(position, adjusted,/c\
    auto result = Search::search(position, adjusted, callbacks, \&table_);\
    if (std::getenv("CRESTO_REPORT_LIMITS"))\
        std::clog << "limits " << adjusted.maxNodes << " " << adjusted.moveTime.count()\
                  << " searched " << result.nodes << "\\n";\
    return result;' engine.cpp

# Use the optimized binary where supported. The generic one works on its own.
grep -Fxq 'int main() {' main.cpp
sed -i '/^int main() {/i #include <unistd.h>' main.cpp
sed -i '/^int main() {/a\
#if !defined(__AVX2__)\
    if (__builtin_cpu_supports("avx2") \&\& __builtin_cpu_supports("popcnt"))\
        ::execl("./cresto-avx2", "cresto-avx2", static_cast<char*>(nullptr));\
#endif' main.cpp
cd ../..

build_tier() (
    tier=$1 nodes=$2
    mkdir -p "$tier/stage"
    for arch in generic avx2; do
        avx=OFF binary=engine
        if [ "$arch" = avx2 ]; then avx=ON binary=cresto-avx2; fi
        dir="$tier/$arch"
        cmake -S src -B "$dir" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
            -DCMAKE_CXX_FLAGS="-march=x86-64 -mtune=generic" -DCMAKE_EXE_LINKER_FLAGS="-static" \
            -DCRESTO_ENABLE_AVX2="$avx" -DCRESTO_ENABLE_LTO=ON \
            -DCRESTO_MAX_NODES_PER_MOVE="$nodes" -DCRESTO_MAX_TIME_PER_MOVE_MS=450
        cmake --build "$dir" -j 3 --target pbrain-cresto
        grep -F "CRESTO_MAX_NODES_PER_MOVE=${nodes}ULL" "$dir/compile_commands.json" |
            grep -F "CRESTO_MAX_TIME_PER_MOVE_MS=450LL"
        install -s -m 755 "$dir/pbrain-cresto" "$tier/stage/$binary"
    done
    cd "$tier"
    printf '#!/bin/sh\nexec ./engine\n' > stage/pbrain
    chmod 755 stage/engine stage/pbrain
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -czf engine.tar.gz -C stage .
    sha256sum engine.tar.gz | tee SHA256SUMS
)
build_tier Hard 320000
build_tier Medium 32000
build_tier Easy 6500
