from __future__ import annotations

from collections.abc import Callable, Iterator, MutableMapping
from typing import TYPE_CHECKING, Optional

from tg_flowmap.core.models import Keyboard

if TYPE_CHECKING:
    from tg_flowmap.sast.parse_state import AstParseState


class KeyboardStore(MutableMapping[str, Keyboard]):
    """Mapping container that dynamically resolves module-scoped keyboards."""

    def __init__(
        self,
        state: AstParseState,
        resolve_keyboard: Optional[Callable[[str], Optional[Keyboard]]] = None,
    ) -> None:
        self._state = state
        self._resolver = resolve_keyboard
        self._data: dict[str, Keyboard] = {}

    def set_resolver(self, resolver: Callable[[str], Optional[Keyboard]]) -> None:
        """Binds the resolver used for dynamic cross-module keyboard lookups."""
        self._resolver = resolver

    def has_direct(self, key: str) -> bool:
        """Checks whether the key is stored directly without module lookup."""
        return key in self._data

    def get_direct(self, key: str) -> Optional[Keyboard]:
        """Returns a directly stored keyboard without triggering fallback lookup."""
        return self._data.get(key)

    def set_direct(self, key: str, value: Keyboard) -> None:
        """Stores a keyboard directly under `key`."""
        self._data[key] = value

    def _all_items_map(self) -> dict[str, Keyboard]:
        items: dict[str, Keyboard] = {}
        seen_ids: set[int] = set()
        for k, kb in self._data.items():
            items[k] = kb
            seen_ids.add(id(kb))
        for mod_key, mod_dict in self._state.module_keyboards.items():
            for k, kb in mod_dict.items():
                if id(kb) in seen_ids:
                    continue
                seen_ids.add(id(kb))
                out_key = k if k not in items else f"{mod_key}:{k}"
                items[out_key] = kb
        return items

    def __getitem__(self, key: str) -> Keyboard:
        if key in self._data:
            return self._data[key]
        if self._resolver is not None:
            kb = self._resolver(key)
            if kb is not None:
                return kb
        all_items = self._all_items_map()
        if key in all_items:
            return all_items[key]
        raise KeyError(key)

    def __setitem__(self, key: str, value: Keyboard) -> None:
        self._data[key] = value

    def __delitem__(self, key: str) -> None:
        del self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._all_items_map())

    def __len__(self) -> int:
        return len(self._all_items_map())

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        if key in self._data:
            return True
        if self._resolver is not None and self._resolver(key) is not None:
            return True
        return key in self._all_items_map()
