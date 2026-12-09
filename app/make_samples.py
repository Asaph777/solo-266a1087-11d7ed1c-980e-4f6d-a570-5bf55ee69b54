"""生成内置样带（纯标准库手工拼 RIFF 字节）。

样带清单：
  good.wav              正常 PCM WAV，含 fmt/LIST(INFO: IART+INAM)/JUNK/data
  bad_magic.wav         起始魔数不是 RIFF
  subchunk_overrun.wav  fmt 块声明长度越过 RIFF 边界（子块越界）
  truncated.wav         RIFF 尺寸仍声明原长度，但文件尾部被截掉若干字节
  odd_no_pad.wav        末尾奇数长度 data 块缺少填充字节（额外边界样带）
"""

from __future__ import annotations

import math
import os
import sys

# 允许以 `python -I make_samples.py <目录>` 方式从任意路径调用
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wavfile import DATA_ID, FMT_ID, INFO_ID, INAM_ID, JUNK_ID, LIST_ID  # noqa: E402

SAMPLE_RATE = 8000
FRAMES = 400  # 16-bit 单声道 → 800 字节 PCM
JUNK_SIZE = 96  # JUNK 数据区固定 96 字节，用于吸收改名差额


def _chunk(cid: bytes, body: bytes) -> bytes:
    out = cid + len(body).to_bytes(4, "little") + body
    if len(body) & 1:
        out += b"\x00"
    return out


def _info_subchunk(cid: bytes, text: bytes) -> bytes:
    body = text + b"\x00"
    if len(body) & 1:
        body += b"\x00"
    return cid + len(body).to_bytes(4, "little") + body


def _pcm_bytes() -> bytes:
    pcm = bytearray()
    for i in range(FRAMES):
        sample = int(16000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE))
        pcm += sample.to_bytes(2, "little", signed=True)
    return bytes(pcm)


def build_good() -> bytes:
    fmt_body = (
        (1).to_bytes(2, "little")          # WAVE_FORMAT_PCM
        + (1).to_bytes(2, "little")        # 单声道
        + SAMPLE_RATE.to_bytes(4, "little")
        + (SAMPLE_RATE * 2).to_bytes(4, "little")  # 每秒字节数
        + (2).to_bytes(2, "little")        # 块对齐
        + (16).to_bytes(2, "little")       # 位深
    )
    list_body = (
        INFO_ID
        + _info_subchunk(b"IART", b"ARCHIVE-OPS")
        + _info_subchunk(INAM_ID, b"ARCHIVE MASTER")
    )
    pcm = _pcm_bytes()
    body = (
        _chunk(FMT_ID, fmt_body)
        + _chunk(LIST_ID, list_body)
        + _chunk(JUNK_ID, b"\x00" * JUNK_SIZE)
        + _chunk(DATA_ID, pcm)
    )
    # RIFF 尺寸 = 4 字节 "WAVE" 表单类型 + 后续全部块字节
    return b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WAVE" + body


def build_bad_magic(good: bytes) -> bytes:
    # 仅破坏首 4 字节魔数，其余字节保持不动，错误偏移必须是 0
    return b"RIFX" + good[4:]


def build_subchunk_overrun(good: bytes) -> bytes:
    # 把 fmt 块的 size 字段改到越过 RIFF 边界，错误偏移应落在 RIFF 边界
    fmt_size_off = 12 + 4
    declared = (len(good) - 8) - (fmt_size_off + 4) + 4096
    return (
        good[:fmt_size_off]
        + declared.to_bytes(4, "little")
        + good[fmt_size_off + 4:]
    )


def build_truncated(good: bytes) -> bytes:
    # RIFF 尺寸字段保持原值，仅物理截掉尾部 60 字节 → 尾部截断
    return good[:-60]


def build_odd_no_pad(good: bytes) -> bytes:
    # data 改成奇数长度（799）且不补填充字节；RIFF 尺寸与物理长度保持一致，
    # 因此块本身不越界、文件也不截断，精确触发“奇数长度块缺少填充”。
    data_pos = good.rfind(DATA_ID)
    data_size_off = data_pos + 4
    new_size = 799  # 奇数
    head = good[:data_size_off] + new_size.to_bytes(4, "little")
    pcm = good[data_size_off + 4:data_size_off + 4 + new_size]
    body = head[12:] + pcm  # WAVE 之后各块头（含新 data 尺寸）+ 截断后的 PCM
    return b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WAVE" + body


def main(target_dir: str) -> None:
    os.makedirs(target_dir, exist_ok=True)
    good = build_good()
    builders = {
        "good.wav": lambda: good,
        "bad_magic.wav": lambda: build_bad_magic(good),
        "subchunk_overrun.wav": lambda: build_subchunk_overrun(good),
        "truncated.wav": lambda: build_truncated(good),
        "odd_no_pad.wav": lambda: build_odd_no_pad(good),
    }
    for name, fn in builders.items():
        path = os.path.join(target_dir, name)
        with open(path, "wb") as fh:
            fh.write(fn())
        print(f"wrote {path} ({os.path.getsize(path)} bytes)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
