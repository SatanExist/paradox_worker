"""Run in the tools image. The reference is the unchanged libigl path."""
import numpy as np
from unittest.mock import patch

from studio_bridge import tools_ops as ops


def compare(v, f, directions):
    reference = ops._seen_faces(v, f, directions)
    for compact in (False, True):
        got = ops._native_seen_faces(v, f, directions, compact=compact)
        np.testing.assert_array_equal(got, reference)
    return reference


def test():
    # Occluder, duplicate, hidden triangle and a degenerate triangle.
    xy = np.array([[-1., -1.], [1., -1.], [0., 2.]])
    vertices = np.vstack([np.column_stack((xy, np.full(3, z))) for z in (0., .1)])
    faces = np.array([[0, 1, 2], [3, 4, 5], [3, 4, 5], [3, 3, 3]])
    with patch.object(ops, "_sphere", return_value=np.array([[0., 0., 1.]])):
        np.testing.assert_array_equal(compare(vertices, faces, 1), [False, True, True, True])
        # Only the off-axis sample of a libigl beam hits this tiny blocker.
        vertices[3:, :2] = xy * 1.e-6 + [1.e-5, 0.]
        assert not compare(vertices, faces[:2], 1)[0]
    rng = np.random.default_rng(42)
    compare(rng.normal(size=(1024, 3)), np.arange(1023).reshape(-1, 3), 32)
    try:
        ops._native_seen_faces(vertices, np.array([[0, 1, -1]]), 1)
    except RuntimeError as error:
        assert "index" in str(error)
    else:
        raise AssertionError("invalid index accepted")
    print("visibility masks, duplicate, degenerate, beam and bounds passed")


if __name__ == "__main__":
    test()
