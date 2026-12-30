# LocalOCR 项目约定

## 做什么之前先读哪份

| 做什么 | 先读哪份 |
| --- | --- |
| 日常识别、结构化输出或批量 API | `docs/QUICKSTART_FOR_AI.md` |
| 查输出语义、路由和 GPU 工作边界 | `docs/ARCHITECTURE.md` |
| 查模型和实测状态 | `docs/MODELS.md` |
| 候选发布、切换正式版本或回滚 | `docs/UPGRADING.md` |
| 排查 WSL 拉起失败或服务健康检查超时 | `docs/TROUBLESHOOTING.md` |
| 查实况快照来源和刷新方式 | `README.md` |

- 识别、路由与输出语义以 `docs/QUICKSTART_FOR_AI.md` 和 `docs/ARCHITECTURE.md` 为准。正常 AI 调用用 `ocr_smart.ps1`；只有结构化需求才选 `structure`，不按文件名猜模型。
- 所有 GPU 工作经过 LocalGpuBroker，保留取消、期限、进程树清理及原始识别证据。空文本不等于“无文字”，局部结果不等于完整覆盖。
- API 只监听本机，保持 CLI、JSON 请求、文件上传和精确任务取消兼容。跨 Windows/WSL 的用户参数以独立参数传递，不拼成 shell 代码；项目路径从入口目录解析。
- 正式运行使用独立源码快照。源码、测试与当前运行版本分别核对；运行时升级/回滚遵循 `docs/UPGRADING.md`，不原地修改 current 或 previous。
- 模型无关全套验证在 Ubuntu WSL 检出目录用 `bash scripts/run_in_wsl.sh -B -m unittest discover -s tests -v`（详述见 `docs/QUICKSTART_FOR_AI.md`「测试」），其中 `test_windows_wrappers.py` 需 WSL 的 Windows 互操作、普通 Linux 环境显式跳过；Windows HTTP 包装器行为测试 `test_windows_wrappers_behavior.py` 须在 Windows 本机用含 `psutil` 的 Python 运行 `python -B -m unittest discover -s tests -p test_windows_wrappers_behavior.py -v`。真实 GPU 验收只用公开或合成样例，不读取私人图片作为默认测试集。
- 不把模型权重、输入、OCR 输出、任务状态、运行日志和机器私有配置提交到公开仓库。保留并发改动；含中文的 PowerShell 脚本使用 UTF-8 BOM。
