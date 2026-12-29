# HealthBridge 同步协议与数据结构文档 (`healthbridge.v1`)

> 适用范围：Health Sync 的 Health Connect 通道及独立 HealthBridge ↔ 自托管服务器 `healthbridge_ingest.py`

## 1. WebDAV 目录与原子提交流程

WebDAV 根目录：`https://health.example.invalid/`（对应服务器隔离目录 `/srv/health/incoming/`）。

```text
/
├── batches/
│   ├── healthbridge_<YYYYMMDDTHHMMSSZ>_<batch_uuid>.ndjson.gz.part  # 临时上传中（服务器忽略）
│   ├── healthbridge_<YYYYMMDDTHHMMSSZ>_<batch_uuid>.ndjson.gz       # MOVE 重命名后的不可变批次
│   └── healthbridge_<YYYYMMDDTHHMMSSZ>_<batch_uuid>.meta.json       # 最终提交清单（含 SHA-256）
└── receipts/
    ├── <batch_uuid>.receipt.json                                     # 单批次签名回执
    └── index.json                                                    # 最近 300 批回执汇总索引（手机一次 GET 批量确认）
```

### 三步原子提交与五级状态流转
1. **手机读取 Health Connect** → 流式写入应用私有临时文件并同步计算 SHA-256 → 事务写入本地 SQLite `pending_batches(status='queued')` 并同步推进 `changes_token` / 回填游标。
2. **上传 WebDAV**：
   - Step 1: `PUT /batches/<filename>.part`
   - Step 2: `MOVE /batches/<filename>.part` → `/batches/<filename>`（`Overwrite: T`）
   - Step 3: `PUT /batches/<base>.meta.json`（包含 `filename`、`size_bytes`、`sha256`、`record_count`、`sample_count`、`sync_kind`、`app_version`、`install_id`、`generated_at_utc`）
   - 成功后本地状态转为 `uploaded`（此时**不删除**本地文件，不以 HTTP 200 等同于入库成功）。
3. **服务器校验与入库**：
   - `healthbridge_ingest.py` 仅扫描 `.meta.json`，核对对应 `.ndjson.gz` 存在且 `size_bytes` 与 `sha256` 完全一致。
   - 单事务原子写入 `/srv/health/database/health_archive.sqlite`（按 `batch_id` / `sha256` 幂等去重）；归档原始批次到 `/srv/health/snapshots/batches/YYYY/MM/`；从 `incoming/batches/` 清理已入库文件。
   - 生成带服务器 HMAC-SHA256 签名的回执并更新 `/receipts/index.json`。
4. **手机批量确认与清理**：
   - 下次同步时一次 `GET /receipts/index.json`，核对 `batch_id`、`status in ('ingested','duplicate')` 与 `sha256` 后删除本地临时批次文件。

## 2. NDJSON.GZ 行格式

每行一个 UTF-8 JSON 对象，整体 GZIP 压缩：

1. **首行 `type = "batch_header"`**：包含 `schema_version`、`batch_id`、`app_version`、`install_id`（随机 UUID，不含 IMEI/Android ID）、`sync_kind`（`quick_initial` / `backfill` / `incremental` / `reconcile` / `heartbeat`）、SDK 状态及后台/历史读取授权状态。
2. **可选探测行 `type = "probe_report"`**：包含权限统计、心率采样密度（运动 vs 非运动中位间隔）、睡眠分期/圈次/分段/力量次数可用性及各类型来源统计；服务器收到后自动刷新 `data_coverage.md`。
3. **数据行 `type = "record"`**：
   - `operation`: `"upsert"` 或 `"delete"`
   - `data_type`:
     - 运动：`exercise_session`（含 `exercise_type_code`、`exercise_type_sdk_name`、`segments[]`、`laps[]`，**不含 GPS 轨迹**）
     - 心率：`heart_rate`（含完整 `samples: [{time_ms, bpm}]`，**不降采样、不设数量上限**）、`resting_heart_rate`、`heart_rate_variability_rmssd`
     - 睡眠：`sleep_session`（含完整 `stages: [{start_time_ms, end_time_ms, stage_type_code, stage_type_sdk_name}]`）
     - 活动与体征：`steps`、`distance`、`speed`、`steps_cadence`、`active_calories_burned`、`total_calories_burned`、`oxygen_saturation`、`respiratory_rate`、`floors_climbed`、`elevation_gained`、`vo2_max`、`weight`、`body_fat`、`lean_body_mass`
     - 未知/未来类型：服务器自动原样保留在 `raw_extra_records` 表中，绝不静默丢弃。
   - `operation = "delete"`（来自 Health Connect `DeletionChange`）：服务器仅标记 `source_deleted_flag = 1`，**不永久删除长期档案**。

## 3. 安全与隐私约束

- 全程强制 HTTPS（`usesCleartextTraffic="false"`），系统标准 CA 校验，禁用重定向（`followRedirects=false`）且校验目标主机名一致才附带 Basic Auth。
- WebDAV 密码通过 Android Keystore `AES/GCM/NoPadding` 加密存储，禁止系统云备份（`allowBackup="false"`），禁止 Logcat 打印密码、Authorization 头及原始健康明细。
- 不申请定位、运动路线、通讯录、短信、相机、麦克风或外部存储权限。
