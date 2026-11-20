from __future__ import annotations
import subprocess, threading, uuid
from contextlib import contextmanager
from pathlib import Path

class MediaError(RuntimeError):
    pass

_PROCS: set = set()
_PLOCK = threading.Lock()
_TL = threading.local()
_EPOCH = 0


def epoch() -> int:
    return _EPOCH


@contextmanager
def cancellable(ep: int | None = None):
    """Les ffmpeg lancés dans ce bloc s'arrêtent dès qu'un cancel_all() survient après `ep`."""
    _TL.ep = _EPOCH if ep is None else ep
    try:
        yield
    finally:
        _TL.ep = None


def _cancelled() -> bool:
    ep = getattr(_TL, "ep", None)
    return ep is not None and ep != _EPOCH


def cancel_all() -> int:
    global _EPOCH
    with _PLOCK:
        _EPOCH += 1
        procs = list(_PROCS)
    for p in procs:
        p.kill()
    return len(procs)


def run_ffmpeg(args: list[str], out: Path | None = None, fmt: str = "mp4", timeout: int = 1800) -> str:
    """out=None : sortie dans args (ex. `-f null -`). Sinon : refus d'écraser, écriture .part, rename."""
    part: Path | None = None
    tail: list[str] = []
    if out is not None:
        if out.exists():
            raise MediaError(f"refus d'écraser: {out}")
        part = out.with_name(f"{out.name}.{uuid.uuid4().hex[:8]}.part")  # unique : deux exécutions ne se marchent pas dessus
        tail = ["-f", fmt, str(part)]
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-n", *args, *tail]
    if _cancelled():
        raise MediaError("annulé")
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError as e:
        raise MediaError("ffmpeg introuvable") from e
    with _PLOCK:
        _PROCS.add(p)
        late = _cancelled()
    if late:
        p.kill()
    try:
        _, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        p.kill()
        p.communicate()
        if part:
            part.unlink(missing_ok=True)
        raise MediaError(f"ffmpeg timeout après {timeout}s") from e
    finally:
        with _PLOCK:
            _PROCS.discard(p)
    if _cancelled():
        if part:
            part.unlink(missing_ok=True)
        raise MediaError("annulé")
    if p.returncode or (part is not None and not part.exists()):
        if part:
            part.unlink(missing_ok=True)
        raise MediaError(err[-2000:])
    if part is not None:
        part.rename(out)
    return err

def duration(path: str) -> float:
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise MediaError(f"ffprobe indisponible : {e}") from e
    if r.returncode:
        raise MediaError(r.stderr[-500:])
    try:
        d = float(r.stdout.strip())
    except ValueError as e:
        raise MediaError(f"durée illisible : {r.stdout!r}") from e
    if d <= 0:
        raise MediaError(f"durée invalide : {d}")
    return d


def has_audio(path: str) -> bool:
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
           "-of", "csv=p=0", path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise MediaError(f"ffprobe indisponible : {e}") from e
    if r.returncode:
        raise MediaError(r.stderr[-500:])
    return bool(r.stdout.strip())
