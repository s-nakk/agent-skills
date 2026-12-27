# Issue Workflow

## Start

1. Read the repository's agent rule file (`AGENTS.md`, `CLAUDE.md`) and any documentation index it points to
2. Confirm `gh auth status` and the repository identity with `gh repo view --json nameWithOwner`
3. Inspect the current checkout with `git status -sb`
4. If code or tracked docs will change, create a dedicated worktree from `origin/main` (or the base branch the user named). Follow the repository's worktree location rule if one exists

When the user did not specify an Issue number, list open Issues and choose the highest-priority actionable one.
Prefer the repository's priority labels (for example `priority:p0` before `priority:p1`), then incident or production labels.
Do not change selection if the user names an Issue.

## Create (only when no Issue exists)

Create a new Issue only when the user asked for a change that has no Issue yet, or explicitly asked for one. Creation is a single call. After the number or URL comes back, the Issue is read-only.

Body structure (Japanese, non-engineer first):

```markdown
## 背景
<利用者に見える現象、または依頼の目的を 1〜3 文で>

## 初期 scope
- <この Issue で扱う変更>

## 非 scope
- <似ているが今回扱わない変更>

## 初期受け入れ条件
- [ ] AC-01 <前提 / 操作 / 観測できる結果>
- [ ] AC-02 ...
```

```bash
gh issue create --title "<利用者の言葉で 1 行>" --body-file <path> --label <repository の規約に沿った label>
gh issue view <issue-number> --json number,title,url,state
```

Record the number and URL from the `gh issue view` output. Do not edit the Issue afterwards to add findings, refined acceptance criteria, or links. Later refinements go to the design artifact, the PR body, and the completion report.

## Triage

Collect current facts before editing.

```bash
gh issue view <issue-number> --json number,title,body,labels,state,url
gh pr list --state open --search "<issue-number> in:body"
```

If Project state matters, read the live GitHub Project state. Do not assume old memory is current.

Existing Issues stay read-only. Labels, Project status, comments, and state change only when the current user request names the Issue, the field, and the value.

## Implementation

Follow the repository workflow (confirm requirements → test-case planning → Red → Green → contract/doc sync).

1. Confirm requirements and, for behavior-changing new features or major changes, plan test cases (`test-case-matrix`) before implementation (sync long-lived specs / API schemas in the same PR when contracts change)
2. Add a failing test / regression test and run it (Red)
3. Implement the smallest fix (Green)
4. Run focused tests, relevant surrounding tests, full relevant project tests, build, lint / type-check, and `git diff --check`
5. Create a scoped commit of the verified change on the feature branch (required before stamping `finish-gate.py` or running commit-snapshot review)
6. In the parent session, run the finishing flow (`review` → `finish-change` when available), delegating only the read-only adversarial review (`independent-final-review`) to a separate reviewer session against the open draft PR when one exists and otherwise against the base and committed head SHAs. When fixes are needed, apply them in the parent session, re-verify, create a new commit, and resume the same reviewer session for a diff-only re-review of the updated head

Use library documentation tools (for example Context7 MCP) for framework APIs.
Use live logs, API probes, tests, and GitHub state instead of guesses.

## Commit And PR

Stage only the intended files.
Commit message subject and body must be Japanese (technical identifiers stay in their original form).
Push the branch and create a draft PR only when the user or the repository's rule file asks for it (`SKILL.md` §Push And PR Policy).

Before creating a new PR, check whether the branch already has an open PR.

```bash
gh pr list --head "$(git branch --show-current)" --json number,title,isDraft,autoMergeRequest,url
```

If an existing draft PR without auto-merge exists, update it instead of creating a duplicate.
If the existing PR is ready or auto-merge is enabled, stop and ask.

Default to `gh pr create --draft`. Use a non-draft PR only when the user asks for it.

## PR Body

Use `../assets/pr-body-template.md`.
Replace placeholders with actual facts.
Keep `Refs #<issue-number>` in the body unless the user explicitly requested auto close.
Write for non-engineers by default.
Describe behavior in business language (for example `問い合わせ一覧の絞り込み`, `予約案内の表示`) instead of code identifiers when possible.
Put exact command names, file paths, method names, and error names only where they are needed for verification or developer handoff.

Do not write `対象: GitHub Issue 133`.
That text does not create GitHub linkage.
Write `Refs #133`.

Do not use `Fixes`, `Closes`, or `Resolves` by default.
Those keywords close the Issue when the PR is merged into the default branch.

## Final Checks

After PR creation or update, verify the PR and Issue linkage.

```bash
gh pr view <pr-number> --json number,title,isDraft,headRefName,baseRefName,url,body,closingIssuesReferences
gh api repos/<owner>/<repo>/issues/<issue-number>/timeline \
  -H 'Accept: application/vnd.github+json' \
  --jq '.[] | select(.event == "cross-referenced" or .event == "connected" or .event == "referenced")'
```

If the timeline does not show the reference yet, the PR body must still contain `Refs #<issue-number>`.
Report that distinction honestly.

## Completion Report

Report these facts.

- Issue number and PR URL
- Branch and commit
- What changed
- Verification commands with pass or fail results
- Independent review result (reviewed head SHA, blocker count and resolution, anything left open)
- Whether the PR is linked with `Refs #番号`
- Whether any Issue field was changed, and the user instruction that authorized it

Use non-engineer-friendly Japanese for the summary and impact.
Avoid exposing internal identifiers unless the user asks for implementation details.

If a temporary worktree was created and is clean after the review cycle, remove it with `git worktree remove <path>`.
Do not remove a dirty worktree without explicit confirmation.
