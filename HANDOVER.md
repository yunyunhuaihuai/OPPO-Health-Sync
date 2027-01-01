# OPPO Health Sync 部署与交接手册

本手册面向接手个人实例的维护者。先完成[本地测试](README.md#本地试跑)，再部署接收服务。接收端、云盘和手机分别验收，可以更快定位缺失数据的环节。

## 1. 从干净环境开始

准备 Linux、Python 3.13、venv、SQLite 命令行工具和支持 bcrypt 的 htpasswd。下例从仓库根目录运行，假设专用非特权服务账号已拥有一个空的 `/srv/health`。服务账号只应访问自己的实例。不要把运行目录设在 Git 工作树或网站静态目录内。

```sh
umask 077
export HEALTH_BASE_DIR=/srv/health
python3 -m venv "$HEALTH_BASE_DIR/.venv"
. "$HEALTH_BASE_DIR/.venv/bin/activate"
python -m pip install -r requirements.txt
mkdir -p "$HEALTH_BASE_DIR/config" "$HEALTH_BASE_DIR/scripts"
cp scripts/*.py "$HEALTH_BASE_DIR/scripts/"
cp config/*_mappings.json "$HEALTH_BASE_DIR/config/"
cp -n config/health.example.json "$HEALTH_BASE_DIR/config/health.json"
cd "$HEALTH_BASE_DIR"
mkdir -p incoming/batches incoming/receipts
python -c "import sys; sys.path.insert(0,'scripts'); from config import load_config; load_config()[1].ensure_runtime_dirs()"
```

编辑 `config/health.json`，填写站点 HTTPS 地址、时区和 rclone 配置路径。示例域名 `health.example.invalid` 不可连接。脚本通过 `HEALTH_BASE_DIR` 寻找配置文件，修改 JSON 的 `base_dir` 无法单独迁移实例。非默认路径需同步修改服务环境、定时任务和配置中的绝对路径。

首次部署时创建凭据。已有实例应恢复原有文件，避免覆盖。以下命令只在文件不存在时创建，令牌不会打印到终端。

```sh
test -e config/webdav.htpasswd || htpasswd -Bc config/webdav.htpasswd health
test -e config/oppo_sync.token || python -c "import secrets; open('config/oppo_sync.token', 'x').write(secrets.token_hex(32))"
chmod 600 config/webdav.htpasswd config/oppo_sync.token
```

入库脚本首次生成签名回执时会创建 `config/receipt.hmac.key`。配置目录须允许服务账号写入。妥善备份凭据和恢复密钥，禁止写入仓库或公开日志。

## 2. 接收与入库

| 组件 | 配置与验收 |
| --- | --- |
| WebDAV | 自备服务，监听 `127.0.0.1:8092`，根目录限定为 `incoming/`，单独启用身份验证。允许客户端写入及移动批次、读取回执。验证未登录请求被拒绝 |
| Python 网关 | 执行 `python scripts/oppo_gateway.py`，默认监听 `127.0.0.1:8090`。处理 `/oppo/` 下的请求，其余请求转发到 WebDAV。检查未携带凭据的 `GET /oppo/api/cursor` 返回 401 |
| HTTPS 入口 | 将站点转发至 8090，保留认证头、请求方法及 WebDAV 的 Destination 头。对外只开放 HTTPS，按上传量配置大小与超时限制 |
| 定时任务 | 可用 systemd 管理网关常驻，每 5 分钟运行一次 `python scripts/healthbridge_ingest.py --no-upload`。使用虚拟环境解释器的绝对路径，工作目录设为实例根目录 |

本仓库没有附带 WebDAV 守护程序、TLS 证书或 systemd 单元。首次验收请保持 rclone 未配置。OPPO 网关在导入后可独立触发云同步，定时任务的 `--no-upload` 仅对该次调用有效。

在另一个终端进入实例目录、激活相同虚拟环境后检查：

```sh
python scripts/health_cli.py status
python scripts/health_cli.py import --no-upload
python scripts/health_cli.py check
```

`import` 会处理待入库文件。仅在准备好导入时执行。若未使用默认 systemd 服务名，检查命令中的单元状态可能与实际进程不一致。

## 3. Android 端

两个独立 Gradle 工程均使用 compileSdk 36、targetSdk 35、minSdk 28。准备 JDK 21、Gradle 8.13 和 Android SDK 36，在源码仓库根目录按需构建。仓库未包含 Gradle Wrapper 和第三方 JAR。

- 只使用 Health Connect 时，执行 `gradle -p android :app:assembleDebug`。
- 需要双通道时，按 [NOTICE.md](NOTICE.md) 准备编译依赖，执行 `gradle -p oppo-health-export/android :app:assembleDebug`。

调试 APK 位于所选工程的 `app/build/outputs/apk/debug/`。生产签名材料自行保管。不要同时启用两个客户端的 Health Connect 上传。先核对服务器地址和授权范围，再用小范围数据测试。OPPO 通道受设备与应用版本影响，使用前确认数据访问授权。

### Health Sync 6.0.4 自动重启同步机制

- **配置项与默认值**：原独立的强杀重启按钮已移除，改为在 OPPO 同步设置中提供持久化开关「每次上传前强制重启 OPPO 健康」（配置键 `force_restart_before_sync`，**默认开启**）。切换后即时保存到应用偏好并写入宿主私有 `dbkey_config.xml`（`0600`）。
- **单轮最多重启一次**：由 [OppoSyncCoordinator.kt](oppo-health-export/android/app/src/main/java/com/hermes/dbkeyhook/OppoSyncCoordinator.kt) 统一执行单飞协调。开启时先执行 `am force-stop com.heytap.health`（不清除应用数据），等待旧守护进程退出后再递增 `sync_nonce` 并静默拉起 `:SportDaemonService`；若当前已有活跃同步（`sync_progress.txt` 处于 `running` 且 120 秒内有心跳），则跳过重启直接挂载跟踪进度。分块上传与网络重试均在同一轮会话内完成，不会重复重启。
- **定时任务分工**：
  - 开关开启时，由独立 WorkManager 任务 `oppo_periodic_sync`（[OppoSyncScheduler.kt](oppo-health-export/android/app/src/main/java/com/hermes/dbkeyhook/OppoSyncScheduler.kt) / [OppoSyncWorker.kt](oppo-health-export/android/app/src/main/java/com/hermes/dbkeyhook/OppoSyncWorker.kt)）按周期先静默重启再触发同步；`ExportWorker` 不再绕过重启自行触发定时周期。
  - 开关关闭时，自动取消 `oppo_periodic_sync`，恢复由 `:SportDaemonService` 原有轮询执行免重启同步。
  - Health Connect 独立通道（`healthbridge_periodic_sync`）不受该开关影响。
- **静默策略与阶段展示**：优先后台静默拉起守护进程，无人值守模式绝不跳转前台界面；仅交互模式在缺少密钥或静默拉起受限时短暂唤起并自动切回 Health Sync。进度条实时展示「强制停止 → 写入配置 → 后台静默重启 → 等待就绪 → 比对/分块上传 → 完成/已是最新/失败」。

## 4. 如何确认一次同步完成

1. **Health Connect** 按[协议](PROTOCOL.md)依次提交数据和清单。检查 `incoming/receipts/` 中相应批次的状态。HTTP 上传成功仅表示文件送达。
2. **OPPO** 通过 `/oppo/` 页面导入本人授权的 ZIP，或检查客户端的增量同步结果。对照 `oppo_sync_batches`、`oppo_sync_chunks` 与 `oppo_sync_watermarks` 确认分块齐全、游标推进。失败文件查看 `oppo/failed/`。
3. **融合** 在两端都记录一次运动，核对 `cloud/summary/workouts.csv` 和对应的单次报告。再次提交同一批数据，确认没有重复增加。以下查询在首次建库并完成融合后执行。

```sh
sqlite3 -readonly database/health_archive.sqlite '
  SELECT match_status, count(*) FROM canonical_workouts GROUP BY match_status;
  SELECT conflict_type, count(*) FROM fusion_conflicts GROUP BY conflict_type;
  PRAGMA quick_check;'
```

4. **导出** 先检查 `cloud/data_coverage.md` 与 `cloud/data_dictionary.md`，最后检查 `cloud/latest.md` 是否更新。报告生成成功和云端上传成功需要分别确认。

## 5. 数据口径与维护

| 层次 | 入口与核查内容 |
| --- | --- |
| Health Connect | [archive_db.py](scripts/archive_db.py) 管理运动及采样。活动热量按重叠区间去重，排查偏差时先比较时间范围 |
| OPPO | [oppo_parser.py](scripts/oppo_parser.py) 解析专项数据。查询版本表时按 `is_current = 1` 筛选，保留原始归档以便重解析 |
| 融合 | [oppo_fusion.py](scripts/oppo_fusion.py) 生成 `canonical_workouts`。先查冲突及原始时间、时长、类别，再调整匹配规则。重新融合会重建结果，避免手改派生表 |

同日睡眠优先采用 Health Connect，缺少覆盖时回退 OPPO。训练负荷按原值除以 100，腕温除以 100，呼吸频率除以 10。区分活动、静息和总热量，避免重复累加。跑姿单位、HRV 算法存在未确认项，遵循导出字典的字段标记。

未知力量动作先保留原始 ID，通过可核对的记录确认后再更新 [oppo_mappings.json](config/oppo_mappings.json)。Health Connect 枚举见 [enum_mappings.json](config/enum_mappings.json)。修改映射后在隔离副本验证解析和报告，再部署到实例。

## 6. 备份、恢复与升级

先在本地检查明文分析目录。启用云同步时准备独立的 rclone 配置，默认普通远端为 `gdrive`，加密远端为 `gdrive-crypt`。确认后者实际使用 crypt，并将恢复材料另存到受控位置。健康报告即使剔除了姓名和 GPS，仍可能识别个人。

```sh
python scripts/health_cli.py upload
python scripts/health_cli.py backup --verify-restore
```

检查返回结果。只有 `status=ok` 且 `restore_verified=True` 才表明本次云端数据库恢复校验成功。`local_only` 表示只有本地备份，`pending_oauth` 表示云端授权尚未就绪。数据库校验不覆盖原始文件和所有配置，需另外抽查。

升级前暂停写入，记录当前版本，保留上版源码、配置、完整数据库快照、原始归档及未处理批次。SQLite 处于 WAL 模式时使用一致性备份，避免直接复制运行中的主库。将快照解压到新的隔离目录，禁用网络同步，执行 `PRAGMA integrity_check;`，核对运动数和最近批次。

若升级失败，停止网关和定时器，保留失败现场，在新目录恢复匹配版本的代码、数据库和配置。确认没有遗留的 WAL 文件混入，重新核对游标和回执，试导出后再切换服务目录。最后补处理快照之后的批次并恢复定时任务。

## 7. 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 401 或 403 | 区分 WebDAV 账号、网关 Basic 认证与增量 Bearer 令牌，检查反向代理是否传递认证头 |
| 批次一直没有回执 | 查看残留的 `.part`、清单、字节数与哈希，核对入库任务及回执写权限 |
| 运动出现两行 | 查看 `needs_review`、时区、运动类型与各端时长，保留冲突供核对 |
| 本地报告正常但云端未变化 | 检查 `state/status.json`、rclone 配置路径、远端名称与授权状态 |
| 只有摘要没有逐秒心率 | 检查源应用是否写入采样、授权时间范围及训练窗口内的样本密度 |
| 仅收到空进度或守护进程未启动 | 检查 Root 授权与 OPPO 健康后台自启动/省电策略；开启「每次上传前强制重启 OPPO 健康」后由协调器在后台静默重启，无人值守模式下若静默拉起失败可先手动同步一次提取密钥 |

提交问题时仅附脱敏后的错误信息、代码版本和模拟复现步骤。不要上传真实健康包、数据库、回执、密钥或完整日志。
