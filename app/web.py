"""Flask 应用工厂与路由。"""
from __future__ import annotations

import os
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from . import catalog, config, services
from .db import get_db, init_db, recover_interrupted_batches


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_CONTENT_LENGTH
    app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-only-change-me")

    init_db()
    recover_interrupted_batches()

    @app.get("/")
    def index():
        return render_template("index.html", batches=services.list_batches())

    @app.post("/upload")
    def upload():
        files = request.files.getlist("dicom_files")
        if not files or all(not f.filename for f in files):
            flash("请至少选择一个 DICOM 文件", "error")
            return redirect(url_for("index"))
        try:
            batch_id, saved = services.save_uploads(files)
        except Exception as exc:  # noqa: BLE001
            flash(f"上传暂存失败: {exc}", "error")
            return redirect(url_for("index"))
        try:
            services.run_batch(batch_id, saved)
        except services.BatchError as exc:
            flash(str(exc), "error")
            return redirect(url_for("batch_detail", batch_id=batch_id))
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("批次 %s 处理异常", batch_id)
            flash(f"处理失败: {exc}", "error")
            return redirect(url_for("batch_detail", batch_id=batch_id))
        flash(f"批次 {batch_id} 处理完成", "ok")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.get("/batches/<batch_id>")
    def batch_detail(batch_id: str):
        batch = services.get_batch(batch_id)
        if batch is None:
            abort(404)
        conn = get_db()
        try:
            files = conn.execute(
                "SELECT * FROM batch_files WHERE batch_id=? ORDER BY orig_name",
                (batch_id,),
            ).fetchall()
        finally:
            conn.close()
        return render_template("batch.html", batch=batch, files=files)

    @app.get("/batches/<batch_id>/download")
    def download(batch_id: str):
        batch = services.get_batch(batch_id)
        if batch is None:
            abort(404)
        if batch["status"] != "ready" or not batch["zip_path"]:
            # 半成品绝不提供下载
            abort(409, description="批次尚未处理成功，无可下载文件包")
        zip_path = Path(batch["zip_path"])
        if not zip_path.exists():
            abort(404, description="文件包缺失")
        return send_file(
            zip_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"batch_{batch_id}.zip",
        )

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    # ------------------------------------------------------------- 浏览器目录
    @app.get("/catalog")
    def catalog_index():
        return render_template(
            "catalog_index.html", studies=catalog.list_studies()
        )

    @app.get("/catalog/<path:study_key>")
    def catalog_detail(study_key: str):
        # study_key = "<new_patient_id>/<new_study_uid>"，均为数字与点组成
        parts = study_key.split("/", 1)
        if len(parts) != 2 or not all(parts):
            abort(404)
        new_patient_id, new_study_uid = parts
        info = catalog.get_catalog(new_patient_id, new_study_uid)
        if info is None:
            abort(404)
        groups = (
            catalog.get_grouped_entries(new_patient_id, new_study_uid)
            if info["status"] == "ready" else []
        )
        return render_template(
            "catalog_detail.html", info=info, groups=groups
        )

    @app.post("/catalog/backfill")
    def catalog_backfill_request():
        new_patient_id = (request.form.get("new_patient_id") or "").strip()
        new_study_uid = (request.form.get("new_study_uid") or "").strip()
        if not new_patient_id or not new_study_uid:
            flash("请同时填写匿名 PatientID 与匿名 Study UID", "error")
            return redirect(url_for("catalog_index"))
        started = catalog.start_backfill_thread(new_patient_id, new_study_uid)
        if started:
            flash("目录补建已在后台开始，可刷新页面查看进度", "ok")
        else:
            flash("该检查已有补建任务在进行中", "error")
        return redirect(url_for(
            "catalog_detail",
            study_key=f"{new_patient_id}/{new_study_uid}",
        ))

    @app.post("/catalog/<path:study_key>/backfill")
    def catalog_backfill(study_key: str):
        parts = study_key.split("/", 1)
        if len(parts) != 2 or not all(parts):
            abort(404)
        new_patient_id, new_study_uid = parts
        if catalog.get_catalog(new_patient_id, new_study_uid) is None:
            abort(404)
        started = catalog.start_backfill_thread(new_patient_id, new_study_uid)
        if started:
            flash("目录补建已在后台开始，可刷新页面查看进度", "ok")
        else:
            flash("该检查已有补建任务在进行中", "error")
        return redirect(url_for(
            "catalog_detail",
            study_key=f"{new_patient_id}/{new_study_uid}",
        ))

    @app.errorhandler(413)
    def too_large(_err):
        flash("上传内容超过服务端大小限制", "error")
        return redirect(url_for("index"))

    return app
