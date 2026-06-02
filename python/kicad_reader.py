#!/usr/bin/env python3
"""
Minimal read-only KiCad MCP backend.
Communicates via stdin/stdout JSON lines.
"""

import json
import os
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional

# pcbnew dumps noise to stdout on import. Redirect it to stderr so it doesn't
# pollute the JSON response channel before we send the ready signal.
_real_stdout = sys.stdout
sys.stdout = sys.stderr

import pcbnew  # type: ignore
from skip import Schematic  # type: ignore

sys.stdout = _real_stdout


NM_PER_MM = 1_000_000


def _round_mm(nm: int) -> float:
    return round(nm / NM_PER_MM, 3)


def _resolve_path(raw: str, ext: str) -> str:
    """Expand user/abs path and swap extension if needed."""
    p = os.path.abspath(os.path.expanduser(raw))
    base, current_ext = os.path.splitext(p)
    if current_ext in (".kicad_pro", ".kicad_pcb", ".kicad_sch") and current_ext != ext:
        p = base + ext
    return p


class KiCadReader:
    def __init__(self) -> None:
        self._board: Optional[pcbnew.BOARD] = None
        self._board_path: Optional[str] = None
        self._board_mtime: Optional[float] = None
        self._sch: Optional[Any] = None
        self._sch_path: Optional[str] = None
        self._sch_mtime: Optional[float] = None
        # Set by get_project_info; used as fallback when path is omitted.
        self._default_path: Optional[str] = None
        # Power net names parsed from the schematic (e.g. {"GND", "+3.3V"}).
        # Populated lazily from the .kicad_sch file.
        self._power_nets: Optional[set] = None

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    def _board_for(self, path: str) -> pcbnew.BOARD:
        p = _resolve_path(path, ".kicad_pcb")
        mtime = os.path.getmtime(p) if os.path.exists(p) else None
        if self._board_path != p or self._board_mtime != mtime:
            self._board = pcbnew.LoadBoard(p)
            self._board_path = p
            self._board_mtime = mtime
        return self._board  # type: ignore[return-value]

    def _sch_for(self, path: str) -> Any:
        p = _resolve_path(path, ".kicad_sch")
        mtime = os.path.getmtime(p) if os.path.exists(p) else None
        if self._sch_path != p or self._sch_mtime != mtime:
            self._sch = Schematic(p)
            self._sch_path = p
            self._sch_mtime = mtime
            self._power_nets = None  # invalidate cache on schematic change
        return self._sch

    def _require_path(self, params: Dict, key: str = "path") -> Optional[str]:
        v = params.get(key, "").strip()
        if v:
            return v
        # Fall back to the project path set by get_project_info.
        if self._default_path:
            return self._default_path
        return None

    def _get_power_nets(self) -> set:
        """Return the set of power net names from the schematic.

        Parses (lib_id "power:XXX") entries in the .kicad_sch file and caches
        the result. Returns an empty set if no schematic is available.
        """
        if self._power_nets is not None:
            return self._power_nets

        import re as _re
        sch_path: Optional[str] = None
        if self._sch_path:
            sch_path = self._sch_path
        elif self._default_path:
            sch_path = _resolve_path(self._default_path, ".kicad_sch")
            if not os.path.exists(sch_path):
                sch_path = None

        if not sch_path:
            self._power_nets = set()
            return self._power_nets

        _POWER_PSEUDO = {"PWR_FLAG"}
        names: set = set()
        try:
            with open(sch_path, encoding="utf-8") as fh:
                raw = fh.read()
            for m in _re.finditer(r'\(lib_id\s+"power:([^"]+)"', raw):
                name = m.group(1)
                if name not in _POWER_PSEUDO:
                    names.add(name)
        except Exception:
            pass

        self._power_nets = names
        return self._power_nets

    @staticmethod
    def _parse_sch_properties(sch_path: str) -> Dict[str, Dict[str, str]]:
        """Parse .kicad_sch instance symbols and return {ref: {prop: value}}.

        Reads directly from the file to bypass kicad-skip's unreliable
        property access (Footprint is often read from lib_symbols instead of
        the actual instance, returning the library default rather than the
        user-edited value).
        """
        import re as _re
        results: Dict[str, Dict[str, str]] = {}
        try:
            with open(sch_path, encoding="utf-8") as fh:
                content = fh.read()
        except Exception:
            return results

        _PROP_RE = _re.compile(r'\(property\s+"([^"]+)"\s+"([^"]*)"')
        search_from = 0
        while True:
            # Instance symbols start with (symbol (lib_id "...") ...
            # lib_symbols entries start with (symbol "name" ...) — skip those.
            m = _re.search(r'\(symbol\s+\(lib_id\s+"', content[search_from:])
            if not m:
                break
            block_start = search_from + m.start()

            # Find end of block by counting parentheses.
            depth = 0
            j = block_start
            block_end = -1
            while j < len(content):
                if content[j] == '(':
                    depth += 1
                elif content[j] == ')':
                    depth -= 1
                    if depth == 0:
                        block_end = j + 1
                        break
                j += 1
            if block_end == -1:
                break
            block = content[block_start:block_end]
            search_from = block_end

            ref_m = _re.search(r'\(property\s+"Reference"\s+"([^"]+)"', block)
            if not ref_m or ref_m.group(1).startswith("#"):
                continue
            sym_ref = ref_m.group(1)

            props: Dict[str, str] = {}
            for pm in _PROP_RE.finditer(block):
                name, val = pm.group(1), pm.group(2)
                if name not in props:
                    props[name] = val

            # Multi-unit components share a reference across several blocks.
            # First non-empty value wins for each property.
            if sym_ref not in results:
                results[sym_ref] = props
            else:
                for k, v in props.items():
                    if k not in results[sym_ref] or not results[sym_ref][k]:
                        results[sym_ref][k] = v

        return results

    @staticmethod
    def _parse_pcb_edge_cuts_bbox(pcb_path: str) -> Optional[tuple]:
        """Parse .kicad_pcb directly to compute the Edge.Cuts bounding box in mm.

        pcbnew.GetDrawings() / GetBoardEdgesBoundingBox() can return (0, 0) due
        to KiCad version differences in how the Python API populates board items.
        Reading the file directly avoids this.

        Returns (width_mm, height_mm) or None if no Edge.Cuts items are found.
        """
        import re as _re
        import math as _math

        try:
            with open(pcb_path, encoding="utf-8") as fh:
                content = fh.read()
        except Exception:
            return None

        # Capture item type so we can handle circles specially.
        _ITEM_RE = _re.compile(
            r'\((gr_line|gr_rect|gr_arc|gr_circle|gr_poly'
            r'|fp_line|fp_rect|fp_arc|fp_circle|fp_poly)\b'
        )
        # Coordinate keywords used in non-circle items.
        _COORD_RE = _re.compile(r'\((?:start|end|mid|xy)\s+([-\d.]+)\s+([-\d.]+)')

        min_x = min_y = _math.inf
        max_x = max_y = -_math.inf
        search_from = 0

        while True:
            m = _ITEM_RE.search(content, search_from)
            if not m:
                break
            block_start = m.start()
            item_type = m.group(1)

            depth = 0
            j = block_start
            block_end = -1
            while j < len(content):
                if content[j] == '(':
                    depth += 1
                elif content[j] == ')':
                    depth -= 1
                    if depth == 0:
                        block_end = j + 1
                        break
                j += 1
            if block_end == -1:
                break
            block = content[block_start:block_end]
            search_from = block_end

            if '(layer "Edge.Cuts")' not in block and '(layer Edge.Cuts)' not in block:
                continue

            if 'circle' in item_type:
                # Extract center + end, then use center ± radius for true bbox.
                cx_m = _re.search(r'\(center\s+([-\d.]+)\s+([-\d.]+)', block)
                ex_m = _re.search(r'\(end\s+([-\d.]+)\s+([-\d.]+)', block)
                if cx_m and ex_m:
                    cx, cy = float(cx_m.group(1)), float(cx_m.group(2))
                    ex, ey = float(ex_m.group(1)), float(ex_m.group(2))
                    r = _math.sqrt((cx - ex) ** 2 + (cy - ey) ** 2)
                    for px, py in ((cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)):
                        min_x = min(min_x, px); max_x = max(max_x, px)
                        min_y = min(min_y, py); max_y = max(max_y, py)
            else:
                for cm in _COORD_RE.finditer(block):
                    x, y = float(cm.group(1)), float(cm.group(2))
                    min_x = min(min_x, x); max_x = max(max_x, x)
                    min_y = min(min_y, y); max_y = max(max_y, y)

        if min_x == _math.inf:
            return None
        return (round(max_x - min_x, 3), round(max_y - min_y, 3))

    def _kicad_cli(self) -> Optional[str]:
        import shutil
        candidates = ["kicad-cli"]
        if sys.platform == "win32":
            for root in [
                os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "KiCad"),
                r"C:\Program Files\KiCad",
                r"C:\Program Files (x86)\KiCad",
            ]:
                if os.path.isdir(root):
                    try:
                        for d in sorted(os.listdir(root), reverse=True):
                            candidates.append(os.path.join(root, d, "bin", "kicad-cli.exe"))
                    except OSError:
                        pass
        for c in candidates:
            if shutil.which(c) or os.path.isfile(c):
                return c
        return None

    # ------------------------------------------------------------------ #
    # Tool handlers                                                        #
    # ------------------------------------------------------------------ #

    def get_project_info(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required (first call only — subsequent calls may omit path)"}

        path = os.path.abspath(os.path.expanduser(path))
        # Store as default so all subsequent tool calls can omit the path.
        self._default_path = path
        base = os.path.splitext(path)[0]
        name = os.path.basename(base)

        board_path = base + ".kicad_pcb"
        sch_path = base + ".kicad_sch"
        pro_path = base + ".kicad_pro"

        result: Dict[str, Any] = {
            "name": name,
            "directory": os.path.dirname(path),
            "files": {
                "project": os.path.basename(pro_path) if os.path.exists(pro_path) else None,
                "board": os.path.basename(board_path) if os.path.exists(board_path) else None,
                "schematic": os.path.basename(sch_path) if os.path.exists(sch_path) else None,
            },
        }

        if os.path.exists(sch_path):
            try:
                sch = self._sch_for(sch_path)
                sch_refs = [
                    sym.property.Reference.value
                    for sym in sch.symbol
                    if not sym.property.Reference.value.startswith("#")
                ]
                result["schematic_component_count"] = len(sch_refs)
            except Exception as e:
                result["schematic_load_error"] = str(e)

        if os.path.exists(board_path):
            try:
                board = self._board_for(board_path)
                board_count = len(list(board.GetFootprints()))
                result["board_component_count"] = board_count
                result["board_net_count"] = max(0, board.GetNetInfo().GetNetCount() - 1)
                if board_count == 0:
                    result["board_note"] = (
                        "No footprints on PCB yet — components exist in the schematic "
                        "but have not been pushed to the board."
                    )
            except Exception as e:
                result["board_load_error"] = str(e)

        return result

    def get_board_summary(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}
        try:
            board = self._board_for(path)
        except Exception as e:
            return {"error": f"Failed to load board: {e}"}

        # Try pcbnew API first (GetDrawings filtered by Edge_Cuts layer).
        # Falls back to direct .kicad_pcb file parse when the API returns (0, 0) —
        # a known issue in some KiCad Python binding versions.
        import math as _math
        _min_x = _min_y = _math.inf
        _max_x = _max_y = -_math.inf
        for _item in board.GetDrawings():
            if _item.GetLayer() == pcbnew.Edge_Cuts:
                _b = _item.GetBoundingBox()
                _min_x = min(_min_x, _b.GetLeft())
                _max_x = max(_max_x, _b.GetRight())
                _min_y = min(_min_y, _b.GetTop())
                _max_y = max(_max_y, _b.GetBottom())
        width_mm = _round_mm(int(_max_x - _min_x)) if _min_x != _math.inf else 0.0
        height_mm = _round_mm(int(_max_y - _min_y)) if _min_y != _math.inf else 0.0

        if width_mm == 0.0 and height_mm == 0.0:
            _direct = self._parse_pcb_edge_cuts_bbox(_resolve_path(path, ".kicad_pcb"))
            if _direct:
                width_mm, height_mm = _direct

        # KiCad 10: GetConnectivity().GetUnconnectedCount(aVisibileOnly)
        # KiCad 9 and earlier: board.GetUnconnectedCount()
        try:
            unrouted = board.GetConnectivity().GetUnconnectedCount(False)
        except (AttributeError, TypeError):
            try:
                unrouted = board.GetUnconnectedCount()
            except AttributeError:
                unrouted = None

        # Try exact polygon area; fall back to bounding-box area.
        area_mm2: Optional[float] = None
        try:
            outlines = pcbnew.SHAPE_POLY_SET()
            board.BuildBoardPolygonOutlines(outlines)
            if outlines.OutlineCount() > 0:
                area_mm2 = round(outlines.Area() / (NM_PER_MM ** 2), 2)
        except Exception:
            pass
        if area_mm2 is None and (width_mm > 0 or height_mm > 0):
            area_mm2 = round(width_mm * height_mm, 2)

        return {
            "file": os.path.basename(self._board_path or ""),
            "bounding_box": {
                "width": width_mm,
                "height": height_mm,
            },
            "area_mm2": area_mm2,
            "copper_layers": board.GetCopperLayerCount(),
            "component_count": len(list(board.GetFootprints())),
            "net_count": max(0, board.GetNetInfo().GetNetCount() - 1),
            "unrouted_connections": unrouted,
        }

    def get_schematic_summary(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}
        try:
            sch = self._sch_for(path)
        except Exception as e:
            return {"error": f"Failed to load schematic: {e}"}

        refs = []
        for sym in sch.symbol:
            try:
                ref = sym.property.Reference.value
                if not ref.startswith("#"):
                    refs.append(ref)
            except Exception:
                pass

        # Parse net labels directly from the .kicad_sch file.
        # kicad-skip's attribute access for labels is version-dependent and unreliable.
        #
        # Sources of net names in a schematic:
        #   (label "NET_NAME" ...)            — local net label
        #   (global_label "NET_NAME" ...)     — global net label
        #   (hierarchical_label "NET_NAME")   — hierarchical label
        #   (lib_id "power:GND")              — power symbol (GND, VCC, +3V3, ...)
        net_labels: set = set()
        import re
        sch_file = _resolve_path(path, ".kicad_sch")
        try:
            with open(sch_file, encoding="utf-8") as fh:
                raw = fh.read()
            for m in re.finditer(
                r'\((?:label|global_label|hierarchical_label)\s+"([^"]+)"', raw
            ):
                net_labels.add(m.group(1))
            # PWR_FLAG is a KiCad DRC helper, not a real net name — exclude it.
            _POWER_PSEUDO = {"PWR_FLAG"}
            for m in re.finditer(r'\(lib_id\s+"power:([^"]+)"', raw):
                name = m.group(1)
                if name not in _POWER_PSEUDO:
                    net_labels.add(name)
        except Exception:
            pass

        sorted_labels = sorted(net_labels)
        return {
            "file": os.path.basename(self._sch_path or ""),
            "component_count": len(refs),
            "net_labels": sorted_labels,
            "net_label_count": len(sorted_labels),
        }

    def list_components(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}

        # Prefer board; fall back to schematic when given a .kicad_sch
        ext = os.path.splitext(path)[1]
        use_sch = ext == ".kicad_sch"

        if use_sch:
            try:
                sch = self._sch_for(path)
            except Exception as e:
                return {"error": f"Failed to load schematic: {e}"}
            components = []
            for sym in sch.symbol:
                try:
                    ref = sym.property.Reference.value
                    val = sym.property.Value.value
                    if not ref.startswith("#"):
                        components.append({"ref": ref, "value": val})
                except Exception:
                    pass
        else:
            try:
                board = self._board_for(path)
            except Exception as e:
                return {"error": f"Failed to load board: {e}"}
            components = []
            for fp in board.GetFootprints():
                ref = fp.GetReference()
                if ref and not ref.startswith("#"):
                    components.append({"ref": ref, "value": fp.GetValue()})

        components.sort(key=lambda x: x["ref"])
        return {"components": components, "count": len(components)}

    def get_component_info(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required (or call get_project_info first to set a default)"}

        refs_list: list = params.get("refs") or []
        single_ref: str = params.get("ref", "").strip()
        include_unconnected = bool(params.get("include_unconnected", False))

        if refs_list:
            results = {}
            for r in refs_list:
                results[r] = self._get_one_component(path, str(r), include_unconnected)
            return {"components": results}

        if not single_ref:
            return {"error": "ref is required (e.g. 'R1') or pass refs=['U1','U2'] for multiple"}
        return self._get_one_component(path, single_ref, include_unconnected)

    def _get_one_component(self, path: str, ref: str, include_unconnected: bool) -> Dict:
        ext = os.path.splitext(_resolve_path(path, os.path.splitext(path)[1]))[1]
        if ext == ".kicad_sch":
            return self._component_info_from_sch(path, ref)
        return self._component_info_from_board(path, ref, include_unconnected)

    def _component_info_from_board(self, path: str, ref: str, include_unconnected: bool = True) -> Dict:
        try:
            board = self._board_for(path)
        except Exception as e:
            return {"error": f"Failed to load board: {e}"}

        # Build net → [{ref, pin}] index for connected_to lookup (exclude self).
        net_index: Dict[str, list] = {}
        for fp in board.GetFootprints():
            if fp.GetReference() == ref:
                continue
            for pad in fp.Pads():
                net = pad.GetNetname()
                if not net or net.startswith("unconnected-"):
                    continue
                net_index.setdefault(net, []).append(
                    {"ref": fp.GetReference(), "pin": pad.GetNumber()}
                )

        for fp in board.GetFootprints():
            if fp.GetReference() == ref:
                fpid = fp.GetFPID()
                pin_nets: Dict[str, Any] = {}
                for pad in fp.Pads():
                    net = pad.GetNetname()
                    if not net:
                        continue
                    if not include_unconnected and net.startswith("unconnected-"):
                        continue
                    pad_num = pad.GetNumber()
                    try:
                        pin_func = pad.GetPinFunction()
                    except AttributeError:
                        pin_func = None
                    if pin_func and pin_func.endswith(f"_{pad_num}"):
                        pin_func = pin_func[: -len(f"_{pad_num}")]

                    entry: Dict[str, Any] = {}
                    if pin_func and pin_func != pad_num:
                        entry["name"] = pin_func
                    entry["net"] = net
                    peers = net_index.get(net, [])
                    if peers:
                        # Power nets (GND, +3.3V, ...) are shared across many pads.
                        # Listing all peers for every power pin bloats the response.
                        # Detection priority:
                        #   1. Net name matches a power symbol from the schematic → suppress list
                        #   2. Auto-generated "Net-(RefDes-Pin)" → always a signal → show list
                        #   3. Fallback: suppress if > 7 peers (heuristic for schematics
                        #      where no .kicad_sch is available)
                        is_power = net in self._get_power_nets()
                        is_auto_net = net.startswith("Net-(")
                        if is_power or (not is_auto_net and len(peers) > 7):
                            entry["connected_count"] = len(peers)
                        else:
                            entry["connected_to"] = peers
                    pin_nets[pad_num] = entry

                return {
                    "ref": ref,
                    "value": fp.GetValue(),
                    "footprint": f"{fpid.GetLibNickname()}:{fpid.GetLibItemName()}",
                    "layer": board.GetLayerName(fp.GetLayer()),
                    "pin_nets": pin_nets,
                }

        return {"error": f"Component '{ref}' not found on board. Use list_components for valid refs."}

    def _component_info_from_sch(self, path: str, ref: str) -> Dict:
        try:
            sch = self._sch_for(path)
        except Exception as e:
            return {"error": f"Failed to load schematic: {e}"}

        # kicad-skip is used only to verify the symbol exists.
        # Properties are read directly from the file because kicad-skip
        # reads Footprint from lib_symbols (the embedded library snapshot)
        # rather than the instance, so it returns the library default instead
        # of the user-edited value.
        found = False
        for sym in sch.symbol:
            try:
                if sym.property.Reference.value == ref:
                    found = True
                    break
            except Exception:
                continue
        if not found:
            return {"error": f"Component '{ref}' not found in schematic. Use list_components for valid refs."}

        sch_file = _resolve_path(path, ".kicad_sch")
        all_props = self._parse_sch_properties(sch_file)
        props = all_props.get(ref, {})

        info: Dict[str, Any] = {"ref": ref}
        if "Value" in props:
            info["value"] = props["Value"]
        if props.get("Footprint"):
            info["footprint"] = props["Footprint"]
        if props.get("Datasheet"):
            info["datasheet"] = props["Datasheet"]

        skip_keys = {"Reference", "Value", "Footprint", "Datasheet"}
        extras = {k: v for k, v in props.items() if k not in skip_keys and v}
        if extras:
            info["properties"] = extras

        info["note"] = (
            "Schematic data only — pin-to-net connections require .kicad_pcb path."
        )
        return info

    def list_net_names(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}
        # include_unconnected defaults to False — auto-named nets like
        # "unconnected-(U1-PA0-Pad10)" are rarely useful for inspection.
        include_unconnected = bool(params.get("include_unconnected", False))
        try:
            board = self._board_for(path)
        except Exception as e:
            return {"error": f"Failed to load board: {e}"}

        net_info = board.GetNetInfo()
        names = []
        for i in range(net_info.GetNetCount()):
            name = net_info.GetNetItem(i).GetNetname()
            if not name:
                continue
            if not include_unconnected and name.startswith("unconnected-"):
                continue
            names.append(name)
        names.sort()
        return {"nets": names, "count": len(names)}

    def get_net_connections(self, params: Dict) -> Dict:
        path = self._require_path(params)
        net_name = params.get("net_name", "").strip()
        if not path:
            return {"error": "path is required"}
        if not net_name:
            return {"error": "net_name is required. Use list_net_names to see available nets."}
        try:
            board = self._board_for(path)
        except Exception as e:
            return {"error": f"Failed to load board: {e}"}

        connections = []
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if pad.GetNetname() == net_name:
                    connections.append({"ref": fp.GetReference(), "pin": pad.GetNumber()})

        if not connections:
            net_info = board.GetNetInfo()
            known = {net_info.GetNetItem(i).GetNetname() for i in range(net_info.GetNetCount())}
            if net_name not in known:
                return {"error": f"Net '{net_name}' not found. Use list_net_names for valid names."}

        connections.sort(key=lambda x: (x["ref"], x["pin"]))
        return {"net": net_name, "connections": connections, "count": len(connections)}

    def get_drc_results(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}

        board_path = _resolve_path(path, ".kicad_pcb")
        if not os.path.exists(board_path):
            return {"error": f"Board file not found: {board_path}"}

        cli = self._kicad_cli()
        if not cli:
            return {"error": "kicad-cli not found. Install KiCad 8.0+ and ensure it is on PATH."}

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            out = f.name
        try:
            subprocess.run(
                [cli, "pcb", "drc", "--format", "json", "--output", out, "--units", "mm", board_path],
                capture_output=True, text=True, timeout=120,
            )
            if not os.path.exists(out):
                return {"error": "DRC produced no output"}
            with open(out, encoding="utf-8") as f:
                data = json.load(f)
        except subprocess.TimeoutExpired:
            return {"error": "DRC timed out after 120 seconds"}
        except Exception as e:
            return {"error": str(e)}
        finally:
            try:
                os.unlink(out)
            except OSError:
                pass

        import re as _re
        # items[].description format: "Reference field of U1", "Pad 1 of R2", etc.
        _ref_pattern = _re.compile(r'\bof\s+([A-Z][A-Z0-9]*\d+)\b')

        # KiCad 8+ separates unconnected items from other DRC violations.
        # Older versions put everything in "violations".
        raw_violations = list(data.get("violations", [])) + list(data.get("unconnected_items", []))

        violations = []
        for v in raw_violations:
            # Skip violations the user has explicitly ignored in the GUI DRC dialog.
            if v.get("excluded", False):
                continue
            entry: Dict[str, Any] = {
                "severity": v.get("severity", "error"),
                "type": v.get("type", ""),
            }
            refs_found: list = []
            for item in v.get("items", []):
                desc = item.get("description", "")
                m = _ref_pattern.search(desc)
                if m:
                    r = m.group(1)
                    if r not in refs_found:
                        refs_found.append(r)
            if refs_found:
                entry["refs"] = refs_found
            violations.append(entry)
        return {
            "violations": violations,
            "error_count": sum(1 for v in violations if v["severity"] == "error"),
            "warning_count": sum(1 for v in violations if v["severity"] == "warning"),
        }

    def get_erc_results(self, params: Dict) -> Dict:
        path = self._require_path(params)
        if not path:
            return {"error": "path is required"}

        sch_path = _resolve_path(path, ".kicad_sch")
        if not os.path.exists(sch_path):
            return {"error": f"Schematic file not found: {sch_path}"}

        cli = self._kicad_cli()
        if not cli:
            return {"error": "kicad-cli not found. Install KiCad 8.0+ and ensure it is on PATH."}

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            out = f.name
        try:
            subprocess.run(
                [cli, "sch", "erc", "--format", "json", "--output", out, sch_path],
                capture_output=True, text=True, timeout=120,
            )
            if not os.path.exists(out):
                return {"error": "ERC produced no output"}
            with open(out, encoding="utf-8") as f:
                data = json.load(f)
        except subprocess.TimeoutExpired:
            return {"error": "ERC timed out after 120 seconds"}
        except Exception as e:
            return {"error": str(e)}
        finally:
            try:
                os.unlink(out)
            except OSError:
                pass

        import re as _re
        _ref_pattern = _re.compile(r'\bof\s+([A-Z][A-Z0-9]*\d+)\b')

        violations = []
        for v in data.get("violations", []):
            entry: Dict[str, Any] = {
                "severity": v.get("severity", "error"),
                "type": v.get("type", ""),
            }
            refs_found: list = []
            for item in v.get("items", []):
                desc = item.get("description", "")
                m = _ref_pattern.search(desc)
                if m:
                    r = m.group(1)
                    if r not in refs_found:
                        refs_found.append(r)
            if refs_found:
                entry["refs"] = refs_found
            violations.append(entry)
        return {
            "violations": violations,
            "error_count": sum(1 for v in violations if v["severity"] == "error"),
            "warning_count": sum(1 for v in violations if v["severity"] == "warning"),
        }

    def get_component_connections(self, params: Dict) -> Dict:
        path = self._require_path(params)
        ref = params.get("ref", "").strip()
        if not path:
            return {"error": "path is required"}
        if not ref:
            return {"error": "ref is required (e.g. 'U1')"}
        try:
            board = self._board_for(path)
        except Exception as e:
            return {"error": f"Failed to load board: {e}"}

        # Find target footprint
        target_fp = None
        for fp in board.GetFootprints():
            if fp.GetReference() == ref:
                target_fp = fp
                break
        if target_fp is None:
            return {"error": f"Component '{ref}' not found. Use list_components for valid refs."}

        # Build net → [pads] index (excluding self and unconnected)
        net_index: Dict[str, list] = {}
        for fp in board.GetFootprints():
            if fp.GetReference() == ref:
                continue
            for pad in fp.Pads():
                net = pad.GetNetname()
                if not net or net.startswith("unconnected-"):
                    continue
                net_index.setdefault(net, []).append(
                    {"ref": fp.GetReference(), "pin": pad.GetNumber()}
                )

        # Build connection list for target
        connections = []
        for pad in target_fp.Pads():
            net = pad.GetNetname()
            if not net or net.startswith("unconnected-"):
                continue
            pad_num = pad.GetNumber()
            try:
                pin_func = pad.GetPinFunction()
                if pin_func and pin_func.endswith(f"_{pad_num}"):
                    pin_func = pin_func[: -len(f"_{pad_num}")]
            except AttributeError:
                pin_func = None

            entry: Dict[str, Any] = {"pin": pad_num, "net": net}
            if pin_func and pin_func != pad_num:
                entry["pin_name"] = pin_func
            entry["connected_to"] = net_index.get(net, [])
            connections.append(entry)

        connections.sort(key=lambda x: x["pin"])
        return {"ref": ref, "connections": connections}


def main() -> None:
    reader = KiCadReader()

    handlers = {
        "get_project_info":      reader.get_project_info,
        "get_board_summary":     reader.get_board_summary,
        "get_schematic_summary": reader.get_schematic_summary,
        "list_components":       reader.list_components,
        "get_component_info":    reader.get_component_info,
        "list_net_names":        reader.list_net_names,
        "get_net_connections":   reader.get_net_connections,
        "get_drc_results":            reader.get_drc_results,
        "get_erc_results":            reader.get_erc_results,
        "get_component_connections":  reader.get_component_connections,
        "_warmup":               lambda _: {"success": True, "version": pcbnew.Version()},
    }

    # Signal that the process is ready to accept commands.
    _real_stdout.write(json.dumps({"type": "ready"}) + "\n")
    _real_stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue

        try:
            req = json.loads(raw)
        except json.JSONDecodeError as e:
            _real_stdout.write(json.dumps({"error": f"Invalid JSON: {e}"}) + "\n")
            _real_stdout.flush()
            continue

        command = req.get("command", "")
        params = req.get("params", {})

        fn = handlers.get(command)
        if fn is None:
            result = {"error": f"Unknown command: '{command}'"}
        else:
            try:
                result = fn(params)
            except Exception as e:
                result = {"error": str(e)}

        _real_stdout.write(json.dumps(result) + "\n")
        _real_stdout.flush()


if __name__ == "__main__":
    main()
