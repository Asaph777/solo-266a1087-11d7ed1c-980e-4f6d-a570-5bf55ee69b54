# PCM WAV 节目改名室（RIFF 受限改名服务）

档案室场景：母带改了节目名，但旧索引仍按**原字节偏移**读取音频。因此本服务
改名时只动 `LIST/INFO` 里的 `INAM` 子块和紧跟其后的 `JUNK` 预留块，二者合计
字节跨度固定，`data`(PCM) 块起点、全部 PCM 字节、文件总长度都不变。

## 目录结构

```
app/
  wavfile.py        纯标准库手工 RIFF/WAVE 解析与受限改写（无第三方 WAV 库）
  app.py            Flask 页面：上传/选样带、ASCII 节目名、下载、强退演练
  make_samples.py   内置样带生成器（手工拼 RIFF 字节）
  templates/index.html
  samples/          构建期生成的五份样带（good + 四类损坏）
tests/run_e2e.py    交付实测：单元校验 + 真实 HTTP + 真杀进程重启恢复
Dockerfile
docker-compose.yml
requirements.txt
```

## 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据持久化在命名卷 `wav_data`（容器内 `/data`）：

- `/data/library/` 运行库，所有完整文件与同目录改名临时文件
- `/data/state.json` 累计写入字节数与成功改名次数（原子替换 + fsync 持久化）

本地无 Docker 时的等效运行方式：

```bash
python3 -m venv .venv && .venv/bin/python get-pip.py   # 仅当系统无 pip
.venv/bin/pip install -r requirements.txt
.venv/bin/python -I app/make_samples.py app/samples
WAV_DATA_DIR=./app/data PORT=8000 .venv/bin/python -I app/app.py
```

## 改名不变量（`app/wavfile.py`）

1. 完整解析 RIFF，校验魔数、RIFF 尺寸、每个子块边界与奇数长度填充。
2. 定位 `fmt`(PCM)、`LIST/INFO`（含 `INAM`）、紧跟 LIST 的 `JUNK`、`data`。
3. 新 `INAM` 以 NUL 结尾；LIST 数据区必须偶数对齐，是否再补一个 NUL 由
   “整个 LIST size 为偶数”反推（INFO 内其它奇数子块会翻转奇偶性）。
4. 新 LIST 变短多少，JUNK 就变长多少；`LIST+JUNK` 跨度逐字节不变。
5. 输出前重新完整解析自检：文件长度不变、PCM 起点不变、PCM 字节逐字节相同。
6. 任何一步失败抛 `WavError`（带字节偏移），**在写盘前**失败，原件保留。

## 损坏文件与字节偏移

| 情况 | 处理 | 报告偏移含义 |
|---|---|---|
| 坏魔数（非 RIFF / 非 WAVE） | 拒收 | 0（或 WAVE 字段偏移 8） |
| 子块越界 | 拒收 | RIFF 边界，即首个越界字节 |
| 尾部截断（RIFF 尺寸 > 实际长度） | 拒收 | 首个缺失字节（实际文件长度处） |
| 奇数长度块缺填充 | 拒收 | 应补 `0x00` 的位置 |
| JUNK 预留不足 / 无 LIST 或 JUNK | 拒收 | JUNK（或 LIST）所在偏移 |

页面顶部与文件列表都会显示拒收原因和偏移；上传的坏文件不会落盘。

## 强退一致性

写盘流程（`app/app.py::_atomic_write`）：

1. 在运行库**同目录**建 `.rename-tmp-*` 临时文件，写入完整新文件，`flush + fsync`；
2. 勾选“故障演练”时此时 `os._exit(2)` 强退（新元数据已落盘、原文件名未动）；
3. 正常流程随后 `os.replace` 原子替换并 fsync 目录。

重启时（同一数据卷）自动清理所有 `.rename-tmp-*`，因此挂原卷重启后，
任何文件名都只指向**完整的改名前或改名后文件**，下载不会得到半个文件。
临时文件不对外提供下载。

## 累计写入字节

页面显示“累计写入字节数（含临时文件）”：每次成功改名，把写入临时文件的
完整文件字节数（= 最终文件字节数）累加并持久化到 `state.json`；拒收不计数，
强退未完成的改名不计数。

## 内置样带（`app/samples/`）

| 文件 | 说明 |
|---|---|
| `good.wav` | 正常 16-bit 单声道 8kHz PCM，含 fmt/LIST(INFO: IART+INAM)/JUNK/data |
| `bad_magic.wav` | 起始魔数被改成 `RIFX`（错误偏移 0） |
| `subchunk_overrun.wav` | fmt 块声明长度越过 RIFF 边界（错误偏移 1004） |
| `truncated.wav` | RIFF 尺寸不变、物理尾部截掉 60 字节（错误偏移 944） |
| `odd_no_pad.wav` | 奇数长度 data 块缺填充字节（错误偏移 1003） |

重新生成：`.venv/bin/python -I app/make_samples.py app/samples`

## 交付实测记录

实测环境：本机无 Docker，使用 Python 3.11 + Flask 3.1.3（与镜像同版本），
测试以真实子进程启动服务、真实 HTTP 请求、真实 `os._exit` 杀进程后挂同一
数据目录重启。执行：`.venv/bin/python -I tests/run_e2e.py`

最近一次结果：**通过 73 项，失败 0 项**，覆盖：

- 多种长度节目名（含奇偶边界、动态求得的最大可容纳长度 111）改名后：
  文件长度不变、PCM 起点 196 不变、PCM 字节逐字节相同、IART 等其他元数据保留；
- 超长 / 非 ASCII 节目名拒收；
- 四类坏样带全部拒收，偏移分别为 0 / 1004 / 944 / 1003，磁盘原件字节不变；
- 网页改名后下载回读 INAM 正确、计数随临时文件字节累加（拒收不计数）；
- 强退后原文件仍为完整改名前版本，临时文件完整但在重启时被清理，
  重启后下载只得到完整文件，恢复后再次改名成功。

## 已完成

- RIFF 手工解析/改写，LIST+JUNK 固定跨度、PCM 起点与字节不动，含写盘前自检
- 预留不足与各类损坏的拒收、原件保留、字节偏移上报
- 临时文件 + fsync + 原子替换，强退入口与重启清理
- 累计写入字节（含临时文件）持久化与页面展示
- 上传与内置样带两条来源、ASCII 校验、下载
- Dockerfile / docker-compose（命名卷、非 root、健康检查、重启策略）
- 五份样带（含四类规定损坏）与 73 项端到端实测

## 未完成 / 限制

- 本环境没有 Docker 守护进程，`docker compose build/up` 未在本机实际执行；
  Dockerfile 与 compose 已按 python:3.11-slim 编写，需在有 Docker 的环境验证一次。
- 只支持 PCM（fmt 格式码 1）WAVE；压缩格式、RF64/bwf、多 LIST 等变体不在范围内。
- 开发服务器用 Flask 内置 `app.run`（单进程，强退语义确定）；生产环境建议
  换 gunicorn 等 WSGI 服务器后重新跑强退恢复测试。
