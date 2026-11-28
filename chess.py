#!/usr/bin/env python3
"""
Patricia Chess Suite
  - Analisis Screenshot (deteksi papan + saran engine + editor bidak)
  - Main vs Patricia (level, timer, undo, saran, menyerah, tawar remis, review)
  - 1 vs 1 & Papan Analisa (live engine, grafik evaluasi, review game, PGN, timer)

Jalankan:  python patricia.py
Lalu buka http://127.0.0.1:5000  (otomatis terbuka)
"""
import os, sys, io, re, json, math, time, random, base64, shutil, sqlite3, zipfile, subprocess, platform, threading, argparse, datetime, urllib.request, webbrowser
from pathlib import Path


# ---------- 1. auto-install library (Linux/Pop!_OS friendly: pakai .venv sendiri) ----------
def ensure_deps():
    need = [("flask", "flask"), ("PIL", "pillow"), ("numpy", "numpy"), ("chess", "chess")]
    missing = []
    for mod, pkg in need:
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if not missing:
        return
    print("[setup] library belum ada:", ", ".join(missing))
    if os.environ.get("PCA_SETUP_TRIED"):
        sys.exit("Library masih belum lengkap setelah percobaan setup: " + ", ".join(missing))
    os.environ["PCA_SETUP_TRIED"] = "1"
    here = Path(__file__).resolve().parent
    venv = here / ".venv"
    allpk = [p for _, p in need]
    if Path(sys.prefix).resolve() == venv.resolve():
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *allpk])
        except Exception as e:
            sys.exit(f"Gagal install library di .venv: {e}")
        os.execv(sys.executable, [sys.executable, *sys.argv])
    try:
        if not venv.exists():
            subprocess.check_call([sys.executable, "-m", "venv", str(venv)])
        py = venv / ("Scripts" if os.name == "nt" else "bin") / "python"
        subprocess.check_call([str(py), "-m", "pip", "install", "-q", *allpk])
        print("[setup] OK, menjalankan ulang di .venv ...")
        os.execv(str(py), [str(py), *sys.argv])
    except Exception as e:
        print("[setup] venv gagal:", e)
        shutil.rmtree(venv, ignore_errors=True)
        cmd = [sys.executable, "-m", "pip", "install", "-q", "--user", *missing]
        if subprocess.call(cmd) != 0 and subprocess.call(cmd + ["--break-system-packages"]) != 0:
            sys.exit("Gagal install library. Di Pop!_OS/Ubuntu jalankan dulu:\n"
                     "  sudo apt install python3-venv python3-pip\nlalu ulangi script ini.")
        os.execv(sys.executable, [sys.executable, *sys.argv])


ensure_deps()

import numpy as np
import chess, chess.engine, chess.pgn
from PIL import Image, ImageDraw
from flask import Flask, request, jsonify, Response, stream_with_context

APP = Path(__file__).resolve().parent / "chess_data"
ENG, PCS = APP / "engine", APP / "pieces"
for d in (ENG, PCS):
    d.mkdir(parents=True, exist_ok=True)
DB_PATH = APP / "patricia.db"
MONITOR_ENABLED = False
_DB_LOCK = threading.Lock()
_DB_INIT_DONE = set()
UA = {"User-Agent": "Mozilla/5.0"}


class _DbConn:
    """Short-lived thread-safe SQLite connection context manager with auto-schema."""

    def __init__(self):
        self.path = Path(DB_PATH)
        self.conn = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self.path.resolve())
        self.conn = sqlite3.connect(str(self.path), timeout=20.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if key not in _DB_INIT_DONE:
            with _DB_LOCK:
                if key not in _DB_INIT_DONE:
                    _db_init_schema(self.conn)
                    _DB_INIT_DONE.add(key)
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self.conn is not None:
            try:
                if exc_type is None:
                    self.conn.commit()
                else:
                    self.conn.rollback()
            finally:
                self.conn.close()


def _db_init_schema(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS mistakes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fen TEXT NOT NULL,
            side TEXT NOT NULL,
            played_uci TEXT NOT NULL,
            played_san TEXT NOT NULL,
            best_uci TEXT NOT NULL,
            best_san TEXT NOT NULL,
            pv TEXT DEFAULT '',
            cls TEXT NOT NULL,
            theme TEXT DEFAULT 'tactic',
            wp_loss REAL DEFAULT 0.0,
            cp_loss INTEGER DEFAULT 0,
            explain_json TEXT DEFAULT '{}',
            game_ref TEXT DEFAULT '',
            white TEXT DEFAULT '',
            black TEXT DEFAULT '',
            source TEXT DEFAULT 'Lokal',
            move_num INTEGER DEFAULT 1,
            box INTEGER NOT NULL DEFAULT 0,
            due_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            solved INTEGER NOT NULL DEFAULT 0,
            streak INTEGER NOT NULL DEFAULT 0,
            last_at INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL,
            UNIQUE(fen, played_uci)
        );
        CREATE INDEX IF NOT EXISTS idx_mistakes_due ON mistakes(due_at, box);
        CREATE INDEX IF NOT EXISTS idx_mistakes_cls ON mistakes(cls);

        CREATE TABLE IF NOT EXISTS monitor_accounts (
            account_key TEXT PRIMARY KEY,
            origin TEXT NOT NULL,
            username TEXT NOT NULL,
            display_name TEXT DEFAULT '',
            profile_json TEXT DEFAULT '{}',
            last_synced INTEGER NOT NULL DEFAULT 0,
            games_count INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS monitor_games (
            game_id TEXT PRIMARY KEY,
            account_key TEXT NOT NULL,
            origin TEXT NOT NULL,
            username TEXT NOT NULL,
            white TEXT DEFAULT '',
            black TEXT DEFAULT '',
            white_rating INTEGER,
            black_rating INTEGER,
            user_side TEXT DEFAULT 'w',
            user_rating INTEGER,
            opp_rating INTEGER,
            result TEXT DEFAULT '*',
            winner TEXT DEFAULT 'draw',
            user_outcome TEXT DEFAULT 'draw',
            time_class TEXT DEFAULT '',
            tc TEXT DEFAULT '-',
            eco TEXT DEFAULT '',
            opening_name TEXT DEFAULT '',
            moves_count INTEGER DEFAULT 0,
            played_ts INTEGER NOT NULL DEFAULT 0,
            url TEXT DEFAULT '',
            pgn TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_mg_acc_ts ON monitor_games(account_key, played_ts DESC);
        CREATE INDEX IF NOT EXISTS idx_mg_ts ON monitor_games(played_ts DESC);

        CREATE TABLE IF NOT EXISTS puzzles (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            fen TEXT NOT NULL,
            moves TEXT NOT NULL,
            setup_uci TEXT DEFAULT '',
            rating INTEGER NOT NULL DEFAULT 1200,
            theme TEXT NOT NULL DEFAULT 'tactic',
            hint TEXT DEFAULT '',
            explanation TEXT DEFAULT '',
            source TEXT DEFAULT 'Patricia',
            attempts INTEGER NOT NULL DEFAULT 0,
            solved INTEGER NOT NULL DEFAULT 0,
            last_at INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_puzzles_theme ON puzzles(theme, rating);
        CREATE INDEX IF NOT EXISTS idx_puzzles_rating ON puzzles(rating);

        CREATE TABLE IF NOT EXISTS puzzle_stats (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            rating INTEGER NOT NULL DEFAULT 1200,
            best_rating INTEGER NOT NULL DEFAULT 1200,
            solved_total INTEGER NOT NULL DEFAULT 0,
            attempts_total INTEGER NOT NULL DEFAULT 0,
            streak INTEGER NOT NULL DEFAULT 0,
            best_streak INTEGER NOT NULL DEFAULT 0,
            rush_timed_best INTEGER NOT NULL DEFAULT 0,
            rush_surv_best INTEGER NOT NULL DEFAULT 0,
            rating_history TEXT DEFAULT '[1200]'
        );
    """)
    conn.commit()


def _db():
    return _DbConn()


def fetch(url, timeout=60):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)


def download(url, dest, timeout=60):
    print("[download]", url)
    try:
        with fetch(url, timeout=timeout) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception:
        Path(dest).unlink(missing_ok=True)
        raise


# ---------- 2. engine UCI (CSTal 2.07 Default + Patricia Secondary, Non-blocking) ----------
ENGINE = None
ACTIVE_ENGINE_ID = None
LOCK = threading.Lock()
SEQ_LOCK = threading.Lock()
ANALYSIS_SEQ = 0
REVIEW_GEN = 0
REVIEW_CANCEL_GEN = 0


def _next_seq():
    global ANALYSIS_SEQ
    with SEQ_LOCK:
        ANALYSIS_SEQ += 1
        return ANALYSIS_SEQ


def _next_review_gen():
    global REVIEW_GEN
    with SEQ_LOCK:
        REVIEW_GEN += 1
        return REVIEW_GEN


def _cancel_seq():
    global ANALYSIS_SEQ, REVIEW_CANCEL_GEN
    with SEQ_LOCK:
        ANALYSIS_SEQ += 1
        REVIEW_CANCEL_GEN = REVIEW_GEN
        return ANALYSIS_SEQ


PATRICIA_TAG = "5.1"
CSTAL_TAG = "v2.07"
CSTAL_RELEASES = [
    ("CSTal-2.07-E1162-EAS-AVX2.zip", "https://github.com/ChrisWhittington/Chess-System-Tal-NNUE-2/releases/download/v2.07/CSTal-2.07-E1162-EAS-AVX2.zip"),
    ("CSTal-2.07-E1162-EAS-scalar.zip", "https://github.com/ChrisWhittington/Chess-System-Tal-NNUE-2/releases/download/v2.07/CSTal-2.07-E1162-EAS-scalar.zip"),
]


def _is_engine_file(p):
    p = Path(p)
    if not p.is_file():
        return False
    suf = p.suffix.lower()
    if os.name == "nt":
        return suf == ".exe"
    return suf not in (".zip", ".db", ".txt", ".md", ".py", ".json")


def _engine_catalog():
    """Daftar engine UCI terurut: CSTal (Default) lalu Patricia (Secondary), serta engine tambahan."""
    items = []
    seen = set()
    env_p = os.environ.get("ENGINE_PATH")
    if env_p:
        items.append({
            "id": "custom_env",
            "label": f"{Path(env_p).stem} (ENGINE_PATH)",
            "short": Path(env_p).stem,
            "role": "Custom",
            "paths": [env_p],
            "installed": Path(env_p).exists(),
        })
        seen.add(str(Path(env_p).resolve()))

    all_files = [p for p in sorted(ENG.iterdir(), reverse=True) if _is_engine_file(p)]

    def _rank_cstal(p):
        n = p.name.lower()
        return (1 if "scalar" not in n else 0, 1 if "eas" in n else 0, n)

    cstal_paths = sorted(
        [p for p in all_files if p.name.lower().startswith(("cstal", "chess-system-tal"))],
        key=_rank_cstal,
        reverse=True,
    )
    for p in cstal_paths:
        seen.add(str(p.resolve()))
    items.append({
        "id": "cstal",
        "label": "Chess System Tal 2.07 (E1162-EAS)",
        "short": "CSTal 2.07",
        "role": "Default",
        "paths": [str(p) for p in cstal_paths],
        "installed": bool(cstal_paths),
    })

    pat_paths = [p for p in all_files if p.name.lower().startswith("patricia")]
    for p in pat_paths:
        seen.add(str(p.resolve()))
    pat_cands = []
    if shutil.which("patricia"):
        pat_cands.append(shutil.which("patricia"))
    pat_cands += [str(p) for p in pat_paths]
    items.append({
        "id": "patricia",
        "label": "Patricia 5.1",
        "short": "Patricia",
        "role": "Secondary",
        "paths": pat_cands,
        "installed": bool(pat_cands),
    })

    for p in sorted(all_files, key=lambda x: x.name.lower()):
        rp = str(p.resolve())
        if rp in seen:
            continue
        seen.add(rp)
        eid = "extra_" + re.sub(r"[^a-z0-9]+", "_", p.stem.lower()).strip("_")
        items.append({
            "id": eid,
            "label": p.stem,
            "short": p.stem,
            "role": "Tambahan",
            "paths": [str(p)],
            "installed": True,
        })
    return items


def _active_engine_meta():
    cat = _engine_catalog()
    for it in cat:
        if it["id"] == ACTIVE_ENGINE_ID:
            return it
    return cat[0] if cat else {"id": "cstal", "label": "CSTal 2.07", "short": "CSTal 2.07", "role": "Default"}


def _active_engine_short():
    if ENGINE is not None:
        try:
            nm = str(ENGINE.id.get("name") or "")
            if "tal" in nm.lower() or "cstal" in nm.lower():
                return "CSTal 2.07"
            if "patricia" in nm.lower():
                return "Patricia"
            if nm:
                return nm.split()[0]
        except Exception:
            pass
    return _active_engine_meta().get("short") or "CSTal 2.07"


def release_links():
    if platform.system() == "Darwin" or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("Binary Patricia resmi hanya untuk Windows/Linux x86-64. "
                           "Build dari source atau set ENGINE_PATH ke engine UCI lain.")
    html = fetch(f"https://github.com/Adam-Kulju/Patricia/releases/expanded_assets/{PATRICIA_TAG}").read().decode()
    ls = re.findall(r'href="(/Adam-Kulju/Patricia/releases/download/[^"]+)"', html)
    ls = ["https://github.com" + l for l in ls if l.lower().endswith(".exe") == (os.name == "nt")]
    return sorted(ls, reverse=True)


def _download_cstal():
    if os.name != "nt" or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("Binary CSTal 2.07 resmi hanya tersedia untuk Windows x86-64.")
    print("[engine] CSTal 2.07 belum ada, download dari GitHub ...")
    for zname, url in CSTAL_RELEASES:
        zdest = ENG / zname
        try:
            if not zdest.exists():
                download(url, zdest, timeout=120)
            with zipfile.ZipFile(zdest, "r") as zf:
                exes = [n for n in zf.namelist() if n.lower().endswith(".exe")]
                for member in exes:
                    out_p = ENG / Path(member).name
                    with zf.open(member) as src, open(out_p, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    eng = try_open(out_p)
                    if eng:
                        zdest.unlink(missing_ok=True)
                        return eng
        except Exception as e:
            print("[engine] gagal download/extract CSTal", zname, "->", e)
        finally:
            zdest.unlink(missing_ok=True)
    return None


def _download_patricia():
    print("[engine] Patricia belum ada, download dari GitHub ...")
    for url in release_links():
        dest = ENG / url.rsplit("/", 1)[-1]
        if not dest.exists():
            download(url, dest)
        eng = try_open(dest)
        if eng:
            return eng
    return None


def try_open(p):
    try:
        try:
            if os.name != "nt":
                os.chmod(p, 0o755)
        except Exception:
            pass
        eng = chess.engine.SimpleEngine.popen_uci(str(p), timeout=20)
        want_threads = max(1, (os.cpu_count() or 2) // 2)
        for opt, val in (("Hash", 128), ("Threads", want_threads)):
            try:
                spec = eng.options.get(opt)
                if spec is not None:
                    if getattr(spec, "min", None) is not None:
                        val = max(int(spec.min), val)
                    if getattr(spec, "max", None) is not None:
                        val = min(int(spec.max), val)
                    eng.configure({opt: val})
            except Exception:
                pass
        print("[engine] aktif:", p)
        return eng
    except Exception as e:
        print("[engine] gagal start", p, "->", e)
        return None


def start_engine(engine_id=None):
    global ACTIVE_ENGINE_ID
    cat = _engine_catalog()
    by_id = {it["id"]: it for it in cat}
    req_id = engine_id or ACTIVE_ENGINE_ID
    if req_id and req_id in by_id:
        order = [by_id[req_id]]
    else:
        # Default utama: custom_env (jika ada) -> cstal (utama) -> patricia (secondary) -> lainnya
        order = [it for it in cat if it["installed"]]
        if not order:
            order = [it for it in cat if it["id"] in ("cstal", "patricia")]

    for it in order:
        for p in it["paths"]:
            eng = try_open(p)
            if eng:
                ACTIVE_ENGINE_ID = it["id"]
                return eng
        if it["id"] == "cstal":
            eng = _download_cstal()
            if eng:
                ACTIVE_ENGINE_ID = "cstal"
                return eng
        elif it["id"] == "patricia":
            eng = _download_patricia()
            if eng:
                ACTIVE_ENGINE_ID = "patricia"
                return eng
    raise RuntimeError("Tidak ada binary engine UCI yang bisa dijalankan di CPU ini.")


def get_engine():
    global ENGINE
    if ENGINE is None:
        ENGINE = start_engine()
    return ENGINE


def switch_engine(target_id):
    """Ganti engine UCI aktif (misal antara 'cstal' default dan 'patricia' secondary)."""
    global ENGINE, ACTIVE_ENGINE_ID
    _cancel_seq()
    with LOCK:
        cat = _engine_catalog()
        valid = {it["id"]: it for it in cat}
        if target_id not in valid:
            raise ValueError(f"Engine '{target_id}' tidak dikenali.")
        prev_id = ACTIVE_ENGINE_ID
        if ENGINE is not None:
            try:
                ENGINE.quit()
            except Exception:
                pass
            ENGINE = None
        ACTIVE_ENGINE_ID = target_id
        ENGINE_ERR[0] = None
        try:
            ENGINE = start_engine(target_id)
            return ENGINE
        except Exception as e:
            ENGINE_ERR[0] = str(e)
            if prev_id and prev_id != target_id:
                try:
                    ACTIVE_ENGINE_ID = prev_id
                    ENGINE = start_engine(prev_id)
                except Exception:
                    pass
            raise


def with_engine(fn):
    """Jalankan fn(engine) dengan lock; menghentikan analisis background yang sedang jalan."""
    global ENGINE
    _next_seq()
    with LOCK:
        for attempt in (0, 1):
            try:
                return fn(get_engine())
            except chess.engine.EngineTerminatedError:
                ENGINE = None
                if attempt:
                    raise


def _pov_cp(sc_obj, color):
    """Konversi PovScore ke centipawn dari sudut pandang color."""
    if not sc_obj:
        return 0
    sc = sc_obj.pov(color)
    if sc.is_mate():
        m = sc.mate()
        return (3000 - min(abs(m), 30) * 20) if m > 0 else -(3000 - min(abs(m), 30) * 20)
    return int(sc.score() or 0)


def _parse_depth(raw, default=8, max_depth=24):
    """Parse kedalaman analisa engine; '0'/'auto'/kosong = tanpa batas depth (penuh sesuai waktu)."""
    s = str(default if raw is None else raw).strip().lower()
    if s in ("0", "auto", "max", "none", ""):
        return None
    try:
        return max(1, min(int(s), max_depth))
    except Exception:
        return default


def interruptible_analyse(board, secs, multipv=1, depth=None, with_threat=False):
    """Jalankan analisis (opsional Multi-PV, depth limit, & null-move threat) yang langsung berhenti jika ada request baru."""
    global ENGINE
    my_seq = _next_seq()
    with LOCK:
        if ANALYSIS_SEQ != my_seq:
            return None
        eng = get_engine()
        mpv = max(1, min(int(multipv), board.legal_moves.count() or 1))
        if mpv > 1 and "MultiPV" not in getattr(eng, "options", {}):
            mpv = 1
        dlim = int(depth) if (depth is not None and int(depth) > 0) else None
        lim = chess.engine.Limit(time=secs, depth=dlim) if dlim else chess.engine.Limit(time=secs)
        lim_fb = chess.engine.Limit(time=min(secs, 0.5), depth=dlim) if dlim else chess.engine.Limit(time=min(secs, 0.5))
        pvs = {}
        try:
            with eng.analysis(board, lim, multipv=mpv) as analysis:
                for info in analysis:
                    idx = info.get("multipv", 1)
                    slot = pvs.setdefault(idx, {"mpv": idx})
                    is_bound = bool(info.get("lowerbound") or info.get("upperbound"))
                    if "score" in info and (not is_bound or "score" not in slot):
                        slot["score"] = info["score"]
                    if "pv" in info and info["pv"]:
                        prev_pv = slot.get("pv") or []
                        new_pv = info["pv"]
                        if not is_bound or not prev_pv or new_pv[0] != prev_pv[0] or len(new_pv) >= len(prev_pv):
                            slot["pv"] = new_pv
                    if "depth" in info:
                        slot["depth"] = info["depth"]
                    if ANALYSIS_SEQ != my_seq:
                        break
        except chess.engine.EngineTerminatedError:
            ENGINE = None
            eng = get_engine()
            res = eng.analyse(board, lim_fb, multipv=1)
            if isinstance(res, list):
                res = res[0]
            res["mpv"] = 1
            pvs[1] = res
        except Exception:
            if mpv > 1:
                res = eng.analyse(board, lim_fb, multipv=1)
                if isinstance(res, list):
                    res = res[0]
                res["mpv"] = 1
                pvs[1] = res
            else:
                raise
        if ANALYSIS_SEQ != my_seq:
            return None
        lines = [v for v in pvs.values() if v.get("pv")]
        if not lines and not board.is_game_over():
            res = eng.play(board, chess.engine.Limit(time=0.05))
            if res and res.move:
                lines = [{"pv": [res.move], "mpv": 1}]
        lines.sort(key=lambda it: (-it.get("depth", 0), it.get("mpv", 99)))
        out = dict(lines[0]) if lines else {}
        out["lines"] = lines[:mpv]
        if with_threat and ANALYSIS_SEQ == my_seq:
            if board.is_check():
                out["threat"] = {"in_check": True}
            else:
                try:
                    tb = board.copy(stack=False)
                    tb.push(chess.Move.null())
                    if not tb.is_game_over():
                        td = min(dlim or 7, 7)
                        tt = min(float(secs), 0.35)
                        t_lim = chess.engine.Limit(time=tt, depth=td)
                        tslot = {}
                        with eng.analysis(tb, t_lim, multipv=1) as tan:
                            for tinf in tan:
                                if "score" in tinf:
                                    tslot["score"] = tinf["score"]
                                if "pv" in tinf and tinf["pv"]:
                                    tslot["pv"] = tinf["pv"]
                                if ANALYSIS_SEQ != my_seq:
                                    break
                        if ANALYSIS_SEQ == my_seq and tslot.get("pv"):
                            tpv = tslot["pv"]
                            tsans = _format_pv_sans(tb, tpv, 6)
                            tsc = tslot.get("score")
                            out["threat"] = {
                                "in_check": False,
                                "best_uci": tpv[0].uci(),
                                "best_san": tsans[0] if tsans else tpv[0].uci(),
                                "pv": " ".join(tsans),
                                "score": _score_str(tsc, tb.turn),
                                "cp_w": _pov_cp(tsc, chess.WHITE),
                                "mate_w": _score_mate(tsc, chess.WHITE),
                            }
                except Exception as e:
                    print(f"[engine] threat error: {e}")
        if ANALYSIS_SEQ != my_seq:
            return None
        return out


# ---------- 3. deteksi papan & bidak dari screenshot ----------
TMPL_CACHE = None
_TMPL_PREP = None
_TMPL_SET_IDS = []


def _build_tmpl_prep(syms, t_rgb, t_alpha):
    """Precompute bobot mahkota, gradien alpha, dan indeks warna sekali saja agar pembacaan papan kilat."""
    ta_sub = np.ascontiguousarray(t_alpha[:, 6:58, 6:58, 0], dtype=np.float32)
    crown_fg = np.zeros_like(ta_sub)
    for i in range(len(syms)):
        fg_i = ta_sub[i] > 0.25
        rs = np.nonzero(fg_i.any(axis=1))[0]
        if len(rs):
            mid_r = int(rs[0] + 0.56 * (rs[-1] - rs[0] + 1))
            crown_fg[i, rs[0]:mid_r] = fg_i[rs[0]:mid_r].astype(np.float32)
    base_w = 1.0 + 1.5 * ta_sub
    raw_w = base_w * (1.0 + 0.60 * crown_fg)
    w_map = np.ascontiguousarray(
        raw_w * (base_w.mean(axis=(1, 2), keepdims=True) / np.maximum(raw_w.mean(axis=(1, 2), keepdims=True), 1e-6)),
        dtype=np.float32,
    )
    raw_gw = 1.0 + 0.60 * crown_fg
    grad_w = np.ascontiguousarray(
        raw_gw / np.maximum(raw_gw.mean(axis=(1, 2), keepdims=True), 1e-6),
        dtype=np.float32,
    )
    one_m_a = np.ascontiguousarray(1.0 - t_alpha[:, 6:58, 6:58, :], dtype=np.float32)
    alpha_gx = np.ascontiguousarray(t_alpha[:, 6:58, 7:59, 0] - t_alpha[:, 6:58, 5:57, 0], dtype=np.float32)
    alpha_gy = np.ascontiguousarray(t_alpha[:, 7:59, 6:58, 0] - t_alpha[:, 5:57, 6:58, 0], dtype=np.float32)

    t_rgb_a_full = t_rgb * t_alpha
    t_rgb_a_sub = np.ascontiguousarray(t_rgb_a_full[:, 6:58, 6:58, :], dtype=np.float32)
    t_lum_a = (0.299 * t_rgb_a_full[:, :, :, 0] + 0.587 * t_rgb_a_full[:, :, :, 1] + 0.114 * t_rgb_a_full[:, :, :, 2]).astype(np.float32)
    t_lum_a_gx = np.ascontiguousarray(t_lum_a[:, 6:58, 7:59] - t_lum_a[:, 6:58, 5:57], dtype=np.float32)
    t_lum_a_gy = np.ascontiguousarray(t_lum_a[:, 7:59, 6:58] - t_lum_a[:, 5:57, 6:58], dtype=np.float32)

    w_idx = np.array([i for i, s in enumerate(syms) if s.isupper()], dtype=np.int32)
    b_idx = np.array([i for i, s in enumerate(syms) if s.islower()], dtype=np.int32)
    inv_pix = np.float32(1.0 / (52.0 * 52.0))
    inv_pix_s2 = np.float32(1.0 / (26.0 * 26.0))
    return dict(
        w_map=w_map,
        grad_w=grad_w,
        w_rgb=np.ascontiguousarray(w_map * (np.float32(0.70 / 3.0) * inv_pix), dtype=np.float32),
        w_grad=np.ascontiguousarray(grad_w * (np.float32(0.55) * inv_pix), dtype=np.float32),
        w_rgb_s2=np.ascontiguousarray(w_map[:, ::2, ::2] * (np.float32(0.70 / 3.0) * inv_pix_s2), dtype=np.float32),
        w_grad_s2=np.ascontiguousarray(grad_w[:, ::2, ::2] * (np.float32(0.55) * inv_pix_s2), dtype=np.float32),
        one_m_a=one_m_a,
        alpha_gx=alpha_gx,
        alpha_gy=alpha_gy,
        t_rgb_a_sub=t_rgb_a_sub,
        t_lum_a_gx=t_lum_a_gx,
        t_lum_a_gy=t_lum_a_gy,
        w_idx=w_idx,
        b_idx=b_idx,
    )


def get_pieces():
    """Template bidak: lichess (wiki) + chess.com (neo, merida, alpha). Di-download sekali."""
    global TMPL_CACHE, _TMPL_SET_IDS, _TMPL_PREP
    if TMPL_CACHE is not None:
        return TMPL_CACHE
    srcs = [
        ("wiki", "https://raw.githubusercontent.com/oakmac/chessboardjs/master/website/img/chesspieces/wikipedia/{}.png",
         lambda s: ("w" if s.isupper() else "b") + s.upper()),
        ("neo", "https://images.chesscomfiles.com/chess-themes/pieces/neo/150/{}.png",
         lambda s: ("w" if s.isupper() else "b") + s.lower()),
        ("merida", "https://images.chesscomfiles.com/chess-themes/pieces/merida/150/{}.png",
         lambda s: ("w" if s.isupper() else "b") + s.lower()),
        ("alpha", "https://images.chesscomfiles.com/chess-themes/pieces/alpha/150/{}.png",
         lambda s: ("w" if s.isupper() else "b") + s.lower()),
    ]
    syms, rgbs, alphas, set_ids = [], [], [], []
    set_idx = 0
    for name, url, fn in srcs:
        try:
            sdir = PCS / name
            sdir.mkdir(exist_ok=True)
            skip_marker = sdir / ".unavailable"
            local_ready = all((sdir / f"{fn(s)}.png").exists() for s in "PNBRQKpnbrqk")
            if not local_ready and syms and skip_marker.exists():
                continue
            tmp_s, tmp_rgb, tmp_a = [], [], []
            for s in "PNBRQKpnbrqk":
                fp = sdir / f"{fn(s)}.png"
                if not fp.exists():
                    download(url.format(fn(s)), fp, timeout=4 if syms else 20)
                im = Image.open(fp).convert("RGBA").resize((64, 64), Image.LANCZOS)
                arr = np.asarray(im, dtype=np.float32)
                tmp_s.append(s)
                tmp_rgb.append(arr[:, :, :3])
                tmp_a.append(arr[:, :, 3:4] / 255.0)
            syms.extend(tmp_s)
            rgbs.extend(tmp_rgb)
            alphas.extend(tmp_a)
            set_ids.extend([set_idx] * len(tmp_s))
            set_idx += 1
        except Exception as e:
            if syms and "403" in str(e):
                try:
                    (PCS / name / ".unavailable").write_text("403", encoding="utf-8")
                except Exception:
                    pass
            print(f"[pieces] set {name} gagal: {e}")
    if not syms:
        raise RuntimeError("Template bidak gagal di-download (cek koneksi internet).")
    _TMPL_SET_IDS = set_ids
    t_rgb = np.stack(rgbs, axis=0)
    t_alpha = np.stack(alphas, axis=0)
    TMPL_CACHE = (syms, t_rgb, t_alpha)
    _TMPL_PREP = _build_tmpl_prep(syms, t_rgb, t_alpha)
    return TMPL_CACHE


def _lattice(g, smin, smax, step=None):
    """Cari papan 8x8 dari 7x7 titik sudut dalam yang berselang-seling terang/gelap (dipercepat dengan cache k & ROI)."""
    H, W = g.shape
    I = np.zeros((H + 1, W + 1), dtype=np.float64)
    I[1:, 1:] = g.cumsum(0).cumsum(1)
    best = (0.0, None)
    s_lo = max(6.0, float(smin))
    s_hi = min(float(smax), min(H, W) / 7.1)
    if s_hi < s_lo:
        return best
    if step is None:
        step = 0.5 if (s_hi - s_lo) <= 45 else 0.75

    cached_k = -1
    Cn = None
    Hc = Wc = 0
    seen_cfg = set()

    for S in np.arange(s_lo, s_hi + 0.01, step):
        k = max(2, int(round(S * 0.28)))
        offs = tuple(int(round(i * S)) for i in range(7))
        span = offs[-1]
        cfg = (k, offs)
        if cfg in seen_cfg:
            continue
        seen_cfg.add(cfg)

        if k != cached_k:
            inv_kk = 1.0 / (k * k)
            B = ((I[k:, k:] - I[:-k, k:] - I[k:, :-k] + I[:-k, :-k]) * inv_kk).astype(np.float32, copy=False)
            Hc, Wc = B.shape[0] - k, B.shape[1] - k
            if Hc <= 0 or Wc <= 0:
                cached_k = -1
                continue
            C = B[:Hc, :Wc] + B[k:k + Hc, k:k + Wc] - B[:Hc, k:k + Wc] - B[k:k + Hc, :Wc]
            C *= np.float32(1.0 / 25.0)
            Cn = np.tanh(C, out=C)
            cached_k = k

        if Hc <= span or Wc <= span:
            continue

        pad = int(round(S * 0.4))
        ly_h, ly_w = Hc - span, Wc - span
        y0_min = max(0, int(round(S - k)) - pad)
        y0_max = min(ly_h, int(round(H - k - 7 * S)) + pad + 1)
        x0_min = max(0, int(round(S - k)) - pad)
        x0_max = min(ly_w, int(round(W - k - 7 * S)) + pad + 1)
        if y0_max <= y0_min or x0_max <= x0_min:
            continue

        # Hitung Lx & Ly hanya pada irisan ROI yang dibutuhkan + akumulasi in-place (0% ubah hasil)
        ry_end = y0_max + span
        rx_w = x0_max - x0_min
        ry_h = y0_max - y0_min
        Lx = Cn[y0_min:ry_end, x0_min + offs[0]:x0_min + offs[0] + rx_w].copy()
        Lx -= Cn[y0_min:ry_end, x0_min + offs[1]:x0_min + offs[1] + rx_w]
        Lx += Cn[y0_min:ry_end, x0_min + offs[2]:x0_min + offs[2] + rx_w]
        Lx -= Cn[y0_min:ry_end, x0_min + offs[3]:x0_min + offs[3] + rx_w]
        Lx += Cn[y0_min:ry_end, x0_min + offs[4]:x0_min + offs[4] + rx_w]
        Lx -= Cn[y0_min:ry_end, x0_min + offs[5]:x0_min + offs[5] + rx_w]
        Lx += Cn[y0_min:ry_end, x0_min + offs[6]:x0_min + offs[6] + rx_w]

        Ly = Lx[offs[0]:offs[0] + ry_h, :].copy()
        Ly -= Lx[offs[1]:offs[1] + ry_h, :]
        Ly += Lx[offs[2]:offs[2] + ry_h, :]
        Ly -= Lx[offs[3]:offs[3] + ry_h, :]
        Ly += Lx[offs[4]:offs[4] + ry_h, :]
        Ly -= Lx[offs[5]:offs[5] + ry_h, :]
        Ly += Lx[offs[6]:offs[6] + ry_h, :]
        np.abs(Ly, out=Ly)

        iy, ix = np.unravel_index(int(Ly.argmax()), Ly.shape)
        raw = float(Ly[iy, ix]) / 49.0
        score = raw * (1.0 + 0.05 * math.log(max(S, 8.0)))
        if score > best[0]:
            iy += y0_min
            ix += x0_min
            best = (score, (float(ix + k - S), float(iy + k - S), float(S), raw))
    return best


def _snap_lines(g, x0, y0, S):
    """Perhalus batas papan ke garis kisi 1..7 secara sub-piksel menggunakan median regresi (tervektorisasi)."""
    H, W = g.shape
    rad = max(3, int(round(S * 0.09)))
    L = 2 * rad + 1
    inv3 = 1.0 / 3.0
    xs, ys = [], []
    for c in range(1, 8):
        xc = int(round(x0 + c * S))
        if xc - rad - 3 < 0 or xc + rad + 4 > W:
            continue
        acc = np.zeros(L, dtype=np.float64)
        x_start = xc - rad - 3
        x_end = xc + rad + 4
        for r in range(8):
            ya = max(0, int(round(y0 + (r + 0.22) * S)))
            yb = min(H, int(round(y0 + (r + 0.78) * S)))
            if yb <= ya + 1:
                continue
            col_m = g[ya:yb, x_start:x_end].mean(axis=0)
            d = (col_m[4:4 + L] + col_m[5:5 + L] + col_m[6:6 + L] - col_m[0:L] - col_m[1:1 + L] - col_m[2:2 + L]) * inv3
            if (r & 1) == 0:
                acc += np.tanh(d / 15.0)
            else:
                acc -= np.tanh(d / 15.0)
        xs.append((c, xc - rad + int(np.argmax(np.abs(acc)))))
    for r in range(1, 8):
        yr = int(round(y0 + r * S))
        if yr - rad - 3 < 0 or yr + rad + 4 > H:
            continue
        acc = np.zeros(L, dtype=np.float64)
        y_start = yr - rad - 3
        y_end = yr + rad + 4
        for c in range(8):
            xa = max(0, int(round(x0 + (c + 0.22) * S)))
            xb = min(W, int(round(x0 + (c + 0.78) * S)))
            if xb <= xa + 1:
                continue
            row_m = g[y_start:y_end, xa:xb].mean(axis=1)
            d = (row_m[4:4 + L] + row_m[5:5 + L] + row_m[6:6 + L] - row_m[0:L] - row_m[1:1 + L] - row_m[2:2 + L]) * inv3
            if (c & 1) == 0:
                acc += np.tanh(d / 15.0)
            else:
                acc -= np.tanh(d / 15.0)
        ys.append((r, yr - rad + int(np.argmax(np.abs(acc)))))

    Sx, Sy = S, S
    if len(xs) >= 5:
        slopes = [(xs[j][1] - xs[i][1]) / (xs[j][0] - xs[i][0]) for i in range(len(xs)) for j in range(i + 1, len(xs))]
        sx_cand = float(np.median(slopes))
        x0_cand = float(np.median([x - c * sx_cand for c, x in xs]))
        if abs(sx_cand - S) <= S * 0.06:
            x0, Sx = x0_cand, sx_cand
    if len(ys) >= 5:
        slopes = [(ys[j][1] - ys[i][1]) / (ys[j][0] - ys[i][0]) for i in range(len(ys)) for j in range(i + 1, len(ys))]
        sy_cand = float(np.median(slopes))
        y0_cand = float(np.median([y - r * sy_cand for r, y in ys]))
        if abs(sy_cand - S) <= S * 0.06:
            y0, Sy = y0_cand, sy_cand
    return [max(0, int(round(x0))), max(0, int(round(y0))),
            min(W, int(round(x0 + 8 * Sx))), min(H, int(round(y0 + 8 * Sy)))]


def auto_box(im, hint_box=None):
    gray_im = im if im.mode == "L" else im.convert("L")
    g = np.asarray(gray_im, dtype=np.float64)
    h, w = g.shape
    if hint_box:
        hx0, hy0, hx1, hy1 = hint_box
        hs = ((hx1 - hx0) + (hy1 - hy0)) / 16.0
        m = int(round(hs * 0.8))
        ax, ay = max(0, int(hx0) - m), max(0, int(hy0) - m)
        bx, by = min(w, int(hx1) + m), min(h, int(hy1) + m)
        cw, ch = bx - ax, by - ay
        if max(cw, ch) > 380:
            sc_h = 360.0 / max(cw, ch)
            gsh = np.asarray(gray_im.crop((ax, ay, bx, by)).resize((max(16, int(round(cw * sc_h))), max(16, int(round(ch * sc_h)))), Image.BILINEAR), dtype=np.float64)
            _, rh = _lattice(gsh, max(6.0, hs * sc_h * 0.85), hs * sc_h * 1.15, step=0.5)
            if rh and rh[3] >= 0.22:
                rx0, ry0, rS = ax + rh[0] / sc_h, ay + rh[1] / sc_h, rh[2] / sc_h
                mf = int(round(rS * 0.35))
                fx0, fy0 = max(0, int(rx0) - mf), max(0, int(ry0) - mf)
                fx1, fy1 = min(w, int(rx0 + 8 * rS) + mf), min(h, int(ry0 + 8 * rS) + mf)
                _, r2 = _lattice(g[fy0:fy1, fx0:fx1], max(6.0, rS - 2.5), rS + 2.5, step=0.25)
                if r2 and r2[3] >= 0.25:
                    return _snap_lines(g, fx0 + r2[0], fy0 + r2[1], r2[2])
                return _snap_lines(g, rx0, ry0, rS)
        _, r2 = _lattice(g[ay:by, ax:bx], max(6.0, hs * 0.85), hs * 1.15, step=0.25)
        if r2 and r2[3] >= 0.25:
            return _snap_lines(g, ax + r2[0], ay + r2[1], r2[2])
        return [max(0, int(round(hx0))), max(0, int(round(hy0))), min(w, int(round(hx1))), min(h, int(round(hy1)))]

    sc = min(1.0, 520.0 / max(w, h))
    gs = g if sc >= 1.0 else np.asarray(gray_im.resize((int(round(w * sc)), int(round(h * sc))), Image.BILINEAR), dtype=np.float64)
    _, res = _lattice(gs, 8, 10 ** 4, step=0.75)
    if res is None or res[3] < 0.22:
        if 0.92 <= (w / max(1, h)) <= 1.08:
            return _snap_lines(g, 0.0, 0.0, min(w, h) / 8.0)
        return None
    x0, y0, S = res[0] / sc, res[1] / sc, res[2] / sc
    m = int(round(S * 0.35))
    ax, ay = max(0, int(x0) - m), max(0, int(y0) - m)
    bx, by = min(w, int(x0 + 8 * S) + m), min(h, int(y0 + 8 * S) + m)
    _, r2 = _lattice(g[ay:by, ax:bx], max(6.0, S - 3.5), S + 3.5, step=0.25)
    if r2 and r2[3] >= 0.20:
        x0, y0, S = ax + r2[0], ay + r2[1], r2[2]
    return _snap_lines(g, x0, y0, S)


def _read_known(arr, swap=False):
    """Pencocokan template cepat & presisi dengan adaptasi otomatis untuk tema standar maupun berwarna."""
    syms, t_rgb, t_alpha = get_pieces()
    prep = _TMPL_PREP
    w_rgb = prep["w_rgb"]
    w_grad = prep["w_grad"]
    w_rgb_s2 = prep["w_rgb_s2"]
    w_grad_s2 = prep["w_grad_s2"]
    one_m_a = prep["one_m_a"]
    alpha_gx = prep["alpha_gx"]
    alpha_gy = prep["alpha_gy"]
    shifts = [(0, 0), (-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, 1), (-3, 0), (3, 0), (0, -3), (0, 3)]

    rows = [[None] * 8 for _ in range(8)]
    sym_scores = [[None] * 8 for _ in range(8)]
    squares = {}

    # 1. Deteksi petak yang berisi bidak & ambil warna dominan masing-masing bidak
    for r in range(8):
        for c in range(8):
            p = arr[r * 64:(r + 1) * 64, c * 64:(c + 1) * 64]
            strips = np.concatenate([
                p[2:6, 16:48].reshape(-1, 3),
                p[16:44, 2:7].reshape(-1, 3),
                p[16:44, 57:62].reshape(-1, 3),
                p[6:18, 4:10].reshape(-1, 3),
                p[6:18, 54:60].reshape(-1, 3),
            ], axis=0)
            bg = np.median(strips, axis=0)

            roi = p[10:56, 12:52]
            diff = np.abs(roi - bg).max(axis=2)
            gx = np.abs(roi[:, 2:] - roi[:, :-2]).max(axis=2)
            gy = np.abs(roi[2:, :] - roi[:-2, :]).max(axis=2)
            grad = 0.5 * (gx[1:-1, :] + gy[:, 1:-1])

            fg_frac = (diff > 24.0).mean()
            edge_frac = (grad > 18.0).mean()
            base_frac = (np.abs(p[40:55, 15:49] - bg).max(axis=2) > 24.0).mean()
            val_span = float(np.percentile(roi, 96) - np.percentile(roi, 4))

            if (fg_frac < 0.07 and edge_frac < 0.035) or (base_frac < 0.045 and edge_frac < 0.045) or val_span < 20.0:
                continue

            fg_mask = np.abs(p[12:54, 14:50] - bg).max(axis=2) > 26.0
            fg_pts = p[12:54, 14:50][fg_mask] if fg_mask.sum() >= 20 else roi.reshape(-1, 3)
            fg_rgb = np.median(fg_pts, axis=0)
            squares[(r, c)] = (p, bg, fg_rgb)

    if not squares:
        return rows, sym_scores, 1e9

    # 2. Klasterisasi warna bidak menjadi 2 kubu (gelap vs terang)
    keys = list(squares.keys())
    cols = np.array([squares[k][2] for k in keys], dtype=np.float32)
    lum = cols @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    cen = np.array([cols[int(np.argmin(lum))], cols[int(np.argmax(lum))]], dtype=np.float32)
    lab = np.zeros(len(keys), dtype=int)
    for _ in range(12):
        lab = np.argmin(((cols[:, None, :] - cen[None]) ** 2).sum(2), axis=1)
        for j in (0, 1):
            if (lab == j).any():
                cen[j] = cols[lab == j].mean(0)

    white_idx = 0 if swap else 1
    black_idx = 1 - white_idx
    col_w, col_b = cen[white_idx], cen[black_idx]
    color_sep = float(np.linalg.norm(col_w - col_b))
    side_map = {k: (l == white_idx) for k, l in zip(keys, lab)}

    # Pakai tensor template precomputed jika bidak putih/hitam standar;
    # recolor hanya jika tema bidak berwarna khusus (kayu/emas/biru) atau warna di-swap.
    lum_w = float(col_w @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    lum_b = float(col_b @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    sat_w = float(col_w.max() - col_w.min())
    is_standard_bw = (not swap) and (lum_w > 195.0 and sat_w < 40.0 and lum_b < 95.0)

    if is_standard_bw or color_sep < 22.0:
        t_use_a_sub = prep["t_rgb_a_sub"]
        t_lum_a_gx = prep["t_lum_a_gx"]
        t_lum_a_gy = prep["t_lum_a_gy"]
    else:
        t_use = t_rgb.copy()
        t_lum = (0.299 * t_rgb[:, :, :, 0] + 0.587 * t_rgb[:, :, :, 1] + 0.114 * t_rgb[:, :, :, 2]) / 255.0
        outline = np.minimum(col_b * 0.35, 40.0)
        dark_hi = np.minimum(col_w * 0.85, 220.0)
        for i, s in enumerate(syms):
            tl = t_lum[i, :, :, None]
            if s.isupper():
                t_use[i] = tl * col_w + (1.0 - tl) * outline
            else:
                t_use[i] = (1.0 - tl) * col_b + tl * dark_hi
        t_use_a_full = t_use * t_alpha
        t_use_a_sub = np.ascontiguousarray(t_use_a_full[:, 6:58, 6:58, :], dtype=np.float32)
        t_lum_a = (0.299 * t_use_a_full[:, :, :, 0] + 0.587 * t_use_a_full[:, :, :, 1] + 0.114 * t_use_a_full[:, :, :, 2]).astype(np.float32)
        t_lum_a_gx = np.ascontiguousarray(t_lum_a[:, 6:58, 7:59] - t_lum_a[:, 6:58, 5:57], dtype=np.float32)
        t_lum_a_gy = np.ascontiguousarray(t_lum_a[:, 7:59, 6:58] - t_lum_a[:, 5:57, 6:58], dtype=np.float32)

    set_ids = _TMPL_SET_IDS if len(_TMPL_SET_IDS) == len(syms) else [i // 12 for i in range(len(syms))]
    uniq_sets = sorted(set(set_ids))
    set_masks = {st: np.array([sid == st for sid in set_ids], dtype=bool) for st in uniq_sets}
    set_sq_mins = {st: [] for st in uniq_sets}
    all_idx = np.arange(len(syms), dtype=np.int32)
    core_shifts = (0, 1, 2, 3, 4)
    extra_shifts = (5, 6, 7, 8, 9, 10)

    # Pass 1 (Kilat, stride-2 26x26): saring shift & tentukan tema template (best_set) global untuk seluruh papan
    pass1 = {}
    for (r, c), (p, bg, _) in squares.items():
        is_w = side_map[(r, c)]
        if color_sep >= 22.0:
            cand_idx = prep["w_idx"] if is_w else prep["b_idx"]
            opp_idx = prep["b_idx"] if is_w else prep["w_idx"]
        else:
            cand_idx = all_idx
            opp_idx = None

        bg32 = bg.astype(np.float32, copy=False)
        bg_lum = np.float32(0.299 * bg32[0] + 0.587 * bg32[1] + 0.114 * bg32[2])
        p_lum = (0.299 * p[:, :, 0] + 0.587 * p[:, :, 1] + 0.114 * p[:, :, 2]).astype(np.float32, copy=False)

        comp_s2 = t_use_a_sub[cand_idx, ::2, ::2, :] + bg32[None, None, None, :] * one_m_a[cand_idx, ::2, ::2, :]
        cgx_s2 = t_lum_a_gx[cand_idx, ::2, ::2] - bg_lum * alpha_gx[cand_idx, ::2, ::2]
        cgy_s2 = t_lum_a_gy[cand_idx, ::2, ::2] - bg_lum * alpha_gy[cand_idx, ::2, ::2]
        wr_s2 = w_rgb_s2[cand_idx]
        wg_s2 = w_grad_s2[cand_idx]

        best_s2 = np.full(len(cand_idx), 1e9, dtype=np.float64)
        shift_scores = []
        for s_i in core_shifts:
            dy, dx = shifts[s_i]
            ps = p[6 + dy:58 + dy:2, 6 + dx:58 + dx:2]
            pgx = p_lum[6 + dy:58 + dy:2, 7 + dx:59 + dx:2] - p_lum[6 + dy:58 + dy:2, 5 + dx:57 + dx:2]
            pgy = p_lum[7 + dy:59 + dy:2, 6 + dx:58 + dx:2] - p_lum[5 + dy:57 + dy:2, 6 + dx:58 + dx:2]
            err = (np.abs(comp_s2 - ps[None, ...]).sum(axis=3) * wr_s2).sum(axis=(1, 2)) + (
                (np.abs(cgx_s2 - pgx[None, ...]) + np.abs(cgy_s2 - pgy[None, ...])) * wg_s2
            ).sum(axis=(1, 2))
            best_s2 = np.minimum(best_s2, err)
            shift_scores.append((float(err.min()), s_i))

        if float(best_s2.min()) > 22.0:
            for s_i in extra_shifts:
                dy, dx = shifts[s_i]
                ps = p[6 + dy:58 + dy:2, 6 + dx:58 + dx:2]
                pgx = p_lum[6 + dy:58 + dy:2, 7 + dx:59 + dx:2] - p_lum[6 + dy:58 + dy:2, 5 + dx:57 + dx:2]
                pgy = p_lum[7 + dy:59 + dy:2, 6 + dx:58 + dx:2] - p_lum[5 + dy:57 + dy:2, 6 + dx:58 + dx:2]
                err = (np.abs(comp_s2 - ps[None, ...]).sum(axis=3) * wr_s2).sum(axis=(1, 2)) + (
                    (np.abs(cgx_s2 - pgx[None, ...]) + np.abs(cgy_s2 - pgy[None, ...])) * wg_s2
                ).sum(axis=(1, 2))
                best_s2 = np.minimum(best_s2, err)
                shift_scores.append((float(err.min()), s_i))

        shift_scores.sort()
        top_shifts = [shift_scores[0][1]]
        for _, s_i in shift_scores[1:]:
            if s_i not in top_shifts:
                top_shifts.append(s_i)
                if len(top_shifts) >= 2:
                    break
        if 0 not in top_shifts and shift_scores[0][0] > 18.0:
            top_shifts.append(0)

        s2_full = np.full(len(syms), 1e9, dtype=np.float64)
        s2_full[cand_idx] = best_s2
        for st in uniq_sets:
            set_sq_mins[st].append(float(s2_full[set_masks[st]].min()))
        pass1[(r, c)] = (p, bg32, bg_lum, p_lum, cand_idx, opp_idx, top_shifts, s2_full)

    # Kunci tema template paling cocok secara global agar satu papan tidak mencampur set bidak berbeda
    best_set = uniq_sets[0]
    set_pen = 0.0
    if len(uniq_sets) > 1:
        set_means = {}
        for st in uniq_sets:
            vals = sorted(set_sq_mins[st])
            k_trim = max(1, int(round(0.85 * len(vals))))
            set_means[st] = sum(vals[:k_trim]) / k_trim
        best_set = min(uniq_sets, key=lambda st: set_means[st])
        set_pen = min(6.0, max(3.5, 0.14 * set_means[best_set]))

    set_w_idx = {st: np.array([i for i in prep["w_idx"] if set_ids[i] == st], dtype=np.int32) for st in uniq_sets}
    set_b_idx = {st: np.array([i for i in prep["b_idx"] if set_ids[i] == st], dtype=np.int32) for st in uniq_sets}
    set_all_idx = {st: np.array([i for i in range(len(syms)) if set_ids[i] == st], dtype=np.int32) for st in uniq_sets}

    def _eval_full(p, bg32, bg_lum, p_lum, idx_arr, shift_ids):
        comp_sub = t_use_a_sub[idx_arr] + bg32[None, None, None, :] * one_m_a[idx_arr]
        c_gx = t_lum_a_gx[idx_arr] - bg_lum * alpha_gx[idx_arr]
        c_gy = t_lum_a_gy[idx_arr] - bg_lum * alpha_gy[idx_arr]
        wr_c = w_rgb[idx_arr]
        wg_c = w_grad[idx_arr]
        out_v = np.full(len(idx_arr), 1e9, dtype=np.float64)
        for s_i in shift_ids:
            dy, dx = shifts[s_i]
            p_sub = p[6 + dy:58 + dy, 6 + dx:58 + dx]
            p_gx = p_lum[6 + dy:58 + dy, 7 + dx:59 + dx] - p_lum[6 + dy:58 + dy, 5 + dx:57 + dx]
            p_gy = p_lum[7 + dy:59 + dy, 6 + dx:58 + dx] - p_lum[5 + dy:57 + dy, 6 + dx:58 + dx]
            rgb_err = (np.abs(comp_sub - p_sub[None, ...]).sum(axis=3) * wr_c).sum(axis=(1, 2))
            grad_err = ((np.abs(c_gx - p_gx[None, ...]) + np.abs(c_gy - p_gy[None, ...])) * wg_c).sum(axis=(1, 2))
            out_v = np.minimum(out_v, rgb_err + grad_err)
        return out_v

    # Pass 2 (Presisi penuh 52x52): evaluasi penuh pada 6 template best_set (3x lebih cepat!),
    # serta cek silang set lain / warna lawan hanya bila error tinggi atau margin tipis (0% turun akurasi).
    raw_matches = {}
    for (r, c), (p, bg32, bg_lum, p_lum, cand_idx, opp_idx, top_shifts, s2_full) in pass1.items():
        is_w = side_map[(r, c)]
        if color_sep >= 22.0:
            prim_idx = set_w_idx[best_set] if is_w else set_b_idx[best_set]
        else:
            prim_idx = set_all_idx[best_set]

        best_tmpl = s2_full.copy()
        prim_vals = _eval_full(p, bg32, bg_lum, p_lum, prim_idx, top_shifts)
        best_tmpl[prim_idx] = prim_vals
        min_prim = float(prim_vals.min())

        # Jika skor tinggi (> 32) atau margin tipis (< 5), evaluasi juga set template lainnya secara penuh
        if len(uniq_sets) > 1:
            sorted_p = np.sort(prim_vals)
            prim_margin = float(sorted_p[1] - sorted_p[0]) if len(sorted_p) > 1 else 99.0
            if min_prim > 32.0 or prim_margin < 5.0:
                other_idx = np.array([i for i in cand_idx if set_ids[i] != best_set], dtype=np.int32)
                if len(other_idx):
                    best_tmpl[other_idx] = _eval_full(p, bg32, bg_lum, p_lum, other_idx, top_shifts)

        min_cand = float(best_tmpl[cand_idx].min())
        if opp_idx is not None and len(opp_idx):
            if min_cand > 35.0:
                # K-means keliru warna pada petak ini (mis. bidak putih ber-outline hitam tebal):
                # cari shift terbaik milik warna lawan dulu lalu evaluasi penuh + penalti 45.0!
                comp_o2 = t_use_a_sub[opp_idx, ::2, ::2, :] + bg32[None, None, None, :] * one_m_a[opp_idx, ::2, ::2, :]
                cgx_o2 = t_lum_a_gx[opp_idx, ::2, ::2] - bg_lum * alpha_gx[opp_idx, ::2, ::2]
                cgy_o2 = t_lum_a_gy[opp_idx, ::2, ::2] - bg_lum * alpha_gy[opp_idx, ::2, ::2]
                wr_o2, wg_o2 = w_rgb_s2[opp_idx], w_grad_s2[opp_idx]
                o_shifts = []
                for s_i, (dy, dx) in enumerate(shifts):
                    ps = p[6 + dy:58 + dy:2, 6 + dx:58 + dx:2]
                    pgx = p_lum[6 + dy:58 + dy:2, 7 + dx:59 + dx:2] - p_lum[6 + dy:58 + dy:2, 5 + dx:57 + dx:2]
                    pgy = p_lum[7 + dy:59 + dy:2, 6 + dx:58 + dx:2] - p_lum[5 + dy:57 + dy:2, 6 + dx:58 + dx:2]
                    err = (np.abs(comp_o2 - ps[None, ...]).sum(axis=3) * wr_o2).sum(axis=(1, 2)) + (
                        (np.abs(cgx_o2 - pgx[None, ...]) + np.abs(cgy_o2 - pgy[None, ...])) * wg_o2
                    ).sum(axis=(1, 2))
                    o_shifts.append((float(err.min()), s_i))
                o_shifts.sort()
                opp_top = [s_i for _, s_i in o_shifts[:3]]
                best_tmpl[opp_idx] = _eval_full(p, bg32, bg_lum, p_lum, opp_idx, opp_top) + 45.0
            else:
                best_tmpl[opp_idx] = min_cand + 45.0

        raw_matches[(r, c)] = best_tmpl

    fits = []
    for (r, c), best_tmpl in raw_matches.items():
        sc_dict = {s: 1e9 for s in "PNBRQKpnbrqk"}
        for i, s in enumerate(syms):
            val = float(best_tmpl[i]) + (0.0 if set_ids[i] == best_set else set_pen)
            if val < sc_dict[s]:
                sc_dict[s] = val

        sym_scores[r][c] = sc_dict
        rows[r][c] = min(sc_dict, key=sc_dict.get)
        fits.append(min(sc_dict.values()))

    return rows, sym_scores, (float(np.median(fits)) if fits else 1e9)


# ---- detektor generik (tidak bergantung tema bidak) : numpy + Pillow C-floodfill ----
from collections import deque


def _shift(m, dy, dx):
    out = np.zeros_like(m)
    H, W = m.shape
    ys, ye = max(0, dy), min(H, H + dy)
    xs, xe = max(0, dx), min(W, W + dx)
    out[ys:ye, xs:xe] = m[ys - dy:ye - dy, xs - dx:xe - dx]
    return out


def _erode(m):
    mp = np.pad(m, 1, mode="constant", constant_values=False)
    return m & mp[:-2, 1:-1] & mp[2:, 1:-1] & mp[1:-1, :-2] & mp[1:-1, 2:]


def _dilate(m):
    mp = np.pad(m, 1, mode="constant", constant_values=False)
    return m | mp[:-2, 1:-1] | mp[2:, 1:-1] | mp[1:-1, :-2] | mp[1:-1, 2:]


def _flood(seed_mask, allowed):
    """Flood fill 4-arah dari seed_mask di dalam allowed memakai propagasi boolean NumPy murni."""
    cur = seed_mask & allowed
    if not cur.any():
        return cur
    while True:
        nxt = cur.copy()
        nxt[1:, :] |= cur[:-1, :]
        nxt[:-1, :] |= cur[1:, :]
        nxt[:, 1:] |= cur[:, :-1]
        nxt[:, :-1] |= cur[:, 1:]
        nxt &= allowed
        if np.array_equal(nxt, cur):
            return cur
        cur = nxt


def _flood_outside(allowed):
    """Flood fill 4-arah dari seluruh tepi (border) memakai propagasi boolean NumPy murni."""
    cur = np.zeros_like(allowed, dtype=bool)
    cur[0, :] = allowed[0, :]
    cur[-1, :] = allowed[-1, :]
    cur[:, 0] = allowed[:, 0]
    cur[:, -1] = allowed[:, -1]
    if not cur.any():
        return cur
    while True:
        nxt = cur.copy()
        nxt[1:, :] |= cur[:-1, :]
        nxt[:-1, :] |= cur[1:, :]
        nxt[:, 1:] |= cur[:, :-1]
        nxt[:, :-1] |= cur[:, 1:]
        nxt &= allowed
        if np.array_equal(nxt, cur):
            return cur
        cur = nxt


def _largest_component(m):
    """Temukan komponen 4-connected terbesar menggunakan propagasi boolean NumPy murni."""
    rest = m.copy()
    best = None
    best_cnt = 0
    while rest.any():
        ys, xs = np.nonzero(rest)
        seed = np.zeros_like(rest)
        seed[ys[0], xs[0]] = True
        comp = _flood(seed, rest)
        rest &= ~comp
        cnt = int(comp.sum())
        if cnt > best_cnt:
            best_cnt = cnt
            best = comp
            if int(rest.sum()) <= best_cnt:
                break
    return best if best is not None else m


def _seed(shape, y, x):
    s = np.zeros(shape, dtype=bool)
    s[y, x] = True
    return s


def _piece_mask(p):
    """Segmentasi bidak dari kotak 64x64 (latar bertekstur maupun garis tipis). Mengembalikan (mask, bg) atau (None, bg)."""
    strips = np.concatenate([p[2:6, 16:48].reshape(-1, 3), p[16:44, 2:7].reshape(-1, 3), p[16:44, 57:62].reshape(-1, 3),
                             p[6:18, 4:10].reshape(-1, 3), p[6:18, 54:60].reshape(-1, 3)], axis=0)
    bg = np.median(strips, axis=0)
    bg_mad = float(np.median(np.abs(strips - bg)))
    thr = max(28.0, min(44.0, 24.0 + 1.8 * bg_mad))
    diff = np.abs(p - bg).max(axis=2)
    m = diff > thr
    if bg_mad >= 6.0 and int(m.sum()) < 164:
        return None, bg
    if bg_mad < 6.0:
        # Early exit sangat cepat untuk petak kosong polos
        if int((diff > 16.0).sum()) < 140:
            return None, bg
        # Jaga garis tepi tipis bidak terang di petak terang (mis. set neo/minimalis) sebelum flood-fill
        gx = np.abs(p[:, 1:] - p[:, :-1]).max(axis=2)
        gy = np.abs(p[1:, :] - p[:-1, :]).max(axis=2)
        edge = np.zeros((64, 64), dtype=bool)
        gx_hi = gx > 24.0
        gy_hi = gy > 24.0
        edge[:, 1:] |= gx_hi
        edge[:, :-1] |= gx_hi
        edge[1:, :] |= gy_hi
        edge[:-1, :] |= gy_hi
        m |= edge & (diff > 16.0)
    # Buang bintik 1px terisolasi dengan slice padded tanpa 8 panggilan _shift
    mp = np.pad(m.astype(np.uint8), 1, mode="constant")
    nbr = (
        mp[:-2, :-2] + mp[:-2, 1:-1] + mp[:-2, 2:]
        + mp[1:-1, :-2] + mp[1:-1, 2:]
        + mp[2:, :-2] + mp[2:, 1:-1] + mp[2:, 2:]
    )
    m &= (nbr >= 2)
    m[0, :] = m[-1, :] = m[:, 0] = m[:, -1] = False
    if int(m.sum()) < 164:
        return None, bg
    m = _largest_component(m)
    outside = _flood_outside(~m)   # isi lubang di dalam bidak (1 panggilan C floodfill)
    m = ~outside
    ys, xs = np.nonzero(m)
    if len(ys) == 0 or (ys.max() - ys.min()) < 22 or m.mean() < 0.12 or m[18:54, 14:50].mean() < 0.18:
        return None, bg
    return m, bg


def _border_seed(shape):
    s = np.zeros(shape, dtype=bool)
    s[0, :] = s[-1, :] = s[:, 0] = s[:, -1] = True
    return s


def _norm_mask(m, size=32):
    ys, xs = np.nonzero(m)
    crop = m[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    img = Image.fromarray((crop * 255).astype(np.uint8)).resize((size, size), Image.BILINEAR)
    return np.asarray(img, dtype=np.float32) > 127


def _iou(a, b):
    return float((a & b).sum()) / max(1, int((a | b).sum()))


_TM_CACHE = None


def _template_masks():
    """Siluet tiap jenis bidak dari semua set template yang tersedia (di-cache sebagai array 3D)."""
    global _TM_CACHE
    if _TM_CACHE is None:
        syms, _, t_alpha = get_pieces()
        raw = {k: [] for k in "pnbrqk"}
        for i, s in enumerate(syms):
            a = t_alpha[i, :, :, 0] > 0.4
            if a.sum() > 50:
                raw[s.lower()].append(_norm_mask(a))
        _TM_CACHE = {k: (np.stack(v, axis=0) if v else np.zeros((0, 32, 32), dtype=bool)) for k, v in raw.items()}
    return _TM_CACHE


def _head_metrics(nm):
    """Proporsi bagian atas siluet ternormalisasi: bedakan puncak rata Benteng vs ujung runcing Gajah."""
    top = nm[:7, :]
    mid = nm[10:22, :]
    tc = np.nonzero(top.max(axis=0))[0]
    mc = np.nonzero(mid.max(axis=0))[0]
    top_w = (int(np.ptp(tc)) + 1) if len(tc) else 0
    mid_w = (int(np.ptp(mc)) + 1) if len(mc) else 1
    return float(top.mean()), top_w / max(1, mid_w)


_PIECE_STD_CAPS = {"q": 1, "r": 2, "b": 2, "n": 2, "p": 8}


def _quota_overflow(cnt):
    """Hitung pelanggaran kuota bidak yang mustahil secara aturan catur (termasuk promosi > pion hilang)."""
    p_over = max(0, cnt["p"] - 8)
    promo_budget = max(0, 8 - cnt["p"])
    promo_needed = sum(max(0, cnt[t] - _PIECE_STD_CAPS[t]) for t in "qrbn")
    return p_over + max(0, promo_needed - promo_budget), promo_needed


def _repair_nonking_quotas(items, allow_fn=None):
    """Perbaiki kelebihan kuota perwira/pion secara bebas-kaskade memakai skor kandidat berikutnya."""
    cnt = {k: 0 for k in _PIECE_STD_CAPS}
    for _, pt, sz, _ in items:
        if pt in cnt:
            cnt[pt] += sz

    cur_ov = _quota_overflow(cnt)
    while cur_ov[0] > 0:
        best = None
        for idx, (key, cur_t, sz, sc_map) in enumerate(items):
            if cur_t not in cnt or cnt[cur_t] <= _PIECE_STD_CAPS[cur_t]:
                continue
            cur_sc = sc_map.get(cur_t, -1e9)
            for alt in "qrbnp":
                if alt == cur_t:
                    continue
                if allow_fn and not allow_fn(key, alt):
                    continue
                alt_sc = sc_map.get(alt, -1e9)
                if alt_sc <= -1e8:
                    continue
                nc = dict(cnt)
                nc[cur_t] -= sz
                nc[alt] += sz
                nov = _quota_overflow(nc)
                if nov[0] < cur_ov[0]:
                    rank = (cur_sc - alt_sc, nov[0], nov[1])
                    if best is None or rank < best[0]:
                        best = (rank, idx, alt, nc, nov)
        if best is None:
            break
        _, idx, alt, cnt, cur_ov = best
        items[idx][1] = alt
    return items


def _read_generic_scored(arr, swap=False):
    """Baca papan tanpa template warna; kembalikan (rows[8][8], rata-rata IoU bentuk terbaik)."""
    pcs = {}
    for r in range(8):
        for c in range(8):
            p = arr[r * 64:(r + 1) * 64, c * 64:(c + 1) * 64]
            m, bg = _piece_mask(p)
            if m is None:
                continue
            inner = _erode(_erode(m))
            if inner.sum() < 30:
                inner = m
            pcs[(r, c)] = dict(mask=m, nm=_norm_mask(m), rgb=np.median(p[inner], axis=0),
                               h=int(np.ptp(np.nonzero(m)[0])) + 1, w=int(np.ptp(np.nonzero(m)[1])) + 1,
                               area=int(m.sum()))
    if len(pcs) < 2:
        return None, 0.0
    keys = list(pcs)
    cols = np.array([pcs[k]["rgb"] for k in keys])
    lum = cols @ np.array([0.299, 0.587, 0.114])
    cen = np.array([cols[int(np.argmin(lum))], cols[int(np.argmax(lum))]])   # [gelap, terang]
    for _ in range(12):
        lab = np.argmin(((cols[:, None, :] - cen[None]) ** 2).sum(2), axis=1)
        for j in (0, 1):
            if (lab == j).any():
                cen[j] = cols[lab == j].mean(0)
    if np.linalg.norm(cen[0] - cen[1]) < 30 or len(set(lab)) < 2:
        return None, 0.0
    white_label = 0 if swap else 1
    tmpl = _template_masks()
    rows = [[None] * 8 for _ in range(8)]
    iou_scores = []
    for side in (0, 1):
        grp = [k for k, l in zip(keys, lab) if l == side]
        # klaster bentuk (render identik => IoU tinggi)
        cl = []
        for k in grp:
            P_ = pcs[k]
            best, bi = 0.0, -1
            for i, cc in enumerate(cl):
                if abs(cc["h"] - P_["h"]) <= 2 and abs(cc["w"] - P_["w"]) <= 3:
                    s = _iou(cc["nm"], P_["nm"])
                    if s > best:
                        best, bi = s, i
            if bi >= 0 and best >= 0.87:
                cl[bi]["mem"].append(k)
            else:
                cl.append(dict(nm=P_["nm"], h=P_["h"], w=P_["w"], area=P_["area"], mem=[k]))
        max_h = max(x["h"] for x in cl)
        max_area = max(x["area"] for x in cl)
        types = "pnbrqk"
        r_idx, b_idx = types.index("r"), types.index("b")
        cost = np.zeros((len(cl), 6))
        for i, cc in enumerate(cl):
            nm = cc["nm"]
            for j, t in enumerate(types):
                t_arr = tmpl[t]
                if len(t_arr):
                    inter = (t_arr & nm[None, ...]).sum(axis=(1, 2))
                    union = np.maximum(1, (t_arr | nm[None, ...]).sum(axis=(1, 2)))
                    cost[i, j] = float((inter / union).max())
                else:
                    cost[i, j] = 0.0
            top_fill, top_ratio = _head_metrics(cc["nm"])
            if top_fill >= 0.50 and top_ratio >= 0.90:
                cost[i, r_idx] += 0.04
                cost[i, b_idx] -= 0.04
            elif top_fill <= 0.30 and top_ratio <= 0.55 and (cc["h"] >= 0.85 * max_h or cc["area"] > 0.72 * max_area):
                cost[i, r_idx] -= 0.03
                cost[i, b_idx] += 0.02
            no_back = all(1 <= r <= 6 for r, _ in cc["mem"])
            if not no_back:
                cost[i, 0] = -1.0   # pion mustahil berada di baris 0 atau 7
            compact = (cc["area"] <= 0.72 * max_area) and (cc["h"] <= max(48, 0.90 * max_h))
            if len(cc["mem"]) >= 2 and no_back and compact and len(cl) > 1:
                cost[i, 0] += 0.05 * min(len(cc["mem"]), 4)

        chosen = [int(np.argmax(cost[i])) for i in range(len(cl))]
        king_cls = [i for i, j in enumerate(chosen) if j == 5]
        if len(king_cls) > 1:
            best_k = max(king_cls, key=lambda i: cost[i, 5] - float(np.max(cost[i, :5])))
            for i in king_cls:
                if i != best_k:
                    chosen[i] = int(np.argmax(cost[i, :5]))

        q_items = []
        for i, cc in enumerate(cl):
            if chosen[i] != 5:
                q_items.append([i, types[chosen[i]], len(cc["mem"]), {types[j]: float(cost[i, j]) for j in range(5)}])
        if q_items:
            _repair_nonking_quotas(
                q_items,
                allow_fn=lambda idx, alt: alt != "p" or (all(1 <= rr <= 6 for rr, _ in cl[idx]["mem"]) and cost[idx, 0] > -0.5),
            )
            for idx, pt, _, _ in q_items:
                chosen[idx] = types.index(pt)

        is_white = (side == white_label)
        for i, cc in enumerate(cl):
            sym = types[chosen[i]]
            sym = sym.upper() if is_white else sym
            iou_scores.extend([float(cost[i, chosen[i]])] * len(cc["mem"]))
            for (r, c) in cc["mem"]:
                rows[r][c] = sym
    mean_iou = float(np.mean(iou_scores)) if iou_scores else 0.0
    return rows, mean_iou


def read_generic(arr, swap=False):
    """Baca papan tanpa template warna: warna dari klaster terang/gelap, jenis dari bentuk siluet.
    Mengembalikan rows[8][8] berisi simbol FEN / None, atau None kalau gagal."""
    return _read_generic_scored(arr, swap)[0]


def _detect_flipped(rows, flip_hint="auto", side_hint="auto"):
    """Deteksi orientasi papan berdasarkan distribusi kedua warna, Raja/Benteng ujung, dan klaster pion."""
    if flip_hint in ("yes", "no"):
        return flip_hint == "yes"
    weights = {"k": 5.0, "p": 1.8, "r": 1.3, "q": 0.9, "b": 0.9, "n": 0.9}
    wp_top = sum(1 for r in (1, 2) for x in rows[r] if x == "P")
    wp_bot = sum(1 for r in (5, 6) for x in rows[r] if x == "P")
    bp_top = sum(1 for r in (1, 2) for x in rows[r] if x == "p")
    bp_bot = sum(1 for r in (5, 6) for x in rows[r] if x == "p")
    wk_r = next((r for r in range(8) for x in rows[r] if x == "K"), None)
    bk_r = next((r for r in range(8) for x in rows[r] if x == "k"), None)

    score = 0.0
    for r in range(8):
        dist = (3.5 - r) / 3.5  # +1.0 di paling atas (r=0), -1.0 di paling bawah (r=7)
        for c in range(8):
            ch = rows[r][c]
            if not ch:
                continue
            low = ch.lower()
            w = weights.get(low, 0.9)
            if low == "k":
                if r in (0, 7):
                    w += 2.5
                elif r in (1, 6):
                    w += 1.0
            elif low == "r" and r in (0, 7):
                w += 0.9
            elif low == "p":
                if ch.isupper() and ((r in (1, 2) and wp_top >= 2) or (r in (5, 6) and wp_bot >= 2)):
                    w += 1.2
                elif ch.islower() and ((r in (1, 2) and bp_top >= 2) or (r in (5, 6) and bp_bot >= 2)):
                    w += 1.2
            score += (w * dist) if ch.isupper() else (-w * dist)

    if wk_r is not None and bk_r is not None:
        if wk_r <= 1 and bk_r >= 6:
            score += 8.0
        elif bk_r <= 1 and wk_r >= 6:
            score -= 8.0

    if abs(score) < 0.35 and side_hint in ("w", "b"):
        return side_hint == "b"
    return score > 0.0


def _finish(rows, sym_scores, flip, turn, side_hint="auto"):
    """Deteksi orientasi, rapikan bidak mustahil, dan susun FEN. sym_scores boleh None (jalur generik)."""
    flipped = _detect_flipped(rows, flip, side_hint=side_hint)
    if flipped:
        rows = [row[::-1] for row in rows[::-1]]
        if sym_scores is not None:
            sym_scores = [row[::-1] for row in sym_scores[::-1]]

    if sym_scores is not None:
        for r in (0, 7):
            for c in range(8):
                if sym_scores[r][c] is not None:
                    sym_scores[r][c]["P"] = 1e9
                    sym_scores[r][c]["p"] = 1e9
                    rows[r][c] = min(sym_scores[r][c], key=sym_scores[r][c].get)

        for k_sym, others, is_white in (("K", "QRNBP", True), ("k", "qrnbp", False)):
            cands = [(r, c) for r in range(8) for c in range(8)
                     if rows[r][c] is not None and (rows[r][c].isupper() == is_white)]
            if not cands:
                cands = [(r, c) for r in range(8) for c in range(8) if rows[r][c] is not None]
            if cands:
                best_rc = max(cands, key=lambda rc: min(sym_scores[rc[0]][rc[1]][o] for o in others) - sym_scores[rc[0]][rc[1]][k_sym])
                rows[best_rc[0]][best_rc[1]] = k_sym
                for r, c in cands:
                    if (r, c) != best_rc and rows[r][c] == k_sym:
                        rows[r][c] = min(others, key=lambda o: sym_scores[r][c][o])

        for is_white in (True, False):
            k_sym = "K" if is_white else "k"
            sq_items = []
            for r in range(8):
                for c in range(8):
                    ch = rows[r][c]
                    if ch is None or (ch.isupper() != is_white) or ch == k_sym:
                        continue
                    sc = sym_scores[r][c]
                    if sc is None:
                        continue
                    scores_map = {o: -sc[o.upper() if is_white else o] for o in "qrbnp"}
                    sq_items.append([(r, c), ch.lower(), 1, scores_map])
            if sq_items:
                _repair_nonking_quotas(sq_items, allow_fn=lambda rc, alt: not (alt == "p" and rc[0] in (0, 7)))
                for (r, c), pt, _, _ in sq_items:
                    rows[r][c] = pt.upper() if is_white else pt
    else:
        for r in (0, 7):
            for c in range(8):
                if rows[r][c] == "P":
                    rows[r][c] = "N"
                elif rows[r][c] == "p":
                    rows[r][c] = "n"
        for k_sym, repl in (("K", "N"), ("k", "n")):
            ks = [(r, c) for r in range(8) for c in range(8) if rows[r][c] == k_sym]
            for r, c in ks[1:]:
                rows[r][c] = repl

    place = []
    for row in rows:
        s, n = "", 0
        for x in row:
            if x is None:
                n += 1
            else:
                s += (str(n) if n else "") + x
                n = 0
        place.append(s + (str(n) if n else ""))
    cas = ""
    if rows[7][4] == "K":
        cas += ("K" if rows[7][7] == "R" else "") + ("Q" if rows[7][0] == "R" else "")
    if rows[0][4] == "k":
        cas += ("k" if rows[0][7] == "r" else "") + ("q" if rows[0][0] == "r" else "")
    return "/".join(place) + f" {turn} {cas or '-'} - 0 1", flipped


def _fen_status(fen):
    try:
        b = chess.Board(fen)
        b.castling_rights = b.clean_castling_rights()
        st = b.status() & ~chess.STATUS_OPPOSITE_CHECK
        return (st == 0), bin(int(st)).count("1")
    except Exception:
        return False, 99


FIT_KNOWN = 36.0   # di atas ini atau jika non-pion / margin meragukan => bandingkan juga dengan detektor generik


def _known_metrics(rows, sym_scores):
    """Ukur keyakinan template: error kuartil atas non-pion dan jumlah bidak bermargin tipis."""
    np_errs, margins = [], []
    for r in range(8):
        for c in range(8):
            ch = rows[r][c]
            sc = sym_scores[r][c] if sym_scores else None
            if not ch or not sc:
                continue
            best_v = sc[ch]
            sec_v = min(v for k, v in sc.items() if k.lower() != ch.lower())
            margins.append(sec_v - best_v)
            if ch.lower() != "p":
                np_errs.append(best_v)
    return dict(
        np_p75=float(np.percentile(np_errs, 75)) if np_errs else 0.0,
        low_margins=sum(1 for m in margins if m < 4.5),
        med_margin=float(np.median(margins)) if margins else 99.0,
    )


def _board_anomaly(fen):
    """Skor ketidakwajaran jumlah bidak (mis. >2 Gajah/Kuda/Benteng yang kerap menandakan salah klasifikasi)."""
    place = fen.split()[0]
    anom = 0
    for is_upper in (True, False):
        cnt = {k: 0 for k in "pqrbnk"}
        for ch in place:
            if ch.isalpha() and (ch.isupper() == is_upper):
                cnt[ch.lower()] += 1
        ex_q = max(0, cnt["q"] - 1)
        ex_minor = max(0, cnt["r"] - 2) + max(0, cnt["b"] - 2) + max(0, cnt["n"] - 2)
        anom += ex_q + 4 * ex_minor
        if cnt["k"] != 1:
            anom += 12
        if (ex_q + ex_minor) > max(0, 8 - cnt["p"]):
            anom += 12
    return anom


def read_board(im, box, flip, turn, swap=False, debug=None, side_hint="auto", need_crop=False):
    rgb = im if im.mode == "RGB" else im.convert("RGB")
    b = rgb.crop(tuple(box)).resize((512, 512), Image.LANCZOS)
    arr = np.asarray(b, dtype=np.float32)
    rows_k, sc_k, fit = _read_known(arr, swap)
    qm = _known_metrics(rows_k, sc_k)
    fen_k, fl_k = _finish(rows_k, sc_k, flip, turn, side_hint=side_hint)
    known_ok, known_errs = _fen_status(fen_k)
    known_anom = _board_anomaly(fen_k)
    choice = ("template", fen_k, fl_k)
    if debug is not None:
        debug.update(fit=fit, known_anom=known_anom, **qm)

    trusted_known = (
        known_ok and known_anom == 0 and fit <= FIT_KNOWN
        and qm["np_p75"] <= 40.0 and qm["low_margins"] <= 1
    )
    if not trusted_known:
        try:
            rows_g, gen_iou = _read_generic_scored(arr, swap)
        except Exception as e:
            print("[generic] gagal:", e)
            rows_g, gen_iou = None, 0.0
        if rows_g is not None:
            fen_g, fl_g = _finish(rows_g, None, flip, turn, side_hint=side_hint)
            gen_ok, gen_errs = _fen_status(fen_g)
            gen_anom = _board_anomaly(fen_g)
            if debug is not None:
                debug.update(gen_iou=gen_iou, gen_anom=gen_anom, fen_g=fen_g)
            prefer_gen = False
            if (gen_errs, gen_anom) < (known_errs, known_anom):
                if gen_errs < known_errs or fit > FIT_KNOWN or qm["np_p75"] > 40.0 or known_anom >= 3:
                    prefer_gen = True
            elif (gen_errs, gen_anom) == (known_errs, known_anom):
                weak_tmpl = (fit > FIT_KNOWN) or (qm["np_p75"] > 42.0) or (fit > 30.0 and qm["low_margins"] >= 2)
                if weak_tmpl and gen_iou >= 0.74:
                    prefer_gen = True
            if prefer_gen:
                choice = ("generik", fen_g, fl_g)
    crop_b64 = ""
    if need_crop:
        buf = io.BytesIO()
        b.save(buf, "PNG")
        crop_b64 = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    return choice[1], choice[2], crop_b64, choice[0]


# ---------- 4. Flask Routes & API ----------
app = Flask(__name__)


def board_problems(b):
    st = b.status()
    return ", ".join(s.name for s in chess.Status if s and (st & s)) or "tidak valid"


def load_board(fen):
    """Muat FEN, rapikan hak rokade/en-passant yang tidak masuk akal, dan perbaiki giliran bila 'skak ganda'."""
    b = chess.Board(fen)
    b.castling_rights = b.clean_castling_rights()
    try:
        if b.ep_square is not None and not b.has_legal_en_passant():
            b.ep_square = None
    except Exception:
        b.ep_square = None
    if not b.is_valid() and (b.status() & chess.STATUS_OPPOSITE_CHECK):
        b.turn = not b.turn
    return b


def replay_with_warn(start, moves, extra=None):
    """Putar ulang daftar langkah UCI dan beri peringatan jika ada langkah tidak sah di daftar moves."""
    board = load_board(start or chess.STARTING_FEN)
    start_fen = board.fen()
    ucis, sans, fens = [], [], [start_fen]
    warn = None
    seq = [(i, u, False) for i, u in enumerate(moves or [])] + ([(len(moves or []), extra, True)] if extra else [])
    for idx, u, is_extra in seq:
        try:
            m = chess.Move.from_uci(u)
        except Exception:
            m = None
        if m is None or m not in board.legal_moves:
            if is_extra:
                raise ValueError("Langkah tidak sah.")
            warn = f"Sebagian langkah diabaikan mulai langkah #{idx + 1} ({u}) karena tidak sah."
            break
        sans.append(board.san(m))
        board.push(m)
        ucis.append(m.uci())
        fens.append(board.fen())
    return board, start_fen, ucis, sans, fens, warn


def replay(start, moves, extra=None):
    """Putar ulang daftar langkah UCI dari posisi awal. Mengembalikan (board, start_fen, ucis, sans, fens)."""
    return replay_with_warn(start, moves, extra)[:5]


def state_json(board, start, ucis, sans, fens):
    over = board.is_game_over(claim_draw=True)
    out = board.outcome(claim_draw=True) if over else None
    return dict(
        start=start, fen=board.fen(), moves=ucis, sans=sans, fens=fens,
        legal=[m.uci() for m in board.legal_moves],
        turn="w" if board.turn else "b",
        over=over,
        result=out.result() if out else None,
        reason=out.termination.name if out else None,
        check=board.is_check(),
    )


def err_text(e):
    return str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"


ENGINE_ERR = [None]


def _engine_status_payload():
    name = None
    has_mpv = False
    if ENGINE is not None:
        try:
            name = ENGINE.id.get("name")
            has_mpv = "MultiPV" in getattr(ENGINE, "options", {})
        except Exception as e:
            print(f"[status] engine id error: {e}")
    else:
        has_mpv = ACTIVE_ENGINE_ID != "cstal"
    cat = _engine_catalog()
    cur_id = ACTIVE_ENGINE_ID or (cat[0]["id"] if cat else "cstal")
    engines = [{
        "id": it["id"],
        "label": it["label"],
        "short": it["short"],
        "role": it["role"],
        "installed": it["installed"],
        "active": it["id"] == cur_id,
    } for it in cat]
    return {
        "ready": ENGINE is not None,
        "name": name,
        "short_name": _active_engine_short(),
        "active": cur_id,
        "multipv": has_mpv,
        "engines": engines,
        "error": ENGINE_ERR[0],
    }


@app.get("/status")
def status():
    return jsonify(_engine_status_payload())


@app.post("/api/engine/select")
def api_engine_select():
    d = request.get_json(force=True) or {}
    target_id = str(d.get("id") or "").strip()
    if not target_id:
        return jsonify(ok=False, error="ID engine tidak boleh kosong.")
    try:
        switch_engine(target_id)
        payload = _engine_status_payload()
        payload["ok"] = True
        return jsonify(payload)
    except Exception as e:
        payload = _engine_status_payload()
        payload["ok"] = False
        payload["error"] = err_text(e)
        return jsonify(payload)


@app.get("/")
@app.get("/play")
@app.get("/analisa")
def index():
    return UI_HTML


@app.before_request
def _guard_disabled_monitor():
    if not MONITOR_ENABLED:
        if request.path == "/monitor":
            return "<h2>404 - Fitur Monitor sedang dinonaktifkan sementara.</h2><p><a href='/'>Kembali ke Patricia Chess Suite</a></p>", 404
        if request.path.startswith("/api/monitor/"):
            return jsonify(error="Fitur Monitor sedang dinonaktifkan sementara."), 404


@app.get("/monitor")
def monitor_page():
    return MONITOR_HTML


_PIECE_VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
CLASS_ORDER = ("splendid", "perfect", "best", "excellent", "interesting", "okay", "opening", "inacc", "miss", "mistake", "blunder")

# Buku pembukaan ECO standar (dipakai untuk deteksi pembukaan + klasifikasi Opening)
_OPENING_LINES = [
    ("A00", "Polish (Orangutan) Opening", "b4"),
    ("A00", "Grob's Attack", "g4"),
    ("A00", "Saragossa Opening", "c3"),
    ("A00", "Van't Kruijs Opening", "e3"),
    ("A01", "Nimzo-Larsen Attack", "b3"),
    ("A02", "Bird's Opening", "f4"),
    ("A03", "Bird's Opening: Dutch Variation", "f4 d5"),
    ("A04", "Zukertort Opening", "Nf3"),
    ("A06", "Réti Opening", "Nf3 d5"),
    ("A07", "King's Indian Attack", "Nf3 d5 g3"),
    ("A09", "Réti Opening: Advance", "Nf3 d5 c4"),
    ("A09", "Réti Opening: Advance Variation", "Nf3 d5 c4 d4"),
    ("A10", "English Opening", "c4"),
    ("A13", "English Opening: Agincourt Defense", "c4 e6"),
    ("A15", "English Opening: Anglo-Indian", "c4 Nf6"),
    ("A20", "English Opening: King's English", "c4 e5"),
    ("A21", "English Opening: Reversed Sicilian", "c4 e5 Nc3"),
    ("A22", "English Opening: Two Knights", "c4 e5 Nc3 Nf6"),
    ("A28", "English Opening: Four Knights", "c4 e5 Nc3 Nf6 Nf3 Nc6"),
    ("A30", "English Opening: Symmetrical", "c4 c5"),
    ("A34", "English Opening: Symmetrical Four Knights", "c4 c5 Nc3 Nc6 Nf3 Nf6"),
    ("A40", "Queen's Pawn Opening", "d4"),
    ("A40", "Englund Gambit", "d4 e5"),
    ("A41", "Queen's Pawn: Wade Defense", "d4 d6"),
    ("A43", "Old Benoni Defense", "d4 c5"),
    ("A45", "Indian Defense", "d4 Nf6"),
    ("A45", "Trompowsky Attack", "d4 Nf6 Bg5"),
    ("A45", "London System", "d4 Nf6 Bf4"),
    ("A46", "Torre Attack", "d4 Nf6 Nf3 e6 Bg5"),
    ("A48", "London System: King's Indian Setup", "d4 Nf6 Nf3 g6 Bf4"),
    ("A51", "Budapest Gambit", "d4 Nf6 c4 e5"),
    ("A53", "Old Indian Defense", "d4 Nf6 c4 d6"),
    ("A56", "Benoni Defense", "d4 Nf6 c4 c5"),
    ("A57", "Benko Gambit", "d4 Nf6 c4 c5 d5 b5"),
    ("A60", "Modern Benoni", "d4 Nf6 c4 c5 d5 e6"),
    ("A70", "Benoni: Classical Variation", "d4 Nf6 c4 c5 d5 e6 Nc3 exd5 cxd5 d6 e4"),
    ("A80", "Dutch Defense", "d4 f5"),
    ("A84", "Dutch Defense: Classical", "d4 f5 c4 e6"),
    ("A87", "Dutch Defense: Leningrad", "d4 f5 c4 Nf6 g3 g6 Bg2 Bg7"),
    ("A90", "Dutch Defense: Stonewall", "d4 f5 c4 Nf6 g3 e6 Bg2 d5"),
    ("B00", "King's Pawn Opening", "e4"),
    ("B00", "Owen's Defense", "e4 b6"),
    ("B00", "Nimzowitsch Defense", "e4 Nc6"),
    ("B01", "Scandinavian Defense", "e4 d5"),
    ("B01", "Scandinavian Defense: Mieses-Kotroc", "e4 d5 exd5 Qxd5 Nc3 Qa5"),
    ("B01", "Scandinavian Defense: Modern", "e4 d5 exd5 Nf6"),
    ("B02", "Alekhine's Defense", "e4 Nf6"),
    ("B03", "Alekhine's Defense: Four Pawns Attack", "e4 Nf6 e5 Nd5 d4 d6 c4 Nb6 f4"),
    ("B06", "Modern Defense", "e4 g6"),
    ("B07", "Pirc Defense", "e4 d6"),
    ("B07", "Pirc Defense: Classical", "e4 d6 d4 Nf6 Nc3"),
    ("B09", "Pirc Defense: Austrian Attack", "e4 d6 d4 Nf6 Nc3 g6 f4"),
    ("B10", "Caro-Kann Defense", "e4 c6"),
    ("B12", "Caro-Kann Defense: Advance", "e4 c6 d4 d5 e5"),
    ("B12", "Caro-Kann Defense: Tal Variation", "e4 c6 d4 d5 e5 Bf5 h4"),
    ("B13", "Caro-Kann Defense: Exchange", "e4 c6 d4 d5 exd5 cxd5"),
    ("B14", "Caro-Kann Defense: Panov Attack", "e4 c6 d4 d5 exd5 cxd5 c4"),
    ("B15", "Caro-Kann Defense: Two Knights", "e4 c6 Nc3 d5 Nf3"),
    ("B17", "Caro-Kann Defense: Karpov Variation", "e4 c6 d4 d5 Nc3 dxe4 Nxe4 Nd7"),
    ("B18", "Caro-Kann Defense: Classical", "e4 c6 d4 d5 Nc3 dxe4 Nxe4 Bf5"),
    ("B20", "Sicilian Defense", "e4 c5"),
    ("B21", "Sicilian Defense: Smith-Morra Gambit", "e4 c5 d4 cxd4 c3"),
    ("B22", "Sicilian Defense: Alapin Variation", "e4 c5 c3"),
    ("B23", "Sicilian Defense: Closed", "e4 c5 Nc3"),
    ("B27", "Sicilian Defense: Hyperaccelerated Dragon", "e4 c5 Nf3 g6"),
    ("B30", "Sicilian Defense: Old Sicilian", "e4 c5 Nf3 Nc6"),
    ("B30", "Sicilian Defense: Rossolimo", "e4 c5 Nf3 Nc6 Bb5"),
    ("B32", "Sicilian Defense: Kalashnikov", "e4 c5 Nf3 Nc6 d4 cxd4 Nxd4 e5"),
    ("B33", "Sicilian Defense: Sveshnikov", "e4 c5 Nf3 Nc6 d4 cxd4 Nxd4 Nf6 Nc3 e5"),
    ("B35", "Sicilian Defense: Accelerated Dragon", "e4 c5 Nf3 Nc6 d4 cxd4 Nxd4 g6"),
    ("B40", "Sicilian Defense: French Variation", "e4 c5 Nf3 e6"),
    ("B42", "Sicilian Defense: Kan", "e4 c5 Nf3 e6 d4 cxd4 Nxd4 a6"),
    ("B45", "Sicilian Defense: Taimanov", "e4 c5 Nf3 e6 d4 cxd4 Nxd4 Nc6"),
    ("B50", "Sicilian Defense: Modern", "e4 c5 Nf3 d6"),
    ("B51", "Sicilian Defense: Moscow Variation", "e4 c5 Nf3 d6 Bb5+"),
    ("B54", "Sicilian Defense: Open", "e4 c5 Nf3 d6 d4 cxd4 Nxd4"),
    ("B60", "Sicilian Defense: Richter-Rauzer", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 Nc6 Bg5"),
    ("B70", "Sicilian Defense: Dragon", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 g6"),
    ("B76", "Sicilian Defense: Dragon Yugoslav Attack", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 g6 Be3 Bg7 f3"),
    ("B80", "Sicilian Defense: Scheveningen", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 e6"),
    ("B90", "Sicilian Defense: Najdorf", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6"),
    ("B96", "Sicilian Defense: Najdorf English Attack", "e4 c5 Nf3 d6 d4 cxd4 Nxd4 Nf6 Nc3 a6 Be3"),
    ("C00", "French Defense", "e4 e6"),
    ("C01", "French Defense: Exchange", "e4 e6 d4 d5 exd5 exd5"),
    ("C02", "French Defense: Advance", "e4 e6 d4 d5 e5"),
    ("C03", "French Defense: Tarrasch", "e4 e6 d4 d5 Nd2"),
    ("C11", "French Defense: Classical", "e4 e6 d4 d5 Nc3 Nf6"),
    ("C13", "French Defense: Burn Variation", "e4 e6 d4 d5 Nc3 Nf6 Bg5"),
    ("C15", "French Defense: Winawer", "e4 e6 d4 d5 Nc3 Bb4"),
    ("C20", "King's Pawn Game", "e4 e5"),
    ("C21", "Center Game", "e4 e5 d4 exd4"),
    ("C21", "Danish Gambit", "e4 e5 d4 exd4 c3"),
    ("C23", "Bishop's Opening", "e4 e5 Bc4"),
    ("C25", "Vienna Game", "e4 e5 Nc3"),
    ("C29", "Vienna Gambit", "e4 e5 Nc3 Nf6 f4"),
    ("C30", "King's Gambit", "e4 e5 f4"),
    ("C33", "King's Gambit Accepted", "e4 e5 f4 exf4"),
    ("C40", "King's Knight Opening", "e4 e5 Nf3"),
    ("C41", "Philidor Defense", "e4 e5 Nf3 d6"),
    ("C42", "Petrov's Defense", "e4 e5 Nf3 Nf6"),
    ("C42", "Stafford Gambit", "e4 e5 Nf3 Nf6 Nxe5 Nc6"),
    ("C44", "Scotch Game", "e4 e5 Nf3 Nc6 d4"),
    ("C45", "Scotch Game: Classical", "e4 e5 Nf3 Nc6 d4 exd4 Nxd4 Bc5"),
    ("C46", "Three Knights Game", "e4 e5 Nf3 Nc6 Nc3"),
    ("C47", "Four Knights Game", "e4 e5 Nf3 Nc6 Nc3 Nf6"),
    ("C50", "Italian Game", "e4 e5 Nf3 Nc6 Bc4"),
    ("C50", "Italian Game: Giuoco Piano", "e4 e5 Nf3 Nc6 Bc4 Bc5"),
    ("C51", "Italian Game: Evans Gambit", "e4 e5 Nf3 Nc6 Bc4 Bc5 b4"),
    ("C53", "Italian Game: Classical Giuoco Piano", "e4 e5 Nf3 Nc6 Bc4 Bc5 c3"),
    ("C54", "Italian Game: Giuoco Pianissimo", "e4 e5 Nf3 Nc6 Bc4 Bc5 c3 Nf6 d3"),
    ("C55", "Italian Game: Two Knights Defense", "e4 e5 Nf3 Nc6 Bc4 Nf6"),
    ("C57", "Italian Game: Two Knights Attack", "e4 e5 Nf3 Nc6 Bc4 Nf6 Ng5"),
    ("C60", "Ruy Lopez", "e4 e5 Nf3 Nc6 Bb5"),
    ("C65", "Ruy Lopez: Berlin Defense", "e4 e5 Nf3 Nc6 Bb5 Nf6"),
    ("C70", "Ruy Lopez: Morphy Defense", "e4 e5 Nf3 Nc6 Bb5 a6"),
    ("C78", "Ruy Lopez: Morphy Closed Setup", "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O"),
    ("C84", "Ruy Lopez: Closed", "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7"),
    ("C89", "Ruy Lopez: Marshall Attack", "e4 e5 Nf3 Nc6 Bb5 a6 Ba4 Nf6 O-O Be7 Re1 b5 Bb3 O-O c3 d5"),
    ("D00", "Queen's Pawn Game", "d4 d5"),
    ("D00", "Blackmar-Diemer Gambit", "d4 d5 e4"),
    ("D01", "Jobava London System", "d4 d5 Nc3 Nf6 Bf4"),
    ("D02", "London System", "d4 d5 Bf4"),
    ("D02", "London System: Classical", "d4 d5 Bf4 Nf6 e3"),
    ("D02", "London System: Main Line", "d4 d5 Nf3 Nf6 Bf4"),
    ("D03", "Torre Attack", "d4 d5 Nf3 Nf6 Bg5"),
    ("D04", "Colle System", "d4 d5 Nf3 Nf6 e3"),
    ("D06", "Queen's Gambit", "d4 d5 c4"),
    ("D07", "Queen's Gambit: Chigorin Defense", "d4 d5 c4 Nc6"),
    ("D08", "Queen's Gambit: Albin Countergambit", "d4 d5 c4 e5"),
    ("D10", "Slav Defense", "d4 d5 c4 c6"),
    ("D15", "Slav Defense: Three Knights", "d4 d5 c4 c6 Nf3 Nf6 Nc3"),
    ("D20", "Queen's Gambit Accepted", "d4 d5 c4 dxc4"),
    ("D30", "Queen's Gambit Declined", "d4 d5 c4 e6"),
    ("D32", "Queen's Gambit Declined: Tarrasch", "d4 d5 c4 e6 Nc3 c5"),
    ("D35", "Queen's Gambit Declined: Exchange", "d4 d5 c4 e6 Nc3 Nf6 cxd5 exd5"),
    ("D37", "Queen's Gambit Declined: Three Knights", "d4 d5 c4 e6 Nf3 Nf6 Nc3"),
    ("D38", "Queen's Gambit Declined: Ragozin", "d4 d5 c4 e6 Nf3 Nf6 Nc3 Bb4"),
    ("D43", "Semi-Slav Defense", "d4 d5 c4 c6 Nf3 Nf6 Nc3 e6"),
    ("D46", "Semi-Slav: Classical / Meran", "d4 d5 c4 c6 Nf3 Nf6 Nc3 e6 e3 Nbd7 Bd3"),
    ("D52", "QGD: Cambridge Springs Defense", "d4 d5 c4 e6 Nc3 Nf6 Bg5 Nbd7 e3 c6 Nf3 Qa5"),
    ("D70", "Neo-Grünfeld Defense", "d4 Nf6 c4 g6 g3 d5"),
    ("D80", "Grünfeld Defense", "d4 Nf6 c4 g6 Nc3 d5"),
    ("D85", "Grünfeld Defense: Exchange", "d4 Nf6 c4 g6 Nc3 d5 cxd5 Nxd5 e4"),
    ("E00", "Indian Defense: East Indian", "d4 Nf6 c4 e6"),
    ("E01", "Catalan Opening", "d4 Nf6 c4 e6 g3 d5 Bg2"),
    ("E11", "Bogo-Indian Defense", "d4 Nf6 c4 e6 Nf3 Bb4+"),
    ("E12", "Queen's Indian Defense", "d4 Nf6 c4 e6 Nf3 b6"),
    ("E20", "Nimzo-Indian Defense", "d4 Nf6 c4 e6 Nc3 Bb4"),
    ("E32", "Nimzo-Indian: Classical", "d4 Nf6 c4 e6 Nc3 Bb4 Qc2"),
    ("E41", "Nimzo-Indian: Rubinstein / Hübner", "d4 Nf6 c4 e6 Nc3 Bb4 e3"),
    ("E60", "King's Indian Defense", "d4 Nf6 c4 g6"),
    ("E62", "King's Indian: Fianchetto", "d4 Nf6 c4 g6 Nc3 Bg7 Nf3 d6 g3"),
    ("E70", "King's Indian: Classical", "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6"),
    ("E76", "King's Indian: Four Pawns Attack", "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 f4"),
    ("E80", "King's Indian: Sämisch Variation", "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 f3"),
    ("E90", "King's Indian: Main Line", "d4 Nf6 c4 g6 Nc3 Bg7 e4 d6 Nf3 O-O Be2 e5"),
]


def _fen_key(board):
    return " ".join(board.fen().split(" ")[:3])


def _build_opening_book():
    names = {}
    book = set()
    tree = {}
    for eco, name, line in _OPENING_LINES:
        b = chess.Board()
        for tok in line.split():
            pk = _fen_key(b)
            m = b.parse_san(tok)
            san = b.san(m)
            uci = m.uci()
            b.push(m)
            ck = _fen_key(b)
            book.add(ck)
            node_map = tree.setdefault(pk, {})
            entry = node_map.setdefault(uci, {"uci": uci, "san": san, "child_key": ck, "count": 0, "eco": eco, "name": name})
            entry["count"] += 1
        names[_fen_key(b)] = (eco, name)
    for pk, node_map in tree.items():
        for entry in node_map.values():
            hit = names.get(entry["child_key"])
            if hit:
                entry["eco"], entry["name"] = hit[0], hit[1]
    return names, book, tree


OPENING_NAMES, OPENING_BOOK, OPENING_TREE = _build_opening_book()


def detect_opening(board):
    hit = OPENING_NAMES.get(_fen_key(board))
    return {"eco": hit[0], "name": hit[1]} if hit else None


def game_opening(start_fen, ucis):
    if start_fen and start_fen.split(" ")[0] != chess.STARTING_FEN.split(" ")[0]:
        return None
    b = load_board(start_fen or chess.STARTING_FEN)
    best = detect_opening(b)
    for u in ucis[:30]:
        try:
            b.push_uci(u)
        except Exception:
            break
        hit = detect_opening(b)
        if hit:
            best = hit
    return best


def _score_mate(sc_obj, color):
    if not sc_obj:
        return None
    sc = sc_obj.pov(color)
    return sc.mate() if sc.is_mate() else None


def _score_str(sc_obj, pov_color):
    if not sc_obj:
        return "+0.00"
    sc = sc_obj.pov(pov_color)
    return f"M{sc.mate()}" if sc.is_mate() else f"{(sc.score() or 0) / 100:+.2f}"


def _win_pct(cp):
    # Sigmoid Lichess standar agar konsisten dengan rumus akurasi & UI bar evaluasi (wpFromCp)
    return 100.0 / (1.0 + math.exp(-0.00368208 * max(-1500, min(1500, cp))))


def _won_bare_king_cp(board, cp_w):
    """Angkat eval non-mate ke skor menang penuh jika lawan tinggal raja telanjang & keunggulan materi aman."""
    for winner in (chess.WHITE, chess.BLACK):
        loser = not winner
        if int(board.occupied_co[loser]) != int(board.pieces_mask(chess.KING, loser)):
            continue
        b_bb = int(board.pieces_mask(chess.BISHOP, winner))
        has_mate_mat = bool(
            board.pieces_mask(chess.QUEEN, winner)
            or board.pieces_mask(chess.ROOK, winner)
            or ((b_bb & chess.BB_LIGHT_SQUARES) and (b_bb & chess.BB_DARK_SQUARES))
            or (b_bb and board.pieces_mask(chess.KNIGHT, winner))
        )
        if not has_mate_mat:
            continue
        if board.is_game_over(claim_draw=True):
            return cp_w
        cp_att = cp_w if winner == chess.WHITE else -cp_w
        if cp_att >= 100:
            adj = 1550 + min(300, cp_att)
            return adj if winner == chess.WHITE else -adj
    return cp_w


def _mat_diff(b, color):
    own = sum(_PIECE_VAL[pt] * len(b.pieces(pt, color)) for pt in _PIECE_VAL)
    opp = sum(_PIECE_VAL[pt] * len(b.pieces(pt, not color)) for pt in _PIECE_VAL)
    return own - opp


def _min_legal_capture_on(b, sq):
    best = None
    best_val = 999
    for m in b.legal_moves:
        if m.to_square == sq:
            p = b.piece_at(m.from_square)
            v = _PIECE_VAL.get(p.piece_type, 99) if p else 99
            if v < best_val:
                best_val = v
                best = m
    return best


def _see_on_square(b, first_cap):
    """Static Exchange Evaluation: estimasi keuntungan materi maksimal bagi pihak giliran dari first_cap."""
    sq = first_cap.to_square
    gains = []
    tb = b.copy(stack=False)
    cap = first_cap
    for _ in range(12):
        if cap is None:
            break
        victim = tb.piece_at(sq)
        v = _PIECE_VAL.get(victim.piece_type, 0) if victim else (1 if tb.is_en_passant(cap) else 0)
        if cap.promotion:
            v += _PIECE_VAL.get(cap.promotion, 0) - 1
        gains.append(v)
        tb.push(cap)
        cap = _min_legal_capture_on(tb, sq)
    for i in range(len(gains) - 2, -1, -1):
        gains[i] = max(0, gains[i] - gains[i + 1])
    return gains[0] if gains else 0


def _max_capture_gain(b):
    best = 0
    for m in b.legal_moves:
        if b.is_capture(m):
            p = b.piece_at(m.to_square)
            if p and p.piece_type in _PIECE_VAL and _PIECE_VAL[p.piece_type] >= 3:
                g = _see_on_square(b, m)
                if g > best:
                    best = g
    return best


def _best_piece_capture(b):
    """Kembalikan (move, see_gain) tertinggi terhadap perwira non-pion (>=3) bagi pihak giliran b."""
    best_m = None
    best_g = 0
    for m in b.legal_moves:
        if b.is_capture(m):
            p = b.piece_at(m.to_square)
            if p and p.piece_type in _PIECE_VAL and _PIECE_VAL[p.piece_type] >= 3:
                g = _see_on_square(b, m)
                if g > best_g:
                    best_g = g
                    best_m = m
    return best_m, best_g


def _can_save_piece_safely(b_before, victim_sq):
    """Cek apakah bidak di victim_sq sebenarnya punya jalan selamat/menghindar yang aman di b_before (bukan trapped)."""
    mover = b_before.turn
    mat0 = _mat_diff(b_before, mover)
    vp = b_before.piece_at(victim_sq)
    if vp is None or vp.color != mover:
        return False
    # Cek langkah kabur dari victim_sq, atau langkah menangkap penyerangnya
    enemy_attackers = b_before.attackers(not mover, victim_sq)
    for cand in b_before.legal_moves:
        if cand.from_square != victim_sq and cand.to_square not in enemy_attackers:
            continue
        tb = b_before.copy(stack=False)
        tb.push(cand)
        mat_c = _mat_diff(tb, mover)
        chk_sq = cand.to_square if cand.from_square == victim_sq else victim_sq
        loss = max((_see_on_square(tb, c) for c in tb.legal_moves if c.to_square == chk_sq), default=0)
        if (mat_c - loss) - mat0 > -2:
            return True
    return False


def _is_sacrifice(b_before, move, b_after):
    """Deteksi pengorbanan bidak non-pion (>= 2 poin materi bersih via SEE), baik langsung maupun tidak langsung (termasuk langkah pion/raja/rokade & mengabaikan ancaman)."""
    piece = b_before.piece_at(move.from_square)
    if piece is None or b_after.is_checkmate():
        return False
    mover = b_before.turn
    mat0 = _mat_diff(b_before, mover)
    mat1 = _mat_diff(b_after, mover)

    # 1. Pengorbanan langsung: bidak non-pion/non-raja mendarat di petak yang merugi >= 2 poin secara SEE
    if piece.piece_type not in (chess.PAWN, chess.KING):
        dest_loss = max((_see_on_square(b_after, c) for c in b_after.legal_moves if c.to_square == move.to_square), default=0)
        if (mat1 - dest_loss) - mat0 <= -2:
            return True

    # 2. Pengorbanan tidak langsung (berlaku untuk SEMUA bidak termasuk Pion & Raja/Rokade):
    #    membiarkan perwira bernilai >= 3 tertangkap secara bersih >= 2 poin tanpa counter-capture setara
    best_cap, after_loss = _best_piece_capture(b_after)
    if best_cap is not None and after_loss >= 2 and (mat1 - after_loss) - mat0 <= -2:
        # Pastikan bukan sekadar saling tukar (mutual hanging pieces) di petak berbeda
        b_cap = b_after.copy(stack=False)
        b_cap.push(best_cap)
        if not b_cap.is_checkmate():
            counter_gain = _max_capture_gain(b_cap)
            if (mat1 - after_loss + counter_gain) - mat0 > -2:
                return False
        if not b_before.is_check():
            null_b = b_before.copy(stack=False)
            null_b.turn = not mover
            if not null_b.was_into_check():
                victim_sq = best_cap.to_square
                prev_sq_loss = max((_see_on_square(null_b, c) for c in null_b.legal_moves if c.to_square == victim_sq), default=0)
                prev_any_loss = _max_capture_gain(null_b)
                # 2a. Bidak sebelumnya aman, kini sengaja dibiarkan tertangkap (mis. Legal's Mate, membuka serangan)
                if prev_sq_loss == 0 and (prev_any_loss == 0 or after_loss > prev_any_loss):
                    return True
                # 2b. Bidak sudah diancam (mis. Fishing Pole / counter-attack sac), sebenarnya BISA diselamatkan, tapi sengaja dibiarkan
                if prev_sq_loss >= 2 and _can_save_piece_safely(b_before, victim_sq):
                    return True
    return False


def _interesting_move_kind(b_before, move, b_after, is_sac, cp0_m=0):
    """Deteksi karakter Informator klasik (!? Interesting): spekulatif, gambit, jebakan di posisi sulit, atau tajam."""
    if is_sac:
        return "sac"
    piece = b_before.piece_at(move.from_square)
    if piece is None:
        return None
    mover = b_before.turn
    mat0 = _mat_diff(b_before, mover)
    mat1 = _mat_diff(b_after, mover)
    is_cap = b_before.is_capture(move)
    if piece.piece_type == chess.PAWN and not is_cap:
        dest_loss = max((_see_on_square(b_after, c) for c in b_after.legal_moves if c.to_square == move.to_square), default=0)
        if (mat1 - dest_loss) - mat0 <= -1:
            return "gambit"
    own_non_king = (int(b_after.occupied_co[mover]) & ~int(b_after.pieces_mask(chess.KING, mover))).bit_count()
    opp_king = b_after.king(not mover)
    rank_to = chess.square_rank(move.to_square)
    in_opp_half = (rank_to >= 4) if mover == chess.WHITE else (rank_to <= 3)
    att_mask = int(b_after.attacks_mask(move.to_square))
    heavy_targets = int(b_after.pieces_mask(chess.QUEEN, not mover) | b_after.pieces_mask(chess.ROOK, not mover))
    queen_targets = int(b_after.pieces_mask(chess.QUEEN, not mover))
    king_ring_hit = bool(in_opp_half and opp_king is not None and (att_mask & int(chess.BB_KING_ATTACKS[opp_king])))

    # Cunning trap / swindle di posisi sulit (Informator klasik: jebakan licin saat tertinggal)
    if -550 <= cp0_m <= -150 and own_non_king >= 2 and not is_cap:
        if (att_mask & heavy_targets) or king_ring_hit:
            return "trap"
    # Langkah tajam / agresif yang menciptakan komplikasi taktis (tactic / break)
    if b_after.is_check():
        return "tactic"
    if piece.piece_type != chess.QUEEN and (att_mask & queen_targets) and not is_cap:
        return "tactic"
    if piece.piece_type in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN) and king_ring_hit and not is_cap:
        return "tactic"
    if piece.piece_type == chess.PAWN and in_opp_half and not is_cap:
        enemy_pcs = int(b_after.occupied_co[not mover]) & ~int(b_after.pieces_mask(chess.KING, not mover))
        if att_mask & enemy_pcs:
            return "break"
    return None


_STRICTNESS_CFG = {
    "lenient": {"scale": 1.30, "label": "Longgar"},
    "standard": {"scale": 1.00, "label": "Standar"},
    "strict": {"scale": 0.72, "label": "Ketat"},
}


def _norm_strictness(raw):
    k = str(raw or "standard").strip().lower()
    return k if k in _STRICTNESS_CFG else "standard"


def _classify_move_detailed(uci, san, best_uci, best_san, wp0, wp1, cp0_m, cp1_m, mate0_m, mate1_m,
                           second_wp_loss, second_cp_loss, second_mate_m, n_legal, is_book, is_sac,
                           mat0, op_info, mat1=None, interesting=None, strictness="standard"):
    strict_key = _norm_strictness(strictness)
    sc = _STRICTNESS_CFG[strict_key]["scale"]
    strict_lbl = _STRICTNESS_CFG[strict_key]["label"]
    th_exc = round(2.0 * sc, 2)
    th_ok = round(5.0 * sc, 2)
    th_inacc = round(10.0 * sc, 2)
    th_miss = round(15.0 * sc, 2)
    th_mis = round(20.0 * sc, 2)

    wp_loss = max(0.0, wp0 - wp1)
    cp_loss = max(0, cp0_m - cp1_m)
    is_best = (uci == best_uci) or (cp_loss <= 3 and wp_loss <= 0.15)
    mat_after = mat0 if mat1 is None else mat1
    mate_delay = None
    won_retained = False
    eff_wp_loss = wp_loss
    eff_cp_loss = cp_loss

    if is_best:
        won_retained = won_retained or (mate0_m is not None and mate0_m > 0)
        eff_wp_loss = 0.0
        eff_cp_loss = 0
    # Jaga posisi sudah menang (skakmat -> skakmat atau keunggulan telak tetap aman): memperlambat mat bukan blunder
    elif mate0_m is not None and mate0_m > 0 and mate1_m is not None and mate1_m > 0:
        mate_delay = max(0, mate1_m - max(1, mate0_m - 1))
        won_retained = True
        eff_wp_loss = 0.0 if mate_delay == 0 else min(wp_loss, 1.5 if mate_delay <= 2 else (3.5 if mate_delay <= 8 else 6.5))
        eff_cp_loss = 0 if mate_delay == 0 else min(cp_loss, mate_delay * 4)
    elif (mate0_m is not None and mate0_m > 0 or wp0 >= 94.0 or cp0_m >= 320) and not (mate1_m is not None and mate1_m < 0):
        if mat_after >= mat0 - 1 and (wp1 >= 90.0 or (cp1_m >= 240 and mat_after >= 5)):
            won_retained = True
            eff_wp_loss = min(wp_loss, 2.5 if (wp1 >= 95.0 or mat_after >= 7) else 6.0)
            eff_cp_loss = min(cp_loss, 25 if (wp1 >= 95.0 or mat_after >= 7) else 45)

    not_mated = not (mate1_m is not None and mate1_m < 0)
    is_interesting = bool(not is_book and not is_best and not won_retained and not_mated and (
        (interesting == "sac" and eff_wp_loss <= 9.0 * min(sc, 1.1) and cp1_m >= -160)
        or (interesting == "gambit" and eff_wp_loss <= 6.0 * min(sc, 1.1) and cp1_m >= -110 and -260 <= cp0_m <= 260)
        or (interesting == "trap" and eff_wp_loss <= 4.0 * min(sc, 1.1) and -550 <= cp0_m <= -150)
        or (interesting in ("tactic", "break") and th_exc < eff_wp_loss <= (6.2 if interesting == "tactic" else 5.5) * sc and cp1_m >= -130 and -220 <= cp0_m <= 260)
    ))

    catastrophic_draw_throw = (cp0_m >= 1500 and cp1_m <= 40)
    is_miss = bool(
        not is_book and not is_best and not won_retained and not_mated and not catastrophic_draw_throw
        and eff_wp_loss >= th_miss and cp1_m >= -110
        and (
            (mate0_m is not None and mate0_m > 0 and (mate1_m is None or mate1_m <= 0))
            or ((cp0_m >= 250 or wp0 >= 75.0) and cp1_m < 140)
            or (wp0 >= 70.0 and second_wp_loss >= 13.0 and -90 <= cp1_m <= 130)
        )
    )

    if is_book and wp_loss <= 6.0:
        cls = "opening"
        rule_txt = f"Cocok dengan teori pembukaan (drop Win% {wp_loss:.1f}% ≤ 6.0%)."
    elif is_sac:
        # Aturan mutlak pengorbanan (sacrifice):
        # Jika pengorbanan bagus/layak -> HANYA 'splendid' (Brilliant !!) atau 'interesting' (!?).
        # TIDAK PERNAH boleh diklasifikasi sebagai 'perfect', 'best', 'excellent', atau 'okay'.
        # Jika pengorbanan jelek -> baru masuk 'inacc', 'miss', 'mistake', atau 'blunder'.
        sac_splendid_wp = round(max(2.5, th_exc) * min(sc, 1.1), 2)
        sac_int_wp = round(max(th_ok, 7.5 * min(sc, 1.1)), 2)
        newly_mated = bool(mate1_m is not None and mate1_m < 0 and (mate0_m is None or mate0_m >= 0))
        fast_mate = bool(mate1_m is not None and mate1_m > 0 and (mate_delay is None or mate_delay <= 1))
        careless_winning_sac = bool(cp0_m >= 700 and not is_best and not fast_mate and cp_loss >= 150)
        if (
            not_mated
            and not careless_winning_sac
            and (
                is_best
                or fast_mate
                or (eff_wp_loss <= sac_splendid_wp and (cp0_m <= 700 or cp_loss <= 45))
            )
            and (cp1_m >= -120 or (mate1_m is not None and mate1_m > 0))
        ):
            cls = "splendid"
            rule_txt = (
                f"Pengorbanan brilian (!!) — langkah terbaik engine dengan pengorbanan materi via SEE (drop {eff_wp_loss:.1f}% · Mode {strict_lbl})."
                if is_best else
                f"Pengorbanan brilian (!!) — pengorbanan materi via SEE tetap menjaga keunggulan/keseimbangan (drop {eff_wp_loss:.1f}% ≤ {sac_splendid_wp:.1f}% · Mode {strict_lbl})."
            )
        elif not newly_mated and not (careless_winning_sac and cp_loss >= 220) and (
            is_best
            or eff_wp_loss <= th_ok
            or (not_mated and not careless_winning_sac and eff_wp_loss <= sac_int_wp and cp1_m >= -180)
        ):
            cls = "interesting"
            rule_txt = f"Pengorbanan menarik (!?) — opsi pengorbanan spekulatif/taktis dalam batas layak (drop {eff_wp_loss:.1f}% Win% · Mode {strict_lbl})."
        elif not newly_mated and (eff_wp_loss <= th_inacc or won_retained):
            cls = "inacc"
            rule_txt = f"Pengorbanan kurang akurat (drop Win% efektif {eff_wp_loss:.1f}% · Mode {strict_lbl})."
        elif is_miss:
            cls = "miss"
            rule_txt = f"Pengorbanan melewatkan peluang menang/mat jelas (drop Win% {eff_wp_loss:.1f}% · Mode {strict_lbl})."
        elif not newly_mated and eff_wp_loss <= th_mis:
            cls = "mistake"
            rule_txt = f"Pengorbanan keliru (drop Win% efektif {eff_wp_loss:.1f}% di rentang Mistake · Mode {strict_lbl})."
        else:
            cls = "blunder"
            rule_txt = f"Pengorbanan blunder! Drop Win% efektif {eff_wp_loss:.1f}% (Mode {strict_lbl})."
    elif is_best and wp_loss <= 10.0 and n_legal > 1 and (second_wp_loss >= 10.0 or (second_cp_loss >= 140 and -320 <= cp0_m <= 480)) and (
        (-320 <= cp0_m <= 480) or (cp0_m < -320 and cp1_m >= -120) or (mate0_m is not None and mate0_m > 0 and second_mate_m is None and mat0 <= 4)
    ):
        cls = "perfect"
        rule_txt = f"Langkah terbaik (#1) dan mengungguli kandidat ke-2 sebesar {second_wp_loss:.1f}% Win% ({second_cp_loss} cp)."
    elif is_best or (won_retained and mate_delay == 0):
        cls = "best"
        rule_txt = "Sama dengan pilihan #1 engine (atau kehilangan ≤0.15% Win% / ≤3 cp)."
    elif interesting in ("sac", "gambit", "trap") and is_interesting:
        cls = "interesting"
        rule_txt = f"Karakter taktis Informator '{interesting}' (!?) dalam batas drop {eff_wp_loss:.1f}% Win% (Mode {strict_lbl})."
    elif eff_wp_loss <= th_exc:
        cls = "excellent"
        rule_txt = f"Drop Win% efektif {eff_wp_loss:.1f}% ≤ ambang Excellent {th_exc:.1f}% (Mode {strict_lbl})."
    elif is_interesting:
        cls = "interesting"
        rule_txt = f"Langkah tajam/terobosan (!?) dengan drop {eff_wp_loss:.1f}% Win% (Mode {strict_lbl})."
    elif eff_wp_loss <= th_ok:
        cls = "okay"
        rule_txt = f"Drop Win% efektif {eff_wp_loss:.1f}% ≤ ambang Okay {th_ok:.1f}% (Mode {strict_lbl})."
    elif eff_wp_loss <= th_inacc or won_retained:
        cls = "inacc"
        rule_txt = (
            f"Menjaga kemenangan materi/mat dengan perlambatan ringan (drop efektif {eff_wp_loss:.1f}%)."
            if won_retained else
            f"Drop Win% efektif {eff_wp_loss:.1f}% di rentang Inaccuracy ({th_ok:.1f}%–{th_inacc:.1f}% · Mode {strict_lbl})."
        )
    elif is_miss:
        cls = "miss"
        rule_txt = f"Drop Win% {eff_wp_loss:.1f}% ≥ {th_miss:.1f}% sambil melewatkan mat/kemenangan jelas (posisi tetap ≥ {cp1_m/100:+.2f})."
    elif eff_wp_loss <= th_mis:
        cls = "mistake"
        rule_txt = f"Drop Win% efektif {eff_wp_loss:.1f}% di rentang Mistake ({th_inacc:.1f}%–{th_mis:.1f}% · Mode {strict_lbl})."
    else:
        cls = "blunder"
        rule_txt = f"Drop Win% efektif {eff_wp_loss:.1f}% > ambang Blunder {th_mis:.1f}% (Mode {strict_lbl})."

    move_acc = 100.0 if cls == "opening" else max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * eff_wp_loss) - 3.1669))
    alt = best_san if (best_san and best_san != san) else None
    if cls == "opening":
        comment = f"Langkah teori pembukaan ({op_info['eco']} · {op_info['name']})." if op_info else "Langkah teori pembukaan standar."
    elif cls == "splendid":
        comment = "Pengorbanan brilian! Mengorbankan materi untuk serangan atau keunggulan taktis yang menentukan."
    elif cls == "perfect":
        comment = "Langkah sempurna! Satu-satunya jalan terbaik yang menjaga atau merebut keunggulan."
    elif cls == "best":
        comment = "Langkah terbaik menurut engine."
    elif cls == "interesting":
        if is_sac or interesting == "sac":
            comment = "Pengorbanan menarik (!?) — pengorbanan taktis/spekulatif yang memicu komplikasi dan menuntut presisi lawan."
        elif interesting == "gambit":
            comment = "Langkah menarik (!?) — gambit pion agresif demi inisiatif dan komplikasi taktis."
        elif interesting == "trap":
            comment = "Langkah menarik (!?) — jebakan cerdik di posisi sulit untuk menguji ketelitian lawan."
        elif interesting == "tactic":
            comment = "Langkah menarik (!?) — pilihan tajam yang memicu ketegangan langsung dan komplikasi."
        else:
            comment = "Langkah menarik (!?) — terobosan dinamis untuk mengguncang keseimbangan posisi."
    elif cls == "excellent":
        if won_retained and mate1_m is not None and mate1_m > 0:
            comment = f"Masih menang paksa (M{mate1_m}); {alt} sedikit lebih cepat." if alt else f"Langkah sangat kuat, masih menang paksa (M{mate1_m})."
        else:
            comment = "Langkah sangat kuat, nyaris setara dengan pilihan terbaik engine." + (f" ({alt} sedikit lebih tajam.)" if alt else "")
    elif cls == "okay":
        if won_retained:
            if mate1_m is not None and mate1_m > 0:
                comment = f"Masih menang paksa (M{mate1_m}), namun {alt} lebih cepat mematikan." if alt else f"Masih menang paksa (M{mate1_m})."
            else:
                comment = f"Masih unggul telak, namun {alt} menyelesaikan lebih cepat." if alt else "Masih unggul telak."
        else:
            comment = f"Langkah cukup solid, meski {alt} sedikit lebih akurat." if alt else "Langkah cukup solid."
    elif cls == "inacc":
        if won_retained:
            if mate1_m is not None and mate1_m > 0:
                comment = f"Menang lebih lambat (M{mate1_m}); {alt} jauh lebih cepat." if alt else f"Masih menang paksa (M{mate1_m})."
            else:
                comment = f"Sedikit memperlambat kemenangan; {alt} menyelesaikan lebih cepat." if alt else "Sedikit memperlambat kemenangan."
        else:
            comment = f"Kurang akurat — memberi sedikit celah; pilihan lebih baik adalah {alt}." if alt else "Kurang akurat."
    elif cls == "miss":
        if mate0_m is not None and mate0_m > 0 and alt:
            comment = f"Peluang mat terlewat! Seharusnya {alt} memaksa M{mate0_m}."
        else:
            comment = f"Peluang menang terlewat! Seharusnya {alt} memberi keunggulan menentukan." if alt else "Peluang menang terlewat!"
    elif cls == "mistake":
        comment = f"Kesalahan! Melewatkan langkah penting {alt}." if alt else "Kesalahan yang merugikan posisi."
    else:
        comment = f"Blunder berat! Mengubah evaluasi secara drastis; seharusnya {alt}." if alt else "Blunder berat!"

    detail = {
        "wp0": round(wp0, 1),
        "wp1": round(wp1, 1),
        "wp_loss": round(wp_loss, 1),
        "eff_wp_loss": round(eff_wp_loss, 1),
        "cp0": int(cp0_m),
        "cp1": int(cp1_m),
        "mate0": mate0_m,
        "mate1": mate1_m,
        "second_wp_loss": round(second_wp_loss, 1) if second_wp_loss is not None else None,
        "strictness": strict_key,
        "strictness_label": strict_lbl,
        "won_retained": won_retained,
        "is_sac": bool(is_sac),
        "best_san": best_san,
        "rule": rule_txt,
    }
    return cls, move_acc, eff_wp_loss, eff_cp_loss, comment, detail


def _classify_move(uci, san, best_uci, best_san, wp0, wp1, cp0_m, cp1_m, mate0_m, mate1_m,
                   second_wp_loss, second_cp_loss, second_mate_m, n_legal, is_book, is_sac, mat0, op_info, mat1=None, interesting=None):
    return _classify_move_detailed(
        uci, san, best_uci, best_san, wp0, wp1, cp0_m, cp1_m, mate0_m, mate1_m,
        second_wp_loss, second_cp_loss, second_mate_m, n_legal, is_book, is_sac, mat0, op_info, mat1, interesting
    )[:5]


_PIECE_ID = {
    chess.PAWN: "Pion",
    chess.KNIGHT: "Kuda",
    chess.BISHOP: "Gajah",
    chess.ROOK: "Benteng",
    chess.QUEEN: "Menteri",
    chess.KING: "Raja",
}


def _find_fork_targets(board_before, mv):
    """Kembalikan daftar target garpu terverifikasi [(sq_name, piece_name)] setelah mv, atau []."""
    if mv is None or mv not in board_before.legal_moves:
        return []
    mover = board_before.turn
    enemy = not mover
    tb = board_before.copy(stack=False)
    tb.push(mv)
    to_sq = mv.to_square
    att = tb.piece_at(to_sq)
    if att is None:
        return []
    att_val = _PIECE_VAL.get(att.piece_type, 9)
    # Jangan klaim garpu jika bidak penyerang langsung bisa dimakan merugi tanpa skak paksa
    max_retaliate = max((_see_on_square(tb, c) for c in tb.legal_moves if c.to_square == to_sq), default=0)
    if max_retaliate >= att_val and not tb.is_check():
        return []
    targets = []
    for tsq in tb.attacks(to_sq):
        ep = tb.piece_at(tsq)
        if ep is None or ep.color != enemy:
            continue
        is_king = ep.piece_type == chess.KING
        undef = not tb.attackers(enemy, tsq)
        eval_p = _PIECE_VAL.get(ep.piece_type, 1)
        if is_king or eval_p > att_val or (eval_p >= 3 and (undef or att.piece_type != chess.QUEEN)) or undef:
            targets.append((chess.square_name(tsq), _PIECE_ID.get(ep.piece_type, "Bidak"), is_king or eval_p >= 5 or undef))
    hi = [t for t in targets if t[2]]
    if len(targets) >= 2 and (len(hi) >= 1 or att.piece_type in (chess.PAWN, chess.KNIGHT, chess.BISHOP)):
        return [(sq, nm) for sq, nm, _ in targets[:2]]
    return []


def _detect_new_pins(b_before, b_after, victim_color):
    """Deteksi paku (pin) absolut baru terhadap Raja victim_color beserta pemakunya."""
    out = []
    attacker_color = not victim_color
    for pt in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
        for sq in b_after.pieces(pt, victim_color):
            if b_after.is_pinned(victim_color, sq) and not b_before.is_pinned(victim_color, sq):
                ray = int(b_after.pin(victim_color, sq))
                enemy_occ = int(b_after.occupied_co[attacker_color]) & int(
                    b_after.pieces_mask(chess.QUEEN, attacker_color)
                    | b_after.pieces_mask(chess.ROOK, attacker_color)
                    | b_after.pieces_mask(chess.BISHOP, attacker_color)
                )
                pinner_sq = None
                for esq in chess.SquareSet(ray & enemy_occ):
                    pinner_sq = chess.square_name(esq)
                    break
                out.append((chess.square_name(sq), _PIECE_ID.get(pt, "Bidak"), pinner_sq))
    return out


def _detect_hanging_on(board, defender_color):
    """Cari bidak defender_color paling berharga yang sedang terancam kalah SEE >= 1."""
    best = None
    best_gain = 0
    for m in board.legal_moves:
        if board.turn != (not defender_color):
            break
        if board.is_capture(m):
            vp = board.piece_at(m.to_square)
            gain = _see_on_square(board, m)
            if vp and gain > best_gain:
                best_gain = gain
                best = (chess.square_name(m.to_square), _PIECE_ID.get(vp.piece_type, "Bidak"), gain, m)
    return best


def _explain_move(b_before, move, b_after, cls, detail, best_uci, best_san, best_pv_ucis, opp_best_uci, opp_best_san, opp_pv_ucis):
    """Susun fakta penjelasan terverifikasi papan/engine beserta token sorotan interaktif."""
    parts = []
    theme = "tactic"
    mover = b_before.turn
    enemy = not mover
    san = b_before.san(move)
    uci = move.uci()
    m_to = chess.square_name(move.to_square)
    moved_p = b_before.piece_at(move.from_square)
    moved_nm = _PIECE_ID.get(moved_p.piece_type, "Bidak") if moved_p else "Bidak"

    best_mv = None
    if best_uci:
        try:
            cand = chess.Move.from_uci(best_uci)
            if cand in b_before.legal_moves:
                best_mv = cand
        except Exception:
            pass

    opp_mv = None
    if opp_best_uci:
        try:
            cand = chess.Move.from_uci(opp_best_uci)
            if cand in b_after.legal_moves:
                opp_mv = cand
        except Exception:
            pass

    mate0 = detail.get("mate0")
    mate1 = detail.get("mate1")

    if cls == "opening":
        theme = "opening"
        parts.append({"t": "Mengikuti jalur teori pembukaan utama (", "muted": False})
        parts.append({"t": san, "sq": m_to, "color": "#d6b58d", "kind": "sq"})
        parts.append({"t": ")."})
    elif cls in ("blunder", "mistake", "miss", "inacc"):
        if mate0 is not None and mate0 > 0 and (mate1 is None or mate1 <= 0) and best_mv:
            theme = "mate"
            parts.append({"t": f"Melewatkan mat paksa M{mate0} dengan "})
            parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
            if len(best_pv_ucis) >= 3:
                try:
                    tb = b_before.copy(stack=False)
                    tb.push(best_mv)
                    r1 = chess.Move.from_uci(best_pv_ucis[1])
                    if r1 in tb.legal_moves:
                        tb.push(r1)
                        n2 = chess.Move.from_uci(best_pv_ucis[2])
                        if n2 in tb.legal_moves:
                            parts.append({"t": " lalu "})
                            parts.append({"t": tb.san(n2), "sq": chess.square_name(n2.to_square), "color": "#22c55e", "kind": "sq"})
                except Exception as e:
                    print(f"[explain] mate pv parse error: {e}")
            parts.append({"t": "."})
        elif mate1 is not None and mate1 < 0 and opp_mv:
            theme = "mate"
            parts.append({"t": f"Membuka ancaman mat M{abs(mate1)} lewat "})
            parts.append({"t": opp_best_san or opp_best_uci, "uci": opp_best_uci, "color": "#ef4444", "kind": "opp"})
            parts.append({"t": "."})
        else:
            noted_reason = False
            opp_forks = _find_fork_targets(b_after, opp_mv) if opp_mv else []
            new_pins_self = _detect_new_pins(b_before, b_after, mover)
            if opp_forks:
                theme = "fork"
                t1, t2 = opp_forks[0], opp_forks[1]
                parts.append({"t": "Memberi garpu lawan lewat "})
                parts.append({"t": opp_best_san or opp_best_uci, "uci": opp_best_uci, "color": "#ef4444", "kind": "opp"})
                parts.append({"t": " terhadap "})
                parts.append({"t": f"{t1[1]} {t1[0]}", "sq": t1[0], "color": "#ef4444", "kind": "sq"})
                parts.append({"t": " dan "})
                parts.append({"t": f"{t2[1]} {t2[0]}", "sq": t2[0], "color": "#ef4444", "kind": "sq"})
                parts.append({"t": "."})
                noted_reason = True
            elif opp_mv and b_after.is_capture(opp_mv):
                vp = b_after.piece_at(opp_mv.to_square)
                vsq = chess.square_name(opp_mv.to_square)
                see_g = _see_on_square(b_after, opp_mv)
                if vp and see_g >= 1:
                    theme = "hanging"
                    vnm = _PIECE_ID.get(vp.piece_type, "Bidak")
                    undef = not b_after.attackers(mover, opp_mv.to_square)
                    lbl_state = "menggantung tanpa penjagaan" if undef else f"kalah pertukaran (±{see_g})"
                    parts.append({"t": "Membiarkan "})
                    parts.append({"t": f"{vnm} di {vsq}", "sq": vsq, "color": "#ef4444", "kind": "sq"})
                    parts.append({"t": f" {lbl_state} terhadap "})
                    parts.append({"t": opp_best_san or opp_best_uci, "uci": opp_best_uci, "color": "#ef4444", "kind": "opp"})
                    parts.append({"t": "."})
                    noted_reason = True
            if not noted_reason and new_pins_self:
                theme = "pin"
                psq, pnm, pinner_sq = new_pins_self[0]
                parts.append({"t": "Membuat "})
                parts.append({"t": f"{pnm} di {psq}", "sq": psq, "color": "#ef4444", "kind": "sq"})
                parts.append({"t": " terpaku ke Raja"})
                if pinner_sq:
                    parts.append({"t": " oleh "})
                    parts.append({"t": f"bidak di {pinner_sq}", "sq": pinner_sq, "color": "#ef4444", "kind": "sq"})
                parts.append({"t": "."})
                noted_reason = True
            if not noted_reason and opp_mv:
                hang = _detect_hanging_on(b_after, mover)
                if hang and hang[2] >= 2:
                    theme = "hanging"
                    hsq, hnm, _, hm = hang
                    parts.append({"t": "Membiarkan "})
                    parts.append({"t": f"{hnm} di {hsq}", "sq": hsq, "color": "#ef4444", "kind": "sq"})
                    parts.append({"t": " terancam direbut "})
                    parts.append({"t": b_after.san(hm), "uci": hm.uci(), "color": "#ef4444", "kind": "opp"})
                    parts.append({"t": "."})
                    noted_reason = True

            # Tambahkan alasan terbaik jika berbeda dari langkah dimainkan
            if best_mv and best_uci != uci:
                if parts:
                    parts.append({"t": " "})
                best_forks = _find_fork_targets(b_before, best_mv)
                b_best = b_before.copy(stack=False)
                b_best.push(best_mv)
                best_pins = _detect_new_pins(b_before, b_best, enemy)
                if best_forks:
                    if not noted_reason:
                        theme = "fork"
                    t1, t2 = best_forks[0], best_forks[1]
                    parts.append({"t": "Seharusnya "})
                    parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
                    parts.append({"t": " menggarpu "})
                    parts.append({"t": f"{t1[1]} {t1[0]}", "sq": t1[0], "color": "#22c55e", "kind": "sq"})
                    parts.append({"t": " & "})
                    parts.append({"t": f"{t2[1]} {t2[0]}", "sq": t2[0], "color": "#22c55e", "kind": "sq"})
                    parts.append({"t": "."})
                elif best_pins:
                    if not noted_reason:
                        theme = "pin"
                    psq, pnm, _ = best_pins[0]
                    parts.append({"t": "Seharusnya "})
                    parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
                    parts.append({"t": " memaku "})
                    parts.append({"t": f"{pnm} di {psq}", "sq": psq, "color": "#22c55e", "kind": "sq"})
                    parts.append({"t": "."})
                elif best_mv.promotion:
                    if not noted_reason:
                        theme = "promotion"
                    parts.append({"t": "Seharusnya promosi lewat "})
                    parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
                    parts.append({"t": "."})
                elif b_before.is_capture(best_mv) and _see_on_square(b_before, best_mv) >= 2:
                    vp = b_before.piece_at(best_mv.to_square)
                    vnm = _PIECE_ID.get(vp.piece_type, "Bidak") if vp else "materi"
                    vsq = chess.square_name(best_mv.to_square)
                    parts.append({"t": "Seharusnya merebut "})
                    parts.append({"t": f"{vnm} di {vsq}", "sq": vsq, "color": "#22c55e", "kind": "sq"})
                    parts.append({"t": " dengan "})
                    parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
                    parts.append({"t": "."})
                else:
                    if b_before.gives_check(best_mv):
                        parts.append({"t": "Lebih kuat memberi skak dengan "})
                    else:
                        parts.append({"t": "Pilihan terbaik: "})
                    parts.append({"t": best_san or best_uci, "uci": best_uci, "color": "#22c55e", "kind": "best"})
                    parts.append({"t": "."})
    else:
        # Langkah bagus: splendid / perfect / best / interesting / excellent / okay
        my_forks = _find_fork_targets(b_before, move)
        my_pins = _detect_new_pins(b_before, b_after, enemy)
        if detail.get("is_sac"):
            theme = "sacrifice"
            parts.append({"t": "Pengorbanan "})
            parts.append({"t": f"{moved_nm} ke {m_to}", "sq": m_to, "color": "#2dd4bf", "kind": "sq"})
            if b_after.is_check():
                ek = b_after.king(enemy)
                if ek is not None:
                    parts.append({"t": " langsung menskak Raja di "})
                    parts.append({"t": chess.square_name(ek), "sq": chess.square_name(ek), "color": "#2dd4bf", "kind": "sq"})
            parts.append({"t": "."})
        elif my_forks:
            theme = "fork"
            t1, t2 = my_forks[0], my_forks[1]
            parts.append({"t": f"{san} menggarpu "})
            parts.append({"t": f"{t1[1]} {t1[0]}", "sq": t1[0], "color": "#4ade80", "kind": "sq"})
            parts.append({"t": " dan "})
            parts.append({"t": f"{t2[1]} {t2[0]}", "sq": t2[0], "color": "#4ade80", "kind": "sq"})
            parts.append({"t": "."})
        elif my_pins:
            theme = "pin"
            psq, pnm, _ = my_pins[0]
            parts.append({"t": f"{san} memaku "})
            parts.append({"t": f"{pnm} di {psq}", "sq": psq, "color": "#4ade80", "kind": "sq"})
            parts.append({"t": " ke Raja lawan."})
        elif move.promotion:
            theme = "promotion"
            parts.append({"t": "Promosi kuat menjadi Menteri di "})
            parts.append({"t": m_to, "sq": m_to, "color": "#4ade80", "kind": "sq"})
            parts.append({"t": "."})
        elif b_before.is_capture(move) and _see_on_square(b_before, move) >= 2:
            vp = b_before.piece_at(move.to_square)
            vnm = _PIECE_ID.get(vp.piece_type, "Bidak") if vp else "materi"
            parts.append({"t": "Merebut "})
            parts.append({"t": f"{vnm} di {m_to}", "sq": m_to, "color": "#4ade80", "kind": "sq"})
            parts.append({"t": " yang menguntungkan."})
        elif cls in ("excellent", "okay") and best_mv and best_uci != uci and best_san:
            parts.append({"t": "Menjaga keseimbangan dengan "})
            parts.append({"t": san, "sq": m_to, "color": "#60a5fa", "kind": "sq"})
            parts.append({"t": " (alternatif utama: "})
            parts.append({"t": best_san, "uci": best_uci, "color": "#22c55e", "kind": "best"})
            parts.append({"t": ")."})

    summary = "".join(p["t"] for p in parts).strip()
    return {"summary": summary, "theme": theme, "parts": parts}


def _weighted_acc(accs, vols):
    if not accs:
        return None
    hm = len(accs) / sum(1.0 / max(2.0, a) for a in accs)
    vsum = sum(vols)
    wm = (sum(a * v for a, v in zip(accs, vols)) / vsum) if vsum > 0 else (sum(accs) / len(accs))
    return round(max(0.0, min(100.0, 0.5 * wm + 0.5 * hm)), 1)


def _estimate_game_rating_range(rating_mid, m_cnt, m_nonbook):
    """Rentang perkiraan rating berdasarkan jumlah langkah non-teori agar jujur secara statistik."""
    if rating_mid is None or m_cnt <= 0:
        return None
    half = int(round(max(60.0, min(360.0, 65.0 + 300.0 / max(1.0, math.sqrt(max(0.5, float(m_nonbook)))))) / 10.0) * 10)
    low = int(max(100, rating_mid - half))
    high = int(min(3100, rating_mid + half))
    return {"low": low, "high": high, "mid": int(rating_mid), "moves": int(m_cnt), "nonbook": int(m_nonbook)}


def _estimate_game_rating(acc, acpl, counts, m_cnt, avg_swing, outcome_val):
    if acc is None or m_cnt == 0:
        return None
    m_nonbook = max(0, m_cnt - counts.get("opening", 0))
    conf = min(1.0, m_nonbook / 12.0)
    elo_acc = 300.0 + 2500.0 * ((acc / 100.0) ** 2.6)
    elo_acpl = 2700.0 * math.exp(-0.011 * min(acpl or 0.0, 300.0))
    raw = 0.50 * elo_acc + 0.50 * elo_acpl
    raw += conf * min(130.0, counts.get("splendid", 0) * 55.0 + counts.get("perfect", 0) * 35.0 + counts.get("interesting", 0) * 20.0)
    raw -= min(280.0, (counts.get("blunder", 0) / max(1, m_cnt)) * 450.0)
    raw += conf * min(75.0, max(0.0, (avg_swing - 20.0) * 1.1)) * (acc / 100.0)
    raw += conf * (75.0 if outcome_val > 0 else (-65.0 if outcome_val < 0 else 0.0))
    if m_nonbook < 14:
        w = m_nonbook / 14.0
        mid = 1200.0 if acc >= 85 else (1050.0 if acc >= 65 else 850.0)
        raw = mid * (1.0 - w) + raw * w
        if m_nonbook < 6:
            raw = min(raw, 1250.0 + m_nonbook * 115.0)
    return int(max(100, min(3100, round(raw / 10.0) * 10)))


def _format_pv_sans(board, pv, limit=8):
    b2, sans = board.copy(), []
    for m in (pv or [])[:limit]:
        if m in b2.legal_moves:
            sans.append(b2.san(m))
            b2.push(m)
        else:
            break
    return sans


@app.post("/analyze")
def analyze():
    f = request.form
    out = {}
    try:
        secs = min(max(float(f.get("time", "1")), 0.2), 30)
        mpv = max(1, min(int(f.get("multipv", "1")), 5))
        depth = _parse_depth(f.get("depth", "8"), default=8, max_depth=24)
        fen = f.get("fen", "").strip()
        if not fen:
            t_det0 = time.perf_counter()
            im = Image.open(request.files["image"].stream).convert("RGB")
            raw_box = json.loads(f["box"]) if f.get("box") else None
            box = auto_box(im, raw_box)
            auto_failed = False
            if not box:
                auto_failed = True
                w, h = im.size
                s = max(64, int(min(w, h) * 0.8))
                box = [max(0, (w - s) // 2), max(0, (h - s) // 2), min(w, (w + s) // 2), min(h, (h + s) // 2)]
            fen, flipped, crop, method = read_board(
                im, box, f.get("flip", "auto"), f.get("turn", "w"),
                f.get("swap", "no") == "yes", side_hint=f.get("side_hint", "auto"),
                need_crop=(f.get("need_crop") == "1"),
            )
            out.update(box=box, flipped=flipped, method=method, detect_ms=int(round((time.perf_counter() - t_det0) * 1000)))
            if crop:
                out["crop"] = crop
            if auto_failed:
                out["box_warn"] = True
        out["fen"] = fen
        board = load_board(fen)
        out["fen"] = board.fen()
        if not board.is_valid():
            prefix = "Kotak papan belum terkunci otomatis (drag kotak merah manual jika meleset). " if out.get("box_warn") else ""
            out["error"] = f"{prefix}Posisi belum valid ({board_problems(board)}). Hasil deteksi tetap disimpan—perbaiki bidak yang meleset di papan lalu klik Analisis."
            return jsonify(out)
        if board.is_game_over():
            out["error"] = f"Permainan sudah selesai ({board.result()})."
            return jsonify(out)

        threat = f.get("threat") == "1"
        info = interruptible_analyse(board, secs, multipv=mpv, depth=depth, with_threat=threat)
        if info is None:
            return jsonify(aborted=True)

        pv = info.get("pv", [])
        if not pv:
            return jsonify(error="Engine tidak menemukan langkah.")
        sans = _format_pv_sans(board, pv, 8)
        score_str = _score_str(info.get("score"), board.turn)
        lines_out = []
        for ln in info.get("lines", []):
            lpv = ln.get("pv") or []
            if not lpv:
                continue
            lsans = _format_pv_sans(board, lpv, 7)
            lsc = ln.get("score")
            lines_out.append(dict(
                best_uci=lpv[0].uci(),
                best_san=lsans[0] if lsans else lpv[0].uci(),
                pv=" ".join(lsans),
                score=_score_str(lsc, board.turn),
                score_w=_score_str(lsc, chess.WHITE),
                cp_w=_pov_cp(lsc, chess.WHITE),
                mate_w=_score_mate(lsc, chess.WHITE),
                depth=ln.get("depth", "-"),
            ))
        out.update(
            best_uci=pv[0].uci(),
            best_san=sans[0] if sans else pv[0].uci(),
            pv=" ".join(sans),
            score=score_str,
            cp_w=_pov_cp(info.get("score"), chess.WHITE),
            mate_w=_score_mate(info.get("score"), chess.WHITE),
            depth=info.get("depth", "-"),
            turn="w" if board.turn else "b",
            lines=lines_out,
            opening=detect_opening(board),
        )
        if info.get("threat"):
            out["threat"] = info["threat"]
        return jsonify(out)
    except Exception as e:
        out["error"] = err_text(e)
        return jsonify(out)


# Level kesulitan: (waktu pikir detik, batas depth, peluang memilih langkah kandidat alternatif)
LEVELS = {
    1: (0.05, 1, 0.50),
    2: (0.05, 3, 0.30),
    3: (0.10, 6, 0.10),
    4: (0.40, None, 0.00),
    5: (1.80, None, 0.00),
}


def choose_ai_move(board, level):
    secs, depth, prand = LEVELS.get(level, LEVELS[3])
    lim = chess.engine.Limit(time=secs, depth=depth)
    if prand and random.random() < prand:
        try:
            def try_mpv(e):
                if "MultiPV" in getattr(e, "options", {}):
                    return e.analyse(board, lim, multipv=4)
                return None
            infos = with_engine(try_mpv)
            if infos:
                cands = [i["pv"][0] for i in infos if i.get("pv")]
                if len(cands) > 1:
                    return random.choice(cands)
        except Exception:
            pass  # engine tanpa MultiPV -> pakai langkah terbaik
    res = with_engine(lambda e: e.play(board, lim))
    if not res or not res.move:
        raise RuntimeError("Engine tidak mengembalikan langkah.")
    return res.move


@app.post("/play")
def play_move():
    d = request.get_json(force=True)
    try:
        board, start, ucis, sans, fens = replay(d.get("start"), d.get("moves", []), d.get("move"))
        ai_san = ai_uci = None
        player_white = d.get("color", "w") == "w"
        if not board.is_game_over(claim_draw=True) and board.turn != player_white:
            m = choose_ai_move(board, int(d.get("level", 3)))
            ai_san, ai_uci = board.san(m), m.uci()
            sans.append(ai_san)
            board.push(m)
            ucis.append(ai_uci)
            fens.append(board.fen())
        out = state_json(board, start, ucis, sans, fens)
        out.update(san=ai_san, ai_uci=ai_uci, opening=game_opening(start, ucis))
        return jsonify(out)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/board")
def board_state():
    d = request.get_json(force=True)
    try:
        board, start, ucis, sans, fens, warn = replay_with_warn(d.get("start"), d.get("moves", []), d.get("move"))
        st = state_json(board, start, ucis, sans, fens)
        if warn:
            st["warning"] = warn
        if not ucis and not board.is_valid():
            st["legal"] = []
            st["legals"] = [[]]
            st["invalid"] = board_problems(board)
            return jsonify(st)
        tb = load_board(start)
        legals = [[m.uci() for m in tb.legal_moves]]
        for u in ucis:
            tb.push_uci(u)
            legals.append([m.uci() for m in tb.legal_moves])
        st["legals"] = legals
        st["opening"] = game_opening(start, ucis)
        return jsonify(st)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/draw_offer")
def draw_offer():
    d = request.get_json(force=True)
    ename = _active_engine_short()
    try:
        board, start, ucis, sans, fens = replay(d.get("start"), d.get("moves", []))
        ai_color = chess.BLACK if d.get("color", "w") == "w" else chess.WHITE
        if len(ucis) < 20:
            return jsonify(accepted=False, message=f"{ename} menolak: masih terlalu awal untuk remis (minimal 10 langkah).")
        info = interruptible_analyse(board, 0.6, multipv=1)
        if not info or "score" not in info:
            return jsonify(accepted=False, message=f"{ename} belum bisa menjawab tawaran remis.")
        cp = info["score"].pov(ai_color).score(mate_score=3000)
        if cp <= 30:
            return jsonify(accepted=True, message=f"{ename} menerima tawaran remis.")
        return jsonify(accepted=False, message=f"{ename} menolak remis (evaluasinya {cp / 100:+.2f} untuk {ename}).")
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/review_cancel")
def review_cancel():
    _cancel_seq()
    return jsonify(ok=True)


def _run_review_data(start, ucis, secs, result_hint=None, progress_cb=None, depth=8, strictness="standard"):
    n = len(ucis)
    strictness = _norm_strictness(strictness)
    rev_gen = _next_review_gen()
    start_board = load_board(start)
    start_white = start_board.turn == chess.WHITE
    is_std_start = start_board.fen().split(" ")[0] == chess.STARTING_FEN.split(" ")[0]

    def run(eng):
        my_seq = ANALYSIS_SEQ
        b = load_board(start)
        for u in ucis:
            b.push_uci(u)
        has_mpv = "MultiPV" in getattr(eng, "options", {})
        res = [None] * (n + 1)
        done = 0
        # Evaluasi mundur (akhir -> awal) agar tabel hash mewariskan jarak skakmat paksa di endgame
        for i in range(n, -1, -1):
            if ANALYSIS_SEQ != my_seq or REVIEW_CANCEL_GEN >= rev_gen:
                return None
            best_uci = best_san = None
            best_pv = []
            best_pv_ucis = []
            sec_cp_w = None
            sec_mate_w = None
            mate_w = None
            n_legal = b.legal_moves.count()
            in_book_next = False
            if i < n and is_std_start and i < 24:
                nb = b.copy(stack=False)
                nb.push_uci(ucis[i])
                in_book_next = _fen_key(nb) in OPENING_BOOK
            if b.is_game_over():
                cp = (-3000 if b.turn == chess.WHITE else 3000) if b.is_checkmate() else 0
                mate_w = None
            else:
                mpv = 2 if (has_mpv and n_legal > 1 and not in_book_next and i < n) else 1
                t_pos = min(secs, 0.10) if in_book_next else secs
                lim = chess.engine.Limit(time=t_pos, depth=depth) if depth else chess.engine.Limit(time=t_pos)
                try:
                    infos = eng.analyse(b, lim, multipv=mpv)
                except Exception:
                    infos = eng.analyse(b, lim, multipv=1)
                if not isinstance(infos, list):
                    infos = [infos]
                infos = [inf for inf in infos if inf.get("pv") or inf.get("score")]
                # Urutan MultiPV dari engine menempatkan PV terbaik di posisi 1 (hindari bias cap mate pada _pov_cp)
                infos.sort(key=lambda inf: inf.get("multipv", 1))
                top = infos[0] if infos else {}
                sc = top.get("score")
                cp = _pov_cp(sc, chess.WHITE) if sc else 0
                mate_w = _score_mate(sc, chess.WHITE)
                if mate_w is None:
                    cp = _won_bare_king_cp(b, cp)
                pv = top.get("pv") or []
                if pv:
                    best_uci = pv[0].uci()
                    best_san = b.san(pv[0])
                    best_pv = _format_pv_sans(b, pv, 6)
                    best_pv_ucis = [pm.uci() for pm in pv[:4]]
                if len(infos) > 1:
                    sc2 = infos[1].get("score")
                    sec_cp_w = _pov_cp(sc2, chess.WHITE) if sc2 else cp
                    sec_mate_w = _score_mate(sc2, chess.WHITE)
                    if sec_mate_w is None:
                        sec_cp_w = _won_bare_king_cp(b, sec_cp_w)
            res[i] = (cp, mate_w, best_uci, best_san, best_pv, sec_cp_w, sec_mate_w, n_legal, best_pv_ucis)
            done += 1
            if progress_cb:
                progress_cb(done, n + 1)
            if i > 0:
                b.pop()
        return res

    res = with_engine(run)
    if res is None:
        return None

    evals = [r[0] for r in res]
    mates = [r[1] for r in res]
    wps_w = [_win_pct(e) for e in evals]

    b = load_board(start)
    op_active = game_opening(start, ucis)
    last_op = detect_opening(b) if is_std_start else None

    classes, losses, wp_losses, move_accs, comments, details, explains = [], [], [], [], [], [], []
    side_idx = {"w": [], "b": []}
    side_counts = {s: {k: 0 for k in CLASS_ORDER} for s in ("w", "b")}
    phase_accs = {s: {"opening": [], "middlegame": [], "endgame": []} for s in ("w", "b")}
    phase_vols = {s: {"opening": [], "middlegame": [], "endgame": []} for s in ("w", "b")}
    move_vols = [0.0] * n
    key_moments = []

    for i in range(n):
        m = chess.Move.from_uci(ucis[i])
        san = b.san(m)
        mover_white = ((i % 2 == 0) == start_white)
        side = "w" if mover_white else "b"
        b_after = b.copy(stack=False)
        b_after.push(m)

        is_book = False
        cur_op = None
        if is_std_start and i < 24 and _fen_key(b_after) in OPENING_BOOK:
            is_book = True
            cur_op = detect_opening(b_after) or last_op
            if cur_op:
                last_op = cur_op

        e0, e1 = evals[i], evals[i + 1]
        cp0_m = e0 if mover_white else -e0
        cp1_m = e1 if mover_white else -e1
        m0_w, m1_w = mates[i], mates[i + 1]
        mate0_m = (m0_w if mover_white else (-m0_w if m0_w is not None else None)) if m0_w is not None else None
        mate1_m = (m1_w if mover_white else (-m1_w if m1_w is not None else None)) if m1_w is not None else None

        wp0 = _win_pct(cp0_m)
        wp1 = _win_pct(cp1_m)
        sec_cp_w, sec_mate_w, n_legal = res[i][5], res[i][6], res[i][7]
        if sec_cp_w is not None:
            sec_cp_m = sec_cp_w if mover_white else -sec_cp_w
            second_wp_loss = max(0.0, wp0 - _win_pct(sec_cp_m))
            second_cp_loss = max(0, cp0_m - sec_cp_m)
            second_mate_m = (sec_mate_w if mover_white else -sec_mate_w) if sec_mate_w is not None else None
        else:
            second_wp_loss, second_cp_loss, second_mate_m = 0.0, 0, None

        is_sac = _is_sacrifice(b, m, b_after)
        int_kind = _interesting_move_kind(b, m, b_after, is_sac, cp0_m)
        mat0 = _mat_diff(b, b.turn)
        mat1 = _mat_diff(b_after, b.turn)
        cls, m_acc, wpl, cpl, comm, det = _classify_move_detailed(
            ucis[i], san, res[i][2], res[i][3], wp0, wp1, cp0_m, cp1_m, mate0_m, mate1_m,
            second_wp_loss, second_cp_loss, second_mate_m, n_legal, is_book, is_sac, mat0, cur_op or op_active, mat1, int_kind,
            strictness=strictness,
        )
        nxt_r = res[i + 1] if (i + 1) < len(res) else None
        opp_best_uci = nxt_r[2] if nxt_r else None
        opp_best_san = nxt_r[3] if nxt_r else None
        opp_pv_ucis = nxt_r[8] if (nxt_r and len(nxt_r) > 8) else []
        exp_obj = _explain_move(
            b, m, b_after, cls, det, res[i][2], res[i][3], res[i][8],
            opp_best_uci, opp_best_san, opp_pv_ucis,
        )
        classes.append(cls)
        losses.append(int(cpl))
        wp_losses.append(round(wpl, 1))
        move_accs.append(round(m_acc, 1))
        comments.append(comm)
        details.append(det)
        explains.append(exp_obj)
        side_idx[side].append(i)
        side_counts[side][cls] += 1

        # Volatilitas jendela lokal (standar deviasi Win% seperti Lichess)
        w_slice = wps_w[max(0, i - 2):min(n + 1, i + 4)]
        mean_w = sum(w_slice) / len(w_slice)
        std_w = math.sqrt(sum((x - mean_w) ** 2 for x in w_slice) / len(w_slice))
        vol = max(0.5, min(12.0, std_w))
        move_vols[i] = vol

        # Fase permainan (Opening / Middlegame / Endgame)
        non_pawn_mat = sum(
            _PIECE_VAL[pt] * (len(b.pieces(pt, chess.WHITE)) + len(b.pieces(pt, chess.BLACK)))
            for pt in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT)
        )
        phase = "opening" if (cls == "opening" or (i < 16 and non_pawn_mat >= 48)) else ("endgame" if non_pawn_mat <= 22 else "middlegame")
        phase_accs[side][phase].append(m_acc)
        phase_vols[side][phase].append(vol)

        if cls in ("splendid", "perfect", "interesting", "miss", "mistake", "blunder"):
            key_moments.append(i + 1)

        b = b_after

    # Tentukan hasil akhir untuk kalibrasi Game Rating
    final_res = result_hint if result_hint in ("1-0", "0-1", "1/2-1/2") else None
    if not final_res and b.is_game_over(claim_draw=True):
        out = b.outcome(claim_draw=True)
        final_res = out.result() if out else None

    acc_out, acpl_out, rating_out, rating_ranges, move_counts, phases_out = {}, {}, {}, {}, {}, {}
    for s in ("w", "b"):
        idxs = side_idx[s]
        if not idxs:
            acc_out[s] = acpl_out[s] = rating_out[s] = rating_ranges[s] = None
            move_counts[s] = 0
            phases_out[s] = {"opening": None, "middlegame": None, "endgame": None}
            continue
        s_accs = [move_accs[i] for i in idxs]
        s_vols = [move_vols[i] for i in idxs]
        acc_val = _weighted_acc(s_accs, s_vols)
        acpl_val = round(sum(min(400, losses[i]) for i in idxs) / len(idxs))
        swings = [min(150, abs(evals[i + 1] - evals[i])) for i in idxs]
        avg_swing = sum(swings) / len(swings)
        outcome_val = 0
        if final_res == "1-0":
            outcome_val = 1 if s == "w" else -1
        elif final_res == "0-1":
            outcome_val = 1 if s == "b" else -1
        acc_out[s] = acc_val
        acpl_out[s] = int(acpl_val)
        m_nonbook = max(0, len(idxs) - side_counts[s].get("opening", 0))
        rating_out[s] = _estimate_game_rating(acc_val, acpl_val, side_counts[s], len(idxs), avg_swing, outcome_val)
        rating_ranges[s] = _estimate_game_rating_range(rating_out[s], len(idxs), m_nonbook)
        move_counts[s] = len(idxs)
        phases_out[s] = {
            ph: _weighted_acc(phase_accs[s][ph], phase_vols[s][ph]) for ph in ("opening", "middlegame", "endgame")
        }

    return dict(
        evals=evals,
        mates=mates,
        bests=[r[2] for r in res[:n]],
        bests_san=[r[3] for r in res[:n]],
        bests_pv=[" ".join(r[4]) for r in res[:n]],
        classes=classes,
        losses=losses,
        wp_losses=wp_losses,
        move_accs=move_accs,
        comments=comments,
        details=details,
        explains=explains,
        acc=acc_out,
        rating=rating_out,
        rating_ranges=rating_ranges,
        move_counts=move_counts,
        strictness=strictness,
        acpl=acpl_out,
        counts=side_counts,
        phases=phases_out,
        opening=op_active,
        key_moments=key_moments,
        start_white=start_white,
        result=final_res,
    )


def _save_mistakes_from_review(start, ucis, data, meta=None):
    """Simpan posisi miss/mistake/blunder dari hasil review ke SQLite (Spaced Repetition)."""
    meta = meta if isinstance(meta, dict) else {}
    only_side = meta.get("only_side")
    if only_side not in ("w", "b"):
        only_side = None
    white = str(meta.get("white") or "Putih")[:80]
    black = str(meta.get("black") or "Hitam")[:80]
    source = str(meta.get("source") or "Lokal")[:40]
    game_ref = str(meta.get("game_ref") or f"{white} vs {black}")[:140]
    classes = data.get("classes") or []
    bests = data.get("bests") or []
    bests_san = data.get("bests_san") or []
    bests_pv = data.get("bests_pv") or []
    wp_losses = data.get("wp_losses") or []
    losses = data.get("losses") or []
    explains = data.get("explains") or []

    b = load_board(start)
    rows_to_save = []
    now = int(time.time())
    for i, u in enumerate(ucis):
        try:
            mv = chess.Move.from_uci(u)
            if mv not in b.legal_moves:
                break
        except Exception:
            break
        cls = classes[i] if i < len(classes) else ""
        best_u = bests[i] if i < len(bests) else None
        side = "w" if b.turn == chess.WHITE else "b"
        if cls in ("blunder", "miss", "mistake") and best_u and best_u != u and (only_side is None or side == only_side):
            try:
                played_san = b.san(mv)
            except Exception:
                played_san = u
            exp = explains[i] if (i < len(explains) and isinstance(explains[i], dict)) else {}
            rows_to_save.append((
                b.fen(), side, u, played_san, best_u,
                str(bests_san[i] if i < len(bests_san) and bests_san[i] else best_u),
                str(bests_pv[i] if i < len(bests_pv) else ""),
                cls, str(exp.get("theme") or "tactic"),
                float(wp_losses[i] if i < len(wp_losses) else 0.0),
                int(losses[i] if i < len(losses) else 0),
                json.dumps(exp, ensure_ascii=False),
                game_ref, white, black, source, int(b.fullmove_number),
                0, now, 0, 0, 0, 0, now,
            ))
        b.push(mv)

    if not rows_to_save:
        return 0
    with _db() as conn:
        conn.executemany(
            """
            INSERT INTO mistakes (
                fen, side, played_uci, played_san, best_uci, best_san, pv, cls, theme,
                wp_loss, cp_loss, explain_json, game_ref, white, black, source, move_num,
                box, due_at, attempts, solved, streak, last_at, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(fen, played_uci) DO UPDATE SET
                best_uci=excluded.best_uci,
                best_san=excluded.best_san,
                pv=excluded.pv,
                cls=excluded.cls,
                theme=excluded.theme,
                wp_loss=excluded.wp_loss,
                cp_loss=excluded.cp_loss,
                explain_json=excluded.explain_json,
                game_ref=COALESCE(NULLIF(excluded.game_ref,''), mistakes.game_ref),
                white=COALESCE(NULLIF(excluded.white,''), mistakes.white),
                black=COALESCE(NULLIF(excluded.black,''), mistakes.black),
                source=excluded.source
            """,
            rows_to_save,
        )
    return len(rows_to_save)


@app.post("/review")
def review():
    """Analisis seluruh game: evaluasi tiap posisi, klasifikasi 11 tingkat, akurasi & perkiraan game rating."""
    d = request.get_json(force=True)
    stream = request.args.get("stream") == "1"
    try:
        secs = min(max(float(d.get("time", 0.5)), 0.05), 3.0)
        depth = _parse_depth(d.get("depth", 8), default=8, max_depth=22)
        strictness = _norm_strictness(d.get("strictness"))
        save_mistakes = bool(d.get("save_mistakes"))
        meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}
        board, start, ucis, sans, fens, warn = replay_with_warn(d.get("start"), d.get("moves", []))
        n = len(ucis)
        if n == 0:
            return jsonify(error=warn or "Belum ada langkah untuk direview.")
        if n > 300:
            return jsonify(error="Game terlalu panjang untuk direview (maks 300 langkah).")
        res_hint = d.get("result")

        if not stream:
            data = _run_review_data(start, ucis, secs, res_hint, depth=depth, strictness=strictness)
            if data is None:
                return jsonify(aborted=True)
            if save_mistakes:
                data["saved_mistakes"] = _save_mistakes_from_review(start, ucis, data, meta)
            if warn:
                data["warning"] = warn
            return jsonify(data)

        import queue
        q = queue.Queue()

        def worker():
            try:
                data = _run_review_data(start, ucis, secs, res_hint,
                                        progress_cb=lambda done, total: q.put({"type": "progress", "done": done, "total": total}),
                                        depth=depth, strictness=strictness)
                if data is None:
                    q.put({"type": "aborted"})
                else:
                    if save_mistakes:
                        try:
                            data["saved_mistakes"] = _save_mistakes_from_review(start, ucis, data, meta)
                        except Exception as e:
                            print(f"[mistakes] save error: {e}")
                            data["saved_mistakes"] = 0
                    if warn:
                        data["warning"] = warn
                    q.put({"type": "result", "data": data})
            except Exception as e:
                q.put({"type": "error", "error": err_text(e)})

        threading.Thread(target=worker, daemon=True).start()

        def gen():
            while True:
                item = q.get()
                yield json.dumps(item) + "\n"
                if item["type"] in ("result", "error", "aborted"):
                    break

        return Response(stream_with_context(gen()), mimetype="application/x-ndjson")
    except Exception as e:
        return jsonify(error=err_text(e))


_API_UA = "PatriciaChessSuite/1.0 (https://localhost; contact@local)"


def _http_get(url, accept="application/json", timeout=12, headers=None):
    import urllib.error
    hdrs = {"User-Agent": _API_UA, "Accept": accept}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ValueError(f"Akses membutuhkan autentikasi/token Lichess ({e.code}).")
        if e.code == 404:
            raise ValueError("Akun atau game tidak ditemukan (404).")
        if e.code == 429:
            raise ValueError("Terlalu banyak permintaan ke server eksternal (429). Coba lagi sebentar lagi.")
        raise ValueError(f"Gagal mengambil data eksternal (HTTP {e.code}).")
    except Exception as e:
        raise ValueError(f"Koneksi ke server eksternal gagal: {e}")


_EXPLORER_CACHE = {}
_PERSONAL_GAMES = []  # [{"ucis": [...], "winner": "w"|"b"|"draw", "start": fen}]
_NAG_TO_SYM = {1: "!", 2: "?", 3: "!!", 4: "??", 5: "!?", 6: "?!", 10: "=", 13: "∞", 14: "+=", 15: "=+", 16: "±", 17: "∓", 18: "+-", 19: "-+"}
_NAG_PRIORITY = (3, 1, 5, 6, 2, 4, 18, 16, 14, 10, 13, 15, 17, 19)
_CLK_RE = re.compile(r"\[%clk\s+(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)\]")
_ENGINE_TAG_RE = re.compile(r"\[%(?:clk|eval|cal|csl|emt|t)\s+[^\]]*\]")


def _parse_pgn_comment(raw):
    txt = str(raw or "")
    clk = None
    m = _CLK_RE.search(txt)
    if m:
        h = int(m.group(1) or 0)
        mm = int(m.group(2))
        ss = float(m.group(3))
        clk = round(h * 3600 + mm * 60 + ss, 2)
    clean = _ENGINE_TAG_RE.sub("", txt)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean, clk


def _fmt_pgn_clk(secs):
    if secs is None:
        return None
    s = max(0.0, float(secs))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    rem = s % 60
    if abs(rem - round(rem)) < 0.05:
        return f"{h}:{m:02d}:{int(round(rem)):02d}"
    return f"{h}:{m:02d}:{rem:04.1f}"


def _parse_tc_base_inc(tc_str):
    tc = str(tc_str or "").strip()
    m = re.match(r"^(\d+)(?:\+(\d+))?$", tc)
    if m:
        return float(m.group(1)), float(m.group(2) or 0)
    return 0.0, 0.0


def _cache_personal_games(games_list):
    global _PERSONAL_GAMES
    out = []
    for g in games_list or []:
        pgn_txt = g.get("pgn")
        if not pgn_txt:
            continue
        try:
            gm = chess.pgn.read_game(io.StringIO(pgn_txt))
            if gm is None:
                continue
            b = gm.board()
            st = b.fen()
            ucis = []
            for mv in gm.mainline_moves():
                ucis.append(mv.uci())
                if len(ucis) >= 40:
                    break
            out.append({"start": st, "ucis": ucis, "winner": g.get("winner") or "draw"})
        except Exception:
            continue
    if out:
        _PERSONAL_GAMES = out


def _opening_from_headers(h, start_fen=None, ucis=None):
    name = (h.get("Opening") or "").strip()
    eco = (h.get("ECO") or "").strip()
    if name and name != "?":
        return {"eco": eco or "ECO", "name": name}
    eco_url = (h.get("ECOUrl") or "").strip()
    if "/openings/" in eco_url:
        slug = eco_url.split("/openings/", 1)[1].split("?")[0].strip("/")
        clean = re.sub(r"-\d+\.{1,3}.*$", "", slug) or slug
        pretty = clean.replace("-", " ").strip()
        if pretty:
            return {"eco": eco or "ECO", "name": pretty}
    if start_fen is not None and ucis is not None:
        return game_opening(start_fen, ucis)
    return None


def _format_tc(tc_raw):
    tc = str(tc_raw or "").strip()
    if not tc:
        return "-"
    if "/" in tc:
        parts = tc.split("/", 1)
        try:
            days = round(int(parts[1]) / 86400)
            return f"{max(1, days)}d"
        except Exception:
            return tc
    plus = tc.split("+", 1)
    try:
        base = int(plus[0])
        inc = int(plus[1]) if len(plus) > 1 and plus[1].isdigit() else 0
    except Exception:
        return tc
    base_str = f"{base // 60}m" if base >= 60 and base % 60 == 0 else (f"{base // 60}m{base % 60}s" if base > 60 else f"{base}s")
    return f"{base_str}+{inc}s" if inc > 0 else base_str


def _count_fullmoves(pgn_str):
    body = re.sub(r'^\[[^\n]*\]\s*$', "", pgn_str or "", flags=re.M)
    body = re.sub(r'\{[^}]*\}', " ", body)
    nums = [int(m) for m in re.findall(r'(?:^|\s)(\d+)\.\s', body)]
    return max(nums) if nums else 0


def _pgn_header(pgn_str, key):
    m = re.search(rf'^\[{re.escape(key)}\s+"([^"]*)"\]', pgn_str or "", flags=re.M)
    return m.group(1) if m else ""


def _parse_chesscom_game(g, user_lower=None):
    pgn = g.get("pgn")
    if not pgn or g.get("rules", "chess") != "chess":
        return None
    w = g.get("white") or {}
    b = g.get("black") or {}
    wn = str(w.get("username") or _pgn_header(pgn, "White") or "Putih")
    bn = str(b.get("username") or _pgn_header(pgn, "Black") or "Hitam")
    wr = w.get("rating") or _pgn_header(pgn, "WhiteElo") or ""
    br = b.get("rating") or _pgn_header(pgn, "BlackElo") or ""
    wres = str(w.get("result") or "")
    bres = str(b.get("result") or "")
    res = _pgn_header(pgn, "Result")
    if res not in ("1-0", "0-1", "1/2-1/2"):
        if wres == "win":
            res = "1-0"
        elif bres == "win":
            res = "0-1"
        else:
            res = "1/2-1/2"
    winner = "w" if res == "1-0" else ("b" if res == "0-1" else "draw")
    user_side = None
    if user_lower:
        if wn.lower() == user_lower:
            user_side = "w"
        elif bn.lower() == user_lower:
            user_side = "b"
    if winner == "draw":
        outcome = "draw"
    elif user_side:
        outcome = "win" if winner == user_side else "loss"
    else:
        outcome = "draw"
    end_ts = int(g.get("end_time") or 0)
    if end_ts:
        dt = datetime.datetime.fromtimestamp(end_ts)
        date_str = f"{dt.month:02d}/{dt.day:02d}/{dt.year}"
    else:
        raw_d = _pgn_header(pgn, "Date")
        dp = raw_d.split(".")
        date_str = f"{dp[1]}/{dp[2]}/{dp[0]}" if len(dp) == 3 and dp[0].isdigit() else raw_d
    op = _opening_from_headers({"ECO": _pgn_header(pgn, "ECO"), "ECOUrl": _pgn_header(pgn, "ECOUrl") or str(g.get("eco") or "")})
    return dict(
        id=str(g.get("uuid") or g.get("url") or end_ts),
        url=str(g.get("url") or ""),
        white=wn,
        black=bn,
        white_rating=str(wr),
        black_rating=str(br),
        result=res,
        winner=winner,
        user_side=user_side,
        user_outcome=outcome,
        tc=_format_tc(g.get("time_control") or _pgn_header(pgn, "TimeControl")),
        time_class=str(g.get("time_class") or ""),
        moves_count=_count_fullmoves(pgn),
        date=date_str,
        end_time=end_ts,
        site="Chess.com",
        opening=op,
        pgn=pgn,
    )


def _parse_lichess_game(g, user_lower=None):
    pgn = g.get("pgn")
    if not pgn or g.get("variant", "standard") != "standard":
        return None
    pls = g.get("players") or {}
    w = pls.get("white") or {}
    b = pls.get("black") or {}
    wn = str((w.get("user") or {}).get("name") or _pgn_header(pgn, "White") or "Putih")
    bn = str((b.get("user") or {}).get("name") or _pgn_header(pgn, "Black") or "Hitam")
    wr = w.get("rating") or _pgn_header(pgn, "WhiteElo") or ""
    br = b.get("rating") or _pgn_header(pgn, "BlackElo") or ""
    win_key = g.get("winner")
    res = "1-0" if win_key == "white" else ("0-1" if win_key == "black" else "1/2-1/2")
    winner = "w" if res == "1-0" else ("b" if res == "0-1" else "draw")
    user_side = None
    if user_lower:
        if wn.lower() == user_lower:
            user_side = "w"
        elif bn.lower() == user_lower:
            user_side = "b"
    if winner == "draw":
        outcome = "draw"
    elif user_side:
        outcome = "win" if winner == user_side else "loss"
    else:
        outcome = "draw"
    clk = g.get("clock") or {}
    tc_raw = f"{clk.get('initial', 0)}+{clk.get('increment', 0)}" if clk else (_pgn_header(pgn, "TimeControl") or "-")
    end_ms = int(g.get("lastMoveAt") or g.get("createdAt") or 0)
    end_ts = end_ms // 1000
    if end_ts:
        dt = datetime.datetime.fromtimestamp(end_ts)
        date_str = f"{dt.month:02d}/{dt.day:02d}/{dt.year}"
    else:
        date_str = _pgn_header(pgn, "Date")
    op_raw = g.get("opening") or {}
    op = {"eco": op_raw.get("eco") or "ECO", "name": op_raw.get("name")} if op_raw.get("name") else None
    moves_str = str(g.get("moves") or "").strip()
    mc = (len(moves_str.split()) + 1) // 2 if moves_str else _count_fullmoves(pgn)
    return dict(
        id=str(g.get("id") or end_ts),
        url=f"https://lichess.org/{g.get('id', '')}",
        white=wn,
        black=bn,
        white_rating=str(wr),
        black_rating=str(br),
        result=res,
        winner=winner,
        user_side=user_side,
        user_outcome=outcome,
        tc=_format_tc(tc_raw),
        time_class=str(g.get("speed") or ""),
        moves_count=mc,
        date=date_str,
        end_time=end_ts,
        site="Lichess",
        opening=op,
        pgn=pgn,
    )


@app.post("/online_games")
def online_games():
    """Ambil daftar game & PGN lengkap dari Chess.com (username / URL game) atau Lichess.org."""
    d = request.get_json(force=True) or {}
    origin = str(d.get("origin") or "chesscom").strip().lower()
    raw_q = str(d.get("query") or "").strip()
    archive_url = str(d.get("archive") or "").strip()
    if not raw_q and not archive_url:
        return jsonify(error="Masukkan username atau link game terlebih dahulu.")
    try:
        if origin == "chesscom":
            m_url = re.search(r"chess\.com/(?:[a-z]{2}/)?(?:analysis/)?game/(live|daily)/(\d+)", raw_q, re.I)
            if m_url:
                gtype, gid = m_url.group(1).lower(), m_url.group(2)
                cb = json.loads(_http_get(f"https://www.chess.com/callback/{gtype}/game/{gid}"))
                hdr = (cb.get("game") or {}).get("pgnHeaders") or {}
                owner = str(hdr.get("White") or hdr.get("Black") or "").strip()
                if not owner or not re.match(r"^[A-Za-z0-9_-]{2,50}$", owner):
                    return jsonify(error="Game Chess.com tersebut tidak bisa dibaca detail pemainnya.")
                date_str = str(hdr.get("Date") or "")
                found = None
                cand_urls = []
                dm = re.match(r"(\d{4})\.(\d{2})\.\d{2}", date_str)
                if dm:
                    cand_urls.append(f"https://api.chess.com/pub/player/{owner.lower()}/games/{dm.group(1)}/{dm.group(2)}")
                arch_res = json.loads(_http_get(f"https://api.chess.com/pub/player/{owner.lower()}/games/archives"))
                for u in reversed(arch_res.get("archives", [])[-2:]):
                    if isinstance(u, str) and u.startswith("https://api.chess.com/pub/player/") and u not in cand_urls:
                        cand_urls.append(u)
                for au in cand_urls:
                    try:
                        ag = json.loads(_http_get(au)).get("games", [])
                        for g in ag:
                            if gid in str(g.get("url") or ""):
                                found = _parse_chesscom_game(g)
                                break
                        if found:
                            break
                    except Exception:
                        continue
                if not found:
                    return jsonify(error="Game ditemukan, tetapi arsip PGN belum tersedia atau bukan catur standar.")
                return jsonify(origin="chesscom", user="", archives=[], archive="", games=[found])

            m_mem = re.search(r"chess\.com/(?:[a-z]{2}/)?member/([^/?#]+)", raw_q, re.I)
            uname = (m_mem.group(1) if m_mem else raw_q).strip().strip("@").lower()
            if not re.match(r"^[a-z0-9_-]{2,40}$", uname):
                return jsonify(error="Username Chess.com tidak valid.")
            arch_data = json.loads(_http_get(f"https://api.chess.com/pub/player/{uname}/games/archives"))
            raw_archives = arch_data.get("archives") or []
            if not raw_archives:
                return jsonify(origin="chesscom", user=uname, archives=[], archive="", games=[])
            archives_out = []
            for u in reversed(raw_archives):
                parts = u.rstrip("/").split("/")
                lbl = f"{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else u
                archives_out.append(dict(url=u, label=lbl))
            valid_urls = {a["url"] for a in archives_out}
            target_arch = archive_url if archive_url in valid_urls else archives_out[0]["url"]
            raw_games = list(reversed(json.loads(_http_get(target_arch)).get("games", [])))
            if not archive_url and len(raw_games) < 15 and len(archives_out) > 1:
                try:
                    raw_games.extend(reversed(json.loads(_http_get(archives_out[1]["url"])).get("games", [])))
                except Exception as e:
                    print(f"[chesscom] prev archive fetch error: {e}")
            parsed = []
            for g in raw_games:
                pg = _parse_chesscom_game(g, uname)
                if pg:
                    parsed.append(pg)
                if len(parsed) >= 60:
                    break
            _cache_personal_games(parsed)
            return jsonify(origin="chesscom", user=uname, archives=archives_out, archive=target_arch, games=parsed)

        if origin == "lichess":
            m_lurl = re.search(r"lichess\.org/([A-Za-z0-9]{8})(?:[A-Za-z0-9]{4})?(?:[/?#]|$)", raw_q)
            if m_lurl and "lichess.org/@/" not in raw_q:
                gid = m_lurl.group(1)
                g = json.loads(_http_get(f"https://lichess.org/game/export/{gid}?pgnInJson=true"))
                pg = _parse_lichess_game(g)
                if not pg:
                    return jsonify(error="Game Lichess tidak didukung (hanya catur standar).")
                return jsonify(origin="lichess", user="", archives=[], archive="", games=[pg])
            m_um = re.search(r"lichess\.org/@/([^/?#]+)", raw_q)
            uname = (m_um.group(1) if m_um else raw_q).strip().strip("@")
            if not re.match(r"^[A-Za-z0-9_-]{2,40}$", uname):
                return jsonify(error="Username Lichess tidak valid.")
            txt = _http_get(f"https://lichess.org/api/games/user/{uname}?max=40&pgnInJson=true", accept="application/x-ndjson")
            parsed = []
            for line in txt.splitlines():
                if not line.strip():
                    continue
                pg = _parse_lichess_game(json.loads(line), uname.lower())
                if pg:
                    parsed.append(pg)
            _cache_personal_games(parsed)
            return jsonify(origin="lichess", user=uname, archives=[], archive="", games=parsed)

        return jsonify(error="Sumber game tidak dikenali.")
    except ValueError as e:
        return jsonify(error=str(e))
    except Exception as e:
        return jsonify(error=err_text(e))


def _eco_explorer_data(board):
    fk = _fen_key(board)
    cmap = OPENING_TREE.get(fk, {})
    moves_out = []
    for u, it in sorted(cmap.items(), key=lambda kv: (-kv[1]["count"], kv[1]["san"])):
        moves_out.append({
            "uci": it["uci"],
            "san": it["san"],
            "eco": it["eco"],
            "name": it["name"],
            "lines_count": it["count"],
        })
    return {
        "ok": True,
        "mode": "eco",
        "opening": detect_opening(board),
        "moves": moves_out,
    }


@app.post("/explorer")
def opening_explorer():
    """Statistik pembukaan (Teori ECO Lokal / Game Pribadi / Lichess Masters / Lichess DB)."""
    import urllib.parse
    d = request.get_json(force=True) or {}
    db = str(d.get("db") or "eco").strip().lower()
    try:
        board = load_board(d.get("fen"))
        fk = _fen_key(board)
        if db == "eco":
            return jsonify(_eco_explorer_data(board))

        if db == "personal":
            if not _PERSONAL_GAMES:
                return jsonify(ok=False, mode="personal", need_games=True, error="Belum ada game pribadi yang dimuat. Cari akun via '🌐 Muat Game' terlebih dahulu.", moves=[], opening=detect_opening(board))
            tot_w = tot_d = tot_b = 0
            mv_stats = {}
            for g in _PERSONAL_GAMES:
                b = load_board(g.get("start"))
                if _fen_key(b) == fk:
                    pass
                matched = False
                next_uci = None
                if _fen_key(b) == fk:
                    matched = True
                    next_uci = g["ucis"][0] if g["ucis"] else None
                else:
                    for idx, u in enumerate(g["ucis"]):
                        try:
                            b.push_uci(u)
                        except Exception:
                            break
                        if _fen_key(b) == fk:
                            matched = True
                            next_uci = g["ucis"][idx + 1] if idx + 1 < len(g["ucis"]) else None
                            break
                if not matched:
                    continue
                wn = g.get("winner")
                if wn == "w":
                    tot_w += 1
                elif wn == "b":
                    tot_b += 1
                else:
                    tot_d += 1
                if next_uci:
                    try:
                        mv = chess.Move.from_uci(next_uci)
                        if mv in board.legal_moves:
                            ms = mv_stats.setdefault(next_uci, {"uci": next_uci, "san": board.san(mv), "white": 0, "draws": 0, "black": 0})
                            if wn == "w":
                                ms["white"] += 1
                            elif wn == "b":
                                ms["black"] += 1
                            else:
                                ms["draws"] += 1
                    except Exception:
                        pass
            moves_out = sorted(mv_stats.values(), key=lambda x: -(x["white"] + x["draws"] + x["black"]))[:14]
            return jsonify(ok=True, mode="personal", games_scanned=len(_PERSONAL_GAMES), white=tot_w, draws=tot_d, black=tot_b, moves=moves_out, opening=detect_opening(board))

        if db in ("masters", "lichess"):
            speeds = str(d.get("speeds") or "blitz,rapid,classical").strip()
            ratings = str(d.get("ratings") or "1600,1800,2000,2200,2500").strip()
            token = str(d.get("token") or os.environ.get("LICHESS_TOKEN") or "").strip()
            ck = (db, board.fen(), speeds if db == "lichess" else "", ratings if db == "lichess" else "", bool(token))
            if ck in _EXPLORER_CACHE:
                return jsonify(_EXPLORER_CACHE[ck])
            q_fen = urllib.parse.quote(board.fen(), safe="")
            if db == "masters":
                url = f"https://explorer.lichess.ovh/masters?fen={q_fen}&moves=12&topGames=3"
            else:
                url = f"https://explorer.lichess.ovh/lichess?fen={q_fen}&speeds={urllib.parse.quote(speeds)}&ratings={urllib.parse.quote(ratings)}&moves=12&topGames=0"
            hdrs = {"Authorization": f"Bearer {token}"} if token else None
            try:
                res = json.loads(_http_get(url, timeout=6, headers=hdrs))
                out = {
                    "ok": True,
                    "mode": db,
                    "white": int(res.get("white", 0)),
                    "draws": int(res.get("draws", 0)),
                    "black": int(res.get("black", 0)),
                    "opening": res.get("opening") or detect_opening(board),
                    "moves": [{
                        "uci": mv.get("uci"),
                        "san": mv.get("san"),
                        "white": int(mv.get("white", 0)),
                        "draws": int(mv.get("draws", 0)),
                        "black": int(mv.get("black", 0)),
                        "averageRating": mv.get("averageRating"),
                    } for mv in (res.get("moves") or [])[:12]],
                    "topGames": res.get("topGames") or [],
                }
                if len(_EXPLORER_CACHE) > 350:
                    _EXPLORER_CACHE.clear()
                _EXPLORER_CACHE[ck] = out
                return jsonify(out)
            except ValueError as ve:
                msg = str(ve)
                need_tok = "token" in msg.lower() or "401" in msg or "403" in msg
                return jsonify(ok=False, mode=db, need_token=need_tok, error=msg, fallback=_eco_explorer_data(board), opening=detect_opening(board))

        return jsonify(ok=False, error="Mode explorer tidak dikenali.")
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


def _pick_nag(nags):
    if not nags:
        return None
    for code in _NAG_PRIORITY:
        if code in nags:
            return code
    for code in sorted(nags):
        if code in _NAG_TO_SYM:
            return code
    return None


def _extract_pgn_branch(start_board, first_node):
    b = start_board.copy(stack=False)
    branch_fen = b.fen()
    ucis, sans, fens, legals, anns, clks = [], [], [branch_fen], [[m.uci() for m in b.legal_moves]], [], []
    children = {}
    cur = first_node
    while cur is not None:
        mv = cur.move
        if mv not in b.legal_moves:
            break
        uci = mv.uci()
        san = b.san(mv)
        b.push(mv)
        comment, clk = _parse_pgn_comment(cur.comment)
        nag = _pick_nag(cur.nags)
        ucis.append(uci)
        sans.append(san)
        fens.append(b.fen())
        legals.append([m.uci() for m in b.legal_moves])
        anns.append({"comment": comment, "nag": nag})
        clks.append(clk)
        ply_after = len(ucis)
        if len(cur.variations) > 1:
            sub_list = []
            for alt in cur.variations[1:]:
                ch = _extract_pgn_branch(b, alt)
                if ch["moves"]:
                    ch["branchPly"] = ply_after
                    sub_list.append(ch)
            if sub_list:
                children[str(ply_after)] = sub_list
        cur = cur.variations[0] if cur.variations else None
    return {
        "branchFen": branch_fen,
        "moves": ucis,
        "sans": sans,
        "fens": fens,
        "legals": legals,
        "ann": anns,
        "clocks": clks,
        "children": children,
    }


def _parse_pgn_payload(raw_pgn):
    if not isinstance(raw_pgn, str):
        raw_pgn = str(raw_pgn or "")
    if len(raw_pgn) > 500_000:
        raise ValueError("Ukuran PGN terlalu besar (maks 500 KB).")
    game = chess.pgn.read_game(io.StringIO(raw_pgn))
    if game is None:
        raise ValueError("PGN kosong atau tidak dikenali.")
    board = game.board()
    start = board.fen()
    h = game.headers
    keys = ("White", "Black", "WhiteElo", "BlackElo", "Site", "Event", "Date", "Result", "Termination", "ECO", "Opening", "ECOUrl", "TimeControl", "Link")
    headers_out = {k: h.get(k, "") for k in keys}

    vars_tree = {}
    if game.variations:
        main_data = _extract_pgn_branch(board, game.variations[0])
        moves = main_data["moves"]
        main_sans = main_data["sans"]
        main_fens = main_data["fens"]
        main_legals = main_data["legals"]
        main_ann = main_data["ann"]
        clocks = main_data["clocks"]
        vars_tree = main_data["children"]
        if len(game.variations) > 1:
            root_vars = []
            for alt in game.variations[1:]:
                ch = _extract_pgn_branch(board, alt)
                if ch["moves"]:
                    ch["branchPly"] = 0
                    root_vars.append(ch)
            if root_vars:
                vars_tree["0"] = root_vars
    else:
        moves, main_sans, main_fens, main_legals, main_ann, clocks = [], [], [start], [[m.uci() for m in board.legal_moves]], [], []

    if not moves and game.errors:
        raise ValueError("PGN tidak bisa dibaca: " + str(game.errors[0]))

    tc_base, tc_inc = _parse_tc_base_inc(h.get("TimeControl", ""))
    spent = []
    last_clk = {"w": tc_base if tc_base > 0 else None, "b": tc_base if tc_base > 0 else None}
    seen_clk = {"w": False, "b": False}
    start_w = board.turn == chess.WHITE
    for idx, clk in enumerate(clocks):
        side = "w" if ((idx % 2 == 0) == start_w) else "b"
        if clk is None:
            spent.append(None)
            continue
        prev = last_clk[side]
        if seen_clk[side] and prev is not None:
            sp = max(0.0, prev + tc_inc - clk)
        elif prev is not None and prev >= clk:
            sp = max(0.0, prev - clk)
        else:
            sp = None
        last_clk[side] = clk
        seen_clk[side] = True
        spent.append(round(sp, 1) if sp is not None else None)

    op = _opening_from_headers(h, start, moves)
    if op:
        if not headers_out.get("ECO"):
            headers_out["ECO"] = op["eco"]
        if not headers_out.get("Opening"):
            headers_out["Opening"] = op["name"]
    return dict(
        start=start,
        moves=moves,
        main_sans=main_sans,
        main_fens=main_fens,
        main_legals=main_legals,
        main_ann=main_ann,
        clocks=clocks,
        spent=spent,
        tc_info={"base": tc_base, "inc": tc_inc, "raw": h.get("TimeControl", "")},
        vars_tree=vars_tree,
        headers=headers_out,
        opening=op,
        pgn=raw_pgn,
    )


@app.post("/pgn_import")
def pgn_import():
    d = request.get_json(force=True)
    try:
        return jsonify(_parse_pgn_payload(d.get("pgn", "")))
    except Exception as e:
        return jsonify(error=err_text(e))


def _attach_pgn_branch(parent_node, board_at_start, moves, ann_list=None, clocks_list=None, children_map=None, review_obj=None, is_main=False):
    b = board_at_start.copy(stack=False)
    nodes_by_ply = [parent_node]
    boards_by_ply = [b.copy(stack=False)]
    for i, uci in enumerate(moves or []):
        try:
            mv = chess.Move.from_uci(uci)
            if mv not in b.legal_moves:
                break
        except Exception:
            break
        node = nodes_by_ply[-1].add_variation(mv)
        b.push(mv)
        boards_by_ply.append(b.copy(stack=False))
        nodes_by_ply.append(node)

        ann = (ann_list[i] if isinstance(ann_list, list) and i < len(ann_list) else (ann_list.get(str(i + 1)) if isinstance(ann_list, dict) else None)) or {}
        if ann.get("nag"):
            try:
                node.nags.add(int(ann["nag"]))
            except Exception:
                pass
        parts = []
        if clocks_list and i < len(clocks_list) and clocks_list[i] is not None:
            cstr = _fmt_pgn_clk(clocks_list[i])
            if cstr:
                parts.append(f"[%clk {cstr}]")
        if is_main and review_obj:
            mates = review_obj.get("mates") or []
            evals = review_obj.get("evals") or []
            if i + 1 < len(mates) and mates[i + 1] is not None:
                parts.append(f"[%eval #{mates[i + 1]}]")
            elif i + 1 < len(evals) and evals[i + 1] is not None:
                parts.append(f"[%eval {evals[i + 1] / 100:.2f}]")
        if ann.get("comment"):
            parts.append(str(ann["comment"]).strip())
        if parts:
            node.comment = " ".join(parts)

    if children_map:
        for ply_k, sub_list in sorted(children_map.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999):
            bp = int(ply_k) if str(ply_k).isdigit() else -1
            if 0 <= bp < len(nodes_by_ply):
                for sub in sub_list or []:
                    _attach_pgn_branch(
                        nodes_by_ply[bp],
                        boards_by_ply[bp],
                        sub.get("moves") or [],
                        sub.get("ann") or {},
                        sub.get("clocks"),
                        sub.get("children") or {},
                    )


@app.post("/pgn_export")
def pgn_export():
    d = request.get_json(force=True)
    try:
        board, start, ucis, sans, fens = replay(d.get("start"), d.get("moves", []))
        b0 = load_board(start)
        game = chess.pgn.Game()
        if b0.fen().split(" ")[:4] != chess.STARTING_FEN.split(" ")[:4]:
            game.setup(b0)
        h = game.headers
        h["Event"] = str(d.get("event") or "Patricia Chess Suite")
        h["Site"] = str(d.get("site") or "Lokal")
        h["Date"] = str(d.get("date") or datetime.date.today().strftime("%Y.%m.%d"))
        h["White"] = str(d.get("white") or "Putih")
        h["Black"] = str(d.get("black") or "Hitam")
        if d.get("whiteElo"):
            h["WhiteElo"] = str(d["whiteElo"])
        if d.get("blackElo"):
            h["BlackElo"] = str(d["blackElo"])
        op = game_opening(start, ucis)
        if op:
            h["ECO"] = op["eco"]
            h["Opening"] = op["name"]
        res = d.get("result")
        if res not in ("1-0", "0-1", "1/2-1/2"):
            res = board.result(claim_draw=True) if board.is_game_over(claim_draw=True) else "*"
        h["Result"] = res
        _attach_pgn_branch(
            game,
            b0,
            ucis,
            d.get("main_ann") or {},
            d.get("clocks"),
            d.get("vars_tree") or {},
            d.get("review"),
            is_main=True,
        )
        return jsonify(pgn=str(game))
    except Exception as e:
        return jsonify(error=err_text(e))


_SM_INTERVALS_SEC = (0, 86400, 3 * 86400, 7 * 86400, 14 * 86400, 30 * 86400)


def _pv_sans_to_ucis(fen, pv_str, best_uci=""):
    """Konversi PV SAN (mis. 'f4 Nxe3 fxe5') menjadi daftar UCI legal dari fen."""
    ucis = []
    try:
        b = load_board(fen)
        toks = [t.strip() for t in str(pv_str or "").split() if t.strip()]
        for t in toks[:8]:
            try:
                mv = b.parse_san(t)
                ucis.append(mv.uci())
                b.push(mv)
            except Exception:
                break
    except Exception:
        pass
    if not ucis and best_uci:
        ucis = [best_uci]
    return ucis


def _mistake_row_dict(r, now=None):
    now = int(now or time.time())
    box = max(0, min(5, int(r["box"] or 0)))
    try:
        exp = json.loads(r["explain_json"] or "{}")
        if not isinstance(exp, dict):
            exp = {}
    except Exception:
        exp = {}
    pv_str = r["pv"] or ""
    return {
        "id": int(r["id"]),
        "fen": r["fen"],
        "side": r["side"],
        "played_uci": r["played_uci"],
        "played_san": r["played_san"],
        "best_uci": r["best_uci"],
        "best_san": r["best_san"],
        "pv": pv_str,
        "pv_ucis": _pv_sans_to_ucis(r["fen"], pv_str, r["best_uci"]),
        "cls": r["cls"],
        "theme": r["theme"] or "tactic",
        "wp_loss": round(float(r["wp_loss"] or 0.0), 1),
        "cp_loss": int(r["cp_loss"] or 0),
        "explain": exp,
        "game_ref": r["game_ref"] or "",
        "white": r["white"] or "",
        "black": r["black"] or "",
        "source": r["source"] or "Lokal",
        "move_num": int(r["move_num"] or 1),
        "box": box,
        "due_at": int(r["due_at"] or now),
        "is_due": int(r["due_at"] or 0) <= now,
        "interval_days": _SM_INTERVALS_SEC[box] // 86400,
        "attempts": int(r["attempts"] or 0),
        "solved": int(r["solved"] or 0),
        "streak": int(r["streak"] or 0),
        "last_at": int(r["last_at"] or 0),
        "created_at": int(r["created_at"] or now),
    }


def _mistake_stats(conn, now=None):
    now = int(now or time.time())
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN due_at <= ? THEN 1 ELSE 0 END) AS due,
            SUM(CASE WHEN box >= 4 THEN 1 ELSE 0 END) AS mastered,
            SUM(CASE WHEN cls = 'blunder' THEN 1 ELSE 0 END) AS blunders,
            SUM(CASE WHEN cls = 'miss' THEN 1 ELSE 0 END) AS misses,
            SUM(CASE WHEN cls = 'mistake' THEN 1 ELSE 0 END) AS mistakes,
            COALESCE(SUM(attempts), 0) AS total_attempts,
            COALESCE(SUM(solved), 0) AS total_solved
        FROM mistakes
        """,
        (now,),
    ).fetchone()
    th_rows = conn.execute("SELECT theme, COUNT(*) AS cnt FROM mistakes GROUP BY theme").fetchall()
    by_theme = {(r["theme"] or "tactic"): int(r["cnt"] or 0) for r in th_rows}
    return {
        "total": int(row["total"] or 0),
        "due": int(row["due"] or 0),
        "mastered": int(row["mastered"] or 0),
        "by_cls": {
            "blunder": int(row["blunders"] or 0),
            "miss": int(row["misses"] or 0),
            "mistake": int(row["mistakes"] or 0),
        },
        "by_theme": by_theme,
        "total_attempts": int(row["total_attempts"] or 0),
        "total_solved": int(row["total_solved"] or 0),
    }


@app.post("/api/mistakes/save_review")
def api_mistakes_save_review():
    d = request.get_json(force=True) or {}
    try:
        _, start, ucis, _, _, _ = replay_with_warn(d.get("start"), d.get("moves", []))
        rev = d.get("review") or {}
        if not ucis or not rev:
            return jsonify(error="Data review tidak lengkap.")
        saved = _save_mistakes_from_review(start, ucis, rev, d.get("meta") or {})
        with _db() as conn:
            st = _mistake_stats(conn)
        return jsonify(saved=saved, stats=st)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.get("/api/mistakes/list")
def api_mistakes_list():
    try:
        flt = str(request.args.get("filter") or "due").strip().lower()
        theme = str(request.args.get("theme") or "").strip().lower()
        limit = max(1, min(200, int(request.args.get("limit") or 80)))
        now = int(time.time())
        where, params = [], []
        if flt == "due":
            where.append("due_at <= ?")
            params.append(now)
            order = "due_at ASC, box ASC, wp_loss DESC"
        elif flt in ("blunder", "miss", "mistake"):
            where.append("cls = ?")
            params.append(flt)
            order = "(CASE WHEN due_at <= ? THEN 0 ELSE 1 END) ASC, due_at ASC, wp_loss DESC"
            params.append(now)
        elif flt == "mastered":
            where.append("box >= 4")
            order = "box DESC, last_at DESC"
        else:
            order = "(CASE WHEN due_at <= ? THEN 0 ELSE 1 END) ASC, due_at ASC, wp_loss DESC"
            params.append(now)
        if theme:
            where.insert(0, "theme = ?")
            params.insert(0, theme)
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        with _db() as conn:
            rows = conn.execute(f"SELECT * FROM mistakes {wsql} ORDER BY {order} LIMIT ?", (*params, limit)).fetchall()
            st = _mistake_stats(conn, now)
        return jsonify(items=[_mistake_row_dict(r, now) for r in rows], stats=st, filter=flt)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/api/mistakes/grade")
def api_mistakes_grade():
    d = request.get_json(force=True) or {}
    try:
        mid = int(d.get("id") or 0)
        solved = bool(d.get("solved"))
        used_hint = bool(d.get("used_hint"))
        now = int(time.time())
        with _db() as conn:
            row = conn.execute("SELECT * FROM mistakes WHERE id = ?", (mid,)).fetchone()
            if row is None:
                return jsonify(error="Posisi latihan tidak ditemukan.")
            old_box = max(0, min(5, int(row["box"] or 0)))
            attempts = int(row["attempts"] or 0) + 1
            solved_cnt = int(row["solved"] or 0)
            streak = int(row["streak"] or 0)
            if solved:
                solved_cnt += 1
                new_box = max(1, old_box) if used_hint else min(5, old_box + 1)
                streak += 1
                due_at = now + _SM_INTERVALS_SEC[new_box]
            else:
                new_box = 0
                streak = 0
                due_at = now
            conn.execute(
                "UPDATE mistakes SET box=?, due_at=?, attempts=?, solved=?, streak=?, last_at=? WHERE id=?",
                (new_box, due_at, attempts, solved_cnt, streak, now, mid),
            )
            upd = conn.execute("SELECT * FROM mistakes WHERE id = ?", (mid,)).fetchone()
            st = _mistake_stats(conn, now)
        return jsonify(item=_mistake_row_dict(upd, now), stats=st)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/api/mistakes/check_move")
def api_mistakes_check_move():
    """Cek apakah langkah alternatif user juga memadai secara taktis vs langkah #1."""
    d = request.get_json(force=True) or {}
    try:
        fen = str(d.get("fen") or "").strip()
        uci = str(d.get("uci") or "").strip()
        best_uci = str(d.get("best_uci") or "").strip()
        b = load_board(fen)
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            return jsonify(ok=False, acceptable=False, error="Langkah ilegal.")
        if uci == best_uci:
            return jsonify(ok=True, exact=True, acceptable=True)

        def run(eng):
            lim = chess.engine.Limit(time=0.14, depth=10)
            mover = b.turn
            inf_b = eng.analyse(b, lim)
            sc_b = (inf_b[0] if isinstance(inf_b, list) else inf_b).get("score")
            cp_b = _pov_cp(sc_b, mover) if sc_b else 0
            mb = _score_mate(sc_b, mover)
            b2 = b.copy(stack=False)
            b2.push(mv)
            if b2.is_checkmate():
                return True, 0.0
            inf_a = eng.analyse(b2, lim)
            sc_a = (inf_a[0] if isinstance(inf_a, list) else inf_a).get("score")
            cp_a = _pov_cp(sc_a, mover) if sc_a else 0
            ma = _score_mate(sc_a, mover)
            if mb is not None and mb > 0 and (ma is None or ma <= 0):
                return False, 25.0
            wp_drop = max(0.0, _win_pct(cp_b) - _win_pct(cp_a))
            return (wp_drop <= 2.5 and (cp_b - cp_a) <= 25), round(wp_drop, 1)

        out = with_engine(run)
        if out is None:
            return jsonify(ok=True, exact=False, acceptable=False)
        acc, wp_drop = out
        return jsonify(ok=True, exact=False, acceptable=bool(acc), wp_drop=wp_drop)
    except Exception as e:
        return jsonify(ok=False, acceptable=False, error=err_text(e))


@app.post("/api/mistakes/delete")
def api_mistakes_delete():
    d = request.get_json(force=True) or {}
    try:
        with _db() as conn:
            if d.get("all"):
                conn.execute("DELETE FROM mistakes")
            else:
                conn.execute("DELETE FROM mistakes WHERE id = ?", (int(d.get("id") or 0),))
            st = _mistake_stats(conn)
        return jsonify(ok=True, stats=st)
    except Exception as e:
        return jsonify(error=err_text(e))


# ---------- 4b. Bank Puzzle Taktis, Rating Elo Puzzle, Puzzle Rush & Lichess Daily ----------
_PUZZLE_SEEDED = False

_PUZZLE_THEME_LABELS = {
    "mate1": "Mat 1 Langkah",
    "mate2": "Mat 2 Langkah",
    "mate3": "Mat 3+ Langkah",
    "sacrifice": "Pengorbanan !!",
    "fork": "Garpu",
    "pin": "Paku (Pin)",
    "skewer": "Tusuk Sate",
    "discovered": "Serangan Terbuka",
    "endgame": "Endgame & Promosi",
    "daily": "Puzzle Harian",
    "custom": "Custom",
    "tactic": "Taktik",
}

# 48 puzzle taktis terverifikasi dengan python-chess & engine Patricia (rating 750–1780, multi-langkah)
_BUILTIN_PUZZLES = (
    # --- MATE IN 1 ---
    ("pat-001", "Skakmat Baris Belakang", "6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1",
     "d1d8", 750, "mate1",
     "Raja hitam terkurung di belakang barisan pionnya sendiri.",
     "Rd8# memanfaatkan kelemahan baris belakang — pion f7, g7, h7 menghalangi Raja kabur."),
    ("pat-002", "Serangan f7 Klasik", "r1bqkbnr/pppp1ppp/2n5/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4",
     "h5f7", 780, "mate1",
     "Petak f7 hanya dijaga oleh Raja hitam — bidik bersama Gajah c4!",
     "Qxf7# (Scholar's Mate) langsung mematikan Raja hitam dengan dukungan Gajah c4."),
    ("pat-003", "Skakmat Kuda Tercekik", "6rk/6pp/7N/8/8/8/5PPP/6K1 w - - 0 1",
     "h6f7", 810, "mate1",
     "Raja hitam terjebak di sudut oleh bidaknya sendiri — Kuda bisa melompat!",
     "Nf7# (Smothered Mate) memberi skakmat karena Raja terkepung Benteng g8 dan pion."),
    ("pat-004", "Skakmat Arab di Sudut", "7k/2R5/5N2/8/8/8/6PP/6K1 w - - 0 1",
     "c7h7", 830, "mate1",
     "Kuda di f6 sudah mengunci g8 dan menjaga h7.",
     "Rh7# (Arabian Mate) — kerja sama klasik Benteng dan Kuda di sudut papan."),
    ("pat-005", "Tusukan Pion Damiano", "5rk1/5p1p/5PpQ/8/8/8/6PP/6K1 w - - 0 1",
     "h6g7", 820, "mate1",
     "Pion kuat di f6 menjadi pelindung Menteri tepat di depan Raja.",
     "Qg7# — dukungan pion f6 memotong jalur Raja dan melindungi Menteri."),
    ("pat-006", "Skakmat Hitam di f2", "rnb1k1nr/pppp1ppp/8/2b1p3/2B1P2q/3P4/PPP2PPP/RNBQK1NR b KQkq - 0 4",
     "h4f2", 840, "mate1",
     "Lihat diagonal a7-g1 yang dikuasai Gajah c5.",
     "Qxf2# — Menteri hitam yang didukung Gajah c5 langsung mematikan Raja putih."),
    ("pat-007", "Skakmat Epaulette", "3rkr2/8/8/5Q2/8/8/5PPP/6K1 w - - 0 1",
     "f5e6", 870, "mate1",
     "Dua Benteng hitam di samping Raja justru memblokir pelariannya.",
     "Qe6# (Epaulette Mate) — Benteng d8 dan f8 mengurung Raja dari kedua sisi."),
    ("pat-008", "Skakmat Boden Dua Gajah", "2kr4/p2p4/8/8/5B2/8/PPP2PPP/5BK1 w - - 0 1",
     "f1a6", 910, "mate1",
     "Gajah f4 sudah mengiris diagonal h2-b8; pakai Gajah satunya untuk menutup jebakan!",
     "Ba6# (Boden's Mate) — dua Gajah menyilang memotong semua petak kabur Raja hitam."),
    # --- MATE IN 2 ---
    ("pat-009", "Baterai Benteng Baris Belakang", "r5k1/5ppp/8/8/8/8/4RPPP/4R1K1 w - - 0 1",
     "e2e8 a8e8 e1e8", 960, "mate2",
     "Benteng hitam di a8 sendirian menjaga baris kedelapan — serbu dengan dua Benteng!",
     "1.Re8+! Rxe8 2.Rxe8# menembus penjagaan tunggal baris belakang."),
    ("pat-010", "Baterai Hitam Baris Pertama", "6k1/2r2ppp/8/8/8/8/2r2PPP/R5K1 b - - 0 1",
     "c2c1 a1c1 c7c1", 990, "mate2",
     "Serbu baris pertama putih dengan dua Benteng hitam!",
     "1...Rc1+! 2.Rxc1 Rxc1# memaksa skakmat baris pertama."),
    ("pat-011", "Tembakan Gajah & Menteri f7", "6k1/5p1p/5Qp1/8/8/1B6/5PPP/6K1 w - - 0 1",
     "f6f7 g8h8 f7f8", 1040, "mate2",
     "Pion f7 hanya dijaga Raja, dan Gajah b3 ikut mengincar diagonalnya!",
     "1.Qxf7+ Kh8 2.Qf8# — Gajah b3 dan Menteri menutup seluruh jalan kabur."),
    ("pat-012", "Baterai Diagonal Hitam di g2", "6k1/1b3ppp/8/6q1/8/5P1P/5P2/4R2K b - - 0 1",
     "b7f3 h1h2 g5g2", 1080, "mate2",
     "Gajah b7 bisa menghancurkan pion f3 dengan skak lalu Menteri menutup di g2!",
     "1...Bxf3+! 2.Kh2 Qg2# — sinergi Gajah diagonal panjang dan Menteri di lajur g."),
    ("pat-013", "Baterai Menteri & Benteng Baris 8", "3r2k1/5ppp/8/8/8/4Q3/5PPP/4R1K1 w - - 0 1",
     "e3e8 d8e8 e1e8", 1020, "mate2",
     "Benteng hitam d8 hanya mampu menjaga satu kali — pimpin serangan dengan Menteri!",
     "1.Qe8+! Rxe8 2.Rxe8# — baterai Menteri dan Benteng menembus baris belakang."),
    ("pat-014", "Gajah & Menteri Menjepit e8", "4r1k1/5ppp/8/8/2B5/5Q2/5PPP/6K1 w - - 0 1",
     "f3f7 g8h8 f7e8", 1100, "mate2",
     "Serang f7 sambil mengincar Benteng e8 yang tak terlindungi!",
     "1.Qxf7+! Kh8 2.Qxe8# merebut Benteng sekaligus menutup baris belakang."),
    ("pat-015", "Pion Penjepit Hitam di g3", "6k1/5pp1/7p/8/8/4q1p1/5P1P/6K1 b - - 0 1",
     "e3f2 g1h1 f2f1", 1060, "mate2",
     "Pion g3 sudah mengunci petak f2 dan h2 — hancurkan f2 lalu selesaikan di baris 1!",
     "1...Qxf2+! 2.Kh1 Qf1# — skakmat paksa dua langkah."),
    ("pat-016", "Paku Gajah + Benteng Baris 8", "6rk/5p1p/8/8/8/1B6/1P3PPP/3QR1K1 w - - 0 1",
     "d1d4 g8g7 e1e8", 1340, "mate2",
     "Raja hitam di h8 terpaku di diagonal a1-h8 — skak Menteri ke d4 memaksa Benteng memblokir!",
     "1.Qd4! Rg7 (terpaksa) 2.Re8# karena Benteng g7 terpaku oleh Menteri d4."),
    # --- PENGORBANAN BRILIAN / SACRIFICE ---
    ("pat-017", "Opera Mate (Morphy 1858)", "4kb1r/p2n1ppp/4q3/4p1B1/4P3/1Q6/PPP2PPP/2KR3R w k - 1 16",
     "b3b8 d7b8 d1d8", 1260, "sacrifice",
     "Korbankan Menteri untuk menarik Kuda penjaga dan membuka lajur d bagi Benteng!",
     "1.Qb8+!! Nxb8 2.Rd8# — pengorbanan Menteri legendaris Paul Morphy (Opera Game 1858)."),
    ("pat-018", "Pengorbanan Anastasia", "5r1k/4Nppp/8/7Q/8/3R4/5PPP/6K1 w - - 0 1",
     "h5h7 h8h7 d3h3", 1320, "sacrifice",
     "Kuda di e7 sudah mengunci g8 & g6 — korbankan Menteri di h7 untuk membuka lajur h!",
     "1.Qxh7+!! Kxh7 2.Rh3# (Anastasia's Mate) — Benteng menghantam lajur h tanpa ampun."),
    ("pat-019", "Pengorbanan Menteri Boden", "2kr4/pp1n4/2n5/8/5B2/2Q5/PPP2PPP/5BK1 w - - 0 1",
     "c3c6 b7c6 f1a6", 1380, "sacrifice",
     "Hancurkan Kuda c6 dengan pengorbanan Menteri agar pion b7 bergeser dari diagonal a6-c8!",
     "1.Qxc6+!! bxc6 2.Ba6# — pengorbanan Menteri legendaris pembuka Boden's Mate."),
    ("pat-020", "Pengorbanan Menteri Tercekik", "5r1k/6pp/2q4N/8/8/1Q6/5PPP/6K1 w - - 0 1",
     "b3g8 f8g8 h6f7", 1360, "sacrifice",
     "Hitam mengancam Qc1# — paksa Benteng hitam mencekik Rajanya dengan korbankan Menteri!",
     "1.Qg8+!! Rxg8 2.Nf7# — pengorbanan Menteri yang menciptakan skakmat tercekik."),
    ("pat-021", "Pengorbanan Menteri Hitam Tercekik", "6k1/5ppp/1q6/8/8/7n/6PP/5R1K b - - 0 1",
     "b6g1 f1g1 h3f2", 1400, "sacrifice",
     "Korbankan Menteri hitam di g1 agar Benteng putih mencekik Rajanya sendiri!",
     "1...Qg1+!! 2.Rxg1 Nf2# — Smothered Mate indah dari sisi Hitam."),
    ("pat-022", "Pengorbanan Benteng Damiano", "5rk1/5p2/5Pp1/q6R/8/4Q3/6P1/6K1 w - - 0 1",
     "h5h8 g8h8 e3h6 h8g8 h6g7", 1560, "sacrifice",
     "Hitam mengancam Qe1# — korbankan Benteng di h8 dengan skak agar Menteri menyusup ke h6!",
     "1.Rh8+!! Kxh8 2.Qh6+ Kg8 3.Qg7# — pengorbanan penghancuran khas Damiano."),
    ("pat-023", "Smothered Mate Penuh (Philidor)", "r4r1k/ppp3pp/8/4N3/8/1Q6/PPP2PPP/6K1 w - - 0 1",
     "e5f7 h8g8 f7h6 g8h8 b3g8 f8g8 h6f7", 1740, "sacrifice",
     "Rangkaian klasik Philidor: skak Kuda → skak ganda → korbankan Menteri di g8!",
     "1.Nf7+ Kg8 2.Nh6+ Kh8 3.Qg8+!! Rxg8 4.Nf7# — kombinasi Smothered Mate paling ikonik!"),
    ("pat-024", "Pengorbanan Menteri Reti (1910)", "rnb1kb1r/pp3ppp/2p5/4q3/4n3/3Q4/PPPB1PPP/2KR1BNR w kq - 0 9",
     "d3d8 e8d8 d2g5 d8c7 g5d8", 1640, "sacrifice",
     "Korbankan Menteri di d8 untuk memicu skak ganda Gajah + Benteng!",
     "1.Qd8+!! Kxd8 2.Bg5++ Kc7 3.Bd8# (atau 2...Ke8 3.Rd8#) — mahakarya Richard Reti 1910!"),
    ("pat-025", "Jebakan Legal (Korban Menteri)", "r2qkb1r/ppp2ppp/3p4/4p3/2B1P1b1/2N2N2/PPPP1PPP/R1BQK2R w KQkq - 0 6",
     "f3e5 g4d1 c4f7 e8e7 c3d5", 1680, "sacrifice",
     "Biarkan Menteri putih di d1 dimakan Gajah demi serangan mematikan ke f7 dan d5!",
     "1.Nxe5!! Bxd1 2.Bxf7+ Ke7 3.Nd5# (atau 1...dxe5 2.Qxg4) — Jebakan Legal (1750) yang abadi!"),
    ("pat-026", "Pengorbanan Benteng Umpan Garpu", "7k/5p1p/2q5/5N2/8/8/5P1P/5KR1 w - - 0 1",
     "g1g8 h8g8 f5e7 g8f8 e7c6", 1520, "sacrifice",
     "Korbankan Benteng di g8 agar Raja hitam tertarik masuk ke garpu Kuda!",
     "1.Rg8+!! Kxg8 2.Ne7+! Kf8 3.Nxc6 — pengorbanan umpan (decoy) yang merebut Menteri."),
    # --- MATE IN 3+ ---
    ("pat-027", "Anastasia 3 Langkah Penuh", "5rk1/5ppp/2N5/7Q/8/3R4/5PPP/6K1 w - - 0 1",
     "c6e7 g8h8 h5h7 h8h7 d3h3", 1540, "mate3",
     "Dorong Raja hitam ke sudut dengan Kuda terlebih dulu, lalu korbankan Menteri di h7!",
     "1.Ne7+ Kh8 2.Qxh7+!! Kxh7 3.Rh3# — rangkaian lengkap Anastasia's Mate dalam 3 langkah."),
    ("pat-028", "Bongkar Baris Belakang 3 Langkah", "r2r2k1/5ppp/8/8/8/8/4RPPP/3QR1K1 w - - 0 1",
     "d1d8 a8d8 e2e8 d8e8 e1e8", 1480, "mate3",
     "Baris ke-8 dijaga dua Benteng hitam, tapi kamu punya tiga perwira berat!",
     "1.Qxd8+! Rxd8 2.Re8+ Rxe8 3.Rxe8# — mendobrak dua penjaga baris belakang secara paksa."),
    ("pat-029", "Damiano 3 Langkah (Hitam)", "6k1/6p1/4q3/8/Q6r/5pP1/5P2/5RK1 b - - 0 1",
     "h4h1 g1h1 e6h3 h1g1 h3g2", 1620, "mate3",
     "Putih mengancam Qe8+ — korbankan Benteng hitam di h1 dengan skak agar Menteri ke h3!",
     "1...Rh1+!! 2.Kxh1 Qh3+ 3.Kg1 Qg2# — Damiano Mate tiga langkah dari sisi Hitam!"),
    ("pat-030", "Paku Lajur h & Baris Belakang", "5r1k/4N1pp/8/8/8/7Q/5PPP/6K1 w - - 0 1",
     "e7g6 h8g8 h3e6 f8f7 e6e8 f7f8 e8f8", 1590, "mate3",
     "Beri skak Kuda di g6 (pion h7 terpaku oleh Menteri h3!) lalu tekan baris belakang!",
     "1.Ng6+! Kg8 (hxg6 ilegal karena pin) 2.Qe6+ Rf7 3.Qe8+ Rf8 4.Qxf8# — pin mematikan!"),
    # --- FORK / GARPU ---
    ("pat-031", "Garpu Royal Kuda", "8/ppq1kppp/8/8/1N6/8/PPPQ1PPP/6K1 w - - 0 1",
     "b4d5 e7d6 d5c7", 940, "fork",
     "Cari petak aman tempat Kuda langsung menyerang Raja dan Menteri hitam sekaligus!",
     "1.Nd5+! menggarpu Raja e7 dan Menteri c7, lalu 2.Nxc7 merebut Menteri bersih."),
    ("pat-032", "Garpu Kuda Hitam di c2", "r3k3/ppp2ppp/8/8/3n4/8/PPP2PPP/R3K3 b Q - 0 1",
     "d4c2 e1d2 c2a1", 970, "fork",
     "Kuda hitam bisa melompat sambil menskak Raja dan membidik Benteng di sudut.",
     "1...Nc2+! menggarpu Raja e1 dan Benteng a1, merebut Benteng secara paksa."),
    ("pat-033", "Garpu Pion di Tengah", "4k3/pp3ppp/8/2n1b3/8/2PP3N/PP2BPPP/4K3 w - - 0 1",
     "d3d4 c5d7 d4e5", 950, "fork",
     "Dua perwira hitam berdiri sejajar di baris ke-5 — dorong pion untuk membelahnya!",
     "1.d4! (dijaga pion c3) langsung menggarpu Kuda c5 dan Gajah e5; satu perwira pasti jatuh."),
    ("pat-034", "Garpu Menteri Raja & Benteng", "6k1/5pp1/7p/1r6/8/8/5PPP/4Q1K1 w - - 0 1",
     "e1e8 g8h7 e8b5", 1040, "fork",
     "Benteng hitam di b5 tidak terjaga — beri skak di baris 8 sambil mengincarnya!",
     "1.Qe8+! Kh7 2.Qxb5 merebut Benteng hitam tanpa kompensasi."),
    ("pat-035", "Garpu Kuda di c7", "r3k3/ppq2ppp/8/3N4/8/8/PPPQ1PPP/6K1 w - - 0 1",
     "d5c7 e8f8 c7a8", 1090, "fork",
     "Kuda di d5 bisa menangkap pion c7 sambil menskak Raja dan membidik Benteng a8!",
     "1.Nxc7+! Kf8 2.Nxa8 merebut Benteng secara paksa."),
    # --- PIN / PAKU ---
    ("pat-036", "Paku Gajah ke Menteri", "6k1/6pp/4q3/8/8/8/P1B2PPP/6K1 w - - 0 1",
     "c2b3 e6b3 a2b3", 1050, "pin",
     "Diagonal a2-g8 terbuka — paku Menteri hitam langsung ke Rajanya!",
     "1.Bb3! (dijaga pion a2) memaku Menteri e6 secara absolut ke Raja g8."),
    ("pat-037", "Paku Hitam ke Menteri Putih", "6k1/1q3ppp/1p1b4/8/8/4Q3/5PPP/6K1 b - - 0 1",
     "d6c5 e3c5 b6c5", 1100, "pin",
     "Menteri putih dan Raja putih berada di diagonal a7-g1 yang sama!",
     "1...Bc5! (dijaga pion b6) memaku Menteri e3 ke Raja g1 dan merebut Menteri."),
    ("pat-038", "Paku Benteng ke Menteri di Lajur e", "4k3/5ppp/4q3/8/8/8/3B1PPP/R5K1 w - - 0 1",
     "a1e1 e6e1 d2e1", 1180, "pin",
     "Raja dan Menteri hitam berada di lajur e — paku dengan Benteng yang dijaga Gajah!",
     "1.Re1! (dijaga Gajah d2) memaku Menteri e6 secara absolut ke Raja e8."),
    ("pat-039", "Tumpuk Tekanan pada Kuda Terpaku", "3qk3/3n1ppp/8/8/2B5/1Q6/5PPP/3R2K1 w - - 0 1",
     "c4b5 d8e7 d1d7", 1260, "pin",
     "Kuda d7 sedang terpaku oleh Benteng d1 — tambah satu penyerang lagi!",
     "1.Bb5! menambah tekanan pada Kuda d7 yang tak bisa bergerak karena Menteri d8 di belakangnya."),
    # --- SKEWER / TUSUK SATE ---
    ("pat-040", "Tusuk Sate Gajah (Raja & Benteng)", "7r/8/5k2/8/8/8/5PPP/2B3K1 w - - 0 1",
     "c1b2 f6e6 b2h8", 1080, "skewer",
     "Raja dan Benteng hitam sejajar di diagonal panjang a1-h8 — tusuk dari b2!",
     "1.Bb2+! memaksa Raja hitam menyingkir, lalu 2.Bxh8 merebut Benteng bersih."),
    ("pat-041", "Tusuk Sate Benteng (Hitam)", "4r1k1/5ppp/8/8/8/8/r4PPP/3K3Q b - - 0 1",
     "a2a1 d1d2 a1h1", 1120, "skewer",
     "Raja dan Menteri putih berdiri di baris pertama yang sama — tusuk dari samping!",
     "1...Ra1+! memaksa Raja putih menghindar, lalu 2...Rxh1 merebut Menteri."),
    ("pat-042", "Tusuk Sate Menteri Baris 8", "3k2q1/8/8/8/8/8/1Q3PPP/6K1 w - - 0 1",
     "b2b8 d8d7 b8g8", 1160, "skewer",
     "Raja dan Menteri hitam sejajar di baris ke-8 — lakukan tusuk sate!",
     "1.Qb8+! memaksa Raja d8 bergeser, lalu 2.Qxg8 merebut Menteri hitam."),
    # --- DISCOVERED ATTACK ---
    ("pat-043", "Serangan Terbuka Gajah & Menteri", "4k3/5ppp/8/2q5/4B3/8/1Q3PPP/4R1K1 w - - 0 1",
     "e4c6 e8f8 e1e8", 1290, "discovered",
     "Geser Gajah e4 untuk membuka skak Benteng di lajur e — perhatikan petak c6!",
     "1.Bc6+! membuka skak Benteng yang memaksa Raja bergeser dan merebut Menteri atau skakmat!"),
    ("pat-044", "Serangan Terbuka Gajah & Benteng", "4k3/5ppp/r7/8/4B3/8/5PPP/4R1K1 w - - 0 1",
     "e4b7 e8f8 b7a6", 1340, "discovered",
     "Buka lajur e untuk skak Benteng sambil menyerang Benteng a6 dengan Gajah!",
     "1.Bb7+! memaksa Raja bergeser, lalu 2.Bxa6 merebut Benteng secara bersih."),
    ("pat-045", "Serangan Terbuka Kuda (Hitam)", "6k1/5ppp/8/4r3/4n3/8/3Q1PPP/4K3 b - - 0 1",
     "e4d2", 1240, "discovered",
     "Kuda e4 menghalangi Benteng e5 terhadap Raja e1 — melompatlah sambil merebut Menteri!",
     "1...Nxd2+! (skak terbuka dari Benteng e5) merebut Menteri putih secara paksa."),
    # --- ENDGAME & PROMOTION ---
    ("pat-046", "Terobosan Pion Klasik (3 vs 3)", "k7/5ppp/8/5PPP/8/8/8/K7 w - - 0 1",
     "g5g6 f7g6 h5h6 g7h6 f5f6", 1580, "endgame",
     "Korbankan pion tengah (g6!) untuk menerobos jadi Menteri secara paksa!",
     "1.g6!! fxg6 2.h6! gxh6 3.f6 (atau 1...hxg6 2.f6!) — terobosan pion klasik yang tak terhentikan!"),
    ("pat-047", "Promosi dengan Pengalihan Benteng", "3r2k1/1P6/8/8/8/8/5PPP/3R2K1 w - - 0 1",
     "d1d8 g8f7 b7b8q", 1180, "endgame",
     "Singkirkan Benteng penghalang di d8 terlebih dulu lalu promosikan pion b7!",
     "1.Rxd8+ Kf7 2.b8=Q merebut Benteng sekaligus mempromosikan Menteri."),
    ("pat-048", "Promosi Kuda Penyelamat (Underpromotion!)", "8/5P2/4q1k1/8/8/8/5PPP/6K1 w - - 0 1",
     "f7f8n g6f7 f8e6", 1780, "endgame",
     "Hati-hati! Promosi jadi Menteri akan langsung terkena skakmat Qe1# — pilih promosi lain!",
     "1.f8=N+!! (Underpromotion) menghindari Qe1# sekaligus menggarpu Raja g6 dan Menteri e6!"),
)


def _ensure_puzzles_seeded(conn):
    global _PUZZLE_SEEDED
    if not _PUZZLE_SEEDED:
        now = int(time.time())
        conn.executemany(
            """
            INSERT OR IGNORE INTO puzzles (id, title, fen, moves, setup_uci, rating, theme, hint, explanation, source, created_at)
            VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 'Patricia', ?)
            """,
            [(p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], now) for p in _BUILTIN_PUZZLES],
        )
        conn.execute(
            "INSERT OR IGNORE INTO puzzle_stats (id, rating, best_rating, rating_history) VALUES (1, 1200, 1200, '[1200]')"
        )
        _PUZZLE_SEEDED = True


def _puzzle_profile(conn):
    _ensure_puzzles_seeded(conn)
    row = conn.execute("SELECT * FROM puzzle_stats WHERE id = 1").fetchone()
    try:
        hist = json.loads(row["rating_history"] or "[1200]")
        if not isinstance(hist, list) or not hist:
            hist = [int(row["rating"] or 1200)]
    except Exception:
        hist = [int(row["rating"] or 1200)]
    counts_row = conn.execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN solved > 0 THEN 1 ELSE 0 END) AS unique_solved FROM puzzles"
    ).fetchone()
    th_rows = conn.execute("SELECT theme, COUNT(*) AS cnt FROM puzzles GROUP BY theme").fetchall()
    by_theme = {(r["theme"] or "tactic"): int(r["cnt"] or 0) for r in th_rows}
    return {
        "rating": int(row["rating"] or 1200),
        "best_rating": int(row["best_rating"] or 1200),
        "solved_total": int(row["solved_total"] or 0),
        "attempts_total": int(row["attempts_total"] or 0),
        "streak": int(row["streak"] or 0),
        "best_streak": int(row["best_streak"] or 0),
        "rush_timed_best": int(row["rush_timed_best"] or 0),
        "rush_surv_best": int(row["rush_surv_best"] or 0),
        "rating_history": [int(x) for x in hist[-30:]],
        "total_puzzles": int(counts_row["total"] or 0),
        "unique_solved": int(counts_row["unique_solved"] or 0),
        "by_theme": by_theme,
    }


def _puzzle_row_dict(r):
    fen = r["fen"]
    moves = [m.strip() for m in str(r["moves"] or "").split() if m.strip()]
    moves_san = []
    side = "w"
    try:
        b = load_board(fen)
        side = "w" if b.turn == chess.WHITE else "b"
        for u in moves:
            mv = chess.Move.from_uci(u)
            if mv in b.legal_moves:
                moves_san.append(b.san(mv))
                b.push(mv)
            else:
                moves_san.append(u)
    except Exception:
        moves_san = list(moves)
    theme = r["theme"] or "tactic"
    return {
        "id": r["id"],
        "title": r["title"],
        "fen": fen,
        "side": side,
        "moves": moves,
        "moves_san": moves_san,
        "steps": max(1, (len(moves) + 1) // 2),
        "setup_uci": r["setup_uci"] or "",
        "rating": int(r["rating"] or 1200),
        "theme": theme,
        "theme_label": _PUZZLE_THEME_LABELS.get(theme, theme.title()),
        "hint": r["hint"] or "",
        "explanation": r["explanation"] or "",
        "source": r["source"] or "Patricia",
        "attempts": int(r["attempts"] or 0),
        "solved": int(r["solved"] or 0),
        "last_at": int(r["last_at"] or 0),
    }


@app.get("/api/puzzles/list")
def api_puzzles_list():
    try:
        mode = str(request.args.get("mode") or "adaptive").strip().lower()
        theme = str(request.args.get("theme") or "all").strip().lower()
        diff = str(request.args.get("diff") or "all").strip().lower()
        limit = max(1, min(120, int(request.args.get("limit") or 60)))
        with _db() as conn:
            prof = _puzzle_profile(conn)
            where, params = [], []
            if theme == "mate":
                where.append("theme IN ('mate1','mate2','mate3')")
            elif theme and theme != "all":
                where.append("theme = ?")
                params.append(theme)
            if diff == "easy":
                where.append("rating < 1100")
            elif diff == "med":
                where.append("rating >= 1100 AND rating <= 1500")
            elif diff == "hard":
                where.append("rating > 1500")
            if mode == "unsolved":
                where.append("solved = 0")
            wsql = ("WHERE " + " AND ".join(where)) if where else ""
            rows = conn.execute(f"SELECT * FROM puzzles {wsql}", tuple(params)).fetchall()
        items = [_puzzle_row_dict(r) for r in rows]
        if mode == "rush":
            # Urutkan dari termudah ke tersulit dengan sedikit variasi acak di dalam tier 120 Elo
            items.sort(key=lambda it: (it["rating"] // 120, random.random()))
        elif mode == "adaptive":
            ur = prof["rating"]
            items.sort(key=lambda it: (0 if it["solved"] == 0 else 1, abs(it["rating"] - ur), it["last_at"]))
        elif mode == "unsolved":
            ur = prof["rating"]
            items.sort(key=lambda it: (abs(it["rating"] - ur), it["rating"]))
        else:
            items.sort(key=lambda it: (it["rating"], it["id"]))
        return jsonify(ok=True, items=items[:limit], profile=prof, mode=mode, theme=theme, diff=diff)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.post("/api/puzzles/check_move")
def api_puzzles_check_move():
    """Validasi langkah user di puzzle multi-langkah: cek exact, auto-terima skakmat langsung, atau cek alternatif kuat via engine."""
    d = request.get_json(force=True) or {}
    try:
        fen = str(d.get("fen") or "").strip()
        uci = str(d.get("uci") or "").strip()
        expected = str(d.get("expected_uci") or "").strip()
        remaining_plies = max(1, int(d.get("remaining_plies") or 1))
        b = load_board(fen)
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            return jsonify(ok=False, correct=False, error="Langkah ilegal.")
        san = b.san(mv)
        if uci == expected:
            return jsonify(ok=True, correct=True, exact=True, san=san)
        b2 = b.copy(stack=False)
        b2.push(mv)
        # Jika langkah user langsung SKAKMAT, selalu akui BENAR!
        if b2.is_checkmate():
            return jsonify(ok=True, correct=True, exact=False, alt_mate=True, san=san)

        def run(eng):
            lim = chess.engine.Limit(time=0.14, depth=10)
            mover = b.turn
            be = b.copy(stack=False)
            exp_mv = chess.Move.from_uci(expected) if expected else None
            if exp_mv and exp_mv in be.legal_moves:
                be.push(exp_mv)
                if be.is_checkmate():
                    return False, False, 40.0
                inf_e = eng.analyse(be, lim)
                sc_e = (inf_e[0] if isinstance(inf_e, list) else inf_e).get("score")
            else:
                inf_e = eng.analyse(b, lim)
                sc_e = (inf_e[0] if isinstance(inf_e, list) else inf_e).get("score")
            cp_e = _pov_cp(sc_e, mover) if sc_e else 0
            me = _score_mate(sc_e, mover)

            inf_a = eng.analyse(b2, lim)
            sc_a = (inf_a[0] if isinstance(inf_a, list) else inf_a).get("score")
            cp_a = _pov_cp(sc_a, mover) if sc_a else 0
            ma = _score_mate(sc_a, mover)

            # Alternatif sama-sama mate secepat atau lebih cepat
            if me is not None and me > 0:
                if ma is not None and ma > 0 and ma <= me:
                    return (remaining_plies == 1), True, 0.0
                return False, False, 25.0
            wp_drop = max(0.0, _win_pct(cp_e) - _win_pct(cp_a))
            good_alt = (wp_drop <= 2.2 and (cp_e - cp_a) <= 35 and cp_a >= 220)
            return False, good_alt, round(wp_drop, 1)

        out = with_engine(run)
        if out is None:
            return jsonify(ok=True, correct=False, try_again=False, san=san)
        accept_win, try_again, wp_drop = out
        return jsonify(ok=True, correct=bool(accept_win), exact=False, try_again=bool(try_again and not accept_win), wp_drop=wp_drop, san=san)
    except Exception as e:
        return jsonify(ok=False, correct=False, error=err_text(e))


@app.post("/api/puzzles/grade")
def api_puzzles_grade():
    d = request.get_json(force=True) or {}
    try:
        pid = str(d.get("id") or "").strip()
        solved = bool(d.get("solved"))
        used_hint = bool(d.get("used_hint"))
        mode = str(d.get("mode") or "normal").strip().lower()
        now = int(time.time())
        with _db() as conn:
            _ensure_puzzles_seeded(conn)
            p_row = conn.execute("SELECT * FROM puzzles WHERE id = ?", (pid,)).fetchone()
            if p_row is None:
                return jsonify(ok=False, error="Puzzle tidak ditemukan.")
            st_row = conn.execute("SELECT * FROM puzzle_stats WHERE id = 1").fetchone()
            cur_r = int(st_row["rating"] or 1200)
            best_r = int(st_row["best_rating"] or 1200)
            solved_tot = int(st_row["solved_total"] or 0)
            att_tot = int(st_row["attempts_total"] or 0) + 1
            streak = int(st_row["streak"] or 0)
            best_streak = int(st_row["best_streak"] or 0)
            try:
                hist = json.loads(st_row["rating_history"] or "[1200]")
                if not isinstance(hist, list):
                    hist = [cur_r]
            except Exception:
                hist = [cur_r]

            p_rat = int(p_row["rating"] or 1200)
            p_att = int(p_row["attempts"] or 0) + 1
            p_sol = int(p_row["solved"] or 0) + (1 if solved else 0)
            conn.execute("UPDATE puzzles SET attempts=?, solved=?, last_at=? WHERE id=?", (p_att, p_sol, now, pid))

            delta = 0
            if mode != "rush":
                expected_s = 1.0 / (1.0 + 10.0 ** ((p_rat - cur_r) / 400.0))
                k_fac = 28.0
                if solved:
                    solved_tot += 1
                    streak += 1
                    best_streak = max(best_streak, streak)
                    raw_d = int(round(k_fac * (1.0 - expected_s)))
                    delta = min(4, max(0, raw_d // 3)) if used_hint else max(6, raw_d)
                else:
                    streak = 0
                    delta = -max(6, int(round(k_fac * expected_s)))
                new_r = max(400, min(3000, cur_r + delta))
                best_r = max(best_r, new_r)
                hist.append(new_r)
                hist = hist[-30:]
            else:
                new_r = cur_r
                if solved:
                    solved_tot += 1

            conn.execute(
                """
                UPDATE puzzle_stats
                SET rating=?, best_rating=?, solved_total=?, attempts_total=?, streak=?, best_streak=?, rating_history=?
                WHERE id = 1
                """,
                (new_r, best_r, solved_tot, att_tot, streak, best_streak, json.dumps(hist)),
            )
            upd = conn.execute("SELECT * FROM puzzles WHERE id = ?", (pid,)).fetchone()
            prof = _puzzle_profile(conn)
        return jsonify(ok=True, item=_puzzle_row_dict(upd), profile=prof, delta=delta)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.post("/api/puzzles/rush_finish")
def api_puzzles_rush_finish():
    d = request.get_json(force=True) or {}
    try:
        submode = str(d.get("submode") or "timed").strip().lower()
        score = max(0, int(d.get("score") or 0))
        with _db() as conn:
            _ensure_puzzles_seeded(conn)
            row = conn.execute("SELECT rush_timed_best, rush_surv_best FROM puzzle_stats WHERE id = 1").fetchone()
            is_record = False
            if submode == "survival":
                if score > int(row["rush_surv_best"] or 0):
                    conn.execute("UPDATE puzzle_stats SET rush_surv_best = ? WHERE id = 1", (score,))
                    is_record = True
            else:
                if score > int(row["rush_timed_best"] or 0):
                    conn.execute("UPDATE puzzle_stats SET rush_timed_best = ? WHERE id = 1", (score,))
                    is_record = True
            prof = _puzzle_profile(conn)
        return jsonify(ok=True, is_record=is_record, profile=prof)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.post("/api/puzzles/daily")
def api_puzzles_daily():
    """Ambil Puzzle Harian dari Lichess API publik dan simpan ke SQLite untuk latihan offline."""
    try:
        raw = _http_get("https://lichess.org/api/puzzle/daily", accept="application/json", timeout=10)
        data = json.loads(raw)
        pz = data.get("puzzle") or {}
        gm = data.get("game") or {}
        pgn_str = gm.get("pgn") or ""
        sol = pz.get("solution") or []
        init_ply = int(pz.get("initialPly") or 0)
        if not pgn_str or not sol:
            return jsonify(ok=False, error="Data Puzzle Harian Lichess tidak lengkap.")

        b = chess.Board()
        setup_uci = ""
        toks = [t.strip() for t in pgn_str.split() if t.strip() and not t.strip().endswith(".")]
        for idx, tok in enumerate(toks):
            mv = b.parse_san(tok)
            b.push(mv)
            if idx == init_ply:
                setup_uci = mv.uci()
                break
        fen = b.fen()
        # Pastikan semua langkah solusi legal
        valid_sol = []
        bt = b.copy(stack=False)
        for u in sol:
            mv = chess.Move.from_uci(u)
            if mv in bt.legal_moves:
                valid_sol.append(u)
                bt.push(mv)
            else:
                break
        if not valid_sol:
            return jsonify(ok=False, error="Solusi Puzzle Harian tidak valid.")
        if len(valid_sol) % 2 == 0:
            valid_sol = valid_sol[:-1]

        pid = "lichess-" + str(pz.get("id") or datetime.date.today().strftime("%Y%m%d"))
        rating = int(pz.get("rating") or 1500)
        themes_raw = pz.get("themes") or []
        theme_hint = ", ".join(themes_raw[:4]) if themes_raw else "kombinasi taktis"
        today_lbl = datetime.date.today().strftime("%d/%m/%Y")
        title = f"Puzzle Harian Lichess ({today_lbl})"
        hint = f"Tema taktis Lichess: {theme_hint}. Cari urutan langkah paksa paling tajam!"
        exp = f"Puzzle Harian Lichess (Rating {rating}, tema: {theme_hint})."
        now = int(time.time())
        with _db() as conn:
            _ensure_puzzles_seeded(conn)
            conn.execute(
                """
                INSERT INTO puzzles (id, title, fen, moves, setup_uci, rating, theme, hint, explanation, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'daily', ?, ?, 'Lichess Daily', ?)
                ON CONFLICT(id) DO UPDATE SET
                    fen=excluded.fen, moves=excluded.moves, setup_uci=excluded.setup_uci,
                    rating=excluded.rating, hint=excluded.hint, explanation=excluded.explanation
                """,
                (pid, title, fen, " ".join(valid_sol), setup_uci, rating, hint, exp, now),
            )
            row = conn.execute("SELECT * FROM puzzles WHERE id = ?", (pid,)).fetchone()
            prof = _puzzle_profile(conn)
        return jsonify(ok=True, item=_puzzle_row_dict(row), profile=prof)
    except Exception as e:
        return jsonify(ok=False, error=f"Gagal memuat Puzzle Harian Lichess: {err_text(e)}")


@app.post("/api/puzzles/save_custom")
def api_puzzles_save_custom():
    """Simpan posisi FEN (dari Analisa / Screenshot / manual) menjadi Puzzle Custom. Solusi otomatis dihitung Patricia bila kosong."""
    d = request.get_json(force=True) or {}
    try:
        fen = str(d.get("fen") or "").strip()
        title = str(d.get("title") or "").strip()[:90]
        theme = str(d.get("theme") or "custom").strip().lower()
        if theme not in _PUZZLE_THEME_LABELS:
            theme = "custom"
        rating = max(600, min(2600, int(d.get("rating") or 1400)))
        hint = str(d.get("hint") or "").strip()[:220]
        raw_moves = str(d.get("moves") or "").strip()
        b = load_board(fen)
        if not b.is_valid() or b.is_game_over():
            return jsonify(ok=False, error="Posisi FEN tidak valid atau permainan sudah selesai.")

        sol_ucis = []
        if raw_moves:
            bt = b.copy(stack=False)
            for tok in raw_moves.split():
                try:
                    mv = chess.Move.from_uci(tok) if len(tok) in (4, 5) and tok[0] in "abcdefgh" else bt.parse_san(tok)
                    if mv not in bt.legal_moves:
                        mv = bt.parse_san(tok)
                except Exception:
                    return jsonify(ok=False, error=f"Langkah solusi tidak valid: {tok}")
                sol_ucis.append(mv.uci())
                bt.push(mv)
        else:
            # Hitung otomatis jalur terbaik multi-langkah (3 ply forcing) dengan Patricia Engine
            def run(eng):
                lim = chess.engine.Limit(time=0.45, depth=12)
                inf = eng.analyse(b, lim)
                top = inf[0] if isinstance(inf, list) else inf
                pv = top.get("pv") or []
                return [m.uci() for m in pv[:5]], top.get("score")

            res_eng = with_engine(run)
            if not res_eng or not res_eng[0]:
                return jsonify(ok=False, error="Engine tidak menemukan solusi untuk posisi ini.")
            pv_u, sc_obj = res_eng
            # Ambil 1, 3, atau 5 ply ganjil
            bt = b.copy(stack=False)
            for u in pv_u:
                mv = chess.Move.from_uci(u)
                if mv not in bt.legal_moves:
                    break
                sol_ucis.append(u)
                bt.push(mv)
                if bt.is_checkmate():
                    break
            if len(sol_ucis) > 3:
                sol_ucis = sol_ucis[:3]
            if len(sol_ucis) % 2 == 0:
                sol_ucis = sol_ucis[:-1]
            if sc_obj:
                m_val = _score_mate(sc_obj, b.turn)
                if m_val is not None and m_val > 0 and theme == "custom":
                    theme = "mate1" if m_val == 1 else ("mate2" if m_val == 2 else "mate3")

        if not sol_ucis:
            return jsonify(ok=False, error="Solusi puzzle kosong.")
        if len(sol_ucis) % 2 == 0:
            sol_ucis = sol_ucis[:-1]

        b_first = b.copy(stack=False)
        first_san = b_first.san(chess.Move.from_uci(sol_ucis[0]))
        if not title:
            side_txt = "Putih" if b.turn == chess.WHITE else "Hitam"
            title = f"Puzzle Custom ({side_txt} Jalan)"
        if not hint:
            hint = f"Cari langkah paling tajam untuk {'Putih' if b.turn == chess.WHITE else 'Hitam'} di posisi ini."
        exp = f"Langkah kunci adalah {first_san} (dihitung dengan engine {_active_engine_short()})."
        now = int(time.time())
        pid = f"custom-{now}-{random.randint(100, 999)}"
        with _db() as conn:
            _ensure_puzzles_seeded(conn)
            conn.execute(
                """
                INSERT INTO puzzles (id, title, fen, moves, setup_uci, rating, theme, hint, explanation, source, created_at)
                VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 'Custom', ?)
                """,
                (pid, title, b.fen(), " ".join(sol_ucis), rating, theme, hint, exp, now),
            )
            row = conn.execute("SELECT * FROM puzzles WHERE id = ?", (pid,)).fetchone()
            prof = _puzzle_profile(conn)
        return jsonify(ok=True, item=_puzzle_row_dict(row), profile=prof)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.post("/api/puzzles/delete")
def api_puzzles_delete():
    d = request.get_json(force=True) or {}
    try:
        pid = str(d.get("id") or "").strip()
        if not pid.startswith(("custom-", "lichess-")):
            return jsonify(ok=False, error="Hanya puzzle custom atau harian yang dapat dihapus.")
        with _db() as conn:
            conn.execute("DELETE FROM puzzles WHERE id = ?", (pid,))
            prof = _puzzle_profile(conn)
        return jsonify(ok=True, profile=prof)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


def _norm_time_class(tc_raw):
    t = str(tc_raw or "").strip().lower()
    if t in ("bullet", "ultrabullet", "ultra_bullet"):
        return "bullet"
    if t == "blitz":
        return "blitz"
    if t == "rapid":
        return "rapid"
    if t == "classical":
        return "classical"
    if t in ("daily", "correspondence"):
        return "daily"
    return "other"


def _safe_int(v):
    try:
        if v is None or v == "":
            return None
        return int(float(v))
    except Exception:
        return None


def _hydrate_personal_games_from_db(limit=120):
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT pgn, winner FROM monitor_games WHERE pgn != '' ORDER BY played_ts DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        if rows:
            _cache_personal_games([{"pgn": r["pgn"], "winner": r["winner"]} for r in rows])
    except Exception as e:
        print(f"[db] hydrate personal games error: {e}")


def _upsert_monitor_games(origin, uname, display_name, profile_obj, parsed_games):
    uname_l = uname.lower()
    acc_key = f"{origin}:{uname_l}"
    now = int(time.time())
    rows = []
    for pg in parsed_games:
        us = pg.get("user_side")
        if us not in ("w", "b"):
            us = "w" if str(pg.get("white") or "").lower() == uname_l else ("b" if str(pg.get("black") or "").lower() == uname_l else "w")
        wr = _safe_int(pg.get("white_rating"))
        br = _safe_int(pg.get("black_rating"))
        u_rat = wr if us == "w" else br
        o_rat = br if us == "w" else wr
        op = pg.get("opening") or {}
        eco = str(op.get("eco") or "")
        op_name = str(op.get("name") or "")
        raw_id = str(pg.get("id") or f"{pg.get('end_time', 0)}_{pg.get('white','')}_{pg.get('black','')}")
        gid = f"{'cc' if origin == 'chesscom' else 'li'}:{raw_id}"
        rows.append((
            gid, acc_key, origin, uname_l,
            str(pg.get("white") or "Putih"), str(pg.get("black") or "Hitam"),
            wr, br, us, u_rat, o_rat,
            str(pg.get("result") or "*"), str(pg.get("winner") or "draw"), str(pg.get("user_outcome") or "draw"),
            _norm_time_class(pg.get("time_class")), str(pg.get("tc") or "-"),
            eco, op_name, int(pg.get("moves_count") or 0), int(pg.get("end_time") or 0),
            str(pg.get("url") or ""), str(pg.get("pgn") or ""),
        ))

    with _db() as conn:
        if rows:
            conn.executemany(
                """
                INSERT INTO monitor_games (
                    game_id, account_key, origin, username, white, black,
                    white_rating, black_rating, user_side, user_rating, opp_rating,
                    result, winner, user_outcome, time_class, tc,
                    eco, opening_name, moves_count, played_ts, url, pgn
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(game_id) DO UPDATE SET
                    white_rating=COALESCE(excluded.white_rating, monitor_games.white_rating),
                    black_rating=COALESCE(excluded.black_rating, monitor_games.black_rating),
                    user_rating=COALESCE(excluded.user_rating, monitor_games.user_rating),
                    opp_rating=COALESCE(excluded.opp_rating, monitor_games.opp_rating),
                    eco=COALESCE(NULLIF(excluded.eco,''), monitor_games.eco),
                    opening_name=COALESCE(NULLIF(excluded.opening_name,''), monitor_games.opening_name),
                    played_ts=MAX(excluded.played_ts, monitor_games.played_ts),
                    pgn=COALESCE(NULLIF(excluded.pgn,''), monitor_games.pgn)
                """,
                rows,
            )
        cnt_row = conn.execute("SELECT COUNT(*) AS c FROM monitor_games WHERE account_key = ?", (acc_key,)).fetchone()
        total_cnt = int(cnt_row["c"] or 0)
        conn.execute(
            """
            INSERT INTO monitor_accounts (account_key, origin, username, display_name, profile_json, last_synced, games_count)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(account_key) DO UPDATE SET
                display_name=COALESCE(NULLIF(excluded.display_name,''), monitor_accounts.display_name),
                profile_json=excluded.profile_json,
                last_synced=excluded.last_synced,
                games_count=excluded.games_count
            """,
            (acc_key, origin, uname_l, display_name or uname, json.dumps(profile_obj, ensure_ascii=False), now, total_cnt),
        )
    _hydrate_personal_games_from_db()
    return acc_key, len(rows), total_cnt


@app.post("/api/monitor/sync")
def api_monitor_sync():
    """Sinkronkan akun Chess.com atau Lichess beserta game terbaru ke SQLite lokal."""
    d = request.get_json(force=True) or {}
    origin = str(d.get("origin") or "chesscom").strip().lower()
    raw_q = str(d.get("query") or "").strip()
    if not raw_q:
        return jsonify(error="Masukkan username terlebih dahulu.")
    try:
        months = max(1, min(12, int(d.get("months") or 3)))
        max_games = max(20, min(300, int(d.get("max_games") or 150)))
        if origin == "chesscom":
            m_mem = re.search(r"chess\.com/(?:[a-z]{2}/)?member/([^/?#]+)", raw_q, re.I)
            uname = (m_mem.group(1) if m_mem else raw_q).strip().strip("@")
            uname_l = uname.lower()
            if not re.match(r"^[a-z0-9_-]{2,40}$", uname_l):
                return jsonify(error="Username Chess.com tidak valid.")
            prof = {}
            display_name = uname
            try:
                pjson = json.loads(_http_get(f"https://api.chess.com/pub/player/{uname_l}"))
                display_name = str(pjson.get("username") or uname)
                prof["title"] = str(pjson.get("title") or "")
                prof["url"] = str(pjson.get("url") or f"https://www.chess.com/member/{uname_l}")
                prof["country"] = str(pjson.get("country") or "").rstrip("/").split("/")[-1]
            except Exception:
                prof["url"] = f"https://www.chess.com/member/{uname_l}"
            try:
                stj = json.loads(_http_get(f"https://api.chess.com/pub/player/{uname_l}/stats"))
                ratings = {}
                for k_api, k_tc in (("chess_bullet", "bullet"), ("chess_blitz", "blitz"), ("chess_rapid", "rapid"), ("chess_daily", "daily")):
                    rval = ((stj.get(k_api) or {}).get("last") or {}).get("rating")
                    if rval:
                        ratings[k_tc] = int(rval)
                if ratings:
                    prof["ratings"] = ratings
            except Exception:
                pass
            arch_data = json.loads(_http_get(f"https://api.chess.com/pub/player/{uname_l}/games/archives"))
            raw_archives = arch_data.get("archives") or []
            parsed = []
            for au in reversed(raw_archives[-months:]):
                if not isinstance(au, str) or not au.startswith("https://api.chess.com/pub/player/"):
                    continue
                try:
                    ag = json.loads(_http_get(au)).get("games", [])
                    for g in reversed(ag):
                        pg = _parse_chesscom_game(g, uname_l)
                        if pg:
                            parsed.append(pg)
                        if len(parsed) >= 320:
                            break
                except Exception:
                    continue
                if len(parsed) >= 320:
                    break
            acc_key, synced_now, total_cnt = _upsert_monitor_games("chesscom", uname_l, display_name, prof, parsed)
            return jsonify(ok=True, account_key=acc_key, origin="chesscom", username=display_name, synced_now=synced_now, total_stored=total_cnt)

        if origin == "lichess":
            m_um = re.search(r"lichess\.org/@/([^/?#]+)", raw_q)
            uname = (m_um.group(1) if m_um else raw_q).strip().strip("@")
            if not re.match(r"^[A-Za-z0-9_-]{2,40}$", uname):
                return jsonify(error="Username Lichess tidak valid.")
            prof = {"url": f"https://lichess.org/@/{uname}"}
            display_name = uname
            try:
                ujson = json.loads(_http_get(f"https://lichess.org/api/user/{uname}"))
                display_name = str(ujson.get("username") or uname)
                prof["title"] = str(ujson.get("title") or "")
                perfs = ujson.get("perfs") or {}
                ratings = {}
                for k_tc in ("bullet", "blitz", "rapid", "classical"):
                    rv = (perfs.get(k_tc) or {}).get("rating")
                    if rv:
                        ratings[k_tc] = int(rv)
                if ratings:
                    prof["ratings"] = ratings
            except Exception:
                pass
            txt = _http_get(
                f"https://lichess.org/api/games/user/{uname}?max={max_games}&pgnInJson=true",
                accept="application/x-ndjson",
                timeout=18,
            )
            parsed = []
            for line in txt.splitlines():
                if not line.strip():
                    continue
                try:
                    pg = _parse_lichess_game(json.loads(line), uname.lower())
                    if pg:
                        parsed.append(pg)
                except Exception:
                    continue
            acc_key, synced_now, total_cnt = _upsert_monitor_games("lichess", uname.lower(), display_name, prof, parsed)
            return jsonify(ok=True, account_key=acc_key, origin="lichess", username=display_name, synced_now=synced_now, total_stored=total_cnt)

        return jsonify(error="Sumber tidak dikenali (pilih Chess.com atau Lichess).")
    except Exception as e:
        return jsonify(error=err_text(e))


def _monitor_accounts_list(conn):
    rows = conn.execute("SELECT * FROM monitor_accounts ORDER BY last_synced DESC, account_key ASC").fetchall()
    out = []
    for r in rows:
        try:
            prof = json.loads(r["profile_json"] or "{}")
            if not isinstance(prof, dict):
                prof = {}
        except Exception:
            prof = {}
        out.append({
            "account_key": r["account_key"],
            "origin": r["origin"],
            "username": r["username"],
            "display_name": r["display_name"] or r["username"],
            "profile": prof,
            "last_synced": int(r["last_synced"] or 0),
            "games_count": int(r["games_count"] or 0),
        })
    return out


@app.get("/api/monitor/accounts")
def api_monitor_accounts():
    try:
        with _db() as conn:
            accs = _monitor_accounts_list(conn)
            mst = _mistake_stats(conn)
            tot_row = conn.execute("SELECT COUNT(*) AS c FROM monitor_games").fetchone()
        return jsonify(accounts=accs, total_games=int(tot_row["c"] or 0), mistakes_due=mst["due"], mistakes_total=mst["total"])
    except Exception as e:
        return jsonify(error=err_text(e))


@app.post("/api/monitor/account/delete")
def api_monitor_account_delete():
    d = request.get_json(force=True) or {}
    key = str(d.get("account_key") or "").strip()
    if not key:
        return jsonify(error="account_key wajib diisi.")
    try:
        with _db() as conn:
            conn.execute("DELETE FROM monitor_games WHERE account_key = ?", (key,))
            conn.execute("DELETE FROM monitor_accounts WHERE account_key = ?", (key,))
            accs = _monitor_accounts_list(conn)
        _hydrate_personal_games_from_db()
        return jsonify(ok=True, accounts=accs)
    except Exception as e:
        return jsonify(error=err_text(e))


def _agg_pct(wins, draws, losses):
    tot = wins + draws + losses
    if tot <= 0:
        return 0.0, 0.0, 0.0
    wp = round(wins * 100.0 / tot, 1)
    dp = round(draws * 100.0 / tot, 1)
    lp = round(max(0.0, 100.0 - wp - dp), 1)
    return wp, dp, lp


@app.get("/api/monitor/stats")
def api_monitor_stats():
    """Hitung statistik gaya ChessMonitor dari database SQLite lokal dengan filter akun/TC/warna/periode."""
    try:
        account = str(request.args.get("account") or "all").strip()
        tc_flt = str(request.args.get("tc") or "all").strip().lower()
        color_flt = str(request.args.get("color") or "all").strip().lower()
        period = str(request.args.get("period") or "all").strip().lower()

        now = int(time.time())
        period_secs = {"7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "365d": 365 * 86400}.get(period)
        where_base, params_base = [], []
        if account and account != "all":
            where_base.append("account_key = ?")
            params_base.append(account)
        if color_flt in ("w", "b"):
            where_base.append("user_side = ?")
            params_base.append(color_flt)
        if period_secs:
            where_base.append("played_ts >= ?")
            params_base.append(now - period_secs)

        wsql = ("WHERE " + " AND ".join(where_base)) if where_base else ""
        cols = (
            "game_id, account_key, origin, username, white, black, white_rating, black_rating, "
            "user_side, user_rating, opp_rating, result, winner, user_outcome, time_class, tc, "
            "eco, opening_name, moves_count, played_ts, url"
        )
        with _db() as conn:
            accs = _monitor_accounts_list(conn)
            mst = _mistake_stats(conn, now)
            all_rows = conn.execute(f"SELECT {cols} FROM monitor_games {wsql} ORDER BY played_ts DESC", params_base).fetchall()

        # Rekap per time_class sebelum filter TC agar tabel kontrol waktu tetap lengkap sebagai pemilih
        tc_order = ("bullet", "blitz", "rapid", "classical", "daily", "other")
        tc_buckets = {}
        for r in all_rows:
            tc_k = r["time_class"] or "other"
            bkt = tc_buckets.setdefault(tc_k, {
                "time_class": tc_k, "games": 0, "wins": 0, "draws": 0, "losses": 0,
                "latest_rating": None, "peak_rating": None, "latest_ts": -1,
            })
            bkt["games"] += 1
            uo = r["user_outcome"]
            if uo == "win":
                bkt["wins"] += 1
            elif uo == "loss":
                bkt["losses"] += 1
            else:
                bkt["draws"] += 1
            ur = r["user_rating"]
            ts = int(r["played_ts"] or 0)
            if ur is not None:
                if bkt["peak_rating"] is None or ur > bkt["peak_rating"]:
                    bkt["peak_rating"] = ur
                if bkt["latest_rating"] is None or ts >= bkt["latest_ts"]:
                    bkt["latest_rating"] = ur
                    bkt["latest_ts"] = ts

        tc_list = []
        for k in tc_order:
            if k not in tc_buckets:
                continue
            bkt = tc_buckets[k]
            wp, dp, lp = _agg_pct(bkt["wins"], bkt["draws"], bkt["losses"])
            bkt["win_pct"], bkt["draw_pct"], bkt["loss_pct"] = wp, dp, lp
            tc_list.append(bkt)

        rows = [r for r in all_rows if (tc_flt == "all" or (r["time_class"] or "other") == tc_flt)]

        wins = draws = losses = 0
        moves_sum = moves_cnt = 0
        op_side = {"w": {}, "b": {}}
        opps = {}
        wd_buckets = [{"day": i, "label": lbl, "games": 0, "wins": 0, "draws": 0, "losses": 0}
                      for i, lbl in enumerate(("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"))]
        hr_buckets = [{"hour": h, "games": 0, "wins": 0, "draws": 0, "losses": 0} for h in range(24)]
        series_raw = {}
        latest_ts = 0

        for r in rows:
            uo = r["user_outcome"]
            if uo == "win":
                wins += 1
            elif uo == "loss":
                losses += 1
            else:
                draws += 1
            mc = int(r["moves_count"] or 0)
            if mc > 0:
                moves_sum += mc
                moves_cnt += 1
            ts = int(r["played_ts"] or 0)
            if ts > latest_ts:
                latest_ts = ts

            side = r["user_side"] if r["user_side"] in ("w", "b") else "w"
            oname = (r["opening_name"] or "").strip() or "Pembukaan Lainnya"
            oeco = (r["eco"] or "").strip() or "-"
            okey = (oeco, oname)
            ob = op_side[side].setdefault(okey, {"eco": oeco, "name": oname, "side": side, "games": 0, "wins": 0, "draws": 0, "losses": 0, "moves_sum": 0})
            ob["games"] += 1
            ob["moves_sum"] += mc
            if uo == "win":
                ob["wins"] += 1
            elif uo == "loss":
                ob["losses"] += 1
            else:
                ob["draws"] += 1

            opp_name = (r["black"] if side == "w" else r["white"]) or "Lawan"
            opp_rat = r["opp_rating"]
            oppb = opps.setdefault(opp_name.lower(), {"name": opp_name, "games": 0, "wins": 0, "draws": 0, "losses": 0, "last_ts": 0, "rat_sum": 0, "rat_cnt": 0})
            oppb["games"] += 1
            if ts > oppb["last_ts"]:
                oppb["last_ts"] = ts
            if opp_rat is not None:
                oppb["rat_sum"] += int(opp_rat)
                oppb["rat_cnt"] += 1
            if uo == "win":
                oppb["wins"] += 1
            elif uo == "loss":
                oppb["losses"] += 1
            else:
                oppb["draws"] += 1

            if ts > 0:
                dt = datetime.datetime.fromtimestamp(ts)
                wb = wd_buckets[dt.weekday()]
                hb = hr_buckets[dt.hour]
                for ab in (wb, hb):
                    ab["games"] += 1
                    if uo == "win":
                        ab["wins"] += 1
                    elif uo == "loss":
                        ab["losses"] += 1
                    else:
                        ab["draws"] += 1
                ur = r["user_rating"]
                if ur is not None:
                    tc_k = r["time_class"] or "other"
                    series_raw.setdefault(tc_k, []).append((ts, int(ur)))

        def _fmt_openings(bmap, limit=12):
            items = []
            for ob in sorted(bmap.values(), key=lambda x: (-x["games"], x["name"])):
                g = ob["games"]
                wp, dp, lp = _agg_pct(ob["wins"], ob["draws"], ob["losses"])
                items.append({
                    "eco": ob["eco"],
                    "name": ob["name"],
                    "side": ob["side"],
                    "games": g,
                    "avg_moves": round(ob["moves_sum"] / g, 1) if g else 0.0,
                    "wins": ob["wins"],
                    "draws": ob["draws"],
                    "losses": ob["losses"],
                    "win_pct": wp,
                    "draw_pct": dp,
                    "loss_pct": lp,
                    "score_pct": round((ob["wins"] + 0.5 * ob["draws"]) * 100.0 / g, 1) if g else 0.0,
                })
            return items[:limit]

        all_op_stats = _fmt_openings(op_side["w"], 80) + _fmt_openings(op_side["b"], 80)
        qualified_ops = [o for o in all_op_stats if o["games"] >= 3]
        weakest_ops = sorted(qualified_ops, key=lambda o: (o["score_pct"], -o["games"]))[:6]
        best_ops = sorted(qualified_ops, key=lambda o: (-o["score_pct"], -o["games"]))[:6]

        opp_list = []
        for ob in sorted(opps.values(), key=lambda x: (-x["games"], -x["last_ts"]))[:15]:
            wp, dp, lp = _agg_pct(ob["wins"], ob["draws"], ob["losses"])
            opp_list.append({
                "name": ob["name"],
                "games": ob["games"],
                "wins": ob["wins"],
                "draws": ob["draws"],
                "losses": ob["losses"],
                "win_pct": wp,
                "last_ts": ob["last_ts"],
                "avg_rating": round(ob["rat_sum"] / ob["rat_cnt"]) if ob["rat_cnt"] else None,
            })

        for wb in wd_buckets:
            wb["win_pct"] = round((wb["wins"] + 0.5 * wb["draws"]) * 100.0 / wb["games"], 1) if wb["games"] else 0.0
        for hb in hr_buckets:
            hb["win_pct"] = round((hb["wins"] + 0.5 * hb["draws"]) * 100.0 / hb["games"], 1) if hb["games"] else 0.0

        valid_days = [w for w in wd_buckets if w["games"] >= 2] or [w for w in wd_buckets if w["games"] > 0]
        valid_hrs = [h for h in hr_buckets if h["games"] >= 2] or [h for h in hr_buckets if h["games"] > 0]
        best_day = max(valid_days, key=lambda w: (w["win_pct"], w["games"])) if valid_days else None
        best_hour = max(valid_hrs, key=lambda h: (h["win_pct"], h["games"])) if valid_hrs else None
        active_hour = max(hr_buckets, key=lambda h: h["games"]) if rows else None

        rating_series = {}
        for tk, pts in series_raw.items():
            pts_sorted = sorted(pts, key=lambda p: p[0])
            if len(pts_sorted) > 150:
                step = len(pts_sorted) / 150.0
                sampled = [pts_sorted[int(i * step)] for i in range(149)] + [pts_sorted[-1]]
                pts_sorted = sampled
            rating_series[tk] = pts_sorted

        est_elo = None
        elo_tc = None
        elo_delta = None
        if tc_flt != "all" and tc_flt in tc_buckets and tc_buckets[tc_flt]["latest_rating"]:
            est_elo = tc_buckets[tc_flt]["latest_rating"]
            elo_tc = tc_flt
        else:
            for cand_tc in sorted(tc_list, key=lambda x: (-x["games"],)):
                if cand_tc["latest_rating"]:
                    est_elo = cand_tc["latest_rating"]
                    elo_tc = cand_tc["time_class"]
                    break
        if elo_tc and elo_tc in rating_series and len(rating_series[elo_tc]) >= 2:
            elo_delta = int(rating_series[elo_tc][-1][1] - rating_series[elo_tc][0][1])

        tot_g = len(rows)
        wp, dp, lp = _agg_pct(wins, draws, losses)
        sel_acc = next((a for a in accs if a["account_key"] == account), None)
        profile_summary = {
            "label": sel_acc["display_name"] if sel_acc else ("Semua Akun Gabungan" if len(accs) > 1 else (accs[0]["display_name"] if accs else "Belum Ada Akun")),
            "title": (sel_acc["profile"].get("title") if sel_acc else "") or "",
            "origin": sel_acc["origin"] if sel_acc else "combined",
            "url": (sel_acc["profile"].get("url") if sel_acc else "") or "",
            "accounts_count": len(accs),
            "last_played_ts": latest_ts,
        }

        games_out = []
        for r in rows[:100]:
            games_out.append({
                "game_id": r["game_id"],
                "account_key": r["account_key"],
                "origin": r["origin"],
                "white": r["white"],
                "black": r["black"],
                "white_rating": r["white_rating"],
                "black_rating": r["black_rating"],
                "user_side": r["user_side"],
                "user_outcome": r["user_outcome"],
                "result": r["result"],
                "time_class": r["time_class"],
                "tc": r["tc"],
                "eco": r["eco"],
                "opening_name": r["opening_name"],
                "moves_count": r["moves_count"],
                "played_ts": r["played_ts"],
                "url": r["url"],
            })

        return jsonify(
            accounts=accs,
            profile=profile_summary,
            summary={
                "total_games": tot_g,
                "wins": wins,
                "draws": draws,
                "losses": losses,
                "win_pct": wp,
                "draw_pct": dp,
                "loss_pct": lp,
                "avg_moves": round(moves_sum / moves_cnt, 1) if moves_cnt else 0.0,
                "est_elo": est_elo,
                "elo_tc": elo_tc,
                "elo_delta": elo_delta,
            },
            time_controls=tc_list,
            openings_white=_fmt_openings(op_side["w"], 12),
            openings_black=_fmt_openings(op_side["b"], 12),
            weakest_openings=weakest_ops,
            best_openings=best_ops,
            opponents=opp_list,
            activity={
                "by_weekday": wd_buckets,
                "by_hour": hr_buckets,
                "best_day": best_day,
                "best_hour": best_hour,
                "active_hour": active_hour,
            },
            rating_series=rating_series,
            games=games_out,
            mistakes_due=mst["due"],
            mistakes_total=mst["total"],
        )
    except Exception as e:
        return jsonify(error=err_text(e))


@app.get("/api/monitor/game")
def api_monitor_game():
    gid = str(request.args.get("id") or "").strip()
    if not gid:
        return jsonify(error="ID game tidak valid.")
    try:
        with _db() as conn:
            r = conn.execute("SELECT * FROM monitor_games WHERE game_id = ?", (gid,)).fetchone()
        if r is None:
            return jsonify(error="Game tidak ditemukan di database Monitor.")
        payload = _parse_pgn_payload(r["pgn"] or "")
        payload["monitor_meta"] = {
            "game_id": r["game_id"],
            "account_key": r["account_key"],
            "origin": r["origin"],
            "username": r["username"],
            "white": r["white"],
            "black": r["black"],
            "white_rating": r["white_rating"],
            "black_rating": r["black_rating"],
            "user_side": r["user_side"],
            "user_outcome": r["user_outcome"],
            "time_class": r["time_class"],
            "tc": r["tc"],
            "opening_name": r["opening_name"],
            "eco": r["eco"],
            "played_ts": int(r["played_ts"] or 0),
            "url": r["url"],
        }
        return jsonify(payload)
    except Exception as e:
        return jsonify(error=err_text(e))


@app.get("/api/insights")
def api_insights():
    """Agregasi statistik permainan dari monitor_games untuk dashboard wawasan pemain."""
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT eco, opening_name, user_outcome, user_side, user_rating, opp_rating, played_ts, time_class "
                "FROM monitor_games ORDER BY played_ts DESC LIMIT 500"
            ).fetchall()
        eco_stats = {}
        rating_trend = []
        outcomes = {"win": 0, "loss": 0, "draw": 0}
        for r in rows:
            outcome = r["user_outcome"] if r["user_outcome"] else "draw"
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            eco = r["eco"] or "?"
            name = r["opening_name"] or eco
            if eco not in eco_stats:
                eco_stats[eco] = {"eco": eco, "name": name, "win": 0, "loss": 0, "draw": 0, "total": 0}
            eco_stats[eco][outcome] = eco_stats[eco].get(outcome, 0) + 1
            eco_stats[eco]["total"] += 1
            if r["user_rating"]:
                rating_trend.append({"ts": r["played_ts"], "rating": r["user_rating"]})
        sorted_eco = sorted(eco_stats.values(), key=lambda x: -x["total"])[:12]
        for e in sorted_eco:
            t = max(1, e["total"])
            e["win_pct"] = round(e["win"] * 100 / t)
            e["loss_pct"] = round(e["loss"] * 100 / t)
            e["draw_pct"] = round(e["draw"] * 100 / t)
        return jsonify(ok=True, outcomes=outcomes, eco=sorted_eco,
                       rating_trend=sorted(rating_trend, key=lambda x: x["ts"])[-50:],
                       total=len(rows))
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.get("/api/guess_game")
def api_guess_game():
    """Ambil game Grandmaster acak dari Lichess Masters untuk mode Tebak Langkah."""
    import urllib.parse
    popular_fens = [
        "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1",
        "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq d3 0 1",
        "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2",
    ]
    fen = random.choice(popular_fens)
    try:
        q_fen = urllib.parse.quote(fen, safe="")
        res = json.loads(_http_get(
            f"https://explorer.lichess.ovh/masters?fen={q_fen}&topGames=10&moves=0", timeout=8))
        top = res.get("topGames") or []
        if not top:
            return jsonify(ok=False, error="Tidak ada game master tersedia saat ini.")
        game_info = random.choice(top[:5])
        gid = game_info.get("id")
        pgn_text = _http_get(f"https://explorer.lichess.ovh/masters/pgn/{gid}", timeout=10).read().decode("utf-8", errors="replace")
        parsed = _parse_pgn_payload(pgn_text)
        if not parsed or not parsed.get("ucis"):
            return jsonify(ok=False, error="Gagal mem-parse PGN game master.")
        return jsonify(ok=True, game_id=gid,
                       white=game_info.get("white", {}).get("name", "?"),
                       black=game_info.get("black", {}).get("name", "?"),
                       year=game_info.get("year", "?"),
                       winner=game_info.get("winner"),
                       ucis=parsed["ucis"], sans=parsed.get("sans", []),
                       start=parsed.get("start", chess.STARTING_FEN))
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.get("/api/tablebase")
def api_tablebase():
    """Proxy Lichess Syzygy Tablebase untuk posisi ≤7 bidak."""
    import urllib.parse
    fen = request.args.get("fen", "").strip()
    if not fen:
        return jsonify(ok=False, error="FEN diperlukan.")
    try:
        b = chess.Board(fen)
        piece_count = len(b.piece_map())
        if piece_count > 7:
            return jsonify(ok=False, error=f"Tablebase hanya untuk ≤7 bidak ({piece_count} bidak di papan).")
        q_fen = urllib.parse.quote(fen, safe="")
        data = json.loads(_http_get(f"https://tablebase.lichess.ovh/standard?fen={q_fen}", timeout=8))
        cat = data.get("category", "unknown")
        moves = [{
            "uci": m.get("uci"), "san": m.get("san"),
            "category": m.get("category"), "dtz": m.get("dtz"), "dtm": m.get("dtm")
        } for m in (data.get("moves") or [])[:8]]
        return jsonify(ok=True, category=cat, dtz=data.get("dtz"),
                       dtm=data.get("dtm"), moves=moves, piece_count=piece_count)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.post("/api/aggression")
def api_aggression():
    """Hitung skor agresivitas dan deteksi posisi pengorbanan dari PGN game."""
    try:
        d = request.get_json(force=True) or {}
        start = d.get("start") or chess.STARTING_FEN
        ucis = d.get("ucis") or []
        if not ucis:
            return jsonify(ok=False, error="Tidak ada langkah.")
        board = chess.Board(start)
        sac_indices = []
        agg_points = 0
        total_moves = len(ucis)
        for i, uci in enumerate(ucis):
            try:
                mv = chess.Move.from_uci(uci)
                b_before = board.copy()
                board.push(mv)
                b_after = board.copy()
                is_sac = _is_sacrifice(b_before, mv, b_after)
                if is_sac:
                    sac_indices.append(i)
                    agg_points += 3
                elif b_before.is_capture(mv):
                    agg_points += 1
                if b_before.is_check():
                    agg_points += 1
            except Exception:
                pass
        aggression_pct = min(100, round(agg_points * 100 / max(1, total_moves * 2)))
        return jsonify(ok=True, aggression_pct=aggression_pct,
                       sac_indices=sac_indices, total_moves=total_moves)
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


@app.get("/api/repertoire")
def api_repertoire():
    """Ambil jalur teori ECO untuk mode latihan repertoire."""
    eco_filter = request.args.get("eco", "").strip().upper()
    try:
        lines = []
        for fen_key, moves in list(OPENING_TREE.items())[:200]:
            for uci, item in moves.items():
                if not eco_filter or item.get("eco", "").startswith(eco_filter):
                    lines.append({
                        "eco": item.get("eco", "?"),
                        "name": item.get("name", "?"),
                        "uci": uci, "san": item.get("san", uci),
                    })
        random.shuffle(lines)
        return jsonify(ok=True, lines=lines[:30])
    except Exception as e:
        return jsonify(ok=False, error=err_text(e))


# ---------- 5. Antarmuka Web (Single Page Application + SVG Pieces) ----------
UI_HTML = r"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Patricia Chess Suite</title>
<style>
:root {
  color-scheme: dark;
  --bg: #0f1117; --panel: #181b24; --panel-2: #212634; --border: #2e3446;
  --text: #eef1f8; --muted: #9aa4ba; --accent: #4f8cff; --accent-hover: #3b76ea;
  --success: #2ea043; --warn: #f59e0b; --danger: #ef4444;
  --sq-light: #ebecd0; --sq-dark: #739552;
  --cls-splendid-bg: #0b7e74; --cls-splendid-fg: #ffffff; --cls-splendid-tx: #2dd4bf;
  --cls-perfect-bg: #2563eb;  --cls-perfect-fg: #ffffff;  --cls-perfect-tx: #60a5fa;
  --cls-best-bg: #15803d;        --cls-best-fg: #ffffff;        --cls-best-tx: #4ade80;
  --cls-excellent-bg: #16803d;   --cls-excellent-fg: #ffffff;   --cls-excellent-tx: #4ade80;
  --cls-interesting-bg: #7e22ce; --cls-interesting-fg: #ffffff; --cls-interesting-tx: #c084fc;
  --cls-okay-bg: #4d7c0f;        --cls-okay-fg: #ffffff;        --cls-okay-tx: #a3e635;
  --cls-opening-bg: #7c5d3f;  --cls-opening-fg: #ffffff;  --cls-opening-tx: #d6b58d;
  --cls-inacc-bg: #eab308;    --cls-inacc-fg: #181300;    --cls-inacc-tx: #facc15;
  --cls-miss-bg: #ea580c;     --cls-miss-fg: #ffffff;     --cls-miss-tx: #fb923c;
  --cls-mistake-bg: #f59e0b;  --cls-mistake-fg: #1a1000;  --cls-mistake-tx: #fbbf24;
  --cls-blunder-bg: #dc2626;  --cls-blunder-fg: #ffffff;  --cls-blunder-tx: #f87171;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: 'Inter', system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); min-block-size: 100dvh; }
.muted { color: var(--muted); }
.visually-hidden:where(:not(:focus-within, :active)) {
  position: absolute !important; clip-path: inset(50%) !important; overflow: hidden !important;
  width: 1px !important; height: 1px !important; margin: -1px !important; padding: 0 !important; border: 0 !important; white-space: nowrap !important;
}
.navbar { display: flex; align-items: safe center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 6px 16px; background: var(--panel); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 50; }
.brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 0.98rem; letter-spacing: -0.02em; background: transparent; border: none; color: var(--text); padding: 3px 6px; white-space: nowrap; flex-shrink: 0; }
.brand:hover:not(:disabled) { background: rgba(255,255,255,0.04); border-color: transparent; }
.brand span.badge { font-size: 0.68rem; background: rgba(79,140,255,0.18); color: #8cb4ff; padding: 2px 7px; border-radius: 99px; font-weight: 600; }
.nav-tabs { display: flex; gap: 3px; background: var(--bg); padding: 3px; border-radius: 9px; border: 1px solid var(--border); flex-wrap: wrap; }
.nav-btn { border: none; background: transparent; color: var(--muted); padding: 5px 10px; border-radius: 7px; font: inherit; font-size: 0.81rem; font-weight: 600; cursor: pointer; transition: all 0.15s; display: flex; align-items: center; gap: 5px; min-block-size: 30px; white-space: nowrap; text-decoration: none; }
.nav-badge { display: inline-flex; align-items: center; justify-content: center; background: #ef4444; color: #fff; font-size: 0.67rem; font-weight: 800; line-height: 1; padding: 2px 5px; border-radius: 99px; min-width: 16px; }
.nav-btn.active .nav-badge { background: rgba(255,255,255,0.24); }
.nav-btn:hover { color: var(--text); background: rgba(255,255,255,0.04); }
.nav-btn.active { background: var(--accent); color: #fff; box-shadow: 0 2px 8px rgba(79,140,255,0.35); }
.nav-tools { display: flex; gap: 6px; align-items: center; flex-shrink: 0; }
.nav-tools select, .nav-tools button { padding: 5px 10px; font-size: 0.81rem; min-block-size: 30px; white-space: nowrap; }
@media (min-width: 980px) { .navbar { flex-wrap: nowrap; } .nav-tabs { flex-wrap: nowrap; } }
.container { max-width: 1240px; margin: 16px auto; padding: 0 16px 24px; }
.container:has(#view-1v1.active), .container:has(#view-play.active), .container:has(#view-scan.active), .container:has(#view-train.active), .container.wide { max-width: 1720px; margin: 8px auto; padding: 0 16px 8px; }
.view { display: none; }
.view.active { display: grid; grid-template-columns: minmax(310px, 540px) minmax(0, 1fr); gap: 18px; align-items: start; }
@media (min-width: 1020px) {
  #view-1v1.active, #view-train.active {
    --v1-bd-max: clamp(340px, min(48vw, calc(100dvh - 172px)), 820px);
    grid-template-columns: calc(var(--v1-bd-max) + 34px) minmax(0, 1fr);
    gap: 16px;
    align-items: start;
  }
  #view-play.active {
    --play-bd-max: clamp(340px, min(48vw, calc(100dvh - 148px)), 820px);
    grid-template-columns: var(--play-bd-max) minmax(0, 1fr);
    gap: 18px;
    align-items: start;
  }
  #view-scan.active {
    grid-template-columns: minmax(340px, 46%) minmax(0, 1fr);
    gap: 18px;
  }
}
@media (max-width: 1019px) {
  #view-1v1.active, #view-play.active, #view-scan.active, #view-train.active { grid-template-columns: 1fr; }
}
@media (max-width: 900px) { .view.active { grid-template-columns: 1fr; } .navbar { padding: 8px 12px; } }
.analysis-col { display: flex; flex-direction: column; gap: 14px; min-inline-size: 0; }
.v1-board-col, .play-board-col { display: flex; flex-direction: column; gap: 6px; min-inline-size: 0; }
#view-1v1 .board-wrap, #view-train .board-wrap { max-width: var(--v1-bd-max, 560px); }
#view-play .board-wrap { max-width: var(--play-bd-max, 560px); }
#view-scan .board-wrap { max-width: min(100%, 540px); }
#view-1v1 .eval-vbar, #view-train .eval-vbar { width: 26px; }
#view-1v1 .pl-bar, #view-play .pl-bar, #view-train .pl-bar { max-width: 100%; width: 100%; margin: 0; padding: 5px 10px; background: var(--panel); border-color: var(--border); min-height: 36px; }
.play-hub { display: flex; flex-direction: column; gap: 6px; padding: 12px 14px; }
.play-hub .row-ctl { margin: 2px 0; gap: 6px; }
.play-hub .status-banner { margin: 0; padding: 6px 10px; font-size: 0.85rem; }
#view-play .move-list { flex: 1; min-height: 120px; max-height: none; }
.play-hub .nav-ctl { margin-top: 2px; padding-top: 6px; border-top: 1px solid var(--border); flex: none; }
@media (min-width: 1020px) {
  .play-hub { height: clamp(480px, calc(100dvh - 60px), 880px); }
}
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; box-shadow: 0 8px 24px rgba(0,0,0,0.25); min-inline-size: 0; }
.card-title { font-size: 1rem; font-weight: 700; margin: 0 0 10px; display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.row-ctl { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 9px 0; }
button, select, input[type="text"], textarea { font: inherit; font-size: 0.88rem; padding: 8px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--panel-2); color: var(--text); transition: 0.15s; }
button { cursor: pointer; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-block-size: 34px; }
button:hover:not(:disabled) { border-color: #4b5572; background: #293042; }
button:disabled { opacity: 0.5; cursor: wait; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.primary:hover:not(:disabled) { background: var(--accent-hover); }
button.danger { background: rgba(239,68,68,0.15); border-color: var(--danger); color: #ff8a8a; }
button.active-pill { background: var(--success); border-color: var(--success); color: #fff; }
button.sm { padding: 5px 10px; font-size: 0.8rem; min-block-size: 28px; }
button:focus-visible, select:focus-visible, input:focus-visible, summary:focus-visible, [tabindex]:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
input[type="text"] { flex: 1; min-inline-size: 150px; }
textarea { width: 100%; min-height: 220px; font-family: ui-monospace, monospace; resize: vertical; }

/* Board */
.board-shell { display: flex; gap: 10px; align-items: stretch; justify-content: center; }
.eval-vbar { width: 24px; background: #1c1e26; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; display: flex; flex-direction: column; position: relative; flex: none; }
.eval-vbar-fill { background: #f0f2f8; width: 100%; height: 50%; transition: height 0.28s ease; margin-top: auto; }
.eval-vbar.flip .eval-vbar-fill { margin-top: 0; margin-bottom: auto; }
.eval-vbar span { position: absolute; left: 0; right: 0; text-align: center; font-size: 0.62rem; font-weight: 800; line-height: 1; padding: 3px 1px; pointer-events: none; }
.eval-vbar span.ev-w { bottom: 3px; color: #111827; }
.eval-vbar span.ev-b { top: 3px; color: #f8fafc; }
.eval-vbar.flip span.ev-w { bottom: auto; top: 3px; }
.eval-vbar.flip span.ev-b { top: auto; bottom: 3px; }
.board-wrap { position: relative; width: 100%; max-width: 500px; aspect-ratio: 1; border-radius: 10px; overflow: hidden; border: 2px solid var(--border); user-select: none; touch-action: none; box-shadow: 0 6px 20px rgba(0,0,0,0.4); }
.board-grid { display: grid; grid-template-columns: repeat(8, 1fr); grid-template-rows: repeat(8, 1fr); width: 100%; height: 100%; }
.sq { position: relative; display: flex; align-items: center; justify-content: center; cursor: pointer; }
.sq.l { background: var(--sq-light); }
.sq.d { background: var(--sq-dark); }
.sq.last { background-image: linear-gradient(rgba(255,235,59,0.45), rgba(255,235,59,0.45)); }
.sq.sel { box-shadow: inset 0 0 0 4px #3b82f6; background-image: linear-gradient(rgba(59,130,246,0.35), rgba(59,130,246,0.35)); }
.sq.chk { background-image: radial-gradient(circle, rgba(239,68,68,0.85) 0%, rgba(239,68,68,0) 72%); }
.sq.mv::after { content: ''; position: absolute; width: 28%; height: 28%; border-radius: 50%; background: rgba(20,30,20,0.32); pointer-events: none; }
.sq.cap::after { content: ''; position: absolute; width: 82%; height: 82%; border-radius: 50%; border: 5px solid rgba(20,30,20,0.32); pointer-events: none; }
.sq svg.piece { width: 86%; height: 86%; pointer-events: none; filter: drop-shadow(0 2px 2px rgba(0,0,0,0.28)); }
.sq.dragging svg.piece { opacity: 0.25; }
.sq-badge { position: absolute; top: 3%; right: 3%; width: 30%; height: 30%; min-width: 16px; min-height: 16px; border-radius: 99px; display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: clamp(9px, 1.3vw, 13px); line-height: 1; border: 2px solid rgba(255,255,255,0.92); box-shadow: 0 2px 6px rgba(0,0,0,0.5); pointer-events: none; z-index: 4; }
.sq-badge svg { width: 70%; height: 70%; display: block; }
.ghost { position: fixed; z-index: 200; pointer-events: none; }
.ghost svg { width: 100%; height: 100%; filter: drop-shadow(0 6px 6px rgba(0,0,0,0.4)); }
.coord-f, .coord-r { position: absolute; font-size: 0.65rem; font-weight: 700; pointer-events: none; line-height: 1; }
.sq.l .coord-f, .sq.l .coord-r { color: var(--sq-dark); }
.sq.d .coord-f, .sq.d .coord-r { color: var(--sq-light); }
.coord-r { top: 3px; left: 4px; }
.coord-f { bottom: 3px; right: 4px; }
.arrow-svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; display: block; }

/* Player bars */
.pl-bar { display: flex; align-items: center; gap: 8px; max-width: 540px; margin: 8px auto; padding: 6px 10px; border-radius: 8px; background: var(--panel-2); border: 1px solid var(--border); min-height: 38px; min-inline-size: 0; }
.pl-bar.active { border-color: var(--accent); background: rgba(79,140,255,0.12); }
.pl-avatar { width: 25px; height: 25px; border-radius: 99px; display: inline-flex; align-items: center; justify-content: center; font-weight: 800; font-size: 0.78rem; flex: none; text-transform: uppercase; letter-spacing: 0; }
.pl-avatar.w { background: #f1f5f9; color: #0f172a; box-shadow: inset 0 0 0 1px rgba(0,0,0,0.2); }
.pl-avatar.b { background: #1a2130; color: #f8fafc; border: 1.5px solid #475569; }
.pl-name { font-weight: 700; font-size: 0.9rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 240px; }
.pl-elo { color: var(--muted); font-weight: 600; font-size: 0.8rem; white-space: nowrap; flex: none; }
.pl-cap { display: flex; align-items: center; flex: 1; flex-wrap: wrap; min-inline-size: 0; font-size: 0.78rem; color: var(--muted); }
.pl-cap svg { width: 17px; height: 17px; margin-right: -5px; }
.pl-cap b { margin-left: 10px; color: var(--text); }
.pl-clock { font-family: ui-monospace, monospace; font-weight: 700; font-size: 1.05rem; min-width: 56px; text-align: right; }
.pl-clock.low { color: var(--danger); }
.nav-ctl { display: flex; gap: 6px; justify-content: center; margin-top: 8px; flex-wrap: wrap; }
.nav-ctl button { padding: 6px 14px; }
.kbd-hint { text-align: center; font-size: 0.74rem; color: var(--muted); margin-top: 6px; }

/* Screenshot */
.dropzone { border: 2px dashed #45506b; background: rgba(255,255,255,0.02); border-radius: 12px; padding: 16px; text-align: center; cursor: pointer; transition: 0.2s; margin-bottom: 12px; }
.dropzone:hover { border-color: var(--accent); background: rgba(79,140,255,0.06); }
#cv { width: 100%; max-height: 440px; object-fit: contain; background: #12141c; border: 1px solid var(--border); border-radius: 8px; display: block; touch-action: none; }

/* Status, Opening, Coach, Multi-PV */
.status-banner { padding: 10px 14px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--border); font-weight: 600; margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.status-banner.err { border-color: var(--danger); color: #ff9a9a; background: rgba(239,68,68,0.1); }
.status-banner.ok { border-color: var(--success); color: #86efac; background: rgba(46,160,67,0.12); }
.opening-pill { display: inline-flex; align-items: center; gap: 6px; font-size: 0.8rem; font-weight: 600; padding: 4px 10px; border-radius: 99px; background: rgba(124,93,63,0.22); border: 1px solid rgba(214,181,141,0.38); color: var(--cls-opening-tx); margin-bottom: 10px; }
.eval-box { padding: 11px 13px; border-radius: 10px; background: rgba(79,140,255,0.08); border: 1px solid rgba(79,140,255,0.28); margin-bottom: 8px; }
.wdl-bar { height: 7px; border-radius: 99px; background: #262b38; overflow: hidden; display: flex; margin: 6px 0 8px; border: 1px solid var(--border); }
.wdl-w { background: #e8ecf4; transition: width 0.25s ease; }
.mpv-list { display: flex; flex-direction: column; gap: 4px; }
.mpv-line { display: flex; align-items: baseline; gap: 8px; width: 100%; min-inline-size: 0; overflow: hidden; text-align: left; justify-content: flex-start; padding: 5px 8px; border-radius: 7px; background: rgba(15,17,23,0.55); border: 1px solid transparent; font-size: 0.82rem; font-weight: 400; min-block-size: 28px; }
.mpv-line:hover { border-color: var(--accent); background: rgba(79,140,255,0.14); }
.mpv-sc { font-family: ui-monospace, monospace; font-weight: 700; min-width: 50px; text-align: center; padding: 2px 6px; border-radius: 5px; background: var(--panel-2); color: var(--text); flex: none; font-size: 0.78rem; }
.mpv-sc.pos { background: #e5e9f2; color: #111827; }
.mpv-sc.neg { background: #1e2330; color: #cbd5e1; border: 1px solid #3d465e; }
.mpv-pv { font-family: ui-monospace, monospace; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-inline-size: 0; flex: 1; }
.mpv-pv b { color: var(--text); }

/* Move Coach Card */
.coach-card { padding: 12px 14px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--border); margin-bottom: 10px; display: flex; flex-direction: column; gap: 8px; }
.coach-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.coach-title { font-weight: 700; font-size: 0.96rem; }
.coach-meta { margin-inline-start: auto; font-family: ui-monospace, monospace; font-size: 0.8rem; color: var(--muted); }
.coach-desc { font-size: 0.86rem; line-height: 1.45; color: var(--text); }
.coach-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

/* Move Classification Colors & Badges */
.cls-badge { display: inline-flex; align-items: center; justify-content: center; border-radius: 99px; font-weight: 800; line-height: 1; flex: none; }
.cls-badge.md { width: 24px; height: 24px; font-size: 0.74rem; }
.cls-badge.sm { width: 17px; height: 17px; font-size: 0.62rem; }
.cls-badge svg { width: 68%; height: 68%; display: block; }
.cls-splendid    { background: var(--cls-splendid-bg);    color: var(--cls-splendid-fg); }
.cls-perfect     { background: var(--cls-perfect-bg);     color: var(--cls-perfect-fg); }
.cls-best        { background: var(--cls-best-bg);        color: var(--cls-best-fg); }
.cls-excellent   { background: var(--cls-excellent-bg);   color: var(--cls-excellent-fg); }
.cls-interesting { background: var(--cls-interesting-bg); color: var(--cls-interesting-fg); }
.cls-okay        { background: var(--cls-okay-bg);        color: var(--cls-okay-fg); }
.cls-opening     { background: var(--cls-opening-bg);     color: var(--cls-opening-fg); }
.cls-inacc       { background: var(--cls-inacc-bg);       color: var(--cls-inacc-fg); }
.cls-miss        { background: var(--cls-miss-bg);        color: var(--cls-miss-fg); }
.cls-mistake     { background: var(--cls-mistake-bg);     color: var(--cls-mistake-fg); }
.cls-blunder     { background: var(--cls-blunder-bg);     color: var(--cls-blunder-fg); }

.tx-splendid    { color: var(--cls-splendid-tx); }
.tx-perfect     { color: var(--cls-perfect-tx); }
.tx-best        { color: var(--cls-best-tx); }
.tx-excellent   { color: var(--cls-excellent-tx); }
.tx-interesting { color: var(--cls-interesting-tx); }
.tx-okay        { color: var(--cls-okay-tx); }
.tx-opening     { color: var(--cls-opening-tx); }
.tx-inacc       { color: var(--cls-inacc-tx); }
.tx-miss        { color: var(--cls-miss-tx); }
.tx-mistake     { color: var(--cls-mistake-tx); }
.tx-blunder     { color: var(--cls-blunder-tx); }

/* Move list */
.move-list { position: relative; display: grid; grid-template-columns: 38px 1fr 1fr; align-content: start; gap: 4px 6px; max-height: 235px; overflow-y: auto; scrollbar-gutter: stable; overscroll-behavior: contain; background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 0.87rem; font-family: ui-monospace, monospace; }
.move-num { color: var(--muted); display: flex; align-items: center; }
.move-san { border: none; background: transparent; color: var(--text); font: inherit; font-weight: 500; padding: 3px 5px; border-radius: 5px; cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 4px; text-align: left; min-block-size: 26px; min-inline-size: 0; width: 100%; }
.move-san:hover:not(.empty) { background: rgba(255,255,255,0.08); border-color: transparent; }
.move-san.empty { cursor: default; justify-content: flex-start; color: var(--muted); }
.move-san.latest { background: rgba(79,140,255,0.28); color: #fff; font-weight: 700; }
.var-block { grid-column: 1 / -1; display: flex; flex-direction: column; gap: 3px; margin: 2px 0 4px 10px; padding: 5px 7px; border-left: 2.5px solid #a855f7; background: rgba(168,85,247,0.09); border-radius: 0 7px 7px 0; font-size: 0.77rem; }
.var-row { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 3px; border-radius: 5px; padding: 1px 2px; }
.var-row.active { background: rgba(79,140,255,0.14); }
.var-tag { font-size: 0.71rem; color: #c084fc; font-weight: 700; margin-right: 2px; }
.var-move { border: none; background: transparent; color: var(--text); font-family: ui-monospace, monospace; font-size: 0.77rem; font-weight: 600; padding: 1px 5px; border-radius: 4px; cursor: pointer; min-block-size: 20px; min-inline-size: auto; }
.var-move:hover { background: rgba(255,255,255,0.12); border-color: transparent; }
.var-move.latest { background: rgba(79,140,255,0.36); color: #fff; font-weight: 700; }
.var-del { border: none; background: transparent; color: var(--muted); font-size: 0.74rem; padding: 0 4px; margin-left: auto; min-block-size: 20px; min-inline-size: auto; cursor: pointer; border-radius: 4px; }
.var-del:hover { color: #f87171; background: rgba(248,113,113,0.16); border-color: transparent; }
.status-banner.sub { border-color: rgba(168,85,247,0.55); background: rgba(168,85,247,0.13); color: #e9d5ff; }
.var-block.nested { margin: 2px 0 2px 8px; padding: 3px 6px; border-left-color: #ec4899; background: rgba(236,72,153,0.08); flex-basis: 100%; }
.var-block.nested.d3 { border-left-color: #38bdf8; background: rgba(56,189,248,0.08); }
.mv-nag { font-weight: 800; color: #facc15; margin-left: 1px; font-size: 0.74rem; }
.mv-san { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mv-side { display: inline-flex; align-items: center; gap: 4px; margin-inline-start: auto; flex: none; }
.mv-time { font-size: 0.69rem; color: #93c5fd; opacity: 0.86; font-weight: 500; white-space: nowrap; font-variant-numeric: tabular-nums; }
.move-san.latest .mv-time { color: #dbeafe; opacity: 1; }
.mv-comm-txt { grid-column: 1 / -1; font-size: 0.73rem; color: #cbd5e1; font-style: italic; background: rgba(79,140,255,0.08); border-left: 2px solid var(--accent); padding: 2px 7px; border-radius: 0 5px 5px 0; margin: 1px 0 2px 6px; word-break: break-word; }
.var-comm { font-size: 0.71rem; color: #e2e8f0; font-style: italic; background: rgba(255,255,255,0.06); padding: 1px 5px; border-radius: 4px; }
.an-moves-pane { display: flex; flex-direction: column; min-height: 0; }
.an-moves-pane .move-list { flex: 1; min-height: 0; }
.ann-bar { display: flex; align-items: center; gap: 4px; padding: 3px 6px; border-top: 1px solid var(--border); background: var(--panel-2); flex-shrink: 0; }
.ann-move-lbl { font-family: ui-monospace, monospace; font-size: 0.71rem; color: #93c5fd; font-weight: 700; min-width: 44px; max-width: 68px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ann-bar select { min-height: 22px; padding: 1px 4px; font-size: 0.72rem; width: 68px; border-radius: 5px; }
.ann-bar input { flex: 1; min-width: 0; min-height: 22px; padding: 2px 7px; font-size: 0.74rem; border-radius: 5px; }
.threat-pill { display: inline-flex; align-items: center; gap: 5px; margin-top: 3px; padding: 2px 7px; border-radius: 6px; background: rgba(239,68,68,0.14); border: 1px solid rgba(239,68,68,0.42); color: #fca5a5; font-size: 0.75rem; font-family: ui-monospace, monospace; }
.an-btn-on { background: rgba(239,68,68,0.22) !important; border-color: rgba(239,68,68,0.65) !important; color: #fecaca !important; }
.an-right-pane { display: flex; flex-direction: column; min-height: 0; min-width: 0; background: var(--panel); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
.an-right-pane .review-panel { border: none; border-radius: 0; flex: 1; min-height: 0; }
.right-tabs { display: flex; align-items: center; gap: 3px; padding: 2px 5px; background: var(--panel-2); border-bottom: 1px solid var(--border); flex-shrink: 0; }
.right-tabs button { flex: 1; border: 1px solid transparent; background: transparent; color: var(--muted); font-size: 0.73rem; font-weight: 700; padding: 2px 6px; min-block-size: 21px; border-radius: 6px; cursor: pointer; }
.right-tabs button.active { background: rgba(79,140,255,0.2); border-color: rgba(79,140,255,0.5); color: #dbeafe; }
.explorer-panel { flex: 1; min-height: 0; display: flex; flex-direction: column; padding: 6px 8px; gap: 5px; overflow: hidden; }
.exp-ctrl { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.exp-ctrl select { min-height: 24px; padding: 2px 6px; font-size: 0.74rem; flex: 1; min-width: 120px; }
.exp-meta { font-size: 0.72rem; color: var(--muted); display: flex; justify-content: space-between; align-items: center; gap: 6px; flex-wrap: wrap; }
.exp-token-row { display: flex; gap: 4px; align-items: center; }
.exp-token-row input { flex: 1; min-height: 22px; padding: 2px 6px; font-size: 0.73rem; }
.exp-scroll { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 3px; }
.exp-row { display: grid; grid-template-columns: 54px 48px 1fr; align-items: center; gap: 6px; padding: 4px 6px; border-radius: 6px; background: var(--panel-2); border: 1px solid rgba(46,52,70,0.65); cursor: pointer; font-size: 0.76rem; width: 100%; text-align: left; }
.exp-row:hover { border-color: var(--accent); background: rgba(79,140,255,0.12); }
.exp-san { font-family: ui-monospace, monospace; font-weight: 800; color: var(--text); }
.exp-cnt { font-family: ui-monospace, monospace; font-size: 0.71rem; color: var(--muted); text-align: right; }
.exp-wdl { height: 13px; border-radius: 4px; overflow: hidden; display: flex; background: #1e2433; font-size: 0.64rem; font-weight: 700; line-height: 13px; }
.exp-w { background: #e2e8f0; color: #0f172a; text-align: center; overflow: hidden; }
.exp-d { background: #64748b; color: #f8fafc; text-align: center; overflow: hidden; }
.exp-b { background: #1e293b; color: #e2e8f0; text-align: center; overflow: hidden; }
.time-pill { font-size: 0.7rem; color: #93c5fd; font-family: ui-monospace, monospace; margin-left: auto; }

/* Complete Game Review Scorecard & Unified Analysis Workstation */
.prog-wrap { display: none; flex-direction: column; gap: 5px; margin: 2px 0; flex: none; }
.prog-wrap.show { display: flex; }
.prog-wrap progress { width: 100%; height: 9px; accent-color: var(--accent); border-radius: 99px; }
.analysis-hub { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 9px 12px; box-shadow: 0 10px 30px rgba(0,0,0,0.32); min-inline-size: 0; display: flex; flex-direction: column; gap: 5px; }
@media (min-width: 1020px) {
  .analysis-hub { height: clamp(480px, calc(100dvh - 60px), 880px); }
}
.an-head { display: flex; flex-direction: column; gap: 4px; flex: none; }
.an-title-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.an-title-row h2 { margin: 0; font-size: 0.98rem; font-weight: 800; display: flex; align-items: center; gap: 7px; letter-spacing: -0.01em; }
.an-meta-strip { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 3px 10px; font-size: 0.72rem; color: var(--muted); padding: 2px 8px; border-radius: 7px; background: rgba(15,17,23,0.48); border: 1px solid rgba(46,52,70,0.65); }
.an-meta-strip span b { color: var(--text); font-weight: 600; }
.an-actions { display: flex; flex-wrap: wrap; flex-wrap: balance; gap: 6px; align-items: center; justify-content: space-between; }
.an-actions-grp { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.turn-seg { display: inline-flex; align-items: center; gap: 2px; background: var(--bg); border: 1px solid var(--border); padding: 2px 3px; border-radius: 8px; }
.turn-seg-lbl { font-size: 0.73rem; font-weight: 700; color: var(--muted); padding: 0 5px; }
.turn-seg button { border: none; background: transparent; color: var(--muted); padding: 3px 8px; min-block-size: 25px; font-size: 0.76rem; border-radius: 6px; transition: none; }
.turn-seg button:hover:not(.active-pill) { color: var(--text); background: rgba(255,255,255,0.06); }
#v1-turn-w.active-pill { background: #e2e8f0; color: #0f172a; font-weight: 800; }
#v1-turn-b.active-pill { background: #334155; color: #f8fafc; box-shadow: inset 0 0 0 1.5px var(--accent); font-weight: 800; }
.v1-editor-bar { display: none; flex-direction: column; gap: 6px; padding: 9px 11px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--accent); flex: none; }
.v1-editor-bar.show { display: flex; }
.v1-editor-bar .palette { margin: 0; padding: 5px; gap: 4px; }
.v1-editor-bar .pal-btn { width: 32px; height: 32px; }
.v1-editor-bar .pal-btn svg { width: 24px; height: 24px; }
.v1-castling-grp { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 0.76rem; color: var(--muted); }
.v1-castling-grp label { display: inline-flex; align-items: center; gap: 3px; cursor: pointer; color: var(--text); }
.v1-cfg-drawer { display: none; flex-direction: column; gap: 6px; padding: 9px 11px; border-radius: 10px; background: var(--bg); border: 1px solid var(--border); flex: none; font-size: 0.8rem; }
.v1-cfg-drawer.show { display: flex; }
.analysis-hub .status-banner { padding: 4px 10px; font-size: 0.79rem; margin: 0; flex: none; min-block-size: 28px; }
.analysis-hub .opening-pill { margin: 0; font-size: 0.74rem; padding: 2px 8px; }
.analysis-hub .coach-card { margin: 0; padding: 6px 10px; gap: 4px; flex: none; }
.analysis-hub .coach-title { font-size: 0.85rem; }
.analysis-hub .coach-desc { font-size: 0.77rem; line-height: 1.3; }
.analysis-hub .coach-actions button.sm { padding: 3px 8px; min-block-size: 24px; font-size: 0.75rem; }
.an-mid-grid { display: grid; grid-template-columns: minmax(252px, 1.05fr) minmax(0, 1.25fr); gap: 8px; align-items: stretch; flex: none; min-inline-size: 0; }
.an-mid-grid.no-review { grid-template-columns: minmax(0, 1fr); }
@media (max-width: 680px) { .an-mid-grid { grid-template-columns: 1fr; } }
.analysis-hub .eval-box { margin: 0; padding: 6px 9px; display: flex; flex-direction: column; justify-content: center; min-inline-size: 0; }
.analysis-hub .wdl-bar { margin: 3px 0 4px; height: 5px; }
.analysis-hub .mpv-list { gap: 2px; }
.analysis-hub .mpv-line { padding: 2px 6px; min-block-size: 23px; font-size: 0.77rem; }

.scorecards { display: flex; flex-direction: column; justify-content: center; gap: 5px; background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 7px 10px; min-inline-size: 0; }
.scorecards:empty { display: none; }
.sc-pair-row { display: grid; grid-template-columns: 78px minmax(58px, 1fr) 78px; align-items: center; gap: 5px; }
.sc-pill { text-align: center; font-family: ui-monospace, monospace; font-weight: 800; font-size: 0.82rem; padding: 4px 3px; border-radius: 7px; line-height: 1.15; white-space: nowrap; }
.sc-pill.range { font-size: 0.74rem; letter-spacing: -0.03em; }
.sc-pill.w { background: #f1f5f9; color: #0f172a; }
.sc-pill.b { background: #141923; color: #f8fafc; border: 1px solid #3d465e; }
.sc-mid-lbl { text-align: center; font-size: 0.72rem; font-weight: 700; color: var(--muted); white-space: nowrap; }
.sc-sub-row { display: flex; justify-content: space-between; gap: 8px; font-size: 0.69rem; color: var(--muted); padding-top: 3px; border-top: 1px solid rgba(46,52,70,0.55); white-space: nowrap; overflow: hidden; }
.sc-sub-row span { min-inline-size: 0; overflow: hidden; text-overflow: ellipsis; }

.an-split-body { flex: 1 1 200px; min-height: 170px; min-inline-size: 0; display: grid; grid-template-columns: minmax(0, 0.96fr) minmax(0, 1.04fr); gap: 8px; }
@media (max-width: 720px) { .an-split-body { grid-template-columns: 1fr; flex: none; min-height: auto; } }
.an-moves-pane { min-height: 0; min-inline-size: 0; display: flex; flex-direction: column; }
.analysis-hub .move-list { flex: 1; height: 100%; max-height: none; min-height: 165px; padding: 7px; font-size: 0.83rem; grid-template-columns: 32px 1fr 1fr; gap: 2px 4px; }
@media (max-width: 1019px) { .analysis-hub .move-list { max-height: 270px; } }
.review-panel { display: flex; flex-direction: column; gap: 6px; margin-top: 0; min-height: 0; height: 100%; }
.review-panel:not(.show) .review-active-only { display: none; }
.review-panel.show .review-empty-cta { display: none; }
.review-empty-cta { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; gap: 10px; padding: 14px; background: var(--bg); border: 1px dashed var(--border); border-radius: 10px; color: var(--muted); font-size: 0.82rem; line-height: 1.45; }
.cls-scroll { flex: 1; min-height: 0; overflow-y: auto; scrollbar-gutter: stable; overscroll-behavior: contain; background: var(--bg); border: 1px solid var(--border); border-radius: 10px; display: flex; flex-direction: column; }

.cls-table { width: 100%; flex: 1 1 auto; border-collapse: collapse; font-size: clamp(0.73rem, 1.35vh, 0.88rem); table-layout: fixed; line-height: 1.2; }
.cls-table th, .cls-table td { padding: 0 6px; border-bottom: 1px solid rgba(46,52,70,0.4); }
.cls-table tr:last-child th, .cls-table tr:last-child td { border-bottom: none; }
.cls-table thead, .cls-table thead tr { height: clamp(22px, 2.7vh, 28px); }
.cls-table thead th { font-size: clamp(0.69rem, 1.2vh, 0.84rem); color: var(--text); background: var(--panel-2); font-weight: 700; padding: clamp(2px, 0.35vh, 5px) 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; position: sticky; top: 0; z-index: 2; }
.cls-table th[scope="row"] { font-weight: 700; text-align: center; width: 46%; }
.cls-lbl-wrap { display: inline-flex; align-items: center; justify-content: center; gap: 6px; }
.cls-table .cls-badge.sm { width: clamp(14px, 1.85vh, 19px); height: clamp(14px, 1.85vh, 19px); font-size: clamp(0.54rem, 0.85vh, 0.72rem); }
.cls-cnt-cell { text-align: center; font-family: ui-monospace, monospace; font-weight: 700; width: 27%; }
.cls-jump-btn { background: transparent; border: 1px solid transparent; padding: 0 7px; min-block-size: 14px; line-height: 1.2; min-inline-size: 24px; border-radius: 5px; font-family: ui-monospace, monospace; font-weight: 700; font-size: clamp(0.72rem, 1.3vh, 0.85rem); color: var(--text); }
.cls-jump-btn:hover:not(:disabled) { border-color: var(--accent); background: rgba(79,140,255,0.16); }
.cls-jump-btn:disabled { opacity: 0.35; cursor: default; }

.phase-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; padding: clamp(3px, 0.45vh, 6px) 6px; border-top: 1px solid var(--border); background: rgba(15,17,23,0.45); flex: none; }
.phase-box { background: var(--panel-2); border: 1px solid rgba(46,52,70,0.7); border-radius: 6px; padding: clamp(2px, 0.4vh, 5px) 5px; text-align: center; font-size: clamp(0.67rem, 1.1vh, 0.78rem); }
.phase-box .ph-t { color: var(--muted); font-weight: 600; }
.phase-box .ph-v { font-family: ui-monospace, monospace; font-weight: 700; font-size: clamp(0.7rem, 1.2vh, 0.84rem); }

.graph-wrap { position: relative; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; cursor: pointer; background: #262b3a; flex: none; }
.graph-wrap svg { display: block; width: 100%; height: 52px; }
.graph-tip { position: absolute; top: 4px; left: 8px; font-size: 0.72rem; font-weight: 600; padding: 2px 7px; border-radius: 6px; background: rgba(15,17,23,0.9); border: 1px solid var(--border); pointer-events: none; display: none; }

.an-footer-nav { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 5px; padding-top: 5px; border-top: 1px solid var(--border); flex: none; }
.an-footer-nav button { min-block-size: 30px; min-inline-size: 34px; padding: 3px 8px; font-size: 0.84rem; }
.an-footer-sep { width: 1px; height: 20px; background: var(--border); margin: 0 2px; }

@media (prefers-reduced-motion: reduce) {
  .eval-vbar-fill, .wdl-w, .acc-fill, button, .dropzone { transition: none; }
}
@media (forced-colors: active) {
  .eval-vbar-fill, .wdl-w, .sq.sel, .turn-seg button.active-pill { forced-color-adjust: auto; }
}

/* Setup details */
details.setup-box { border: 1px solid var(--border); border-radius: 10px; padding: 8px 12px; background: rgba(15,17,23,0.45); }
details.setup-box summary { cursor: pointer; font-weight: 600; font-size: 0.88rem; color: var(--muted); padding: 2px 0; }
details.setup-box[open] summary { color: var(--text); margin-bottom: 8px; }

/* Palette */
.palette { display: flex; flex-wrap: wrap; gap: 5px; background: var(--bg); padding: 8px; border-radius: 8px; border: 1px solid var(--border); margin: 8px 0; }
.pal-btn { width: 36px; height: 36px; padding: 3px; border-radius: 6px; border: 1px solid transparent; background: var(--panel-2); display: flex; align-items: center; justify-content: center; }
.pal-btn.active { border-color: var(--accent); background: rgba(79,140,255,0.25); }
.pal-btn svg { width: 28px; height: 28px; }

/* Modals & Native Dialog */
.promo-modal { position: absolute; inset: 0; background: rgba(0,0,0,0.68); display: none; align-items: center; justify-content: center; z-index: 20; }
.promo-modal.show { display: flex; }
.promo-card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px; display: flex; gap: 10px; }
.promo-card button { width: 58px; height: 58px; padding: 6px; }
.promo-card button svg { width: 100%; height: 100%; }
dialog.modal-dlg { background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 14px; padding: 18px 20px; width: min(95vw, 720px); max-height: 90dvh; overflow-y: auto; overscroll-behavior: contain; box-shadow: 0 20px 50px rgba(0,0,0,0.65); }
dialog.modal-dlg::backdrop { background: rgba(0,0,0,0.74); }
.lg-tabs { display: flex; gap: 6px; background: var(--bg); padding: 4px; border-radius: 9px; border: 1px solid var(--border); }
.lg-tabs button { border: none; background: transparent; color: var(--muted); padding: 5px 12px; min-block-size: 28px; font-size: 0.82rem; border-radius: 6px; }
.lg-tabs button.active { background: var(--accent); color: #fff; }
.lg-top-grid { display: grid; grid-template-columns: 165px minmax(0, 1fr) auto; gap: 10px; align-items: stretch; margin: 12px 0 8px; }
@media (max-width: 620px) { .lg-top-grid { grid-template-columns: 1fr; } }
.lg-field { position: relative; border: 1px solid var(--border); border-radius: 9px; background: var(--panel-2); padding: 16px 10px 6px; display: flex; align-items: center; min-inline-size: 0; }
.lg-field:focus-within { border-color: var(--accent); }
.lg-field label { position: absolute; top: 4px; left: 10px; right: 10px; font-size: 0.69rem; color: var(--muted); font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; pointer-events: none; }
.lg-field input, .lg-field select { width: 100%; border: none; background: transparent; padding: 2px 0; font-size: 0.92rem; font-weight: 600; color: var(--text); outline: none; min-inline-size: 0; }
.lg-field select option { background: var(--panel); color: var(--text); }
.lg-actions { display: flex; gap: 6px; align-items: stretch; }
.lg-actions select { border-radius: 9px; padding: 0 10px; }
.lg-opt-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; font-size: 0.82rem; }
.lg-opt { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; color: var(--text); }
.cc-game-list { max-height: 52dvh; overflow-y: auto; scrollbar-gutter: stable; overscroll-behavior: contain; display: flex; flex-direction: column; gap: 12px; padding: 2px 6px 2px 2px; }
.cc-game-card { flex: none; min-block-size: auto; width: 100%; text-align: left; background: rgba(255,255,255,0.03); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; display: flex; flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 10px; font-weight: 400; }
.cc-game-card:hover:not(:disabled) { border-color: var(--accent); background: rgba(79,140,255,0.09); }
.cc-row-main { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 0.95rem; line-height: 1.35; }
.cc-pl-name { color: var(--text); font-weight: 700; }
.cc-win-name { color: #4ade80; font-weight: 700; }
.cc-vs { color: var(--muted); font-weight: 400; margin: 0 2px; }
.cc-res-pill { padding: 2px 10px; border-radius: 99px; font-size: 0.76rem; font-weight: 800; line-height: 1.4; }
.cc-res-pill.win { background: rgba(34,197,94,0.18); color: #4ade80; border: 1px solid rgba(74,222,128,0.35); }
.cc-res-pill.loss { background: rgba(239,68,68,0.18); color: #f87171; border: 1px solid rgba(248,113,113,0.35); }
.cc-res-pill.draw { background: rgba(59,130,246,0.2); color: #60a5fa; border: 1px solid rgba(96,165,250,0.35); }
.cc-row-meta { display: flex; flex-wrap: wrap; gap: 6px; }
.cc-meta-pill { display: inline-flex; align-items: center; gap: 5px; background: rgba(255,255,255,0.07); color: #d1d5db; border-radius: 99px; padding: 3px 10px; font-size: 0.77rem; font-weight: 600; }
.lg-footer { display: flex; justify-content: flex-end; align-items: center; gap: 8px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border); }

/* Menu */
#view-menu.active { display: block; }
.menu-hero { max-width: 980px; margin: 26px auto 24px; }
.menu-hero h1 { font-size: clamp(1.7rem, 1.3rem + 1.6vw, 2.25rem); letter-spacing: -0.03em; margin: 0 0 8px; }
.menu-hero p { color: var(--muted); margin: 0 0 14px; line-height: 1.5; max-width: 580px; }
.engine-pill { display: inline-block; font-size: 0.82rem; padding: 5px 12px; border-radius: 99px; background: var(--panel-2); border: 1px solid var(--border); color: var(--muted); }
.engine-pill.ok { color: #6ee7a0; border-color: rgba(46,160,67,0.5); }
.engine-pill.err { color: #ff9a9a; border-color: var(--danger); }
.menu-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 16px; max-width: 980px; margin: 0 auto; }
.menu-card { flex-direction: column; align-items: flex-start; text-align: left; gap: 6px; padding: 18px; border-radius: 14px; background: var(--panel); border: 1px solid var(--border); white-space: normal; font-weight: 400; }
.menu-card:hover:not(:disabled) { border-color: var(--accent); background: var(--panel-2); }
.menu-card h2 { margin: 8px 0 0; font-size: 1.08rem; font-weight: 700; }
.menu-card p { margin: 0; color: var(--muted); font-size: 0.88rem; line-height: 1.45; }
.menu-card .meta { margin-top: 4px; font-size: 0.8rem; color: #8cb4ff; min-height: 1.2em; }
.menu-ico { display: flex; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); }
.menu-ico > span { width: 56px; height: 56px; display: flex; align-items: center; justify-content: center; }
.menu-ico > span:nth-child(odd) { background: var(--sq-light); }
.menu-ico > span:nth-child(even) { background: var(--sq-dark); }
.menu-ico svg { width: 46px; height: 46px; }
.menu-extra { display: flex; gap: 10px; flex-wrap: wrap; max-width: 980px; margin: 18px auto 0; align-items: center; }
.menu-hint { color: var(--muted); font-size: 0.8rem; margin-inline-start: auto; }
.turn-note { font-size: 0.78rem; color: var(--muted); margin: -2px 0 6px; }
a.menu-card { text-decoration: none; color: inherit; display: flex; }

/* Grounded Coach Interactive Chips & Transparency Panel (Ide 2 & 3) */
.coach-ref {
  display: inline-flex; align-items: center; gap: 2px;
  font-family: ui-monospace, monospace; font-weight: 800; font-size: 0.93em;
  padding: 0 5px; margin: 0 1px; border-radius: 5px; min-block-size: auto;
  background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.18);
  color: var(--ref-col, #93c5fd); cursor: pointer;
}
.coach-ref:hover, .coach-ref:focus-visible, .coach-ref.active {
  background: rgba(79,140,255,0.24); border-color: var(--ref-col, #60a5fa); outline: none;
}
.coach-why-panel {
  margin-top: 4px; padding: 7px 9px; border-radius: 8px;
  background: rgba(15,17,23,0.68); border: 1px solid var(--border);
  font-size: 0.74rem; line-height: 1.4; display: flex; flex-direction: column; gap: 4px;
}
.why-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr)); gap: 4px 10px; }
.why-kv { display: flex; flex-direction: column; background: rgba(255,255,255,0.03); padding: 3px 6px; border-radius: 5px; }
.why-k { font-size: 0.66rem; color: var(--muted); font-weight: 600; }
.why-v { font-family: ui-monospace, monospace; font-weight: 700; font-size: 0.76rem; color: var(--text); }

/* Puzzle & Mistake Trainer View (#view-train) */
.tr-hub { background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 12px 14px; box-shadow: 0 10px 30px rgba(0,0,0,0.32); display: flex; flex-direction: column; gap: 10px; min-inline-size: 0; }
@media (min-width: 1020px) { .tr-hub { min-height: clamp(500px, calc(100dvh - 60px), 890px); max-height: clamp(500px, calc(100dvh - 60px), 890px); } }
.pz-tablist { display: flex; flex-wrap: nowrap; gap: 4px; overflow-x: auto; scrollbar-width: none; border-bottom: 1px solid var(--border); padding-bottom: 2px; scroll-snap-type: inline proximity; }
.pz-tablist::-webkit-scrollbar { display: none; }
.pz-tab { position: relative; flex: none; scroll-snap-align: start; background: transparent; border: none; color: var(--muted); padding: 7px 12px 9px; min-block-size: 34px; font-size: 0.83rem; font-weight: 700; border-radius: 8px 8px 0 0; cursor: pointer; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.pz-tab:hover { color: var(--text); background: rgba(255,255,255,0.04); }
.pz-tab:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
.pz-tab[aria-selected="true"] { color: var(--text); background: rgba(79,140,255,0.09); }
.pz-tab[aria-selected="true"]::after { content: ""; position: absolute; inset: auto 6px 0; border-block-end: 3px solid var(--accent); }
.pz-panel-body { display: flex; flex-direction: column; gap: 9px; flex: 1; min-height: 0; }
.pz-panels-wrap { display: flex; flex-direction: column; flex: 1; min-height: 0; }
.pz-panels-wrap > [role="tabpanel"]:not([hidden]) { display: flex; flex-direction: column; flex: 1; min-height: 0; }
.tr-stats-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 7px; }
@media (max-width: 620px) { .tr-stats-grid { grid-template-columns: repeat(2, 1fr); } }
.tr-stat { background: var(--bg); border: 1px solid var(--border); border-radius: 9px; padding: 6px 9px; display: flex; flex-direction: column; gap: 1px; }
.tr-stat-v { font-family: ui-monospace, monospace; font-size: 1.05rem; font-weight: 800; color: var(--text); display: flex; align-items: baseline; gap: 5px; }
.tr-stat-k { font-size: 0.69rem; color: var(--muted); font-weight: 600; }
.pz-delta { font-size: 0.72rem; font-weight: 800; }
.pz-delta.up { color: #4ade80; }
.pz-delta.dn { color: #f87171; }
.pz-spark { width: 100%; height: 26px; display: block; margin-top: 2px; }
.tr-filters { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.tr-filters select { padding: 4px 8px; min-block-size: 28px; font-size: 0.77rem; border-radius: 8px; }
.tr-flt-btn { padding: 4px 10px; min-block-size: 28px; font-size: 0.76rem; border-radius: 99px; background: var(--bg); border: 1px solid var(--border); color: var(--muted); }
.tr-flt-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }
.tr-puzzle-card { background: var(--bg); border: 1px solid var(--border); border-radius: 11px; padding: 11px 13px; display: flex; flex-direction: column; gap: 8px; }
.tr-box-pill { font-size: 0.71rem; font-weight: 700; padding: 2px 8px; border-radius: 99px; background: rgba(79,140,255,0.16); color: #93c5fd; border: 1px solid rgba(79,140,255,0.35); margin-left: auto; white-space: nowrap; }
.pz-theme-pill { font-size: 0.71rem; font-weight: 700; padding: 2px 8px; border-radius: 99px; background: rgba(168,85,247,0.16); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.35); white-space: nowrap; }
.pz-theme-pill.sac { background: rgba(11,126,116,0.22); color: #2dd4bf; border-color: rgba(45,212,191,0.45); }
.pz-steps-bar { display: flex; align-items: center; gap: 6px; font-size: 0.76rem; color: var(--muted); }
.pz-step-dot { width: 10px; height: 10px; border-radius: 99px; background: var(--border); border: 1px solid rgba(255,255,255,0.16); display: inline-block; }
.pz-step-dot.done { background: #22c55e; border-color: #4ade80; }
.pz-step-dot.cur { background: var(--accent); border-color: #93c5fd; box-shadow: 0 0 0 2px rgba(79,140,255,0.28); }
.pz-step-dot.fail { background: #ef4444; border-color: #f87171; }
.pz-rush-hud { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 7px; }
@media (max-width: 620px) { .pz-rush-hud { grid-template-columns: repeat(2, 1fr); } }
.pz-rush-timer.low { color: #f87171; }
.pz-rush-hist { display: flex; flex-wrap: wrap; gap: 5px; max-height: 150px; overflow-y: auto; }
.pz-rush-chip { min-inline-size: 32px; min-block-size: 28px; padding: 3px 8px; border-radius: 7px; font-family: ui-monospace, monospace; font-size: 0.75rem; font-weight: 800; border: 1px solid var(--border); cursor: pointer; }
.pz-rush-chip.ok { background: rgba(34,197,94,0.16); color: #4ade80; border-color: rgba(74,222,128,0.4); }
.pz-rush-chip.bad { background: rgba(239,68,68,0.16); color: #f87171; border-color: rgba(248,113,113,0.4); }
.pz-custom-form { background: rgba(79,140,255,0.06); border: 1px solid rgba(79,140,255,0.3); border-radius: 10px; padding: 9px 11px; display: none; flex-direction: column; gap: 7px; }
.pz-custom-form.show { display: flex; }
.tr-queue-wrap { flex: 1; min-height: 110px; overflow-y: auto; display: flex; flex-direction: column; gap: 5px; padding-right: 2px; }
.tr-q-row { display: flex; align-items: center; gap: 8px; width: 100%; text-align: left; background: rgba(255,255,255,0.03); border: 1px solid var(--border); border-radius: 8px; padding: 6px 9px; font-size: 0.77rem; font-weight: 500; justify-content: flex-start; min-block-size: 32px; }
.tr-q-row.active { border-color: var(--accent); background: rgba(79,140,255,0.12); }
.tr-q-meta { margin-left: auto; font-family: ui-monospace, monospace; font-size: 0.71rem; color: var(--muted); white-space: nowrap; }

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; }
}
@media (forced-colors: active) {
  .cls-badge, .sq-badge { forced-color-adjust: auto; border: 1px solid CanvasText; }
  button, .card, .sc-card, .coach-card { border: 1px solid ButtonText; }
  .pz-tab[aria-selected="true"]::after { border-block-end-color: Highlight; }
  .eval-vbar-fill { background: Highlight; }
}
</style>
</head>
<body>

<header class="navbar">
  <button type="button" class="brand" onclick="switchTab('menu')" title="Kembali ke menu utama">
    <span>♞ Patricia Chess Suite</span>
    <span class="badge">UCI Engine</span>
  </button>
  <nav class="nav-tabs" aria-label="Mode Utama">
    <button type="button" class="nav-btn active" id="tab-menu" onclick="switchTab('menu')">🏠 Menu</button>
    <button type="button" class="nav-btn" id="tab-scan" onclick="switchTab('scan')">📸 Screenshot</button>
    <button type="button" class="nav-btn" id="tab-play" onclick="switchTab('play')">⚔️ Main vs AI</button>
    <button type="button" class="nav-btn" id="tab-1v1" onclick="switchTab('1v1')">👥 Analisa</button>
    <button type="button" class="nav-btn" id="tab-train" onclick="switchTab('train')">🧩 Puzzle <span class="nav-badge" id="nav-due-badge" style="display:none">0</span></button>
    <button type="button" class="nav-btn" id="tab-guess" onclick="switchTab('guess')">🔮 Tebak Langkah</button>
    <button type="button" class="nav-btn" id="tab-rep" onclick="switchTab('rep')">📚 Repertoire</button>
  </nav>
  <div class="nav-tools">
    <select id="engine-sel" aria-label="Pilih Engine UCI" title="Pilih Engine UCI (Default: CSTal 2.07 · Secondary: Patricia)" onchange="switchEngine(this.value)">
      <option value="cstal">⚔️ CSTal 2.07 (Default)</option>
      <option value="patricia">♞ Patricia (Secondary)</option>
    </select>
    <select id="theme-sel" aria-label="Tema papan" title="Tema papan" onchange="applyTheme(this.value)">
      <option value="green">Hijau</option><option value="brown">Cokelat</option><option value="blue">Biru</option>
      <option value="gray">Abu-abu</option><option value="pink">Merah muda</option><option value="night">Malam</option>
    </select>
    <button type="button" id="snd-btn" aria-label="Suara" title="Suara" onclick="toggleSound()">🔊</button>
      <button type="button" id="audio-coach-btn" aria-label="Audio Coach" title="Audio Coach Bahasa Indonesia" onclick="toggleAudioCoach()">🎙️</button>
    <button type="button" onclick="openPgn('online')">🌐 Chess.com / PGN</button>
  </div>
</header>

<main class="container">

  <!-- ==================== MENU UTAMA ==================== -->
  <section class="view active" id="view-menu">
    <div class="menu-hero">
      <h1>Patricia Chess Suite</h1>
      <p>Chess System Tal (CSTal 2.07) sebagai engine utama &amp; Patricia sebagai opsi sekunder — analisis screenshot, lawan AI, asah taktik Puzzle &amp; Rush, atau review game dengan Akurasi %, Game Rating, dan 11 klasifikasi langkah.</p>
      <span class="engine-pill" id="engine-pill">⏳ Memuat engine…</span>
    </div>
    <div class="menu-grid">
      <button type="button" class="menu-card" onclick="switchTab('scan')">
        <div class="menu-ico" id="ico-scan"></div>
        <h2>Analisis Screenshot</h2>
        <p>Tempel screenshot dari lichess, chess.com, atau tema bidak apa pun. <span class="eng-short">CSTal 2.07</span> membaca papan dan menyarankan jalur terbaik.</p>
        <span class="meta"></span>
      </button>
      <button type="button" class="menu-card" onclick="switchTab('play')">
        <div class="menu-ico" id="ico-play"></div>
        <h2>Main vs <span class="eng-short">CSTal 2.07</span></h2>
        <p>Lima level, timer, undo, saran langkah, menyerah, dan tawar remis. Setelah selesai, review akurasi &amp; rating game-nya.</p>
        <span class="meta" id="menu-meta-play"></span>
      </button>
      <button type="button" class="menu-card" onclick="switchTab('1v1')">
        <div class="menu-ico" id="ico-1v1"></div>
        <h2>1 vs 1 &amp; Papan Analisa</h2>
        <p>Main berdua, analisa Multi-PV live, pembukaan ECO, serta Review Game dengan Akurasi, Rentang Rating &amp; Penjelasan Taktis.</p>
        <span class="meta" id="menu-meta-1v1"></span>
      </button>
      <button type="button" class="menu-card" onclick="switchTab('train')">
        <div class="menu-ico" id="ico-train"></div>
        <h2>Puzzle &amp; Latihan Taktis</h2>
        <p>48+ puzzle multi-langkah ber-Rating Elo, Puzzle Rush, Puzzle Harian Lichess, serta Spaced Repetition kesalahan game Anda sendiri.</p>
        <span class="meta" id="menu-meta-train"></span>
      </button>
    </div>
    <div class="menu-extra">
      <button type="button" class="primary" onclick="openPgn('online')">🌐 Muat Game Chess.com / Lichess</button>
      <button type="button" onclick="openPgn('pgn')">📄 Impor / Ekspor PGN</button>
      <button type="button" onclick="openEditor()">✏️ Editor Posisi</button>
      <span class="menu-hint">Tekan 1–4 untuk membuka mode</span>
    </div>
      <div id="insights-wrap" style="display:none">
        <div class="card" style="margin-top:12px">
          <div class="card-title">📊 Wawasan Permainan</div>
          <div id="insights-loading" class="muted" style="padding:8px">Memuat statistik...</div>
          <div id="insights-outcomes" style="display:none">
            <div class="ins-outcome-row" id="ins-outcome-bar"></div>
            <div class="ins-eco-grid" id="ins-eco-grid"></div>
          </div>
        </div>
      </div>
  </section>

  <!-- ==================== TAB 1: ANALISIS SCREENSHOT ==================== -->
  <section class="view" id="view-scan">
    <div class="card">
      <div class="card-title">
        <span>1. Upload / Paste Screenshot</span>
        <small class="muted" style="font-weight:400">Ctrl+V di mana saja</small>
      </div>
      <div class="dropzone" onclick="$('file').click()">
        <div>📥 <b>Tempel Screenshot (Ctrl+V)</b>, Drag &amp; Drop, atau Klik untuk Pilih Gambar</div>
        <input type="file" id="file" accept="image/*" style="display:none">
      </div>
      <canvas id="cv" width="460" height="320"></canvas>
      <div style="font-size:0.78rem;color:var(--muted);margin-top:6px">
        💡 Kotak merah otomatis mengunci kisi papan. Jika meleset, <b>drag kotak merah manual</b> di sekeliling papan.
      </div>
      <div class="row-ctl" style="margin-top:12px">
        <span>Saya main:</span>
        <button type="button" id="bw" onclick="scanSide('w')">♔ Putih</button>
        <button type="button" id="bb" onclick="scanSide('b')">♚ Hitam</button>
        <button type="button" id="ba" class="active-pill" onclick="scanSide('auto')" title="Tampilan papan mengikuti arah gambar">⟳ Sesuai gambar</button>
      </div>
      <div class="row-ctl">
        <label for="scan-depth">Depth:</label>
        <select id="scan-depth" onchange="if($('scan-fen').value.trim())runScan(true)">
          <option value="6">6 (Kilat)</option>
          <option value="8" selected>8 (Cepat · Default)</option>
          <option value="10">10</option>
          <option value="12">12</option>
          <option value="14">14</option>
          <option value="16">16</option>
          <option value="0">Penuh (Waktu)</option>
        </select>
        <label for="scan-mpv">Jalur:</label>
        <select id="scan-mpv" onchange="if($('scan-fen').value.trim())runScan(true)">
          <option value="1" selected>1 (Default)</option>
          <option value="2">2 jalur</option>
          <option value="3">3 jalur</option>
          <option value="4">4 jalur</option>
          <option value="5">5 jalur</option>
        </select>
        <label for="scan-time">Maks:</label>
        <select id="scan-time">
          <option value="0.5">0,5 dtk</option>
          <option value="1" selected>1 dtk</option>
          <option value="2">2 dtk</option>
          <option value="5">5 dtk</option>
          <option value="10">10 dtk</option>
        </select>
        <label for="scan-turn">Giliran jalan:</label>
        <select id="scan-turn"><option value="w">Putih</option><option value="b">Hitam</option></select>
      </div>
      <div class="row-ctl">
        <label for="scan-flip" title="Hanya mengatur cara membaca gambar. Biarkan Otomatis kecuali hasil deteksi terbalik.">Deteksi arah:</label>
        <select id="scan-flip" onchange="if(scanBlob){scanEdited=false;runScan(false);}">
          <option value="auto">Otomatis</option>
          <option value="no">Putih di Bawah</option>
          <option value="yes">Hitam di Bawah</option>
        </select>
      </div>
      <div class="row-ctl">
        <label for="scan-swap" title="Untuk tema bidak khusus: bidak yang lebih terang dianggap Putih. Ubah bila terbalik.">Warna bidak:</label>
        <select id="scan-swap" onchange="scanEdited=false">
          <option value="no">Terang = Putih</option>
          <option value="yes">Terang = Hitam</option>
        </select>
        <div style="margin-left:auto;display:flex;gap:6px">
          <button type="button" onclick="scanEdited=false;runScan(false)" title="Baca ulang gambar dari awal">🔄 Deteksi Ulang</button>
          <button class="primary" onclick="runScan(scanEdited)">🔍 Analisis</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>2. Hasil Deteksi &amp; Saran <span class="eng-short">CSTal 2.07</span></span>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" onclick="swapScanTurn()">⇄ Giliran</button>
          <button type="button" onclick="rotateScanFen()" title="Putar posisi 180° bila hasil deteksi terbalik">🔃 Balik 180°</button>
          <button type="button" onclick="resetScanEdits()" title="Kembalikan ke hasil deteksi awal">↩️ Reset Edit</button>
          <button type="button" onclick="saveCurrentAsPuzzle('scan')" title="Simpan posisi ini ke Bank Puzzle Custom">🧩 Jadikan Puzzle</button>
          <button type="button" class="primary" onclick="open1v1({start:$('scan-fen').value, flip:scanFlipped})">👥 Buka di Analisa</button>
        </div>
      </div>

      <div id="scan-msg" class="status-banner" style="display:none"></div>
      <div id="scan-eval" class="eval-box" style="display:none"></div>

      <div class="board-shell">
        <div class="board-wrap">
          <div id="scan-bd" class="board-grid"></div>
          <svg id="scan-ar" class="arrow-svg" viewBox="0 0 8 8"></svg>
        </div>
      </div>

      <div style="margin-top:12px;font-size:0.82rem;color:var(--muted)">
        🛠️ <b>Koreksi Cepat (Opsional):</b> pilih alat di bawah lalu klik kotaknya di papan:
      </div>
      <div class="palette" id="scan-pal"></div>

      <div class="row-ctl">
        <input type="text" id="scan-fen" placeholder="FEN hasil deteksi akan muncul di sini..." onkeydown="if(event.key==='Enter')runScan(true)">
        <button onclick="copyText($('scan-fen').value)">📋</button>
        <button class="primary" onclick="runScan(true)">Analisis FEN</button>
      </div>
    </div>
  </section>

  <!-- ==================== TAB 2: MAIN VS AI ==================== -->
  <section class="view" id="view-play">
    <div class="play-board-col">
      <div class="pl-bar" id="play-bar-top"></div>
      <div class="board-shell">
        <div class="board-wrap">
          <div id="play-bd" class="board-grid"></div>
          <svg id="play-ar" class="arrow-svg" viewBox="0 0 8 8"></svg>
          <div id="play-promo" class="promo-modal"><div class="promo-card" id="play-promo-btns"></div></div>
        </div>
      </div>
      <div class="pl-bar" id="play-bar-bot"></div>
    </div>

    <div class="card play-hub">
      <div class="card-title" style="margin-bottom:2px">
        <span>⚔️ Main vs <span class="eng-short">CSTal 2.07</span></span>
        <span id="play-turn-badge" style="font-size:0.8rem;color:var(--accent)"></span>
      </div>
      <div id="play-status" class="status-banner" aria-live="polite">Memuat permainan...</div>
      <div id="play-review-cta" class="row-ctl" style="display:none;margin-top:0"></div>
      <div id="play-hint-box" class="eval-box" style="display:none"></div>
      <div id="play-chat" class="bot-chat" style="display:none">
        <div class="bot-chat-header">
          <span>♞ <span class="eng-short">CSTal 2.07</span></span>
          <button type="button" class="sm" onclick="$('play-chat').style.display='none'" aria-label="Tutup chat">✕</button>
        </div>
        <div id="bot-chat-msgs" class="bot-chat-msgs"></div>
      </div>

      <div class="row-ctl">
        <label>Warna:</label>
        <select id="play-side" onchange="newBotGame()">
          <option value="w">♔ Putih (Jalan Duluan)</option>
          <option value="b">♚ Hitam</option>
          <option value="r">🎲 Acak</option>
        </select>
        <label>Level:</label>
        <select id="play-lv" onchange="store.set('lv',this.value)">
          <option value="1">Level 1 · Pemula</option>
          <option value="2">Level 2 · Santai</option>
          <option value="3" selected>Level 3 · Menengah</option>
          <option value="4">Level 4 · Kuat</option>
          <option value="5">Level 5 · Maksimal</option>
        </select>
      </div>
      <div class="row-ctl">
        <label>Timer:</label>
        <select id="play-clock" onchange="store.set('pclock',this.value)" title="Berlaku mulai Game Baru">
          <option value="0">Tanpa timer</option><option value="60+0">1 menit</option><option value="180+0">3 menit</option>
          <option value="180+2">3 menit + 2 dtk</option><option value="300+0">5 menit</option>
          <option value="600+0">10 menit</option><option value="900+10">15 menit + 10 dtk</option>
        </select>
        <span class="muted" style="font-size:0.75rem">berlaku mulai Game Baru</span>
      </div>
      <div class="row-ctl">
        <button class="sm primary" onclick="newBotGame()">🔄 Game Baru</button>
        <button class="sm" onclick="undoBotMove()">↶ Undo</button>
        <button class="sm" onclick="askBotHint()">💡 Saran</button>
        <button class="sm" onclick="botOfferDraw()">🤝 Remis</button>
        <button class="sm danger" onclick="botResign()">🏳️ Menyerah</button>
      </div>
      <div class="row-ctl">
        <button type="button" id="blindfold-btn" onclick="toggleBlindfold()" title="Mode Catur Buta">👁️ Catur Buta</button>
      </div>
      <div class="row-ctl">
        <button class="sm" onclick="openBotIn1v1(true)">📊 Review Game</button>
        <button class="sm" onclick="openBotIn1v1(false)">🔍 Analisa Posisi</button>
        <button class="sm" onclick="openPgn('pgn')">📄 PGN</button>
      </div>

      <div style="margin:2px 0 0;font-weight:600;font-size:0.8rem;color:var(--muted)">Riwayat Langkah <span style="font-weight:400">(klik langkah untuk meninjau)</span></div>
      <div id="play-moves" class="move-list"></div>
      <div class="nav-ctl">
        <button class="sm" onclick="navStep('play','start')" title="Awal (↑)">⏮</button>
        <button class="sm" onclick="navStep('play','prev')" title="Mundur (←)">◀</button>
        <button class="sm" onclick="navStep('play','next')" title="Maju (→)">▶</button>
        <button class="sm" onclick="navStep('play','end')" title="Terkini (↓)">⏭</button>
        <button class="sm" onclick="flipView('play')" title="Putar papan (F)">⟲</button>
      </div>
    </div>
  </section>

  <!-- ==================== TAB 3: 1 VS 1 & PAPAN ANALISA ==================== -->
  <section class="view" id="view-1v1">
    <div class="v1-board-col">
      <div class="pl-bar" id="v1-bar-top"></div>
      <div class="board-shell">
        <div class="eval-vbar" id="v1-evbar" title="Evaluasi Putih vs Hitam">
          <div class="eval-vbar-fill" id="v1-bar"></div>
          <span class="ev-b" id="v1-bar-b"></span>
          <span class="ev-w" id="v1-bar-txt">0.0</span>
        </div>
        <div class="board-wrap">
          <div id="v1-bd" class="board-grid"></div>
          <svg id="v1-ar" class="arrow-svg" viewBox="0 0 8 8"></svg>
          <div id="v1-promo" class="promo-modal"><div class="promo-card" id="v1-promo-btns"></div></div>
        </div>
      </div>
      <div class="pl-bar" id="v1-bar-bot"></div>
      <div class="kbd-hint" style="margin-top:2px">← → langkah · Home / End awal/akhir · F putar papan</div>
    </div>

    <div class="analysis-hub">
      <div class="an-head">
        <div class="an-title-row">
          <h2><span aria-hidden="true">📋</span> Analisa Game</h2>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <div id="v1-opening" class="opening-pill" style="display:none"></div>
            <button type="button" class="sm" id="v1-cfg-btn" aria-expanded="false" onclick="toggleV1Cfg()" title="Pengaturan depth, jalur analisa, review, timer &amp; FEN">⚙ d8 · 1 jalur</button>
          </div>
        </div>
        <div id="v1-meta-strip" class="an-meta-strip">
          <span><b>Site :</b> Lokal</span>
          <span><b>Date :</b> Hari ini</span>
          <span><b>Result :</b> Posisi Analisa</span>
        </div>
        <div class="an-actions">
          <div class="an-actions-grp">
            <button type="button" class="sm primary" onclick="openPgn('online')">🌐 Muat Game</button>
            <button type="button" class="sm" id="v1-review-btn" onclick="run1v1Review()">📊 Analisis Game</button>
            <button type="button" class="sm" id="v1-retry-btn" style="display:none" onclick="startRetry()">🧪 Perbaiki</button>
          </div>
          <div class="an-actions-grp">
            <div class="turn-seg" role="group" aria-label="Pilih siapa yang jalan">
              <span class="turn-seg-lbl">Jalan:</span>
              <button type="button" id="v1-turn-w" aria-pressed="true" onclick="v1SetTurn('w')" title="Set Putih yang melangkah dari posisi ini">♔ Putih</button>
              <button type="button" id="v1-turn-b" aria-pressed="false" onclick="v1SetTurn('b')" title="Set Hitam yang melangkah dari posisi ini">♚ Hitam</button>
            </div>
            <button type="button" class="sm" id="v1-edit-btn" aria-pressed="false" onclick="toggleV1Edit()" title="Ubah posisi bidak di papan secara langsung">✏️ Ubah Posisi</button>
            <button type="button" class="sm" id="v1-threat-btn" aria-pressed="false" onclick="toggleThreat()" title="Tampilkan ancaman terkuat lawan jika giliran dilewat (X)">⚠️ Ancaman</button>
            <button type="button" class="sm" onclick="saveCurrentAsPuzzle('1v1')" title="Simpan posisi saat ini menjadi Puzzle Custom">🧩 Jadikan Puzzle</button>
          </div>
        </div>
      </div>

      <div style="display:flex;gap:6px;align-items:center;flex:none">
        <div id="v1-status" class="status-banner" aria-live="polite" style="flex:1">Giliran: Putih</div>
        <button type="button" class="sm" id="v1-sub-back" style="display:none;flex:none" onclick="exitSubToMain()" title="Kembali ke jalur utama (Esc)">◀ Utama</button>
        <button type="button" class="sm primary" id="v1-continue" style="display:none;flex:none" onclick="v1Continue()">⤴ Lanjut dari sini</button>
      </div>
      <div id="v1-dtz-row" style="display:none" class="dtz-row">
        <span id="v1-dtz-badge" class="dtz-badge">—</span>
        <span class="muted" style="font-size:0.75rem">Tablebase Syzygy</span>
      </div>

      <div id="v1-editor-bar" class="v1-editor-bar" role="region" aria-label="Editor posisi papan">
        <div class="an-title-row">
          <span style="font-weight:700;font-size:0.81rem">🛠️ Edit Posisi — klik / seret bidak di papan (klik kanan untuk hapus)</span>
          <div style="display:flex;gap:4px;flex-wrap:wrap">
            <button type="button" class="sm" onclick="v1EditPreset('start')">♟️ Awal</button>
            <button type="button" class="sm" onclick="v1EditPreset('clear')">⬜ Kosong</button>
            <button type="button" class="sm" onclick="v1EditPreset('flip180')" title="Putar posisi papan 180 derajat">⇅ Balik 180°</button>
            <button type="button" class="sm" onclick="cancelV1Edit()">✕ Batal</button>
            <button type="button" class="sm primary" onclick="applyV1Edit()">✅ Terapkan</button>
          </div>
        </div>
        <div class="palette" id="v1-edit-pal"></div>
        <div class="v1-castling-grp">
          <span>Hak Rokade:</span>
          <label><input type="checkbox" id="v1-ck-K" onchange="v1EditSyncCastle()"> Putih O-O</label>
          <label><input type="checkbox" id="v1-ck-Q" onchange="v1EditSyncCastle()"> Putih O-O-O</label>
          <label><input type="checkbox" id="v1-ck-k" onchange="v1EditSyncCastle()"> Hitam O-O</label>
          <label><input type="checkbox" id="v1-ck-q" onchange="v1EditSyncCastle()"> Hitam O-O-O</label>
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="v1-edit-fen" class="visually-hidden">Edit FEN langsung</label>
          <input type="text" id="v1-edit-fen" placeholder="Edit FEN langsung..." onkeydown="if(event.key==='Enter')loadV1EditFenInput()">
          <button type="button" class="sm" onclick="copyText($('v1-edit-fen').value)" title="Salin FEN">📋</button>
          <button type="button" class="sm" onclick="loadV1EditFenInput()">Muat FEN</button>
        </div>
      </div>

      <div id="v1-cfg-drawer" class="v1-cfg-drawer" role="region" aria-label="Pengaturan analisa">
        <div class="row-ctl" style="margin:0">
          <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input type="checkbox" id="v1-auto" checked onchange="run1v1Analysis()"> Analisa Live</label>
          <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input type="checkbox" id="v1-arrow" checked onchange="render1v1()"> Panah Saran</label>
          <label style="display:flex;align-items:center;gap:5px;cursor:pointer"><input type="checkbox" id="v1-autoflip"> Auto-putar (1v1)</label>
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="v1-depth">Depth:</label>
          <select id="v1-depth" onchange="run1v1Analysis()">
            <option value="6">6 (Kilat)</option>
            <option value="8" selected>8 (Cepat)</option>
            <option value="10">10</option>
            <option value="12">12</option>
            <option value="14">14</option>
            <option value="16">16</option>
            <option value="0">Penuh (Waktu)</option>
          </select>
          <label for="v1-mpv">Jalur:</label>
          <select id="v1-mpv" onchange="run1v1Analysis()">
            <option value="1" selected>1 (Default)</option>
            <option value="2">2 jalur</option>
            <option value="3">3 jalur</option>
            <option value="4">4 jalur</option>
            <option value="5">5 jalur</option>
          </select>
          <label for="v1-time">Maks:</label>
          <select id="v1-time" onchange="run1v1Analysis()">
            <option value="0.5">0,5 dtk</option><option value="1" selected>1 dtk</option>
            <option value="2">2 dtk</option><option value="5">5 dtk</option>
          </select>
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="v1-rdepth">Review Depth:</label>
          <select id="v1-rdepth">
            <option value="6">6 (Kilat)</option>
            <option value="8" selected>8 (Cepat)</option>
            <option value="10">10 (Teliti)</option>
            <option value="12">12</option>
            <option value="0">Penuh (Waktu)</option>
          </select>
          <label for="v1-rtime">Maks/langkah:</label>
          <select id="v1-rtime">
            <option value="0.15">0,15 dtk</option>
            <option value="0.5" selected>0,5 dtk</option>
            <option value="1.0">1,0 dtk</option>
          </select>
          <label for="v1-rstrict" title="Atur seberapa ketat ambang kesalahan Review">Ketegasan:</label>
          <select id="v1-rstrict" onchange="onStrictChange()">
            <option value="lenient">Longgar</option>
            <option value="standard" selected>Standar</option>
            <option value="strict">Ketat</option>
          </select>
        </div>
        <div class="row-ctl" style="margin:0;justify-content:space-between">
          <div style="display:flex;align-items:center;gap:6px">
            <label for="v1-clock">Timer 1v1:</label>
            <select id="v1-clock" onchange="clockInit('v1',this.value)">
              <option value="0" selected>Tanpa timer</option><option value="60+0">1 menit</option><option value="180+0">3 menit</option>
              <option value="180+2">3 menit + 2 dtk</option><option value="300+0">5 menit</option><option value="600+0">10 menit</option>
            </select>
          </div>
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer" title="Otomatis simpan Miss/Mistake/Blunder ke Bank Latihan SQLite setelah review selesai">
            <input type="checkbox" id="v1-autosave" checked onchange="store.set('autosave_mistakes',this.checked?'1':'0')"> Auto-simpan ke Latihan
          </label>
        </div>
        <div class="row-ctl" style="margin:0">
          <input type="text" id="v1-fen" aria-label="FEN Posisi" placeholder="Tempel FEN di sini..." onkeydown="if(event.key==='Enter')open1v1({start:this.value})">
          <button type="button" class="sm" onclick="copyText($('v1-fen').value)" title="Salin FEN">📋</button>
          <button type="button" class="sm primary" onclick="open1v1({start:$('v1-fen').value})">Muat FEN</button>
        </div>
      </div>

      <div id="v1-prog-wrap" class="prog-wrap">
        <div class="row-ctl" style="margin:0;justify-content:space-between">
          <span id="v1-prog-txt" class="muted" style="font-size:0.8rem">Menganalisis…</span>
          <button type="button" class="sm danger" id="v1-review-cancel" onclick="cancel1v1Review()">✕ Batal</button>
        </div>
        <progress id="v1-prog" max="100" value="0"></progress>
      </div>
      <div id="v1-review-sum" class="muted" style="font-size:0.8rem;flex:none"></div>

      <div id="v1-coach" class="coach-card" style="display:none"></div>

      <div id="v1-graph-wrap" class="graph-wrap" style="display:none">
        <div id="v1-graph" title="Klik atau arahkan kursor pada grafik"></div>
        <div id="v1-graph-tip" class="graph-tip"></div>
      </div>

      <div id="v1-mid-grid" class="an-mid-grid no-review">
        <div id="v1-scorecards" class="scorecards"></div>
        <div id="v1-eval" class="eval-box">Menganalisis posisi...</div>
      </div>

      <div class="an-split-body">
        <div class="an-moves-pane">
          <div id="v1-moves" class="move-list"></div>
          <div id="v1-ann-bar" class="ann-bar" title="Beri simbol &amp; komentar pada langkah yang sedang dipilih">
            <span id="v1-ann-lbl" class="ann-move-lbl">Awal</span>
            <select id="v1-nag-sel" aria-label="Simbol anotasi langkah" onchange="saveMoveAnn()">
              <option value="">Simbol</option>
              <option value="!!">!! Brilian</option>
              <option value="!">! Bagus</option>
              <option value="!?">!? Menarik</option>
              <option value="?!">?! Ragu</option>
              <option value="?">? Salah</option>
              <option value="??">?? Blunder</option>
              <option value="+-">+- Putih menang</option>
              <option value="±">± Putih unggul</option>
              <option value="+=">+= Putih sedikit+</option>
              <option value="=">= Seimbang</option>
              <option value="∞">∞ Rumit</option>
              <option value="=+">=+ Hitam sedikit+</option>
              <option value="∓">∓ Hitam unggul</option>
              <option value="-+">-+ Hitam menang</option>
            </select>
            <input type="text" id="v1-note-inp" placeholder="Komentar langkah ini..." onchange="saveMoveAnn()" onkeydown="if(event.key==='Enter'){saveMoveAnn();this.blur();}">
          </div>
        </div>
        <div class="an-right-pane">
          <div class="right-tabs" role="tablist" aria-label="Panel Analisa Kanan">
            <button type="button" id="v1-rtab-review" class="active" aria-selected="true" onclick="switchRightTab('review')">📊 Review</button>
            <button type="button" id="v1-rtab-explorer" aria-selected="false" onclick="switchRightTab('explorer')">📖 Explorer</button>
          </div>
          <div id="v1-review-panel" class="review-panel">
            <div class="review-empty-cta">
              <div>📊 Jalankan <b>Analisis Game</b> untuk menghitung <b>Accuracy %</b>, perkiraan <b>Game Rating</b>, grafik evaluasi, dan tabel rincian 11 klasifikasi langkah (<i>Splendid</i> hingga <i>Blunder</i>).</div>
              <button type="button" class="sm primary" onclick="run1v1Review()">📊 Hitung Akurasi &amp; Rating</button>
            </div>
            <div class="cls-scroll review-active-only">
            <table class="cls-table">
              <caption class="visually-hidden">Rincian 10 klasifikasi langkah Putih dan Hitam</caption>
              <thead>
                <tr>
                  <th scope="col" class="cls-cnt-cell" id="v1-th-w">Putih</th>
                  <th scope="col">Klasifikasi</th>
                  <th scope="col" class="cls-cnt-cell" id="v1-th-b">Hitam</th>
                </tr>
              </thead>
              <tbody id="v1-cls-body"></tbody>
            </table>
            <div id="v1-phases" class="phase-grid"></div>
          <div id="v1-aggression-row" class="aggression-row" style="display:none">
            <span class="agg-label">⚔️ Agresivitas:</span>
            <div class="agg-bar-wrap"><div id="v1-agg-bar" class="agg-bar-fill" style="width:0%"></div></div>
            <span id="v1-agg-score" class="agg-score">0%</span>
          </div>
          </div>
          </div>
          <div id="v1-explorer-panel" class="explorer-panel" style="display:none">
            <div class="exp-ctrl">
              <select id="v1-exp-db" aria-label="Sumber Opening Explorer" onchange="onExplorerDbChange()">
                <option value="eco">📖 Teori ECO Lokal (Offline)</option>
                <option value="personal">👤 Game Pribadi (Chess.com/Lichess)</option>
                <option value="masters">🏆 Lichess Masters</option>
                <option value="lichess">♟️ Lichess Database</option>
              </select>
              <button type="button" class="sm" onclick="loadExplorer(true)" title="Muat ulang Explorer">🔄</button>
            </div>
            <div id="v1-exp-token-row" class="exp-token-row" style="display:none">
              <input type="password" id="v1-exp-token" placeholder="Token Lichess (opsional)..." autocomplete="off">
              <button type="button" class="sm primary" onclick="saveLichessToken()">Simpan</button>
            </div>
            <div id="v1-exp-meta" class="exp-meta">Buka posisi untuk melihat langkah teori.</div>
            <div id="v1-exp-list" class="exp-scroll"></div>
            <div id="v1-exp-topgames" class="exp-topgames" style="display:none">
              <div class="exp-tg-header muted">🏆 Partai Grandmaster</div>
              <div id="v1-exp-tg-list"></div>
            </div>
          </div>
        </div>
      </div>

      <div class="an-footer-nav" role="toolbar" aria-label="Navigasi langkah dan kontrol papan">
        <button type="button" onclick="flipView('1v1')" title="Putar papan (F)" aria-label="Putar papan">⟲</button>
        <span class="an-footer-sep" aria-hidden="true"></span>
        <button type="button" onclick="navStep('1v1','start')" title="Awal permainan (Home)" aria-label="Awal permainan">⏮</button>
        <button type="button" onclick="navStep('1v1','prev')" title="Langkah sebelumnya (Panah Kiri)" aria-label="Langkah sebelumnya">◀</button>
        <button type="button" onclick="navStep('1v1','next')" title="Langkah berikutnya (Panah Kanan)" aria-label="Langkah berikutnya">▶</button>
        <button type="button" onclick="navStep('1v1','end')" title="Langkah terakhir (End)" aria-label="Langkah terakhir">⏭</button>
        <span class="an-footer-sep" aria-hidden="true"></span>
        <button type="button" class="sm" id="v1-km-prev" onclick="jumpKeyMoment(-1)" title="Momen penting sebelumnya" disabled>◀ Momen</button>
        <button type="button" class="sm" id="v1-km-next" onclick="jumpKeyMoment(1)" title="Momen penting berikutnya" disabled>Momen ▶</button>
        <span class="an-footer-sep" aria-hidden="true"></span>
        <button type="button" onclick="v1Undo()" title="Urungkan langkah terakhir" aria-label="Undo langkah">↶</button>
        <button type="button" onclick="v1Redo()" title="Ulangi langkah" aria-label="Redo langkah">↷</button>
        <button type="button" onclick="openPgn('pgn')" title="Impor atau Ekspor PGN" aria-label="PGN">📄</button>
        <button type="button" class="danger" onclick="v1Reset()" title="Reset papan ke posisi awal" aria-label="Reset papan">🗑️</button>
      </div>
    </div>
  </section>

  <!-- ==================== TAB 4: PUZZLE & LATIHAN TAKTIS ==================== -->
  <section class="view" id="view-train">
    <div class="v1-board-col">
      <div class="pl-bar" id="tr-bar-top"></div>
      <div class="board-shell">
        <div class="board-wrap">
          <div id="tr-bd" class="board-grid"></div>
          <svg id="tr-ar" class="arrow-svg" viewBox="0 0 8 8"></svg>
          <div id="tr-promo" class="promo-modal"><div class="promo-card" id="tr-promo-btns"></div></div>
        </div>
      </div>
      <div class="pl-bar" id="tr-bar-bot"></div>
      <div class="kbd-hint" style="margin-top:2px">H petunjuk · N / Enter berikutnya · R coba lagi · F putar papan</div>
    </div>

    <div class="tr-hub">
      <div class="an-head" style="gap:6px">
        <div class="an-title-row">
          <h2><span aria-hidden="true">🧩</span> Puzzle &amp; Latihan Taktis</h2>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            <button type="button" class="sm" onclick="flipTrainBoard()" title="Putar papan puzzle (F)">⟲ Putar</button>
            <button type="button" class="sm" id="pz-daily-btn" onclick="fetchDailyPuzzle()" title="Ambil Puzzle Harian dari Lichess">🌐 Harian</button>
            <button type="button" class="sm" onclick="toggleCustomPuzzleForm()" title="Buat puzzle custom dari FEN">➕ Custom</button>
          </div>
        </div>
        <div class="pz-tablist" role="tablist" aria-label="Mode Puzzle" id="pz-tablist">
          <button type="button" class="pz-tab" role="tab" id="pz-tab-tactics" aria-selected="true" tabindex="0" onclick="switchPuzzleMode('tactics')"><span aria-hidden="true">🧩</span> Puzzle Taktis</button>
          <button type="button" class="pz-tab" role="tab" id="pz-tab-rush" aria-selected="false" tabindex="-1" onclick="switchPuzzleMode('rush')"><span aria-hidden="true">⚡</span> Puzzle Rush</button>
          <button type="button" class="pz-tab" role="tab" id="pz-tab-mistakes" aria-selected="false" tabindex="-1" onclick="switchPuzzleMode('mistakes')"><span aria-hidden="true">🎯</span> Kesalahan Saya <span class="nav-badge" id="pz-tab-due" style="display:none">0</span></button>
        </div>
      </div>

      <div id="pz-custom-form" class="pz-custom-form" aria-label="Buat Puzzle Custom">
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.8rem;font-weight:700">
          <span>➕ Tambah Puzzle Custom (Solusi otomatis via <span class="eng-short">CSTal 2.07</span> jika dikosongkan)</span>
          <button type="button" class="sm" onclick="toggleCustomPuzzleForm(false)" aria-label="Tutup form">✕</button>
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="pz-c-title" class="visually-hidden">Judul puzzle</label>
          <input type="text" id="pz-c-title" placeholder="Judul (opsional, mis. Kombinasi Menteri)" style="flex:1">
          <label for="pz-c-theme" class="visually-hidden">Tema puzzle</label>
          <select id="pz-c-theme" aria-label="Tema puzzle custom">
            <option value="custom">Custom</option>
            <option value="sacrifice">Pengorbanan !!</option>
            <option value="mate1">Mat 1 Langkah</option>
            <option value="mate2">Mat 2 Langkah</option>
            <option value="mate3">Mat 3+ Langkah</option>
            <option value="fork">Garpu</option>
            <option value="pin">Paku</option>
            <option value="skewer">Tusuk Sate</option>
            <option value="discovered">Serangan Terbuka</option>
            <option value="endgame">Endgame</option>
          </select>
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="pz-c-fen" class="visually-hidden">FEN posisi puzzle</label>
          <input type="text" id="pz-c-fen" placeholder="Tempel FEN posisi..." style="flex:1">
        </div>
        <div class="row-ctl" style="margin:0">
          <label for="pz-c-moves" class="visually-hidden">Solusi langkah (opsional)</label>
          <input type="text" id="pz-c-moves" placeholder="Solusi opsional (SAN/UCI dipisah spasi, kosongkan = otomatis)" style="flex:1">
          <button type="button" class="sm primary" id="pz-c-save-btn" onclick="submitCustomPuzzle()">💾 Simpan</button>
        </div>
        <div id="pz-c-msg" class="muted" style="font-size:0.77rem" aria-live="polite"></div>
      </div>

      <div class="pz-panels-wrap">
        <!-- Panel 1: Puzzle Taktis -->
        <div role="tabpanel" id="pz-panel-tactics" aria-labelledby="pz-tab-tactics">
          <div class="pz-panel-body">
            <div class="tr-stats-grid" id="pz-stats">
              <div class="tr-stat">
                <span class="tr-stat-v"><span id="pz-st-rat">1200</span><span id="pz-st-delta" class="pz-delta"></span></span>
                <span class="tr-stat-k">Rating Puzzle</span>
                <svg id="pz-spark" class="pz-spark" viewBox="0 0 100 26" aria-hidden="true"></svg>
              </div>
              <div class="tr-stat"><span class="tr-stat-v" id="pz-st-best">1200</span><span class="tr-stat-k">Rekor Rating</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="pz-st-strk">0</span><span class="tr-stat-k">Streak 🔥 (Best <span id="pz-st-bstrk">0</span>)</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="pz-st-sol">0/0</span><span class="tr-stat-k">Terpecahkan</span></div>
            </div>
            <div class="tr-filters">
              <label for="pz-flt-mode" class="visually-hidden">Urutan Puzzle</label>
              <select id="pz-flt-mode" aria-label="Urutan puzzle" onchange="loadTacticsList()">
                <option value="adaptive" selected>🎯 Sesuai Rating</option>
                <option value="unsolved">🆕 Belum Selesai</option>
                <option value="all">📚 Semua (Urut Rating)</option>
              </select>
              <label for="pz-flt-theme" class="visually-hidden">Tema Taktis</label>
              <select id="pz-flt-theme" aria-label="Filter tema taktis" onchange="loadTacticsList()">
                <option value="all">Semua Tema</option>
                <option value="sacrifice">!! Pengorbanan Brilian</option>
                <option value="mate">♔ Semua Skakmat</option>
                <option value="mate1">Mat 1 Langkah</option>
                <option value="mate2">Mat 2 Langkah</option>
                <option value="mate3">Mat 3+ Langkah</option>
                <option value="fork">🍴 Garpu (Fork)</option>
                <option value="pin">📌 Paku (Pin)</option>
                <option value="skewer">🗡️ Tusuk Sate</option>
                <option value="discovered">⚡ Serangan Terbuka</option>
                <option value="endgame">🏁 Endgame &amp; Promosi</option>
                <option value="daily">🌐 Puzzle Harian</option>
                <option value="custom">✏️ Puzzle Custom</option>
              </select>
              <label for="pz-flt-diff" class="visually-hidden">Tingkat Kesulitan</label>
              <select id="pz-flt-diff" aria-label="Filter kesulitan" onchange="loadTacticsList()">
                <option value="all">Semua Level</option>
                <option value="easy">Pemula (&lt;1100)</option>
                <option value="med">Menengah (1100–1500)</option>
                <option value="hard">Lanjutan (&gt;1500)</option>
              </select>
            </div>

            <div id="pz-card" class="tr-puzzle-card">
              <div class="muted" style="text-align:center;padding:16px 8px;font-size:0.85rem">Memuat koleksi puzzle…</div>
            </div>

            <div style="font-size:0.77rem;font-weight:700;color:var(--muted);display:flex;justify-content:space-between;align-items:center">
              <span>Daftar Puzzle</span>
              <span id="pz-q-count">0 puzzle</span>
            </div>
            <div id="pz-queue" class="tr-queue-wrap"></div>
          </div>
        </div>

        <!-- Panel 2: Puzzle Rush -->
        <div role="tabpanel" id="pz-panel-rush" aria-labelledby="pz-tab-rush" hidden>
          <div class="pz-panel-body">
            <div class="pz-rush-hud">
              <div class="tr-stat"><span class="tr-stat-v" id="rush-st-score">0</span><span class="tr-stat-k">Skor Rush</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="rush-st-lives">❤️❤️❤️</span><span class="tr-stat-k">Sisa Nyawa</span></div>
              <div class="tr-stat"><span class="tr-stat-v pz-rush-timer" id="rush-st-time">03:00</span><span class="tr-stat-k" id="rush-st-time-k">Waktu</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="rush-st-best">0</span><span class="tr-stat-k">Rekor Terbaik</span></div>
            </div>
            <div id="rush-card" class="tr-puzzle-card"></div>
            <div style="font-size:0.77rem;font-weight:700;color:var(--muted);display:flex;justify-content:space-between;align-items:center">
              <span>Riwayat Sesi Rush (Klik untuk tinjau)</span>
              <span id="rush-hist-cnt">0 soal</span>
            </div>
            <div id="rush-hist" class="pz-rush-hist"></div>
          </div>
        </div>

        <!-- Panel 3: Kesalahan Saya (Spaced Repetition) -->
        <div role="tabpanel" id="pz-panel-mistakes" aria-labelledby="pz-tab-mistakes" hidden>
          <div class="pz-panel-body">
            <div class="tr-stats-grid" id="tr-stats">
              <div class="tr-stat"><span class="tr-stat-v" id="tr-st-due">0</span><span class="tr-stat-k">Jatuh Tempo</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="tr-st-tot">0</span><span class="tr-stat-k">Total Bank Soal</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="tr-st-mas">0</span><span class="tr-stat-k">Dikuasai (Box ≥4)</span></div>
              <div class="tr-stat"><span class="tr-stat-v" id="tr-st-ses">0</span><span class="tr-stat-k">Selesai Sesi Ini</span></div>
            </div>
            <div class="tr-filters" role="group" aria-label="Filter Latihan Kesalahan">
              <button type="button" class="tr-flt-btn active" id="tr-flt-due" onclick="setTrainFilter('due')">⏰ Jatuh Tempo</button>
              <button type="button" class="tr-flt-btn" id="tr-flt-all" onclick="setTrainFilter('all')">📚 Semua</button>
              <button type="button" class="tr-flt-btn" id="tr-flt-blunder" onclick="setTrainFilter('blunder')">?? Blunder</button>
              <button type="button" class="tr-flt-btn" id="tr-flt-miss" onclick="setTrainFilter('miss')">✕ Miss</button>
              <button type="button" class="tr-flt-btn" id="tr-flt-mistake" onclick="setTrainFilter('mistake')">? Mistake</button>
              <label for="tr-flt-theme" class="visually-hidden">Tema kesalahan</label>
              <select id="tr-flt-theme" aria-label="Filter tema kesalahan" onchange="loadTrainList(trFilter)" style="margin-left:auto">
                <option value="">Semua Tema</option>
                <option value="mate">Skakmat</option>
                <option value="fork">Garpu</option>
                <option value="hanging">Bidak Gantung</option>
                <option value="pin">Paku (Pin)</option>
                <option value="tactic">Taktik Umum</option>
              </select>
              <button type="button" class="sm danger" onclick="clearAllMistakes()" title="Kosongkan semua bank kesalahan">🗑️</button>
            </div>

            <div id="tr-card" class="tr-puzzle-card">
              <div class="muted" style="text-align:center;padding:16px 8px;font-size:0.85rem">
                Memuat bank kesalahan dari SQLite…
              </div>
            </div>

            <div style="font-size:0.77rem;font-weight:700;color:var(--muted);display:flex;justify-content:space-between;align-items:center">
              <span>Antrean Kesalahan</span>
              <span id="tr-q-count">0 item</span>
            </div>
            <div id="tr-queue" class="tr-queue-wrap"></div>
          </div>
        </div>
      </div>
    </div>
  </section>
    <section id="view-rep" style="display:none">
      <div class="an-wrap">
        <div class="card">
          <div class="card-title">📚 Latihan Repertoire Pembukaan</div>
          <div id="rep-eco-select" style="margin-bottom:8px">
            <label class="muted" style="font-size:0.8rem">Filter ECO:</label>
            <input id="rep-eco-input" type="text" placeholder="mis. E60, D..." style="width:80px;margin-left:4px">
            <button type="button" class="sm primary" onclick="loadRepDrill()">Mulai</button>
          </div>
          <div id="rep-info" class="muted" style="font-size:0.82rem;margin-bottom:6px"></div>
          <canvas id="rep-board" width="360" height="360" style="cursor:pointer;border-radius:6px;display:block;margin:0 auto 8px"></canvas>
          <div id="rep-feedback" class="rep-feedback" style="min-height:24px;text-align:center"></div>
          <div style="margin-top:8px;display:flex;gap:6px;justify-content:center">
            <button type="button" class="sm" onclick="skipRepDrill()">Lewati</button>
          </div>
        </div>
      </div>
    </section><!-- /view-rep -->
    <section id="view-guess" style="display:none">
      <div class="an-wrap">
        <div class="card">
          <div class="card-title">🔮 Tebak Langkah Grandmaster</div>
          <div id="guess-info" class="muted" style="font-size:0.82rem;margin-bottom:6px">Memuat partai...</div>
          <canvas id="guess-board" width="360" height="360" style="cursor:pointer;border-radius:6px;display:block;margin:0 auto 8px"></canvas>
          <div id="guess-feedback" style="min-height:24px;text-align:center;font-weight:600"></div>
          <div id="guess-score" class="muted" style="text-align:center;font-size:0.82rem;margin-top:4px"></div>
          <div style="margin-top:8px;display:flex;gap:6px;justify-content:center">
            <button type="button" class="sm" onclick="guessSkip()">Lewati</button>
            <button type="button" class="sm" onclick="guessReveal()">Tampilkan Jawaban</button>
            <button type="button" class="sm primary" onclick="loadGuessGame()">Game Baru</button>
          </div>
        </div>
      </div>
    </section><!-- /view-guess -->

</main>

<!-- Load a Game & PGN dialog -->
<dialog class="modal-dlg" id="pgn-modal" closedby="any" aria-labelledby="pgn-dlg-title">
  <div class="card-title" style="margin-bottom:4px">
    <span id="pgn-dlg-title">Load a game</span>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <div class="lg-tabs" role="tablist" aria-label="Metode Muat Game">
        <button type="button" id="lg-tab-online" class="active" onclick="setLgMode('online')">🌐 Chess.com / Lichess</button>
        <button type="button" id="lg-tab-pgn" onclick="setLgMode('pgn')">📄 PGN Manual / File</button>
      </div>
      <button type="button" class="sm" onclick="closePgn()" aria-label="Tutup dialog">✕</button>
    </div>
  </div>

  <div id="lg-online-pane">
    <div class="lg-top-grid">
      <div class="lg-field">
        <label for="lg-origin">Game origin</label>
        <select id="lg-origin" onchange="switchLgOrigin()">
          <option value="chesscom">Chess.com</option>
          <option value="lichess">Lichess.org</option>
          <option value="pgn">Tempel PGN / File</option>
        </select>
      </div>
      <div class="lg-field">
        <label for="lg-user" id="lg-user-lbl">Enter your Chess.com username...</label>
        <input type="text" id="lg-user" placeholder="contoh: sahid_haqqi atau link game" onkeydown="if(event.key==='Enter')fetchOnlineGames()">
      </div>
      <div class="lg-actions">
        <select id="lg-archive" aria-label="Pilih bulan arsip" style="display:none;max-width:110px" onchange="fetchOnlineGames(this.value)"></select>
        <button type="button" class="primary" id="lg-fetch-btn" onclick="fetchOnlineGames()">🔍 Cari</button>
      </div>
    </div>
    <div class="lg-opt-row">
      <label class="lg-opt"><input type="checkbox" id="lg-auto-review" checked> Langsung jalankan Review Game (Akurasi &amp; Game Rating)</label>
      <span id="lg-status" class="muted" aria-live="polite"></span>
    </div>
    <div id="lg-list" class="cc-game-list">
      <div class="muted" style="text-align:center;padding:24px 12px;font-size:0.88rem">Masukkan username Chess.com / Lichess atau tempel link game di atas, lalu klik <b>Cari</b>.</div>
    </div>
  </div>

  <div id="lg-pgn-pane" style="display:none">
    <textarea id="pgn-text" aria-label="Teks PGN" placeholder="PGN game saat ini muncul di sini. Tempel PGN lain untuk memuatnya."></textarea>
    <div class="row-ctl">
      <button type="button" onclick="copyText($('pgn-text').value)">📋 Salin PGN</button>
      <button type="button" onclick="downloadPgn()">⬇️ Unduh .pgn</button>
      <label class="muted" style="font-size:0.82rem">Buka file: <input type="file" id="pgn-file" accept=".pgn,.txt"></label>
    </div>
    <div class="row-ctl">
      <button type="button" class="primary" onclick="importPgn('1v1')">👥 Muat ke Papan Analisa</button>
      <button type="button" onclick="importPgn('play')">⚔️ Lanjut Main vs <span class="eng-short">CSTal 2.07</span></button>
    </div>
  </div>

  <div class="lg-footer">
    <button type="button" onclick="closePgn()">CANCEL</button>
  </div>
</dialog>

<script>
const $ = id => document.getElementById(id);
const START_FEN = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';
const PV = { p: 1, n: 3, b: 3, r: 5, q: 9 };
const INIT = { p: 8, n: 2, b: 2, r: 2, q: 1 };

// ---------- Vector SVG Chess Pieces ----------
const PIECES_SVG = {
  P: `<svg class="piece" viewBox="0 0 45 45"><path d="M22.5 9c-2.21 0-4 1.79-4 4 0 .89.29 1.71.78 2.38C17.33 16.5 16 18.59 16 21c0 2.03.94 3.84 2.41 5.03-3 1.06-7.41 5.55-7.41 13.47h23c0-7.92-4.41-12.41-7.41-13.47 1.47-1.19 2.41-3 2.41-5.03 0-2.41-1.33-4.5-3.28-5.62.49-.67.78-1.49.78-2.38 0-2.21-1.79-4-4-4z" fill="#fff" stroke="#111" stroke-width="1.8" stroke-linecap="round"/></svg>`,
  N: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#111" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 10c10.5 1 16.5 8 16 29H15c0-9 10-6.5 8-21" fill="#fff"/><path d="M24 18c.38 2.91-5.55 7.37-8 9-3 2-2.82 4.34-5 4-1.042-.94 1.41-3.04 0-3-1 0 .19 1.23-1 2-1 0-4.003 1-4-4 0-2 6-12 6-12s1.89-1.9 2-3.5c-.73-.994-.5-2-.5-3 1-1 3 2.5 3 2.5h2s.78-1.992 2.5-3c1 0 1 3 1 3" fill="#fff"/><circle cx="15.5" cy="14.5" r="1" fill="#111"/></g></svg>`,
  B: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#111" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><g fill="#fff"><path d="M9 36c3.39-.97 10.11.43 13.5-2 3.39 2.43 10.11 1.03 13.5 2 0 0 1.65.54 3 2-.68.97-1.65.99-3 .5-3.39-.97-10.11.46-13.5-1-3.39 1.46-10.11.03-13.5 1-1.354.49-2.323.47-3-.5 1.354-1.94 3-2 3-2z"/><path d="M15 32c2.5 2.5 12.5 2.5 15 0 .5-1.5 0-2 0-2 0-2.5-2.5-4-2.5-4 5.5-1.5 6-11.5-5-15.5-11 4-10.5 14-5 15.5 0 0-2.5 1.5-2.5 4 0 0-.5.5 0 2z"/><circle cx="22.5" cy="8" r="2.2"/></g><path d="M17.5 26h10M15 30h15m-7.5-14.5v5M20 18h5"/></g></svg>`,
  R: `<svg class="piece" viewBox="0 0 45 45"><g fill="#fff" fill-rule="evenodd" stroke="#111" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 39h27v-3H9v3zM12 36v-4h21v4H12zM11 14V9h4v2h5V9h5v2h5V9h4v5"/><path d="M34 14l-3 3H14l-3-3"/><path d="M31 17v12.5H14V17"/><path d="M31 29.5l1.5 2.5h-20l1.5-2.5"/></g></svg>`,
  Q: `<svg class="piece" viewBox="0 0 45 45"><g fill="#fff" fill-rule="evenodd" stroke="#111" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM24.5 7.5a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM41 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM16 8.5a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM33 9a2 2 0 1 1-4 0 2 2 0 0 1 4 0z"/><path d="M9 26c8.5-1.5 21-1.5 27 0l2-12-7 11V11l-5.5 13.5-3-15-3 15-5.5-14V25L7 14l2 12z"/><path d="M9 26c0 2 1.5 2 2.5 4 1 1.5 1 1 .5 3.5-1.5 1-1.5 2.5-1.5 2.5-1.5 1.5.5 2.5.5 2.5 6.5 1 16.5 1 23 0 0 0 1.5-1 0-2.5 0 0 .5-1.5-1-2.5-.5-2.5-.5-2 .5-3.5 1-2 2.5-2 2.5-4-8.5-1.5-18.5-1.5-27 0z"/></g></svg>`,
  K: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#111" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22.5 11.63V6M20 8h5"/><path d="M22.5 25s4.5-7.5 3-10.5c0 0-1-2.5-3-2.5s-3 2.5-3 2.5c-1.5 3 3 10.5 3 10.5" fill="#fff"/><path d="M11.5 37c5.5 3.5 15.5 3.5 21 0v-7s9-4.5 6-10.5c-4-6.5-13.5-3.5-16 4V27v-3.5c-3.5-7.5-13-10.5-16-4-3 6 5 10 5 10V37z" fill="#fff"/><path d="M11.5 30c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0"/></g></svg>`,
  p: `<svg class="piece" viewBox="0 0 45 45"><path d="M22.5 9c-2.21 0-4 1.79-4 4 0 .89.29 1.71.78 2.38C17.33 16.5 16 18.59 16 21c0 2.03.94 3.84 2.41 5.03-3 1.06-7.41 5.55-7.41 13.47h23c0-7.92-4.41-12.41-7.41-13.47 1.47-1.19 2.41-3 2.41-5.03 0-2.41-1.33-4.5-3.28-5.62.49-.67.78-1.49.78-2.38 0-2.21-1.79-4-4-4z" fill="#222" stroke="#000" stroke-width="1.8" stroke-linecap="round"/></svg>`,
  n: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#000" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 10c10.5 1 16.5 8 16 29H15c0-9 10-6.5 8-21" fill="#222"/><path d="M24 18c.38 2.91-5.55 7.37-8 9-3 2-2.82 4.34-5 4-1.042-.94 1.41-3.04 0-3-1 0 .19 1.23-1 2-1 0-4.003 1-4-4 0-2 6-12 6-12s1.89-1.9 2-3.5c-.73-.994-.5-2-.5-3 1-1 3 2.5 3 2.5h2s.78-1.992 2.5-3c1 0 1 3 1 3" fill="#222"/><circle cx="15.5" cy="14.5" r="1" fill="#eee" stroke="none"/><path d="M24.55 10.4l-.45 1.45.5.15c3.15 1 5.65 2.49 7.9 6.75S35.75 29.06 35.25 39l-.05.5h2.25l.05-.5c.5-10.06-.88-16.85-3.25-21.34-2.37-4.49-5.79-6.64-9.19-7.16l-.51-.1z" fill="#eee" stroke="none"/></g></svg>`,
  b: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#000" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><g fill="#222"><path d="M9 36c3.39-.97 10.11.43 13.5-2 3.39 2.43 10.11 1.03 13.5 2 0 0 1.65.54 3 2-.68.97-1.65.99-3 .5-3.39-.97-10.11.46-13.5-1-3.39 1.46-10.11.03-13.5 1-1.354.49-2.323.47-3-.5 1.354-1.94 3-2 3-2z"/><path d="M15 32c2.5 2.5 12.5 2.5 15 0 .5-1.5 0-2 0-2 0-2.5-2.5-4-2.5-4 5.5-1.5 6-11.5-5-15.5-11 4-10.5 14-5 15.5 0 0-2.5 1.5-2.5 4 0 0-.5.5 0 2z"/><circle cx="22.5" cy="8" r="2.2"/></g><path d="M17.5 26h10M15 30h15m-7.5-14.5v5M20 18h5" stroke="#eee"/></g></svg>`,
  r: `<svg class="piece" viewBox="0 0 45 45"><g fill="#222" fill-rule="evenodd" stroke="#000" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 39h27v-3H9v3zM12.5 32l1.5-2.5h17l1.5 2.5h-20zM12 36v-4h21v4H12z"/><path d="M14 29.5v-13h17v13H14z"/><path d="M14 16.5L11 14h23l-3 2.5H14zM11 14V9h4v2h5V9h5v2h5V9h4v5H11z"/><path d="M12 35.5h21M13 31.5h19M14 29.5h17M14 16.5h17M11 14h23" fill="none" stroke="#eee" stroke-width="1"/></g></svg>`,
  q: `<svg class="piece" viewBox="0 0 45 45"><g fill="#222" fill-rule="evenodd" stroke="#000" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM24.5 7.5a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM41 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM16 8.5a2 2 0 1 1-4 0 2 2 0 0 1 4 0zM33 9a2 2 0 1 1-4 0 2 2 0 0 1 4 0z"/><path d="M9 26c8.5-1.5 21-1.5 27 0l2-12-7 11V11l-5.5 13.5-3-15-3 15-5.5-14V25L7 14l2 12z"/><path d="M9 26c0 2 1.5 2 2.5 4 1 1.5 1 1 .5 3.5-1.5 1-1.5 2.5-1.5 2.5-1.5 1.5.5 2.5.5 2.5 6.5 1 16.5 1 23 0 0 0 1.5-1 0-2.5 0 0 .5-1.5-1-2.5-.5-2.5-.5-2 .5-3.5 1-2 2.5-2 2.5-4-8.5-1.5-18.5-1.5-27 0z"/><path d="M11.5 30c3.5-1 18.5-1 22 0M12 33.5c6-1 15-1 21 0" fill="none" stroke="#eee"/></g></svg>`,
  k: `<svg class="piece" viewBox="0 0 45 45"><g fill="none" fill-rule="evenodd" stroke="#000" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22.5 11.63V6M20 8h5"/><path d="M22.5 25s4.5-7.5 3-10.5c0 0-1-2.5-3-2.5s-3 2.5-3 2.5c-1.5 3 3 10.5 3 10.5" fill="#222"/><path d="M11.5 37c5.5 3.5 15.5 3.5 21 0v-7s9-4.5 6-10.5c-4-6.5-13.5-3.5-16 4V27v-3.5c-3.5-7.5-13-10.5-16-4-3 6 5 10 5 10V37z" fill="#222"/><path d="M11.5 30c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0" stroke="#eee"/></g></svg>`
};

// ---------- Pengaturan, tema, suara ----------
const store = {
  get(k, d) { try { const v = localStorage.getItem('pcs_' + k); return v === null ? d : v; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem('pcs_' + k, v); } catch (e) {} }
};
const THEMES = {
  green: ['#ebecd0', '#739552'], brown: ['#f0d9b5', '#b58863'], blue: ['#dee3e6', '#8ca2ad'],
  gray: ['#e4e4e4', '#8b8b8b'], pink: ['#f7e6ec', '#c77d9a'], night: ['#a6adbd', '#515a70']
};
function applyTheme(n) {
  const t = THEMES[n] || THEMES.green;
  document.documentElement.style.setProperty('--sq-light', t[0]);
  document.documentElement.style.setProperty('--sq-dark', t[1]);
  store.set('theme', n);
}
let sndOn = store.get('snd', '1') === '1', actx = null;
function beep(freq, dur, type, vol) {
  if (!sndOn) return;
  try {
    actx = actx || new (window.AudioContext || window.webkitAudioContext)();
    const o = actx.createOscillator(), g = actx.createGain();
    o.type = type || 'sine'; o.frequency.value = freq; g.gain.value = vol || 0.07;
    o.connect(g); g.connect(actx.destination);
    o.start(); g.gain.exponentialRampToValueAtTime(0.0001, actx.currentTime + dur); o.stop(actx.currentTime + dur);
  } catch (e) {}
}
function moveSound(sans, over) {
  const s = (sans && sans[sans.length - 1]) || '';
  if (over) beep(300, 0.5, 'triangle');
  else if (/[+#]/.test(s)) beep(700, 0.18, 'square', 0.04);
  else if (s.includes('x')) beep(220, 0.12, 'sawtooth', 0.05);
  else beep(480, 0.08, 'triangle');
}
function toggleSound() { sndOn = !sndOn; store.set('snd', sndOn ? '1' : '0'); $('snd-btn').textContent = sndOn ? '🔊' : '🔇'; }
async function copyText(t) {
  try { await navigator.clipboard.writeText(t); } catch (e) {
    const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch (e2) {} ta.remove();
  }
}
async function post(url, body) {
  try {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    return await r.json();
  } catch (e) { return { error: 'Koneksi ke server gagal: ' + e }; }
}

// ---------- Helper FEN & papan ----------
function parseFenRows(fen) {
  const part = (fen || '8/8/8/8/8/8/8/8').split(' ')[0];
  return part.split('/').map(r => {
    const a = [];
    for (const ch of r) { if (/\d/.test(ch)) for (let i = 0; i < +ch; i++) a.push(null); else a.push(ch); }
    return a;
  });
}
function rowsToFenPlacement(rows) {
  return rows.map(row => {
    let s = '', n = 0;
    for (const x of row) { if (!x) n++; else { if (n) { s += n; n = 0; } s += x; } }
    return s + (n || '');
  }).join('/');
}
const isMine = (p, color) => !!p && ((p === p.toUpperCase()) === (color === 'w'));
function kingSq(fen, turn) {
  const g = parseFenRows(fen), k = turn === 'w' ? 'K' : 'k';
  for (let r = 0; r < 8; r++) for (let c = 0; c < 8; c++) if (g[r][c] === k) return 'abcdefgh'[c] + (8 - r);
  return null;
}
const escHtml = s => String(s ?? '').replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
const CLASS_ORDER = ['splendid', 'perfect', 'best', 'excellent', 'interesting', 'okay', 'opening', 'inacc', 'miss', 'mistake', 'blunder'];
const CLASS_META = {
  splendid:    { label: 'Splendid',    sym: '!!', icon: '!!' },
  perfect:     { label: 'Perfect',     sym: '!',  icon: '!' },
  best:        { label: 'Best',        sym: '★',  icon: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3.5 18h17v2h-17v2zm0-2.5L5.2 7l4.3 4.1L12 5.5l2.5 5.6L18.8 7l1.7 8.5h-17z"/></svg>'.replace('17v2h-17v2z','17v2h-17v-2z') },
  excellent:   { label: 'Excellent',   sym: '✓✓', icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 13l4 4L15 7.5"/><path d="M9.5 15.5l2 2L21 7.5"/></svg>' },
  interesting: { label: 'Interesting', sym: '!?', icon: '!?' },
  okay:        { label: 'Okay',        sym: '✓',  icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 12.5l5 5 10-10"/></svg>' },
  opening:     { label: 'Opening',     sym: '📖', icon: '<svg viewBox="0 0 24 24" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 6a2.5 2.5 0 0 1 2.5-2.5H12V19a2 2 0 0 0-2-2H4.5A2.5 2.5 0 0 0 2 19.5V6z"/><path d="M22 6a2.5 2.5 0 0 0-2.5-2.5H12V19a2 2 0 0 1 2-2h5.5a2.5 2.5 0 0 1 2.5 2.5V6z"/></svg>' },
  inacc:       { label: 'Inaccuracy',  sym: '?!', icon: '?!' },
  miss:        { label: 'Miss',        sym: '×',  icon: '✕' },
  mistake:     { label: 'Mistake',     sym: '?',  icon: '?' },
  blunder:     { label: 'Blunder',     sym: '??', icon: '??' }
};
const badgeHtml = (cls, size = 'md') => {
  const m = CLASS_META[cls];
  return m ? `<span class="cls-badge ${size} cls-${cls}" title="${m.label}" aria-hidden="true">${m.icon}</span>` : '';
};
const sqBadgeHtml = cls => {
  const m = CLASS_META[cls];
  return m ? `<span class="sq-badge cls-${cls}" title="${m.label}" aria-hidden="true">${m.icon}</span>` : '';
};
const ratingTier = r => r == null ? '' : r >= 2500 ? 'Level Grandmaster' : r >= 2200 ? 'Level Master' : r >= 1900 ? 'Kandidat Master' : r >= 1600 ? 'Pemain Klub Kuat' : r >= 1300 ? 'Menengah Atas' : r >= 1000 ? 'Menengah' : r >= 700 ? 'Pemula Berkembang' : 'Pemula';
const wpFromCp = cp => 100 / (1 + Math.exp(-0.00368208 * Math.max(-1500, Math.min(1500, cp || 0))));
function fmtEvalCp(cp, mate) {
  if (mate != null) return (mate > 0 ? '+M' : '-M') + Math.abs(mate);
  const v = (cp || 0) / 100;
  return (v > 0 ? '+' : '') + v.toFixed(2);
}

function drawSvgArrows(svgEl, arrows, flipped, circles) {
  svgEl.innerHTML = '';
  const list = Array.isArray(arrows) ? arrows : (arrows ? [{ uci: arrows }] : []);
  const clist = Array.isArray(circles) ? circles : [];
  if (!list.length && !clist.length) return;
  const pt = sq => { const f = sq.charCodeAt(0) - 97, r = +sq[1]; return flipped ? [7 - f + 0.5, r - 0.5] : [f + 0.5, 8 - r + 0.5]; };
  const cSvg = clist.filter(it => it && it.sq && it.sq.length >= 2).map(it => {
    const [cx, cy] = pt(it.sq);
    const col = it.color || '#22c55e';
    const op = it.opacity != null ? it.opacity : 0.88;
    return `<circle cx="${cx}" cy="${cy}" r="0.43" fill="none" stroke="${col}" stroke-width="0.09" opacity="${op}"/>`;
  }).join('');
  const aSvg = list.filter(it => it && it.uci && it.uci.length >= 4).map(it => {
    const a = pt(it.uci.slice(0, 2)), b = pt(it.uci.slice(2, 4));
    const ang = Math.atan2(b[1] - a[1], b[0] - a[0]);
    const dist = Math.hypot(b[0] - a[0], b[1] - a[1]);
    if (dist < 0.1) return '';
    const L = dist - 0.34;
    const hx = a[0] + Math.cos(ang) * dist, hy = a[1] + Math.sin(ang) * dist;
    const q = t => [hx - Math.cos(ang + t) * 0.48, hy - Math.sin(ang + t) * 0.48].join(',');
    const col = it.color || 'rgba(255,145,0,0.88)';
    const op = it.opacity != null ? ` opacity="${it.opacity}"` : '';
    const w = it.width || 0.18;
    const dash = it.dash ? ' stroke-dasharray="0.22 0.14"' : '';
    return `<g fill="${col}" stroke="${col}"${op}>
      <line x1="${a[0]}" y1="${a[1]}" x2="${a[0] + Math.cos(ang) * L}" y2="${a[1] + Math.sin(ang) * L}" stroke-width="${w}" stroke-linecap="round"${dash}/>
      <polygon points="${hx},${hy} ${q(-0.48)} ${q(0.48)}" stroke="none"/></g>`;
  }).join('');
  svgEl.innerHTML = cSvg + aSvg;
}

// Satu fungsi gambar papan untuk semua tab. flipped=true -> hitam di bawah, label h..a dan 1..8.
let drag = null, suppressClick = false, rDraw = null;
function drawBoard(cfg) {
  const g = parseFenRows(cfg.fen);
  const bd = cfg.el;
  bd.innerHTML = '';
  bd.oncontextmenu = cfg.onDrawShape ? (e => { e.preventDefault(); }) : null;
  const last = cfg.last ? [cfg.last.slice(0, 2), cfg.last.slice(2, 4)] : [];
  for (let R = 0; R < 8; R++) {
    for (let C = 0; C < 8; C++) {
      const r = cfg.flipped ? 7 - R : R, c = cfg.flipped ? 7 - C : C;
      const name = 'abcdefgh'[c] + (8 - r);
      const p = g[r] && g[r][c];
      const d = document.createElement('div');
      d.className = 'sq ' + ((r + c) % 2 === 0 ? 'l' : 'd') + (name === cfg.sel ? ' sel' : '') +
        (last.includes(name) ? ' last' : '') + (name === cfg.check ? ' chk' : '') +
        (cfg.targets && cfg.targets.has(name) ? (p ? ' cap' : ' mv') : '');
      d.dataset.name = name;
      if (C === 0) { const s = document.createElement('span'); s.className = 'coord-r'; s.textContent = 8 - r; d.appendChild(s); }
      if (R === 7) { const s = document.createElement('span'); s.className = 'coord-f'; s.textContent = 'abcdefgh'[c]; d.appendChild(s); }
      if (p && PIECES_SVG[p]) d.insertAdjacentHTML('beforeend', PIECES_SVG[p]);
      if (cfg.badge && cfg.badge.sq === name && cfg.badge.cls) d.insertAdjacentHTML('beforeend', sqBadgeHtml(cfg.badge.cls));
      if (cfg.onClick) d.onclick = () => { if (!suppressClick) cfg.onClick(name, p); };
      if ((cfg.onClick && p && cfg.canDrag && cfg.canDrag(name, p)) || cfg.onDrawShape) {
        d.onpointerdown = e => {
          if (cfg.onDrawShape && e.button === 2) {
            e.preventDefault();
            rDraw = { cfg, from: name, el: bd, shift: e.shiftKey, alt: e.altKey, ctrl: e.ctrlKey };
            return;
          }
          if (e.button === 0 && cfg.onClick && p && cfg.canDrag && cfg.canDrag(name, p)) beginDrag(e, cfg, name, p);
        };
      }
      bd.appendChild(d);
    }
  }
  if (cfg.ar) drawSvgArrows(cfg.ar, cfg.arrows || cfg.arrow, cfg.flipped, cfg.circles);
}
function beginDrag(e, cfg, name, p) {
  if (e.pointerType === 'mouse' && e.button !== 0) return;
  e.preventDefault();
  cfg.onClick(name, p);                       // pilih bidak + tampilkan langkah legal
  const size = cfg.el.getBoundingClientRect().width / 8;
  const ghost = document.createElement('div');
  ghost.className = 'ghost';
  ghost.style.width = ghost.style.height = size + 'px';
  ghost.style.display = 'none';
  ghost.innerHTML = PIECES_SVG[p];
  document.body.appendChild(ghost);
  drag = { cfg, from: name, ghost, size, x: e.clientX, y: e.clientY, moved: false };
}
document.addEventListener('pointermove', e => {
  if (!drag) return;
  if (!drag.moved) {
    if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5) return;
    drag.moved = true;
    drag.ghost.style.display = 'block';
    const s = drag.cfg.el.querySelector('[data-name="' + drag.from + '"]');
    if (s) s.classList.add('dragging');
  }
  drag.ghost.style.left = (e.clientX - drag.size / 2) + 'px';
  drag.ghost.style.top = (e.clientY - drag.size / 2) + 'px';
});
function endRDraw(e, cancel) {
  if (!rDraw) return;
  const rd = rDraw; rDraw = null;
  if (cancel || !rd.cfg.onDrawShape) return;
  const el = document.elementFromPoint(e.clientX, e.clientY);
  const sqEl = el && el.closest ? el.closest('.sq') : null;
  const to = (sqEl && rd.el.contains(sqEl)) ? sqEl.dataset.name : rd.from;
  const col = (rd.ctrl || (rd.shift && rd.alt)) ? '#f59e0b' : rd.shift ? '#ef4444' : rd.alt ? '#3b82f6' : '#22c55e';
  if (to === rd.from) rd.cfg.onDrawShape('circle', { sq: rd.from, color: col, opacity: 0.9 });
  else rd.cfg.onDrawShape('arrow', { uci: rd.from + to, color: col, opacity: 0.9, width: 0.16 });
}
function endDrag(e, cancel) {
  if (rDraw && (cancel || e.button === 2)) endRDraw(e, cancel);
  if (!drag) return;
  const d = drag; drag = null; d.ghost.remove();
  if (!d.moved) return;
  suppressClick = true; setTimeout(() => { suppressClick = false; }, 60);
  const el = cancel ? null : document.elementFromPoint(e.clientX, e.clientY);
  const sq = el && el.closest ? el.closest('.sq') : null;
  if (sq && d.cfg.el.contains(sq) && sq.dataset.name !== d.from && d.cfg.onMove) d.cfg.onMove(d.from, sq.dataset.name);
  else if (d.cfg.rerender) d.cfg.rerender();
}
document.addEventListener('pointerup', e => endDrag(e, false));
document.addEventListener('pointercancel', e => endDrag(e, true));

// ---------- Info posisi, material, bar pemain ----------
function viewInfo(st, view) {
  const n = st.moves.length;
  const ply = (view == null || view >= n) ? n : Math.max(0, view);
  const fen = (st.fens && st.fens[ply]) || st.fen;
  return { ply, live: ply === n, fen, last: ply > 0 ? st.moves[ply - 1] : '' };
}
const inCheck = (st, v) => v.live ? !!st.check : (v.ply > 0 && /[+#]$/.test(st.sans[v.ply - 1] || ''));
function matInfo(fen) {
  const g = parseFenRows(fen), cnt = { w: { p: 0, n: 0, b: 0, r: 0, q: 0 }, b: { p: 0, n: 0, b: 0, r: 0, q: 0 } };
  for (const row of g) for (const x of row) if (x && x.toLowerCase() !== 'k') cnt[x === x.toUpperCase() ? 'w' : 'b'][x.toLowerCase()]++;
  const pts = s => Object.keys(PV).reduce((a, k) => a + PV[k] * cnt[s][k], 0);
  const cap = { w: [], b: [] };
  for (const k of ['q', 'r', 'b', 'n', 'p']) {
    for (let i = 0; i < Math.max(0, INIT[k] - cnt.b[k]); i++) cap.w.push(k);
    for (let i = 0; i < Math.max(0, INIT[k] - cnt.w[k]); i++) cap.b.push(k.toUpperCase());
  }
  return { cap, diff: pts('w') - pts('b') };
}
function fillBars(pfx, fen, flipped, names, elos) {
  const m = matInfo(fen);
  [['top', flipped ? 'w' : 'b'], ['bot', flipped ? 'b' : 'w']].forEach(([pos, side]) => {
    const lead = side === 'w' ? m.diff : -m.diff;
    const nm = names[side] || (side === 'w' ? 'Putih' : 'Hitam');
    const ini = nm.replace(/[^A-Za-z0-9]/g, '').charAt(0) || (side === 'w' ? 'P' : 'H');
    const elo = elos && elos[side] ? `<span class="pl-elo">(${escHtml(elos[side])})</span>` : '';
    $(pfx + '-bar-' + pos).innerHTML =
      `<span class="pl-avatar ${side}" aria-hidden="true">${escHtml(ini)}</span>` +
      `<span class="pl-name" title="${escHtml(nm)}">${escHtml(nm)}</span>${elo}` +
      `<span class="pl-cap">${m.cap[side].map(p => PIECES_SVG[p]).join('')}${lead > 0 ? '<b>+' + lead + '</b>' : ''}</span>` +
      `<span class="pl-clock" id="${pfx}-clk-${side}"></span>`;
  });
  updateClocks();
}

// ---------- Riwayat langkah ----------
const NAG_TO_SYM = { 1: '!', 2: '?', 3: '!!', 4: '??', 5: '!?', 6: '?!', 10: '=', 13: '∞', 14: '+=', 15: '=+', 16: '±', 17: '∓', 18: '+-', 19: '-+' };
const SYM_TO_NAG = Object.fromEntries(Object.entries(NAG_TO_SYM).map(([k, v]) => [v, +k]));
const nagSym = v => NAG_TO_SYM[v] || (SYM_TO_NAG[v] ? v : '');
const nagCode = v => typeof v === 'number' ? (NAG_TO_SYM[v] ? v : null) : (SYM_TO_NAG[v] || (NAG_TO_SYM[v] ? +v : null));

const fmtMoveTime = (sp, rem) => sp != null ? (sp < 60 ? `${sp.toFixed(1)}s` : fmtClock(sp)) : (rem != null ? fmtClock(rem) : '');

function renderMoves(el, st, view, classes, onPick, varsObj, activeSub, mainAnn, timeData = null) {
  el.innerHTML = '';
  const sans = st.sans || [];
  const hasRootVar = !!(varsObj && varsObj[0] && varsObj[0].length);
  if (!sans.length && !hasRootVar) { el.innerHTML = '<span class="muted" style="grid-column:1/-1">Belum ada langkah.</span>'; return; }
  const appendVarsAt = (container, vMap, ply, depth) => {
    const list = vMap && vMap[ply];
    if (!list || !list.length) return;
    const wrap = document.createElement('div');
    wrap.className = 'var-block' + (depth >= 2 ? ' nested' : '') + (depth >= 3 ? ' d3' : '');
    list.forEach(sub => {
      const sSans = (sub.state && sub.state.sans) || [];
      if (!sSans.length) return;
      const isAct = activeSub && activeSub.id === sub.id;
      const sCur = isAct ? (sub.view == null ? sSans.length : sub.view) : -1;
      const row = document.createElement('div');
      row.className = 'var-row' + (isAct ? ' active' : '');
      const tag = document.createElement('span');
      tag.className = 'var-tag';
      tag.textContent = depth > 1 ? '↳' : '🔀';
      row.appendChild(tag);
      const sp = (sub.branchFen || START_FEN).split(' '), off = sp[1] === 'b' ? 1 : 0, sn = parseInt(sp[5]) || 1;
      const sAnn = sub.ann || {};
      let needNum = false;
      const childKeys = sub.children ? Object.keys(sub.children).map(Number).filter(cp => (sub.children[cp] || []).length).sort((a, b) => a - b) : [];
      const flushChildren = upToPly => {
        while (childKeys.length && childKeys[0] <= upToPly) {
          const cp = childKeys.shift();
          appendVarsAt(wrap, sub.children, cp, depth + 1);
        }
      };
      sSans.forEach((s, j) => {
        const k = j + off, mn = sn + (k >> 1), blk = (k & 1) === 1;
        if (!blk || j === 0 || needNum) {
          const numSp = document.createElement('span');
          numSp.className = 'muted';
          numSp.textContent = blk ? `${mn}...` : `${mn}.`;
          row.appendChild(numSp);
          needNum = false;
        }
        const a = sAnn[j + 1];
        const nag = a && a.nag ? nagSym(a.nag) : '';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'var-move' + (isAct && j + 1 === sCur ? ' latest' : '');
        btn.innerHTML = escHtml(s) + (nag ? `<span class="mv-nag">${escHtml(nag)}</span>` : '');
        btn.onclick = () => openSubVar(sub.id, j + 1);
        row.appendChild(btn);
        if (a && a.comment) {
          const cm = document.createElement('span');
          cm.className = 'var-comm';
          cm.textContent = a.comment;
          row.appendChild(cm);
          if (!blk) needNum = true;
        }
      });
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'var-del';
      del.title = 'Hapus sub-analisa ini';
      del.setAttribute('aria-label', 'Hapus sub-analisa');
      del.textContent = '✕';
      del.onclick = e => { e.stopPropagation(); deleteSubVar(sub.id); };
      row.appendChild(del);
      wrap.appendChild(row);
      flushChildren(sSans.length + 1);
    });
    if (wrap.children.length) container.appendChild(wrap);
  };

  appendVarsAt(el, varsObj, 0, 1);
  const sp = (st.start || START_FEN).split(' ');
  const off = sp[1] === 'b' ? 1 : 0, startNum = parseInt(sp[5]) || 1;
  const rows = [];
  sans.forEach((san, i) => { const r = (i + off) >> 1, c = (i + off) & 1; (rows[r] = rows[r] || [null, null])[c] = { san, i }; });
  const cur = activeSub ? -1 : (view == null ? sans.length : view);
  const appendMainComm = ply => {
    const a = mainAnn && mainAnn[ply];
    if (!a || !a.comment) return;
    const dv = document.createElement('div');
    dv.className = 'mv-comm-txt';
    const k = (ply - 1) + off, mn = startNum + (k >> 1), sep = (k & 1) ? '... ' : '. ';
    dv.textContent = `💬 ${mn}${sep}${sans[ply - 1] || ''}: ${a.comment}`;
    el.appendChild(dv);
  };
  rows.forEach((row, ri) => {
    const num = document.createElement('div');
    num.className = 'move-num'; num.textContent = (startNum + ri) + '.';
    el.appendChild(num);
    row.forEach((cell, ci) => {
      if (!cell) {
        const d = document.createElement('div');
        d.className = 'move-san empty';
        d.textContent = (ri === 0 && off === 1 && ci === 0) ? '…' : '';
        el.appendChild(d);
      } else {
        const cl = classes && classes[cell.i];
        const a = mainAnn && mainAnn[cell.i + 1];
        const nag = a && a.nag ? nagSym(a.nag) : '';
        const spSec = timeData && timeData.spent ? timeData.spent[cell.i] : null;
        const remSec = timeData && timeData.clocks ? timeData.clocks[cell.i] : null;
        const mvT = fmtMoveTime(spSec, remSec);
        const timeTip = [spSec != null ? `Pakai ${spSec.toFixed(1)}s` : '', remSec != null ? `Sisa ${fmtClock(remSec)}` : ''].filter(Boolean).join(' · ');
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'move-san' + (cell.i + 1 === cur ? ' latest' : '');
        if (timeTip) b.title = timeTip;
        const mLabel = cl && CLASS_META[cl] ? `, ${CLASS_META[cl].label}` : '';
        b.setAttribute('aria-label', `${startNum + ri}${ci ? '... ' : '. '}${cell.san}${nag}${mLabel}${timeTip ? `, ${timeTip}` : ''}`);
        b.innerHTML = `<span class="mv-san">${escHtml(cell.san)}${nag ? `<span class="mv-nag">${escHtml(nag)}</span>` : ''}</span>`
          + (mvT || cl ? `<span class="mv-side">${mvT ? `<span class="mv-time">${escHtml(mvT)}</span>` : ''}${cl ? badgeHtml(cl, 'sm') : ''}</span>` : '');
        b.onclick = () => onPick(cell.i + 1);
        el.appendChild(b);
      }
    });
    if (row[0]) { appendMainComm(row[0].i + 1); appendVarsAt(el, varsObj, row[0].i + 1, 1); }
    if (row[1]) { appendMainComm(row[1].i + 1); appendVarsAt(el, varsObj, row[1].i + 1, 1); }
  });
  if (!activeSub && cur === sans.length) el.scrollTop = el.scrollHeight;
  else { const l = el.querySelector('.latest'); if (l) el.scrollTop = Math.max(0, l.offsetTop - el.clientHeight / 2); }
}
const RES = { '1-0': 'Putih menang', '0-1': 'Hitam menang', '1/2-1/2': 'Remis' };
const REASON = { CHECKMATE: 'skakmat', STALEMATE: 'stalemate', INSUFFICIENT_MATERIAL: 'materi tidak cukup', SEVENTYFIVE_MOVES: 'aturan 75 langkah',
  FIVEFOLD_REPETITION: 'pengulangan 5x', FIFTY_MOVES: 'aturan 50 langkah', THREEFOLD_REPETITION: 'pengulangan 3x',
  RESIGNATION: 'menyerah', DRAW_AGREED: 'remis disepakati', TIMEOUT: 'waktu habis' };
const overText = st => `🏁 ${RES[st.result] || st.result}${st.reason ? ' (' + (REASON[st.reason] || st.reason.toLowerCase()) + ')' : ''}`;

function showPromotionModal(modalEl, btnsEl, isWhite, onPick) {
  btnsEl.innerHTML = '';
  (isWhite ? ['Q', 'R', 'B', 'N'] : ['q', 'r', 'b', 'n']).forEach(p => {
    const btn = document.createElement('button');
    btn.innerHTML = PIECES_SVG[p];
    btn.onclick = () => { modalEl.classList.remove('show'); onPick(p.toLowerCase()); };
    btnsEl.appendChild(btn);
  });
  modalEl.onclick = e => { if (e.target === modalEl) modalEl.classList.remove('show'); };
  modalEl.classList.add('show');
}

// ---------- Jam catur (dipakai Main vs Patricia & 1v1) ----------
const CK = { play: { t: { w: 0, b: 0 }, inc: 0, on: false, last: Date.now() }, v1: { t: { w: 0, b: 0 }, inc: 0, on: false, last: Date.now() } };
function clockInit(key, v) {
  const [s, i] = String(v).split('+').map(x => +x || 0), c = CK[key];
  c.on = s > 0; c.t = { w: s, b: s }; c.inc = i; c.last = Date.now();
  updateClocks();
}
function activeSide(key) {
  const c = CK[key];
  if (!c.on) return null;
  if (key === 'play') {
    if (botState.over || !botState.moves.length) return null;
    return botBusy ? (botColor === 'w' ? 'b' : 'w') : botState.turn;
  }
  if (v1Sub || !v1State || v1State.over || !v1State.moves.length) return null;
  return v1State.turn;
}
const fmtClock = t => {
  t = Math.max(0, t || 0);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = Math.floor(t % 60);
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
};
function histClockFor(side) {
  if (!v1TimeData || !v1TimeData.clocks || !v1State) return null;
  const ply = v1Sub ? (typeof subChain === 'function' ? subChain(v1Sub)[0].branchPly : v1Sub.branchPly) : (v1View == null ? v1Moves.length : v1View);
  const startWhite = ((v1Start || START_FEN).split(' ')[1] || 'w') === 'w';
  for (let i = Math.min(ply, v1TimeData.clocks.length) - 1; i >= 0; i--) {
    const mover = ((i % 2 === 0) === startWhite) ? 'w' : 'b';
    if (mover === side && v1TimeData.clocks[i] != null) return v1TimeData.clocks[i];
  }
  return (v1TimeData.tc && v1TimeData.tc.base > 0) ? v1TimeData.tc.base : null;
}
function updateClocks() {
  for (const key of ['play', 'v1']) {
    const c = CK[key], act = activeSide(key);
    for (const side of ['w', 'b']) {
      const el = $(key + '-clk-' + side);
      if (!el) continue;
      if (c.on) {
        el.textContent = fmtClock(c.t[side]);
        el.classList.toggle('low', c.t[side] < 20);
      } else if (key === 'v1' && typeof v1TimeData !== 'undefined' && v1TimeData) {
        const ht = histClockFor(side);
        el.textContent = ht != null ? fmtClock(ht) : '';
        el.classList.toggle('low', ht != null && ht < 20);
      } else {
        el.textContent = '';
        el.classList.remove('low');
      }
      el.parentElement.classList.toggle('active', act === side);
    }
  }
}
function flagClock(key, side) {
  const st = key === 'play' ? botState : v1State;
  st.over = true; st.result = side === 'w' ? '0-1' : '1-0'; st.reason = 'TIMEOUT';
  beep(300, 0.5, 'triangle');
  if (key === 'play') { botSel = null; renderBotBoard(); updateBotStatus(); } else { v1Sel = null; render1v1(); update1v1Status(); }
}
setInterval(() => {
  const now = Date.now();
  for (const key of ['play', 'v1']) {
    const c = CK[key], dt = (now - c.last) / 1000;
    c.last = now;
    const act = activeSide(key);
    if (act) { c.t[act] -= dt; if (c.t[act] <= 0) { c.t[act] = 0; flagClock(key, act); } }
  }
  updateClocks();
}, 200);

// ---------- Navigasi tab, tinjau langkah, keyboard ----------
let activeTab = 'menu';
function switchTab(tab, skipInit) {
  activeTab = tab;
  const cont = document.querySelector('.container');
  if (cont) cont.classList.toggle('wide', tab === '1v1' || tab === 'train');
  ['menu', 'scan', 'play', '1v1', 'train'].forEach(t => {
    $('tab-' + t).classList.toggle('active', t === tab);
    $('view-' + t).classList.toggle('active', t === tab);
  });
  if (tab === 'menu') { refreshMenu(); refreshMistakeBadge(); }
  if (tab === 'train') initPuzzleHub();
  if (skipInit) return;
  if (tab === 'play' && !botState.initialized) newBotGame();
  if (tab === '1v1' && !v1State) load1v1Move(null);
}
function setView(key, ply) {
  if (key === 'play') { botView = ply; botSel = null; renderBotBoard(); }
  else {
    if (v1Retry) exitRetry(true);
    v1Sub = null; v1PreviewBest = false; v1HoverArrow = null; v1PinnedRef = null;
    v1Shapes = { circles: [], arrows: [] };
    v1View = ply; v1Sel = null;
    update1v1Status(); render1v1(); run1v1Analysis();
  }
}
function navStep(key, dir) {
  if (key === '1v1' && v1Sub) {
    const n = v1Sub.moves.length;
    const cur = v1Sub.view == null ? n : v1Sub.view;
    if (dir === 'prev') {
      if (cur <= 1) { exitSubToMain(v1Sub.branchPly); return; }
      v1Sub.view = cur - 1;
    } else if (dir === 'next') {
      if (cur >= n) return;
      v1Sub.view = cur + 1;
    } else if (dir === 'start') {
      v1Sub.view = 1;
    } else if (dir === 'end') {
      v1Sub.view = n;
    }
    v1Sel = null; v1HoverArrow = null; v1Shapes = { circles: [], arrows: [] };
    update1v1Status(); render1v1(); run1v1Analysis();
    return;
  }
  const st = key === 'play' ? botState : v1State;
  if (!st || !st.moves) return;
  const n = st.moves.length, cur0 = key === 'play' ? botView : v1View;
  let ply = cur0 == null ? n : Math.min(cur0, n);
  ply = dir === 'start' ? 0 : dir === 'end' ? n : dir === 'prev' ? ply - 1 : ply + 1;
  ply = Math.max(0, Math.min(n, ply));
  setView(key, ply >= n ? null : ply);
}
function flipView(key) {
  if (key === 'play') { botFlipExtra = !botFlipExtra; renderBotBoard(); }
  else { v1Flip = !v1Flip; render1v1(); }
}
document.addEventListener('keydown', e => {
  if (e.target.matches && e.target.matches('input[type=text],input[type=password],textarea,select')) return;
  if ($('pgn-modal').open) return;
  const k = e.key;
  if (activeTab === 'menu') {
    if (k === '1') switchTab('scan'); else if (k === '2') switchTab('play'); else if (k === '3') switchTab('1v1'); else if (k === '4') switchTab('train'); else return;
    e.preventDefault(); return;
  }
  if (activeTab === 'train') {
    if (handlePuzzleKey(k)) e.preventDefault();
    return;
  }
  if (activeTab !== 'play' && activeTab !== '1v1') return;
  if (activeTab === '1v1' && v1EditMode) {
    if (k === 'Escape') { cancelV1Edit(); e.preventDefault(); }
    else if (k === 'f' || k === 'F') { flipView('1v1'); e.preventDefault(); }
    return;
  }
  if (activeTab === '1v1' && v1Sub && k === 'Escape') { exitSubToMain(); e.preventDefault(); return; }
  if (k === 'ArrowLeft') navStep(activeTab, 'prev');
  else if (k === 'ArrowRight') navStep(activeTab, 'next');
  else if (k === 'ArrowUp' || k === 'Home') navStep(activeTab, 'start');
  else if (k === 'ArrowDown' || k === 'End') navStep(activeTab, 'end');
  else if (k === 'f' || k === 'F') flipView(activeTab);
  else if ((k === 'x' || k === 'X') && activeTab === '1v1') toggleThreat();
  else return;
  e.preventDefault();
});

// ---------- Menu utama ----------
function refreshMenu() {
  const nb = botState.moves.length, n1 = v1State ? v1State.moves.length : 0;
  $('menu-meta-play').textContent = !botState.initialized || !nb ? '' : (botState.over ? 'Game terakhir sudah selesai' : `▶ Lanjutkan game · ${nb} langkah`);
  $('menu-meta-1v1').textContent = n1 ? `▶ Lanjutkan · ${n1} langkah` : '';
}
function initMenuIcons() {
  const ico = (id, ps) => { const el = $(id); if (el) el.innerHTML = ps.map(p => `<span>${PIECES_SVG[p]}</span>`).join(''); };
  ico('ico-scan', ['N']); ico('ico-play', ['K', 'k']); ico('ico-1v1', ['P', 'p']);
  ico('ico-train', ['Q', 'n']);
}
function openEditor() {
  switchTab('scan', true);
  if (!$('scan-fen').value.trim()) $('scan-fen').value = START_FEN;
  $('scan-turn').value = $('scan-fen').value.split(' ')[1] || 'w';
  renderScanBoard();
  runScan(true);
}
let activeEngineShort = 'CSTal 2.07', activeEngineId = 'cstal', engineCaps = { multipv: false }, engineBootSynced = false;
function syncEngineUI(d) {
  if (!d) return;
  if (d.short_name) activeEngineShort = d.short_name;
  if (d.active) activeEngineId = d.active;
  if (typeof d.multipv === 'boolean') engineCaps.multipv = d.multipv;
  document.querySelectorAll('.eng-short').forEach(s => { s.textContent = activeEngineShort; });
  const sel = $('engine-sel');
  if (sel && Array.isArray(d.engines) && d.engines.length) {
    sel.innerHTML = d.engines.map(e => {
      const ico = e.id === 'cstal' ? '⚔️' : (e.id === 'patricia' ? '♞' : '⚙️');
      const role = e.role ? ` (${e.role})` : '';
      const miss = e.installed ? '' : ' [unduh]';
      return `<option value="${escHtml(e.id)}"${e.id === activeEngineId ? ' selected' : ''}>${ico} ${escHtml(e.short || e.label)}${escHtml(role)}${miss}</option>`;
    }).join('');
    sel.value = activeEngineId;
  }
  const el = $('engine-pill');
  if (el) {
    if (d.ready) {
      const cur = (d.engines || []).find(e => e.id === activeEngineId);
      const roleTxt = cur && cur.role ? ` (${cur.role})` : '';
      el.textContent = '● ' + (d.name || activeEngineShort) + ' siap' + roleTxt;
      el.className = 'engine-pill ok';
    } else if (d.error) {
      el.textContent = '⚠️ Engine gagal: ' + d.error;
      el.className = 'engine-pill err';
    }
  }
  const mpvNote = engineCaps.multipv ? 'Jumlah jalur kandidat (Multi-PV)' : `${activeEngineShort} mendukung 1 jalur utama (pilih Patricia untuk Multi-PV 2–5 jalur)`;
  if ($('v1-mpv')) $('v1-mpv').title = mpvNote;
  if ($('scan-mpv')) $('scan-mpv').title = mpvNote;
  if (typeof botState !== 'undefined' && botState.initialized) {
    renderBotBoard();
    updateBotStatus();
  }
}
async function switchEngine(id, silent) {
  const sel = $('engine-sel'), el = $('engine-pill');
  if (!id) return;
  if (sel) sel.disabled = true;
  if (el) { el.textContent = '⏳ Mengganti engine…'; el.className = 'engine-pill'; }
  try {
    const d = await post('/api/engine/select', { id });
    if (d && d.ok) {
      if (!silent) store.set('engine', d.active || id);
      syncEngineUI(d);
      if (activeTab === '1v1' && v1State && !v1EditMode) run1v1Analysis();
    } else {
      syncEngineUI(d);
      if (!silent && d && d.error) alert('Gagal mengganti engine: ' + d.error);
    }
  } catch (e) {
    if (el) { el.textContent = '⚠️ Gagal mengganti engine'; el.className = 'engine-pill err'; }
  } finally {
    if (sel) sel.disabled = false;
  }
}
async function pollEngine() {
  try {
    const d = await (await fetch('/status')).json();
    syncEngineUI(d);
    if (d.ready) {
      if (!engineBootSynced) {
        engineBootSynced = true;
        const saved = store.get('engine', '');
        if (saved && saved !== d.active && (d.engines || []).some(e => e.id === saved && e.installed)) {
          await switchEngine(saved, true);
        }
      }
      return;
    }
    if (d.error) return;
  } catch (e) {}
  setTimeout(pollEngine, 1500);
}

// ==================== 1. SCREENSHOT ANALYZER ====================
const cv = $('cv'), cx = cv.getContext('2d');
let scanImg = null, scanBlob = null, scanBox = null, scanDrag = null, scanSeq = 0;
let scanFlipped = false, scanDetFlip = false, scanView = 'auto', scanBestUci = null, editTool = null;
let scanEdited = false, scanDetectedFen = '';

function initPalette() {
  const pal = $('scan-pal');
  const items = [{ k: null, label: '🖱️ Normal' }, { k: 'DEL', label: '🗑️' },
    ...['K', 'Q', 'R', 'B', 'N', 'P', 'k', 'q', 'r', 'b', 'n', 'p'].map(k => ({ k, svg: PIECES_SVG[k] }))];
  items.forEach(it => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'pal-btn' + (it.k === editTool ? ' active' : '');
    if (it.svg) b.innerHTML = it.svg;
    else { b.textContent = it.label; b.style.width = 'auto'; b.style.padding = '0 8px'; b.style.fontSize = '0.78rem'; }
    b.onclick = () => { editTool = it.k; Array.from(pal.children).forEach(ch => ch.classList.remove('active')); b.classList.add('active'); };
    pal.appendChild(b);
  });
}
initPalette();

function applySquareEdit(fen, name, piece) {
  const g = parseFenRows(fen), c = name.charCodeAt(0) - 97, r = 8 - (+name[1]);
  g[r][c] = piece;
  const parts = fen.split(/\s+/), dflt = ['', 'w', '-', '-', '0', '1'];
  for (let i = 1; i < 6; i++) if (!parts[i]) parts[i] = dflt[i];
  parts[0] = rowsToFenPlacement(g);
  parts[2] = '-';
  parts[3] = '-';
  scanEdited = true;
  $('scan-fen').value = parts.join(' ');
  renderScanBoard();
  runScan(true);
}

function renderScanBoard() {
  const fen = $('scan-fen').value.trim() || START_FEN;
  drawBoard({
    el: $('scan-bd'), ar: $('scan-ar'), fen, flipped: scanFlipped, arrow: scanBestUci,
    onClick: name => {
      if (!editTool) return;
      applySquareEdit(fen, name, editTool === 'DEL' ? null : editTool);
    }
  });
  Array.from($('scan-bd').children).forEach(sq => {
    sq.oncontextmenu = e => {
      e.preventDefault();
      applySquareEdit($('scan-fen').value.trim() || START_FEN, sq.dataset.name, null);
    };
  });
}
renderScanBoard();

function setScanBlob(b) {
  scanBlob = b;
  scanEdited = false;
  scanDetectedFen = '';
  const i = new Image();
  i.onload = () => { scanImg = i; scanBox = null; cv.width = i.naturalWidth; cv.height = i.naturalHeight; drawScanCanvas(); runScan(false); };
  i.src = URL.createObjectURL(b);
}
function drawScanCanvas() {
  if (!scanImg) return;
  cx.drawImage(scanImg, 0, 0);
  if (scanBox) {
    cx.strokeStyle = '#ff3b3b';
    cx.lineWidth = Math.max(3, cv.width / 220);
    cx.strokeRect(scanBox[0], scanBox[1], scanBox[2] - scanBox[0], scanBox[3] - scanBox[1]);
  }
}
function cvPos(e) { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) * cv.width / r.width, (e.clientY - r.top) * cv.height / r.height]; }
cv.onpointerdown = e => { if (scanImg) { scanDrag = cvPos(e); cv.setPointerCapture(e.pointerId); } };
cv.onpointermove = e => {
  if (!scanDrag) return;
  const p = cvPos(e);
  scanBox = [Math.min(scanDrag[0], p[0]), Math.min(scanDrag[1], p[1]), Math.max(scanDrag[0], p[0]), Math.max(scanDrag[1], p[1])];
  drawScanCanvas();
};
cv.onpointerup = () => {
  scanDrag = null;
  if (scanBox && scanBox[2] - scanBox[0] < 30) { scanBox = null; drawScanCanvas(); return; }
  if (scanBox && scanImg) { scanEdited = false; runScan(false); }
};
$('file').onchange = e => e.target.files[0] && setScanBlob(e.target.files[0]);
document.addEventListener('paste', e => {
  if (!e.clipboardData) return;
  for (const it of e.clipboardData.items) {
    if (it.type.startsWith('image/')) { switchTab('scan'); setScanBlob(it.getAsFile()); }
  }
});
document.addEventListener('dragover', e => e.preventDefault());
document.addEventListener('drop', e => {
  e.preventDefault();
  const f = e.dataTransfer.files[0];
  if (f && f.type.startsWith('image/')) { switchTab('scan'); setScanBlob(f); }
});

// "Saya main" hanya mengatur giliran & arah TAMPILAN papan. Deteksi arah gambar tetap otomatis.
function scanSide(c) {
  scanView = c;
  ['bw', 'bb', 'ba'].forEach(id => $(id).classList.remove('active-pill'));
  $({ w: 'bw', b: 'bb', auto: 'ba' }[c]).classList.add('active-pill');
  if (c === 'auto') { scanFlipped = scanDetFlip; renderScanBoard(); return; }
  $('scan-turn').value = c;
  scanFlipped = (c === 'b');
  const cur = $('scan-fen').value.trim();
  if (cur) {
    const p = cur.split(/\s+/);
    if (p.length >= 2) { p[1] = c; $('scan-fen').value = p.join(' '); }
    renderScanBoard();
    runScan(true);
  } else if (scanBlob) {
    runScan(false);
  }
}
function swapScanTurn() {
  const p = $('scan-fen').value.trim().split(/\s+/);
  if (p.length < 2) return;
  const c = p[1] === 'w' ? 'b' : 'w';
  $('scan-turn').value = c; p[1] = c;
  if (p.length > 3) p[3] = '-';
  $('scan-fen').value = p.join(' ');
  runScan(true);
}
function rotateScanFen() {
  const p = $('scan-fen').value.trim().split(/\s+/);
  if (!p[0]) return;
  p[0] = rowsToFenPlacement(parseFenRows(p[0]).reverse().map(r => r.reverse()));
  if (p.length > 2) p[2] = '-';
  if (p.length > 3) p[3] = '-';
  scanEdited = true;
  $('scan-fen').value = p.join(' ');
  runScan(true);
}
function resetScanEdits() {
  if (!scanDetectedFen) return;
  $('scan-fen').value = scanDetectedFen;
  scanEdited = false;
  renderScanBoard();
  runScan(true);
}
async function runScan(useFen) {
  const my = ++scanSeq;
  const fd = new FormData();
  fd.append('depth', $('scan-depth').value);
  fd.append('multipv', $('scan-mpv').value);
  fd.append('time', $('scan-time').value);
  fd.append('turn', $('scan-turn').value);
  fd.append('flip', $('scan-flip').value);
  fd.append('side_hint', scanView);
  fd.append('swap', $('scan-swap').value);
  if (useFen) {
    const curFen = $('scan-fen').value.trim();
    if (!curFen) return;
    fd.append('fen', curFen);
  } else {
    if (!scanBlob) return;
    fd.append('image', scanBlob);
    if (scanBox) fd.append('box', JSON.stringify(scanBox.map(Math.round)));
  }
  const msgEl = $('scan-msg'), evEl = $('scan-eval');
  msgEl.style.display = 'flex'; msgEl.className = 'status-banner';
  msgEl.textContent = `⏳ ${activeEngineShort} sedang menganalisis posisi...`;
  evEl.style.display = 'none';
  scanBestUci = null;
  try {
    const d = await (await fetch('/analyze', { method: 'POST', body: fd })).json();
    if (my !== scanSeq || d.aborted) return;
    if (d.box) { scanBox = d.box; drawScanCanvas(); }
    if (typeof d.flipped === 'boolean') { scanDetFlip = d.flipped; if (scanView === 'auto') scanFlipped = d.flipped; }
    if (d.fen) {
      $('scan-fen').value = d.fen;
      if (!useFen) { scanDetectedFen = d.fen; scanEdited = false; }
    }
    if (d.error) {
      msgEl.className = 'status-banner err'; msgEl.textContent = '⚠️ ' + d.error;
      renderScanBoard();
      return;
    }
    msgEl.style.display = 'none';
    scanBestUci = d.best_uci;
    renderScanBoard();
    evEl.style.display = 'block';
    const opHtml = d.opening ? `<div class="opening-pill" style="margin-bottom:6px"><span aria-hidden="true">📖</span> <b>${escHtml(d.opening.eco)}</b> · ${escHtml(d.opening.name)}</div>` : '';
    const lines = (d.lines && d.lines.length) ? d.lines : [{ best_uci: d.best_uci, best_san: d.best_san, score: d.score, cp_w: d.cp_w, pv: d.pv, depth: d.depth }];
    const linesHtml = lines.map((ln, idx) => {
      const toks = (ln.pv || ln.best_san || '').split(' ');
      const rest = toks.slice(1).join(' ');
      return `<button type="button" class="mpv-line" data-uci="${escHtml(ln.best_uci)}" title="Klik atau arahkan kursor untuk melihat panah jalur #${idx + 1}">
        <span class="mpv-sc ${(ln.cp_w ?? 0) >= 0 ? 'pos' : 'neg'}">${escHtml(ln.score)}</span>
        <span class="mpv-pv"><b>${escHtml(toks[0] || ln.best_san)}</b>${rest ? ' ' + escHtml(rest) : ''}</span>
        <span class="muted" style="font-size:0.74rem">d${ln.depth}</span>
      </button>`;
    }).join('');
    const detBadge = (d.detect_ms != null) ? `<span class="muted" style="font-size:0.76rem;margin-left:8px" title="Waktu deteksi papan & bidak">⚡ ${d.detect_ms} ms</span>` : '';
    evEl.innerHTML = opHtml +
      `<div style="font-size:1.05rem;margin-bottom:6px">🎯 Langkah Terbaik (${d.turn === 'w' ? 'Putih' : 'Hitam'}): <b>${escHtml(d.best_san)}</b> <span style="color:var(--accent);margin-left:6px">(${escHtml(d.score)}, depth ${d.depth})</span>${detBadge}</div>` +
      `<div class="mpv-list">${linesHtml}</div>` +
      (d.method === 'generik' ? `<div style="font-size:0.8rem;color:var(--warn);margin-top:6px">🔎 Tema bidak khusus: dibaca dari bentuk siluet & warna terang/gelap. Jika ada yang meleset, klik bidak di palette bawah (atau klik kanan petak untuk menghapus).</div>` : '');
    let locked = d.best_uci;
    evEl.querySelectorAll('.mpv-line').forEach(btn => {
      const u = btn.dataset.uci;
      btn.onmouseenter = () => { scanBestUci = u; renderScanBoard(); };
      btn.onclick = () => { locked = u; scanBestUci = u; renderScanBoard(); };
    });
    const listEl = evEl.querySelector('.mpv-list');
    if (listEl) listEl.onmouseleave = () => { scanBestUci = locked; renderScanBoard(); };
  } catch (e) {
    msgEl.className = 'status-banner err'; msgEl.textContent = 'Error: ' + e;
  }
}
function openInScan() {
  const fen = v1State ? viewInfo(v1State, v1View).fen : '';
  switchTab('scan', true);
  if (!fen) return;
  $('scan-fen').value = fen;
  $('scan-turn').value = fen.split(' ')[1] || 'w';
  scanView = 'auto'; scanDetFlip = v1Flip; scanFlipped = v1Flip;
  ['bw', 'bb'].forEach(id => $(id).classList.remove('active-pill'));
  $('ba').classList.add('active-pill');
  renderScanBoard();
  runScan(true);
}

// ==================== 2. MAIN VS PATRICIA ====================
let botState = { initialized: false, start: null, fen: START_FEN, moves: [], sans: [], fens: [START_FEN], legal: [], turn: 'w', over: false, check: false, san: null };
let botColor = 'w', botSel = null, botBusy = false, botHintUci = null, botView = null, botStart = null, botReq = 0, botFlipExtra = false;

function renderBotBoard() {
  const v = viewInfo(botState, botView);
  const flipped = (botColor === 'b') !== botFlipExtra;
  const canMove = v.live && !botBusy && !botState.over && botState.turn === botColor;
  const targets = botSel && v.live ? new Set(botState.legal.filter(m => m.startsWith(botSel)).map(m => m.slice(2, 4))) : null;
  drawBoard({
    el: $('play-bd'), ar: $('play-ar'), fen: v.fen, flipped, last: v.last,
    sel: v.live ? botSel : null, targets,
    check: inCheck(botState, v) ? kingSq(v.fen, v.fen.split(' ')[1]) : null,
    arrow: v.live ? botHintUci : null,
    onClick: onBotSqClick, canDrag: (n, p) => canMove && isMine(p, botColor), onMove: botAttempt, rerender: renderBotBoard
  });
  fillBars('play', v.fen, flipped, { w: botColor === 'w' ? 'Kamu' : activeEngineShort, b: botColor === 'b' ? 'Kamu' : activeEngineShort });
  renderMoves($('play-moves'), botState, botView, null, ply => setView('play', ply >= botState.moves.length ? null : ply));
  $('play-turn-badge').textContent = !v.live ? `Meninjau langkah ${v.ply}/${botState.moves.length}` :
    (botState.over ? 'Permainan Selesai' : (botState.turn === botColor ? 'Giliranmu' : `Giliran ${activeEngineShort}`));
}
function updateBotStatus() {
  const el = $('play-status'), cta = $('play-review-cta');
  el.className = 'status-banner';
  if (botState.over) {
    const won = (botState.result === '1-0' && botColor === 'w') || (botState.result === '0-1' && botColor === 'b');
    el.textContent = overText(botState) + (won ? ' 🎉 Kamu menang!' : '');
    if (botState.moves.length) {
      cta.style.display = 'flex';
      cta.innerHTML = `<button type="button" class="primary" onclick="openBotIn1v1(true)" style="width:100%">📊 Review Game Lengkap (Akurasi &amp; Game Rating)</button>`;
    } else {
      cta.style.display = 'none'; cta.innerHTML = '';
    }
    return;
  }
  cta.style.display = 'none'; cta.innerHTML = '';
  if (botBusy) { el.textContent = `🤔 ${activeEngineShort} sedang berpikir...`; return; }
  const last = botState.san ? `${activeEngineShort}: ${botState.san}. ` : '';
  el.textContent = `${last}${botState.check ? '⚠️ SKAK! ' : ''}Giliranmu (${botColor === 'w' ? 'Putih' : 'Hitam'}).`;
}
function errBot(msg) { const el = $('play-status'); el.className = 'status-banner err'; el.textContent = msg; }

function onBotSqClick(name, p) {
  if (botBusy || botState.over || botView != null || botState.turn !== botColor) return;
  if (botSel && botState.legal.some(m => m.startsWith(botSel + name))) { botAttempt(botSel, name); return; }
  botSel = isMine(p, botColor) ? name : null;
  renderBotBoard();
}
async function botAttempt(from, to) {
  if (botBusy || botState.over || botView != null || !botState.legal.some(m => m.startsWith(from + to))) { botSel = null; renderBotBoard(); return; }
  botSel = null; botHintUci = null;
  $('play-hint-box').style.display = 'none';
  const base = from + to;
  if (botState.legal.includes(base + 'q')) {
    renderBotBoard();
    showPromotionModal($('play-promo'), $('play-promo-btns'), botColor === 'w', promo => sendBotMove(base + promo));
    return;
  }
  await sendBotMove(base);
}
// Langkah pemain langsung tampil (/board), lalu Patricia menjawab (/play).
async function sendBotMove(move) {
  const my = ++botReq;
  botBusy = true; botSel = null;
  updateBotStatus();
  if (move) {
    const r1 = await post('/board', { start: botStart, moves: botState.moves, move });
    if (my !== botReq) return;
    if (r1.error) { botBusy = false; errBot(r1.error); renderBotBoard(); return; }
    botState = { ...r1, initialized: true, san: null }; botStart = r1.start; botView = null;
    if (CK.play.on) CK.play.t[botColor] += CK.play.inc;
    moveSound(r1.sans, r1.over);
    renderBotBoard();
    if (r1.over) { botBusy = false; updateBotStatus(); return; }
    updateBotStatus();
  }
  const d = await post('/play', { start: botStart, moves: botState.moves, color: botColor, level: +$('play-lv').value });
  if (my !== botReq) return;
  botBusy = false;
  if (d.error) { errBot(d.error); renderBotBoard(); return; }
  botState = { ...d, initialized: true }; botStart = d.start; botView = null;
  if (d.ai_uci) {
    if (CK.play.on) CK.play.t[botColor === 'w' ? 'b' : 'w'] += CK.play.inc;
    moveSound(d.sans, d.over);
  }
  renderBotBoard();
  updateBotStatus();
}
function newBotGame() {
  let side = $('play-side').value;
  if (side === 'r') side = Math.random() < 0.5 ? 'w' : 'b';
  botColor = side; botStart = null; botFlipExtra = false;
  botState = { initialized: true, start: null, fen: START_FEN, moves: [], sans: [], fens: [START_FEN], legal: [], turn: 'w', over: false, check: false, san: null };
  botSel = null; botHintUci = null; botView = null;
  $('play-hint-box').style.display = 'none';
  clockInit('play', $('play-clock').value);
  sendBotMove(null);
}
function undoBotMove() {
  if (botBusy || !botState.moves.length) return;
  const drop = (botState.turn === botColor && botState.moves.length >= 2) ? 2 : 1;
  botState.moves = botState.moves.slice(0, -drop);
  botState.over = false; botSel = null; botHintUci = null; botView = null;
  $('play-hint-box').style.display = 'none';
  sendBotMove(null);
}
async function askBotHint() {
  if (botBusy || botState.over || botView != null) return;
  const hb = $('play-hint-box');
  hb.style.display = 'block'; hb.textContent = '⏳ Meminta saran langkah terbaik...';
  const fd = new FormData();
  fd.append('fen', botState.fen); fd.append('time', '1.0');
  try {
    const d = await (await fetch('/analyze', { method: 'POST', body: fd })).json();
    if (d.best_uci) { botHintUci = d.best_uci; renderBotBoard(); hb.innerHTML = `💡 Saran: <b>${d.best_san}</b> (${d.score}) · <small>${d.pv}</small>`; }
    else hb.textContent = d.error || 'Saran tidak tersedia.';
  } catch (e) { hb.textContent = 'Gagal memuat saran.'; }
}
function botResign() {
  if (botBusy || botState.over || !botState.moves.length) return;
  if (!confirm('Yakin ingin menyerah?')) return;
  botState.over = true; botState.result = botColor === 'w' ? '0-1' : '1-0'; botState.reason = 'RESIGNATION';
  botSel = null; botHintUci = null;
  beep(300, 0.5, 'triangle');
  renderBotBoard(); updateBotStatus();
}
async function botOfferDraw() {
  if (botBusy || botState.over || botView != null || botState.turn !== botColor || botState.moves.length < 2) return;
  const hb = $('play-hint-box');
  hb.style.display = 'block'; hb.textContent = '🤝 Menawarkan remis...';
  botBusy = true;
  const d = await post('/draw_offer', { start: botStart, moves: botState.moves, color: botColor });
  botBusy = false;
  if (d.error) { hb.textContent = d.error; return; }
  hb.textContent = (d.accepted ? '🤝 ' : '❌ ') + d.message;
  if (d.accepted) {
    botState.over = true; botState.result = '1/2-1/2'; botState.reason = 'DRAW_AGREED'; botSel = null;
    renderBotBoard(); updateBotStatus();
  }
}
function openBotIn1v1(review) {
  if (!botState.moves.length) return;
  const lv = $('play-lv').value;
  open1v1({
    start: botStart,
    moves: botState.moves.slice(),
    flip: (botColor === 'b') !== botFlipExtra,
    white: botColor === 'w' ? 'Kamu' : `${activeEngineShort} (Lv.${lv})`,
    black: botColor === 'b' ? 'Kamu' : `${activeEngineShort} (Lv.${lv})`,
    site: `${activeEngineShort} Engine`,
    result: botState.over ? botState.result : null,
    review
  });
}

// ==================== 3. MODE 1 VS 1 & PAPAN ANALISA ====================
let v1State = null, v1Start = null, v1Moves = [], v1RedoStack = [], v1Flip = false, v1Sel = null, v1Best = null;
let v1Seq = 0, v1Req = 0, v1View = null, v1Review = null, v1Reviewing = false;
let v1Sub = null, v1Vars = {}, v1VarSeq = 0;
let v1Meta = { white: 'Putih', black: 'Hitam', result: null, termination: '', site: 'Lokal', date: '', whiteElo: '', blackElo: '', opening: null, userSide: null };
let v1HoverArrow = null, v1PreviewBest = false, v1Retry = null, v1RetryReq = 0, v1AbortCtrl = null, v1RenderedReview = null, v1RenderedMetaKey = '';
let v1EditMode = false, v1EditFen = START_FEN, v1EditTool = 'MOVE', v1EditSel = null;
let v1Threat = false, v1Shapes = { circles: [], arrows: [] }, v1MainAnn = {};
let v1WhyOpen = false, v1PinnedRef = null, v1BaseOverlay = { arrows: [], circles: [] };
let v1TimeData = null, v1RightTab = 'review';
let v1ExpSeq = 0, v1ExpCache = {}, v1ExpLastKey = '';
function findSubById(id, pool = v1Vars) {
  if (!id || !pool) return null;
  for (const list of Object.values(pool)) {
    for (const s of (list || [])) {
      if (s.id === id) return s;
      if (s.children) { const hit = findSubById(id, s.children); if (hit) return hit; }
    }
  }
  return null;
}
function subChain(sub) {
  const out = [];
  let cur = sub, guard = 0;
  while (cur && guard++ < 40) { out.unshift(cur); cur = cur.parentId ? findSubById(cur.parentId) : null; }
  return out;
}
function hydrateAnnList(arr) {
  const out = {};
  (arr || []).forEach((a, i) => {
    if (!a) return;
    const c = (a.comment || '').trim(), n = nagCode(a.nag);
    if (c || n) out[i + 1] = { comment: c, nag: n };
  });
  return out;
}
function hydrateVarsTree(rawTree, parentId = null) {
  const out = {};
  for (const [k, arr] of Object.entries(rawTree || {})) {
    const list = [];
    for (const it of (arr || [])) {
      if (!it || !it.moves || !it.moves.length) continue;
      const sid = ++v1VarSeq;
      const sub = {
        id: sid, parentId, branchPly: +k, branchFen: it.branchFen || START_FEN,
        moves: it.moves.slice(),
        state: {
          start: it.branchFen || START_FEN,
          fen: (it.fens && it.fens.length) ? it.fens[it.fens.length - 1] : (it.branchFen || START_FEN),
          moves: it.moves.slice(), sans: it.sans || [],
          fens: it.fens || [it.branchFen || START_FEN], legals: it.legals || [],
          over: false, check: !!(it.sans && it.sans.length && /[+#]$/.test(it.sans[it.sans.length - 1])), opening: null
        },
        view: 1, redo: [], ann: hydrateAnnList(it.ann), clocks: it.clocks || [], children: {}
      };
      if (it.children) sub.children = hydrateVarsTree(it.children, sid);
      list.push(sub);
    }
    if (list.length) out[+k] = list;
  }
  return out;
}
function serializeAnnDict(annObj) {
  const out = {};
  for (const [k, a] of Object.entries(annObj || {})) {
    if (!a) continue;
    const c = (a.comment || '').trim(), n = nagCode(a.nag);
    if (c || n) out[k] = { comment: c, nag: n };
  }
  return out;
}
function serializeVarsTree(pool = v1Vars) {
  const out = {};
  for (const [k, list] of Object.entries(pool || {})) {
    const arr = [];
    for (const s of (list || [])) {
      if (!s.moves || !s.moves.length) continue;
      arr.push({
        branchPly: s.branchPly, branchFen: s.branchFen, moves: s.moves,
        ann: serializeAnnDict(s.ann), clocks: s.clocks || [],
        children: serializeVarsTree(s.children)
      });
    }
    if (arr.length) out[k] = arr;
  }
  return out;
}
function toggleThreat(force) {
  v1Threat = typeof force === 'boolean' ? force : !v1Threat;
  const b = $('v1-threat-btn');
  if (b) { b.classList.toggle('an-btn-on', v1Threat); b.setAttribute('aria-pressed', v1Threat ? 'true' : 'false'); }
  if (v1Threat) run1v1Analysis();
  else { render1v1(); const c = cur1v1(); if (v1Best && c && v1Best.forFen === c.fen) show1v1Eval(v1Best); }
}
function on1v1DrawShape(kind, shape) {
  if (!shape) return;
  if (kind === 'circle') {
    const idx = v1Shapes.circles.findIndex(x => x.sq === shape.sq && x.color === shape.color);
    v1Shapes.circles = v1Shapes.circles.filter(x => x.sq !== shape.sq);
    if (idx === -1) v1Shapes.circles.push(shape);
  } else if (kind === 'arrow') {
    const idx = v1Shapes.arrows.findIndex(x => x.uci === shape.uci && x.color === shape.color);
    v1Shapes.arrows = v1Shapes.arrows.filter(x => x.uci !== shape.uci);
    if (idx === -1) v1Shapes.arrows.push(shape);
  }
  render1v1();
}
function syncAnnBar() {
  const lbl = $('v1-ann-lbl'), sel = $('v1-nag-sel'), inp = $('v1-note-inp');
  if (!lbl || !sel || !inp) return;
  const c = cur1v1();
  if (!c || v1EditMode || c.ply <= 0) {
    lbl.textContent = 'Awal'; sel.value = ''; sel.disabled = true; inp.value = ''; inp.disabled = true;
    inp.placeholder = 'Pilih langkah untuk catatan...';
    return;
  }
  const baseFen = c.isSub ? (c.sub.branchFen || START_FEN) : (v1Start || START_FEN);
  const sp = baseFen.split(' '), off = sp[1] === 'b' ? 1 : 0, sn = parseInt(sp[5]) || 1;
  const k = (c.ply - 1) + off, mn = sn + (k >> 1), sep = (k & 1) ? '...' : '.';
  const san = (c.st && c.st.sans && c.st.sans[c.ply - 1]) || '';
  lbl.textContent = `${mn}${sep}${san}`;
  const dict = c.isSub ? (c.sub.ann || {}) : v1MainAnn;
  const curA = dict[c.ply] || {};
  sel.disabled = false; inp.disabled = false;
  sel.value = nagSym(curA.nag) || '';
  if (document.activeElement !== inp) inp.value = curA.comment || '';
  inp.placeholder = 'Komentar langkah ini...';
}
function saveMoveAnn() {
  const c = cur1v1();
  if (!c || c.ply <= 0) return;
  const dict = c.isSub ? (c.sub.ann = c.sub.ann || {}) : v1MainAnn;
  const nag = nagCode($('v1-nag-sel').value);
  const txt = $('v1-note-inp').value.trim();
  if (!txt && !nag) delete dict[c.ply];
  else dict[c.ply] = { comment: txt, nag };
  const r = reviewValid() ? v1Review : null;
  renderMoves($('v1-moves'), v1State, c.isSub ? -1 : v1View, r ? r.classes : null, ply => setView('v1', ply >= v1State.moves.length ? null : ply), v1Vars, v1Sub, v1MainAnn, v1TimeData);
}
function switchRightTab(tab) {
  v1RightTab = tab === 'explorer' ? 'explorer' : 'review';
  const isExp = v1RightTab === 'explorer';
  $('v1-rtab-review').classList.toggle('active', !isExp);
  $('v1-rtab-explorer').classList.toggle('active', isExp);
  $('v1-rtab-review').setAttribute('aria-selected', !isExp ? 'true' : 'false');
  $('v1-rtab-explorer').setAttribute('aria-selected', isExp ? 'true' : 'false');
  $('v1-review-panel').style.display = isExp ? 'none' : '';
  $('v1-explorer-panel').style.display = isExp ? 'flex' : 'none';
  if (isExp) loadExplorer(true);
}
function onExplorerDbChange() {
  store.set('exp_db', $('v1-exp-db').value);
  loadExplorer(true);
}
function useEcoExplorer() { $('v1-exp-db').value = 'eco'; onExplorerDbChange(); }
function saveLichessToken() {
  const t = $('v1-exp-token').value.trim();
  store.set('lichess_token', t);
  loadExplorer(true);
}
function renderExplorerData(d) {
  const meta = $('v1-exp-meta'), list = $('v1-exp-list'), tokRow = $('v1-exp-token-row');
  if (tokRow) tokRow.style.display = (d.need_token || (store.get('lichess_token', '') && (d.mode === 'masters' || d.mode === 'lichess'))) ? 'flex' : 'none';
  if (d.need_token && $('v1-exp-token') && !$('v1-exp-token').value) $('v1-exp-token').value = store.get('lichess_token', '');
  const opTxt = d.opening ? `<b>${escHtml(d.opening.eco)}</b> · ${escHtml(d.opening.name)}` : '';
  let moves = d.moves || [];
  let isFallback = false;
  if (!d.ok) {
    if (d.need_games) {
      meta.innerHTML = `<span class="muted">Belum ada cache game pribadi. Klik <b>Muat Game</b> (Chess.com/Lichess) terlebih dulu.</span>`;
      list.innerHTML = ''; return;
    }
    const errHtml = `<span style="color:#fca5a5">${escHtml(d.error || 'Gagal memuat explorer.')}</span>`;
    meta.innerHTML = errHtml + (d.mode !== 'eco' ? ' <button type="button" class="sm" onclick="useEcoExplorer()">Pakai ECO Lokal</button>' : '');
    if (d.fallback && d.fallback.moves && d.fallback.moves.length) {
      moves = d.fallback.moves; isFallback = true;
      meta.innerHTML += `<div class="muted" style="width:100%">Cadangan Teori ECO Lokal${opTxt ? ' · ' + opTxt : ''}:</div>`;
    } else { list.innerHTML = ''; return; }
  } else if (d.mode === 'eco' || isFallback) {
    meta.innerHTML = `<span>${opTxt || 'Posisi Pembukaan / Awal'}</span><span class="muted">${moves.length} jalur teori</span>`;
  } else {
    const tot = (d.white || 0) + (d.draws || 0) + (d.black || 0);
    const pw = tot ? Math.round(d.white * 100 / tot) : 0, pb = tot ? Math.round(d.black * 100 / tot) : 0;
    const prefix = d.mode === 'personal' ? `${d.games_scanned || 0} game` : (d.mode === 'masters' ? 'Masters' : 'Lichess');
    meta.innerHTML = `<span>${prefix} · <b>${tot.toLocaleString()}</b> posisi (${pw}% / ${Math.max(0, 100 - pw - pb)}% / ${pb}%)</span>${opTxt ? `<span>${opTxt}</span>` : ''}`;
  }
  if (!moves.length) {
    list.innerHTML = '<div class="muted" style="padding:10px;text-align:center;font-size:0.78rem">Tidak ada data langkah teori untuk posisi ini.</div>';
    return;
  }
  list.innerHTML = moves.map(mv => {
    if (d.mode === 'eco' || isFallback) {
      return `<button type="button" class="exp-row" data-uci="${escHtml(mv.uci)}" title="${escHtml(mv.name || mv.san)}">
        <span class="exp-san">${escHtml(mv.san)}</span>
        <span class="exp-cnt">${mv.lines_count || 1}×</span>
        <span class="muted" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml((mv.eco ? mv.eco + ' ' : '') + (mv.name || ''))}</span>
      </button>`;
    }
    const t = Math.max(1, (mv.white || 0) + (mv.draws || 0) + (mv.black || 0));
    const wp = (mv.white * 100 / t), dp = (mv.draws * 100 / t), bp = (mv.black * 100 / t);
    return `<button type="button" class="exp-row" data-uci="${escHtml(mv.uci)}" title="${escHtml(mv.san)}: Putih ${mv.white} · Remis ${mv.draws} · Hitam ${mv.black}">
      <span class="exp-san">${escHtml(mv.san)}</span>
      <span class="exp-cnt">${t}</span>
      <div class="exp-wdl">
        <div class="exp-w" style="width:${wp.toFixed(1)}%">${wp >= 18 ? Math.round(wp) + '%' : ''}</div>
        <div class="exp-d" style="width:${dp.toFixed(1)}%">${dp >= 18 ? Math.round(dp) + '%' : ''}</div>
        <div class="exp-b" style="width:${bp.toFixed(1)}%">${bp >= 18 ? Math.round(bp) + '%' : ''}</div>
      </div>
    </button>`;
  }).join('');
  list.querySelectorAll('.exp-row').forEach(btn => { btn.onclick = () => play1v1Uci(btn.dataset.uci); });
}
async function loadExplorer(force) {
  if (v1RightTab !== 'explorer' || !v1State || v1EditMode) return;
  const c = cur1v1();
  if (!c) return;
  const dbSel = $('v1-exp-db');
  if (dbSel && !dbSel.dataset.init) {
    dbSel.dataset.init = '1';
    const sv = store.get('exp_db', 'eco');
    if (['eco', 'personal', 'masters', 'lichess'].includes(sv)) dbSel.value = sv;
  }
  const db = dbSel ? dbSel.value : 'eco';
  const key = db + '|' + c.fen;
  if (!force && key === v1ExpLastKey && v1ExpCache[key]) { renderExplorerData(v1ExpCache[key]); return; }
  v1ExpLastKey = key;
  if (!force && v1ExpCache[key]) { renderExplorerData(v1ExpCache[key]); return; }
  const my = ++v1ExpSeq;
  $('v1-exp-meta').textContent = '⏳ Memuat Opening Explorer…';
  try {
    const d = await post('/explorer', { fen: c.fen, db, token: store.get('lichess_token', '') });
    if (my !== v1ExpSeq) return;
    if (d.ok) v1ExpCache[key] = d;
    renderExplorerData(d);
  } catch (e) {
    if (my !== v1ExpSeq) return;
    $('v1-exp-meta').textContent = '⚠️ ' + e;
  }
}
function v1SiteLabel(raw) {
  const s = String(raw || '').trim();
  if (!s || s === '?') return 'Lokal';
  if (/chess\.com/i.test(s)) return 'Chess.com';
  if (/lichess/i.test(s)) return 'Lichess.org';
  return s;
}
function renderV1Meta() {
  const el = $('v1-meta-strip');
  if (!el) return;
  let resTxt = 'Analisa Bebas';
  if (v1EditMode) resTxt = 'Mode Edit Posisi';
  else if (v1Meta.termination && !/^(normal|unterminated|\?)$/i.test(v1Meta.termination)) resTxt = v1Meta.termination;
  else if (v1State && v1State.over) resTxt = overText(v1State).replace(/^🏁\s*/, '');
  else if (v1Meta.result && v1Meta.result !== '*') resTxt = (RES[v1Meta.result] ? RES[v1Meta.result] + ' (' + v1Meta.result + ')' : v1Meta.result);
  const dt = (v1Meta.date && !/^[?.]+$/.test(v1Meta.date)) ? v1Meta.date : 'Hari ini';
  el.innerHTML =
    `<span><b>Site :</b> ${escHtml(v1SiteLabel(v1Meta.site))}</span>` +
    `<span><b>Date :</b> ${escHtml(dt)}</span>` +
    `<span><b>Result :</b> ${escHtml(resTxt)}</span>`;
}
function syncV1CfgLabel() {
  const b = $('v1-cfg-btn');
  if (!b) return;
  const dep = $('v1-depth') ? $('v1-depth').value : '8';
  const mpv = $('v1-mpv') ? $('v1-mpv').value : '1';
  const st = $('v1-rstrict') ? $('v1-rstrict').value : 'standard';
  const stLbl = st === 'strict' ? ' · Ketat' : (st === 'lenient' ? ' · Longgar' : '');
  b.textContent = `⚙ ${dep === '0' ? 'waktu' : 'd' + dep} · ${mpv}j${stLbl}`;
}
function onStrictChange() {
  const s = $('v1-rstrict');
  if (s) store.set('rstrict', s.value);
  syncV1CfgLabel();
}
function toggleV1Cfg(force) {
  const d = $('v1-cfg-drawer'), b = $('v1-cfg-btn');
  if (!d || !b) return;
  const show = typeof force === 'boolean' ? force : !d.classList.contains('show');
  d.classList.toggle('show', show);
  b.setAttribute('aria-expanded', show ? 'true' : 'false');
}
function initV1Palette() {
  const pal = $('v1-edit-pal');
  if (!pal || pal.children.length) return;
  const items = [
    { k: 'MOVE', label: '✋ Pindah', title: 'Klik dua kotak atau seret bidak untuk memindahkan' },
    { k: 'DEL', label: '🗑️ Hapus', title: 'Klik kotak untuk menghapus bidak' },
    ...['K', 'Q', 'R', 'B', 'N', 'P', 'k', 'q', 'r', 'b', 'n', 'p'].map(k => ({ k, svg: PIECES_SVG[k], title: 'Taruh bidak ' + k }))
  ];
  items.forEach(it => {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.tool = it.k;
    b.title = it.title;
    b.className = 'pal-btn' + (it.k === v1EditTool ? ' active' : '');
    b.setAttribute('aria-pressed', it.k === v1EditTool ? 'true' : 'false');
    if (it.svg) b.innerHTML = it.svg;
    else { b.textContent = it.label; b.style.width = 'auto'; b.style.padding = '0 8px'; b.style.fontSize = '0.76rem'; }
    b.onclick = () => {
      v1EditTool = it.k; v1EditSel = null;
      Array.from(pal.children).forEach(ch => {
        const act = ch.dataset.tool === it.k;
        ch.classList.toggle('active', act);
        ch.setAttribute('aria-pressed', act ? 'true' : 'false');
      });
      render1v1();
    };
    pal.appendChild(b);
  });
}
function normFenParts(fen) {
  const p = String(fen || START_FEN).trim().split(/\s+/), d = ['', 'w', 'KQkq', '-', '0', '1'];
  for (let i = 1; i < 6; i++) if (!p[i]) p[i] = d[i];
  return p.slice(0, 6);
}
function sanitizeCastleField(g, raw) {
  const has = (r, c, ch) => g[r] && g[r][c] === ch;
  let out = '';
  if ((raw || '').includes('K') && has(7, 4, 'K') && has(7, 7, 'R')) out += 'K';
  if ((raw || '').includes('Q') && has(7, 4, 'K') && has(7, 0, 'R')) out += 'Q';
  if ((raw || '').includes('k') && has(0, 4, 'k') && has(0, 7, 'r')) out += 'k';
  if ((raw || '').includes('q') && has(0, 4, 'k') && has(0, 0, 'r')) out += 'q';
  return out || '-';
}
function syncV1EditControls() {
  const bar = $('v1-editor-bar'), btn = $('v1-edit-btn');
  if (bar) bar.classList.toggle('show', v1EditMode);
  if (btn) {
    btn.classList.toggle('active-pill', v1EditMode);
    btn.setAttribute('aria-pressed', v1EditMode ? 'true' : 'false');
    btn.textContent = v1EditMode ? '✅ Selesai Edit' : '✏️ Ubah Posisi';
  }
  if (!v1EditMode) return;
  const parts = normFenParts(v1EditFen);
  v1EditFen = parts.join(' ');
  if ($('v1-edit-fen')) $('v1-edit-fen').value = v1EditFen;
  if ($('v1-fen')) $('v1-fen').value = v1EditFen;
  ['K', 'Q', 'k', 'q'].forEach(ch => { const ck = $('v1-ck-' + ch); if (ck) ck.checked = parts[2].includes(ch); });
  $('v1-turn-w').classList.toggle('active-pill', parts[1] === 'w');
  $('v1-turn-b').classList.toggle('active-pill', parts[1] === 'b');
  $('v1-turn-w').setAttribute('aria-pressed', parts[1] === 'w' ? 'true' : 'false');
  $('v1-turn-b').setAttribute('aria-pressed', parts[1] === 'b' ? 'true' : 'false');
}
function applyV1EditSq(name, piece) {
  const parts = normFenParts(v1EditFen), g = parseFenRows(parts[0]);
  g[8 - (+name[1])][name.charCodeAt(0) - 97] = piece;
  parts[0] = rowsToFenPlacement(g);
  parts[2] = sanitizeCastleField(g, parts[2]);
  parts[3] = '-';
  v1EditFen = parts.join(' ');
  v1EditSel = null;
  render1v1();
}
function moveV1EditSq(from, to) {
  const parts = normFenParts(v1EditFen), g = parseFenRows(parts[0]);
  const fr = 8 - (+from[1]), fc = from.charCodeAt(0) - 97;
  const tr = 8 - (+to[1]), tc = to.charCodeAt(0) - 97;
  if (from === to || !g[fr] || !g[fr][fc]) { v1EditSel = null; render1v1(); return; }
  g[tr][tc] = g[fr][fc];
  g[fr][fc] = null;
  parts[0] = rowsToFenPlacement(g);
  parts[2] = sanitizeCastleField(g, parts[2]);
  parts[3] = '-';
  v1EditFen = parts.join(' ');
  v1EditSel = null;
  render1v1();
}
function onV1EditSqClick(name, p) {
  if (!v1EditMode) return;
  if (v1EditTool === 'MOVE') {
    if (v1EditSel) {
      if (v1EditSel === name) { v1EditSel = null; render1v1(); }
      else moveV1EditSq(v1EditSel, name);
      return;
    }
    if (p) { v1EditSel = name; render1v1(); }
    return;
  }
  if (v1EditTool === 'DEL') { applyV1EditSq(name, null); return; }
  applyV1EditSq(name, p === v1EditTool ? null : v1EditTool);
}
function v1EditPreset(kind) {
  const tn = normFenParts(v1EditFen)[1];
  if (kind === 'start') v1EditFen = START_FEN;
  else if (kind === 'clear') v1EditFen = `8/8/8/8/8/8/8/8 ${tn} - - 0 1`;
  else if (kind === 'flip180') {
    const parts = normFenParts(v1EditFen);
    const g = parseFenRows(parts[0]).reverse().map(r => r.slice().reverse());
    parts[0] = rowsToFenPlacement(g); parts[2] = '-'; parts[3] = '-';
    v1EditFen = parts.join(' ');
  }
  v1EditSel = null;
  render1v1();
}
function v1EditSyncCastle() {
  const parts = normFenParts(v1EditFen), g = parseFenRows(parts[0]);
  let c = '';
  ['K', 'Q', 'k', 'q'].forEach(ch => { if ($('v1-ck-' + ch) && $('v1-ck-' + ch).checked) c += ch; });
  parts[2] = sanitizeCastleField(g, c);
  v1EditFen = parts.join(' ');
  syncV1EditControls();
}
function loadV1EditFenInput() {
  const raw = ($('v1-edit-fen') && $('v1-edit-fen').value || '').trim();
  if (!raw || raw.split('/').length !== 8) {
    $('v1-status').className = 'status-banner err';
    $('v1-status').textContent = '⚠️ Format FEN harus berisi 8 baris papan dipisah "/".';
    return;
  }
  v1EditFen = normFenParts(raw).join(' ');
  v1EditSel = null;
  render1v1();
}
function toggleV1Edit() {
  if (v1EditMode) { applyV1Edit(); return; }
  if (!v1State) return;
  if (v1Retry) exitRetry(true);
  const cur = cur1v1();
  v1EditFen = (cur || viewInfo(v1State, v1View)).fen;
  v1Sub = null; v1PreviewBest = false; v1HoverArrow = null; v1Sel = null;
  toggleV1Cfg(false);
  v1EditMode = true; v1EditSel = null; v1EditTool = 'MOVE';
  initV1Palette();
  Array.from($('v1-edit-pal').children).forEach(ch => {
    const act = ch.dataset.tool === 'MOVE';
    ch.classList.toggle('active', act);
    ch.setAttribute('aria-pressed', act ? 'true' : 'false');
  });
  update1v1Status();
  render1v1();
}
function cancelV1Edit() {
  v1EditMode = false; v1EditSel = null;
  syncV1EditControls();
  update1v1Status();
  render1v1();
}
async function applyV1Edit() {
  const fenToLoad = ($('v1-edit-fen') && $('v1-edit-fen').value.trim()) || v1EditFen;
  v1EditMode = false; v1EditSel = null;
  syncV1EditControls();
  await open1v1({
    start: fenToLoad,
    flip: v1Flip,
    white: v1Meta.white,
    black: v1Meta.black,
    whiteElo: v1Meta.whiteElo,
    blackElo: v1Meta.blackElo,
    site: v1Meta.site,
    date: v1Meta.date
  });
}

function reviewValid() {
  const r = v1Review;
  if (!r || r.start !== v1Start || r.moves.length < v1Moves.length) return false;
  for (let i = 0; i < v1Moves.length; i++) if (r.moves[i] !== v1Moves[i]) return false;
  return true;
}

function setEvalVBar(cp_w, mate_w, isMateOver, winner) {
  const bar = $('v1-bar'), txtW = $('v1-bar-txt'), txtB = $('v1-bar-b');
  if (isMateOver) {
    bar.style.height = winner === 'w' ? '100%' : '0%';
    txtW.textContent = winner === 'w' ? '#' : '';
    txtB.textContent = winner === 'b' ? '#' : '';
    return;
  }
  if (mate_w != null) {
    const label = 'M' + Math.abs(mate_w);
    bar.style.height = mate_w > 0 ? '100%' : '0%';
    txtW.textContent = mate_w > 0 ? label : '';
    txtB.textContent = mate_w < 0 ? label : '';
    return;
  }
  const cp = cp_w || 0;
  const pct = Math.max(4, Math.min(96, wpFromCp(cp)));
  const label = (Math.abs(cp) / 100).toFixed(1);
  bar.style.height = pct.toFixed(1) + '%';
  if (cp >= 0) { txtW.textContent = label; txtB.textContent = ''; }
  else { txtW.textContent = ''; txtB.textContent = label; }
}

function cur1v1() {
  if (!v1State) return null;
  if (v1Sub && v1Sub.state) {
    const st = v1Sub.state;
    const v = viewInfo(st, v1Sub.view);
    const legal = (st.legals && st.legals[v.ply]) || (v.live ? st.legal : []);
    return {
      isSub: true, sub: v1Sub, st, ply: v.ply, live: v.live,
      fen: v.fen, last: v.last, inCheck: inCheck(st, v),
      over: !!(v.live && st.over), legal, turn: v.fen.split(' ')[1]
    };
  }
  const v = viewInfo(v1State, v1View);
  const legal = (v1State.legals && v1State.legals[v.ply]) || (v.live ? v1State.legal : []);
  return {
    isSub: false, sub: null, st: v1State, ply: v.ply, live: v.live,
    fen: v.fen, last: v.last, inCheck: inCheck(v1State, v),
    over: !!(v.live && v1State.over), legal, turn: v.fen.split(' ')[1]
  };
}

function syncEvalBar() {
  const c = cur1v1();
  if (!c) return;
  if (v1Retry && reviewValid()) {
    const idx = Math.max(0, v1Retry.ply - 1);
    setEvalVBar(v1Review.evals[idx], v1Review.mates[idx], false, null);
    return;
  }
  if ((c.isSub || !v1PreviewBest) && v1Best && v1Best.forFen === c.fen) {
    setEvalVBar(v1Best.cp_w, v1Best.mate_w, false, null);
    return;
  }
  if (!c.isSub && reviewValid()) {
    const idx = (v1PreviewBest && c.ply > 0) ? c.ply - 1 : c.ply;
    const isMateOver = idx === v1State.moves.length && v1State.over && v1State.reason === 'CHECKMATE';
    setEvalVBar(v1Review.evals[idx], v1Review.mates[idx], isMateOver, v1State.result === '1-0' ? 'w' : 'b');
    return;
  }
  if (c.over && c.st.reason === 'CHECKMATE') {
    setEvalVBar(0, null, true, c.st.result === '1-0' ? 'w' : 'b');
    return;
  }
  setEvalVBar(0, null, false, null);
}

function renderOpening(v) {
  const el = $('v1-opening');
  const c = cur1v1();
  const op = (c && c.isSub)
    ? ((c.st && c.st.opening) || (v1Best && v1Best.forFen === c.fen && v1Best.opening) || v1Meta.opening || null)
    : (v1Meta.opening || (!v1PreviewBest && v1Best && v1Best.forFen === v.fen && v1Best.opening) || (v.live && v1State.opening) || (reviewValid() && v1Review.opening) || null);
  if (!op) { el.style.display = 'none'; return; }
  el.style.display = 'inline-flex';
  el.innerHTML = `<span aria-hidden="true">📖</span> <b>${escHtml(op.eco)}</b> · ${escHtml(op.name)}`;
}

function renderExplainHtml(exp, fallbackText, boardKey = 'v1') {
  if (!exp || !Array.isArray(exp.parts) || !exp.parts.length) return escHtml(fallbackText || '');
  return exp.parts.map((p, idx) => {
    const txt = escHtml(p.t || '');
    if (!p.uci && !p.sq) return txt;
    const col = escHtml(p.color || '#60a5fa');
    const uci = escHtml(p.uci || '');
    const sq = escHtml(p.sq || '');
    return `<button type="button" class="coach-ref" data-bkey="${boardKey}" data-idx="${idx}" data-uci="${uci}" data-sq="${sq}" style="--ref-col:${col}" onmouseenter="hlCoachRef(this,false)" onmouseleave="clearCoachRef(this)" onfocus="hlCoachRef(this,false)" onblur="clearCoachRef(this)" onclick="hlCoachRef(this,true)">${txt}</button>`;
  }).join('');
}

function drawRefOverlay(boardKey, uci, sq, col) {
  const arId = boardKey === 'tr' ? 'tr-ar' : 'v1-ar';
  const arEl = $(arId);
  if (!arEl) return;
  const base = boardKey === 'tr' ? trBaseOverlay : v1BaseOverlay;
  const flipped = boardKey === 'tr' ? trFlip : v1Flip;
  const exA = uci && uci.length >= 4 ? [{ uci, color: col || '#22c55e', width: 0.20, opacity: 0.96 }] : [];
  const exC = sq && sq.length >= 2 ? [{ sq, color: col || '#60a5fa', opacity: 0.96 }] : [];
  drawSvgArrows(arEl, [...(base.arrows || []), ...exA], flipped, [...(base.circles || []), ...exC]);
}

function hlCoachRef(btn, togglePin) {
  const bk = btn.dataset.bkey || 'v1';
  const col = btn.style.getPropertyValue('--ref-col') || '#60a5fa';
  const key = bk + ':' + (btn.dataset.idx || '') + ':' + (btn.dataset.uci || btn.dataset.sq || '');
  if (togglePin) {
    v1PinnedRef = (v1PinnedRef === key) ? null : key;
    document.querySelectorAll('.coach-ref').forEach(el => el.classList.remove('active'));
    if (v1PinnedRef) btn.classList.add('active');
    else { drawRefOverlay(bk, '', '', ''); return; }
  }
  drawRefOverlay(bk, btn.dataset.uci || '', btn.dataset.sq || '', col);
}

function clearCoachRef(btn) {
  const bk = btn.dataset.bkey || 'v1';
  if (v1PinnedRef && v1PinnedRef.startsWith(bk + ':')) {
    const active = document.querySelector('.coach-ref.active');
    if (active) {
      drawRefOverlay(bk, active.dataset.uci || '', active.dataset.sq || '', active.style.getPropertyValue('--ref-col') || '#60a5fa');
      return;
    }
  }
  drawRefOverlay(bk, '', '', '');
}

function toggleWhyLabel() {
  v1WhyOpen = !v1WhyOpen;
  renderCoach(cur1v1());
}

function renderCoach(v) {
  const el = $('v1-coach');
  if (v1Sub) { el.style.display = 'none'; return; }
  if (v1Retry) {
    el.style.display = 'flex';
    const fb = v1Retry.feedback;
    const fbCls = fb ? (fb.ok ? 'status-banner ok' : 'status-banner err') : 'muted';
    const hasMore = v1Review && v1Review.classes.some((c, i) => (c === 'inacc' || c === 'miss' || c === 'mistake' || c === 'blunder') && (i + 1) !== v1Retry.ply);
    el.innerHTML = `<div class="coach-head">
        ${badgeHtml(v1Retry.origCls, 'md')}
        <span class="coach-title">🧪 Coba Perbaiki Langkah #${Math.ceil(v1Retry.ply / 2)}</span>
        <span class="coach-meta">${v1Retry.boardState.turn === 'w' ? '♔ Putih' : '♚ Hitam'} jalan</span>
      </div>
      <div class="coach-desc">Sebelumnya dimainkan <b>${escHtml(v1Retry.origSan)}</b> (${CLASS_META[v1Retry.origCls].label}). Temukan langkah yang jauh lebih kuat!</div>
      ${fb ? `<div class="${fbCls}" style="margin:0;font-size:0.84rem">${fb.text}</div>` : ''}
      <div class="coach-actions">
        ${!v1Retry.solved && !v1Retry.hint ? `<button type="button" class="sm" onclick="revealRetryBest()">💡 Tunjukkan Jawaban (${escHtml(v1Retry.expectedSan)})</button>` : ''}
        ${v1Retry.solved && hasMore ? `<button type="button" class="sm primary" onclick="nextRetry()">▶ Kesalahan Berikutnya</button>` : ''}
        <button type="button" class="sm" onclick="exitRetry()">✕ Selesai Coba Lagi</button>
      </div>`;
    return;
  }
  if (!reviewValid() || v.ply <= 0) { el.style.display = 'none'; return; }
  const idx = v.ply - 1, r = v1Review, cls = r.classes[idx], meta = CLASS_META[cls];
  const san = v1State.sans[idx], bestUci = r.bests[idx], bestSan = r.bests_san[idx], played = v1Moves[idx];
  const canFix = bestUci && bestUci !== played;
  const exp = (r.explains && r.explains[idx]) ? r.explains[idx] : null;
  const det = (r.details && r.details[idx]) ? r.details[idx] : null;
  let timePill = '';
  if (v1TimeData) {
    const spSec = v1TimeData.spent ? v1TimeData.spent[idx] : null;
    const remSec = v1TimeData.clocks ? v1TimeData.clocks[idx] : null;
    if (spSec != null || remSec != null) {
      const zWarn = remSec != null && remSec < 30 ? ' ⚠️ Kritis' : '';
      timePill = `<span class="time-pill">⏱️ ${spSec != null ? spSec.toFixed(1) + 's' : ''}${remSec != null ? ' · Sisa ' + fmtClock(remSec) : ''}${zWarn}</span>`;
    }
  }
  let descHtml = '';
  if (exp && Array.isArray(exp.parts) && exp.parts.length) {
    descHtml = renderExplainHtml(exp, r.comments[idx], 'v1');
  } else {
    descHtml = escHtml(r.comments[idx]) + (canFix && bestSan ? ` <span class="muted">(Ide terbaik: <b>${escHtml(bestSan)}</b>)</span>` : '');
  }
  let whyHtml = '';
  if (v1WhyOpen && det) {
    const e0 = det.mate0 != null ? (det.mate0 > 0 ? `+M${det.mate0}` : `-M${Math.abs(det.mate0)}`) : ((det.cp0 >= 0 ? '+' : '') + (det.cp0 / 100).toFixed(2));
    const e1 = det.mate1 != null ? (det.mate1 > 0 ? `+M${det.mate1}` : `-M${Math.abs(det.mate1)}`) : ((det.cp1 >= 0 ? '+' : '') + (det.cp1 / 100).toFixed(2));
    whyHtml = `<div class="coach-why-panel" id="v1-coach-why">
      <div class="why-grid">
        <div class="why-kv"><span class="why-k">Win% Sebelum → Sesudah</span><span class="why-v">${det.wp0}% → ${det.wp1}%</span></div>
        <div class="why-kv"><span class="why-k">Drop Win% Efektif</span><span class="why-v">${det.eff_wp_loss}% (mentah ${det.wp_loss}%)</span></div>
        <div class="why-kv"><span class="why-k">Eval Engine (${escHtml(det.strictness_label || 'Standar')})</span><span class="why-v">${e0} → ${e1}</span></div>
        <div class="why-kv"><span class="why-k">Selisih Alternatif #2</span><span class="why-v">${det.second_wp_loss != null ? det.second_wp_loss + '%' : '—'}</span></div>
      </div>
      <div class="muted"><b>Aturan:</b> ${escHtml(det.rule || '')}</div>
    </div>`;
  }
  el.style.display = 'flex';
  el.innerHTML = `<div class="coach-head">
      ${badgeHtml(cls, 'md')}
      <span class="coach-title tx-${cls}">${escHtml(san)} — ${meta.label}</span>
      ${timePill}
      <span class="coach-meta">Akurasi ${r.move_accs[idx]}%</span>
    </div>
    <div class="coach-desc">${descHtml}` +
    (v1PreviewBest ? `<div class="muted" style="margin-top:4px;font-size:0.79rem">👁️ Menampilkan posisi sebelum langkah · panah hijau = <b>${escHtml(bestSan)}</b></div>` : '') +
    `</div>` + whyHtml +
    `<div class="coach-actions">` +
    (det ? `<button type="button" class="sm" onclick="toggleWhyLabel()">${v1WhyOpen ? '▲ Tutup Alasan' : '🔍 Kenapa label ini?'}</button>` : '') +
    (canFix ? `<button type="button" class="sm" onclick="previewBestMove()">${v1PreviewBest ? '↩️ Posisi Setelah Langkah' : '👁️ Lihat Terbaik'}</button>
      <button type="button" class="sm" onclick="startRetry(${v.ply})">🧪 Coba Perbaiki</button>` : '') +
    `</div>`;
}

function render1v1() {
  if (!v1State) return;
  if (v1EditMode) {
    const ef = v1EditFen || START_FEN;
    drawBoard({
      el: $('v1-bd'), ar: $('v1-ar'), fen: ef, flipped: v1Flip, sel: v1EditSel,
      onClick: onV1EditSqClick, canDrag: (n, p) => !!p, onMove: moveV1EditSq, rerender: render1v1
    });
    Array.from($('v1-bd').children).forEach(sq => {
      sq.oncontextmenu = e => { e.preventDefault(); applyV1EditSq(sq.dataset.name, null); };
    });
    $('v1-evbar').classList.toggle('flip', v1Flip);
    fillBars('v1', ef, v1Flip, { w: v1Meta.white, b: v1Meta.black }, { w: v1Meta.whiteElo, b: v1Meta.blackElo });
    syncV1EditControls();
    const sb0 = $('v1-sub-back');
    if (sb0) sb0.style.display = 'none';
    $('v1-continue').style.display = 'none';
    $('v1-coach').style.display = 'none';
    syncAnnBar();
    renderV1Meta();
    return;
  }
  syncV1EditControls();
  const c = cur1v1();
  if (v1Retry) {
    const rb = v1Retry.boardState;
    const rTargets = v1Retry.sel ? new Set(rb.legal.filter(m => m.startsWith(v1Retry.sel)).map(m => m.slice(2, 4))) : null;
    const arrows = (v1Retry.solved || v1Retry.hint) ? [{ uci: v1Retry.expectedUci, color: 'rgba(34,197,94,0.92)' }] : [];
    drawBoard({
      el: $('v1-bd'), ar: $('v1-ar'), fen: rb.fen, flipped: v1Flip, last: rb.moves.length ? rb.moves[rb.moves.length - 1] : '',
      sel: v1Retry.sel, targets: rTargets,
      check: rb.check ? kingSq(rb.fen, rb.turn) : null,
      arrows: [...arrows, ...v1Shapes.arrows], circles: v1Shapes.circles,
      onDrawShape: on1v1DrawShape,
      onClick: onRetrySqClick, canDrag: (n, p) => !v1Retry.busy && isMine(p, rb.turn), onMove: onRetryAttempt, rerender: render1v1
    });
    $('v1-evbar').classList.toggle('flip', v1Flip);
    fillBars('v1', rb.fen, v1Flip, { w: v1Meta.white, b: v1Meta.black }, { w: v1Meta.whiteElo, b: v1Meta.blackElo });
    renderMoves($('v1-moves'), v1State, v1Retry.ply, reviewValid() ? v1Review.classes : null, ply => setView('v1', ply >= v1State.moves.length ? null : ply), v1Vars, null, v1MainAnn, v1TimeData);
    const sb1 = $('v1-sub-back');
    if (sb1) sb1.style.display = 'none';
    $('v1-continue').style.display = 'none';
    syncAnnBar(); renderV1Meta(); renderOpening(c); renderCoach(c); syncEvalBar(); renderReviewPanel(); drawGraph();
    return;
  }

  const r = reviewValid() ? v1Review : null;
  const previewing = !c.isSub && v1PreviewBest && c.ply > 0 && r && r.bests[c.ply - 1];
  const dispFen = previewing ? v1State.fens[c.ply - 1] : c.fen;
  const dispLast = previewing ? (c.ply > 1 ? v1Moves[c.ply - 2] : '') : c.last;
  const dispCheck = previewing
    ? ((c.ply > 1 && /[+#]$/.test(v1State.sans[c.ply - 2] || '')) ? kingSq(dispFen, dispFen.split(' ')[1]) : null)
    : (c.inCheck ? kingSq(c.fen, c.fen.split(' ')[1]) : null);
  const dispBadge = (!previewing && !c.isSub && r && c.ply > 0 && c.last && r.classes[c.ply - 1])
    ? { sq: c.last.slice(2, 4), cls: r.classes[c.ply - 1] } : null;

  const targets = (!previewing && v1Sel) ? new Set(c.legal.filter(m => m.startsWith(v1Sel)).map(m => m.slice(2, 4))) : null;
  let arrows = [];
  if (previewing) {
    arrows = [{ uci: r.bests[c.ply - 1], color: 'rgba(34,197,94,0.92)' }];
  } else if ($('v1-arrow').checked) {
    if (v1HoverArrow) {
      arrows = [{ uci: v1HoverArrow, color: 'rgba(34,197,94,0.92)' }];
    } else if (v1Best && v1Best.forFen === c.fen) {
      const mpvN = Math.max(1, Math.min(5, +($('v1-mpv') ? $('v1-mpv').value : 1) || 1));
      if (mpvN > 1 && v1Best.lines && v1Best.lines.length) {
        const cols = ['rgba(255,145,0,0.90)', 'rgba(79,140,255,0.62)', 'rgba(45,212,191,0.48)', 'rgba(167,139,250,0.44)', 'rgba(244,114,182,0.42)'];
        const widths = [0.18, 0.14, 0.12, 0.11, 0.10];
        arrows = v1Best.lines.slice(0, mpvN).map((ln, i) => ({ uci: ln.best_uci, color: cols[i], width: widths[i] }));
      } else {
        arrows = [{ uci: v1Best.best_uci, color: 'rgba(255,145,0,0.90)' }];
      }
    } else if (!c.isSub && r && c.ply < v1Moves.length && r.bests[c.ply]) {
      arrows = [{ uci: r.bests[c.ply], color: 'rgba(255,145,0,0.86)' }];
    }
  }
  if (!previewing && v1Threat && v1Best && v1Best.forFen === c.fen && v1Best.threat && v1Best.threat.best_uci) {
    arrows.push({ uci: v1Best.threat.best_uci, color: 'rgba(239,68,68,0.92)', width: 0.15, dash: true });
  }
  arrows = [...arrows, ...v1Shapes.arrows];
  v1BaseOverlay = { arrows: arrows.slice(), circles: (v1Shapes.circles || []).slice() };

  drawBoard({
    el: $('v1-bd'), ar: $('v1-ar'), fen: dispFen, flipped: v1Flip, last: dispLast,
    sel: previewing ? null : v1Sel, targets, check: dispCheck, badge: dispBadge, arrows, circles: v1Shapes.circles,
    onDrawShape: on1v1DrawShape,
    onClick: previewing ? null : on1v1SqClick,
    canDrag: (n, p) => !previewing && !c.over && isMine(p, c.turn),
    onMove: v1Attempt, rerender: render1v1
  });
  $('v1-evbar').classList.toggle('flip', v1Flip);
  fillBars('v1', dispFen, v1Flip, { w: v1Meta.white, b: v1Meta.black }, { w: v1Meta.whiteElo, b: v1Meta.blackElo });
  renderMoves($('v1-moves'), v1State, c.isSub ? -1 : v1View, r ? r.classes : null, ply => setView('v1', ply >= v1State.moves.length ? null : ply), v1Vars, v1Sub, v1MainAnn, v1TimeData);
  const sb = $('v1-sub-back');
  if (sb) {
    sb.style.display = c.isSub ? 'inline-flex' : 'none';
    sb.textContent = (c.isSub && v1Sub.parentId) ? '◀ Induk' : '◀ Keluar Sub';
  }
  const cb = $('v1-continue');
  if (cb) {
    cb.style.display = (c.isSub || !c.live) ? 'inline-flex' : 'none';
    cb.textContent = c.isSub ? '⤴ Jadikan Utama' : '⤴ Lanjut dari sini';
    cb.title = c.isSub ? 'Gantikan jalur utama dengan sub-analisa ini dari titik cabang' : 'Jadikan posisi ini sebagai posisi aktif dan hapus langkah setelahnya';
  }
  const tn = dispFen.split(' ')[1];
  $('v1-turn-w').classList.toggle('active-pill', tn === 'w');
  $('v1-turn-b').classList.toggle('active-pill', tn === 'b');
  $('v1-turn-w').setAttribute('aria-pressed', tn === 'w' ? 'true' : 'false');
  $('v1-turn-b').setAttribute('aria-pressed', tn === 'b' ? 'true' : 'false');
  syncAnnBar();
  renderV1Meta();
  renderOpening(c);
  renderCoach(c);
  syncEvalBar();
  renderReviewPanel();
  drawGraph();
  if (v1RightTab === 'explorer') loadExplorer();
}

function previewBestMove() {
  if (!reviewValid()) return;
  v1PreviewBest = !v1PreviewBest;
  render1v1();
}

async function startRetry(ply) {
  if (!reviewValid() || !v1State) return;
  const r = v1Review;
  if (ply == null) {
    const bad = [];
    r.classes.forEach((c, i) => { if (c === 'inacc' || c === 'mistake' || c === 'blunder') bad.push(i + 1); });
    if (!bad.length) return;
    const cur = v1View == null ? 0 : v1View;
    ply = bad.find(p => p >= cur) || bad[0];
  }
  const my = ++v1RetryReq;
  const d = await post('/board', { start: v1Start, moves: v1Moves.slice(0, ply - 1) });
  if (my !== v1RetryReq || d.error) return;
  v1Sub = null; v1PreviewBest = false; v1HoverArrow = null; v1Sel = null;
  v1Retry = {
    ply, expectedUci: r.bests[ply - 1], expectedSan: r.bests_san[ply - 1],
    origSan: v1State.sans[ply - 1], origCls: r.classes[ply - 1],
    boardState: d, sel: null, feedback: null, solved: false, hint: false, busy: false
  };
  render1v1();
}
function nextRetry() {
  if (!v1Retry || !reviewValid()) return;
  const bad = [];
  v1Review.classes.forEach((c, i) => { if (c === 'inacc' || c === 'mistake' || c === 'blunder') bad.push(i + 1); });
  const nx = bad.find(p => p > v1Retry.ply) || bad[0];
  if (nx) startRetry(nx);
}
function revealRetryBest() {
  if (!v1Retry) return;
  v1Retry.hint = true;
  v1Retry.feedback = { ok: true, text: `Langkah terbaik adalah <b>${escHtml(v1Retry.expectedSan)}</b> (panah hijau).` };
  render1v1();
}
function exitRetry(skipRender) {
  v1RetryReq++;
  v1Retry = null;
  if (!skipRender) { render1v1(); run1v1Analysis(); }
}
function onRetrySqClick(name, p) {
  if (!v1Retry || v1Retry.busy) return;
  const rb = v1Retry.boardState;
  if (v1Retry.sel && rb.legal.some(m => m.startsWith(v1Retry.sel + name))) { onRetryAttempt(v1Retry.sel, name); return; }
  v1Retry.sel = isMine(p, rb.turn) ? name : null;
  render1v1();
}
async function onRetryAttempt(from, to) {
  if (!v1Retry || v1Retry.busy) return;
  const rb = v1Retry.boardState, base = from + to;
  if (!rb.legal.some(m => m.startsWith(base))) { v1Retry.sel = null; render1v1(); return; }
  v1Retry.sel = null;
  if (rb.legal.includes(base + 'q')) {
    render1v1();
    showPromotionModal($('v1-promo'), $('v1-promo-btns'), rb.turn === 'w', pr => checkRetryCandidate(base + pr));
    return;
  }
  await checkRetryCandidate(base);
}
async function checkRetryCandidate(uci) {
  if (!v1Retry || !reviewValid()) return;
  const rt = v1Retry, mover = rt.boardState.turn, sign = mover === 'w' ? 1 : -1;
  if (uci === rt.expectedUci) {
    rt.solved = true;
    rt.feedback = { ok: true, text: `🎯 Tepat sekali! <b>${escHtml(rt.expectedSan)}</b> adalah langkah terbaik.` };
    beep(660, 0.12, 'sine', 0.08);
    render1v1();
    return;
  }
  rt.busy = true;
  rt.feedback = { ok: false, text: `⏳ ${activeEngineShort} sedang mengevaluasi langkah alternatifmu…` };
  renderCoach(viewInfo(v1State, v1View));
  const my = v1RetryReq;
  const cand = await post('/board', { start: v1Start, moves: v1Moves.slice(0, rt.ply - 1), move: uci });
  if (my !== v1RetryReq || !v1Retry || v1Retry !== rt) return;
  if (cand.error) { rt.busy = false; rt.feedback = { ok: false, text: cand.error }; render1v1(); return; }
  const san = cand.sans[cand.sans.length - 1] || uci;
  if (cand.over && cand.reason === 'CHECKMATE') {
    rt.busy = false; rt.solved = true;
    rt.feedback = { ok: true, text: `🎯 <b>${escHtml(san)}</b> juga langsung skakmat!` };
    beep(660, 0.12, 'sine', 0.08);
    render1v1();
    return;
  }
  const wpBefore = wpFromCp(sign * v1Review.evals[rt.ply - 1]);
  let wpAfter = 50;
  if (!cand.over) {
    const fd = new FormData();
    fd.append('fen', cand.fen); fd.append('time', '0.4'); fd.append('multipv', '1');
    const ev = await (await fetch('/analyze', { method: 'POST', body: fd })).json();
    if (my !== v1RetryReq || !v1Retry || v1Retry !== rt) return;
    if (!ev.error && !ev.aborted) wpAfter = mover === 'w' ? wpFromCp(ev.cp_w) : (100 - wpFromCp(ev.cp_w));
  }
  rt.busy = false;
  const loss = Math.max(0, wpBefore - wpAfter);
  if (loss <= 2.5) {
    rt.solved = true;
    rt.feedback = { ok: true, text: `✅ Bagus! <b>${escHtml(san)}</b> sangat kuat (nyaris setara ${escHtml(rt.expectedSan)}).` };
    beep(600, 0.1, 'sine', 0.07);
  } else if (loss <= 6.5) {
    rt.feedback = { ok: false, text: `🤔 <b>${escHtml(san)}</b> cukup lumayan, tapi masih ada langkah lebih tajam. Coba lagi!` };
  } else {
    rt.feedback = { ok: false, text: `❌ <b>${escHtml(san)}</b> masih kurang tepat (kehilangan akurasi). Cari ide lain!` };
  }
  render1v1();
}

async function syncSubState(sub, nextMoves, playSnd, attachPly) {
  const my = ++v1Req;
  const d = await post('/board', { start: sub.branchFen, moves: nextMoves });
  if (my !== v1Req) return false;
  if (d.error) { $('v1-status').className = 'status-banner err'; $('v1-status').textContent = d.error; return false; }
  sub.state = d; sub.moves = d.moves; sub.view = d.moves.length;
  sub.children = sub.children || {}; sub.ann = sub.ann || {}; sub.clocks = sub.clocks || [];
  Object.keys(sub.ann).forEach(k => { if (+k > d.moves.length) delete sub.ann[k]; });
  Object.keys(sub.children).forEach(k => { if (+k > d.moves.length) delete sub.children[k]; });
  if (attachPly !== undefined) {
    const parent = sub.parentId ? findSubById(sub.parentId) : null;
    const pool = parent ? (parent.children = parent.children || {}) : v1Vars;
    pool[attachPly] = pool[attachPly] || [];
    if (!pool[attachPly].some(s => s.id === sub.id)) pool[attachPly].push(sub);
  }
  v1Sub = sub; v1Sel = null; v1Best = null; v1HoverArrow = null; v1PreviewBest = false;
  v1Shapes = { circles: [], arrows: [] };
  update1v1Status(); render1v1(); run1v1Analysis();
  if (playSnd) moveSound(d.sans, d.over);
  return true;
}

function exitSubToMain(plyOverride, toRoot) {
  if (!v1Sub) return;
  v1Sel = null; v1HoverArrow = null; v1PreviewBest = false; v1Best = null;
  v1Shapes = { circles: [], arrows: [] };
  if (!toRoot && v1Sub.parentId) {
    const parent = findSubById(v1Sub.parentId);
    if (parent && parent.state) {
      const bp = plyOverride !== undefined ? plyOverride : v1Sub.branchPly;
      v1Sub = parent;
      v1Sub.view = Math.max(1, Math.min(parent.moves.length, bp || 1));
      update1v1Status(); render1v1(); run1v1Analysis();
      return;
    }
  }
  const chain = subChain(v1Sub);
  const target = plyOverride !== undefined ? plyOverride : (chain[0] ? chain[0].branchPly : v1Sub.branchPly);
  v1Sub = null;
  v1View = target >= v1Moves.length ? null : Math.max(0, target);
  update1v1Status(); render1v1(); run1v1Analysis();
}

function openSubVar(varId, ply) {
  const sub = findSubById(varId);
  if (sub && sub.state) {
    if (v1Retry) exitRetry(true);
    v1Sub = sub;
    v1Sub.view = Math.max(1, Math.min(sub.moves.length, ply || 1));
    v1Sel = null; v1Best = null; v1HoverArrow = null; v1PreviewBest = false;
    v1Shapes = { circles: [], arrows: [] };
    update1v1Status(); render1v1(); run1v1Analysis();
  }
}

function deleteSubVar(varId) {
  const victim = findSubById(varId);
  if (!victim) return;
  const activeChain = v1Sub ? subChain(v1Sub) : [];
  const affected = activeChain.some(x => x.id === varId);
  const backParentId = victim.parentId, backPly = victim.branchPly;
  const removeFromPool = pool => {
    for (const [k, list] of Object.entries(pool || {})) {
      const idx = (list || []).findIndex(s => s.id === varId);
      if (idx !== -1) {
        list.splice(idx, 1);
        if (!list.length) delete pool[k];
        return true;
      }
      for (const s of (list || [])) {
        if (s.children && removeFromPool(s.children)) return true;
      }
    }
    return false;
  };
  removeFromPool(v1Vars);
  if (affected) {
    if (backParentId) {
      const p = findSubById(backParentId);
      if (p && p.state) { openSubVar(p.id, backPly); return; }
    }
    v1Sub = null;
    v1View = backPly >= v1Moves.length ? null : Math.max(0, backPly);
    v1Sel = null; v1HoverArrow = null; v1Best = null;
    update1v1Status(); render1v1(); run1v1Analysis();
  } else render1v1();
}

async function play1v1Uci(uci) {
  const c = cur1v1();
  if (!c || c.over || !c.legal.includes(uci)) { v1Sel = null; render1v1(); return; }
  v1Sel = null; v1HoverArrow = null; v1Shapes = { circles: [], arrows: [] };
  if (!c.isSub) {
    if (!c.live && v1Moves[c.ply] === uci) {
      moveSound(v1State.sans.slice(0, c.ply + 1), c.ply + 1 === v1Moves.length && v1State.over);
      setView('1v1', c.ply + 1 >= v1Moves.length ? null : c.ply + 1);
      return;
    }
    if (c.live && !reviewValid() && !Object.keys(v1Vars).length && !Object.keys(v1MainAnn).length) {
      v1RedoStack = [];
      load1v1Move(uci);
      return;
    }
    const branchPly = c.ply;
    const list = v1Vars[branchPly] || [];
    const existing = list.find(s => s.moves[0] === uci);
    if (existing && existing.state) {
      v1Sub = existing; v1Sub.view = 1; v1PreviewBest = false; v1Best = null;
      update1v1Status(); render1v1(); run1v1Analysis();
      moveSound(existing.state.sans.slice(0, 1), existing.state.moves.length === 1 && existing.state.over);
      return;
    }
    const sub = { id: ++v1VarSeq, parentId: null, branchPly, branchFen: c.fen, moves: [], state: null, view: 0, redo: [], children: {}, ann: {}, clocks: [] };
    await syncSubState(sub, [uci], true, branchPly);
    return;
  }

  const sub = v1Sub;
  if (c.ply < sub.moves.length && sub.moves[c.ply] === uci) {
    sub.view = c.ply + 1; v1Best = null; v1PreviewBest = false;
    update1v1Status(); render1v1(); run1v1Analysis();
    moveSound(sub.state.sans.slice(0, sub.view), sub.view === sub.moves.length && sub.state.over);
    return;
  }
  if (c.ply === 0) {
    exitSubToMain(sub.branchPly);
    await play1v1Uci(uci);
    return;
  }
  if (c.ply === sub.moves.length) {
    sub.redo = [];
    await syncSubState(sub, [...sub.moves, uci], true);
    return;
  }
  sub.children = sub.children || {};
  const chList = sub.children[c.ply] || [];
  const dup = chList.find(s => s.moves[0] === uci);
  if (dup && dup.state) {
    v1Sub = dup; v1Sub.view = 1; v1Best = null; v1PreviewBest = false;
    update1v1Status(); render1v1(); run1v1Analysis();
    moveSound(dup.state.sans.slice(0, 1), dup.moves.length === 1 && dup.state.over);
    return;
  }
  const child = { id: ++v1VarSeq, parentId: sub.id, branchPly: c.ply, branchFen: c.fen, moves: [], state: null, view: 0, redo: [], children: {}, ann: {}, clocks: [] };
  await syncSubState(child, [uci], true, c.ply);
}

function on1v1SqClick(name, p) {
  if (v1Shapes.circles.length || v1Shapes.arrows.length) v1Shapes = { circles: [], arrows: [] };
  const c = cur1v1();
  if (!c || c.over) { v1Sel = null; render1v1(); return; }
  if (v1Sel && c.legal.some(m => m.startsWith(v1Sel + name))) { v1Attempt(v1Sel, name); return; }
  v1Sel = isMine(p, c.turn) ? name : null;
  render1v1();
}
function v1Attempt(from, to) {
  const c = cur1v1();
  if (!c || c.over || !c.legal.some(m => m.startsWith(from + to))) { v1Sel = null; render1v1(); return; }
  v1Sel = null;
  const base = from + to;
  if (c.legal.includes(base + 'q')) {
    render1v1();
    showPromotionModal($('v1-promo'), $('v1-promo-btns'), c.turn === 'w', pr => play1v1Uci(base + pr));
    return;
  }
  play1v1Uci(base);
}
async function v1SetTurn(c) {
  if (v1EditMode) {
    const parts = normFenParts(v1EditFen);
    parts[1] = c; parts[3] = '-';
    v1EditFen = parts.join(' ');
    v1EditSel = null;
    render1v1();
    return;
  }
  if (!v1State) return;
  const cur = cur1v1(), parts = (cur ? cur.fen : v1State.fen).split(' ');
  if (!cur.isSub && parts[1] === c && cur.live && !v1State.invalid) return;
  parts[1] = c; parts[3] = '-';
  await open1v1({
    start: parts.join(' '),
    flip: v1Flip,
    white: v1Meta.white,
    black: v1Meta.black,
    whiteElo: v1Meta.whiteElo,
    blackElo: v1Meta.blackElo,
    site: v1Meta.site,
    date: v1Meta.date
  });
  if (v1State && v1State.turn !== c) {
    const other = c === 'w' ? 'Hitam' : 'Putih';
    const el = $('v1-status');
    el.className = 'status-banner err';
    el.textContent = `Giliran tidak bisa diubah: raja ${other} sedang skak, jadi ${other} yang harus melangkah.`;
  }
}
function update1v1Status() {
  const el = $('v1-status'), d = v1State;
  if (v1EditMode) {
    el.className = 'status-banner';
    el.textContent = '🛠️ Mode Edit Posisi — klik/seret bidak di papan, pilih giliran (♔/♚), lalu klik ✅ Terapkan.';
    return;
  }
  if (!d) return;
  if (d.invalid) {
    el.className = 'status-banner err';
    el.textContent = `⚠️ Posisi belum valid (${d.invalid}) — klik "✏️ Ubah Posisi" untuk memperbaiki.`;
    return;
  }
  const c = cur1v1();
  if (c && c.isSub) {
    el.className = 'status-banner sub';
    const turnLbl = `${c.turn === 'w' ? '♔ Putih' : '♚ Hitam'} jalan${c.inCheck ? ' · ⚠️ SKAK!' : ''}`;
    const chain = subChain(v1Sub), rootBp = chain[0] ? chain[0].branchPly : v1Sub.branchPly;
    const lvl = chain.length > 1 ? ` Lv.${chain.length}` : '';
    el.textContent = `🔀 Sub-Analisa${lvl} (dari #${Math.ceil((rootBp + 1) / 2)} · ${c.ply}/${v1Sub.moves.length}) · ${c.over ? overText(c.st) : turnLbl}`;
    return;
  }
  el.className = 'status-banner';
  if (c && !c.live) {
    const tName = c.turn === 'w' ? '♔ ' + v1Meta.white : '♚ ' + v1Meta.black;
    el.textContent = `Giliran: ${tName}${c.inCheck ? ' · ⚠️ SKAK!' : ''} (langkah ${c.ply}/${v1Moves.length} — klik/seret bidak untuk sub-analisa)`;
    return;
  }
  el.textContent = d.over ? overText(d) : `Giliran: ${d.turn === 'w' ? '♔ ' + v1Meta.white : '♚ ' + v1Meta.black}${d.check ? ' · ⚠️ SKAK!' : ''}`;
}
function apply1v1State(d, playedSound) {
  const prevLen = v1State ? v1State.moves.length : 0;
  v1State = d; v1Start = d.start; v1Moves = d.moves; v1Sel = null; v1Best = null; v1View = null; v1Sub = null;
  v1PreviewBest = false; v1HoverArrow = null;
  if (v1Retry) exitRetry(true);
  if (!reviewValid()) { v1Review = null; v1RenderedReview = null; $('v1-review-sum').textContent = ''; }
  if ($('v1-autoflip').checked) v1Flip = d.turn === 'b';
  update1v1Status();
  if (d.warning && !v1EditMode) {
    const curSt = $('v1-status').textContent;
    $('v1-status').textContent = curSt ? curSt + ' — ⚠️ ' + d.warning : '⚠️ ' + d.warning;
  }
  if ($('v1-fen')) $('v1-fen').value = d.fen;
  if ($('v1-edit-fen')) $('v1-edit-fen').value = d.fen;
  render1v1();
  run1v1Analysis();
  if (playedSound && d.moves.length > prevLen) moveSound(d.sans, d.over);
}
async function load1v1Move(move) {
  const my = ++v1Req;
  const mover = v1State ? v1State.turn : null;
  const d = await post('/board', { start: v1Start, moves: v1Moves, move });
  if (my !== v1Req) return;
  if (d.error) { $('v1-status').className = 'status-banner err'; $('v1-status').textContent = d.error; return; }
  if (move && CK.v1.on && mover) CK.v1.t[mover] += CK.v1.inc;
  apply1v1State(d, !!move);
}
// Buka posisi / game di papan analisa (dipakai Screenshot, Main vs Patricia, PGN, FEN)
async function open1v1(o) {
  switchTab('1v1', true);
  v1EditMode = false; v1EditSel = null;
  v1Sub = null; v1Shapes = { circles: [], arrows: [] }; v1ExpLastKey = '';
  v1Vars = o.vars_tree ? hydrateVarsTree(o.vars_tree, null) : {};
  v1MainAnn = o.main_ann ? hydrateAnnList(o.main_ann) : {};
  v1TimeData = (o.clocks && o.clocks.some(x => x != null)) ? { clocks: o.clocks, spent: o.spent || [], tc: o.tc_info || {} } : null;
  if (v1Retry) exitRetry(true);
  v1PreviewBest = false; v1HoverArrow = null; v1PinnedRef = null; v1WhyOpen = false;
  if (o.start !== undefined && String(o.start).trim() === '' && !(o.moves && o.moves.length)) o.start = null;
  v1Meta = {
    white: o.white || 'Putih',
    black: o.black || 'Hitam',
    result: o.result || null,
    termination: o.termination || '',
    site: o.site || 'Lokal',
    date: o.date || '',
    whiteElo: o.whiteElo || '',
    blackElo: o.blackElo || '',
    opening: o.opening || null,
    userSide: o.userSide || null
  };
  v1Start = o.start ? String(o.start).trim() : null;
  v1Moves = o.moves || []; v1RedoStack = []; v1Review = null; v1RenderedReview = null;
  if (typeof o.flip === 'boolean') v1Flip = o.flip;
  await load1v1Move(null);
  if (o.review && v1State && v1State.moves.length) run1v1Review();
}
function v1Undo() {
  if (v1Sub) {
    if (!v1Sub.moves.length) return;
    v1Sub.redo.push(v1Sub.moves[v1Sub.moves.length - 1]);
    const next = v1Sub.moves.slice(0, -1);
    if (!next.length) deleteSubVar(v1Sub.id);
    else syncSubState(v1Sub, next, false);
    return;
  }
  if (!v1Moves.length) return;
  v1RedoStack.push(v1Moves[v1Moves.length - 1]);
  v1Moves = v1Moves.slice(0, -1);
  Object.keys(v1MainAnn).forEach(k => { if (+k > v1Moves.length) delete v1MainAnn[k]; });
  Object.keys(v1Vars).forEach(k => { if (+k > v1Moves.length) delete v1Vars[k]; });
  load1v1Move(null);
}
function v1Redo() {
  if (v1Sub) {
    if (!v1Sub.redo.length) return;
    const next = [...v1Sub.moves, v1Sub.redo.pop()];
    syncSubState(v1Sub, next, true);
    return;
  }
  if (!v1RedoStack.length) return;
  load1v1Move(v1RedoStack.pop());
}
function v1Reset() {
  v1EditMode = false; v1EditSel = null;
  v1Sub = null; v1Vars = {}; v1MainAnn = {}; v1TimeData = null; v1Shapes = { circles: [], arrows: [] }; v1ExpLastKey = '';
  v1Start = null; v1Moves = []; v1RedoStack = []; v1Review = null; v1RenderedReview = null;
  v1Meta = { white: 'Putih', black: 'Hitam', result: null, termination: '', site: 'Lokal', date: '', whiteElo: '', blackElo: '', opening: null };
  clockInit('v1', $('v1-clock').value);
  load1v1Move(null);
}
function v1Continue() {
  if (v1Sub) {
    const chain = subChain(v1Sub);
    let nextMoves = v1Moves.slice(0, chain[0].branchPly);
    chain.forEach((node, idx) => {
      const take = (idx === chain.length - 1) ? Math.max(1, node.view ?? node.moves.length) : chain[idx + 1].branchPly;
      nextMoves = nextMoves.concat(node.moves.slice(0, take));
    });
    v1Moves = nextMoves;
    v1Sub = null; v1Vars = {}; v1MainAnn = {}; v1TimeData = null; v1RedoStack = []; v1View = null; v1Shapes = { circles: [], arrows: [] };
    load1v1Move(null);
    return;
  }
  if (v1View == null) return;
  v1Moves = v1Moves.slice(0, v1View); v1Vars = {}; v1MainAnn = {}; v1TimeData = null; v1RedoStack = []; v1View = null; v1Shapes = { circles: [], arrows: [] };
  load1v1Move(null);
}
function show1v1Eval(d) {
  const ev = $('v1-eval');
  const c = cur1v1();
  if (!d) {
    ev.textContent = (c && c.over) ? 'Permainan selesai.' : 'Analisa otomatis dinonaktifkan.';
    syncEvalBar();
    return;
  }
  syncEvalBar();
  renderOpening(c || viewInfo(v1State, v1View));
  const wpW = d.mate_w != null ? (d.mate_w > 0 ? 100 : 0) : wpFromCp(d.cp_w);
  const mpvN = Math.max(1, Math.min(5, +($('v1-mpv') ? $('v1-mpv').value : 1) || 1));
  const lines = (d.lines && d.lines.length) ? d.lines.slice(0, mpvN)
    : [{ best_uci: d.best_uci, best_san: d.best_san, score: d.score, cp_w: d.cp_w, pv: d.pv, depth: d.depth }];
  const wdlHtml = `<div style="display:flex;justify-content:space-between;font-size:0.78rem;color:var(--muted)">
      <span><b>♔ Putih</b> ${wpW.toFixed(0)}%</span>
      <span>Depth ${d.depth}</span>
      <span>${(100 - wpW).toFixed(0)}% <b>Hitam ♚</b></span>
    </div>
    <div class="wdl-bar" aria-hidden="true"><div class="wdl-w" style="width:${wpW.toFixed(1)}%"></div></div>`;
  const playable = !!(c && !c.over && !v1Retry && !v1PreviewBest);
  const linesHtml = lines.map(ln => {
    const toks = (ln.pv || ln.best_san || '').split(' ');
    const rest = toks.slice(1).join(' ');
    return `<button type="button" class="mpv-line" data-uci="${escHtml(ln.best_uci)}" title="${playable ? 'Klik untuk memainkan langkah ini ke papan / sub-analisa · Arahkan kursor untuk panah' : 'Arahkan kursor untuk pratinjau panah'}">
      <span class="mpv-sc ${(ln.cp_w ?? 0) >= 0 ? 'pos' : 'neg'}">${escHtml(ln.score_w || ln.score)}</span>
      <span class="mpv-pv"><b>${escHtml(toks[0] || ln.best_san)}</b>${rest ? ' ' + escHtml(rest) : ''}</span>
    </button>`;
  }).join('');
  let threatHtml = '';
  if (v1Threat && d.threat) {
    if (d.threat.in_check) threatHtml = '<div class="threat-pill">⚠️ Raja sedang skak (tidak ada null-move)</div>';
    else if (d.threat.best_san) threatHtml = `<div class="threat-pill" title="${escHtml(d.threat.pv || '')}">⚠️ Ancaman lawan: <b>${escHtml(d.threat.best_san)}</b> (${escHtml(d.threat.score || '')})</div>`;
  }
  ev.innerHTML = wdlHtml + `<div class="mpv-list">${linesHtml}</div>` + threatHtml;
  ev.querySelectorAll('.mpv-line').forEach(btn => {
    const u = btn.dataset.uci;
    btn.onmouseenter = () => { v1HoverArrow = u; render1v1(); };
    btn.onclick = () => { if (playable && u) play1v1Uci(u); };
  });
  const ml = ev.querySelector('.mpv-list');
  if (ml) ml.onmouseleave = () => { if (v1HoverArrow) { v1HoverArrow = null; render1v1(); } };
}
async function run1v1Analysis() {
  if (!v1State) return;
  if (v1EditMode) return;
  if (v1State.invalid) { v1Best = null; render1v1(); $('v1-eval').textContent = 'Perbaiki posisi terlebih dahulu melalui "✏️ Ubah Posisi" agar engine bisa menganalisis.'; return; }
  const my = ++v1Seq;
  const c = cur1v1();
  if (!c) return;
  if (!$('v1-auto').checked || c.over || v1Retry || v1PreviewBest) { v1Best = null; show1v1Eval(null); return; }
  if (v1Reviewing) { $('v1-eval').textContent = '⏳ Menunggu review selesai...'; return; }
  syncV1CfgLabel();
  const dep = $('v1-depth') ? $('v1-depth').value : '8';
  const mpv = $('v1-mpv') ? $('v1-mpv').value : '1';
  $('v1-eval').textContent = `⏳ ${activeEngineShort} menganalisis (${mpv} jalur, ${dep === '0' ? 'waktu ' + $('v1-time').value + ' dtk' : 'depth ' + dep})...`;
  const fd = new FormData();
  fd.append('fen', c.fen); fd.append('depth', dep); fd.append('multipv', mpv); fd.append('time', $('v1-time').value);
  if (v1Threat) fd.append('threat', '1');
  try {
    const d = await (await fetch('/analyze', { method: 'POST', body: fd })).json();
    if (my !== v1Seq || d.aborted) return;
    if (d.error) { $('v1-eval').textContent = d.error; return; }
    d.forFen = c.fen;
    v1Best = d;
    render1v1();
    show1v1Eval(d);
  } catch (e) {}
}

// ---------- Review game, Akurasi, Game Rating & Grafik ----------
async function run1v1Review() {
  if (!v1State || !v1State.moves.length) { $('v1-review-sum').textContent = 'Belum ada langkah untuk direview.'; return; }
  if (v1Reviewing) return;
  if (v1Retry) exitRetry(true);
  v1PreviewBest = false;
  v1Reviewing = true; v1Seq++;
  const btn = $('v1-review-btn'), pw = $('v1-prog-wrap'), pg = $('v1-prog'), pt = $('v1-prog-txt');
  btn.disabled = true;
  pw.classList.add('show');
  pg.max = v1Moves.length + 1; pg.value = 0;
  pt.textContent = `Menyiapkan review ${v1Moves.length} langkah…`;
  $('v1-review-sum').textContent = '';
  try { await fetch('/review_cancel', { method: 'POST' }); } catch (e) {}
  v1AbortCtrl = new AbortController();
  let finalData = null, errMsg = null, wasAborted = false;
  try {
    const resp = await fetch('/review?stream=1', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        start: v1Start,
        moves: v1Moves,
        depth: $('v1-rdepth') ? $('v1-rdepth').value : '8',
        time: +$('v1-rtime').value,
        strictness: $('v1-rstrict') ? $('v1-rstrict').value : 'standard',
        save_mistakes: !!($('v1-autosave') && $('v1-autosave').checked),
        meta: {
          white: v1Meta.white,
          black: v1Meta.black,
          source: v1Meta.site || 'Lokal',
          only_side: v1Meta.userSide || null
        },
        result: v1Meta.result
      }),
      signal: v1AbortCtrl.signal
    });
    const ct = resp.headers.get('content-type') || '';
    if (ct.includes('application/json') || !resp.body) {
      const d = await resp.json();
      if (d.error) errMsg = d.error;
      else if (d.aborted) wasAborted = true;
      else finalData = d;
    } else {
      const reader = resp.body.getReader(), dec = new TextDecoder();
      let buf = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const lines = buf.split('\n');
        buf = lines.pop();
        for (const line of lines) {
          if (!line.trim()) continue;
          const ev = JSON.parse(line);
          if (ev.type === 'progress') { pg.max = ev.total; pg.value = ev.done; pt.textContent = `Menganalisis posisi ${ev.done} / ${ev.total}…`; }
          else if (ev.type === 'result') finalData = ev.data;
          else if (ev.type === 'error') errMsg = ev.error;
          else if (ev.type === 'aborted') wasAborted = true;
        }
      }
      if (buf.trim()) {
        const ev = JSON.parse(buf);
        if (ev.type === 'result') finalData = ev.data;
        else if (ev.type === 'error') errMsg = ev.error;
        else if (ev.type === 'aborted') wasAborted = true;
      }
    }
  } catch (e) {
    if (e.name === 'AbortError') wasAborted = true;
    else errMsg = String(e);
  }
  v1Reviewing = false; btn.disabled = false; v1AbortCtrl = null;
  pw.classList.remove('show');
  if (wasAborted) { $('v1-review-sum').textContent = 'Review dibatalkan.'; run1v1Analysis(); return; }
  if (errMsg || !finalData) { $('v1-review-sum').textContent = '⚠️ ' + (errMsg || 'Review gagal.'); run1v1Analysis(); return; }
  v1Review = { ...finalData, moves: v1Moves.slice(), start: v1Start };
  v1RenderedReview = null;
  render1v1();
  const sumParts = [];
  if (finalData.warning) sumParts.push('⚠️ ' + escHtml(finalData.warning));
  if (finalData.saved_mistakes > 0) {
    sumParts.push(`💾 <b>${finalData.saved_mistakes}</b> kesalahan disimpan ke <a href="#" onclick="pzMode='mistakes';switchTab('train');return false" style="color:#8cb4ff">🎯 Kesalahan Saya</a>`);
    refreshMistakeBadge();
  } else {
    const badCnt = (finalData.classes || []).filter(c => c === 'blunder' || c === 'miss' || c === 'mistake').length;
    if (badCnt > 0 && !($('v1-autosave') && $('v1-autosave').checked)) {
      sumParts.push(`Ditemukan <b>${badCnt}</b> kesalahan · <button type="button" class="sm" onclick="saveCurReviewMistakes()">💾 Simpan ke Latihan</button>`);
    }
  }
  $('v1-review-sum').innerHTML = sumParts.join(' · ');
  run1v1Analysis();
}
async function saveCurReviewMistakes() {
  if (!reviewValid()) return;
  const d = await post('/api/mistakes/save_review', {
    start: v1Start,
    moves: v1Moves,
    review: v1Review,
    meta: { white: v1Meta.white, black: v1Meta.black, source: v1Meta.site || 'Lokal', only_side: v1Meta.userSide || null }
  });
  if (d.error) { $('v1-review-sum').textContent = '⚠️ ' + d.error; return; }
  refreshMistakeBadge();
  $('v1-review-sum').innerHTML = `💾 <b>${d.saved || 0}</b> kesalahan disimpan ke <a href="#" onclick="pzMode='mistakes';switchTab('train');return false" style="color:#8cb4ff">🎯 Kesalahan Saya</a>`;
}
function cancel1v1Review() {
  fetch('/review_cancel', { method: 'POST' }).catch(() => {});
  if (v1AbortCtrl) v1AbortCtrl.abort();
}
function jumpByClass(side, cls) {
  if (!reviewValid()) return;
  const r = v1Review, plies = [];
  r.classes.forEach((c, i) => {
    const s = ((i % 2 === 0) === r.start_white) ? 'w' : 'b';
    if (s === side && c === cls) plies.push(i + 1);
  });
  if (!plies.length) return;
  const cur = v1View == null ? v1Moves.length : v1View;
  const target = plies.find(p => p > cur) || plies[0];
  setView('v1', target >= v1Moves.length ? null : target);
}
function jumpKeyMoment(dir) {
  if (!reviewValid() || !v1Review.key_moments || !v1Review.key_moments.length) return;
  const km = v1Review.key_moments;
  const cur = v1View == null ? v1Moves.length : v1View;
  let target;
  if (dir > 0) target = km.find(p => p > cur) || km[0];
  else target = [...km].reverse().find(p => p < cur) || km[km.length - 1];
  setView('v1', target >= v1Moves.length ? null : target);
}
function renderReviewPanel() {
  const panel = $('v1-review-panel'), retryBtn = $('v1-retry-btn'), mid = $('v1-mid-grid'), revBtn = $('v1-review-btn');
  if (!reviewValid()) {
    panel.classList.remove('show');
    retryBtn.style.display = 'none';
    if (mid) mid.classList.add('no-review');
    $('v1-scorecards').innerHTML = '';
    v1RenderedReview = null;
    if (revBtn && !v1Reviewing) revBtn.textContent = '📊 Analisis Game';
    return;
  }
  panel.classList.add('show');
  if (mid) mid.classList.remove('no-review');
  if (revBtn && !v1Reviewing) revBtn.textContent = '📊 Analisa Ulang';
  const r = v1Review;
  const hasBad = r.classes.some(c => c === 'inacc' || c === 'miss' || c === 'mistake' || c === 'blunder');
  retryBtn.style.display = hasBad ? 'inline-flex' : 'none';
  const metaKey = JSON.stringify(v1Meta);
  if (v1RenderedReview === r && v1RenderedMetaKey === metaKey) return;
  v1RenderedReview = r; v1RenderedMetaKey = metaKey;

  const accW = r.acc.w == null ? '—' : r.acc.w.toFixed(1) + '%';
  const accB = r.acc.b == null ? '—' : r.acc.b.toFixed(1) + '%';
  const rrW = r.rating_ranges && r.rating_ranges.w;
  const rrB = r.rating_ranges && r.rating_ranges.b;
  const ratW = rrW ? `${rrW.low}–${rrW.high}` : (r.rating.w == null ? '—' : r.rating.w);
  const ratB = rrB ? `${rrB.low}–${rrB.high}` : (r.rating.b == null ? '—' : r.rating.b);
  const mcW = rrW ? rrW.moves : (r.move_counts ? r.move_counts.w : 0);
  const mcB = rrB ? rrB.moves : (r.move_counts ? r.move_counts.b : 0);
  const subW = (r.acpl.w != null ? 'ACPL ' + r.acpl.w : '—') + (r.rating.w ? ` · ~${r.rating.w} (${ratingTier(r.rating.w)})` : '');
  const subB = (r.acpl.b != null ? 'ACPL ' + r.acpl.b : '—') + (r.rating.b ? ` · ~${r.rating.b} (${ratingTier(r.rating.b)})` : '');
  const stLbl = r.strictness === 'strict' ? 'Ketat' : (r.strictness === 'lenient' ? 'Longgar' : 'Standar');
  $('v1-scorecards').innerHTML = `
    <div class="sc-pair-row">
      <div class="sc-pill w" title="Putih: ${escHtml(subW)}">${accW}</div>
      <div class="sc-mid-lbl">Accuracy</div>
      <div class="sc-pill b" title="Hitam: ${escHtml(subB)}">${accB}</div>
    </div>
    <div class="sc-pair-row">
      <div class="sc-pill w ${rrW ? 'range' : ''}" title="Putih (${mcW} langkah, ${rrW ? rrW.nonbook + ' non-teori' : ''}): ${escHtml(subW)}">${ratW}</div>
      <div class="sc-mid-lbl" title="Rentang estimasi heuristik berdasarkan akurasi &amp; sampel langkah (${stLbl})">Est. Rating</div>
      <div class="sc-pill b ${rrB ? 'range' : ''}" title="Hitam (${mcB} langkah, ${rrB ? rrB.nonbook + ' non-teori' : ''}): ${escHtml(subB)}">${ratB}</div>
    </div>
    <div class="sc-sub-row">
      <span title="${escHtml(subW)}">♔ ${escHtml(r.acpl.w != null ? 'ACPL ' + r.acpl.w : '—')}${mcW ? ' · ' + mcW + ' lkh' : ''}</span>
      <span title="${escHtml(subB)}">${mcB ? mcB + ' lkh · ' : ''}${escHtml(r.acpl.b != null ? 'ACPL ' + r.acpl.b : '—')} ♚</span>
    </div>`;

  const thW = $('v1-th-w'), thB = $('v1-th-b');
  if (thW) { thW.textContent = v1Meta.white || 'Putih'; thW.title = v1Meta.white + (v1Meta.whiteElo ? ` (${v1Meta.whiteElo})` : ''); }
  if (thB) { thB.textContent = v1Meta.black || 'Hitam'; thB.title = v1Meta.black + (v1Meta.blackElo ? ` (${v1Meta.blackElo})` : ''); }

  const cnt = r.counts || { w: {}, b: {} };
  const body = $('v1-cls-body');
  body.innerHTML = CLASS_ORDER.map(cls => {
    const m = CLASS_META[cls], cw = cnt.w[cls] || 0, cb = cnt.b[cls] || 0;
    const btn = (side, n) => `<button type="button" class="cls-jump-btn" ${n ? '' : 'disabled'} onclick="jumpByClass('${side}','${cls}')" title="${n ? 'Klik untuk lompat ke langkah ' + m.label : ''}">${n}</button>`;
    return `<tr>
      <td class="cls-cnt-cell">${btn('w', cw)}</td>
      <th scope="row"><div class="cls-lbl-wrap">${badgeHtml(cls, 'sm')}<span class="tx-${cls}">${m.label}</span></div></th>
      <td class="cls-cnt-cell">${btn('b', cb)}</td>
    </tr>`;
  }).join('');

  const phNames = [['opening', 'Pembukaan'], ['middlegame', 'Tengah'], ['endgame', 'Akhir']];
  $('v1-phases').innerHTML = phNames.map(([k, lbl]) => {
    const pw = r.phases && r.phases.w ? r.phases.w[k] : null;
    const pb = r.phases && r.phases.b ? r.phases.b[k] : null;
    return `<div class="phase-box"><div class="ph-t">${lbl}</div><div class="ph-v">♔ ${pw != null ? pw + '%' : '—'} · ♚ ${pb != null ? pb + '%' : '—'}</div></div>`;
  }).join('');

  const kmPrev = $('v1-km-prev'), kmNext = $('v1-km-next');
  const hasKm = r.key_moments && r.key_moments.length > 0;
  kmPrev.disabled = !hasKm; kmNext.disabled = !hasKm;
}

function drawGraph() {
  const wrap = $('v1-graph-wrap'), box = $('v1-graph'), tip = $('v1-graph-tip');
  if (!reviewValid()) {
    wrap.style.display = 'none';
    wrap.onpointermove = null;
    wrap.onmouseleave = null;
    box.onclick = null;
    return;
  }

  const r = v1Review, n = r.moves.length, W = 400, H = 56;
  const curChain = v1Sub ? subChain(v1Sub) : null;
  const cur = v1Retry ? v1Retry.ply : (curChain ? curChain[0].branchPly : (v1View == null ? v1Moves.length : v1View));
  wrap.style.display = 'block';
  const ev = r.evals.map(e => Math.max(-600, Math.min(600, e)));
  const X = i => (n ? i / n * W : 0), Y = e => H / 2 - e / 600 * (H / 2 - 4);
  const pts = ev.map((e, i) => X(i).toFixed(1) + ',' + Y(e).toFixed(1));
  const dotCol = { splendid: '#2dd4bf', perfect: '#60a5fa', interesting: '#c084fc', miss: '#fb923c', mistake: '#fbbf24', blunder: '#f87171' };
  const dots = r.classes.map((c, i) => {
    const col = dotCol[c];
    if (!col || (!ev[i + 1] && ev[i + 1] !== 0)) return '';
    return `<circle cx="${X(i + 1).toFixed(1)}" cy="${Y(ev[i + 1]).toFixed(1)}" r="2.7" fill="${col}" stroke="#0f1117" stroke-width="0.9"/>`;
  }).join('');
  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <rect width="${W}" height="${H}" fill="#262b3a"/>
    <path d="M0,${H} L${pts.join(' L')} L${W},${H} Z" fill="#e8ebf3" opacity="0.92"/>
    <line x1="0" y1="${H / 2}" x2="${W}" y2="${H / 2}" stroke="#6b748c" stroke-width="1" vector-effect="non-scaling-stroke"/>
    ${dots}
    <line x1="${X(cur)}" y1="0" x2="${X(cur)}" y2="${H}" stroke="#ff9100" stroke-width="2" vector-effect="non-scaling-stroke"/>
    <circle cx="${X(cur)}" cy="${Y(ev[cur] ?? 0)}" r="3.2" fill="#ff9100"/></svg>`;
  wrap.onpointermove = e => {
    const rc = box.getBoundingClientRect();
    const i = Math.max(0, Math.min(n, Math.round((e.clientX - rc.left) / rc.width * n)));
    if (i === 0) {
      tip.textContent = `Awal (${fmtEvalCp(r.evals[0], r.mates[0])})`;
    } else {
      const san = v1State && v1State.sans[i - 1] ? v1State.sans[i - 1] : '';
      const cls = r.classes[i - 1], m = CLASS_META[cls];
      const sp = (r.start || START_FEN).split(' '), off = sp[1] === 'b' ? 1 : 0, sn = parseInt(sp[5]) || 1;
      const mn = sn + ((i - 1 + off) >> 1), sep = ((i - 1 + off) & 1) ? '... ' : '. ';
      tip.textContent = `${mn}${sep}${san} · ${m ? m.label : ''} · ${fmtEvalCp(r.evals[i], r.mates[i])}`;
    }
    tip.style.display = 'block';
  };
  wrap.onmouseleave = () => { tip.style.display = 'none'; };
  box.onclick = async e => {
    const rc = box.getBoundingClientRect();
    const i = Math.max(0, Math.min(n, Math.round((e.clientX - rc.left) / rc.width * n)));
    if (v1Moves.length !== n) { v1Moves = r.moves.slice(); await load1v1Move(null); }
    setView('v1', i >= n ? null : i);
  };
}

// ==================== PGN & ONLINE GAME LOADER ====================
let lgGames = [], lgFetchSeq = 0;

function pgnGame() {
  if (activeTab === 'play' && botState.moves.length) {
    const lv = $('play-lv').value;
    return { start: botStart, moves: botState.moves, white: botColor === 'w' ? 'Kamu' : `${activeEngineShort} (Level ${lv})`,
      black: botColor === 'b' ? 'Kamu' : `${activeEngineShort} (Level ${lv})`, result: botState.over ? botState.result : '*' };
  }
  if (activeTab === '1v1' && v1State && (v1Moves.length || Object.keys(v1Vars).length)) {
    return {
      start: v1Start,
      moves: v1Moves,
      white: v1Meta.white,
      black: v1Meta.black,
      whiteElo: v1Meta.whiteElo,
      blackElo: v1Meta.blackElo,
      site: v1Meta.site,
      date: v1Meta.date,
      result: v1State.over ? v1State.result : (v1Meta.result || '*'),
      main_ann: serializeAnnDict(v1MainAnn),
      clocks: v1TimeData ? v1TimeData.clocks : null,
      vars_tree: serializeVarsTree(v1Vars),
      review: reviewValid() ? { evals: v1Review.evals, mates: v1Review.mates } : null
    };
  }
  return null;
}

function setLgMode(mode) {
  const isOnline = mode !== 'pgn';
  $('lg-tab-online').classList.toggle('active', isOnline);
  $('lg-tab-pgn').classList.toggle('active', !isOnline);
  $('lg-online-pane').style.display = isOnline ? 'block' : 'none';
  $('lg-pgn-pane').style.display = isOnline ? 'none' : 'block';
  if (isOnline && $('lg-origin').value === 'pgn') {
    $('lg-origin').value = store.get('lg_origin', 'chesscom') === 'lichess' ? 'lichess' : 'chesscom';
    switchLgOrigin(true);
  }
}

function switchLgOrigin(skipAutoFocus) {
  const org = $('lg-origin').value;
  if (org === 'pgn') { setLgMode('pgn'); return; }
  store.set('lg_origin', org);
  $('lg-user-lbl').textContent = org === 'lichess' ? 'Enter Lichess username or game URL...' : 'Enter your Chess.com username...';
  $('lg-user').placeholder = org === 'lichess' ? 'contoh: username atau lichess.org/...' : 'contoh: sahid_haqqi atau link game';
  $('lg-archive').style.display = (org === 'chesscom' && $('lg-archive').options.length) ? 'block' : 'none';
  if (!skipAutoFocus) {
    lgGames = [];
    $('lg-archive').innerHTML = '';
    $('lg-archive').style.display = 'none';
    if ($('lg-user').value.trim()) fetchOnlineGames();
  }
}

async function fetchOnlineGames(archiveUrl) {
  const org = $('lg-origin').value === 'pgn' ? 'chesscom' : $('lg-origin').value;
  const q = $('lg-user').value.trim();
  const stEl = $('lg-status'), listEl = $('lg-list'), btn = $('lg-fetch-btn'), archEl = $('lg-archive');
  if (!q) { stEl.textContent = 'Masukkan username atau link game.'; $('lg-user').focus(); return; }
  if (!archiveUrl && !q.includes('http')) store.set('cc_user', q);
  const my = ++lgFetchSeq;
  btn.disabled = true;
  stEl.textContent = `⏳ Mengambil daftar game dari ${org === 'lichess' ? 'Lichess' : 'Chess.com'}…`;
  try {
    const d = await post('/online_games', { origin: org, query: q, archive: archiveUrl || '' });
    if (my !== lgFetchSeq) return;
    btn.disabled = false;
    if (d.error) { stEl.textContent = '⚠️ ' + d.error; return; }
    if (d.archives && d.archives.length) {
      archEl.innerHTML = d.archives.map(a => `<option value="${escHtml(a.url)}">${escHtml(a.label)}</option>`).join('');
      if (d.archive) archEl.value = d.archive;
      archEl.style.display = 'block';
    } else {
      archEl.innerHTML = '';
      archEl.style.display = 'none';
    }
    lgGames = d.games || [];
    v1ExpCache = {}; v1ExpLastKey = '';
    renderOnlineGames();
    stEl.textContent = lgGames.length ? `${lgGames.length} game ditemukan` : 'Tidak ada game catur standar ditemukan.';
  } catch (e) {
    if (my !== lgFetchSeq) return;
    btn.disabled = false;
    stEl.textContent = '⚠️ Gagal mengambil data: ' + e;
  }
}

function renderOnlineGames() {
  const listEl = $('lg-list');
  if (!lgGames.length) {
    listEl.innerHTML = '<div class="muted" style="text-align:center;padding:24px 12px;font-size:0.88rem">Belum ada game yang ditampilkan.</div>';
    return;
  }
  listEl.innerHTML = lgGames.map((g, idx) => {
    const wCls = g.winner === 'w' ? 'cc-win-name' : 'cc-pl-name';
    const bCls = g.winner === 'b' ? 'cc-win-name' : 'cc-pl-name';
    const wLbl = g.white + (g.white_rating ? ` (${g.white_rating})` : '');
    const bLbl = g.black + (g.black_rating ? ` (${g.black_rating})` : '');
    const opBadge = g.opening ? `<span class="cc-meta-pill" style="color:var(--cls-opening-tx)" title="${escHtml(g.opening.name)}">📖 ${escHtml(g.opening.eco)}</span>` : '';
    return `<button type="button" class="cc-game-card" onclick="selectOnlineGame(${idx})">
      <div class="cc-row-main">
        <span class="${wCls}">${escHtml(wLbl)}</span>
        <span class="cc-vs">vs</span>
        <span class="${bCls}">${escHtml(bLbl)}</span>
        <span class="cc-res-pill ${escHtml(g.user_outcome || 'draw')}">${escHtml(g.result)}</span>
      </div>
      <div class="cc-row-meta">
        <span class="cc-meta-pill" title="Kontrol waktu">⏱ ${escHtml(g.tc || '-')}</span>
        <span class="cc-meta-pill"># ${g.moves_count || 0} moves</span>
        <span class="cc-meta-pill">📅 ${escHtml(g.date || '-')}</span>
        ${opBadge}
      </div>
    </button>`;
  }).join('');
}

async function selectOnlineGame(idx) {
  const g = lgGames[idx];
  if (!g || !g.pgn) return;
  const stEl = $('lg-status');
  stEl.textContent = '⏳ Memuat seluruh PGN ke papan analisa…';
  $('pgn-text').value = g.pgn;
  const d = await post('/pgn_import', { pgn: g.pgn });
  if (d.error) { stEl.textContent = '⚠️ ' + d.error; return; }
  const autoRev = $('lg-auto-review') && $('lg-auto-review').checked;
  store.set('lg_autorev', autoRev ? '1' : '0');
  closePgn();
  const h = d.headers || {};
  open1v1({
    start: d.start,
    moves: d.moves,
    flip: g.user_side === 'b',
    white: h.White || g.white,
    black: h.Black || g.black,
    whiteElo: h.WhiteElo || g.white_rating || '',
    blackElo: h.BlackElo || g.black_rating || '',
    site: h.Site || g.site || $('lg-origin').value,
    date: h.Date || g.date || '',
    termination: h.Termination || '',
    result: h.Result || g.result || null,
    opening: d.opening || g.opening || null,
    userSide: g.user_side || null,
    main_ann: d.main_ann,
    clocks: d.clocks,
    spent: d.spent,
    tc_info: d.tc_info,
    vars_tree: d.vars_tree,
    review: autoRev
  });
}

async function openPgn(mode) {
  const dlg = $('pgn-modal');
  if (!dlg.open) dlg.showModal();
  const savedRev = store.get('lg_autorev', '1') === '1';
  $('lg-auto-review').checked = savedRev;
  const g = pgnGame();
  if (g) {
    $('pgn-text').value = '';
    post('/pgn_export', g).then(d => { if (!$('pgn-text').value) $('pgn-text').value = d.pgn || d.error || ''; });
  }
  const targetMode = mode === 'pgn' ? 'pgn' : 'online';
  setLgMode(targetMode);
  if (targetMode === 'online') {
    const savedOrg = store.get('lg_origin', 'chesscom');
    $('lg-origin').value = savedOrg === 'lichess' ? 'lichess' : 'chesscom';
    const uEl = $('lg-user');
    if (!uEl.value.trim()) uEl.value = store.get('cc_user', '');
    switchLgOrigin(true);
    if (uEl.value.trim() && !lgGames.length) fetchOnlineGames();
    else if (!uEl.value.trim()) uEl.focus();
  }
}
function closePgn() { const dlg = $('pgn-modal'); if (dlg.open) dlg.close(); }
$('pgn-modal').addEventListener('click', e => {
  const r = e.currentTarget.getBoundingClientRect();
  if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) closePgn();
});
function downloadPgn() {
  const t = $('pgn-text').value;
  if (!t.trim()) return;
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([t], { type: 'application/x-chess-pgn' }));
  a.download = 'game-' + new Date().toISOString().slice(0, 10) + '.pgn';
  a.click();
}
$('pgn-file').onchange = async e => { const f = e.target.files[0]; if (f) $('pgn-text').value = await f.text(); };
async function importPgn(target) {
  const txt = $('pgn-text').value.trim();
  if (!txt) return;
  const d = await post('/pgn_import', { pgn: txt });
  if (d.error) { alert(d.error); return; }
  closePgn();
  if (target === 'play') {
    switchTab('play', true);
    let side = $('play-side').value;
    if (side === 'r') side = Math.random() < 0.5 ? 'w' : 'b';
    botColor = side; botStart = d.start; botFlipExtra = false;
    botState = { initialized: true, start: d.start, fen: d.start, moves: d.moves, sans: [], fens: [d.start], legal: [], turn: 'w', over: false, check: false, san: null };
    botSel = null; botHintUci = null; botView = null;
    clockInit('play', $('play-clock').value);
    sendBotMove(null);
  } else {
    const h = d.headers || {};
    open1v1({
      start: d.start, moves: d.moves, flip: false,
      white: h.White || 'Putih', black: h.Black || 'Hitam',
      whiteElo: h.WhiteElo || '', blackElo: h.BlackElo || '',
      site: h.Site || 'Lokal', date: h.Date || '', termination: h.Termination || '',
      result: h.Result || null,
      opening: d.opening || null,
      main_ann: d.main_ann,
      clocks: d.clocks,
      spent: d.spent,
      tc_info: d.tc_info,
      vars_tree: d.vars_tree
    });
  }
}

// ==================== 4. PUZZLE HUB: TAKTIS, RUSH & KESALAHAN SENDIRI ====================
let pzMode = 'tactics'; // 'tactics' | 'rush' | 'mistakes'
let trFlip = false, trBaseOverlay = { arrows: [], circles: [] };

// --- State: Puzzle Taktis ---
let pzProfile = null, pzItems = [], pzIdx = 0, pzItem = null, pzBoard = null;
let pzSel = null, pzMoveIdx = 0, pzPlayed = [], pzHintLvl = 0, pzSolved = false, pzFailed = false, pzRevealed = false, pzGraded = false, pzBusy = false;
let pzSeq = 0, pzMsg = null, pzWrongUci = null, pzLastOppUci = '', pzLastDelta = null, pzReplaying = false;

// --- State: Puzzle Rush ---
let rushSubMode = 'timed'; // 'timed' (3 min) | 'survival'
let rushActive = false, rushOver = false, rushQueue = [], rushIdx = 0, rushItem = null, rushBoard = null;
let rushSel = null, rushMoveIdx = 0, rushPlayed = [], rushScore = 0, rushLives = 3, rushTimeLeft = 180, rushTimerId = null;
let rushBusy = false, rushSeq = 0, rushMsg = null, rushWrongUci = null, rushLastOppUci = '', rushHist = [], rushReviewIdx = null, rushIsRecord = false;

// --- State: Kesalahan Saya (Spaced Repetition) ---
let trFilter = 'due', trItems = [], trStats = {}, trIdx = 0, trItem = null, trBoard = null;
let trSel = null, trHintLvl = 0, trSolved = false, trFailed = false, trRevealed = false, trGraded = false, trBusy = false;
let trSessionDone = 0, trSeq = 0, trMsg = null, trWrongUci = null, trReplaying = false;

const _BOX_LABELS = ['Baru · Hari ini', 'Kotak 1 · 1 hari', 'Kotak 2 · 3 hari', 'Kotak 3 · 7 hari', 'Kotak 4 · 14 hari', 'Kotak 5 · 30 hari (Kuat)'];
const _MISTAKE_THEME_HINT = {
  mate: 'Perhatikan ancaman skakmat langsung atau cara menghentikan mat lawan!',
  fork: 'Cari langkah yang menggarpu dua target sekaligus atau mencegah garpu lawan.',
  hanging: 'Periksa bidak yang menggantung atau kalah pertukaran di papan.',
  pin: 'Perhatikan ikatan (pin) terhadap Raja atau perwira bernilai tinggi.',
  promotion: 'Fokus pada jalur promosi pion bebas.',
  sacrifice: 'Pertimbangkan taktik pengorbanan untuk membuka pertahanan lawan!',
  tactic: 'Periksa semua skak, tangkapan, dan ancaman tajam terlebih dulu.'
};

// Keyboard roving focus pada tablist Puzzle (sesuai panduan aksesibilitas WAI-ARIA tabs)
(function initPuzzleTablistKbd() {
  const tl = $('pz-tablist');
  if (!tl) return;
  const tabs = Array.from(tl.querySelectorAll('[role="tab"]'));
  tl.addEventListener('keydown', e => {
    const cur = tabs.indexOf(document.activeElement);
    if (cur < 0) return;
    let nxt = cur;
    if (e.key === 'ArrowRight') nxt = (cur + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') nxt = (cur - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') nxt = 0;
    else if (e.key === 'End') nxt = tabs.length - 1;
    else return;
    e.preventDefault();
    tabs.forEach((t, i) => t.setAttribute('tabindex', i === nxt ? '0' : '-1'));
    tabs[nxt].focus();
    tabs[nxt].scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
})();

function renderPuzzleSparkline(hist) {
  const svg = $('pz-spark');
  if (!svg) return;
  const arr = (Array.isArray(hist) && hist.length) ? hist : [1200];
  if (arr.length === 1) {
    svg.innerHTML = `<line x1="2" y1="13" x2="98" y2="13" stroke="#4f8cff" stroke-width="1.6" stroke-dasharray="3 2" opacity="0.65"/>`;
    return;
  }
  const mn = Math.min(...arr), mx = Math.max(...arr), span = Math.max(20, mx - mn);
  const pts = arr.map((v, i) => {
    const x = (2 + (i / (arr.length - 1)) * 96).toFixed(1);
    const y = (23 - ((v - mn) / span) * 19).toFixed(1);
    return `${x},${y}`;
  });
  const col = arr[arr.length - 1] >= arr[0] ? '#4ade80' : '#f87171';
  svg.innerHTML = `<polyline fill="none" stroke="${col}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${pts.join(' ')}"/>`;
}

function updatePuzzleProfileUI(prof, delta = null) {
  if (!prof) return;
  pzProfile = prof;
  if ($('pz-st-rat')) $('pz-st-rat').textContent = String(prof.rating || 1200);
  if ($('pz-st-best')) $('pz-st-best').textContent = String(prof.best_rating || 1200);
  if ($('pz-st-strk')) $('pz-st-strk').textContent = String(prof.streak || 0);
  if ($('pz-st-bstrk')) $('pz-st-bstrk').textContent = String(prof.best_streak || 0);
  if ($('pz-st-sol')) $('pz-st-sol').textContent = `${prof.unique_solved || 0}/${prof.total_puzzles || 0}`;
  const dEl = $('pz-st-delta');
  if (dEl) {
    if (delta != null && delta !== 0) {
      dEl.textContent = (delta > 0 ? `+${delta}` : String(delta));
      dEl.className = 'pz-delta ' + (delta > 0 ? 'up' : 'dn');
    } else {
      dEl.textContent = '';
      dEl.className = 'pz-delta';
    }
  }
  renderPuzzleSparkline(prof.rating_history);
  if ($('rush-st-best')) {
    $('rush-st-best').textContent = String(rushSubMode === 'survival' ? (prof.rush_surv_best || 0) : (prof.rush_timed_best || 0));
  }
  refreshMenuTrainMeta();
}

function refreshMenuTrainMeta() {
  const mm = $('menu-meta-train');
  if (!mm) return;
  const parts = [];
  if (pzProfile && pzProfile.rating) parts.push(`★ Rating ${pzProfile.rating}`);
  const due = (trStats && trStats.due) || 0;
  const tot = (trStats && trStats.total) || 0;
  if (due > 0) parts.push(`⏰ ${due} kesalahan jatuh tempo`);
  else if (tot > 0) parts.push(`✓ ${tot} kesalahan tersimpan`);
  mm.textContent = parts.join(' · ');
}

function updateTrainBadges(st) {
  if (!st) return;
  trStats = st;
  const due = st.due || 0, tot = st.total || 0, mas = st.mastered || 0;
  const nb = $('nav-due-badge');
  if (nb) { nb.textContent = String(due); nb.style.display = due > 0 ? 'inline-flex' : 'none'; }
  const tb = $('pz-tab-due');
  if (tb) { tb.textContent = String(due); tb.style.display = due > 0 ? 'inline-flex' : 'none'; }
  if ($('tr-st-due')) $('tr-st-due').textContent = String(due);
  if ($('tr-st-tot')) $('tr-st-tot').textContent = String(tot);
  if ($('tr-st-mas')) $('tr-st-mas').textContent = String(mas);
  if ($('tr-st-ses')) $('tr-st-ses').textContent = String(trSessionDone);
  refreshMenuTrainMeta();
}

async function refreshMistakeBadge() {
  try {
    const [r1, r2] = await Promise.all([
      fetch('/api/mistakes/list?filter=due&limit=1').then(r => r.json()).catch(() => null),
      fetch('/api/puzzles/list?mode=adaptive&limit=1').then(r => r.json()).catch(() => null),
    ]);
    if (r1 && r1.stats) updateTrainBadges(r1.stats);
    if (r2 && r2.profile) updatePuzzleProfileUI(r2.profile);
  } catch (e) {}
}

function initPuzzleHub() {
  refreshMistakeBadge();
  switchPuzzleMode(pzMode, true);
}

function switchPuzzleMode(mode, forceReload = false) {
  if (rushActive && mode !== 'rush') stopRushTimer();
  pzReplaying = false; trReplaying = false;
  pzMode = mode;
  const modes = ['tactics', 'rush', 'mistakes'];
  modes.forEach(m => {
    const tab = $('pz-tab-' + m), panel = $('pz-panel-' + m);
    const active = m === mode;
    if (tab) {
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.setAttribute('tabindex', active ? '0' : '-1');
      if (active) tab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    if (panel) panel.hidden = !active;
  });
  if (mode === 'tactics') {
    if (forceReload || !pzItems.length) loadTacticsList();
    else renderTactics();
  } else if (mode === 'rush') {
    renderRush();
  } else {
    if (forceReload || !trItems.length) loadTrainList();
    else renderTrain();
  }
}

function flipTrainBoard() {
  trFlip = !trFlip;
  if (pzMode === 'tactics') renderTactics();
  else if (pzMode === 'rush') renderRush();
  else renderTrain();
}

function handlePuzzleKey(k) {
  if (k === 'f' || k === 'F') { flipTrainBoard(); return true; }
  if (pzMode === 'tactics') {
    if (k === 'h' || k === 'H') { showTacticsHint(); return true; }
    if ((k === 'n' || k === 'N' || k === 'Enter') && (pzSolved || pzRevealed)) { nextTacticsItem(); return true; }
    if ((k === 'r' || k === 'R') && pzFailed && !pzSolved && !pzRevealed) { resetTacticsAttempt(); return true; }
  } else if (pzMode === 'mistakes') {
    if (k === 'h' || k === 'H') { showTrainHint(); return true; }
    if ((k === 'n' || k === 'N' || k === 'Enter') && (trSolved || trRevealed)) { nextTrainItem(); return true; }
    if ((k === 'r' || k === 'R') && trFailed && !trSolved && !trRevealed) { resetTrainAttempt(); return true; }
  }
  return false;
}

// ==================== 4A. PUZZLE TAKTIS (MULTI-LANGKAH & RATING ELO) ====================
async function loadTacticsList(selectId = null) {
  const mode = $('pz-flt-mode') ? $('pz-flt-mode').value : 'adaptive';
  const theme = $('pz-flt-theme') ? $('pz-flt-theme').value : 'all';
  const diff = $('pz-flt-diff') ? $('pz-flt-diff').value : 'all';
  try {
    const r = await fetch(`/api/puzzles/list?mode=${encodeURIComponent(mode)}&theme=${encodeURIComponent(theme)}&diff=${encodeURIComponent(diff)}&limit=80`);
    const d = await r.json();
    if (!d.ok) { $('pz-card').innerHTML = `<div class="status-banner err">${escHtml(d.error || 'Gagal memuat puzzle.')}</div>`; return; }
    if (d.profile) updatePuzzleProfileUI(d.profile);
    pzItems = d.items || [];
    if (!pzItems.length) { renderTacticsEmpty(); return; }
    let idx = selectId ? pzItems.findIndex(x => x.id === selectId) : 0;
    if (idx < 0) idx = 0;
    await selectTacticsItem(idx);
  } catch (e) {
    $('pz-card').innerHTML = `<div class="status-banner err">Gagal memuat puzzle: ${escHtml(e)}</div>`;
  }
}

async function selectTacticsItem(idx) {
  if (!pzItems.length) { renderTacticsEmpty(); return; }
  pzReplaying = false;
  pzIdx = Math.max(0, Math.min(pzItems.length - 1, idx));
  pzItem = pzItems[pzIdx];
  trFlip = pzItem.side === 'b';
  pzSel = null; pzMoveIdx = 0; pzPlayed = []; pzHintLvl = 0; pzSolved = false; pzFailed = false; pzRevealed = false; pzGraded = false; pzBusy = false;
  pzWrongUci = null; pzMsg = null; pzLastOppUci = pzItem.setup_uci || ''; pzLastDelta = null;
  const seq = ++pzSeq;
  try {
    const b = await post('/board', { start: pzItem.fen, moves: [] });
    if (seq !== pzSeq) return;
    pzBoard = b;
    renderTactics();
  } catch (e) {
    if (seq !== pzSeq) return;
    $('pz-card').innerHTML = `<div class="status-banner err">Gagal memuat posisi papan puzzle.</div>`;
  }
}

function renderTacticsEmpty() {
  pzItem = null; pzBoard = null; trBaseOverlay = { arrows: [], circles: [] };
  if (pzMode === 'tactics') {
    drawBoard({ el: $('tr-bd'), ar: $('tr-ar'), fen: START_FEN, flipped: false, arrows: [], circles: [] });
    fillBars('tr', START_FEN, false, { w: 'Putih', b: 'Hitam' }, { w: '', b: '' });
  }
  $('pz-card').innerHTML = `<div style="display:flex;flex-direction:column;gap:8px;align-items:flex-start">
    <div style="font-weight:700;font-size:0.92rem">📭 Tidak ada puzzle untuk kombinasi filter ini</div>
    <div class="muted" style="font-size:0.82rem">Coba ubah filter tema/level ke "Semua", atau ambil Puzzle Harian Lichess.</div>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
      <button type="button" class="sm primary" onclick="$('pz-flt-mode').value='adaptive';$('pz-flt-theme').value='all';$('pz-flt-diff').value='all';loadTacticsList()">🔄 Reset Filter</button>
      <button type="button" class="sm" onclick="fetchDailyPuzzle()">🌐 Ambil Puzzle Harian</button>
    </div>
  </div>`;
  $('pz-q-count').textContent = '0 puzzle';
  $('pz-queue').innerHTML = '';
}

function renderTactics() {
  if (pzMode !== 'tactics') return;
  if (!pzItem || !pzBoard) return;
  const expectedUci = (pzItem.moves && pzItem.moves[pzMoveIdx]) || '';
  const targets = pzSel ? new Set((pzBoard.legal || []).filter(m => m.startsWith(pzSel)).map(m => m.slice(2, 4))) : null;
  const arrows = [], circles = [];
  if (pzWrongUci) arrows.push({ uci: pzWrongUci, color: 'rgba(239,68,68,0.88)' });
  if (pzSolved || pzRevealed) {
    if (!pzReplaying && expectedUci && !pzSolved) arrows.push({ uci: expectedUci, color: 'rgba(34,197,94,0.92)' });
    else if (!pzReplaying && pzSolved && pzItem.moves.length) arrows.push({ uci: pzItem.moves[pzItem.moves.length - 1], color: 'rgba(34,197,94,0.85)' });
  } else {
    if (pzHintLvl >= 2 && expectedUci) circles.push({ sq: expectedUci.slice(0, 2), color: '#facc15', opacity: 0.95 });
    if (pzHintLvl >= 3 && expectedUci) arrows.push({ uci: expectedUci, color: 'rgba(250,204,21,0.92)' });
  }
  trBaseOverlay = { arrows: arrows.slice(), circles: circles.slice() };
  const canMove = !pzBusy && !pzSolved && !pzFailed && !pzRevealed && !pzReplaying;
  const lastMv = pzWrongUci || (pzPlayed.length ? pzPlayed[pzPlayed.length - 1] : pzLastOppUci);
  drawBoard({
    el: $('tr-bd'), ar: $('tr-ar'), fen: pzBoard.fen, flipped: trFlip,
    last: lastMv, sel: pzSel, targets, check: pzBoard.check ? kingSq(pzBoard.fen, pzBoard.turn) : null,
    arrows, circles,
    onClick: onTacticsSqClick,
    canDrag: (n, p) => canMove && isMine(p, pzBoard.turn),
    onMove: onTacticsAttempt,
    rerender: renderTactics
  });
  fillBars('tr', pzBoard.fen, trFlip, { w: '♔ Putih', b: '♚ Hitam' }, { w: '', b: '' });

  const sideLbl = pzItem.side === 'w' ? '♔ Putih' : '♚ Hitam';
  const totalSteps = pzItem.steps || 1;
  const doneSteps = pzSolved ? totalSteps : Math.floor(pzMoveIdx / 2);
  let dotsHtml = '';
  for (let s = 0; s < totalSteps; s++) {
    const cls = s < doneSteps ? 'done' : (s === doneSteps ? (pzFailed ? 'fail' : (pzSolved ? 'done' : 'cur')) : '');
    dotsHtml += `<span class="pz-step-dot ${cls}" aria-hidden="true"></span>`;
  }
  const msgHtml = pzMsg ? `<div class="status-banner ${pzMsg.ok ? 'ok' : (pzMsg.warn ? '' : 'err')}" role="status" aria-live="polite" style="margin:0;font-size:0.83rem;display:block;line-height:1.4">${pzMsg.html}</div>` : '';
  const showExp = pzSolved || pzRevealed;
  const solLine = (pzItem.moves_san || []).map((s, i) => (i % 2 === 0 ? `<b>${escHtml(s)}</b>` : `<span class="muted">${escHtml(s)}</span>`)).join(' ');
  const expHtml = showExp
    ? `<div class="coach-desc" style="padding:7px 9px;background:rgba(255,255,255,0.03);border-radius:8px;border:1px solid var(--border);font-size:0.81rem;line-height:1.42">
        <div style="font-size:0.74rem;color:var(--muted);margin-bottom:2px">Solusi: ${solLine}</div>
        <div>${escHtml(pzItem.explanation || ('Langkah kunci: ' + (pzItem.moves_san[0] || '')))}</div>
      </div>`
    : (pzHintLvl >= 1 && pzItem.hint ? `<div style="font-size:0.8rem;padding:6px 9px;border-radius:8px;background:rgba(250,204,21,0.1);border:1px solid rgba(250,204,21,0.32);color:#fde68a">💡 <b>Ide Taktis:</b> ${escHtml(pzItem.hint)}</div>` : '');
  const isDeletable = pzItem.id.startsWith('custom-') || pzItem.id.startsWith('lichess-');
  const hintBtnLbl = pzHintLvl === 0 ? '💡 Petunjuk (H)' : (pzHintLvl === 1 ? '💡 Sorot Bidak' : '💡 Tunjuk Panah');

  $('pz-card').innerHTML = `
    <div class="coach-head" style="flex-wrap:wrap">
      <span class="pz-theme-pill${pzItem.theme === 'sacrifice' ? ' sac' : ''}">${escHtml(pzItem.theme_label)}</span>
      <span class="coach-title" style="font-size:0.9rem">${escHtml(pzItem.title)}</span>
      <span class="tr-box-pill">★ ${pzItem.rating}</span>
    </div>
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
      <div style="font-size:0.85rem;font-weight:600">Giliran <b>${sideLbl}</b> — temukan kombinasi terbaik!</div>
      <div class="pz-steps-bar" title="Progres langkah puzzle">${dotsHtml}<span>${Math.min(doneSteps + (pzSolved ? 0 : 1), totalSteps)}/${totalSteps} lkh</span></div>
    </div>
    ${msgHtml}
    ${expHtml}
    <div class="coach-actions" style="flex-wrap:wrap">
      ${(!pzSolved && !pzRevealed && !pzFailed && pzHintLvl < 3) ? `<button type="button" class="sm" onclick="showTacticsHint()">${hintBtnLbl}</button>` : ''}
      ${(pzFailed && !pzRevealed && !pzSolved) ? `<button type="button" class="sm primary" onclick="resetTacticsAttempt()">🔄 Coba Lagi (R)</button>` : ''}
      ${(!pzSolved && !pzRevealed) ? `<button type="button" class="sm" onclick="revealTacticsSolution()">👁️ Lihat Jawaban</button>` : ''}
      ${(pzSolved || pzRevealed) ? `<button type="button" class="sm" onclick="replayTacticsSolution()" ${pzReplaying ? 'disabled' : ''}>▶ Putar Solusi</button>` : ''}
      ${(pzSolved || pzRevealed) && pzItems.length > 1 ? `<button type="button" class="sm primary" onclick="nextTacticsItem()">⏭️ Berikutnya (N)</button>` : ''}
      <button type="button" class="sm" onclick="openPuzzleInAnalysis(pzItem)">🔍 Analisa</button>
      ${isDeletable ? `<button type="button" class="sm danger" onclick="deleteCustomPuzzle('${escHtml(pzItem.id)}')" title="Hapus puzzle ini">🗑️</button>` : ''}
    </div>`;

  $('pz-q-count').textContent = `${pzIdx + 1} / ${pzItems.length} puzzle`;
  $('pz-queue').innerHTML = pzItems.map((it, i) => {
    const doneMark = it.solved > 0 ? '<span style="color:#4ade80;font-weight:800" title="Sudah diselesaikan">✓</span>' : '<span class="muted">○</span>';
    return `<button type="button" class="tr-q-row${i === pzIdx ? ' active' : ''}" onclick="selectTacticsItem(${i})">
      ${doneMark}
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><b>${escHtml(it.title)}</b> <span class="muted">· ${escHtml(it.theme_label)}</span></span>
      <span class="tr-q-meta">★${it.rating} · ${it.steps}lkh</span>
    </button>`;
  }).join('');
}

function onTacticsSqClick(sq, p) {
  if (!pzItem || !pzBoard || pzBusy || pzSolved || pzFailed || pzRevealed || pzReplaying) return;
  if (pzSel && (pzBoard.legal || []).some(m => m.startsWith(pzSel + sq))) {
    const from = pzSel; pzSel = null;
    onTacticsAttempt(from, sq);
    return;
  }
  pzSel = (p && isMine(p, pzBoard.turn) && sq !== pzSel) ? sq : null;
  renderTactics();
}

async function onTacticsAttempt(from, to, promo = null) {
  if (!pzItem || !pzBoard || pzBusy || pzSolved || pzFailed || pzRevealed || pzReplaying) return false;
  const cand = (pzBoard.legal || []).filter(m => m.startsWith(from + to));
  if (!cand.length) return false;
  if (cand.length > 1 && !promo) {
    showPromotionModal($('tr-promo'), $('tr-promo-btns'), pzBoard.turn === 'w', p => onTacticsAttempt(from, to, p));
    return true;
  }
  const uci = promo ? (from + to + promo) : cand[0];
  const expected = pzItem.moves[pzMoveIdx] || '';
  const remPlies = Math.max(1, pzItem.moves.length - pzMoveIdx);
  pzBusy = true; pzSel = null; renderTactics();
  const seq = pzSeq;
  try {
    let correct = (uci === expected), altMate = false, tryAgain = false, san = uci;
    if (!correct) {
      const chk = await post('/api/puzzles/check_move', { fen: pzBoard.fen, uci, expected_uci: expected, remaining_plies: remPlies });
      if (seq !== pzSeq) return true;
      correct = !!(chk && chk.correct);
      altMate = !!(chk && chk.alt_mate);
      tryAgain = !!(chk && chk.try_again);
      san = (chk && chk.san) || uci;
    } else {
      san = (pzItem.moves_san && pzItem.moves_san[pzMoveIdx]) || uci;
    }

    if (correct) {
      pzPlayed.push(uci);
      pzWrongUci = null;
      const nb = await post('/board', { start: pzItem.fen, moves: pzPlayed });
      if (seq !== pzSeq) return true;
      pzBoard = nb;
      pzMoveIdx++;

      // Selesai jika langkah terakhir atau skakmat alternatif!
      if (altMate || pzMoveIdx >= pzItem.moves.length || nb.over) {
        beep(660, 0.14, 'triangle', 0.09);
        setTimeout(() => beep(880, 0.16, 'triangle', 0.08), 110);
        pzSolved = true;
        let dTxt = '';
        if (!pzGraded) {
          pzGraded = true;
          const g = await post('/api/puzzles/grade', { id: pzItem.id, solved: true, used_hint: pzHintLvl > 0, mode: 'normal' });
          if (g && g.item) { pzItem = g.item; pzItems[pzIdx] = g.item; }
          if (g && g.profile) updatePuzzleProfileUI(g.profile, g.delta);
          if (g && g.delta) dTxt = ` (Rating ${g.delta > 0 ? '+' + g.delta : g.delta})`;
        }
        pzMsg = { ok: true, html: `🎉 <b>Brilian!</b> Puzzle selesai${altMate ? ' (Skakmat alternatif ditemukan!)' : ''}${dTxt}.` };
        pzBusy = false;
        renderTactics();
      } else {
        // Langkah benar di tengah kombinasi -> tunggu 330ms lalu lawan balas otomatis!
        beep(540, 0.1, 'triangle', 0.07);
        pzMsg = { ok: true, html: `✓ <b>${escHtml(san)}</b> tepat! Menunggu balasan lawan…` };
        renderTactics();
        const oppUci = pzItem.moves[pzMoveIdx];
        const oppSan = (pzItem.moves_san && pzItem.moves_san[pzMoveIdx]) || oppUci;
        await new Promise(res => setTimeout(res, 330));
        if (seq !== pzSeq) return true;
        pzPlayed.push(oppUci);
        pzLastOppUci = oppUci;
        const nb2 = await post('/board', { start: pzItem.fen, moves: pzPlayed });
        if (seq !== pzSeq) return true;
        pzBoard = nb2;
        pzMoveIdx++;
        beep(360, 0.07, 'sine', 0.06);
        pzMsg = { warn: true, html: `Lawan membalas <b>${escHtml(oppSan)}</b> — lanjutkan seranganmu!` };
        pzBusy = false;
        renderTactics();
      }
    } else if (tryAgain) {
      beep(460, 0.08, 'triangle', 0.06);
      pzMsg = { warn: true, html: `⚠️ <b>${escHtml(san)}</b> cukup bagus, tapi ada pilihan yang lebih tajam! Coba lagi.` };
      pzBusy = false;
      renderTactics();
    } else {
      beep(180, 0.18, 'sawtooth', 0.07);
      const nb = await post('/board', { start: pzItem.fen, moves: [...pzPlayed, uci] });
      if (seq !== pzSeq) return true;
      pzBoard = nb; pzWrongUci = uci; pzFailed = true;
      let dTxt = '';
      if (!pzGraded) {
        pzGraded = true;
        const g = await post('/api/puzzles/grade', { id: pzItem.id, solved: false, used_hint: false, mode: 'normal' });
        if (g && g.item) { pzItem = g.item; pzItems[pzIdx] = g.item; }
        if (g && g.profile) updatePuzzleProfileUI(g.profile, g.delta);
        if (g && g.delta) dTxt = ` (Rating ${g.delta})`;
      }
      pzMsg = { ok: false, html: `✕ <b>${escHtml(san)}</b> kurang tepat${dTxt}. Klik <b>🔄 Coba Lagi</b> atau <b>👁️ Lihat Jawaban</b>.` };
      pzBusy = false;
      renderTactics();
    }
  } catch (e) {
    pzMsg = { ok: false, html: '⚠️ Gagal memeriksa langkah.' };
    pzBusy = false;
    renderTactics();
  }
  return true;
}

function showTacticsHint() {
  if (!pzItem || pzSolved || pzRevealed || pzFailed) return;
  pzHintLvl = Math.min(3, pzHintLvl + 1);
  const exp = (pzItem.moves && pzItem.moves[pzMoveIdx]) || '';
  if (pzHintLvl === 1) {
    pzMsg = { warn: true, html: `💡 Level 1/3 — Perhatikan ide taktis di bawah. Klik lagi untuk menyorot bidak.` };
  } else if (pzHintLvl === 2 && exp) {
    pzMsg = { warn: true, html: `💡 Level 2/3 — Gerakkan bidak di petak <b>${escHtml(exp.slice(0, 2))}</b>.` };
  } else if (exp) {
    pzMsg = { warn: true, html: `💡 Level 3/3 — Ikuti panah kuning: <b>${escHtml((pzItem.moves_san && pzItem.moves_san[pzMoveIdx]) || exp)}</b>.` };
  }
  renderTactics();
}

async function resetTacticsAttempt() {
  if (!pzItem) return;
  pzBusy = true; pzFailed = false; pzWrongUci = null; pzSel = null; pzMsg = null;
  pzBoard = await post('/board', { start: pzItem.fen, moves: pzPlayed });
  pzBusy = false;
  renderTactics();
}

async function revealTacticsSolution() {
  if (!pzItem || pzSolved) return;
  pzRevealed = true; pzFailed = false; pzWrongUci = null; pzSel = null;
  pzBoard = await post('/board', { start: pzItem.fen, moves: pzPlayed });
  if (!pzGraded) {
    pzGraded = true;
    const g = await post('/api/puzzles/grade', { id: pzItem.id, solved: false, used_hint: false, mode: 'normal' });
    if (g && g.item) { pzItem = g.item; pzItems[pzIdx] = g.item; }
    if (g && g.profile) updatePuzzleProfileUI(g.profile, g.delta);
  }
  pzMsg = { warn: true, html: `👁️ Solusi ditampilkan. Tekan <b>▶ Putar Solusi</b> untuk melihat animasinya.` };
  renderTactics();
}

async function replayTacticsSolution() {
  if (!pzItem || !pzItem.moves || !pzItem.moves.length || pzReplaying) return;
  pzReplaying = true;
  const seq = pzSeq;
  const playAcc = [];
  pzBoard = await post('/board', { start: pzItem.fen, moves: [] });
  pzPlayed = []; pzWrongUci = null;
  renderTactics();
  for (let i = 0; i < pzItem.moves.length; i++) {
    await new Promise(res => setTimeout(res, 550));
    if (seq !== pzSeq || pzMode !== 'tactics' || !pzReplaying) { pzReplaying = false; return; }
    playAcc.push(pzItem.moves[i]);
    pzPlayed = playAcc.slice();
    pzBoard = await post('/board', { start: pzItem.fen, moves: playAcc });
    beep(i % 2 === 0 ? 520 : 380, 0.08, 'triangle', 0.06);
    renderTactics();
  }
  pzReplaying = false;
  renderTactics();
}

function nextTacticsItem() {
  if (!pzItems.length) return;
  selectTacticsItem((pzIdx + 1) % pzItems.length);
}

function openPuzzleInAnalysis(item) {
  if (!item) return;
  open1v1({ start: item.fen, moves: [], flip: item.side === 'b', white: 'Putih', black: 'Hitam', site: item.source || 'Puzzle' });
}

async function fetchDailyPuzzle() {
  const btn = $('pz-daily-btn');
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Memuat…'; }
  try {
    const d = await post('/api/puzzles/daily', {});
    if (btn) { btn.disabled = false; btn.textContent = '🌐 Harian'; }
    if (!d || !d.ok) {
      pzMsg = { ok: false, html: '⚠️ ' + escHtml((d && d.error) || 'Gagal memuat Puzzle Harian Lichess (cek koneksi internet).') };
      if (pzMode !== 'tactics') switchPuzzleMode('tactics');
      else renderTactics();
      return;
    }
    if (d.profile) updatePuzzleProfileUI(d.profile);
    if ($('pz-flt-theme')) $('pz-flt-theme').value = 'daily';
    if ($('pz-flt-diff')) $('pz-flt-diff').value = 'all';
    if ($('pz-flt-mode')) $('pz-flt-mode').value = 'all';
    switchPuzzleMode('tactics', false);
    await loadTacticsList(d.item.id);
    pzMsg = { ok: true, html: `🌐 <b>${escHtml(d.item.title)}</b> berhasil dimuat &amp; disimpan ke bank offline!` };
    renderTactics();
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = '🌐 Harian'; }
  }
}

function toggleCustomPuzzleForm(force = null, prefillFen = '') {
  const f = $('pz-custom-form');
  if (!f) return;
  const show = force != null ? force : !f.classList.contains('show');
  f.classList.toggle('show', show);
  if (show) {
    if (prefillFen) $('pz-c-fen').value = prefillFen;
    $('pz-c-msg').textContent = '';
    $('pz-c-title').focus();
  }
}

async function submitCustomPuzzle() {
  const fen = ($('pz-c-fen').value || '').trim();
  const title = ($('pz-c-title').value || '').trim();
  const theme = ($('pz-c-theme').value || 'custom');
  const moves = ($('pz-c-moves').value || '').trim();
  const msg = $('pz-c-msg'), btn = $('pz-c-save-btn');
  if (!fen) { msg.textContent = '⚠️ Masukkan FEN posisi terlebih dahulu.'; return; }
  btn.disabled = true; msg.textContent = `⏳ ${activeEngineShort} sedang memverifikasi & menghitung solusi…`;
  try {
    const d = await post('/api/puzzles/save_custom', { fen, title, theme, moves });
    btn.disabled = false;
    if (!d || !d.ok) { msg.textContent = '⚠️ ' + ((d && d.error) || 'Gagal menyimpan puzzle.'); return; }
    if (d.profile) updatePuzzleProfileUI(d.profile);
    $('pz-c-title').value = ''; $('pz-c-moves').value = '';
    toggleCustomPuzzleForm(false);
    if ($('pz-flt-theme')) $('pz-flt-theme').value = 'all';
    if ($('pz-flt-mode')) $('pz-flt-mode').value = 'all';
    switchPuzzleMode('tactics', false);
    await loadTacticsList(d.item.id);
    pzMsg = { ok: true, html: `✅ Puzzle custom <b>${escHtml(d.item.title)}</b> berhasil disimpan!` };
    renderTactics();
  } catch (e) {
    btn.disabled = false; msg.textContent = '⚠️ Gagal: ' + e;
  }
}

async function deleteCustomPuzzle(pid) {
  if (!confirm('Hapus puzzle ini dari bank lokal?')) return;
  const d = await post('/api/puzzles/delete', { id: pid });
  if (d && d.profile) updatePuzzleProfileUI(d.profile);
  loadTacticsList();
}

function saveCurrentAsPuzzle(src) {
  let fen = '';
  if (src === 'scan') fen = ($('scan-fen') && $('scan-fen').value || '').trim();
  else if (src === '1v1') {
    const c = cur1v1();
    fen = (c && c.fen) || (v1State && v1State.fen) || '';
  }
  switchTab('train', true);
  switchPuzzleMode('tactics', false);
  toggleCustomPuzzleForm(true, fen || START_FEN);
}

// ==================== 4B. PUZZLE RUSH (3 MENIT / SURVIVAL) ====================
function stopRushTimer() {
  if (rushTimerId) { clearInterval(rushTimerId); rushTimerId = null; }
}

function fmtRushTime(sec) {
  const s = Math.max(0, Math.ceil(sec));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}

async function startPuzzleRush(submode = 'timed') {
  stopRushTimer();
  rushSubMode = submode;
  rushActive = true; rushOver = false; rushScore = 0; rushLives = 3; rushTimeLeft = 180;
  rushIdx = 0; rushHist = []; rushReviewIdx = null; rushIsRecord = false; rushMsg = null; rushWrongUci = null;
  const d = await (await fetch('/api/puzzles/list?mode=rush&theme=all&diff=all&limit=80')).json();
  if (!d || !d.ok || !(d.items && d.items.length)) {
    rushActive = false;
    rushMsg = { ok: false, html: '⚠️ Gagal memulai Puzzle Rush.' };
    renderRush(); return;
  }
  if (d.profile) updatePuzzleProfileUI(d.profile);
  rushQueue = d.items;
  if (rushSubMode === 'timed') {
    rushTimerId = setInterval(() => {
      if (!rushActive) { stopRushTimer(); return; }
      rushTimeLeft -= 0.25;
      const tEl = $('rush-st-time');
      if (tEl) {
        tEl.textContent = fmtRushTime(rushTimeLeft);
        tEl.classList.toggle('low', rushTimeLeft <= 30);
      }
      if (rushTimeLeft <= 0) finishPuzzleRush('⏰ Waktu habis!');
    }, 250);
  }
  await loadRushCurrent();
}

async function loadRushCurrent() {
  if (!rushActive) return;
  if (rushIdx >= rushQueue.length) {
    finishPuzzleRush('🏆 Semua puzzle dalam antrean berhasil diselesaikan!');
    return;
  }
  rushItem = rushQueue[rushIdx];
  trFlip = rushItem.side === 'b';
  rushSel = null; rushMoveIdx = 0; rushPlayed = []; rushBusy = false; rushWrongUci = null; rushLastOppUci = rushItem.setup_uci || '';
  const seq = ++rushSeq;
  const b = await post('/board', { start: rushItem.fen, moves: [] });
  if (seq !== rushSeq) return;
  rushBoard = b;
  renderRush();
}

async function finishPuzzleRush(reasonText) {
  stopRushTimer();
  rushActive = false; rushOver = true; rushBusy = false;
  beep(320, 0.25, 'triangle', 0.08);
  const res = await post('/api/puzzles/rush_finish', { submode: rushSubMode, score: rushScore });
  rushIsRecord = !!(res && res.is_record);
  if (res && res.profile) updatePuzzleProfileUI(res.profile);
  rushMsg = { ok: rushScore > 0, html: `${escHtml(reasonText)} Skor akhir: <b>${rushScore}</b>${rushIsRecord ? ' 🏆 <b>REKOR BARU!</b>' : ''}` };
  renderRush();
}

function renderRush() {
  if (pzMode !== 'rush') return;
  if ($('rush-st-score')) $('rush-st-score').textContent = String(rushScore);
  if ($('rush-st-lives')) $('rush-st-lives').textContent = '❤️'.repeat(Math.max(0, rushLives)) + '🖤'.repeat(Math.max(0, 3 - rushLives));
  if ($('rush-st-time')) {
    $('rush-st-time').textContent = rushSubMode === 'survival' ? '∞' : fmtRushTime(rushTimeLeft);
    $('rush-st-time').classList.toggle('low', rushSubMode === 'timed' && rushActive && rushTimeLeft <= 30);
  }
  if ($('rush-st-time-k')) $('rush-st-time-k').textContent = rushSubMode === 'survival' ? 'Survival' : 'Sisa Waktu';
  if ($('rush-st-best') && pzProfile) {
    $('rush-st-best').textContent = String(rushSubMode === 'survival' ? (pzProfile.rush_surv_best || 0) : (pzProfile.rush_timed_best || 0));
  }

  // Render papan
  const activeBoard = rushBoard;
  const activeItem = rushReviewIdx != null && rushHist[rushReviewIdx] ? rushHist[rushReviewIdx].item : rushItem;
  if (activeBoard && activeItem) {
    const targets = rushSel ? new Set((activeBoard.legal || []).filter(m => m.startsWith(rushSel)).map(m => m.slice(2, 4))) : null;
    const arrows = [];
    if (rushWrongUci) arrows.push({ uci: rushWrongUci, color: 'rgba(239,68,68,0.88)' });
    if (rushReviewIdx != null && activeItem.moves && activeItem.moves[0]) arrows.push({ uci: activeItem.moves[0], color: 'rgba(34,197,94,0.9)' });
    const canMove = rushActive && !rushBusy && rushReviewIdx == null;
    const lastMv = rushWrongUci || (rushPlayed.length ? rushPlayed[rushPlayed.length - 1] : rushLastOppUci);
    drawBoard({
      el: $('tr-bd'), ar: $('tr-ar'), fen: activeBoard.fen, flipped: trFlip,
      last: lastMv, sel: rushSel, targets, check: activeBoard.check ? kingSq(activeBoard.fen, activeBoard.turn) : null,
      arrows, circles: [],
      onClick: onRushSqClick,
      canDrag: (n, p) => canMove && isMine(p, activeBoard.turn),
      onMove: onRushAttempt,
      rerender: renderRush
    });
    fillBars('tr', activeBoard.fen, trFlip, { w: '♔ Putih', b: '♚ Hitam' }, { w: '', b: '' });
  } else {
    drawBoard({ el: $('tr-bd'), ar: $('tr-ar'), fen: START_FEN, flipped: false, arrows: [], circles: [] });
    fillBars('tr', START_FEN, false, { w: '♔ Putih', b: '♚ Hitam' }, { w: '', b: '' });
  }

  const msgHtml = rushMsg ? `<div class="status-banner ${rushMsg.ok ? 'ok' : (rushMsg.warn ? '' : 'err')}" role="status" aria-live="polite" style="margin:0;font-size:0.83rem;display:block">${rushMsg.html}</div>` : '';
  if (!rushActive) {
    const bestT = (pzProfile && pzProfile.rush_timed_best) || 0;
    const bestS = (pzProfile && pzProfile.rush_surv_best) || 0;
    const revHtml = (rushReviewIdx != null && rushHist[rushReviewIdx])
      ? `<div style="padding:7px 9px;border-radius:8px;background:rgba(255,255,255,0.03);border:1px solid var(--border);font-size:0.8rem">
          <div><b>Tinjauan #${rushReviewIdx + 1}:</b> ${escHtml(rushHist[rushReviewIdx].item.title)} (★${rushHist[rushReviewIdx].item.rating})</div>
          <div class="muted">Solusi: <b>${escHtml((rushHist[rushReviewIdx].item.moves_san || []).join(' '))}</b></div>
          <div style="margin-top:5px"><button type="button" class="sm" onclick="openPuzzleInAnalysis(rushHist[rushReviewIdx].item)">🔍 Buka di Analisa</button></div>
        </div>` : '';
    $('rush-card').innerHTML = `
      <div style="font-weight:700;font-size:0.95rem">⚡ Tantangan Puzzle Rush</div>
      <div class="muted" style="font-size:0.82rem;line-height:1.45">Pecahkan puzzle berurutan dari termudah hingga tersulit! 3 kesalahan mengakhiri sesi.</div>
      ${msgHtml}
      ${revHtml}
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="sm primary" onclick="startPuzzleRush('timed')">⏱️ Mulai 3 Menit (Rekor: ${bestT})</button>
        <button type="button" class="sm" onclick="startPuzzleRush('survival')">❤️ Mulai Survival (Rekor: ${bestS})</button>
      </div>`;
  } else if (rushItem) {
    const sideLbl = rushItem.side === 'w' ? '♔ Putih' : '♚ Hitam';
    $('rush-card').innerHTML = `
      <div class="coach-head">
        <span class="pz-theme-pill${rushItem.theme === 'sacrifice' ? ' sac' : ''}">Soal #${rushIdx + 1}</span>
        <span class="coach-title" style="font-size:0.88rem">${escHtml(rushItem.title)}</span>
        <span class="tr-box-pill">★ ${rushItem.rating}</span>
      </div>
      <div style="font-size:0.86rem;font-weight:600">Giliran <b>${sideLbl}</b> jalan — pecahkan cepat!</div>
      ${msgHtml}
      <div class="coach-actions">
        <button type="button" class="sm danger" onclick="finishPuzzleRush('Sesi dihentikan.')">⏹️ Akhiri Sesi</button>
      </div>`;
  }

  $('rush-hist-cnt').textContent = `${rushHist.length} soal`;
  $('rush-hist').innerHTML = rushHist.map((h, i) =>
    `<button type="button" class="pz-rush-chip ${h.ok ? 'ok' : 'bad'}" onclick="inspectRushItem(${i})" title="${escHtml(h.item.title)} (★${h.item.rating})">${h.ok ? '✓' : '✕'} ${h.item.rating}</button>`
  ).join('');
}

async function inspectRushItem(i) {
  if (rushActive || !rushHist[i]) return;
  rushReviewIdx = i;
  const it = rushHist[i].item;
  trFlip = it.side === 'b';
  rushPlayed = []; rushWrongUci = null;
  rushBoard = await post('/board', { start: it.fen, moves: [] });
  renderRush();
}

function onRushSqClick(sq, p) {
  if (!rushActive || !rushItem || !rushBoard || rushBusy) return;
  if (rushSel && (rushBoard.legal || []).some(m => m.startsWith(rushSel + sq))) {
    const from = rushSel; rushSel = null;
    onRushAttempt(from, sq);
    return;
  }
  rushSel = (p && isMine(p, rushBoard.turn) && sq !== rushSel) ? sq : null;
  renderRush();
}

async function onRushAttempt(from, to, promo = null) {
  if (!rushActive || !rushItem || !rushBoard || rushBusy) return false;
  const cand = (rushBoard.legal || []).filter(m => m.startsWith(from + to));
  if (!cand.length) return false;
  if (cand.length > 1 && !promo) {
    showPromotionModal($('tr-promo'), $('tr-promo-btns'), rushBoard.turn === 'w', p => onRushAttempt(from, to, p));
    return true;
  }
  const uci = promo ? (from + to + promo) : cand[0];
  const expected = rushItem.moves[rushMoveIdx] || '';
  const remPlies = Math.max(1, rushItem.moves.length - rushMoveIdx);
  rushBusy = true; rushSel = null; renderRush();
  const seq = rushSeq;
  try {
    let correct = (uci === expected), altMate = false, tryAgain = false;
    if (!correct) {
      const chk = await post('/api/puzzles/check_move', { fen: rushBoard.fen, uci, expected_uci: expected, remaining_plies: remPlies });
      if (seq !== rushSeq || !rushActive) return true;
      correct = !!(chk && chk.correct);
      altMate = !!(chk && chk.alt_mate);
      tryAgain = !!(chk && chk.try_again);
    }
    if (correct) {
      rushPlayed.push(uci); rushWrongUci = null;
      const nb = await post('/board', { start: rushItem.fen, moves: rushPlayed });
      if (seq !== rushSeq || !rushActive) return true;
      rushBoard = nb; rushMoveIdx++;
      if (altMate || rushMoveIdx >= rushItem.moves.length || nb.over) {
        beep(680, 0.11, 'triangle', 0.08);
        rushScore++;
        rushHist.push({ item: rushItem, ok: true });
        post('/api/puzzles/grade', { id: rushItem.id, solved: true, used_hint: false, mode: 'rush' }).catch(() => {});
        rushMsg = { ok: true, html: `✓ Benar! Skor: <b>${rushScore}</b>` };
        renderRush();
        await new Promise(res => setTimeout(res, 260));
        if (seq !== rushSeq || !rushActive) return true;
        rushIdx++;
        await loadRushCurrent();
      } else {
        beep(520, 0.08, 'triangle', 0.06);
        renderRush();
        const oppUci = rushItem.moves[rushMoveIdx];
        await new Promise(res => setTimeout(res, 240));
        if (seq !== rushSeq || !rushActive) return true;
        rushPlayed.push(oppUci); rushLastOppUci = oppUci;
        rushBoard = await post('/board', { start: rushItem.fen, moves: rushPlayed });
        rushMoveIdx++;
        rushBusy = false;
        renderRush();
      }
    } else if (tryAgain) {
      beep(460, 0.07, 'triangle', 0.06);
      rushMsg = { warn: true, html: '⚠️ Ada langkah yang lebih tajam — coba lagi (nyawa aman)!' };
      rushBusy = false;
      renderRush();
    } else {
      beep(170, 0.18, 'sawtooth', 0.08);
      rushLives--;
      rushWrongUci = uci;
      rushHist.push({ item: rushItem, ok: false });
      post('/api/puzzles/grade', { id: rushItem.id, solved: false, used_hint: false, mode: 'rush' }).catch(() => {});
      rushMsg = { ok: false, html: `✕ Salah! Sisa nyawa: ${rushLives}` };
      renderRush();
      await new Promise(res => setTimeout(res, 420));
      if (seq !== rushSeq || !rushActive) return true;
      if (rushLives <= 0) {
        await finishPuzzleRush('💔 3 Nyawa habis!');
      } else {
        rushIdx++;
        await loadRushCurrent();
      }
    }
  } catch (e) {
    rushBusy = false; renderRush();
  }
  return true;
}

// ==================== 4C. LATIHAN KESALAHAN SENDIRI (SPACED REPETITION) ====================
function setTrainFilter(flt) {
  ['due', 'all', 'blunder', 'miss', 'mistake'].forEach(k => {
    const b = $('tr-flt-' + k);
    if (b) b.classList.toggle('active', k === flt);
  });
  loadTrainList(flt);
}

async function loadTrainList(flt = trFilter, keepId = null) {
  trFilter = flt;
  const th = $('tr-flt-theme') ? $('tr-flt-theme').value : '';
  try {
    const r = await fetch(`/api/mistakes/list?filter=${encodeURIComponent(flt)}&theme=${encodeURIComponent(th)}&limit=80`);
    const d = await r.json();
    if (d.error) { $('tr-card').innerHTML = `<div class="status-banner err">${escHtml(d.error)}</div>`; return; }
    trItems = d.items || [];
    updateTrainBadges(d.stats || {});
    if (!trItems.length) { renderTrainEmpty(); return; }
    let idx = keepId ? trItems.findIndex(x => x.id === keepId) : 0;
    if (idx < 0) idx = 0;
    await selectTrainItem(idx);
  } catch (e) {
    $('tr-card').innerHTML = `<div class="status-banner err">Gagal memuat latihan: ${escHtml(e)}</div>`;
  }
}

async function selectTrainItem(idx) {
  if (!trItems.length) { renderTrainEmpty(); return; }
  trReplaying = false;
  trIdx = Math.max(0, Math.min(trItems.length - 1, idx));
  trItem = trItems[trIdx];
  trFlip = trItem.side === 'b';
  trSel = null; trHintLvl = 0; trSolved = false; trFailed = false; trRevealed = false; trGraded = false; trBusy = false; trWrongUci = null; trMsg = null;
  v1PinnedRef = null;
  const seq = ++trSeq;
  try {
    const b = await post('/board', { start: trItem.fen, moves: [] });
    if (seq !== trSeq) return;
    trBoard = b;
    renderTrain();
  } catch (e) {
    if (seq !== trSeq) return;
    $('tr-card').innerHTML = `<div class="status-banner err">Gagal memuat posisi papan.</div>`;
  }
}

function renderTrainEmpty() {
  trItem = null; trBoard = null; trBaseOverlay = { arrows: [], circles: [] };
  if (pzMode === 'mistakes') {
    drawBoard({ el: $('tr-bd'), ar: $('tr-ar'), fen: START_FEN, flipped: false, arrows: [], circles: [] });
    fillBars('tr', START_FEN, false, { w: 'Putih', b: 'Hitam' }, { w: '', b: '' });
  }
  const tot = (trStats && trStats.total) || 0;
  $('tr-card').innerHTML = tot > 0
    ? `<div style="display:flex;flex-direction:column;gap:8px;align-items:flex-start">
        <div class="status-banner ok" style="margin:0;width:100%">🎉 Semua soal yang sesuai filter <b>${escHtml(trFilter)}</b> sudah selesai!</div>
        <div class="muted" style="font-size:0.83rem">Terdapat total <b>${tot}</b> posisi tersimpan di bank kesalahan Anda.</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="sm primary" onclick="if($('tr-flt-theme'))$('tr-flt-theme').value='';setTrainFilter('all')">📚 Latih Semua (${tot})</button>
          <button type="button" class="sm" onclick="switchPuzzleMode('tactics')">🧩 Coba Puzzle Taktis</button>
        </div>
      </div>`
    : `<div style="display:flex;flex-direction:column;gap:8px;align-items:flex-start">
        <div style="font-weight:700;font-size:0.95rem">📭 Bank Kesalahan Masih Kosong</div>
        <div class="muted" style="font-size:0.83rem;line-height:1.45">Muat game di tab <b>👥 Analisa</b> lalu jalankan <b>Analisis Game</b>. Semua <i>Blunder</i>, <i>Miss</i>, dan <i>Mistake</i> otomatis tersimpan di sini untuk Spaced Repetition.</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="sm primary" onclick="switchTab('1v1')">👥 Buka Analisa Game</button>
          <button type="button" class="sm" onclick="switchPuzzleMode('tactics')">🧩 Latihan Puzzle Taktis</button>
        </div>
      </div>`;
  $('tr-q-count').textContent = '0 item';
  $('tr-queue').innerHTML = '';
}

function renderTrain() {
  if (pzMode !== 'mistakes') return;
  if (!trItem || !trBoard) return;
  const targets = trSel ? new Set((trBoard.legal || []).filter(m => m.startsWith(trSel)).map(m => m.slice(2, 4))) : null;
  const arrows = [], circles = [];
  if (trWrongUci) arrows.push({ uci: trWrongUci, color: 'rgba(239,68,68,0.88)' });
  if ((trSolved || trRevealed) && !trReplaying) arrows.push({ uci: trItem.best_uci, color: 'rgba(34,197,94,0.92)' });
  else if (!trSolved && !trRevealed) {
    if (trHintLvl >= 2 && trItem.best_uci) circles.push({ sq: trItem.best_uci.slice(0, 2), color: '#facc15', opacity: 0.95 });
    if (trHintLvl >= 3 && trItem.best_uci) arrows.push({ uci: trItem.best_uci, color: 'rgba(250,204,21,0.92)' });
  }
  trBaseOverlay = { arrows: arrows.slice(), circles: circles.slice() };
  const canMove = !trBusy && !trSolved && !trFailed && !trRevealed && !trReplaying;
  drawBoard({
    el: $('tr-bd'), ar: $('tr-ar'), fen: trBoard.fen, flipped: trFlip,
    last: trWrongUci || ((trBoard.moves && trBoard.moves.length) ? trBoard.moves[trBoard.moves.length - 1] : ''),
    sel: trSel, targets, check: trBoard.check ? kingSq(trBoard.fen, trBoard.turn) : null,
    arrows, circles,
    onClick: onTrainSqClick,
    canDrag: (n, p) => canMove && isMine(p, trBoard.turn),
    onMove: onTrainAttempt,
    rerender: renderTrain
  });
  fillBars('tr', trBoard.fen, trFlip, { w: trItem.white || 'Putih', b: trItem.black || 'Hitam' }, { w: '', b: '' });

  const meta = CLASS_META[trItem.cls] || CLASS_META.mistake;
  const sideLbl = trItem.side === 'w' ? '♔ Putih' : '♚ Hitam';
  const boxLbl = _BOX_LABELS[trItem.box] || ('Kotak ' + trItem.box);
  const msgHtml = trMsg ? `<div class="status-banner ${trMsg.ok ? 'ok' : (trMsg.warn ? '' : 'err')}" role="status" aria-live="polite" style="margin:0;font-size:0.83rem;display:block;line-height:1.4">${trMsg.html}</div>` : '';
  const showExplain = trSolved || trFailed || trRevealed;
  const expHtml = showExplain
    ? `<div class="coach-desc" style="padding:7px 9px;background:rgba(255,255,255,0.03);border-radius:8px;border:1px solid var(--border)">
        <div style="font-size:0.75rem;color:var(--muted);margin-bottom:2px">Penjelasan Posisi${trItem.pv ? ' · Jalur: <b>' + escHtml(trItem.pv) + '</b>' : ''}</div>
        ${renderExplainHtml(trItem.explain, 'Langkah terbaik adalah ' + trItem.best_san, 'tr')}
      </div>`
    : (trHintLvl >= 1 ? `<div style="font-size:0.8rem;padding:6px 9px;border-radius:8px;background:rgba(250,204,21,0.1);border:1px solid rgba(250,204,21,0.32);color:#fde68a">💡 <b>Tema (${escHtml(trItem.theme)}):</b> ${escHtml(_MISTAKE_THEME_HINT[trItem.theme] || _MISTAKE_THEME_HINT.tactic)}</div>` : '');
  const hintBtnLbl = trHintLvl === 0 ? '💡 Petunjuk (H)' : (trHintLvl === 1 ? '💡 Sorot Bidak' : '💡 Tunjuk Panah');
  const hasPv = trItem.pv_ucis && trItem.pv_ucis.length > 0;

  $('tr-card').innerHTML = `
    <div class="coach-head">
      ${badgeHtml(trItem.cls, 'md')}
      <span class="coach-title tx-${trItem.cls}">Langkah #${trItem.move_num} (${escHtml(trItem.played_san)} — ${meta.label})</span>
      <span class="tr-box-pill">${escHtml(boxLbl)}</span>
    </div>
    <div class="muted" style="font-size:0.79rem"><b>${escHtml(trItem.game_ref || (trItem.white + ' vs ' + trItem.black))}</b> · Drop Win% ${trItem.wp_loss}%</div>
    <div style="font-size:0.87rem;font-weight:600">Giliran <b>${sideLbl}</b> jalan — temukan langkah jauh lebih kuat dari <b>${escHtml(trItem.played_san)}</b>.</div>
    ${msgHtml}
    ${expHtml}
    <div class="coach-actions" style="flex-wrap:wrap">
      ${(!trSolved && !trRevealed && !trFailed && trHintLvl < 3) ? `<button type="button" class="sm" onclick="showTrainHint()">${hintBtnLbl}</button>` : ''}
      ${(trFailed && !trRevealed && !trSolved) ? `<button type="button" class="sm primary" onclick="resetTrainAttempt()">🔄 Coba Lagi (R)</button>` : ''}
      ${(!trSolved && !trRevealed) ? `<button type="button" class="sm" onclick="revealTrainSolution()">👁️ Lihat Jawaban</button>` : ''}
      ${(trSolved || trRevealed) && hasPv ? `<button type="button" class="sm" onclick="replayMistakePv()" ${trReplaying ? 'disabled' : ''}>▶ Putar Jalur PV</button>` : ''}
      ${(trSolved || trRevealed) && trItems.length > 1 ? `<button type="button" class="sm primary" onclick="nextTrainItem()">⏭️ Berikutnya (N)</button>` : ''}
      <button type="button" class="sm" onclick="openTrainInAnalysis()">🔍 Analisa</button>
      <button type="button" class="sm" onclick="deleteTrainItem(${trItem.id})" title="Hapus soal ini dari bank">🗑️</button>
    </div>`;

  $('tr-q-count').textContent = `${trIdx + 1} / ${trItems.length} item`;
  $('tr-queue').innerHTML = trItems.map((it, i) =>
    `<button type="button" class="tr-q-row${i === trIdx ? ' active' : ''}" onclick="selectTrainItem(${i})">
      ${badgeHtml(it.cls, 'sm')}
      <span>#${it.move_num} <b>${escHtml(it.played_san)}</b> → <span class="muted">${escHtml(it.game_ref || (it.white + ' vs ' + it.black))}</span></span>
      <span class="tr-q-meta">Box ${it.box}/5 · -${it.wp_loss}%</span>
    </button>`
  ).join('');
}

function onTrainSqClick(sq, p) {
  if (!trItem || !trBoard || trBusy || trSolved || trFailed || trRevealed || trReplaying) return;
  if (trSel && (trBoard.legal || []).some(m => m.startsWith(trSel + sq))) {
    const from = trSel; trSel = null;
    onTrainAttempt(from, sq);
    return;
  }
  trSel = (p && isMine(p, trBoard.turn) && sq !== trSel) ? sq : null;
  renderTrain();
}

async function onTrainAttempt(from, to, promo = null) {
  if (!trItem || !trBoard || trBusy || trSolved || trFailed || trRevealed || trReplaying) return false;
  const cand = (trBoard.legal || []).filter(m => m.startsWith(from + to));
  if (!cand.length) return false;
  if (cand.length > 1 && !promo) {
    showPromotionModal($('tr-promo'), $('tr-promo-btns'), trBoard.turn === 'w', p => onTrainAttempt(from, to, p));
    return true;
  }
  const uci = promo ? (from + to + promo) : cand[0];
  trBusy = true; trSel = null; renderTrain();
  try {
    if (uci === trItem.best_uci) {
      const nb = await post('/board', { start: trItem.fen, moves: [uci] });
      trBoard = nb;
      beep(580, 0.14, 'triangle', 0.08);
      trSolved = true;
      if (!trGraded) {
        trGraded = true;
        trSessionDone++;
        const g = await post('/api/mistakes/grade', { id: trItem.id, solved: true, used_hint: trHintLvl > 0 });
        if (g && g.item) { trItem = g.item; trItems[trIdx] = g.item; }
        if (g && g.stats) updateTrainBadges(g.stats);
      }
      trMsg = { ok: true, html: `✓ Tepat! <b>${escHtml(trItem.best_san)}</b> adalah langkah terbaik. Dijadwalkan ke ${_BOX_LABELS[trItem.box] || 'kotak berikutnya'}.` };
    } else {
      const chk = await post('/api/mistakes/check_move', { fen: trItem.fen, uci, best_uci: trItem.best_uci });
      if (chk && chk.acceptable) {
        beep(480, 0.08, 'triangle', 0.06);
        trMsg = { warn: true, html: `⚠️ Cukup aman, tapi masih ada pilihan #1 yang lebih tajam. Coba cari lagi!` };
      } else {
        beep(180, 0.18, 'sawtooth', 0.07);
        const nb = await post('/board', { start: trItem.fen, moves: [uci] });
        trBoard = nb; trWrongUci = uci; trFailed = true;
        if (!trGraded) {
          trGraded = true;
          const g = await post('/api/mistakes/grade', { id: trItem.id, solved: false, used_hint: false });
          if (g && g.item) { trItem = g.item; trItems[trIdx] = g.item; }
          if (g && g.stats) updateTrainBadges(g.stats);
        }
        trMsg = { ok: false, html: `✕ Kurang tepat! Itu masih memberi keunggulan ke lawan. Tekan <b>🔄 Coba Lagi</b> atau <b>👁️ Lihat Jawaban</b>.` };
      }
    }
  } catch (e) {
    trMsg = { ok: false, html: '⚠️ Gagal memeriksa langkah.' };
  }
  trBusy = false;
  renderTrain();
  return true;
}

function showTrainHint() {
  if (!trItem || trSolved || trRevealed || trFailed) return;
  trHintLvl = Math.min(3, trHintLvl + 1);
  const sq = (trItem.best_uci || '').slice(0, 2);
  if (trHintLvl === 1) trMsg = { warn: true, html: `💡 Level 1/3 — Lihat petunjuk tema taktis di bawah.` };
  else if (trHintLvl === 2) trMsg = { warn: true, html: `💡 Level 2/3 — Gerakkan bidak di petak <b>${escHtml(sq)}</b>.` };
  else trMsg = { warn: true, html: `💡 Level 3/3 — Ikuti panah kuning: <b>${escHtml(trItem.best_san)}</b>.` };
  renderTrain();
}

async function replayMistakePv() {
  if (!trItem || !trItem.pv_ucis || !trItem.pv_ucis.length || trReplaying) return;
  trReplaying = true;
  const seq = trSeq;
  const acc = [];
  trBoard = await post('/board', { start: trItem.fen, moves: [] });
  trWrongUci = null;
  renderTrain();
  for (let i = 0; i < trItem.pv_ucis.length; i++) {
    await new Promise(res => setTimeout(res, 560));
    if (seq !== trSeq || pzMode !== 'mistakes' || !trReplaying) { trReplaying = false; return; }
    acc.push(trItem.pv_ucis[i]);
    trBoard = await post('/board', { start: trItem.fen, moves: acc });
    beep(i % 2 === 0 ? 520 : 380, 0.08, 'triangle', 0.06);
    renderTrain();
  }
  trReplaying = false;
  renderTrain();
}

async function resetTrainAttempt() {
  if (!trItem) return;
  trBusy = true; trFailed = false; trWrongUci = null; trSel = null; trMsg = null;
  trBoard = await post('/board', { start: trItem.fen, moves: [] });
  trBusy = false;
  renderTrain();
}

async function revealTrainSolution() {
  if (!trItem || trSolved) return;
  trRevealed = true; trFailed = false; trWrongUci = null; trSel = null;
  trBoard = await post('/board', { start: trItem.fen, moves: [] });
  if (!trGraded) {
    trGraded = true;
    const g = await post('/api/mistakes/grade', { id: trItem.id, solved: false, used_hint: false });
    if (g && g.item) { trItem = g.item; trItems[trIdx] = g.item; }
    if (g && g.stats) updateTrainBadges(g.stats);
  }
  trMsg = { warn: true, html: `👁️ Jawaban terbaik: <b>${escHtml(trItem.best_san)}</b>. Soal dikembalikan ke Kotak 0 untuk diulang lagi.` };
  renderTrain();
}

function nextTrainItem() {
  if (!trItems.length) return;
  selectTrainItem((trIdx + 1) % trItems.length);
}

function openTrainInAnalysis() {
  if (!trItem) return;
  open1v1({
    start: trItem.fen, moves: [], flip: trItem.side === 'b',
    white: trItem.white || 'Putih', black: trItem.black || 'Hitam',
    site: trItem.source || 'Lokal'
  });
}

async function deleteTrainItem(id) {
  const d = await post('/api/mistakes/delete', { id });
  if (d && d.stats) updateTrainBadges(d.stats);
  loadTrainList(trFilter);
}

async function clearAllMistakes() {
  if (!confirm('Hapus seluruh soal di Bank Kesalahan Latihan?')) return;
  const d = await post('/api/mistakes/delete', { all: true });
  if (d && d.stats) updateTrainBadges(d.stats);
  loadTrainList(trFilter);
}

// ---------- Inisialisasi ----------
initMenuIcons(); initV1Palette(); pollEngine(); refreshMistakeBadge();
$('theme-sel').value = store.get('theme', 'green'); applyTheme($('theme-sel').value);
$('snd-btn').textContent = sndOn ? '🔊' : '🔇';
$('play-lv').value = store.get('lv', '3');
$('play-clock').value = store.get('pclock', '0');
if ($('v1-rstrict')) { $('v1-rstrict').value = store.get('rstrict', 'standard'); syncV1CfgLabel(); }
if ($('v1-autosave')) $('v1-autosave').checked = store.get('autosave_mistakes', '1') === '1';

(async function handleStartupRoute() {
  const qs = new URLSearchParams(location.search);
  if (location.pathname === '/play') switchTab('play');
  else if (qs.get('tab') === 'train') {
    const m = qs.get('mode');
    if (m === 'tactics' || m === 'rush' || m === 'mistakes') pzMode = m;
    switchTab('train');
  }
  else if (location.pathname === '/analisa') {
    switchTab('1v1');
    const h = decodeURIComponent(location.hash.slice(1));
    if (h.includes('/')) open1v1({ start: h });
  }
})();
</script>
</body>
</html>
"""


MONITOR_HTML = r"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Patricia Chess Monitor — Statistik Akun</title>
<style>
:root {
  color-scheme: dark;
  --bg: #0f1117; --panel: #181b24; --panel-2: #212634; --border: #2e3446;
  --text: #eef1f8; --muted: #9aa4ba; --accent: #4f8cff; --orange: #f59e0b;
  --win: #22c55e; --draw: #64748b; --loss: #ef4444;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; }
a { color: #8cb4ff; }
button, select, input { font: inherit; color: var(--text); }
.navbar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 6px 16px; background: var(--panel); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 50; }
.brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 0.98rem; text-decoration: none; color: var(--text); padding: 3px 6px; white-space: nowrap; }
.brand span.badge { font-size: 0.68rem; background: rgba(245,158,11,0.18); color: #fcd34d; padding: 2px 7px; border-radius: 99px; font-weight: 700; }
.nav-tabs { display: flex; gap: 3px; background: var(--bg); padding: 3px; border-radius: 9px; border: 1px solid var(--border); flex-wrap: wrap; }
.nav-btn { border: none; background: transparent; color: var(--muted); padding: 5px 11px; border-radius: 7px; font-size: 0.82rem; font-weight: 600; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 5px; min-height: 30px; white-space: nowrap; }
.nav-btn:hover { color: var(--text); background: rgba(255,255,255,0.05); }
.nav-btn.active { background: var(--accent); color: #fff; }
.nav-badge { background: #ef4444; color: #fff; font-size: 0.67rem; font-weight: 800; padding: 1px 5px; border-radius: 99px; line-height: 1.2; }

.wrap { max-width: 1520px; margin: 12px auto 28px; padding: 0 16px; display: flex; flex-direction: column; gap: 12px; }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; min-width: 0; }
.card-h { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; font-size: 0.78rem; font-weight: 800; letter-spacing: 0.04em; text-transform: uppercase; color: var(--muted); }
.btn { border: 1px solid var(--border); background: var(--panel-2); border-radius: 8px; padding: 6px 12px; font-weight: 600; font-size: 0.83rem; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; min-height: 33px; text-decoration: none; color: var(--text); }
.btn:hover:not(:disabled) { border-color: var(--accent); background: rgba(79,140,255,0.14); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.sm { padding: 3px 9px; font-size: 0.76rem; min-height: 26px; border-radius: 6px; }
.btn.danger { color: #fca5a5; border-color: rgba(239,68,68,0.4); }
.btn:disabled { opacity: 0.55; cursor: not-allowed; }
select, input[type="text"], input[type="search"] { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; font-size: 0.84rem; min-height: 33px; outline: none; }
select:focus, input:focus { border-color: var(--accent); }

.sync-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.sync-bar input[type="text"] { flex: 1; min-width: 190px; }
.hero { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.hero-id { display: flex; flex-direction: column; gap: 5px; }
.hero-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 1.45rem; font-weight: 800; letter-spacing: -0.02em; }
.title-tag { background: rgba(245,158,11,0.2); border: 1px solid rgba(245,158,11,0.5); color: #fcd34d; font-size: 0.78rem; padding: 2px 7px; border-radius: 6px; font-weight: 800; }
.hero-metrics { display: flex; flex-wrap: wrap; gap: 10px 18px; font-size: 0.83rem; color: var(--muted); }
.hero-metrics b { color: var(--text); }
.wdl-txt { font-family: ui-monospace, monospace; font-weight: 700; }
.c-w { color: #4ade80; } .c-d { color: #94a3b8; } .c-l { color: #f87171; }
.filters { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }

.subtabs { display: flex; gap: 4px; border-bottom: 1px solid var(--border); padding-bottom: 6px; flex-wrap: wrap; }
.subtab { border: 1px solid transparent; background: transparent; color: var(--muted); border-radius: 8px; padding: 6px 13px; font-size: 0.84rem; font-weight: 700; cursor: pointer; }
.subtab:hover { color: var(--text); background: rgba(255,255,255,0.04); }
.subtab.active { background: var(--panel-2); border-color: var(--accent); color: #fff; }

.grid-main { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(300px, 0.9fr); gap: 14px; align-items: start; }
@media (max-width: 1020px) { .grid-main { grid-template-columns: 1fr; } }
.col-stack { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

.tbl { width: 100%; border-collapse: collapse; font-size: 0.82rem; }
.tbl th { text-align: left; font-size: 0.71rem; font-weight: 700; color: var(--muted); padding: 4px 6px 7px; border-bottom: 1px solid var(--border); }
.tbl td { padding: 7px 6px; border-bottom: 1px solid rgba(46,52,70,0.45); vertical-align: middle; }
.tbl tr:last-child td { border-bottom: none; }
.tbl tr.click-row { cursor: pointer; }
.tbl tr.click-row:hover td { background: rgba(79,140,255,0.09); }
.tbl tr.click-row.active td { background: rgba(79,140,255,0.16); }
.mono { font-family: ui-monospace, monospace; font-weight: 700; font-variant-numeric: tabular-nums; }
.muted { color: var(--muted); }

.bar-orange-track { width: 100%; height: 4px; border-radius: 99px; background: rgba(255,255,255,0.08); overflow: hidden; margin-top: 4px; }
.bar-orange-fill { height: 100%; background: var(--orange); border-radius: 99px; }
.wdl-stack { display: flex; flex-direction: column; gap: 3px; min-width: 112px; }
.wdl-nums { display: flex; gap: 6px; font-family: ui-monospace, monospace; font-size: 0.74rem; font-weight: 700; }
.wdl-bar { display: flex; height: 5px; border-radius: 99px; overflow: hidden; background: var(--bg); }
.wdl-bar > .bw { background: var(--win); }
.wdl-bar > .bd { background: var(--draw); }
.wdl-bar > .bl { background: var(--loss); }

.acc-row { display: grid; grid-template-columns: minmax(0, 1fr) 64px auto; gap: 8px; align-items: center; padding: 7px 8px; border-radius: 8px; border: 1px solid transparent; background: rgba(255,255,255,0.02); margin-bottom: 6px; cursor: pointer; }
.acc-row:hover { border-color: var(--border); background: rgba(255,255,255,0.04); }
.acc-row.active { border-color: var(--accent); background: rgba(79,140,255,0.12); }
.acc-name { font-weight: 700; font-size: 0.85rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.acc-sub { font-size: 0.71rem; color: var(--muted); }

.gauge-wrap { display: flex; flex-direction: column; align-items: center; gap: 6px; }
.chart-svg { width: 100%; height: 145px; display: block; overflow: visible; }
.res-pill { padding: 2px 8px; border-radius: 99px; font-size: 0.73rem; font-weight: 800; display: inline-block; }
.res-pill.win { background: rgba(34,197,94,0.18); color: #4ade80; border: 1px solid rgba(74,222,128,0.35); }
.res-pill.loss { background: rgba(239,68,68,0.18); color: #f87171; border: 1px solid rgba(248,113,113,0.35); }
.res-pill.draw { background: rgba(100,116,139,0.22); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.35); }

.ins-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 8px; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(46,52,70,0.6); font-size: 0.79rem; margin-bottom: 5px; }
.act-bars { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 6px; align-items: end; min-height: 118px; padding-top: 8px; }
.act-col { display: flex; flex-direction: column; align-items: center; gap: 3px; justify-content: flex-end; }
.act-bar { width: 100%; border-radius: 5px 5px 0 0; min-height: 4px; background: var(--accent); transition: height 0.2s; }
.hr-bars { display: grid; grid-template-columns: repeat(24, minmax(0, 1fr)); gap: 3px; align-items: end; min-height: 98px; padding-top: 8px; }
.empty-box { text-align: center; padding: 28px 14px; color: var(--muted); font-size: 0.9rem; line-height: 1.5; }
.sub-pane { display: none; }
.sub-pane.active { display: block; }
</style>
</head>
<body>
<header class="navbar">
  <a class="brand" href="/">
    <span>♞ Patricia Chess Suite</span>
    <span class="badge">Monitor SQLite</span>
  </a>
  <nav class="nav-tabs" aria-label="Navigasi Patricia">
    <a class="nav-btn" href="/">🏠 Menu</a>
    <a class="nav-btn" href="/analisa">👥 Analisa</a>
    <a class="nav-btn" href="/?tab=train">🎯 Latihan <span class="nav-badge" id="m-due-badge" style="display:none">0</span></a>
    <span class="nav-btn active">📊 Statistik</span>
  </nav>
</header>

<main class="wrap">
  <section class="card sync-bar" aria-label="Sinkronkan Akun">
    <select id="m-origin" aria-label="Platform">
      <option value="chesscom">Chess.com</option>
      <option value="lichess">Lichess.org</option>
    </select>
    <input type="text" id="m-user" placeholder="Masukkan username Chess.com / Lichess (contoh: magnuscarlsen)" onkeydown="if(event.key==='Enter')syncAccount()">
    <select id="m-months" aria-label="Rentang Arsip">
      <option value="1">1 bulan (~50 game)</option>
      <option value="3" selected>3 bulan (~150 game)</option>
      <option value="6">6 bulan (~250 game)</option>
      <option value="12">12 bulan (maks 320)</option>
    </select>
    <button type="button" class="btn primary" id="m-sync-btn" onclick="syncAccount()">📥 Sinkronkan ke SQLite</button>
    <span id="m-sync-st" class="muted" style="font-size:0.81rem"></span>
  </section>

  <section class="card hero" aria-label="Ringkasan Profil dan Filter">
    <div class="hero-id">
      <div class="hero-title" id="m-prof-title">Belum Ada Akun</div>
      <div class="hero-metrics">
        <span><b id="m-tot-games">0</b> Permainan</span>
        <span id="m-wdl-pill" class="wdl-txt">—</span>
        <span id="m-avg-moves">Rata² <b>0</b> langkah</span>
        <span id="m-last-played">Terakhir main —</span>
      </div>
    </div>
    <div class="filters">
      <select id="m-flt-acc" aria-label="Filter Akun" onchange="loadMonitorStats()">
        <option value="all">Semua Akun (Gabungan)</option>
      </select>
      <select id="m-flt-tc" aria-label="Filter Kontrol Waktu" onchange="loadMonitorStats()">
        <option value="all">Semua Waktu</option>
        <option value="bullet">Bullet</option>
        <option value="blitz">Blitz</option>
        <option value="rapid">Rapid / Cepat</option>
        <option value="classical">Classical</option>
        <option value="daily">Daily / Korespondensi</option>
      </select>
      <select id="m-flt-color" aria-label="Filter Warna" onchange="loadMonitorStats()">
        <option value="all">Putih &amp; Hitam</option>
        <option value="w">♔ Putih Saja</option>
        <option value="b">♚ Hitam Saja</option>
      </select>
      <select id="m-flt-period" aria-label="Filter Periode" onchange="loadMonitorStats()">
        <option value="all">Semua Waktu</option>
        <option value="7d">7 Hari Terakhir</option>
        <option value="30d">30 Hari Terakhir</option>
        <option value="90d">3 Bulan Terakhir</option>
        <option value="365d">1 Tahun Terakhir</option>
      </select>
    </div>
  </section>

  <div class="subtabs" role="tablist" aria-label="Tampilan Statistik">
    <button type="button" class="subtab active" id="m-st-overview" onclick="setSubTab('overview')">📊 Gambaran Umum</button>
    <button type="button" class="subtab" id="m-st-games" onclick="setSubTab('games')">♟️ Semua Permainan</button>
    <button type="button" class="subtab" id="m-st-openings" onclick="setSubTab('openings')">📖 Analisis Pembukaan</button>
    <button type="button" class="subtab" id="m-st-opponents" onclick="setSubTab('opponents')">👥 Lawan &amp; Aktivitas</button>
  </div>

  <div id="m-pane-overview" class="sub-pane active">
    <div class="grid-main">
      <div class="col-stack">
        <div class="card">
          <div class="card-h"><span>⏱️ Kontrol Waktu (Klik baris untuk filter)</span></div>
          <div id="m-tc-wrap"></div>
        </div>
        <div class="card">
          <div class="card-h"><span>♔ Putih — Pembukaan Paling Sering</span></div>
          <div id="m-op-w-wrap"></div>
        </div>
        <div class="card">
          <div class="card-h"><span>♚ Hitam — Pembukaan Paling Sering</span></div>
          <div id="m-op-b-wrap"></div>
        </div>
        <div class="card">
          <div class="card-h">
            <span>🕒 Game Terbaru</span>
            <button type="button" class="btn sm" onclick="setSubTab('games')">Lihat Semua →</button>
          </div>
          <div id="m-recent-wrap"></div>
        </div>
      </div>

      <div class="col-stack">
        <div class="card">
          <div class="card-h"><span>💾 Akun Tersimpan (SQLite)</span></div>
          <div id="m-acc-list"></div>
        </div>
        <div class="card" id="m-elo-card">
          <div class="card-h"><span>📈 Perkiraan Peringkat ELO &amp; Progres</span></div>
          <div class="gauge-wrap" id="m-elo-gauge"></div>
          <div id="m-elo-chart" style="margin-top:10px"></div>
        </div>
        <div class="card">
          <div class="card-h"><span>🎯 Pembukaan Terlemah &amp; Andalan</span></div>
          <div id="m-weak-wrap"></div>
        </div>
        <div class="card">
          <div class="card-h">
            <span>⚔️ Lawan &amp; Waktu Bermain Terbaik</span>
            <button type="button" class="btn sm" onclick="setSubTab('opponents')">Detail →</button>
          </div>
          <div id="m-act-summary"></div>
        </div>
      </div>
    </div>
  </div>

  <div id="m-pane-games" class="sub-pane">
    <div class="card">
      <div class="card-h" style="flex-wrap:wrap;text-transform:none">
        <span style="text-transform:uppercase;letter-spacing:0.04em">♟️ Daftar Permainan Tersimpan</span>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input type="search" id="m-game-q" placeholder="Cari lawan / ECO / pembukaan..." oninput="renderGamesPane()" style="min-width:220px">
          <select id="m-game-res" onchange="renderGamesPane()">
            <option value="all">Semua Hasil</option>
            <option value="win">Menang Saja</option>
            <option value="loss">Kalah Saja</option>
            <option value="draw">Seri Saja</option>
          </select>
        </div>
      </div>
      <div id="m-games-full"></div>
    </div>
  </div>

  <div id="m-pane-openings" class="sub-pane">
    <div class="grid-main" style="grid-template-columns:repeat(auto-fit,minmax(360px,1fr))">
      <div class="card">
        <div class="card-h"><span>♔ Pembukaan Putih Lengkap</span></div>
        <div id="m-op2-w-wrap"></div>
      </div>
      <div class="card">
        <div class="card-h"><span>♚ Pembukaan Hitam Lengkap</span></div>
        <div id="m-op2-b-wrap"></div>
      </div>
    </div>
  </div>

  <div id="m-pane-opponents" class="sub-pane">
    <div class="grid-main">
      <div class="col-stack">
        <div class="card">
          <div class="card-h"><span>📅 Performa &amp; Aktivitas per Hari</span></div>
          <div id="m-wd-chart"></div>
        </div>
        <div class="card">
          <div class="card-h"><span>🕒 Aktivitas per Jam (Waktu Lokal)</span></div>
          <div id="m-hr-chart"></div>
        </div>
      </div>
      <div class="card">
        <div class="card-h"><span>🤝 Lawan Paling Sering Dihadapi</span></div>
        <div id="m-opp-full"></div>
      </div>
    </div>
  </div>
</main>

<script>
const $id = id => document.getElementById(id);
const escHtml = s => String(s ?? '').replace(/[&<>"']/g, ch => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[ch]));
const TC_LABELS = { bullet: 'Bullet', blitz: 'Blitz', rapid: 'Rapid', classical: 'Classical', daily: 'Harian', other: 'Lainnya' };
const TC_ICONS = { bullet: '🚀', blitz: '⚡', rapid: '⏱️', classical: '🕰️', daily: '☀️', other: '♟️' };
let monData = null;

function fmtAgo(ts) {
  if (!ts) return '—';
  const d = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (d < 3600) return Math.max(1, Math.floor(d / 60)) + ' menit lalu';
  if (d < 86400) return Math.floor(d / 3600) + ' jam lalu';
  const days = Math.floor(d / 86400);
  if (days < 31) return days + ' hari lalu';
  if (days < 365) return Math.floor(days / 30) + ' bln lalu';
  return Math.floor(days / 365) + ' thn lalu';
}

function wdlBarHtml(w, d, l, wp, dp, lp) {
  return `<div class="wdl-stack">
    <div class="wdl-nums"><span class="c-w">${Math.round(wp)}%</span><span class="muted">·</span><span class="c-d">${Math.round(dp)}%</span><span class="muted">·</span><span class="c-l">${Math.round(lp)}%</span></div>
    <div class="wdl-bar" title="Menang ${w} · Seri ${d} · Kalah ${l}"><div class="bw" style="width:${wp}%"></div><div class="bd" style="width:${dp}%"></div><div class="bl" style="width:${lp}%"></div></div>
  </div>`;
}

function setSubTab(tab) {
  ['overview', 'games', 'openings', 'opponents'].forEach(t => {
    const b = $id('m-st-' + t), p = $id('m-pane-' + t);
    if (b) b.classList.toggle('active', t === tab);
    if (p) p.classList.toggle('active', t === tab);
  });
}

async function syncAccount(prefOrigin = null, prefUser = null) {
  const origin = prefOrigin || $id('m-origin').value;
  const user = (prefUser || $id('m-user').value).trim();
  const months = +($id('m-months').value || 3);
  if (!user) { $id('m-sync-st').textContent = 'Masukkan username terlebih dahulu.'; return; }
  const btn = $id('m-sync-btn');
  btn.disabled = true;
  $id('m-sync-st').textContent = `⏳ Mengambil data ${user} (${origin}) dan menyimpan ke SQLite…`;
  try {
    const r = await fetch('/api/monitor/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ origin, query: user, months, max_games: Math.min(300, months * 60) })
    });
    const d = await r.json();
    btn.disabled = false;
    if (d.error) { $id('m-sync-st').textContent = '⚠️ ' + d.error; return; }
    $id('m-sync-st').textContent = `✅ Tersimpan ${d.synced_now} game (${d.total_stored} total di SQLite untuk ${d.username}).`;
    if (d.account_key) $id('m-flt-acc').value = d.account_key;
    await loadMonitorStats(d.account_key);
  } catch (e) {
    btn.disabled = false;
    $id('m-sync-st').textContent = '⚠️ Gagal sinkronisasi: ' + e;
  }
}

async function deleteAccount(key, label) {
  if (!confirm(`Hapus akun ${label} beserta seluruh game-nya dari database Monitor lokal?`)) return;
  await fetch('/api/monitor/account/delete', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account_key: key })
  });
  if ($id('m-flt-acc').value === key) $id('m-flt-acc').value = 'all';
  loadMonitorStats();
}

function selectAccountFilter(key) {
  $id('m-flt-acc').value = key;
  loadMonitorStats();
}

function toggleTcFilter(tc) {
  const el = $id('m-flt-tc');
  el.value = (el.value === tc) ? 'all' : tc;
  loadMonitorStats();
}

function renderOpeningsTable(items, emptyMsg) {
  if (!items || !items.length) return `<div class="empty-box">${escHtml(emptyMsg)}</div>`;
  const maxG = Math.max(...items.map(x => x.games), 1);
  return `<table class="tbl">
    <thead><tr><th>ECO</th><th>Pembukaan</th><th>Main</th><th>Langkah</th><th>Menang · Seri · Kalah</th></tr></thead>
    <tbody>${items.map(op => `<tr>
      <td class="mono muted">${escHtml(op.eco)}</td>
      <td style="font-weight:600">${escHtml(op.name)}</td>
      <td style="min-width:68px"><div class="mono">${op.games}</div><div class="bar-orange-track"><div class="bar-orange-fill" style="width:${Math.round(op.games * 100 / maxG)}%"></div></div></td>
      <td class="mono muted">${op.avg_moves}</td>
      <td>${wdlBarHtml(op.wins, op.draws, op.losses, op.win_pct, op.draw_pct, op.loss_pct)}</td>
    </tr>`).join('')}</tbody>
  </table>`;
}

function renderEloGauge(elo, tc, delta) {
  const el = $id('m-elo-gauge');
  if (!elo) {
    el.innerHTML = `<div class="empty-box" style="padding:14px">Belum ada data rating untuk filter ini.</div>`;
    return;
  }
  const minE = 600, maxE = 3000;
  const pct = Math.max(0, Math.min(1, (elo - minE) / (maxE - minE)));
  const ang = Math.PI * (1 - pct);
  const cx = 120, cy = 112, r = 84;
  const px = (cx + r * Math.cos(ang)).toFixed(1), py = (cy - r * Math.sin(ang)).toFixed(1);
  const arc = (p0, p1) => {
    const a0 = Math.PI * (1 - p0), a1 = Math.PI * (1 - p1);
    return `M ${(cx + r * Math.cos(a0)).toFixed(1)} ${(cy - r * Math.sin(a0)).toFixed(1)} A ${r} ${r} 0 0 1 ${(cx + r * Math.cos(a1)).toFixed(1)} ${(cy - r * Math.sin(a1)).toFixed(1)}`;
  };
  const dTxt = delta == null ? '' : (delta >= 0 ? `<span class="c-w">+${delta}</span>` : `<span class="c-l">${delta}</span>`);
  el.innerHTML = `<svg viewBox="0 0 240 132" style="width:100%;max-width:255px;height:auto">
      <path d="${arc(0, 1)}" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="11" stroke-linecap="round"/>
      <path d="${arc(0, 0.35)}" fill="none" stroke="#ef4444" stroke-width="11" stroke-linecap="round"/>
      <path d="${arc(0.35, 0.72)}" fill="none" stroke="#f59e0b" stroke-width="11"/>
      <path d="${arc(0.72, 1)}" fill="none" stroke="#22c55e" stroke-width="11" stroke-linecap="round"/>
      <circle cx="${px}" cy="${py}" r="6" fill="#fff" stroke="#0f1117" stroke-width="2.5"/>
      <text x="26" y="127" font-size="9" fill="#9aa4ba" text-anchor="middle">${minE}</text>
      <text x="120" y="18" font-size="9" fill="#9aa4ba" text-anchor="middle">1800</text>
      <text x="214" y="127" font-size="9" fill="#9aa4ba" text-anchor="middle">${maxE}</text>
      <text x="120" y="92" font-size="31" font-weight="800" fill="#eef1f8" text-anchor="middle" font-family="ui-monospace,monospace">${elo}</text>
      <text x="120" y="110" font-size="10.5" fill="#9aa4ba" text-anchor="middle">${escHtml(TC_LABELS[tc] || tc || 'Rating')}</text>
    </svg>
    <div style="font-size:0.77rem;color:var(--muted)">Perubahan periode terpilih: <b>${dTxt || '—'}</b></div>`;
}

function renderEloChart(series, prefTc) {
  const el = $id('m-elo-chart');
  const keys = Object.keys(series || {}).filter(k => (series[k] || []).length >= 2);
  if (!keys.length) { el.innerHTML = ''; return; }
  const k = (prefTc && series[prefTc] && series[prefTc].length >= 2) ? prefTc : keys.sort((a, b) => series[b].length - series[a].length)[0];
  const pts = series[k];
  const vals = pts.map(p => p[1]);
  const lo = Math.min(...vals) - 15, hi = Math.max(...vals) + 15, span = Math.max(20, hi - lo);
  const W = 360, H = 115, pad = 10;
  const poly = pts.map((p, i) => {
    const x = pad + (i / Math.max(1, pts.length - 1)) * (W - pad * 2);
    const y = (H - 18) - ((p[1] - lo) / span) * (H - 32);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  const area = `${pad},${H - 18} ${poly} ${W - pad},${H - 18}`;
  el.innerHTML = `<div class="muted" style="font-size:0.73rem;margin-bottom:4px;display:flex;justify-content:space-between">
      <span>Grafik Rating ${escHtml(TC_LABELS[k] || k)} (${pts.length} game)</span>
      <span class="mono">${Math.min(...vals)} – ${Math.max(...vals)}</span>
    </div>
    <svg class="chart-svg" viewBox="0 0 ${W} ${H}" style="height:105px;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:4px">
      <defs><linearGradient id="gElo" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4f8cff" stop-opacity="0.35"/><stop offset="100%" stop-color="#4f8cff" stop-opacity="0.02"/></linearGradient></defs>
      <polygon points="${area}" fill="url(#gElo)"/>
      <polyline fill="none" stroke="#4f8cff" stroke-width="2.2" points="${poly}"/>
    </svg>`;
}

function renderGameRows(games) {
  if (!games || !games.length) return `<div class="empty-box">Belum ada game yang cocok dengan filter ini.</div>`;
  return `<table class="tbl">
    <thead><tr><th>Varian</th><th>Sisi</th><th>Hasil</th><th>Lawan</th><th>Lkh</th><th>Pembukaan</th><th>Aksi</th></tr></thead>
    <tbody>${games.map(g => {
      const opp = g.user_side === 'w' ? g.black : g.white;
      const oppRat = g.user_side === 'w' ? g.black_rating : g.white_rating;
      const sideTxt = g.user_side === 'w' ? '♔ Putih' : '♚ Hitam';
      const oc = g.user_outcome === 'win' ? 'Menang' : (g.user_outcome === 'loss' ? 'Kalah' : 'Seri');
      const opLbl = (g.eco && g.eco !== '-') ? `${g.eco} · ${g.opening_name || ''}` : (g.opening_name || '—');
      return `<tr>
        <td><div><b>${escHtml(TC_LABELS[g.time_class] || g.tc)}</b></div><div class="muted" style="font-size:0.7rem">${escHtml(fmtAgo(g.played_ts))}</div></td>
        <td>${sideTxt}</td>
        <td><span class="res-pill ${escHtml(g.user_outcome)}">${oc} (${escHtml(g.result)})</span></td>
        <td><div style="font-weight:700">${escHtml(opp)}</div><div class="muted mono" style="font-size:0.71rem">${oppRat ? 'Elo ' + oppRat : ''}</div></td>
        <td class="mono">${g.moves_count || 0}</td>
        <td style="max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(opLbl)}">${escHtml(opLbl)}</td>
        <td style="white-space:nowrap"><a class="btn sm primary" href="/analisa?mon_game=${encodeURIComponent(g.game_id)}">🔍 Analisa</a></td>
      </tr>`;
    }).join('')}</tbody>
  </table>`;
}

function renderGamesPane() {
  if (!monData) return;
  const q = ($id('m-game-q').value || '').trim().toLowerCase();
  const rf = $id('m-game-res').value || 'all';
  const filtered = (monData.games || []).filter(g => {
    if (rf !== 'all' && g.user_outcome !== rf) return false;
    if (q) {
      const txt = `${g.white} ${g.black} ${g.eco} ${g.opening_name} ${g.tc}`.toLowerCase();
      if (!txt.includes(q)) return false;
    }
    return true;
  });
  $id('m-games-full').innerHTML = renderGameRows(filtered);
}

function renderMonitor() {
  const d = monData;
  if (!d) return;
  const dbBadge = $id('m-due-badge');
  if (dbBadge) { dbBadge.textContent = String(d.mistakes_due || 0); dbBadge.style.display = (d.mistakes_due || 0) > 0 ? 'inline-block' : 'none'; }

  const accSel = $id('m-flt-acc');
  const curAcc = accSel.value;
  accSel.innerHTML = `<option value="all">Semua Akun (Gabungan)</option>` +
    (d.accounts || []).map(a => `<option value="${escHtml(a.account_key)}">${escHtml(a.display_name)} (${a.origin === 'chesscom' ? 'Chess.com' : 'Lichess'} · ${a.games_count})</option>`).join('');
  if ([...accSel.options].some(o => o.value === curAcc)) accSel.value = curAcc;

  const p = d.profile || {}, s = d.summary || {};
  $id('m-prof-title').innerHTML = (p.title ? `<span class="title-tag">${escHtml(p.title)}</span> ` : '') + escHtml(p.label || 'Monitor Lokal');
  $id('m-tot-games').textContent = (s.total_games || 0).toLocaleString();
  $id('m-wdl-pill').innerHTML = s.total_games
    ? `<span class="c-w">${s.win_pct}%</span> · <span class="c-d">${s.draw_pct}%</span> · <span class="c-l">${s.loss_pct}%</span> <span class="muted">(M·S·K)</span>`
    : '—';
  $id('m-avg-moves').innerHTML = `Rata² <b>${s.avg_moves || 0}</b> langkah`;
  $id('m-last-played').textContent = 'Terakhir bermain ' + fmtAgo(p.last_played_ts);

  // Kontrol waktu
  const curTc = $id('m-flt-tc').value;
  const tcMax = Math.max(...(d.time_controls || []).map(t => t.games), 1);
  $id('m-tc-wrap').innerHTML = (d.time_controls && d.time_controls.length)
    ? `<table class="tbl">
        <thead><tr><th>Varian</th><th>Permainan</th><th>Rating (Puncak)</th><th>Menang · Seri · Kalah</th></tr></thead>
        <tbody>${d.time_controls.map(t => `<tr class="click-row${curTc === t.time_class ? ' active' : ''}" onclick="toggleTcFilter('${escHtml(t.time_class)}')">
          <td style="font-weight:700">${TC_ICONS[t.time_class] || '♟️'} ${escHtml(TC_LABELS[t.time_class] || t.time_class)}</td>
          <td style="min-width:95px"><div class="mono">${t.games}</div><div class="bar-orange-track"><div class="bar-orange-fill" style="width:${Math.round(t.games * 100 / tcMax)}%"></div></div></td>
          <td class="mono">${t.latest_rating || '—'}${t.peak_rating ? ` <span class="muted" style="font-weight:400">(max ${t.peak_rating})</span>` : ''}</td>
          <td>${wdlBarHtml(t.wins, t.draws, t.losses, t.win_pct, t.draw_pct, t.loss_pct)}</td>
        </tr>`).join('')}</tbody>
      </table>`
    : `<div class="empty-box">Belum ada data kontrol waktu. Masukkan username Chess.com / Lichess di atas dan klik <b>Sinkronkan</b>.</div>`;

  // Pembukaan
  $id('m-op-w-wrap').innerHTML = renderOpeningsTable((d.openings_white || []).slice(0, 6), 'Belum ada pembukaan Putih.');
  $id('m-op-b-wrap').innerHTML = renderOpeningsTable((d.openings_black || []).slice(0, 6), 'Belum ada pembukaan Hitam.');
  $id('m-op2-w-wrap').innerHTML = renderOpeningsTable(d.openings_white || [], 'Belum ada pembukaan Putih.');
  $id('m-op2-b-wrap').innerHTML = renderOpeningsTable(d.openings_black || [], 'Belum ada pembukaan Hitam.');

  // Game Terbaru
  $id('m-recent-wrap').innerHTML = renderGameRows((d.games || []).slice(0, 8));
  renderGamesPane();

  // Akun SQLite sidebar
  const accs = d.accounts || [];
  const maxAccG = Math.max(...accs.map(a => a.games_count), 1);
  $id('m-acc-list').innerHTML = accs.length
    ? `<div class="acc-row${accSel.value === 'all' ? ' active' : ''}" onclick="selectAccountFilter('all')">
        <div><div class="acc-name">🌐 Semua Akun (Gabungan)</div><div class="acc-sub">${accs.length} akun tersimpan lokal</div></div>
        <div class="mono">${accs.reduce((s, a) => s + a.games_count, 0)}</div><span></span>
      </div>` + accs.map(a => `<div class="acc-row${accSel.value === a.account_key ? ' active' : ''}" onclick="selectAccountFilter('${escHtml(a.account_key)}')">
        <div style="min-width:0">
          <div class="acc-name">${escHtml(a.display_name)}</div>
          <div class="acc-sub">${a.origin === 'chesscom' ? 'Chess.com' : 'Lichess'} · ${fmtAgo(a.last_synced)}</div>
          <div class="bar-orange-track"><div class="bar-orange-fill" style="width:${Math.round(a.games_count * 100 / maxAccG)}%"></div></div>
        </div>
        <div class="mono" style="text-align:right">${a.games_count}</div>
        <div style="display:flex;gap:4px" onclick="event.stopPropagation()">
          <button type="button" class="btn sm" onclick="syncAccount('${escHtml(a.origin)}','${escHtml(a.username)}')" title="Perbarui arsip terbaru">↻</button>
          <button type="button" class="btn sm danger" onclick="deleteAccount('${escHtml(a.account_key)}','${escHtml(a.display_name)}')" title="Hapus akun ini">✕</button>
        </div>
      </div>`).join('')
    : `<div class="empty-box" style="padding:14px">Belum ada akun tersimpan di <code>patricia.db</code>.</div>`;

  // ELO Gauge + Chart
  renderEloGauge(s.est_elo, s.elo_tc, s.elo_delta);
  renderEloChart(d.rating_series, s.elo_tc);

  // Weakest & Best Openings
  const weak = d.weakest_openings || [], best = d.best_openings || [];
  let wbHtml = '';
  if (weak.length) {
    wbHtml += `<div class="muted" style="font-size:0.72rem;font-weight:700;margin-bottom:4px">⚠️ Terlemah (≥3 game)</div>` +
      weak.slice(0, 4).map(o => `<div class="ins-item">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${o.side === 'w' ? '♔' : '♚'} <b>${escHtml(o.eco)}</b> ${escHtml(o.name)}</span>
        <span class="mono c-l" style="white-space:nowrap">${o.score_pct}% (${o.games}g)</span>
      </div>`).join('');
  }
  if (best.length) {
    wbHtml += `<div class="muted" style="font-size:0.72rem;font-weight:700;margin:8px 0 4px">🏆 Andalan Terbaik (≥3 game)</div>` +
      best.slice(0, 4).map(o => `<div class="ins-item">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${o.side === 'w' ? '♔' : '♚'} <b>${escHtml(o.eco)}</b> ${escHtml(o.name)}</span>
        <span class="mono c-w" style="white-space:nowrap">${o.score_pct}% (${o.games}g)</span>
      </div>`).join('');
  }
  $id('m-weak-wrap').innerHTML = wbHtml || `<div class="empty-box" style="padding:12px">Minimal 3 game per pembukaan diperlukan untuk analisis kekuatan.</div>`;

  // Aktivitas & Lawan ringkas + detail
  const act = d.activity || {};
  let sumH = '';
  if (act.best_day) sumH += `<div class="ins-item"><span>📅 Hari Paling Optimal</span><span class="mono c-w">${escHtml(act.best_day.label)} (${act.best_day.win_pct}% · ${act.best_day.games}g)</span></div>`;
  if (act.best_hour) sumH += `<div class="ins-item"><span>🕒 Jam Paling Tajam</span><span class="mono c-w">${String(act.best_hour.hour).padStart(2, '0')}:00 (${act.best_hour.win_pct}% · ${act.best_hour.games}g)</span></div>`;
  if ((d.opponents || []).length) {
    sumH += `<div class="muted" style="font-size:0.72rem;font-weight:700;margin:8px 0 4px">Lawan Tersering</div>` +
      d.opponents.slice(0, 4).map(o => `<div class="ins-item"><span><b>${escHtml(o.name)}</b> <span class="muted">${o.avg_rating ? '(' + o.avg_rating + ')' : ''}</span></span><span class="mono">${o.games}g · ${o.wins}-${o.draws}-${o.losses}</span></div>`).join('');
  }
  $id('m-act-summary').innerHTML = sumH || `<div class="empty-box" style="padding:12px">Belum ada catatan aktivitas.</div>`;

  // Pane Opponents & Activity detail
  const wd = act.by_weekday || [];
  const wdMax = Math.max(...wd.map(x => x.games), 1);
  $id('m-wd-chart').innerHTML = wd.some(x => x.games > 0)
    ? `<div class="act-bars">${wd.map(x => {
        const h = x.games ? Math.max(8, Math.round(x.games * 72 / wdMax)) : 4;
        const col = x.win_pct >= 55 ? '#22c55e' : (x.games && x.win_pct <= 45 ? '#ef4444' : '#4f8cff');
        return `<div class="act-col" title="${x.label}: ${x.games} game · Winrate ${x.win_pct}%">
          <div class="muted" style="font-size:0.68rem">${x.games ? x.win_pct + '%' : ''}</div>
          <div class="act-bar" style="height:${h}px;background:${x.games ? col : 'rgba(255,255,255,0.08)'}"></div>
          <div style="font-size:0.73rem;font-weight:700">${escHtml(x.label)}</div>
          <div class="muted" style="font-size:0.67rem">${x.games}</div>
        </div>`;
      }).join('')}</div>`
    : `<div class="empty-box">Belum ada data harian.</div>`;

  const hr = act.by_hour || [];
  const hrMax = Math.max(...hr.map(x => x.games), 1);
  $id('m-hr-chart').innerHTML = hr.some(x => x.games > 0)
    ? `<div class="hr-bars">${hr.map(x => {
        const h = x.games ? Math.max(6, Math.round(x.games * 68 / hrMax)) : 3;
        const col = x.win_pct >= 55 ? '#22c55e' : (x.games && x.win_pct <= 45 ? '#f59e0b' : '#4f8cff');
        return `<div class="act-col" title="Jam ${String(x.hour).padStart(2,'0')}:00 — ${x.games} game (${x.win_pct}% score)">
          <div class="act-bar" style="height:${h}px;background:${x.games ? col : 'rgba(255,255,255,0.08)'}"></div>
          <div class="muted" style="font-size:0.62rem">${x.hour % 3 === 0 ? String(x.hour).padStart(2, '0') : ''}</div>
        </div>`;
      }).join('')}</div>`
    : `<div class="empty-box">Belum ada data jam bermain.</div>`;

  $id('m-opp-full').innerHTML = (d.opponents && d.opponents.length)
    ? `<table class="tbl"><thead><tr><th>Lawan</th><th>Game</th><th>Rekor (M-S-K)</th><th>Skor</th></tr></thead>
        <tbody>${d.opponents.map(o => `<tr>
          <td><b>${escHtml(o.name)}</b>${o.avg_rating ? ` <span class="muted mono">(${o.avg_rating})</span>` : ''}</td>
          <td class="mono">${o.games}</td>
          <td class="mono"><span class="c-w">${o.wins}</span>-<span class="c-d">${o.draws}</span>-<span class="c-l">${o.losses}</span></td>
          <td class="mono">${o.win_pct}%</td>
        </tr>`).join('')}</tbody></table>`
    : `<div class="empty-box">Belum ada data lawan berulang.</div>`;
}

async function loadMonitorStats(forceAcc = null) {
  const acc = forceAcc || $id('m-flt-acc').value || 'all';
  const tc = $id('m-flt-tc').value || 'all';
  const color = $id('m-flt-color').value || 'all';
  const period = $id('m-flt-period').value || 'all';
  const url = `/api/monitor/stats?account=${encodeURIComponent(acc)}&tc=${encodeURIComponent(tc)}&color=${encodeURIComponent(color)}&period=${encodeURIComponent(period)}`;
  try {
    const r = await fetch(url);
    const d = await r.json();
    if (d.error) { $id('m-sync-st').textContent = '⚠️ ' + d.error; return; }
    monData = d;
    renderMonitor();
  } catch (e) {
    $id('m-sync-st').textContent = '⚠️ Gagal memuat statistik.';
  }
}

loadMonitorStats();
</script>
</body>
</html>
"""


def free_port(start):
    import socket
    for p in range(start, start + 100):
        with socket.socket() as sk:
            try:
                sk.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("Tidak ada port kosong, coba --port 8080")


def warm():
    try:
        get_engine()
    except Exception as e:
        ENGINE_ERR[0] = str(e)
        print("[warm] ", e)
    try:
        get_pieces()
    except Exception as e:
        print("[warm] ", e)
    if MONITOR_ENABLED:
        _hydrate_personal_games_from_db()
    print("[siap] engine & template bidak dimuat")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    port = free_port(a.port)
    if port != a.port:
        print(f"[web] port {a.port} dipakai program lain, pakai port {port}")
    print(f"[web] buka http://127.0.0.1:{port}")
    threading.Thread(target=warm, daemon=True).start()
    if not a.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        app.run(host="127.0.0.1", port=port, threaded=True)
    finally:
        try:
            if ENGINE:
                ENGINE.quit()
        except Exception:
            pass
        os._exit(0)
