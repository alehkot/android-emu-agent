"""Ref resolver - Locator bundles, drift detection, stale ref handling."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from android_emu_agent.ui.refs import ref_generation
from android_emu_agent.ui.snapshotter import is_text_field

if TYPE_CHECKING:
    from android_emu_agent.ui.snapshotter import ElementNode

logger = structlog.get_logger()


@dataclass
class LocatorBundle:
    """What a snapshot showed of an element, used to find that element again."""

    ref: str
    generation: int
    resource_id: str | None
    content_desc: str | None
    text: str | None
    class_name: str
    bounds: list[int]
    ancestry_hash: str
    index: int  # Position among siblings
    role: str = "element"
    state: dict[str, bool] = field(default_factory=dict)
    label: str | None = None
    hint: str | None = None  # What a text field asks for, whatever has been typed into it
    ancestry_path: str = ""  # Path from root like "FrameLayout/LinearLayout/Button"

    @property
    def editable(self) -> bool:
        """Return whether the element accepts typed text."""
        return self.state.get("editable", False) or is_text_field(self.class_name)

    def matches(self, other: LocatorBundle | ElementNode) -> bool:
        """Return whether another element still looks like the one the agent saw.

        Every name the snapshot showed has to agree. One in common is not enough: every dialog
        has an android:id/button1, and list rows share a row id. An element without a name
        has only its place to go by.
        """
        text = RefResolver.normalize_text
        if self.class_name != other.class_name:
            return False
        if self.resource_id and not RefResolver.same_resource_id(
            self.resource_id, other.resource_id or ""
        ):
            return False
        if self.content_desc and text(self.content_desc) != text(other.content_desc):
            return False
        named = bool(self.resource_id or self.content_desc)

        if self.editable:
            # Its text is a value, which typing changes. The hint says which field it is.
            if self.hint and other.hint:
                return text(self.hint) == text(other.hint)
            return named or self._has_place_of(other)

        for mine, theirs in ((self.text, other.text), (self.label, other.label)):
            if mine and text(mine) != text(theirs):
                return False
        return named or bool(self.text or self.label) or self._has_place_of(other)

    def _has_place_of(self, other: LocatorBundle | ElementNode) -> bool:
        """Compare places. Typing resizes a field, and scrolling the list under a toolbar."""
        if self.ancestry_path != other.ancestry_path:
            return False
        if not (self.editable or self.state.get("scrollable", False)):
            return self.bounds == other.bounds
        left, top, right, bottom = other.bounds
        x, y = (self.bounds[0] + self.bounds[2]) / 2, (self.bounds[1] + self.bounds[3]) / 2
        return left <= x <= right and top <= y <= bottom

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for storage."""
        return {
            "ref": self.ref,
            "generation": self.generation,
            "resource_id": self.resource_id,
            "content_desc": self.content_desc,
            "text": self.text,
            "class_name": self.class_name,
            "bounds": self.bounds,
            "ancestry_hash": self.ancestry_hash,
            "index": self.index,
            "role": self.role,
            "state": self.state,
            "label": self.label,
            "hint": self.hint,
            "ancestry_path": self.ancestry_path,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any], generation: int | None = None) -> LocatorBundle:
        """Hydrate a bundle from persisted ref payload."""
        resolved_generation = generation if generation is not None else payload.get("generation", 0)
        bundle = cls(
            ref=payload["ref"],
            generation=resolved_generation,
            resource_id=payload.get("resource_id"),
            content_desc=payload.get("content_desc"),
            text=payload.get("text"),
            class_name=payload.get("class_name") or payload.get("class", ""),
            bounds=payload.get("bounds", [0, 0, 0, 0]),
            ancestry_hash=payload.get("ancestry_hash") or "",
            index=payload.get("index", 0),
            role=payload.get("role", "element"),
            state=dict(payload.get("state", {})),
            label=payload.get("label"),
            hint=payload.get("hint"),
            ancestry_path=payload.get("ancestry_path", ""),
        )
        if not bundle.ancestry_hash:
            bundle.ancestry_hash = RefResolver.compute_ancestry_hash(bundle)
        return bundle


class RefResolver:
    """Manages element refs and locator resolution."""

    def __init__(self) -> None:
        # session_id -> (generation -> (ref -> LocatorBundle))
        self._ref_maps: dict[str, dict[int, dict[str, LocatorBundle]]] = {}

    def store_refs(
        self,
        session_id: str,
        generation: int,
        elements: list[dict[str, Any]],
    ) -> None:
        """Store ref -> locator mappings for a snapshot generation."""
        if session_id not in self._ref_maps:
            self._ref_maps[session_id] = {}

        ref_map: dict[str, LocatorBundle] = {}
        for elem in elements:
            bundle = LocatorBundle.from_dict(
                {
                    **elem,
                    "generation": generation,
                    "ancestry_hash": elem.get("ancestry_hash"),
                },
                generation=generation,
            )
            ref_map[elem["ref"]] = bundle

        self._ref_maps[session_id][generation] = ref_map
        logger.info(
            "refs_stored",
            session_id=session_id,
            generation=generation,
            count=len(ref_map),
        )

        # Cleanup old generations (keep last 3)
        self._cleanup_old_generations(session_id, generation)

    def resolve_ref(
        self,
        session_id: str,
        ref: str,
        current_generation: int,
    ) -> tuple[LocatorBundle | None, bool]:
        """
        Resolve a ref to its locator bundle.

        Returns:
            (bundle, is_stale): Bundle if found, and whether it's from an old generation.
        """
        if session_id not in self._ref_maps:
            return None, False

        session_refs = self._ref_maps[session_id]

        encoded_generation = ref_generation(ref)
        if encoded_generation is not None:
            bundle = session_refs.get(encoded_generation, {}).get(ref)
            if bundle is None:
                return None, False
            return bundle, encoded_generation < current_generation

        # Legacy refs did not encode a generation. Resolve them only when unique,
        # otherwise a stale token could silently target a different current element.
        matches = [
            (generation, refs[ref])
            for generation, refs in session_refs.items()
            if ref in refs and generation <= current_generation
        ]
        if len(matches) == 1:
            generation, bundle = matches[0]
            return bundle, generation < current_generation
        if len(matches) > 1:
            logger.warning(
                "ambiguous_legacy_ref_rejected",
                ref=ref,
                generations=sorted(generation for generation, _bundle in matches),
                current_generation=current_generation,
            )

        return None, False

    def clear_session(self, session_id: str) -> None:
        """Clear all refs for a session."""
        if session_id in self._ref_maps:
            del self._ref_maps[session_id]
            logger.info("session_refs_cleared", session_id=session_id)

    def get_generation_refs(self, session_id: str, generation: int) -> list[LocatorBundle]:
        """Return all refs for a specific generation."""
        return list(self._ref_maps.get(session_id, {}).get(generation, {}).values())

    def rebind_locator(
        self,
        session_id: str,
        locator: LocatorBundle,
        current_generation: int,
    ) -> LocatorBundle | None:
        """Rebind a stale locator against the latest stored generation."""
        candidates = self.get_generation_refs(session_id, current_generation)
        if not candidates:
            return None
        return self.match_locator(locator, candidates)

    @staticmethod
    def compute_ancestry_hash(locator: LocatorBundle) -> str:
        """Compute a hash of stable ancestry-aware locator features."""
        key_parts = [
            RefResolver.normalize_resource_id(locator.resource_id),
            RefResolver.normalize_text(locator.content_desc),
            RefResolver.normalize_text(locator.text),
            RefResolver.normalize_text(locator.label),
            locator.class_name,
            locator.role,
            RefResolver.state_signature(locator.state),
            locator.ancestry_path,
        ]
        key = "|".join(key_parts)
        return hashlib.md5(key.encode()).hexdigest()[:8]

    @staticmethod
    def normalize_resource_id(resource_id: str | None) -> str:
        """Normalize classic view IDs and Compose test tags."""
        if not resource_id:
            return ""
        if ":id/" in resource_id:
            return resource_id.split(":id/", 1)[1]
        return resource_id

    @staticmethod
    def same_resource_id(mine: str, theirs: str) -> bool:
        """Compare ids, letting a Compose test tag match with or without a package prefix."""
        normalize = RefResolver.normalize_resource_id
        one_is_bare = (":id/" in mine) != (":id/" in theirs)
        return mine == theirs or (one_is_bare and normalize(mine) == normalize(theirs))

    @staticmethod
    def normalize_text(value: str | None) -> str:
        """Normalize framework-emitted labels for matching."""
        if not value:
            return ""
        return " ".join(value.split())

    @staticmethod
    def state_signature(state: dict[str, bool]) -> str:
        """Summarize semantically important node flags."""
        return "|".join(
            key
            for key in ("clickable", "editable", "checked", "scrollable")
            if state.get(key, False)
        )

    def match_locator(
        self,
        locator: LocatorBundle,
        candidates: list[LocatorBundle],
    ) -> LocatorBundle | None:
        """Return the element a stale ref points to, unless none or several look like it."""
        matches = [candidate for candidate in candidates if locator.matches(candidate)]
        return matches[0] if len(matches) == 1 else None

    def _cleanup_old_generations(self, session_id: str, current: int) -> None:
        """Remove generations older than current - 2."""
        if session_id not in self._ref_maps:
            return

        session_refs = self._ref_maps[session_id]
        old_gens = [g for g in session_refs if g < current - 2]
        for gen in old_gens:
            del session_refs[gen]
            logger.debug("generation_cleaned", session_id=session_id, generation=gen)
