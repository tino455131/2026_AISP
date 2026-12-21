# AI Usage Guidelines

We updated these rules after the Week 12 cross-team review.

## Database checks

For AI-assisted changes that read or write task data, list the checks you ran with a test database in the PR. Mark any checks you could not run and explain why.

## AI disclosure

Every PR describes what AI produced and links to the [prompt log](../PROMPT_LOG.md) when AI was used. If the author worked without AI, write “AI assistance: none.”

## Teammate review

Keep at least one teammate review, or two if [`DECISIONS.md`](../DECISIONS.md) changes. For AI changes that affect permissions or scope, a reviewer records that disallowed requests were declined and that private records stayed hidden.

### Approval and follow-up

- **Reviewer.** Every approval must include at least one specific question, concern, or suggestion about the change. Identify the relevant behavior or passage and explain why it matters. A blank approval or “LGTM” alone does not count.
- **Revision cycle.** When a revision is needed, the reviewer selects **Request changes**. The author replies to each point with a link to the fix or a reason for keeping the original approach. The reviewer checks the updated diff and the author's replies before approving.
- **Code steward.** Before merging, leave a specific comment of your own and record your name and a direct link to your GitHub review in the **Code steward** field of the relevant [decision log entry](../DECISIONS.md). You can include the comment in your approval.
