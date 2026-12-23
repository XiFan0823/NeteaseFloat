"""A shared, centred cover flip with a subtle, reversible perspective."""
import math

from PySide6.QtGui import QTransform


def flip_pose(progress, direction=1, start_scale=1.0, start_depth=0.0):
    progress = max(0.0, min(1.0, float(progress)))
    direction = -1 if direction < 0 else 1
    scale = abs(math.cos(math.pi * progress))
    # The next image is the other face of the same card, drawn upright.
    depth = .10 * direction * math.sin(math.pi * progress)
    if progress < .5:
        scale *= start_scale
        # An interrupted flip starts at its visible pose, including perspective.
        depth += start_depth * (1.0 - 2.0 * progress)
    else:
        depth = -depth
    return max(.015, scale), depth


def apply_flip_pose(painter, rect, pose):
    """Transform around the unchanged vertical axis through rect.center()."""
    scale, depth = pose
    center = rect.center()
    painter.translate(center)
    # map(x,y) = (scale*x,y)/(1+depth*x/half_width). The middle
    # vertical axis stays fixed; reversing depth mirrors the perspective.
    painter.setWorldTransform(QTransform(scale, 0., depth / max(1., rect.width()/2),
                                         0., 1., 0., 0., 0., 1.), True)
    painter.translate(-center)
