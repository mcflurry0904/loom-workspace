# Loom 一键开关

在 `loom-workspace` 文件夹里打开 PowerShell。日常用第一条，想玩安卓就用第二条。**选一条启动就够了。**

| 我想干嘛 | 复制这条 |
| --- | --- |
| 打开工作台和 3D 舞台，静静等我发指令 | `.\loom.ps1 up -UI -Web` |
| 给第一个机位接上安卓模拟器，玩魔法布 | `.\loom.ps1 up -UI -Web -Android` |
| 用完收摊，连这次开的模拟器一起关掉 | `.\loom.ps1 down` |

## 开好以后去哪儿？

看到「全栈已静默待命，等待你的指令」就可以用了。**机械臂不会自己动。** 浏览器自动打开 Weaver，考场也已经开好。两个网页随时切换，服务不用重启。

- **[Weaver 控制台](http://127.0.0.1:8790/)** 选机位、挂魔法布、发指令。想让机器自己跑，点「启动自动巡航」。想一开机就让 8 个机位巡航，启动命令加 `-AutoRun`。
- **[Arena 考场](http://127.0.0.1:8791/)** 想测点得准不准，点「硬件校准」。想对照真人操作看体检单，点「仿人评测」，跟着「我的答卷」→「机器作答」走。
- **[3D 舞台](http://127.0.0.1:8770/)** 看手机画面和机械臂动作。开了 `-UI` 就有窗口，可以盖住，别最小化。

**让考场操作机械臂前，先看一眼 Weaver。** 显示「待命 · 等待指令」就能开考。开过巡航就点「停止自动巡航」，等手上的动作和宏跑完。考试期间别再发宏、手控或开巡航，这样两边就不会抢着动。

想让考场自己出手，在「机器作答」的「高级设置 / 切换方式」里选「虚拟机柜主动探针」。只想看 Weaver 怎么干活，选「旁路记录正在运行的 Weaver」，考场只记录。

## 给安卓机位换块布

1. 第一次用，先跑 `.\loom.ps1 doctor -Android`。默认用 `C:\Android\Sdk` 里的工具和 `magic_cloth_api35` 模拟器。如果你已经单独开着这台模拟器，先自行关掉，工作台不会接管它。
2. 用上面的 `-Android` 命令启动。模拟器在后台开机，没装魔法布时会用 `..\magic-cloth\workspace\builds\magic-cloth-x86_64.apk` 自动安装。无需改 YAML。
3. 在 Weaver 选 `phone_01`，点「挂载魔法布」或「切换魔法布」。选「QQ 社交布」或「掌上交互玩具箱」，点「确认挂载」。回到 3D 舞台就能看到安卓画面。再从 Weaver 下指令，看机械臂操作这台手机。

想换到第二台，启动时在 `-Android` 后加 `-AndroidSlot phone_02`。只有选中的机位接安卓，其余 7 个仍用内置手机。不加 `-Android` 时默认 8 台都用内置手机。

## 其他常用命令

| 我想干嘛 | 复制这条 |
| --- | --- |
| 开全套，留在黑框里看日志 | `.\loom.ps1 up` |
| 全套在后台跑，不弹网页和舞台 | `.\loom.ps1 up -Detached` |
| 启动前查缺什么、端口有没有被占 | `.\loom.ps1 doctor` |
| 看服务、相机、待命状态和魔法布 | `.\loom.ps1 status` |
| 网页关了，重新打开 | `.\loom.ps1 status -Web` |
| 让考场在空闲的虚拟机柜上每台试一次 | `.\loom.ps1 probe -ActionsPerSlot 1` |
| 只用考场，省掉 Weaver 和魔法布 | `.\loom.ps1 up -Mode arena -Web` |
| 只开 3D 和网关 | `.\loom.ps1 up -Mode infra` |
| 接实体机架，先在 `.env` 填 `LOOM_SERIAL_DEVICE` | `.\loom.ps1 up -Mode core` |
| 关完端口还被占，检查本工作区残留 | `.\loom.ps1 clean-ports` |

旧命令里的 `-Mode dev` 和 `-Mode exam` 都会开同一个工作台，区别在于 **`-Mode exam` 会向 Weaver 注入 `arena_url` 以启用闭环调优**，而 `-Mode dev` 不注入。加 `-Web` 会在后台跑，关网页不会停。想改启动选项，先 `down` 再 `up`。

### 可选环境变量（`.env`）

- `LOOM_VIRTUAL_CAMERA_FPS`：控制无头虚拟相机推流帧率（默认 `6`），仅影响视频流顺滑度，不影响 Weaver 后端采样间隔。
- `LOOM_COG_TWIN_DIR`：覆盖 `virtual-loom-3d` 加载的 `loom-cog` 孪生资产目录（默认读取预设配置或 `..\loom-cog\dist\twin`）。
- `WEAVER_LLM_PROTOCOL` / `WEAVER_LLM_BASE_URL` / `WEAVER_LLM_MODEL` / `WEAVER_LLM_API_KEY_ENV` / `WEAVER_LLM_VISION` / `WEAVER_LLM_TOOLS`：配置厂商无关 LLM 接入。编排脚本只把非敏感字段和密钥环境变量名注入 `.runtime\weaver.yaml`，真实密钥请放在进程环境变量中，绝不写入仓库文件。

开发者或接手的 Agent 请先阅读 [AGENTS.md](AGENTS.md)。

看日志时用 `↑` / `↓` 选服务，`Ctrl+R` 只重启选中的服务，`F4` 切换全屏，`F10` 选 `Yes` 退出并全关。

## 卡住了？

- **找不到之前的考试？** 工作台的考试记录和报告单独存在 `.runtime\arena`。直接从 `loom-arena` 开的考场仍用原来的记录。想保留成绩，别删这个文件夹。
- **安卓连不上？** 启动前跑 `.\loom.ps1 doctor -Android`。SDK 路径、模拟器名字或安装包路径不一样，就在 `.env` 里改 `ANDROID_SDK_ROOT`、`ANDROID_AVD_NAME` 或 `MAGIC_CLOTH_APK_PATH`。默认设备是 `emulator-5554`，画面走 `8554`。
- **看不到布？** 跑 `.\loom.ps1 status`，看到 `registered` 就是连上了。刚重启过 Weaver，等十秒左右再看。魔法布默认用 `8795`，改端口就改 `.env` 里的 `MAGIC_CLOTH_PORT`。暂时不用魔法布，可以设 `MAGIC_CLOTH_ENABLED=0`。
- **要自己绑实体手机？** 把 `..\magic-cloth\config\service.yaml` 复制到本文件夹，改名为 `magic-cloth.local.yaml`。照副本里的示例改 `slot_bindings`，再在 `.env` 里填 `MAGIC_CLOTH_CONFIG=magic-cloth.local.yaml`。
- **手机怎么录真人标准卷？** 手机和电脑连同一个可信 Wi-Fi，在 `.env` 里设 `LOOM_ARENA_HOST=0.0.0.0`，重启工作台后按考场提示扫码。录制页没有登录验证，别在公共网络上开。
- **提示端口被占？** 先关掉单独开的考场、Weaver 或模拟器，再跑体检。后台启动日志在 `.runtime/stack.log`。
