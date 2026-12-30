# 参与 labmon 开发（合作开发者指南）

本文面向**外部贡献者与组内合作开发者**（仅提 PR + 过 Codex 审查）。维护者内部总控、分诊与部署流程见 [`AGENTS.md`](AGENTS.md) 与 [`docs/dev-workflow.md`](docs/dev-workflow.md)。公共红线（职责边界、脱敏、唯一实现、测试棘轮、文档五件套、中文文案与去 AI 味）统一以 [`AGENTS.md`](AGENTS.md) 为准，本文仅列合作者差异与速查。

## 1. 合作边界与权限

- **提交路径**：默认 **Fork → 提 PR 到 `SmallSpider0/labmon-open` 的 `main`**；受邀协作者也可在本仓建特性分支提 PR。`main` 已启分支保护（PR + 1 Approve + `tests (3.11)` / `worker-py38` 全绿；新提交作废旧 Approve）。
- **职责分工**：合作者负责把 PR 做到 **CI 全绿 + Codex 意见清盘**；Approve、squash 合并与部署由维护者处理。
- **不做的事**：不直推 `main`、不跑 `gh pr merge`、`tools/issue_watch.py` 或 `tools/deploy.py`、不连真机与生产看板。
- **自动请审**：
  - 协作者（`OWNER` / `MEMBER` / `COLLABORATOR`）同仓非 Draft PR 开启或推新提交后，CI 与 [`.github/workflows/codex-auto-review.yml`](.github/workflows/codex-auto-review.yml) 并行触发，自动以维护者身份发单行 `@codex review`（同 `head_sha` 去重，不耗个人额度）。半成品先开 Draft；推送前先查 `gh pr view <N> --json mergeable,mergeStateStatus`，有冲突先变基。
  - 外部或 Fork PR 不注入 `CODEX_REVIEW_PAT`、不自动触发请审；CI 需维护者批准运行，绿后由维护者手动评论 `@codex review`。
- **PR 模板**：[`.github/pull_request_template.md`](.github/pull_request_template.md) 标有“维护者填写 / 外部合作者可略”的项可留空，小改动或纯文档可简填影响清单。
- **先参考成熟项目**：新功能、核心机制、调度/推演、权限或重要交互先按 [`docs/interactions.md`](docs/interactions.md#先参考现有成熟项目设计)调研成熟开源项目并写清借鉴与取舍。

## 2. 本地离线校验

本地命令与 CI（[`.github/workflows/checks.yml`](.github/workflows/checks.yml)）对齐，全程离线隔离。

- **环境**：Python ≥ 3.11（内置 `tomllib`，零第三方运行时依赖）、Node.js（`tests.test_pages`，CI 用 Node 22）、`flake8`。
- **Python 3.8 兼容**：改动 `labmon/labmon_worker.py`、`labmon/labmon_ephemeral.py`、`labmon/labmon_agent.py`、`labmon/worker/*.py`、`labmon/probe.py`、`labmon/state.py` 时，保持 Python 3.8 标准库兼容（避开 `match`、导入时求值的 `list[str]`、`str.removeprefix`）。

```bash
python3 -m pip install -e . flake8
python3 tests/run.py pre-pr                     # 提 PR 前一键预检（空白/棘轮/flake8/类型/py38_smoke/快测）
python3 tests/run.py --size small,medium        # 日常快跑
python3 tests/run.py --size all --slowest 20    # 全量回归
python3 tests/run.py sim --seeds 20 --steps 8   # 确定性多机模拟
```

- **Windows 边界**：无需借道 WSL `/mnt/<盘符>`（9P 慢且易锁文件）。原生 Windows 跑 `python -m flake8 --select=F --max-line-length=200 labmon tools` 与改动涉及模块单测（改页面加 `tests/test_pages.py`），Linux 全量由 CI 兜底。确需 WSL 复现时请克隆到 WSL 原生 ext4 目录。
- **改动远端 worker / 探针 / `state.py`**：本地有 Python 3.8 时加跑 `python3.8 -IBS tools/py38_smoke.py` 与 `python3.8 -m py_compile labmon/state.py tools/issue_watch.py`。
- **改动页面**：跑 `python3 tests/run.py tests/test_pages.py`（Node DOM 桩）。编码代理严禁启动本机或无头浏览器；视觉验收由总控内置浏览器或人工按 [`tests/pages/README.md`](tests/pages/README.md) 完成。

## 3. 提 PR 必核摘要

完整条款见 [`AGENTS.md`](AGENTS.md#只守真会出事的规则) 与 [`docs/workflow/review.md`](docs/workflow/review.md#审查清单18-条)，提 PR 前核对 6 项：

1. **职责边界**：不平台化实验代码、环境、源码快照/哈希或池内依赖编排（归 [`skills/lab-experiments/SKILL.md`](skills/lab-experiments/SKILL.md)）。
2. **公开脱敏**：仅用合成数据与离线预览，禁提交真实主机/池/项目/人名/地址/凭据/生产日志/私有报告编号。
3. **唯一实现与能力声明**：动手前查 [`docs/concepts.md`](docs/concepts.md)，新取代旧同提交删旧；主机新功能在 `labmon/caps.py` `FEATURE_NEEDS` 声明并过 `tests/test_caps_ratchet.py`。
4. **测试防膨胀与条件先拆**：继承三尺寸基类、单方法 ≤ 60 行、过 `tests/test_suite_ratchet.py`；`labmon/` 函数按[增量复杂度](docs/workflow/review.md#审查清单18-条)判定是否先拆，豁免须限期登记。
5. **文档五件套**：可见行为/交互/权限变动核 `docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`labmon/overview_js/help.js`；入口/部署/模块变动核 `README.md`；介绍页图文同更、删旧控长。
6. **全中文与去 AI 味**：遵循 [`AGENTS.md`「语言」](AGENTS.md#语言)。

## 4. 配合 Codex 审查

- 协作者非 Draft PR 由自动请审触发，不再常规手发 `@codex review`；仅未自动触发、外部 PR 或限额恢复时单发仅含 `@codex review` 的评论。PR 正文与普通评论禁写带 `@` 的 codex 字样。
- **P1/P2 属实 → 同模式全仓扫查**：`/usr/bin/grep` 扫同类调用、分支与文档一次修齐并补失败测试，回复写明检索范围。不属实写依据，不降需求不关测试。
- **线上 P2 / 返工熔断 / 独立复核**：规则见 [`AGENTS.md`「审查要点」](AGENTS.md#审查要点) 与 [`docs/workflow/review.md`](docs/workflow/review.md#完整审查清单与兜底审查流程)（无需本地 Codex CLI；达到 0 P0 + 0 真实可触发业务 P1 即可推送终审）。
- **免重审**：无冲突变基且 `git range-diff` 不变时在 PR 评论说明即可。

## 5. AI 编程助手开场提示

```text
当前处于 labmon 合作开发者模式（仅提 PR + 过 Codex 审查）。
请先阅读 CONTRIBUTING.md，并遵守 AGENTS.md、docs/concepts.md 与离线测试要求。
在独立特性分支完成改动、补齐失败测试与受影响文档，跑通 python3 tests/run.py pre-pr，并按 .github/pull_request_template.md 整理 PR。
不要直推 main，不要执行 gh pr merge，不要运行 tools/issue_watch.py 或 tools/deploy.py，也不要连接真实服务器或看板。
```

延伸：[`README.md`](README.md) · [`docs/concepts.md`](docs/concepts.md) · [`docs/interactions.md`](docs/interactions.md) · [`docs/workflow.html`](docs/workflow.html)
