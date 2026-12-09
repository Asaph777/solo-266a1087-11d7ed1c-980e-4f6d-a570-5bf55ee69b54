"""RIFF/WAVE（PCM）手工解析与受限改名。

约束（对应档案室旧索引按原字节位置取音轨的要求）：

* 手工按字节读写 RIFF 块，不依赖任何第三方 WAV 库。
* 只重写 LIST/INFO 里的 INAM 子块，以及紧跟 LIST 的 JUNK 块；
  LIST+JUNK 的合计字节跨度（含填充）保持不变，因此 data(PCM) 块起点
  及其全部 PCM 字节都不移动，文件总长度也不变。
* 任何校验失败都抛 :class:`WavError`，``offset`` 是检测到问题的字节偏移；
  调用方在出错时不得写盘，原件原样保留。
"""

from __future__ import annotations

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


class WavError(Exception):
    """结构/内容不合规时抛出，offset 为出错字节偏移（无法定位时为 None）。"""

    def __init__(self, message: str, offset: int | None = None):
        super().__init__(message)
        self.offset = offset

    def __str__(self) -> str:
        if self.offset is None:
            return super().__str__()
        return f"{super().__str__()}（字节偏移 {self.offset}）"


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
    """遍历 LIST/INFO 内部子块，严格检查越界与奇数填充。"""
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


def _read_inam(buf: bytes, list_chunk: Chunk) -> str:
    for sub_id, _size, start, data_end, _pad in _iter_info_subchunks(buf, list_chunk):
        if sub_id == INAM_ID:
            raw = bytes(buf[start + HEADER_LEN:data_end])
            return raw.rstrip(b"\x00").decode("ascii", errors="replace")
    raise WavError("LIST/INFO 中没有 INAM 子块，无法改名", offset=list_chunk.start)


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
    format_tag = _u32(buf, fmt.data_start) & 0xFFFF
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

    inam_text = _read_inam(buf, list_chunk)
    return WavInfo(
        riff_size=riff_size,
        riff_end=riff_end,
        chunks=chunks,
        list_index=list_index,
        junk_index=junk_index,
        data_index=data_index,
        inam_text=inam_text,
    )


def rename_wav(buf: bytes, new_name: str) -> bytes:
    """返回改名后的完整文件字节。

    新 INAM 变长导致的差额完全由 JUNK 吸收；LIST+JUNK 总跨度、文件长度、
    PCM 起点与全部 PCM 字节保持不变。失败抛 WavError，不产生任何写盘。
    """
    if not isinstance(new_name, str) or not new_name:
        raise WavError("节目名不能为空")
    try:
        name_bytes = new_name.encode("ascii")
    except UnicodeEncodeError:
        raise WavError("节目名必须全部为 ASCII 字符（0x20-0x7E）")

    info = parse_wav(buf)
    list_chunk = info.chunks[info.list_index]
    junk_chunk = info.chunks[info.junk_index]
    data_chunk = info.chunks[info.data_index]
    span = junk_chunk.end - list_chunk.start  # LIST+JUNK 固定总跨度

    # INFO 里除 INAM 外的子块（IART 等）连同填充逐字节保留
    other_len = 0
    parts: list[bytes] = [INFO_ID]
    for sub_id, _size, start, data_end, pad in _iter_info_subchunks(buf, list_chunk):
        if sub_id == INAM_ID:
            continue
        chunk_bytes = bytes(buf[start:data_end + pad])
        parts.append(chunk_bytes)
        other_len += len(chunk_bytes)

    # INAM 文本按惯例以单个 NUL 结尾；是否再补一个对齐 NUL，由“整个 LIST
    # 数据区必须为偶数长度”反推，而不是只看 INAM 自身奇偶——INFO 里其它
    # 奇数子块也会翻转奇偶性。这样 LIST 块头始终不需要块级填充。
    payload = name_bytes + b"\x00"
    inam_core = HEADER_LEN + len(payload)  # INAM 头 + 含结尾 NUL 的文本
    if (4 + other_len + inam_core) & 1:
        payload += b"\x00"
        inam_core += 1
    inam_chunk = INAM_ID + len(payload).to_bytes(4, "little") + payload
    parts.append(inam_chunk)

    new_body = b"".join(parts)
    new_list_size = len(new_body)
    if new_list_size & 1:
        raise WavError(
            "LIST 块奇偶长度无法对齐，不能保持 RIFF 块布局", offset=list_chunk.start
        )
    new_list_len = HEADER_LEN + new_list_size  # new_list_size 为偶数，无需块级填充
    new_junk_len = span - new_list_len  # 含 JUNK 自身 8 字节头
    if new_junk_len < HEADER_LEN:
        raise WavError(
            f"预留空间不足：新节目名使 LIST 块需要 {new_list_len} 字节，"
            f"而 LIST+JUNK 固定跨度只有 {span} 字节，连 JUNK 头都放不下",
            offset=junk_chunk.start,
        )
    new_junk_size = new_junk_len - HEADER_LEN
    if new_junk_size & 1:
        # span 与 new_list_len 都是偶数，数学上不会发生；留作防御
        raise WavError(
            "JUNK 块奇偶长度无法对齐，不能保持 RIFF 块布局", offset=junk_chunk.start
        )

    new_list = LIST_ID + new_list_size.to_bytes(4, "little") + new_body
    new_junk = JUNK_ID + new_junk_size.to_bytes(4, "little") + b"\x00" * new_junk_size
    if len(new_list) + len(new_junk) != span:
        raise WavError("内部断言失败：LIST+JUNK 跨度发生变化")  # 防御性，不可达

    out = (
        bytes(buf[:list_chunk.start])
        + new_list
        + new_junk
        + bytes(buf[junk_chunk.end:])
    )

    # 写盘前完整回读校验：自身合法、PCM 起点与 PCM 字节、文件长度全部不变
    re_info = parse_wav(out)
    re_data = re_info.chunks[re_info.data_index]
    if len(out) != len(buf):
        raise WavError("内部断言失败：文件总长度发生变化")
    if re_data.start != data_chunk.start:
        raise WavError("内部断言失败：PCM data 块起点发生移动")
    if bytes(out[re_data.data_start:re_data.data_end]) != bytes(
        buf[data_chunk.data_start:data_chunk.data_end]
    ):
        raise WavError("内部断言失败：PCM 字节被改动")
    return out
