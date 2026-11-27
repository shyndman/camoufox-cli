"""Tests for ref registry: parsing Playwright AI snapshots and resolving refs."""

from camoufox_cli.refs import (
    INTERACTIVE_ROLES,
    RefRegistry,
    filter_interactive_snapshot,
)


class TestLoadFromAiSnapshot:
    def test_basic_snapshot(self):
        registry = RefRegistry()
        aria = '- link "About" [ref=e1]\n- button "Submit" [ref=e2]'
        refs = registry.load_from_ai_snapshot(aria)
        assert refs == frozenset({"e1", "e2"})
        assert len(registry) == 2

    def test_assigns_roles_names_and_attributes(self):
        registry = RefRegistry()
        aria = (
            "- generic [active] [ref=e1]:\n"
            '  - heading "Home" [level=1] [ref=e2]\n'
            '  - link "About" [ref=e3] [cursor=pointer]:'
        )
        _ = registry.load_from_ai_snapshot(aria)

        e1 = registry.resolve("e1")
        assert e1 is not None
        assert e1.role == "generic"
        assert e1.name == ""

        e2 = registry.resolve("e2")
        assert e2 is not None
        assert e2.role == "heading"
        assert e2.name == "Home"

        e3 = registry.resolve("e3")
        assert e3 is not None
        assert e3.role == "link"
        assert e3.name == "About"

    def test_ignores_lines_without_refs(self):
        registry = RefRegistry()
        aria = (
            "- generic [ref=e1]:\n"
            "  - text: plain label\n"
            "  - /url: https://example.com\n"
            '  - option "Red" [selected]\n'
            '  - button "OK" [ref=e4]'
        )
        refs = registry.load_from_ai_snapshot(aria)
        assert refs == frozenset({"e1", "e4"})
        assert len(registry) == 2

    def test_nth_disambiguation(self):
        registry = RefRegistry()
        aria = '- link "Home" [ref=e1]\n- link "Home" [ref=e5]'
        _ = registry.load_from_ai_snapshot(aria)
        e1 = registry.resolve("e1")
        e5 = registry.resolve("e5")
        assert e1 is not None and e5 is not None
        assert e1.nth == 0
        assert e5.nth == 1
        assert e1.role == e5.role == "link"
        assert e1.name == e5.name == "Home"

    def test_escaped_quotes_and_brackets_in_name(self):
        registry = RefRegistry()
        aria = r'- button "Say \"Hi\" [ref=e99]" [ref=e8]'
        refs = registry.load_from_ai_snapshot(aria)
        assert refs == frozenset({"e8"})
        e8 = registry.resolve("e8")
        assert e8 is not None
        assert e8.role == "button"

    def test_clears_previous_entries(self):
        registry = RefRegistry()
        _ = registry.load_from_ai_snapshot('- link "A" [ref=e1]')
        assert len(registry) == 1
        _ = registry.load_from_ai_snapshot(
            '- button "B" [ref=e2]\n- button "C" [ref=e3]'
        )
        assert len(registry) == 2
        assert registry.resolve("e1") is None
        entry = registry.resolve("e2")
        assert entry is not None
        assert entry.role == "button"

    def test_empty_snapshot(self):
        registry = RefRegistry()
        refs = registry.load_from_ai_snapshot("")
        assert refs == frozenset()
        assert len(registry) == 0


class TestFilterInteractiveSnapshot:
    def test_keeps_only_interactive_roles_with_existing_refs(self):
        aria = (
            "- generic [active] [ref=e1]:\n"
            '  - heading "Title" [level=1] [ref=e2]\n'
            '  - link "Click" [ref=e3] [cursor=pointer]:\n'
            "    - /url: https://example.com\n"
            "  - text: hello\n"
            '  - button "OK" [ref=e8]'
        )
        result = filter_interactive_snapshot(aria)
        assert result == (
            '  - link "Click" [ref=e3] [cursor=pointer]:\n  - button "OK" [ref=e8]'
        )


class TestResolveAndClear:
    def test_with_at_prefix(self):
        registry = RefRegistry()
        _ = registry.load_from_ai_snapshot('- link "Test" [ref=e1]')
        assert registry.resolve("@e1") is not None

    def test_without_at_prefix(self):
        registry = RefRegistry()
        _ = registry.load_from_ai_snapshot('- link "Test" [ref=e1]')
        assert registry.resolve("e1") is not None

    def test_nonexistent_ref(self):
        registry = RefRegistry()
        _ = registry.load_from_ai_snapshot('- link "Test" [ref=e1]')
        assert registry.resolve("e999") is None

    def test_clear_empties_registry(self):
        registry = RefRegistry()
        _ = registry.load_from_ai_snapshot('- link "Test" [ref=e1]')
        registry.clear()
        assert len(registry) == 0
        assert registry.resolve("e1") is None


class TestInteractiveRoles:
    def test_common_interactive_roles(self):
        for role in (
            "link",
            "button",
            "textbox",
            "checkbox",
            "radio",
            "combobox",
            "tab",
        ):
            assert role in INTERACTIVE_ROLES

    def test_non_interactive_roles(self):
        for role in ("heading", "img", "list", "listitem", "text", "paragraph"):
            assert role not in INTERACTIVE_ROLES
