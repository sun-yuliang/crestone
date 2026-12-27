# 官方陪练构建

[构建脚本](sparring.sh) 在 WSL 2 的 Ubuntu 环境中运行。三个档位从同一份源码和内嵌模型分别构建，各自带通用版和 AVX2 版。Cresto 提交 `2ef481c` 已包含编译期节点和步时限制。三个档位都保留协议中更低的有效限制。

| 引擎 | 每步节点上限 | 搜索时间保护 |
| --- | ---: | ---: |
| `cresto-hard` | 320,000 | 450 ms |
| `cresto-medium` | 32,000 | 450 ms |
| `cresto-easy` | 6,500 | 450 ms |

从 Crestone 项目根目录进入默认的 WSL 2 发行版。需要 Git、GCC、CMake、Ninja 和 binutils。下面的示例只导出 Cresto 指定提交里的构建文件，所有修改都在临时副本里进行。按需调整源码路径，保留输出目录直到核对完毕。

```bash
set -euo pipefail
source_tree=/mnt/d/gomoku/src/cresto
rev=$(git -C "$source_tree" rev-parse '2ef481c^{commit}')
work=$(mktemp -d)
git -C "$source_tree" archive --format=tar -o "$work/source.tar" "$rev" -- \
  CMakeLists.txt cmake src benchmarks tests/board_test_support.cpp tools/tree_sample.cpp
bash tools/cresto/sparring.sh "$work/source.tar" "$work/build"
for tier in Hard Medium Easy; do
  (cd "$work/build/$tier" && sha256sum --check SHA256SUMS)
done
printf '%s\n' "$work/build"
```

脚本调整 Linux 的整数类型、内存预算和指令集选择。每个档位的运行包都由根目录的 `pbrain` 启动，支持 AVX2 和 POPCNT 的处理器会选用优化版本。对战机只在 gVisor 沙箱中运行引擎。先核对包摘要，再用本地验证队列测试先手、后手和指定开局，随后用一组换色对局验证连续应手。

诊断构建支持 `CRESTO_REPORT_LIMITS=1`。若在专门的测试沙箱中启用，标准错误会报告实际搜索节点数。日常对战机不传递这个变量，也不保留标准错误。步时限制作用于搜索预算，操作系统调度可能延长外部实测时间。

发布官方引擎时，按平台的 [官方提交方式](../../README.md) 逐个送入沙箱验证。
