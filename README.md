# Loom 工作区 · Weaver 与 Arena

先打开默认的 **Windows Terminal**，切到本目录，照着敲就行（不用改编码，也不用设环境变量）。

## 启动八槽虚拟机柜并打开 Web 控制台

在本目录的 PowerShell 里执行一行。

```powershell
.\loom.ps1 up -Web
```

默认使用 dev 模式，在后台启动 `virtual-loom-3d`、Chrome 渲染器、网关和 Weaver。四个服务就绪、相机有图后自动打开 [Weaver 控制台](http://127.0.0.1:8790/)。改过端口时用命令输出的网址。启动后自动调度，控制台只供可信本机使用。已单独运行 `weaver serve` 时先退出该进程，避免占用管理端口。

**看 3D 用 `-UI`，打开 Weaver 或 Arena 用 `-Web`。** 看板上的 `virtual-loom-3d`（原 `virtual-backend`）是仿真服务，实际命令为 `virtual-loom.exe serve`，默认在 `8770` 提供 3D 页面。`virtual-renderer` 是加载该页面的 Chrome 进程，`8801/health` 只报告相机帧号。

- 服务已运行时，用 `.\loom.ps1 status -Web` 检查状态并重新打开网页。
- 要看 3D 窗口，可在启动时使用 `.\loom.ps1 up -UI -Web`。渲染器已运行时不要再开第二个台面页面。
- 关闭网页后后台仍继续运行。用 `.\loom.ps1 down` 关闭本工作区服务。
- 开发模式在渲染前按 Weaver 策略准备虚拟手机画面。默认奇数槽点靶纸，偶数槽上滑信息流。控制台注入任务时建议选择“默认策略”。手动指定上滑或点击只会改变本轮动作策略，不会切换手机画面。
- 无头八槽模式下俯视相机 2 fps，手眼相机 4 fps，最长等新帧 25 秒，图像最多使用 2 秒。只调整本次生成的运行配置，不修改平级仓库的预设。
- `infra` 不启动 Weaver，不能和 `up -Web` 一起用。`core` 会连接真机，演示请使用默认 dev 模式。

## 用 Arena 录制或验证八槽虚拟机柜

在同级目录安装 [loom-arena](../loom-arena/README.md) 及其 `.venv`。保留正在使用的 `.env` 即可，旧文件没有 Arena 字段时使用下表中的默认值。切换模式前先用 `down` 关闭当前编排。

| 模式 | 启动的服务 | `-Web` 打开的页面 |
| --- | --- | --- |
| `dev`（默认） | `virtual-loom-3d` 八槽、Chrome、网关、Weaver 自动调度 | [Weaver 控制台](http://127.0.0.1:8790/) |
| `arena` | `virtual-loom-3d` 八槽、网关、Arena，Chrome 按需启动 | [Arena 录制页](http://127.0.0.1:8791/cloth/) |
| `infra` | `virtual-loom-3d` 双槽、Chrome、网关 | 无 |
| `core` | 真机网关和 Weaver | Weaver 控制台 |

```powershell
.\loom.ps1 doctor -Mode arena
.\loom.ps1 up -Mode arena -Web
.\loom.ps1 status
.\loom.ps1 probe -ActionsPerSlot 1
.\loom.ps1 down
```

- `up` 只启动服务，`probe` 才向虚拟机柜下发动作。Arena 模式不启动 Weaver，防止两个调度器同时使用同一机柜。探针直接读取触控 WebSocket，无需相机。使用 `-UI` 可另开 3D 渲染窗口。
- 无需浏览器时用 `.\loom.ps1 up -Mode arena -Detached`。已有服务时用 `.\loom.ps1 status -Web` 重新打开对应页面。服务状态和关停使用本次启动记录的端口。
- 测试连通性时每槽 1 次即可。正式跑测用 `.\loom.ps1 probe`，默认 `naive_round_robin`，每槽 24 次。可指定 `-Strategy burst_randomized` 和 `-Baseline run_实际编号`，后者在完成时生成分析报告。不要同时运行多个探针。
- `LOOM_ARENA_PORT` 默认 8791。工作区生成 `.runtime/loom-arena.yaml`，自动传递网关 HTTP、虚拟台面 HTTP 和 WS 地址。录制和探针共用 `loom-arena/data/loom_arena.sqlite3`，报告写入 `loom-arena/artifacts/`。用 `..\loom-arena\.venv\Scripts\loom-arena.exe runs` 查询实验编号。
- 局域网手机录制时，在可信网络将 `.env` 的 `LOOM_ARENA_HOST` 设为 `0.0.0.0` 并重启，然后访问 `http://<电脑局域网 IP>:8791/cloth/`。默认仅监听本机。应用会记录按键和触控位置，请使用虚构内容。

在工作区根目录运行 `python -B -m unittest discover -s scripts -v` 可检查四种服务组合、端口、网页入口和探针启动条件。测试只在临时目录渲染配置，不连接机柜。

## 日常最常用的 4 条命令

```powershell
.\loom.ps1 doctor        # 1. 启动前自检：看环境齐不齐、端口有没有被占
.\loom.ps1 up            # 2. 一键全启动（打开实时面板）
.\loom.ps1 status        # 3. 检查 4 个服务是不是都正常、相机有没有出画面
.\loom.ps1 down          # 4. 一键全部关掉，并确认端口都释放干净
```

> 万一上次异常卡死、提示端口被占用，再跑一次 `.\loom.ps1 clean-ports` 清理残留（只清本工作区自己的进程，不会误杀别的软件）。

## 面板里的按键怎么用

- **↑ / ↓**：上下选一个服务，下半屏自动显示它的日志
- **F4**：把日志全屏放大 / 还原
- **Ctrl+R**：只重启选中的那一个服务（别的服务不断线）
- **F9 / F7**：单独停掉 / 启动选中的服务
- **F10**：安全退出并关掉全部服务

## 几个常用开关（按需加在 `up` 后面）

- `.\loom.ps1 up -UI`：启动时顺便弹出 3D 画面窗口
- `.\loom.ps1 up -Detached`：放到后台悄悄跑（不占当前终端窗口；随时用 `status` 看状态、`down` 关掉）
- `.\loom.ps1 up -Mode infra`：只开虚拟环境和网关，不开 Weaver（默认 `-Mode dev` 是全开；若未安装 `weaver serve` 会自动退回 `infra`）
- `.\loom.ps1 up -Mode core`：连真机跑（需先在 `.env` 里填好串口号 `LOOM_SERIAL_DEVICE`，例如 `COM3`）

## 怎么改端口

1. 先跑 `.\loom.ps1 down` 全部关掉
2. 打开 `.env`，**只改** `*_PORT` 后面的数字（下面的网址会自动跟着变，不用动）
3. 再跑 `.\loom.ps1 up`

> 改过端口后，如果你要单独手动运行 Weaver，把启动命令里的 `--preset virtual` 换成 `--config .runtime/weaver.yaml`。
