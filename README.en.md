# OPPO Health Sync

English · [简体中文](README.md)

Self-hosted workout and health data sync for **OPPO and OnePlus phones**. Combine OPPO Health and Android Health Connect records in SQLite, then export your history as CSV and Markdown. Google Drive sync and encrypted backups are optional.

For example, Health Connect might record your heart rate during a gym session while OPPO Health stores the weight and reps for each set. When the two records match, you get one workout report with both the heart rate curve and the set details.

[Deployment guide (Chinese)](HANDOVER.md) · [Batch protocol (Chinese)](PROTOCOL.md) · [Third-party notices](NOTICE.md)

## How it works

```mermaid
flowchart LR
    HC[Health Connect] --> W[WebDAV batches]
    OH[OPPO Health] --> U[Incremental upload or ZIP]
    W --> S[(SQLite)]
    U --> S
    S --> M[Workout matching]
    M --> E[CSV and Markdown]
    E -. Optional sync .-> G[Google Drive]
    S -. Encrypted backup .-> C[rclone crypt]
```

- **Health Connect** provides heart rate, speed, cadence, steps, sleep stages and active energy where available.
- **OPPO Health** adds strength sets, swim laps, SWOLF, running dynamics, training load and device-specific measurements.
- **Workout matching** compares activity type, start time and duration. Close matches take priority. Ambiguous candidates stay separate with a `needs_review` flag. Source records remain available for review. See [matching rules](scripts/oppo_fusion.py).

Availability and sampling frequency depend on the device, app version and permissions.

## Try the server tests

Run these commands from the repository root in a Python 3.13 virtual environment. The tests use temporary directories and synthetic data. No phone or cloud account is required.

```sh
python -m pip install -r requirements.txt
python scripts/test_phase2_pipeline.py
python scripts/test_phase3a_incremental.py
```

Four tests cover archive validation, sleep fallback and unknown exercises, heart rate association, and repeated or out-of-order chunks. The gateway test requires Linux with bcrypt and fcntl. It is skipped on Windows. [GitHub Actions](.github/workflows/tests.yml) runs the suite on Ubuntu.

## Choose a client

| Client | Use it for |
| --- | --- |
| [Health Sync 6.0.4](oppo-health-export/android/) | Both data sources in one Android app. Automatic OPPO collection requires root, LSPosed and a compatible OPPO Health version. |
| [HealthBridge](android/) | Standalone Health Connect uploads with user-granted read permissions. |

Enable only one Health Connect uploader. Both Android projects target SDK 35 and compile against SDK 36. Use JDK 21 and Gradle 8.13. The integrated client requires a separate [compile-time JAR](NOTICE.md).

In Health Sync 6.0.4, the standalone force-stop-and-sync button has been replaced by a persisted **force-restart OPPO Health before upload** toggle in OPPO sync settings (enabled by default). When enabled, each sync round silently runs `am force-stop` once (without clearing app data), waits for the daemon to be ready, and then runs incremental uploads; chunk uploads and network retries never restart again. It applies to manual OPPO sync, one-tap dual-source sync, and unattended scheduled sync (coordinated via a separate WorkManager job when enabled), leaving the Health Connect channel unaffected. When disabled, the existing no-restart sync flow is used. Sync progress displays each execution stage, and unattended background syncs never launch foreground activities.

## Self-hosting

Start with the [example configuration](config/health.example.json). The Linux server uses a separate WebDAV service, a [Python gateway](scripts/oppo_gateway.py) behind HTTPS and a [scheduled batch importer](scripts/healthbridge_ingest.py). Replace the placeholder URL with a server you control before syncing. The [operations guide](HANDOVER.md) covers configuration, verification and recovery.

| Report | Contents |
| --- | --- |
| `latest.md` | Recent workouts and sleep |
| `summary/workouts.csv` | Workout index and totals |
| `summary/last_30_days.csv` | Daily activity over the last month |
| `workouts/YYYY/MM/` | Session reports and sample-level CSV files |
| `data_coverage.md` and `data_dictionary.md` | Missing data, field definitions and units |

Only process data you are authorized to access. CSV and Markdown reports contain sensitive health data in plain text, even when encrypted backups are enabled. Keep reports private and use synthetic examples in issues.

## Credits and licensing

The OPPO Android module is adapted from [foxlesbiao/oppo-health-export at dde2f7d](https://github.com/foxlesbiao/oppo-health-export/tree/dde2f7dae40e85225b334d052f236350be7d3282). The upstream project provided the export module, chunked uploads and incremental sync design. This project integrates Health Connect, changes the Android interface and scheduling, and adds a dual-source archive, workout matching, reports and cloud backups.

Upstream code retains its [MIT license](oppo-health-export/LICENSE), copyright © 2026 foxlesbiao. No separate license has been selected for the new code.

This independent project is unofficial and is not affiliated with or endorsed by OPPO, OnePlus or Google.
