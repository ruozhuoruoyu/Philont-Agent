# 实验 137 结果:philont 自进化层在 AppWorld test_challenge 上(n=1,探索性)

2026-12-02。全部数字来自一次运行,**结论只是探索性的**(预注册:定论需 3 次并打乱顺序)。
分析脚本 `analyze.py`(只读 tasks.jsonl 与 stdout.log,不调用模型)。
本文件刻意不列 test_challenge 的任务 / 场景编号:其中 100 题是 RSI 演化器的封存池,提出器不得见到。

## 主读数(预注册判据:TGC ≥ +3 点且配对 win:loss ≥ 2:1)

| | TGC | SGC(139 场景) |
|---|---|---|
| A(每题全新记忆) | 78.2 | 60.4 |
| B(test_normal 四片在线学习后冻结) | 76.7 | 54.7 |
| B − A | −1.5 | −5.7 |

- 同题配对:B 胜 38、负 44(双侧符号检验 p ≈ 0.58)。**判定:未测出增益。**
- 按难度:难度 1(72 题)A 87.5 → B 91.7(4:1);难度 2(150 题)80.0 → 76.7(9:14);难度 3(195 题)73.3 → 71.3(25:29)。
- 按冻结片(每片用对应 1/4 学到的记忆):a 片 89 → 89(5:5);b 片 76 → 69(11:18);c 片 83 → 87(12:8);d 片 78 → 75(10:13)。
  差异集中在 b 片,见下文"为什么"。
- SGC 的 −5.7:A 全对而 B 弄坏的场景 21 个(a 3 / b 7 / c 4 / d 7),反过来 B 全对而 A 没全对的 13 个。
  场景级读数对单题翻转更敏感,方向与 TGC 一致,幅度在单次运行的噪声范围内。
- 参照:cal 臂(裸 ReAct,同 42 题)38/42,在预注册区间 31–39 内。A 在 test_normal 上 TGC 82.1 / SGC 69.6。

## 前提检查

**(a) 学到了什么。** 四个冻结库(B_learn_{a..d}/memory/frozen.sqlite):

| 片 | 新学技能(非随包,全是 draft) | playbook | 新路由规则 | case | 事实 |
|---|---|---|---|---|---|
| a | 20 | 0 | 1 | 1 | 150 |
| b | 17 | 1 | 0 | 0 | 152 |
| c | 17 | 1 | 0 | 0 | 154 |
| d | 25 | 2 | 0 | 0 | 185 |

- 路由规则 14 条全部是随包自带的 `auto:bundled:*`(A 臂同样有),学到的只有 a 片 1 条。
- 事实绝大多数是 `self` / `system` 命名空间的簿记;另有少量把**单题的个人信息**存成了长期事实
  (如 `user.roommates`、`project.dinner_bill_split`)。AppWorld 每题是不同的"主人",这类事实跨题有害;
  本次 B_chal 中 `get_fact` / `search_facts` 调用为 0,所以没有实际读到,但这是一处跨任务污染隐患。
- 新学技能的 `use_count` / `success_count` 在学习阶段几乎全为 0:写下了,但没有被用过、也没被验证过。

**(b) 是否被注入。** 是,但只以提示前缀的形式:
- 每题都有 `[skill-funnel] offered 6 skill(s)` 与 `[routing-inject]`(两臂都有,A 臂提供的是随包技能)。
- 提示前缀 `[memory-prefix] size=` 平均:A 6 781 字符,B 12 420 字符(**+83%**)。
- 模型主动调用 `use_skill`:B 417 题中 7 次,A 0 次。记忆几乎只通过"多读一段文字"影响行为,
  对应 priors 里"散文是最弱的形式、记忆要通过候选集起作用"(exp 104 / 113)。

## 为什么没有增益:技能召回从未看到任务本身

B 每一片里,几乎所有题收到的是**同一组 6 个技能**:同一组合在 a / b / c / d 片分别出现 35 / 38 / 94 / 66 次
(另有少量轮换)。例:b 片学习集以 spotify / venmo / simple_note 为主,而 b 片对应的 challenge 题有 89/105 是
amazon 题;b 片每道题都被塞进 `spotify-playlist-artist-song-count-extremum`、`appworld-spotify-login-and-paginate`
等 spotify 技能。b 片正是 B 输得最多的一片(11:18)。

原因在代码里:aux 相关性挑选器(`server/src/skill_relevance_llm.ts`,快照 1e3c646)只把用户消息的
**前 1200 字符**交给模型(`query.slice(0, 1200)`),而 AppWorld 的任务模板是 2 136 字符的固定前言,
真正的任务指令从第 2 129 个字符才开始。挑选器在每道题上看到的都是同一段前言,于是按"前言最像什么"
挑出一组固定技能——这在效果上就是 exp 103 / 112 证明有害的"全局 top-N 召回"。
日志里的 `[recall-query] raw="I am your supervisor, …"` 也印证了召回查询只是前言开头。

这是 philont 的一处缺陷(长前言、指令在后的消息都会中招),不是 AppWorld 特有的;修它不属于本实验
(本实验期间代码冻结),记录在此,交 RSI 提出器或单独修复决定。

## 输掉的题看起来是什么样

逐题读了 b 片几道 B 输、A 赢的 amazon 下单题(折扣下单、按 SimpleNote 清单下单):
- A 约 27 步、5–6 分钟完成,计划各单元按序关闭并调用 `complete_task`;
- B 约 55 步、9–13 分钟,同样的计划单元反复重试,最后一个单元判 `task-completion=FAILED` 或"partly complete",
  订单没有创建(失败需求:`assert there is 1 new amazon.Order`)。
- B 的日志与计划轨迹里没有引用那些 spotify 技能的具体内容,所以**不能断言是哪条记忆把它带偏**;
  能确定的只是:B 多读了约 5.6k 字符与任务无关的技能 / playbook 文本,而且在 b 片输多赢少。
- B 输题的失败需求以"订单 / 支付记录未按要求创建"和"答案不匹配"为主,与 A 的失败类型相同,没有新的失败类型。

## 共变量

| | A | B |
|---|---|---|
| 平均每题秒数 | 389 | 365 |
| 撞 1200 s 墙钟(≥ 1150 s) | 0 | 0 |
| 未调用 `complete_task` | 18 | 16 |
| 假完成(声称完成但判错) | 79 | 89 |
| 网关 429 | 0 | 0 |
| `aw --accept` / `aw --help`(判定器泄漏) | 0 | 0 |

## 结论(探索性)

1. philont 现有自进化层在 AppWorld challenge 上没有可测增益(−1.5 TGC,38:44),与 exp 117 的 +4(10:6)同在噪声内。
2. 学习层确实产出了内容并注入了提示,但内容是从未验证的 draft 技能,注入方式是不看任务的固定召回。
   本实验测到的是"固定召回 + 散文注入",不是"按任务召回"。
3. 下一步候选(交 RSI 演化器,按其门评估,不在本实验内改):召回查询应覆盖任务指令(而不是消息前 1200 字符);
   这正是演化面里 `skill_recall_relevance` / `skill_recall_no_fill` 两个开关所管的环节。
4. 单题个人信息被存成长期 `user.*` 事实,是跨任务污染隐患,应在抽取或准入层拦下。

## B2 (2026-12-03, exploratory, n=1): recall fix does not make learned memory pay off

B2 = arm B rerun on snapshot 1e3c646 + db6ba7b (the aux skill selector now sees the AppWorld instruction).
Premise held: the selector's offered skill sets per task went from 23 distinct sets (top set on 93 of 417 tasks)
in B to 64 (top set on 58) in B2.

| comparison on test_challenge (417 tasks) | TGC | SGC | per-task wins:losses | one-sided p |
|---|---|---|---|---|
| B2 vs B | 76.7 -> 76.7 (+0.0) | 54.7 -> 54.7 | 47:47 | 0.54 |
| B2 vs A | 78.2 -> 76.7 (-1.4) | 60.4 -> 54.7 | 39:45 | 0.78 |
| B vs A (for reference) | 78.2 -> 76.7 (-1.4) | 60.4 -> 54.7 | 38:44 | 0.78 |

False completion: A 18.9%, B 21.3%, B2 20.9%. Pre-registered criterion (TGC >= +3 and paired >= 2:1) fails on
both readings. The selector now sees the task and offers different skills to different tasks, and the learned
memory still adds nothing on held-out challenge tasks. A2 is not needed: it would isolate the fix's effect in a
fresh-memory arm, and with B2 = B the fix has none to isolate where learned memory is present. This is the
production finding of 12-01 again on a benchmark: the self-learning layer learns content, the score comes from
mechanisms. It is why the RSI evolver changes mechanisms (code) rather than memory.
