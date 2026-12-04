# Single async daemon, Shared Browsers, and Tenant Sessions

Status: accepted

We are consolidating `camoufox-cli` onto strictly one async daemon (`asyncio` + `AsyncCamoufox` + `playwright.async_api` + async `HumanTyper`) managing both exclusive Browsers (owned by Standalone Sessions) and Shared Browsers (created explicitly via `--share <name>` to host peer Tenant Sessions). We are also removing `close --all` completely and dropping speculative `"has been closed"` auto-relaunch recovery in `open`.

## Considered Options

- **Upstream per-session daemons + `--tab <name>`** (`Bin-Huang/camoufox-cli@9cf9b89bc1afa7b37aab35c2527eac6c1a073f77`): Rejected because (a) `--tab foo close` silently kills sibling tabs in the same browser, (b) `close-tab` errors when the last finishing agent tries to clean up, (c) `switch <index>` can alias or hijack another agent's tab, (d) sync Playwright head-of-line blocks across tabs (especially severe with `HumanTyper` and `PageObserver` DOM settling), (e) CLI-side `.sock` unlinking remains racy, and (f) per-session daemons would require filesystem symlinks or socket scanning to route Session-level tab ownership.
- **Host/Guest asymmetry (joining an existing Standalone Session's Browser)**: Rejected because it introduces asymmetric close and idle-timeout edge cases when a host closes or times out while guests remain active. Keeping Standalone Browsers strictly exclusive and Shared Browsers strictly peer-owned eliminates that entire class of bugs.
- **Implicit TTY-based session namespacing**: Rejected because non-TTY shells and runners have no TTY, subagents in the same terminal share a TTY anyway, and cross-terminal inspection or cleanup breaks.
- **Keeping `close --all`**: Rejected because a single daemon is a shared resource across potentially unrelated agents and terminals; a global kill switch creates an unacceptable blast radius.

## Consequences

- Strictly one daemon process runs per machine (enforced via `fcntl.flock` on `.lock`, `SOMAXCONN` listen backlog, and the CLI never unlinking `.sock` files), shutting down immediately when its last Browser closes (or after the default idle timeout if no Browser ever launches).
- Active Session names and Shared Browser names share a single flat namespace where collisions fail loudly.
- `--share <name>` requires an explicit `--session <id>` (plain `camou open ...` without `--share` still defaults `--session` to `"default"`), auto-starts the Shared Browser on first `open` with no phantom Tab, resolves bare `--persistent` to the Shared Browser name, and treats repeating the same `--share` as a no-op while rejecting conflicting Shared Browsers or attempts to attach an active Standalone Session.
- Launch flags (`--headed`, `--persistent`, `--user-data-dir`, `--proxy`, `--no-geoip`, `--locale`, `--clone-from`) initialize a new Browser and error loudly if explicitly passed with conflicting values against an already-running Browser.
- Sharing a Browser exists primarily for resource reduction; the shared cookie jar is a consequence (`cookies` commands work from any Session on the Browser).
- `--timeout` is a per-Session idle timeout; closing or idling out a Session's last Tab closes that Session, and 0 remaining Sessions closes its Browser.
- Popups (`page.on("popup")`, recursively) and external closes (`page.on("close")`) are tracked per Session; tab-change injection is strictly per Session.
- Browser and page deaths fail loudly instead of silently attempting speculative auto-relaunch.
