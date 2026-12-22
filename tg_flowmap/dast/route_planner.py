"""Планировщик маршрутов (Route Planner).

Поддерживаемые стратегии:
- frontier_strategy:
  - "graph_locality" (по умолчанию): прямое действие -> локальный Dijkstra -> recovery /start.
  - "graph_only": перемещение исключительно по известным рёбрам графа без recovery /start.
  - "bfs": приоритет экранам с наименьшей глубиной.
  - "dfs": приоритет экранам с наибольшей глубиной.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .navigation_graph import EdgeInfo, NavigationGraph
from .screen_identity import extract_field


def _action_id(action: Any) -> str | None:
    val = extract_field(action, "action_id", None)
    return str(val) if val is not None else None


def _index_active_routes(
    known_routes: list[dict[str, Any] | Any] | Callable[[], list[dict[str, Any]]] | None,
) -> tuple[dict[str, int], dict[str, list[dict[str, Any]]], dict[str, str | None]]:
    depth_map: dict[str, int] = {}
    path_map: dict[str, list[dict[str, Any]]] = {}
    route_id_map: dict[str, str | None] = {}
    resolved = known_routes() if callable(known_routes) else known_routes
    if not resolved:
        return depth_map, path_map, route_id_map
    for route in resolved:
        if extract_field(route, "status", "ok") == "stale":
            continue
        screen_id = extract_field(route, "screen_id", None)
        if not screen_id or screen_id in path_map:
            continue
        depth_map[screen_id] = int(extract_field(route, "depth", 0))
        path_map[screen_id] = extract_field(route, "path", [])
        route_id_map[screen_id] = extract_field(route, "route_id", None)
    return depth_map, path_map, route_id_map


@dataclass
class NavigationPlan:
    plan_type: str  # "direct" | "local_path" | "recovery_start" | "exhausted"
    target_screen_id: str | None = None
    target_action_id: str | None = None
    path_edges: list[EdgeInfo] = field(default_factory=list)
    recovery_path_steps: list[dict[str, Any]] = field(default_factory=list)
    recovery_route_id: str | None = None
    estimated_cost: float = 0.0
    reason: str = ""


class RoutePlanner:
    def __init__(
        self,
        bot: str,
        graph: NavigationGraph,
        recovery_start_cost: float = 3.0,
        edge_confidence_threshold: float = 0.2,
        max_replans_per_target: int = 2,
        frontier_strategy: str = "graph_locality",
    ):
        self.bot = bot
        self.graph = graph
        self.recovery_start_cost = recovery_start_cost
        self.edge_confidence_threshold = edge_confidence_threshold
        self.max_replans_per_target = max_replans_per_target
        self.frontier_strategy = frontier_strategy
        self.replan_counts: dict[str, int] = {}
        self.local_path_failures: dict[str, int] = {}

    def _plan_local_step(
        self,
        current_screen_id: str,
        screens_with_work: dict[str, list[dict[str, Any] | Any]],
    ) -> NavigationPlan | None:
        local_targets = {
            sid for sid in screens_with_work
            if self.local_path_failures.get(sid, 0) < self.max_replans_per_target
        }
        if not local_targets:
            return None
        nearest = self.graph.find_nearest_screen_with_targets(
            current_screen_id,
            local_targets,
            min_confidence=self.edge_confidence_threshold,
        )
        if not nearest:
            return None
        target_sid, path_edges, cost = nearest
        if cost > self.recovery_start_cost and self.frontier_strategy != "graph_only":
            return None
        return NavigationPlan(
            plan_type="local_path",
            target_screen_id=target_sid,
            target_action_id=_action_id(screens_with_work[target_sid][0]),
            path_edges=path_edges,
            estimated_cost=cost,
            reason=f"локальный переход в графе ({len(path_edges)} шагов)",
        )

    def _plan_recovery_step(
        self,
        screens_with_work: dict[str, list[dict[str, Any] | Any]],
        known_routes: list[dict[str, Any] | Any] | Callable[[], list[dict[str, Any]]] | None,
    ) -> NavigationPlan:
        candidate_sids = list(screens_with_work.keys())
        depth_map, path_map, route_id_map = _index_active_routes(known_routes)
        if self.frontier_strategy == "bfs":
            candidate_sids.sort(key=lambda s: depth_map.get(s, 0))
        elif self.frontier_strategy == "dfs":
            candidate_sids.sort(key=lambda s: -depth_map.get(s, 0))
        target_sid = candidate_sids[0]
        return NavigationPlan(
            plan_type="recovery_start",
            target_screen_id=target_sid,
            target_action_id=_action_id(screens_with_work[target_sid][0]),
            recovery_path_steps=path_map.get(target_sid, []) or [],
            recovery_route_id=route_id_map.get(target_sid),
            estimated_cost=self.recovery_start_cost,
            reason="восстановление позиции через /start",
        )

    def plan_next_step(
        self,
        current_screen_id: str | None,
        unexplored_actions_by_screen: dict[str, list[dict[str, Any] | Any]],
        known_routes: list[dict[str, Any] | Any] | Callable[[], list[dict[str, Any]]] | None = None,
    ) -> NavigationPlan:
        """Выбирает следующую цель и способ её достижения с учётом настроенной стратегии."""
        screens_with_work = {
            sid: actions for sid, actions in unexplored_actions_by_screen.items()
            if actions and self.replan_counts.get(sid, 0) < self.max_replans_per_target
        }
        if not screens_with_work:
            return NavigationPlan(plan_type="exhausted", reason="все доступные действия исследованы или исчерпали лимит попыток")
        if current_screen_id and current_screen_id in screens_with_work:
            return NavigationPlan(
                plan_type="direct",
                target_screen_id=current_screen_id,
                target_action_id=_action_id(screens_with_work[current_screen_id][0]),
                estimated_cost=0.0,
                reason="прямое действие на текущем экране",
            )
        if current_screen_id:
            local_plan = self._plan_local_step(current_screen_id, screens_with_work)
            if local_plan is not None:
                return local_plan
        if self.frontier_strategy == "graph_only":
            return NavigationPlan(
                plan_type="exhausted",
                reason="graph_only: локальный путь до оставшихся экранов не найден",
            )
        return self._plan_recovery_step(screens_with_work, known_routes)

    def record_local_path_failure(self, screen_id: str) -> int:
        """Фиксирует неудачную попытку локального перехода без блокировки recovery_start."""
        self.local_path_failures[screen_id] = self.local_path_failures.get(screen_id, 0) + 1
        return self.local_path_failures[screen_id]

    def clear_local_path_failures(self, screen_id: str) -> None:
        """Сбрасывает счётчик неудач локальных переходов для целевого экрана."""
        self.local_path_failures.pop(screen_id, None)

    def record_replan_failure(self, screen_id: str) -> int:
        """Фиксирует неудачную попытку навигации до целевого экрана."""
        self.replan_counts[screen_id] = self.replan_counts.get(screen_id, 0) + 1
        return self.replan_counts[screen_id]

    def clear_replan_failures(self, screen_id: str) -> None:
        """Сбрасывает счётчики неудачных попыток для целевого экрана при успешной навигации."""
        self.replan_counts.pop(screen_id, None)
        self.local_path_failures.pop(screen_id, None)
