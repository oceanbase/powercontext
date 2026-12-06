---
slug: minimax-m4-agent-token-efficiency
title: "Reading MiniMax M4: where do an agent's tokens go?"
description: "M4's experiment produces longer individual turns but fewer output tokens per task. What does that tell us about runtime context, and what can PowerContext's existing measurements establish?"
cover: assets/blog/minimax-m4-agent-token-efficiency/cover.png
cover_alt: "A paper path winds through scattered notes while a blue ribbon passes an archive drawer and reaches a workbench, suggesting timely context and less repeated exploration."
date: 2026-12-06
authors:
  - jingshun
categories:
  - Engineering
draft: false
pin: false
---

An experiment with longer turns and shorter tasks is a useful place to start: how M4 trains agents to take fewer detours, and what PowerContext can do at runtime.

2.74 trillion parameters. A one-million-token context window.

Those two numbers make MiniMax M4 hard to ignore. But while reading its 78-page technical report, I kept coming back to a chart on page 38.

In that chart, the model generates more content per turn, yet produces fewer response tokens over the whole task and achieves a higher pass rate.

That deserves a closer look. When we ask an agent to save resources, the obvious instructions are often “be concise,” “explain less,” or “just change the code.” But if it only works out a small part each time and makes up the difference through more tool calls and revisions, the total may not be a bargain.

Picture an ordinary coding session: search the directory, open a file, discover halfway through that it is the wrong entry point; change the search terms, edit a few lines, hit a test failure, and return to the implementation that was skimmed earlier. Each reply is short. The wait is not.

M4 addresses this during training. Following its approach also helps explain why PowerContext concerns itself with code retrieval, work guidance, and project context. How a model works, and what information it has, both affect that process.

Let's start with the report.

## How M4 improves capability under compute constraints

The report is titled *MiniMax-M4: Scaling Model Intelligence Under Compute Constraints*. I like how concrete that is. Many of its design decisions make sense as attempts to get more value from the compute available.

M4 is a native multimodal MoE model with 2.74 trillion total parameters, about 66 billion active parameters per token, and a one-million-token context window. At that scale, the report spends considerable space on hardware utilization, long-context storage costs, and continued returns from post-training. [Abstract and Section 1](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf).

Two lines of work help set up the experiments that follow.

The first concerns computation and storage. Longer context means more intermediate state to retain during inference. MSA2 uses an indexer branch to select context blocks before the main branch computes attention. MFlashKV works with that selection: it stores the full historical KV on storage such as SSDs, keeps indexes, frequently used state, and caches in high-bandwidth memory (HBM), and reads upcoming data ahead of time.

One way to understand this is: identify the data that will soon be needed, then prepare it early enough to relieve pressure on expensive memory. The actual data being moved is numerical inference state, not passages of text searched on a disk.

The second concerns training. M4 trains 28 domain specialists in parallel, then brings their capabilities into one model through multi-teacher on-policy distillation. Roughly speaking, separate models first practice their own tasks, and the resulting capabilities are consolidated. The original figure below puts these two lines of work together.

[![Original M4 Figure 2: model, system, and hardware co-design supports 28 RL specialists, which are consolidated through MOPD; the right panel relates RL compute to a composite metric.](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-02.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-02.png)

Figure 1: original Figure 2 on page 4 of the MiniMax M4 technical report. The dashed line and shaded area on the right project into an unexplored region; they are not completed experimental results. Image copyright belongs to the original authors.

Start with the system and hardware foundation at the bottom, then follow domain training on the left toward the unified model in the middle. The right side considers the potential of scaling RL compute further. The question across the figure is how these components cooperate to improve the return on compute.

Redesigning attention operators and organizing large-scale training are remote from most application developers' daily work. Section 6.2.3 suddenly brings the problem much closer: the model is already doing a job, so how can it take fewer detours?

## Longer turns, but a shorter task

M4 trains across reasoning-effort levels from low to max, letting users choose different combinations of capability and cost. First, though, the researchers need a reward that captures efficiency.

The most direct approach is to penalize long reasoning: deduct some reward when the model uses more tokens. That sounds reasonable, but the researchers observed that a model can compensate for shorter thinking with more tool calls and revision turns.

It thinks a little less each time, then spreads the work across more exchanges. The resources saved at first can be spent again later.

M4 therefore considers reasoning length and interaction turns together. In the original comparison below, the dashed gray line represents a reasoning-length penalty alone, and the solid red line represents joint length and turn penalties. Both training runs start from the same checkpoint. [Section 6.2.3, pages 36–38](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf).

[![Original M4 Figure 16: joint penalties improve training reward, reduce interaction turns and total output length, and increase output per turn; the last two panels compare pass rate and output length with mini-SWE-agent and OpenCode.](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-16.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-16.png)

Figure 2: original Figure 16 on page 38, with its legend, axes, and six panels preserved. Solid red indicates joint reasoning-length and turn penalties; dashed gray indicates a reasoning-length penalty alone. Image copyright belongs to the original authors.

There are six panels, but you do not need to read them all at once. Start with **(b)** in the top middle: adding the turn penalty sends the red line down. The agent uses fewer interaction turns.

Now look at **(d)** in the bottom left. The direction reverses. The red line rises: the model produces more response tokens per turn on average.

That is the part I find most interesting. The researchers did not simply train the agent to minimize every response. The model begins to do more work within one interaction and needs fewer later exchanges. Panel **(c)**, at the top right, shows that the whole trajectory still ends up using fewer response tokens. The report puts the reduction at approximately 20%.

Finally, look at **(e)** and **(f)**. Their horizontal axes show output tokens per trajectory, with lower usage to the left; their vertical axes show Pass@1, with better performance toward the top. On DeepSWE v1.1, joint penalties produce a better pass-rate/output-length tradeoff with both mini-SWE-agent and OpenCode. The report summarizes this as higher pass rates across reasoning levels with approximately 20% fewer output tokens.

That 20% has a specific denominator: response or output tokens in this experiment. It is not a 20% reduction in total input-plus-output tokens, nor a 20% reduction in the service bill.

Seen this way, “be concise” is too narrow an instruction. Thorough diagnosis and a complete fix may require more reasoning than a tentative edit. If that prevents several rounds of rework, the total can still fall.

Whether more thinking is worthwhile depends on whether it makes the remaining work go better. Figure 16 provides a concrete positive example.

<figure class="fig" id="fig-work-paths">
<div class="fig-canvas" style="--fw:960;--fh:370" role="img" aria-label="Two illustrative workflows: repeated trial edits versus diagnosis before a complete edit; neither is a measured trajectory.">
<svg viewBox="0 0 960 370">
<path class="fig-wire" d="M140 77 L158 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M304 77 L322 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M468 77 L486 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M632 77 L650 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M796 77 L814 77" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M216 253 L242 253" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M464 253 L490 253" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M712 253 L738 253" marker-end="url(#fig-arrow-accent)"/>
</svg>
<span class="fig-label strong" style="--x:0;--y:0">Fragmented exploration</span>
<div class="fig-box" style="--x:0;--y:40;--w:140;--h:74"><b>Find entry</b></div>
<div class="fig-box" style="--x:164;--y:40;--w:140;--h:74"><b>Try an edit</b></div>
<div class="fig-box" style="--x:328;--y:40;--w:140;--h:74"><b>Hit an error</b></div>
<div class="fig-box" style="--x:492;--y:40;--w:140;--h:74"><b>Read more</b></div>
<div class="fig-box" style="--x:656;--y:40;--w:140;--h:74"><b>Revise again</b></div>
<div class="fig-box" style="--x:820;--y:40;--w:140;--h:74"><b>Verify</b></div>
<span class="fig-label accent strong" style="--x:0;--y:170">Locate first, then complete the change</span>
<div class="fig-box accent" style="--x:0;--y:210;--w:216;--h:86"><b>Check constraints</b></div>
<div class="fig-box accent" style="--x:248;--y:210;--w:216;--h:86"><b>Target the code</b></div>
<div class="fig-box accent" style="--x:496;--y:210;--w:216;--h:86"><b>Complete the edit</b></div>
<div class="fig-box accent" style="--x:744;--y:210;--w:216;--h:86"><b>Verify the change</b></div>
<span class="fig-label muted" style="--x:0;--y:340">Necessary checks remain in both workflows.</span>
</div>
<figcaption>Figure 3: reduce repeated exploration while retaining necessary verification. These are conceptual steps, not measured trajectories or a claim about turn counts or speed.</figcaption>
</figure>

## Fewer turns must not mean skipping necessary verification

Once turn count becomes an optimization target, another question follows: will the model declare success early just to take fewer steps?

M4 retains a constraint in its reward design. The cap on the efficiency penalty must be smaller than the reward gap between successful and unsuccessful samples. Under the binary success-reward setup discussed in the report, a successful trajectory cannot be overtaken by a short, failed trajectory merely because it is longer.

That matches how I think about efficiency. A wrong patch delivered in ten seconds, followed by half an hour of checking for the user, is hard to call efficient. Avoiding unnecessary retries and skipping required tests have very different consequences.

The report also addresses a difficulty with long trajectories. If an absolute penalty quickly reaches its cap, very long trajectories all receive the maximum deduction, leaving training unable to distinguish “long” from “even longer.” M4 instead uses a lower quantile within the same task and reasoning-effort group as a reference, penalizing excess length and turns so that long-tail trajectories still receive differentiated signals.

Applied to an agent of our own, this does not immediately require a hard limit on tool calls. Complex tasks need more exploration. We can first inspect individual actions: did the last search narrow the problem, did reopening the file reveal anything new, and does this test cover the behavior just changed? When an action makes no progress, it is worth trying a different approach next turn.

Necessary verification should remain. An efficiency improvement matters when repeated work falls while quality checks are still done properly.

Figure 28 on page 56 offers another angle. It compares reasoning-effort levels of the same model, rather than Figure 16's two training strategies. In all three panels, moving from low to max raises both the score and output usage. The price of that additional capability varies by task.

[![Original M4 Figure 28: scores versus output tokens per trajectory at different reasoning-effort levels for Code++, OSWorld, and Frontier Finance.](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-28.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-28.png)

Figure 4: original Figure 28 on page 56. From low to max, output usage grows by approximately 1.5, 1.9, and 5.7 times across the three tasks. Each vertical axis uses its own benchmark score; scores cannot be compared directly across tasks. Image copyright belongs to the original authors.

Output usage grows by a much larger factor on the finance task at the right. It becomes hard to believe that always choosing the highest setting must be the best deal. How much extra success is worth paying for depends on the task. Saving tokens should not mean forcing every task onto the lowest reasoning setting either.

## Count the cost of the whole task

Why can a few more exchanges matter so much? Because a new turn often adds more than one new answer.

In a common multi-turn setup, later requests carry retained messages and tool results. An overly broad search can first produce a large output, then have that output read repeatedly in later model calls. As context accumulates, the model may also need to compact history or recover information lost during compaction.

Hosts do not all manage history the same way, and each tool execution does not necessarily correspond to a separate model call. Caching, trimming, parallel tool calls, and server-side state all affect the cost. We need a complete accounting, not just the length of the final answer.

<figure class="fig" id="fig-task-cost">
<div class="fig-canvas" style="--fw:960;--fh:250" role="img" aria-label="Task accounting includes model requests, tool execution, and context or auxiliary work, compared at comparable task quality.">
<div class="fig-box" style="--x:0;--y:0;--w:304;--h:126"><b>Model requests</b><span>Cached / uncached input</span><span>Output, across all turns</span></div>
<div class="fig-box" style="--x:328;--y:0;--w:304;--h:126"><b>Tools and runtime</b><span>Search, build, tests, sandbox</span><span>Charges and waiting time</span></div>
<div class="fig-box" style="--x:656;--y:0;--w:304;--h:126"><b>Context and auxiliary work</b><span>Retrieval and compaction</span><span>Memory generation</span></div>
<div class="fig-box solid" style="--x:0;--y:186;--w:960;--h:64"><b>Compare total cost at comparable task quality</b></div>
</div>
<figcaption>Figure 5: the scope of task-cost accounting, not measured M4 data. Token usage, charges, and end-to-end time are separate measures.</figcaption>
</figure>

For one model call, the charge can be calculated as uncached input volume times its rate, plus cached input volume times its rate, plus output volume times its rate. Sum this over all calls, then add tool execution and auxiliary-service charges. Concurrency and waiting also affect end-to-end time, which should be recorded separately.

Reducing a large amount of cached input therefore need not reduce charges by the same proportion. Conversely, a well-targeted retrieval may add a small upfront cost and shorten the rest of the process. The records have to show which arrangement pays off.

A million-token context window does not make these issues disappear. It expands the information a model can process; MSA2 and MFlashKV improve the compute and storage efficiency of processing it. The application still needs to decide which project material to provide, when to provide it, and which conclusions have become outdated.

Two more original figures help separate the parts of “how the model uses context.”

[![Original M4 Figure 3: stacked MSA2 and MoE layers on the left, a Top-k context-block indexer at the lower right, and purple connections indicating two-layer lookahead.](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-03.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-03.png)

Figure 6: original Figure 3 on page 5. Focus on the purple indexer branch at the lower right and the cross-layer lookahead connections on the left. The rest of the original architecture is retained for reference. Image copyright belongs to the original authors.

The purple Indexer at the lower right helps select the context blocks for the main attention branch. On the left, purple connections span layers: indexing happens early, leaving time to prepare data for later computation. This and the storage timeline below show two sides of the same arrangement.

[![Original M4 Figure 11: overlapping main computation, indexing, I/O, and asynchronous SSD reads, with the indexer selecting KV blocks for later layers in advance.](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-11.png)](../../../assets/blog/minimax-m4-agent-token-efficiency/m4-figure-11.png)

Figure 7: original Figure 11 on page 21. Time runs horizontally; dashed connections indicate asynchronous transfers. The figure does not provide a common numerical time scale from which to calculate actual durations. Image copyright belongs to the original authors.

Read the timeline from left to right. While the main computation is still processing earlier layers, the indexer has selected blocks needed later and SSD reads begin. If the data arrives before its target attention computation, the transfer can overlap earlier computation. If it arrives late, computation still has to wait. Section 3.3.2 explicitly retains that condition.

These figures explain how to reduce the system burden of long context. They do not decide whether an old project conclusion is still valid. That belongs to another layer.

A KV cache holds inference state. Project memory manages decisions, constraints, and work evidence. Distinguishing these layers helps locate where PowerContext can contribute.

## Where PowerContext fits

M4 is not trained against just one fixed agent harness. The report describes trajectories from multiple harnesses with different tool definitions, prompts, control loops, and context-compaction strategies. Section 6.2.4 also discusses behavioral penalties for invalid tool calls, repeated actions, and unnecessarily broad file searches. [Sections 5.1 and 6.2.4](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf).

The research therefore extends to how a model uses tools, manages history, and finishes long tasks. These are precisely the concerns application developers face every day.

But even a capable model needs to know the project in front of it. Why does the repository preserve a particular compatibility branch? Which approach has already been ruled out? Where did the previous session leave the investigation? Those facts still need to reach the model through context it can access. Otherwise, it may investigate them all again.

This is a natural place to introduce PowerContext.

PowerContext is a context service for agents and harnesses. Code retrieval, work guidance, and project memory help applications provide information relevant to the current task. Memory, Topic Memory, and Handoff address persistent knowledge, evolving topics, and task handovers respectively. Which capabilities are used depends on the integration and configuration. [PowerContext project overview](https://github.com/oceanbase/powercontext/blob/master/README.md).

The following analogy puts the two together.

<figure class="fig" id="fig-training-runtime">
<div class="fig-canvas" style="--fw:960;--fh:372" role="img" aria-label="M4 training updates model behavior; PowerContext organizes runtime information. Their combined effect has not been measured.">
<div class="fig-panel" style="--x:0;--y:0;--w:466;--h:280"><header><b>MiniMax M4</b><span>Training</span></header></div>
<div class="fig-panel accent" style="--x:494;--y:0;--w:466;--h:280"><header><b>PowerContext</b><span>Runtime</span></header></div>
<div class="fig-rows" style="--x:16;--y:62;--w:434;--h:196;--cols:6em 1fr"><div><span>Input</span><span>Tasks, trajectories, verification</span></div><div><span>Mechanism</span><span>Length and turn penalties</span></div><div><span>Changes</span><span>Model parameters and behavior</span></div></div>
<div class="fig-rows accent" style="--x:510;--y:62;--w:434;--h:196;--cols:6em 1fr"><div><span>Input</span><span>Code, constraints, evidence</span></div><div><span>Mechanism</span><span>Retrieval and work guidance</span></div><div><span>Changes</span><span>Information for this task</span></div></div>
<div class="fig-box solid" style="--x:0;--y:310;--w:960;--h:62"><b>Task success, necessary verification, total cost</b></div>
</div>
<figcaption>Figure 8: an analogy between training and runtime. PowerContext does not perform M4 training, and their gains cannot simply be added.</figcaption>
</figure>

That is still a little abstract. Consider a hypothetical task, not a measured case study.

A user asks for an upload endpoint's retry behavior to be fixed. The agent reads an exception handler and prepares to add a retry. But the project has previously established a constraint: after a request is sent, a timeout can occur even if the server already executed it. Resending directly can duplicate the operation.

Without that constraint, the agent has to discover the risk itself and may first produce a patch that needs rework. If the constraint, its source, and its conditions are available while locating the code, the agent has a chance to reject the wrong approach sooner and focus on checking status, designing idempotency, or explicitly reporting an indeterminate result.

What interests me is when the information arrives. Correcting a wrong patch after it has been written has already cost another round. Providing the relevant constraint before the edit may avoid that rework.

Historical records can also expire. A context service supplies a lead worth checking. The agent still needs to verify the current implementation and task requirements instead of treating an earlier conclusion as today's fact.

<figure class="fig" id="fig-context-timing">
<div class="fig-canvas" style="--fw:960;--fh:410" role="img" aria-label="A hypothetical retry repair: a constraint discovered after editing causes rework; evidence retrieved before editing is checked against the current implementation.">
<svg viewBox="0 0 960 410">
<path class="fig-wire" d="M176 90 L190 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M372 90 L386 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M568 90 L582 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M764 90 L778 90" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M216 290 L242 290" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M464 290 L490 290" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M712 290 L738 290" marker-end="url(#fig-arrow-accent)"/>
</svg>
<span class="fig-label strong" style="--x:0;--y:0">Discover the constraint after editing</span>
<div class="fig-box" style="--x:0;--y:40;--w:176;--h:100"><b>Receive task</b><span>Repair retry</span></div>
<div class="fig-box" style="--x:196;--y:40;--w:176;--h:100"><b>Resend directly</b><span>Assume failure</span></div>
<div class="fig-box" style="--x:392;--y:40;--w:176;--h:100"><b>Find the risk</b><span>Duplicate execution</span></div>
<div class="fig-box" style="--x:588;--y:40;--w:176;--h:100"><b>Rework</b><span>Revise approach</span></div>
<div class="fig-box" style="--x:784;--y:40;--w:176;--h:100"><b>Verify</b><span>Check boundaries</span></div>
<span class="fig-label accent strong" style="--x:0;--y:194">Retrieve evidence before editing</span>
<div class="fig-box accent" style="--x:0;--y:234;--w:216;--h:112"><b>Receive task</b><span>Repair retry</span></div>
<div class="fig-box accent" style="--x:248;--y:234;--w:216;--h:112"><b>Recall constraint</b><span>Timeout may follow execution</span></div>
<div class="fig-box accent" style="--x:496;--y:234;--w:216;--h:112"><b>Check current code</b><span>Verify evidence and state</span></div>
<div class="fig-box accent" style="--x:744;--y:234;--w:216;--h:112"><b>Design and verify</b><span>Choose suitable handling</span></div>
<span class="fig-label muted" style="--x:0;--y:382">Historical conclusions can expire; verify applicability.</span>
</div>
<figcaption>Figure 9: historical information offers a lead; the agent must still check current code, evidence, and task requirements. The steps are illustrative, not measured trajectories or speed differences.</figcaption>
</figure>

Work guidance can have a similar effect. Targeted searches, bounded reads, combined independent operations, and relevant tests do not add model parameters, but may change the route taken through a task. They echo M4's attention to repeated actions and overly broad searches. Any savings still need to be measured for a specified model, task, and host.

## What PowerContext's existing data supports

PowerContext has published a SWE-bench Pro comparison using Codex CLI 0.162.1, GPT-5.6 Sol at medium reasoning effort, and a fixed development build. It compares Gateway OFF, with the relevant capabilities disabled, against MCS, which enables Memory, native CodeGraph retrieval, and Steering work guidance together. [Configuration and accounting methodology](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README.md).

Within the frozen intersection of 24 completed tasks, both configurations solved the same 16 tasks. The numbers below come from the original/frozen selected records, without mixing in successful results selected from later conditional reruns.

| Metric | Gateway OFF | MCS |
| --- | ---: | ---: |
| Main-model solving tokens | 26,410,221 | 15,766,986 |
| Separately counted memory-generation tokens | Not applicable | 2,041,992 |
| Total of the above | 26,410,221 | 17,808,978 |
| Tasks passed | 16 / 24 | The same 16 / 24 |

<figure class="fig" id="fig-token-results">
<div class="fig-canvas" style="--fw:960;--fh:280" role="img" aria-label="Gateway OFF uses 26.41 million tokens; MCS uses 15.77 million solving tokens and 2.04 million memory-generation tokens, totaling 17.81 million.">
<span class="fig-label strong" style="--x:0;--y:0">Gateway OFF · 26.41M</span>
<div class="fig-box fill" style="--x:0;--y:32;--w:960;--h:48"><b>Solving</b></div>
<span class="fig-label strong" style="--x:0;--y:112">MCS + memory generation · 17.81M</span>
<div class="fig-box accent" style="--x:0;--y:144;--w:573.1;--h:48"><b>15.77M</b></div>
<div class="fig-box fill" style="--x:573.1;--y:144;--w:74.2;--h:48"><b>2.04M</b></div>
<span class="fig-label small" style="--x:0;--y:216">Blue: solving · Gray segment: memory generation · Total: −32.57%</span>
<span class="fig-label muted small" style="--x:0;--y:252">24 completed tasks; the same 16 passed. Not all auxiliary requests are included.</span>
</div>
<figcaption>Figure 10: token usage from PowerContext public records, on a common zero-based scale. M means million tokens. Usage reductions are not proportional cost savings.</figcaption>
</figure>

Counting only the main solving model yields a 40.30% reduction. Adding the 2,041,992 memory-generation tokens brings it to 32.57%. Memory generation belongs in the total because it uses a model too; it is not a free background process.

At this number, I want to pause. Every run began with a fresh database, and no nonempty memory injection was observed during solving. These records therefore cannot establish that historical memory helped solve the tasks, or attribute the 32.57% reduction to long-term memory reuse. They record a usage difference under a specified configuration, without isolating each mechanism's causal contribution.

Steering also affects the verification route: when tests cannot run, the MCS guidance permits compile/import checks, while OFF does not receive that guidance. The same passed tasks do not establish that both configurations performed identical verification.

Cached input accounts for the largest reduction, while uncached input increases. This cannot establish a particular reduction in turn count either. The records do not contain complete individual model responses, and the methodology explicitly declines to report a reasoning-turn reduction from them.

The project also reports an estimated model-cost reduction of 15.42%. It uses fixed rates and extrapolates the observed cache-hit rate of memory-generation calls with cache fields to calls without those fields. Without that assumption, the cost-estimate range straddles the control, so lower cost is not assured. Embedding and other auxiliary charges are excluded as well. This must not be presented as measured invoice savings.

The 24 tasks are an intersection of completed tasks, not a random sample or the full benchmark. The control comes from an earlier batch, and the evaluation uses a particular development build. Solving the same tasks is useful for comparison, but does not establish general quality equivalence or statistical significance.

These limitations leave room to investigate the approach without overstating the result. The records suggest that organizing runtime context around retrieval and working practices is worth further measurement. They use different models, tasks, and token definitions from M4's experiment, so comparing the two percentages directly would be meaningless.

## What to test next

M4 already encourages more complete work per turn during training. If the model itself repeats less exploration, how much room remains for an external context service to help? That is a more useful experiment than assuming two products must be better together.

Fix the model version, reasoning effort, host, tasks, and budget. Compare the native configuration, guidance alone, retrieval or memory alone, and the full combination. Across repeated runs, record task success, end-to-end time, token categories, and cost, and inspect whether repeated searches, repeated reads, and ineffective edits actually fall. All groups should follow the same verification requirements; a group must not gain a cost advantage by skipping necessary tests.

Testing long-term memory additionally requires tasks that span sessions or related stages of work. Form sourced knowledge during earlier tasks, then compare its effect on later ones, including cases with stale or irrelevant memory. Include the cost of generating and maintaining that earlier knowledge. That is how we can distinguish memory helping later work from merely generating more records.

Returning to page 38, the part I like most is still the pair of curves moving in opposite directions: interaction turns fall while output per turn rises. It reminds us to look beyond the tokens used right now and ask whether they prevent pointless work later.

That is also the direction I hope PowerContext continues to take: making relevant information available when needed, and making verified work available for later tasks to inspect and reuse. Then we should show the task records: which detours disappeared, which tests still ran properly, and what it cost to finish the same job.

When the next agent taking over a project no longer starts from scratch on a problem that was already understood, the person using it will feel the difference.

## References and image sources

1. [MiniMax M4 Technical Report](https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf). This article focuses on the abstract and Sections 2.1, 3.3.2, 5.1, 6.2.3, 6.2.4, and 6.5.2. Original images come from Figure 2 on page 4, Figure 3 on page 5, Figure 11 on page 21, Figure 16 on page 38, and Figure 28 on page 56. Crops retain the original figure contents and remove only other page regions.
2. [PowerContext project overview](https://github.com/oceanbase/powercontext/blob/master/README.md).
3. [PowerContext token savings: evidence and accounting](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README.md).
4. [Memory and Handoff](https://github.com/oceanbase/powercontext/blob/master/docs/en/docs/workflows/memory-and-handoff.md), [Topic Memory](https://github.com/oceanbase/powercontext/blob/master/docs/en/docs/workflows/topic-memory.md).

This article analyzes the report and PowerContext's public documentation. It does not report a joint M4–PowerContext experiment. The upload-retry scenario is hypothetical and illustrates a mechanism.
