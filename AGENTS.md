# Loom 工作区 Agent 交接指南

本仓库（`loom-workspace`）负责统一编排本地 6 仓组成的 Loom 生态（配置生成、进程启停、健康检查、端口清理、安卓桥接）。

## 1. 工作区拓扑与修改边界

同级目录位于 `C:\repo\` 下：

| 仓库 | 默认端口 | 职责 | 常规修改边界 |
| --- | ---: | --- | --- |
| `loom-workspace` | 8800 (process-compose) | 一键启停编排、`.runtime/*.yaml` 动态配置生成、体检 | 可改 |
| `weaver` | 8790 | 全局大脑、调度内核、视觉闭环、Web 控制台 | 可改 |
| `loom-gateway` | 8760 / 8761 | 机柜控制 REST/WS 网关、GRBL 驱动 | **默认只读** |
| `virtual-loom-3d` | 8770 | 3D 虚拟台面与无头相机渲染 | **默认只读** |
| `magic-cloth` | 8795 | 魔法布 Provider（挂卸布匹与技能目录） | **默认只读** |
| `loom-arena` | 8791 | 考场与仿人评测（硬件校准、基线/候选对比） | **默认只读** |

- 未经用户明确要求，不要修改上游 4 仓（`loom-gateway`、`virtual-loom-3d`、`magic-cloth`、`loom-arena`）的源码。
- 所有沟通、文档与提交信息使用平实好懂的中文。

## 2. Windows PowerShell 与双 Python 环境

统一使用 Windows 原生 `pwsh`（不要切换或依赖 WSL）：

- **`loom-workspace` 单测**（依赖 `psutil` 和 `yaml`，不要用 `weaver\.venv`）：
  ```powershell
  C:\Users\mcflu\miniconda3\Scripts\pytest.exe -q scripts/test_workspace.py
  ```
- **`weaver` 校验与测试**（必须使用 `weaver\.venv`）：
  ```powershell
  C:\repo\weaver\.venv\Scripts\ruff.exe check src tests scripts/p2_shadow_soak.py
  C:\repo\weaver\.venv\Scripts\mypy.exe src
  C:\repo\weaver\.venv\Scripts\pytest.exe -q --cov=weaver
  ```

## 3. 日常启停与模式差异

```powershell
.\loom.ps1 doctor -Mode dev          # 体检端口、依赖与配置
.\loom.ps1 up -Mode dev -Detached    # 启动完整工作台（不注入 arena_url）
.\loom.ps1 up -Mode exam -Detached   # 启动完整工作台并向 Weaver 注入 arena_url（闭环调优用）
.\loom.ps1 status                    # 查看服务、相机、待命与魔法布状态
.\loom.ps1 down                      # 优雅停止并释放全部端口
.\loom.ps1 clean-ports               # 异常残留时清理本工作区端口
```

- `-Mode dev` 与 `-Mode exam` 都会启动全套工作台；区别在于 `-Mode exam` 会把 `arena_url` 写入 `.runtime\weaver.yaml`，供 Weaver 的 P4 闭环调优模块连接 `loom-arena`。
- Windows 下 `down` 的管道退出死锁已在 `scripts/service.py:wait_exit()` 修复（超时会终止子进程后再 join/close 管道）。

## 4. 环境变量、密钥与禁碰文件

- **严禁泄露密钥**：不要在代码、日志、文档、提交记录或聊天输出中打印或写入任何真实 API Key（`VOLCENGINE_API_KEY`、`WEAVER_LLM_API_KEY`、`HF_TOKEN_FOR_CODEX` 等）。
- `.env` 与 `.runtime/` 已被 `.gitignore` 忽略。
- `WEAVER_LLM_*` 配置由 `scripts/config.py` 读取，**仅将非敏感字段与 `api_key_env` 变量名**注入 `.runtime\weaver.yaml`，真实密钥必须只保存在进程环境变量中。
- `LOOM_VIRTUAL_CAMERA_FPS` 控制无头虚拟相机推流帧率（默认 `6`），不影响 Weaver 后端采样频率。
- **严禁触碰、读取修改或提交 `C:\repo\loom-workspace\temp.md`**（用户个人文件，保持未跟踪状态）。

## 5. 跨仓联调踩坑速记

- **`loom-arena` 分数与状态语义**：
  - `total_score` 是**风险分（越低越好）**，不要误判为越高越好。
  - `Desk.snapshot()` 的任务阶段字段是 `phase`（`preparing` / `running` / `grading` / `done` / `failed`），不是 `status`。
  - `mode="capture"` 采集要求基线卷为真人录制（`recorded_human`），否则会返回 409。
- **单机柜单写者**：让考场主动驱动机械臂前，先确认 Weaver 处于 `standby`（待命）状态，避免两边抢锁。
