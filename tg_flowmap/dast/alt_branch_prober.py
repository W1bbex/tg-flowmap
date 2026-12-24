"""Определение и расщепление расходящихся контекстов альтернативных веток в DAST."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .crawler_context import CrawlerContext
from .crawler_helpers import AbortScan, outcome_event_type, select_nav_index
from .fingerprint import entry_context_of, match_button_instance, screen_id_of, stable_action_id
from .live_safety import check_live_button_safety
from .models import ScreenRef

if TYPE_CHECKING:
    from .observer import ScreenObserver
    from .recovery import RecoveryService


def _resolve_alt_from_screen(
    ctx: CrawlerContext,
    *,
    screen_id: str,
    base_fp: str,
    existing_depth: int | None,
    parent_path: list[dict[str, Any]],
    entry_action: str | None,
    depth: int,
    context_key: str | None,
) -> str | None:
    if depth <= 0 or depth >= ctx.cfg.max_depth or not context_key or base_fp in ctx.divergent_base_fps:
        return None
    if existing_depth == 0:
        return None
    primary_ctx = ctx.primary_entry_context.get(base_fp)
    if not primary_ctx or context_key == primary_ctx:
        return None
    from_screen = (
        parent_path[-1]["screen_id"]
        if parent_path
        else (context_key.split("|", 1)[0] if "|" in context_key else None)
    )
    if not from_screen or from_screen == screen_id:
        return None
    if any(step.get("screen_id") == screen_id for step in parent_path):
        return None
    if ctx.safety is not None and ctx.safety.is_back(entry_action or ""):
        return None
    alt_key = (screen_id, context_key)
    if alt_key in ctx.probed_alt_entries:
        return None
    if any((a.get("original_screen_id"), a.get("entry_context")) == alt_key for a in ctx.alt_entry_routes):
        return None
    return from_screen


def queue_alt_entry_if_eligible(
    ctx: CrawlerContext,
    *,
    screen_id: str,
    base_fp: str,
    existing_depth: int | None,
    parent_route_id: str | None,
    parent_path: list[dict[str, Any]],
    entry_action: str | None,
    entry_button_fp: str | None,
    entry_extra: dict[str, Any] | None,
    path_steps: list[dict[str, Any]],
    route_id: str,
    depth: int,
    context_key: str | None,
    buttons: list[Any],
) -> None:
    """Ставит повторный вход на экран с альтернативным контекстом в очередь проверки."""
    from_screen = _resolve_alt_from_screen(
        ctx, screen_id=screen_id, base_fp=base_fp, existing_depth=existing_depth,
        parent_path=parent_path, entry_action=entry_action, depth=depth, context_key=context_key,
    )
    if from_screen is None or context_key is None:
        return
    ctx.alt_entry_routes.append({
        "original_screen_id": screen_id,
        "base_fp": base_fp,
        "entry_context": context_key,
        "parent_route_id": parent_route_id,
        "parent_path": list(parent_path),
        "from_screen": from_screen,
        "action_id": entry_button_fp or "",
        "label": entry_action or "",
        "entry_extra": dict(entry_extra) if entry_extra else None,
        "route_id": route_id,
        "path": list(path_steps),
        "depth": depth,
        "callbacks_by_pos": {
            (b.row, b.col, b.button_type): b.callback_data
            for b in buttons if b.callback_data is not None
        },
    })


class AltBranchProber:
    """Проверяет расхождения повторно посещённых экранов и расщепляет их по контексту входа."""

    def __init__(
        self,
        context: CrawlerContext,
        observer: ScreenObserver,
        recovery: RecoveryService,
    ) -> None:
        self.ctx = context
        self._observer = observer
        self._recovery = recovery

    def queue_entry_if_eligible(self, **kwargs: Any) -> None:
        queue_alt_entry_if_eligible(self.ctx, **kwargs)

    def _prepare_entry_button(self, alt: dict[str, Any]) -> Any | None:
        ctx = self.ctx
        from_screen = alt["from_screen"]
        actions = ctx.state.actions_for_screen(ctx.bot, from_screen)
        act = next((a for a in actions if a["action_id"] == alt.get("action_id")), None)
        if act is None and alt.get("label"):
            act = next((a for a in actions if a["label"] == alt["label"]), None)
        if act is None or ctx.current_msg is None:
            return None
        instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or ctx.state.button_instances_for_screen(ctx.bot, from_screen)
        matched_inst, conf, _ = match_button_instance(act, instances)
        if matched_inst is None or conf < 0.8:
            return None
        btn = ctx.executor.to_button_ref(matched_inst, ctx.current_msg.id)
        if btn.blocked_reason or btn.requires_password:
            return None
        can_press, _ = check_live_button_safety(
            ctx.safety,
            label=btn.label,
            button_type=btn.button_type,
            callback_data=btn.callback_data,
            requires_password=btn.requires_password,
            current_msg=ctx.current_msg,
            state=ctx.state,
            bot=ctx.bot,
            screen_id=from_screen,
        )
        return btn if can_press else None

    async def enter_branch(self, alt: dict[str, Any]) -> tuple[Any | None, Any | None]:
        """Возвращается к родительскому экрану и нажимает кнопку входа в альтернативную ветку."""
        ctx = self.ctx
        from_screen = alt["from_screen"]
        parent_route = alt.get("parent_route_id")
        parent_path = alt.get("parent_path") or []
        if ctx.current_screen_id != from_screen or ctx.current_msg is None:
            ok = await self._recovery.return_to_screen(from_screen, parent_path, parent_route)
            if not ok or ctx.current_msg is None:
                return None, None

        entry_btn = await asyncio.to_thread(self._prepare_entry_button, alt)
        if entry_btn is None:
            return None, None
        await ctx.ensure_action_budget_async()
        enter_outcome = await ctx.navigator.press_button(entry_btn, ctx.current_msg.id)
        await asyncio.to_thread(ctx.record_button_press, entry_btn.button_type, enter_outcome, "local_nav")
        if enter_outcome.message is None:
            return None, None
        return enter_outcome, entry_btn

    def probe_candidates(self, original_sid: str, alt: dict[str, Any]) -> list[tuple[dict[str, Any], set[str]]]:
        """Выбирает до 3 лучших кандидатов-действий для проверки расхождения экрана."""
        ctx = self.ctx
        alt_cb_by_pos = alt.get("callbacks_by_pos") or {}
        orig_msgs = ctx.state.button_instances_for_screen(ctx.bot, original_sid)
        orig_cb_by_pos = {
            (inst.get("row"), inst.get("col"), inst.get("button_type")): inst.get("callback_data")
            for inst in orig_msgs
        }
        outgoing = ctx.graph.get_outgoing(original_sid)
        allowed_types = ("callback", "reply") if ctx.cfg.press_reply_keyboard else ("callback",)
        candidates: list[tuple[int, dict[str, Any], set[str]]] = []
        for act in ctx.state.actions_for_screen(ctx.bot, original_sid):
            if act.get("blocked_reason") or act.get("button_type") not in allowed_types:
                continue
            if ctx.safety is not None and ctx.safety.is_back(str(act.get("label") or act.get("label_norm") or "")):
                continue
            dsts = {e.destination_screen_id for e in outgoing if e.action_id == act["action_id"]}
            if not dsts:
                continue
            pos = (act.get("row"), act.get("col"), act.get("button_type"))
            token_changed = int(alt_cb_by_pos.get(pos) == orig_cb_by_pos.get(pos))
            candidates.append((token_changed, act, dsts))
        candidates.sort(key=lambda item: item[0])
        return [(act, dsts) for _, act, dsts in candidates[:3]]

    def _retarget_split_screen(self, alt: dict[str, Any], split_sid: str, enter_kind: str) -> None:
        ctx = self.ctx
        ctx.graph.retarget_edge(
            alt["from_screen"],
            alt["action_id"],
            alt["original_screen_id"],
            split_sid,
            result_type=enter_kind,
        )
        ctx.state.retarget_transitions(
            ctx.bot,
            alt["from_screen"],
            alt["label"],
            alt["original_screen_id"],
            split_sid,
            action_id=alt.get("action_id"),
        )
        if alt.get("route_id"):
            ctx.state.delete_route(ctx.bot, alt["route_id"])

    async def split_screen(
        self, alt: dict[str, Any], entered_msg: object, enter_kind: str
    ) -> tuple[str, str | None, list[dict[str, Any]]]:
        """Создаёт расщеплённый экран с контекстом входа и перенаправляет на него переходы."""
        ctx = self.ctx
        ctx.divergent_base_fps.add(alt["base_fp"])
        await asyncio.to_thread(ctx.save_divergent_contexts)
        split_ref, _split_created, _split_rowid = await self._observer.observe(
            entered_msg,
            outcome_event_type(enter_kind),
            alt["depth"],
            alt["parent_route_id"],
            alt["parent_path"],
            alt["label"],
            alt["action_id"],
            create_route=True,
            entry_extra=alt.get("entry_extra"),
            context_key=alt["entry_context"],
            force_context_split=True,
        )
        split_route_id = ctx.last_observed_route_id
        split_path = list(alt["parent_path"]) + [
            {
                "screen_id": split_ref.screen_id,
                "action": alt["label"],
                "button_fp": alt["action_id"],
                **(alt.get("entry_extra") or {}),
            }
        ]
        await asyncio.to_thread(self._retarget_split_screen, alt, split_ref.screen_id, enter_kind)
        return split_ref.screen_id, split_route_id, split_path

    async def _handle_known_divergent(self, alt: dict[str, Any], alt_key: tuple[str, str]) -> bool:
        ctx = self.ctx
        enter_outcome, _ = await self.enter_branch(alt)
        if enter_outcome is None or enter_outcome.message is None:
            ctx.probed_alt_entries.add(alt_key)
            return False
        split_sid, split_route_id, _ = await self.split_screen(
            alt, enter_outcome.message, enter_outcome.kind
        )
        split_rowid = await asyncio.to_thread(
            lambda: (ctx.state.latest_message_with_details(ctx.bot, split_sid) or {}).get("id")
        )
        ctx.probed_alt_entries.add(alt_key)
        ctx.set_position(split_sid, enter_outcome.message, split_rowid, route_id=split_route_id)
        await asyncio.to_thread(ctx.save_divergent_contexts)
        return True

    async def _enter_and_observe(self, alt: dict[str, Any]) -> tuple[str, object, ScreenRef, int] | None:
        enter_outcome, _ = await self.enter_branch(alt)
        if enter_outcome is None or enter_outcome.message is None:
            return None
        nav_res = await self._observer.observe_outcome_messages(enter_outcome, depth=alt["depth"])
        if nav_res is None:
            return None
        entered_msg, entered_ref, entered_rowid = nav_res
        self.ctx.set_position(entered_ref.screen_id, entered_msg, entered_rowid)
        return enter_outcome.kind, entered_msg, entered_ref, entered_rowid

    def _prepare_probe_button(self, cand: dict[str, Any], screen_id: str) -> Any | None:
        ctx = self.ctx
        if ctx.current_msg is None:
            return None
        instances = (
            ctx.state.button_instances_for_message(ctx.current_msg_rowid)
            if ctx.current_msg_rowid
            else []
        ) or ctx.state.button_instances_for_screen(ctx.bot, screen_id)
        matched, conf, _ = match_button_instance(cand, instances)
        if matched is None or conf < 0.8:
            return None
        btn = ctx.executor.to_button_ref(matched, ctx.current_msg.id)
        if btn.blocked_reason or btn.requires_password:
            return None
        ok, _ = check_live_button_safety(
            ctx.safety,
            label=btn.label,
            button_type=btn.button_type,
            callback_data=btn.callback_data,
            requires_password=btn.requires_password,
            current_msg=ctx.current_msg,
            state=ctx.state,
            bot=ctx.bot,
            screen_id=screen_id,
        )
        return btn if ok else None

    def _persist_divergent_transition(
        self,
        *,
        split_sid: str,
        split_act_id: str,
        split_route_id: str | None,
        entered_rowid: int,
        dest_ref: ScreenRef,
        dest_rowid: int,
        dest_route_id: str | None,
        nav_msg: object,
        nav_kind: str,
        cand: dict[str, Any],
        cand_btn: Any,
        probe_out: Any,
    ) -> None:
        ctx = self.ctx
        split_row = ctx.state.latest_message_with_details(ctx.bot, split_sid)
        from_rowid = int(split_row["id"]) if split_row and split_row.get("id") is not None else entered_rowid
        b_db_id = ctx.state.button_db_id(ctx.bot, split_sid, cand.get("row"), cand.get("col"))
        press_aid = str(getattr(probe_out, "action_id", None) or "")
        ctx.state.add_transition(
            ctx.bot, split_sid, dest_ref.screen_id,
            str(cand.get("label") or ""), str(cand.get("button_type") or "callback"),
            nav_kind, b_db_id, split_route_id, from_rowid, dest_rowid,
            action_id=press_aid or None,
        )
        if probe_out.callback is not None and b_db_id is not None:
            ctx.state.add_callback(ctx.bot, b_db_id, press_aid, probe_out.callback)
        ctx.graph.record_transition(
            source_screen_id=split_sid, action_id=split_act_id,
            destination_screen_id=dest_ref.screen_id, result_type=nav_kind, success=True,
        )
        ctx.state.mark_action_explored(ctx.bot, split_act_id)
        ctx.record_button_press(cand_btn.button_type, probe_out, "explore")
        ctx.set_position(dest_ref.screen_id, nav_msg, dest_rowid, route_id=dest_route_id)

    async def _observe_split_destination(
        self,
        depth: int,
        split_sid: str,
        split_route_id: str | None,
        split_path: list[dict[str, Any]],
        cand: dict[str, Any],
        probe_msgs: list[tuple[str, object]],
        nav_idx: int,
    ) -> tuple[str, ScreenRef, int, str | None]:
        nav_kind, nav_msg = probe_msgs[nav_idx]
        split_act_id = stable_action_id(
            source_screen_id=split_sid,
            row=int(cand.get("row") or 0),
            col=int(cand.get("col") or 0),
            label=str(cand.get("label") or ""),
            button_type=str(cand.get("button_type") or "callback"),
            style_icon_id=cand.get("style_icon_id"),
            requires_password=bool(cand.get("style_requires_password")),
            url=cand.get("url"),
        )
        dest_ctx = entry_context_of(split_sid, split_act_id, cand.get("label"))
        entry_extra = {
            "step_type": "button", "action_id": split_act_id,
            "row": cand.get("row"), "col": cand.get("col"),
            "label": cand.get("label"), "button_type": cand.get("button_type"),
        }
        dest_ref, _dest_created, dest_rowid = await self._observer.observe(
            nav_msg, outcome_event_type(nav_kind), depth + 1, split_route_id, split_path,
            str(cand.get("label") or ""), split_act_id,
            create_route=True, entry_extra=entry_extra, context_key=dest_ctx,
        )
        dest_route_id = self.ctx.last_observed_route_id
        for extra_i, (ekind, emsg) in enumerate(probe_msgs):
            if extra_i == nav_idx:
                continue
            await self._observer.observe(
                emsg, outcome_event_type(ekind), depth + 1,
                None, [], None, None, create_route=False, context_key=dest_ctx,
            )
        return split_act_id, dest_ref, dest_rowid, dest_route_id

    async def _commit_confirmed_split(
        self,
        alt: dict[str, Any],
        entered_msg: object,
        enter_kind: str,
        entered_rowid: int,
        cand: dict[str, Any],
        cand_btn: Any,
        probe_out: Any,
        probe_msgs: list[tuple[str, object]],
        nav_idx: int,
    ) -> None:
        nav_kind, nav_msg = probe_msgs[nav_idx]
        split_sid, split_route_id, split_path = await self.split_screen(alt, entered_msg, enter_kind)
        split_act_id, dest_ref, dest_rowid, dest_route_id = await self._observe_split_destination(
            alt["depth"], split_sid, split_route_id, split_path, cand, probe_msgs, nav_idx
        )
        await asyncio.to_thread(
            self._persist_divergent_transition,
            split_sid=split_sid, split_act_id=split_act_id, split_route_id=split_route_id,
            entered_rowid=entered_rowid, dest_ref=dest_ref, dest_rowid=dest_rowid,
            dest_route_id=dest_route_id, nav_msg=nav_msg, nav_kind=nav_kind,
            cand=cand, cand_btn=cand_btn, probe_out=probe_out,
        )

    async def _probe_candidate(
        self,
        alt: dict[str, Any],
        entered: tuple[str, object, ScreenRef, int],
        cand: dict[str, Any],
        expected_dsts: set[str],
    ) -> str:
        ctx = self.ctx
        enter_kind, entered_msg, entered_ref, entered_rowid = entered
        cand_btn = await asyncio.to_thread(self._prepare_probe_button, cand, entered_ref.screen_id)
        if cand_btn is None or ctx.current_msg is None:
            return "continue"
        if alt["depth"] >= ctx.cfg.max_depth:
            ctx.depth_limited_alt_probes += 1
            return "stop"

        await ctx.ensure_action_budget_async()
        probe_out = await ctx.navigator.press_button(cand_btn, ctx.current_msg.id)
        if probe_out.kind not in ("edit", "new") or probe_out.message is None:
            await asyncio.to_thread(ctx.record_button_press, cand_btn.button_type, probe_out, "local_nav")
            return "continue"

        probe_msgs = [
            ("edit" if probe_out.kind == "edit" else "new", probe_out.message),
            *(getattr(probe_out, "extra_messages", None) or []),
        ]
        nav_idx = select_nav_index([m for _k, m in probe_msgs]) if len(probe_msgs) > 1 else 0
        nav_kind, nav_msg = probe_msgs[nav_idx]
        _, _, dest_fp = await asyncio.to_thread(
            self._observer.capture_and_fp, nav_msg, outcome_event_type(nav_kind)
        )
        if screen_id_of(dest_fp) in expected_dsts:
            await asyncio.to_thread(ctx.record_button_press, cand_btn.button_type, probe_out, "local_nav")
            obs_same = await self._observer.observe_outcome_messages(probe_out, depth=alt["depth"] + 1)
            if obs_same is not None:
                ctx.set_position(obs_same[1].screen_id, obs_same[0], obs_same[2])
            return "continue"

        await self._commit_confirmed_split(
            alt, entered_msg, enter_kind, entered_rowid, cand, cand_btn, probe_out, probe_msgs, nav_idx
        )
        return "diverged"

    async def _probe_alt_candidates(self, alt: dict[str, Any], alt_key: tuple[str, str]) -> bool:
        ctx = self.ctx
        candidates = await asyncio.to_thread(self.probe_candidates, alt["original_screen_id"], alt)
        if not candidates:
            ctx.probed_alt_entries.add(alt_key)
            return False

        entered = await self._enter_and_observe(alt)
        if entered is None:
            ctx.probed_alt_entries.add(alt_key)
            return False

        for idx, (cand, expected_dsts) in enumerate(candidates):
            entered_msg, entered_ref = entered[1], entered[2]
            if idx > 0 and (ctx.current_msg is not entered_msg or ctx.current_screen_id != entered_ref.screen_id):
                entered = await self._enter_and_observe(alt)
                if entered is None:
                    break
            status = await self._probe_candidate(alt, entered, cand, expected_dsts)
            if status == "diverged":
                ctx.probed_alt_entries.add(alt_key)
                await asyncio.to_thread(ctx.save_divergent_contexts)
                return True
            if status == "stop":
                break

        ctx.probed_alt_entries.add(alt_key)
        await asyncio.to_thread(ctx.save_divergent_contexts)
        return False

    async def probe_next(self) -> bool:
        """Проверяет следующий отложенный альтернативный вход на расхождение."""
        ctx = self.ctx
        if not ctx.alt_entry_routes:
            return False
        alt = ctx.alt_entry_routes.pop(0)
        if int(alt.get("depth") or 0) >= ctx.cfg.max_depth:
            ctx.depth_limited_alt_probes += 1
            await asyncio.to_thread(ctx.save_divergent_contexts)
            return False

        alt_key = (alt["original_screen_id"], alt["entry_context"])
        try:
            if alt["base_fp"] in ctx.divergent_base_fps:
                return await self._handle_known_divergent(alt, alt_key)
            return await self._probe_alt_candidates(alt, alt_key)
        except AbortScan:
            ctx.alt_entry_routes.insert(0, alt)
            ctx.probed_alt_entries.discard(alt_key)
            raise
