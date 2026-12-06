from __future__ import annotations

from typing import Any

from tg_flowmap.core.models import Keyboard


class KeyboardStore(dict):
    """Dictionary-compatible container that dynamically resolves module-scoped keyboards."""

    def __init__(self, parser_ref: Any):
        super().__init__()
        self._parser = parser_ref

    def _all_items(self) -> list[tuple[str, Keyboard]]:
        items: list[tuple[str, Keyboard]] = []
        seen_ids: set[int] = set()
        used_keys: set[str] = set()
        for k, kb in dict.items(self):
            items.append((k, kb))
            seen_ids.add(id(kb))
            used_keys.add(k)
        for mod_key, mod_dict in self._parser.state.module_keyboards.items():
            for k, kb in mod_dict.items():
                if id(kb) in seen_ids:
                    continue
                seen_ids.add(id(kb))
                out_key = k if k not in used_keys else f"{mod_key}:{k}"
                used_keys.add(out_key)
                items.append((out_key, kb))
        return items

    def keys(self):  # type: ignore[override]
        return [k for k, _ in self._all_items()]

    def values(self):  # type: ignore[override]
        return [kb for _, kb in self._all_items()]

    def items(self):  # type: ignore[override]
        return self._all_items()

    def __iter__(self):
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._all_items())

    def __getitem__(self, key: str) -> Keyboard:
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        kb = self._parser.get_keyboard(key)
        if kb is not None:
            return kb
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        if dict.__contains__(self, key):
            return True
        if isinstance(key, str) and self._parser.get_keyboard(key) is not None:
            return True
        return False

    def get(self, key: str, default: Any = None) -> Any:
        if dict.__contains__(self, key):
            return dict.get(self, key, default)
        kb = self._parser.get_keyboard(key)
        if kb is not None:
            return kb
        return default
