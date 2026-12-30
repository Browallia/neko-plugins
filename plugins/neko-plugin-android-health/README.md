# Android Health Sync

`neko-plugin-android-health` (**安卓健康同步**) 0.1.0 requires Neko 1.5.0 or later and uses manifest schema 2.0. It combines sleep stages, heart rate, SpO2, steps and workouts in a local SQLite database. The dashboard and daily and weekly digests show recovery scores and the acute-to-chronic workload ratio (ACWR).

See the [setup guide / 安卓健康同步配置指南](docs/index.md) for sample payloads, WebDAV pulls, HTTPS webhook pushes and local imports.

## Compatible Data Sources

- **Android apps and wearables**: export daily snapshots as `neko_simple_v1` JSON. Sync a watch or band with its companion app first. The plugin does not connect directly to devices.
- **Health Connect**: use an authorized Android exporter to send a JSON `records` array. Preserve record IDs and revision times when sending corrections.
- **Xiaomi Health (小米运动健康)**: use the optional `xiaomi_import_path` setting and `import_xiaomi_archive` action to import a local Privacy Center CSV or ZIP. `xiaomi_import.py` streams the supported CSV files without extracting them to disk.

## Integration

- `plugin.py` uses `neko_plugin_sdk`. The four `secondary` tools, recovery dashboard and digests read local data only.
- `adapters.py` normalizes snapshots and individual records. `db.py` updates intervals and sleep segments by source and recalculates affected days in a transaction. `analytics.py` and `views.py` consume those aggregates.
- `storage:own` isolates the database, `secrets:own` stores credentials, and the host authenticates `http:webhook` requests. `sync.py` uses `ctx.http` for a user-selected public HTTPS WebDAV directory. Custom domains require `network:outbound:*`; the plugin does not request private or loopback access.

## Development

Set `PA_HOST` to an isolated Neko checkout and `PERSONAL_AGENT_HOME` to an empty test directory. Run from the repository root:

```sh
python -m pytest -p no:asyncio -q tests/test_android_health.py tests/test_sdk_boundary.py
```

See the [development guide](../../docs/DEVELOPMENT.md) for packaging and release checks.
