# ci-retry

识别 GitHub Actions 托管 runner 未分配、失联以及 Artifact 创建请求超时导致的 CI 基础设施失败，并在源 workflow 结束后自动重跑失败的 job；`merge_group` 失败时通过 GitHub App token 重新加入合并队列。

```yaml
- uses: OlivOS-Team/ci-retry@v1
```

## 能力

- 只重试 `runner 未分配取消`（`The job was not acquired by Runner of type hosted ... after multiple attempts`）、`hosted runner 失联` 和 `Artifact 创建请求超时`（annotation 同时包含 `Failed to CreateArtifact` 与 `Unable to make request` / `ETIMEDOUT`；未找到归档文件、配额或权限等非瞬态错误不匹配），不重试真实失败、超时、手动取消、并发取消或包含 `pending` job 的运行。
- 源 run 失败（`failure`）或被取消（`cancelled`）时都会检查，因此没有聚合门控 job 的工作流也能识别可重试的基础设施失败。
- 校验提交新鲜度：`pull_request` 的 head 未更新且 PR 仍打开，`push` 的分支或标签仍指向同一个提交（支持附解标签）。
- 单个候选 job 调用 `rerun job`，多个候选调用 `rerun-failed-jobs`（同时重跑依赖它们的下游 job）。
- 默认最多尝试 10 次（按源 run 的 `run_attempt` 计算）。
- `merge_group` 的 `failed_checks` 移出记录确认后，通过 GraphQL `enqueuePullRequest` 重新入队（可配置）。
- 支持 `mode: merge_queue_removed`：监听 `merge_group` 的 `destroyed` 事件，在 PR 晚于源 run 完成才被移出队列时补做判定并重新入队。
- 不写死 workflow 名或 job 名：通过正则筛选参与判断的 job，项目差异放在调用方。
- 不要求调用方 checkout 仓库，脚本随 action 分发。

## 在 `workflow_run` 后自动重试

在默认分支上新增一个 workflow（`workflow_run` 总是从默认分支加载）：

```yaml
name: CI Retry

on:
  workflow_run:
    workflows: [Build]
    types: [completed]

permissions:
  actions: write
  checks: read
  contents: read
  pull-requests: read

concurrency:
  group: ci-retry-${{ github.event.workflow_run.id }}
  cancel-in-progress: false

jobs:
  retry:
    name: Retry runner acquisition failures
    if: github.event.workflow_run.conclusion == 'failure' || github.event.workflow_run.conclusion == 'cancelled'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: OlivOS-Team/ci-retry@v1
        with:
          source-run-id: ${{ github.event.workflow_run.id }}
          max-attempts: '10'
```

`workflows: [Build]` 替换为源 workflow 的 `name`。不传 `job-include-pattern` 时所有 job 都参与判断；如果项目有聚合门控 job（例如 `all-*-success`），用 `job-exclude-pattern` 排除，否则门控自身失败会被当成真实失败阻止重试：

```yaml
with:
  source-run-id: ${{ github.event.workflow_run.id }}
  job-exclude-pattern: '^all-.*-success$'
```

## 在 `merge_group destroyed` 后补判重入队

`workflow_run` 只在源 run 完成时触发一次；如果合并队列在稍后才移出 PR，会错过重新入队时机。可额外监听 `merge_group` 的 `destroyed` 事件（webhook 支持该 activity type，Actions 文档与 actionlint 目前只列 `checks_requested`）并在默认分支运行：

```yaml
name: CI Retry Merge Queue

on:
  merge_group:
    types: [destroyed]

permissions:
  actions: write
  checks: read
  contents: read
  pull-requests: read

jobs:
  retry:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: OlivOS-Team/ci-retry@v1
        with:
          mode: merge_queue_removed
          max-attempts: '10'
          app-client-id: ${{ vars.CI_RETRY_APP_CLIENT_ID }}
          app-private-key: ${{ secrets.CI_RETRY_APP_PRIVATE_KEY }}
```

该模式从事件的 `merge_group.head_sha` 反查失败的 merge_group 源 run，复用同一套失败分类与 `failed_checks` 移出校验；`reason: merged`、仍在队列中或包含真实失败的运行不会重新入队。

## 门控 job 内观察（可选）

在聚合门控 job 中调用 `mode: observe` 只输出判断结果、step summary 和 outputs，不触发重试，方便在 Actions 页面提前看到「将自动重试」：

```yaml
- name: Detect runner acquisition retry
  if: failure()
  continue-on-error: true
  uses: OlivOS-Team/ci-retry@v1
  with:
    mode: observe
    job-include-pattern: '^build-'
    job-exclude-pattern: '^all-.*-success$'
```

观察模式默认读取当前 run（`github.run_id`）；execute 模式需要提供 `source-run-id`（`workflow_run` 模板中为 `github.event.workflow_run.id`）。

## 输入

| 输入 | 默认值 | 说明 |
| --- | --- | --- |
| `mode` | `execute` | `execute` 判断并触发重试；`observe` 只输出判断结果；`merge_queue_removed` 在 `merge_group destroyed` 事件后补判并重新入队 |
| `source-run-id` | 空 | execute 模式必填（`workflow_run.id`）；observe 模式默认当前 run；`merge_queue_removed` 模式忽略 |
| `max-attempts` | `10` | 最大尝试次数（`run_attempt` 达到该值后不再重试） |
| `job-include-pattern` | `.*` | 参与判断的 job 名称正则，按行分隔，任一匹配即包含 |
| `job-exclude-pattern` | 空 | 排除的 job 名称正则，按行分隔，任一匹配即排除；优先于 include |
| `retryable-events` | `push,pull_request,merge_group` | 允许自动重试的触发事件子集 |
| `token` | `${{ github.token }}` | 需要 `actions: write`、`checks: read`、`contents: read`、`pull-requests: read` |
| `app-client-id` | 空 | `merge_group` 重新入队用的 GitHub App Client ID |
| `app-private-key` | 空 | 同上，GitHub App 私钥（secret） |
| `dry-run` | `false` | 只判断并输出计划动作，不调用重跑/入队 API |

正则会匹配 Actions API 返回的 job 显示名称（`job.name`），按 Python `re.search` 语义。多行输入中每一行一个正则。

## 输出

| 输出 | 说明 |
| --- | --- |
| `retryable` / `should-retry` | 是否满足自动重试条件（`true`/`false`） |
| `action` | 计划或执行的动作：`rerun`、`merge_queue_enqueue` 或 `none` |
| `reason` | 判定或执行原因 |

## `merge_group` 重新入队配置

需要启用合并队列的项目额外配置 GitHub App 的变量与密钥，并传入 action：

```yaml
- uses: OlivOS-Team/ci-retry@v1
  with:
    source-run-id: ${{ github.event.workflow_run.id }}
    app-client-id: ${{ vars.CI_RETRY_APP_CLIENT_ID }}
    app-private-key: ${{ secrets.CI_RETRY_APP_PRIVATE_KEY }}
```

未提供凭据时 `merge_group` 会判定为不可重试并跳过，不会报错。只有 `RemovedFromMergeQueueEvent.reason == failed_checks`、PR 仍为 OPEN、未在队列中、head 未更新且当前 head 的 `failed_checks` 次数未达到上限时才会重新入队。

## 权限与安全限制

- `workflow_run` workflow 必须位于默认分支，且 `workflow_run.workflows` 限定来源 workflow。
- 调用方需要授予 `actions: write`、`checks: read`、`contents: read`、`pull-requests: read`；`observe` 模式只需要只读权限。
- 不处理 `workflow_dispatch`、`schedule` 等事件；`retryable-events` 仅用于在 `push`、`pull_request`、`merge_group` 中收窄范围。
- 重试前会校验源 run 的提交是否仍是最新；过期运行（例如新提交已推进分支或 PR head）不会重试。

## 版本

- `v1` 是浮动主版本 tag，后续兼容修复会移动到最新的 `v1.x.y`。
- 需要固定版本时可使用 `@v1.x.y` 或完整 commit SHA。

## 本地测试

```bash
python -m pytest
```
