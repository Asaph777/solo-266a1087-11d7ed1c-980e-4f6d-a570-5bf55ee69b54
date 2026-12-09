"""档案室 PCM WAV 改名服务：RIFF/WAVE 手工解析与受限改写。

约束（对应档案室旧索引按原字节位置取音轨的要求）：

* 手工按字节读写 RIFF 块，不依赖任何第三方 WAV 库。
* 只重写 LIST/INFO 里的 INAM 子块（**原位替换，保持全部子块的原始顺序**），
  以及紧随 LIST 的 JUNK 块；LIST+JUNK 的合计字节跨度（含填充）保持不变，
  因此 data(PCM) 块起点及其全部 PCM 字节都不移动，文件总长度也不变。
* 解析必须走完整份文件：即使 INAM 已在前面读到，INAM 之后的大量短备注
  （INFO 子块或顶层 NOTE 等块）越界/缺填充时同样抛 :class:`WavError`，
  ``offset`` 是检测到问题的字节偏移。
* 面向“短音轨 + 大量等长短备注”的规模场景，HTTP 改名路径使用
  :func:`scan_stream` / :func:`plan_rename` / :func:`write_rename` /
  :func:`verify_rename` 的流式实现：逐块、定长缓冲复制，工作内存不随备注
  条数增长；全程只产出一个与成品等大的临时文件。
* 任何校验失败都抛 :class:`WavError`；调用方在原子替换前不得改动原件。

``parse_wav(bytes)`` 与 ``rename_wav(bytes, str)`` 保留为全字节 API
（供单元测试与回读校验使用），其改名实现与流式核心共用同一套布局核算
与原位改写规则。
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass

RIFF_ID = b"RIFF"
WAVE_ID = b"WAVE"
LIST_ID = b"LIST"
INFO_ID = b"INFO"
JUNK_ID = b"JUNK"
INAM_ID = b"INAM"
FMT_ID = b"fmt "
DATA_ID = b"data"
HEADER_LEN = 8
WAVE_FORMAT_PCM = 1

# 流式复制/清零的定长缓冲：与备注条数、文件总大小无关。
COPY_BUFFER_SIZE = 1 << 16


class WavError(Exception):
    """结构/内容不合规时抛出，offset 为出错字节偏移（无法定位时为 None）。"""

    def __init__(self, message: str, offset: int | None = None):
        super().__init__(message)
        self.offset = offset

    def __str__(self) -> str:
        if self.offset is None:
            return super().__str__()
        return f"{super().__str__()}（字节偏移 {self.offset}）"


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 2], "little")


def _u32(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 4], "little")


@dataclass
class Chunk:
    id: bytes          # 4 字节块标识
    start: int         # 块标识首字节在文件中的偏移
    size: int          # 块头声明的数据长度
    pad: int           # 奇数长度时的 1 字节填充（0 或 1）

    @property
    def data_start(self) -> int:
        return self.start + HEADER_LEN

    @property
    def data_end(self) -> int:
        return self.start + HEADER_LEN + self.size

    @property
    def end(self) -> int:
        """整块（含填充）之后的第一个字节偏移。"""
        return self.data_end + self.pad


@dataclass
class WavInfo:
    riff_size: int
    riff_end: int
    chunks: list[Chunk]
    list_index: int
    junk_index: int
    data_index: int
    inam_text: str


def _iter_info_subchunks(buf: bytes, list_chunk: Chunk):
    """遍历 LIST/INFO 内部子块，严格检查越界与奇数填充。

    生成器在每个子块校验通过后才 yield；调用方必须把它消费完，才能保证
    INAM 之后的尾部备注也被校验。
    """
    body_start = list_chunk.data_start + 4  # 跳过 4 字节 "INFO" 表单类型
    body_end = list_chunk.data_end
    pos = body_start
    while pos < body_end:
        if pos + HEADER_LEN > body_end:
            raise WavError(
                f"LIST/INFO 内部子块头在偏移 {pos} 处超出 LIST 数据边界 {body_end}",
                offset=body_end,
            )
        sub_id = bytes(buf[pos:pos + 4])
        sub_size = _u32(buf, pos + 4)
        data_start = pos + HEADER_LEN
        data_end = data_start + sub_size
        if data_end > body_end:
            raise WavError(
                f"INFO 子块 {sub_id!r} 声明 {sub_size} 字节，越过 LIST 数据边界 {body_end}",
                offset=body_end,
            )
        pad = sub_size & 1
        if pad and data_end >= body_end:
            raise WavError(
                f"奇数长度 INFO 子块 {sub_id!r}（{sub_size} 字节）缺少填充字节，"
                f"应在偏移 {data_end} 处补一个 0x00",
                offset=data_end,
            )
        yield sub_id, sub_size, pos, data_end, pad
        pos = data_end + pad


def _scan_info_bytes(buf: bytes, list_chunk: Chunk) -> str:
    """完整遍历 LIST/INFO 全部子块并返回首个 INAM 的文本。

    关键：不能在读到 INAM 后提前返回——INAM 之后可能还有大量短备注，
    它们的越界/缺填充必须在拒收前同样被发现并报出偏移。
    """
    inam_text: str | None = None
    for sub_id, _size, start, data_end, _pad in _iter_info_subchunks(buf, list_chunk):
        if sub_id == INAM_ID and inam_text is None:
            raw = bytes(buf[start + HEADER_LEN:data_end])
            inam_text = raw.rstrip(b"\x00").decode("ascii", errors="replace")
    if inam_text is None:
        raise WavError("LIST/INFO 中没有 INAM 子块，无法改名", offset=list_chunk.start)
    return inam_text


def parse_wav(buf: bytes) -> WavInfo:
    """完整校验一份 RIFF WAVE，返回块布局；不合规抛 WavError（带字节偏移）。"""
    n = len(buf)
    if n < 12:
        raise WavError(
            f"文件过短：RIFF 头至少需要 12 字节，实际只有 {n} 字节", offset=n
        )
    if buf[0:4] != RIFF_ID:
        raise WavError(
            f"坏魔数：起始 4 字节应为 b'RIFF'，实际为 {bytes(buf[0:4])!r}", offset=0
        )
    riff_size = _u32(buf, 4)
    if buf[8:12] != WAVE_ID:
        raise WavError(
            f"坏魔数：RIFF 表单类型应为 b'WAVE'，实际为 {bytes(buf[8:12])!r}",
            offset=8,
        )

    riff_end = 8 + riff_size  # RIFF 尺寸字段不含自身 8 字节头
    if riff_end > n:
        raise WavError(
            f"尾部截断：RIFF 头声明整体结束于偏移 {riff_end}，文件实际只有 {n} 字节，"
            f"首个缺失字节在偏移 {n}",
            offset=n,
        )

    chunks: list[Chunk] = []
    pos = 12
    while pos < riff_end:
        if pos + HEADER_LEN > riff_end:
            raise WavError(
                f"子块越界：偏移 {pos} 处的子块头（8 字节）超出 RIFF 边界 {riff_end}",
                offset=riff_end,
            )
        chunk_id = bytes(buf[pos:pos + 4])
        chunk_size = _u32(buf, pos + 4)
        data_start = pos + HEADER_LEN
        data_end = data_start + chunk_size
        if data_end > riff_end:
            raise WavError(
                f"子块越界：偏移 {pos} 处的 {chunk_id!r} 块声明 {chunk_size} 字节，"
                f"数据应结束于偏移 {data_end}，越过 RIFF 边界 {riff_end}，"
                f"首个越界字节偏移 {riff_end}",
                offset=riff_end,
            )
        pad = chunk_size & 1
        if pad and data_end >= riff_end:
            raise WavError(
                f"奇数长度块 {chunk_id!r}（{chunk_size} 字节）缺少填充字节，"
                f"应在偏移 {data_end} 处补一个 0x00",
                offset=data_end,
            )
        chunks.append(Chunk(chunk_id, pos, chunk_size, pad))
        pos = data_end + pad

    ids = [c.id for c in chunks]

    if FMT_ID not in ids:
        raise WavError("缺少 fmt 块，不是合法 WAVE 文件", offset=riff_end)
    fmt = chunks[ids.index(FMT_ID)]
    if fmt.size < 16:
        raise WavError("fmt 块长度不足 16 字节", offset=fmt.data_start)
    format_tag = _u16(buf, fmt.data_start) & 0xFFFF
    if format_tag != WAVE_FORMAT_PCM:
        raise WavError(
            f"fmt 格式码为 {format_tag}，不是 PCM(1)；本工具只处理 PCM WAV",
            offset=fmt.data_start,
        )

    if DATA_ID not in ids:
        raise WavError("缺少 data(PCM) 块", offset=riff_end)
    data_index = ids.index(DATA_ID)

    if LIST_ID not in ids:
        raise WavError("缺少 LIST/INFO 块，无处写入 INAM 节目名", offset=riff_end)
    list_index = ids.index(LIST_ID)
    list_chunk = chunks[list_index]
    if bytes(buf[list_chunk.data_start:list_chunk.data_start + 4]) != INFO_ID:
        raise WavError(
            "LIST 块表单类型不是 INFO", offset=list_chunk.data_start
        )

    if list_index + 1 >= len(chunks) or chunks[list_index + 1].id != JUNK_ID:
        at = chunks[list_index + 1].start if list_index + 1 < len(chunks) else riff_end
        raise WavError(
            "LIST 后没有紧跟 JUNK 预留块，无法在不移动 PCM 起点的前提下改名",
            offset=at,
        )
    junk_index = list_index + 1

    # 完整遍历 INFO（含 INAM 之后的全部尾部备注），任何越界都在此抛出。
    inam_text = _scan_info_bytes(buf, list_chunk)
    return WavInfo(
        riff_size=riff_size,
        riff_end=riff_end,
        chunks=chunks,
        list_index=list_index,
        junk_index=junk_index,
        data_index=data_index,
        inam_text=inam_text,
    )


# ---------------------------------------------------------------------------
# 流式核心：面向大量短备注，工作内存与备注条数无关
# ---------------------------------------------------------------------------

@dataclass
class Layout:
    """一次流式扫描得到的全部地标偏移（均为源文件内绝对偏移）。"""

    size: int
    riff_size: int
    riff_end: int
    format_tag: int

    fmt_start: int
    fmt_size: int
    fmt_data_start: int

    list_start: int
    list_size: int
    list_data_start: int
    list_data_end: int
    list_pad: int
    list_end: int
    info_sub_start: int
    other_info_span: int  # INFO 内除首个 INAM 外所有子块的磁盘跨度合计

    inam_pos: int
    inam_size: int
    inam_data_start: int
    inam_data_end: int
    inam_pad: int
    inam_end: int
    inam_text: str

    junk_start: int
    junk_size: int
    junk_data_start: int
    junk_end: int

    data_start: int
    data_size: int
    data_data_start: int
    data_data_end: int
    data_end: int

    span: int  # LIST 起点到 JUNK 整块结束的固定跨度


@dataclass
class RenamePlan:
    payload: bytes        # 新 INAM 声明数据（含结尾 NUL 与偶对齐 NUL）
    new_list_size: int    # 新 LIST 数据区长度（偶数）
    new_list_len: int     # 新 LIST 整块长度（含 8 字节头，无块级填充）
    new_junk_size: int    # 新 JUNK 数据区长度（偶数）
    new_junk_len: int     # 新 JUNK 整块长度（含 8 字节头）
    output_size: int      # 改写后文件总长度（与源文件相同）


def _read_exact(fh, n: int) -> bytes:
    """从可定位二进制流中精确读取 n 字节（头部/短文本用，n 均很小）。"""
    parts: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = fh.read(remaining)
        if not chunk:
            break
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def _copy_range(src, dst, start: int, end: int, bufsize: int = COPY_BUFFER_SIZE) -> None:
    """把源 [start, end) 区间以定长缓冲原样拷贝到 dst。"""
    if end < start:
        raise WavError(f"内部断言失败：拷贝区间颠倒 [{start}, {end})", offset=start)
    src.seek(start)
    remaining = end - start
    while remaining > 0:
        block = src.read(min(bufsize, remaining))
        if not block:
            raise WavError(
                f"源文件在偏移 {start + (end - start - remaining)} 处意外结束",
                offset=end,
            )
        dst.write(block)
        remaining -= len(block)


def _compare_ranges(a, b, start: int, end: int, bufsize: int = COPY_BUFFER_SIZE) -> None:
    """分块比较两个流的 [start, end) 区间，不一致抛 WavError。"""
    a.seek(start)
    b.seek(start)
    remaining = end - start
    while remaining > 0:
        na = min(bufsize, remaining)
        ba = a.read(na)
        bb = b.read(na)
        if ba != bb:
            bad_at = start + (end - start - remaining)
            raise WavError(f"自检失败：偏移 {bad_at} 起的字节与原件不一致", offset=bad_at)
        if len(ba) < na or len(bb) < na:
            raise WavError(f"自检失败：区间 [{start}, {end}) 读取不完整", offset=end)
        remaining -= len(ba)


def _write_zeros(dst, count: int, bufsize: int = COPY_BUFFER_SIZE) -> None:
    zero_block = b"\x00" * bufsize
    remaining = count
    while remaining > 0:
        block = zero_block[: min(bufsize, remaining)]
        dst.write(block)
        remaining -= len(block)


def scan_stream(fh) -> Layout:
    """流式完整校验一份 WAV 并提取改名所需地标。

    只读取块头与 INAM 短文本，不把备注内容/整份文件读入内存；
    对任意流（真实文件、BytesIO、SpooledTemporaryFile）均要求 seek/tell/read。
    """
    fh.seek(0, os.SEEK_END)
    n = fh.tell()
    fh.seek(0)

    if n < 12:
        raise WavError(
            f"文件过短：RIFF 头至少需要 12 字节，实际只有 {n} 字节", offset=n
        )
    head = _read_exact(fh, 12)
    if len(head) < 12:
        raise WavError(f"文件过短：RIFF 头读取不完整，实际只有 {n} 字节", offset=n)
    if head[0:4] != RIFF_ID:
        raise WavError(
            f"坏魔数：起始 4 字节应为 b'RIFF'，实际为 {head[0:4]!r}", offset=0
        )
    riff_size = _u32(head, 4)
    if head[8:12] != WAVE_ID:
        raise WavError(
            f"坏魔数：RIFF 表单类型应为 b'WAVE'，实际为 {head[8:12]!r}", offset=8
        )

    riff_end = 8 + riff_size
    if riff_end > n:
        raise WavError(
            f"尾部截断：RIFF 头声明整体结束于偏移 {riff_end}，文件实际只有 {n} 字节，"
            f"首个缺失字节在偏移 {n}",
            offset=n,
        )

    # 地标先置空，第一遍顺序扫描顶层块（结构校验与 parse_wav 同口径）。
    fmt_start = fmt_size = fmt_data_start = -1
    format_tag = WAVE_FORMAT_PCM
    list_start = list_size = list_data_start = list_data_end = list_pad = list_end = -1
    junk_start = junk_size = junk_data_start = junk_end = -1
    data_start = data_size = data_data_start = data_data_end = data_end = -1
    pending_list = False

    pos = 12
    while pos < riff_end:
        if pos + HEADER_LEN > riff_end:
            raise WavError(
                f"子块越界：偏移 {pos} 处的子块头（8 字节）超出 RIFF 边界 {riff_end}",
                offset=riff_end,
            )
        fh.seek(pos)
        hdr = _read_exact(fh, HEADER_LEN)
        if len(hdr) < HEADER_LEN:
            raise WavError(
                f"子块越界：偏移 {pos} 处的子块头读取不完整", offset=riff_end
            )
        chunk_id = hdr[:4]
        chunk_size = _u32(hdr, 4)
        data_start_pos = pos + HEADER_LEN
        data_end_pos = data_start_pos + chunk_size
        if data_end_pos > riff_end:
            raise WavError(
                f"子块越界：偏移 {pos} 处的 {chunk_id!r} 块声明 {chunk_size} 字节，"
                f"数据应结束于偏移 {data_end_pos}，越过 RIFF 边界 {riff_end}，"
                f"首个越界字节偏移 {riff_end}",
                offset=riff_end,
            )
        pad = chunk_size & 1
        if pad and data_end_pos >= riff_end:
            raise WavError(
                f"奇数长度块 {chunk_id!r}（{chunk_size} 字节）缺少填充字节，"
                f"应在偏移 {data_end_pos} 处补一个 0x00",
                offset=data_end_pos,
            )

        if chunk_id == FMT_ID and fmt_start == -1:
            fmt_start = pos
            fmt_size = chunk_size
            fmt_data_start = data_start_pos
            if chunk_size >= 2:
                fh.seek(data_start_pos)
                format_tag = _u16(_read_exact(fh, 2), 0) & 0xFFFF
        elif chunk_id == DATA_ID and data_start == -1:
            data_start = pos
            data_size = chunk_size
            data_data_start = data_start_pos
            data_data_end = data_end_pos
            data_end = data_end_pos + pad
        elif chunk_id == LIST_ID and list_start == -1:
            list_start = pos
            list_size = chunk_size
            list_data_start = data_start_pos
            list_data_end = data_end_pos
            list_pad = pad
            list_end = data_end_pos + pad
            pending_list = True
        elif pending_list:
            # LIST 的紧邻下一个顶层块必须是 JUNK（与 parse_wav 的索引判定一致）。
            if chunk_id != JUNK_ID:
                raise WavError(
                    "LIST 后没有紧跟 JUNK 预留块，无法在不移动 PCM 起点的前提下改名",
                    offset=pos,
                )
            junk_start = pos
            junk_size = chunk_size
            junk_data_start = data_start_pos
            junk_end = data_end_pos + pad
            pending_list = False

        pos = data_end_pos + pad

    if pending_list:
        raise WavError(
            "LIST 后没有紧跟 JUNK 预留块，无法在不移动 PCM 起点的前提下改名",
            offset=riff_end,
        )

    # 与 parse_wav 相同的地标齐备性 / PCM 校验顺序。
    if fmt_start == -1:
        raise WavError("缺少 fmt 块，不是合法 WAVE 文件", offset=riff_end)
    if fmt_size < 16:
        raise WavError("fmt 块长度不足 16 字节", offset=fmt_data_start)
    if format_tag != WAVE_FORMAT_PCM:
        raise WavError(
            f"fmt 格式码为 {format_tag}，不是 PCM(1)；本工具只处理 PCM WAV",
            offset=fmt_data_start,
        )
    if data_start == -1:
        raise WavError("缺少 data(PCM) 块", offset=riff_end)
    if list_start == -1:
        raise WavError("缺少 LIST/INFO 块，无处写入 INAM 节目名", offset=riff_end)

    fh.seek(list_data_start)
    form = _read_exact(fh, 4)
    if form != INFO_ID:
        raise WavError("LIST 块表单类型不是 INFO", offset=list_data_start)

    if junk_start == -1:
        raise WavError(
            "LIST 后没有紧跟 JUNK 预留块，无法在不移动 PCM 起点的前提下改名",
            offset=list_end,
        )

    # 第二遍：完整遍历 LIST/INFO 全部子块（重点是 INAM 之后的尾部备注），
    # 累计其它子块跨度并定位首个 INAM；不复制备注内容。
    info_sub_start = list_data_start + 4
    body_end = list_data_end
    sub_pos = info_sub_start
    other_info_span = 0
    inam_pos = inam_size = inam_data_start = inam_data_end = inam_pad = inam_end = -1
    inam_text = ""

    while sub_pos < body_end:
        if sub_pos + HEADER_LEN > body_end:
            raise WavError(
                f"LIST/INFO 内部子块头在偏移 {sub_pos} 处超出 LIST 数据边界 {body_end}",
                offset=body_end,
            )
        fh.seek(sub_pos)
        sub_hdr = _read_exact(fh, HEADER_LEN)
        if len(sub_hdr) < HEADER_LEN:
            raise WavError(
                f"LIST/INFO 内部子块头在偏移 {sub_pos} 处读取不完整", offset=body_end
            )
        sub_id = sub_hdr[:4]
        sub_size = _u32(sub_hdr, 4)
        sub_data_start = sub_pos + HEADER_LEN
        sub_data_end = sub_data_start + sub_size
        if sub_data_end > body_end:
            raise WavError(
                f"INFO 子块 {sub_id!r} 声明 {sub_size} 字节，越过 LIST 数据边界 {body_end}",
                offset=body_end,
            )
        sub_pad = sub_size & 1
        if sub_pad and sub_data_end >= body_end:
            raise WavError(
                f"奇数长度 INFO 子块 {sub_id!r}（{sub_size} 字节）缺少填充字节，"
                f"应在偏移 {sub_data_end} 处补一个 0x00",
                offset=sub_data_end,
            )
        sub_end = sub_data_end + sub_pad

        if sub_id == INAM_ID and inam_pos == -1:
            inam_pos = sub_pos
            inam_size = sub_size
            inam_data_start = sub_data_start
            inam_data_end = sub_data_end
            inam_pad = sub_pad
            inam_end = sub_end
            fh.seek(sub_data_start)
            raw_inam = _read_exact(fh, sub_size)
            inam_text = raw_inam.rstrip(b"\x00").decode("ascii", errors="replace")
        else:
            other_info_span += HEADER_LEN + sub_size + sub_pad

        sub_pos = sub_end

    if inam_pos == -1:
        raise WavError("LIST/INFO 中没有 INAM 子块，无法改名", offset=list_start)

    span = junk_end - list_start
    return Layout(
        size=n,
        riff_size=riff_size,
        riff_end=riff_end,
        format_tag=format_tag,
        fmt_start=fmt_start,
        fmt_size=fmt_size,
        fmt_data_start=fmt_data_start,
        list_start=list_start,
        list_size=list_size,
        list_data_start=list_data_start,
        list_data_end=list_data_end,
        list_pad=list_pad,
        list_end=list_end,
        info_sub_start=info_sub_start,
        other_info_span=other_info_span,
        inam_pos=inam_pos,
        inam_size=inam_size,
        inam_data_start=inam_data_start,
        inam_data_end=inam_data_end,
        inam_pad=inam_pad,
        inam_end=inam_end,
        inam_text=inam_text,
        junk_start=junk_start,
        junk_size=junk_size,
        junk_data_start=junk_data_start,
        junk_end=junk_end,
        data_start=data_start,
        data_size=data_size,
        data_data_start=data_data_start,
        data_data_end=data_data_end,
        data_end=data_end,
        span=span,
    )


def plan_rename(layout: Layout, new_name: str) -> RenamePlan:
    """按固定 LIST+JUNK 跨度核算新布局；预留不足在此拒收（不产生任何写盘）。

    新 INAM 以 NUL 结尾，并把声明数据补齐到偶数长度（对齐 NUL 计入 INAM
    自身 size，与既有样带/旧实现的编码完全一致）。LIST 内除 INAM 外的子块
    磁盘跨度合计 ``other_info_span`` 原样保留，因此新 LIST 尺寸只取决于
    新名字长度；差额全部由 JUNK 吸收。
    """
    if not isinstance(new_name, str) or not new_name:
        raise WavError("节目名不能为空")
    try:
        name_bytes = new_name.encode("ascii")
    except UnicodeEncodeError:
        raise WavError("节目名必须全部为 ASCII 字符（0x20-0x7E）")

    payload = name_bytes + b"\x00"
    if len(payload) & 1:
        payload += b"\x00"  # 保证 INAM 声明数据为偶数，无需块级填充

    new_inam_len = HEADER_LEN + len(payload)
    new_list_size = len(INFO_ID) + layout.other_info_span + new_inam_len
    if new_list_size & 1:
        # 4(INFO) 与每个子块磁盘跨度都是偶数，数学上不会发生；留作防御。
        raise WavError(
            "LIST 块奇偶长度无法对齐，不能保持 RIFF 块布局",
            offset=layout.list_start,
        )

    new_list_len = HEADER_LEN + new_list_size  # new_list_size 为偶数，无块级填充
    new_junk_len = layout.span - new_list_len  # 含 JUNK 自身 8 字节头
    if new_junk_len < HEADER_LEN:
        raise WavError(
            f"预留空间不足：新节目名使 LIST 块需要 {new_list_len} 字节，"
            f"而 LIST+JUNK 固定跨度只有 {layout.span} 字节，连 JUNK 头都放不下",
            offset=layout.junk_start,
        )
    new_junk_size = new_junk_len - HEADER_LEN
    if new_junk_size & 1:
        raise WavError(
            "JUNK 块奇偶长度无法对齐，不能保持 RIFF 块布局",
            offset=layout.junk_start,
        )

    return RenamePlan(
        payload=payload,
        new_list_size=new_list_size,
        new_list_len=new_list_len,
        new_junk_size=new_junk_size,
        new_junk_len=new_junk_len,
        output_size=layout.size,
    )


def write_rename(src, dst, layout: Layout, plan: RenamePlan,
                 bufsize: int = COPY_BUFFER_SIZE) -> None:
    """把源 WAV 流式改写写入 ``dst``。

    布局（顺序保持）：
      1. 原样拷贝 ``[0, list_start)``（RIFF/fmt 等 LIST 之前的字节）；
      2. 写新 LIST 头 + ``INFO``；
      3. 按源顺序遍历 INFO 子块：INAM 原位替换为新编码，其余子块逐字节
         定长拷贝（大量备注只过缓冲、不驻留内存）；
      4. 写尺寸调整后的新 JUNK（零填充分块写出）；
      5. 原样拷贝 ``[junk_end, size)``（data/PCM 及尾部所有备注块）。
    LIST+JUNK 总跨度与源相同，故 JUNK 之后所有偏移不变、文件总长不变。
    """
    # 1) LIST 之前的全部字节（RIFF 头中的 riff_size 仍正确：总长不变）
    _copy_range(src, dst, 0, layout.list_start, bufsize)

    # 2) 新 LIST 头与 INFO 表单类型
    dst.write(LIST_ID)
    dst.write(plan.new_list_size.to_bytes(4, "little"))
    dst.write(INFO_ID)

    # 3) 顺序重放 INFO 子块，INAM 原位替换，其它子块原样拷贝
    sub_pos = layout.info_sub_start
    body_end = layout.list_data_end
    while sub_pos < body_end:
        src.seek(sub_pos)
        sub_hdr = _read_exact(src, HEADER_LEN)
        sub_id = sub_hdr[:4]
        sub_size = _u32(sub_hdr, 4)
        sub_data_end = sub_pos + HEADER_LEN + sub_size
        sub_end = sub_data_end + (sub_size & 1)

        if sub_pos == layout.inam_pos:
            dst.write(INAM_ID)
            dst.write(len(plan.payload).to_bytes(4, "little"))
            dst.write(plan.payload)
        else:
            _copy_range(src, dst, sub_pos, sub_end, bufsize)

        sub_pos = sub_end

    # 4) 吸收差额后的 JUNK（内容本就是预留零字节）
    dst.write(JUNK_ID)
    dst.write(plan.new_junk_size.to_bytes(4, "little"))
    _write_zeros(dst, plan.new_junk_size, bufsize)

    # 5) JUNK 之后的全部字节（data 头 + PCM + 尾部顶层备注）逐字节保留
    _copy_range(src, dst, layout.junk_end, layout.size, bufsize)


def verify_rename(src, dst, layout: Layout, plan: RenamePlan,
                  expect_name: str | None = None,
                  bufsize: int = COPY_BUFFER_SIZE) -> Layout:
    """对写出的成品做流式回读自检，返回成品 Layout；不一致抛 WavError。"""
    dst.seek(0)
    out = scan_stream(dst)

    if out.size != layout.size:
        raise WavError("内部断言失败：文件总长度发生变化")
    if out.span != layout.span:
        raise WavError("内部断言失败：LIST+JUNK 跨度发生变化")
    if out.data_start != layout.data_start:
        raise WavError("内部断言失败：PCM data 块起点发生移动")
    if expect_name is not None and out.inam_text != expect_name:
        raise WavError(
            f"内部断言失败：新 INAM 回读为 {out.inam_text!r}，期望 {expect_name!r}"
        )

    # LIST 之前、JUNK 之后的区域必须逐字节相同（覆盖 RIFF/fmt、data 头、
    # 全部 PCM 字节以及尾部顶层备注）。
    _compare_ranges(src, dst, 0, layout.list_start, bufsize)
    _compare_ranges(src, dst, layout.junk_end, layout.size, bufsize)
    # PCM 数据区单独再比一次，错误信息更明确。
    _compare_ranges(
        src, dst, layout.data_data_start, layout.data_data_end, bufsize
    )
    return out


def rename_wav_stream(src, dst, new_name: str,
                      bufsize: int = COPY_BUFFER_SIZE) -> int:
    """路径到路径的流式改名：扫描 → 规划 → 改写 → 自检，返回成品字节数。

    调用方负责 ``dst`` 的临时文件生命周期与原子替换；本函数只写 ``dst``。
    """
    with open(src, "rb") as src_fh:
        layout = scan_stream(src_fh)
        plan = plan_rename(layout, new_name)
        with open(dst, "wb") as dst_fh:
            write_rename(src_fh, dst_fh, layout, plan, bufsize)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        # 写句柄是只写的，自检需另开只读句柄回读成品。
        with open(dst, "rb") as dst_read_fh:
            verify_rename(src_fh, dst_read_fh, layout, plan,
                          expect_name=new_name, bufsize=bufsize)
    return plan.output_size


def rename_wav(buf: bytes, new_name: str) -> bytes:
    """返回改名后的完整文件字节（全字节 API，供单元测试/回读使用）。

    与 HTTP 流式路径共用 :func:`scan_stream`/ :func:`plan_rename` /
    :func:`write_rename` / :func:`verify_rename`，保证两种入口语义一致：
    原位替换 INAM、保留其余元数据原字节与顺序、LIST+JUNK 跨度固定、
    PCM 起点与字节不变、文件总长度不变。失败抛 WavError，不产生写盘。
    """
    if not isinstance(buf, (bytes, bytearray)):
        raise WavError("rename_wav 只接受 bytes 输入")
    src = io.BytesIO(bytes(buf))
    layout = scan_stream(src)
    plan = plan_rename(layout, new_name)

    out = io.BytesIO()
    write_rename(src, out, layout, plan)
    out.seek(0)
    verify_rename(src, out, layout, plan, expect_name=new_name)
    return out.getvalue()
