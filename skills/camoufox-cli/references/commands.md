# Command Reference

Complete reference for all `camou` commands. For quick start and common patterns, see [SKILL.md](../SKILL.md).

## Navigation

```bash
camou open <url>              # Navigate to URL (starts daemon and Browser if needed)
                              # Auto-prepends https:// if no protocol given
camou back                    # Go back in the active Tab
camou forward                 # Go forward in the active Tab
camou reload                  # Reload the active Tab
camou url                     # Print active Tab URL
camou title                   # Print active Tab title
camou close                   # Close current Session (and its Browser if no Sessions remain)
```

## Snapshot (DOM Analysis)

```bash
camou snapshot                # Full accessibility tree
camou snapshot -i             # Interactive elements only (recommended)
camou snapshot -s "#main"     # Scope to CSS selector
camou snapshot -i -s "form"   # Interactive + scoped
```

## Interactions (use @refs from snapshot)

```bash
camou click @e1               # Click element
camou fill @e1 "text"         # Clear and type
camou type @e1 "text"         # Type without clearing (append)
camou select @e1 "value"      # Select dropdown option
camou check @e1               # Toggle checkbox
camou hover @e1               # Hover over element
camou press Enter             # Press key
camou press "Control+a"       # Key combination
```

## Get Information

```bash
camou text @e1                # Get element text (by ref)
camou text body               # Get all text (by CSS selector)
camou url                     # Get active Tab URL
camou title                   # Get active Tab title
camou eval "document.title"   # Run JavaScript expression
```

## Screenshots and PDF

```bash
camou screenshot              # Screenshot to stdout (base64)
camou screenshot shot.png     # Save to file
camou screenshot --full s.png # Full-document screenshot
camou pdf output.pdf          # Save active Tab as PDF
```

## Scroll

```bash
camou scroll down             # Scroll down 500px (default)
camou scroll up               # Scroll up 500px
camou scroll down 1000        # Scroll down 1000px
```

## Wait

```bash
camou wait @e1                 # Wait for element to appear
camou wait 2000                # Wait milliseconds
camou wait ".results"          # Wait for CSS selector
camou wait --url "*/dashboard" # Wait for URL pattern
```

## Tabs

Each Session owns its own Tabs, including popups opened from its Tabs. `tabs`, `switch`, and `close-tab` only see and affect Tabs owned by the current Session.

```bash
camou --session <id> tabs      # List open Tabs in the Session
camou --session <id> switch 0  # Switch to a Tab in the Session (zero-based index)
camou --session <id> close-tab # Close active Tab
```

Closing a Session's last Tab closes that Session; when 0 Sessions remain on its Browser, the Browser closes.

## Cookies

Cookies belong to the Browser. On a Shared Browser, all attached Tenant Sessions share one cookie jar as a consequence of sharing one Browser, so `cookies` commands act on that Browser's cookie jar from any attached Tenant Session.

```bash
camou cookies list             # Dump cookies as JSON
camou cookies import file.json # Import cookies from file
camou cookies export file.json # Export cookies to file
```

## Sessions and Shared Browsers

```bash
camou sessions                                            # List active Sessions (with Shared Browser if any)
camou sessions --persistent                               # List on-disk persistent profiles
camou --session <id> <cmd>                                # Run command in a named Session
camou --share <name> --session <id> open <url>            # Start/join a Shared Browser as a Tenant Session
camou --session <id> close                                # Close only this Session
```

- **Standalone Session (default):** When starting a new Session without `--share`, `open` launches a Standalone Session with its own exclusive Browser (default `--session` is `default`). Other Sessions cannot join a Standalone Session.
- **Shared Browser (`--share <name>`):** Requires `--session <id>`. Primary purpose is resource reduction — peer Tenant Sessions share one Browser process instead of launching one per agent (with a shared cookie jar, fingerprint, and proxy as a consequence).
- **After first `open`:** Once a Tenant Session is attached with `--share <name>`, subsequent commands (including `open`) only need `--session <id>` and keep using that Shared Browser. Repeating the same `--share <name>` is a no-op; passing a different `--share` fails.
- **Namespace:** Active Session names and Shared Browser names share one flat namespace; collisions fail loudly.
- **Shutdown:** `close` closes only the targeted Session and its Tabs. When 0 Sessions remain on a Browser, that Browser closes; when 0 Browsers remain on the daemon, the daemon exits.

## JavaScript

```bash
camou eval "document.title"   # Simple expression
camou eval "document.querySelectorAll('img').length"
```

For complex JavaScript with nested quotes, use shell escaping carefully or pipe via stdin.

## Setup

```bash
camou install                 # Download the Camoufox executable
camou install --with-deps     # Download the Camoufox executable + system libs (Linux)
```

## Global Options

```bash
camou --session <id> ...       # Session name; isolates Tabs, refs, history, and idle timeout
camou --share <name> ...       # Shared Browser name to attach a Tenant Session to (requires --session)
camou --timeout <seconds> ...  # Per-Session idle timeout in seconds (default: 1800, set on first open)
camou --headed ...             # Show Browser window (not headless)
camou --json ...               # JSON output for parsing
camou --runtime-dir <path> ... # Directory for daemon socket, pid, lock, and log files (default: /tmp)
camou --persistent ...         # Persistent identity under ~/.camoufox-cli/profiles/<session|share>
camou --user-data-dir <path>   # Explicit profile directory (overrides --persistent)
camou --clone-from <source>    # Ephemeral copy of ~/.camoufox-cli/profiles/<source>, deleted on Browser close
camou --proxy <url> ...        # Proxy server (e.g. http://host:port or http://user:pass@host:port)
camou --no-geoip ...           # Disable automatic GeoIP spoofing (auto-enabled with --proxy)
camou --locale <tag> ...       # Force Browser locale (e.g. "en-US" or "en-US,zh-CN")
```

### Launch-flag conflicts

Browser launch flags (`--headed`, `--persistent`, `--user-data-dir`, `--proxy`, `--no-geoip`, `--locale`, `--clone-from`) initialize a new Browser. Passing an explicit launch flag on `open` that conflicts with an already-running Browser (Standalone or Shared) fails loudly.

### `--timeout`

`--timeout <seconds>` sets the per-Session idle timeout (default `1800`) when the Session is created on its first `open`; later commands do not change it. When a Session idles out, only that Session closes; its Browser closes once 0 Sessions remain.

### `--persistent` and `--user-data-dir`

Stores fingerprint, OS, canvas/font seeds, locale, and proxy-derived timezone/geolocation in `<profile-dir>/camoufox-cli.json` and reloads it on every launch with the same directory. `--persistent` resolves to `~/.camoufox-cli/profiles/<share>` when `--share <name>` is passed, or `~/.camoufox-cli/profiles/<session>` otherwise (on a later `open` for an active Tenant Session, omit launch flags or repeat `--share <name>` with `--persistent`). `--user-data-dir <path>` overrides it. Fingerprint, OS, and seeds are frozen — delete the directory to reset. `--locale` overwrites the stored locale when passed; `--proxy` + GeoIP re-derives timezone/geolocation each launch and writes back. `--proxy` and `--no-geoip` themselves are never stored. `--clone-from` is mutually exclusive with `--persistent` and `--user-data-dir`.
