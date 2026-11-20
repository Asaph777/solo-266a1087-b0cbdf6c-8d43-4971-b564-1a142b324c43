# DICOM 影像批处理服务（匿名化 / 重标识 / CT 照射事件目录）

影像数据管理员将导出的 DICOM 整理为供研究数据湖关联使用的副本。本服务提供网页批量上传
未压缩 DICOM、统一换号处理、并下载整批处理结果（zip）的能力；同时提供**浏览器目录**，
按匿名 PatientID 与匿名 Study UID 查询已发布的单帧 CT，并按 `IrradiationEventUID`
对照射事件归组。

## 处理规则

对每个上传的 DICOM 文件：

| 项目 | 处理方式 |
| --- | --- |
| `PatientName`（含嵌套 PN） | **清空**（保留元素，值置空） |
| `PatientID`（含嵌套） | **替换**为确定性派生的 12 位数字新 ID（`P` + 12 位） |
| `StudyInstanceUID` / `SeriesInstanceUID` / `SOPInstanceUID` | **统一换号** |
| 上述三类 UID 的**全部嵌套引用**（序列内、文件元信息内） | 同步换号 |
| 文件元信息 `MediaStorageSOPInstanceUID` | 与新 `SOPInstanceUID` 同步 |
| SOP Class UID、Transfer Syntax UID、Implementation Class UID | **保持原样** |
| `FrameOfReferenceUID` 等其他非身份 UID | **保持原样** |
| 像素数据（PixelData） | **逐字节保持原样** |
| 传输语法 | 仅接受未压缩（Implicit/Explicit VR LE、Explicit VR BE），压缩语法整批拒绝 |

### UID 换号如何保证一致

- 新 UID 由 `(角色, 原 UID)` 通过 SHA-256 **确定性派生**，结构为
  `<机构前缀>.0.<31 位十进制>`，满足 DICOM UID 规范（仅数字与点、每段无前导零、总长 ≤ 64）。
- 因为是纯函数派生，**同一原标识在任何批次、任何时间、任何并发 worker/进程下都得到同一新标识**；
  “引用先上传、目标实例后上传”也天然一致，不依赖写入顺序。
- 派生结果同时持久化到 SQLite（`uid_mappings` / `patient_mappings`），作为审计与数据湖关联依据。
- 身份 UID 的角色优先级高于标签提示：例如 `ReferencedStudySequence` 中承载 Study UID 的
  `ReferencedSOPInstanceUID` 会按 study 角色而非 sop 角色换号（见合成样例 `sr_001.dcm`）。

## 数据完整性与可靠性保证

1. **同字节复用**：同一 `SOPInstanceUID` 且原文件 SHA-256 相同，直接复用既有处理结果。
2. **字节冲突整批拒绝**：同一 `SOPInstanceUID` 但字节不同，整个批次标记 `failed`，
   不产生任何可下载产物。并发首次提交的竞态由 IMMEDIATE 事务内的哈希比对兜底。
3. **无半批可下载**：批次只有在全部文件处理、入库、zip 打包并原子 rename 成功后才置为 `ready`；
   zip 先写临时文件再 `os.replace`，失败/中断的批次下载返回 409。
4. **重启恢复**：进程启动时将遗留的 `processing` 批次标记 `failed`；已成功入库的实例与映射
   **保留不丢**，重新上传即可复用且标识不变。
5. **重试不变号**：确定性派生 + 映射表只插入不更新（`INSERT OR IGNORE`），重试绝不改变标识。
6. **先落盘后入库**：对象文件 `fsync` + 原子 rename 后才写数据库记录。

## 浏览器目录：单帧 CT 照射事件归组

同一次扫描可能重建出多个 CT 序列。服务对每个已发布的**单帧 CT**（SOP Class 为
CT Image Storage 且非多帧）登记目录元数据，全部使用匿名后的新标识，并按
`IrradiationEventUID`（(0008,3010)，递归查找含嵌套序列）归组。

### 归组规则（按序列计算）

- 带事件号的实例永远按自身事件号**确定归属**（`confirmed`），重算不改变其归属；
- 同一序列只有 **1 个**已知事件号时，该序列的无号实例标为**推定归属**（`presumed`）；
- 同一序列有 0 个或 **≥2 个**事件号时，无号实例列为**待归组**（`pending`）；
- 因此同一序列随新批次发布第二个事件号时，原先推定的实例自动退回待归组，
  有号实例保留各自归属；
- 跨批重复发布的同一实例（以匿名 SOP UID 为主键）只列一次。

### 可靠性语义

1. **批次与目录同事务生效**：新批次置 `ready` 与目录写入在同一个 IMMEDIATE 事务中，
   目录刷新以 SAVEPOINT 隔离——即便目录写入失败，批次仍照常 `ready`、ZIP 照常下载，
   旧目录保持不变，事后可用补建修复。
2. **历史检查可从已发布 ZIP 补建**：补建在后台线程扫描所有 `ready` 批次的 ZIP，
   扫描阶段不持有数据库写锁，**期间新批次仍可发布**；所有登记与归组在最后一个
   事务中一次生效。
3. **首次就绪即覆盖当时已发布的 CT**：补建完成后目录包含补建开始时已发布的全部
   单帧 CT；补建期间发布的新批次由其自身发布事务登记，两者汇合后目录无遗漏。
4. **失败不展示部分结果，可重试**：首次补建失败时目录为 `failed` 且不写任何条目；
   已就绪目录重新补建失败时保留旧目录与旧条目（状态仍为 `ready`，仅记录错误）。
5. **重启恢复**：进程启动时回收中断的补建任务——首次构建退回 `failed`（可重试），
   已就绪目录仅清除补建标志，旧归组结果继续可读。
6. **日常查询读物化结果**：归组结果保存在 `catalog_entries`，页面查询不再扫描
   ZIP 或对象存储。

## 目录结构

```
app/
  config.py        环境变量配置（数据目录、UID 前缀、上传大小、SQLite 超时）
  db.py            SQLite 连接、WAL、建表、中断恢复
  identifiers.py   确定性 UID / PatientID 派生
  dicom_proc.py    DICOM 校验、标识收集、映射、匿名化重标识、对象落盘
  services.py      批次编排、zip 原子打包、CSV 清单、状态机
  catalog.py       单帧 CT 目录：事件提取、归组算法、物化刷新、ZIP 补建
  web.py           Flask 路由与应用工厂
  wsgi.py          gunicorn 入口
  templates/       上传页、批次详情页、目录列表/详情页
samples/
  generate_samples.py  合成样例生成器（含跨文件引用）
  data/                生成的 4 个样例 DICOM
tests/             pytest 测试（含多进程并发与中断恢复）
Dockerfile
docker-compose.yml
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

健康检查：`GET /healthz`。

数据持久化在命名卷 `dicom_data`（容器内 `/data`），包含：

- `dicom.db`（SQLite，WAL 模式）
- `objects/`（内容寻址的处理后 DICOM）
- `tmp/`（上传暂存，按批次隔离，结束即清理）
- `batches/`（最终 zip，原子写入）

## 本地开发（无 Docker）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# 生成含跨文件引用的合成样例
python samples/generate_samples.py

# 运行测试（31 个，含多进程并发、目录归组与 ZIP 补建）
pytest -q

# 本地启动
DICOM_DATA_DIR=./data python -m flask --app app.wsgi:app run --debug
```

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DICOM_DATA_DIR` | `/data` | 数据根目录 |
| `DICOM_UID_PREFIX` | `1.2.826.0.1.3680043.10.9999`（IANA 测试弧） | 派生 UID 的组织前缀，**生产必须替换**为机构合法前缀，≤30 字符 |
| `MAX_CONTENT_LENGTH` | `2147483648`（2GB） | 单请求上传上限（字节） |
| `SQLITE_BUSY_TIMEOUT_MS` | `30000` | SQLite 写锁等待 |
| `FLASK_SECRET_KEY` | 开发占位 | 会话密钥，生产必须替换 |

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 上传表单与批次列表 |
| POST | `/upload` | multipart 多文件上传并同步处理，重定向到批次详情 |
| GET | `/batches/<id>` | 批次状态、错误信息、文件清单 |
| GET | `/batches/<id>/download` | 下载整批 zip（仅 `ready` 可用，否则 409） |
| GET | `/catalog` | 浏览器目录：按匿名 PatientID/Study 列出检查与目录状态，含手动补建表单 |
| GET | `/catalog/<匿名PatientID>/<匿名StudyUID>` | 检查详情：按序列与 IrradiationEventUID 展示归组结果 |
| POST | `/catalog/backfill` | 按表单中的匿名 PatientID + Study UID 发起后台 ZIP 补建 |
| POST | `/catalog/<匿名PatientID>/<匿名StudyUID>/backfill` | 对已登记检查发起/重试后台补建（刷新） |
| GET | `/healthz` | 健康检查 |

下载的 zip 内含处理后的 DICOM（以新 SOP UID 命名）与 `manifest.csv`，
清单列出每个文件的原/新 PatientID、三级 UID 映射及原文件 SHA-256，供数据湖关联。

## 合成样例说明

`samples/generate_samples.py` 生成 4 个未压缩 Explicit VR Little Endian 文件：

- `ct_001.dcm` / `ct_002.dcm`：两张 64×64 带像素的 CT，共享 Study/Series；
  `ct_001` 带 `IrradiationEventUID`、`ct_002` 无事件号，用于演示目录的推定归属；
- `rs_001.dcm`：RT Structure Set，经 `ReferencedFrameOfReferenceSequence`
  → `RTReferencedStudySequence` → `ContourImageSequence` 跨文件引用两张 CT 的 SOP UID；
- `sr_001.dcm`：Enhanced SR，含 `ReferencedStudySequence`、`ReferencedSeriesSequence`、
  `CurrentRequestedProcedureEvidenceSequence` 三级嵌套引用。
