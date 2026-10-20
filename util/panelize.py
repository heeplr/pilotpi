#!/usr/bin/env python3
"""Create a two-design, V-scored PCBA panel with KiKit.

This script deliberately prints detailed placement/outline diagnostics. It
places two boards side-by-side with a zero-gap shared V-cut. With RAIL_MM != 0,
KiKit unions the outlines with assembly rails; with RAIL_MM == 0, it uses only
the board union and adds just the shared vertical V-cut. Curved corner-relief
cutouts and internal routed slots remain as Edge.Cuts contours, and V-cut
centerlines are placed on User.1. The panel is saved with arc reconstruction
enabled so routed radii are not left as faceted polylines.

Run (inside the Python environment that provides KiCad's pcbnew and KiKit):
  python3 panelize.py board-a.kicad_pcb board-b.kicad_pcb panel.kicad_pcb

Inspect source outlines without generating an output panel:
  python3 panelize.py --diagnose-only board-a.kicad_pcb board-b.kicad_pcb

Coordinate convention:
- BOARD_A_X_MM / BOARD_A_Y_MM specify the desired coordinates of A's long
  straight left/top Edge.Cuts references in panel coordinates.
- BOARD_B_X_MM specifies B's left straight-edge coordinate; None means align
  that edge exactly with A's right straight edge (no intentional gap/overlap).
- BOARD_B_Y_MM specifies B's top straight-edge coordinate; None means align it
  exactly with A's top straight edge.

Important:
- Small numeric outline differences up to ALIGNMENT_TOLERANCE_MM are reported
  and treated as rounding noise. Larger differences fail with detailed data.
- Inspect the resulting Edge.Cuts topology and exported Gerbers before ordering
"""

import argparse
import sys
import traceback
from pathlib import Path

from shapely.geometry import Point as shapely_point
from shapely.geometry import box as shapely_box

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
# X/Y refer to the long, straight left/top outline reference edges, not the
# bounding box of rounded corners. This avoids sub-micron bbox noise causing
# duplicate near-coincident Edge.Cuts at the shared seam.
# ---------------------------------------------------------------------------
BOARD_A_X_MM = 10.0
BOARD_A_Y_MM = 10.0
BOARD_B_X_MM = None       # None = align B's left straight edge to A's right edge
BOARD_B_Y_MM = 10.0       # None = align B's top straight edge to A's top edge

# Smallest difference treated as numerical outline noise (1 um by default).
# This is NOT a general PCB manufacturing tolerance.
ALIGNMENT_TOLERANCE_MM = 0.001

# Set RAIL_MM = 0.0 to omit the rail
# frame and rail-only fiducials/tooling holes, retaining only the shared V-cut.
RAIL_MM = 0.0
# Rails meet the long straight board edges exactly. Placement is snapped to
# those actual line segments (not rounded-arc bbox extrema), so no artificial
# overlap into the original corner arcs is needed.
RAIL_OVERLAP_MM = 0.0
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


def bounds_tuple(value, source_name):
    """Normalize a Shapely geometry or KiKit bounds tuple to four coordinates.

    KiKit API return types have varied between releases. Both supported forms
    are (min_x, min_y, max_x, max_y), expressed in KiCad internal units (IU),
    rather than (x, y, width, height).
    """
    if hasattr(value, "bounds"):
        value = value.bounds
    try:
        bounds = tuple(value)
    except (TypeError, ValueError) as exc:
        raise PanelizationError(
            f"Unexpected return value from {source_name}: {type(value).__name__}; "
            "expected a Shapely geometry or a 4-value bounds tuple."
        ) from exc
    if len(bounds) != 4:
        raise PanelizationError(
            f"Unexpected return value from {source_name}: expected 4 coordinates "
            f"(min_x, min_y, max_x, max_y), got {bounds!r}."
        )
    try:
        bounds = tuple(float(v) for v in bounds)
    except (TypeError, ValueError) as exc:
        raise PanelizationError(
            f"Non-numeric coordinates returned by {source_name}: {bounds!r}."
        ) from exc
    min_x, min_y, max_x, max_y = bounds
    if not (min_x < max_x and min_y < max_y):
        raise PanelizationError(
            f"Invalid bounds returned by {source_name}: {bounds!r}."
        )
    return bounds


def panel_bounds(panel):
    """Return panel bounds as (min_x, min_y, max_x, max_y) in KiCad IU."""
    return bounds_tuple(panel.panelBBox(), "KiKit Panel.panelBBox()")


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


def find_straight_outline_references(edges, label):
    """Return long axis-aligned outer-edge references from the source outline.

    The provided boards have long straight left/right and top/bottom edges,
    with rounded corners whose computed bounding extrema differ very slightly
    from the straight-edge coordinates. Select the longest axis-aligned
    segments so V-cut centerlines and adjacent-board placement use the real
    straight edges, not arc bounding-box noise.
    """
    vertical = []
    horizontal = []
    for item in edges:
        try:
            x1 = int(item.GetStartX())
            y1 = int(item.GetStartY())
            x2 = int(item.GetEndX())
            y2 = int(item.GetEndY())
        except Exception:
            continue
        if x1 == x2 and y1 != y2:
            vertical.append((abs(y2 - y1), x1, min(y1, y2), max(y1, y2)))
        elif y1 == y2 and x1 != x2:
            horizontal.append((abs(x2 - x1), y1, min(x1, x2), max(x1, x2)))

    if not vertical or not horizontal:
        raise PanelizationError(
            f"{label}: cannot identify long straight vertical and horizontal "
            "Edge.Cuts segments. This panel script requires axis-aligned "
            "straight V-cut edges with rounded corners represented separately."
        )

    max_vertical_length = max(item[0] for item in vertical)
    max_horizontal_length = max(item[0] for item in horizontal)
    # Only candidates within 1 IU of the longest segment are treated as outer
    # sides. This excludes shorter capsule-slot segments and text/decoration.
    vertical_outer = [v for v in vertical if max_vertical_length - v[0] <= 1]
    horizontal_outer = [h for h in horizontal if max_horizontal_length - h[0] <= 1]
    result = {
        "left_x": min(v[1] for v in vertical_outer),
        "right_x": max(v[1] for v in vertical_outer),
        "top_y": min(h[1] for h in horizontal_outer),
        "bottom_y": max(h[1] for h in horizontal_outer),
        "vertical_length": max_vertical_length,
        "horizontal_length": max_horizontal_length,
    }
    if result["left_x"] >= result["right_x"] or result["top_y"] >= result["bottom_y"]:
        raise PanelizationError(f"{label}: invalid straight-edge references: {result!r}")
    return result


def destination_anchor(target_left_x_iu, target_top_y_iu, data):
    """Return KiKit's source-area anchor for target straight-edge coordinates."""
    source = data["source_area"]
    refs = data["straight_refs"]
    # appendBoard translates source geometry by destination - sourceArea.topLeft.
    return point_iu(
        int(target_left_x_iu) - (int(refs["left_x"]) - int(source.GetX())),
        int(target_top_y_iu) - (int(refs["top_y"]) - int(source.GetY())),
    )


def predicted_outline_bbox_origin(target_left_x_iu, target_top_y_iu, data):
    """Predict placed copied-outline bbox origin from placed straight references."""
    outline = data["copied_outline"]
    refs = data["straight_refs"]
    return (
        int(target_left_x_iu) + int(outline.GetX()) - int(refs["left_x"]),
        int(target_top_y_iu) + int(outline.GetY()) - int(refs["top_y"]),
    )


def placed_straight_references(target_left_x_iu, target_top_y_iu, data):
    """Map a source board's outer straight references to panel coordinates."""
    refs = data["straight_refs"]
    return {
        "left_x": int(target_left_x_iu),
        "right_x": int(target_left_x_iu) + int(refs["right_x"]) - int(refs["left_x"]),
        "top_y": int(target_top_y_iu),
        "bottom_y": int(target_top_y_iu) + int(refs["bottom_y"]) - int(refs["top_y"]),
    }


def print_straight_alignment_report(refs_a, refs_b):
    info("\n=== Placed-board straight-edge alignment diagnostics ===")
    info(f"Board A straight references: left X={fmt_mm(refs_a['left_x'])}, right X={fmt_mm(refs_a['right_x'])}, top Y={fmt_mm(refs_a['top_y'])}, bottom Y={fmt_mm(refs_a['bottom_y'])}")
    info(f"Board B straight references: left X={fmt_mm(refs_b['left_x'])}, right X={fmt_mm(refs_b['right_x'])}, top Y={fmt_mm(refs_b['top_y'])}, bottom Y={fmt_mm(refs_b['bottom_y'])}")
    info(f"Shared-edge X difference B.left - A.right: {fmt_delta(refs_b['left_x'] - refs_a['right_x'])}")
    info(f"Top-edge Y difference B.top - A.top: {fmt_delta(refs_b['top_y'] - refs_a['top_y'])}")
    info(f"Bottom-edge Y difference B.bottom - A.bottom: {fmt_delta(refs_b['bottom_y'] - refs_a['bottom_y'])}")
    info("=== end straight-edge alignment diagnostics ===\n")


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

    # V-cut placement must follow the actual long straight board edges rather
    # than the extrema of rounded arcs. The latter can differ from their nominal
    # tangent bounds by fractions of a micrometre, enough to leave a second
    # nearly coincident Edge.Cuts line at a shared seam.
    straight_refs = find_straight_outline_references(copied_edges, label)

    return {
        "filename": str(filename),
        "label": label,
        "board": board,
        "source_area": source_area,
        "copied_outline": copied_outline,
        "copied_edges": copied_edges,
        "straight_refs": straight_refs,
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
    refs = data["straight_refs"]
    info("Long straight Edge.Cuts references: "
         f"left X={fmt_mm(refs['left_x'])}, right X={fmt_mm(refs['right_x'])}, "
         f"top Y={fmt_mm(refs['top_y'])}, bottom Y={fmt_mm(refs['bottom_y'])}")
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



def preserve_original_silkscreen_reference_labels(board):
    """Keep BOM-unique footprint refs but print their original refs on silk.

    KiKit's refRenamer prefixes actual footprint references (e.g. B0_R1 and
    B1_R1), which keeps the combined panel's BOM/placement identifiers unique.
    KiCad does not provide a separate display string for a footprint's reference
    field, so for a visible reference field on F.SilkS or B.SilkS we hide that
    field and create an ordinary board-level PCB_TEXT at the same position with
    the unprefixed label. SetAttributes() copies the source text formatting and
    position; setting the layer explicitly keeps it on the same silkscreen side.

    Hidden fields and fields on non-silkscreen layers are left alone.
    """
    silk_layers = {Layer.F_SilkS, Layer.B_SilkS}
    replacements = []

    for footprint in list(board.GetFootprints()):
        actual_reference = str(footprint.GetReference())
        if actual_reference.startswith("B0_") or actual_reference.startswith("B1_"):
            displayed_reference = actual_reference[3:]
        else:
            # Leave panel-generated footprints and any unrelated references alone.
            continue

        reference_field = footprint.Reference()
        if not reference_field.IsVisible() or reference_field.GetLayer() not in silk_layers:
            continue

        # Use a free PCB_TEXT object so its printed contents are independent of
        # the footprint's unique reference used by BOM and placement exports.
        silk_text = pcbnew.PCB_TEXT(board)
        if not hasattr(silk_text, "SetAttributes"):
            raise PanelizationError(
                "This pcbnew version does not expose EDA_TEXT.SetAttributes(); "
                "cannot safely preserve the original reference text properties."
            )
        silk_text.SetAttributes(reference_field, True)
        silk_text.SetText(displayed_reference)
        silk_text.SetLayer(reference_field.GetLayer())
        silk_text.SetVisible(True)

        # Add the replacement before hiding the footprint field; if adding fails,
        # the source field remains visible rather than losing its printed label.
        board.Add(silk_text)
        reference_field.SetVisible(False)
        replacements.append((actual_reference, displayed_reference))

    return replacements


def polygon_component_count(geometry):
    """Count polygonal components in a Shapely geometry without importing Shapely."""
    if geometry is None or getattr(geometry, "is_empty", True):
        return 0
    geometry_type = getattr(geometry, "geom_type", "")
    if geometry_type == "Polygon":
        return 1
    if geometry_type in ("MultiPolygon", "GeometryCollection"):
        return sum(polygon_component_count(part) for part in geometry.geoms)
    return 0


def polygon_interior_ring_count(geometry):
    """Count interior rings, including routed slots and corner-relief cutouts."""
    if geometry is None or getattr(geometry, "is_empty", True):
        return 0
    geometry_type = getattr(geometry, "geom_type", "")
    if geometry_type == "Polygon":
        return len(geometry.interiors)
    if geometry_type in ("MultiPolygon", "GeometryCollection"):
        return sum(polygon_interior_ring_count(part) for part in geometry.geoms)
    return 0


def remove_edgecuts_coincident_with_vcuts(
    board, score_xs, score_ys, board_bounds, tolerance_iu=ALIGNMENT_TOLERANCE_IU
):
    """Remove residual board-edge lines on or extremely near V-cut centerlines.

    KiKit should normally merge coincident substrate boundaries. This cleanup
    is deliberately strict about *type and location*: it removes only straight
    Edge.Cuts segments aligned with one of the requested score axes and
    overlapping the original board envelope. The outer panel rectangle is
    outside that envelope by the rails and cannot match.
    """
    left_x, right_x, top_y, bottom_y = map(int, board_bounds)
    min_overlap = int(round(1.0 * IU_PER_MM))
    score_xs = tuple(int(v) for v in score_xs)
    score_ys = tuple(int(v) for v in score_ys)
    to_remove = []

    for edge in list(collectEdges(board, Layer.Edge_Cuts)):
        try:
            x1, y1 = int(edge.GetStartX()), int(edge.GetStartY())
            x2, y2 = int(edge.GetEndX()), int(edge.GetEndY())
        except Exception:
            continue

        remove = False
        if x1 == x2 and score_xs and min(abs(x1 - x) for x in score_xs) <= tolerance_iu:
            overlap = min(max(y1, y2), bottom_y) - max(min(y1, y2), top_y)
            if overlap >= min_overlap:
                remove = True
        elif y1 == y2 and score_ys and min(abs(y1 - y) for y in score_ys) <= tolerance_iu:
            overlap = min(max(x1, x2), right_x) - max(min(x1, x2), left_x)
            if overlap >= min_overlap:
                remove = True

        if remove:
            to_remove.append(edge)

    for edge in to_remove:
        try:
            board.Remove(edge)
        except Exception as exc:
            raise PanelizationError(
                "Found a residual Edge.Cuts segment coincident with a V-cut, "
                "but KiCad refused to remove it. Refusing to leave duplicate cut geometry."
            ) from exc
    return len(to_remove)


def postprocess_saved_panel(output_path, score_xs, score_ys, board_bounds):
    """Ensure board-edge V-cut paths do not remain as CNC paths on Edge.Cuts."""
    final_board = pcbnew.LoadBoard(str(output_path))
    removed = remove_edgecuts_coincident_with_vcuts(
        final_board, score_xs, score_ys, board_bounds
    )
    if removed:
        saver = getattr(pcbnew, "SaveBoard", None)
        if callable(saver):
            saver(str(output_path), final_board)
        else:
            final_board.Save(str(output_path))

    # Re-load and verify the cleanup actually persisted. This second pass only
    # inspects the count: use a throwaway board so verification cannot silently
    # modify the delivered file.
    verified = pcbnew.LoadBoard(str(output_path))
    residue = remove_edgecuts_coincident_with_vcuts(
        verified, score_xs, score_ys, board_bounds
    )
    if residue:
        raise PanelizationError(
            f"Output still contains {residue} straight Edge.Cuts segment(s) on or "
            "within tolerance of the V-cut axes."
        )
    return removed


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Build a detailed, customer-panelized V-cut KiCad board for PCBA."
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
    info(f"Board A target straight left/top edges: X={BOARD_A_X_MM:.6f} mm, Y={BOARD_A_Y_MM:.6f} mm")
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

    # Placement coordinates refer to the long straight edge references, not the
    # bounding boxes of round-corner arcs. That keeps actual board edges exactly
    # coincident at the V-cut seam despite sub-micron arc-extrema differences.
    target_a_x = int(round(BOARD_A_X_MM * IU_PER_MM))
    target_a_y = int(round(BOARD_A_Y_MM * IU_PER_MM))
    dest_a = destination_anchor(target_a_x, target_a_y, data_a)
    info(f"BOARD A target straight left/top references: X={fmt_mm(target_a_x)}, Y={fmt_mm(target_a_y)}")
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
        # Do not bake original reference fields into new board-level F.SilkS
        # text. KiKit's bakeRef path copies the reference text into a new
        # PCB_TEXT without preserving the field's visibility flag, so hidden
        # source references become visible in the panel. The footprint refs
        # themselves are still renamed by refRenamer and retain their hidden
        # state when bakeRef is disabled.
        bakeRef=False,
    )

    bbox_a = panel.appendBoard(
        str(board_a_path),
        dest_a,
        sourceArea=data_a["source_area"],
        origin=panelize.Origin.TopLeft,
        **append_options,
    )
    a_refs_panel = placed_straight_references(target_a_x, target_a_y, data_a)
    bbox_a_expected = predicted_outline_bbox_origin(target_a_x, target_a_y, data_a)
    verify_returned_bbox("BOARD A", bbox_a, bbox_a_expected[0], bbox_a_expected[1], outline_a)

    if BOARD_B_X_MM is None:
        target_b_x = a_refs_panel["right_x"]
        info(f"BOARD B X auto-placement: align left straight edge with A.right = {fmt_mm(target_b_x)}")
    else:
        requested_b_x = int(round(BOARD_B_X_MM * IU_PER_MM))
        x_mismatch = requested_b_x - a_refs_panel["right_x"]
        info(f"BOARD B requested left straight-edge X: {fmt_mm(requested_b_x)}")
        info(f"BOARD A right straight-edge X: {fmt_mm(a_refs_panel['right_x'])}")
        info(f"BOARD B requested X minus A right edge: {fmt_delta(x_mismatch)}")
        if abs(x_mismatch) > ALIGNMENT_TOLERANCE_IU:
            raise PanelizationError(
                "BOARD_B_X_MM does not put B's left straight edge flush against A.\n"
                f"  BOARD_B_X_MM requested: {fmt_mm(requested_b_x)}\n"
                f"  Required value (A right straight edge): {fmt_mm(a_refs_panel['right_x'])}\n"
                f"  Difference requested - required: {fmt_delta(x_mismatch)}\n"
                "Use BOARD_B_X_MM = None for auto-placement, or set it to the required value."
            )
        target_b_x = a_refs_panel["right_x"]
        if x_mismatch:
            info(f"NOTICE: snapping B's left straight edge to A.right ({fmt_mm(target_b_x)}).")

    if BOARD_B_Y_MM is None:
        target_b_y = a_refs_panel["top_y"]
        info(f"BOARD B Y auto-alignment: A.top straight edge = {fmt_mm(target_b_y)}")
    else:
        requested_b_y = int(round(BOARD_B_Y_MM * IU_PER_MM))
        y_mismatch = requested_b_y - a_refs_panel["top_y"]
        info(f"BOARD B requested top straight-edge Y: {fmt_mm(requested_b_y)}")
        info(f"BOARD A top straight-edge Y: {fmt_mm(a_refs_panel['top_y'])}")
        info(f"BOARD B requested Y minus A top edge: {fmt_delta(y_mismatch)}")
        if abs(y_mismatch) > ALIGNMENT_TOLERANCE_IU:
            raise PanelizationError(
                "BOARD_B_Y_MM does not align B's top straight edge with A.\n"
                f"  BOARD_B_Y_MM requested: {fmt_mm(requested_b_y)}\n"
                f"  Required aligned value (A top straight edge): {fmt_mm(a_refs_panel['top_y'])}\n"
                f"  Difference requested - required: {fmt_delta(y_mismatch)}\n"
                "Use BOARD_B_Y_MM = None for auto-alignment, or set it to the required value."
            )
        target_b_y = a_refs_panel["top_y"]
        if y_mismatch:
            info(f"NOTICE: snapping B's top straight edge to A.top ({fmt_mm(target_b_y)}).")

    dest_b = destination_anchor(target_b_x, target_b_y, data_b)
    info(f"BOARD B target straight left/top references: X={fmt_mm(target_b_x)}, Y={fmt_mm(target_b_y)}")
    info(f"BOARD B KiKit source-area destination anchor: ({fmt_mm(dest_b[0])}, {fmt_mm(dest_b[1])})")

    bbox_b = panel.appendBoard(
        str(board_b_path),
        dest_b,
        sourceArea=data_b["source_area"],
        origin=panelize.Origin.TopLeft,
        **append_options,
    )
    b_refs_panel = placed_straight_references(target_b_x, target_b_y, data_b)
    bbox_b_expected = predicted_outline_bbox_origin(target_b_x, target_b_y, data_b)
    verify_returned_bbox("BOARD B", bbox_b, bbox_b_expected[0], bbox_b_expected[1], outline_b)
    print_straight_alignment_report(a_refs_panel, b_refs_panel)

    # Keep references unique for BOM/placement exports but preserve the original
    # strings and formatting printed on silkscreen. The actual footprint fields
    # remain prefixed (B0_/B1_) but are hidden only when visible on a silk layer.
    silk_reference_replacements = preserve_original_silkscreen_reference_labels(panel.board)
    info(
        f"Silkscreen reference labels: restored {len(silk_reference_replacements)} "
        "visible F.SilkS/B.SilkS labels to their original unprefixed strings; "
        "unique B0_/B1_ footprint references are retained for BOM and placement data."
    )

    actual_gap = b_refs_panel["left_x"] - a_refs_panel["right_x"]
    top_delta = b_refs_panel["top_y"] - a_refs_panel["top_y"]
    bottom_delta = b_refs_panel["bottom_y"] - a_refs_panel["bottom_y"]
    placed_height_delta = (
        (b_refs_panel["bottom_y"] - b_refs_panel["top_y"])
        - (a_refs_panel["bottom_y"] - a_refs_panel["top_y"])
    )
    if abs(actual_gap) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement straight side edges do not meet within tolerance: "
            f"B.left - A.right = {fmt_delta(actual_gap)}."
        )
    if abs(top_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement straight top edges are not aligned: "
            f"B.top - A.top = {fmt_delta(top_delta)}."
        )
    if abs(placed_height_delta) > ALIGNMENT_TOLERANCE_IU or abs(bottom_delta) > ALIGNMENT_TOLERANCE_IU:
        raise PanelizationError(
            "Post-placement straight bottom edges/heights differ beyond tolerance: "
            f"bottom delta={fmt_delta(bottom_delta)}, height delta={fmt_delta(placed_height_delta)}."
        )

    # Source Edge.Cuts items are converted to KiKit substrate geometry by
    # appendBoard(); they are not duplicated in panel.board.GetDrawings(). The
    # union of both boards and the rails therefore removes shared/coincident
    # straight edges naturally. Its internal rings retain the capsule slots and
    # the routed corner-relief contours, while straight board edges are described
    # only by the V-cut lines added to User.1 below.

    # Manufacturing score lines and rail inner boundaries follow actual long
    # straight references. Rounded-corner bbox extrema can differ by fractions
    # of a micrometre and must not become separate routed edges.
    left_x = a_refs_panel["left_x"]
    right_x = b_refs_panel["right_x"]
    top_y = a_refs_panel["top_y"]
    bottom_y = a_refs_panel["bottom_y"]
    center_y = (top_y + bottom_y) // 2
    shared_vcut_x = a_refs_panel["right_x"]
    info(f"V-cut/rail straight-edge reference bounds: left={fmt_mm(left_x)}, shared={fmt_mm(shared_vcut_x)}, right={fmt_mm(right_x)}, top={fmt_mm(top_y)}, bottom={fmt_mm(bottom_y)}")

    info("\n=== Panel construction ===")
    info(f"Shared vertical V-cut: X={fmt_mm(shared_vcut_x)}")
    info(f"Board-area bounds: left={fmt_mm(left_x)}, right={fmt_mm(right_x)}, top={fmt_mm(top_y)}, bottom={fmt_mm(bottom_y)}")

    # Add process rails at the actual straight outline references. The earlier
    # implementation used rounded outline bounding boxes and a 5 um overlap;
    # that shifted the score/route junctions and still didn't create a full
    # rectangle. Since both boards are now snapped on their long straight edges,
    # the rails can meet those edges exactly and preserve the corner arcs without
    # artificial overlap. Top/bottom extension is sized to achieve >=70 mm height.
    boards_bbox = panel.boardsBBox()
    board_min_x, board_min_y, board_max_x, board_max_y = bounds_tuple(
        boards_bbox, "KiKit Panel.boardsBBox()"
    )
    # Preserve KiKit's true placed-outline bounds before snapping the working
    # references to the long straight edges. In no-rail mode the merged outer
    # contour follows rounded-corner extrema, which can differ from those
    # straight references by a fraction of a micrometre.
    boards_bbox_bounds = tuple(
        int(round(v)) for v in (board_min_x, board_min_y, board_max_x, board_max_y)
    )
    # Sanity-check that these coordinates are in KiCad IU and describe the
    # boards placed above. This prevents an API/version mismatch from silently
    # creating rails in the wrong location or at the wrong scale.
    expected_dimensions = (right_x - left_x, bottom_y - top_y)
    returned_dimensions = (board_max_x - board_min_x, board_max_y - board_min_y)
    for label, actual, expected in zip(
        ("width", "height"), returned_dimensions, expected_dimensions
    ):
        if abs(actual - expected) > 2 * ALIGNMENT_TOLERANCE_IU:
            raise PanelizationError(
                "KiKit Panel.boardsBBox() returned unexpected coordinates: "
                f"{label} is {mm(int(round(actual))):.6f} mm, but placed-board "
                f"diagnostics predict {mm(int(round(expected))):.6f} mm. "
                "Check the KiKit version and its boardsBBox() units/return format."
            )
    # The union bbox may include sub-micron deviations of rounded arcs. Use the
    # actual long straight edge references for rails, cuts, and fiducial placement.
    board_min_x, board_min_y, board_max_x, board_max_y = left_x, top_y, right_x, bottom_y

    rail_iu = int(round(RAIL_MM * IU_PER_MM))
    overlap_iu = int(round(RAIL_OVERLAP_MM * IU_PER_MM))
    min_panel_dim_iu = int(round(MIN_PANEL_DIM_MM * IU_PER_MM))
    board_height_iu = board_max_y - board_min_y

    if RAIL_MM != 0:
        vertical_rail_iu = max(
            rail_iu,
            (min_panel_dim_iu - board_height_iu + 1) // 2,
        )

        # Build a continuous RECTANGULAR rail frame. Each strip spans through
        # the corner regions: top/bottom rails run from the outside of the left
        # rail to the outside of the right rail, and side rails span the entire
        # panel height. This preserves the established nonzero-rail behavior.
        panel_min_x = board_min_x - rail_iu
        panel_max_x = board_max_x + rail_iu
        panel_min_y = board_min_y - vertical_rail_iu
        panel_max_y = board_max_y + vertical_rail_iu
        panel.appendSubstrate(shapely_box(
            panel_min_x, panel_min_y, panel_max_x, board_min_y + overlap_iu,
        ))
        panel.appendSubstrate(shapely_box(
            panel_min_x, board_max_y - overlap_iu, panel_max_x, panel_max_y,
        ))
        panel.appendSubstrate(shapely_box(
            panel_min_x, panel_min_y, board_min_x + overlap_iu, panel_max_y,
        ))
        panel.appendSubstrate(shapely_box(
            board_max_x - overlap_iu, panel_min_y, panel_max_x, panel_max_y,
        ))
        info(
            f"Rectangular rail frame added flush to the straight board edges "
            f"(artificial overlap={RAIL_OVERLAP_MM:.3f} mm); "
            f"side rails={RAIL_MM:.3f} mm outside width; "
            f"top/bottom rails={mm(vertical_rail_iu):.3f} mm outside extension; "
            f"panel bounds=({mm(panel_min_x):.3f}, {mm(panel_min_y):.3f}).."
            f"({mm(panel_max_x):.3f}, {mm(panel_max_y):.3f}) mm."
        )
    else:
        # No rails: retain only the union of the two source-board substrates.
        # Their straight shared edge must coincide and disappear in the union;
        # no rectangular frame is added. This is deliberately not expanded or
        # buffered, so the generated outer CNC contour stays on the actual
        # source-board outlines.
        vertical_rail_iu = 0
        panel_min_x, panel_min_y, panel_max_x, panel_max_y = boards_bbox_bounds
        info(
            "RAIL_MM=0: no rails, tooling holes, panel fiducials, or rail labels "
            "will be added; the source-board outlines are merged directly."
        )

    # KiKit keeps the merged substrate as Shapely geometry and emits its outer
    # ring and every interior routed ring as Edge.Cuts. Count polygon components
    # directly instead of depending on a version-specific isSinglePiece() API.
    substrate = getattr(panel, "boardSubstrate", None)
    merged_geometry = getattr(substrate, "substrates", None)
    if merged_geometry is None or not hasattr(merged_geometry, "geom_type"):
        raise PanelizationError(
            "Cannot inspect KiKit's merged boardSubstrate geometry in this "
            "version; refusing to generate an unverified panel."
        )
    component_count = polygon_component_count(merged_geometry)
    if component_count != 1:
        parts = getattr(merged_geometry, "geoms", (merged_geometry,))
        component_descriptions = []
        for part in parts:
            if getattr(part, "geom_type", "") not in ("Polygon", "MultiPolygon"):
                continue
            bx0, by0, bx1, by1 = part.bounds
            component_descriptions.append(
                f"[{mm(int(round(bx0))):.6f}, {mm(int(round(by0))):.6f}].."
                f"[{mm(int(round(bx1))):.6f}, {mm(int(round(by1))):.6f}] mm"
            )
        if RAIL_MM == 0:
            diagnosis = (
                "With RAIL_MM=0, the two board substrates must share an exactly "
                "coincident straight edge so their union is one polygon. Check "
                "the placed straight-edge references and source Edge.Cuts."
            )
        else:
            diagnosis = (
                f"Rails were placed flush to the actual straight references "
                f"(overlap {RAIL_OVERLAP_MM:.3f} mm); inspect the reference-segment diagnostics."
            )
        raise PanelizationError(
            "Expected one connected panel substrate, but found "
            f"{component_count} polygonal component(s) "
            f"(geometry type {merged_geometry.geom_type}). Component bounds: "
            + "; ".join(component_descriptions) + ". " + diagnosis
        )

    expected_panel_bounds = (panel_min_x, panel_min_y, panel_max_x, panel_max_y)
    actual_panel_bounds = tuple(int(round(v)) for v in merged_geometry.bounds)
    # The outer rail rectangle has exact, explicitly-added coordinates. Without
    # rails, use the original board-union bbox and allow the configured tiny
    # source-outline tolerance for independently reconstructed rounded arcs.
    bounds_tolerance_iu = (
        2 if RAIL_MM != 0 else 2 * ALIGNMENT_TOLERANCE_IU
    )
    if any(
        abs(a - e) > bounds_tolerance_iu
        for a, e in zip(actual_panel_bounds, expected_panel_bounds)
    ):
        raise PanelizationError(
            "Merged substrate geometry does not match the expected panel bounds. "
            f"Expected bounds={tuple(mm(v) for v in expected_panel_bounds)!r} mm; "
            f"actual bounds={tuple(mm(v) for v in actual_panel_bounds)!r} mm."
        )

    if RAIL_MM != 0:
        corner_probe = int(round(0.1 * IU_PER_MM))
        corner_points = (
            (panel_min_x + corner_probe, panel_min_y + corner_probe),
            (panel_max_x - corner_probe, panel_min_y + corner_probe),
            (panel_min_x + corner_probe, panel_max_y - corner_probe),
            (panel_max_x - corner_probe, panel_max_y - corner_probe),
        )
        missing_corners = [
            (mm(x), mm(y)) for x, y in corner_points
            if not merged_geometry.covers(shapely_point(x, y))
        ]
        if missing_corners:
            raise PanelizationError(
                "The panel substrate is not rectangular: one or more rail corner "
                f"probes are outside the merged material: {missing_corners!r} mm."
            )
    else:
        # Without rails the union outline is expected to have rounded outer
        # corners; do not apply the rectangular rail-corner probes.
        if getattr(merged_geometry, "geom_type", "") != "Polygon":
            raise PanelizationError(
                "The no-rail panel substrate should be a single Polygon, but got "
                f"{merged_geometry.geom_type}."
            )

    info(
        f"Merged substrate geometry: {merged_geometry.geom_type}; "
        f"connected components={component_count}; "
        f"interior routed contours={polygon_interior_ring_count(merged_geometry)}."
    )

    # V-cuts are manufacturing annotations, not CNC outline geometry. Put them
    # on User.1; Edge.Cuts remains the merged panel contour plus its routed
    # corner-relief and capsule-slot loops. Keep explanatory text on F.SilkS.
    panel.vCutSettings.layer = Layer.User_1
    panel.vCutSettings.lineWidth = int(round(EDGE_CUT_STROKE_MM * IU_PER_MM))
    panel.vCutSettings.endProlongation = 0
    panel.vCutSettings.textProlongation = 0
    panel.vCutSettings.textTemplate = ""
    panel.vCutSettings.textOffset = 0

    label_size = int(round(0.8 * IU_PER_MM))
    label_thickness = int(round(0.12 * IU_PER_MM))
    label_layer = Layer.User_1

    # Use exactly one shared vertical V-cut in no-rail mode. The outer board
    # edges remain routed as part of the union outline, not V-scored. With rails,
    # retain the existing five-score arrangement and its assembly features.
    if RAIL_MM != 0:
        score_xs = (left_x, shared_vcut_x, right_x)
        score_ys = (top_y, bottom_y)
        for x_iu in score_xs:
            panel.addVCutV(int(x_iu))
        for y_iu in score_ys:
            panel.addVCutH(int(y_iu))

        # Rail labels belong only in the assembly rails, never on the board area.
        min_x, min_y, max_x, max_y = panel_bounds(panel)
        min_x, min_y, max_x, max_y = map(
            lambda v: int(round(v)), (min_x, min_y, max_x, max_y)
        )
        left_rail_x = (min_x + left_x) // 2
        right_rail_x = (right_x + max_x) // 2
        top_rail_y = (min_y + top_y) // 2
        bottom_rail_y = (bottom_y + max_y) // 2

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

        # Three global fiducials and two NPTH tooling holes, all within rails.
        panel.addCornerFiducials(
            3,
            int(round(FIDUCIAL_EDGE_OFFSET_MM * IU_PER_MM)),
            int(round(FIDUCIAL_EDGE_OFFSET_MM * IU_PER_MM)),
            int(round(FIDUCIAL_COPPER_MM * IU_PER_MM)),
            int(round(FIDUCIAL_MASK_OPENING_MM * IU_PER_MM)),
            paste=False,
        )

        # Set DNP and Excluded from BOM on all panel-generated fiducials.
        expected_fiducial_refs = {
            f"KiKit_FID_{side}_{index}"
            for side in ("T", "B")
            for index in range(1, 4)
        }
        found_fiducials = {}
        for footprint in panel.board.GetFootprints():
            reference = str(footprint.GetReference())
            if reference not in expected_fiducial_refs:
                continue
            if not hasattr(footprint, "SetDNP"):
                raise PanelizationError(
                    "This pcbnew version does not expose FOOTPRINT.SetDNP(); "
                    "cannot set the requested Do not place flag on panel fiducials."
                )
            footprint.SetDNP(True)
            if not hasattr(footprint, "SetExcludedFromBOM"):
                raise PanelizationError(
                    "This pcbnew version does not expose FOOTPRINT.SetExcludedFromBOM(); "
                    "cannot ensure panel fiducials are excluded from the BOM."
                )
            footprint.SetExcludedFromBOM(True)
            found_fiducials[reference] = footprint

        missing_fiducials = sorted(expected_fiducial_refs - set(found_fiducials))
        if missing_fiducials:
            raise PanelizationError(
                "Could not find all expected KiKit corner fiducials after creation; "
                f"missing references: {missing_fiducials!r}. Refusing to save a panel "
                "with unverified fiducial DNP flags."
            )
        info(
            f"Fiducial population flags: set Do not place (DNP) and Excluded from BOM "
            f"on {len(found_fiducials)} fiducial footprints."
        )

        # Center tooling holes in the actual top rail.
        rail_y = (min_y + top_y) // 2
        for x_iu in (
            min_x + int(round(TOOLING_HOLE_FROM_LEFT_RIGHT_MM * IU_PER_MM)),
            max_x - int(round(TOOLING_HOLE_FROM_LEFT_RIGHT_MM * IU_PER_MM)),
        ):
            panel.addNPTHole(
                point_iu(x_iu, rail_y), int(round(TOOLING_HOLE_MM * IU_PER_MM))
            )
    else:
        score_xs = (shared_vcut_x,)
        score_ys = ()
        panel.addVCutV(int(shared_vcut_x))
        label_layer = Layer.User_1
        panel.addText(
            "V-CUT", point_iu(shared_vcut_x, top_y - label_size*1.15),
            orientation=pcbnew.EDA_ANGLE(0, pcbnew.DEGREES_T),
            width=label_size, height=label_size, thickness=label_thickness,
            layer=label_layer,
        )
        expected_fiducial_refs = set()
        info(
            f"No-rail score layout: exactly one vertical V-cut at "
            f"X={fmt_mm(shared_vcut_x)}; no outside-edge or horizontal V-cuts."
        )

    # Reconstruct circular arcs from KiKit's union polygon before writing
    # Edge.Cuts. Without this option, KiKit leaves the curved reliefs as a series
    # of short straight chords. Do not silently fall back: preserving the routed
    # corner geometry is an explicit requirement for this panel.
    try:
        panel.save(reconstructArcs=True)
    except TypeError as exc:
        if "reconstructArcs" in str(exc) or "keyword" in str(exc):
            raise PanelizationError(
                "This KiKit version does not support panel.save(reconstructArcs=True). "
                "Upgrade KiKit before generating this panel; saving without arc "
                "reconstruction would approximate the curved cutouts with line segments."
            ) from exc
        raise

    removed_duplicate_edges = postprocess_saved_panel(
        output_path,
        score_xs=score_xs,
        score_ys=score_ys,
        board_bounds=(left_x, right_x, top_y, bottom_y),
    )
    info(f"Post-save Edge.Cuts cleanup: removed {removed_duplicate_edges} residual straight segment(s) on V-cut axes; output was reloaded and checked for remaining duplicates.")

    # Verify the saved file, not just the in-memory KiKit objects. Edge.Cuts
    # post-processing can save the board again, so ensure the flags survived.
    saved_board = pcbnew.LoadBoard(str(output_path))
    saved_fiducials = {
        str(footprint.GetReference()): footprint
        for footprint in saved_board.GetFootprints()
        if str(footprint.GetReference()) in expected_fiducial_refs
    }
    missing_saved_fiducials = sorted(expected_fiducial_refs - set(saved_fiducials))
    if missing_saved_fiducials:
        raise PanelizationError(
            "Saved panel is missing expected fiducial footprints: "
            f"{missing_saved_fiducials!r}."
        )
    for reference, footprint in saved_fiducials.items():
        if not hasattr(footprint, "IsDNP") or not footprint.IsDNP():
            raise PanelizationError(
                f"Saved fiducial {reference} does not have KiCad's Do not place flag set."
            )
        if not hasattr(footprint, "IsExcludedFromBOM") or not footprint.IsExcludedFromBOM():
            raise PanelizationError(
                f"Saved fiducial {reference} is not excluded from the BOM."
            )
    if expected_fiducial_refs:
        info(
            f"Saved-file verification: all {len(saved_fiducials)} corner fiducials have "
            "Do not place enabled and are excluded from the BOM."
        )
    else:
        info("Saved-file verification: no panel-generated fiducials expected in no-rail mode.")

    final_min_x, final_min_y, final_max_x, final_max_y = panel_bounds(panel)
    final_width = int(round(final_max_x - final_min_x))
    final_height = int(round(final_max_y - final_min_y))
    info("\n=== Panel generated successfully ===")
    info(f"Output: {output_path}")
    info(f"Final panel bounds: X={fmt_mm(int(round(final_min_x)))}..{fmt_mm(int(round(final_max_x)))}, "
         f"Y={fmt_mm(int(round(final_min_y)))}..{fmt_mm(int(round(final_max_y)))}")
    info(f"Final panel dimensions: {mm(final_width):.3f} x {mm(final_height):.3f} mm")
    info(f"V-cut centerlines on User.1: vertical X={[round(mm(x), 6) for x in score_xs]} mm; "
         f"horizontal Y={[round(mm(y), 6) for y in score_ys]} mm")
    if RAIL_MM != 0:
        info("Edge.Cuts: rectangular outer rail contour plus routed corner arcs and capsule slots; residual straight board-edge segments on score axes are removed and verified after save.")
        info(f"Actual rail widths: left={mm(int(round(left_x - final_min_x))):.3f} mm, "
             f"right={mm(int(round(final_max_x - right_x))):.3f} mm, "
             f"top={mm(int(round(top_y - final_min_y))):.3f} mm, "
             f"bottom={mm(int(round(final_max_y - bottom_y))):.3f} mm")
    else:
        info("Edge.Cuts: merged outer contour of both connected boards, with existing routed corner arcs/capsule slots preserved; shared internal edge removed.")
    info("Next: open the panel in KiCad, inspect Edge.Cuts and F.SilkS, refill zones if needed, run DRC, and inspect Gerber/drill outputs.")
    info("Check panel/PCBA requirements and quote before ordering; this file is not a guarantee of manufacturability.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr, flush=True)
        if "--traceback" in sys.argv:
            traceback.print_exc()
        sys.exit(1)
