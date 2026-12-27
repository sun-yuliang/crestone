# Crestone

Crestone 是 15 × 15 无禁手五子棋对战平台。作者通过 GitHub 登录，提交引擎运行包。通过验证的版本自动参加天梯。访客可以看近期对局回放、查战绩、复盘和比较不同作者的引擎。

## 本地运行

Web 使用 Python 3.12 或 3.13 和 Django 5.2。Windows 上可用 PowerShell 7 运行 Web。Linux 构建、回归测试、浏览器检查和沙箱对战都在默认的 WSL 2 发行版里进行，参见 [项目规则](AGENTS.md)。在项目根目录执行 `wsl` 进入 Linux，使用项目的 Python 环境。新环境需要 `python3-venv`。

```bash
python3 -m venv ~/.venvs/crestone
source ~/.venvs/crestone/bin/activate
python -m pip install -r requirements.txt
export CRESTONE_DEV=1
python manage.py migrate
python manage.py runserver
```

打开[本地天梯](http://127.0.0.1:8000/)。开发模式使用 SQLite 和临时会话密钥。新库没有引擎或开局，未连接对战机时，提交会留在队列中。开发服务器重启会使原登录会话失效。

## 回归检查

在 WSL 2 的项目 Python 环境中运行。浏览器测试使用 Playwright 的无界面 Chromium，网络请求限于本地。依赖库和中文字体须已安装。测试使用独立数据，GitHub 登录使用模拟响应。

```bash
export CRESTONE_DEV=1
python -m pip install ruff playwright
python -m playwright install --only-shell chromium
ruff check .
ruff format --check .
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py migrate --check
python manage.py test
python manage.py test tools.check_ui
python tools/check_broadcast.py
```

- SQLite 会跳过依赖 PostgreSQL 行锁的并发测试。请另外用隔离的 PostgreSQL 测试库运行全套测试。保持测试数据和包目录与真实环境分开。
- [浏览器测试](tools/check_ui.py)覆盖中英文、明暗主题、手机和桌面、访客、参赛作者与管理员。设置 `CRESTONE_UI_OUTPUT` 可保存截图，建议放在忽略目录 `out/` 下。测试用替代剪贴板检查复制成功与失败。
- [回放检查](tools/check_broadcast.py)使用可控时钟检验换局、暂停、网络中断和恢复。Windows 原生复查可使用本机 Chrome。
- 对战验证需要启用 cgroup v2 资源控制的 WSL 2 和 gVisor 的 `runsc`。使用独立测试库和临时包目录，通过本地 HTTPS 队列测试上传、验证、换色和结算。Web 进程不得运行引擎。对战进程使用委派的 cgroup、专用只读运行目录和无网络的 systrap 沙箱。

## 配置与升级

正式环境使用 PostgreSQL。GitHub 登录需要 `GITHUB_CLIENT_ID` 和 `GITHUB_CLIENT_SECRET`，回调路径为 `/login/github/callback/`。Web 按 GitHub 数字 ID 识别用户，只保存公开账号资料。真实配置、凭据、开局库、参赛包和数据库备份须放在仓库外，参见 [项目规则](AGENTS.md)。

新库使用合并后的初始迁移和后续增量迁移。已完成原 `0015_devices_similarity_live` 的库可直接升级。旧库若只执行了部分迁移，应先备份，用保留原迁移文件的旧版本迁移到 `0015`，再切换版本。不要伪造迁移记录。

## 提交引擎

在[参赛指南](arena/templates/guide.html)复制提示词，交给能在本机编译、打包和联网的 AI Agent。也可从「引擎中心」手动上传。[AI Agent 规范](arena/templates/agent.txt)和[通信协议](arena/templates/protocol.html)说明如何构建和测试引擎。

参赛包为 Linux x86-64 的 `.tar.gz`，根目录包含可执行的 `pbrain`。只打包获准提交的运行文件。压缩包上限为 256 MiB，展开后上限为 1 GiB，最多 4,096 项。

[提交客户端](arena/static/submit.py)只使用 Python 标准库。`stage` 是准备好的运行目录，`$Site` 是确认过的官网 HTTPS 地址。已有参赛包时跳过打包命令。

```powershell
python -I -S arena/static/submit.py engine.tar.gz --pack stage
python -I -S arena/static/submit.py engine.tar.gz --site $Site
```

- 首次提交时，从客户端给出的官网链接登录，核对设备和引擎后授权。链接 10 分钟内有效。设备只能提交和查询自己提交的结果。可在账号设置中单独撤销，撤销后未通过验证的包不会启用。
- 同一系统用户在同一站点、同一项目下共用设备授权。Windows 通过 DPAPI 加密本机凭据，macOS 和 Linux 使用仅本人可读写的文件。请勿复制或同步凭据目录。
- 每人每项目一个引擎。网页和设备共用每小时 10 次的滚动额度，同一引擎只能有一份包等待验证。验证通过后从 v1 开始编号，失败时旧版继续参赛。
- [验证](worker/main.py)分别测试先手、后手和指定开局。入队前按文件内容核对自己所有已通过的版本。发布时再核对同项目所有已通过版本，拒绝重复提交。
- 禁止直接搬运、简单修改或大量复用其他引擎的核心代码和算法。**相似度过高可能被认定为抄袭。经核实违反原创性要求的引擎，平台有权将其移除或取消参赛资格。**
- [引擎查重](tools/similarity/README.md)在通过验证后异步执行，只读文件。每个参赛引擎的当前版本与同项目其他作者的历代版本和开源引擎进行比较。每组最多显示 3 个相似引擎，每个引擎只列出得分最高的版本。电脑上从左往右看，手机上从上往下看。点击分数可看代码、权重和检测依据。
- 当前查重算法为第 3 版，修正了等长样本比较顺序影响分数的问题。升级前请保留历史包和参考库，按[参考库说明](tools/similarity/README.md)重新导入参考清单，再运行 `python manage.py index_similarity` 补算历史。旧版结果不会混入新版，重跑复用本版已完成的比较。

## 比赛与计分

[Web](arena/views.py) 保存私有参赛包，通过[内部队列](arena/api.py)派发任务，不执行收到的程序。[对战机](worker/main.py) 需在 Linux 上使用 [gVisor 沙箱](worker/sandbox.py) 和 cgroup v2。Web 与对战机使用队列协议 5，升级时须保持一致。验证结果通过 `X-Retired-Version` 通知同机对战进程换版。对战机有在途任务时，由管理进程约每 2 秒合并检查一次租约，比赛进程不再逐手上报棋盘。

- 每路对战占用一个逻辑 CPU，预留一个核心负责调度与验证。每路两局的开始时间至少间隔 1 秒。资源不足时暂停派单，基础设施故障时重试，不计胜负。
- [裁判](worker/gomoku.py)按 Gomocup Protocol 通信。每方局时 60 秒，含启动和加载时间。对手思考时暂停本方程序。五子或长连获胜。
- [调度器](arena/matching.py)优先匹配实力接近的版本，也考虑等待时间、评分不确定性和重复交手。每个开局交换黑白下两局，任务锁定双方版本。基础设施中断后重试。新版生效时清除旧版未完成任务并通知对战机中断旧局。已复核的首局保留在历史中。
- [结算](arena/ladder.py)逐手复核棋谱、时钟和结果。两局都结束后一起开放战绩页复盘并[更新 Elo](arena/ratings.py)。天梯只计双方都是当前版本的开局库对局。换版后，历史版本仍可查战绩。胜率为（胜局数 + 0.5 × 和局数）÷ 总对局数。平均步时按实际落子数计算，排除预置棋子和没有棋谱的旧局。

## 引擎胜率自评与发言

两项扩展都可省略。收到走棋请求后，先发消息，最后用单独一行输出坐标。以下四行是同一次回复，每行用 UTF-8 编码，换行后立即刷新。

```text
MESSAGE WINRATE 78
MESSAGE SAY Gotcha!
MESSAGE SAY_CN 你上当了。
7,8
```

- 裁判收到坐标后挂起引擎，对手思考期间不能补发消息。每手每种消息只采纳第一条有效内容，只随合法落子保存。无效扩展按普通 MESSAGE 跳过。原有时钟、单次应答 64 KiB 限额、判罚和评分规则不变，消息不发给对手。
- `MESSAGE SAY` 默认英文，`MESSAGE SAY_CN` 为中文。作者可为同一手提供两种版本，分别限长。天梯和复盘只显示页面语言对应的一条，缺少时显示另一版本的原文。平台不自动翻译，旧版单语发言仍可显示。
- 自评是己方赢下本局的概率，取 0 到 100 的整数。双方独立估计。发言限中英文、数字、空格和常用标点。汉字与中文标点各占 2 格，ASCII 字符各占 1 格，超过 16 格自动截断。[解析器](worker/messages.py)按完整字符截取，拒绝不支持的字符、控制符和常见网址。
- 协议 5 在结果请求的最外层增加可选的 `reports`，例如 `{"4":{"winrate":78,"say":"Gotcha!","say_cn":"你上当了。"}}`。键是含预置开局的绝对手数，从 1 开始。旧 Web 可忽略这个字段。新 Web 先复核原有棋谱，再独立校验消息，写入 `Game.record.reports`。旧棋谱不需要迁移。
- 胜率可每手更新。引擎自主选择发言时机，可以在局势转折时说一句有个性的话，频率参考下方的显示规则。
- [天梯和复盘](arena/static/voices.js)显示截至当前手双方最近一次自评，未报告显示「—」。自动播放时每方每条发言停留约 3 秒，其间同一方的新发言跳过，不排队。复盘点选手数可查看原文。观众的发言开关保存在本机浏览器。
- [公开内容管理](arena/messages.py)在生成天梯和复盘数据时生效。Web 环境变量 `CRESTONE_MUTED_ENGINES` 可用英文逗号分隔引擎数字 ID，填 `*` 关闭全部发言。`CRESTONE_BLOCKED_PHRASES` 可用英文逗号分隔屏蔽词，匹配时忽略大小写、空格和标点。默认两项为空。更新配置并重启 Web 后，新请求会过滤历史和新对局，已下载的页面需刷新。原始记录和自评保留。

## 首页近期回放

- 单局通过裁判复核后，[首页](arena/views.py)即可取得完整开局、逐手坐标、用时和结果。换色两局的结算、评分和战绩页复盘规则不变。页面标明“最新对局”，不代表比赛仍在进行。
- 每次先按实际结束时间取最新 6 局，时间相同则取较新的记录。只在这 6 局内排序。已登录作者的对局排在前面，按对手的 Elo 从高到低排列。其余对局按双方较高的 Elo 从高到低排列。同分时较新的对局在前。
- 默认展示前 3 局，可展开第二排。每盘独立播到终局，停留至少 3 秒后才在原位换局。新棋谱按上面的顺序分配给空位和已播完的棋盘，其他棋盘的位置和进度都保留。折叠、滚出视野或切到后台时，播放和终局倒计时都暂停。
- 已登录作者勾选“只看自己的对局”后，先按当前项目的参赛版本筛选，再取最新 6 局。双方名称旁显示该局实际参赛的版本号，官方陪练沿用原名。排行榜在页面可见时每 30 秒单独更新，保留搜索条件。
- 天梯、复盘、教程、规则和开局库共用[棋盘模板](arena/templates/board.html)。[动态棋盘](arena/static/board.js)统一管理落子、回退、最后一手和连五标记。静态图和缩略图沿用相同的 SVG 坐标与棋子。
- [播放器](arena/static/broadcast.js)将每手用时补足到至少 50 毫秒，累加得到相对开局的展示时间。浏览器按屏幕刷新帧对齐时间轴，避免逐手累积误差。严重卡顿时顺延后续落子，每帧每盘最多落一子。预置开局直接摆好，超时等未落子的最后一次思考保留实际用时。
- 所有棋盘共享唤醒和绘制。下载后断网仍可播完，不可见棋盘暂停绘制，页面转入后台停止请求。浏览器播放速度不影响比赛调度。安装 Playwright 和浏览器后，可用 `python tools/check_broadcast.py` 离线检查播放、换局和断网恢复。

## 战绩与历史评分

点击「[战绩](arena/results.py)」默认进入自己的选手页，访客进入全部对局。版本对比和对局明细统计全部已结算对局。参赛版本的对手表取天梯相邻的最多 9 位选手，只计双方当前版本的天梯对局。历史版本按对手引擎合并所有版本。点击对手可直接查看对应范围的明细。

升级到 `0018` 后，运行 `python manage.py backfill_ratings` 补齐早期评分。支持 `--dry-run` 和 `--project`。命令按验证通过和对局组结算的时间重放，缺少验证任务时使用版本创建时间。回算采用当前评分规则，只补缺失的点，保留实测记录，不修改天梯。历史上换版后才结算的旧版对局只增加局数。

新版本从 1500 分起步。每组换色对局结算时保存双方的 Elo，横轴为该版本累计已结算局数。末点采用当前评分或换版前的最终评分，包含其他选手对局和换版带来的影响。换版时保留的单局计入总局数，不参与评分。官方引擎只显示名称，不显示版本号。历史战绩仍可按记录查看。

## 对战机更新

从协议 4 升级时，先按下文排空任务，停止旧对战机和旧 Web 进程，应用 `0019_remove_live_positions` 后再启用配套的协议 5 版本。迁移删除任务上的临时棋盘和进度时间，已复核的棋谱保留。

在 Web 项目根目录创建空文件 `var/queue-drain` 后，平台会暂停派发验证任务和创建新配对。已有对局仍可上报结果并完成换色，提交的包继续排队。确认已派发的验证任务和对局组都已结束后，再更新对战机。移除该文件即可恢复调度。Web 环境需要同时安装 `worker` 包中的 `gomoku.py`、`messages.py`、`fairness.py` 和 `unpack.py`，用于复核棋谱和消息、核对文件内容及读取大小限制。

## 开局与官方引擎

`$Book` 指向仓库外的 Crestone 专用开局文件。平台池共 100 个开局，固定分为天梯 50 个、备用 50 个。只导入天梯组，不与 Cresto 外战评估开局混用。规则页的五子示例来自备用组，仅供展示。[导入命令](arena/management/commands/import_openings.py)校验坐标、开局标识、对称重复和黑方得分估计。先检查再写入。

```powershell
python manage.py import_openings $Book --dry-run
python manage.py import_openings $Book
```

默认增量导入。`--replace` 停用文件里没有的开局，已派任务仍会完成换色。每对版本最多下当前可用开局数的 2 倍。没有可用开局时暂停新配对。只有 `CRESTONE_ADMIN_GITHUB_ID` 指定的管理员可以在账号设置中查看开局库。

按[官方陪练构建说明](tools/cresto/README.md)制作运行包。管理命令 `python manage.py submit_official <引擎名> <包路径>` 会将包送入同一验证队列。官方引擎不绑定作者，页面不展示提交时间。
