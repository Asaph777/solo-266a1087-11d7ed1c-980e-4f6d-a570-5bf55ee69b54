"""档案室 PCM WAV 改名服务。

一次请求处理一份 WAV：可上传文件或选择内置样带，填写 ASCII 节目名后
下载改名结果。写盘走「同目录临时文件 + fsync + os.replace 原子替换」，
并在替换前提供强制退出入口，用于验证崩溃一致性。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.utils import secure_filename

from wavfile import WavError, parse_wav, rename_wav

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("WAV_DATA_DIR", os.path.join(BASE_DIR, "data"))
LIBRARY_DIR = os.path.join(DATA_DIR, "library")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
SAMPLE_SOURCE_DIR = os.environ.get(
    "WAV_SAMPLE_SOURCE", os.path.join(BASE_DIR, "samples")
)
MAX_UPLOAD = int(os.environ.get("WAV_MAX_UPLOAD", str(16 * 1024 * 1024)))
ALLOWED_SUFFIX = ".wav"
TMP_PREFIX = ".rename-tmp-"
SAMPLES = [
    "good.wav",
    "bad_magic.wav",
    "subchunk_overrun.wav",
    "truncated.wav",
    "odd_no_pad.wav",
]

app = Flask(__name__)
app.secret_key = os.environ.get("WAV_SECRET_KEY", "archive-rename-dev-key")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD

_state = {"total_bytes_written": 0, "rename_count": 0}


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_state() -> None:
    global _state
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            _state["total_bytes_written"] = int(saved.get("total_bytes_written", 0))
            _state["rename_count"] = int(saved.get("rename_count", 0))
        except (ValueError, OSError):
            # 状态文件损坏不阻断服务，计数从 0 重新累计
            _state = {"total_bytes_written": 0, "rename_count": 0}


def _save_state() -> None:
    fd, tmp_path = tempfile.mkstemp(prefix=TMP_PREFIX, dir=DATA_DIR, suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(_state, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, STATE_PATH)
        _fsync_dir(DATA_DIR)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _init_storage() -> None:
    os.makedirs(LIBRARY_DIR, exist_ok=True)
    _load_state()

    # 崩溃后挂原卷重启：清掉任何未完成的临时文件，库里只剩完整文件
    for name in os.listdir(LIBRARY_DIR):
        if name.startswith(TMP_PREFIX):
            try:
                os.unlink(os.path.join(LIBRARY_DIR, name))
                app.logger.warning("启动清理未完成临时文件: %s", name)
            except OSError:
                pass
    for name in os.listdir(DATA_DIR):
        if name.startswith(TMP_PREFIX):
            try:
                os.unlink(os.path.join(DATA_DIR, name))
            except OSError:
                pass

    # 内置样带以只读原件形式随镜像发布；运行库里放一份副本供改名
    if os.path.isdir(SAMPLE_SOURCE_DIR):
        for name in SAMPLES:
            src = os.path.join(SAMPLE_SOURCE_DIR, name)
            dst = os.path.join(LIBRARY_DIR, name)
            if os.path.exists(src) and not os.path.exists(dst):
                shutil.copyfile(src, dst)


def _atomic_write(dest_path: str, payload: bytes, crash_before_replace: bool) -> None:
    """临时文件写满并 fsync 后原子替换；可在替换前强制退出模拟崩溃。"""
    fd, tmp_path = tempfile.mkstemp(prefix=TMP_PREFIX, dir=LIBRARY_DIR)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        # 此刻新元数据已完整落盘，但原文件仍以原名字存在。
        if crash_before_replace:
            app.logger.warning("模拟强退：临时文件 %s 已写盘，尚未替换原文件", tmp_path)
            os._exit(2)
        os.replace(tmp_path, dest_path)
        _fsync_dir(LIBRARY_DIR)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _library_entry(name: str) -> dict | None:
    path = os.path.join(LIBRARY_DIR, name)
    if not os.path.isfile(path):
        return None
    entry = {"name": name, "size": os.path.getsize(path), "ok": False, "error": ""}
    try:
        with open(path, "rb") as fh:
            buf = fh.read()
        info = parse_wav(buf)
        entry["ok"] = True
        entry["title"] = info.inam_text
        entry["data_offset"] = info.chunks[info.data_index].start
    except WavError as exc:
        entry["error"] = str(exc)
    except OSError as exc:
        entry["error"] = f"读取失败：{exc}"
    return entry


def _list_library() -> list[dict]:
    entries = []
    for name in sorted(os.listdir(LIBRARY_DIR)):
        if name.startswith(TMP_PREFIX) or name.endswith(".json"):
            continue
        entry = _library_entry(name)
        if entry is not None:
            entries.append(entry)
    return entries


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        entries=_list_library(),
        samples=SAMPLES,
        state=_state,
        max_upload=MAX_UPLOAD,
    )


def _unique_library_path(filename: str) -> str:
    base, ext = os.path.splitext(filename)
    candidate = filename
    counter = 1
    while os.path.exists(os.path.join(LIBRARY_DIR, candidate)):
        candidate = f"{base}-{counter}{ext}"
        counter += 1
    return os.path.join(LIBRARY_DIR, candidate)


@app.route("/rename", methods=["POST"])
def rename():
    new_name = request.form.get("program_name", "").strip()
    source = request.form.get("source", "upload")
    crash = request.form.get("crash_before_replace") == "1"

    try:
        if not new_name:
            raise WavError("节目名不能为空")
        try:
            new_name.encode("ascii")
        except UnicodeEncodeError:
            raise WavError("节目名必须全部为 ASCII 字符（0x20-0x7E）")
        if any(ch in new_name for ch in ("/", "\\", "\x00")):
            raise WavError("节目名包含非法字符")

        if source == "sample":
            sample = request.form.get("sample", "")
            if sample not in SAMPLES:
                raise WavError("选择的内置样带不存在")
            src_path = os.path.join(LIBRARY_DIR, sample)
            if not os.path.exists(src_path):
                raise WavError(f"内置样带 {sample} 尚未就绪")
            with open(src_path, "rb") as fh:
                buf = fh.read()
            dest_path = src_path  # 样带副本在运行库中原地改名
        else:
            upload = request.files.get("wav_file")
            if upload is None or upload.filename == "":
                raise WavError("没有选择上传文件")
            filename = secure_filename(upload.filename)
            if not filename.lower().endswith(ALLOWED_SUFFIX):
                raise WavError("只接受 .wav 文件")
            buf = upload.read()
            if not buf:
                raise WavError("上传文件为空")
            dest_path = _unique_library_path(filename)

        # 先在内存完成全部解析与改写；任何 WavError 都在写盘前抛出，原件保留
        payload = rename_wav(buf, new_name)

        # 原子写盘（计入临时文件写入字节数）
        _atomic_write(dest_path, payload, crash_before_replace=crash)

        _state["total_bytes_written"] += len(payload)
        _state["rename_count"] += 1
        _save_state()

        flash(
            f"改名成功：{os.path.basename(dest_path)}，写入 {len(payload)} 字节"
            f"（临时文件与最终文件同字节数）。新节目名：{new_name}",
            "ok",
        )
        return redirect(url_for("index") + "#result")

    except WavError as exc:
        flash(f"已拒收，原件保留未改动：{exc}", "error")
        return redirect(url_for("index") + "#result")


@app.route("/download/<path:filename>")
def download(filename):
    # send_from_directory 会拦截路径穿越；临时文件（点前缀）也不对外提供
    if filename.startswith(TMP_PREFIX) or filename != os.path.basename(filename):
        abort(404)
    return send_from_directory(
        LIBRARY_DIR, filename, as_attachment=True, download_name=filename
    )


@app.errorhandler(413)
def too_large(_exc):
    flash(f"上传超过大小上限 {MAX_UPLOAD} 字节，已拒收", "error")
    return redirect(url_for("index") + "#result")


_init_storage()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
