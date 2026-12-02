# 实验 137:philont 自进化能力在 AppWorld 上的对照(deepseek-v4.1-flash,榜单协议)

> **归属(2026-12-02 用户决定:"同意,迁到 philont 下")。** 这是 philont 的实验,不受 Philosophers `CLAUDE.md`(G1–G13)约束。
> 记录在此维护。运行中的脚本仍从原路径 `philosophers/experiments/137-appworld-ds-handmods/` 执行(运行中的 bash 脚本不能移动),
> 本目录的 `chain_ab.sh` / `launch.sh` 是其副本;运行器是 `philosophers/experiments/116-appworld/run_appworld.py`,
> 本实验对它加的 `--env-file` 补丁存为 `run_appworld.env-file.patch`。数据仍在 `philosophers/data/philont_live/appworld/`。

2026-12-01。问题:philont **现有的**自进化层(规则 / 技能 / playbook / case 在线写入并注入)相对"关闭自进化"有没有可测的增益?
同时给后续 RSI 回路(`philont-release/docs/design/rsi_harness_evolution.md`)一个有噪声带、有外部参照的起点。
**只比较自进化机制;plan、router、各道门在所有臂里完全相同**(用户 12-01 纠正:plan 是另一项能力,不是自进化)。

## 臂
| 臂 | 自进化 | 数据 | 题数 |
|---|---|---|---|
| cal | 无(裸 ReAct,run_appworld.py) | test_normal 前 42 题(与 10-12 的 react_test_normal_s0_ds 同题同序) | 42 |
| A | 关:每题全新记忆(`pfresh`) | test_normal(base_normal_{a..d})+ test_challenge(A_chal_{a..d}) | 168 + 417 |
| B | 开:`pstock` 在 test_normal 四个切片上各自在线积累(片内共享记忆);学完冻结,逐题覆盖进对应 1/4 test_challenge(`pfresh` + `--memory-db-ro`,实验 117 的 evolve-then-freeze 协议) | test_normal 学习 168 + test_challenge 417 | 585 |

同一份代码快照(`philont-base-1e3c646` = main@1e3c646)、同一份环境文件(`env.ds137`,模型 `neolink/deepseek-v4.1-flash`,端点
`https://vnet.neolink.com/api` Anthropic 协议)、任务内**不给判定器**、pass@1、超时 1200 s。评分 = AppWorld 单元测试(只在评估时用)。

## 目标核对
1. **被测部件与对照臂。** 部件 = philont 的学习层(回合收尾反思写 routing_rule / playbook / skill / case,
   后续回合按相关性注入)。对照臂 = A(同代码,每题全新记忆)。
2. **代价。** 记录每题秒数、token 与提示前缀字符数(`[memory-prefix] size=`),B 与 A 的差值就是学习层的提示代价。
3. **留出世界。** test_challenge(417 题):不参与任何设计决策。代码快照已冻结在 1e3c646;本实验期间不因 challenge 结果改代码。
   (外部榜单对 challenge 的公开数字只作参照。)其中 100 题另封存为 RSI 演化器的 sealed 池(`philont-evolve-sealed`)。

## Premise diagnostic
0. **问题存在吗。** 裸 ReAct 在 challenge 上的公开数字:PR #29(V4.1-Flash)TGC 72.7 / SGC 48.9;STRATA(V4-Flash,3 seed)TGC 39.8 / SGC 21.4;
   带"提交前核验"的 PR #32 TGC 80.6 / SGC 64.8。同模型族的 challenge 成绩跨度 40–81,说明有空间;
   但 117 已测过 philont 学习层冻结迁移只有 +4(10:6)。本实验量的就是这个增量在 V4.1-Flash 上有多大。
1. **前提。** (a) B_learn 结束后记忆库里确有可用内容(规则 / 技能 / case 数 > 0);(b) 这些内容在 challenge 回合被注入(`routing-inject` /
   `skill-funnel` 日志行,`memory-prefix` 字符数大于 A);(c) 模型名变更没有改变基线水平(cal 臂检验)。
2. **诊断与判据(预注册)。**
   - cal:同 42 题 10-12 的 ReAct = 35/42。新模型名下通过数在 31–39 之间视为"同一水平";超出则本实验所有结果只与同跑的 A 臂比,不与 10 月数字或榜单数字比。
   - 前提 (a)(b):B_learn 完成后立即统计记忆库条目数,并在 B_chal 日志里数注入行数;任一为 0,则 B−A 的差只能解释为噪声或前缀长度效应。
   - 主读数:test_challenge 上 B − A 的 TGC 与 SGC,按同题配对计 win:loss。判"有效"需同时满足 TGC ≥ +3 点、配对 win:loss ≥ 2:1;
     否则记"未测出"。n=1 次运行,**任何结论标探索性**;若要定论需 3 次且按 Fragility 打乱顺序。
3. **共变量。** 提示前缀长度(B 的记忆注入使其变长)、每题耗时、是否撞 1200 s 墙钟、网关 429 次数:逐臂记录;
   并行进程数(基线 4 + A 4 + B 4,可能触发限流)记录各臂 429 计数,撞墙钟的题单独统计,不并入失败。
   **判定器泄漏**:`aw --help` 会打印 `aw --accept`(调用单元测试),任务提示里没给但 agent 能发现。开跑时检查过已有运行均未调用;
   分析时逐题检查 `aw --accept` / `aw --help` 的调用,用过的题单独标出,主读数报含与不含两种。

## Setup notes(环境接线,不是对被测机制的修正)
实验开始前为让运行器能连上网关而做的四处改动,全部与被测的自进化机制无关,也没有看过任何结果后再改:
1. systemd 工作目录路径含 `..` 被拒(报 "Access denied"),改为规范化绝对路径;
2. 网关上模型名 `deepseek-v4.1-flash` 已 404,只有 `neolink/deepseek-v4.1-flash` 可用,新建 `env.ds137`;
3. `.env` 里 `PHILONT_MCP_BROWSER=1` 会给 agent 多挂 25 个与 AppWorld 无关的工具,在 `env.ds137` 里关掉(环境文件优先于命令行);
4. `run_appworld.py` 增加 `--env-file` 参数。
(迁出 Philosophers 后不再适用其 G4 修正预算;保留记录以便复现。)

## Dev fixes
(无。)

## 运行方式
`chain_ab.sh` 以 systemd transient 服务运行(`aw137-chain`),每个运行器按 tasks.jsonl 断点续跑;里程碑写
`data/philont_live/appworld/logs/chain137.log`,结束标记 `CHAIN137_DONE`。基线 `base_normal_*` 由 `launch.sh` 单独启动,已在跑。
分析脚本跑完后补;只用 tasks.jsonl 的 `success` / `sec` 与各臂日志计数。

## 参考(均为检索所得,未复现)
- StonyBrookNLP/appworld-leaderboard PR #29(ReAct,V4.1-Flash)与 #32(提交前核验,1017 版),均未合并;
- STRATA arXiv 2610.19386 Table 1(V4-Flash 无记忆 ReAct 与记忆方法,3 seed,在线积累协议);
- 实验 116 / 117 / 118 的 RESULTS.md。

## 进度(2026-12-02 10:46,中期,非结论)
- cal:38/42(预注册区间 31–39 内,同一水平)。
- A:test_normal TGC 82.1 / SGC 69.6;test_challenge TGC 78.2 / SGC 60.4(n=1)。
- B:学习阶段 4 片完成(冻结库各约 2.3 MB);challenge 356/417。同题 356 题 A 78.9 vs B 78.1,配对 B 胜 32 : 负 35。
- 判定器泄漏检查:所有运行日志中 `aw --accept` / `aw --help` 调用为 0。
- 主模型调用超时与主模型输出截断:A 的 585 题中均为 0(截断行全部来自 `[aux-llm]`)。

## B2(2026-12-02 追加,探索性)
B 的分析发现 aux 技能挑选器只看消息前 1200 字符,AppWorld 指令从第 2129 字符开始,召回从未看到任务(RESULTS.md)。
main 已修(db6ba7b:2400 字符内整段给,更长的保留头 600 + 尾 1800)。B2 = B 原样重跑,快照换成 1e3c646 + db6ba7b
(`philont-base-1e3c646-recallfix`,本地提交 155bb18),其余全同;`chain_b2.sh`,systemd 单元 `aw137-b2`。
读数:B2 − B(修复在有学习记忆时的作用)。A 同样经过这个挑选器(在自带技能里选),所以 B2 − A 混有修复本身的作用;
要干净的"自进化增益"需同快照的 A2。判据沿用主读数(TGC ≥ +3、配对 ≥ 2:1),n=1,探索性。
