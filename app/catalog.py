"""浏览器目录：单帧 CT 按 IrradiationEventUID 的归组、查询与 ZIP 补建。

术语与不变量
------------
- 目录元数据全部基于**匿名后的新标识**（新 PatientID / Study / Series / SOP UID）。
- ``ct_instances`` 以匿名 SOP UID 为主键，跨批重复发布的同一实例只登记一次。
- 归组规则按**序列**计算：
  * 带 IrradiationEventUID 的实例永远按自身事件号 ``confirmed`` 归属；
  * 序列内只有 1 个已知事件号时，无号实例推定归属（``presumed``）到该事件；
  * 序列内有 0 个或 >=2 个事件号时，无号实例列为待归组（``pending``）。
  因此同一序列随新批次出现第二个事件号时，重算后原推定实例自动退回 pending，
  有号实例的归属保持不变。
- 归组结果物化在 ``catalog_entries``，日常查询只读该表；目录刷新是“全量重算 +
  同事务替换”，天然幂等。
- 补建只在最后一个 IMMEDIATE 事务里写库，失败时不会留下任何部分结果。
"""
from __future__ import annotations

import csv
import io
import logging
import sqlite3
import threading
import zipfile
from dataclasses import dataclass

import pydicom
from pydicom.tag import Tag
from pydicom.uid import CTImageStorage

from .db import get_db, immediate_tx

logger = logging.getLogger(__name__)

# Irradiation Event UID（DICOM 标准标签 (0008,3010)，VR=UI）
TAG_EVENT_UID = Tag("IrradiationEventUID")


class CatalogError(Exception):
    """目录补建/刷新失败。"""


@dataclass(frozen=True)
class CtRecord:
    """一个已发布单帧 CT 实例的目录元数据（全部为匿名新标识）。"""

    new_sop_uid: str
    new_patient_id: str
    new_study_uid: str
    new_series_uid: str
    event_uid: str | None
    first_batch_id: str


# ----------------------------------------------------------------- DICOM 提取
def is_single_frame_ct(ds: pydicom.Dataset) -> bool:
    """CT Image Storage 且非多帧（无 NumberOfFrames 或显式等于 1）。"""
    if "SOPClassUID" not in ds or str(ds.SOPClassUID) != str(CTImageStorage):
        return False
    if "NumberOfFrames" in ds:
        try:
            return int(ds.NumberOfFrames) == 1
        except (TypeError, ValueError):
            return False
    return True


def extract_event_uid(ds: pydicom.Dataset) -> str | None:
    """递归查找 IrradiationEventUID，取文档顺序中第一个非空值。

    单帧 CT 通常不含功能组序列；标签若出现在任意嵌套序列中也能被发现。
    多值 UI 取第一个值。找不到返回 None（即“无号实例”）。
    """
    found: list[str] = []

    def callback(_ds, elem):
        if elem.tag != TAG_EVENT_UID or elem.value is None:
            return
        value = elem.value
        if isinstance(value, (list, pydicom.multival.MultiValue)):
            values = [str(v) for v in value if v]
        else:
            values = [str(value)] if value else []
        if values:
            found.append(values[0])

    ds.walk(callback, recursive=True)
    return found[0] if found else None


def records_from_plan(plan, batch_id: str) -> list[CtRecord]:
    """从批次计划提取单帧 CT 记录（复用/新处理实例都包含在内）。

    事件 UID 不属于三类换号 UID，匿名化前后保持原样；这里直接从原始数据集
    提取，与从已发布匿名对象中读到的值一致。新标识取自计划中的确定性映射。
    """
    records: list[CtRecord] = []
    for pf in plan.files:
        if not is_single_frame_ct(pf.ds):
            continue
        records.append(
            CtRecord(
                new_sop_uid=plan.uid_remap[pf.sop_uid],
                new_patient_id=plan.patient_remap[pf.patient_id],
                new_study_uid=plan.uid_remap[pf.study_uid],
                new_series_uid=plan.uid_remap[pf.series_uid],
                event_uid=extract_event_uid(pf.ds),
                first_batch_id=batch_id,
            )
        )
    return records


# ----------------------------------------------------------------- 归组算法
def _compute_membership(
    new_patient_id: str,
    new_study_uid: str,
    rows: list[sqlite3.Row],
) -> list[tuple[str, str | None, str, str]]:
    """根据 ct_instances 行计算 (series, event_uid, membership, sop) 条目。"""
    by_series: dict[str, list[tuple[str | None, str]]] = {}
    for row in rows:
        by_series.setdefault(row["new_series_uid"], []).append(
            (row["event_uid"], row["new_sop_uid"])
        )

    entries: list[tuple[str, str | None, str, str]] = []
    for series_uid, items in sorted(by_series.items()):
        distinct_events = sorted({event for event, _ in items if event})
        single_event = distinct_events[0] if len(distinct_events) == 1 else None
        for event_uid, sop_uid in items:
            if event_uid:
                # 有号实例：始终保留自身事件号的确定归属
                entries.append((series_uid, event_uid, "confirmed", sop_uid))
            elif single_event is not None:
                # 全序列只有一个已知事件号：无号实例推定归属
                entries.append((series_uid, single_event, "presumed", sop_uid))
            else:
                # 无任何事件号，或存在多个事件号无法推定：待归组
                entries.append((series_uid, None, "pending", sop_uid))
    # 稳定排序，保证目录输出与测试可预测
    entries.sort(key=lambda e: (e[0], e[1] or "", e[2], e[3]))
    return entries


def _upsert_catalog_row(
    conn: sqlite3.Connection,
    new_patient_id: str,
    new_study_uid: str,
    status: str,
    building: int,
    error: str | None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO catalogs"
        "(new_patient_id, new_study_uid, status, building, error) VALUES(?,?,?,?,?)",
        (new_patient_id, new_study_uid, status, building, error),
    )
    conn.execute(
        "UPDATE catalogs SET status=?, building=?, error=?, "
        "updated_at=datetime('now') WHERE new_patient_id=? AND new_study_uid=?",
        (status, building, error, new_patient_id, new_study_uid),
    )


def refresh_study_catalog(
    conn: sqlite3.Connection, new_patient_id: str, new_study_uid: str
) -> int:
    """基于 ct_instances 全量重算某检查的归组结果并同事务替换。

    调用方必须已持有写事务（IMMEDIATE）。返回写入条目数。
    """
    rows = conn.execute(
        "SELECT new_series_uid, event_uid, new_sop_uid FROM ct_instances "
        "WHERE new_patient_id=? AND new_study_uid=? "
        "ORDER BY new_series_uid, event_uid, new_sop_uid",
        (new_patient_id, new_study_uid),
    ).fetchall()
    entries = _compute_membership(new_patient_id, new_study_uid, rows)
    conn.execute(
        "DELETE FROM catalog_entries WHERE new_patient_id=? AND new_study_uid=?",
        (new_patient_id, new_study_uid),
    )
    conn.executemany(
        "INSERT INTO catalog_entries"
        "(new_patient_id, new_study_uid, new_series_uid, event_uid, membership, "
        "new_sop_uid) VALUES(?,?,?,?,?,?)",
        [
            (new_patient_id, new_study_uid, series_uid, event_uid, membership, sop_uid)
            for series_uid, event_uid, membership, sop_uid in entries
        ],
    )
    _upsert_catalog_row(conn, new_patient_id, new_study_uid, "ready", 0, None)
    return len(entries)


def publish_ct_records(conn: sqlite3.Connection, batch_id: str, plan) -> None:
    """批次发布事务内调用：登记本批单帧 CT 并刷新受影响检查的目录。

    与批次状态更新处于同一 IMMEDIATE 事务，保证“新批次和目录更新一起生效”。
    跨批重复实例靠主键 INSERT OR IGNORE 只登记一次。
    """
    records = records_from_plan(plan, batch_id)
    for rec in records:
        conn.execute(
            "INSERT OR IGNORE INTO ct_instances"
            "(new_sop_uid, new_patient_id, new_study_uid, new_series_uid, "
            "event_uid, first_batch_id) VALUES(?,?,?,?,?,?)",
            (
                rec.new_sop_uid,
                rec.new_patient_id,
                rec.new_study_uid,
                rec.new_series_uid,
                rec.event_uid,
                rec.first_batch_id,
            ),
        )
    studies = {(rec.new_patient_id, rec.new_study_uid) for rec in records}
    for new_patient_id, new_study_uid in sorted(studies):
        refresh_study_catalog(conn, new_patient_id, new_study_uid)


# ----------------------------------------------------------------- 日常查询
def list_studies() -> list[sqlite3.Row]:
    """目录页：所有已登记检查及其目录状态与 CT 实例数。"""
    conn = get_db()
    try:
        return conn.execute(
            "SELECT c.new_patient_id, c.new_study_uid, c.status, c.building, "
            "c.error, c.updated_at, "
            "(SELECT COUNT(*) FROM ct_instances i "
            " WHERE i.new_patient_id=c.new_patient_id "
            "   AND i.new_study_uid=c.new_study_uid) AS ct_count "
            "FROM catalogs c ORDER BY c.updated_at DESC, c.new_study_uid"
        ).fetchall()
    finally:
        conn.close()


def get_catalog(new_patient_id: str, new_study_uid: str) -> sqlite3.Row | None:
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM catalogs WHERE new_patient_id=? AND new_study_uid=?",
            (new_patient_id, new_study_uid),
        ).fetchone()
    finally:
        conn.close()


def get_grouped_entries(
    new_patient_id: str, new_study_uid: str
) -> list[dict]:
    """读取保存的归组结果，按序列 -> 事件分组组织，供页面直接渲染。

    只查 catalog_entries，不触碰 ZIP/对象存储。
    """
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM catalog_entries WHERE new_patient_id=? AND new_study_uid=? "
            "ORDER BY new_series_uid, "
            "CASE membership WHEN 'confirmed' THEN 0 WHEN 'presumed' THEN 1 ELSE 2 END, "
            "event_uid, new_sop_uid",
            (new_patient_id, new_study_uid),
        ).fetchall()
    finally:
        conn.close()

    series_map: dict[str, dict] = {}
    for row in rows:
        series = series_map.setdefault(
            row["new_series_uid"], {"series_uid": row["new_series_uid"], "events": [],
                                    "pending": []}
        )
        if row["membership"] == "pending":
            series["pending"].append(row["new_sop_uid"])
            continue
        group = next(
            (g for g in series["events"]
             if g["event_uid"] == row["event_uid"]
             and g["membership"] == row["membership"]),
            None,
        )
        if group is None:
            group = {"event_uid": row["event_uid"],
                     "membership": row["membership"], "sop_uids": []}
            series["events"].append(group)
        group["sop_uids"].append(row["new_sop_uid"])
    return list(series_map.values())


# ----------------------------------------------------------------- ZIP 补建
def _ready_batch_zips(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, zip_path, created_at FROM batches "
        "WHERE status='ready' AND zip_path IS NOT NULL "
        "ORDER BY created_at, id"
    ).fetchall()


def _parse_manifest(text: str) -> dict[str, dict[str, str]]:
    """manifest.csv -> {new_sop_uid: {new_patient_id, new_study_uid}}。"""
    reader = csv.DictReader(io.StringIO(text))
    return {
        row["new_sop_uid"]: {
            "new_patient_id": row["new_patient_id"],
            "new_study_uid": row["new_study_uid"],
        }
        for row in reader
    }


def request_backfill(new_patient_id: str, new_study_uid: str) -> bool:
    """登记并抢占一个补建任务。返回 False 表示该检查已在补建中。

    - 检查尚无目录行（功能上线前的历史检查）：插入 building 行；
    - 已 ready 的目录允许再次补建（手动刷新），期间 building=1 但旧目录照常可读；
    - failed 的检查重试：回到 building，清空旧错误。
    """
    conn = get_db()
    try:
        with immediate_tx(conn):
            row = conn.execute(
                "SELECT building, status FROM catalogs "
                "WHERE new_patient_id=? AND new_study_uid=?",
                (new_patient_id, new_study_uid),
            ).fetchone()
            if row is not None and row["building"]:
                return False
            conn.execute(
                "INSERT OR IGNORE INTO catalogs"
                "(new_patient_id, new_study_uid, status, building) "
                "VALUES(?,?,'building',1)",
                (new_patient_id, new_study_uid),
            )
            # 首次构建进入 building；已 ready 的刷新保留 ready，旧结果继续可读
            conn.execute(
                "UPDATE catalogs SET building=1, "
                "status=CASE WHEN status='ready' THEN 'ready' ELSE 'building' END, "
                "error=NULL, updated_at=datetime('now') "
                "WHERE new_patient_id=? AND new_study_uid=?",
                (new_patient_id, new_study_uid),
            )
            return True
    finally:
        conn.close()


def _finish_backfill_failure(
    new_patient_id: str, new_study_uid: str, was_ready: bool, message: str
) -> None:
    conn = get_db()
    try:
        with immediate_tx(conn):
            # 首次构建失败：标记 failed 且不写任何条目（无部分结果）；
            # 刷新已存在目录失败：保留旧目录（ready + 旧条目原样可读）。
            conn.execute(
                "UPDATE catalogs SET building=0, status=?, error=?, "
                "updated_at=datetime('now') WHERE new_patient_id=? AND new_study_uid=?",
                ("ready" if was_ready else "failed", message,
                 new_patient_id, new_study_uid),
            )
    except sqlite3.Error:
        logger.exception("回写补建失败状态也失败: %s/%s", new_patient_id, new_study_uid)
    finally:
        conn.close()


def backfill_study(new_patient_id: str, new_study_uid: str) -> int:
    """从已发布 ZIP 补建一个检查的目录，返回归组条目数。

    扫描阶段只读 ZIP、不持有数据库写锁，期间新批次可以正常发布；
    所有实例登记与目录重算在最后一个 IMMEDIATE 事务中一次生效。
    任何失败都抛出 CatalogError，且不会留下部分结果。
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT building, status FROM catalogs "
            "WHERE new_patient_id=? AND new_study_uid=?",
            (new_patient_id, new_study_uid),
        ).fetchone()
        if row is None or not row["building"]:
            raise CatalogError("补建任务未登记或已结束，请重新发起")
        was_ready = row["status"] == "ready"
        zip_rows = _ready_batch_zips(conn)
    finally:
        conn.close()

    pending_records: list[CtRecord] = []
    found = False
    try:
        for batch in zip_rows:
            zip_path = batch["zip_path"]
            try:
                zf = zipfile.ZipFile(zip_path)
            except (OSError, zipfile.BadZipFile) as exc:
                raise CatalogError(f"批次 {batch['id']} 的 ZIP 无法读取: {exc}") from exc
            with zf:
                try:
                    manifest = _parse_manifest(
                        zf.read("manifest.csv").decode("utf-8-sig")
                    )
                except KeyError as exc:
                    raise CatalogError(
                        f"批次 {batch['id']} 的 ZIP 缺少 manifest.csv"
                    ) from exc
                targets = [
                    sop for sop, meta in manifest.items()
                    if meta["new_patient_id"] == new_patient_id
                    and meta["new_study_uid"] == new_study_uid
                ]
                if not targets:
                    continue
                found = True
                for new_sop_uid in targets:
                    member = f"{new_sop_uid}.dcm"
                    try:
                        with zf.open(member) as fh:
                            ds = pydicom.dcmread(fh)
                    except Exception as exc:  # noqa: BLE001 - ZIP 内数据不可信
                        raise CatalogError(
                            f"批次 {batch['id']} 中 {member} 无法解析: {exc}"
                        ) from exc
                    if not is_single_frame_ct(ds):
                        continue
                    pending_records.append(
                        CtRecord(
                            new_sop_uid=new_sop_uid,
                            new_patient_id=new_patient_id,
                            new_study_uid=new_study_uid,
                            new_series_uid=str(ds.SeriesInstanceUID),
                            event_uid=extract_event_uid(ds),
                            first_batch_id=batch["id"],
                        )
                    )
        if not found:
            raise CatalogError("已发布 ZIP 中未找到该检查的任何实例")

        conn = get_db()
        try:
            with immediate_tx(conn):
                for rec in pending_records:
                    conn.execute(
                        "INSERT OR IGNORE INTO ct_instances"
                        "(new_sop_uid, new_patient_id, new_study_uid, "
                        "new_series_uid, event_uid, first_batch_id) "
                        "VALUES(?,?,?,?,?,?)",
                        (
                            rec.new_sop_uid,
                            rec.new_patient_id,
                            rec.new_study_uid,
                            rec.new_series_uid,
                            rec.event_uid,
                            rec.first_batch_id,
                        ),
                    )
                count = refresh_study_catalog(conn, new_patient_id, new_study_uid)
            return count
        finally:
            conn.close()
    except Exception as exc:
        if not isinstance(exc, CatalogError):
            exc = CatalogError(f"目录补建失败: {exc}")
        _finish_backfill_failure(
            new_patient_id, new_study_uid, was_ready, str(exc)
        )
        raise exc


def start_backfill_thread(new_patient_id: str, new_study_uid: str) -> bool:
    """后台线程执行补建，不阻塞请求与批次发布。返回是否成功抢占任务。"""
    if not request_backfill(new_patient_id, new_study_uid):
        return False

    def worker() -> None:
        try:
            backfill_study(new_patient_id, new_study_uid)
        except CatalogError:
            logger.warning(
                "目录补建失败 %s/%s", new_patient_id, new_study_uid, exc_info=True
            )
        except Exception:  # noqa: BLE001 - 线程兜底，异常已在 backfill 内落库
            logger.exception(
                "目录补建异常 %s/%s", new_patient_id, new_study_uid
            )

    threading.Thread(
        target=worker,
        name=f"catalog-backfill-{new_study_uid[-12:]}",
        daemon=True,
    ).start()
    return True
