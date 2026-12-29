# 架构说明

## 执行边界

```text
Windows wrapper / CLI
  → API/CLI coordinator：输入、期限、任务状态、输出提交
  → LocalGpuBroker：全机 GPU 排他租约
  → 两个可终止的 warm worker 槽：主槽 OCR/Structure，VL 槽
  → 请求绑定的输出文件 + 最后提交的 job manifest
```

不新增服务、队列或数据库。API 不导入 Paddle，也不持有模型；`runtime.py` 用私有 Pipe
与两个 spawn 工作进程槽通信。主槽处理 OCR/Structure，VL 槽处理自动升级及显式 VL，
避免逐张升级时反复重载 OCR 和 VL；同槽的 profile、revision、device 相同才热复用。
CLI 使用同一 `OCRService`，不另维护一条推理路径。

## 任务与资源生命周期

- 整个请求默认执行期限 300 秒，可用 API `timeout_sec`、CLI `--timeout-sec` 或
  wrapper `-ExecutionTimeoutSec` 明确调整，最大 7200 秒；目录内的每个文件不会重置期限。
- 服务只允许一个在途计算请求。相同已完成请求可复用哈希有效的缓存；计算忙碌时返回
  HTTP 409、`active_localocr_task` 与任务定位，不隐式排入第二个队列。
- 每个文件分别申请和释放短 TTL GPU 租约并续租，渲染任务可在两个文件之间取得 GPU；worker 在 GPU 探针和模型导入前验证父租约的真实 token。
  不再接受“父已持租约”的未验证布尔标志。续租失败必须传播到监督器。
  WSL 优先经 Windows `curl.exe` 访问本机 broker，JSON 从 stdin 传入；找不到 curl 时使用 PowerShell 桥。非 WSL 使用 urllib。
- deadline、取消、租约丢失、worker 崩溃和服务关闭都会停止进程组。WSL worker 的
  parent-death 保护和同组小 guard 同时覆盖父进程硬退出及普通子孙进程。
- RSS 上限为服务及其子进程合计 30 GB，不是整机限制，也不是 GPU VRAM 指标。
  模型启动前及运行中每 3 秒读取真实宿主可用物理内存（WSL 读取 Windows 宿主），保留总量 10% 且至少 1 GiB；低于或等于保留量、探测失败均以 HTTP 503 结束本服务工作进程，固定 RSS 上限另行监督。查询前后检查取消与期限；查询期间监督循环短暂阻塞。
  WSL 复用一个按需启动、带锁的常驻 PowerShell 探针，每次通过 stdin/stdout 查询宿主内存；超时、退出或格式错即清理，下次查询重开。服务关闭时同步关闭探针。
  探针用 `Microsoft.VisualBasic.Devices.ComputerInfo` 在进程内调用 GlobalMemoryStatusEx，不经 WMI；读数与 WMI 的 `TotalVisibleMemorySize`/`FreePhysicalMemory` 相同，整机满载时 WMI 一次要 0.5–1.6 秒，直接调用不到 1 毫秒。
  拉起探针（经 WSL 互操作启动 `powershell.exe`，含第一次查询）最多等 60 秒，探针已在运行时每次查询最多 8 秒，都不超过剩余期限。整机很忙时冷启动可能超过 8 秒，旧版把它也算 8 秒，曾因此把“探针还没起来”误报成 `memory_status_unavailable`。
  超限只结束自己的工作进程，保留其它程序。OOM 等 native 错误明确失败。
- 两个温热槽的内存按协调进程及全部子进程合计监督，30 GB 上限不变，不分槽各算一份额度。
- `/health` 返回 `active_jobs`、阶段、主槽 `worker_pid`、`vl_worker_pid`、主槽 `worker_device`、期限、两槽当前模型与服务内存峰值（两槽记录的最大值）。
  `gpu_status=not_probed` 表示 API 就绪但尚未在合法租约内执行 GPU 探针，不冒充 GPU 已验证。

Windows 启动器仅把显式允许的 NUL/独立日志句柄传给长驻 `wsl.exe`，不能继承调用者的
输出管道。没有 PowerShell scriptblock 异步流回调。停止入口校验目标端口、服务 PID、
启动时间、命令及工作目录，再结束该服务子树；不按模糊进程名批量终止。

## 输入、状态与输出

选定文件先生成源哈希，然后只为该文件创建临时不可变输入快照。快照哈希和识别完成时
原件哈希必须一致；原件变化时不发布结果。临时快照、逐页渲染图与原子页面检查点属于该请求，退出时清理。PDF 默认 216 DPI 且限制单页渲染像素；TIFF 独立核对实际帧数。worker 中断时先读取已提交页作为部分证据，不能把一页当整份文档。

`JobRegistry` 仍使用 `_server/jobs/<job_key>.json` 与原子 `.lock`。锁记录 execution id、
PID 和进程启动时间；启动时可以立即恢复已死亡/被复用 PID 的任务，不等待 24 小时。
活进程的锁不会因年龄而被抢占。进度仅更新现有 manifest，不新增状态数据库。
目录内一个 `.job-registry.guard` 仅串行化元数据提交；每个 claim/terminal 都校验 execution id，
Windows 不会在锁住数据文件时重开/删除它。终态落盘失败保留可恢复锁，协调者明确 not-ready。
`write_files=False` 不落任务或输出文件。
启动时只回收死掉的任务锁；输出已明确缺失的 completed 缓存记录由后台线程每天最多清理一次，逐条在 registry guard 下复核后删除；缓存命中本来就逐次复验输出。最近任务由 AI 直接读 `_server/jobs/*.json`。

`job_key` 绑定源路径/hash/大小、请求语义、设备、路由策略、输出版本、模型配置、实际权重、关键依赖、实现、预处理、实际 VL 升级目标和输出目录。
设备身份使用实际的 `gpu:N` 或 `cpu`。gpu 策略只查 GPU 缓存，cpu 策略只查 CPU 缓存；
auto 尚在 GPU 路线时只查 GPU 缓存，改走 CPU 后先查 GPU 缓存再查 CPU 缓存。
所有输出采用临时文件加原子替换，completed manifest 是最终提交点。缓存只依赖
请求 hash 隔离的 canonical 投影和 objective sidecar；同名 stem 的兼容展示文件被覆盖
不会使其它请求失去有效缓存。

auto 首轮 OCR 有结果而 VL 升级失败时，初步文字保存在明确的 `partial/<job_key>` 路径，
失败 manifest/HTTP 回应给出 `partial_output_files`；它不作为成功缓存或已完成 VL 的证明。

## 模型和结果合同

默认 profile 仍是 `ppocrv6-medium`、`paddleocr-vl-1.6`、`pp-structure-v3`。
`engine=auto` 用低成本规则选首轮模型，普通图片/扫描件先 OCR，逐页困难或表格/公式信号只升级对应页面到 VL，不按文件名猜版式；
显式 `engine` 或 `model` 保持调用者选择，结构化任务使用 `structure`。
`device=auto|gpu|cpu` 独立选择设备。auto 遇申请租约冲突或 broker 不可用时，仅支持 CPU 的 OCR profile
让本次请求剩余文件粘在 CPU；失租约不触发切换。cpu 从不访问 broker，工作进程在导入 Paddle 前
清空 `CUDA_VISIBLE_DEVICES`，跳过 GPU 探针和租约核验；只有 `ppocrv6-medium` 提供 CPU 参数，
固定 `enable_mkldnn=false`、`cpu_threads=10`。VL/Structure 不走 CPU。
auto 在 CPU 上保留首轮 OCR，不执行 VL 升级；route 标记 `escalation_skipped.reason=gpu_unavailable`
及问题页，附加质量警告 `escalation_skipped_gpu_unavailable`，质量不为 sufficient。
表格信号只统计细线交点，先去掉整块深色字幕条、标题栏和暗角。
VL 的 `use_queues=False` 与当前单文件/逐页调用匹配，避免不必要的内部异步队列；模型能力不降级。
安装预热也复用同一个监督路径和 profile，需显式 `--allow-heavy`，不在安装脚本另留无租约的 GPU 探针。

JSON 保留 `bbox`、`rect`、`polygon`、阅读顺序、表格/公式/印章和结构细节。
PDF 坐标明确是渲染像素，并记录 `render_scale` 与尺寸，不伪装为原 PDF 点坐标。
`face/person` 等非文字区域只记录区域标签，OCR 不作人脸身份识别。

`media.objective-result.v1` 继续区分 `text_detected`、`no_text_detected`、`indeterminate`。
空文本不能证明没有文字；负向结论必须有完整覆盖、质量与独立证据，且 source/request/model/config
以及所有输出 size/hash 绑定有效。失败、低置信度与部分覆盖不被改写成成功。
`display_summary` 只把 objective、覆盖、质量、文字块、置信度和路由状态确定性地投影成人话；
它不进入 objective sidecar，不产生新的媒体结论，也不承担场景描述。

## 入口与模块

| 模块/入口 | 责任 |
|---|---|
| `ocr_smart.ps1` / `ocr_once.ps1` | health-only 预检、HTTP、期限、结构化错误和 job 定位 |
| `server.py` / `cli.py` | 薄调用入口；共同使用 `OCRService` |
| `service.py` | 单在途协调、快照、路由、提交与取消 |
| `runtime.py` | warm worker、模型切换、期限/失联/崩溃/内存监督 |
| `gpu_broker.py` | 全机租约客户端与父 token 验证 |
| `job_registry.py` | 原子任务锁、进度、终态与缓存校验 |
| `model_registry.py` / `model_profiles.json` | profile 和配置，不把具体模型写死在 wrapper |
| `engines/` / `pdf_utils.py` | 模型 adapter 与临时逐页渲染 |
| `outputs.py` / `objective_result.py` | 原子投影、客观结果和哈希绑定 |

| HTTP 入口 | 结果 |
|---|---|
| `GET /health` | API 身份、active_jobs、worker/模型与资源状态 |
| 内部 `POST /internal/release-idle-gpu` | 调度器按服务进程号和启动时刻核对本次实例。只回收主槽和 VL 槽里空闲的显卡模型，保留 CPU 计算、整个请求和接口。仍在用或无法确认时拒绝释放。 |
| `GET /jobs/{job_key}` | 持久任务状态及 cache 可用性 |
| `POST /jobs/{job_key}/cancel` | 取消准确的在途任务；不存在/已终态不影响其它任务 |
| `POST /ocr/path` / `POST /ocr/file` | 路径/上传识别；上传识别也不阻塞异步健康接口 |

HTTP 409 表示忙碌/冲突，503 可能由调度服务不可用、租约丢失或内存检查失败等引起，504 表示执行期限，
400/422 表示请求参数，404 表示原件/任务不存在，500 表示实际运行异常。
错误的 `error_code`、`detail` 和已有 `job_key` 位于 JSON 顶层，Windows wrapper 原样保留。
`ocr_once.ps1` 遇到 `input_not_found` 退出码为 2，遇到 `gpu_lease_lost` 退出码为 69，仍按 HTTP 404 和 503 分别兜底。
`/ocr/path` 要求输入及显式输出目录为绝对路径。空文件或无法解码的图片返回 HTTP 400、`input_unreadable` 和源路径；wrapper 退出码为 2。
两个 PowerShell OCR wrapper 默认输出文件级摘要和结果路径，`-Full` 保留完整响应；服务端结果及文件中的逐页文字、坐标不变。

## 发布隔离与回滚

解释器环境与源码快照一起发布。正式服务从所选 runtime/app 导入源码，开发仓库改动不会污染正式代码；任务、输出和检查点仍属于原项目数据路径。安装器不自动激活，验收绑定实际源码、依赖和模型。依赖、模型无关测试与禁用缓存的合成 GPU 质量测试通过且状态稳定，才能通过原子 current/previous 链接切换。回滚须有旧版本自身的有效验收，不能把目录存在当成恢复成功。

取消为不可自动重试终态。混合模型文档保留每页模型、首轮证据和坐标参照；非线性展平没有原图反向映射时明确不可映射。详见 [UPGRADING.md](UPGRADING.md)。

Linux worker 生命周期使用 PID 与 /proc 启动 ticks 识别父进程，避免系统校时影响。专属进程组中的守护子进程处理真正的协调器死亡并清理后代；不使用跟随“创建线程死亡”的 PR_SET_PDEATHSIG，避免正常 API 线程退役误杀热模型。取消、期限和真实崩溃仍清理整棵工作进程树；异常退出保留退出码诊断。
