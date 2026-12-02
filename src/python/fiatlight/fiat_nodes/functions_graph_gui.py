from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from fiatlight.fiat_types import JsonDict
from fiatlight.fiat_types.type_compat import is_link_compatible
from fiatlight.fiat_types.typename_utils import TypeLike
from fiatlight.fiat_core import FunctionsGraph, FunctionWithGui
from fiatlight.fiat_core.function_node import FunctionNode
from fiatlight.fiat_core.function_with_gui import FunctionWithGuiFactoryFromName
from fiatlight.fiat_nodes.function_node_gui import FunctionNodeGui, FunctionNodeLinkGui
from fiatlight.fiat_nodes.node_group_gui import GROUP_COLOR_PRESETS, NodeGroup, NodeGroupGui
from fiatlight.fiat_nodes.frame_scheduler import FramePhase, FrameScheduler
from fiatlight.fiat_nodes.sugiyama_layout import compute_layered_ranks, order_layers_to_reduce_crossings
from fiatlight.fiat_palette import (
    FunctionInfo,
    FunctionPalette,
    PaletteFilter,
    PinKind,
    palette_gui_body,
)
from fiatlight.fiat_widgets import fiat_osd
from imgui_bundle import imgui, imgui_node_editor as ed, hello_imgui, ImVec2, imgui_ctx
from typing import List, Dict, Tuple, Callable, Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from fiatlight.fiat_core.reroute_function import RerouteFunctionWithGui


@dataclass(frozen=True)
class _DraggedFnParamPin:
    """The pin from which the user dragged the wire that opened the popup —
    used to wire the link once the new node is spawned."""

    pin_id: ed.PinId
    pin_kind: PinKind
    pin_type: TypeLike


@dataclass
class _OpenPalettePopup:
    """All state of the function-palette popup while it is open. Lives on
    `FunctionsGraphGui` for as long as the popup is showing; cleared on
    dismiss or pick.

    `canvas_pos` is where the new node should land. Pre-converted via
    `ed.screen_to_canvas` at the moment the popup is opened, *while inside*
    `ed.begin/end` — converting later, after `ed.end()`, gives stale or
    wrong canvas coords."""

    canvas_pos: ImVec2
    filter: PaletteFilter
    focus_search: bool = True
    pin: _DraggedFnParamPin | None = None  # set when entry was drag-from-pin
    just_requested: bool = True  # True until imgui.open_popup has been called once


@dataclass
class _LayoutRequest:
    """A queued auto-layout, applied next frame (node sizes are only known after a
    draw). At most one is pending; the kinds are resolved by priority
    selection > graph in `_layout_graph_if_required`. (Group relayout is not a
    request: it runs as a scheduled chain in `_reorganize_group`.)"""

    kind: Literal["selection", "graph"]


class FunctionsGraphGui:
    # Palette popup geometry (em units, scaled by hello_imgui.em_size).
    _PALETTE_POPUP_WIDTH_EM = 50
    _PALETTE_POPUP_HEIGHT_EM = 40
    _PALETTE_POPUP_ID = "##palette_popup"

    functions_graph: FunctionsGraph

    function_nodes_gui: List[FunctionNodeGui]
    functions_links_gui: List[FunctionNodeLinkGui]
    # Classic groups: GUI-only tinted rectangles behind the nodes (no pins / execution).
    node_groups: List[NodeGroupGui]

    # At most one auto-layout queued for the next frame (node sizes are only known
    # after a draw). Resolved by priority group > selection > graph in
    # `_layout_graph_if_required`; set via the `request_layout_*` methods.
    _pending_layout: _LayoutRequest | None = None
    can_edit_graph: bool = False

    # Min selected nodes for "layout selection" to be offered / to act.
    _LAYOUT_SELECTION_MIN = 3
    # Node ids selected in the editor, refreshed each frame (read inside
    # ed.begin/end) so the menu / shortcut can act on the selection off-frame.
    _selected_node_ids: List[ed.NodeId] = []

    # Set by FiatGui (or any host) when a palette is available. When None,
    # the right-click / drag-from-pin popups don't appear.
    function_palette: FunctionPalette | None

    # Optional host callback to show the canvas navigation help (wired by FiatGui, since
    # fiat_nodes must not import fiat_runner). Offered in the background right-click menu.
    on_show_canvas_help: Callable[[], None] | None = None

    _idx_render_graph: int = 0
    _idx_last_frame_render: int = 0
    # The palette popup, if it is currently open (right-click on canvas OR drag-from-pin).
    _open_popup: _OpenPalettePopup | None = None
    # Frame-deferred, phase-aware one-shot actions: node positions queued for the
    # ed.begin/end scope, group geometry, group collapse/expand, the post-load
    # camera refit. Each action's data rides in its closure; see FrameScheduler.
    _sched: FrameScheduler
    # Screen-space top-left of the editor canvas widget, captured each frame
    # right before `ed.begin`. Combined with `ed.get_screen_size()` it gives
    # the canvas widget's screen rect, used by `_all_nodes_fit_in_canvas_view`.
    _canvas_screen_top_left: ImVec2 | None = None
    # Default size of an empty group, and the padding added around the bounding box
    # when grouping / fitting existing nodes. In em units (resolved via hello_imgui at
    # use, so groups scale with the font / DPI).
    _DEFAULT_GROUP_SIZE_EM = (16.0, 11.0)
    _GROUP_PADDING_EM = 2.0
    # Safety cap on the reorganize "wait for node sizes to settle" poll, so a node whose
    # size never stabilizes (e.g. an animated widget) can't loop the chain forever.
    _REORGANIZE_MAX_SETTLE_FRAMES = 30
    # Gap (em) left between a source and its duplicate/paste: the copy is shifted right by the
    # source's bounding-box width plus this gap, so it sits next to the original without overlap.
    _DUPLICATE_GAP_EM = 2.0
    # Marker key in the clipboard JSON, so paste only accepts payloads we produced.
    _CLIPBOARD_MARKER = "fiatlight/nodes"
    # Whether the clipboard holds nodes, read when a menu opens (enables "Paste"). Reading the
    # clipboard every frame makes GLFW log an error each frame when it holds no text.
    _can_paste_as_text: bool = False

    _is_canvas_hovered: bool = False

    # ======================================================================================================================
    # Constructor
    # ======================================================================================================================
    def __init__(
        self,
        functions_graph: FunctionsGraph,
        function_palette: FunctionPalette | None = None,
    ) -> None:
        self.functions_graph = functions_graph
        self.function_palette = function_palette
        # Persistent across popup reopenings: the user's search / tags / category
        # / match mode are kept; only the per-open type filters are reset.
        self._palette_filter = PaletteFilter()
        self.node_groups = []
        self._sched = FrameScheduler()
        self._create_function_nodes_and_links_gui()

    def _create_function_nodes_and_links_gui(self) -> None:
        self.function_nodes_gui = []
        for f in self.functions_graph.functions_nodes:
            fn_node_gui = FunctionNodeGui(f)
            self.function_nodes_gui.append(fn_node_gui)

        self.functions_links_gui = []
        for link in self.functions_graph.functions_nodes_links:
            link_gui = FunctionNodeLinkGui(link, self.function_nodes_gui)
            self.functions_links_gui.append(link_gui)

    def clear(self) -> None:
        """Empty the graph (data + GUI) and clear queued / transient state.
        Used by File > New: leaves the host with a fresh, empty canvas."""
        self.functions_graph.clear_all()
        self._create_function_nodes_and_links_gui()
        self.node_groups = []
        self._sched.clear()
        self._open_popup = None

    # ======================================================================================================================
    # Drawing
    # ======================================================================================================================
    class _Drawing_Section:  # Dummy class to create a section in the IDE # noqa
        pass

    def draw(self) -> bool:
        self._idx_last_frame_render = imgui.get_frame_count()
        from fiatlight.fiat_utils import fiat_node_semaphore

        def draw_nodes() -> bool:
            changed = False
            for fn in self.function_nodes_gui:
                imgui.push_id(str(id(fn)))
                if fn.draw_node():
                    changed = True
                imgui.pop_id()
            return changed

        def draw_links() -> None:
            for link in self.functions_links_gui:
                link.draw()

        def draw_groups() -> None:
            # Drawn before the nodes so the tinted rectangles sit behind them.
            for grp in self.node_groups:
                grp.draw()

        self._layout_graph_if_required()
        nodes_changed = False
        with imgui_ctx.push_obj_id(self):
            fiat_node_semaphore._IS_RENDERING_IN_NODE = True
            # Now that the in-node semaphore is set, collapse/expand resolve to the node flags.
            self._sched.run_due(FramePhase.BEFORE_ED_BEGIN)
            # Captured before ed.begin: after begin, get_cursor_screen_pos
            # would return a canvas-space coord, not the widget's screen TL.
            cursor = imgui.get_cursor_screen_pos()
            self._canvas_screen_top_left = ImVec2(cursor.x, cursor.y)
            ed.begin("FunctionsGraphGui")
            self._sched.run_due(FramePhase.INSIDE_ED)
            draw_groups()
            if draw_nodes():
                nodes_changed = True
            draw_links()
            if self.can_edit_graph:
                self._handle_graph_edition()
            # Cache the selection while the editor is current, for the
            # layout-selected menu item / Ctrl+L (which run outside ed.begin/end).
            self._selected_node_ids = ed.get_selected_nodes()
            ed.end()
            self._is_canvas_hovered = imgui.is_item_hovered()

            # `navigate_to_content` is invalid inside ed.begin/end, so we
            # fire it here, after ed.end() but still inside the editor's
            # current-editor scope.
            self._sched.run_due(FramePhase.AFTER_ED_END)
            fiat_node_semaphore._IS_RENDERING_IN_NODE = False
            if self.can_edit_graph:
                if self._draw_palette_popup():
                    nodes_changed = True
        self._idx_render_graph += 1
        return nodes_changed

    def _handle_graph_edition(self) -> None:
        # Inside ed.begin/end (and outside ed.begin_create), imgui-node-editor
        # reroutes imgui.get_mouse_pos() through its canvas transform: the
        # value below is already in canvas coordinates, NOT screen coordinates.
        # Inside ed.begin_create the transform is suspended and get_mouse_pos
        # returns true screen coords — see _open_popup_from_dragged_pin.
        mouse_canvas_pos = imgui.get_mouse_pos()
        #
        # Handle creation action, returns true if editor want to create new object (node or link)
        #
        if ed.begin_create():
            input_pin_id = ed.PinId()
            output_pin_id = ed.PinId()

            # QueryNewLink returns true if editor want to create new link between pins.
            if ed.query_new_link(input_pin_id, output_pin_id):
                if input_pin_id and output_pin_id and input_pin_id != output_pin_id:
                    can_add_link, fail_reason = self._can_add_link(input_pin_id, output_pin_id)
                    if not can_add_link:
                        ed.reject_new_item()
                        fiat_osd.set_tooltip(fail_reason)
                    else:
                        if ed.accept_new_item():
                            self._try_add_link(input_pin_id, output_pin_id)

            # QueryNewNode returns true if the user dropped a wire on empty
            # canvas. We capture the pin and open a popup of compatible
            # functions on the next frame.
            new_node_pin_id = ed.PinId()
            if ed.query_new_node(new_node_pin_id):
                if new_node_pin_id and self.function_palette is not None:
                    if ed.accept_new_item():
                        self._open_popup_from_dragged_pin(new_node_pin_id)
            ed.end_create()

        # Double-click on empty canvas → open the palette (ComfyUI-style). Excluded when the
        # cursor is over a node / link / pin (those have their own meaning); the
        # get_double_clicked_* getters are unreliable here, so test what is hovered instead.
        if self.function_palette is not None and imgui.is_mouse_double_clicked(0) and self._is_canvas_hovered:
            on_object = (
                ed.get_hovered_node().id() != 0 or ed.get_hovered_link().id() != 0 or ed.get_hovered_pin().id() != 0
            )
            if not on_object:
                self._open_popup_at(mouse_canvas_pos)

        # Right-click on empty canvas → a small menu: add a node (palette), add a group,
        # or wrap the current selection in a group.
        if ed.show_background_context_menu():
            # Defensive copy: get_mouse_pos() may hand back a reference imgui mutates.
            menu_canvas_pos = ImVec2(mouse_canvas_pos.x, mouse_canvas_pos.y)

            def show_background_context_menu() -> None:
                self.draw_graph_menu(menu_canvas_pos)
                if self.on_show_canvas_help is not None:
                    imgui.separator_text("Help")
                    if imgui.menu_item_simple("Keyboard & mouse shortcuts"):
                        self.on_show_canvas_help()

            fiat_osd.set_popup_gui(show_background_context_menu)

        # Handle deletion action
        if ed.begin_delete():
            link_id = ed.LinkId()
            # Handle link deletion
            while ed.query_deleted_link(link_id):
                if ed.accept_deleted_item():
                    self._remove_link(link_id)

            # Handle node deletion
            node_id = ed.NodeId()
            while ed.query_deleted_node(node_id):
                if ed.accept_deleted_item():
                    grp = self._group_gui_from_node_id(node_id)
                    if grp is not None:
                        # Del on a group removes the rectangle only; contained nodes
                        # are not structural children, so they survive (the editor
                        # never queued them for deletion).
                        self._remove_node_group(grp)
                    else:
                        self._remove_function_node(node_id)

            ed.end_delete()

        # Handle hovered link
        hovered_link = ed.get_hovered_link()
        if hovered_link.id() > 0:
            fiat_osd.set_tooltip(f"Link hovered: {hovered_link.id()}")

        # Handle link context menu
        link_context_menu_id = ed.LinkId()
        if ed.show_link_context_menu(link_context_menu_id):
            lid = link_context_menu_id

            def show_link_context_menu() -> None:
                if self.can_edit_graph and imgui.menu_item_simple("Insert reroute here"):
                    self._insert_reroute_on_link(lid)
                if imgui.menu_item_simple("Delete link"):
                    self._remove_link(lid)

            fiat_osd.set_popup_gui(show_link_context_menu)

        # Handle node context menu
        node_context_menu_id = ed.NodeId()
        if ed.show_node_context_menu(node_context_menu_id):
            nid = node_context_menu_id
            # Right-clicking a node that isn't already selected selects just it, so the shared
            # selection-based actions (duplicate / delete / collapse, ...) target it. A right-click
            # on a node within a multi-selection keeps that selection.
            if self._group_gui_from_node_id(nid) is None and not ed.is_node_selected(nid):
                ed.clear_selection()
                ed.select_node(nid, True)
            menu_pos = ImVec2(mouse_canvas_pos.x, mouse_canvas_pos.y)

            def show_node_context_menu() -> None:
                grp = self._group_gui_from_node_id(nid)
                if grp is not None:
                    self._draw_group_context_menu(grp)
                    return
                # Per-node items (this node), then the shared "Nodes" section so the node menu
                # offers the same actions as the graph menu.
                reroute = self._reroute_fn_from_node_id(nid)
                if reroute is not None:
                    if imgui.menu_item_simple("Rotate +90°"):
                        reroute.rotate(1)
                    if imgui.menu_item_simple("Rotate -90°"):
                        reroute.rotate(-1)
                    if imgui.menu_item_simple("Show type", "", reroute.show_type):
                        reroute.show_type = not reroute.show_type
                else:
                    # Open the node in a separate window (was a title-bar icon). Per-node, so it is
                    # not part of the shared Nodes section / the graph menu.
                    if imgui.menu_item_simple("Open this node in a separate window"):
                        self._function_node_gui_from_id(nid)._focused_function_visible = True
                self._draw_nodes_menu_section(menu_pos)

            fiat_osd.set_popup_gui(show_node_context_menu)

    # ======================================================================================================================
    # Graph manipulation
    # ======================================================================================================================
    class _GraphManipulation_Section:  # Dummy class to create a section in the IDE # noqa
        pass

    def add_function_with_gui(self, function: FunctionWithGui) -> None:
        function_node = self.functions_graph.add_function(function)
        function_node_gui = FunctionNodeGui(function_node)
        self.function_nodes_gui.append(function_node_gui)

    def _can_add_link(self, input_pin_id: ed.PinId, output_pin_id: ed.PinId) -> Tuple[bool, str]:
        # 1. Look for the function node GUIs that correspond to the input and output pins
        fn_input, dst_param_name = self._function_node_gui_from_input_pin_id(input_pin_id)
        fn_output, src_output_idx = self._function_node_gui_from_output_pin_id(output_pin_id)
        if fn_input is None or fn_output is None:
            fn_input, dst_param_name = self._function_node_gui_from_input_pin_id(output_pin_id)
            fn_output, src_output_idx = self._function_node_gui_from_output_pin_id(input_pin_id)
        if fn_input is None or fn_output is None:
            return (
                False,
                "Can not add link! Please link an output pin (Right) to an input pin (Left) of another function",
            )

        ok, failure_reason = self.functions_graph._can_add_link(
            fn_output.get_function_node(), fn_input.get_function_node(), dst_param_name, src_output_idx
        )
        if not ok:
            return False, failure_reason
        else:
            return True, ""

    def _try_add_link(self, input_pin_id: ed.PinId, output_pin_id: ed.PinId) -> bool:
        # 1. Look for the function node GUIs that correspond to the input and output pins
        fn_input, dst_param_name = self._function_node_gui_from_input_pin_id(input_pin_id)
        fn_output, src_output_idx = self._function_node_gui_from_output_pin_id(output_pin_id)
        if fn_input is None or fn_output is None:
            fn_input, dst_param_name = self._function_node_gui_from_input_pin_id(output_pin_id)
            fn_output, src_output_idx = self._function_node_gui_from_output_pin_id(input_pin_id)
        if fn_input is None or fn_output is None:
            return False

        ok, _failure_reason = self.functions_graph._can_add_link(
            fn_output.get_function_node(), fn_input.get_function_node(), dst_param_name, src_output_idx
        )
        if not ok:
            return False

        # 2. Create and add the links to the lists
        # We need to add
        # - a link to self.functions_graph.functions_nodes_links
        # - and a link to self.functions_links_gui
        function_node_link = self.functions_graph._add_link_from_function_nodes(
            fn_output.get_function_node(), fn_input.get_function_node(), dst_param_name, src_output_idx
        )
        function_node_link_gui = FunctionNodeLinkGui(function_node_link, self.function_nodes_gui)
        self.functions_links_gui.append(function_node_link_gui)
        self._collapse_linked_input(fn_input.get_function_node(), dst_param_name)

        return True

    def _remove_link(self, link_id: ed.LinkId) -> None:
        # 1. Find the link in the list of links
        link_gui = next(link for link in self.functions_links_gui if link.link_id == link_id)
        link = link_gui.function_node_link

        # 2. Remove the link from the lists
        self.functions_graph._remove_link(link)
        self.functions_links_gui.remove(link_gui)

    def _remove_function_node(self, node_id: ed.NodeId) -> None:
        # 1. Find the node in the list of nodes
        fn_gui = self._function_node_gui_from_id(node_id)
        fn = fn_gui.get_function_node()

        # 2. Remove the node from the lists
        self.functions_graph._remove_function_node(fn)
        self.function_nodes_gui.remove(fn_gui)

        # 3. Remove all links that are connected to this node
        links_to_remove = []
        for link_gui in self.functions_links_gui:
            if (
                link_gui.function_node_link.src_function_node == fn
                or link_gui.function_node_link.dst_function_node == fn
            ):
                links_to_remove.append(link_gui)
        for link_gui in links_to_remove:
            self.functions_links_gui.remove(link_gui)

    # ======================================================================================================================
    # Classic groups (GUI-only tinted rectangles, see node_group_gui.py)
    # ======================================================================================================================
    class _Groups_Section:  # Dummy class to create a section in the IDE # noqa
        pass

    def _group_gui_from_node_id(self, node_id: ed.NodeId) -> NodeGroupGui | None:
        for grp in self.node_groups:
            if grp.node_id() == node_id:
                return grp
        return None

    def _schedule_group_geometry(self, node_id: ed.NodeId, pos: ImVec2, size: ImVec2 | None) -> None:
        """Queue a group's position (and optionally size) for application inside
        ed.begin/end, the only scope where `set_node_position` / `set_group_size`
        are valid. Keyed per group node, so several groups can queue in one frame."""

        def apply() -> None:
            ed.set_node_position(node_id, pos)
            if size is not None:
                ed.set_group_size(node_id, size)

        self._sched.schedule(f"group_geometry/{node_id.id()}", apply, phase=FramePhase.INSIDE_ED)

    def _nodes_bounding_box(self, nodes: List[FunctionNodeGui]) -> Tuple[ImVec2, ImVec2]:
        """Top-left / bottom-right of the union of the given nodes' canvas rects."""
        tl: ImVec2 | None = None
        br: ImVec2 | None = None
        for fn in nodes:
            n_tl = ed.get_node_position(fn.node_id())
            n_br = n_tl + ed.get_node_size(fn.node_id())
            if tl is None or br is None:
                tl, br = ImVec2(n_tl.x, n_tl.y), ImVec2(n_br.x, n_br.y)
            else:
                tl = ImVec2(min(tl.x, n_tl.x), min(tl.y, n_tl.y))
                br = ImVec2(max(br.x, n_br.x), max(br.y, n_br.y))
        assert tl is not None and br is not None
        return tl, br

    def _function_nodes_in_group(self, grp: NodeGroupGui) -> List[FunctionNodeGui]:
        """Nodes whose center sits inside the group rectangle (geometric membership)."""
        g_tl = ed.get_node_position(grp.node_id())
        g_br = g_tl + ed.get_node_size(grp.node_id())
        members = []
        for fn in self.function_nodes_gui:
            n_tl = ed.get_node_position(fn.node_id())
            n_br = n_tl + ed.get_node_size(fn.node_id())
            cx = (n_tl.x + n_br.x) * 0.5
            cy = (n_tl.y + n_br.y) * 0.5
            if g_tl.x <= cx <= g_br.x and g_tl.y <= cy <= g_br.y:
                members.append(fn)
        return members

    def _next_group_color(self) -> Tuple[float, float, float]:
        """Seed a new group's color by cycling the presets (freely editable afterwards)."""
        return GROUP_COLOR_PRESETS[len(self.node_groups) % len(GROUP_COLOR_PRESETS)]

    def _add_empty_group(self, canvas_pos: ImVec2) -> None:
        default_size = hello_imgui.em_to_vec2(*self._DEFAULT_GROUP_SIZE_EM)
        group = NodeGroup(
            title="Group",
            color=self._next_group_color(),
            position=(canvas_pos.x, canvas_pos.y),
            size=(default_size.x, default_size.y),
        )
        self._spawn_group(group)

    def _group_selected_nodes(self) -> None:
        selected = self._selected_function_node_guis()
        if not selected:
            return
        tl, br = self._nodes_bounding_box(selected)
        pad = hello_imgui.em_size(self._GROUP_PADDING_EM)
        header = imgui.get_text_line_height_with_spacing()
        # The node position is the title's top-left; the rect lives below the title, so
        # lift the group by one header to let its rectangle enclose the nodes.
        position = (tl.x - pad, tl.y - pad - header)
        size = (br.x - tl.x + 2 * pad, br.y - tl.y + 2 * pad)
        group = NodeGroup(
            title="Group",
            color=self._next_group_color(),
            position=position,
            size=size,
        )
        self._spawn_group(group)

    def _spawn_group(self, group: NodeGroup) -> None:
        grp_gui = NodeGroupGui(group)
        self.node_groups.append(grp_gui)
        # Size flows through the initial `ed.group(size)`; only the position needs queuing.
        self._schedule_group_geometry(grp_gui.node_id(), ImVec2(*group.position), None)

    def draw_graph_menu(self, spawn_pos: ImVec2 | None) -> None:
        """Categorized graph-level actions, shared by the canvas background context menu
        (`spawn_pos` = the click position, in canvas coords) and the top "Graph" menu
        (`spawn_pos` = None -> new node/group spawn at the current view center). Categories
        are separated with `imgui.separator_text`."""
        n_selected = self.num_selected_nodes()
        has_selection = n_selected > 0

        imgui.separator_text("Layout")
        if imgui.menu_item_simple("Reorganize graph", "Ctrl+L"):
            self.request_layout_graph()
        sel_enabled = n_selected >= self._LAYOUT_SELECTION_MIN
        if imgui.menu_item_simple(f"Reorganize selection ({n_selected})", "", False, sel_enabled):
            self.request_layout_selection()

        self._draw_nodes_menu_section(spawn_pos)

        imgui.separator_text("Groups")
        if imgui.menu_item_simple("Add group"):
            self._spawn("group", spawn_pos)
        if imgui.menu_item_simple("Group selected nodes", "", False, has_selection):
            self._group_selected_nodes()

    def _draw_nodes_menu_section(self, spawn_pos: ImVec2 | None) -> None:
        """The "Nodes" category, shared by the graph menu and a node's right-click menu, so both
        offer the same node actions. All operate on the selection (a node right-click selects the
        clicked node first). `spawn_pos` is where "Add node" places the new node (None = view
        center). "Open in separate window" is intentionally not here: it is per-node, in the node
        menu only."""
        selection = self._selected_function_node_guis()
        has_selection = len(selection) > 0
        imgui.separator_text("Nodes")
        if self.function_palette is not None and imgui.menu_item_simple("Add node…"):
            self._spawn("node", spawn_pos)
        if imgui.menu_item_simple("Duplicate selection", "Ctrl+D", False, has_selection):
            self.duplicate_selection()
        if imgui.menu_item_simple("Copy selection", "Ctrl+C", False, has_selection):
            self.copy_selection()
        if imgui.is_window_appearing():
            self._can_paste_as_text = self._clipboard_has_nodes()
        if imgui.menu_item_simple("Paste", "Ctrl+V", False, self._can_paste_as_text):
            self.paste()
        if imgui.menu_item_simple("Delete selected nodes", "", False, has_selection):
            self.delete_selected_nodes()
        if imgui.menu_item_simple("Collapse selected nodes", "", False, has_selection):
            self._schedule_collapse_expand_nodes(selection, collapse=True)
        if imgui.menu_item_simple("Expand selected nodes", "", False, has_selection):
            self._schedule_collapse_expand_nodes(selection, collapse=False)
        if imgui.menu_item_simple("Collapse all nodes"):
            self._schedule_collapse_expand_nodes(self.function_nodes_gui, collapse=True)
        if imgui.menu_item_simple("Expand all nodes"):
            self._schedule_collapse_expand_nodes(self.function_nodes_gui, collapse=False)

    def delete_selected_nodes(self) -> None:
        for g in self._selected_function_node_guis():
            self._remove_function_node(g.node_id())

    def _spawn(self, kind: Literal["node", "group"], spawn_pos: ImVec2 | None) -> None:
        """Spawn a node (palette popup) or empty group. With an explicit `spawn_pos` (context
        menu) place it there; without one (top menu) defer to the view center, since
        `screen_to_canvas` only works inside ed.begin/end."""
        if spawn_pos is not None:
            self._open_popup_at(spawn_pos) if kind == "node" else self._add_empty_group(spawn_pos)
            return

        def do_spawn() -> None:
            pos = self._view_center_canvas()
            self._open_popup_at(pos) if kind == "node" else self._add_empty_group(pos)

        self._sched.schedule("spawn_at_view_center", do_spawn, phase=FramePhase.INSIDE_ED)

    def _view_center_canvas(self) -> ImVec2:
        """Center of the visible canvas in canvas coords. Must be called inside ed.begin/end."""
        tl = self._canvas_screen_top_left if self._canvas_screen_top_left is not None else ImVec2(0.0, 0.0)
        size = ed.get_screen_size()
        return ed.screen_to_canvas(ImVec2(tl.x + size.x * 0.5, tl.y + size.y * 0.5))

    def _schedule_collapse_expand_nodes(self, nodes: List[FunctionNodeGui], *, collapse: bool) -> None:
        """Collapse / expand a set of nodes on the next draw, with the in-node semaphore set so
        the node-vs-focused flags resolve to the node ones. The set is captured now (the menu
        runs off-frame, the selection may change before the deferred apply)."""
        captured = list(nodes)

        def apply() -> None:
            for fn in captured:
                fn.collapse_all() if collapse else fn.expand_all()

        self._sched.schedule("collapse_expand_nodes", apply, phase=FramePhase.BEFORE_ED_BEGIN)

    # ------------------------------------------------------------------------------------------------------------------
    #  Copy / paste / duplicate
    # ------------------------------------------------------------------------------------------------------------------
    def _serialize_nodes_payload(self, guis: List[FunctionNodeGui]) -> JsonDict:
        """Core serialization of the given nodes + their internal links, plus the GUI-only
        per-node position / expand flags (so a paste restores both)."""
        fnodes = [g.get_function_node() for g in guis]
        payload = self.functions_graph.serialize_nodes(fnodes)
        for g in guis:
            entry = payload["nodes"].get(g.get_function_node().stable_id)
            if entry is None:
                continue
            pos = ed.get_node_position(g.node_id())
            size = ed.get_node_size(g.node_id())
            entry["position"] = [pos.x, pos.y]
            entry["size"] = [size.x, size.y]  # only for computing the paste offset; not used on load
            entry["expand_flags"] = self._save_expand_flags(g)
        return payload

    def _instantiate_nodes(self, payload: JsonDict, offset: ImVec2) -> List[FunctionNodeGui]:
        """Additively recreate the payload's nodes (fresh ids) + internal links, offset from the
        originals, then select them. Needs the palette factory; a no-op without it."""
        if self.function_palette is None:
            return []
        created = self.functions_graph.instantiate_nodes(payload, self.function_palette.factor_function_from_ref)
        new_guis: List[FunctionNodeGui] = []
        placements: List[Tuple[ed.NodeId, ImVec2]] = []
        for old_sid, fnode in created:
            gui = FunctionNodeGui(fnode)
            self.function_nodes_gui.append(gui)
            new_guis.append(gui)
            entry = payload["nodes"].get(old_sid, {})
            pos = entry.get("position", [0.0, 0.0])
            placements.append((gui.node_id(), ImVec2(pos[0] + offset.x, pos[1] + offset.y)))
            expand = entry.get("expand_flags")
            if isinstance(expand, dict):
                self._load_expand_flags(gui, expand)
        if not new_guis:
            return []
        # Rebuild the link GUIs so the new internal links are drawn (links were added in core).
        self.functions_links_gui = [
            FunctionNodeLinkGui(link, self.function_nodes_gui) for link in self.functions_graph.functions_nodes_links
        ]

        # Position + select the new nodes inside ed.begin/end (the only scope for set_node_position
        # / selection); one closure so all pasted nodes are placed together.
        def apply() -> None:
            for node_id, pos in placements:
                ed.set_node_position(node_id, pos)
            ed.clear_selection()
            for node_id, _ in placements:
                ed.select_node(node_id, True)

        self._sched.schedule("paste_apply", apply, phase=FramePhase.INSIDE_ED)
        return new_guis

    def _instantiate_payload(self, payload: JsonDict, offset: ImVec2) -> None:
        """Recreate a full selection payload (nodes + their internal links + any groups), offset
        so it sits beside the originals. Groups shift by the same offset as their members."""
        self._instantiate_nodes(payload, offset)
        for gdata in payload.get("groups", []):
            group = NodeGroup.from_json(gdata)
            group.position = (group.position[0] + offset.x, group.position[1] + offset.y)
            self._spawn_group(group)

    def _group_to_payload(self, grp: NodeGroupGui) -> JsonDict:
        """Serialize a group's geometry (live, from the editor) for copy / duplicate. `size` is the
        rectangle below the title, matching NodeGroup.from_json / _save_groups."""
        pos = ed.get_node_position(grp.node_id())
        size = ed.get_node_size(grp.node_id())
        return {
            "title": grp.group.title,
            "color": list(grp.group.color),
            "position": [pos.x, pos.y],
            "size": [size.x, max(0.0, size.y - grp._header_height)],
        }

    def _selected_groups(self) -> List[NodeGroupGui]:
        selected_ids = {nid.id() for nid in self._selected_node_ids}
        return [grp for grp in self.node_groups if grp.node_id().id() in selected_ids]

    def _selection_payload(self) -> JsonDict | None:
        """Payload for the current selection: the selected function nodes plus the members of any
        selected groups (a selected group copies its contents), the links internal to that set, and
        the selected group rectangles. None if nothing copyable is selected."""
        groups = self._selected_groups()
        # Dedup nodes by stable id (a node may be both directly selected and a group member).
        node_by_sid: Dict[str, FunctionNodeGui] = {
            g.get_function_node().stable_id: g for g in self._selected_function_node_guis()
        }
        for grp in groups:
            for member in self._function_nodes_in_group(grp):
                node_by_sid[member.get_function_node().stable_id] = member
        if not node_by_sid and not groups:
            return None
        payload = self._serialize_nodes_payload(list(node_by_sid.values()))
        payload["groups"] = [self._group_to_payload(grp) for grp in groups]
        return payload

    def _payload_offset(self, payload: JsonDict) -> ImVec2:
        """Shift a duplicate/paste to the right of the source's bounding box (+ a gap) so it does
        not overlap the originals. Spans both the nodes and the group rectangles in the payload."""
        spans: List[Tuple[float, float]] = [
            (e["position"][0], e["position"][0] + e.get("size", [0.0, 0.0])[0])
            for e in payload.get("nodes", {}).values()
            if "position" in e
        ]
        spans += [(g["position"][0], g["position"][0] + g["size"][0]) for g in payload.get("groups", [])]
        if not spans:
            return ImVec2(0.0, 0.0)
        width = max(br for _, br in spans) - min(tl for tl, _ in spans)
        return ImVec2(width + hello_imgui.em_size(self._DUPLICATE_GAP_EM), 0.0)

    @classmethod
    def _parse_clipboard(cls, text: str) -> JsonDict | None:
        """Parse the system clipboard as a node payload, or None if it isn't one of ours."""
        if not text:
            return None
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, dict) or cls._CLIPBOARD_MARKER not in data:
            return None
        return data

    def _clipboard_has_nodes(self) -> bool:
        return self._parse_clipboard(imgui.get_clipboard_text()) is not None

    def copy_selection(self) -> None:
        """Serialize the selection (nodes + their internal links + any selected groups & their
        members) to the system clipboard as JSON."""
        payload = self._selection_payload()
        if payload is None:
            return
        payload[self._CLIPBOARD_MARKER] = self._WORKSPACE_VERSION
        imgui.set_clipboard_text(json.dumps(payload))

    def paste(self) -> None:
        """Paste the clipboard (nodes + groups), placed to the right of their original bounds."""
        payload = self._parse_clipboard(imgui.get_clipboard_text())
        if payload is not None:
            self._instantiate_payload(payload, self._payload_offset(payload))

    def duplicate_selection(self) -> None:
        """Duplicate the selection (nodes + groups) to the right of its bounds, no clipboard."""
        payload = self._selection_payload()
        if payload is not None:
            self._instantiate_payload(payload, self._payload_offset(payload))

    def _fit_group_to_nodes(self, grp: NodeGroupGui, members: List[FunctionNodeGui] | None = None) -> None:
        # `members` is passed explicitly by the reorganize chain so the fit uses the
        # nodes that were just laid out, not a fresh geometric query (which could miss
        # a node the layout pushed outside the old rectangle).
        if members is None:
            members = self._function_nodes_in_group(grp)
        if not members:
            return
        tl, br = self._nodes_bounding_box(members)
        pad = hello_imgui.em_size(self._GROUP_PADDING_EM)
        header = grp._header_height
        position = ImVec2(tl.x - pad, tl.y - pad - header)
        size = ImVec2(br.x - tl.x + 2 * pad, br.y - tl.y + 2 * pad)
        grp.group.position = (position.x, position.y)
        grp.group.size = (size.x, size.y)
        # The group already exists, so its initial `ed.group(size)` no longer applies:
        # resize it explicitly.
        self._schedule_group_geometry(grp.node_id(), position, size)

    def _member_sizes(self, members: List[FunctionNodeGui]) -> List[Tuple[int, int]]:
        """Current (rounded) canvas sizes of the given nodes, for settle detection."""
        return [(round(ed.get_node_size(fn.node_id()).x), round(ed.get_node_size(fn.node_id()).y)) for fn in members]

    def _reorganize_group(self, grp: NodeGroupGui, mode: Literal["none", "collapse", "expand"]) -> None:
        """Re-layout a group's members and refit the rectangle around them, optionally
        collapsing / expanding every member first.

        Runs as a scheduled chain, because each step needs the previous one's effect to
        be measurable:
            frame F    collapse / expand (flags flip)          BEFORE_ED_BEGIN
            frames F+  wait until member sizes stop changing,
                       then layout                             INSIDE_ED
            +1 frame   fit the rect to the laid-out nodes      INSIDE_ED
        The wait matters: a node does not reach its final collapsed/expanded size in one
        frame (an image output shrinks across several frames as its widget reflows), so a
        fixed delay would lay out against a stale size and a second reorganize would pack
        tighter. We instead poll until two consecutive frames report identical sizes
        (ed.get_node_size lags one frame), capped so a never-settling node can't loop
        forever. All steps share one key, so a repeat request supersedes an in-flight
        chain; the member set is captured once so every step acts on the same nodes."""

        def do_collapse_expand() -> None:
            members = self._function_nodes_in_group(grp)
            if mode == "collapse":
                for fn in members:
                    fn.collapse_all()
            elif mode == "expand":
                for fn in members:
                    fn.expand_all()

            prev_sizes: List[Tuple[int, int]] | None = None
            ticks = 0

            def do_fit() -> None:
                self._fit_group_to_nodes(grp, members)

            def layout_when_settled() -> None:
                nonlocal prev_sizes, ticks
                current = self._member_sizes(members)
                ticks += 1
                if current == prev_sizes or ticks >= self._REORGANIZE_MAX_SETTLE_FRAMES:
                    if len(members) >= 2:
                        self._layout_graph_layered(members)
                    # Positions set inside ed.begin/end are only read back next frame.
                    self._sched.schedule("group_reorganize", do_fit, phase=FramePhase.INSIDE_ED, delay_frames=1)
                else:
                    prev_sizes = current
                    self._sched.schedule("group_reorganize", layout_when_settled, phase=FramePhase.INSIDE_ED)

            self._sched.schedule("group_reorganize", layout_when_settled, phase=FramePhase.INSIDE_ED)

        self._sched.schedule("group_reorganize", do_collapse_expand, phase=FramePhase.BEFORE_ED_BEGIN)

    def _remove_node_group(self, grp: NodeGroupGui) -> None:
        if grp in self.node_groups:
            self.node_groups.remove(grp)

    def _remove_node_group_and_nodes(self, grp: NodeGroupGui) -> None:
        for fn in self._function_nodes_in_group(grp):
            self._remove_function_node(fn.node_id())
        self._remove_node_group(grp)

    def _duplicate_group(self, grp: NodeGroupGui) -> None:
        """Duplicate a group and its members, placed to the right of the original (same path as
        copy/paste of a selected group)."""
        payload = self._serialize_nodes_payload(self._function_nodes_in_group(grp))
        payload["groups"] = [self._group_to_payload(grp)]
        self._instantiate_payload(payload, self._payload_offset(payload))

    def _draw_group_context_menu(self, grp: NodeGroupGui) -> None:
        imgui.separator_text("Group")
        changed, new_title = imgui.input_text("Title", grp.group.title)
        if changed:
            grp.group.title = new_title
        color_changed, new_color = imgui.color_edit3("Color", list(grp.group.color))
        if color_changed:
            grp.group.color = (new_color[0], new_color[1], new_color[2])
        if imgui.menu_item_simple("Duplicate group & nodes"):
            self._duplicate_group(grp)

        imgui.separator_text("Layout")
        # Reorganize = re-layout the members + refit the rectangle (the former "Layout
        # nodes" + "Fit to nodes"), optionally collapsing / expanding every member first.
        if imgui.menu_item_simple("Reorganize"):
            self._reorganize_group(grp, "none")
        if imgui.menu_item_simple("Collapse all & reorganize"):
            self._reorganize_group(grp, "collapse")
        if imgui.menu_item_simple("Expand all & reorganize"):
            self._reorganize_group(grp, "expand")

        imgui.separator_text("Nodes")
        # Plain collapse / expand, no relayout. Deferred to the draw (where the in-node
        # semaphore is set) so the node-vs-focused flags resolve to the node flags, not the
        # focused ones (this menu runs outside node rendering). They share a key: last wins.
        if imgui.menu_item_simple("Collapse all nodes"):

            def do_collapse() -> None:
                for fn in self._function_nodes_in_group(grp):
                    fn.collapse_all()

            self._sched.schedule("group_collapse_expand", do_collapse, phase=FramePhase.BEFORE_ED_BEGIN)
        if imgui.menu_item_simple("Expand all nodes"):

            def do_expand() -> None:
                for fn in self._function_nodes_in_group(grp):
                    fn.expand_all()

            self._sched.schedule("group_collapse_expand", do_expand, phase=FramePhase.BEFORE_ED_BEGIN)

        imgui.separator_text("Delete")
        if imgui.menu_item_simple("Delete group"):
            self._remove_node_group(grp)
        if imgui.menu_item_simple("Delete group & contained nodes"):
            self._remove_node_group_and_nodes(grp)

    # ======================================================================================================================
    # Graph layout
    # ======================================================================================================================
    class _GraphLayout_Section:  # Dummy class to create a section in the IDE # noqa
        """Auto-layout (Sugiyama columns), plus the pending-position / camera-refit
        plumbing that applies node positions and fits them into view. The pure
        layering / crossing-min algorithms live in `sugiyama_layout`."""

        pass

    def _layout_graph_if_required(self) -> None:
        def are_all_nodes_on_zero() -> bool:
            # the node sizes are not set yet in the first frame
            # we need to wait until we know them
            if self._idx_render_graph == 0:
                return False

            for node in self.function_nodes_gui:
                pos = ed.get_node_position(node.node_id())
                if pos.x != 0 or pos.y != 0:
                    return False
            return True

        request = self._pending_layout
        self._pending_layout = None
        # No explicit request, but the graph is freshly loaded (all nodes at origin):
        # fall back to a whole-graph layout.
        if request is None and are_all_nodes_on_zero():
            request = _LayoutRequest(kind="graph")
        if request is None:
            return

        if request.kind == "selection":
            selected = self._selected_function_node_guis()
            if len(selected) >= self._LAYOUT_SELECTION_MIN:
                # Capture the groups the selection touches (and their members) before the
                # in-place layout moves anything, so they can be refit afterwards.
                selected_ids = {g.node_id().id() for g in selected}
                touched: List[Tuple[NodeGroupGui, List[FunctionNodeGui]]] = []
                for grp in self.node_groups:
                    members = self._function_nodes_in_group(grp)
                    if any(m.node_id().id() in selected_ids for m in members):
                        touched.append((grp, members))
                # In-place: anchored to the selection's current bounds, no camera move.
                self._layout_graph_layered(selected)
                if touched:
                    self._schedule_refit_groups(touched)
        elif request.kind == "graph":
            # Group-aware when groups have members, so members stay inside their group.
            if any(self._function_nodes_in_group(grp) for grp in self.node_groups):
                self._layout_graph_clustered()
            else:
                self._layout_graph_layered()
            # Fit the whole laid-out graph into view, a few frames later (once
            # ed.end() has updated the node bounds the camera reads).
            self._schedule_navigate_after_load()

    def _selected_function_node_guis(self) -> List[FunctionNodeGui]:
        selected_ids = {nid.id() for nid in self._selected_node_ids}
        return [g for g in self.function_nodes_gui if g.node_id().id() in selected_ids]

    def num_selected_nodes(self) -> int:
        return len(self._selected_node_ids)

    def request_layout_graph(self) -> None:
        """Queue a whole-graph auto-layout for the next frame."""
        self._pending_layout = _LayoutRequest(kind="graph")

    def request_layout_selection(self) -> None:
        """Queue an in-place layout of the current selection for the next frame."""
        self._pending_layout = _LayoutRequest(kind="selection")

    def request_smart_layout(self) -> None:
        """Ctrl+L: lay out the selection if enough nodes are selected, else the
        whole graph."""
        if self.num_selected_nodes() >= self._LAYOUT_SELECTION_MIN:
            self.request_layout_selection()
        else:
            self.request_layout_graph()

    @staticmethod
    def _layered_positions(
        order: List[str],
        edges: List[Tuple[str, str]],
        size_by_sid: Dict[str, ImVec2],
        anchor: Tuple[float, float],
    ) -> Dict[str, ImVec2]:
        """Sugiyama column layout: top-left position per sid, anchored at `anchor`.
        Nodes are placed in columns by data-flow depth (sources left, sinks right),
        stacked within a column and spaced to their sizes; within-column order reduces
        link crossings (barycenter heuristic, from `sugiyama_layout`). Pure (no ed calls),
        so it serves the flat graph layout and both stages of the clustered layout."""
        if not order:
            return {}
        layer = compute_layered_ranks(order, edges)
        columns = order_layers_to_reduce_crossings(order, edges, layer)

        h_gap = hello_imgui.em_size(5)
        v_gap = hello_imgui.em_size(2)
        max_layer = max(layer.values())

        # Column widths (widest node) and heights (stacked), to space + center.
        col_width: Dict[int, float] = {}
        col_height: Dict[int, float] = {}
        for c in range(max_layer + 1):
            sids = columns[c]
            col_width[c] = max((size_by_sid[s].x for s in sids), default=0.0)
            col_height[c] = sum(size_by_sid[s].y for s in sids) + v_gap * max(0, len(sids) - 1)
        total_height = max(col_height.values(), default=0.0)

        positions: Dict[str, ImVec2] = {}
        anchor_x, anchor_y = anchor
        x = anchor_x
        for c in range(max_layer + 1):
            y = anchor_y + (total_height - col_height[c]) / 2.0  # center the column vertically
            for sid in columns[c]:
                positions[sid] = ImVec2(x, y)
                y += size_by_sid[sid].y + v_gap
            x += col_width[c] + h_gap
        return positions

    def _layout_graph_layered(self, nodes_gui: List[FunctionNodeGui] | None = None) -> None:
        """Flat layered layout, left-to-right so links run forward (output pin on the right
        -> input pin on the left).

        `nodes_gui=None` lays out the whole graph, anchored at the origin (the caller then
        fits it into view). A subset is laid out *in place*: only edges internal to the
        subset are used, and the result is anchored to the subset's current top-left, so the
        rest of the graph is left untouched. (Group-aware whole-graph layout is
        `_layout_graph_clustered`.)"""
        is_subset = nodes_gui is not None
        nodes_gui = nodes_gui if nodes_gui is not None else self.function_nodes_gui
        if not nodes_gui:
            return

        gui_by_sid: Dict[str, FunctionNodeGui] = {g.get_function_node().stable_id: g for g in nodes_gui}
        order: List[str] = [g.get_function_node().stable_id for g in nodes_gui]
        size_by_sid: Dict[str, ImVec2] = {sid: ed.get_node_size(g.node_id()) for sid, g in gui_by_sid.items()}

        sid_set = set(order)
        edges = [
            (link.src_function_node.stable_id, link.dst_function_node.stable_id)
            for link in self.functions_graph.functions_nodes_links
            # For a subset, only edges between two selected nodes drive the layout.
            if not is_subset
            or (link.src_function_node.stable_id in sid_set and link.dst_function_node.stable_id in sid_set)
        ]

        # Anchor: origin for the whole graph; the selection's current top-left for
        # an in-place subset relayout.
        anchor = (0.0, 0.0)
        if is_subset:
            positions = [ed.get_node_position(g.node_id()) for g in nodes_gui]
            anchor = (min(p.x for p in positions), min(p.y for p in positions))

        for sid, pos in self._layered_positions(order, edges, size_by_sid, anchor).items():
            ed.set_node_position(gui_by_sid[sid].node_id(), pos)

    def _layout_graph_clustered(self) -> None:
        """Whole-graph layout that keeps groups intact. Each non-empty group is laid out
        internally, placed as one super-node in the graph's Sugiyama layout, and its
        rectangle refit around its members. Members stay inside their group, and groups flow
        with the data instead of being scattered across columns by a flat layout."""
        all_nodes = self.function_nodes_gui
        if not all_nodes:
            return
        links = self.functions_graph.functions_nodes_links
        size_by_sid = {g.get_function_node().stable_id: ed.get_node_size(g.node_id()) for g in all_nodes}
        pad = hello_imgui.em_size(self._GROUP_PADDING_EM)

        # 1. Membership: sid -> group, group -> members (each node in at most one group;
        #    on rectangle overlap the first group wins).
        group_by_sid: Dict[str, NodeGroupGui] = {}
        members_by_group: Dict[int, List[FunctionNodeGui]] = {}
        for grp in self.node_groups:
            for fn in self._function_nodes_in_group(grp):
                sid = fn.get_function_node().stable_id
                if sid not in group_by_sid:
                    group_by_sid[sid] = grp
                    members_by_group.setdefault(id(grp), []).append(fn)

        # 2. Internal layout per group -> relative member positions + cluster (super-node) size.
        #    Members are normalized so their top-left sits at (pad, pad + header) in the cluster
        #    (matching _fit_group_to_nodes: member top-left = group position + (pad, pad + header)).
        internal_pos: Dict[int, Dict[str, ImVec2]] = {}
        cluster_size: Dict[int, ImVec2] = {}
        for grp in self.node_groups:
            members = members_by_group.get(id(grp))
            if not members:
                continue
            m_order = [m.get_function_node().stable_id for m in members]
            m_set = set(m_order)
            m_edges = [
                (lk.src_function_node.stable_id, lk.dst_function_node.stable_id)
                for lk in links
                if lk.src_function_node.stable_id in m_set and lk.dst_function_node.stable_id in m_set
            ]
            rel = self._layered_positions(m_order, m_edges, size_by_sid, (0.0, 0.0))
            tl_x = min(rel[s].x for s in m_order)
            tl_y = min(rel[s].y for s in m_order)
            br_x = max(rel[s].x + size_by_sid[s].x for s in m_order)
            br_y = max(rel[s].y + size_by_sid[s].y for s in m_order)
            header = grp._header_height
            internal_pos[id(grp)] = {s: ImVec2(rel[s].x - tl_x + pad, rel[s].y - tl_y + pad + header) for s in m_order}
            cluster_size[id(grp)] = ImVec2((br_x - tl_x) + 2 * pad, (br_y - tl_y) + 2 * pad + header)

        # 3. Super-graph: a super-node per non-empty group + each ungrouped node; a super-edge
        #    wherever a link crosses between two different super-nodes.
        def super_sid(sid: str) -> str:
            grp = group_by_sid.get(sid)
            return f"group:{id(grp)}" if grp is not None else sid

        super_order: List[str] = []
        super_size: Dict[str, ImVec2] = {}
        for g in all_nodes:
            sid = g.get_function_node().stable_id
            ssid = super_sid(sid)
            if ssid in super_size:
                continue
            super_order.append(ssid)
            super_size[ssid] = cluster_size[id(group_by_sid[sid])] if sid in group_by_sid else size_by_sid[sid]

        super_edges = {
            (super_sid(lk.src_function_node.stable_id), super_sid(lk.dst_function_node.stable_id)) for lk in links
        }
        super_edges = {(s, d) for (s, d) in super_edges if s != d}
        super_pos = self._layered_positions(super_order, list(super_edges), super_size, (0.0, 0.0))

        # 4. Commit node positions: ungrouped -> super pos; member -> group super pos + internal rel.
        for g in all_nodes:
            sid = g.get_function_node().stable_id
            node_grp = group_by_sid.get(sid)
            if node_grp is not None:
                sp = super_pos[f"group:{id(node_grp)}"]
                rel_pos = internal_pos[id(node_grp)][sid]
                ed.set_node_position(g.node_id(), ImVec2(sp.x + rel_pos.x, sp.y + rel_pos.y))
            else:
                ed.set_node_position(g.node_id(), super_pos[sid])

        # 5. Refit each non-empty group rect to its cluster slot (group.size is the rect below
        #    the title, so it excludes the header). Applied inside ed.begin/end via the scheduler.
        for grp in self.node_groups:
            if id(grp) not in cluster_size:
                continue
            sp = super_pos[f"group:{id(grp)}"]
            cs = cluster_size[id(grp)]
            position = ImVec2(sp.x, sp.y)
            rect_size = ImVec2(cs.x, cs.y - grp._header_height)
            grp.group.position = (position.x, position.y)
            grp.group.size = (rect_size.x, rect_size.y)
            self._schedule_group_geometry(grp.node_id(), position, rect_size)

    def _schedule_refit_groups(self, groups_members: List[Tuple[NodeGroupGui, List[FunctionNodeGui]]]) -> None:
        """Refit the given groups one frame after an in-place selection layout: the new node
        positions set this frame are only read back next frame. Members are captured before
        the layout so the fit uses the laid-out set, not a fresh geometric query."""

        def do_fit() -> None:
            for grp, members in groups_members:
                self._fit_group_to_nodes(grp, members)

        self._sched.schedule("refit_groups", do_fit, phase=FramePhase.INSIDE_ED, delay_frames=1)

    def _get_last_focused_function_boundings(self) -> imgui.internal.ImRect:
        # shot_rect could be a rectangle from the focused function
        from fiatlight.fiat_nodes.function_node_gui import _LAST_FOCUSED_FUNCTION_SCREENSHOT_RECT

        shot_rect = _LAST_FOCUSED_FUNCTION_SCREENSHOT_RECT.get()
        if shot_rect is None:
            logging.warning("No focused function found, taking a screenshot of the whole window")
            shot_rect = imgui.internal.ImRect(
                imgui.get_main_viewport().pos,
                imgui.get_main_viewport().pos + imgui.get_main_viewport().size,  # noqa
            )

        r = shot_rect
        fbs = imgui.get_io().display_framebuffer_scale
        main_viewport_pos = imgui.get_main_viewport().pos
        r.min -= main_viewport_pos  # noqa
        r.max -= main_viewport_pos
        r.min = r.min * fbs
        r.max = r.max * fbs
        return r

    def _get_node_screenshot_boundings(self) -> imgui.internal.ImRect:
        if self._idx_last_frame_render != imgui.get_frame_count():
            # This might happen if the graph was not rendered in the current frame
            # (i.e. we switched to another tab)
            return self._get_last_focused_function_boundings()

        all_nodes_boundings = []
        for fn in self.function_nodes_gui:
            node_id = fn.node_id()
            # position and size are in canvas coordinates
            node_tl = ed.get_node_position(node_id)
            node_br = node_tl + ed.get_node_size(node_id)
            # convert to screen coordinates (i.e coordinates on the computer screen)
            node_tl = ed.canvas_to_screen(node_tl)
            node_br = ed.canvas_to_screen(node_br)
            # convert to viewport coordinates (i.e. from the top left corner of the app window)
            main_viewport_pos = imgui.get_main_viewport().pos
            node_tl -= main_viewport_pos
            node_br -= main_viewport_pos
            # take into account the display frame buffer scale
            fbs = imgui.get_io().display_framebuffer_scale
            node_tl = node_tl * fbs
            node_br = node_br * fbs
            # Add some margin
            margin = 3
            node_tl -= ImVec2(margin, margin)
            node_br += ImVec2(margin, margin)
            # phew, done...

            all_nodes_boundings.append(imgui.internal.ImRect(node_tl, node_br))

        big = 1_000_000
        tl = ImVec2(big, big)
        br = ImVec2(-big, -big)
        for node_boundings in all_nodes_boundings:
            tl.x = min(tl.x, node_boundings.min.x)
            tl.y = min(tl.y, node_boundings.min.y)
            br.x = max(br.x, node_boundings.max.x)
            br.y = max(br.y, node_boundings.max.y)

        r = imgui.internal.ImRect(tl, br)
        if r.get_width() <= 0 or r.get_height() <= 0:
            raise ValueError("Invalid screenshot boundings: please make sure the nodes are fully visible")
        return r

    # ======================================================================================================================
    # Utilities
    # ======================================================================================================================
    class _Utilities_Section:  # Dummy class to create a section in the IDE # noqa
        pass

    def function_name(self, function_node_gui: FunctionNodeGui) -> str:
        return function_node_gui.get_function_node().function_with_gui.function_name

    def function_node_name(self, function_name: str) -> FunctionNodeGui:
        return next(fn for fn in self.function_nodes_gui if self.function_name(fn) == function_name)

    def _dict_function_nodes(self) -> Dict[str, FunctionNodeGui]:
        return {self.function_name(fn): fn for fn in self.function_nodes_gui}

    def _function_node_gui_from_input_pin_id(self, pin_id: ed.PinId) -> Tuple[FunctionNodeGui | None, str]:
        matching_nodes = []
        for fn in self.function_nodes_gui:
            param_name = fn.input_pin_to_param_name(pin_id)
            if param_name is not None:
                matching_nodes.append((fn, param_name))
        if len(matching_nodes) == 0:
            return None, ""
        assert len(matching_nodes) == 1
        return matching_nodes[0]

    def _function_node_gui_from_output_pin_id(self, pin_id: ed.PinId) -> Tuple[FunctionNodeGui | None, int]:
        matching_nodes = []
        for fn in self.function_nodes_gui:
            output_idx = fn.output_pin_to_output_idx(pin_id)
            if output_idx is not None:
                matching_nodes.append((fn, output_idx))
        if len(matching_nodes) == 0:
            return None, -1
        assert len(matching_nodes) == 1
        return matching_nodes[0]

    # ------------------------------------------------------------------
    # Shared palette popup (right-click on canvas, or drag-from-pin)
    # ------------------------------------------------------------------
    def _open_popup_at(self, canvas_pos: ImVec2, dragged_pin: _DraggedFnParamPin | None = None) -> None:
        """Single entry point for both right-click and drag-from-pin.
        `canvas_pos` must already be in canvas coordinates."""
        # Start every open with a clean slate: clear the user filter (search /
        # tags / category / match mode) plus the per-open type filters. The type
        # filter is then set below from the dragged pin, if any.
        filt = self._palette_filter
        filt.reset()
        filt.input_type_filter = None
        filt.output_type_filter = None
        if dragged_pin is not None:
            if dragged_pin.pin_kind is PinKind.OUTPUT:
                filt.input_type_filter = dragged_pin.pin_type
            else:
                filt.output_type_filter = dragged_pin.pin_type
        # Defensive copy: ImVec2 is mutable and imgui.get_mouse_pos() may hand
        # back a reference that imgui mutates frame-to-frame.
        canvas_pos_copy = ImVec2(canvas_pos.x, canvas_pos.y)
        self._open_popup = _OpenPalettePopup(canvas_pos=canvas_pos_copy, filter=filt, pin=dragged_pin)

    def _open_popup_from_dragged_pin(self, pin_id: ed.PinId) -> None:
        """Resolve the pin id into kind + type, then open the popup."""
        fn_input, param_name = self._function_node_gui_from_input_pin_id(pin_id)
        if fn_input is not None:
            pin_type = fn_input.get_function_node().function_with_gui.input(param_name)._type
            if pin_type is None:
                return
            pin = _DraggedFnParamPin(pin_id, PinKind.INPUT, pin_type)
        else:
            fn_output, output_idx = self._function_node_gui_from_output_pin_id(pin_id)
            if fn_output is None:
                return
            pin_type = fn_output.get_function_node().function_with_gui.output(output_idx)._type
            if pin_type is None:
                return
            pin = _DraggedFnParamPin(pin_id, PinKind.OUTPUT, pin_type)
        # Inside ed.begin_create the editor suspends its canvas transform on
        # io.MousePos, so imgui.get_mouse_pos() returns true screen coords here.
        self._open_popup_at(ed.screen_to_canvas(imgui.get_mouse_pos()), dragged_pin=pin)

    def _draw_palette_popup(self) -> bool:
        """Render the popup and handle its lifecycle. Returns True if a node was spawned."""
        if self._open_popup is None or self.function_palette is None:
            return False
        popup = self._open_popup

        if popup.just_requested:
            imgui.open_popup(self._PALETTE_POPUP_ID)
            popup.just_requested = False

        # Force both width AND height on appearance: the side-by-side body
        # uses `imgui.get_content_region_avail()` to size the list/doc
        # children, which only works when the popup itself has a known size.
        popup_w = hello_imgui.em_size(self._PALETTE_POPUP_WIDTH_EM)
        popup_h = hello_imgui.em_size(self._PALETTE_POPUP_HEIGHT_EM)
        imgui.set_next_window_size(ImVec2(popup_w, popup_h), imgui.Cond_.appearing)

        spawned = False
        if imgui.begin_popup(self._PALETTE_POPUP_ID):
            picked: List[FunctionInfo] = []
            palette_gui_body(
                self.function_palette,
                popup.filter,
                on_pick=picked.append,
                focus_search=popup.focus_search,
            )
            popup.focus_search = False
            if picked:
                self._spawn_from_palette(picked[0].function_factory(), popup)
                spawned = True
                imgui.close_current_popup()
            imgui.end_popup()
        else:
            self._open_popup = None
        return spawned

    def _spawn_from_palette(self, new_fn: FunctionWithGui, popup: _OpenPalettePopup) -> None:
        """Place the picked function on the canvas, and (if the popup was
        opened by a wire drop) wire it to the dragged pin."""
        self._open_popup = None
        self.add_function_with_gui(new_fn)
        new_node_gui = self.function_nodes_gui[-1]
        self._schedule_node_position(new_node_gui.node_id(), popup.canvas_pos)
        if popup.pin is not None:
            self._link_dragged_pin_to_new_node(popup.pin, new_node_gui)

    def _link_dragged_pin_to_new_node(self, pin: _DraggedFnParamPin, new_node_gui: FunctionNodeGui) -> None:
        new_fn_with_gui = new_node_gui.get_function_node().function_with_gui
        if pin.pin_kind is PinKind.OUTPUT:
            for i in range(new_fn_with_gui.nb_inputs()):
                p = new_fn_with_gui.input_of_idx(i)
                t = p.data_with_gui._type
                if t is None or not is_link_compatible(pin.pin_type, t):
                    continue
                fn_output, src_output_idx = self._function_node_gui_from_output_pin_id(pin.pin_id)
                if fn_output is None:
                    return
                self._try_add_link_from_to(
                    fn_output.get_function_node(),
                    new_node_gui.get_function_node(),
                    dst_input_name=p.name,
                    src_output_idx=src_output_idx,
                )
                return
        else:
            for i in range(new_fn_with_gui.nb_outputs()):
                t = new_fn_with_gui.output(i)._type
                if t is None or not is_link_compatible(t, pin.pin_type):
                    continue
                fn_input, dst_param_name = self._function_node_gui_from_input_pin_id(pin.pin_id)
                if fn_input is None:
                    return
                self._try_add_link_from_to(
                    new_node_gui.get_function_node(),
                    fn_input.get_function_node(),
                    dst_input_name=dst_param_name,
                    src_output_idx=i,
                )
                return

    def _try_add_link_from_to(
        self, src_fn: FunctionNode, dst_fn: FunctionNode, *, dst_input_name: str, src_output_idx: int
    ) -> None:
        try:
            self.functions_graph._add_link_from_function_nodes(
                src_fn, dst_fn, dst_input_name=dst_input_name, src_output_idx=src_output_idx
            )
            self.functions_links_gui.append(
                FunctionNodeLinkGui(self.functions_graph.functions_nodes_links[-1], self.function_nodes_gui)
            )
            self._collapse_linked_input(dst_fn, dst_input_name)
        except ValueError as e:
            logging.warning(f"Palette-spawn link rejected: {e}")

    def _reroute_fn_from_node_id(self, node_id: ed.NodeId) -> "RerouteFunctionWithGui | None":
        from fiatlight.fiat_core.reroute_function import RerouteFunctionWithGui

        try:
            fn_gui = self._function_node_gui_from_id(node_id)
        except ValueError:
            return None
        fn = fn_gui.get_function_node().function_with_gui
        return fn if isinstance(fn, RerouteFunctionWithGui) else None

    def _insert_reroute_on_link(self, link_id: ed.LinkId) -> None:
        """Split an existing link by inserting a Reroute node in the middle:
        `src -> reroute -> dst`. Wired to the link context menu, for tidying
        crossing wires. The reroute adopts `src`'s type, so `reroute -> dst` stays
        as type-valid as the original `src -> dst` link was."""
        from fiatlight.fiat_core.reroute_function import RerouteFunctionWithGui, REROUTE_INPUT_NAME

        link_gui = next((lg for lg in self.functions_links_gui if lg.link_id == link_id), None)
        if link_gui is None:
            return
        link = link_gui.function_node_link
        src_fn, dst_fn = link.src_function_node, link.dst_function_node
        src_output_idx, dst_input_name = link.src_output_idx, link.dst_input_name

        # 1. Add the reroute node, positioned at the midpoint of the two endpoints.
        self.add_function_with_gui(RerouteFunctionWithGui())
        reroute_node_gui = self.function_nodes_gui[-1]
        reroute_node = reroute_node_gui.get_function_node()
        self._schedule_node_position(reroute_node_gui.node_id(), self._midpoint_of_nodes(src_fn, dst_fn))

        # 2. Replace src -> dst with src -> reroute -> dst.
        self._remove_link(link_id)
        self._try_add_link_from_to(
            src_fn, reroute_node, dst_input_name=REROUTE_INPUT_NAME, src_output_idx=src_output_idx
        )
        self._try_add_link_from_to(reroute_node, dst_fn, dst_input_name=dst_input_name, src_output_idx=0)

    def _midpoint_of_nodes(self, fn_a: FunctionNode, fn_b: FunctionNode) -> ImVec2:
        """Canvas-space midpoint between the centers of two nodes (best-effort:
        falls back to either available center, or the origin)."""
        centers = []
        for fn in (fn_a, fn_b):
            gui = next((g for g in self.function_nodes_gui if g.get_function_node() is fn), None)
            if gui is None:
                continue
            tl = ed.get_node_position(gui.node_id())
            size = ed.get_node_size(gui.node_id())
            centers.append(ImVec2(tl.x + size.x / 2.0, tl.y + size.y / 2.0))
        if not centers:
            return ImVec2(0.0, 0.0)
        if len(centers) == 1:
            return centers[0]
        return ImVec2((centers[0].x + centers[1].x) / 2.0, (centers[0].y + centers[1].y) / 2.0)

    @staticmethod
    def _collapse_linked_input(dst_fn: FunctionNode, dst_input_name: str) -> None:
        """Collapse a freshly-linked input to its one-line presentation: its
        value is driven from upstream and already shown on the source node's
        output, so the full (e.g. image) render would be redundant. Mirrors the
        default applied to linked inputs when a graph is loaded
        (FunctionNodeGui.__init__)."""
        param = dst_fn.function_with_gui.param(dst_input_name)
        param.data_with_gui._expanded = False

    def _schedule_node_position(self, node_id: ed.NodeId, pos: ImVec2) -> None:
        """Queue a freshly-spawned node's position for the next ed.begin/end scope,
        the only place `ed.set_node_position` is valid."""
        self._sched.schedule("node_position", lambda: ed.set_node_position(node_id, pos), phase=FramePhase.INSIDE_ED)

    def _schedule_navigate_after_load(self) -> None:
        """Schedule the post-load / post-layout camera refit, fired after ed.end()
        a few frames out. Deferred twice over: `navigate_to_content` is invalid
        inside ed.begin/end, and `set_node_position` does not reach the bounds it
        reads until a later ed.begin/end cycle has run."""

        def navigate() -> None:
            if not self._all_nodes_fit_in_canvas_view():
                self._navigate_to_content_zoom_out_only()

        self._sched.schedule("navigate_after_load", navigate, phase=FramePhase.AFTER_ED_END, delay_frames=3)

    def _navigate_to_content_zoom_out_only(self) -> None:
        """Bring all nodes into view, zooming out when needed but never zooming in.

        `ed.navigate_to_content` always *fits* the content, which zooms way in on a
        small/single node. The node editor exposes no zoom setter, so we pick between
        its two navigation primitives: zoom-out-to-fit when the content is larger than
        the viewport, otherwise just recenter at the current zoom (no zoom in)."""
        if self._content_larger_than_viewport():
            # Content does not fit at zoom 1.0: navigate_to_content zooms out to fit.
            ed.navigate_to_content(0.05)
        else:
            # Content already fits: recenter without zooming in. navigate_to_selection
            # acts on the current selection, so select all nodes for the call, then
            # restore the previous selection.
            previously_selected = [fn.node_id() for fn in self.function_nodes_gui if ed.is_node_selected(fn.node_id())]
            ed.clear_selection()
            for fn in self.function_nodes_gui:
                ed.select_node(fn.node_id(), True)
            ed.navigate_to_selection(False, 0.05)
            ed.clear_selection()
            for node_id in previously_selected:
                ed.select_node(node_id, True)

    def _content_larger_than_viewport(self) -> bool:
        """True if the nodes' bounding box is larger than the canvas viewport, so that
        fitting it requires zooming out. Node positions/sizes are in canvas units, and at
        zoom 1.0 one canvas unit maps to one screen pixel, so we compare directly against
        the viewport pixel size (with the same ~5% margin navigate_to_content adds)."""
        if len(self.function_nodes_gui) == 0:
            return False
        nodes_min: ImVec2 | None = None
        nodes_max: ImVec2 | None = None
        for fn in self.function_nodes_gui:
            node_id = fn.node_id()
            tl = ed.get_node_position(node_id)
            br = tl + ed.get_node_size(node_id)
            if nodes_min is None or nodes_max is None:
                nodes_min, nodes_max = ImVec2(tl.x, tl.y), ImVec2(br.x, br.y)
            else:
                nodes_min = ImVec2(min(nodes_min.x, tl.x), min(nodes_min.y, tl.y))
                nodes_max = ImVec2(max(nodes_max.x, br.x), max(nodes_max.y, br.y))
        assert nodes_min is not None and nodes_max is not None
        content_w = nodes_max.x - nodes_min.x
        content_h = nodes_max.y - nodes_min.y
        viewport = ed.get_screen_size()
        navigation_margin = 1.05
        return content_w * navigation_margin > viewport.x or content_h * navigation_margin > viewport.y

    def _all_nodes_fit_in_canvas_view(self) -> bool:
        """True if every node's screen-space rect lies fully inside the canvas widget's current screen rect."""
        if self._canvas_screen_top_left is None or len(self.function_nodes_gui) == 0:
            return False
        canvas_size = ed.get_screen_size()
        canvas_min = self._canvas_screen_top_left
        canvas_max = ImVec2(canvas_min.x + canvas_size.x, canvas_min.y + canvas_size.y)
        for fn in self.function_nodes_gui:
            node_id = fn.node_id()
            node_canvas_tl = ed.get_node_position(node_id)
            node_canvas_br = node_canvas_tl + ed.get_node_size(node_id)
            node_screen_tl = ed.canvas_to_screen(node_canvas_tl)
            node_screen_br = ed.canvas_to_screen(node_canvas_br)
            if (
                node_screen_tl.x < canvas_min.x
                or node_screen_tl.y < canvas_min.y
                or node_screen_br.x > canvas_max.x
                or node_screen_br.y > canvas_max.y
            ):
                return False
        return True

    def _function_node_gui_from_id(self, node_id: ed.NodeId) -> FunctionNodeGui:
        matching_nodes = [fn for fn in self.function_nodes_gui if fn.node_id() == node_id]
        if len(matching_nodes) == 0:
            raise ValueError(f"Node with id {node_id} not found")
        assert len(matching_nodes) == 1
        return matching_nodes[0]

    def invoke_all_functions(self, also_invoke_manual_function: bool) -> None:
        """Invoke all the functions of the graph"""

        # We need to do this in two steps:
        # 1. Mark all functions as dirty (so that the call to invoke_function will actually call the function)
        for fn in self.functions_graph.functions_nodes:
            fn.function_with_gui._dirty = True

        # 2. Invoke all the functions
        # This is done in a separate loop because the functions may depend on each other,
        # and a call to fn.invoke_function() may trigger a call to other functions
        # (and mark them as not dirty anymore as a side effect)
        for fn_node_gui in self.function_nodes_gui:
            invoke_manually = fn_node_gui.get_function_node().function_with_gui.invoke_manually
            shall_invoke = not invoke_manually or also_invoke_manual_function
            if fn_node_gui.get_function_node().function_with_gui.is_dirty() and shall_invoke:
                fn_node_gui.invoke()

    def on_exit(self) -> None:
        for fn in self.functions_graph.functions_nodes:
            fn.function_with_gui.on_exit()

    def did_any_focused_window_change_something(self) -> bool:
        frame_count = imgui.get_frame_count()
        # changed = any(fn.focused_window_change_frame_id == frame_count for fn in self.function_nodes_gui)
        changed = False
        for fn in self.function_nodes_gui:
            if fn._focused_window_change_frame_id == frame_count:
                changed = True
        return changed

    class _Serialization_Section:  # Dummy class to create a section in the IDE # noqa
        """
        # ======================================================================================================================
        # Workspace JSON: everything needed to reconstruct what the user sees
        # (nodes, links, values, per-pin GUI option blobs, node positions,
        # expand flags, focused-mode visibility). Shareable between machines.
        # ======================================================================================================================
        """

        pass

    _WORKSPACE_VERSION = 1
    _WORKSPACE_EXPAND_FIELDS = (
        "_inputs_expanded",
        "_outputs_expanded",
        "_doc_expanded",
        "fiat_tuning_expanded",
        "_internal_state_gui_expanded",
        "_backup_expanded_states",
    )

    def nodes_layout_signature(self) -> Tuple[Tuple[str, int, int], ...]:
        """A cheap fingerprint of node identities + canvas positions. Used to
        detect when an edit / node-drag has settled (vs. re-serializing the whole
        graph every frame). Rounded to ignore sub-pixel jitter."""
        sig = []
        for fn_node_gui in self.function_nodes_gui:
            sid = str(fn_node_gui.get_function_node().stable_id)
            pos = ed.get_node_position(fn_node_gui.node_id())
            sig.append((sid, round(pos.x), round(pos.y)))
        return tuple(sig)

    def save_workspace_to_json(self) -> JsonDict:
        """Build the full workspace dict: the core data from FunctionsGraph
        plus the GUI-layer fields each node carries (canvas position, expand
        flags, focused-mode visibility). The result is what gets written to
        `<app>.fiat_workspace.json`."""
        core = self.functions_graph.save_workspace_core_to_json()
        nodes = core["nodes"]
        for fn_node_gui in self.function_nodes_gui:
            sid = fn_node_gui.get_function_node().stable_id
            entry = nodes.get(sid)
            if entry is None:
                continue
            pos = ed.get_node_position(fn_node_gui.node_id())
            if self._is_placed(pos):
                entry["position"] = [pos.x, pos.y]
            entry["expand_flags"] = self._save_expand_flags(fn_node_gui)
            entry["focused_function_visible"] = bool(fn_node_gui._focused_function_visible)
        return {"version": self._WORKSPACE_VERSION, **core, "groups": self._save_groups()}

    def _save_groups(self) -> List[JsonDict]:
        """Snapshot the classic groups (GUI-only) for the workspace JSON. Reads each
        group's live position/size from the editor first so user drags/resizes persist."""
        groups_json: List[JsonDict] = []
        for grp in self.node_groups:
            pos = ed.get_node_position(grp.node_id())
            if self._is_placed(pos):
                node_size = ed.get_node_size(grp.node_id())
                grp.group.position = (pos.x, pos.y)
                # get_node_size spans title strip + rectangle; ed.group() takes the rect only.
                grp.group.size = (node_size.x, max(0.0, node_size.y - grp._header_height))
            groups_json.append(grp.group.to_json())
        return groups_json

    @staticmethod
    def _is_placed(pos: ImVec2) -> bool:
        """False for a node the editor has not drawn yet: its position is (FLT_MAX, FLT_MAX). Saving
        it would put the node far off the canvas at the next run."""
        return pos.x != imgui.FLT_MAX

    def _load_groups(self, json_data: JsonDict) -> None:
        """Rebuild the classic groups from the workspace JSON, queuing their positions
        for deferred application inside ed.begin/end (like loaded node positions)."""
        self.node_groups = []
        groups_data = json_data.get("groups", [])
        if not isinstance(groups_data, list):
            return
        for gd in groups_data:
            if not isinstance(gd, dict):
                continue
            grp_gui = NodeGroupGui(NodeGroup.from_json(gd))
            self.node_groups.append(grp_gui)
            self._schedule_group_geometry(grp_gui.node_id(), ImVec2(*grp_gui.group.position), None)

    def _parse_loaded_node_positions(self, nodes_data: JsonDict) -> Dict[str, ImVec2]:
        """Parse saved node positions keyed by stable_id. Iterating the current
        nodes drops orphan ids (saved id with no matching node); malformed
        `position` entries are ignored."""
        result: Dict[str, ImVec2] = {}
        for fn_node_gui in self.function_nodes_gui:
            sid = fn_node_gui.get_function_node().stable_id
            node_data = nodes_data.get(sid)
            if not isinstance(node_data, dict):
                continue
            pos = node_data.get("position")
            if isinstance(pos, list) and len(pos) == 2:
                result[sid] = ImVec2(float(pos[0]), float(pos[1]))
        return result

    def load_workspace_from_json(
        self,
        json_data: JsonDict,
        function_factory_from_ref: FunctionWithGuiFactoryFromName,
        *,
        rebuild_topology: bool = True,
    ) -> None:
        """Inverse of `save_workspace_to_json`. ``rebuild_topology=False`` is
        the programmatic-mode path: the graph is already built from code, we
        only restore per-node values + GUI options + position + expand flags.

        Positions are queued for deferred application inside `ed.begin/end`.
        """
        version = json_data.get("version", 1)
        if isinstance(version, int) and version > self._WORKSPACE_VERSION:
            raise ValueError(
                f"Workspace version {version} is newer than this build supports ({self._WORKSPACE_VERSION})."
            )

        self.functions_graph.load_workspace_core_from_json(
            json_data, function_factory_from_ref, rebuild_topology=rebuild_topology
        )
        if rebuild_topology:
            self._create_function_nodes_and_links_gui()

        nodes_data = json_data.get("nodes", {})
        for fn_node_gui in self.function_nodes_gui:
            sid = fn_node_gui.get_function_node().stable_id
            node_data = nodes_data.get(sid)
            if not isinstance(node_data, dict):
                continue
            expand_flags = node_data.get("expand_flags")
            if isinstance(expand_flags, dict):
                self._load_expand_flags(fn_node_gui, expand_flags)
            focused = node_data.get("focused_function_visible")
            if isinstance(focused, bool):
                fn_node_gui._focused_function_visible = focused
        # Positions are applied inside ed.begin/end on the next draw (the only scope
        # where `set_node_position` is valid), then the camera refit is scheduled.
        pending_positions = self._parse_loaded_node_positions(nodes_data)
        if pending_positions:

            def apply_loaded_positions() -> None:
                for fn in self.function_nodes_gui:
                    saved = pending_positions.get(fn.get_function_node().stable_id)
                    if saved is not None:
                        ed.set_node_position(fn.node_id(), saved)
                self._schedule_navigate_after_load()

            self._sched.schedule("loaded_positions", apply_loaded_positions, phase=FramePhase.INSIDE_ED)
        self._load_groups(json_data)

    @classmethod
    def _save_expand_flags(cls, fn_node_gui: FunctionNodeGui) -> JsonDict:
        out: JsonDict = {}
        for field in cls._WORKSPACE_EXPAND_FIELDS:
            value = getattr(fn_node_gui, field)
            out[field] = value.save_to_dict()
        return out

    @classmethod
    def _load_expand_flags(cls, fn_node_gui: FunctionNodeGui, data: JsonDict) -> None:
        from fiatlight.fiat_nodes.value_in_node_vs_focused import (
            ExpandedFlagInNodeVsFocused,
            FlagsDictInNodeVsFocused,
        )

        for field in cls._WORKSPACE_EXPAND_FIELDS:
            if field not in data:
                continue
            if field == "_backup_expanded_states":
                setattr(fn_node_gui, field, FlagsDictInNodeVsFocused.load_from_dict(data[field]))
            else:
                setattr(fn_node_gui, field, ExpandedFlagInNodeVsFocused.load_from_dict(data[field]))
