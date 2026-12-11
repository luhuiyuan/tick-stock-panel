# 行情数据备份与恢复 · 设计方案

> 目标：把「数据」页存储卡里那 7 类行情数据（合计约 1.67 GB）整包导出成可迁移的文件，并能在本机或另一台机器上导回去。
> 与现有「配置备份」互补：配置备份管策略/信号/自选等 JSON，本方案只管 parquet 行情本体。

## 1. 范围与边界

| 类别 | 目录 | 当前规模 | 结构 | 主键 |
|---|---|---|---|---|
| 个股维表 | `instruments/` | 1 文件 · 0.1 MB | `instruments.parquet` 单文件 | `symbol` |
| 日 K | `kline_daily/` | 4880 文件 · 297.5 MB | `date=YYYY-MM-DD/part.parquet` | `(symbol, date)` |
| 除权因子 | `adj_factor/` | 1 文件 · 0.6 MB | `all.parquet` 单文件 | `(symbol, trade_date)` |
| Enriched | `kline_daily_enriched/` | 4881 文件 · 656.9 MB | `date=YYYY-MM-DD/part.parquet` | `(symbol, date)` |
| 分钟 K | `kline_minute/` | 66 文件 · 683.4 MB | `date=YYYY-MM-DD/part.parquet` | `(symbol, datetime)` |
| 财务数据 | `financials/` | 0 文件 · 0.0 MB | `income/ balance_sheet/ cash_flow/ metrics/ shares/` 目录树 | 按文件 |
| 扩展数据 | `ext_data/` | 4 文件 · 0.0 MB | `<ext_id>/config.json` + 数据文件 | 按相对路径 |

**不包含**：`cache/`（3.0 GB，可重建）、`backtest_jobs/`（884 MB，任务记录）、`backtest_results/`、`screener_results/`、`logs/`、`ai_cache/`、`research/` 研究产出、`limit_prices/`（由日 K 派生）、`user_data/`（走配置备份）。

**依赖关系**：Enriched 由「日 K + 除权因子 + 个股维表」算出，分钟 K 独立，财务/扩展独立。恢复 Enriched 而不恢复前三类，会出现指标与价格不一致。

## 2. 包格式

ZIP（zip64），parquet 本身已压缩，**用 `ZIP_STORED` 不二次压缩**：deflate 只能再省 2%~5%，却要多花 1 分钟以上 CPU。

```
data-backup-20261210-1620.zip
├─ manifest.json
├─ instruments/instruments.parquet
├─ kline_daily/date=2006-11-13/part.parquet
├─ ...
├─ adj_factor/all.parquet
├─ kline_daily_enriched/date=.../part.parquet
├─ kline_minute/date=.../part.parquet
├─ financials/income/....parquet
└─ ext_data/<ext_id>/config.json
```

`manifest.json`（约几十 KB，不逐文件记 hash，完整性靠 ZIP 自带 CRC32）：

```json
{
  "format": "tick-stock-panel/data-backup",
  "format_version": 1,
  "created_at": "2026-12-10T16:20:00+08:00",
  "app_version": "v0.4.4",
  "tables": {
    "instruments":  {"files": 1,    "bytes": 113708,  "rows": 5432,    "symbols": 5432},
    "kline_daily":  {"files": 4880, "bytes": 311000000, "rows": 12800000,
                     "range": ["2006-11-13", "2026-12-09"]},
    "adj_factor":   {"files": 1,    "bytes": 627975,  "rows": 900000,
                     "range": ["2006-11-13", "2026-12-09"]},
    "enriched":     {"files": 4881, "bytes": 688000000, "rows": 12700000,
                     "range": ["2006-11-13", "2026-12-09"],
                     "schema_hash": "8f3c…", "columns": ["symbol","date","open", "..."]},
    "minute":       {"files": 66,   "bytes": 716000000, "rows": 21000000,
                     "range": ["2026-08-31", "2026-12-08"]},
    "financials":   {"files": 0,    "bytes": 0},
    "ext_data":     {"files": 4,    "bytes": 12000}
  },
  "generation": {"stock": "3f2a…", "etf": "9c11…"}
}
```

`schema_hash` 是 Enriched 列名+类型的摘要。恢复时与当前代码要求的 schema 比对，不一致就**拒绝导入 Enriched**，只能重算——比写进去一批列对不上的数据安全。

## 3. 导出流程

1. `POST /api/data-backup/export {tables: [...], mode: "zip"}` → 建后台任务，返回 `task_id`。
2. 任务内先 `try_acquire_run_slot("data_backup")`：与盘后同步、修复、重算、清空互斥；拿不到直接 409「有数据任务在运行」。
3. 暂停实时行情取数与分钟增量（复用 `/api/data/clear` 的 `quote_service.paused()` + `minute_refresh.stop()` 模式），保证打包期间没有分区被改写。
4. 单遍遍历目标目录，逐文件 `ZipFile.write(src, arcname, ZIP_STORED)` 写入 `data/_backup_tmp/<task_id>/export.zip`，边写边累计 manifest 统计（行数从 parquet metadata 读，不读全表）。
5. 写 `manifest.json` 后再补 `ZipFile` 尾，`os.replace` 成正式文件名，释放 run slot、恢复行情。
6. 前端轮询任务进度（阶段 + 已打包字节 / 总字节），完成后点「下载」走 `FileResponse`，下载结束 10 分钟后清理临时文件。

**磁盘**：导出额外占用 ≈ 包体积（1.7 GB），开始前检查 `shutil.disk_usage` 余量 < 2.5 GB 直接拒绝。

**耗时**：本地 SSD 约 30~60 秒（读 1.7 GB + 写 1.7 GB）。

## 4. 恢复流程

分四步，前两步不写正式数据：

1. **上传**：`POST /api/data-backup/upload`，`UploadFile` 边读边写 `_backup_tmp/<id>/upload.zip`（Starlette 自带 spool，不占内存），返回已收字节供进度条。限制 4 GB。
2. **检查** `POST /api/data-backup/inspect {upload_id}`：
   - 校验 `format` / `format_version`；
   - 逐条目校验路径（白名单目录 + 无 `..` + 非绝对路径 + 非符号链接）；
   - 读 manifest，统计每类文件数、字节、日期范围；
   - 与本地比对：冲突分区数（本地已存在同路径）、缺失依赖（选了 Enriched 但没带日 K）；
   - **不写任何正式目录**，只返回预览与警告。
3. **应用** `POST /api/data-backup/apply {upload_id, tables, mode}` → 后台任务：拿 run slot、暂停行情 → 解压到 staging → 逐类写入 → 刷新状态。
4. **收尾**：
   - `repo.clear_cache()` + `refresh_cache(warm_enriched=False)`，后台预热；
   - 若写了 Enriched：`bump_enriched_generation(data_dir, "stock")`（代际一变，按代缓存整体失效，避免读到旧指标）；
   - 失效前端 `storage` / `status` / `integrity` 查询；
   - 返回每张表的 `written / merged_rows / skipped / failed`。

### 4.1 三种写入语义

| 模式 | 行为 | 适用 |
|---|---|---|
| **合并**（默认） | 包内出现的分区才处理：读本地同名分区 → `concat` → `unique(subset=主键, keep="last")` → 原子写回；本地独有行/日期原样保留 | 增量补齐、换机合并 |
| **覆盖分区** | 包内出现的分区直接整文件替换，包外日期不动 | 完全同源、追求速度 |
| **整体替换** | 先清空该类目录再写入（二次确认） | 数据脏了要重置 |

单文件类（instruments / adj_factor）同样两档：合并用 `unique(subset=主键, keep="last")`；覆盖直接替换文件。

财务、扩展数据按相对路径逐文件覆盖，保留本地额外文件，不删除。

### 4.2 一致性保护

- 写入统一走 `part.parquet.tmp` + `os.replace`，单个分区不会半写；
- 「覆盖分区」模式先把旧文件移到 `_backup_tmp/<task_id>/rollback/`，整批成功才删，失败可回滚；
- 「合并」模式天然幂等，中断后重跑即可；
- 恢复 Enriched 时若 schema_hash 不匹配 → 跳过该表并给出「请用『重算 Enriched』重建」；
- 恢复日 K / 除权因子但没带 Enriched → 结果页提示「Enriched 已落后于日 K」，给一键跳转 `EnrichedRebuildPanel`；
- 恢复完成后可选勾选「运行完整性扫描」（复用 `/api/data/integrity/scan`），不自动清空 `daily_health` 的异常记录。

## 5. 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/data-backup/estimate?tables=` | 各类文件数 / 字节 / 磁盘余量 |
| POST | `/api/data-backup/export` | 建打包任务 → `{task_id}` |
| GET | `/api/data-backup/tasks/{id}` | `{state, phase, done, total, bytes, error}` |
| GET | `/api/data-backup/tasks/{id}/download` | 完成后下载 zip |
| DELETE | `/api/data-backup/tasks/{id}` | 取消 / 清理临时文件 |
| POST | `/api/data-backup/upload` | 流式上传，返回 `upload_id`、`received` |
| POST | `/api/data-backup/inspect` | 预览包内容与冲突，不落正式目录 |
| POST | `/api/data-backup/apply` | 执行恢复 → `{task_id}` |

全部 `Depends(require_management)`，与配置备份一致。任务状态放内存字典 + `_backup_tmp/<id>/state.json`（进程重启后能识别遗留任务并清理）。

## 6. 前端交互

入口放在「数据」页存储卡右上角：`存储 1671.59 MB` 右侧加一个「备份 / 恢复」文字按钮，点开 Modal。

**导出页签**
- 7 类复选，默认全选，每行显示「4880 文件 · 297.5 MB」；
- 顶部汇总「预计 1.67 GB，约 1 分钟」，磁盘不足时红色提示；
- 开始后进度条按「扫描 → 打包（xx%）→ 完成」，完成后出现「下载备份」；
- 提示文案：导出期间实时行情与分钟增量会暂停。

**恢复页签**
- 拖拽/选择 zip → 上传进度（字节 + 百分比）；
- 上传完自动 inspect，展示：来源版本/时间、各表文件数与日期范围、冲突分区数、警告（缺依赖、schema 不符）；
- 勾选要恢复的表 + 选模式（合并 / 覆盖分区），整体替换折叠在「高级」里；
- 执行时进度：「解压 → 校验（xx/9800）→ 写入日 K（xx/4880）→ 刷新缓存」；
- 结果页：每表「新增 x 行 / 覆盖 y 行 / 跳过 z 个分区」，以及后续动作按钮（重算 Enriched、完整性扫描）。

## 7. 安全与容量

- 仅管理权限；CSRF 沿用现有中间件；
- ZIP 条目白名单：只允许 `manifest.json` 与 7 个目录前缀；拒绝绝对路径、`..`、符号链接、可执行文件；
- 条目数 ≤ 30000，单条目 ≤ 1 GB，解压总量 ≤ 4 GB；
- 只读 parquet（`pl.read_parquet_schema` 校验），不执行包内任何内容；
- 恢复前检查 `disk_usage.free` ≥ 包体积 × 2 + 500 MB（staging + 回滚）；
- 临时目录启动时清理 24 小时前的残留。

## 8. 性能预算（本机 SSD）

| 阶段 | 1.67 GB 全量 |
|---|---|
| 导出扫描 + 打包（store） | 30~60 s |
| 上传（30 MB/s 内网） | ~60 s |
| 解压 + 校验 | 30~40 s |
| 合并日 K（4880 分区） | 40~60 s |
| 合并 Enriched（4881 分区） | 60~90 s |
| 合并分钟 K（66 × 10 MB） | 40~60 s |
| 刷新缓存（后台预热） | 不阻塞结果页 |

## 9. 分期

- **P0（本次实现）**：7 类全量导出、单文件上传、inspect 预览、合并/覆盖分区两种模式、日 K + Enriched + 分钟 K + 单文件类 + 财务/扩展、缓存与代际刷新、前端 Modal。
- **P1**：分片上传与断点续传（>2 GB 或弱网）、任务取消与回滚 UI、按日期区间导出（只备份最近 N 年）。
- **P2**：定时自动备份（保留最近 3 份）、备份到指定目录/网盘、增量包（只含新增日期分区）。

## 10. 不做的事

- 不做跨版本 schema 迁移（列对不上就重算）；
- 不备份 `cache/`、任务记录、日志、研究产出；
- 不在恢复时自动重算 Enriched（耗时不可控，交给用户点按钮）；
- 不做包内压缩（parquet 已压缩，deflate 性价比低）。

## 11. 需要拍板的三个点

1. **默认恢复模式**：建议「合并」，牺牲一点速度换取不丢本地独有日期；若你更在意 1 分钟内的恢复速度，可默认「覆盖分区」。
2. **Enriched 是否随包导出**：占 657 MB（全包的 39%），但可以重算。建议默认勾选、但恢复时可单独取消。
3. **入口位置**：建议数据页存储卡；若你希望集中管理，也可以放到「设置 → 数据备份」与配置备份并列。

## 12. 实现状态（P0 已落地）

已按拍板结果实现：默认**覆盖分区**、Enriched **默认勾选可单独取消**、入口在**数据页存储卡**。

| 层 | 文件 | 内容 |
|---|---|---|
| 服务 | `backend/app/services/data_backup.py` | 7 类表定义、导出（ZIP_STORED + manifest）、检查（路径白名单/冲突/依赖/schema）、恢复（覆盖分区 / 按主键合并）、回滚副本、进度与取消 |
| 接口 | `backend/app/api/data_backup.py` | estimate / export / tasks / download / upload / inspect / apply / cancel；run slot 互斥；执行期间暂停行情与分钟增量；完成后刷新缓存与 Enriched 代际 |
| 前端 | `frontend/src/components/data/DataBackupDialog.tsx` | 导出页签（勾选 + 预估 + 进度 + 下载）、恢复页签（上传进度 + 预览 + 警告 + 模式 + 结果） |
| 入口 | `frontend/src/pages/Data.tsx` | 存储卡右上角「备份 / 恢复」 |
| 测试 | `backend/tests/test_data_backup.py` | 8 项：估算、导出、检查、覆盖语义、合并语义、zip slip、未知目录、schema 不匹配跳过 |

本机实测（1.64 GB / 9831 文件）：

- 导出 **11 秒**，包体 1639.9 MB（store 不压缩）；
- 上传 1.7 GB 约 **5 秒**（本地回环），检查 < 1 秒；
- 覆盖恢复 66 个分钟分区（683 MB）**4 秒**；
- 合并恢复单文件维表 5227 行正常，`merged=1`。

任务生命周期：弹窗只是观察窗口，关掉不会中断打包/恢复；重新打开会自动接上仍在跑的任务，
或 24 小时内那次成功的导出（可直接下载）。任务表只存在进程内存，进程重启后任务记录丢失，
磁盘上的包变成无主目录，下次导出时会一并清理（`sweep_orphans`，10 分钟保护期）。真要中断，
弹窗里有「取消」，取消后临时包立即删除。跨进程续传需 P1 的任务持久化。
