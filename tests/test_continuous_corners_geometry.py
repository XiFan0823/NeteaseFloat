"""Check the rendered paths, including G2 joins and panel handoff endpoints."""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from nf.ui.continuous_corners import continuous_rounded_path


def segments(path):
    result, point, index = [], None, 0
    while index < path.elementCount():
        element = path.elementAt(index)
        target = (element.x, element.y)
        if element.isMoveTo():
            point, index = target, index + 1
        elif element.isLineTo():
            if math.dist(point, target) > 1e-9:
                result.append((point, target))
            point, index = target, index + 1
        else:
            control, end = path.elementAt(index + 1), path.elementAt(index + 2)
            result.append((point, target, (control.x, control.y), (end.x, end.y)))
            point, index = (end.x, end.y), index + 3
    return result


def tangent_curvature(segment, t):
    if len(segment) == 2:
        a, b = segment
        return (b[0] - a[0], b[1] - a[1]), 0.0
    p0, p1, p2, p3 = segment
    u = 1.0 - t
    velocity = tuple(3 * (u*u*(p1[i]-p0[i]) + 2*u*t*(p2[i]-p1[i])
                           + t*t*(p3[i]-p2[i])) for i in (0, 1))
    acceleration = tuple(6 * (u*(p2[i]-2*p1[i]+p0[i])
                               + t*(p3[i]-2*p2[i]+p1[i])) for i in (0, 1))
    speed = math.hypot(*velocity)
    assert speed > 1e-12, "degenerate derivative in a nonzero corner"
    curvature = (velocity[0]*acceleration[1] - velocity[1]*acceleration[0]) / speed**3
    return velocity, curvature


def point_at(segment, t):
    u = 1.0 - t
    if len(segment) == 2:
        return tuple(u*segment[0][i] + t*segment[1][i] for i in (0, 1))
    return tuple(u**3*segment[0][i] + 3*u*u*t*segment[1][i]
                 + 3*u*t*t*segment[2][i] + t**3*segment[3][i] for i in (0, 1))


def intersections_at_y(path, y):
    result = []
    for piece in segments(path):
        start_y, end_y = piece[0][1], piece[-1][1]
        if abs(start_y-end_y) < 1e-12 or not min(start_y,end_y)-1e-9 <= y <= max(start_y,end_y)+1e-9:
            continue
        lo, hi = 0.0, 1.0
        for _ in range(60):
            mid = (lo+hi) * .5
            if (point_at(piece, mid)[1] < y) == (end_y > start_y):
                lo = mid
            else:
                hi = mid
        t = (lo+hi) * .5
        result.append((point_at(piece, t)[0], tangent_curvature(piece, t)[1]))
    return result


def g2_join_errors(path, radius):
    pieces = segments(path)
    worst_tangent = worst_curvature = 0.0
    for before, after in zip(pieces, pieces[1:] + pieces[:1]):
        left, k_left = tangent_curvature(before, 1.0)
        right, k_right = tangent_curvature(after, 0.0)
        norm = math.hypot(*left) * math.hypot(*right)
        tangent_error = abs(left[0]*right[1]-left[1]*right[0]) / norm
        assert (left[0]*right[0]+left[1]*right[1]) / norm > 1 - 1e-7
        curvature_error = abs(k_left-k_right) * radius
        worst_tangent = max(worst_tangent, tangent_error)
        worst_curvature = max(worst_curvature, curvature_error)
        assert tangent_error < 1e-7, tangent_error
        assert curvature_error < 1e-5, curvature_error
    for piece in pieces:
        for t in (0.0, .25, .5, .75, 1.0):
            _, curvature = tangent_curvature(piece, t)
            assert math.isfinite(curvature) and curvature * radius >= -1e-7
    return worst_tangent, worst_curvature


def geometry_matrix():
    worst_tangent = worst_curvature = 0.0
    cases = 0
    for width, height in ((324, 41), (600, 274), (1, 1), (1, 100),
                          (100, 1), (17.25, 9.125), (3000, 1000)):
        for smoothing in (.001, .1, .6, .8, 1.0):
            for factor in (.1, .3, 1 / (1 + smoothing)):
                radius = min(width, height) * .5 * factor
                path = continuous_rounded_path(QRectF(0, 0, width, height), radius, smoothing)
                bounds = path.boundingRect()
                assert max(abs(bounds.x()), abs(bounds.y()), abs(bounds.width()-width),
                           abs(bounds.height()-height)) < 1e-8
                tangent, curvature = g2_join_errors(path, radius)
                worst_tangent = max(worst_tangent, tangent)
                worst_curvature = max(worst_curvature, curvature)
                cases += 1
    return cases, worst_tangent, worst_curvature


def invalid_inputs_and_cache():
    for rect in (QRectF(0, 0, 0, 1), QRectF(0, 0, 1, 0), QRectF(0, 0, -1, 2),
                 QRectF(0, 0, float("nan"), 1), QRectF(0, 0, 1, float("inf")),
                 QRectF(float("nan"), 0, 1, 1)):
        assert continuous_rounded_path(rect, 1).isEmpty()
    rect = QRectF(0, 0, 324, 41)
    for radius, smoothing in ((None, None), (float("nan"), float("inf")),
                               (-5, -1), (1e300, 1e300)):
        path = continuous_rounded_path(rect, radius, smoothing)
        for index in range(path.elementCount()):
            element = path.elementAt(index)
            assert math.isfinite(element.x) and math.isfinite(element.y)
    original = continuous_rounded_path(rect, 7)
    expected_rule = original.fillRule()
    original.translate(100, 100)
    original.setFillRule(Qt.WindingFill)
    fresh = continuous_rounded_path(rect, 7)
    assert fresh.boundingRect().x() == 0 and fresh.fillRule() == expected_rule


def raster(path, width, height):
    image = QImage(math.ceil(width)+4, math.ceil(height)+4, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(2, 2)
    painter.fillPath(path, Qt.black)
    painter.end()
    return bytes(image.bits())


def transition_endpoints(island):
    cases = worst_alpha = 0
    for width, height in ((324, 41), (600, 274), (39, 39), (2, 39),
                          (311, 39), (17.25, 9.125)):
        rect, radius = QRectF(0, 0, width, height), 18.25
        for ratio in (0, .13, .45, .5):
            for endpoint in (0.0, 1.0):
                exact = island.transition_path(rect, radius, ratio, endpoint)
                near = island.transition_path(rect, radius, ratio,
                                              1e-9 if endpoint == 0 else 1-1e-9)
                expected = (island.panel_path(rect, radius) if endpoint == 0
                            else island.island_capsule_path(width, height, ratio))
                assert exact == expected, (width, height, ratio, endpoint)
                delta = max(abs(a-b) for a, b in zip(raster(exact, width, height),
                                                    raster(near, width, height)))
                worst_alpha = max(worst_alpha, delta)
                assert delta <= 1, (width, height, ratio, endpoint, delta)
                cases += 1
    return cases, worst_alpha


def island_endcap_centers(island):
    """The side midpoint must keep bending, rather than become a flat join."""
    cases = 0
    worst_curvature = worst_section = 0.0
    for width, height in ((324,41), (311,39), (120,39), (750,65)):
        radius = height * .5
        for ratio in (0, .13, .45, .5):
            path = island.island_capsule_path(width, height, ratio)
            middle = intersections_at_y(path, radius)
            for side_x in (0.0, float(width)):
                entries = [curvature for x, curvature in middle if abs(x-side_x) < 1e-7]
                assert entries, (width, height, ratio, side_x, "missing side midpoint")
                for curvature in entries:
                    error = abs(curvature*radius-1.0)
                    worst_curvature = max(worst_curvature, error)
                    assert error < .005, (width, height, ratio, side_x, curvature*radius)
            for offset in (.2, .4, .6):
                expected_left = radius * (1-math.sqrt(1-offset*offset))
                for sign in (-1, 1):
                    crossings = intersections_at_y(path, radius*(1+sign*offset))
                    for expected in (expected_left, width-expected_left):
                        error = min(abs(x-expected) for x, _ in crossings) / radius
                        worst_section = max(worst_section, error)
                        assert error < 5e-5, (width, height, ratio, offset, sign, error)
            cases += 1
    return cases, worst_curvature, worst_section


def explicit_axis_and_transition(island):
    cases = 0
    for width, height, radius, horizontal, vertical in (
            (324,41,20.5,.12,0), (41,324,20.5,0,.12),
            (80,40,10,.6,.1), (2,39,.6,.3,.1), (1,1,.2,.6,.1)):
        path = continuous_rounded_path(QRectF(0,0,width,height), radius, horizontal,
                                       vertical_smoothing=vertical)
        assert path.boundingRect() == QRectF(0,0,width,height)
        g2_join_errors(path, radius)
        cases += 1
    for width, height in ((324,41), (120,39)):
        for ratio in (0, .45, .5):
            for weight in (.1, .5, .9, 1.0):
                path = island.transition_path(QRectF(0,0,width,height), 18.25, ratio, weight)
                g2_join_errors(path, height*.5)
                cases += 1
    # A vanishing vertical ramp must converge with the whole corner. Otherwise
    # Qt may change its subdivision only when the last micro-segment vanishes.
    rect = QRectF(0,0,311,39)
    for horizontal in (.06, .12, .66):
        exact = continuous_rounded_path(rect, 19.5, horizontal, vertical_smoothing=0)
        near = continuous_rounded_path(rect, 19.5*(1-1e-9), horizontal,
                                       vertical_smoothing=1e-9)
        assert raster(exact,311,39) == raster(near,311,39)
        cases += 1
    return cases


def main():
    # Importing island loads settings: keep that operation away from user data.
    previous = os.environ.get("NETEASEFLIGHT_HOME")
    try:
        with tempfile.TemporaryDirectory() as directory:
            os.environ["NETEASEFLIGHT_HOME"] = directory
            from nf.ui import island
            cases, tangent, curvature = geometry_matrix()
            invalid_inputs_and_cache()
            endpoints, alpha = transition_endpoints(island)
            caps, cap_curvature, cap_section = island_endcap_centers(island)
            axis = explicit_axis_and_transition(island)
            print(f"PASS {cases} G2/convex geometry cases; tangent error {tangent:.3g}; "
                  f"normalized curvature error {curvature:.3g}; invalid input/cache isolation; "
                  f"{endpoints} static/transition endpoints, max alpha delta {alpha}; "
                  f"{caps} curved endcaps, center curvature error {cap_curvature:.3g}, "
                  f"circular section error {cap_section:.3g}; {axis} explicit-axis/transition checks")
    finally:
        if previous is None:
            os.environ.pop("NETEASEFLIGHT_HOME", None)
        else:
            os.environ["NETEASEFLIGHT_HOME"] = previous


if __name__ == "__main__":
    main()
