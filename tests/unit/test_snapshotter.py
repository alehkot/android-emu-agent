"""Tests for UI snapshotter."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

from android_emu_agent.ui.snapshotter import ElementNode, Snapshot, UISnapshotter


class TestUISnapshotter:
    """Tests for UISnapshotter."""

    def test_parse_hierarchy_extracts_interactive_elements(
        self,
        sample_hierarchy_xml: bytes,
        sample_device_info: dict[str, Any],
        sample_context_info: dict[str, Any],
    ) -> None:
        """Should extract only interactive elements."""
        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(
            xml_content=sample_hierarchy_xml,
            session_id="s-test",
            generation=1,
            device_info=sample_device_info,
            context_info=sample_context_info,
        )

        # Should have 4 interactive elements (button, text with content, edittext, checkbox)
        # Note: TextView with text is included due to string-length(@text)>0
        assert len(snapshot.elements) >= 3

        # Check refs are assigned
        refs = [e.ref for e in snapshot.elements]
        assert "^g1a1" in refs
        assert "^g1a2" in refs

    def test_refs_include_snapshot_generation(
        self,
        sample_hierarchy_xml: bytes,
        sample_device_info: dict[str, Any],
        sample_context_info: dict[str, Any],
    ) -> None:
        """The same element index should remain distinct across snapshots."""
        snapshotter = UISnapshotter()

        first = snapshotter.parse_hierarchy(
            sample_hierarchy_xml,
            "s-test",
            7,
            sample_device_info,
            sample_context_info,
        )
        second = snapshotter.parse_hierarchy(
            sample_hierarchy_xml,
            "s-test",
            8,
            sample_device_info,
            sample_context_info,
        )

        assert first.elements[0].ref == "^g7a1"
        assert second.elements[0].ref == "^g8a1"

    def test_parse_hierarchy_assigns_correct_roles(
        self,
        sample_hierarchy_xml: bytes,
        sample_device_info: dict[str, Any],
        sample_context_info: dict[str, Any],
    ) -> None:
        """Should infer correct roles from class names."""
        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(
            xml_content=sample_hierarchy_xml,
            session_id="s-test",
            generation=1,
            device_info=sample_device_info,
            context_info=sample_context_info,
        )

        roles = {e.role for e in snapshot.elements}
        assert "button" in roles
        assert "textfield" in roles
        assert "checkbox" in roles

    def test_parse_bounds(self) -> None:
        """Should correctly parse bounds string."""
        snapshotter = UISnapshotter()
        bounds = snapshotter._parse_bounds("[100,200][300,400]")
        assert bounds == [100, 200, 300, 400]

    def test_parse_bounds_invalid(self) -> None:
        """Should return zeros for invalid bounds."""
        snapshotter = UISnapshotter()
        bounds = snapshotter._parse_bounds("invalid")
        assert bounds == [0, 0, 0, 0]

    def test_snapshot_to_dict(
        self,
        sample_hierarchy_xml: bytes,
        sample_device_info: dict[str, Any],
        sample_context_info: dict[str, Any],
    ) -> None:
        """Should convert snapshot to JSON-serializable dict."""
        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(
            xml_content=sample_hierarchy_xml,
            session_id="s-test",
            generation=1,
            device_info=sample_device_info,
            context_info=sample_context_info,
        )

        result = snapshot.to_dict()

        assert result["schema_version"] == 2
        assert result["session_id"] == "s-test"
        assert result["generation"] == 1
        assert "elements" in result
        assert len(result["elements"]) > 0


class TestInteractiveFilter:
    """Tests for interactive element filtering."""

    def test_includes_clickable_elements(self) -> None:
        """Should include clickable elements."""
        xml = b"""<hierarchy>
            <node class="View" clickable="true" bounds="[0,0][100,100]"/>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1

    def test_includes_focusable_elements(self) -> None:
        """Should include focusable elements."""
        xml = b"""<hierarchy>
            <node class="View" focusable="true" bounds="[0,0][100,100]"/>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1

    def test_infers_editable_state_from_edittext_class(self) -> None:
        """Compact snapshots should retain EditText nodes with unreliable editable flags."""
        xml = b"""<hierarchy>
            <node class="android.widget.EditText"
                  editable="false"
                  focusable="false"
                  clickable="false"
                  enabled="true"
                  bounds="[0,0][300,100]" />
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1
        assert snapshot.elements[0].role == "textfield"
        assert snapshot.elements[0].state["editable"] is True

    def test_includes_elements_with_text(self) -> None:
        """Should include elements with text content."""
        xml = b"""<hierarchy>
            <node class="TextView" text="Hello" bounds="[0,0][100,100]"/>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1
        assert snapshot.elements[0].text == "Hello"

    def test_excludes_non_interactive_elements(self) -> None:
        """Should exclude non-interactive elements."""
        xml = b"""<hierarchy>
            <node class="FrameLayout" bounds="[0,0][100,100]"/>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 0

    def test_compact_mode_promotes_child_text_to_clickable_container(self) -> None:
        """Compact snapshots should keep clickable rows discoverable without extra text noise."""
        xml = b"""<hierarchy>
            <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
                <node class="android.widget.LinearLayout"
                      clickable="true"
                      bounds="[0,200][1080,400]">
                    <node class="android.widget.TextView"
                          text="Settings"
                          bounds="[32,240][400,320]" />
                </node>
            </node>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1
        assert snapshot.elements[0].class_name == "android.widget.LinearLayout"
        assert snapshot.elements[0].label == "Settings"
        assert snapshot.elements[0].text is None

    def test_proxy_label_skips_icon_only_child_text(self) -> None:
        """A leading emoji or bullet must not hide the text that tells siblings apart."""
        xml = """<hierarchy>
            <node class="android.view.View" clickable="true" bounds="[0,0][300,100]">
                <node class="android.widget.TextView" text=".." bounds="[10,10][60,90]" />
                <node class="android.widget.TextView" text="Water" bounds="[70,10][290,90]" />
            </node>
            <node class="android.view.View" clickable="true" bounds="[300,0][600,100]">
                <node class="android.widget.TextView" text="\u2022" bounds="[310,10][360,90]" />
                <node class="android.widget.TextView" text="Reading" bounds="[370,10][590,90]" />
            </node>
            <node class="android.view.View" clickable="true" bounds="[600,0][700,100]">
                <node class="android.widget.TextView" text="\u2605" bounds="[610,10][690,90]" />
            </node>
        </hierarchy>""".encode()

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert [element.label for element in snapshot.elements] == ["Water", "Reading", "\u2605"]

    def test_focus_only_container_does_not_borrow_a_button_label(self) -> None:
        """A focus-only root, like Flutter's, must not be named after a button inside it."""
        xml = b"""<hierarchy rotation="0">
            <node class="android.widget.FrameLayout" focusable="true" bounds="[0,0][1280,2856]">
                <node class="android.widget.Button" content-desc="Encyclopedia"
                      clickable="true" focusable="true" bounds="[12,168][156,312]" />
                <node class="android.view.View" content-desc="Runic Oracle"
                      focusable="true" bounds="[216,206][558,275]" />
            </node>
        </hierarchy>"""

        snapshot = UISnapshotter().parse_hierarchy(xml, "s-1", 1, {}, {})

        labels = [element.label for element in snapshot.elements]
        assert labels.count("Encyclopedia") == 1
        assert snapshot.elements[0].class_name == "android.widget.FrameLayout"
        assert not snapshot.elements[0].label

    def test_list_is_not_named_after_its_first_row(self) -> None:
        """A tap on a list lands in its middle, so its label must not read like a row's."""
        xml = b"""<hierarchy>
            <node class="androidx.recyclerview.widget.RecyclerView" focusable="true"
                  scrollable="true" bounds="[0,0][1080,2400]">
                <node class="android.widget.TextView" text="2 contacts" bounds="[0,0][900,90]" />
                <node class="android.widget.LinearLayout" clickable="true" bounds="[0,90][900,180]">
                    <node class="android.widget.TextView" text="Alice" bounds="[9,99][90,171]" />
                </node>
                <node class="android.widget.LinearLayout" clickable="true" bounds="[0,180][900,270]">
                    <node class="android.widget.CheckBox" text="Bob" checkable="true"
                          clickable="true" bounds="[9,189][90,261]" />
                </node>
            </node>
        </hierarchy>"""

        elements = UISnapshotter().parse_hierarchy(xml, "s-1", 1, {}, {}).elements

        assert [(element.role, element.label) for element in elements] == [
            ("list", None),
            ("text", "2 contacts"),
            ("clickable", "Alice"),
            ("clickable", "Bob"),
            ("checkbox", "Bob"),
        ]

    def test_full_mode_keeps_structure_and_text_nodes(self) -> None:
        """Full snapshots should preserve container and text nodes."""
        xml = b"""<hierarchy>
            <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
                <node class="android.widget.LinearLayout"
                      clickable="true"
                      bounds="[0,200][1080,400]">
                    <node class="android.widget.TextView"
                          text="Settings"
                          bounds="[32,240][400,320]" />
                </node>
            </node>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(
            xml,
            "s-1",
            1,
            {},
            {},
            interactive_only=False,
        )

        classes = [element.class_name for element in snapshot.elements]
        assert "android.widget.FrameLayout" in classes
        assert "android.widget.LinearLayout" in classes
        assert "android.widget.TextView" in classes

    def test_compose_checkbox_role_comes_from_semantic_state(self) -> None:
        """Compose-style generic hosts should still infer checkbox semantics."""
        xml = b"""<hierarchy>
            <node class="android.view.View"
                  checkable="true"
                  checked="true"
                  clickable="true"
                  text="Remember me"
                  bounds="[0,0][100,100]" />
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1
        assert snapshot.elements[0].role == "checkbox"
        assert snapshot.elements[0].state["checked"] is True

    def test_radio_buttons_get_radio_role_not_button(self) -> None:
        """Radio class names contain "button" but must keep their selection role."""
        xml = b"""<hierarchy>
            <node class="android.widget.RadioButton" checkable="true" checked="true"
                  clickable="true" text="Daily" bounds="[0,0][100,50]" />
            <node class="com.google.android.material.radiobutton.MaterialRadioButton"
                  checkable="true" clickable="true" text="Weekly" bounds="[0,50][100,100]" />
            <node class="android.widget.ImageButton" clickable="true"
                  content-desc="Close" bounds="[0,100][100,150]" />
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert [element.role for element in snapshot.elements] == ["radio", "radio", "button"]

    def test_litho_view_is_kept_when_it_carries_accessible_label(self) -> None:
        """Litho host views should not be filtered out when they expose accessibility text."""
        xml = b"""<hierarchy>
            <node class="com.facebook.litho.LithoView"
                  clickable="true"
                  content-desc="Continue"
                  bounds="[0,0][300,120]" />
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})

        assert len(snapshot.elements) == 1
        assert snapshot.elements[0].label == "Continue"
        assert snapshot.elements[0].role == "clickable"


class TestSnapshotSizeWarning:
    """Tests for snapshot size warning."""

    def test_no_warning_for_small_snapshot(self) -> None:
        """Should not include warnings for snapshots under 20KB."""
        xml = b"""<hierarchy>
            <node class="Button" clickable="true" bounds="[0,0][100,100]" text="Click"/>
        </hierarchy>"""

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})
        result = snapshot.to_dict()

        assert "warnings" not in result

    def test_warning_for_large_snapshot(self) -> None:
        """Should include warning when snapshot exceeds 20KB."""
        # Build XML with 300 elements to exceed 20KB
        elements = []
        for i in range(300):
            elements.append(
                f'<node class="Button" clickable="true" bounds="[0,0][100,100]" '
                f'resource-id="com.example:id/button_{i}" '
                f'text="Button number {i} with some extra text to increase size" '
                f'content-desc="Description for button {i}"/>'
            )
        xml = f"<hierarchy>{''.join(elements)}</hierarchy>".encode()

        snapshotter = UISnapshotter()
        snapshot = snapshotter.parse_hierarchy(xml, "s-1", 1, {}, {})
        result = snapshot.to_dict()

        assert "warnings" in result
        assert len(result["warnings"]) == 1
        assert "exceeds 20KB" in result["warnings"][0]


class TestSnapshotJsonPayload:
    """Tests for single-pass snapshot serialization."""

    @staticmethod
    def _snapshot(element_count: int) -> Snapshot:
        return Snapshot(
            schema_version=2,
            session_id="s-1",
            generation=1,
            timestamp_ms=0,
            device={"serial": "emulator-5554"},
            context={"package": "com.example"},
            elements=[
                ElementNode(
                    ref=f"^g1a{index}",
                    role="button",
                    label="x" * 200,
                    resource_id=f"com.example:id/button{index}",
                    class_name="android.widget.Button",
                    bounds=[0, 0, 10, 10],
                    state={"clickable": True},
                )
                for index in range(element_count)
            ],
        )

    def test_payload_matches_to_dict(self) -> None:
        """The encoded form must be the serialization of the returned dict."""
        snapshot = self._snapshot(3)
        payload, encoded = snapshot.to_json_payload()

        assert json.loads(encoded) == payload
        assert payload == snapshot.to_dict()

    def test_serializes_once_when_within_size_target(self) -> None:
        """A normal snapshot must be serialized exactly once."""
        snapshot = self._snapshot(2)

        with patch("json.dumps", side_effect=json.dumps) as dumps:
            snapshot.to_json_payload()

        assert dumps.call_count == 1

    def test_oversized_snapshot_carries_warning(self) -> None:
        """The size warning must still be present and reflected in the encoded form."""
        snapshot = self._snapshot(200)
        payload, encoded = snapshot.to_json_payload()

        assert "warnings" in payload
        assert json.loads(encoded)["warnings"] == payload["warnings"]
