# Astraea Harness 本地测试台（Agent 无 Docker，官方评分使用 Docker）

在浏览器里测 harness + 真实 AI：填 Base URL / API Key / Model / 任务，
本地沙箱跑全程。界面是现代 AI IDE 三栏工作台：左侧运行配置与产物，中间按模型轮次展示推理、工具调用、结果和阶段切换，右侧提供事件检查器与 Raw JSON。

## 启动（conda kaggle 环境）

```bash
/home/yys/miniconda3/envs/kaggle/bin/python /home/yys/astraea/harness-ui/server.py --port 8765
```

然后在 Windows 宿主机浏览器打开 `http://localhost:8765`。

## 说明

- 代码在 `harness-ui/` 目录下，和 `astraea-agent/` 完全分开，不改 harness。
- 每个任务复制一份世界到 `harness-ui/runs/<run_id>/sandbox/`，不使用硬链接，append 和原地编辑不会污染任务源文件；Agent 本身不重建 Docker。启用官方评分时，评分阶段额外使用 Docker/Harbor。
- 推理强度支持全局回退与 Requirements / Plan / Execute / Verify / Repair 五阶段独立设置；阶段留空时继承全局。模型请求事件和运行详情会显示每次实际生效值。
- API Key 只驻内存，不写浏览器本地存储、不落盘；沙箱子进程会移除 `ASTRAEA_*`、API Key、Token、Secret、Password 类环境变量；审计日志走 harness 自带的脱敏。
- 本地沙箱不是安全隔离边界，仍在宿主用户权限下运行 shell，仅用于可信任务的本地测试。
- 无真实模型 credentials 时，模型调用会重试失败，界面上能看到整条链路走到哪。
- MCP 服务在本地模式下不可用（返回失败走降级路径），这也是在测的降级行为。
- 同一时间只跑一个任务；超时在界面上填（默认 1800 秒）。
- 时间线支持模型/工具/异常过滤、全文搜索、折叠与自动滚动；模型请求会显示实际 reasoning_effort 与 structured/strict/response_format 状态。
- 结构化输出支持 Auto / Force Strict / Off；Auto 会在 provider 拒绝 strict 或 response_format 时自动降级，本地非 Google 模型仍可测试。
- Execute 先进入 Baseline mode，只允许 `write_file` / `run_command`。写入会重新读取真实文件，命令必须产生非空工作区差分；只读命令、空文件和未变化空壳不会切到 Optimize mode。Baseline 后若 hard constraints 未解决，会进入 Feasibility mode，要求 checker/evidence/ledger 闭环后再优化。不再发送 `tool_choice=required`，行动约束由工具集、Prompt 和循环门禁完成。
- 阶段事件只通过 audit 通道推送，避免橙色阶段切换重复显示；顶部 tools 统计已执行调用，Inspector 的 tool_schemas 统计本轮可用 Schema。
- A 方案当前配置：推理软上限 1800 秒、首次真实工件硬截止 1800 秒、旧 Execute baseline 外层 deadline 1800 秒、单次模型调用总超时 2700 秒；隐藏推理字符上限 360,000，全局输出预算 393,216（DeepSeek 使用 provider 上限，其他模型受各自 ceiling 限制）。推理强度按阶段解析，不再由单一全局值统一覆盖。
- Skill Review 仍为异步独立审查，首次请求与 reformat retry 共享 180 秒总上限，不阻塞主执行。
- 模型流读取、关闭和调用清理均有硬超时；raw reasoning chunk 按 0.5 秒合并写审计。审计使用后台队列并保留完整 request、response、reasoning 和工具原始内容；单文件约 200MB 自动轮转，不截断执行过程。
- Agent 默认在完成后自动进入官方评分阶段：先按官方 dev-set 契约导出新建/修改过的声明交付物（含 `final_message.md`、`deleted.txt`、`manifest.json`），再调用 `ple/eval/run.py --artifacts --tasks <id> --tasks-dir ple-dev-tasks/tasks`。原版 grader 在 Harbor 的独立 verifier 容器中运行，Agent 代码不导入 grader，也不读取 `tests/`。
- 官方评分需要本机可用的 `uv`、Harbor 0.20.0 和 Docker daemon；`rubric` / `checks-judge` 还需要 judge。未配置 `JUDGE_*` 时使用本次运行的模型作为本地 judge，并在结果中明确提示它与 leaderboard judge 不同；`local.env` 中的 `JUDGE_*` 优先。
- 评分结果写入 `runs/<run_id>/official-grade.json`，原始官方结果在 `runs/<run_id>/grading/official/results.json`，verifier 日志在 `grading/official/grader.log`，可提交 artifacts 在 `grading/entry/artifacts/`。UI 的 `score` 是官方归一化分数（0–1），`reward` 是官方原始 reward；grader 失败不会改变 Agent 的完成状态或交付物。
- 本地沙箱不启动任务 MCP 服务、不复制私有 `/app/tools`，因此 collect hook 或依赖服务的任务会保留 fidelity warning；分数仍是官方 verifier 对已导出 artifacts 的真实评分，但不等于完整 Docker 环境的端到端复现。
- SQLite checkpoint 在每个阶段切换和主执行工具轮次后保存 TaskState；当前不自动 resume。幂等重放只覆盖非 append 的 `write_file`，不会缓存通用 shell 命令。
- Package preflight 会刷新真实交付文件并检查空文件、缺失契约交付物、IFC schema、验证 error、Constraint Ledger 和显式 violated 约束；失败时阶段进入 `ABORTED`，不再进入 `DONE`。
- 本地 `python3` 强制使用 kaggle conda 环境，可能包含官方任务镜像没有的包（如 `ifcopenshell`）。任务说明与本地包探测冲突时，以干净任务镜像复核为准。
