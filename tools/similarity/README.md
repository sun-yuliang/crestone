# 引擎静态查重 · 第 7 版

查重页可按综合、代码、权重分别查看。**分数衡量指纹相似度，不能换算为复制的代码行数，也不代表抄袭概率。** 一旦存在共同上游、相同依赖或相似训练来源，应先核对证据。复核结果由人判断。

[技术调研与选型](research.md) · [第 7 版权重复核](evaluation-v7.md) · [第 6 版对照](evaluation-v6.md) · [第 5 版代码复核](evaluation-v5.md) · [第 4 版对照](evaluation.md) · [公开发行包清单](gomocup.json)

## 阅读结果

```text
通过验证的提交 ── 后台静态读取 ─┬─ 程序、源码 ── 代码索引 ── 代码分
                              └─ 独立或内嵌模型 ─ 权重索引 ── 权重分
                                 ↓ 合并候选，在同一对版本上分别核实
                  同项目其他作者的当前版、历史版和开源库 → 缓存证据
```

- 综合分取两项中较高的一项，表格标明分数来自哪一项。切换到代码或权重后，按该项单独选择每个对方引擎的最佳版本、前 3 个引擎及行序。点击分数查看具体证据和算法版本。
- 严格超过 50% 提醒复核，严格超过 80% 提示高度相似。使用未舍入的原分，画面显示一位小数。没有可比对象、检测失败、证据不足和零分各有含义。未展示的候选不代表逐对比过或确认无关。
- 代码完整命中表示有充分证据的有效程序段一致，或一侧完整程序与另一侧独立模块一致。能识别主程序时优先比较主程序。权重完整命中表示至少一份完整模型一致，可能只占多模型包中的一部分。近似匹配上限为 99.9%。两项分别比较。
- 大矩阵按行、列抽样比较数值次序，并比较与通道排列次序无关的统计特征。多模型包按模型分配抽样和检索名额。单份模型支持高分时，页面会注明匹配范围。只有形状相同不计分。用于核对的参考版本必须已导入，例如已有 KataGomo B11 不能代替 B24。
- 页面展示聚合计数，不公开参赛包、成员名、原始常量、路径、指纹或模型内容。查重不决定胜负，不改变提交时已有的整包内容去重规则。

## 升级与增量更新

在隔离的本地库或已有的 Django 环境操作。先保留历史包、参考原件和数据库备份，排空旧版写入进程。迁移至 `0027` 时清除已通过版本的就绪和复核标记，保留原件、旧特征及旧比较记录。仅第 7 版特征参与检索、排名和标记。切换全部读取和写入进程后，按下列顺序重导所有使用中的参考清单、补算及复查。回退到上一版时先用含新迁移文件的代码迁回原来的迁移编号（第 6 版为 `0026`，第 5 版为 `0025`），再用旧代码重导和重算，或恢复同一版本的备份。

以下为 WSL 2 中的本地开发示例。使用项目 Python 环境和 `requirements.txt`。公开包下载由单独的离线准备工具完成，Web 和扫描子进程均无需访问外网。

```bash
export CRESTONE_DEV=1
python manage.py migrate
python -m tools.similarity.fetch_library out/catalog
python manage.py index_similarity --library tools/similarity/gomocup.json --root out/catalog
python manage.py index_similarity --library tools/similarity/models.json --root out/catalog
python manage.py index_similarity --library tools/similarity/linux.json --root "$BUILD_ROOT"
python manage.py index_similarity --library tools/similarity/references.json --root "$ENGINE_ROOT"
python manage.py index_similarity --library tools/similarity/local_models.json --root "$ENGINE_ROOT"
python manage.py index_similarity --repair
```

1. 离线准备工具默认获取 [Gomocup 公开库](gomocup.json)和[独立模型](models.json)。前者从 [Gomocup 发行目录](https://gomocup.org/download-gomoku-ai/)下载指定归档，校验后只提取清单中的成员。后者从 GitHub 发布页获取固定版本的 KataGomo B24，亦可直接使用文件结构相同的本地目录。两者分开导入。可以用 `--only gomocup` 或 `--only models` 只准备其中一组。缓存放在独占目录，不进 Git。每次复用都验证 SHA-256，不匹配时停止。
2. 后三份清单为可选增补。[Linux 清单](linux.json)需要自行编译的两个参考程序。[原发行清单](references.json)需要既有本地材料，增补 OpenCL 和 TensorRT 两项，重复项复用已有特征。[本地模型清单](local_models.json)校验已有的 3 份 Jax 2025 模型，不下载文件。没有相应材料时省略对应命令。每个项目单独导入，默认项目为五子棋无禁。
3. 导入按项目、引擎名、版本名定位。相同作者、原件内容摘要和算法版本直接复用，新增版本请用新标签。公开清单校验选中成员合并后的 `source_sha256` 和最低模型数。引擎归档还必须有程序特征，独立模型只参与权重比对。更正同名同版材料会替换该条及关联比较。清单未列出的旧条目不会自动删除。更新公开库时把新标签、成员和两种摘要随清单一起审查。对参赛作者自己的开源项目，在仓外私有清单配置相应数字 `github_id`，自动排除依赖实际身份映射。
4. 普通重跑仅处理缺失、过期或未完成的任务。补录参考会对已发布的版本反查。修复材料或资源问题后用 `--retry-failed` 重试整包或单项失败的参赛版本，`--repair` 可重新查候选并补缺失的版本对。检查输出的 `failed`、`partial`、`insufficient` 和旧参考数量。旧参考需用对应材料重新导入。
5. 整体发布后在事务提交时排队，低优先级子进程串行解析，PostgreSQL 会话锁防止同项目多个进程重复补算。中断后可从待办版本恢复。无序版本对只写一次。特征、编码、候选或评分规则改变时须提升 [REVISION](../../arena/detection/__init__.py)，配套刷新版本标志。

## 安全与资源

不启动参赛程序，不加载参赛动态库，不解析外部张量路径，不执行模型推理。上传包受原始归档规则约束，扫描时只在内存读取普通成员。单子进程限制 90 秒 CPU、150 秒墙钟、1.5 GiB 内存，数值库限制单线程。可执行代码和源码合计 48 MiB，每个脚本 4 MiB，单文件或单帧展开 384 MiB，内部累计解压 768 MiB。Linux 由进程资源限制执行，Windows 由监控线程定期检查。一个分项失败时保留另一项可用证据。异常不会触发自动处罚。

[验收数据和复测命令](evaluation-v7.md)记录了可复核的测量口径。所有测量来自本地环境。
