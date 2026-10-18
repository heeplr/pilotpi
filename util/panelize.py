#!/usr/bin/env python3
"""Create a two-design, V-scored JLCPCB PCBA panel with KiKit.

This script deliberately prints detailed placement/outline diagnostics.  It is
intended for two rectangular boards which must be joined side-by-side and
separated by straight V-cuts.

Run (inside the Python environment that provides KiCad's pcbnew and KiKit):
  python3 panelize_jlc.py board-a.kicad_pcb board-b.kicad_pcb panel.kicad_pcb

Inspect source outlines without generating an output panel:
  python3 panelize_jlc.py --diagnose-only board-a.kicad_pcb board-b.kicad_pcb

Coordinate convention:
- BOARD_A_X_MM / BOARD_A_Y_MM specify the desired top-left of A's actual
  Edge.Cuts outline in panel coordinates.
- BOARD_B_X_MM specifies the desired top-left of B's actual Edge.Cuts outline.
  None means exactly abut B against A (no intentional gap or overlap).
- BOARD_B_Y_MM specifies B's desired top edge; None means align it to A.

Important:
- Small numeric outline differences up to ALIGNMENT_TOLERANCE_MM are reported
  and treated as rounding noise. Larger differences fail with detailed data.
- This does not prove that a board has a truly rectangular outline. Inspect the
  Edge.Cuts item listing and the resulting Gerbers before ordering.
"""

import argparse
import sys
import traceback
from pathlib import Path

import pcbnew
from kikit import panelize
from kikit.common import (
    collectEdges,
    collectFootprints,
    collectItems,
    findBoardBoundingBox,
    findBoundingBox,
)
from kikit.defs import Layer

# KiKit has exposed expandRect from different modules across releases. In
# current upstream releases it is defined in kikit.panelize, while some older
# versions made it available from kikit.common. Support both locations.
try:
    from kikit.common import expandRect
except ImportError:
    try:
        from kikit.panelize import expandRect
    except ImportError as exc:
        raise ImportError(
            "Cannot import KiKit's expandRect helper from either "
            "kikit.common or kikit.panelize. Check that KiKit is installed in "
            "the same Python environment as KiCad's pcbnew module, and update "
            "KiKit if necessary."
        ) from exc


# ---------------------------------------------------------------------------
# Hardcoded placement configuration (all values in mm).
# These are intended as the actual top-left Edge.Cuts coordinates in the panel.
# ---------------------------------------------------------------------------
BOARD_A_X_MM = 10.0
BOARD_A_Y_MM = 10.0
BOARD_B_X_MM = None       # None = make B touch the right edge of A exactly
BOARD_B_Y_MM = 10.0       # None = align B's top edge to A's top edge

# Smallest difference treated as numerical outline noise (1 um by default).
# This is NOT a general PCB manufacturing tolerance.
ALIGNMENT_TOLERANCE_MM = 0.001

# JLCPCB Standard PCBA panel features.
RAIL_MM = 5.0
MIN_PANEL_DIM_MM = 70.0
FIDUCIAL_COPPER_MM = 1.0
FIDUCIAL_MASK_OPENING_MM = 2.0
FIDUCIAL_EDGE_OFFSET_MM = 3.85
TOOLING_HOLE_MM = 2.0
TOOLING_HOLE_FROM_LEFT_RIGHT_MM = 15.0
EDGE_CUT_STROKE_MM = 0.05
SOURCE_TOLERANCE_MM = 1.0

IU_PER_MM = 1_000_000  # KiCad internal units are nanometres.
ALIGNMENT_TOLERANCE_IU = int(round(ALIGNMENT_TOLERANCE_MM * IU_PER_MM))


class PanelizationError(RuntimeError):
    """An input-board or placement issue with a diagnostic message."""


def point_mm(x_mm, y_mm):
    return pcbnew.VECTOR2I(
        int(round(x_mm * IU_PER_MM)),
        int(round(y_mm * IU_PER_MM)),
    )


def point_iu(x_iu, y_iu):
    return pcbnew.VECTOR2I(int(round(x_iu)), int(round(y_iu)))


def mm(iu):
    return int(iu) / IU_PER_MM


def fmt_mm(iu, decimals=6):
    return f"{mm(iu):.{decimals}f} mm ({int(iu)} IU)"


def fmt_delta(iu):
    sign = "+" if iu > 0 else ""
    return f"{sign}{mm(iu):.6f} mm ({int(iu):+d} IU)"


def fmt_box(box):
    x, y = int(box.GetX()), int(box.GetY())
    w, h = int(box.GetWidth()), int(box.GetHeight())
    return (
        f"left={fmt_mm(x)}, top={fmt_mm(y)}, "
        f"right={fmt_mm(x + w)}, bottom={fmt_mm(y + h)}, "
        f"width={fmt_mm(w)}, height={fmt_mm(h)}"
    )


def panel_bounds(panel):
    """Return panel bounds as (min_x, min_y, max_x, max_y) in KiCad IU.

    KiKit versions have returned the Shapely box itself in some releases and
    its four-value bounds tuple in others. Both forms describe coordinates,
    not (x, y, width, height).
    """
    value = panel.panelBBox()
    if hasattr(value, "bounds"):
        value = value.bounds
    try:
        bounds = tuple(value)
    except TypeError as exc:
        raise PanelizationError(
            "Unexpected return value from KiKit Panel.panelBBox(): "
            f"{type(value).__name__}; expected a Shapely box or a 4-value bounds tuple."
        ) from exc
    if len(bounds) != 4:
        raise PanelizationError(
            "Unexpected return value from KiKit Panel.panelBBox(): "
            f"expected 4 bounds (min_x, min_y, max_x, max_y), got {bounds!r}."
        )
    return tuple(float(v) for v in bounds)


def info(message=""):
    print(message, flush=True)


def require(condition, message):
    if not condition:
        raise PanelizationError(message)


def edge_items_with_locations(board):
    """Yield all Edge.Cuts graphics, including graphics nested in footprints."""
    for idx, item in enumerate(board.GetDrawings()):
        if item.GetLayer() == Layer.Edge_Cuts:
            yield f"board drawing #{idx}", item
    for footprint in board.GetFootprints():
        ref = footprint.GetReference()
        for idx, item in enumerate(footprint.GraphicalItems()):
            if item.GetLayer() == Layer.Edge_Cuts:
                yield f"footprint {ref!r} graphic #{idx}", item


def safe_shape_name(item):
    try:
        # PCB_SHAPE.GetShape() generally returns a numeric KiCad shape enum.
        shape = item.GetShape()
        return f"shape={shape}"
    except Exception:
        return "shape=n/a"


def item_geometry_text(item):
    """Compact geometry detail for a drawing/footprint graphic, when available."""
    fields = [f"type={type(item).__name__}"]
    fields.append(safe_shape_name(item))
    try:
        fields.append(f"stroke={fmt_mm(item.GetWidth())}")
    except Exception:
        pass

    try:
        bbox = item.GetBoundingBox()
        fields.append(f"bbox[{fmt_box(bbox)}]")
    except Exception:
        pass

    # Lines, arcs and many PCB_SHAPE objects expose start/end coordinates.
    if all(hasattr(item, method) for method in ("GetStartX", "GetStartY", "GetEndX", "GetEndY")):
        try:
            fields.append(
                "start=(%s, %s) end=(%s, %s)" % (
                    fmt_mm(item.GetStartX()), fmt_mm(item.GetStartY()),
                    fmt_mm(item.GetEndX()), fmt_mm(item.GetEndY()),
                )
            )
        except Exception:
            pass
    return "; ".join(fields)


def source_outline_info(board, filename, label):
    """Reconstruct the Edge.Cuts bounding box KiKit uses as its source area.

    appendBoard() selects Edge.Cuts from board drawings and also strips
    Edge.Cuts graphics out of selected footprints. Computing both the default
    source area and the copied-outline bounds lets us compensate for any
    difference between those two boxes when setting the destination anchor.
    """
    source_area = findBoardBoundingBox(board)

    # Mirror the relevant part of KiKit appendBoard(): it expands the source
    # area by the component/outline tolerance, selects drawings/footprints, and
    # then builds the appended substrate from their Edge.Cuts graphics.
    all_edges = collectEdges(board, Layer.Edge_Cuts)
    max_edge_width = max((int(edge.GetWidth()) for edge in all_edges), default=0)
    enlarged = expandRect(
        source_area,
        int(round(SOURCE_TOLERANCE_MM * IU_PER_MM)) + max_edge_width,
    )
    selected_drawings = collectItems(board.GetDrawings(), enlarged)
    selected_footprints = collectFootprints(board.GetFootprints(), enlarged)
    copied_edges = [item for item in selected_drawings if panelize.isBoardEdge(item)]
    for footprint in selected_footprints:
        copied_edges.extend(
            item for item in footprint.GraphicalItems()
            if item.GetLayer() == Layer.Edge_Cuts
        )
    if not copied_edges:
        raise PanelizationError(
            f"{label}: KiKit would copy no Edge.Cuts geometry from {filename!s}. "
            "Check that the outline is on Edge.Cuts and is made of supported graphics."
        )
    copied_outline = findBoundingBox(copied_edges)

    return {
        "filename": str(filename),
        "label": label,
        "board": board,
        "source_area": source_area,
        "copied_outline": copied_outline,
        "copied_edge_count": len(copied_edges),
        "all_edge_items": list(edge_items_with_locations(board)),
        "thickness_iu": int(board.GetDesignSettings().GetBoardThickness()),
        "copper_layers": int(board.GetCopperLayerCount()),
    }


def print_source_report(data):
    board = data["board"]
    info(f"\n=== {data['label']}: source-board diagnostics ===")
    info(f"File: {data['filename']}")
    info(f"Copper layers: {data['copper_layers']}")
    info(f"Board thickness: {fmt_mm(data['thickness_iu'])}")
    info(f"Footprints: {len(board.GetFootprints())}")
    info(f"KiKit source-area box: {fmt_box(data['source_area'])}")
    info(f"Estimated copied Edge.Cuts box: {fmt_box(data['copied_outline'])}")
    dx = int(data["copied_outline"].GetX()) - int(data["source_area"].GetX())
    dy = int(data["copied_outline"].GetY()) - int(data["source_area"].GetY())
    dr = (
        int(data["copied_outline"].GetX()) + int(data["copied_outline"].GetWidth())
        - int(data["source_area"].GetX()) - int(data["source_area"].GetWidth())
    )
    db = (
        int(data["copied_outline"].GetY()) + int(data["copied_outline"].GetHeight())
        - int(data["source_area"].GetY()) - int(data["source_area"].GetHeight())
    )
    info(
        "Copied outline vs source-area offsets: "
        f"left={fmt_delta(dx)}, top={fmt_delta(dy)}, "
        f"right={fmt_delta(dr)}, bottom={fmt_delta(db)}"
    )
    info(f"Edge.Cuts items on source board: {len(data['all_edge_items'])}")
    for index, (location, item) in enumerate(data["all_edge_items"]):
        info(f"  [{index:02d}] {location}: {item_geometry_text(item)}")
    info("=== end source-board diagnostics ===")


def destination_anchor(target_x_iu, target_y_iu, data):
    """Convert a desired actual outline top-left into KiKit's source-area anchor."""
    source = data["source_area"]
    outline = data["copied_outline"]
    # appendBoard's translation is destination - sourceArea.topLeft. Compensate
    # if the selected/copied outline bounds differ from sourceArea's top-left.
    x = int(target_x_iu) - (int(outline.GetX()) - int(source.GetX()))
    y = int(target_y_iu) - (int(outline.GetY()) - int(source.GetY()))
    return point_iu(x, y)


def verify_returned_bbox(label, actual, target_x_iu, target_y_iu, expected_source):
    expected_w = int(expected_source.GetWidth())
    expected_h = int(expected_source.GetHeight())
    errors = {
        "left": int(actual.GetX()) - int(target_x_iu),
        "top": int(actual.GetY()) - int(target_y_iu),
        "width": int(actual.GetWidth()) - expected_w,
        "height": int(actual.GetHeight()) - expected_h,
    }
    info(f"{label} returned bounding box: {fmt_box(actual)}")
    info(
        f"{label} vs predicted: left Δ={fmt_delta(errors['left'])}; "
        f"top Δ={fmt_delta(errors['top'])}; "
        f"width Δ={fmt_delta(errors['width'])}; "
        f"height Δ={fmt_delta(errors['height'])}"
    )
    if any(abs(value) > ALIGNMENT_TOLERANCE_IU for value in errors.values()):
        raise PanelizationError(
            f"KiKit returned an unexpected bounding box for {label}. This means the "
            "source-outline estimate did not match the geometry actually copied. "
            "The detailed Edge.Cuts listing above should help identify unsupported, "
            "nested, or out-of-area Edge.Cuts graphics."
        )


def print_alignment_report(box_a, box_b, intended_x_b_iu, intended_y_b_iu):
    a_right = int(box_a.GetX()) + int(box_a.GetWidth())
    a_bottom = int(box_a.GetY()) + int(box_a.GetHeight())
    b_right = int(box_b.GetX()) + int(box_b.GetWidth())
    b_bottom = int(box_b.GetY()) + int(box_b.GetHeight())
    info("\n=== Placed-board alignment diagnostics ===")
    info(f"Board A placed outline: {fmt_box(box_a)}")
    info(f"Board B placed outline: {fmt_box(box_b)}")
    info(f"Required B left edge (A right edge): {fmt_mm(a_right)}")
    info(f"Requested B left edge: {fmt_mm(intended_x_b_iu)}")
    info(f"Actual B left edge: {fmt_mm(int(box_b.GetX()))}")
    info(f"Actual horizontal gap/overlap B.left - A.right: {fmt_delta(int(box_b.GetX()) - a_right)}")
    info(f"Required common top edge: {fmt_mm(int(box_a.GetY()))}")
    info(f"Requested B top edge: {fmt_mm(intended_y_b_iu)}")
    info(f"Actual top-edge delta B.top - A.top: {fmt_delta(int(box_b.GetY()) - int(box_a.GetY()))}")
    info(f"Board A height: {fmt_mm(int(box_a.GetHeight()))}")
    info(f"Board B height: {fmt_mm(int(box_b.GetHeight()))}")
    info(f"Height delta B - A: {fmt_delta(int(box_b.GetHeight()) - int(box_a.GetHeight()))}")
    info(f"Bottom-edge delta B.bottom - A.bottom: {fmt_delta(b_bottom - a_bottom)}")
    info(f"Board B right edge: {fmt_mm(b_right)}")
    info("=== end placed-board alignment diagnostics ===\n")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Build a detailed, customer-panelized V-cut KiCad board for JLCPCB."
    )
    parser.add_argument(
        "--diagnose-only", action="store_true",
        help="print source outline diagnostics and preflight compatibility; do not create output",
    )
    parser.add_argument(
        "--traceback", action="store_true",
        help="also print a Python traceback if the script fails",
    )
    parser.add_argument("board_a", help="first source .kicad_pcb")
    parser.add_argument("board_b", help="second source .kicad_pcb")
    parser.add_argument(
        "output", nargs="?", help="output panel .kicad_pcb (not needed with --diagnose-only)"
    )
    args = parser.parse_args(argv)
    if args.diagnose_only and args.output:
        parser.error("Do not supply an output file together with --diagnose-only")
    if not args.diagnose_only and not args.output:
        parser.error("output .kicad_pcb is required unless --diagnose-only is used")
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    board_a_path = Path(args.board_a)
    board_b_path = Path(args.board_b)
    output_path = Path(args.output) if args.output else None

    for path in (board_a_path, board_b_path):
        if not path.is_file():
            raise FileNotFoundError(path)
    if output_path and output_path.suffix != ".kicad_pcb":
        raise PanelizationError("Output filename must end in .kicad_pcb")

    info("\nKiKit / KiCad panelization diagnostic run")
    info(f"KiCad internal units: 1 IU = 1 nm; {IU_PER_MM} IU per mm")
    info(f"Alignment tolerance: {ALIGNMENT_TOLERANCE_MM:.6f} mm ({ALIGNMENT_TOLERANCE_IU} IU)")
    info(f"Board A configured target outline top-left: ({BOARD_A_X_MM:.6f}, {BOARD_A_Y_MM:.6f}) mm")
    info(f"Board B configured X: {BOARD_B_X_MM!r}; Y: {BOARD_B_Y_MM!r} mm")
    info(f"Source component/outline copy tolerance: {SOURCE_TOLERANCE_MM:.3f} mm")

    source_a = pcbnew.LoadBoard(str(board_a_path))
    source_b = pcbnew.LoadBoard(str(board_b_path))
    data_a = source_outline_info(source_a, board_a_path, "BOARD A")
    data_b = source_outline_info(source_b, board_b_path, "BOARD B")
    print_source_report(data_a)
    print_source_report(data_b)

    info("\n=== Source compatibility / geometry preflight ===")
    if data_a["copper_layers"] != data_b["copper_layers"]:
        raise PanelizationError(
            "Copper-layer count differs: "
            f"A={data_a['copper_layers']}, B={data_b['copper_layers']}. "
            "A single PCB panel needs a common copper stackup."
        )
    thickness_delta = data_b["thickness_iu"] - data_a["thickness_iu"]
    if abs(thickness_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Board thickness differs: "
            f"A={fmt_mm(data_a['thickness_iu'])}, B={fmt_mm(data_b['thickness_iu'])}, "
            f"delta={fmt_delta(thickness_delta)}. A single panel must use one thickness."
        )

    outline_a = data_a["copied_outline"]
    outline_b = data_b["copied_outline"]
    height_delta = int(outline_b.GetHeight()) - int(outline_a.GetHeight())
    info(f"BOARD A outline dimensions: {fmt_mm(outline_a.GetWidth())} x {fmt_mm(outline_a.GetHeight())}")
    info(f"BOARD B outline dimensions: {fmt_mm(outline_b.GetWidth())} x {fmt_mm(outline_b.GetHeight())}")
    info(f"Source outline height delta B - A: {fmt_delta(height_delta)}")
    info(f"Source outline width delta B - A: {fmt_delta(int(outline_b.GetWidth()) - int(outline_a.GetWidth()))}")

    if abs(height_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "The actual Edge.Cuts bounding-box heights differ by more than the "
            f"{ALIGNMENT_TOLERANCE_MM:.6f} mm alignment tolerance, so no coordinate "
            "choice can make a single straight full-panel top/bottom V-cut align "
            "with both boards. This is a source-outline dimension problem, not an X/Y "
            "placement problem. See each board's copied Edge.Cuts box and item list "
            "above; adjust the source outlines to the same height, then rerun.\n"
            f"A: {fmt_box(outline_a)}\nB: {fmt_box(outline_b)}"
        )
    if height_delta:
        info(
            "WARNING: source outline heights differ slightly but remain inside the "
            f"{ALIGNMENT_TOLERANCE_MM:.6f} mm numeric tolerance. Confirm the rendered "
            "Edge.Cuts Gerber visually before ordering."
        )
    info("Copper-layer count and thickness checks passed.")
    info("=== end source compatibility / geometry preflight ===\n")

    if args.diagnose_only:
        info("Diagnostic-only run complete; no panel file was created.")
        return 0

    # Desired positions refer to actual copied Edge.Cuts bounding boxes. Compensate
    # for any offset between each source area's top-left and its copied-outline top-left.
    target_a_x = int(round(BOARD_A_X_MM * IU_PER_MM))
    target_a_y = int(round(BOARD_A_Y_MM * IU_PER_MM))
    dest_a = destination_anchor(target_a_x, target_a_y, data_a)
    info(f"BOARD A desired actual outline top-left: ({fmt_mm(target_a_x)}, {fmt_mm(target_a_y)})")
    info(f"BOARD A KiKit source-area destination anchor: ({fmt_mm(dest_a[0])}, {fmt_mm(dest_a[1])})")

    panel = panelize.Panel(str(output_path))
    panel.inheritDesignSettings(source_a)
    panel.inheritCopperLayers(source_a)
    panel.inheritPageSize(source_a)
    panel.inheritProperties(source_a)
    panel.inheritTitleBlock(source_a)

    append_options = dict(
        tolerance=int(round(SOURCE_TOLERANCE_MM * IU_PER_MM)),
        inheritDrc=False,
        refRenamer=lambda n, original: f"B{n}_{original}",
        bakeRef=True,
    )

    bbox_a = panel.appendBoard(
        str(board_a_path),
        dest_a,
        sourceArea=data_a["source_area"],
        origin=panelize.Origin.TopLeft,
        **append_options,
    )
    verify_returned_bbox("BOARD A", bbox_a, target_a_x, target_a_y, outline_a)

    a_right = int(bbox_a.GetX()) + int(bbox_a.GetWidth())
    a_top = int(bbox_a.GetY())
    if BOARD_B_X_MM is None:
        target_b_x = a_right
        info(f"BOARD B X auto-placement: A.right = {fmt_mm(a_right)}")
    else:
        requested_b_x = int(round(BOARD_B_X_MM * IU_PER_MM))
        x_mismatch = requested_b_x - a_right
        info(f"BOARD B requested X: {fmt_mm(requested_b_x)}")
        info(f"BOARD A right edge: {fmt_mm(a_right)}")
        info(f"BOARD B requested X minus A right edge: {fmt_delta(x_mismatch)}")
        if abs(x_mismatch) > ALIGNMENT_TOLERANCE_IU:
            raise PanelizationError(
                "BOARD_B_X_MM does not place B flush against A.\n"
                f"  BOARD_B_X_MM requested: {fmt_mm(requested_b_x)}\n"
                f"  Required exact value (A right edge): {fmt_mm(a_right)}\n"
                f"  Difference requested - required: {fmt_delta(x_mismatch)}\n"
                "Use BOARD_B_X_MM = None for auto-placement, or set it to the required value."
            )
        target_b_x = a_right
        if x_mismatch:
            info(
                "NOTICE: explicit BOARD_B_X_MM differs only by less than the numeric "
                f"tolerance; snapping B to A.right ({fmt_mm(target_b_x)})."
            )

    if BOARD_B_Y_MM is None:
        target_b_y = a_top
        info(f"BOARD B Y auto-alignment: A.top = {fmt_mm(a_top)}")
    else:
        requested_b_y = int(round(BOARD_B_Y_MM * IU_PER_MM))
        y_mismatch = requested_b_y - a_top
        info(f"BOARD B requested Y: {fmt_mm(requested_b_y)}")
        info(f"BOARD A top edge: {fmt_mm(a_top)}")
        info(f"BOARD B requested Y minus A top edge: {fmt_delta(y_mismatch)}")
        if abs(y_mismatch) > ALIGNMENT_TOLERANCE_IU:
            raise PanelizationError(
                "BOARD_B_Y_MM does not align B's top edge with A's top edge.\n"
                f"  BOARD_B_Y_MM requested: {fmt_mm(requested_b_y)}\n"
                f"  Required aligned value (A top edge): {fmt_mm(a_top)}\n"
                f"  Difference requested - required: {fmt_delta(y_mismatch)}\n"
                "Use BOARD_B_Y_MM = None for auto-alignment, or set it to the required value."
            )
        target_b_y = a_top
        if y_mismatch:
            info(
                "NOTICE: explicit BOARD_B_Y_MM differs only by less than the numeric "
                f"tolerance; snapping B to A.top ({fmt_mm(target_b_y)})."
            )

    dest_b = destination_anchor(target_b_x, target_b_y, data_b)
    info(f"BOARD B desired actual outline top-left: ({fmt_mm(target_b_x)}, {fmt_mm(target_b_y)})")
    info(f"BOARD B KiKit source-area destination anchor: ({fmt_mm(dest_b[0])}, {fmt_mm(dest_b[1])})")

    bbox_b = panel.appendBoard(
        str(board_b_path),
        dest_b,
        sourceArea=data_b["source_area"],
        origin=panelize.Origin.TopLeft,
        **append_options,
    )
    verify_returned_bbox("BOARD B", bbox_b, target_b_x, target_b_y, outline_b)
    print_alignment_report(bbox_a, bbox_b, target_b_x, target_b_y)

    # Confirm the two physical board outlines touch and their top edges align.
    actual_gap = int(bbox_b.GetX()) - (int(bbox_a.GetX()) + int(bbox_a.GetWidth()))
    top_delta = int(bbox_b.GetY()) - int(bbox_a.GetY())
    placed_height_delta = int(bbox_b.GetHeight()) - int(bbox_a.GetHeight())
    if abs(actual_gap) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement gap/overlap exceeds tolerance: "
            f"B.left - A.right = {fmt_delta(actual_gap)}. See alignment report above."
        )
    if abs(top_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement top edges are not aligned: "
            f"B.top - A.top = {fmt_delta(top_delta)}. See alignment report above."
        )
    if abs(placed_height_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement outline heights differ: "
            f"B.height - A.height = {fmt_delta(placed_height_delta)}. "
            "Changing X/Y coordinates cannot fix an outline-height mismatch."
        )

    # Use the actual combined board bounds. Sub-micron source-outline differences
    # within tolerance are described in diagnostics; cut lines span both outlines.
    left_x = min(int(bbox_a.GetX()), int(bbox_b.GetX()))
    right_x = max(
        int(bbox_a.GetX()) + int(bbox_a.GetWidth()),
        int(bbox_b.GetX()) + int(bbox_b.GetWidth()),
    )
    top_y = min(int(bbox_a.GetY()), int(bbox_b.GetY()))
    bottom_y = max(
        int(bbox_a.GetY()) + int(bbox_a.GetHeight()),
        int(bbox_b.GetY()) + int(bbox_b.GetHeight()),
    )
    center_y = (top_y + bottom_y) // 2
    shared_vcut_x = int(bbox_a.GetX()) + int(bbox_a.GetWidth())

    info("\n=== Panel construction ===")
    info(f"Shared vertical V-cut: X={fmt_mm(shared_vcut_x)}")
    info(f"Board-area bounds: left={fmt_mm(left_x)}, right={fmt_mm(right_x)}, top={fmt_mm(top_y)}, bottom={fmt_mm(bottom_y)}")

    # Add process rails. KiKit extends the rails when necessary to meet minHeight
    # and minWidth. These are still assumptions to verify against the final quote.
    panel.makeRailsTb(
        int(round(RAIL_MM * IU_PER_MM)),
        minHeight=int(round(MIN_PANEL_DIM_MM * IU_PER_MM)),
    )
    panel.makeRailsLr(
        int(round(RAIL_MM * IU_PER_MM)),
        minWidth=int(round(MIN_PANEL_DIM_MM * IU_PER_MM)),
    )

    # V-cut lines are intentionally on Edge.Cuts for the customer-panel Gerber.
    # Do NOT put the explanatory text on Edge.Cuts: that would add text strokes to
    # the fabrication outline Gerber and may be interpreted as unwanted cut geometry.
    panel.vCutSettings.layer = Layer.Edge_Cuts
    panel.vCutSettings.lineWidth = int(round(EDGE_CUT_STROKE_MM * IU_PER_MM))
    panel.vCutSettings.endProlongation = 0
    panel.vCutSettings.textProlongation = 0
    panel.vCutSettings.textTemplate = ""
    panel.vCutSettings.textOffset = 0

    # Vertical V-cuts at the two outside board edges and the shared board edge;
    # horizontal V-cuts along the top and bottom edge of the board area. KiKit
    # extends these cuts to the full outer panel bounding box, including rails.
    for x_iu in (left_x, shared_vcut_x, right_x):
        panel.addVCutV(int(x_iu))
    for y_iu in (top_y, bottom_y):
        panel.addVCutH(int(y_iu))

    # Put human-readable score labels on F.SilkS, never Edge.Cuts.
    min_x, min_y, max_x, max_y = panel_bounds(panel)
    min_x, min_y, max_x, max_y = map(lambda v: int(round(v)), (min_x, min_y, max_x, max_y))
    left_rail_x = (min_x + left_x) // 2
    right_rail_x = (right_x + max_x) // 2
    top_rail_y = (min_y + top_y) // 2
    bottom_rail_y = (bottom_y + max_y) // 2
    label_size = int(round(0.8 * IU_PER_MM))
    label_thickness = int(round(0.12 * IU_PER_MM))
    label_layer = Layer.F_SilkS

    panel.addText(
        "V-CUT", point_iu(left_rail_x, center_y),
        orientation=pcbnew.EDA_ANGLE(90, pcbnew.DEGREES_T),
        width=label_size, height=label_size, thickness=label_thickness,
        layer=label_layer,
    )
    panel.addText(
        "V-CUT", point_iu(right_rail_x, center_y),
        orientation=pcbnew.EDA_ANGLE(90, pcbnew.DEGREES_T),
        width=label_size, height=label_size, thickness=label_thickness,
        layer=label_layer,
    )
    divider_label_x = shared_vcut_x - int(round(4.0 * IU_PER_MM))
    if divider_label_x < left_x + int(round(5.0 * IU_PER_MM)):
        divider_label_x = shared_vcut_x + int(round(4.0 * IU_PER_MM))
    panel.addText(
        "V-CUT", point_iu(divider_label_x, top_rail_y),
        width=label_size, height=label_size, thickness=label_thickness,
        layer=label_layer,
    )
    panel.addText(
        "V-CUT", point_iu((left_x + shared_vcut_x) // 2, top_rail_y),
        width=label_size, height=label_size, thickness=label_thickness,
        layer=label_layer,
    )
    panel.addText(
        "V-CUT", point_iu((shared_vcut_x + right_x) // 2, bottom_rail_y),
        width=label_size, height=label_size, thickness=label_thickness,
        layer=label_layer,
    )

    # Three global fiducials and two NPTH tooling holes.
    panel.addCornerFiducials(
        3,
        int(round(FIDUCIAL_EDGE_OFFSET_MM * IU_PER_MM)),
        int(round(FIDUCIAL_EDGE_OFFSET_MM * IU_PER_MM)),
        int(round(FIDUCIAL_COPPER_MM * IU_PER_MM)),
        int(round(FIDUCIAL_MASK_OPENING_MM * IU_PER_MM)),
        paste=False,
    )
    rail_y = min_y + int(round((RAIL_MM / 2) * IU_PER_MM))
    for x_iu in (
        min_x + int(round(TOOLING_HOLE_FROM_LEFT_RIGHT_MM * IU_PER_MM)),
        max_x - int(round(TOOLING_HOLE_FROM_LEFT_RIGHT_MM * IU_PER_MM)),
    ):
        panel.addNPTHole(point_iu(x_iu, rail_y), int(round(TOOLING_HOLE_MM * IU_PER_MM)))

    panel.save()

    final_min_x, final_min_y, final_max_x, final_max_y = panel_bounds(panel)
    final_width = int(round(final_max_x - final_min_x))
    final_height = int(round(final_max_y - final_min_y))
    info("\n=== Panel generated successfully ===")
    info(f"Output: {output_path}")
    info(f"Final panel bounds: X={fmt_mm(int(round(final_min_x)))}..{fmt_mm(int(round(final_max_x)))}, "
         f"Y={fmt_mm(int(round(final_min_y)))}..{fmt_mm(int(round(final_max_y)))}")
    info(f"Final panel dimensions: {mm(final_width):.3f} x {mm(final_height):.3f} mm")
    info(f"Edge.Cuts V-cut centerlines: vertical X={[round(mm(x), 6) for x in (left_x, shared_vcut_x, right_x)]} mm; "
         f"horizontal Y={[round(mm(y), 6) for y in (top_y, bottom_y)]} mm")
    info("Next: open the panel in KiCad, inspect Edge.Cuts and F.SilkS, refill zones if needed, run DRC, and inspect Gerber/drill outputs.")
    info("Check JLCPCB panel/PCBA requirements and quote before ordering; this file is not a guarantee of manufacturability.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr, flush=True)
        if "--traceback" in sys.argv:
            traceback.print_exc()
        sys.exit(1)
