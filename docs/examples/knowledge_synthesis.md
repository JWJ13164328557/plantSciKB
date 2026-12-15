> 示例：用 3 篇构造的论文（`ms-ex1..3`，非真实文献）在规则法下生成，展示共识 / 冲突 / 开放问题的格式。有 LLM 凭据时还会多一节"概况"，条目由模型归纳、经本地校验。

# 知识综述：激素与信号转导（`hormone-signaling`）

> 自动生成于 （示例） · 方法：规则法（未调用 LLM） · 论断池 4 条（本文证明 3 / 作者推测 1），来自 3 篇论文，其中 LLM 结构化抽取 4 条、正则证据 0 条。每条结论附 [[来源论文]] 与原文引句；规则法的"共识/冲突"按分子对 + 动词极性判定，仅作线索，引用前请回原文核对。

## 共识（≥2 篇论文独立证明）

1. **BZR1 与 PIF4：2 篇论文一致证明正向（促进/激活）作用**
   - [[ms-ex1]]（本文证明·DNA 结合/调控）“ChIP-qPCR showed that BZR1 binds the PIF4 promoter and activates PIF4 transcription in hypocotyls”
   - [[ms-ex2]]（本文证明·遗传扰动）“In bzr1 mutants, warm temperature failed to induce PIF4, indicating that BZR1 promotes PIF4 expression”

## 冲突与不一致

1. **BZR1 与 PIF4：作用方向不一致**
   - 一方：[[ms-ex1]]（本文证明·DNA 结合/调控）“ChIP-qPCR showed that BZR1 binds the PIF4 promoter and activates PIF4 transcription in hypocotyls”
   - 一方：[[ms-ex2]]（本文证明·遗传扰动）“In bzr1 mutants, warm temperature failed to induce PIF4, indicating that BZR1 promotes PIF4 expression”
   - 另一方：[[ms-ex3]]（本文证明·表达/调控）“Under phosphate starvation, BZR1 represses PIF4 transcription in the root elongation zone”
   - 可能原因：规则法按动词极性判定，可能是条件/组织/物种不同，需人工核对

## 开放问题

1. **BZR1 may stabilize PIF4 protein at high temperature.**
   - 依据：作者自述的推测/未解问题
   - [[ms-ex1]]（作者推测·表达/调控）“It remains unclear whether BZR1 also stabilizes PIF4 protein at high temperature”
