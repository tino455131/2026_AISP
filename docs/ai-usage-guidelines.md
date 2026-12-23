# AI Usage Guidelines

We updated these rules after the Week 12 cross-team review.

## Database checks

For AI-assisted changes that read or write task data, list the checks you ran with a test database in the PR. Mark any checks you could not run and explain why.

## AI disclosure

Every PR describes what AI produced and links to the [prompt log](../PROMPT_LOG.md) when AI was used. If the author worked without AI, write “AI assistance: none.”

## Teammate review

| What the PR changes in [`DECISIONS.md`](../DECISIONS.md) | Minimum teammate reviews |
| --- | --- |
| No changes to this file | One |
| Only fills in an existing **Code steward** field or appends a row to the [steward log](../DECISIONS.md#code-steward-review-log) | One |
| Any other change, including adding, revising or removing a decision | Two distinct teammates, including the code steward |

For AI changes that affect permissions or scope, a reviewer records that disallowed requests were declined and that private records stayed hidden.

### Approval and follow-up

- **Reviewer.** Every approval must include at least one specific question, concern, or suggestion about the change. Identify the relevant behavior or passage and explain why it matters. A blank approval or “LGTM” alone does not count.
  - **Code changes.** Run the relevant tests on your own machine. In the review, name the tests or commands you ran and report the results.
  - **Documentation only.** Reviewing the diff and preview on GitHub is sufficient. Name the files or links you checked and describe what you verified.
- **Revision cycle.** When a revision is needed, the reviewer selects **Request changes**. The author replies to each point with a link to the fix or a reason for keeping the original approach. The reviewer checks the updated diff and the author's replies before approving.
- **Code steward.** Before merging, leave a specific comment of your own. You can include it in your approval. Record each PR in one place in `DECISIONS.md`. Count each PR once. Two PRs in the same rotation count twice, even if either takes several rounds of review.
  - **With a decision.** Add your name and a direct link to your GitHub review in the decision's **Code steward** field.
  - **Without a decision.** Add one row per PR to the [steward log](../DECISIONS.md#code-steward-review-log) with your rotation start date, the PR link, your name and a direct link to your review. The rotation start date only identifies who was on duty.

**Review example** · [Ping's review of #122](https://github.com/tino455131/2026_AISP/pull/122#pullrequestreview-6440948194), translated and condensed

> I checked the PR template preview and followed both links in the new decision. If every PR needs a new decision entry, the two-reviewer rule will apply to every PR. Could we keep a separate log for routine reviews and clarify when a second reviewer is needed?
