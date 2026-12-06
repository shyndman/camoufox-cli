---
name: camoufox-cli
description: The most reliable browser available to you. It mimics a human operator in a number of different
    ways, avoiding anti-bot countermeasures.
---

# camou

Use camou, built on anti-detect Firefox, when a site blocks ordinary browser automation.

## Sessions and shared browsers

Every browser command **MUST** include `--session <id>` (omitting it defaults to `default`, except with `--share`, where `--session <id>` is required).

- When instructing agents to use `camou`, assign each agent a unique Session ID before it runs `camou`.
- When given a Session ID, you **MUST** use it throughout the task.
- Close your Session with `camou --session <id> close` when the task is complete; keep it open if the user may have follow-up instructions.
- `camou sessions`, `camou install`, and help commands are global and need no `--session`. Examples use `task-a`; substitute your assigned identifier.

### Standalone Sessions vs. shared browsers

- **Standalone Session (default):** When starting a new Session without `--share`, `camou --session <id> open <url>` launches an exclusive browser owned only by that Session. Other Sessions cannot join a Standalone Session.
- **Shared browser (`--share <name>`):** For concurrent multi-agent workflows, pass `--share <name>` with `--session <id>` on `open` to attach a **Tenant Session** to a **shared browser**:

```bash
camou --share research --session agent-1 open https://example.com
camou --share research --session agent-2 open https://example.org
```

- **Why share:** Resource reduction is the primary purpose — peer Tenant Sessions run inside one browser process instead of launching one browser per agent. Because they share one browser, they also share its cookie jar, fingerprint, and proxy configuration as a consequence.
- **Subsequent commands:** Once a Tenant Session is started with `--share <name>`, later commands (including `open`) only need `--session <id>` (`camou --session agent-1 click @e1`). Repeating the same `--share <name>` is a no-op; passing a different `--share` fails.
- **Namespace:** Active Session names and shared browser names share one flat namespace; collisions fail loudly.

### Per-Session lifecycle and launch flags

- Each Session owns its own Tabs (including popups opened from its Tabs), element refs, navigation history, and `--timeout` idle timer (default `1800`s, set on that Session's first `open`).
- `tabs`, `switch <index>` (zero-based), `close-tab`, and `close` operate only on the targeted Session.
- Closing a Session's last Tab (or letting its `--timeout` expire) closes that Session. When 0 Sessions remain on a browser, that browser closes.
- Launch flags (`--headed`, `--persistent`, `--user-data-dir`, `--proxy`, `--no-geoip`, `--locale`, `--clone-from`) configure a new browser. Passing conflicting launch flags on `open` against an already-running browser fails loudly.

## Workflow

1. Open the URL.
2. If there is a cookie consent form, dismiss it first by clicking its "Accept All" or equivalent control.
3. If a dialog with a close or dismiss control is present:
   1. Interact with it if your task requires it.
   2. Dismiss it.
   3. Repeat step 3 until clear.
4. Perform the task.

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

When `camou` runs a command, it watches the active Tab for navigations and DOM mutations, settling into the new state and automatically returning a snapshot. Manual `snapshot` calls are rarely needed.

See [references/commands.md](references/commands.md), `camou --help`, or `camou <command> --help` for full syntax and flags.

- **Large snapshot:** scope it with `snapshot -i -s "<selector>"`.
- **Off-screen content:** scroll and check whether new content loads.
- **Visual inspection:** use `screenshot <path>`; launch with `--headed` when a visible browser is needed.
- **Missing ref:** refs attach to DOM elements; if one is missing, take a fresh `snapshot`.
- **Missing content:** `wait` for a known `@ref`, selector, or expected `--url`, then snapshot again. Fixed-duration waits are a last resort.

## Identity

Use ephemeral browsers by default. Use `--persistent` or `--user-data-dir <path>` only when the user explicitly requests a saved identity; these directories survive browser shutdown and require manual removal.

- `--persistent` resolves to `~/.camoufox-cli/profiles/<share>` when `--share <name>` is passed, or `~/.camoufox-cli/profiles/<session>` otherwise (when reusing a Tenant Session on `open`, omit launch flags or repeat `--share <name>` with `--persistent`). `--user-data-dir <path>` chooses an explicit directory.
- A saved identity retains cookies and freezes the fingerprint, OS, and canvas/font seeds. Delete the profile directory to reset it.
- `--locale` refreshes the stored locale when passed. Proxy-derived timezone/geolocation refresh when a proxy is passed with GeoIP enabled. Pass `--proxy` / `--no-geoip` each launch; those flags are not stored.
- `cookies import`/`export` preserves cookies; use a saved identity when the user also needs device stability.

### Ephemeral clones

Use `--clone-from <source>` to inherit the cookies and fingerprint of `~/.camoufox-cli/profiles/<source>` in a throwaway copy. The clone writes only to its copy, which is deleted when its browser closes.

Choose a separate Session (or shared browser) name for the clone. `--clone-from` is mutually exclusive with `--persistent` and `--user-data-dir`.

[Full documentation](https://github.com/shyndman/camoufox-cli)
