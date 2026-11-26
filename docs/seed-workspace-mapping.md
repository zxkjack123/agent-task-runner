# 播种前置：把 PM 卡映射到真正拥有文件的仓

- 日期：2026-11-16
- 上游：`docs/continuous-task-processing-plan.md`（L0 施工分层）。PM #5625
- 结论一句话：**不要用 `project_locations` 直接播种**。先跑 `seed_workspace_mapper.py`，只有 `OK` / `REDIRECT` 才允许打 `autonomous` 标签。

## 1. 事故形状（2026-11-16 首轮播种）

按"文档/配置类"给 5 张卡打了 `autonomous`（5331 / 5403 / 5416 / 5424 / 5425，均属 COPILOT-AGENTS 项目），派发按项目登记位置解析 workspace。结果：

| 卡 | 首轮结果 | 真实情况 |
|---|---|---|
| T-5331 | preflight 拒绝：`跨仓库任务缺少 workspace: 指令` | 正确拦截——notes 同时指向 3 个仓 |
| T-5403 | 已开跑后人工中止 | 目标是 preset 写作规范，presets 不在该仓 |
| T-5416 / 5424 / 5425 | 被 workspace 互斥挡在 queued，人工置 cancelled | 目标准确位置未定 |

**根因**：`~/opt/copilot-agents/skills` 是**符号链接**到 `~/opt/dsh-content/skills`。迁移提交为 `copilot-agents` 的 `c92609c0`（"refactor(skills): 技能迁出到 dsh-content，本仓不再跟踪 skills/"，标记 #T-5603），`dsh-content` 侧由 `99d4ba1` 初始导入。派到 `copilot-agents` 的 worker 会经过软链改到另一个仓的文件，外层 commit 却记在错误的库里。另：`copilot-agents/presets` 根本不存在，presets 在 `~/opt/dsh-pack/presets`。

## 2. 四个判定

| 判定 | 含义 | 是否允许播种 |
|---|---|---|
| `OK` | 全部路径被目标仓跟踪，且不经过符号链接 | 允许 |
| `REDIRECT` | 路径经符号链接才到真实仓，workspace 必须写**真实仓** | 允许（用 `repo` 字段） |
| `SHADOW` | 路径在目标仓未被跟踪，但别的仓跟踪同名文件 | **禁止**，先人工定 owner |
| `NEED-WORKSPACE` | 跨多仓 / 只有仓根 / 待新建文件 / 不在任何仓 | **禁止**，先补 `workspace:` 指令 |
| `NO-PATH` | notes 里没有可解析的绝对路径 | **禁止**，卡不可自动播种 |

## 3. 用法

```bash
cd /home/gw/opt/project_management
.venv/bin/python scripts/seed_workspace_mapper.py --task-ids 5331,5403      # dry-run
.venv/bin/python scripts/seed_workspace_mapper.py --task-ids 5403 --apply   # 只对 OK/REDIRECT
.venv/bin/python scripts/seed_workspace_mapper.py --self-test               # 离线夹具
```

`--apply` 只写入两件事：notes 追加一行 `workspace: <真实仓>`（幂等）、tags 追加 `autonomous`。

## 4. 这批卡的实际 dry-run 结果（2026-11-16）

```
T-5331  NEED-WORKSPACE   路径跨 3 个仓：copilot-agents | docx-mcp | dsh-content
T-5403  REDIRECT         repo=/home/gw/opt/dsh-content（经 skills 软链）
T-5416  NEED-WORKSPACE   notes 只给出仓根，未指向具体文件
T-5424  NEED-WORKSPACE   同上
T-5425  NO-PATH          notes 里没有可解析的绝对路径
```

**5 张卡没有一张可以直接播**——这反过来证明首轮播种是抢跑。可播的前提是先把卡写到"指得到具体文件"的精度。

## 5. 变异记录（测试是否真的会红）

`--self-test` 的 4 个语义变异（2026-11-16 实跑）：

| 变异 | 结果 |
|---|---|
| M1 `is_tracked` 恒 `True` | KILLED（NEED-WORKSPACE 分支发出 `OK`） |
| M2 去掉 `REDIRECT` 分支 | KILLED（软链路径被判 `OK`） |
| M3 `apply` 去掉幂等判断 | KILLED（notes 重复追加 `workspace:`） |
| M4 去掉"仅仓根"守卫 | 首轮 **SURVIVED** → 补一条 `root_only` 夹具后 KILLED |

## 6. 已知边界

- 只在 `~/opt` 与 `~/work/projects` 下找同名副本。其它根（如 NAS、`~/Nutstore Files`）不搜，判 `NEED-WORKSPACE` 交人工。
- 不处理"卡里写相对路径"的情形，一律 `NO-PATH`。
- 不判断卡的内容是否适合自动执行（那是播种边界，不是映射问题）。

## 7. AC 四槽（输入标准）

自动任务卡的 `acceptance_criteria` 每条必须同时具备四个槽位，否则不能视为可机检验收：

1. **目标路径**：唯一、可追溯的相对 workspace 或绝对路径；不得只写“文中”“产出文件”。
2. **字面锚**：目标中将出现的确切文本（至少 6 个字符，用中文引号或反引号包住）或 token 列表；不得写“包含必要内容”。
3. **关系**：可执行关系，例如 `>=N 出现`、`== 0 不出现`、`exit 0` 或 `字段 == 值`。
4. **阈值**：整数阈值（`>=1`、`==0`、N 行/N 处）；不得写“若干”“适量”。

优先使用以下五种形态：`grep -c "<字面锚>" <路径> >= N`、`grep -c "<字面锚>" <路径> == 0`、`<路径> 存在且非空`、`<命令> 退出码为 0`、`<路径> 中 <节标题> 下含 "<字面锚>"`。确实无法提供字面锚时，必须写 `[人工判据] <判什么>；判者：<评审者角色>；通过条件：<可复述的一句话>`；人工判据不计入完成判据，且不得超过该卡 AC 总数的三分之一。

**正例**

- `grep -c "window=true" reports/cron-status.txt >= 3`（路径、字面锚、关系、整数阈值齐全）。
- `reports/边界评审.md 中 ## 结论 下含 "单一消费者"`（章节定位与内容锚齐全）。

**反例**

- `报告内容完整且正确`（无目标路径、字面锚、关系和阈值）。
- `产出文件包含必要内容`（路径不唯一，且“必要内容”不是可检验字面锚，也没有关系/阈值）。
