"""Small cubic paths with smoothly joined straight edges and rounded corners.

Corner layout follows Figma's radius/smoothing budget. Unlike the visual
``a = 2*b`` approximation, the ramp controls and the central arc cubics match
endpoint curvature, so positive smoothing has G2 joins. The central circular
section is represented by two <=45-degree cubics (radial error <0.003% of R).
Zero smoothing intentionally retains ordinary G1 rounded corners; radius zero
is a sharp rectangle. This is an application style, not Apple's private path.

References / adaptation:
https://www.figma.com/blog/desperately-seeking-squircles/ (figures 11.1--12.2)
https://github.com/phamfoo/figma-squircle/blob/main/src/draw.ts

MIT License
Copyright (c) 2021 Tien Pham

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
from __future__ import annotations

import math
from functools import lru_cache

from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainterPath

DEFAULT_SMOOTHING = 0.6
_SQRT_HALF = math.sqrt(0.5)


def _finite_clamp(value, low, high, default):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, value)) if math.isfinite(value) else default


def _corner_geometry(radius, smoothing, budget):
    """Return reach and cubic segments local to the top-right corner apex."""
    radius = min(radius, budget)
    if radius <= 0.0:
        return 0.0, ()
    # Too little space: first reduce smoothing, then cap radius. Never squash
    # axes independently: it would give the border different side thicknesses.
    smoothing = max(0.0, min(smoothing, budget / radius - 1.0))
    if 0.0 <= 1.0 - smoothing < 1e-7:
        # Near full smoothing, vanishing arc cubics can make Qt choose a
        # different flattening at the last frame (visible on a 2px-wide shape).
        # Collapse the complete corner geometry together, not only the arc:
        # both ramps then meet at the exact same midpoint with equal kappa.
        smoothing = 1.0
        radius = min(radius, budget * 0.5)
    reach = min(budget, radius * (1.0 + smoothing))
    beta = math.pi * 0.25 * smoothing
    sine, cosine = math.sin(beta), math.cos(beta)
    half_tangent = math.tan(beta * 0.5)
    c = radius * half_tangent * cosine
    d = radius * half_tangent * sine
    arc_span = math.sqrt(2.0) * radius * math.sin(math.pi * 0.25 * (1.0 - smoothing))
    segments = []
    start_arc = (-arc_span - d, d)
    end_arc = (-d, arc_span + d)
    if smoothing > 0.0:
        # kappa(1) = 2*b*d / (3*(c*c+d*d)**1.5) = 1/R.
        # The equivalent half-angle form avoids cancellation at small beta.
        b = 1.5 * radius * half_tangent * half_tangent / sine
        a = radius * (smoothing + half_tangent) - b
        segments.append(((-reach, 0.0), (-reach + a, 0.0),
                         (-reach + a + b, 0.0), start_arc))
    else:
        a = b = 0.0

    if smoothing < 1.0:
        # Arc tangent controls are solved for actual cubic endpoint curvature,
        # rather than using the usual circle cubic's slightly different kappa.
        angle = math.pi * 0.25 * (1.0 - smoothing)
        sin_angle = math.sin(angle)
        one_minus_cos = 2.0 * math.sin(angle * 0.5) ** 2
        handle = radius * (2.0 * one_minus_cos) / (
            math.sqrt(sin_angle * sin_angle + 6.0 * one_minus_cos) + sin_angle)
        midpoint = (-radius * (1.0 - _SQRT_HALF), radius * (1.0 - _SQRT_HALF))
        tangents = ((cosine, sine), (_SQRT_HALF, _SQRT_HALF), (sine, cosine))
        for p0, p3, t0, t1 in ((start_arc, midpoint, tangents[0], tangents[1]),
                               (midpoint, end_arc, tangents[1], tangents[2])):
            segments.append((p0, (p0[0] + handle*t0[0], p0[1] + handle*t0[1]),
                             (p3[0] - handle*t1[0], p3[1] - handle*t1[1]), p3))

    if smoothing > 0.0:
        # Reflect the first ramp across x=-y and reverse its direction.
        segments.append((end_arc, (0.0, reach - a - b),
                         (0.0, reach - a), (0.0, reach)))
    return reach, tuple(segments)


@lru_cache(maxsize=256)
def _cached_path(width, height, radius, smoothing):
    path = QPainterPath()
    reach, segments = _corner_geometry(radius, smoothing, min(width, height) * 0.5)
    if not segments:
        path.addRect(QRectF(0.0, 0.0, width, height))
        return path
    path.moveTo(width - reach, 0.0)
    # Rotate the same corner; all four joins share identical controls/curvature.
    for turn, (ox, oy) in enumerate(((width, 0.0), (width, height),
                                     (0.0, height), (0.0, 0.0))):
        def point(value):
            x, y = value
            if turn == 1:
                x, y = -y, x
            elif turn == 2:
                x, y = -x, -y
            elif turn == 3:
                x, y = y, -x
            return ox + x, oy + y
        if turn:
            path.lineTo(*point(segments[0][0]))
        for _, p1, p2, p3 in segments:
            path.cubicTo(*point(p1), *point(p2), *point(p3))
    path.closeSubpath()
    return path


def _axis_ramp(radius, smoothing):
    """One edge-to-circle ramp; distances stay in the unscaled circle plane."""
    beta = math.pi * 0.25 * smoothing
    sine, cosine = math.sin(beta), math.cos(beta)
    half_tangent = math.tan(beta * 0.5)
    d = radius * half_tangent * sine
    if smoothing > 0.0:
        b = 1.5 * radius * half_tangent * half_tangent / sine
        a = radius * (smoothing + half_tangent) - b
    else:
        a = b = 0.0
    return beta, sine, cosine, d, a, b


def _axis_corner_geometry(radius, horizontal_smoothing, vertical_smoothing,
                          horizontal_budget, vertical_budget):
    """A corner with independent ramp lengths, joined by an unscaled circle.

    A wide island uses no ramp on its vertical side: adjacent circular pieces
    meet with nonzero curvature at the middle of its end cap, instead of the
    zero-curvature meeting point of two generic rounded-rectangle corners.
    """
    radius = min(radius, horizontal_budget, vertical_budget)
    if radius <= 0.0:
        return 0.0, ()
    hs = max(0.0, min(horizontal_smoothing, horizontal_budget / radius - 1.0))
    vs = max(0.0, min(vertical_smoothing, vertical_budget / radius - 1.0))
    # Vanishing ramps/arcs must converge as a whole corner, not leave tiny
    # curves whose Qt subdivision changes only at the final animation frame.
    hs = 0.0 if hs < 1e-7 else 1.0 if 1.0-hs < 1e-7 else hs
    vs = 0.0 if vs < 1e-7 else 1.0 if 1.0-vs < 1e-7 else vs
    maximum_radius = min(horizontal_budget / (1.0+hs), vertical_budget / (1.0+vs))
    if abs(radius-maximum_radius) <= 1e-7 * maximum_radius:
        radius = maximum_radius
    else:
        radius = min(radius, maximum_radius)
    ph, pv = radius * (1.0+hs), radius * (1.0+vs)
    bh, sinh, cosh, dh, ah, bch = _axis_ramp(radius, hs)
    bv, sinv, cosv, dv, av, bcv = _axis_ramp(radius, vs)
    start_arc = (-radius * (1.0-sinh), dh)
    end_arc = (-dv, radius * (1.0-sinv))
    segments = []
    if hs > 0.0:
        segments.append(((-ph, 0.0), (-ph+ah, 0.0), (-ph+ah+bch, 0.0), start_arc))
    if hs + vs < 2.0:
        angle = math.pi * 0.25 - (bh+bv) * 0.5
        sin_angle = math.sin(angle)
        one_minus_cos = 2.0 * math.sin(angle * 0.5) ** 2
        handle = radius * (2.0*one_minus_cos) / (
            math.sqrt(sin_angle*sin_angle+6.0*one_minus_cos)+sin_angle)
        mid_angle = -math.pi*0.25+(bh-bv)*0.5
        mid_cos, mid_sin = math.cos(mid_angle), math.sin(mid_angle)
        midpoint = (-radius+radius*mid_cos, radius+radius*mid_sin)
        tangents = ((cosh, sinh), (-mid_sin, mid_cos), (sinv, cosv))
        for p0, p3, t0, t1 in ((start_arc, midpoint, tangents[0], tangents[1]),
                               (midpoint, end_arc, tangents[1], tangents[2])):
            segments.append((p0, (p0[0]+handle*t0[0], p0[1]+handle*t0[1]),
                             (p3[0]-handle*t1[0], p3[1]-handle*t1[1]), p3))
    if vs > 0.0:
        segments.append((end_arc, (0.0, pv-av-bcv), (0.0, pv-av), (0.0, pv)))
    return ph, tuple(segments)


@lru_cache(maxsize=256)
def _cached_axis_path(width, height, radius, horizontal_smoothing, vertical_smoothing):
    path = QPainterPath()
    horizontal = _axis_corner_geometry(radius, horizontal_smoothing, vertical_smoothing,
                                       width * 0.5, height * 0.5)
    vertical = _axis_corner_geometry(radius, vertical_smoothing, horizontal_smoothing,
                                     height * 0.5, width * 0.5)
    if not horizontal[1]:
        path.addRect(QRectF(0.0, 0.0, width, height))
        return path
    path.moveTo(width-horizontal[0], 0.0)
    for turn, (ox, oy) in enumerate(((width, 0.0), (width, height),
                                     (0.0, height), (0.0, 0.0))):
        _, segments = vertical if turn % 2 else horizontal
        def point(value):
            x, y = value
            if turn == 1:
                x, y = -y, x
            elif turn == 2:
                x, y = -x, -y
            elif turn == 3:
                x, y = y, -x
            return ox+x, oy+y
        if turn:
            path.lineTo(*point(segments[0][0]))
        for _, p1, p2, p3 in segments:
            path.cubicTo(*point(p1), *point(p2), *point(p3))
    path.closeSubpath()
    return path


def continuous_rounded_path(rect: QRectF, radius: float,
                            smoothing: float = DEFAULT_SMOOTHING, *,
                            vertical_smoothing: float | None = None) -> QPainterPath:
    """Return a fresh path; empty dimensions produce an empty outline.

    Radius uses logical pixels. Smoothing is clamped to 0..1 and consumes
    (1+smoothing)*radius on each adjacent edge. When that exceeds half the
    shortest side, smoothing backs off before radius is capped. Explicit
    vertical_smoothing permits independent edge budgets without scaling the
    circle/curvature. Callers must share this outline for fill/stroke/clipping.
    """
    rect = QRectF(rect)
    width, height = rect.width(), rect.height()
    if (width <= 0.0 or height <= 0.0
            or not all(math.isfinite(v) for v in (rect.x(), rect.y(), width, height))):
        return QPainterPath()
    radius = _finite_clamp(radius, 0.0, min(width, height) * 0.5, 0.0)
    smoothing = _finite_clamp(smoothing, 0.0, 1.0, DEFAULT_SMOOTHING)
    # QPainterPath is mutable; callers may translate/setFillRule without changing
    # the reusable static geometry held by the bounded cache.
    if vertical_smoothing is None:
        path = QPainterPath(_cached_path(width, height, radius, smoothing))
    else:
        vertical_smoothing = _finite_clamp(vertical_smoothing, 0.0, 1.0, smoothing)
        if abs(vertical_smoothing-smoothing) < 1e-7:
            # Share the identical arithmetic/topology with the generic endpoint,
            # especially when a tiny width exhausts its smoothing budget.
            path = QPainterPath(_cached_path(width, height, radius,
                                             (smoothing+vertical_smoothing)*0.5))
        else:
            path = QPainterPath(_cached_axis_path(width, height, radius, smoothing, vertical_smoothing))
    path.translate(rect.x(), rect.y())
    return path


def panel_path(rect: QRectF, radius: float,
               smoothing: float = DEFAULT_SMOOTHING) -> QPainterPath:
    return continuous_rounded_path(rect, radius, smoothing)
