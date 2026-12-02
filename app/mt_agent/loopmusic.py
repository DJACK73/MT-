"""Boucle de musique : point de jonction trouvé par auto-similarité (numpy), rendu par ffmpeg."""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .ffx import run_ffmpeg

SR = 44100       # rendu
ASR = SR // 2    # analyse (mono)
HOP = 256        # image d'analyse = 11,6 ms
WIN = 1024
WSEC = 3.0       # fenêtre comparée avant chaque point de jonction
MAXDUR = 600
MINRHY = 0.45


def decode(src: Path) -> np.ndarray:
    try:
        p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(src), "-vn", "-ac", "2",
                            "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"décodage impossible: {e}") from e
    n = len(p.stdout) // 8 * 8
    if p.returncode or not n:
        raise ValueError("décodage impossible")
    return np.frombuffer(p.stdout[:n], dtype="<f4").reshape(-1, 2)


def features(m: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """m : mono à ASR. Retourne (log-énergie par bande (n, B), rms (n,))."""
    n = 1 + (len(m) - WIN) // HOP
    if n < 200:
        raise ValueError("musique trop courte")
    edges = np.unique(np.geomspace(2, WIN // 2, 25).astype(int))
    win = np.hanning(WIN).astype(np.float32)
    F = np.empty((n, len(edges) - 1), np.float32)
    rms = np.empty(n, np.float32)
    for i in range(0, n, 4096):
        j = min(n, i + 4096)
        fr = m[np.arange(WIN)[None, :] + HOP * np.arange(i, j)[:, None]] * win
        mag = np.abs(np.fft.rfft(fr, axis=1)) ** 2
        F[i:j] = np.log(np.add.reduceat(mag, edges[:-1], axis=1)[:, : len(edges) - 1] + 1e-8)
        rms[i:j] = np.sqrt((fr ** 2).mean(1))
    return F - F.mean(0), rms


def find_loop(m: np.ndarray) -> tuple[int, int, float, float]:
    """Retourne (a, b, rythme, timbre) : la musique rejouée de a à b puis de nouveau à a.
    Le choix repose d'abord sur le rythme (attaques) des 3 s qui précèdent chaque point, puis un peu sur le timbre."""
    F, rms = features(m)
    n = len(F)
    W = int(WSEC * ASR / HOP)
    ds = 6
    flux = np.zeros(n, np.float32)
    flux[1:] = np.maximum(F[1:] - F[:-1], 0).sum(1)
    lo_a, hi_a = W, max(W + 1, int(0.4 * n))
    lo_b, hi_b = max(int(0.5 * n), W), n - 1
    st = max(4, -(-(max(hi_a - lo_a, hi_b - lo_b)) // 2500))
    ia, ib = np.arange(lo_a, hi_a, st), np.arange(lo_b, hi_b, st)
    if not len(ia) or not len(ib):
        raise ValueError("musique trop courte")

    def unit(V):
        V = V - V.mean(1, keepdims=True)
        return V / (np.linalg.norm(V, axis=1, keepdims=True) + 1e-9)

    def rvec(idx):
        return unit(np.stack([flux[e - W:e] for e in idx]))

    def tvec(idx):
        return unit(np.stack([F[e - W:e:ds].ravel() for e in idx]))

    rhy = rvec(ia) @ rvec(ib).T
    tim = tvec(ia) @ tvec(ib).T
    r = np.convolve(rms, np.ones(3) / 3, mode="same")
    med = float(np.median(r)) or 1e-6
    pen = 0.1 * np.minimum(2.0, (r[ia][:, None] + r[ib][None, :]) / (2 * med))
    L = ib[None, :] - ia[:, None]
    lmin = int(min(8.0, 0.5 * n * HOP / ASR) * ASR / HOP)
    score = rhy + 0.25 * tim - pen + 0.05 * L / n
    score[L < lmin] = -np.inf
    i, j = np.unravel_index(int(np.argmax(score)), score.shape)
    if not np.isfinite(score[i, j]):
        raise ValueError("aucun point de boucle possible")
    a, b = int(ia[i]), int(ib[j])
    ra = np.arange(max(W, a - st), min(n - 1, a + st) + 1)       # affinage image par image
    rb = np.arange(max(W, b - st), min(n - 1, b + st) + 1)
    fine = rvec(ra) @ rvec(rb).T
    fine[(rb[None, :] - ra[:, None]) < lmin] = -np.inf
    p, q = np.unravel_index(int(np.argmax(fine)), fine.shape)
    a, b = int(ra[p]), int(rb[q])
    return a, b, float(fine[p, q]), float((tvec([a]) @ tvec([b]).T)[0, 0])


def make_loop(src: Path, out: Path, seconds: float, fade: float = 3.0) -> dict:
    y = decode(src)
    dur = len(y) / SR
    if dur < 8:
        raise ValueError("musique trop courte (8 s minimum)")
    if dur > MAXDUR:
        raise ValueError(f"musique trop longue ({MAXDUR} s maximum)")
    m = y.mean(1)
    m = m[: len(m) // 2 * 2].reshape(-1, 2).mean(1).astype(np.float32)
    a, b, rhy, tim = find_loop(m)
    if rhy < MINRHY:
        raise ValueError(f"pas de point de boucle propre (rythme {rhy:.2f} < {MINRHY}, timbre {tim:.2f})")
    a_s, b_s = a * HOP * 2, b * HOP * 2
    similar = tim >= 0.85
    c = int((0.4 if similar else 1.0) * SR)
    head = y[:b_s].copy()
    t = np.linspace(0.0, 1.0, c, dtype=np.float32)[:, None]
    w_in, w_out = (t, 1 - t) if similar else (np.sin(t * np.pi / 2), np.cos(t * np.pi / 2))
    head[b_s - c:b_s] = y[b_s - c:b_s] * w_out + y[a_s - c:a_s] * w_in
    f = min(fade, seconds / 2)
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "head.f32"
        head.astype("<f4").tofile(raw)
        af = (f"aloop=loop=-1:size={b_s - a_s}:start={a_s},atrim=duration={seconds},"
              f"afade=t=out:st={seconds - f}:d={f}")
        run_ffmpeg(["-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw), "-af", af,
                    "-vn", "-c:a", "aac", "-b:a", "192k"], out, "mp4", timeout=3600)
    return {"loop_start": round(a_s / SR, 2), "loop_end": round(b_s / SR, 2), "similarity": round(rhy, 3), "timbre": round(tim, 3)}
