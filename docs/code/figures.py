"""Common figure settings and utilities for the documentation."""

from math import sqrt
from typing import Any, Literal

from matplotlib.axes import Axes
from shapely import Point, affinity
from shapely.geometry.base import BaseGeometry

GM = (sqrt(5) - 1.0) / 2.0
W = 8.0
H = W * GM
SIZE = (W, H)

BLUE: Any = "#4c8ecf"
GRAY: Any = "#999999"
DARKGRAY: Any = "#333333"
YELLOW: Any = "#ffcc33"
GREEN: Any = "#339933"
RED: Any = "#ff3333"
BLACK: Any = "#000000"


def add_origin(
    ax: Axes,
    geom: BaseGeometry,
    origin: (
        Literal["center", "centroid"]
        | Point
        | tuple[float, float]
        | tuple[float, float, float]
    ),
) -> None:
    """Add an origin marker to a plot."""
    x, y = xy = affinity.interpret_origin(geom, origin, 2)
    ax.plot(x, y, "o", color=GRAY, zorder=1)
    ax.annotate(str(xy), xy=xy, ha="center", textcoords="offset points", xytext=(0, 8))


def set_limits(ax: Axes, x0: int, xN: int, y0: int, yN: int) -> None:
    """Set axis limits and ticks for a plot."""
    ax.set_xlim(x0, xN)
    ax.set_xticks(range(x0, xN + 1))
    ax.set_ylim(y0, yN)
    ax.set_yticks(range(y0, yN + 1))
    ax.set_aspect("equal")
