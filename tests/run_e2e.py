"""交付前实测：改名回读、坏文件拒收（含偏移）、强退恢复、计数核对。

用标准库 urllib 走真实 HTTP，服务以子进程方式启动，强退测试会真的杀掉进程
再重启，模拟挂原卷恢复。运行：.venv/bin/python -I tests/run_e2e.py
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")
sys.path.insert(0, APP_DIR)

from wavfile import WavError, parse_wav, rename_wav  # noqa: E402

PORT = int(os.environ.get("TEST_PORT", "8011"))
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


def wait_ready(proc: subprocess.Popen, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"服务提前退出 code={proc.returncode}")
        try:
            with urllib.request.urlopen(BASE + "/", timeout=1) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.2)
    raise RuntimeError("服务启动超时")


def http_post_form(fields: dict, files: dict | None = None) -> tuple[int, bytes, str]:
    boundary = "----e2e" + uuid.uuid4().hex
    lines = []
    for name, value in fields.items():
        lines.append(f"--{boundary}\r\n".encode())
        lines.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        lines.append(value.encode() + b"\r\n")
    for name, (filename, content) in (files or {}).items():
        lines.append(f"--{boundary}\r\n".encode())
        lines.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        )
        lines.append(b"Content-Type: audio/wav\r\n\r\n")
        lines.append(content + b"\r\n")
    lines.append(f"--{boundary}--\r\n".encode())
    body = b"".join(lines)
    req = urllib.request.Request(
        BASE + "/rename",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read(), resp.geturl()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.url
    except (http.client.RemoteDisconnected, ConnectionError, urllib.error.URLError):
        # 强退演练：进程在返回响应前 os._exit，连接被切断属于预期
        return 0, b"", ""


def http_get(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(BASE + path, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def unit_tests() -> dict:
    print("== 1. 解析器与改名纯字节单元测试 ==")
    sample_dir = os.path.join(APP_DIR, "samples")
    good = open(os.path.join(sample_dir, "good.wav"), "rb").read()
    info = parse_wav(good)
    listc = info.chunks[info.list_index]
    junkc = info.chunks[info.junk_index]
    datac = info.chunks[info.data_index]
    span = junkc.end - listc.start
    print(
        f"  good.wav: {len(good)}B, LIST@{listc.start}(size {listc.size}), "
        f"JUNK@{junkc.start}(size {junkc.size}), data(PCM)@{datac.start}, "
        f"LIST+JUNK 跨度 {span}"
    )
    check(info.inam_text == "ARCHIVE MASTER", "读回初始 INAM=ARCHIVE MASTER")
    check(span == 160, "LIST+JUNK 固定跨度为 160 字节")

    pcm_before = good[datac.data_start:datac.data_end]
    for title in ("NEWS", "X", "NIGHTLY NEWS 1976-11-04 EDITION", "A" * 80):
        out = rename_wav(good, title)
        r2 = parse_wav(out)
        d2 = r2.chunks[r2.data_index]
        check(len(out) == len(good), f"[{title[:20]}] 文件总长度不变")
        check(d2.start == datac.start, f"[{title[:20]}] PCM 起点偏移不变 ({datac.start})")
        check(
            out[d2.data_start:d2.data_end] == pcm_before,
            f"[{title[:20]}] PCM 字节逐字节相同",
        )
        check(r2.inam_text == title, f"[{title[:20]}] INAM 回读正确")
        check(
            out[:listc.start] == good[:listc.start],
            f"[{title[:20]}] LIST 之前字节（RIFF/fmt）未动",
        )
        check(
            out[junkc.end:] == good[junkc.end:],
            f"[{title[:20]}] JUNK 之后字节（data 头+PCM）未动",
        )

    # IART 等其他 INFO 元数据保留
    out = rename_wav(good, "RENAMED TAPE")
    check(b"IART" in out and b"ARCHIVE-OPS" in out, "非 INAM 的 INFO 元数据(IART)保留")
    check(out.count(b"ARCHIVE MASTER") == 0, "旧 INAM 文本已消失")

    # 动态求出该布局下最大可容纳的节目名长度，并验证边界两侧
    max_fit = 0
    for length in range(1, span):
        try:
            rename_wav(good, "A" * length)
            max_fit = length
        except WavError:
            pass
    check(max_fit > 0, f"动态求得最大可容纳节目名长度={max_fit}")
    out = rename_wav(good, "A" * max_fit)
    r2 = parse_wav(out)
    check(r2.inam_text == "A" * max_fit, "边界长度名字回读正确")
    try:
        rename_wav(good, "B" * (max_fit + 1))
        check(False, "超出预留的节目名应被拒收（预留不足）")
    except WavError as exc:
        check("预留" in str(exc) and exc.offset == junkc.start,
              f"超长名拒收并指到 JUNK 偏移 {junkc.start}")

    # 非 ASCII
    try:
        rename_wav(good, "新闻联播")
        check(False, "非 ASCII 节目名应被拒收")
    except WavError:
        check(True, "非 ASCII 节目名拒收")

    # 四份坏样带：错误类型与字节偏移
    expect = {
        "bad_magic.wav": (0, "魔数"),
        "subchunk_overrun.wav": (1004, "越界"),
        "truncated.wav": (944, "截断"),
    }
    for name, (want_off, keyword) in expect.items():
        raw = open(os.path.join(sample_dir, name), "rb").read()
        try:
            parse_wav(raw)
            check(False, f"{name} 应拒收")
        except WavError as exc:
            print(f"  {name} -> {exc}")
            check(exc.offset == want_off, f"{name} 报错偏移={exc.offset}（期望 {want_off}）")
            check(keyword in str(exc), f"{name} 错误原因含“{keyword}”")

    raw = open(os.path.join(sample_dir, "odd_no_pad.wav"), "rb").read()
    try:
        parse_wav(raw)
        check(False, "odd_no_pad.wav 应拒收")
    except WavError as exc:
        print(f"  odd_no_pad.wav -> {exc}")
        check(exc.offset is not None and "填充" in str(exc), "奇数块缺填充报错并给偏移")

    # 改名函数对坏输入绝不返回数据（调用方无东西可写）
    for name in expect:
        raw = open(os.path.join(sample_dir, name), "rb").read()
        try:
            rename_wav(raw, "WHATEVER")
            check(False, f"rename_wav({name}) 必须失败")
        except WavError:
            check(True, f"rename_wav 拒收 {name}，原件不会被写")
    return {"good": good, "span": span, "data_off": datac.start}


def start_server(data_dir: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["WAV_DATA_DIR"] = data_dir
    env["WAV_SAMPLE_SOURCE"] = os.path.join(APP_DIR, "samples")
    env["PORT"] = str(PORT)
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(APP_DIR, "app.py")],
        cwd=APP_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    wait_ready(proc)
    return proc


def http_tests(ctx: dict) -> None:
    print("== 2. HTTP 实测：改名回读 / 拒收 / 计数 ==")
    data_dir = os.path.join(ROOT, "tmp_e2e_data", uuid.uuid4().hex)
    lib = os.path.join(data_dir, "library")
    proc = start_server(data_dir)
    good = ctx["good"]
    try:
        status, body = http_get("/")
        check(status == 200 and b"PCM WAV" in body, "首页 200 且含样带列表")

        # 样带改名 → 302
        status, _, _ = http_post_form(
            {"source": "sample", "sample": "good.wav", "program_name": "HTTP RENAMED"}
        )
        check(status == 200, "样带改名请求完成（跟随 302 后 200）")
        state = json.load(open(os.path.join(data_dir, "state.json"), encoding="utf-8"))
        check(state["total_bytes_written"] == len(good), f"计数写入 {len(good)} 字节（含临时文件）")
        check(state["rename_count"] == 1, "改名次数=1")

        status, got = http_get("/download/good.wav")
        check(status == 200 and len(got) == len(good), "下载改名后文件，长度与原件一致")
        r = parse_wav(got)
        check(r.inam_text == "HTTP RENAMED", "下载文件 INAM 回读=HTTP RENAMED")
        check(
            r.chunks[r.data_index].start == ctx["data_off"],
            f"下载文件 PCM 起点仍为 {ctx['data_off']}",
        )
        check(got[r.chunks[r.data_index].data_start:] == good[ctx["data_off"] + 8:],
              "下载文件 PCM 字节与原件一致")

        # 再改一次，计数累加
        http_post_form({"source": "sample", "sample": "good.wav", "program_name": "SECOND NAME"})
        state = json.load(open(os.path.join(data_dir, "state.json"), encoding="utf-8"))
        check(state["total_bytes_written"] == 2 * len(good), "第二次改名后累计 2 倍文件字节")
        status, got = http_get("/download/good.wav")
        check(parse_wav(got).inam_text == "SECOND NAME", "第二次改名回读正确")

        # 坏魔数拒收，磁盘原件不动
        before = open(os.path.join(lib, "bad_magic.wav"), "rb").read()
        http_post_form({"source": "sample", "sample": "bad_magic.wav", "program_name": "X"})
        after = open(os.path.join(lib, "bad_magic.wav"), "rb").read()
        check(before == after, "坏魔数拒收后原件字节不变")
        state2 = json.load(open(os.path.join(data_dir, "state.json"), encoding="utf-8"))
        check(state2 == state, "拒收不增加写入计数")

        # 其余坏样带逐一拒收
        for name in ("subchunk_overrun.wav", "truncated.wav", "odd_no_pad.wav"):
            b0 = open(os.path.join(lib, name), "rb").read()
            http_post_form({"source": "sample", "sample": name, "program_name": "X"})
            check(open(os.path.join(lib, name), "rb").read() == b0, f"{name} 拒收且原件保留")

        # 上传路径：正常文件
        status, _, _ = http_post_form(
            {"source": "upload", "program_name": "UPLOADED TAPE"},
            {"wav_file": ("my_tape.wav", good)},
        )
        check(status == 200, "上传正常 WAV 请求完成")
        status, got = http_get("/download/my_tape.wav")
        check(status == 200 and parse_wav(got).inam_text == "UPLOADED TAPE", "上传改名文件可下载且 INAM 正确")

        # 上传坏文件：库中不应出现新文件
        bad = open(os.path.join(APP_DIR, "samples", "truncated.wav"), "rb").read()
        http_post_form(
            {"source": "upload", "program_name": "NOPE"},
            {"wav_file": ("broken.wav", bad)},
        )
        check(not os.path.exists(os.path.join(lib, "broken.wav")), "上传坏文件不落盘")

        # 非 ASCII 拒收
        http_post_form({"source": "sample", "sample": "good.wav", "program_name": "节目"})
        check(parse_wav(open(os.path.join(lib, "good.wav"), "rb").read()).inam_text
              == "SECOND NAME", "非 ASCII 名字拒收，文件保持上一次完整状态")

        # 临时文件平时不残留在库中
        leftovers = [n for n in os.listdir(lib) if n.startswith(".rename-tmp-")]
        check(not leftovers, "正常流程后无临时文件残留")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def crash_tests(ctx: dict) -> None:
    print("== 3. 强退一致性实测（真杀进程 + 挂原卷重启）==")
    data_dir = os.path.join(ROOT, "tmp_e2e_data", uuid.uuid4().hex)
    lib = os.path.join(data_dir, "library")
    good = ctx["good"]
    proc = start_server(data_dir)
    try:
        original = open(os.path.join(lib, "good.wav"), "rb").read()
        # 触发“临时文件已写盘、替换前强退”
        http_post_form(
            {
                "source": "sample",
                "sample": "good.wav",
                "program_name": "CRASH PENDING TITLE",
                "crash_before_replace": "1",
            }
        )
        deadline = time.time() + 8
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.1)
        check(proc.poll() == 2, f"服务按预期强退（exit={proc.poll()}）")

        # 重启前：原文件仍是改名前内容；临时文件存在且内容完整
        on_disk = open(os.path.join(lib, "good.wav"), "rb").read()
        check(on_disk == original, "强退后原文件名仍指向完整的改名前文件")
        tmps = [n for n in os.listdir(lib) if n.startswith(".rename-tmp-")]
        check(len(tmps) == 1, "强退后临时文件留在数据卷上")
        if tmps:
            tmp_bytes = open(os.path.join(lib, tmps[0]), "rb").read()
            check(len(tmp_bytes) == len(good), "临时文件长度完整")
            check(parse_wav(tmp_bytes).inam_text == "CRASH PENDING TITLE",
                  "临时文件本身是完整的改名后文件")
        state_path = os.path.join(data_dir, "state.json")
        state = json.load(open(state_path, encoding="utf-8")) if os.path.exists(state_path) else {"rename_count": 0, "total_bytes_written": 0}
        check(state["rename_count"] == 0, "强退未计入成功改名计数")
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)

    # 挂原卷重启（同一 data_dir）
    proc2 = start_server(data_dir)
    try:
        leftovers = [n for n in os.listdir(lib) if n.startswith(".rename-tmp-")]
        check(not leftovers, "重启后未完成临时文件被清理")
        status, got = http_get("/download/good.wav")
        check(status == 200 and got == original, "重启后下载只能得到完整的改名前文件")

        # 恢复后再做一次正常改名，应得到完整改名后文件
        http_post_form(
            {"source": "sample", "sample": "good.wav", "program_name": "AFTER RECOVERY"}
        )
        status, got = http_get("/download/good.wav")
        check(status == 200 and parse_wav(got).inam_text == "AFTER RECOVERY",
              "恢复后改名成功，下载得到完整改名后文件")
        check(len(got) == len(good)
              and got[ctx["data_off"] + 8:] == good[ctx["data_off"] + 8:],
              "恢复改名后 PCM 起点与字节仍不变")
        state = json.load(open(os.path.join(data_dir, "state.json"), encoding="utf-8"))
        check(state["rename_count"] == 1 and state["total_bytes_written"] == len(good),
              "重启后计数从持久化状态继续，只计成功改名")
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)


def main() -> int:
    ctx = unit_tests()
    http_tests(ctx)
    crash_tests(ctx)
    print(f"\n通过 {PASS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        for f in FAILURES:
            print("  FAIL:", f)
        return 1
    print("全部实测通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
