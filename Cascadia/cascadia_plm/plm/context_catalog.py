"""Cached designs + per-design branch choices shared by every dialog (port of ContextCatalog.cs).

There is no modal "Context" command: context is chosen inline where it
matters (Search/Link scope by design, New Part picks design + target branch)
and remembered per document via the CascadiaPLM_* link.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .cancellation import NONE, CancellationToken
from .client import CascadiaApiClient
from .config_manager import ConfigManager
from .logger import Logger


@dataclass
class DesignEntry:
    """One design, as offered in the dialogs' design pickers."""

    id: str = ""
    code: str = ""
    name: str = ""
    program_code: str = ""
    design_type: Optional[str] = None
    is_selected: bool = False

    @property
    def label(self) -> str:
        prefix = f"{self.program_code} / " if self.program_code else ""
        body = self.name if (not self.code or self.code == self.name) else f"{self.code} — {self.name}"
        return prefix + body


@dataclass
class BranchChoice:
    """Where edits go within a design: main (pre-release only), an open ECO,
    or a personal workspace branch. An ECO with no branch yet is still a valid
    choice - the branch is created lazily on first checkout.
    """

    title: str = ""
    subtitle: str = ""
    branch_id: Optional[str] = None
    branch_name: Optional[str] = None
    change_order_id: Optional[str] = None
    change_order_number: Optional[str] = None
    selectable: bool = True

    @property
    def display(self) -> str:
        return self.title + (f"  ({self.subtitle})" if self.subtitle else "")


class ContextCatalog:
    def __init__(self, api: CascadiaApiClient, config: ConfigManager, logger: Logger) -> None:
        self._api = api
        self._config = config
        self._logger = logger
        self._designs: Optional[List[DesignEntry]] = None
        self._branch_choices: Dict[str, List[BranchChoice]] = {}

    def invalidate(self) -> None:
        """Invalidate caches (after creating an ECO/workspace, or on reconnect)."""
        self._designs = None
        self._branch_choices.clear()

    def invalidate_branches(self, design_id: str) -> None:
        self._branch_choices.pop(design_id, None)

    def get_designs(self, ct: CancellationToken = NONE) -> List[DesignEntry]:
        if self._designs is not None:
            return self._designs
        programs = self._api.get_programs(ct)
        designs = self._api.get_designs(ct)
        program_codes = {p.id: p.code for p in programs}
        entries = [
            DesignEntry(id=d.id, code=d.code or d.name, name=d.name, design_type=d.design_type,
                        program_code=program_codes.get(d.program_id or "", ""))
            for d in designs
        ]
        entries.sort(key=lambda e: (e.program_code, e.code))
        self._designs = entries
        return entries

    def get_design(self, design_id: str, ct: CancellationToken = NONE) -> Optional[DesignEntry]:
        return next((d for d in self.get_designs(ct) if d.id == design_id), None)

    def get_branch_choices(self, design_id: str, ct: CancellationToken = NONE) -> List[BranchChoice]:
        """Branch options for a design: main (only when still pre-release),
        every ECO that still accepts scope, and personal workspaces. Also
        refreshes the branch-label cache used by the status line.
        """
        cached = self._branch_choices.get(design_id)
        if cached is not None:
            return cached

        status = self._api.get_design_status(design_id, ct)
        branches = self._api.get_branches(design_id, ct)
        ecos = self._api.get_change_orders(design_id, ct)
        editable = self._api.get_editable_change_orders(design_id, ct)

        editable_ids = {e.id for e in editable}
        editable_numbers = {e.item_number for e in editable}
        main_branch = next((b for b in branches if b.branch_type == "main"), None)
        main_editable = status.can_edit_main_directly

        choices: List[BranchChoice] = [
            BranchChoice(
                title="main",
                subtitle="design is pre-release — edit directly" if main_editable
                else "protected — released items live here",
                branch_id=main_branch.id if (main_editable and main_branch) else None,
                branch_name="main",
                selectable=main_editable,
            )
        ]

        branch_by_eco: Dict[str, object] = {}
        for b in branches:
            if b.change_order_item_id and not b.is_archived and b.change_order_item_id not in branch_by_eco:
                branch_by_eco[b.change_order_item_id] = b

        for eco in ecos:
            if eco.state in ("Approved", "Cancelled"):
                continue
            accepts_scope = eco.id in editable_ids or eco.item_number in editable_numbers
            branch = branch_by_eco.get(eco.id)
            if accepts_scope:
                subtitle = "accepting changes" if branch else "accepting changes · branch on first use"
            else:
                subtitle = f"scope locked ({eco.state})"
            choices.append(BranchChoice(
                title=f"{eco.item_number} — {eco.name}", subtitle=subtitle,
                branch_id=branch.id if branch else None,  # type: ignore[union-attr]
                branch_name=branch.name if branch else None,  # type: ignore[union-attr]
                change_order_id=eco.id, change_order_number=eco.item_number, selectable=accepts_scope,
            ))
            if branch:
                self.remember_branch_label(branch.id, eco.item_number)  # type: ignore[union-attr]

        for ws in branches:
            if ws.branch_type == "workspace" and not ws.is_archived and not ws.is_locked:
                choices.append(BranchChoice(title=ws.name, subtitle="personal workspace",
                                            branch_id=ws.id, branch_name=ws.name))
                self.remember_branch_label(ws.id, ws.name)

        if main_branch:
            self.remember_branch_label(main_branch.id, "main")

        self._branch_choices[design_id] = choices
        return choices

    def remember_branch_label(self, branch_id: str, label: str) -> None:
        """Cache a human label for a branch id so the status line can render a
        document's context without a round trip."""
        if not branch_id:
            return
        labels = self._config.config.branch_labels
        if labels.get(branch_id) == label:
            return
        labels[branch_id] = label
        try:
            self._config.save()
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"Could not persist branch label: {ex}")

    def get_branch_label(self, branch_id: Optional[str]) -> Optional[str]:
        if not branch_id:
            return None
        return self._config.config.branch_labels.get(branch_id)

    def get_design_code_cached(self, design_id: Optional[str]) -> Optional[str]:
        """Design code from the local caches (no round trip) for status display."""
        if not design_id:
            return None
        if self._designs:
            for d in self._designs:
                if d.id == design_id:
                    return d.code
        ctx = self._config.config.context_by_design.get(design_id)
        return ctx.design_code if ctx and ctx.design_code else None
