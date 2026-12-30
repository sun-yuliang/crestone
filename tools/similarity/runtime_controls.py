"""Build unrelated native programs and check explicit binary or package pairs offline."""

import argparse
import subprocess
from functools import lru_cache
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from arena.detection import REVIEW_PERCENT, REVISION
from arena.detection.code import compare_code
from arena.detection.process import scan

WORDS = """
#include <iostream>
#include <string>
int main() {
    std::string word;
    unsigned long count = 0;
    while (std::cin >> word) ++count;
    std::cout << count;
}
"""
SORT = """
#include <iostream>
#include <algorithm>
#include <vector>
int main() {
    std::vector<long> values;
    long n;
    while (std::cin >> n) values.push_back(n);
    std::sort(values.begin(), values.end());
    for (long x : values) std::cout << x << ' ';
}
"""
COMPRESS = """
#include <stdio.h>
#include <zlib.h>
int main(void) {
    unsigned char input[2000], output[4096];
    unsigned long n = fread(input, 1, sizeof(input), stdin), size = sizeof(output);
    if (compress(output, &size, input, n)) return 1;
    ACTION
}
"""


def arithmetic():
    # Keep substantial application code after link-time optimization. Each
    # dispatch target contributes distinct control flow and immediates.
    cases = []
    for i in range(128):
        body = " ".join(
            f"if (x & {1 << ((i + j) % 24)}u) x = x * {i * 19 + j + 3}u + {i + j}; else x ^= x >> {1 + (i + j) % 15};"
            for j in range(4 + i % 7)
        )
        cases.append(f"case {i}: {{ {body} break; }}")
    return (
        """
        #include <iostream>
        int main() {
            unsigned x, op;
            while (std::cin >> op >> x) {
                switch (op) {
        """
        + "\n".join(cases)
        + """
                }
                std::cout << x + OFFSET;
            }
        }
    """
    )


def build(root, name, source, compiler, flags):
    output = root / name
    language = "c++" if compiler.endswith("++") else "c"
    subprocess.run(
        [compiler, "-O3", "-x", language, "-", *flags, "-o", output],
        input=source.encode(),
        check=True,
        timeout=60,
    )
    return output


def fixtures(root):
    # Compile only these trusted snippets. Never run the generated executables.
    for name, program in (("words", WORDS), ("sort", SORT)):
        group = [build(root, name + "-gnu", program, "g++", ["-static", "-s"])]
        binary = build(root, name + "-lld", program, "clang++", ["-static", "-flto=thin", "-fuse-ld=lld"])
        stripped = root / (name + "-stripped")
        subprocess.run(["strip", "-o", stripped, binary], check=True, timeout=30)
        yield [*group, binary, stripped]
    for name, action in (
        ("raw", "fwrite(output,1,size,stdout);"),
        ("sum", 'unsigned long x=0; for (unsigned long j=0;j<size;++j) x+=output[j]; printf("%lu", x);'),
    ):
        program = COMPRESS.replace("ACTION", action)
        yield [
            build(root, name + "-static", program, "gcc", ["-s", "-static", "-lz"]),
            build(root, name + "-dynamic", program, "gcc", ["-s", "-Wl,-Bstatic", "-lz", "-Wl,-Bdynamic"]),
        ]


@lru_cache(maxsize=64)
def read(path):
    if path.name.endswith((".tgz", ".tar.gz")):
        with path.open("rb") as f:
            return scan(package=f)["code"]
    return scan(files=[path])["code"]


def check(left, right, *, related, allow_missing=False):
    a, b = read(left), read(right)
    value, evidence = compare_code(a, b)
    if compare_code(b, a) != (value, evidence):
        raise AssertionError("Asymmetric comparison")
    if value is None:
        if not allow_missing:
            raise AssertionError("Insufficient evidence for a required pair")
    elif (value > REVIEW_PERCENT / 100) != related:
        raise AssertionError(f"Unexpected code score {value:.2%} for {left.name} and {right.name}")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--related", "--different"):
        parser.add_argument(flag, action="append", type=Path, nargs=2, default=[])
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        groups = list(fixtures(root))
        linked = [
            build(
                root,
                f"app-{i}",
                arithmetic().replace("OFFSET", str(i)),
                "clang++",
                ["-static", "-flto=thin", "-fuse-ld=lld", "-s"],
            )
            for i in (7, 11)
        ]
        check(*linked, related=True)
        groups.append(linked)
        negative = [
            (x, y) for i, group in enumerate(groups) for other in groups[i + 1 :] for x, y in product(group, other)
        ]
        negative.extend(
            product(
                [p for group in groups for p in group], {p for pair in args.different + args.related for p in pair}
            )
        )
        scores = [check(a, b, related=False, allow_missing=True) for a, b in negative]
        print(f"Revision {REVISION}, runtime controls {len(scores)}, insufficient {scores.count(None)}, alerts 0")
        for related, pairs in ((True, args.related), (False, args.different)):
            for i, (a, b) in enumerate(pairs, 1):
                value = check(a, b, related=related)
                print("Related" if related else "Independent", i, f"{value:.2%}")


if __name__ == "__main__":
    main()
