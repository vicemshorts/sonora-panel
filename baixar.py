# -*- coding: utf-8 -*-
"""
Sonora - núcleo de download e conversão de música para WAV.

Pipeline: yt-dlp (download do melhor áudio) -> FFmpeg (PCM, resample soxr,
normalização EBU R128 em duas passadas, trim/fade) -> mutagen (tags ID3 + capa).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

BASE = Path(__file__).resolve().parent
WAV_DIR = BASE / "wav"
TEMP_DIR = BASE / "temp"
COOKIES = BASE / "cookies.txt"

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
AUDIO_EXTS = {".m4a", ".webm", ".opus", ".mp3", ".ogg", ".flac", ".wav", ".aac", ".mp4", ".mkv", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

ProgressCB = Optional[Callable[[float, str], None]]


def ensure_dirs() -> None:
    WAV_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)


def _ffmpeg() -> str:
    local = BASE / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    if local.exists():
        return str(local)
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("FFmpeg não encontrado. Instale e adicione ao PATH.")
    return exe


def _ffprobe() -> str:
    local = BASE / "tools" / "ffmpeg" / "bin" / "ffprobe.exe"
    if local.exists():
        return str(local)
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("FFprobe não encontrado. Instale e adicione ao PATH.")
    return exe


def _run(cmd: list[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
        timeout=timeout,
    )


def probe(path: str | Path) -> dict:
    """Metadados básicos do arquivo via ffprobe."""
    path = Path(path)
    cmd = [
        _ffprobe(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    proc = _run(cmd, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"FFprobe falhou em {path.name}: {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    tags = {str(k).lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return {
        "duration": float(fmt.get("duration") or audio.get("duration") or 0),
        "sample_rate": int(audio.get("sample_rate") or 0),
        "channels": int(audio.get("channels") or 0),
        "bits_per_sample": int(audio.get("bits_per_sample") or audio.get("bits_per_raw_sample") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
        "codec": audio.get("codec_name") or "",
        "tags": tags,
        "format": fmt.get("format_name") or "",
    }


def _ffmpeg_run(args: list[str], duration: float = 0, cb: ProgressCB = None) -> None:
    """Executa FFmpeg lendo o progresso via -progress pipe:1."""
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1"] + args
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    tail: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        if line.startswith("out_time_us=") and duration > 0:
            try:
                us = int(line.split("=", 1)[1])
                pct = max(0.0, min(100.0, (us / 1_000_000.0) / duration * 100.0))
                if cb:
                    cb(pct, f"convertendo {pct:.0f}%")
            except ValueError:
                pass
        elif "=" not in line:
            tail.append(line)
    rc = proc.wait()
    if rc != 0:
        detail = "\n".join(tail[-8:]) or "erro desconhecido"
        raise RuntimeError(f"FFmpeg falhou: {detail[-500:]}")


_SOXR: Optional[bool] = None


def _soxr_available() -> bool:
    """Soxr é opcional no build do FFmpeg; usa swr como fallback."""
    global _SOXR
    if _SOXR is None:
        try:
            out = _run([_ffmpeg(), "-hide_banner", "-buildconf"], timeout=15)
            _SOXR = "--enable-libsoxr" in ((out.stdout or "") + (out.stderr or ""))
        except Exception:
            _SOXR = False
    return bool(_SOXR)


def _loudnorm_filter(src: Path, target: float = -14.0, tp: float = -1.5, lra: float = 11.0) -> str:
    """Duas passadas: mede e depois aplica loudnorm (EBU R128)."""
    base = f"loudnorm=I={target}:TP={tp}:LRA={lra}"
    try:
        proc = _run(
            [
                _ffmpeg(), "-hide_banner", "-nostats", "-i", str(src), "-vn",
                "-af", f"{base}:print_format=json", "-f", "null", "-",
            ],
            timeout=1800,
        )
        text = (proc.stderr or "") + (proc.stdout or "")
        match = re.search(r'\{[^{}]*"input_i"[^{}]*\}', text, re.S)
        if not match:
            return base
        d = json.loads(match.group(0))
        return (
            f"{base}:measured_I={d['input_i']}:measured_TP={d['input_tp']}:"
            f"measured_LRA={d['input_lra']}:measured_thresh={d['input_thresh']}:"
            f"offset={d['target_offset']}:linear=true"
        )
    except Exception:
        return base


def sanitize(name: str, maxlen: int = 120) -> str:
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "", name or "")
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name[:maxlen].strip() or "audio")


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(2, 1000):
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{stem} ({int(time.time())}){suffix}")


def _clean_artist(artist: str) -> str:
    artist = re.sub(r"\s*-\s*Topic$", "", artist or "", flags=re.I)
    artist = re.sub(r"\s*VEVO$", "", artist, flags=re.I)
    return artist.strip()


def meta_from_info(entry: dict) -> tuple[str, str, str]:
    artist = _clean_artist(str(entry.get("artist") or entry.get("creator") or entry.get("uploader") or ""))
    title = str(entry.get("track") or entry.get("title") or "audio").strip()
    album = str(entry.get("album") or "").strip()
    return artist, title, album


def meta_from_filename(path: Path) -> tuple[str, str, str]:
    stem = path.stem
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        return artist.strip(), title.strip(), ""
    return "", stem.strip(), ""


def find_cover(entry: dict) -> Optional[Path]:
    vid = str(entry.get("id") or "")
    if vid:
        for ext in IMAGE_EXTS:
            p = TEMP_DIR / f"{vid}{ext}"
            if p.exists():
                return p
    return None


def prepare_cover(cover: Optional[Path]) -> Optional[Path]:
    if not cover or not cover.exists():
        return None
    if cover.suffix.lower() == ".webp":
        jpg = cover.with_suffix(".jpg")
        try:
            _ffmpeg_run(["-y", "-i", str(cover), "-frames:v", "1", str(jpg)])
            return jpg
        except Exception:
            return cover
    return cover


def tag_wav(path: Path, artist: str, title: str, album: str, cover: Optional[Path], source_url: str = "") -> None:
    """Grava ID3 no WAV (título/artista/álbum/ano/capa)."""
    try:
        from mutagen.wave import WAVE
        from mutagen.id3 import TIT2, TPE1, TALB, TDRC, APIC, COMM
    except Exception:
        return

    audio = WAVE(str(path))
    try:
        audio.add_tags()
    except Exception:
        pass
    if audio.tags is None:
        return
    audio.tags.setall("TIT2", [TIT2(encoding=3, text=title or path.stem)])
    if artist:
        audio.tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
    if album:
        audio.tags.setall("TALB", [TALB(encoding=3, text=album)])
    audio.tags.setall("TDRC", [TDRC(encoding=3, text=str(datetime.now().year))])
    if source_url:
        audio.tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="source", text=source_url)])
    if cover and cover.exists():
        mime = "image/jpeg" if cover.suffix.lower() in (".jpg", ".jpeg") else "image/png"
        audio.tags.setall("APIC", [APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover.read_bytes())])
    audio.save()


def save_cover_sidecar(out_path: Path, cover: Optional[Path]) -> None:
    if cover and cover.exists():
        dest = out_path.with_suffix(".jpg")
        try:
            if cover.suffix.lower() in (".jpg", ".jpeg"):
                shutil.copyfile(cover, dest)
            else:
                _ffmpeg_run(["-y", "-i", str(cover), "-frames:v", "1", str(dest)])
        except Exception:
            pass


def convert(src: str | Path, cfg: dict, out_path: Optional[Path] = None, cb: ProgressCB = None) -> dict:
    """Converte qualquer áudio para WAV com as opções pedidas."""
    ensure_dirs()
    src = Path(src)
    info = probe(src)
    duration = float(info.get("duration") or 0)

    sr = int(cfg.get("sample_rate", 48000))
    bits = int(cfg.get("bit_depth", 24))
    channels = int(cfg.get("channels", 2))
    codec, osf = {
        16: ("pcm_s16le", "s16"),
        24: ("pcm_s24le", "s32"),
        32: ("pcm_f32le", "flt"),
    }[bits]

    if out_path is None:
        out_path = unique_path(WAV_DIR / f"{sanitize(src.stem)}.wav")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    filters: list[str] = []
    if cfg.get("trim"):
        filters.append(
            "silenceremove=start_periods=1:start_duration=0.25:start_threshold=-50dB:"
            "stop_periods=-1:stop_duration=0.25:stop_threshold=-50dB"
        )
    if cfg.get("normalize", True):
        if cb:
            cb(0, "analisando volume")
        filters.append(_loudnorm_filter(src))
    if _soxr_available():
        resample = f"aresample={sr}:resampler=soxr:precision=28:osf={osf}"
    else:
        resample = f"aresample={sr}:osf={osf}"
        if bits == 16:
            resample += ":dither_method=triangular_hp"
    filters.append(resample)

    part = out_path.with_name(out_path.stem + ".part.wav")
    _ffmpeg_run(
        [
            "-y", "-i", str(src), "-vn", "-map_metadata", "0",
            "-af", ",".join(filters), "-acodec", codec, "-ar", str(sr), "-ac", str(channels),
            str(part),
        ],
        duration,
        cb,
    )

    fade = float(cfg.get("fade") or 0)
    if fade > 0:
        d = float(probe(part).get("duration") or 0)
        f = min(fade, max(0.0, d / 4.0))
        faded = out_path.with_name(out_path.stem + ".fade.wav")
        _ffmpeg_run(
            [
                "-y", "-i", str(part),
                "-af", f"afade=t=in:st=0:d={f},afade=t=out:st={max(0.0, d - f)}:d={f}",
                "-acodec", codec, str(faded),
            ],
            d,
            cb,
        )
        part.unlink(missing_ok=True)
        part = faded

    os.replace(part, out_path)
    result = probe(out_path)
    result.update({
        "path": str(out_path),
        "name": out_path.name,
        "size": out_path.stat().st_size,
        "bit_depth": bits,
        "source": str(src),
    })
    return result


def _ydl_opts(playlist: bool, hook) -> dict:
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(TEMP_DIR / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": not playlist,
        "writethumbnail": True,
        "ignoreerrors": False,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 30,
        "overwrites": True,
        "progress_hooks": [hook],
        "postprocessors": [],
    }
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    return opts


def source_to_query(source: str) -> str:
    s = (source or "").strip()
    if re.match(r"^(https?://|www\.)", s, re.I) or s.startswith("ytsearch"):
        return s
    return f"ytsearch1:{s}"


def download(source: str, playlist: bool = False, cb: ProgressCB = None) -> list[tuple[Path, dict]]:
    """Baixa o melhor áudio e devolve [(arquivo, info_da_entrada)]."""
    ensure_dirs()
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("yt-dlp não instalado. Rode: pip install yt-dlp") from exc

    def hook(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total * 100.0) if total else 0.0
            if cb:
                cb(min(pct, 100.0), f"baixando {pct:.0f}%")
        elif d.get("status") == "finished" and cb:
            cb(100.0, "download concluído")

    if cb:
        cb(0.0, "conectando ao site")
    query = source_to_query(source)
    with yt_dlp.YoutubeDL(_ydl_opts(playlist, hook)) as ydl:
        info = ydl.extract_info(query, download=True)

    entries = info.get("entries") if isinstance(info, dict) and info.get("_type") == "playlist" else [info]
    results: list[tuple[Path, dict]] = []
    for entry in entries or []:
        if not entry:
            continue
        files: list[Path] = []
        for rd in entry.get("requested_downloads") or []:
            fp = rd.get("filepath")
            if fp and Path(fp).exists():
                files.append(Path(fp))
        if not files:
            fp = entry.get("filepath") or entry.get("_filename")
            if fp and Path(fp).exists():
                files.append(Path(fp))
        for f in files:
            results.append((f, entry))
    if not results:
        raise RuntimeError("Nenhum áudio foi baixado (link inválido ou bloqueado).")
    return results


def process_source(source: str, cfg: dict, cb: ProgressCB = None) -> list[dict]:
    """Processa um link ou arquivo local. Retorna a lista de WAVs gerados."""
    ensure_dirs()
    local = Path(source)
    if local.exists() and local.is_file():
        artist, title, album = meta_from_filename(local)
        out = unique_path(WAV_DIR / f"{sanitize(artist + ' - ' + title if artist else title)}.wav")
        res = convert(local, cfg, out, cb)
        tag_wav(out, artist, title, album, None, "")
        res.update({"artist": artist, "title": title, "album": album, "when": time.time()})
        return [res]

    downloaded = download(source, bool(cfg.get("playlist")), cb)
    results: list[dict] = []
    total = len(downloaded)
    for i, (file_path, entry) in enumerate(downloaded, 1):
        artist, title, album = meta_from_info(entry)
        label = f"[{i}/{total}] " if total > 1 else ""

        def convert_cb(pct: float, msg: str, _i=i) -> None:
            if cb:
                cb(pct, f"{label}{msg}")

        out = unique_path(WAV_DIR / f"{sanitize(artist + ' - ' + title if artist else title)}.wav")
        res = convert(file_path, cfg, out, convert_cb)
        cover = prepare_cover(find_cover(entry))
        tag_wav(out, artist, title, album, cover, str(entry.get("webpage_url") or source))
        save_cover_sidecar(out, cover)
        res.update({
            "artist": artist,
            "title": title,
            "album": album,
            "when": time.time(),
            "webpage_url": entry.get("webpage_url") or source,
        })
        results.append(res)
        vid = str(entry.get("id") or "")
        leftovers = [file_path, cover]
        if vid:
            leftovers += list(TEMP_DIR.glob(f"{vid}.*"))
        for p in leftovers:
            try:
                if p and Path(p).exists():
                    Path(p).unlink()
            except Exception:
                pass
    return results


def _print_cb(pct: float, msg: str) -> None:
    sys.stdout.write(f"\r  {msg:<32}")
    sys.stdout.flush()


def main(argv: Optional[list[str]] = None) -> int:
    global WAV_DIR
    parser = argparse.ArgumentParser(
        prog="baixar.py",
        description="Baixa música e converte para WAV (PCM) com tags e capa.",
    )
    parser.add_argument("fontes", nargs="+", help="Links, busca por nome ou arquivos locais")
    parser.add_argument("--bit-depth", type=int, choices=[16, 24, 32], default=24, help="16/24/32 float (padrão 24)")
    parser.add_argument("--sample-rate", type=int, choices=[44100, 48000, 96000], default=48000)
    parser.add_argument("--mono", action="store_true", help="Converte para mono")
    parser.add_argument("--no-normalize", action="store_true", help="Desliga a normalização EBU R128")
    parser.add_argument("--trim", action="store_true", help="Remove silêncio do início/fim")
    parser.add_argument("--fade", type=float, default=0.0, help="Fade in/out em segundos")
    parser.add_argument("--playlist", action="store_true", help="Baixa a playlist inteira")
    parser.add_argument("--out", default=str(WAV_DIR), help="Pasta de saída")
    args = parser.parse_args(argv)

    WAV_DIR = Path(args.out)
    WAV_DIR.mkdir(parents=True, exist_ok=True)

    cfg = {
        "bit_depth": args.bit_depth,
        "sample_rate": args.sample_rate,
        "channels": 1 if args.mono else 2,
        "normalize": not args.no_normalize,
        "trim": args.trim,
        "fade": args.fade,
        "playlist": args.playlist,
    }

    ok = 0
    for fonte in args.fontes:
        print(f"\n>> {fonte}")
        try:
            results = process_source(fonte, cfg, _print_cb)
            for r in results:
                ok += 1
                print(
                    f"\r  OK  {r['name']}  "
                    f"{r['duration']:.1f}s  {r['bit_depth']}bit/{r['sample_rate']}Hz  "
                    f"{r['size'] / 1_048_576:.1f} MB"
                )
        except Exception as exc:
            print(f"\r  ERRO: {exc}")
    print(f"\nConcluído: {ok} arquivo(s) em {WAV_DIR}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
