# Coding Standards

## Design

### DRY (Single Source of Truth)

Every state invariant and domain operation should have one authoritative representation, one name, and one code path:

- **One source of state:** Do not store parallel structures that track the same membership or lifecycle state. Enforce the invariant at the single add/remove boundary instead.
- **One path per operation:** Do not invent a second helper or name for an existing state transition. Unify all callers on one operation.
- **No test-driven workarounds in production code:** Do not add production bookkeeping or guards solely because test stubs bypass normal setup paths; update the test stubs to use the real entry point.

## Naming

### Durations

Suffix every duration variable, field, parameter, and constant with its unit:

- `_s` for seconds (for example, `timeout_s`, `default_timeout_s`, `DAEMON_START_TIMEOUT_S`)
- `_ms` for milliseconds (for example, `wait_ms`, `quiet_ms`)
- `_us` for microseconds (for example, `latency_us`)
