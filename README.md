# Astraea Harness UI

`astraea-harness-ui` 是独立的本地测试台：在浏览器中配置模型与任务，使用 `astraea-agent` 的真实 Runtime 和模型调用完成执行，并可选地在 Agent 结束后运行官方 PLE grader。

Agent 与 grader 处于不同阶段：Agent 不能读取 `tests/` 或评分器；评分阶段只接收按官方契约导出的交付物，并在独立 verifier 容器中运行原版 grader。

## 目录布局

推荐将两个仓库与上游 PLE 工具克隆为同级目录：

```text
astraea/
├── astraea-agent/
├── astraea-harness-ui/
├── ple/
└── ple-dev-tasks/
```

`astraea-harness-ui` 通过相对路径查找 `../astraea-agent/src`、`../ple-dev-tasks/tasks` 和 `../ple`，不依赖个人绝对路径。

## 启动

要求 Python 3.12+，并安装 `astraea-agent` 的依赖：

```bash
cd astraea-harness-ui
python3 server.py --host 0.0.0.0 --port 8765
```

也可以使用启动脚本；如需指定解释器：

```bash
ASTRAEA_UI_PYTHON=/path/to/python ./run.sh
```

浏览器打开 `http://localhost:8765`。API Key 只驻内存，不写入浏览器本地存储或运行产物。

## 架构

```mermaid
%%{init: {"themeVariables": {"fontSize": "10px"}, "flowchart": {"htmlLabels": true, "nodeSpacing": 16, "rankSpacing": 26, "curve": "basis"}}}%%
flowchart TB
    Browser["Browser UI"] -->|"HTTP / SSE"| Server["harness-ui Server"]
    Server --> Runner["AgentRunner"]
    Server --> Local["LocalSandboxTransport<br/>debug only"]
    Local --> Sandbox["Host Sandbox"]
    Runner --> Local

    Runner --> Observer["Observer / Audit"]
    Observer --> Audit["JSONL Audit"]
    Observer --> Meta["run.json / run.metadata"]
    Audit -.-> Server

    Server --> Export["Artifact Exporter"]
    Export --> Replay["eval --artifacts"]
    Replay --> Harbor["Harbor Verifier"]
    Harbor --> Results["results.json"]
    Results -.-> Server

    Eval["Official eval/run.py"] --> Serve["Harness Container"]
    Serve -->|"PLE protocol"| Task["Official Task Container"]
    Task --> Verifier["Verifier Container"]
```

## 主要功能

- 三栏 AI IDE 工作台：运行配置、模型/工具时间线、事件检查器与 Raw JSON。
- 全局与 Requirements / Plan / Execute / Verify / Repair 五阶段独立推理强度。
- Auto / Force Strict / Off 结构化输出模式，以及 provider 不支持时的受控降级。
- 本地目录沙箱：复制任务输入，不硬链接源文件；`/app/files`、`/filesystem`、`/workspace` 共享同一份 canonical world，文件读取与 Agent 统一使用 PLE 协议 10 MB 上限。
- Exec 默认工作目录为 `/app`；shell 命令、Python 脚本源码、stdin/heredoc、导入模块、`python -c` / `python -m` 以及通过 `sys.executable` 启动的嵌套子进程都会统一翻译虚拟绝对路径，复合命令和管道也受支持；输出中的宿主路径会还原为虚拟路径。命令超时按进程组终止，文件工具拒绝逃逸 sandbox 的符号链接。该模式仍以宿主权限运行，不是安全隔离边界。
- 每个 run 写入 `runs/<run_id>/run.json` 并发出 `run.metadata` 审计事件，记录 Agent/harness commit、Agent 版本、配置 SHA-256、Python 版本、模型与关键预算；不包含 API Key 或 Base URL。
- 流式生成状态与真实工具执行状态分开显示；顶部工具统计只计已执行调用。
- Agent 完成后自动或手动进入官方评分阶段，回传归一化 `score`、原始 `reward`、grader 类型和日志路径。
- grader 失败不会改变 Agent 的完成状态或交付物。

## 官方评分

启用后会依次执行：

1. 按任务 `task.toml` 的声明交付物建立 baseline；
2. 导出新建、修改或删除的交付物；
3. 生成 `final_message.md`、`deleted.txt`、`manifest.json` 等官方 artifacts；
4. 调用 `ple/eval/run.py --artifacts`；
5. 由 Harbor 在独立容器运行原版 verifier。

评分日志位于 evaluator `--out` 之外的 staging 根目录，运行结束后镜像到 `grading/official/grader.log`，保持 evaluator 输出目录在启动前为空。evaluator 非零退出时，UI 错误信息保留退出码和原始 log tail；Agent 的 completed、blocked、budget_exceeded、cancelled、error 终态与 grader 结果分开回传。

本机需要可用的 `uv`、Harbor 和 Docker daemon；`rubric` / `checks-judge` 还需要 judge 配置。结果保存在：

```text
runs/<run_id>/run.json
runs/<run_id>/official-grade.json
runs/<run_id>/grading/official/results.json
runs/<run_id>/grading/official/grader.log
runs/<run_id>/grading/entry/artifacts/
```

为避免 `runs/` 的 `.gitignore` 触发官方 artifact review 拒绝，导出和 replay 使用系统临时目录中独立、私有的 Git 工作树外 entry；评分结束后将完整 entry 与官方输出镜像回上述 `runs/<run_id>/grading/` 路径，并清理临时目录。

本地沙箱不会启动任务 MCP 服务或复制私有 `/app/tools`。依赖这些服务的任务会保留 fidelity warning；分数是官方 verifier 对已导出 artifacts 的真实评分，但不等于完整 Docker 环境的端到端复现。

## 官方 Docker 本地测试

需要验证完整容器路径、cwd、任务依赖或 MCP 时，仍以官方 `ple/` 评测为准：

```bash
uv run python eval/run.py ../astraea-agent \
  --env-file ../local.env \
  --tasks-dir ../ple-dev-tasks/tasks \
  --tasks data-center-site-model \
  --trials 1 --attempts 1 --no-export
```

任务镜像按 `environment/` 内容 hash 缓存；每次 run 新建容器，结束后删除容器。`submission.yaml.install` 可在 harness 镜像构建时联网装库，task 容器运行时只能使用镜像预装或离线 vendor 的依赖。

## 安全边界

- 本地沙箱仍以宿主用户权限运行 shell，**不是安全隔离边界**，只用于可信任务。
- 文件 API 会拒绝解析后逃逸 sandbox 的符号链接；命令超时会杀死整个进程组；模型 endpoint、API Key、Token 等敏感环境变量不会进入沙箱子进程。
- 官方 PLE task 容器由 `ple/eval/run.py` 链路提供。
- `runs/`、`.env*`、虚拟环境、日志、数据库和缓存均已加入 `.gitignore`。
- 不要提交 API Key、Token、`local.env`、审计日志、grader 产物或任务答案。

## 测试

```bash
python3 -m pytest tests -q
python3 -m ruff check .
```

## License

本项目使用 [Apache License 2.0](LICENSE)。
