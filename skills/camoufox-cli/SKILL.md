---
name: camoufox-cli
description: The most reliable browser available to you. It mimics a human operator in a number of different
    ways, avoiding anti-bot countermeasures.
---

# camou

Use camou, built on anti-detect Firefox, when a site blocks ordinary browser automation.

## Session ownership

Every browser command **MUST** include `--session <id>`.

- If you are instructing agents to use camou, assign each agent a unique session ID before it runs camou.
- If you receive a session ID, you MUST use it throughout the task.
- You **MUST NOT** use `close --all` unless you are managing a team.
- Close your session when the task is complete; keep it open if the user may have follow-up instructions.

`camou sessions`, `camou install`, and help commands are global and need no session. Examples use `task-a`; substitute your assigned identifier.

## Workflow

1. Open the URL.
2. If there is a cookie consent form, it **MUST** be dismissed first. Click the form's "Accept All" control, or equivalent option.
3. If there is dialog with a close or dismiss control present:
   1. If your task requires that you interact with the dialog, do so.
   2. Close the dialog by clicking the dismiss or close control.
   3. Goto step 3
4. You are now free to perform whatever your task specifies on the page.

```bash
camou --session task-a open https://example.com/form # Returns a snapshot
# No cookie banner; the snapshot identifies Email as @e1.
camou --session task-a fill @e1 "user@example.com" # Returns a snapshot
# Still no banner; the fresh snapshot identifies Submit as @e2.
camou --session task-a click @e2
camou --session task-a snapshot -i
camou --session task-a close
```

## Commands and recovery

When `camou` runs a command, it watches the browser for navigations and DOM mutations, giving it ample time to settle into a new page state, if any. At this point, a snapshot is automatically returned from the command, so you should rarely need to use the `snapshot` command manually.

Use `camou --help` or `camou <command> --help` for command syntax and flags.

- **Large snapshot:** scope it with `snapshot -i -s "<selector>"`.
- **Off-screen content:** scroll, and see if new content loads
- **Visual inspection:** use `screenshot <path>`; launch with `--headed` when a visible browser is needed.
- **Missing ref:** in this unlikely case (because refs are persistent, attached to the DOM element) take a fresh `snapshot`
- **Missing content:** `wait` for a known `@element` or expected URL, then snapshot again. Keep in mind, the CLI will allow a DOM to settle before returning control to you, and provides an up-to-date snapshot. Fixed-duration waits are a last resort.

## Identity

Use ephemeral sessions by default. Use `--persistent` or `--user-data-dir <path>` only when the user explicitly requests a saved identity; these directories survive browser shutdown and require manual removal.

- `--persistent` stores the profile at `~/.camoufox-cli/profiles/<session>`; `--user-data-dir` chooses an explicit directory.
- A saved identity retains cookies and freezes the fingerprint, OS, and canvas/font seeds. Delete the profile directory to reset it.
- `--locale` refreshes the stored locale when passed. Proxy-derived timezone/geolocation refresh when a proxy is passed with GeoIP enabled. Pass `--proxy` / `--no-geoip` each launch; those flags are not stored.
- Cookie import/export preserves cookies; use a saved identity when the user also needs device stability.

### Ephemeral clones

Use `--clone-from <source>` to inherit the cookies and fingerprint of `~/.camoufox-cli/profiles/<source>` in a throwaway copy. The clone writes only to its copy, which is deleted when its daemon closes.

Choose a separate session identifier for the clone. `--clone-from` is mutually exclusive with `--persistent` and `--user-data-dir`.

[Full documentation](https://github.com/shyndman/camoufox-cli)
