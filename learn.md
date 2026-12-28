
## 股价数据处理流程全链路分析

本项目 (`investment_data`) 是一个**A股股价数据的众包数据集**，核心目标是为 Microsoft Qlib 量化框架提供高质量、经过校验的日线行情数据。整条链路可以概括为：

```
Tushare API / CSI 官网 → Python 脚本采集 → Dolt 版本化数据库 (MySQL 协议) → SQL 合并为 final 表 → Qlib CSV 导出 → 标准化 → 二进制 .bin 打包 → GitHub Release 发布
```

下面逐层拆解。

---

### 一、数据获取层 (Data Collection)

#### 1.1 数据源

| 数据源 | 前缀 | 用途 | 脚本位置 |
|--------|------|------|----------|
| Tushare | `ts_` | 日线 OHLCV、复权因子、指数行情、指数权重、交易日历 | `tushare/*.py` |
| Wind | `w_` | 高质量静态历史数据 (截至2019年) | `one_time_db_scripts/wind_export.sql` |
| Caihui | `c_` | 高质量静态历史数据 (截至2019年) | `one_time_db_scripts/caihui_export.sql` |
| CSI 官网 | — | 官方指数成分股快照 (xls) | `ops/collect_index_constituents.py` |

**主数据源是 Tushare**，通过 `tushare.pro_api()` 获取数据（`tushare/update_a_stock_eod_price_to_latest.py:17`）。

#### 1.2 获取流程详解

**a) 交易日历 (`tushare/dump_day_calendar.py`)**
- 调用 `pro.trade_cal(exchange='SSE', is_open='1')` 获取上交所开市日历
- 存入 Dolt 的 `ts_trade_day_calendar` 表

**b) 个股日线行情 (`tushare/update_a_stock_eod_price_to_latest.py`)**
- 先查 Dolt 中 `ts_a_stock_eod_price` 的最大交易日期（要求行数 >1000 才算有效，`update_a_stock_eod_price_to_latest.py:192-197`）
- 通过 `get_trade_cal()` 获取待补充的交易日列表
- 对每个交易日，调用两个 Tushare 接口：
  - `pro.daily(trade_date=...)` — OHLCV 行情
  - `pro.adj_factor(trade_date=...)` — 复权因子
- **合并校验**：两者按 `ts_code` + `trade_date` 做 one-to-one merge，计算 `adj_close = close * adj_factor`（`update_a_stock_eod_price_to_latest.py:160-166`）
- 检查任何字段不能为 NaN，复权因子必须 >0

**c) 指数行情 (`tushare/dump_index_eod_price.py`)**
- 对 6 个指数 (CSI 300/500/800/1000/All Share + 000300) 调用 `pro.index_daily()`
- 支持 Tushare 频率限制的优雅降级 (1次/分钟、1次/小时、5次/天)

**d) 指数权重 (`tushare/dump_index_weight.py`)**
- 以 14 天为窗口调用 `pro.index_weight()`（`dump_index_weight.py:34-40`）
- 校验返回字段的完整性和日期范围

**e) 官方指数成分 (`ops/collect_index_constituents.py`)**
- 直接从中证指数公司官网下载 xls 文件 (`oss-ch.csindex.com.cn`)
- 校验 5 个指数的成分数量和集合关系 (CSI300 + CSI500 = CSI800)
- 存入 `ts_index_constituent` 表

#### 1.3 采集时间窗口控制

`ops/collection_window.py` 是一个关键的**收盘等待机制**：

- 使用 `Asia/Shanghai` 时区
- 如果在 16:00 触发，会等待到 17:00 (最多等1小时) 再采集当天收盘数据
- 17:00 之前只采集前一天及更早的数据
- **作用**：避免拿到盘中不完整的日内数据，误当作全天收盘数据入库

---

### 二、数据存储层 (Storage)

#### 2.1 Dolt — 版本化 MySQL 数据库

这是整个项目的核心设计选择。Dolt 是一个 **Git for Data** 的数据库，兼具 MySQL 协议和 Git 式版本控制。

**连接方式**：所有脚本通过 `mysql+pymysql://root:@127.0.0.1/investment_data` 连接，使用 SQLAlchemy 或直接 pymysql。

**核心表结构**：

| 表名 | 内容 | 角色 |
|------|------|------|
| `ts_a_stock_eod_price` | Tushare 原始日线 (含 adjclose) | **原始数据层** |
| `ts_link_table` | 符号映射 + 复权比率 | **桥接层** |
| `final_a_stock_eod_price` | 合并后的最终价格 | **规范数据层** |
| `ts_index_weight` | 指数权重 | 原始数据层 |
| `ts_index_constituent` | CSI 官方成分股 | 原始数据层 |
| `ts_trade_day_calendar` | SSE 交易日历 | 元数据 |
| `ts_provider_factor_scale` | 供应商因子转换基点 | 元数据 |
| `ts_collection_verification` | 采集校验哈希 | 审计层 |
| `ts_provider_reconciliation` | 协调审计记录 | 审计层 |

#### 2.2 原始 → 规范的合并逻辑 (`tushare/regular_update.sql`)

这是最关键的数据转换，分三步：

**步骤 1：维护 `ts_link_table` 符号映射**
```sql
-- 将 Tushare 代码 600519.SH 转换为 Qlib 格式 SH600519
INSERT IGNORE INTO ts_link_table (w_symbol, link_symbol, link_date)
SELECT concat(substr(symbol,8,2), substr(symbol,1,6)) as w_symbol, 
       symbol as link_symbol, max(tradedate) as link_date
FROM ts_a_stock_eod_price WHERE tradedate = (select max(tradedate)...)
```
- `link_symbol` = Tushare 格式 (如 `600519.SH`)
- `w_symbol` = Qlib 格式 (如 `SH600519`)
- `adj_ratio` = 不同数据源复权价的换算比率

**步骤 2：计算 adj_ratio**
- 对于有 Wind 数据的股票：`adj_ratio = ts_adjclose / w_adjclose`（在 link_date 当天）
- 对于 Tushare 新增的股票：`adj_ratio = 1`（无历史基准）

**步骤 3：生成 `final_a_stock_eod_price`**
```sql
INSERT IGNORE INTO final_a_stock_eod_price (...)
SELECT ts.tradedate, link.w_symbol as symbol,
       ts.high, ts.low, ts.open, ts.close, ts.volume,
       ROUND(ts.adjclose / link.adj_ratio, 2) as adjclose,
       ts.amount
FROM ts_a_stock_eod_price ts
LEFT JOIN ts_link_table link ON ts.symbol = link.link_symbol
```

**为什么要 link_table？**
- 不同数据源 (Wind/Caihui/Tushare) 的复权基准不同（各自的 factor=1.0 的起点不同）
- 需要一个"换算比率"使所有数据源的复权价在同一基准上可比
- `link_date` 取每个股票各自的首个有效交易日（而非固定日期），因为不同股票的上市日期不同

---

### 三、数据校验层 (Validation)

这是本项目最突出的设计——极其严格的多层校验：

#### 3.1 采集时校验

**a) 复权因子锚点检查 (`verify_adjustment_anchor`)**
- 在每次采集前，对已存储的最新交易日，重新拉取 Tushare 当天的 `adj_factor`
- 比对 `stored_adjclose / stored_close` 是否等于当前 `adj_factor`
- **作用**：检测 Tushare 是否对历史复权因子进行了追溯调整 (restatement)
- 如果发现不匹配，**立即中止采集**，防止在不一致的基准上追加新数据

**b) 供应商因子基点对齐 (`ts_provider_factor_scale`)**
- 记录 Tushare 复权因子的基准转换
- `align_factor_basis()` 函数将新拉取的 adj_factor 乘以注册的 scale
- **作用**：当 Tushare 更改了某股票的复权基准时，通过 scale 对齐历史数据

**c) 数据完整性检查**
- 每个交易日的价格数据要求 OHLCV 字段全部非空 (`update_a_stock_eod_price_to_latest.py:155-157`)
- 行数 >1000 的门槛确保不是部分数据
- 失败重试 3 次

#### 3.2 源认证 (`ops/source_certificate.py`)

- 采集完成后，对 6 张受保护表计算 `DOLT_HASHOF_TABLE()` 哈希
- 将哈希、交易日、Git 修订版本写入 `ts_collection_verification` 表
- **发布前必须验证**：当前 Dolt 快照的表哈希与采集时记录的哈希完全一致
- **作用**：防止采集完成后被外部写入篡改，确保发布的数据就是采集器验证过的数据

#### 3.3 发布协调 (`ops/reconcile_unpublished.py`)

- 对已发布 Release 与当前 Dolt 快照之间的差异进行协调
- 校验已发布的历史价格不被修改（通过 `dolt_diff` 检查）
- 只允许追加新交易日，不允许修改已发布的数据
- 对外部采集器写入的数据进行因子基点转换，使其与主采集器一致

---

### 四、数据导出层 (Export to Qlib)

`dump_qlib_bin.sh` 是最终的打包脚本，将 Dolt 中的数据转为 Qlib 二进制格式：

#### 4.1 导出为 CSV (`qlib/dump_all_to_qlib_source.py`)
- 从 `final_a_stock_eod_price` 查询所有数据
- 计算 VWAP = `amount / volume * 10`
- 按股票代码分文件写入 CSV (如 `SH600519.csv`)

#### 4.2 标准化 (`qlib/normalize.py`)
- 继承 Qlib 的 `YahooNormalizeCN1d` 类
- 加入 VWAP 列到标准调整范围
- 使用 Dolt 中存储的 SSE 交易日历作为对齐日历
- 删除非交易日的数据行
- **复权调整**：将价格转为后复权，但保留原始 amount（使 `adj_volume * adj_vwap = amount`）

#### 4.3 转为二进制 (`qlib/dump_bin_sequential.py`)
- 加载 Qlib 官方的 `dump_bin.py` (通过 `QLIB_DUMP_BIN_PATH` 指定固定版本)
- 逐股票将 CSV 转为 `.bin` 文件
- 使用串行处理 (max_workers=1) 避免进程池死锁

#### 4.4 指数成分导出 (`qlib/dump_index_weight.py`)
- 按成分变化日期生成 instruments 文件 (如 `csi300.txt`)
- 每行格式：`symbol\tstart_date\tend_date`
- 合并连续的成分区间，避免重复行

#### 4.5 未来日历导出 (`tushare/dump_day_calendar.py`)
- 生成 `calendars/day_future.txt`，包含所有已知未来交易日

#### 4.6 确定性打包
- 设置统一时间戳 (`SOURCE_DATE_EPOCH`)
- `tar --sort=name --format=ustar` 确保文件顺序一致
- `gzip -n -9` 无时间戳压缩
- **作用**：相同输入总是产生字节级相同的 `qlib_bin.tar.gz`，便于哈希校验

---

### 五、发布层 (Publication)

#### 5.1 CI/CD 工作流

两个 GitHub Actions 工作流：

| 工作流 | 触发 | 作用 |
|--------|------|------|
| `data_update.yml` | 每小时 :30 | 运行 `daily_update.sh` 采集数据 |
| `upload_release.yml` | 每天 18:47/19:17/20:17 (北京时间) | 运行 `dump_qlib_bin.sh` 打包发布 |

**并发控制**：两个工作流共享 `investment-data-dolt-volume` 并发组，确保不会同时操作同一个 Dolt checkout。

#### 5.2 Docker 镜像固定

- Dockerfile 构建时将 Git commit SHA 写入 `/opt/investment-data/REVISION`
- 工作流通过 `docker pull chenditc/investment_data:sha-${GITHUB_SHA}` 获取精确版本
- 校验镜像 digest 和 revision 标签完全匹配
- **作用**：采集和发布都运行在不可变、可审计的环境中

#### 5.3 Release Gate (`release_gate.sh`)
- 发布前查询 DoltHub 检查数据是否新鲜
- 如果交易日的数据缺失，触发采集而非发布
- **作用**：避免发布过期的数据包

---

### 六、整条链路的架构图

```
┌────────────────────────────────────────────────────────────────┐
│  数据源                                                         │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌───────────────┐   │
│  │ Tushare  │  │ Wind/    │  │ CSI 官网  │  │ GitHub        │   │
│  │ API      │  │ Caihui   │  │ xls      │  │ (已发布Release)│   │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └───────┬───────┘   │
└───────┼─────────────┼─────────────┼────────────────┼───────────┘
        │             │             │                │
        ▼             ▼             ▼                ▼
┌───────────────────────────────────────────────────────────────┐
│  采集层 (Python)                                               │
│  update_a_stock_eod_price_to_latest.py  ← 复权因子锚点校验       │
│  dump_index_eod_price.py                 ← 指数行情             │
│  dump_index_weight.py                    ← 指数权重             │
│  collect_index_constituents.py           ← 官方成分             │
│  collection_window.py                    ← 17:00 收盘等待       │
└───────────────────┬───────────────────────────────────────────┘
                    │  pymysql / SQLAlchemy (MySQL 协议)
                    ▼
┌───────────────────────────────────────────────────────────────┐
│  存储层 — Dolt 版本化数据库                                      │
│  ┌─────────────────────┐    ┌──────────────────────┐          │
│  │ ts_a_stock_eod_price│    │ ts_index_weight      │          │
│  │ (原始日线)           │    │ ts_index_constituent │          │
│  └──────────┬──────────┘    └──────────────────────┘          │
│             │ regular_update.sql                              │
│             ▼                                                 │
│  ┌─────────────────────┐    ┌──────────────────────┐          │
│  │ ts_link_table       │───▶│ final_a_stock_eod_   │          │
│  │ (符号映射+复权比率)    │    │ price (最终规范数据)   │          │
│  └─────────────────────┘    └──────────┬───────────┘          │
│                                        │                      │
│  ┌─────────────────────┐               │                      │
│  │ ts_collection_      │◄── source_certificate.py (哈希认证)   │
│  │ verification        │                                      │
│  └─────────────────────┘                                      │
│  ┌─────────────────────┐                                      │
│  │ ts_provider_        │◄── reconcile_unpublished.py          │
│  │ reconciliation      │    (发布后协调外部写入)                 │
│  └─────────────────────┘                                      │
└────────────────────────────┬──────────────────────────────────┘
                             │  dolt commit / dolt push
                             ▼
┌───────────────────────────────────────────────────────────────┐
│  DoltHub 远程仓库 (chenditc/investment_data)                   │
│  GitHub Actions 缓存 (按 Dolt commit 哈希做 key)                │
└────────────────────────────┬──────────────────────────────────┘
                             │  dump_qlib_bin.sh
                             ▼
┌───────────────────────────────────────────────────────────────┐
│  导出层                                                        │
│  dump_all_to_qlib_source.py  → CSV (按股票分文件)               │
│  normalize.py                → 标准化 (复权调整, 日历对齐)        │
│  dump_bin_sequential.py      → .bin 二进制                     │
│  dump_index_weight.py        → instruments/csi*.txt           │
│  dump_day_calendar.py        → calendars/day_future.txt       │
│  tar --sort=name + gzip -n   → 确定性 qlib_bin.tar.gz          │
└────────────────────────────┬──────────────────────────────────┘
                             │
                             ▼
┌───────────────────────────────────────────────────────────────┐
│  发布层 — GitHub Release                                       │
│  qlib_bin.tar.gz       (数据包)                                │
│  qlib_bin.manifest.json (10字段溯源清单)                        │
│  → 用户下载 → validate_archive.py 校验 → 解压到 ~/.qlib/         │
└───────────────────────────────────────────────────────────────┘
```

---

### 七、设计选择的作用、原因与好处总结

| 设计 | 作用 | 原因 | 好处 |
|------|------|------|------|
| **Dolt 版本化数据库** | 存储原始+规范数据，支持版本回溯 | 量化研究需要可复现的历史数据快照；需要知道某天入库的数据是什么版本 | 每次 `dolt commit` 产生不可变快照；可通过 `DOLT_HASHOF_TABLE()` 做哈希校验；支持 `AS OF '<commit>'` 查询历史版本 |
| **多数据源 + link_table** | 合并 Wind/Caihui/Tushare 为统一数据集 | 单一数据源有覆盖盲区 (退市股票数据、2019年前历史)；不同源复权基准不同 | 退市公司的数据也能保留；通过 adj_ratio 统一复权基准，使跨源数据可比 |
| **17:00 收盘等待** | 确保只采集完整收盘数据 | Tushare 在 15:00-16:00 才发布当日数据，盘中拉到的可能是部分数据 | 避免把不完整的日内数据当作全天数据入库，污染历史 |
| **复权因子锚点校验** | 采集前验证已有数据未被追溯调整 | Tushare 可能修改历史复权因子 (restatement)，导致新旧数据复权基准不一致 | 在追加新数据前发现问题，防止在不一致基准上叠加数据；fail-closed 设计确保宁可停也不产出错误数据 |
| **source_certificate 哈希认证** | 绑定采集结果与发布结果 | 防止采集后被外部写入篡改数据；确保发布的数据就是采集器验证过的 | 发布前比对表哈希，任何外部修改都会导致发布失败 |
| **Docker 镜像 digest 固定** | 采集和发布运行在不可变环境 | 防止代码或依赖被悄悄修改后影响数据正确性 | 可审计：每个发布的数据包都能追溯到确切的代码 commit 和镜像 digest |
| **确定性 tar 打包** | 相同数据产生字节级相同的压缩包 | 便于哈希校验和增量下载 | 用户可以通过 sha256 验证数据完整性；相同内容不需要重新下载 |
| **GitHub Actions 缓存 Dolt 快照** | 避免每次都从 DoltHub 冷克隆 | Dolt 数据库很大 (570MB+)，冷克隆耗时 | 后续运行可秒级恢复快照，大幅缩短 CI 时间 |
| **reconcile_unpublished 协调** | 安全处理外部写入器的数据 | 有外部采集器可能用旧版本代码写入数据 | 只转换未发布的新增行，不修改已发布历史；记录审计日志到 `ts_provider_reconciliation` |
| **manifest.json 溯源清单** | 记录数据包的完整来源链 | 用户需要验证数据来源可信 | 包含 release_tag、dolt_commit、代码 commit、镜像 digest、archive sha256，用户可逐项验证 |
| **fail-closed 设计** | 任何校验失败都中止流程 | 宁可不产出数据，也不产出错误数据 | 数据质量优先于可用性——这正是量化研究的核心需求 |

---

### 八、关键文件索引

| 环节 | 文件 |
|------|------|
| 主采集脚本 | `tushare/update_a_stock_eod_price_to_latest.py` |
| 指数行情 | `tushare/dump_index_eod_price.py` |
| 指数权重 | `tushare/dump_index_weight.py` |
| 官方成分 | `ops/collect_index_constituents.py` |
| 收盘等待 | `ops/collection_window.py` |
| 交易日历 | `ops/trading_calendar.py` |
| 合并 SQL | `tushare/regular_update.sql` |
| 初始加载 SQL | `tushare/initial_loading.sql` |
| 源认证 | `ops/source_certificate.py` |
| 发布协调 | `ops/reconcile_unpublished.py` |
| Qlib CSV 导出 | `qlib/dump_all_to_qlib_source.py` |
| 标准化 | `qlib/normalize.py` |
| 二进制打包 | `qlib/dump_bin_sequential.py` |
| 指数成分导出 | `qlib/dump_index_weight.py` |
| 打包脚本 | `dump_qlib_bin.sh` |
| 日常更新编排 | `daily_update.sh` |
| CI: 数据更新 | `.github/workflows/data_update.yml` |
| CI: 发布 | `.github/workflows/upload_release.yml` |
| Dockerfile | `Dockerfile` |

整套链路体现了"数据质量高于一切"的设计哲学：多源交叉验证、版本化存储、哈希级溯源、确定性打包、fail-closed 校验——每一层都有明确的防护机制，确保量化研究者拿到的每一个字节都可追溯、可复现。