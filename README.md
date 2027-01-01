# OPPO Health Sync

简体中文 · [English](README.en.md)

适用于 OPPO 和 OnePlus 手机的非官方自托管项目，与 OPPO、OnePlus 和 Google 无隶属或背书关系。

把 Android Health Connect 和 OPPO 健康里分散的运动记录合成一份训练日志。数据保存在自托管的 SQLite 数据库里，可导出 CSV 和 Markdown，也可以通过 rclone 同步到 Google Drive。

例如，一次力量训练结束后，Health Connect 里有心率曲线，OPPO 健康里有每组的动作、重量和次数。匹配成功后，你可以从同一份训练报告查看这两类数据，统计训练次数时也只算一次。

本项目的 OPPO 客户端基于 [foxlesbiao/oppo-health-export](https://github.com/foxlesbiao/oppo-health-export) 修改。感谢原作者提供 OPPO 数据导出和增量同步的基础实现。改动范围见下方的[项目来源](#项目来源)。

[部署与交接](HANDOVER.md) · [Health Connect 批次协议](PROTOCOL.md) · [第三方代码与许可](NOTICE.md)

```mermaid
flowchart LR
  H[Health Connect] --> W[WebDAV 批次]
  O[OPPO 健康] --> U[增量分块或 ZIP]
  W --> D[(SQLite 原始记录)]
  U --> D
  D --> M{运动匹配}
  M -->|唯一匹配| A[合并明细]
  M -->|单源或冲突| B[单独保留]
  A --> R[CSV 与 Markdown]
  B --> R
  R -.可选同步.-> G[Google Drive]
  D -.加密备份.-> C[rclone crypt]
```

## 能看到什么

| 想了解的问题 | 导出文件 |
| --- | --- |
| 最近一次训练和睡眠怎么样？ | `latest.md` |
| 过去一个月的运动量如何变化？ | `summary/last_30_days.csv` |
| 每次训练的时长、距离和热量是多少？ | `summary/workouts.csv` |
| 每组力量训练、每趟游泳或跑步过程中的心率如何变化？ | `workouts/YYYY/MM/` 下的单次报告和明细 CSV |
| 哪些指标缺失，字段单位是什么？ | `data_coverage.md` 和 `data_dictionary.md` |

实际可用的指标和采样间隔取决于设备、应用版本及授权范围。原始数据没有逐秒采样时，无法还原逐秒曲线。

## 两条数据通道

| 来源 | 主要数据 | 传输方式 |
| --- | --- | --- |
| Health Connect | 心率、速度、步频、步数、睡眠、活动热量 | WebDAV 批次上传 |
| OPPO 健康 | 力量训练组、泳趟与 SWOLF、跑姿、训练负荷、HRV、血氧等 | 增量分块上传，也支持手动导入 ZIP |

[Health Sync 6.0.4](oppo-health-export/android/) 包含两条通道，根目录的 [HealthBridge](android/) 可单独同步 Health Connect。使用集成版时，建议只启用一个 Health Connect 上传端。

Health Connect 通道需要用户授予相应的读取权限。OPPO 自动采集依赖 Root、LSPosed 和兼容的 OPPO 健康版本。只想体验服务端处理流程时，可以直接运行下方的模拟测试。

### OPPO 同步前自动重启（6.0.4）

界面不再保留独立的强杀重启按钮，改为在 OPPO 同步设置中提供**「每次上传前强制重启 OPPO 健康」**开关，**默认开启**并持久化保存：

- **开关开启**：每轮同步前自动执行一次 `am force-stop`（不清除应用数据），优先在后台静默拉起守护进程，待其就绪后执行增量上传。分块上传与网络重试均在同一轮会话内完成，不会重复重启。
- **开关关闭**：沿用原有免重启同步逻辑，由守护进程直接响应同步指令与定时间隔。
- **生效范围**：手动「仅同步 OPPO 加密库」、顶部「一键同步全部数据」、无人值守定时同步（开启开关时由独立的 WorkManager 任务协调，关闭时回到守护进程轮询）。Health Connect 独立通道不受影响。
- **进度与静默策略**：进度卡片会实时显示当前阶段（强制停止、写入配置、后台静默重启、等待就绪、增量比对与分块上传）；无人值守后台任务不会弹前台界面，仅交互模式下在缺少密钥或静默拉起受限时短暂唤起并自动切回 Health Sync。

## 同一次运动如何合并

服务端分别保存两边的原始记录，再生成统一的运动索引 `canonical_workouts`。重新计算匹配关系时可以回查原始数据。

1. 先检查运动类型是否兼容。开始时间相差不超过 5 秒、时长相差不超过 15 秒的记录优先匹配。
2. 其余候选允许最多 90 秒的开始时间偏差，同时检查时长，并在双方都有有效距离时比较距离。
3. 只有能确定一对一关系时才合并。同一优先级有多个候选时，保留记录并标记 `needs_review`，冲突写入 `fusion_conflicts`。只有一方记录的运动也会保留。

具体规则见 [oppo_fusion.py](scripts/oppo_fusion.py)。查看训练总次数时，请留意待核对记录可能包含同一场运动。

## 本地试跑

用 Python 3.13 在仓库根目录运行以下命令。测试在临时目录生成模拟数据，无需手机、健康档案或云端账号。建议使用独立虚拟环境。

```sh
python -m pip install -r requirements.txt
python scripts/test_phase2_pipeline.py
python scripts/test_phase3a_incremental.py
```

Windows 可运行四项测试，覆盖 ZIP 校验、睡眠回退与未知动作提示、心率关联、乱序分块与重复上传。网关用例依赖 Linux 的 `fcntl`，在 Windows 上会显示 `[SKIP]`。GitHub Actions 配置在 Ubuntu 上运行全部五项。

## 自托管

服务端按 Linux 环境设计。下面列出需要自行配置的组件，仓库未提供一键部署。

| 组件 | 入口与职责 |
| --- | --- |
| 存储配置 | 按[交接手册](HANDOVER.md)复制 [配置模板](config/health.example.json)，设置数据目录、时区、WebDAV 地址和可选的 rclone 远端 |
| 接收服务 | [oppo_gateway.py](scripts/oppo_gateway.py) 处理 OPPO 上传，将 Health Connect 请求转发给独立的 WebDAV 服务。网关依赖 bcrypt，对外需配置 HTTPS |
| 数据入库 | [healthbridge_ingest.py](scripts/healthbridge_ingest.py) 扫描 Health Connect 批次，[oppo_importer.py](scripts/oppo_importer.py) 处理 OPPO 归档和增量分块 |
| 报告与备份 | [exporter.py](scripts/exporter.py) 生成报告，[cloud_sync.py](scripts/cloud_sync.py) 负责可选的云同步和加密备份 |

仅处理本人或已获授权的数据。首次同步前，确认客户端上传地址指向自己控制的服务器。分析用的 CSV 和 Markdown 是明文，包含健康指标和活动时间。即使启用了 rclone crypt 备份，也请限制分析目录的访问权限。

## 项目来源

本项目基于 [OPPO Health Export 的 dde2f7d 版本](https://github.com/foxlesbiao/oppo-health-export/tree/dde2f7dae40e85225b334d052f236350be7d3282) 进行二次开发。

- **上游已有** Android 导出模块、分块上传、服务端同步游标和基于行哈希的去重机制，以及配套的 Flask 和 MCP 服务。
- **本项目的改动** 包括调整 Android 界面和后台同步流程，将 Health Connect 接入 Health Sync，并在根目录 `scripts/` 中提供双源入库、运动匹配、冲突记录、报告生成和云端备份流程。这条归档流程无需运行上游 MCP 服务。

上游代码采用 [MIT License](oppo-health-export/LICENSE)，版权归原作者所有（Copyright © 2026 foxlesbiao）。该许可说明针对上游代码，本仓库新增部分尚未指定许可证。
