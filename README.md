# Loom 一键开关

不用开四五个黑框自己对端口，一条命令按顺序开全套服务，用完一条命令关干净。

## 我想干嘛 → 复制哪条命令

在 `loom-workspace` 文件夹里打开 PowerShell。**日常用第一条，换模式前先跑 `.\loom.ps1 down`。**

| 我想干嘛 | 复制这条 |
| --- | --- |
| 日常全开，自动打开 Weaver 网页，3D 在后台跑 | `.\loom.ps1 up -Web` |
| 开跑前查查缺什么、端口有没有被占 | `.\loom.ps1 doctor` |
| 开全套，留在黑框里看日志 | `.\loom.ps1 up` |
| 弹出 3D 窗口，看机械臂怎么动 | `.\loom.ps1 up -UI` |
| 只开 3D 和网关，自己调 Weaver | `.\loom.ps1 up -Mode infra` |
| 打开 Arena 录数据 | `.\loom.ps1 up -Mode arena -Web` |
| Arena 开好后跑探针，每个槽位做 24 次动作 | `.\loom.ps1 probe` |
| 接真机（先在 `.env` 填好 `LOOM_SERIAL_DEVICE`） | `.\loom.ps1 up -Mode core` |
| 看服务起没起、两路相机有没有图 | `.\loom.ps1 status` |
| 网页关了，重新打开 | `.\loom.ps1 status -Web` |
| 全关掉 | `.\loom.ps1 down` |
| 关完端口还被占，清掉这套服务的残留进程 | `.\loom.ps1 clean-ports` |

`up` 加 `-Web` 会在后台跑，关网页不会停。想在后台跑又不打开网页，就加 `-Detached`。开 `-UI` 看 3D 时可以直接切去最大化看 Weaver 网页（盖住没关系），但不要把 3D 窗口点最小化；不想留窗口就直接用 `.\loom.ps1 up -Web`。

## 黑框里记住 4 个键就够了

`↑` / `↓` 选服务 · `Ctrl+R` 只重启选中的服务 · `F4` 全屏看日志，再按还原 · `F10` 选 `Yes`，退出并全关

## 卡住了？

- **改端口？** 先关掉服务，改 `.env` 里对应的 `*_PORT` 数字，再启动。
- **手机怎么录？** 手机和电脑连同一个可信 Wi-Fi，在 `.env` 里设好 `LOOM_ARENA_HOST=0.0.0.0`，重启 Arena，用手机打开终端里“手机局域网访问”那行网址。
- **启动报错？** 先看黑框里的报错，后台启动的完整日志在 `.runtime/stack.log`。
