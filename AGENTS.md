# Loom 工作区 Agent 交接指南

本仓库（`loom-workspace`）负责统一编排本地 7 仓组成的 Loom 生态（配置生成、进程启停、健康检查、端口清理、安卓桥接）。

## 1. 工作区拓扑与修改边界

同级目录位于 `C:\repo\` 下：

| 仓库 | 默认端口 | 职责 | 常规修改边界 |
| --- | ---: | --- | --- |
| `loom-workspace` | 8800 (process-compose) | 一键启停编排、`.runtime/*.yaml` 动态配置生成、体检、安卓桥接 | 可改 |
| `weaver` | 8790 | 全局大脑、调度内核、视觉闭环、Web 控制台 | 可改 |
| `loom-gateway` | 8760 (REST/WS) | 机柜控制网关、内置 `loom_gateway.motion` 运动/安全内核与驱动 | **默认只读** |
| `virtual-loom-3d` | 8770 (HTTP/WS) / 8761 (GRBL TCP) | 3D 虚拟台面、虚拟 GRBL 与双虚拟相机离屏渲染 | **默认只读** |
| `magic-cloth` | 8795 | 魔法布 Provider（挂卸布匹与技能目录） | **默认只读** |
| `loom-arena` | 8791（独立运行 8790） | 考场与仿人评测（硬件校准、基线/候选对比、手机录制） | **默认只读** |
| `loom-cog` | —（CLI / 离线 CAD） | `build123d` 参数化制造工坊与 `dist/twin/` 导出，供 `virtual-loom-3d` 加载 | **默认只读** |

- 未经用户明确要求，不要修改上游 5 仓（`loom-gateway`、`virtual-loom-3d`、`magic-cloth`、`loom-arena`、`loom-cog`）的源码。
- 所有沟通、文档与提交信息使用平实好懂的中文。

## 2. Windows PowerShell 与各仓工具链

统一使用 Windows 原生 `pwsh`（不要切换或依赖 WSL）：

- **`loom-workspace` 单测与体检**（依赖 `psutil` 和 `pyyaml`，不要用 `weaver\.venv`）：
  ```powershell
  C:\Users\mcflu\miniconda3\Scripts\pytest.exe -q scripts/test_workspace.py
  .\loom.ps1 doctor
  ```
- **`weaver` 校验与测试**（必须使用 `weaver\.venv`）：
  ```powershell
  C:\repo\weaver\.venv\Scripts\ruff.exe check src tests scripts/p2_shadow_soak.py
  C:\repo\weaver\.venv\Scripts\mypy.exe src
  C:\repo\weaver\.venv\Scripts\weaver.exe validate-config --config config\weaver.yaml
  C:\repo\weaver\.venv\Scripts\weaver.exe validate-config --preset virtual
  C:\repo\weaver\.venv\Scripts\pytest.exe -q --cov=weaver
  ```
- **上游 5 仓只读参考工具链**（仅在对应仓库目录执行自检时使用）：
  - `loom-gateway`：`C:\Users\mcflu\miniconda3\envs\loom\Scripts\{ruff,mypy,loom-gateway,pytest}.exe`
  - `virtual-loom-3d`：`C:\repo\virtual-loom-3d\backend\.venv\Scripts\{ruff,mypy,virtual-loom,pytest}.exe` 与 `frontend/` (`npm run typecheck` / `test` / `build`)
  - `magic-cloth`：`.\scripts\verify_mvp.ps1`（覆盖 `pipeline\.venv`、`app/` `tsc`、Jest 与红线检查）
  - `loom-arena`：`C:\repo\loom-arena\.venv\Scripts\{ruff,mypy,loom-arena,pytest}.exe` 与 `frontend/` (`npm run typecheck` / `lint` / `test` / `build`)
  - `loom-cog`：`C:\repo\loom-cog\.venv\Scripts\{ruff,mypy,loom-cog,pytest}.exe` 与 `node scripts/smoke_consumer.cjs`

## 3. 日常启停、模式与参数

```powershell
.\loom.ps1 doctor [-Mode dev|exam|arena|infra|core] [-Android [-AndroidSlot phone_01]]
.\loom.ps1 up [-Mode dev|exam|arena|infra|core] [-UI] [-Detached] [-Web] [-AutoRun] [-Android [-AndroidSlot phone_01]]
.\loom.ps1 status [-Web]             # 查看服务、相机、待命与魔法布状态；-Web 补开网页
.\loom.ps1 down                      # 优雅停止并释放全部端口
.\loom.ps1 clean-ports               # 异常残留时清理本工作区端口
.\loom.ps1 probe [-ActionsPerSlot 1] [-Strategy ...] [-Baseline ...]  # 在待命或 arena 模式下跑内置压测
```

- **`-Mode dev` vs `-Mode exam`**：两者都启动完整工作台（`virtual-loom-3d`、`virtual-renderer`、`loom-gateway`、`weaver`、`magic-cloth`、`loom-arena`）；区别在于 `-Mode exam` 会把 `arena_url` 写入 `.runtime\weaver.yaml`，供 Weaver 的 P4 闭环调优连接 `loom-arena`。
- **`-Mode arena`**：只开 `virtual-loom-3d`、`virtual-renderer`、`loom-gateway`、`loom-arena`（不启动 `weaver` 与 `magic-cloth`）。
- **`-Mode infra`**：只开 `virtual-loom-3d`、`virtual-renderer`、`loom-gateway`（无网页控制台，不可加 `-Web`）。
- **`-Mode core`**：实体机柜模式，跳过 `virtual-loom-3d` 与 `virtual-renderer`（不可加 `-UI`），启动 `loom-gateway`（`hardware.yaml`）、`weaver` 与 `magic-cloth`；需先在 `.env` 填 `LOOM_SERIAL_DEVICE`。
- **常用开关**：`-UI` 显示有头 3D 窗口；`-Web` 自动开启 `-Detached` 并打开网页；`-AutoRun` 启动后自动开启 Weaver 巡航（仅 `dev`/`exam`）；`-Android` 连接本地模拟器（仅 `dev`/`exam` 且 `MAGIC_CLOTH_ENABLED=1`），可用 `-AndroidSlot` 指定槽位（默认 `phone_01`）。
- Windows 下 `down` 的管道退出死锁已在 `scripts/service.py:wait_exit()` 修复（超时会终止子进程后再 join/close 管道）。

## 4. 环境变量、密钥与禁碰文件

- **严禁泄露密钥**：不要在代码、日志、文档、提交记录或聊天输出中打印或写入任何真实 API Key（`VOLCENGINE_API_KEY`、`WEAVER_LLM_API_KEY`、`HF_TOKEN_FOR_CODEX` 等）。
- `.env` 与 `.runtime/` 已被 `.gitignore` 忽略。
- `WEAVER_LLM_*` 配置由 `scripts/config.py` 读取，**仅将非敏感字段与 `api_key_env` 变量名**注入 `.runtime\weaver.yaml`，真实密钥必须只保存在进程环境变量中。
- `LOOM_VIRTUAL_CAMERA_FPS` 控制无头虚拟相机推流帧率（默认 `6`），不影响 Weaver 后端采样频率。
- `LOOM_COG_TWIN_DIR` 可选覆盖 `virtual-loom-3d` 加载的 `loom-cog` 孪生目录（未设置时读取预设或 `..\loom-cog\dist\twin`）。
- `MAGIC_CLOTH_ENABLED`（`1`/`0`，默认 `1`）控制是否随工作台启动魔法布；`MAGIC_CLOTH_CONFIG` 可指定自定义配置文件。
- `LOOM_ARENA_HOST` 默认 `127.0.0.1`；手机局域网录制真人标准卷时设为 `0.0.0.0`（仅限可信网络）。
- 本地 `127.0.0.1` 健康探测与启停请求必须绕过系统代理（`scripts/loom.py` 会注入 `NO_PROXY=127.0.0.1,localhost,::1`，`scripts/service.py` 使用 `ProxyHandler({})`）。
- **严禁触碰、读取、修改或提交 `C:\repo\loom-workspace\temp.md`**（用户个人文件，保持未跟踪状态）。

## 5. 跨仓联调踩坑速记

- **`loom-arena` 分数与状态语义**：
  - `total_score` 是**风险分（越低越好）**，不要误判为越高越好。
  - `Desk.snapshot()` 的任务阶段字段是 `phase`（`preparing` / `running` / `grading` / `done` / `failed`），不是 `status`。
  - `mode="capture"` 采集要求基线卷为真人录制（`recorded_human`），否则会返回 409。
- **单机柜单写者**：让考场主动驱动机械臂前，先确认 Weaver 处于 `standby`（待命）状态，避免两边抢锁。
