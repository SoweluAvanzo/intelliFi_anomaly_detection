"""Estimation helpers for the behavioural tests.

  * `fe_ols`: OLS with one absorbed fixed effect and cluster-robust covariance, one- or two-way;
  * `ols_lean`: the same numbers as `fe_ols` without a fixed effect, for samples too large to hold the
    score matrix;
  * `wls`: weighted least squares with the same covariance, and `mean_se`, a mean with its clustered
    standard error;
  * `twfe`: OLS with two absorbed fixed effects, removed by alternating projections;
  * `boot_ratio_diff`: bootstrap over accounts of a difference between two ratios of sums.

The two-way covariance is the one of Cameron, Gelbach and Miller: the sum of the two one-way matrices minus
the matrix clustered on the intersection. Every one-way matrix carries the factor G/(G-1) of its own number
of clusters and no other small-sample factor.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _codes(a):
    if isinstance(a, (list, tuple)):
        a = pd.MultiIndex.from_arrays(a)
    return pd.factorize(a)[0]


def _demean(v, g, ng):
    cnt = np.bincount(g, minlength=ng).astype(float)
    if v.ndim == 1:
        return v - (np.bincount(g, weights=v, minlength=ng) / cnt)[g]
    out = np.empty(v.shape, float)
    for j in range(v.shape[1]):
        out[:, j] = v[:, j] - (np.bincount(g, weights=v[:, j], minlength=ng) / cnt)[g]
    return out


def _meat(U, c):
    G = int(c.max()) + 1
    S = np.column_stack([np.bincount(c, weights=U[:, j], minlength=G) for j in range(U.shape[1])])
    return S.T @ S, G


def fe_ols(y, X, fe=None, cl=None, cl2=None, nested=True, names=None):
    """y on X with the fixed effect `fe` absorbed.

    Observations in fixed-effect cells of size one carry no information and are dropped. The covariance is
    clustered by `cl`, and by `cl2` as well when given. Without `cl` every observation is its own cluster.
    nested=True: the fixed-effect cells lie inside the clusters, so no degrees of freedom are taken for
    them; nested=False multiplies the covariance by (n-1)/(n-k-cells).
    Rows with a missing or infinite value in y or X are dropped."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    if X.ndim == 1:
        X = X[:, None]
    ok = np.isfinite(y) & np.isfinite(X).all(1)
    g = _codes(fe) if fe is not None else np.zeros(len(y), np.int64)
    if not ok.all():
        y, X, g = y[ok], X[ok], g[ok]
    cl = _codes(cl)[ok] if cl is not None else np.arange(len(y))
    cl2 = _codes(cl2)[ok] if cl2 is not None else None
    g = pd.factorize(g)[0]
    cnt = np.bincount(g)
    keep = cnt[g] > 1
    y, X, g, cl = y[keep], X[keep], pd.factorize(g[keep])[0], pd.factorize(cl[keep])[0]
    if cl2 is not None:
        cl2 = pd.factorize(cl2[keep])[0]
    n, k = X.shape
    ng = int(g.max()) + 1 if n else 0
    yt, Xt = _demean(y, g, ng), _demean(X, g, ng)
    XtX = Xt.T @ Xt
    XtXi = np.linalg.pinv(XtX)
    b = XtXi @ (Xt.T @ yt)
    e = yt - Xt @ b
    U = Xt * e[:, None]

    def V(c):
        M, G = _meat(U, c)
        adj = G / (G - 1.0)
        if not nested:
            adj *= (n - 1.0) / max(n - k - ng, 1.0)
        return XtXi @ M @ XtXi * adj, G

    Vc, G1 = V(cl)
    G2 = None
    if cl2 is not None:
        V2, G2 = V(cl2)
        V12, _ = V(pd.factorize(cl.astype(np.int64) * (int(cl2.max()) + 1) + cl2)[0])
        Vc = Vc + V2 - V12
    se = np.sqrt(np.clip(np.diag(Vc), 0, None))
    names = names or [f"x{j}" for j in range(k)]
    return {"coef": dict(zip(names, b.tolist())), "se": dict(zip(names, se.tolist())), "n": int(n),
            "cells": int(ng), "clusters": int(G1), "clusters2": (int(G2) if G2 else None),
            "ymean": float(y.mean()) if n else None, "V": Vc}


def wls(y, X, w=None, cl=None, cl2=None, names=None):
    """Weighted least squares of y on an intercept (not reported) and X, with cluster-robust covariance.

    The weights are taken as given (the dollars at stake, say), so a coefficient on a dummy variable is a
    difference between two weighted means. The covariance is the sandwich of the weighted scores, one- or
    two-way, with the factor G/(G-1) of each set of clusters. Without weights the numbers are those of
    fe_ols(y, X, cl=cl, cl2=cl2). Rows with a missing value or a weight that is not positive are dropped."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    if X.ndim == 1:
        X = X[:, None]
    w = np.ones(len(y)) if w is None else np.asarray(w, float)
    ok = np.isfinite(y) & np.isfinite(X).all(1) & np.isfinite(w) & (w > 0)
    c1 = _codes(cl)[ok] if cl is not None else np.arange(int(ok.sum()))
    c2 = _codes(cl2)[ok] if cl2 is not None else None
    y, X, w = y[ok], X[ok], w[ok]
    c1 = pd.factorize(c1)[0]
    n, k = X.shape
    sw = w.sum()
    ym = float(w @ y / sw)
    yt = y - ym
    Xt = X - (w @ X) / sw
    XtXi = np.linalg.pinv(Xt.T @ (Xt * w[:, None]))
    b = XtXi @ (Xt.T @ (w * yt))
    e = yt - Xt @ b
    U = Xt * (w * e)[:, None]

    def V(c):
        M, G = _meat(U, c)
        return XtXi @ M @ XtXi * (G / (G - 1.0)), G

    Vc, G1 = V(c1)
    G2 = None
    if c2 is not None:
        c2 = pd.factorize(c2)[0]
        V2, G2 = V(c2)
        V12, _ = V(pd.factorize(c1.astype(np.int64) * (int(c2.max()) + 1) + c2)[0])
        Vc = Vc + V2 - V12
    se = np.sqrt(np.clip(np.diag(Vc), 0, None))
    names = names or [f"x{j}" for j in range(k)]
    return {"coef": dict(zip(names, b.tolist())), "se": dict(zip(names, se.tolist())), "n": int(n),
            "cells": 1, "clusters": int(G1), "clusters2": (int(G2) if G2 else None), "ymean": ym, "V": Vc}


def mean_se(y, cl=None, cl2=None, w=None):
    """Mean of y, weighted by `w` when given, with its cluster-robust standard error (one- or two-way,
    the factor G/(G-1) on each set of clusters), and the number of rows. Missing values are dropped."""
    y = np.asarray(y, float)
    w = np.ones(len(y)) if w is None else np.asarray(w, float)
    ok = np.isfinite(y) & np.isfinite(w) & (w > 0)
    n = int(ok.sum())
    if n == 0:
        return float("nan"), float("nan"), 0
    c1 = pd.factorize(_codes(cl)[ok])[0] if cl is not None else np.arange(n)
    c2 = pd.factorize(_codes(cl2)[ok])[0] if cl2 is not None else None
    y, w = y[ok], w[ok]
    sw = w.sum()
    m = float(w @ y / sw)
    u = w * (y - m)

    def var(c):
        G = int(c.max()) + 1
        s = np.bincount(c, weights=u, minlength=G)
        return (float(s @ s) / sw ** 2 * (G / (G - 1.0))) if G > 1 else float("nan")

    v = var(c1)
    if c2 is not None:
        v = v + var(c2) - var(pd.factorize(c1.astype(np.int64) * (int(c2.max()) + 1) + c2)[0])
    return m, (float(np.sqrt(max(v, 0.0))) if np.isfinite(v) else float("nan")), n


def fmt(r, name, scale=1.0, digits=4):
    """Coefficient `name` of a result with its 95% interval, as text."""
    b, s = r["coef"][name] * scale, r["se"][name] * scale
    return f"{b:+.{digits}f} [{b-1.96*s:+.{digits}f}, {b+1.96*s:+.{digits}f}]"


def boot_ratio_diff(df, acct, num1, den1, num2, den2, B=500, seed=7):
    """Bootstrap over accounts of sum(num1)/sum(den1) - sum(num2)/sum(den2).

    Returns the point estimate, the 2.5th and 97.5th percentiles, both ratios and the number of accounts."""
    a = df.groupby(acct)[[num1, den1, num2, den2]].sum().to_numpy(float)
    tot = a.sum(0)
    r1, r2 = tot[0] / tot[1], tot[2] / tot[3]
    rng = np.random.default_rng(seed)
    A = len(a)
    out = np.empty(B)
    for i in range(B):
        w = np.bincount(rng.integers(0, A, A), minlength=A).astype(float)
        t = w @ a
        out[i] = t[0] / t[1] - t[2] / t[3]
    return r1 - r2, float(np.percentile(out, 2.5)), float(np.percentile(out, 97.5)), r1, r2, A


def ols_lean(y, X, cl, cl2=None, names=None, pair_unique=False):
    """OLS with an intercept (not reported) and cluster-robust covariance, one- or two-way.

    Gives the numbers of fe_ols(y, X, cl=..., cl2=...) without building the n-by-k score matrix.
    X is modified in place (its column means are removed); y is not. Rows must be complete.
    pair_unique=True: every (cl, cl2) pair occurs once, so the intersection term is the
    heteroskedasticity-robust matrix with the factor n/(n-1)."""
    y = np.asarray(y, np.float64)
    n, k = X.shape
    ym = float(y.mean())
    y = y - ym
    X -= X.mean(0)
    XtXi = np.linalg.pinv(X.T @ X)
    b = XtXi @ (X.T @ y)
    e = y - X @ b

    def V(c):
        c = pd.factorize(c)[0]
        G = int(c.max()) + 1
        S = np.empty((G, k))
        for j in range(k):
            S[:, j] = np.bincount(c, weights=X[:, j] * e, minlength=G)
        return XtXi @ (S.T @ S) @ XtXi * (G / (G - 1.0)), G

    Vc, G1 = V(cl)
    G2 = None
    if cl2 is not None:
        V2, G2 = V(cl2)
        if pair_unique:
            M = np.zeros((k, k))
            for i in range(0, n, 2_000_000):
                U = X[i:i + 2_000_000] * e[i:i + 2_000_000, None]
                M += U.T @ U
            V12 = XtXi @ M @ XtXi * (n / (n - 1.0))
        else:
            c1 = pd.factorize(cl)[0].astype(np.int64)
            c2 = pd.factorize(cl2)[0].astype(np.int64)
            V12, _ = V(c1 * (int(c2.max()) + 1) + c2)
        Vc = Vc + V2 - V12
    se = np.sqrt(np.clip(np.diag(Vc), 0, None))
    names = names or [f"x{j}" for j in range(k)]
    return {"coef": dict(zip(names, b.tolist())), "se": dict(zip(names, se.tolist())), "n": int(n),
            "cells": 1, "clusters": int(G1), "clusters2": (int(G2) if G2 else None), "ymean": ym}


def twfe(y, X, g1, g2, cl, names, tol=1e-7, max_iter=2000):
    """y on X with two fixed effects absorbed (`g1` and `g2`), covariance clustered by `cl`.

    Observations alone in a cell of either fixed effect are dropped, repeatedly, until none is left. The
    fixed effects are removed by alternating projections until no group mean exceeds `tol` in absolute
    value. The covariance carries the factor G/(G-1) only."""
    keep = np.ones(len(y), bool)
    while True:                                   # cells of size one carry no information
        a = pd.factorize(g1[keep])[0]
        b_ = pd.factorize(g2[keep])[0]
        ok = (np.bincount(a)[a] > 1) & (np.bincount(b_)[b_] > 1)
        if ok.all():
            break
        idx = np.flatnonzero(keep)
        keep[idx[~ok]] = False
    if not keep.any():
        raise ValueError("no observation is left after dropping fixed-effect cells of one")
    y = y[keep].astype(float)
    X = X[keep].astype(float)
    a = pd.factorize(g1[keep])[0]
    b_ = pd.factorize(g2[keep])[0]
    c = pd.factorize(cl[keep])[0]
    na, nb = np.bincount(a).astype(float), np.bincount(b_).astype(float)
    Z = np.column_stack([y, X])
    for it in range(max_iter):
        mx = 0.0
        for j in range(Z.shape[1]):
            m1 = (np.bincount(a, weights=Z[:, j]) / na)[a]
            Z[:, j] -= m1
            m2 = (np.bincount(b_, weights=Z[:, j]) / nb)[b_]
            Z[:, j] -= m2
            mx = max(mx, float(np.abs(m1).max()), float(np.abs(m2).max()))
        if mx < tol:
            break
    yt, Xt = Z[:, 0], Z[:, 1:]
    XtXi = np.linalg.pinv(Xt.T @ Xt)
    b = XtXi @ (Xt.T @ yt)
    e = yt - Xt @ b
    G = int(c.max()) + 1
    Sx = np.column_stack([np.bincount(c, weights=Xt[:, j] * e, minlength=G)
                          for j in range(Xt.shape[1])])
    V = XtXi @ (Sx.T @ Sx) @ XtXi * G / (G - 1.0)
    se = np.sqrt(np.diag(V))
    return {"coef": dict(zip(names, b.tolist())), "se": dict(zip(names, se.tolist())),
            "n": len(yt), "clusters": G, "iterations": it + 1,
            "accounts_fe": int(a.max()) + 1, "cells_fe": int(b_.max()) + 1}
