# PCM WAV 节目改名室（RIFF 受限改名服务）

档案室场景：母带改了节目名，但旧索引仍按**原字节偏移**读取音频。因此本服务
改名时只动 `LIST/INFO` 里的 `INAM` 子块（**原位替换、保持全部元数据的原始
顺序**）和紧跟其后的 `JUNK` 预留块，二者合计字节跨度固定，`data`(PCM) 块
起点、全部 PCM 字节、文件总长度都不变。

针对「音轨很短、却带有大量等长短备注」的档案：解析与改写全程流式（64KiB
定长缓冲、只记块头地标），改名请求的额外内存**不随备注条数增长**；除
Werkzeug 上传暂存外，每次改名只在运行库同目录产生**一个**临时文件，其
合计大小最多等于一份成品。即使 `INAM` 已在前面读到，`INAM` 之后的尾部
备注越界/缺填充也会报出字节偏移并拒收，原件保留。

## 目录结构

```
app/
  wavfile.py        纯标准库手工 RIFF/WAVE 解析与受限改写（字节 API + 流式核心）
  app.py            Flask 页面：上传/选样带、ASCII 节目名、下载、强退演练
  make_samples.py   内置样带生成器（手工拼 RIFF 字节）
  templates/index.html
  samples/          构建期生成的七份样带（good + 海量备注 + 尾部备注越界 + 四类损坏）
tests/run_e2e.py        交付实测：单元校验 + 真实 HTTP + 真杀进程重启恢复（73 项）
tests/run_scale_e2e.py  规模实测：备注条数增长下的内存平坦度/临时文件总账/顺序/尾部越界（41 项）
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

1. 完整解析 RIFF，校验魔数、RIFF 尺寸、每个顶层子块边界与奇数长度填充；
   `LIST/INFO` 的**全部**子块（含 INAM 之后的大量尾部备注）逐个校验边界与
   奇数填充——不会在读到 INAM 后提前停止。
2. 定位 `fmt`(PCM)、`LIST/INFO`（含 `INAM`）、紧跟 LIST 的 `JUNK`、`data`。
3. 新 `INAM` 以 NUL 结尾；LIST 数据区必须偶数对齐，是否再补一个 NUL 由
   “整个 LIST size 为偶数”反推（INFO 内其它奇数子块会翻转奇偶性）。
4. `INAM` 在**原位置**替换：INAM 之前/之后的所有 INFO 子块连同填充按原
   顺序逐字节拷贝；新 LIST 变短多少，JUNK 就变长多少；`LIST+JUNK` 跨度
   逐字节不变。
5. 输出前重新完整解析自检：文件长度不变、PCM 起点不变、LIST 前与 JUNK 后
   区间（含全部 PCM 与尾部顶层备注）逐字节相同、新 INAM 回读正确。
6. 任何一步失败抛 `WavError`（带字节偏移），**在原子替换前失败**，原件保留；
   流式路径在创建临时文件前先完成扫描与预留核算，写盘后自检失败也会删除
   临时文件。

### 大规模短备注的资源约束

- **内存与备注条数解耦**：HTTP 改名走 `scan_stream → plan_rename →
  write_rename → verify_rename`。扫描只读 8 字节块头与 INAM 短文本，改写/
  比对一律 64KiB 定长缓冲分块进行，不构造备注列表、不整文件 `read()`、
  不拼接整份输出。`rename_wav(bytes)` 保留全字节 API（返回值本身等于成品
  大小，供单元测试/回读使用），内部与流式核心共用同一套布局核算与改写规则。
  实测（`tests/run_scale_e2e.py`）：200 → 2000 → 20000 条等长备注时，
  流式改写的 tracemalloc 峰值稳定在约 77KiB；真实服务处理到 2 万条
  （520KB）乃至 10 万条（2.6MB）后 VmRSS 仅约 33MB 且不再随条数增长；
  首页流式探测含 10 万条备注的库目录，连续刷新 RSS 不变。
- **临时文件总量**：除 Werkzeug 上传暂存（超过 500KiB 自动滚到系统临时目录，
  请求结束即回收）外，改名只在运行库同目录用 `mkstemp` 创建**一个**
  `.rename-tmp-*` 文件，流式写满的字节数恒等于一份成品（文件总长不变）。
  10 万条备注改名期间 1ms 轮询观测：同时临时文件数 ≤1，合计峰值
  2,600,420B = 成品大小。`state.json` 的原子写使用另一个极小临时文件并
  立即替换，不计入改名成品。
- **上传上限沿用** `WAV_MAX_UPLOAD`（默认 16MiB，compose 显式设置
  `16777216`），`MAX_CONTENT_LENGTH` 与 413 页面提示保持不变。

## 损坏文件与字节偏移

| 情况 | 处理 | 报告偏移含义 |
|---|---|---|
| 坏魔数（非 RIFF / 非 WAVE） | 拒收 | 0（或 WAVE 字段偏移 8） |
| 子块越界 | 拒收 | RIFF 边界，即首个越界字节 |
| 尾部截断（RIFF 尺寸 > 实际长度） | 拒收 | 首个缺失字节（实际文件长度处） |
| 奇数长度块缺填充 | 拒收 | 应补 `0x00` 的位置 |
| INAM 之后的尾部备注越界 | 拒收 | LIST 数据边界（`notes_overrun.wav` 为 11098） |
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
| `good.wav` | 正常 16-bit 单声道 8kHz PCM（400 帧），含 fmt/LIST(INFO: IART+INAM)/JUNK/data，PCM 起点 196 |
| `many_notes.wav` | 极短 PCM（64 帧/128 字节）+ INAM 之后 500 条等长（12B）`NOTE` 短备注 + 512B JUNK，共 11754 字节；用于规模与顺序验收 |
| `notes_overrun.wav` | 与 `many_notes` 同布局，最后一条尾部 NOTE 声明越过 LIST 边界；INAM 可正常读到，仍在偏移 11098 拒收 |
| `bad_magic.wav` | 起始魔数被改成 `RIFX`（错误偏移 0） |
| `subchunk_overrun.wav` | fmt 块声明长度越过 RIFF 边界（错误偏移 1004） |
| `truncated.wav` | RIFF 尺寸不变、物理尾部截掉 60 字节（错误偏移 944） |
| `odd_no_pad.wav` | 奇数长度 data 块缺填充字节（错误偏移 1003） |

重新生成：`.venv/bin/python -I app/make_samples.py app/samples`

## 交付实测记录

实测环境：本机无 Docker，使用 Python 3.11 + Flask 3.1.3（与镜像同版本），
测试以真实子进程启动服务、真实 HTTP 请求、真实 `os._exit` 杀进程后挂同一
数据目录重启。

```bash
.venv/bin/python -I tests/run_e2e.py        # 原有交付实测：通过 73 项，失败 0 项
.venv/bin/python -I tests/run_scale_e2e.py # 新增规模实测：通过 41 项，失败 0 项
```

`run_e2e.py` 覆盖：

- 多种长度节目名（含奇偶边界、动态求得的最大可容纳长度 111）改名后：
  文件长度不变、PCM 起点 196 不变、PCM 字节逐字节相同、IART 等其他元数据保留；
- 超长 / 非 ASCII 节目名拒收；
- 四类坏样带全部拒收，偏移分别为 0 / 1004 / 944 / 1003，磁盘原件字节不变；
- 网页改名后下载回读 INAM 正确、计数随临时文件字节累加（拒收不计数）；
- 强退后原文件仍为完整改名前版本，临时文件完整但在重启时被清理，
  重启后下载只得到完整文件，恢复后再次改名成功。

`run_scale_e2e.py` 覆盖（另用一次性 64 项 HTTP 规模脚本交叉验证）：

- 200/2000/20000 条等长备注：`parse_wav` 与 `scan_stream` 都能在 INAM
  已读后继续发现尾部 NOTE 越界（偏移 3684）；改名后子块 id 顺序不变、
  非 INAM 子块（含全部备注）原字节保留、PCM 起点/字节/总长不变；
- 流式扫描+改写 tracemalloc 峰值约 77KiB 且不随条数增长（倍数 ≈ 1）；
- 真实 HTTP 下 N=500/5000/20000 改名后服务 VmRSS 仅增约 1.3MB；
  N=100000（2.6MB）改名期间临时文件 ≤1 个、合计峰值恰为一份成品；
- 尾部备注越界上传在页面给出字节偏移且不落库；内置 `many_notes.wav`
  （500 条备注）改名与 `notes_overrun.wav`（偏移 11098）拒收、原件不变；
- 16MiB 上传上限配置保持，16,900,290 字节探针被 413 链路拒收且不落库；
- 累计计数与各次成品字节之和分毫不差（3,293,458 = 各成品长度合计）。

## 已完成

- RIFF 手工解析/改写：全量校验含 INAM 之后的尾部备注；LIST+JUNK 固定
  跨度、INAM 原位替换保序、PCM 起点与字节不动，含写盘后流式自检
- 流式扫描/规划/拷贝核心 + 字节 API 共用同一规则；改名内存与备注条数解耦
- 单临时文件（同目录、fsync、原子替换），临时文件合计 ≤ 一份成品；
  强退入口与重启清理保持不变
- 预留不足与各类损坏（含尾部备注越界）的拒收、原件保留、字节偏移上报
- 累计写入字节（含临时文件）持久化与页面展示
- 上传与内置样带两条来源、ASCII 校验、下载；上传上限沿用 16MiB
- Dockerfile / docker-compose（命名卷、非 root、健康检查、重启策略）
- 七份样带（海量备注 + 尾部备注越界 + 四类规定损坏）与 73+41 项实测

## 未完成 / 限制

- 本环境没有 Docker 守护进程，`docker compose build/up` 未在本机实际执行；
  compose YAML 与 Dockerfile 指令已逐项核对、构建期样带生成与
  `python -I /app/app.py` 启动均在同版本 Python+Flask  venv 中实测通过，
  需在有 Docker 的环境再跑一次 `docker compose up --build`。
- 只支持 PCM（fmt 格式码 1）WAVE；压缩格式、RF64/bwf、多 LIST 等变体不在范围内。
- 开发服务器用 Flask 内置 `app.run`（单进程多线程，强退语义确定）；生产环境建议
  换 gunicorn 等 WSGI 服务器后重新跑强退恢复测试。
