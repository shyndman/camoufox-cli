# Issue tracker: GitHub

Issues and specs live in GitHub Issues for `shyndman/camoufox-cli`.
Use the `gh` CLI inside this clone; it resolves the repository from origin.

“Publish to the issue tracker” means create a GitHub issue. “Fetch the relevant ticket” means read the GitHub issue.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## Wayfinding operations

- Map: one issue labelled `wayfinder:map`, containing Notes,
  Decisions-so-far, and Fog.
- Child ticket: a sub-issue of the map, labelled `wayfinder:<type>`
  (`research`, `prototype`, `grilling`, or `task`).
- Link children: with gh 2.94+, use
  `gh issue edit <parent> --add-sub-issue <child>`.
  Otherwise POST to `repos/<owner>/<repo>/issues/<parent>/sub_issues`
  with `sub_issue_id=<child-database-id>` using `gh api`.
  If sub-issues are unavailable, use a task list in the map and
  `Part of #<map>` at the top of each child.
- Blocking: use native GitHub issue dependencies. POST to
  `repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by`
  with `issue_id=<blocker-database-id>`.
  Obtain database IDs using
  `gh api repos/<owner>/<repo>/issues/<number> --jq .id`.
  If dependencies are unavailable, use `Blocked by: #<number>` lines.
- Frontier: choose the first open child in map order with no open
  blockers and no assignee. Native dependencies expose the open blocker
  count as `issue_dependencies_summary.blocked_by`.
- Claim: `gh issue edit <number> --add-assignee @me`.
  This is the driving session's first write.
- Resolve: comment with the answer, close the ticket, and append a
  summary plus link to the map's Decisions-so-far.
