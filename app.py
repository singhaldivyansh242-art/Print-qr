import io
import os
import time
import uuid
import threading
import secrets
from datetime import datetime, timezone, timedelta
from functools import wraps

import qrcode
import qrcode.image.svg
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

SHOP_NAME = os.environ.get("SHOP_NAME", "QuickPrint Studio")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "25"))
AUTO_DELETE_SECONDS = int(os.environ.get("AUTO_DELETE_SECONDS", "7200"))  # 2 hours
TZ_OFFSET_MINUTES = int(os.environ.get("TZ_OFFSET_MINUTES", "330"))  # IST (+5:30)

app.config["MAX_CONTENT_LENGTH"] = MAX_FILE_MB * 1024 * 1024

UPLOAD_DIR = "/tmp/qr_print_uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {
    "pdf", "jpg", "jpeg", "png", "webp", "bmp", "gif", "doc", "docx", "txt"
}
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "bmp", "gif"}

PRINTER_FAVICON_DATA_URI = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='14' fill='%230284c7'/%3E"
    "%3Cpath fill='%23ffffff' d='M18 14h28v10H18zm-4 12h36a6 6 0 0 1 6 6v12h-8v8H16v-8H8V32a6 6 0 0 1 6-6zm6 14v8h24v-8H20zm24-9a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z'/%3E"
    "%3C/svg%3E"
)

jobs_lock = threading.Lock()
jobs = {}       # job_id -> dict
job_order = []  # newest first
next_approved_token = 1


def local_time_str() -> str:
    tz = timezone(timedelta(minutes=TZ_OFFSET_MINUTES))
    return datetime.now(tz).strftime("%I:%M %p")


def get_public_base_url() -> str:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}".rstrip("/")


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def delete_job_file(job: dict):
    for key in ("filepath", "back_filepath"):
        path = job.get(key)
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    job["file_deleted"] = True


def recalculate_pending_tokens():
    """Assign sequential tokens starting from next_approved_token to pending jobs (oldest first).
    Must be called while holding jobs_lock."""
    pending_jobs = [jobs[jid] for jid in reversed(job_order) if jid in jobs and jobs[jid]["status"] == "pending"]
    for idx, job in enumerate(pending_jobs):
        t_num = ((next_approved_token - 1 + idx) % 999) + 1
        job["token"] = f"#{t_num:02d}"


def cleanup_old_jobs():
    now = time.time()
    with jobs_lock:
        expired_ids = []
        for jid, job in list(jobs.items()):
            if now - job["created_at"] > AUTO_DELETE_SECONDS:
                delete_job_file(job)
                expired_ids.append(jid)
        for jid in expired_ids:
            jobs.pop(jid, None)
            if jid in job_order:
                job_order.remove(jid)
        if expired_ids:
            recalculate_pending_tokens()


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return wrapper


def serialize_job(job: dict) -> dict:
    return {
        "id": job["id"],
        "token": job["token"],
        "customer_name": job["customer_name"],
        "filename": job["original_name"],
        "back_filename": job.get("back_original_name", ""),
        "has_back": bool(job.get("back_filepath")),
        "ext": job["ext"],
        "mime": job["mime"],
        "size_str": job["size_str"],
        "print_type": job["print_type"],
        "copies": job["copies"],
        "sides": job["sides"],
        "notes": job["notes"],
        "status": job["status"],
        "created_at": job["created_at"],
        "time_str": job["time_str"],
        "file_deleted": job.get("file_deleted", False),
    }


@app.route("/health")
def health():
    return jsonify({"status": "ok", "shop": SHOP_NAME}), 200


@app.route("/")
def customer_home():
    cleanup_old_jobs()
    return render_template_string(
        CUSTOMER_HTML,
        shop_name=SHOP_NAME,
        max_mb=MAX_FILE_MB,
        favicon=PRINTER_FAVICON_DATA_URI,
    )


@app.route("/api/upload", methods=["POST"])
def api_upload():
    cleanup_old_jobs()

    print_type = (request.form.get("print_type") or "B&W Document").strip()[:40]
    customer_name = (request.form.get("customer_name") or "").strip()[:40] or "Walk-in Customer"
    sides = (request.form.get("sides") or "Single-Sided").strip()[:25]
    notes = (request.form.get("notes") or "").strip()[:140]
    try:
        copies = max(1, min(200, int(request.form.get("copies", 1))))
    except ValueError:
        copies = 1

    job_id = uuid.uuid4().hex[:12]

    if print_type == "ID Copy":
        front = request.files.get("front_file")
        back = request.files.get("back_file")
        if not front or front.filename == "":
            return jsonify({"error": "Please upload the Front Side photo of the ID."}), 400
        if not back or back.filename == "":
            return jsonify({"error": "Please upload the Back Side photo of the ID."}), 400
        if not allowed_file(front.filename) or not allowed_file(back.filename):
            return jsonify({"error": "Unsupported file type. Upload JPG, PNG, or WEBP."}), 400

        front_name = secure_filename(front.filename) or "id_front.jpg"
        back_name = secure_filename(back.filename) or "id_back.jpg"
        f_ext = front_name.rsplit(".", 1)[1].lower() if "." in front_name else "jpg"
        b_ext = back_name.rsplit(".", 1)[1].lower() if "." in back_name else "jpg"

        front_path = os.path.join(UPLOAD_DIR, f"{job_id}_front.{f_ext}")
        back_path = os.path.join(UPLOAD_DIR, f"{job_id}_back.{b_ext}")
        front.save(front_path)
        back.save(back_path)
        total_size = os.path.getsize(front_path) + os.path.getsize(back_path)

        job = {
            "id": job_id,
            "token": f"#{next_approved_token:02d}",
            "customer_name": customer_name,
            "original_name": f"{front_name} + {back_name}",
            "back_original_name": back_name,
            "ext": f_ext,
            "filepath": front_path,
            "back_filepath": back_path,
            "mime": front.mimetype or "image/jpeg",
            "back_mime": back.mimetype or "image/jpeg",
            "size_str": format_size(total_size),
            "print_type": print_type,
            "copies": copies,
            "sides": sides,
            "notes": notes,
            "status": "pending",
            "created_at": time.time(),
            "time_str": local_time_str(),
            "file_deleted": False,
        }
    else:
        file = request.files.get("file")
        if not file or file.filename == "":
            return jsonify({"error": "Please choose a photo or PDF to print."}), 400
        if not allowed_file(file.filename):
            return jsonify({"error": "Unsupported file type. Upload PDF, JPG, PNG, or DOCX."}), 400

        original_name = secure_filename(file.filename) or "document"
        ext = original_name.rsplit(".", 1)[1].lower() if "." in original_name else "bin"
        filepath = os.path.join(UPLOAD_DIR, f"{job_id}.{ext}")
        file.save(filepath)
        file_size = os.path.getsize(filepath)

        job = {
            "id": job_id,
            "token": f"#{next_approved_token:02d}",
            "customer_name": customer_name,
            "original_name": original_name,
            "back_original_name": "",
            "ext": ext,
            "filepath": filepath,
            "back_filepath": "",
            "mime": file.mimetype or "application/octet-stream",
            "back_mime": "",
            "size_str": format_size(file_size),
            "print_type": print_type,
            "copies": copies,
            "sides": sides,
            "notes": notes,
            "status": "pending",
            "created_at": time.time(),
            "time_str": local_time_str(),
            "file_deleted": False,
        }

    with jobs_lock:
        jobs[job_id] = job
        job_order.insert(0, job_id)
        recalculate_pending_tokens()

    return jsonify({"ok": True, "job": serialize_job(job)})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"status": "expired"}), 404
        return jsonify({
            "token": job["token"],
            "status": job["status"],
            "filename": job["original_name"],
        })


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = ""
    if request.method == "POST":
        pin = (request.form.get("pin") or "").strip()
        if pin == ADMIN_PIN:
            session["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        error = "Wrong PIN! Try again."
    return render_template_string(LOGIN_HTML, shop_name=SHOP_NAME, error=error, favicon=PRINTER_FAVICON_DATA_URI)


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin_login"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    cleanup_old_jobs()
    return render_template_string(ADMIN_HTML, shop_name=SHOP_NAME, favicon=PRINTER_FAVICON_DATA_URI)


@app.route("/admin/print/<job_id>")
@admin_required
def admin_print_view(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job.get("file_deleted"):
            return "File not found or already deleted. <a href='/admin'>Back to Queue</a>", 404
        job_data = serialize_job(job)

    is_id_copy = job_data["has_back"]
    is_image = (not is_id_copy) and (job_data["ext"] in IMAGE_EXTENSIONS or job_data["mime"].startswith("image/"))
    is_pdf = (not is_id_copy) and (job_data["ext"] == "pdf" or job_data["mime"] == "application/pdf")

    return render_template_string(
        PRINT_VIEW_HTML,
        shop_name=SHOP_NAME,
        job=job_data,
        is_id_copy=is_id_copy,
        is_image=is_image,
        is_pdf=is_pdf,
        favicon=PRINTER_FAVICON_DATA_URI,
    )


@app.route("/admin/poster")
@admin_required
def admin_poster():
    base_url = get_public_base_url()
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=2,
    )
    qr.add_data(base_url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    qr_svg = buf.getvalue().decode("utf-8")
    return render_template_string(
        POSTER_HTML,
        shop_name=SHOP_NAME,
        public_url=base_url,
        qr_svg=qr_svg,
        favicon=PRINTER_FAVICON_DATA_URI,
    )


@app.route("/admin/qr.svg")
@admin_required
def admin_qr_svg():
    base_url = get_public_base_url()
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,
        border=2,
    )
    qr.add_data(base_url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        mimetype="image/svg+xml",
        as_attachment=True,
        download_name="shop_print_qr.svg",
    )


@app.route("/api/admin/jobs")
@admin_required
def api_admin_jobs():
    cleanup_old_jobs()
    with jobs_lock:
        data = [serialize_job(jobs[jid]) for jid in job_order if jid in jobs]
    return jsonify({"jobs": data, "next_token": f"#{next_approved_token:02d}"})


@app.route("/api/admin/file/<job_id>")
@admin_required
def api_admin_file(job_id):
    side = request.args.get("side", "front")
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job.get("file_deleted"):
            return jsonify({"error": "File not found or already deleted"}), 404
        if side == "back" and job.get("back_filepath"):
            filepath = job["back_filepath"]
            original_name = job.get("back_original_name") or "id_back.jpg"
            mime = job.get("back_mime") or "image/jpeg"
        else:
            filepath = job["filepath"]
            original_name = job["original_name"]
            mime = job["mime"]

    if not os.path.exists(filepath):
        return jsonify({"error": "File missing on disk"}), 404

    as_attachment = request.args.get("download") == "1"
    return send_file(
        filepath,
        mimetype=mime,
        as_attachment=as_attachment,
        download_name=original_name,
    )


@app.route("/api/admin/action/<job_id>/<action>", methods=["POST"])
@admin_required
def api_admin_action(job_id, action):
    global next_approved_token
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        if action == "approve":
            if job["status"] == "pending":
                job["token"] = f"#{next_approved_token:02d}"
                next_approved_token = (next_approved_token % 999) + 1
                job["status"] = "approved"
                recalculate_pending_tokens()
            else:
                job["status"] = "approved"
        elif action == "printed":
            if job["status"] == "pending":
                job["token"] = f"#{next_approved_token:02d}"
                next_approved_token = (next_approved_token % 999) + 1
            job["status"] = "printed"
            delete_job_file(job)
            recalculate_pending_tokens()
        elif action == "reject":
            if job["status"] == "pending":
                job["token"] = f"#{next_approved_token:02d}"
                next_approved_token = (next_approved_token % 999) + 1
            job["status"] = "rejected"
            delete_job_file(job)
            recalculate_pending_tokens()
        elif action == "delete":
            delete_job_file(job)
            jobs.pop(job_id, None)
            if job_id in job_order:
                job_order.remove(job_id)
            recalculate_pending_tokens()
            return jsonify({"ok": True})
        else:
            return jsonify({"error": "Invalid action"}), 400

        return jsonify({"ok": True, "job": serialize_job(job)})


@app.route("/api/admin/clear", methods=["POST"])
@admin_required
def api_admin_clear():
    with jobs_lock:
        to_remove = [
            jid for jid, j in jobs.items()
            if j["status"] in ("printed", "rejected")
        ]
        for jid in to_remove:
            delete_job_file(jobs[jid])
            jobs.pop(jid, None)
            if jid in job_order:
                job_order.remove(jid)
        recalculate_pending_tokens()
    return jsonify({"ok": True, "removed": len(to_remove)})


# ==================== TEMPLATES ====================

CUSTOMER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
<link rel="icon" href="{{ favicon }}">
<title>{{ shop_name }} — Scan &amp; Print</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  html, body { height: 100%; background: #0f172a; color: #f8fafc; overflow-x: hidden; }
  body { min-height: 100dvh; display: flex; justify-content: center; }
  .screen {
    width: 100%; max-width: 480px; min-height: 100dvh;
    padding: 10px 12px 14px; display: flex; flex-direction: column; justify-content: space-between; gap: 8px;
  }
  .header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 10px; background: #1e293b; border: 1px solid #334155; border-radius: 14px;
  }
  .brand { display: flex; align-items: center; gap: 8px; }
  .brand-icon { width: 28px; height: 28px; flex-shrink: 0; }
  .brand h1 { font-size: 1.05rem; font-weight: 800; color: #fff; line-height: 1.1; }
  .brand-sub { font-size: 0.72rem; color: #94a3b8; }
  .max-pill { font-size: 0.7rem; font-weight: 700; color: #38bdf8; background: #0f172a; border: 1px solid #334155; padding: 4px 8px; border-radius: 99px; }

  .card {
    flex: 1; background: #1e293b; border: 1px solid #334155; border-radius: 16px;
    padding: 12px; display: flex; flex-direction: column; justify-content: space-between; gap: 10px;
  }
  .sec-label { font-size: 0.74rem; color: #94a3b8; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 5px; display: block; }

  .type-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
  .type-btn {
    padding: 9px 4px; border-radius: 10px; border: 1.5px solid #334155; background: #0f172a;
    color: #cbd5e1; font-size: 0.78rem; font-weight: 700; cursor: pointer; text-align: center;
  }
  .type-btn.span-2 { grid-column: span 2; }
  .type-btn.active { border-color: #38bdf8; background: #0284c733; color: #fff; }

  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .drop-box {
    border: 2px dashed #475569; border-radius: 12px; padding: 14px 8px;
    text-align: center; background: #0f172a99; cursor: pointer; transition: 0.15s;
  }
  .drop-box.selected { border-color: #10b981; background: #064e3b33; }
  .drop-icon { font-size: 1.65rem; line-height: 1; margin-bottom: 4px; }
  .drop-title { font-size: 0.88rem; font-weight: 800; color: #f8fafc; }
  .drop-sub { font-size: 0.72rem; color: #94a3b8; margin-top: 2px; }
  .id-upload-grid { display: none; grid-template-columns: 1fr 1fr; gap: 8px; }
  .picked-bar {
    display: none; margin-top: 6px; padding: 7px 10px; border-radius: 9px;
    background: #064e3b55; border: 1px solid #10b981; font-size: 0.76rem; color: #6ee7b7;
    text-align: center; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }

  .stepper { display: flex; align-items: center; background: #0f172a; border: 1px solid #334155; border-radius: 10px; overflow: hidden; height: 40px; }
  .step-btn { width: 38px; height: 100%; border: none; background: #1e293b; color: #fff; font-size: 1.1rem; font-weight: 800; cursor: pointer; }
  .stepper input { flex: 1; width: 100%; border: none; background: transparent; color: #fff; text-align: center; font-size: 0.95rem; font-weight: 800; outline: none; }

  input[type="text"], select {
    width: 100%; height: 40px; padding: 0 10px; border-radius: 10px; border: 1px solid #334155;
    background: #0f172a; color: #f8fafc; font-size: 0.86rem; outline: none;
  }
  input:focus, select:focus { border-color: #38bdf8; }

  .btn-submit {
    width: 100%; padding: 14px; border: none; border-radius: 12px; font-size: 0.98rem; font-weight: 800;
    background: linear-gradient(135deg, #0ea5e9, #2563eb); color: #fff; cursor: pointer;
  }
  .btn-submit:disabled { opacity: 0.55; cursor: not-allowed; }
  .err { color: #f87171; font-size: 0.78rem; text-align: center; min-height: 15px; }

  .status-box { display: none; flex: 1; flex-direction: column; justify-content: center; align-items: center; text-align: center; padding: 24px 16px; }
  .token-big { font-size: 3.8rem; font-weight: 900; color: #38bdf8; letter-spacing: 2px; margin: 8px 0; }
  .pill { display: inline-block; padding: 7px 16px; border-radius: 99px; font-size: 0.86rem; font-weight: 700; margin-top: 8px; }
  .pill-pending { background: #f59e0b22; color: #fbbf24; border: 1px solid #f59e0b66; }
  .pill-approved { background: #0ea5e922; color: #38bdf8; border: 1px solid #0ea5e966; }
  .pill-printed { background: #10b98122; color: #34d399; border: 1px solid #10b98166; }
  .pill-rejected { background: #ef444422; color: #f87171; border: 1px solid #ef444466; }
  .btn-again { margin-top: 20px; width: 100%; padding: 13px; border-radius: 12px; border: 1px solid #475569; background: #334155; color: #fff; font-weight: 700; cursor: pointer; }
</style>
</head>
<body>
<div class="screen">
  <div class="header">
    <div class="brand">
      <svg class="brand-icon" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">
        <rect width="64" height="64" rx="14" fill="#0284c7"/>
        <path fill="#ffffff" d="M18 14h28v10H18zm-4 12h36a6 6 0 0 1 6 6v12h-8v8H16v-8H8V32a6 6 0 0 1 6-6zm6 14v8h24v-8H20zm24-9a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z"/>
      </svg>
      <div>
        <h1>{{ shop_name }}</h1>
        <div class="brand-sub">Upload &amp; show Token # at desk</div>
      </div>
    </div>
    <span class="max-pill">Max {{ max_mb }}MB</span>
  </div>

  <div class="card" id="formCard">
    <div>
      <span class="sec-label">1. Print Type</span>
      <div class="type-grid">
        <button type="button" class="type-btn active" data-val="B&W Document" onclick="pickType(this)">📄 B&amp;W</button>
        <button type="button" class="type-btn" data-val="Color Document" onclick="pickType(this)">🎨 Color</button>
        <button type="button" class="type-btn" data-val="4x6 Photo" onclick="pickType(this)">🖼️ 4×6</button>
        <button type="button" class="type-btn" data-val="Passport Photo" onclick="pickType(this)">🪪 Passport</button>
        <button type="button" class="type-btn span-2" data-val="ID Copy" onclick="pickType(this)">🆔 ID Copy (Front &amp; Back)</button>
      </div>
    </div>

    <div>
      <span class="sec-label">2. Select Photo or PDF</span>
      <div id="singleUploadWrap">
        <div class="grid-2">
          <div class="drop-box" id="photoBox" onclick="document.getElementById('galleryInput').click()">
            <div class="drop-icon" id="photoIcon">🖼️</div>
            <div class="drop-title">Photos</div>
            <div class="drop-sub">Opens Gallery</div>
          </div>
          <div class="drop-box" id="pdfBox" onclick="document.getElementById('docInput').click()">
            <div class="drop-icon" id="pdfIcon">📄</div>
            <div class="drop-title">PDF / Files</div>
            <div class="drop-sub">Opens Files</div>
          </div>
        </div>
        <div class="picked-bar" id="pickedInfo"></div>
        <input type="file" id="galleryInput" accept="image/*" style="display:none">
        <input type="file" id="docInput" accept=".pdf,.doc,.docx,.txt,application/pdf" style="display:none">
      </div>

      <div class="id-upload-grid" id="idUploadWrap">
        <div class="drop-box" id="frontBox" onclick="document.getElementById('frontInput').click()">
          <div class="drop-icon" id="frontIcon">🪪</div>
          <div class="drop-title" id="frontTitle">Front Side</div>
          <div class="drop-sub" id="frontSub">Opens Gallery</div>
        </div>
        <div class="drop-box" id="backBox" onclick="document.getElementById('backInput').click()">
          <div class="drop-icon" id="backIcon">🔄</div>
          <div class="drop-title" id="backTitle">Back Side</div>
          <div class="drop-sub" id="backSub">Opens Gallery</div>
        </div>
        <input type="file" id="frontInput" accept="image/*" style="display:none">
        <input type="file" id="backInput" accept="image/*" style="display:none">
      </div>
    </div>

    <div class="grid-2">
      <div>
        <span class="sec-label">Copies</span>
        <div class="stepper">
          <button type="button" class="step-btn" onclick="adjCopies(-1)">−</button>
          <input type="number" id="copies" value="1" min="1" max="200">
          <button type="button" class="step-btn" onclick="adjCopies(1)">+</button>
        </div>
      </div>
      <div>
        <span class="sec-label">Sides</span>
        <select id="sides">
          <option value="Single-Sided">Single-Sided</option>
          <option value="Double-Sided">Double-Sided</option>
        </select>
      </div>
    </div>

    <div class="grid-2">
      <div>
        <span class="sec-label">Name (Optional)</span>
        <input type="text" id="customerName" placeholder="e.g. Rahul">
      </div>
      <div>
        <span class="sec-label">Pages / Note</span>
        <input type="text" id="notes" placeholder="e.g. p.1-3">
      </div>
    </div>

    <div>
      <button class="btn-submit" id="submitBtn" onclick="uploadJob()">🚀 Send to Counter</button>
      <div class="err" id="errMsg"></div>
    </div>
  </div>

  <div class="card status-box" id="statusCard">
    <div style="color:#94a3b8;font-size:0.86rem;font-weight:700;letter-spacing:1px">YOUR TOKEN NUMBER</div>
    <div class="token-big" id="tokenNum">#01</div>
    <div id="fileLabel" style="color:#cbd5e1;font-size:0.85rem;word-break:break-all"></div>
    <div id="statusPill" class="pill pill-pending">⏳ Waiting for Counter Approval...</div>
    <p id="statusHint" style="color:#94a3b8;font-size:0.8rem;margin-top:10px">
      Tell your Token # at the counter. Nothing prints until approved.
    </p>
    <button class="btn-again" onclick="resetForm()">➕ Send Another File</button>
  </div>
</div>

<script>
let selectedType = "B&W Document";
let selectedSingleFile = null;
let activeJobId = null;
let pollTimer = null;

function adjCopies(delta) {
  const el = document.getElementById("copies");
  let v = parseInt(el.value || "1", 10) + delta;
  if (isNaN(v) || v < 1) v = 1;
  if (v > 200) v = 200;
  el.value = v;
}

function pickType(el) {
  document.querySelectorAll(".type-btn").forEach(b => b.classList.remove("active"));
  el.classList.add("active");
  selectedType = el.dataset.val;
  document.getElementById("errMsg").textContent = "";

  if (selectedType === "ID Copy") {
    document.getElementById("singleUploadWrap").style.display = "none";
    document.getElementById("idUploadWrap").style.display = "grid";
  } else {
    document.getElementById("singleUploadWrap").style.display = "block";
    document.getElementById("idUploadWrap").style.display = "none";
  }
}

function onSingleFilePicked(f, source) {
  if (!f) return;
  selectedSingleFile = f;
  document.getElementById("photoBox").classList.remove("selected");
  document.getElementById("pdfBox").classList.remove("selected");
  document.getElementById("photoIcon").textContent = "🖼️";
  document.getElementById("pdfIcon").textContent = "📄";

  if (source === "photo") {
    document.getElementById("photoBox").classList.add("selected");
    document.getElementById("photoIcon").textContent = "✅";
  } else {
    document.getElementById("pdfBox").classList.add("selected");
    document.getElementById("pdfIcon").textContent = "✅";
  }

  const info = document.getElementById("pickedInfo");
  info.style.display = "block";
  info.textContent = "✅ " + f.name + " (" + (f.size / (1024 * 1024)).toFixed(2) + " MB)";
  document.getElementById("errMsg").textContent = "";
}

document.getElementById("galleryInput").addEventListener("change", (e) => onSingleFilePicked(e.target.files[0], "photo"));
document.getElementById("docInput").addEventListener("change", (e) => onSingleFilePicked(e.target.files[0], "pdf"));

document.getElementById("frontInput").addEventListener("change", (e) => {
  const f = e.target.files[0];
  if (f) {
    document.getElementById("frontBox").classList.add("selected");
    document.getElementById("frontIcon").textContent = "✅";
    document.getElementById("frontTitle").textContent = "Front Ready";
    document.getElementById("frontSub").textContent = f.name.slice(0, 16);
    document.getElementById("errMsg").textContent = "";
  }
});

document.getElementById("backInput").addEventListener("change", (e) => {
  const f = e.target.files[0];
  if (f) {
    document.getElementById("backBox").classList.add("selected");
    document.getElementById("backIcon").textContent = "✅";
    document.getElementById("backTitle").textContent = "Back Ready";
    document.getElementById("backSub").textContent = f.name.slice(0, 16);
    document.getElementById("errMsg").textContent = "";
  }
});

async function uploadJob() {
  const errEl = document.getElementById("errMsg");
  errEl.textContent = "";

  const fd = new FormData();
  fd.append("print_type", selectedType);
  fd.append("copies", document.getElementById("copies").value || "1");
  fd.append("sides", document.getElementById("sides").value);
  fd.append("customer_name", document.getElementById("customerName").value);
  fd.append("notes", document.getElementById("notes").value);

  if (selectedType === "ID Copy") {
    const fFront = document.getElementById("frontInput").files[0];
    const fBack = document.getElementById("backInput").files[0];
    if (!fFront || !fBack) {
      errEl.textContent = "Please upload BOTH Front Side and Back Side photos.";
      return;
    }
    fd.append("front_file", fFront);
    fd.append("back_file", fBack);
  } else {
    if (!selectedSingleFile) {
      errEl.textContent = "Tap Photos (Gallery) or PDF / Files first.";
      return;
    }
    fd.append("file", selectedSingleFile);
  }

  const btn = document.getElementById("submitBtn");
  btn.disabled = true;
  btn.textContent = "⏳ Uploading to Counter...";

  try {
    const res = await fetch("/api/upload", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed");

    activeJobId = data.job.id;
    document.getElementById("tokenNum").textContent = data.job.token;
    document.getElementById("fileLabel").textContent = data.job.filename + " (" + data.job.copies + "x " + data.job.print_type + ")";
    document.getElementById("formCard").style.display = "none";
    document.getElementById("statusCard").style.display = "flex";
    startPolling();
  } catch (err) {
    errEl.textContent = "❌ " + err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = "🚀 Send to Counter";
  }
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    if (!activeJobId) return;
    try {
      const res = await fetch("/api/status/" + activeJobId);
      if (!res.ok) return;
      const d = await res.json();
      if (d.token) document.getElementById("tokenNum").textContent = d.token;
      const pill = document.getElementById("statusPill");
      const hint = document.getElementById("statusHint");
      if (d.status === "pending") {
        pill.className = "pill pill-pending";
        pill.textContent = "⏳ Waiting for Counter Approval...";
      } else if (d.status === "approved") {
        pill.className = "pill pill-approved";
        pill.textContent = "✅ Approved! Preparing Print...";
        hint.textContent = "Your file has been approved at the counter.";
      } else if (d.status === "printed") {
        pill.className = "pill pill-printed";
        pill.textContent = "🎉 Print Complete!";
        hint.textContent = "Please collect your print from the counter. File auto-deleted.";
        clearInterval(pollTimer);
      } else if (d.status === "rejected") {
        pill.className = "pill pill-rejected";
        pill.textContent = "❌ Request Cancelled";
        hint.textContent = "This request was cancelled and your file was deleted.";
        clearInterval(pollTimer);
      }
    } catch (e) {}
  }, 3000);
}

function resetForm() {
  if (pollTimer) clearInterval(pollTimer);
  activeJobId = null;
  selectedSingleFile = null;
  document.getElementById("galleryInput").value = "";
  document.getElementById("docInput").value = "";
  document.getElementById("frontInput").value = "";
  document.getElementById("backInput").value = "";
  document.getElementById("photoBox").classList.remove("selected");
  document.getElementById("pdfBox").classList.remove("selected");
  document.getElementById("frontBox").classList.remove("selected");
  document.getElementById("backBox").classList.remove("selected");
  document.getElementById("photoIcon").textContent = "🖼️";
  document.getElementById("pdfIcon").textContent = "📄";
  document.getElementById("pickedInfo").style.display = "none";
  document.getElementById("frontIcon").textContent = "🪪";
  document.getElementById("frontTitle").textContent = "Front Side";
  document.getElementById("frontSub").textContent = "Opens Gallery";
  document.getElementById("backIcon").textContent = "🔄";
  document.getElementById("backTitle").textContent = "Back Side";
  document.getElementById("backSub").textContent = "Opens Gallery";
  document.getElementById("formCard").style.display = "flex";
  document.getElementById("statusCard").style.display = "none";
}
</script>
</body>
</html>
"""

LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="icon" href="{{ favicon }}">
<title>{{ shop_name }} — Admin Login</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  body { background: #0f172a; color: #f8fafc; min-height: 100dvh; display: flex; align-items: center; justify-content: center; padding: 20px; }
  .box { width: 100%; max-width: 360px; background: #1e293b; border: 1px solid #334155; border-radius: 20px; padding: 26px 20px; text-align: center; }
  h1 { font-size: 1.35rem; margin-bottom: 6px; }
  p { color: #94a3b8; font-size: 0.86rem; margin-bottom: 18px; }
  input { width: 100%; padding: 14px; border-radius: 12px; border: 1px solid #334155; background: #0f172a; color: #fff; font-size: 1.2rem; text-align: center; letter-spacing: 6px; margin-bottom: 14px; }
  button { width: 100%; padding: 14px; border: none; border-radius: 12px; background: linear-gradient(135deg, #0ea5e9, #2563eb); color: #fff; font-size: 1rem; font-weight: 700; cursor: pointer; }
  .err { color: #f87171; font-size: 0.86rem; margin-top: 12px; }
</style>
</head>
<body>
  <form class="box" method="POST">
    <h1>🖨️ {{ shop_name }}</h1>
    <p>Enter Counter Admin PIN</p>
    <input type="password" name="pin" inputmode="numeric" placeholder="••••" autofocus required>
    <button type="submit">Unlock Counter</button>
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
  </form>
</body>
</html>
"""

ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="icon" href="{{ favicon }}">
<title>{{ shop_name }} — Counter Dashboard</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  body { background: #0f172a; color: #f8fafc; min-height: 100dvh; padding: 14px 12px 40px; display: flex; justify-content: center; }
  .wrap { width: 100%; max-width: 560px; display: flex; flex-direction: column; gap: 12px; }
  .topbar { display: flex; flex-direction: column; gap: 10px; }
  .topbar-row { display: flex; justify-content: space-between; align-items: center; }
  .topbar h1 { font-size: 1.25rem; font-weight: 800; }
  .actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .sm-btn { padding: 7px 10px; border-radius: 10px; border: 1px solid #334155; background: #1e293b; color: #e2e8f0; font-size: 0.78rem; font-weight: 700; cursor: pointer; text-decoration: none; white-space: nowrap; }
  .sm-btn.qr { background: #0284c7; border-color: #0ea5e9; color: #fff; }
  .sm-btn.passport { background: #059669; border-color: #10b981; color: #fff; display: none; }
  .live-bar { display: flex; justify-content: space-between; align-items: center; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 10px 14px; font-size: 0.84rem; color: #94a3b8; }
  .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: #10b981; margin-right: 6px; }
  .job-card { background: #1e293b; border: 1.5px solid #334155; border-radius: 16px; padding: 14px; display: flex; flex-direction: column; gap: 10px; }
  .job-card.pending { border-color: #f59e0b; }
  .job-card.approved { border-color: #38bdf8; }
  .job-card.printed { opacity: 0.65; }
  .job-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .token { font-size: 1.35rem; font-weight: 900; color: #38bdf8; }
  .badge { padding: 4px 10px; border-radius: 99px; font-size: 0.74rem; font-weight: 800; text-transform: uppercase; }
  .b-pending { background: #f59e0b22; color: #fbbf24; }
  .b-approved { background: #0ea5e922; color: #38bdf8; }
  .b-printed { background: #10b98122; color: #34d399; }
  .b-rejected { background: #ef444422; color: #f87171; }
  .meta { font-size: 0.86rem; color: #cbd5e1; line-height: 1.45; }
  .tags { display: flex; gap: 6px; flex-wrap: wrap; }
  .tag { background: #0f172a; border: 1px solid #334155; padding: 4px 9px; border-radius: 8px; font-size: 0.78rem; font-weight: 700; color: #e2e8f0; }
  .tag-color { border-color: #a855f7; color: #d8b4fe; }
  .tag-photo { border-color: #10b981; color: #6ee7b7; }
  .tag-id { border-color: #f59e0b; color: #fcd34d; }
  .btn-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .btn { padding: 11px 10px; border: none; border-radius: 11px; font-size: 0.86rem; font-weight: 800; cursor: pointer; text-align: center; text-decoration: none; color: #fff; }
  .btn-print { background: linear-gradient(135deg, #0ea5e9, #2563eb); grid-column: span 2; font-size: 0.95rem; padding: 13px; }
  .btn-passport { background: linear-gradient(135deg, #10b981, #059669); grid-column: span 2; font-size: 0.95rem; padding: 13px; }
  .btn-share { background: #6366f1; }
  .btn-preview { background: #334155; }
  .btn-done { background: #059669; }
  .btn-reject { background: #dc2626; }
  .empty { text-align: center; padding: 46px 16px; color: #64748b; background: #1e293b; border-radius: 16px; border: 1px dashed #334155; }
  .toast { position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%); background: #0284c7; color: #fff; padding: 10px 18px; border-radius: 99px; font-weight: 700; font-size: 0.86rem; display: none; z-index: 99; box-shadow: 0 6px 20px #0008; }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="topbar-row">
      <h1>🖨️ Counter Queue</h1>
      <span id="apkBadge" style="display:none;font-size:0.72rem;background:#065f46;color:#6ee7b7;padding:4px 9px;border-radius:99px;font-weight:800">📱 APK DIRECT PRINT</span>
    </div>
    <div class="actions">
      <a class="sm-btn qr" href="/admin/poster">📱 QR Poster</a>
      <button class="sm-btn passport" id="passportStudioBtn" onclick="openBlankPassport()">🪪 Passport Studio</button>
      <button class="sm-btn" id="soundBtn" onclick="toggleSound()">🔔 ON</button>
      <button class="sm-btn" onclick="clearDone()">🧹 Clear</button>
      <a class="sm-btn" href="/admin/logout">🚪 Exit</a>
    </div>
  </div>

  <div class="live-bar">
    <div><span class="dot"></span>Live (3s) • Next: <strong id="nextToken" style="color:#38bdf8">#01</strong></div>
    <div id="countLabel">0 pending</div>
  </div>

  <div id="jobsList"></div>
</div>
<div class="toast" id="toast"></div>

<script>
const isApk = !!(window.AndroidBridge && window.AndroidBridge.printFile);
if (isApk) {
  document.getElementById("apkBadge").style.display = "inline-block";
  document.getElementById("passportStudioBtn").style.display = "inline-block";
}

let soundOn = true;
let knownIds = new Set();
let firstLoad = true;

function showToast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.style.display = "block";
  setTimeout(() => { t.style.display = "none"; }, 2600);
}

function toggleSound() {
  soundOn = !soundOn;
  document.getElementById("soundBtn").textContent = soundOn ? "🔔 ON" : "🔕 OFF";
  if (soundOn) beep();
}

function beep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(880, ctx.currentTime);
    gain.gain.setValueAtTime(0.2, ctx.currentTime);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.18);
  } catch (e) {}
}

function openBlankPassport() {
  if (window.AndroidBridge && window.AndroidBridge.openPassportStudio) {
    window.AndroidBridge.openPassportStudio("", "");
  }
}

async function approveAndPassport(jobId, filename) {
  await doAction(jobId, "approve", true);
  const fullUrl = window.location.origin + "/api/admin/file/" + jobId;
  if (window.AndroidBridge && window.AndroidBridge.openPassportStudio) {
    showToast("🪪 Loading customer photo in Passport Studio...");
    window.AndroidBridge.openPassportStudio(fullUrl, filename);
  } else {
    window.location.href = "/admin/print/" + jobId;
  }
}

async function approveAndPrint(jobId, filename, mime, hasBack, token) {
  await doAction(jobId, "approve", true);
  const frontUrl = window.location.origin + "/api/admin/file/" + jobId;
  if (hasBack) {
    const backUrl = frontUrl + "?side=back";
    if (window.AndroidBridge && window.AndroidBridge.printIdCopy) {
      showToast("🖨️ Preparing ID Copy (Front + Back) for printer...");
      window.AndroidBridge.printIdCopy(frontUrl, backUrl, "ID_Copy_" + token);
      return;
    }
  } else {
    if (window.AndroidBridge && window.AndroidBridge.printFile) {
      showToast("🖨️ Sending directly to Android Printer menu...");
      window.AndroidBridge.printFile(frontUrl, filename, mime);
      return;
    }
  }
  window.location.href = "/admin/print/" + jobId;
}

async function shareToApp(jobId, filename, mime) {
  await doAction(jobId, "approve", true);
  const fileUrl = "/api/admin/file/" + jobId;
  try {
    showToast("Opening printer apps...");
    const resp = await fetch(fileUrl);
    if (!resp.ok) throw new Error("File already deleted");
    const blob = await resp.blob();
    const file = new File([blob], filename, { type: mime || blob.type || "application/octet-stream" });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      await navigator.share({ title: "Print " + filename, files: [file] });
      return;
    }
  } catch (err) {
    if (err.name === "AbortError") return;
  }
  window.open(fileUrl + "?download=1", "_blank");
}

async function doAction(jobId, action, silent = false) {
  const res = await fetch(`/api/admin/action/${jobId}/${action}`, { method: "POST" });
  if (res.ok) {
    if (!silent) showToast(action === "printed" ? "✅ Marked Printed & Deleted" : action === "reject" ? "❌ Cancelled & Deleted" : "Updated");
    fetchJobs();
  }
}

async function clearDone() {
  await fetch("/api/admin/clear", { method: "POST" });
  showToast("🧹 Cleared completed jobs");
  fetchJobs();
}

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[m]));
}

async function fetchJobs() {
  try {
    const res = await fetch("/api/admin/jobs");
    if (res.status === 401) { window.location.href = "/admin/login"; return; }
    const data = await res.json();
    const list = data.jobs || [];
    if (data.next_token) document.getElementById("nextToken").textContent = data.next_token;

    let newJobs = [];
    let pendingCount = 0;
    for (const j of list) {
      if (j.status === "pending") pendingCount++;
      if (!firstLoad && !knownIds.has(j.id)) newJobs.push(j);
      knownIds.add(j.id);
    }
    firstLoad = false;
    if (newJobs.length > 0 && soundOn) {
      beep();
      if (window.AndroidBridge && window.AndroidBridge.showNotification) {
        const newest = newJobs[0];
        const title = newJobs.length === 1
          ? `New Print ${newest.token} — ${newest.customer_name}`
          : `${newJobs.length} New Print Requests`;
        const body = newJobs.length === 1
          ? `${newest.copies}x ${newest.print_type} • ${newest.filename}`
          : `Latest: ${newest.token} ${newest.customer_name} (${newest.print_type})`;
        window.AndroidBridge.showNotification(title, body);
      }
    }

    document.getElementById("countLabel").textContent = `${pendingCount} pending • ${list.length} total`;
    const container = document.getElementById("jobsList");

    if (list.length === 0) {
      container.innerHTML = `<div class="empty"><h3>No Print Requests Yet</h3><p style="margin-top:6px;font-size:0.86rem">Tap <strong>📱 QR Poster</strong> above to print your counter QR code!</p></div>`;
      return;
    }

    container.innerHTML = list.map(j => {
      let typeClass = "";
      if (j.print_type.includes("Color")) typeClass = "tag-color";
      else if (j.print_type.includes("ID")) typeClass = "tag-id";
      else if (j.print_type.includes("Photo") || j.print_type.includes("Passport")) typeClass = "tag-photo";

      const isPassport = j.print_type === "Passport Photo";
      const primaryBtn = isPassport ? `
        <button class="btn btn-passport" onclick="approveAndPassport('${j.id}', '${esc(j.filename)}')">
          🪪 Approve &amp; Create Passport Sheet
        </button>
      ` : `
        <button class="btn btn-print" onclick="approveAndPrint('${j.id}', '${esc(j.filename)}', '${esc(j.mime)}', ${j.has_back ? 'true' : 'false'}, '${esc(j.token)}')">
          🖨️ Approve &amp; Print ${j.has_back ? '(ID Front + Back)' : '(Select Printer)'}
        </button>
      `;

      const activeBtns = !j.file_deleted ? `
        <div class="btn-grid">
          ${primaryBtn}
          <a class="btn btn-preview" href="/admin/print/${j.id}">👁️ Preview</a>
          <button class="btn btn-share" onclick="shareToApp('${j.id}', '${esc(j.filename)}', '${esc(j.mime)}')">📤 Share</button>
          <button class="btn btn-done" onclick="doAction('${j.id}', 'printed')">✔️ Mark Printed</button>
          <button class="btn btn-reject" onclick="doAction('${j.id}', 'reject')">❌ Reject</button>
        </div>
      ` : `
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.8rem;color:#94a3b8">
          <span>🔒 File auto-deleted for privacy</span>
          <button class="sm-btn" onclick="doAction('${j.id}', 'delete')">🗑️ Remove</button>
        </div>
      `;

      return `
        <div class="job-card ${j.status}">
          <div class="job-head">
            <div><span class="token">${esc(j.token)}</span> <span style="color:#94a3b8;font-size:0.82rem">• ${esc(j.time_str)}</span></div>
            <span class="badge b-${j.status}">${esc(j.status)}</span>
          </div>
          <div class="meta">
            <div><strong>${esc(j.customer_name)}</strong></div>
            <div style="word-break:break-all;color:#94a3b8">📄 ${esc(j.filename)} (${esc(j.size_str)})</div>
            ${j.notes ? `<div style="color:#fbbf24;margin-top:4px">📝 ${esc(j.notes)}</div>` : ""}
          </div>
          <div class="tags">
            <span class="tag ${typeClass}">${esc(j.print_type)}</span>
            <span class="tag">Copies: ${j.copies}</span>
            <span class="tag">${esc(j.sides)}</span>
          </div>
          ${activeBtns}
        </div>
      `;
    }).join("");
  } catch (e) {}
}

fetchJobs();
setInterval(fetchJobs, 3000);
</script>
</body>
</html>
"""

PRINT_VIEW_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="icon" href="{{ favicon }}">
<title>Print {{ job.token }} — {{ job.filename }}</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  body { background: #0f172a; color: #f8fafc; min-height: 100dvh; display: flex; flex-direction: column; align-items: center; }
  .toolbar {
    width: 100%; background: #1e293b; border-bottom: 1px solid #334155; padding: 12px 14px;
    display: flex; flex-direction: column; gap: 10px; position: sticky; top: 0; z-index: 10;
  }
  .info { display: flex; justify-content: space-between; align-items: center; font-size: 0.88rem; color: #cbd5e1; }
  .btns { display: flex; gap: 8px; flex-wrap: wrap; }
  .btn { flex: 1; padding: 12px 10px; border: none; border-radius: 10px; font-weight: 800; font-size: 0.9rem; cursor: pointer; text-align: center; text-decoration: none; color: #fff; min-width: 100px; }
  .btn-print { background: linear-gradient(135deg, #0ea5e9, #2563eb); }
  .btn-back { background: #334155; }
  .btn-dl { background: #475569; }
  .stage { width: 100%; padding: 16px; display: flex; flex-direction: column; align-items: center; gap: 14px; }
  .stage img { max-width: 100%; max-height: 82vh; background: #fff; border-radius: 6px; box-shadow: 0 4px 20px #0006; }
  .id-sheet { background: #fff; padding: 24px; border-radius: 8px; display: flex; flex-direction: column; align-items: center; gap: 22px; width: 100%; max-width: 420px; }
  .id-sheet img { width: 85.6mm; max-width: 100%; height: auto; border: 1px solid #cbd5e1; border-radius: 4px; box-shadow: none; }
  .stage canvas { max-width: 100%; height: auto !important; background: #fff; box-shadow: 0 4px 20px #0006; }
  .msg { padding: 28px 18px; text-align: center; color: #cbd5e1; max-width: 400px; }
  @media print {
    @page { margin: 8mm; }
    body { background: #fff; }
    .toolbar { display: none !important; }
    .stage { padding: 0; gap: 0; }
    .id-sheet { box-shadow: none; max-width: 100%; padding: 10mm 0; gap: 12mm; }
    .id-sheet img { width: 85.6mm; height: auto; border: 0.5pt solid #999; page-break-after: auto; }
    .stage > img { max-width: 100%; max-height: 100vh; box-shadow: none; border-radius: 0; }
    .stage canvas { width: 100% !important; height: auto !important; box-shadow: none; page-break-after: always; }
    .stage canvas:last-child { page-break-after: auto; }
  }
</style>
</head>
<body>
  <div class="toolbar">
    <div class="info">
      <strong>{{ job.token }} • {{ job.print_type }} ({{ job.copies }}x)</strong>
      <span>{{ job.sides }}</span>
    </div>
    <div class="btns">
      <button class="btn btn-print" onclick="triggerNativeOrBrowserPrint()">🖨️ Print Now</button>
      <a class="btn btn-dl" href="/api/admin/file/{{ job.id }}?download=1">⬇️ Download</a>
      <a class="btn btn-back" href="/admin">← Queue</a>
    </div>
  </div>

  <div class="stage" id="stage">
    {% if is_id_copy %}
      <div class="id-sheet">
        <img src="/api/admin/file/{{ job.id }}?side=front" alt="ID Front">
        <img src="/api/admin/file/{{ job.id }}?side=back" alt="ID Back">
      </div>
    {% elif is_image %}
      <img id="printImg" src="/api/admin/file/{{ job.id }}" alt="{{ job.filename }}">
    {% elif is_pdf %}
      <div class="msg" id="pdfStatus">⏳ Preparing PDF pages for printer...</div>
    {% else %}
      <div class="msg">
        <h3>📄 {{ job.filename }}</h3>
        <p style="margin-top:10px">Tap <strong>Download</strong> above to open this file in your printer app.</p>
      </div>
    {% endif %}
  </div>

  <script>
    function triggerNativeOrBrowserPrint() {
      if (window.AndroidBridge && window.AndroidBridge.printCurrentPage) {
        window.AndroidBridge.printCurrentPage("Print_{{ job.token }}");
      } else {
        window.print();
      }
    }
  </script>

  {% if is_pdf %}
  <script src="https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js"></script>
  <script>
    pdfjsLib.GlobalWorkerOptions.workerSrc = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";
    async function loadPdf() {
      const stage = document.getElementById("stage");
      const status = document.getElementById("pdfStatus");
      try {
        const pdf = await pdfjsLib.getDocument("/api/admin/file/{{ job.id }}").promise;
        status.remove();
        for (let p = 1; p <= pdf.numPages; p++) {
          const page = await pdf.getPage(p);
          const viewport = page.getViewport({ scale: 2.0 });
          const canvas = document.createElement("canvas");
          canvas.width = viewport.width;
          canvas.height = viewport.height;
          stage.appendChild(canvas);
          await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
        }
      } catch (e) {
        status.innerHTML = "❌ Could not render PDF in browser. Tap <strong>Download</strong> above to print it.";
      }
    }
    loadPdf();
  </script>
  {% endif %}
</body>
</html>
"""

POSTER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="icon" href="{{ favicon }}">
<title>{{ shop_name }} — Counter QR Poster</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }
  body { background: #e2e8f0; min-height: 100dvh; display: flex; flex-direction: column; align-items: center; padding: 16px; gap: 12px; }
  .bar { width: 100%; max-width: 520px; display: flex; gap: 8px; }
  .bar-btn { flex: 1; padding: 12px 10px; border: none; border-radius: 12px; font-size: 0.9rem; font-weight: 800; cursor: pointer; text-align: center; text-decoration: none; color: #fff; }
  .btn-print { background: linear-gradient(135deg, #0ea5e9, #2563eb); flex: 2; }
  .btn-back { background: #334155; }
  .btn-dl { background: #059669; }
  .poster {
    width: 100%; max-width: 520px; background: #ffffff; color: #0f172a;
    border-radius: 24px; padding: 28px 22px; text-align: center;
    box-shadow: 0 12px 40px #00000022; border: 4px solid #0f172a;
  }
  .shop { font-size: 1.7rem; font-weight: 900; letter-spacing: -0.5px; }
  .sub { font-size: 1.1rem; font-weight: 800; color: #0284c7; margin-top: 6px; text-transform: uppercase; letter-spacing: 1px; }
  .qr-box { margin: 18px auto; width: 250px; height: 250px; padding: 10px; border: 3px solid #0f172a; border-radius: 18px; background: #fff; display: flex; align-items: center; justify-content: center; }
  .qr-box svg { width: 100%; height: 100%; }
  .steps { text-align: left; background: #f1f5f9; border-radius: 14px; padding: 14px 16px; font-size: 0.94rem; line-height: 1.7; font-weight: 600; color: #1e293b; }
  .url { margin-top: 12px; font-size: 0.8rem; color: #64748b; word-break: break-all; }
  @media print {
    body { background: #fff; padding: 0; }
    .bar { display: none !important; }
    .poster { box-shadow: none; max-width: 100%; }
  }
</style>
</head>
<body>
  <div class="bar">
    <a class="bar-btn btn-back" href="/admin">← Queue</a>
    <button class="bar-btn btn-print" onclick="printPoster()">🖨️ Print QR Poster</button>
    <a class="bar-btn btn-dl" href="/admin/qr.svg">⬇️ QR SVG</a>
  </div>
  <div class="poster">
    <div class="shop">🖨️ {{ shop_name }}</div>
    <div class="sub">Scan Here to Print</div>
    <div class="qr-box">{{ qr_svg|safe }}</div>
    <div class="steps">
      1️⃣ Scan this QR with your phone camera<br>
      2️⃣ Pick Photos or PDF &amp; choose copies<br>
      3️⃣ Tell your <strong>Token #</strong> at the counter to print!
    </div>
    <div class="url">{{ public_url }}</div>
  </div>
  <script>
    function printPoster() {
      if (window.AndroidBridge && window.AndroidBridge.printCurrentPage) {
        window.AndroidBridge.printCurrentPage("Counter_QR_Poster");
      } else {
        window.print();
      }
    }
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
