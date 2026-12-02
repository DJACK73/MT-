from __future__ import annotations

import threading
from . import avtools
from . import loopmusic
from .export import Look, export_clips, export_plan
from .clean import plan_clean, run_clean, size_of
from .preview import preview_clip
import hashlib
from pathlib import Path
from .approval import PlanError, approve, is_approved, plan_id, save_plan
from .avtools import extract_audio, remove_audio, stack_videos
from .cmd import scan_video
from .manual import manual_plan
from .compose import letter
from .fit import window_flag
from .models import Options, Plan
from .paths import ensure_outside_inbox
from .ffx import MediaError, cancel_all, cancellable, epoch, duration as media_duration
from .compose import compose_plan
from .selection import select_scenes
from .thumbs import make_thumbnails


def _dir(root: Path) -> Path:
    return root / "workspace" / "plans"


def _path(root: Path, name: str) -> Path:
    if Path(name).name != name or not name.endswith(".json"):
        raise PlanError(f"nom de plan invalide: {name!r}")
    p = _dir(root) / name
    if not p.is_file():
        raise PlanError(f"plan introuvable: {name}")
    return p


def _load(root: Path, name: str) -> Plan:
    return Plan.model_validate_json(_path(root, name).read_text())


def _save_or_open(new: Plan, d: Path) -> Path:
    target = d / f"{plan_id(new)}.{new.status}.json"
    return target if target.exists() else save_plan(new, d)


def list_plans(root: Path) -> list[dict]:
    d = _dir(root)
    if not d.is_dir():
        return []
    files = sorted((x for x in d.iterdir() if x.is_file() and x.suffix == ".json"),
                   key=lambda x: x.stat().st_mtime, reverse=True)
    out: list[dict] = []
    for p in files:
        try:
            pl = Plan.model_validate_json(p.read_text())
        except (ValueError, OSError):
            continue
        out.append({"name": p.name, "status": pl.status, "sources": [Path(s.path).stem for s in pl.sources],
                    "selected": sum(s.selected for s in pl.scenes), "total": len(pl.scenes)})
    return out


def get_plan(root: Path, name: str) -> dict:
    plan = _load(root, name)
    lo = plan.options.min_scene_seconds
    mx = plan.options.max_scene_seconds
    hi = float("inf") if mx is None else mx
    ids = [s.id for s in plan.sources]
    rank = {n: r for r, (n, _) in enumerate(plan.chosen(), 1)}
    scenes = []
    for i, sc in enumerate(plan.scenes, 1):
        dur = sc.end - sc.start
        scenes.append({"n": i, "duration": round(dur, 3), "selected": sc.selected, "rank": rank.get(i),
                       "flag": window_flag(dur, lo, hi),
                       "source": letter(ids.index(sc.source_id)) if len(ids) > 1 and sc.source_id in ids else None})
    return {"name": name, "status": plan.status, "approved": is_approved(plan),
            "order": [n for n, _ in plan.chosen()],
            "kept_seconds": round(sum(s.end - s.start for _, s in plan.chosen()), 3), "scenes": scenes}


def apply_selection(root: Path, name: str, order: list[int]) -> dict:
    plan = _load(root, name)
    if not order:
        raise PlanError("aucune scène cochée")
    new = select_scenes(plan, ",".join(map(str, order)))
    if new.content_hash() == plan.content_hash():
        return {"name": name, "changed": False}
    return {"name": _save_or_open(new, _dir(root)).name, "changed": True}


def approve_plan(root: Path, name: str) -> dict:
    return {"name": _save_or_open(approve(_load(root, name)), _dir(root)).name}


def thumbnail(root: Path, name: str, n: int) -> Path | None:
    plan = _load(root, name)
    if not 1 <= n <= len(plan.scenes):
        raise PlanError(f"scène hors limites: {n}")
    return make_thumbnails(plan, root)[n - 1]


_VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
_TOOLS = {"audio": (extract_audio, ".m4a"), "muet": (remove_audio, "-muet.mp4")}


def _vdir(root: Path) -> Path:
    d = root / "inbox" / "videos"
    return d if d.is_dir() else root / "inbox"


def list_inbox(root: Path) -> list[str]:
    d = _vdir(root)
    if not d.is_dir():
        return []
    return sorted(x.name for x in d.iterdir() if x.is_file() and x.suffix.lower() in _VIDEO_EXT)


def run_tool(root: Path, name: str, tool: str) -> dict:
    if tool not in _TOOLS:
        raise ValueError(f"outil inconnu: {tool}")
    src = _vdir(root) / name
    if Path(name).name != name or src.suffix.lower() not in _VIDEO_EXT or not src.is_file():
        raise ValueError(f"vidéo invalide: {name}")
    fn, tail = _TOOLS[tool]
    out = ensure_outside_inbox(root / "output" / tool / (src.stem + tail), root)
    out.parent.mkdir(parents=True, exist_ok=True)
    with cancellable():
        fn(src, out)
    return {"out": f"{tool}/{out.name}", "tool": tool}


def video_path(root: Path, name: str) -> Path:
    src = _vdir(root) / name
    if Path(name).name != name or src.suffix.lower() not in _VIDEO_EXT or not src.is_file():
        raise ValueError(f"vidéo invalide: {name}")
    return src


def run_split(root: Path, name: str, points: list[float]) -> dict:
    src = video_path(root, name)
    if not 1 <= len(points) <= 20:
        raise ValueError("1 à 20 repères attendus")
    total = media_duration(str(src))
    if total <= 0 or not all(0 < p < total for p in points):
        raise ValueError("repères hors de la vidéo")
    cuts = [0.0, *points, total]
    if any(b - a < 0.05 for a, b in zip(cuts, cuts[1:])):
        raise ValueError("repères trop proches ou non croissants")
    tag = hashlib.sha1(",".join(f"{p:.3f}" for p in points).encode()).hexdigest()[:6]
    outs = [ensure_outside_inbox(root / "output" / "clips" / f"{src.stem}_{tag}_{i}.mp4", root) for i in range(1, len(cuts))]
    for o in outs:
        if o.exists():
            raise ValueError(f"déjà coupée à ces endroits: clips/{o.name}")
    outs[0].parent.mkdir(parents=True, exist_ok=True)
    done = []
    try:
        with cancellable():
            for o, a, b in zip(outs, cuts, cuts[1:]):
                avtools.split_clip(src, o, a, b - a)
                done.append(o)
    except Exception:
        for o in done:
            o.unlink(missing_ok=True)
        raise
    return {"out": [f"clips/{o.name}" for o in outs], "tool": "split"}


def music_path(root: Path, name: str) -> Path:
    src = _mdir(root) / name
    if Path(name).name != name or src.suffix.lower() not in (_AUDIO_EXT | _VIDEO_EXT) or not src.is_file():
        raise ValueError(f"musique invalide: {name}")
    return src


def run_split_music(root: Path, name: str, points: list[float]) -> dict:
    src = music_path(root, name)
    if not 1 <= len(points) <= 20:
        raise ValueError("1 à 20 repères attendus")
    total = media_duration(str(src))
    if total <= 0 or not all(0 < p < total for p in points):
        raise ValueError("repères hors de la musique")
    cuts = [0.0, *points, total]
    if any(b - a < 0.05 for a, b in zip(cuts, cuts[1:])):
        raise ValueError("repères trop proches ou non croissants")
    tag = hashlib.sha1(",".join(f"{p:.3f}" for p in points).encode()).hexdigest()[:6]
    outs = [ensure_outside_inbox(root / "output" / "audio" / f"{src.stem}_{tag}_{i}.m4a", root) for i in range(1, len(cuts))]
    for o in outs:
        if o.exists():
            raise ValueError(f"déjà coupée à ces endroits: audio/{o.name}")
    outs[0].parent.mkdir(parents=True, exist_ok=True)
    done = []
    try:
        with cancellable():
            for o, a, b in zip(outs, cuts, cuts[1:]):
                avtools.split_audio(src, o, a, b - a)
                done.append(o)
    except Exception:
        for o in done:
            o.unlink(missing_ok=True)
        raise
    return {"out": [f"audio/{o.name}" for o in outs], "tool": "split"}


def run_join_music(root: Path, names: list) -> dict:
    if not isinstance(names, list) or not 2 <= len(names) <= 4 or not all(isinstance(n, str) for n in names):
        raise ValueError("2 à 4 musiques attendues")
    srcs = [music_path(root, n) for n in names]
    tag = hashlib.sha1("|".join(f"{s.name}:{s.stat().st_size}" for s in srcs).encode()).hexdigest()[:6]
    out = ensure_outside_inbox(root / "output" / "audio" / f"colle_{tag}.m4a", root)
    if out.exists():
        raise ValueError(f"déjà collée dans cet ordre: audio/{out.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with cancellable():
        avtools.join_audio(srcs, out)
    return {"out": f"audio/{out.name}", "tool": "join"}


def run_loop_music(root: Path, name: str, seconds) -> dict:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 10 <= seconds <= 900:
        raise ValueError("durée attendue : 10 à 900 secondes")
    src = music_path(root, name)
    tag = hashlib.sha1(f"{src.name}:{src.stat().st_size}:{int(seconds)}".encode()).hexdigest()[:6]
    out = ensure_outside_inbox(root / "output" / "audio" / f"boucle_{tag}.m4a", root)
    if out.exists():
        raise ValueError(f"déjà créée : audio/{out.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with cancellable():
        info = loopmusic.make_loop(src, out, float(seconds))
    return {"out": f"audio/{out.name}", "tool": "loop", **info}


def output_path(root: Path, rel: str) -> Path:
    base = (root / "output").resolve()
    p = (base / rel).resolve()
    if p == base or not p.is_relative_to(base) or p.suffix.lower() not in (_AUDIO_EXT | _VIDEO_EXT) or not p.is_file():
        raise ValueError(f"fichier invalide: {rel}")
    return p


def list_outputs(root: Path) -> list:
    base = root / "output"
    if not base.is_dir():
        return []
    fs = [p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in (_AUDIO_EXT | _VIDEO_EXT)]
    fs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [str(p.relative_to(base)) for p in fs[:300]]


_XJOB: dict = {}


def get_cropjob() -> dict:
    with _LOCK:
        return dict(_XJOB)


def start_crop(root: Path, names, side: str, pct) -> dict:
    if not isinstance(names, list) or not 1 <= len(names) <= 50 or not all(isinstance(n, str) for n in names):
        raise ValueError("names: liste de 1 à 50 vidéos attendue")
    if side not in ("gauche", "droite"):
        raise ValueError("côté: gauche ou droite attendu")
    if not _isn(pct) or not 1 <= pct <= 70:
        raise ValueError("largeur: nombre entre 1 et 70 (%) attendu")
    srcs = [video_path(root, n) for n in names]
    outs = [ensure_outside_inbox(root / "output" / "recadre" / f"{s.stem}_sans-visage.mp4", root) for s in srcs]
    if len({o.name for o in outs}) != len(outs):
        raise ValueError("vidéo en double")
    dup = [o.name for o in outs if o.exists()]
    if dup:
        raise ValueError("existe déjà: " + ", ".join(dup))
    with _LOCK:
        if "running" in (_CJOB.get("state"), _JOB.get("state"), _XJOB.get("state")):
            raise PlanError("une tâche est déjà en cours")
        _XJOB.clear()
        _XJOB.update(state="running", done=0, total=len(srcs), current=names[0])
    ep0 = epoch()

    def work() -> None:
        res: list = []
        errs: list = []
        for k, (n, s, o) in enumerate(zip(names, srcs, outs)):
            with _LOCK:
                _XJOB.update(done=k, current=n)
            try:
                o.parent.mkdir(parents=True, exist_ok=True)
                with cancellable(ep0):
                    avtools.crop_video(s, o, side, float(pct))
                res.append(f"recadre/{o.name}")
            except Exception as e:
                errs.append(f"{n}: {str(e)[-200:]}")
                if "annulé" in str(e):
                    break
        with _LOCK:
            _XJOB.clear()
            _XJOB.update(state="done", done=len(res), total=len(srcs), results=res, errors=errs)

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


def cancel_jobs() -> dict:
    return {"cancelled": cancel_all()}


def run_stack(root: Path, names: list[str], mode: str, fit: str = "ajuster") -> dict:
    if not isinstance(names, list):
        raise ValueError("videos: liste attendue")
    if fit not in avtools.STACK_FITS:
        raise ValueError(f"cadrage inconnu: {fit}")
    if mode not in avtools.STACK_MODES:
        raise ValueError(f"disposition inconnue: {mode}")
    srcs = []
    for n in names:
        if not isinstance(n, str):
            raise ValueError(f"vidéo invalide: {n}")
        s = _vdir(root) / n
        if Path(n).name != n or s.suffix.lower() not in _VIDEO_EXT or not s.is_file():
            raise ValueError(f"vidéo invalide: {n}")
        srcs.append(s)
    tag = "-remplir" if fit == "remplir" and mode in avtools.FIT_MODES else ""
    base = "__".join(s.stem[:40] for s in srcs)
    out = ensure_outside_inbox(root / "output" / "collage" / f"{base}-{mode}{tag}.mp4", root)
    out.parent.mkdir(parents=True, exist_ok=True)
    with cancellable():
        stack_videos(srcs, out, mode, fit)
    return {"out": f"collage/{out.name}", "tool": "stack"}


def _plans(root: Path) -> list[tuple[Path, Plan]]:
    d = _dir(root)
    if not d.is_dir():
        return []
    out: list[tuple[Path, Plan]] = []
    for p in sorted((x for x in d.iterdir() if x.is_file() and x.suffix == ".json"),
                    key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            out.append((p, Plan.model_validate_json(p.read_text())))
        except (ValueError, OSError):
            continue
    return out


def list_videos(root: Path) -> list[dict]:
    cut = {Path(s.path).name for _, pl in _plans(root) for s in pl.sources}
    return [{"n": n, "cut": n in cut} for n in list_inbox(root)]


def run_cut(root: Path, name: str, threshold: float, min_s: float, max_s: float | None,
            framing: str = "blur_pad") -> dict:
    src = _vdir(root) / name
    if Path(name).name != name or src.suffix.lower() not in _VIDEO_EXT or not src.is_file():
        raise ValueError(f"vidéo invalide: {name}")
    if max_s is not None and max_s < min_s:
        raise ValueError("max doit être >= min")
    opt = Options(threshold=threshold, min_scene_seconds=min_s, max_scene_seconds=max_s, framing=framing)
    try:
        rel = str(src.resolve().relative_to(root.resolve()))
    except ValueError:
        rel = str(src.resolve())
    for p, pl in _plans(root):
        if len(pl.sources) == 1 and pl.sources[0].path == rel and pl.options == opt:
            return {"name": p.name, "reused": True, "scenes": len(pl.scenes)}
    plan = scan_video(src, root, opt)
    d = ensure_outside_inbox(_dir(root), root)
    d.mkdir(parents=True, exist_ok=True)
    return {"name": save_plan(plan, d).name, "reused": False, "scenes": len(plan.scenes)}


def _cut_other(root: Path, name: str, mode: str, spans: str) -> dict:
    src = _vdir(root) / name
    if Path(name).name != name or src.suffix.lower() not in _VIDEO_EXT or not src.is_file():
        raise ValueError(f"vidéo invalide: {name}")
    if mode == "manual" and not spans.strip():
        raise ValueError("plages vides")
    plan = manual_plan(src, root, spans if mode == "manual" else None)
    d = ensure_outside_inbox(_dir(root), root)
    d.mkdir(parents=True, exist_ok=True)
    before = {p.name for p, _ in _plans(root)}
    got = _save_or_open(plan, d).name
    return {"name": got, "reused": got in before, "scenes": len(plan.scenes)}


def _isn(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def get_cutjob() -> dict:
    with _LOCK:
        return dict(_CJOB)


def start_cut(root: Path, names, mode, threshold, min_s, max_s, framing, spans) -> dict:
    if not isinstance(names, list) or not 1 <= len(names) <= 50 or not all(isinstance(n, str) for n in names):
        raise ValueError("names: liste de 1 à 50 vidéos attendue")
    if mode not in ("auto", "manual", "whole"):
        raise ValueError(f"mode inconnu: {mode}")
    if not isinstance(spans, str):
        raise ValueError("spans: texte attendu")
    if mode == "manual" and (len(names) != 1 or not spans.strip()):
        raise ValueError("manuel: une seule vidéo et des plages attendues")
    if mode == "auto" and (not _isn(threshold) or not _isn(min_s) or not (max_s is None or _isn(max_s))
                           or not isinstance(framing, str)):
        raise ValueError("auto: threshold, min, max (ou null) et framing attendus")
    with _LOCK:
        if _CJOB.get("state") == "running":
            raise PlanError("une découpe est déjà en cours")
        if _JOB.get("state") == "running":
            raise PlanError("un export est en cours : attends sa fin")
        _CJOB.clear()
        _CJOB.update(state="running", done=0, total=len(names), current=names[0])

    ep0 = epoch()

    def work() -> None:
        res: list = []
        errs: list = []
        last = ""
        for k, n in enumerate(names):
            with _LOCK:
                _CJOB.update(done=k, current=n)
            try:
                with cancellable(ep0):
                    r = (run_cut(root, n, threshold, min_s, max_s, framing) if mode == "auto"
                         else _cut_other(root, n, mode, spans))
                res.append({"video": n, **r})
                last = r["name"]
            except Exception as e:
                errs.append(f"{n}: {e}")
                if "annulé" in str(e):
                    break
        with _LOCK:
            _CJOB.clear()
            _CJOB.update(state="done", done=len(names), total=len(names), results=res, errors=errs, last=last)

    threading.Thread(target=work, daemon=True).start()
    return {"started": True}


def compose(root: Path, items) -> dict:
    if not isinstance(items, list) or not 1 <= len(items) <= 500:
        raise ValueError("items: liste de 1 à 500 scènes attendue")
    names: list[str] = []
    order: list[tuple[int, int]] = []
    for it in items:
        if (not isinstance(it, dict) or not isinstance(it.get("plan"), str)
                or isinstance(it.get("n"), bool) or not isinstance(it.get("n"), int)):
            raise ValueError("item invalide: {plan, n} attendu")
        if it["plan"] not in names:
            names.append(it["plan"])
        order.append((names.index(it["plan"]), it["n"]))
    plan = compose_plan([_load(root, n) for n in names], order)
    d = ensure_outside_inbox(_dir(root), root)
    d.mkdir(parents=True, exist_ok=True)
    return {"name": save_plan(plan, d).name}


_JOB: dict = {"state": "idle"}
_CJOB: dict = {"state": "idle"}
_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_QUALITY = {"normal": 20, "haute": 16}
_AUDIO_EXT = {".m4a", ".mp3", ".wav", ".ogg", ".flac", ".aac"}


def _mdir(root: Path) -> Path:
    d = root / "inbox" / "musique"
    return d if d.is_dir() else root / "music"


def list_music(root: Path) -> list:
    d = _mdir(root)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix.lower() in (_AUDIO_EXT | _VIDEO_EXT))


def _music_file(root: Path, m: str) -> str:
    """Chemin (relatif à la racine) de la musique ; une vidéo est convertie en audio (cache, jamais écrasé)."""
    p = _mdir(root) / m
    if p.suffix.lower() not in _VIDEO_EXT:
        return p.relative_to(root).as_posix()
    o = root / "workspace" / "previews" / "musique" / f"{p.stem}-{p.stat().st_size}.m4a"
    ensure_outside_inbox(o, root)
    if not o.exists():
        o.parent.mkdir(parents=True, exist_ok=True)
        extract_audio(p, o)
    return o.relative_to(root).as_posix()


def _num(o: dict, k: str, d: float, lo: float, hi: float) -> float:
    v = o.get(k, d)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ValueError(f"{k}: nombre entre {lo:g} et {hi:g} attendu")
    return float(v)


def _flag(o: dict, k: str) -> bool:
    v = o.get(k, False)
    if not isinstance(v, bool):
        raise ValueError(f"{k}: booléen attendu")
    return v


def _look(root: Path, ratio: str, speed: float, audio: str, mir: frozenset, o: dict) -> Look:
    if not isinstance(o, dict):
        raise ValueError("options: objet attendu")
    fit = o.get("fit")
    if fit not in (None, "bars", "fill", "none"):
        raise ValueError(f"cadrage inconnu: {fit}")
    bg = o.get("background", "blur")
    if bg not in ("blur", "black"):
        raise ValueError(f"fond inconnu: {bg}")
    music = None
    if audio in ("music", "mix"):
        m = o.get("music")
        if not isinstance(m, str) or m not in list_music(root):
            raise ValueError("musique: choisis un fichier de inbox/musique/")
        music = _music_file(root, m)
    echo = _flag(o, "echo")
    if echo and audio == "none":
        raise ValueError("écho: choisis un son")
    sb, sc = _flag(o, "snap_beats"), _flag(o, "snap_clips")
    if (sb or sc) and audio not in ("music", "mix"):
        raise ValueError("calage: choisis musique ou mix")
    return Look(fit=fit, background=bg, anchor=_num(o, "anchor", 0.5, 0, 1), ratio=ratio, audio=audio,
                audio_db=_num(o, "audio_db", 0, -40, 12), music=music,
                music_start=_num(o, "music_start", 0, 0, 3600), music_db=_num(o, "music_db", 0, -40, 12),
                music_fade=_num(o, "music_fade", 0.3, 0, 0.5), echo=echo,
                echo_ms=_num(o, "echo_ms", 120, 20, 1000), echo_decay=_num(o, "echo_decay", 0.3, 0, 0.7),
                snap_beats=sb, snap_lo=_num(o, "snap_lo", 3, 0.5, 10), snap_clips=sc,
                speed=speed, mirror_only=mir)


def get_job() -> dict:
    with _LOCK:
        return dict(_JOB)


def _rel(p: Path, root: Path) -> str:
    try:
        return str(Path(p).relative_to(root))
    except ValueError:
        return str(p)


def start_export(root: Path, name: str, kind: str, ratio: str, speed: float,
                 quality: str, audio: str, mirror: list | None = None,
                 opts: dict | None = None) -> dict:
    global _THREAD
    if kind not in ("video", "clips"):
        raise ValueError(f"type d'export inconnu: {kind}")
    if ratio not in (None, "9:16", "16:9", "1:1"):
        raise ValueError(f"format inconnu: {ratio}")
    if audio not in ("none", "source", "music", "mix"):
        raise ValueError(f"son inconnu: {audio}")
    if quality not in _QUALITY:
        raise ValueError(f"qualité inconnue: {quality}")
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not 0.5 <= speed <= 2:
        raise ValueError("vitesse: nombre entre 0,5 et 2 attendu")
    mir = _mirror(mirror or [])
    plan = _load(root, name)
    mir = _mirror(mir, len(plan.scenes))
    look = _look(root, ratio, float(speed), audio, mir,
                 {**(opts or {}), "fit": "none"} if ratio is None and isinstance(opts or {}, dict) else (opts or {}))
    with _LOCK:
        if _CJOB.get("state") == "running":
            raise PlanError("une découpe est en cours : attends sa fin")
        if _JOB.get("state") == "running":
            raise PlanError("un export est déjà en cours")
        _JOB.clear()
        _JOB.update(state="running", kind=kind, name=name)
    crf = _QUALITY[quality]

    def work() -> None:
        try:
            with cancellable():
                if kind == "video":
                    mp4, _ = export_plan(plan, root, root / "output" / "assemble", crf=crf, look=look)
                    outs = [mp4]
                else:
                    outs = export_clips(plan, root, root / "output", crf=crf, look=look)
            res = {"state": "done", "files": [_rel(p, root) for p in outs]}
        except Exception as e:
            res = {"state": "error", "error": str(e)}
        with _LOCK:
            _JOB.clear()
            _JOB.update(res, kind=kind, name=name)

    _THREAD = threading.Thread(target=work, daemon=True)
    _THREAD.start()
    return {"started": True}


def _lvl(level: int) -> int:
    if isinstance(level, bool) or level not in (1, 2, 3):
        raise ValueError("niveau 1, 2 ou 3 attendu")
    return level


def clean_preview(root: Path, level: int) -> dict:
    todo = plan_clean(root, _lvl(level))
    return {"level": level, "count": len(todo), "bytes": sum(size_of(p) for p in todo)}


def do_clean(root: Path, level: int) -> dict:
    _lvl(level)
    if get_job().get("state") == "running" or get_cutjob().get("state") == "running":
        raise PlanError("un export est en cours : attends sa fin")
    try:
        done, errs = run_clean(root, level)
    except PermissionError as e:
        raise PlanError(str(e)) from e
    return {"deleted": done, "errors": errs}


def _mirror(m, n: int | None = None) -> frozenset:
    if not isinstance(m, (list, tuple, set, frozenset)) or any(isinstance(x, bool) or not isinstance(x, int) for x in m):
        raise ValueError("miroir: liste de numéros de scène attendue")
    bad = sorted(x for x in m if n is not None and not 1 <= x <= n)
    if bad:
        raise ValueError(f"miroir: scènes inconnues {bad}")
    return frozenset(m)


def preview(root: Path, name: str, n: int, mirror: bool = False, speed: float = 1.0) -> Path:
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not 0.5 <= speed <= 2:
        raise ValueError("vitesse: nombre entre 0,5 et 2 attendu")
    plan = _load(root, name)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= len(plan.scenes):
        raise ValueError(f"scène inconnue: {n}")
    sc = plan.scenes[n - 1]
    src = next((s for s in plan.sources if s.id == sc.source_id), None)
    if src is None:
        raise PlanError(f"source absente pour la scène {n}")
    p = Path(src.path)
    return preview_clip(p if p.is_absolute() else root / p, sc.start, sc.end, root,
                        mirror=bool(mirror), speed=float(speed))
