# ATR 多家族独立审阅评估：T-6681–T-6684 真实身份证据与分阶段结论

## 实现状态（2026-12-19，T-6702）

运行时身份采集已接入：reviewer rc=0 时，编排器从 dispatch 的 `session_id` 与 `~/.dsh/sessions` 会话日志解析 reviewer 和本轮 worker 的真实 `provider` / `model` / `family`，写入 `logs/reviewer_identity.json` 并回传 summary/review_report；缺失会话日志、reviewer `auto`/`unknown` provider、未知模型或同家族时均 fail closed（`independence` 不再是 cross-family）。`scripts/audit_reviewer_identity.py` 仍保持只读审计定位。T-6692–T-6695 已归档的旧回执未改写，其字段缺口见 T-6699 审计。

## 背景与实测证据

ATR 现有审阅链路由编排器派发单个 reviewer，并用配置文件路径推断审阅独立性。为核验历史运行是否真的做到了跨模型家族审阅，T-6688 新增了只读审计脚本 `scripts/audit_reviewer_identity.py`：它读取每次运行的 `logs/worker_dispatch.log`、`logs/reviewer_dispatch.log` 中的 session id，再到 `~/.dsh/sessions` 下的会话日志中解析 worker 与 reviewer 的真实 `provider` / `model`，按模型家族分类后给出 `verdict`。该脚本不写回任何运行目录；输入缺失或不可解析时返回 `unknown`，不会静默判成 `cross_family`。

对 T-6681–T-6684 四次运行执行只读审计（`python3 scripts/audit_reviewer_identity.py <loop_dir> --json`），实测结果一致：

| 任务 ID | 任务内容（摘要） | worker provider/model | reviewer provider/model | verdict |
|---|---|---|---|---|
| T-6681 | `tests/test_anchor_semantics.py` 陈旧期望修复 | `auto/deepseek-flash-jbxt` | `smaragents/gpt-6-astra` | `verdict=cross_family` |
| T-6682 | 新建 `docs/atr-auto-run-recovery.md` runbook | `auto/deepseek-flash-jbxt` | `smaragents/gpt-6-astra` | `verdict=cross_family` |
| T-6683 | 新建 `scripts/check_docx_tracked_numbers.py` 及测试 | `auto/deepseek-flash-jbxt` | `smaragents/gpt-6-astra` | `verdict=cross_family` |
| T-6684 | 新建 `scripts/check_docx_revision_identity.py` 及测试 | `auto/deepseek-flash-jbxt` | `smaragents/gpt-6-astra` | `verdict=cross_family` |

逐项实测身份证据：

- **T-6681**（run `run-31f877f2ba1e4c45af1b2958666f49e1`）：worker `auto/deepseek-flash-jbxt`，reviewer `smaragents/gpt-6-astra`，`same_family=false`，`verdict=cross_family`。
- **T-6682**（run `run-5ca6bacf7d14431fbb4a83c3181076f3`）：worker `auto/deepseek-flash-jbxt`，reviewer `smaragents/gpt-6-astra`，`same_family=false`，`verdict=cross_family`。
- **T-6683**（run `run-b62cfc0c981646f4b76ea3077942a1ab`）：worker `auto/deepseek-flash-jbxt`，reviewer `smaragents/gpt-6-astra`，`same_family=false`，`verdict=cross_family`。
- **T-6684**（run `run-2cc826a443814f5dbe3a52de6bc25b23`，round 2）：worker `auto/deepseek-flash-jbxt`，reviewer `smaragents/gpt-6-astra`，`same_family=false`，`verdict=cross_family`。

四次运行在真实会话日志层面均为 deepseek 家族（worker）对 gpt 家族（reviewer），确属跨家族；但审计脚本属于 T-6688 的独立复核工具，不能据此反推编排器在运行时已经采集并持久化了同等证据。运行时产出的 `logs/reviewer_identity.json` 与 `work_report` / `review_report` 中的 `reviewer_identity` 字段仍只记录派发时使用的 patch 路径和由文件名推导的 `independence`，不包含真实 `provider` / `model` / `session_id`。

## 当前限制

- **单 reviewer**：每轮只派发一个 reviewer，只产生一份审阅结论；不存在并发多审阅者，也无三票或多数表决机制。
- **无三票**：当前没有 3 家族独立审阅、5 并发取 3 有效票或 2/3 通过的机制；单票即决定本轮通过或退回。
- **independence 仅由 `reviewer.patch.yml` 文件名推断**：`_reviewer_patch_independence()` 只看绝对路径 basename 是否为 `reviewer.patch.yml`（判 `cross-family`）或 `fallback.patch.yml`（判 `fallback-same-family`），其他情况一律 `unknown`；它无法证明实际路由到的模型家族，patch 内容变更也不会被感知。
- **`reviewer_identity` 无真实 provider/model（也无 session_id）**：运行时写入的 `reviewer_identity` 只有 `patch`、`patch_basename`、`independence` 和日志路径证据，缺少真实 provider、model 与会话 session_id；`reviewer_identity` 的家族判断不是来自会话日志，也不能作为权重的密码学证明。
- **证据采集与裁决分离**：真实身份目前只在事后由只读脚本 `scripts/audit_reviewer_identity.py` 审计得到，未进入本轮审阅的实时 fail closed 判定；会话日志缺失、损坏或模型名无法归类时，运行时的 `reviewer_identity` 仍可能仅凭 patch 文件名给出 `cross-family`。

## 分阶段结论

**第一阶段：先做真实身份证据层。** 在评审启动/收口链路中采集并持久化真实 `provider` / `model` / `session_id` 证据（来自实际派发命令的 session id 及其会话日志或等价可信来源），写入 `reviewer_identity` 并贯穿 `summary.json` / `review_report.json`。证据缺失、不可解析或模型家族为 `unknown` 时必须 **fail closed**：不得声称跨家族独立审阅，不得用 `reviewer.patch.yml` 文件名替代真实身份证据；必要时阻止将该轮标记为独立审阅通过并升级处理。现有 `scripts/audit_reviewer_identity.py` 保持只读审计定位，并可作为运行时证据采集的对照与回归工具。

**第二阶段：再对 L2 与争议任务启用三家族独立审阅。** 仅在真实身份证据层可用并 fail closed 之后，对 L2 与争议任务启用 3 家族独立审阅：并发派发 5 个 reviewer，取 3 个有效票；达到 **2/3 通过** 才放行；若票型分裂、有效票不足或无法形成多数，则交 **第 4 家族** 复审或直接升级人工/更高层裁决。每个 reviewer 的身份证据与投票结果必须写入 **ledger**，保证可追溯、可复核与可回放。**A 型确定性门不投票**：文件存在、退出码、哈希、计数等客观确定性门按原判据执行，不纳入审阅投票，也不以审阅票数覆盖确定性门结果。

## 成本与风险

- **调用成本约 3-5 倍 reviewer 调用**：为拿到 3 张有效票需并发 5 个 reviewer，若触发第 4 家族或升级还会继续增加；同时带来时延、调度协调、并发配额与日志/ledger 存储开销，需按 L2 与争议任务范围控制成本，而非全量任务铺开。
- **同 provider 多模型只算家族独立**：家族独立性来自模型名归类，不保证权重来源独立；同 provider 多模型只算家族独立，不算权重独立。provider/model 为自报信息，需要持续用独立审计脚本核对，避免把路由别名或同源权重复用误判为独立。
- **gpt 家族观察名单**：当前 T-6681–T-6684 的 reviewer 全部为 `smaragents/gpt-6-astra`，审阅侧对 gpt 家族高度集中，存在单一家族可用性、版本漂移与同源风险；应将 gpt 家族列入观察名单，持续监控其版本、可用性与独立性表现，并在第二阶段的多家族池中减少对单一家族的依赖。
- **失败模式风险**：真实身份解析依赖会话日志格式与 `zstd` 解码，日志缺失或格式漂移会触发 fail closed；这会增加误阻断概率，需要配套清晰的恢复指引与可观测告警，而不是降级为静默放行。
