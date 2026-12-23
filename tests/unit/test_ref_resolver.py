"""Tests for ref resolver."""

from __future__ import annotations

from typing import Any

import pytest

from android_emu_agent.ui.ref_resolver import LocatorBundle, RefResolver

FIELD = "android.widget.EditText"
LIST = "android.view.View"


@pytest.mark.parametrize(
    ("seen", "now", "same"),
    [
        pytest.param({"text": "OK"}, {"text": "OK", "bounds": [0, 500, 90, 590]}, True, id="moved"),
        pytest.param(
            {"resource_id": "android:id/button1", "text": "OK"},
            {"resource_id": "android:id/button1", "text": "Delete"},
            False,
            id="other-dialog-in-the-same-place",
        ),
        pytest.param(
            {"resource_id": "app:id/row", "label": "Alice"},
            {"resource_id": "app:id/row", "label": "Bob"},
            False,
            id="other-row-in-the-same-place",
        ),
        pytest.param(
            {"resource_id": "one:id/ok"}, {"resource_id": "two:id/ok"}, False, id="other-app"
        ),
        pytest.param({}, {}, True, id="nameless-in-place"),
        pytest.param({}, {"bounds": [0, 1, 90, 91]}, False, id="nameless-moved"),
        pytest.param(
            {"class": LIST, "state": {"scrollable": True}},
            {"class": LIST, "bounds": [0, 0, 90, 200]},
            True,
            id="nameless-list-grew",
        ),
        pytest.param(
            {"class": FIELD, "text": "", "hint": "Email"},
            {"class": FIELD, "text": "a@b.c", "hint": "Email", "bounds": [0, 9, 90, 200]},
            True,
            id="field-was-typed-into",
        ),
        pytest.param(
            {"class": FIELD, "hint": "Email"},
            {"class": FIELD, "hint": "Password"},
            False,
            id="other-field-in-the-same-place",
        ),
        pytest.param(
            {"class": FIELD, "text": ""},
            {"class": FIELD, "text": "a", "bounds": [0, 0, 70, 90]},
            True,
            id="nameless-field-was-typed-into",
        ),
        pytest.param(
            {"class": FIELD}, {"class": FIELD, "bounds": [0, 90, 90, 180]}, False, id="other-field"
        ),
    ],
)
def test_ref_matches_only_the_element_the_agent_saw(
    seen: dict[str, Any], now: dict[str, Any], same: bool
) -> None:
    """An action on a ref presses whatever this accepts, so every name shown has to agree."""
    common = {"ref": "^g1a1", "class": "android.widget.Button", "bounds": [0, 0, 90, 90]}
    locator = LocatorBundle.from_dict({**common, **seen}, generation=1)

    assert locator.matches(LocatorBundle.from_dict({**common, **now}, generation=2)) is same


def test_stale_ref_is_not_rebound_to_one_of_several_lookalikes() -> None:
    """A "Delete" button per row looks the same in every row."""
    delete = {"class": "android.widget.Button", "text": "Delete"}
    resolver = RefResolver()
    rows = [[0, 0, 90, 90], [0, 90, 90, 180]]
    resolver.store_refs("s-1", 1, [{**delete, "ref": "^g1a1", "bounds": rows[0]}])
    resolver.store_refs(
        "s-1", 2, [{**delete, "ref": f"^g2a{i}", "bounds": row} for i, row in enumerate(rows)]
    )
    stale, _ = resolver.resolve_ref("s-1", "^g1a1", current_generation=2)

    assert stale is not None
    assert resolver.rebind_locator("s-1", stale, current_generation=2) is None


class TestRefResolver:
    """Tests for RefResolver."""

    def test_store_and_resolve_ref(self) -> None:
        """Should store and resolve refs correctly."""
        resolver = RefResolver()

        elements = [
            {
                "ref": "^a1",
                "resource_id": "com.test:id/button",
                "content_desc": "Submit",
                "text": "Submit",
                "class": "Button",
                "bounds": [100, 200, 300, 250],
            },
        ]

        resolver.store_refs("s-1", generation=1, elements=elements)
        bundle, is_stale = resolver.resolve_ref("s-1", "^a1", current_generation=1)

        assert bundle is not None
        assert bundle.ref == "^a1"
        assert bundle.resource_id == "com.test:id/button"
        assert is_stale is False

    def test_resolve_stale_ref(self) -> None:
        """Should mark refs from old generations as stale."""
        resolver = RefResolver()

        elements = [{"ref": "^a1", "class": "Button", "bounds": [0, 0, 100, 100]}]
        resolver.store_refs("s-1", generation=1, elements=elements)

        bundle, is_stale = resolver.resolve_ref("s-1", "^a1", current_generation=5)

        assert bundle is not None
        assert is_stale is True

    def test_resolve_missing_ref(self) -> None:
        """Should return None for missing refs."""
        resolver = RefResolver()

        bundle, is_stale = resolver.resolve_ref("s-1", "^a99", current_generation=1)

        assert bundle is None
        assert is_stale is False

    def test_generation_qualified_ref_does_not_retarget_current_collision(self) -> None:
        """A stale qualified ref should resolve only to its original generation."""
        resolver = RefResolver()
        resolver.store_refs(
            "s-1",
            generation=1,
            elements=[{"ref": "^g1a1", "text": "Increment", "bounds": [0, 0, 100, 100]}],
        )
        resolver.store_refs(
            "s-1",
            generation=2,
            elements=[{"ref": "^g2a1", "text": "Confirm", "bounds": [0, 0, 100, 100]}],
        )

        bundle, is_stale = resolver.resolve_ref("s-1", "^g1a1", current_generation=2)

        assert bundle is not None
        assert bundle.text == "Increment"
        assert bundle.generation == 1
        assert is_stale is True

    def test_ambiguous_legacy_ref_is_rejected(self) -> None:
        """Legacy tokens reused by multiple generations should fail closed."""
        resolver = RefResolver()
        resolver.store_refs(
            "s-1",
            generation=1,
            elements=[{"ref": "^a1", "text": "Increment", "bounds": [0, 0, 100, 100]}],
        )
        resolver.store_refs(
            "s-1",
            generation=2,
            elements=[{"ref": "^a1", "text": "Confirm", "bounds": [0, 0, 100, 100]}],
        )

        bundle, is_stale = resolver.resolve_ref("s-1", "^a1", current_generation=2)

        assert bundle is None
        assert is_stale is False

    def test_cleanup_old_generations(self) -> None:
        """Should cleanup generations older than current - 2."""
        resolver = RefResolver()

        # Store refs for multiple generations
        for gen in range(1, 6):
            elements = [{"ref": f"^a{gen}", "class": "View", "bounds": [0, 0, 100, 100]}]
            resolver.store_refs("s-1", generation=gen, elements=elements)

        # After storing gen 5, gens 1 and 2 should be cleaned up
        bundle, _ = resolver.resolve_ref("s-1", "^a1", current_generation=5)
        assert bundle is None  # Gen 1 was cleaned up

        bundle, _ = resolver.resolve_ref("s-1", "^a3", current_generation=5)
        assert bundle is not None  # Gen 3 still exists

    def test_clear_session(self) -> None:
        """Should clear all refs for a session."""
        resolver = RefResolver()

        elements = [{"ref": "^a1", "class": "View", "bounds": [0, 0, 100, 100]}]
        resolver.store_refs("s-1", generation=1, elements=elements)

        resolver.clear_session("s-1")

        bundle, _ = resolver.resolve_ref("s-1", "^a1", current_generation=1)
        assert bundle is None

    def test_rebind_locator_finds_a_moved_element_in_latest_generation(self) -> None:
        """Should rebind stale refs to the element with the same names, wherever it is now."""
        resolver = RefResolver()

        resolver.store_refs(
            "s-1",
            generation=1,
            elements=[
                {
                    "ref": "^a1",
                    "label": "Settings",
                    "class": "android.widget.LinearLayout",
                    "bounds": [0, 100, 100, 160],
                    "index": 0,
                    "ancestry_path": "hierarchy/android.widget.FrameLayout/android.widget.LinearLayout",
                }
            ],
        )
        resolver.store_refs(
            "s-1",
            generation=2,
            elements=[
                {
                    "ref": "^a9",
                    "resource_id": "com.test:id/settings_row",
                    "label": "Settings",
                    "class": "android.widget.LinearLayout",
                    "bounds": [0, 300, 100, 360],
                    "index": 0,
                    "ancestry_path": "hierarchy/android.widget.FrameLayout/android.widget.LinearLayout",
                }
            ],
        )

        stale_locator, is_stale = resolver.resolve_ref("s-1", "^a1", current_generation=2)

        assert stale_locator is not None
        assert is_stale is True

        rebound = resolver.rebind_locator("s-1", stale_locator, current_generation=2)

        assert rebound is not None
        assert rebound.ref == "^a9"
        assert rebound.resource_id == "com.test:id/settings_row"

    def test_rebind_locator_normalizes_compose_test_tag_resource_ids(self) -> None:
        """Compose test tags should match whether or not a package prefix is present."""
        resolver = RefResolver()

        resolver.store_refs(
            "s-1",
            generation=1,
            elements=[
                {
                    "ref": "^a1",
                    "resource_id": "compose_login_button",
                    "role": "clickable",
                    "state": {"clickable": True},
                    "class": "android.view.View",
                    "bounds": [0, 0, 100, 100],
                }
            ],
        )
        resolver.store_refs(
            "s-1",
            generation=2,
            elements=[
                {
                    "ref": "^a4",
                    "resource_id": "com.example:id/compose_login_button",
                    "role": "clickable",
                    "state": {"clickable": True},
                    "class": "android.view.View",
                    "bounds": [20, 20, 120, 120],
                }
            ],
        )

        stale_locator, is_stale = resolver.resolve_ref("s-1", "^a1", current_generation=2)

        assert stale_locator is not None
        assert is_stale is True

        rebound = resolver.rebind_locator("s-1", stale_locator, current_generation=2)

        assert rebound is not None
        assert rebound.ref == "^a4"
        assert rebound.resource_id == "com.example:id/compose_login_button"


class TestLocatorBundle:
    """Tests for LocatorBundle creation."""

    def test_ancestry_hash_computed(self) -> None:
        """Should compute ancestry hash from element properties."""
        resolver = RefResolver()

        elements = [
            {
                "ref": "^a1",
                "resource_id": "com.test:id/btn",
                "class": "Button",
                "bounds": [100, 200, 300, 250],
            },
        ]

        resolver.store_refs("s-1", generation=1, elements=elements)
        bundle, _ = resolver.resolve_ref("s-1", "^a1", current_generation=1)

        assert bundle is not None
        assert len(bundle.ancestry_hash) == 8  # MD5 truncated to 8 chars

    def test_bundle_to_dict(self) -> None:
        """Should convert bundle to dict for storage."""
        resolver = RefResolver()

        elements = [
            {
                "ref": "^a1",
                "resource_id": "com.test:id/btn",
                "content_desc": "Submit button",
                "text": "Submit",
                "class": "Button",
                "bounds": [100, 200, 300, 250],
            },
        ]

        resolver.store_refs("s-1", generation=1, elements=elements)
        bundle, _ = resolver.resolve_ref("s-1", "^a1", current_generation=1)

        assert bundle is not None
        result = bundle.to_dict()

        assert result["ref"] == "^a1"
        assert result["generation"] == 1
        assert result["resource_id"] == "com.test:id/btn"
        assert result["bounds"] == [100, 200, 300, 250]

    def test_bundle_survives_storage(self) -> None:
        """A ref resolved from the database has to match the same element as one from memory."""
        bundle = LocatorBundle.from_dict(
            {
                "ref": "^g1a1",
                "resource_id": "com.test:id/email",
                "class": FIELD,
                "bounds": [100, 200, 300, 250],
                "label": "Email",
                "hint": "Email",
                "state": {"editable": True},
                "ancestry_path": "hierarchy/android.widget.EditText",
            },
            generation=1,
        )

        assert LocatorBundle.from_dict(bundle.to_dict()) == bundle
