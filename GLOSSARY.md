# camoufox-cli

Anti-detect browser automation CLI and daemon for AI agents, powered by Camoufox.

## Language

**Browser**:
A running Camoufox process and its browser context, encapsulating a single fingerprint, cookie jar, proxy configuration, and profile.
_Avoid_: Browser-session, instance, context

**Shared Browser**:
A Browser created explicitly to host multiple peer Tenant Sessions for resource reduction, closing when its last Tenant Session closes.
_Avoid_: Host, host browser, browser pool, share-id

**Session**:
An isolated handle owning a set of Tabs, an active Tab, element refs, navigation history, and an idle timeout inside one Browser.
_Avoid_: Tab group, agent-session

**Standalone Session**:
A Session that owns its Browser exclusively and cannot be joined by other Sessions.
_Avoid_: Browser-owning session, host session

**Tenant Session**:
A Session attached to a Shared Browser that owns its own Tabs, element refs, navigation history, and idle timeout as an equal peer with other Tenant Sessions on that Browser.
_Avoid_: Guest session, shared session, sharing session, tab-group-owning session, hosted session

**Tab**:
A single browser page within a Session.
_Avoid_: Page
