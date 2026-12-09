"""The other half of the distance check. Turning diagonals (game_turn) and smoothing steps (game_steps) asked only how
far the cut is from the original. A corner could then slide off a blade's edge onto its flat: the cut still lay on the
original, and the blade's edge had nothing over it (the knight's sword at 5k, 2026-12-02). Here points spread over the
original know the cut's triangle nearest them, and a local change (a corner moved, a diagonal turned) is taken only when
the points it stands for stay as covered as they were: two-sided Hausdorff distance checked locally, as in Hu et al.
2017 (error-bounded remeshing) and Hoppe et al. 1993. Points facing away from their triangle (an inner sheet left out
on purpose) don't count. Deterministic: the points come from a fixed sequence (R2), no random numbers.

Checked 2026-12-03, noticeable %, without -> with: knight 5k 9.26 -> 6.60, armor 5k 17.09 -> 15.77, 20k about the same,
computer 5k 13.19 -> 13.40, chest 5k 8.19 -> 8.38. By eye: the sword straight, the armor's horns and elbow plate back, a
see-through gap at the chest's spike gone; small worse spots on the truck's mirror (5k) and the bookshelf (500).
PER_TRIANGLE, FLOOR and AWAY were taken without tuning.
"""
from __future__ import annotations

import numpy as np

PER_TRIANGLE = 40  # points of the original for each triangle of the cut...
MOST = 800_000  # ...but no more than this
AWAY = -0.3
FLOOR = 1e-4  # of the model's size: the slack game_steps has the other way


def d2_tri(P, A, B, C):
    """Squared distance point -> triangle, vectorised."""
    ab, ac, ap = B - A, C - A, P - A

    def dot(x, y):
        return (x * y).sum(-1)

    def seg(D, q):
        return ((q - np.clip(dot(q, D) / np.maximum(dot(D, D), 1e-30), 0, 1)[..., None] * D) ** 2).sum(-1)

    d1, d2 = dot(ab, ap), dot(ac, ap)
    bp, cp = P - B, P - C
    d3, d4, d5, d6 = dot(ab, bp), dot(ac, bp), dot(ab, cp), dot(ac, cp)
    va, vb, vc = d3 * d6 - d5 * d4, d5 * d2 - d1 * d6, d1 * d4 - d3 * d2
    edge = np.minimum(np.minimum(seg(ab, ap), seg(ac, ap)), seg(C - B, bp))
    n = np.cross(ab, ac)
    nn = dot(n, n)
    inside = (va > 0) & (vb > 0) & (vc > 0) & (nn > 1e-30)
    return np.where(inside, dot(n, ap) ** 2 / np.maximum(nn, 1e-30), edge)


class Cover:
    """The original's points (P) and, for each triangle of the cut, which of them it stands for (by)."""

    def __init__(self, o, X, G):
        import igl

        cross = np.cross(o.V[o.F[:, 1]] - o.V[o.F[:, 0]], o.V[o.F[:, 2]] - o.V[o.F[:, 0]])
        cum = np.cumsum(np.linalg.norm(cross, axis=1))
        n = min(MOST, max(200_000, PER_TRIANGLE * len(G)))
        f = np.minimum(np.searchsorted(cum, (np.arange(n) + 0.5) / n * cum[-1]), len(o.F) - 1)
        u, v = (np.arange(n) * 0.7548776662466927) % 1, (np.arange(n) * 0.5698402909980532) % 1
        s = np.sqrt(u)
        w = np.c_[1 - s, s * (1 - v), s * v]
        P = np.einsum("ij,ijk->ik", w, o.V[o.F[f]])
        t = igl.point_mesh_squared_distance(P, np.ascontiguousarray(X), np.ascontiguousarray(G))[1]
        c = np.cross(X[G[t, 1]] - X[G[t, 0]], X[G[t, 2]] - X[G[t, 0]])
        c /= np.maximum(np.linalg.norm(c, axis=1, keepdims=True), 1e-20)
        ok = (o.n[f] * c).sum(1) > AWAY
        self.P, t, self.floor2 = P[ok], t[ok], (FLOOR * o.size) ** 2
        order = np.argsort(t, kind="stable")
        at = np.searchsorted(t[order], np.arange(len(G) + 1))
        self.by = [order[at[k]:at[k + 1]] for k in range(len(G))]

    def ring(self, X, G, ids, v, place, slack):
        """Corner v moved to place: do the points of its triangles `ids` stay covered? (points, new owners) or None."""
        pts = np.concatenate([self.by[i] for i in ids]).astype(np.int64)
        if not len(pts):
            return pts, pts
        P = self.P[pts][:, None]
        T = X[G[ids]]
        N = T.copy()
        N[G[ids] == v] = place
        old = d2_tri(P, T[None, :, 0], T[None, :, 1], T[None, :, 2]).min(1)
        new = d2_tri(P, N[None, :, 0], N[None, :, 1], N[None, :, 2])
        if new.min(1).max() > max(old.max() * slack ** 2, self.floor2):
            return None
        return pts, ids[new.argmin(1)]

    def give(self, ids, pts, owner):
        """The points go to their new triangles (ring's answer), once the move is taken."""
        for i in ids:
            self.by[i] = pts[owner == i]

    def pairs(self, V, base, ts, o1, o2, n1, n2, slack=1.1):
        """For each pair turned (triangles o1, o2 -> n1, n2): do the points it stands for stay covered?"""
        good = np.ones(len(ts), bool)
        own = [np.concatenate([self.by[base + a], self.by[base + b]]) for a, b in ts.tolist()]
        k = np.repeat(np.arange(len(ts)), [len(x) for x in own])
        if not len(k):
            return good
        P = self.P[np.concatenate(own).astype(np.int64)]

        def d(T):
            return d2_tri(P, V[T[k, 0]], V[T[k, 1]], V[T[k, 2]])

        old, new = np.minimum(d(o1), d(o2)), np.minimum(d(n1), d(n2))
        mo, mn = np.zeros(len(ts)), np.zeros(len(ts))
        np.maximum.at(mo, k, old)
        np.maximum.at(mn, k, new)
        return mn <= np.maximum(mo * slack ** 2, self.floor2)

    def turned(self, V, base, t1, t2, a, b):
        """Triangles t1 and t2 now have corners a and b: share their points out again."""
        pts = np.concatenate([self.by[base + t1], self.by[base + t2]]).astype(np.int64)
        P, A, B = self.P[pts], V[list(a)], V[list(b)]
        first = d2_tri(P, A[0], A[1], A[2]) <= d2_tri(P, B[0], B[1], B[2])
        self.by[base + t1], self.by[base + t2] = pts[first], pts[~first]
