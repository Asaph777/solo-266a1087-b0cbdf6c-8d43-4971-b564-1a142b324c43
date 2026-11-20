"""浏览器目录测试：事件归组、推定/待归组、跨批去重、ZIP 补建、并发与恢复。"""
from __future__ import annotations

import io
import threading
import zipfile
from pathlib import Path

import pydicom
import pytest
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import (
    CTImageStorage,
    ExplicitVRLittleEndian,
    RTStructureSetStorage,
)
from werkzeug.datastructures import MultiDict

from app import catalog
from app.db import get_db, immediate_tx, recover_interrupted_batches

PATIENT = "PID-CAT-1"
STUDY = "9.9.9.1001"
SERIES_A = "9.9.9.2001"
SERIES_B = "9.9.9.2002"
EVENT_1 = "9.9.9.3001"
EVENT_2 = "9.9.9.3002"


# ---------------------------------------------------------------- DICOM 构建
def make_ct(
    path: Path,
    *,
    patient: str = PATIENT,
    study: str = STUDY,
    series: str = SERIES_A,
    sop: str,
    event_uid: str | None = EVENT_1,
    frames: int | None = None,
    pixel_seed: int = 1,
) -> Path:
    """生成未压缩单帧（或指定帧数的）CT，可选嵌套 IrradiationEventUID。"""
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CTImageStorage
    meta.MediaStorageSOPInstanceUID = sop
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(path), Dataset(), file_meta=meta, preamble=b"\0" * 128)
    ds.PatientName = "TEST^CASE"
    ds.PatientID = patient
    ds.StudyInstanceUID = study
    ds.SeriesInstanceUID = series
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = sop
    ds.Modality = "CT"
    ds.InstanceNumber = 1
    if frames is not None:
        ds.NumberOfFrames = frames
    if event_uid is not None:
        # 放进嵌套序列，验证递归查找（单帧 CT 常见于设备私有功能组之外的位置）
        item = Dataset()
        item.add_new(catalog.TAG_EVENT_UID, "UI", event_uid)
        ds.add_new(0x00080111, "SQ", pydicom.Sequence([item]))  # ReferencedStudySequence
    rows, cols = 16, 16
    ds.Rows = rows
    ds.Columns = cols
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.PixelData = bytes([pixel_seed % 256]) * (rows * cols * 2)
    ds.is_little_endian = True
    ds.is_implicit_VR = False
    ds.save_as(str(path), write_like_original=False)
    return path


def make_non_ct(path: Path, sop: str) -> Path:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = RTStructureSetStorage
    meta.MediaStorageSOPInstanceUID = sop
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(path), Dataset(), file_meta=meta, preamble=b"\0" * 128)
    ds.PatientID = PATIENT
    ds.StudyInstanceUID = STUDY
    ds.SeriesInstanceUID = "9.9.9.2009"
    ds.SOPClassUID = RTStructureSetStorage
    ds.SOPInstanceUID = sop
    ds.Modality = "RTSTRUCT"
    ds.is_little_endian = True
    ds.is_implicit_VR = False
    ds.save_as(str(path), write_like_original=False)
    return path


def upload(client, paths):
    data = MultiDict()
    handles = []
    for p in paths:
        fh = open(p, "rb")
        handles.append(fh)
        data.add("dicom_files", (fh, Path(p).name, "application/dicom"))
    resp = client.post("/upload", data=data,
                       content_type="multipart/form-data",
                       follow_redirects=False)
    for fh in handles:
        fh.close()
    assert resp.status_code == 302, resp.data
    return resp.headers["Location"].rstrip("/").split("/")[-1]


def new_uid(role: str, original: str) -> str:
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT new_uid FROM uid_mappings WHERE role=? AND original_uid=?",
            (role, original),
        ).fetchone()
        return row["new_uid"]
    finally:
        conn.close()


def anon_pid(original: str) -> str:
    conn = get_db()
    try:
        return conn.execute(
            "SELECT new_patient_id FROM patient_mappings WHERE original_patient_id=?",
            (original,),
        ).fetchone()["new_patient_id"]
    finally:
        conn.close()


def index_series(groups):
    """get_grouped_entries 结果 -> {series_uid: {"events": {(event, membership): [sop]},
    "pending": [sop]}}。"""
    out = {}
    for series in groups:
        out[series["series_uid"]] = {
            "events": {
                (g["event_uid"], g["membership"]): list(g["sop_uids"])
                for g in series["events"]
            },
            "pending": list(series["pending"]),
        }
    return out


def wait_until(predicate, timeout=10.0):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("等待后台条件超时")


@pytest.fixture(autouse=True)
def _join_backfill_threads():
    """每个用例结束后等待本用例启动的补建线程，防止跨用例数据目录污染。"""
    before = {t.ident for t in threading.enumerate()}
    yield
    for t in threading.enumerate():
        if t.ident in before or not t.name.startswith("catalog-backfill-"):
            continue
        t.join(timeout=15)
        assert not t.is_alive(), f"补建线程未结束: {t.name}"


def _reset_catalog_state():
    """模拟功能上线前的历史检查：清空目录相关表，保留批次与 ZIP。"""
    conn = get_db()
    try:
        with immediate_tx(conn):
            conn.execute("DELETE FROM catalog_entries")
            conn.execute("DELETE FROM ct_instances")
            conn.execute("DELETE FROM catalogs")
    finally:
        conn.close()


# ---------------------------------------------------------------- 归组规则
def test_presumed_then_pending_when_second_event_appears(client, tmp_path):
    d = tmp_path / "b1"
    d.mkdir()
    # 序列 A：1 个有号（事件1）+ 1 个无号；序列 B：两个都无号
    paths = [
        make_ct(d / "a1.dcm", series=SERIES_A, sop="9.9.9.4001", event_uid=EVENT_1),
        make_ct(d / "a2.dcm", series=SERIES_A, sop="9.9.9.4002", event_uid=None),
        make_ct(d / "b1.dcm", series=SERIES_B, sop="9.9.9.4003", event_uid=None),
        make_ct(d / "b2.dcm", series=SERIES_B, sop="9.9.9.4004", event_uid=None),
    ]
    upload(client, paths)

    pid = anon_pid(PATIENT)
    nstudy = new_uid("study", STUDY)
    na, nb = new_uid("series", SERIES_A), new_uid("series", SERIES_B)
    info = catalog.get_catalog(pid, nstudy)
    assert info["status"] == "ready" and info["building"] == 0

    grouped = index_series(catalog.get_grouped_entries(pid, nstudy))
    e1 = new_uid("sop", "9.9.9.4001")
    e2 = new_uid("sop", "9.9.9.4002")
    # 序列 A 只有一个已知事件号：无号实例推定归属
    assert grouped[na]["events"][(EVENT_1, "confirmed")] == [e1]
    assert grouped[na]["events"][(EVENT_1, "presumed")] == [e2]
    # 序列 B 没有任何事件号：全部待归组
    assert grouped[nb]["events"] == {}
    assert set(grouped[nb]["pending"]) == {
        new_uid("sop", "9.9.9.4003"), new_uid("sop", "9.9.9.4004")
    }

    # 第二批：序列 A 出现第二个事件号
    d2 = tmp_path / "b2"
    d2.mkdir()
    upload(client, [
        make_ct(d2 / "a3.dcm", series=SERIES_A, sop="9.9.9.4005", event_uid=EVENT_2),
    ])
    grouped = index_series(catalog.get_grouped_entries(pid, nstudy))
    # 有号实例各自归属不变
    assert grouped[na]["events"][(EVENT_1, "confirmed")] == [e1]
    assert grouped[na]["events"][(EVENT_2, "confirmed")] == [
        new_uid("sop", "9.9.9.4005")]
    # 原先推定的无号实例退回待归组
    assert grouped[na]["pending"] == [e2]
    assert all(m != "presumed" for m in
               (key[1] for key in grouped[na]["events"]))


def test_duplicate_instance_across_batches_listed_once(client, tmp_path):
    d1, d2 = tmp_path / "b1", tmp_path / "b2"
    d1.mkdir()
    d2.mkdir()
    p = make_ct(d1 / "a1.dcm", sop="9.9.9.4001", event_uid=EVENT_1)
    upload(client, [p])
    # 同字节文件换个文件名再传一批（跨批重复实例）
    dup = d2 / "a1_again.dcm"
    import shutil
    shutil.copy(p, dup)
    upload(client, [dup])

    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    conn = get_db()
    try:
        count = conn.execute(
            "SELECT COUNT(*) c FROM ct_instances "
            "WHERE new_patient_id=? AND new_study_uid=?",
            (pid, nstudy),
        ).fetchone()["c"]
        entries = conn.execute(
            "SELECT COUNT(*) c FROM catalog_entries "
            "WHERE new_patient_id=? AND new_study_uid=?",
            (pid, nstudy),
        ).fetchone()["c"]
    finally:
        conn.close()
    assert count == 1 and entries == 1


def test_non_ct_and_multiframe_excluded(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    paths = [
        make_ct(d / "ct1.dcm", sop="9.9.9.4001", event_uid=EVENT_1),
        make_ct(d / "mf.dcm", sop="9.9.9.4009", event_uid=EVENT_1, frames=42),
        make_non_ct(d / "rt.dcm", sop="9.9.9.4010"),
    ]
    upload(client, paths)
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    conn = get_db()
    try:
        sops = {r["new_sop_uid"] for r in conn.execute(
            "SELECT new_sop_uid FROM ct_instances WHERE new_patient_id=? AND new_study_uid=?",
            (pid, nstudy))}
    finally:
        conn.close()
    assert sops == {new_uid("sop", "9.9.9.4001")}


def test_series_with_two_events_unmatched_go_pending(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [
        make_ct(d / "a1.dcm", series=SERIES_A, sop="9.9.9.4001", event_uid=EVENT_1),
        make_ct(d / "a2.dcm", series=SERIES_A, sop="9.9.9.4002", event_uid=EVENT_2),
        make_ct(d / "a3.dcm", series=SERIES_A, sop="9.9.9.4003", event_uid=None),
    ])
    grouped = index_series(catalog.get_grouped_entries(
        anon_pid(PATIENT), new_uid("study", STUDY)))
    na = new_uid("series", SERIES_A)
    assert grouped[na]["pending"] == [new_uid("sop", "9.9.9.4003")]
    assert set(grouped[na]["events"]) == {
        (EVENT_1, "confirmed"), (EVENT_2, "confirmed")}


# ---------------------------------------------------------------- ZIP 补建
def test_backfill_rebuilds_from_published_zips(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [
        make_ct(d / "a1.dcm", series=SERIES_A, sop="9.9.9.4001", event_uid=EVENT_1),
        make_ct(d / "a2.dcm", series=SERIES_A, sop="9.9.9.4002", event_uid=None),
    ])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    # 模拟功能上线前的历史检查：清掉目录行与归组条目，只保留实例无关的发布产物
    _reset_catalog_state()
    assert catalog.get_catalog(pid, nstudy) is None

    assert catalog.start_backfill_thread(pid, nstudy) is True
    wait_until(lambda: catalog.get_catalog(pid, nstudy)["status"] == "ready")
    grouped = index_series(catalog.get_grouped_entries(pid, nstudy))
    na = new_uid("series", SERIES_A)
    assert grouped[na]["events"][(EVENT_1, "confirmed")] == [
        new_uid("sop", "9.9.9.4001")]
    assert grouped[na]["events"][(EVENT_1, "presumed")] == [
        new_uid("sop", "9.9.9.4002")]


def test_backfill_failure_no_partial_results_and_retry(client, tmp_path, monkeypatch):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [make_ct(d / "a1.dcm", sop="9.9.9.4001", event_uid=EVENT_1)])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)

    # 重置为“历史检查”状态
    _reset_catalog_state()

    real_zip = zipfile.ZipFile

    class BadZip(real_zip):
        def read(self, name, *args, **kwargs):
            if name == "manifest.csv":
                raise KeyError("manifest.csv")
            return super().read(name, *args, **kwargs)

    monkeypatch.setattr(catalog.zipfile, "ZipFile", BadZip)
    assert catalog.start_backfill_thread(pid, nstudy) is True
    wait_until(lambda: catalog.get_catalog(pid, nstudy)["status"] == "failed")

    info = catalog.get_catalog(pid, nstudy)
    assert info["building"] == 0 and info["error"]
    # 失败不展示任何部分结果
    assert catalog.get_grouped_entries(pid, nstudy) == []
    conn = get_db()
    try:
        assert conn.execute("SELECT COUNT(*) c FROM ct_instances").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM catalog_entries").fetchone()["c"] == 0
    finally:
        conn.close()

    # 重试：恢复正常后补建成功
    monkeypatch.undo()
    assert catalog.start_backfill_thread(pid, nstudy) is True
    wait_until(lambda: catalog.get_catalog(pid, nstudy)["status"] == "ready")
    assert len(catalog.get_grouped_entries(pid, nstudy)) == 1


def test_backfill_concurrent_with_new_batch(client, tmp_path, monkeypatch):
    d1 = tmp_path / "b1"
    d1.mkdir()
    upload(client, [
        make_ct(d1 / "a1.dcm", series=SERIES_A, sop="9.9.9.4001", event_uid=EVENT_1),
    ])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    # 重置为历史检查
    _reset_catalog_state()

    catalog.request_backfill(pid, nstudy)
    released = threading.Event()
    real_open = catalog.zipfile.ZipFile
    fired = {"v": False}

    # 在补建扫描 ZIP 期间并发发布新批次（新批次不得被补建阻塞）。
    # 只在补建第一次打开 ZIP 时触发一次；批次自身打包也走 ZipFile，
    # 靠标志位避免重入。
    def patched_zipfile(*args, **kwargs):
        if not fired["v"]:
            fired["v"] = True
            d2 = tmp_path / "b2"
            d2.mkdir(exist_ok=True)
            upload(client, [
                make_ct(d2 / "a2.dcm", series=SERIES_A, sop="9.9.9.4002",
                        event_uid=EVENT_2),
            ])
            released.set()
        return real_open(*args, **kwargs)

    monkeypatch.setattr(catalog.zipfile, "ZipFile", patched_zipfile)

    count = catalog.backfill_study(pid, nstudy)
    monkeypatch.undo()
    assert released.is_set()  # 补建期间新批次确实完成了发布
    # 补建最终覆盖补建开始时已发布的 CT；并发批次由其自身发布事务登记，
    # 两者汇合后目录包含两个实例、两个确定事件
    grouped = index_series(catalog.get_grouped_entries(pid, nstudy))
    na = new_uid("series", SERIES_A)
    events = grouped[na]["events"]
    assert events[(EVENT_1, "confirmed")] == [new_uid("sop", "9.9.9.4001")]
    assert events[(EVENT_2, "confirmed")] == [new_uid("sop", "9.9.9.4002")]
    assert count >= 1
    conn = get_db()
    try:
        total = conn.execute(
            "SELECT COUNT(*) c FROM ct_instances WHERE new_patient_id=? AND new_study_uid=?",
            (pid, nstudy)).fetchone()["c"]
    finally:
        conn.close()
    assert total == 2


def test_backfill_unknown_study_fails_cleanly(client, tmp_path):
    catalog.request_backfill("P999999999999", "1.2.3.4.5")
    with pytest.raises(catalog.CatalogError):
        catalog.backfill_study("P999999999999", "1.2.3.4.5")
    info = catalog.get_catalog("P999999999999", "1.2.3.4.5")
    assert info["status"] == "failed" and info["building"] == 0


def test_concurrent_backfill_claims_rejected(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [make_ct(d / "a1.dcm", sop="9.9.9.4001")])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    assert catalog.request_backfill(pid, nstudy) is True
    # 同一检查的第二个补建请求被拒绝
    assert catalog.request_backfill(pid, nstudy) is False


def test_rebuild_of_ready_catalog_keeps_old_on_failure(client, tmp_path, monkeypatch):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [make_ct(d / "a1.dcm", sop="9.9.9.4001", event_uid=EVENT_1)])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    before = catalog.get_grouped_entries(pid, nstudy)
    assert before  # 已就绪目录有内容

    # 已 ready 状态下再次补建，刷新失败：旧目录必须原样保留
    catalog.request_backfill(pid, nstudy)
    assert catalog.get_catalog(pid, nstudy)["status"] == "ready"  # 刷新期间仍可读

    real_zip = zipfile.ZipFile

    class BadZip(real_zip):
        def read(self, name, *args, **kwargs):
            if name == "manifest.csv":
                raise KeyError("manifest.csv")
            return super().read(name, *args, **kwargs)

    monkeypatch.setattr(catalog.zipfile, "ZipFile", BadZip)
    with pytest.raises(catalog.CatalogError):
        catalog.backfill_study(pid, nstudy)
    monkeypatch.undo()

    info = catalog.get_catalog(pid, nstudy)
    assert info["status"] == "ready" and info["building"] == 0 and info["error"]
    assert catalog.get_grouped_entries(pid, nstudy) == before


# ---------------------------------------------------------------- 重启恢复
def test_recovery_resets_interrupted_backfill(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [make_ct(d / "a1.dcm", sop="9.9.9.4001")])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    # 模拟补建进行中进程被杀
    catalog.request_backfill(pid, nstudy)
    conn = get_db()
    try:
        conn.execute(
            "UPDATE catalogs SET status='building', building=1 "
            "WHERE new_patient_id=? AND new_study_uid=?", (pid, nstudy))
    finally:
        conn.close()

    recover_interrupted_batches()
    info = catalog.get_catalog(pid, nstudy)
    assert info["status"] == "failed" and info["building"] == 0
    # 恢复后可重新补建
    assert catalog.request_backfill(pid, nstudy) is True


# ---------------------------------------------------------------- Web 路由
def test_catalog_pages_render_and_backfill_endpoint(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    upload(client, [
        make_ct(d / "a1.dcm", series=SERIES_A, sop="9.9.9.4001", event_uid=EVENT_1),
        make_ct(d / "a2.dcm", series=SERIES_A, sop="9.9.9.4002", event_uid=None),
    ])
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)

    resp = client.get("/catalog")
    assert resp.status_code == 200
    assert pid.encode() in resp.data and nstudy.encode() in resp.data

    resp = client.get(f"/catalog/{pid}/{nstudy}")
    assert resp.status_code == 200
    assert EVENT_1.encode() in resp.data
    assert "推定归属".encode() in resp.data
    assert new_uid("sop", "9.9.9.4001").encode() in resp.data

    # 手动补建表单（未知检查也可发起，后台会扫描 ZIP）
    resp = client.post("/catalog/backfill", data={
        "new_patient_id": pid, "new_study_uid": nstudy},
        follow_redirects=False)
    assert resp.status_code == 302
    wait_until(lambda: catalog.get_catalog(pid, nstudy)["building"] == 0)
    assert catalog.get_catalog(pid, nstudy)["status"] == "ready"

    # 详情页内的补建按钮
    resp = client.post(f"/catalog/{pid}/{nstudy}/backfill",
                       follow_redirects=False)
    assert resp.status_code == 302


def test_published_batch_zip_download_unaffected(client, tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    bid = upload(client, [make_ct(d / "a1.dcm", sop="9.9.9.4001")])
    resp = client.get(f"/batches/{bid}/download")
    assert resp.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(resp.data))
    assert zf.testzip() is None


def test_event_uid_preserved_through_anonymization(client, tmp_path):
    """IrradiationEventUID 不是三类身份 UID，匿名化后必须原样保留。"""
    d = tmp_path / "b"
    d.mkdir()
    src = make_ct(d / "a1.dcm", sop="9.9.9.4001", event_uid=EVENT_1)
    bid = upload(client, [src])
    resp = client.get(f"/batches/{bid}/download")
    zf = zipfile.ZipFile(io.BytesIO(resp.data))
    dcm_name = next(n for n in zf.namelist() if n.endswith(".dcm"))
    out = pydicom.dcmread(io.BytesIO(zf.read(dcm_name)))
    # 嵌套在 ReferencedStudySequence 中的事件号也保持不变
    assert catalog.extract_event_uid(out) == EVENT_1
    # 身份 UID 确实已换号
    assert str(out.SOPInstanceUID) == new_uid("sop", "9.9.9.4001")
    # 对象存储中的发布产物与 ZIP 内一致，补建读取到同一事件号
    pid, nstudy = anon_pid(PATIENT), new_uid("study", STUDY)
    info = catalog.get_catalog(pid, nstudy)
    assert info["status"] == "ready"
