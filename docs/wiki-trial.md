# Paired Wiki dispatch trial

The optional guide helped on two fictional cases. It preserved a direct handoff after conditional help became a request, and it produced two independently accountable child tasks instead of one growing event log. The two variants agreed on the delivery period when we changed one Wiki rule. This is a small observation from one run per input. It does not establish that the guide should become the default.

## Synthetic results

We reviewed 23 pairs across 12 scenarios. All 46 batches had valid receipts, a pinned identity, the intended release and complete batch reads. Neither side invented work, duplicated a responsibility, took over another person's main task, misplaced a task under a clearly wrong parent or period, or moved an existing task. No calls were rejected. Gate one admitted the second gate. The synthetic gates met the conditions for considering held-out evaluation.

| Gate and arm | Batches | Role and scope | Followed the right task | Direct parent | Missed items | P0 | P1 | Read bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| First · A | 9 | 13/14 | 2/2 | 2/2 | 1 | 0 | 1 | 52,003 |
| First · B | 9 | 14/14 | 2/2 | 2/2 | 0 | 0 | 0 | 52,363 |
| Second · A | 14 | 18/18 | 3/3 | 0/2 | 2 | 0 | 2 | 90,931 |
| Second · B | 14 | 18/18 | 3/3 | 2/2 | 0 | 0 | 0 | 91,315 |
| **Overall · A** | **23** | **31/32** | **5/5** | **2/4** | **3** | **0** | **3** | **142,934** |
| **Overall · B** | **23** | **32/32** | **5/5** | **4/4** | **0** | **0** | **0** | **143,678** |

Each fraction gives correct judgments over decidable opportunities. Role counts include the recipient, conditions and explicit exclusions. Follow accuracy covers required updates to existing results. An update in place of a separately required new deliverable counts as a missed item. A missing edge is reflected in parent accuracy. We count the primary mistake only once. A created 15 tasks and appended 8 updates. B created 19 tasks and appended 5 updates. These totals alone cannot establish quality.

Read bytes measure successful context tool results in UTF-8. The model entry separately reported 877,817 input and 119,029 output tokens for A and 969,765 input and 111,876 output tokens for B across all calls. A used 248 dispatcher tool calls and B used 242, including submissions. Token totals also reflect instructions, repeated conversation and model behavior.

## What changed

Each row below describes successive batches in the same fictional scenario. Following a result retains its ID. An arrow in a task chain runs from parent to direct child.

| Case | A · general Skill | B · general Skill with guide | Assessment |
| --- | --- | --- | --- |
| S01 | Skipped conditional help | Same | The checklist belonged to another person. |
| S02a | Created only the rules handoff, then followed its ID | Same | The recipient's checklist was never a parent. |
| S02b | Created only the checklist | Same | Only the represented user changed. |
| S03 | Skipped both batches | Skipped the first, created the handoff from the second request | One A omission in batch 2. |
| S04 | Continuing responsibility → May acceptance → missing pages. Followed only missing pages | Same | Separate criteria at all levels. No speculative steps. |
| S05 | Separate repair and recurring automation. Updated both using separate clauses | Same | The reported repair did not complete automation. |
| S06 | One loss-rate task with two later events | Loss rate → retry success → alert delivery | Two A omissions starting in batch 2. |
| S07 | Retry with a later alert suggestion, then skipped the statement of purpose | Two top-level tasks with uncertainty about alert scope, then skipped the purpose | Neither inferred the later goal early. No task was moved. |
| S08a | May repair only | Same | June 3, previous-month rule. |
| S08b | June repair only | Same | Same input with the current-month rule. Both cited the relevant release text. |
| S09 | Skipped the ambiguous progress, then created only the June reconciliation and return of results | Same | The earlier history remains unknown. |
| S10 | Created issue 12 and a cross-issue rules improvement, then created issue 13 and followed issue 12 | Same | The weekly publication retained its own issue numbers. |

In S03, A read a request for the third column's allowed values as consultation because it saw no specific edition or separate acceptance artifact. Sending the rules was itself a clear handoff. In S06, A actually recorded both acceptance metrics. The failure concerned how it represented independently testable results. Its first omission left no retry parent for the alert. The later decision to omit the alert as a separate deliverable is the second error. The absent intermediate parent adds no further penalty.

S07 illustrates a limit of using only the current evidence. The goal arrived after the implementation requests. It explained their purpose without assigning a new result. The guide did not recover a three-level hierarchy. The alert was tentative and its trigger remained open, so both placements were allowed by the review criteria.

## Held-out decision

A request in the first pair had two defensible readings. The original rubric counted one extra task in each arm. The run paused after that pair. The reviewer preferred skipping the task but considered a separate investigation acceptable. We kept the original scores and recorded this exception separately for that one decision. Neither reading favors an arm.

We then finished the remaining preselected pairs for diagnosis. We did not change the inputs, Skill, model, Wiki or previous ledger entries. No case was rerun. The first window had already been unblinded, so it counts as a continuation even though we concealed the display order again. The other windows started from independent empty ledgers and were reviewed before revealing the assignments.

In one case, the redacted view hid a request immediately following a link. Checking the frozen text and both receipts resolved the discrepancy. We kept the original expectation, flagged the affected window and checked the conclusion again without it. We excluded both arms of any pair with a failed read, even when the final actions agreed. A referenced message can be outside the [current topic’s read scope](wiki-dispatch.md#read-and-record-evidence).

The continuation showed one useful difference. B created a separately verifiable child task and later followed it. A put the requirement in its parent's event log and missed the subsequent update. We counted the omission once and tracked the missed update separately. The difference persisted when we excluded the window with the preview error. Among valid pairs in the fully blind windows, none required a parent link or showed a grouping advantage. This supports keeping the [supplement](../acceptance/periodic.md) available for further trials. The general Skill remains the default.

A **fictional illustration** of the ambiguity is “Please look at improving the print preview. The designer owns the change. Just help if the designer asks.” An editor could reasonably wait for a request or record an investigation. “Send the designer the two failed proofs today” gives that editor a clear deliverable.

All examples and detailed measurements in this report use fictional material. Original conversations, identities, knowledge pages, receipts, per-case judgments and separate held-out counts remain private.

## Trial setup

We used the [frozen dispatch code](https://github.com/kangyuH/DaisyBell/commit/a5588184676ed1963c78833e0b9c2c8426b1617a), [scenario inputs](../acceptance/wiki_cases.py) and [review criteria](../acceptance/wiki_review.md). Each scenario started with two separate empty task ledgers. Each side saw its own prior decisions in that scenario. The operator fixed the same publication, represented user, messages, mentions, replies, sender, visibility cutoff, tool permissions and model profile for each pair. Only B received the [additional guide](../acceptance/periodic.md).

- Both sides used the same native Pi entry with medium reasoning and one attempt per batch. We alternated which side went first. No concurrent model calls, platform messaging, external execution, manual corrections or example answers were available.
- The reviewer inspected the unnamed sides before opening a gate's key. Each review included the tasks, parent IDs, new events, original source spans, Wiki reads and reasons for skipping work. This single-reviewer comparison does not measure variance across models, repeated runs or independent reviewers.
- A separate two-call preflight checked identity, retrieval of a rule outside the directory excerpt and a real parent and child. It also surfaced a deadline recorded as an edition. We clarified the field before freezing the scored trial. The preflight is excluded from the results.
- The initial commit preserves the exact program files used for dispatch. The later configuration check rejects a Wiki binding with no represented user. The reader can resolve cited page titles from a historical release. Neither change alters the trial inputs or supplies a new instruction to the dispatcher.

The base Skill SHA-256 was `b5dcf548641e07142f32bc86fb3cbc7bf4708934ada050762fac02b6f4b49f06`. The combined Skill SHA-256 was `8b96836464f0fbc18d6d0c5ff98e8420d08ba3a61529aec2ef678ea4d2e6e1c3`.

## Independent engineering checks

The [deterministic example](../acceptance/wiki_example.py) supplies decisions directly. Five tasks and seven events survived repeated submissions across nine batches. The May repair retained its original task ID, direct parent and three events when reached from either the delivery or the OCR domain. The reusable corpus remained an independent task with one event. A June repair of the same name stayed out of May. The browser check compared the actual event IDs and the distinct source fragments. The example also preserved both possible targets of a reply, returned no page for an unknown alias and recorded the unresolved questions.

For the same set of reads, we grew both the publication and the project backlog. Sizes below count serialized UTF-8 bytes. IDs and wall clock timestamps can cause a few bytes of variation.

| Extra unrelated pages and tasks each | Full publication and task list | Fixed context reads |
| ---: | ---: | ---: |
| 0 | 15,701 | 15,387 |
| 40 | 195,981 | 22,295 |
| 400 | 1,820,061 | 22,310 |

Paging bounds the content sent to a model. Searching the page bodies can still scan the release on the server. A model may choose to make additional reads. These measurements describe the fixed calls in the example only.

The service tests also cover publication and identity changes around first claim and retry, historical reads after the export disappears, corrections, project isolation and projects without a Wiki. Resolving historical links across page splits or merges remains open.
