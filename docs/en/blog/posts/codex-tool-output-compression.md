---
title: "Less Codex allowance, same workload. What now?"
description: "If you compress 10,000 tokens of tool output to 2,000, do you really save 8,000? We watched Codex read the missing lines back with different commands and started counting tokens across the whole task."
slug: codex-tool-output-compression
date: 2026-12-04
authors:
  - frf12
categories:
  - Engineering
cover: assets/blog/codex-tool-output-compression/cover.png
cover_alt: Scissors cut a line out of a page of code. A blue arrow points from the missing line back to the gap.
draft: false
pin: false
---

OpenAI discovered that some of us still had Codex allowance left over.

So they fixed the bug.

That’s my take on the [usage adjustment email](https://community.openai.com/t/codex-used-less-of-your-allowance-than-intended/1420514) many of us recently received. Some GPT-6.2 Astra and Sol requests in Codex had counted for less than intended. With the correction, you could hit your limit sooner doing the same work.

[![Original screenshot of the OpenAI email explaining that some requests had been undercounted and subscription prices would stay the same.](../../../assets/blog/codex-tool-output-compression/usage-notice.png)](../../../assets/blog/codex-tool-output-compression/usage-notice.png)

Figure 1. The original email I received gave no percentage for the change.

People immediately started doing the math.

[![Original Chinese community screenshot estimating a drop in usable allowance of about 17% for Sol and at least 48% for Astra.](../../../assets/blog/codex-tool-output-compression/community-estimate.png)](../../../assets/blog/codex-tool-output-compression/community-estimate.png)

Figure 2. An original screenshot circulated in the community. The 17% and 48% figures are community estimates. People disagreed about how to calculate them.

If you rely on an agent every day, you probably noticed that your allowance didn’t seem to last as long.

The workload stayed the same. You still have code to write, bugs to fix, and yesterday’s half-reviewed PR waiting for you. Once you’ve used a model that understands what you mean, it’s hard to go back.

Could we keep using the model we liked and get the same work done with fewer tokens?

The obvious approach turned out to be less effective than we expected.

## Two popular answers on GitHub

If you’ve looked for tools to save tokens on GitHub, you’ve probably seen [RTK](https://github.com/rtk-ai/rtk) and [Headroom](https://github.com/headroomlabs-ai/headroom). When we checked on November 27, they had about 87,900 and 80,900 stars respectively. Apparently we had company.

Both projects address a familiar problem. Tools return a lot of text.

A test run prints hundreds of lines, most of which say “passed.” Git status lists repeated paths and hints. A symbol search brings back plenty of matches you can ignore for now. Sending all that to the model feels wasteful.

**RTK works on command output.** It knows the typical shape of each command’s results, so it can filter noise and group duplicates. A long list of passing tests can become a one-line summary with the failures listed separately.

**Headroom covers more ground.** It filters and compresses tool output and context based on the type of content and the current query before the model sees them. It can keep the originals available for retrieval.

Take 10,000 tokens of output down to 2,000, and the savings look obvious. That’s 8,000 tokens gone.

We thought so too. We built our own tool-output compressor and ran it in the gateway. The results sent us back to the call traces.

## The model had already selected what to read

Models can be quite deliberate about reading code.

First the model searches for a function name and caps the number of matches. Once it finds the file, it uses `sed` to read a few dozen lines. If the problem seems to be in the caller, it follows the references back up. In our traces, we often saw commands like `grep ... | head -240` followed by a `sed` request for a specific line range.

Suppose the model is trying to find where an exception gets swallowed. The lines it picked contain both the normal path and the error handler. A compressor in the middle decides the output is too long and cuts out a section. There goes the detail that would have answered the question.

Now the model has to read the file again.

<figure class="fig" id="fig-reread">
<div class="fig-canvas" style="--fw:960;--fh:148" role="img" aria-label="The compressor drops the error handler, so the agent requests the original source again.">
<svg viewBox="0 0 960 148">
<path class="fig-wire" d="M204 38 L246 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M456 38 L498 38" marker-end="url(#fig-arrow)"/>
<path class="fig-wire accent" d="M708 38 L750 38" marker-end="url(#fig-arrow-accent)"/>
<path class="fig-wire accent" d="M858 76 L858 128 Q858 138 848 138 L112 138 Q102 138 102 128 L102 82" marker-end="url(#fig-arrow-accent)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:204;--h:76"><b>Read selected lines</b><span>Include error handling</span></div>
<div class="fig-box" style="--x:252;--y:0;--w:204;--h:76"><b>Trim the output</b><span>Drop part of the code</span></div>
<div class="fig-box" style="--x:504;--y:0;--w:204;--h:76"><b>Lose a clue</b><span>Where did the error go?</span></div>
<div class="fig-box accent" style="--x:756;--y:0;--w:204;--h:76"><b>Read again</b><span>Request the source</span></div>
<span class="fig-label center accent" style="--x:480;--y:108">Same file, different command</span>
</div>
<figcaption>Figure 3. Losing one branch can cost another tool call and another model turn.</figcaption>
</figure>

It changes the line range, asks for line numbers, or requests the full text. Another tool call brings back the content we just removed. We also pay for an extra round of inference with a longer context. In one test, a truncated read was followed by several consecutive commands to reread the same source file.

Headroom’s maintainers noticed this too. A [comment in their source code](https://github.com/headroomlabs-ai/headroom/blob/c9d7eae7e6254ff9864f1c1bd505ae1e37adca31/headroom/transforms/content_router.py#L850-L878) describes agents switching commands to reread files after lossy compression. That can add turns and hurt task performance. Headroom specifically protects those raw file reads.

Compression makes sense for repetitive logs. It’s a riskier bet when the model has already picked the precise lines it needs.

**It’s easy to count the tokens you removed. It’s easy to miss what you spent getting them back.**

## We started watching how the agent worked

That experience changed our priorities for [PowerContext](https://github.com/oceanbase/powercontext).

The frustrating part of watching an agent fix a bug is how long it can stay busy before it even finds the right code. It finishes reading a file and remembers it needs the configuration. Then it looks for tests. A few turns later, it searches a directory it’s already searched. The terminal keeps scrolling and the meter keeps ticking.

Each step makes sense on its own. Look at the whole sequence and you start to see where you can save a trip.

Once you’ve narrowed a problem down to a module, locate the implementation, callers, and tests together. Batch independent reads in one turn. Read the relevant functions in full so you keep the details that matter. After the edit, run the closest tests first and let the results guide how much further to go.

<figure class="fig" id="fig-task-workflow">
<div class="fig-canvas" style="--fw:960;--fh:112" role="img" aria-label="Locate related files together, read the relevant code, then verify the change with focused tests.">
<svg viewBox="0 0 960 112">
<path class="fig-wire" d="M280 56 L334 56" marker-end="url(#fig-arrow)"/>
<path class="fig-wire" d="M620 56 L674 56" marker-end="url(#fig-arrow)"/>
</svg>
<div class="fig-box" style="--x:0;--y:0;--w:280;--h:112"><b>Locate related code</b><span>Implementation and callers</span><span>Associated tests</span></div>
<div class="fig-box accent" style="--x:340;--y:0;--w:280;--h:112"><b>Batch reads</b><span>Keep the original lines</span><span>Check the error path</span></div>
<div class="fig-box" style="--x:680;--y:0;--w:280;--h:112"><b>Edit and verify</b><span>Run focused tests first</span><span>Expand coverage if needed</span></div>
</div>
<figcaption>Figure 4. Batch independent work and keep the evidence the model needs to decide what to change.</figcaption>
</figure>

PowerContext uses code retrieval to locate relevant code and working guidance to tell the agent how to organize reads, edits, and verification. Saving a turn sounds modest next to “80% compression.” But when you already have 50,000 tokens of context, sending that history again adds at least 50,000 input tokens in a single turn. Cache hits can lower the price of some of those tokens. They still count as input.

That led us to a different question. **How many tokens did we use from the moment we took the task to the moment we delivered the result?**

## How much did we save?

The [PowerContext evaluation](https://github.com/oceanbase/powercontext/blob/69c28d450/docs/benchmarks/token-savings/README.md) compared the same 24 SWE-bench Pro tasks that every configuration finished running, including unsuccessful attempts. The control ran with the gateway off. The PowerContext run enabled code retrieval, working guidance, and project memory together. Both solved the same 16 tasks.

| What we counted | Tokens | Reduction from control |
| --- | ---: | ---: |
| Control | 26,410,221 | — |
| PowerContext, solving only | 15,766,986 | 40.30% |
| PowerContext, solving and memory generation | 17,808,978 | 32.57% |

The 40.30% figure looks better. But generating memories in the background consumed another **2,041,992** tokens. That work belongs in the total. Adding it back gives us the **32.57%** we chose to highlight.

We took the intersection of completed tasks across configurations. This was a nonrandom sample. We observed no nonempty memories injected during solving, so this comparison measures the combined configuration and can’t isolate a benefit from cross-task memory. You can check the [individual task records](https://github.com/oceanbase/powercontext/blob/69c28d450/docs/benchmarks/token-savings/cases.md).

## Keeping memory affordable

Even so, 2.04 million tokens just to generate memories is a lot. I’ve seen people on X say they tried memory and switched it off because generation cost too much.

If we want the model to use what it learned next time, we need to keep those lessons somewhere. How can we make that cheaper?

One common approach starts with a system prompt for memory generation, appends the entire working context, and sends it all to the model. By the end of a long task that’s a lot of text. Changing the beginning makes it hard to reuse the cached prefix.

For example, at [GPT-6.2 Astra’s standard short-context rates](https://developers.openai.com/api/docs/models/gpt-6.2-astra), a million ordinary input tokens cost $8. A million cached input tokens cost $0.40, one twentieth as much. This example compares input rates only. The benchmark used its own cost assumptions.

We built prefix cache extraction into the gateway. It keeps the context the agent just sent to the model in place and appends the instructions for extracting memories. The unchanged prefix can then hit the provider’s cache.

In **memory-generation calls that reported cache fields**, 821,504 of 846,962 input tokens hit the cache, about 97%. The actual hit rate for calls without those fields remains unknown.

The 2.04 million tokens include both input and output. We counted all of them. Caching can make some inputs cheaper, while generating memories adds more expensive output tokens. At the benchmark’s fixed rates, extrapolating the observed hit rate to the missing records gave us a **15.42% reduction in estimated model cost**. Without that extrapolation, we can’t establish a cost reduction. The estimate also excludes auxiliary costs such as embeddings.

When similar memories already exist, we ask the model to skip duplicate output. As useful project memories accumulate, the agent may need fewer rounds of investigation and have fewer new memories to write.

## Beyond coding

Step away from the editor and you’ll see the same repetition everywhere.

**Personal assistants.** Yesterday you explained your preferences and what you needed to do next. Today you open a new chat and have to explain it all again. An assistant such as OpenClaw connected to PowerContext can save key points before a long conversation gets compacted and retrieve them in a fresh session.

**Monthly reports.** Last month you figured out the data sources, aggregation rules, and layout together. A month later, you have to teach the whole process again. PowerContext can turn the proven workflow into a skill. After review, an office agent can reuse it and concentrate on what changed this month.

**Team knowledge.** Documents and images can feed a knowledge base with references back to specific sections. Plugins can bring in tickets and incident reports for searchable summaries. A diagnostic agent can look up how the team investigated and resolved a similar issue and resume interrupted work from the last checkpoint.

**User profiles.** An application can keep a separate profile for each user ID. The next time someone contacts support, the assistant can retrieve their earlier requests and preferences. Even a different agent can pick up the conversation without opening with “What do you need?” all over again.

These [PowerContext use cases](https://github.com/oceanbase/powercontext/blob/master/README.md#use-cases) share a simple goal. If we spent tokens figuring something out today, we should be able to use it tomorrow. That leaves us more time to work on something new.

[Original article on WeChat (Chinese)](https://mp.weixin.qq.com/s/xKl9uh7FxDSpX5f8xJzI3A)
