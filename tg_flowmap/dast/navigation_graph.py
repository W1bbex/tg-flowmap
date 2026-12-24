"""Граф переходов между каноническими экранами (Navigation Graph).

- Узлы: Canonical Screens (screen_id);
- Рёбра: (source_screen_id, stable_action_id) -> destination_screen_id;
- Поддержка динамических/нестабильных рёбер (разные outcomes на одно действие);
- Алгоритм Дейкстры для поиска кратчайшего и самого надежного маршрута;
- Вычисление confidence для каждого ребра.
"""

from __future__ import annotations

import heapq
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .state import State


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class EdgeInfo:
    source_screen_id: str
    action_id: str
    destination_screen_id: str
    result_type: str = "edit"
    observations_count: int = 1
    success_count: int = 1
    failure_count: int = 0
    confidence: float = 1.0
    is_stable: bool = True
    first_observed_at: str = field(default_factory=_utcnow)
    last_observed_at: str = field(default_factory=_utcnow)
    last_success_at: str | None = field(default_factory=_utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_screen_id": self.source_screen_id,
            "action_id": self.action_id,
            "destination_screen_id": self.destination_screen_id,
            "result_type": self.result_type,
            "observations_count": self.observations_count,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "confidence": self.confidence,
            "is_stable": self.is_stable,
            "first_observed_at": self.first_observed_at,
            "last_observed_at": self.last_observed_at,
            "last_success_at": self.last_success_at,
        }


class NavigationGraph:
    """Управляет структурой графа экранов и переходов для одного бота."""

    def __init__(self, bot: str, state: State | None = None) -> None:
        self.bot = bot
        self.state = state
        self.nodes: set[str] = set()
        # (src, action_id, dst) -> EdgeInfo
        self.edges: dict[tuple[str, str, str], EdgeInfo] = {}
        # src -> list[EdgeInfo]
        self.outgoing: dict[str, list[EdgeInfo]] = {}
        # dst -> list[EdgeInfo]
        self.incoming: dict[str, list[EdgeInfo]] = {}

        if self.state is not None:
            self._load_from_state()

    def _load_from_state(self) -> None:
        """Загружает сохранённый граф из базы данных."""
        if not self.state:
            return
        screens = self.state.screens_all(self.bot)
        for s in screens:
            self.nodes.add(s["screen_id"])

        edges_data = self.state.graph_edges_all(self.bot)
        for e in edges_data:
            obs_raw = e.get("observations_count")
            succ_raw = e.get("success_count")
            fail_raw = e.get("failure_count")
            conf_raw = e.get("confidence")
            edge = EdgeInfo(
                source_screen_id=e["source_screen_id"],
                action_id=e["action_id"],
                destination_screen_id=e["destination_screen_id"],
                result_type=e.get("result_type", "edit"),
                observations_count=1 if obs_raw is None else int(obs_raw),
                success_count=1 if succ_raw is None else int(succ_raw),
                failure_count=0 if fail_raw is None else int(fail_raw),
                confidence=max(0.0, min(1.0, 1.0 if conf_raw is None else float(conf_raw))),
                is_stable=bool(e.get("is_stable", 1)),
                first_observed_at=e.get("first_observed_at", _utcnow()),
                last_observed_at=e.get("last_observed_at", _utcnow()),
                last_success_at=e.get("last_success_at"),
            )
            key = (edge.source_screen_id, edge.action_id, edge.destination_screen_id)
            self.edges[key] = edge
            self.outgoing.setdefault(edge.source_screen_id, []).append(edge)
            self.incoming.setdefault(edge.destination_screen_id, []).append(edge)
            self.nodes.add(edge.source_screen_id)
            self.nodes.add(edge.destination_screen_id)

    def add_node(self, screen_id: str) -> None:
        self.nodes.add(screen_id)

    def record_transition(
        self,
        source_screen_id: str,
        action_id: str,
        destination_screen_id: str,
        result_type: str = "edit",
        success: bool = True,
    ) -> EdgeInfo:
        """Регистрирует наблюдавшийся переход и обновляет граф."""
        self.add_node(source_screen_id)
        self.add_node(destination_screen_id)
        now = _utcnow()

        # Проверяем, наблюдались ли другие destinations для этой же пары (source, action)
        existing_for_action = [
            e for e in self.outgoing.get(source_screen_id, ())
            if e.action_id == action_id
        ]

        key = (source_screen_id, action_id, destination_screen_id)
        if key in self.edges:
            edge = self.edges[key]
            edge.observations_count += 1
            edge.last_observed_at = now
            if success:
                edge.success_count += 1
                edge.last_success_at = now
            else:
                edge.failure_count += 1
            edge.confidence = max(0.0, min(1.0, edge.success_count / max(1, edge.observations_count)))
            edge.result_type = result_type
        else:
            edge = EdgeInfo(
                source_screen_id=source_screen_id,
                action_id=action_id,
                destination_screen_id=destination_screen_id,
                result_type=result_type,
                observations_count=1,
                success_count=1 if success else 0,
                failure_count=0 if success else 1,
                confidence=1.0 if success else 0.0,
                is_stable=True,
                first_observed_at=now,
                last_observed_at=now,
                last_success_at=now if success else None,
            )
            self.edges[key] = edge
            self.outgoing.setdefault(source_screen_id, []).append(edge)
            self.incoming.setdefault(destination_screen_id, []).append(edge)

        # Если для этого действия уже были другие destinations -> помечаем как нестабильное
        if any(e.destination_screen_id != destination_screen_id for e in existing_for_action):
            for e in existing_for_action:
                e.is_stable = False
                e.confidence = min(e.confidence, 0.5)
                if self.state is not None:
                    self.state.upsert_graph_edge(self.bot, e.to_dict())
            edge.is_stable = False
            edge.confidence = min(edge.confidence, 0.5)

        if self.state is not None:
            self.state.upsert_graph_edge(self.bot, edge.to_dict())

        return edge

    def mark_edge_unstable(self, source_screen_id: str, action_id: str) -> None:
        """Понижает confidence ребра при неудачной попытке навигации."""
        for edge in self.outgoing.get(source_screen_id, ()):
            if edge.action_id == action_id:
                edge.is_stable = False
                edge.failure_count += 1
                edge.observations_count += 1
                edge.confidence = max(0.05, edge.success_count / max(1, edge.observations_count))
                if self.state is not None:
                    self.state.upsert_graph_edge(self.bot, edge.to_dict())

    def retarget_edge(
        self,
        source_screen_id: str,
        action_id: str,
        old_destination_screen_id: str,
        new_destination_screen_id: str,
        result_type: str = "edit",
    ) -> EdgeInfo:
        """Переносит ошибочно склеенное ребро на уточнённый целевой экран."""
        old_key = (source_screen_id, action_id, old_destination_screen_id)
        old_edge = self.edges.pop(old_key, None)
        if old_edge is not None:
            out_list = self.outgoing.get(source_screen_id, [])
            if old_edge in out_list:
                out_list.remove(old_edge)
            in_list = self.incoming.get(old_destination_screen_id, [])
            if old_edge in in_list:
                in_list.remove(old_edge)
        if self.state is not None:
            self.state.delete_graph_edge(
                self.bot, source_screen_id, action_id, old_destination_screen_id
            )
        return self.record_transition(
            source_screen_id=source_screen_id,
            action_id=action_id,
            destination_screen_id=new_destination_screen_id,
            result_type=old_edge.result_type if old_edge is not None else result_type,
            success=True,
        )

    def get_outgoing(self, screen_id: str) -> list[EdgeInfo]:
        return list(self.outgoing.get(screen_id, ()))

    def _dijkstra(
        self,
        start_screen_id: str,
        is_goal: Callable[[str], bool],
        min_confidence: float = 0.2,
    ) -> tuple[str, list[EdgeInfo], float] | None:
        """Выполняет поиск Дейкстры от start до первого экрана, удовлетворяющего is_goal."""
        if is_goal(start_screen_id):
            return start_screen_id, [], 0.0

        # Очередь с приоритетом: (total_cost, counter, current_sid)
        counter = itertools.count()
        pq: list[tuple[float, int, str]] = [(0.0, next(counter), start_screen_id)]
        visited_costs: dict[str, float] = {start_screen_id: 0.0}
        predecessors: dict[str, tuple[str, EdgeInfo]] = {}

        while pq:
            cost, _, current_sid = heapq.heappop(pq)
            if cost > visited_costs.get(current_sid, float("inf")):
                continue

            if is_goal(current_sid):
                path: list[EdgeInfo] = []
                node = current_sid
                while node != start_screen_id:
                    prev_sid, edge = predecessors[node]
                    path.append(edge)
                    node = prev_sid
                path.reverse()
                return current_sid, path, cost

            for edge in self.outgoing.get(current_sid, []):
                if edge.confidence < min_confidence:
                    continue

                # Стоимость шага: базовая 1.0 + штраф за нестабильность и низкий confidence
                step_cost = 1.0 + (1.0 - edge.confidence) * 2.0
                if not edge.is_stable:
                    step_cost += 2.0

                next_sid = edge.destination_screen_id
                next_cost = cost + step_cost
                if next_cost < visited_costs.get(next_sid, float("inf")):
                    visited_costs[next_sid] = next_cost
                    predecessors[next_sid] = (current_sid, edge)
                    heapq.heappush(pq, (next_cost, next(counter), next_sid))

        return None

    def find_shortest_path(
        self,
        start_screen_id: str,
        target_screen_id: str,
        min_confidence: float = 0.2,
    ) -> list[EdgeInfo] | None:
        """Находит кратчайший надёжный путь в графе от start до target с помощью Дейкстры."""
        if start_screen_id == target_screen_id:
            return []
        if start_screen_id not in self.nodes or target_screen_id not in self.nodes:
            return None

        result = self._dijkstra(
            start_screen_id,
            lambda sid: sid == target_screen_id,
            min_confidence=min_confidence,
        )
        return result[1] if result is not None else None

    def find_nearest_screen_with_targets(
        self,
        start_screen_id: str,
        target_screen_ids: set[str],
        min_confidence: float = 0.2,
    ) -> tuple[str, list[EdgeInfo], float] | None:
        """Находит ближайший экран из target_screen_ids и путь к нему."""
        if not target_screen_ids or start_screen_id not in self.nodes:
            return None
        return self._dijkstra(
            start_screen_id,
            lambda sid: sid in target_screen_ids,
            min_confidence=min_confidence,
        )
