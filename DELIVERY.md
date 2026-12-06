# 交付说明：渲染农场编号帧批管理

日期：2026-12-06 · 分支：`main`（初始提交 `8be9178` 为空树，本交付全部为新增文件，
未执行 git commit——按约定仅在用户要求时提交）。

需求一句话复述：FastAPI 管一批编号帧；样例子进程真生成帧文件，另一进程读帧验片；
帧并行渲染、单帧成功即排队验片；验片全局单槽、进程退出才腾位；单帧返工受理后
旧轮即使验过也不得发布；当前轮验过才替换成片，本轮失败时原成片照常下载；
接口可查每帧进度与成片轮次；Docker Compose 启动、`/docs` 提交、样例进程可设
延迟/失败；交付前自测关键流程并写明本说明。

本轮追加需求：多帧返工时，已验 PNG 损坏或验片报告丢失，最后一帧验过仍会
发布新成片——修复装配流程；ZIP 内每张 PNG 的 SHA-256 必须等于同作业、同帧
当前轮通过报告里的 PNG 摘要；包内报告须与核验时读取的报告逐字节一致；即使
装配中源文件变化也要核对**实际入包字节**；一次装配找全“文件缺失 / 报告无效 /
摘要不符”的帧，把对应当前轮置失败并显示原因，保留其余已验结果；因此失败时
清理无效包，已发布成片照常下载；只返工问题帧即可恢复发布；除元数据外工作
内存只随最大单帧增长，临时盘最多新增一个待发布 ZIP 和一帧正文。见第 0 节。

---

## 一、实现内容

### 0. 本轮修复：多帧返工后的装配完整性（核心变更）

**缺陷复现**：发布守卫只检查 `attempt.status == 'verified'`，装配阶段
`zf.write(frame_path)` 直接写磁盘文件、报告缺失时 `verify_passed` 静默
取默认值 `True`。因此当多帧分次返工、最后一帧验过之前，早期已验帧的 PNG
损坏或报告丢失，最后一次装配仍会用 `verified` 状态发布一个包含坏文件/
缺报告的成片。

**修复要点**（`app/storage.py`、`app/coordinator.py`、`app/db.py`、`app/main.py`）：

1. **验片时锚定字节**：验片通过的那一刻读取报告原始字节，把
   `report_sha256`、`report_bytes`、`frame_png_sha256` 写入 `attempts`
   行（新增三列，启动时对旧数据卷自动 `ALTER TABLE` 迁移）。
2. **单次装配全量校验**：`build_film()` 逐帧校验后再打包——
   - 报告必须存在、可解析、`job_id/frame_number/round` 与
     (本作业, 本帧, 当前轮) 一致、`passed=true`；
   - 报告字节 SHA-256 必须等于验片时记录值（丢失/截断/改写均判无效）；
   - **把即将写入 zip 的 PNG 字节读入后现算 SHA-256**，与报告记录
     `frame_png_sha256` 比对，并核对字节数与 PNG 内嵌 job/frame/round
     元数据。校验对象是实际入包的字节，因此装配中途源文件变化也能发现。
3. **一遍找全并分别失败**：所有帧的上述问题在同一次装配中收集，逐帧回写：
   对应**当前轮**尝试置 `artifact_failed` + `error` 原因 + `artifact_failed`
   事件；其余已验帧保持 `verified`（API 中 `current:true`）。
4. **失败清理、保旧片**：未通过时删除临时 zip 与未提交包文件，不插入
   `films` 行、`published_round` 不动，上一版成片逐字节不变；写一条
   `film_assembly_failed` 汇总事件。
5. **定向恢复**：只对 `artifact_failed` 的帧发起返工即可重新装配；未返工
   帧沿用原轮次（签名变化后重新走完整校验）。
6. **报告端点自保护**：`GET /api/v1/attempts/{id}/report` 对已记录报告
   摘要的尝试按 `report_sha256` 复核，报告被改写返回 409、缺失 404；
   失败轮的报告仍可读取（用于查看失败原因）。
7. **资源边界**：逐帧读入、读完释放，工作内存 ≈ 最大单帧 + 少量 JSON；
   临时盘同时至多一个待发布 zip。`manifest.json` 在内存中拼装（元数据）。
8. **崩溃残留对账**：启动时若 DB 有 `films` 行但 zip 不在磁盘，删除该行，
   避免下载指针指向不存在文件。

新增 `scripts/integrity_selftest.py`（28 项断言，直接改动 `DATA_DIR`
下已验轮的帧/报告注入故障；含报告端点语义 H 场景），`scripts/demo_curl.sh` 增加第 9 步演示。

### 1. 技术栈与运行形态

- 后端：**FastAPI 0.115.6 + Uvicorn 0.34.0 + Pydantic 2.10.4**（版本锁定于
  `requirements.txt`，与本地实测 venv 一致）。
- 持久化：**SQLite（标准库 `sqlite3`，WAL）**，表 `jobs / frames / attempts /
  films / events`；所有产物路径以相对 `DATA_DIR` 的相对路径入库，宿主
  `./data` 与容器 `/data` 两种挂载下都能解析。
- 样例 worker：**纯 Python 标准库**（无 Pillow/ffmpeg）。渲染器写出真实
  PNG（签名 + IHDR + 两个 tEXt 元数据块 + IDAT + IEND，192×128 RGB，
  像素图案确定性编码 job/帧号/轮次）；验片器解析 PNG、校验 chunk CRC、
  解压扫描线、校验 SHA-256 与元数据中的 job/帧号/轮次，写出 JSON 报告。
- 容器：`Dockerfile`（`python:3.12-slim`，单 uvicorn worker，`DATA_DIR=/data`，
  内置 healthcheck）+ `docker-compose.yml`（端口 `8000:8000`，
  `./data:/data` bind mount，`restart: unless-stopped`）。

### 2. 核心模块

| 文件 | 职责 |
| --- | --- |
| `app/main.py` | FastAPI 应用、lifespan 建库/启编排器、全部 REST 路由、文件下载与响应头 |
| `app/coordinator.py` | 编排核心：并行渲染任务、全局单槽验片 worker 队列、槽位状态、返工受理、`maybe_publish` 发布守卫、重启对账、优雅关停子进程 |
| `app/db.py` | SQLite schema 与数据访问；尝试状态机常量 |
| `app/models.py` | 请求模型；`InjectionConfig`（延迟/失败注入）与返工稀疏覆盖合并 |
| `app/storage.py` | 目录布局、帧轮签名、成片 zip+manifest 原子打包（tmp+`os.replace`） |
| `app/serialization.py` | 行→API 视图：每帧 active_round/状态/全部历史轮次、作业派生状态、成片信息 |
| `app/config.py` / `app/util.py` | 环境配置、ID/时间戳/日志 tail 工具 |
| `workers/frame_codec.py` | 无依赖 PNG 写入与严格读取校验契约 |
| `workers/sample_render.py` | 渲染子进程入口：`--delay/--fail/--out/--frame-number/--round`，退出码 0/1 |
| `workers/sample_verify.py` | 验片子进程入口：读帧→6 项检查→写报告，通过退出 0、不通过退出 3 |
| `scripts/selftest.py` | 纯标准库端到端自测，60 项断言，含 `/proc` 并发进程采样 |
| `scripts/run_selftest.sh` | 自动起停 uvicorn 并跑自测的宿主脚本 |
| `scripts/demo_curl.sh` | README 中 curl 操作序列的可复现演示 |

### 3. 需求 → 设计落点对照

1. **一批编号帧**：`POST /api/v1/jobs` 收 `frame_count`（默认编号 1..N）或
   显式 `frame_numbers`；`frames` 表以 `(job_id, number)` 唯一。
2. **样例子进程实际生成帧文件 / 另一进程读取验片**：API 用
   `asyncio.create_subprocess_exec` 拉起 `workers/sample_render.py` 与
   `workers/sample_verify.py`；帧是可被 `file`/PNG 解析器识别的真实图片，
   验片报告落盘并可经 `/api/v1/attempts/{id}/report` 读取。
3. **各帧并行渲染、成功即排队**：建作业时为每帧创建 round-1 attempt 并
   各起一个渲染任务（无并发上限）；渲染进程退出码 0 + PNG 魔数校验通过
   即置 `verify_queued` 并 `queue.put`，不等待其他帧。
4. **验片共用一个槽位、进程退出才腾位**：全系统一个 `asyncio.Queue` +
   单一消费协程；`VerifySlot.occupied` 在 spawn 前置位、在
   `proc.communicate()` 返回（进程退出回收）后才 `end()`；
   `GET /api/v1/system` 暴露占用者/ PID / 队列深度。自测用 `/proc/*/cmdline`
   采样证明任意时刻 `sample_verify.py` 进程数最大值为 1。
5. **返工后旧轮即使验过也不能发布**：返工仅把该帧 `active_round+1` 并新建
   独立 attempt/目录；旧尝试照常跑完并落 `verified`，但序列化带
   `current:false`。发布条件为**每帧 active 轮均 verified**，且用
   `signature_for_active(帧号:当前轮,…)` 与作业 `published_signature`
   去重；返工改变签名，旧轮迟到结果不可能触发旧集发布。B 场景实测：返工
   发生在旧 r1 验片运行中，旧 r1 在返工后约 0.8s 才验完，期间
   `published_round=0`。
6. **当前轮验过才替换成片；本轮失败原成片照常下载**：全部当前轮通过后
   才打包 `film-r{N}.zip`（帧 PNG + 验片报告 + manifest），原子 rename 后
   单事务更新 `published_round/signature`；失败路径不触碰指针与旧 zip。
   C 场景实测 verify-fail 与 render-fail 后当前下载与旧片 **SHA-256
   完全一致**；成功恢复后指针切到 r2（响应头 `X-Film-Round: 2`），
   `/films/1/download` 旧轮仍可下载。
7. **查每帧进度与成片轮次**：`GET /api/v1/jobs/{id}` 返回每帧
   `active_round/status/active_attempt/attempts[]`（含 PID、退出码、
   各阶段时间戳、错误、产物 URL）、`published_round`、`films[]` 与事件流；
   另有单帧接口与作业列表摘要。
8. **Docker Compose + /docs + 延迟/失败**：`docker-compose.yml` +
   `Dockerfile`；FastAPI 自带 `/docs`（实测 200 且 OpenAPI 含全部关键路由）；
   注入参数在作业级 `injection` 与返工稀疏覆盖中均可设置，且能按帧号定向
   失败。
9. **交付前核对与自测**：见第二、三节。

### 4. 并发与一致性要点

- 所有 DB 访问在单一事件循环线程内以短同步语句完成（单连接 +
  `check_same_thread=False` + WAL），无跨线程竞争。
- 发布与返工受理共用 per-job `asyncio.Lock`，check-then-publish 与
  轮次推进互斥；打包在锁内同步完成（样例帧每帧约 68KB，百帧量级耗时
  几十毫秒），保证“判定→打包→指针切换”对返工原子。
- 成片与 manifest 均写临时文件再 `os.replace`；下载端永远读到完整文件。
- 关停时取消 worker/渲染任务并 terminate/kill 全部子进程；实测 SIGTERM
  停服后无 `sample_*` 孤儿进程。
- 启动对账：把上次遗留的 `pending/rendering/verify_queued/verifying`
  尝试标记为 `interrupted` 并写事件，避免状态永久卡在“进行中”；随后对
  每个作业尝试一次补偿发布。

---

## 二、实测结果（本沙箱真实执行）

### 0. 本轮修复实测（完整性自测 28/28 + 既有回归 60/60）

环境：宿主 Python 3.11.2 venv（fastapi/uvicorn/pydantic 与
`requirements.txt` 一致），`uvicorn app.main:app` 真实启动，全新
`DATA_DIR=/tmp/rf-final-int`。

**H. 报告端点**（2 帧，帧 2 注入验片失败）：帧 2 失败轮报告可正常读取
（200，`passed=false`）；把帧 1 已验通过的报告改写后读取返回 409，
恢复原文后返回 200 且响应头 `X-Report-Sha256` 等于该轮记录值 —— 全 PASS。

**E. 正常装配**（3 帧）：逐帧断言 zip 内 PNG 的 SHA-256 == 该帧当前轮
通过报告 `frame_png_sha256`；包内 `reports/*.json` 与磁盘报告逐字节相等；
attempt 行 `report_sha256`/`frame_png_sha256` 与磁盘一致 —— 全 PASS。

**F. 一次装配同时找出三类问题**：5 帧作业先发布 r1；帧 5 用
`render_delay=2.0` 作为“最后验过”的哨兵；帧 2/3/4 各自返工到 r2 并验过
后，分别注入：帧 2 PNG 末尾字节翻转、帧 3 删除报告、帧 4 报告追加一个
空格。哨兵帧验过时触发装配，结果：

- 帧 2 `artifact_failed`：`[film-assembly] 帧文件摘要与验片报告不符:
  packaged PNG sha256 … != verified report digest …`
- 帧 3 `artifact_failed`：`[film-assembly] 验片报告缺失: verify report missing: …`
- 帧 4 `artifact_failed`：`[film-assembly] 验片报告内容已变化: verify report
  bytes changed since verification (sha256 … != recorded …)`
- **同一次装配**（仅 1 条 `film_assembly_failed` 事件）标记 2/3/4；
  帧 1/5 保持 `verified`；`published_round` 仍为 1、`films=[1]`、状态
  `failed`；`films/` 目录只剩 `film-r1.{zip,manifest.json}`（无未提交包）；
  当前下载 header `X-Film-Round: 1` 且字节与基线完全一致；帧 4 报告端点
  返回 409、帧 3 返回 404。

**G. 定向返工恢复**：只对帧 2/3/4 发起返工（→ r3），帧 1/5 不动。随后
发布 film r2：manifest 为 `{1:r1, 2:r3, 3:r3, 4:r3, 5:r2}`，再次对每个
入包 PNG 校验摘要等于包内报告；旧 r1 仍可下载且哈希不变 —— 全 PASS。

**资源边界实测**（直接调用 `build_film`）：
- 10 × 8 MB 帧：`tracemalloc` 峰值增量 **8.7 MB**（≈1 个帧，非 10 个）；
- 6 × 4 MB 帧装配期间轮询 `films/`：并发临时 zip **最多 1 个**
  （`film-r1.zip.tmp-<pid>`），结束时无 `.tmp` 残留。

**旧数据卷兼容实测**：手工构造无新列的旧 schema `state.db`，启动后
`PRAGMA table_info(attempts)` 出现 `report_sha256/report_bytes/frame_png_sha256`，
提交 2 帧作业正常发布（迁移为纯增量，不影响已有行）。

**既有回归**：`scripts/selftest.py` 在最终代码上 **TOTAL=60 PASSED=60
FAILED=0**（`docs/selftest-report.json`、`docs/selftest-run.txt`）。

**curl 演示**：`docs/demo-curl-transcript.txt` 含第 9 步——把已验帧 1 的
PNG 改坏后返工另一帧触发装配，输出 `frame 1 … artifact_failed
[film-assembly] 帧文件摘要与验片报告不符`、`published_round` 仍为 2、
`films/` 无临时包；随后只返工帧 1 即发布 r3（帧 2/3 轮次不变），旧
r1/r2 仍可下载。

测试后无 `uvicorn`/`sample_*` 残留进程；`compileall` OK、`pyflakes` 干净。

### 1. 环境与方式

- 工作目录 `/workspace`（git 仓库，初始提交为空树）；宿主 Python 3.11.2
  （Debian），无系统 pip/ensurepip，已用 get-pip 在 `/tmp/rfvenv`
  引导 pip 并安装与 `requirements.txt` 一致的
  fastapi 0.115.6 / uvicorn 0.34.0 / pydantic 2.10.4（另装 pyflakes）。
- 本沙箱**没有 docker / podman / docker socket，也无 sudo**，因此
  `docker compose up --build` 无法在此环境实际执行（见待补项 1）；
  改为：PyYAML 解析校验 compose、用锁定依赖的 venv 按容器内相同的
  uvicorn 命令真实启动服务并跑全部端到端流程；worker 脚本也在同一
  Python 下直接验证。

### 2. 静态与语法核对

- `python -m compileall app workers scripts` → **COMPILE OK**。
- `pyflakes app workers scripts` → **PYFLAKES CLEAN**（已清理全部未用
  导入/变量）。
- `docker-compose.yml` 经 `yaml.safe_load` 解析：服务
  `render-farm`、`ports ['8000:8000']`、`volumes ['./data:/data']`、
  build context `.` / `Dockerfile`、healthcheck 正常。
- `GET /docs` → 200（Swagger UI）；`/openapi.json` 包含全部关键路由；
  未知作业 → 404；`frame_count:0` → 422。

### 3. 样例子进程单独实测（证据文件 `examples/`）

```
sample_render.py --job-id demo-job --frame-number 7 --round 1
  → rc=0；examples/frame-007-r1.png，68599 字节
  → file: PNG image data, 192 x 128, 8-bit/color RGB, non-interlaced
sample_verify.py（同帧、身份一致）
  → rc=0；6 项检查全 PASS（chunks/CRC、scanline SHA-256、
    job/frame/round 元数据、尺寸），写出 verify-report-frame-007-r1.json
验片时 --round 2（与帧内 r1 不符）→ rc=3
验片 --fail 注入 → rc=3，报告 {"passed": false, ... injected_failure}
渲染 --fail 注入 → rc=1，且目标帧文件不存在
```

自测过程中发现并修复了两个真实缺陷：① 编解码两端校验和口径不一致
（渲染端对含滤波字节的扫描线取哈希、验片端去滤波后取哈希），已统一为
对 IDAT 解压后的完整扫描线校验；② `attempts` 插入 SQL 占位符比列多一个
（`15 values for 14 columns`），已修正为 14 个占位符并加了“空帧集不得
发布”防护。

### 4. 端到端自测：60/60 全部通过

命令（最终代码、全新数据目录、runner 自动起停服务）：

```bash
PYTHON=/tmp/rfvenv/bin/python \
DATA_DIR=/workspace/data-cert \
SELFTEST_REPORT=/workspace/data-cert/selftest-report.json \
  bash /workspace/scripts/run_selftest.sh 8014
# RUNNER_EXIT=0
# TOTAL=60 PASSED=60 FAILED=0
```

机器可读报告已归档：`docs/selftest-report.json`
（`{"total":60,"passed":60,"failed":0}`）；完整控制台日志归档于
`docs/selftest-run.txt`（含每条断言与关键时序/进程采样细节）。
同一脚本此前在 8012/8013 端口各干净跑过一次，均 60/60。
交付前最后一道闸门还按 Dockerfile 的 CMD 原样启动
（`python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`，
全新 `DATA_DIR=/tmp/rf-dockerlike`），对默认 `BASE_URL` 再跑一次
`scripts/selftest.py`：**SELFTEST_EXIT=0，TOTAL=60 PASSED=60 FAILED=0**；
停止后无子进程残留。

关键断言实测值（最后一次运行）：

- **A 并行渲染**：4 帧各注入 `render_delay=0.8`；接口时间戳区间扫描得
  `max_overlap=4`，渲染阶段墙钟 `span=0.89s`（若串行 4×0.8s 至少 3.2s）；
  4 帧全部 `verified`；成片 r1 zip 合法，manifest 4 帧均 round 1，
  zip 内 PNG 的 tEXt 元数据逐帧正确；`/attempts/{id}/frame` 返回
  `image/png` 且魔数正确；报告端点 `passed=true`、6 项检查。
- **B 返工与旧轮验片并发（核心场景）**：3 帧、`verify_delay=1.0`；
  轮询到槽位被帧 1 的 r1 验片占用（`pid=1110, round=1`）后立即对帧 1
  发起返工（新轮 `render_delay=0.2/verify_delay=0.2`）。返工响应后
  立刻查槽：仍是**同一 pid 1110、round 1 占用中**——旧轮验片确实还在跑。
  时间戳：返工受理 `2026-12-06T03:22:52.416006+00:00`，旧 r1 验片完成
  `03:22:53.450781`（晚于返工）；随后断言旧 r1 已 `verified` 的时点
  作业 `published_round=0、films=0`（旧集未发布）。待队列中另两条 r1
  （各 1s）与新 r2（0.2s）依次完成后，作业发布本片第 1 轮：manifest 中
  被返工帧 `attempt_round=2`、其余两帧 `=1`；zip 内 r2 PNG 元数据
  `frame=1,round=2`；r1 与 r2 帧文件 SHA-256 不同。`/proc` 30ms 采样
  全程 `max_concurrent=1`，顺序观测到验片 PID
  `[1110, 1113, 1114, 1115]`（四个进程串行、退出才换槽）。事件流包含
  `job_created / render_ok / rework_accepted / verify_ok / film_published`。
- **C 失败保旧片 + 替换 + 渲染失败**：基线 r1 发布后保存当前下载字节；
  对帧 2 返工并注入 `verify_fail` → 活跃尝试 `verify_failed`，错误为
  `injected verification failure (--fail)`，报告 `passed=false`；
  作业 `published_round` 仍为 1、状态 `failed`；当前下载响应头
  `X-Film-Round: 1` 且字节与基线**逐字节相同**。再次对帧 2 成功返工
  （该帧到 active round 3）→ `published_round=2`、状态 `published`，
  新下载头 `X-Film-Round: 2`、字节不同；manifest 为
  `帧1→r1、帧2→r3`；`/films/1/download` 旧片仍与原哈希一致；
  成片列表 `[1,2]`。再对帧 1 注入 `render_fail` 返工 →
  `render_failed`（错误优先取自子进程 stderr 的
  `[sample_render] ERROR: injected render failure (--fail)`），
  `published_round` 仍为 2，当前下载与 film-r2 字节一致。
- **D 列表/系统**：`GET /api/v1/jobs` count=3 且含三个自测作业；
  `/api/v1/system` 的 `verify_worker_alive=true`、槽位空闲、队列 0。
- **负向用例**：未知作业 404、未知帧返工 404、非法 `frame_count=0` 422。

> 本轮修复后，最终代码上的完整回归为 **TOTAL=60 PASSED=60 FAILED=0**
> （`docs/selftest-report.json` / `docs/selftest-run.txt`），与第 0 节
> 的完整性自测 28/28 一致；上面的 A/B/C/D 关键值来自同一脚本的实测
> （紫机数值为当次运行的具体 PID/时间戳）。

### 5. curl 演示实测（README 命令逐条验证）

`scripts/demo_curl.sh` 对 8033 端口服务运行（`DATA_DIR=/tmp/rf-data-demo`，
以便第 9 步直接改动磁盘文件），`DEMO_RC=0`，转录归档
`docs/demo-curl-transcript.txt`（含第 9 步装配拒绝）。其中哈希直接证明
保旧片语义：

```
首次成片 r1 下载：x-film-round: 1
  sha256 8c033c9b5e8a9be8593cdb9b0f5d6690d6a0e1ae33641b6eb8429a8af62de3d1
帧2 注入验片失败返工后，当前下载：x-film-round: 1
  sha256 8c033c9b5e8a9be8593cdb9b0f5d6690d6a0e1ae33641b6eb8429a8af62de3d1  ← 完全一致
帧2 成功恢复返工后，当前下载：x-film-round: 2
  sha256 ebe8c5f3c3a1a0543ab4f1bd4ceb261ca2e12e662d0d3b62b2a911fc1b0672e4  ← 已替换
  帧状态：frame1 r1 verified / frame2 active_round=3 verified / frame3 r1 verified
第 9 步（改动已验帧 1 PNG 后返工帧 2 触发装配）：
  published_round: 2 | job status: failed
  frame 1 r1 status=artifact_failed  reason=[film-assembly] 帧文件摘要与验片报告不符
  frame 2 r4 status=verified / frame 3 r1 status=verified
  当前下载仍为 x-film-round: 2；films/ 只有 film-r1、film-r2 两轮的
  zip+manifest，无未提交临时包
  随后仅返工帧 1 → published_round=3、status=published，
  films=[1,2,3]，帧 2/3 轮次未变，旧 r2 仍可下载
```

### 6. 进程与清理核对

- 自测 runner 与演示服务均通过脚本 trap / 按日志 PID 发 SIGTERM 停止；
  uvicorn lifespan 正常执行 coordinator 关停；停止后
  `ps` 扫描无 `uvicorn app.main`、无 `sample_render/verify.py` 残留。
- `git status --short` 仅显示新增目录/文件（`.dockerignore`、
  `.gitignore`、`Dockerfile`、`docker-compose.yml`、`README.md`、
  `DELIVERY.md`、`app/`、`workers/`、`scripts/`、`docs/`、`examples/`、
  `requirements.txt`）；`data*/`、`*.log`、`__pycache__` 已被
  `.gitignore`/`.dockerignore` 排除。

---

## 三、待补项 / 已知限制

1. **未在本沙箱实际构建/运行 Docker Compose**：环境无容器运行时与
   权限。已完成 compose YAML 校验、Dockerfile 审查、依赖版本对齐的
   本地真实运行与 60 项 E2E；首次在有 Docker 的机器上执行
   `docker compose up --build` 时需能访问 PyPI 拉取锁定依赖（worker
   本身零第三方依赖）。建议交付后在目标环境补一次
   `docker compose up --build` + `docker compose exec api python
   /app/scripts/selftest.py` 的冒烟记录。
2. **单槽是进程内实现，要求 API 单 worker**：Docker CMD 已固定
   单 uvicorn worker；若用 `--workers N` 或多副本部署，每个进程各有
   一条队列/一个槽，会破坏“全局一个验片槽”。横向扩展需把队列与槽位
   外部化（SQLite/Redis 队列 + 分布式锁 + 独立验片 worker），这是
   下一步最主要的架构演进点。
3. **重启不重放内存队列**：状态在 SQLite，但待验队列与子进程不跨重启；
   启动时在途尝试统一标记 `interrupted`，需对受影响帧重新发起返工
   （接口已支持随时返工）。可补“启动时把 `verify_queued` 重新入队、
   `rendering` 按产物存在性决定重渲染/重验”的恢复策略。
4. **成片格式为帧序列 zip + manifest**（样例目标是“帧文件”管理与验片，
   未引入 ffmpeg）；若需要可直接播放的 mp4/mov，可在发布装配阶段加
   ffmpeg 子进程把当前帧序列编码，并把“编码成功”纳入发布条件。
5. **无鉴权/多租户/配额/取消接口**：面向内网演示与评测；注入延迟上限
   600s。当前设计刻意不杀旧轮进程以真实复现“旧轮验片可能还在跑”，
   若需要可加 `POST /jobs/{id}/cancel` 终止指定尝试子进程并置
   `cancelled`。
6. **全局验片槽跨作业共享**：这是对“验片共用一个槽位”的直译；多作业
   并发时验片吞吐串行，渲染仍完全并行。若后续要求“每作业一个槽”或
   槽位可配置，可在队列项上加 scope 并引入多个槽 worker。
7. **测试为端到端脚本而非 pytest 套件/CI**：`scripts/selftest.py`（60 项）
   与 `scripts/integrity_selftest.py`（28 项）自带时序轮询与 `/proc`
   观测，本机连续多次运行稳定；在极度过载的共享 CI 上个别基于 1s 延迟
   的时序断言可能需要放宽超时或用更确定性的同步钩子替代睡眠窗口。
8. **未做提交**：按环境约定“仅在用户要求时 commit”，所有改动目前在
   工作区；需要的话可按仓库规范创建提交（提交信息将附
   `Co-Authored-By: Claude Code <noreply@anthropic.com>`）。
9. **装配校验的边界**：
   - 报告字节约束来自“验片通过时写入 `report_sha256`”这一锚点。若某行
     是本次升级**之前**产生、`report_sha256` 为空（旧数据卷），本次仍会
     用报告内的 `frame_png_sha256` 校验入包 PNG，但无法检测“报告在验片
     后被改写成另一个也通过了但内容不同”的情况；需该帧返工一次以建立
     锚点。此场景在旧数据上需人工确认，未自动强制返工以免打断线上作业。
   - 报告锚点、PNG 摘要与 manifest 内的 `attempt_id` 都是发布侧记录；
     若有人同时改写 PNG 与报告使二者一致（并伪造 `passed`），当前不会
     重新执行验片。彻底防御需在装配时再跑一次验片/签名校验，那是更大
     的吞吐成本，未纳入本次范围。
   - 装配在 per-job 锁内同步完成，单帧越大、帧数越多，锁持有越久；
     当前样例帧 ~68KB，百帧为几十毫秒量级。超大帧（GB 级）建议改为
     锁外预校验 + 锁内快速提交，或使用分片打包。
   - `manifest.json` 在内存中一次性构造（仅元数据，大小随帧数线性增长，
     不随帧字节增长）；若帧数极多（万级）可改为流式/分块写 manifest。
   - **崩溃窗口**：zip 已 `os.replace` 落盘但 `films` 行/指针尚未提交时
     进程崩溃，重试装配会先清理该未提交轮次的包文件再重建同一轮号，
     不会重复发布；启动对账还会删除“DB 有行但 zip 不存在”的残留行。
     若崩溃发生在同一轮号已有旧行时（理论上不会，轮号分配取
     `max(published_round, films)+1`），重试会先删旧行再写新行，指针与
     文件保持一致（已覆盖，但未构造真实崩溃注入测试）。

---

## 四、复现实验的最短路径

```bash
# 方式 A：Docker（目标机器）
docker compose up --build -d
open http://localhost:8000/docs
docker compose exec -T api python /app/scripts/selftest.py

# 方式 B：本机 venv（本交付实际采用的验证方式）
python3 -m venv /tmp/rfvenv
/tmp/rfvenv/bin/pip install -r requirements.txt
PYTHON=/tmp/rfvenv/bin/python ./scripts/run_selftest.sh 8000
# 期望：TOTAL=60 PASSED=60 FAILED=0
```

装配完整性自测（需要一个服务与它所用的同一 `DATA_DIR`；脚本会直接改动
已验轮的帧/报告来注入故障）：

```bash
# docker 场景：容器内跑，DATA_DIR=/data
docker compose exec -T api \
  env BASE_URL=http://127.0.0.1:8000 DATA_DIR=/data \
  python /app/scripts/integrity_selftest.py
# 期望：TOTAL=28 PASSED=28 FAILED=0

# 本机场景
DATA_DIR=/tmp/rf-verify /tmp/rfvenv/bin/python -m uvicorn app.main:app \
  --host 127.0.0.1 --port 8050 &
BASE_URL=http://127.0.0.1:8050 DATA_DIR=/tmp/rf-verify \
  /tmp/rfvenv/bin/python -I scripts/integrity_selftest.py
```
