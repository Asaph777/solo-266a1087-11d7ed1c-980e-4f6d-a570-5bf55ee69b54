"""新需求规模实测：大量等长短备注下的内存/临时文件/顺序/尾部越界。

覆盖题目要求（与 README「改名不变量」对应）：

* 短音轨 + 大量短备注（INAM 之后的 INFO/NOTE 子块）：
  - ``parse_wav`` / ``scan_stream`` 必须完整校验到尾部，INAM 已读到也不能
    漏掉尾部备注越界，且报错带字节偏移；
  - 改名后 INFO 子块 id 顺序不变、除 INAM 外全部子块原字节保留、PCM 起点
    与字节不变、文件总长不变；
  - 流式扫描+改写的 tracemalloc 峰值与备注条数无关（定长缓冲）；
* 真实 HTTP（子进程启动 app.py）：
  - 条数递增上传改名，服务进程 VmRSS 不随条数线性增长；
  - 改名期间运行库内临时文件同时只有 1 个、合计大小不超过一份成品；
  - 尾部备注越界上传被拒收，页面（带会话 Cookie 跟随 302）含字节偏移，
    坏文件不落库、无临时残留；
  - 内置 many_notes / notes_overrun 样带、预留不足（good.wav 112 个 A
    指到 JUNK@92）行为不变。

运行：`.venv/bin/python -I tests/run_scale_e2e.py`
"""

from __future__ import annotations

import http.cookiejar
import json
import math
import os
import struct
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")
sys.path.insert(0, APP_DIR)

from wavfile import WavError, parse_wav, rename_wav, scan_stream, plan_rename, write_rename  # noqa: E402

PORT = int(os.environ.get("SCALE_TEST_PORT", "8018"))
BASE = f"http://127.0.0.1:{PORT}"
PASS = 0
FAILURES: list[str] = []


def check(cond: bool, label: str) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {label}")
    else:
        FAILURES.append(label)
        print(f"  [FAIL] {label}")


# ---------------------------------------------------------------------------
# 夹具构造（纯标准库手工拼 RIFF，与 app/make_samples.py 同约定）
# ---------------------------------------------------------------------------

def _chunk(cid: bytes, body: bytes) -> bytes:
    out = cid + len(body).to_bytes(4, "little") + body
    if len(body) & 1:
        out += b"\x00"
    return out


def _info_sub(cid: bytes, text: bytes) -> bytes:
    body = text + b"\x00"
    if len(body) & 1:
        body += b"\x00"
    return cid + len(body).to_bytes(4, "little") + body


def _fmt_pcm(frames: int = 32) -> tuple[bytes, bytes]:
    fmt = (
        (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
        + (8000).to_bytes(4, "little") + (16000).to_bytes(4, "little")
        + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    )
    pcm = b"".join(
        int(8000 * math.sin(2 * math.pi * 440 * i / 8000)).to_bytes(2, "little", signed=True)
        for i in range(frames)
    )
    return fmt, pcm


def build_notes_wav(n: int, note_len: int = 16, *, bad_tail: bool = False,
                    name: bytes = b"PROGRAM", junk_size: int = 256) -> bytes:
    """IART + INAM(节目名，靠前) + n 条等长 NOTE 尾部备注。

    bad_tail=True 时把最后一条 NOTE 子块的声明长度改到越过 LIST 数据边界
    （INAM 仍在前面、可被正常读到）。
    """
    fmt, pcm = _fmt_pcm()
    notes = b""
    for i in range(n):
        txt = (b"R%06d" % i) + b"." * max(0, note_len - 7)
        notes += _info_sub(b"NOTE", txt[:note_len])
    list_body = b"INFO" + _info_sub(b"IART", b"ARCHIVE-OPS") \
        + _info_sub(b"INAM", name) + notes
    body = (
        _chunk(b"fmt ", fmt)
        + _chunk(b"LIST", list_body)
        + _chunk(b"JUNK", b"\x00" * junk_size)
        + _chunk(b"data", pcm)
    )
    wav = b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WAVE" + body

    if not bad_tail:
        return wav

    # 按子块头遍历定位最后一条 NOTE 的 size 字段（备注文本也含 "NOTE"，
    # 不能直接 rfind(b"NOTE")），把声明长度撑到越过 LIST 边界。
    list_pos = wav.find(b"LIST")
    list_sz = struct.unpack("<I", wav[list_pos + 4:list_pos + 8])[0]
    list_end = list_pos + 8 + list_sz
    q = list_pos + 12  # 跳过 LIST 头与 INFO 表单类型
    last_size_off = -1
    while q + 8 <= list_end:
        sid = wav[q:q + 4]
        ss = struct.unpack("<I", wav[q + 4:q + 8])[0]
        if sid == b"NOTE":
            last_size_off = q + 4
        q += 8 + ss + (ss & 1)
    if last_size_off < 0:
        raise RuntimeError("夹具中未找到 NOTE 子块")
    declared = (list_end - (last_size_off + 4)) + 4096
    return wav[:last_size_off] + declared.to_bytes(4, "little") + wav[last_size_off + 4:]


def info_subs(buf: bytes) -> list[tuple[bytes, int, bytes]]:
    i = buf.find(b"LIST")
    sz = struct.unpack("<I", buf[i + 4:i + 8])[0]
    q = i + 12
    end = i + 8 + sz
    out = []
    while q + 8 <= end:
        sid = buf[q:q + 4]
        ss = struct.unpack("<I", buf[q + 4:q + 8])[0]
        out.append((sid, ss, bytes(buf[q + 8:q + 8 + ss])))
        q += 8 + ss + (ss & 1)
    return out


# ---------------------------------------------------------------------------
# 单元 / 流式内存
# ---------------------------------------------------------------------------

def unit_checks() -> None:
    print("== 1. 尾部备注越界：即使 INAM 已读到也必须报偏移拒收 ==")
    bad = build_notes_wav(200, note_len=8, bad_tail=True)
    list_pos = bad.find(b"LIST")
    list_sz = struct.unpack("<I", bad[list_pos + 4:list_pos + 8])[0]
    want_off = list_pos + 8 + list_sz  # LIST 数据边界
    for label, fn in (("parse_wav", parse_wav),):
        try:
            fn(bad)
            check(False, f"{label} 对尾部备注越界必须拒收")
        except WavError as exc:
            print(f"   {label} -> offset={exc.offset}")
            check(exc.offset == want_off, f"{label} 偏移={exc.offset}==LIST 边界 {want_off}")
    import io
    try:
        scan_stream(io.BytesIO(bad))
        check(False, "scan_stream 对尾部备注越界必须拒收")
    except WavError as exc:
        check(exc.offset == want_off, f"scan_stream 偏移={exc.offset}=={want_off}")

    print("== 2. 顺序/字节不变量（条数递增） ==")
    for n in (100, 1000, 20000):
        wav = build_notes_wav(n, note_len=16)
        before = info_subs(wav)
        out = rename_wav(wav, f"TITLE {n}")
        after = info_subs(out)
        check([s for s, _, _ in before] == [s for s, _, _ in after],
              f"N={n}: INFO 子块 id 顺序不变，INAM 保持原位")
        b_other = [(s, z, d) for s, z, d in before if s != b"INAM"]
        a_other = [(s, z, d) for s, z, d in after if s != b"INAM"]
        check(b_other == a_other, f"N={n}: 除 INAM 外全部备注元数据原字节保留")
        info = parse_wav(out)
        src_info = parse_wav(wav)
        d1 = src_info.chunks[src_info.data_index]
        d2 = info.chunks[info.data_index]
        check(len(out) == len(wav) and d2.start == d1.start
              and out[d2.data_start:d2.data_end] == wav[d1.data_start:d1.data_end],
              f"N={n}: 总长/PCM 起点({d1.start})/PCM 字节不变，INAM={info.inam_text!r}")

    print("== 3. 流式改写工作内存不随备注条数增长 ==")
    peaks = []
    tmp_dir = os.path.join(ROOT, "tmp_e2e_data", "scale_unit")
    os.makedirs(tmp_dir, exist_ok=True)
    for n in (200, 2000, 20000):
        wav = build_notes_wav(n, note_len=16)
        src_path = os.path.join(tmp_dir, f"in_{n}.wav")
        dst_path = os.path.join(tmp_dir, f"out_{n}.wav")
        with open(src_path, "wb") as fh:
            fh.write(wav)
        tracemalloc.start()
        with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
            layout = scan_stream(src)
            plan = plan_rename(layout, "RN")
            write_rename(src, dst, layout, plan)
            dst.flush()
            os.fsync(dst.fileno())
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peaks.append((n, peak))
        print(f"   N={n:6d} file={len(wav):8d} stream_peak={peak:9d}B")
    check(peaks[-1][1] < 512 * 1024, f"最大规模流式峰值 {peaks[-1][1]}B < 512KiB")
    ratio = peaks[-1][1] / max(peaks[0][1], 1)
    check(ratio < 4, f"峰值随条数增长倍数 {ratio:.2f} < 4（不随条数线性膨胀）")

    print("== 4. 旧不变量回归：good.wav 最大名字 111、112 指 JUNK@92 ==")
    good_path = os.path.join(APP_DIR, "samples", "good.wav")
    good = open(good_path, "rb").read()
    max_fit = 0
    for length in range(1, 200):
        try:
            rename_wav(good, "A" * length)
            max_fit = length
        except WavError:
            pass
    check(max_fit == 111, f"good.wav 最大可容纳节目名长度={max_fit}（期望 111）")
    try:
        rename_wav(good, "B" * 112)
        check(False, "112 长度必须拒收")
    except WavError as exc:
        check("预留" in str(exc) and exc.offset == 92, f"预留不足拒收且偏移=92（实际 {exc.offset}）")


# ---------------------------------------------------------------------------
# HTTP 实测
# ---------------------------------------------------------------------------

def wait_ready(proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"服务提前退出 code={proc.returncode}")
        try:
            if urllib.request.urlopen(BASE + "/", timeout=2).status == 200:
                return
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.2)
    raise RuntimeError("服务启动超时")


def http_post(opener, fields: dict, files: dict | None = None, timeout: int = 120):
    boundary = "----scale" + uuid.uuid4().hex
    lines = []
    for k, v in fields.items():
        lines.append(f"--{boundary}\r\n".encode())
        lines.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode())
        lines.append(str(v).encode() + b"\r\n")
    for k, (fn, content) in (files or {}).items():
        lines.append(f"--{boundary}\r\n".encode())
        lines.append(f'Content-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'.encode())
        lines.append(b"Content-Type: audio/wav\r\n\r\n")
        lines.append(content + b"\r\n")
    lines.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        BASE + "/rename", data=b"".join(lines),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    try:
        r = opener.open(req, timeout=timeout)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (ConnectionError, urllib.error.URLError):
        return 0, ""


def http_get(opener, path: str) -> tuple[int, bytes]:
    try:
        r = opener.open(BASE + path, timeout=60)
        return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def rss_kb(pid: int) -> int:
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS"):
                return int(line.split()[1])
    except FileNotFoundError:
        return -1
    return -1


def http_checks(ctx: dict) -> None:
    print("== 5. 真实 HTTP：RSS 平坦 / 临时文件总账 / 拒收与样带 ==")
    data_dir = os.path.join(ROOT, "tmp_e2e_data", "scale_http", uuid.uuid4().hex)
    lib = os.path.join(data_dir, "library")
    os.makedirs(lib, exist_ok=True)
    env = dict(os.environ, WAV_DATA_DIR=data_dir,
               WAV_SAMPLE_SOURCE=os.path.join(APP_DIR, "samples"), PORT=str(PORT))
    log = open(os.path.join(data_dir, "server.log"), "wb")
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(APP_DIR, "app.py")],
        cwd=APP_DIR, env=env, stdout=log, stderr=subprocess.STDOUT)
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    try:
        wait_ready(proc)
        rss0 = rss_kb(proc.pid)
        print(f"   服务 pid={proc.pid} 启动 RSS={rss0}kB")

        # 条数递增上传改名 + 下载回读
        for n in (500, 5000, 20000):
            wav = build_notes_wav(n, note_len=16)
            fn = f"scale_{n}.wav"
            st, page = http_post(opener, {"source": "upload", "program_name": f"T{n}"},
                                 {"wav_file": (fn, wav)})
            check(st == 200 and "改名成功" in page, f"N={n}: HTTP 改名成功")
            st, got = http_get(opener, f"/download/{fn}")
            check(st == 200 and len(got) == len(wav), f"N={n}: 下载长度一致")
            before, after = info_subs(wav), info_subs(got)
            check([s for s, _, _ in before] == [s for s, _, _ in after]
                  and [(s, z, d) for s, z, d in before if s != b"INAM"]
                  == [(s, z, d) for s, z, d in after if s != b"INAM"],
                  f"N={n}: HTTP 成品顺序与非 INAM 字节保留")
            check(parse_wav(got).inam_text == f"T{n}", f"N={n}: HTTP 回读 INAM 正确")
        rss_after = rss_kb(proc.pid)
        print(f"   N=20000 后 RSS={rss_after}kB（起点 {rss0}）")
        check(rss_after - rss0 < 12000, f"RSS 增量 {rss_after-rss0}kB < 12MB（不随条数上涨）")

        # 10 万条改名期间轮询临时文件总账
        big = build_notes_wav(100000, note_len=16)
        max_total = [0]
        max_count = [0]
        stop = threading.Event()

        def poll() -> None:
            while not stop.is_set():
                try:
                    tmps = [os.path.join(lib, x) for x in os.listdir(lib)
                            if x.startswith(".rename-tmp-")]
                    total = sum(os.path.getsize(p) for p in tmps if os.path.isfile(p))
                    max_total[0] = max(max_total[0], total)
                    max_count[0] = max(max_count[0], len(tmps))
                except OSError:
                    pass
                time.sleep(0.001)

        t = threading.Thread(target=poll, daemon=True)
        t.start()
        st, page = http_post(opener, {"source": "upload", "program_name": "BIG"},
                             {"wav_file": ("scale_big.wav", big)}, timeout=180)
        stop.set()
        t.join(timeout=2)
        check(st == 200 and "改名成功" in page, "N=100000 HTTP 改名成功")
        check(max_count[0] <= 1, f"同时临时文件数≤1（观测 {max_count[0]}）")
        check(max_total[0] <= len(big),
              f"临时文件合计峰值 {max_total[0]}B ≤ 一份成品 {len(big)}B")

        # 尾部备注越界：页面带偏移拒收、不落库
        bad = build_notes_wav(200, note_len=8, bad_tail=True)
        want = ctx["bad_offset"]
        st, page = http_post(opener, {"source": "upload", "program_name": "X"},
                             {"wav_file": ("bad_notes.wav", bad)})
        check("已拒收" in page and str(want) in page,
              f"尾部备注越界 HTTP 拒收且页面含偏移 {want}")
        check(not os.path.exists(os.path.join(lib, "bad_notes.wav")), "越界坏文件不落库")
        check(not [x for x in os.listdir(lib) if x.startswith(".rename-tmp-")],
              "拒收后无临时残留")

        # 内置规模样带与越界样带
        st, page = http_post(opener, {"source": "sample", "sample": "many_notes.wav",
                                      "program_name": "SAMPLE OK"})
        check("改名成功" in page, "内置 many_notes 样带改名成功")
        st, got = http_get(opener, "/download/many_notes.wav")
        check(st == 200 and parse_wav(got).inam_text == "SAMPLE OK", "many_notes 回读正确")
        overrun_sample = os.path.join(APP_DIR, "samples", "notes_overrun.wav")
        over_bytes = open(overrun_sample, "rb").read()
        over_off = ctx["notes_overrun_offset"]
        lib_over = os.path.join(lib, "notes_overrun.wav")
        before_over = open(lib_over, "rb").read()
        st, page = http_post(opener, {"source": "sample", "sample": "notes_overrun.wav",
                                     "program_name": "X"})
        check("已拒收" in page and str(over_off) in page,
              f"内置 notes_overrun 拒收且页面含偏移 {over_off}")
        check(open(lib_over, "rb").read() == before_over == over_bytes,
              "notes_overrun 拒收后库内原件与发布样带均不变")

        # 预留不足
        http_post(opener, {"source": "sample", "sample": "good.wav", "program_name": "KEEP"})
        good_lib = os.path.join(lib, "good.wav")
        kept = open(good_lib, "rb").read()
        st, page = http_post(opener, {"source": "sample", "sample": "good.wav",
                                      "program_name": "A" * 112})
        check("预留" in page and "92" in page, "good.wav 预留不足拒收，页面含“预留”与偏移 92")
        check(open(good_lib, "rb").read() == kept, "预留不足拒收保留原件")

        state = json.load(open(os.path.join(data_dir, "state.json"), encoding="utf-8"))
        # 成功计数：3 个递增上传 + 1 个 10 万上传 + many_notes 样带 + good 的 KEEP
        check(state["rename_count"] == 6, f"成功改名计数=6（实际 {state['rename_count']}）")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main() -> int:
    bad = build_notes_wav(200, note_len=8, bad_tail=True)
    lp = bad.find(b"LIST")
    bad_off = lp + 8 + struct.unpack("<I", bad[lp + 4:lp + 8])[0]
    over = open(os.path.join(APP_DIR, "samples", "notes_overrun.wav"), "rb").read()
    try:
        scan_stream(__import__("io").BytesIO(over))
        over_off = None
    except WavError as exc:
        over_off = exc.offset
    ctx = {"bad_offset": bad_off, "notes_overrun_offset": over_off}

    unit_checks()
    http_checks(ctx)
    print(f"\n规模实测：通过 {PASS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        for f in FAILURES:
            print("  FAIL:", f)
        return 1
    print("全部规模实测通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
