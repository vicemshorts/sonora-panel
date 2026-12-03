# -*- coding: utf-8 -*-
"""
Sonora - painel local para baixar e converter música em WAV.

Roda em http://127.0.0.1:8770
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

import baixar

BASE = Path(__file__).resolve().parent
WAV_DIR = BASE / "wav"
HIST_FILE = BASE / "historico.json"
PORT = 8770

app = Flask(__name__)

JOBS: list[dict] = []
JOBS_LOCK = threading.Lock()
Q: "queue.Queue[dict]" = queue.Queue()
OK_COUNT = 0
LIB_CACHE: dict[tuple, dict] = {}
HISTORICO: list[dict] = []


# --------------------------------------------------------------------------- #
# estado / histórico
# --------------------------------------------------------------------------- #
def load_history() -> None:
    global HISTORICO
    try:
        HISTORICO = json.loads(HIST_FILE.read_text(encoding="utf-8"))
        if not isinstance(HISTORICO, list):
            HISTORICO = []
    except Exception:
        HISTORICO = []


def save_history() -> None:
    try:
        HIST_FILE.write_text(
            json.dumps(HISTORICO[-300:], ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    except Exception:
        pass


def add_history(result: dict) -> None:
    HISTORICO.append({
        "name": result.get("name"),
        "title": result.get("title") or result.get("name"),
        "artist": result.get("artist") or "",
        "path": result.get("path"),
        "duration": result.get("duration") or 0,
        "bit_depth": result.get("bit_depth") or 0,
        "sample_rate": result.get("sample_rate") or 0,
        "when": result.get("when") or time.time(),
    })
    save_history()


# --------------------------------------------------------------------------- #
# fila
# --------------------------------------------------------------------------- #
def worker() -> None:
    while True:
        job = Q.get()
        try:
            process(job)
        finally:
            Q.task_done()


def process(job: dict) -> None:
    global OK_COUNT
    cfg = job.get("cfg") or {}
    local = Path(job["fonte"]).is_file()

    def cb(pct: float, msg: str) -> None:
        if msg.startswith(("baixando", "download")):
            job["status"] = "baixando"
            job["pct"] = round(max(0.0, min(100.0, pct)) * 0.6, 1)
        elif msg.startswith(("convertendo", "analisando")):
            job["status"] = "convertendo"
            if local:
                job["pct"] = round(max(0.0, min(100.0, pct)), 1)
            else:
                job["pct"] = round(60.0 + max(0.0, min(100.0, pct)) * 0.4, 1)
        else:
            job["pct"] = max(job.get("pct") or 0, 1.0)
        job["msg"] = msg

    try:
        job["status"] = "convertendo" if local else "baixando"
        job["msg"] = "analisando arquivo" if local else "iniciando"
        job["pct"] = 0.0
        results = baixar.process_source(job["fonte"], cfg, cb)
        if not results:
            raise RuntimeError("Nada foi gerado.")
        for res in results:
            add_history(res)
            OK_COUNT += 1
        job["resultado"] = results[-1]
        job["status"] = "ok"
        job["pct"] = 100.0
        job["msg"] = "concluído" if len(results) == 1 else f"concluído ({len(results)} arquivos)"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "erro"
        job["erro"] = str(exc)
        job["msg"] = "falhou"


def enqueue(fonte: str, cfg: dict) -> dict:
    job = {
        "id": uuid.uuid4().hex[:8],
        "fonte": fonte,
        "status": "fila",
        "pct": 0.0,
        "msg": "aguardando",
        "erro": None,
        "resultado": None,
        "cfg": cfg,
        "criado": time.time(),
    }
    with JOBS_LOCK:
        JOBS.append(job)
        if len(JOBS) > 120:
            del JOBS[: len(JOBS) - 120]
    Q.put(job)
    return job


# --------------------------------------------------------------------------- #
# biblioteca
# --------------------------------------------------------------------------- #
def _read_tags(path: Path) -> dict:
    try:
        from mutagen.wave import WAVE

        tags = WAVE(str(path)).tags or {}
        return {
            "title": str(tags.get("TIT2", "")),
            "artist": str(tags.get("TPE1", "")),
            "album": str(tags.get("TALB", "")),
        }
    except Exception:
        return {}


def _lib_item(path: Path) -> dict:
    st = path.stat()
    key = (path.name, st.st_mtime_ns, st.st_size)
    cached = LIB_CACHE.get(key)
    if cached:
        return cached

    info: dict = {}
    try:
        info = baixar.probe(path)
    except Exception:
        pass
    tags = _read_tags(path)
    item = {
        "name": path.name,
        "title": tags.get("title") or path.stem,
        "artist": tags.get("artist") or "",
        "album": tags.get("album") or "",
        "duration": float(info.get("duration") or 0),
        "size": st.st_size,
        "sample_rate": int(info.get("sample_rate") or 0),
        "channels": int(info.get("channels") or 0),
        "bit_depth": int(info.get("bits_per_sample") or 0),
        "mtime": st.st_mtime,
    }
    LIB_CACHE[key] = item
    return item


def scan_library() -> list[dict]:
    items: list[dict] = []
    if not WAV_DIR.exists():
        return items
    for p in WAV_DIR.glob("*.wav"):
        if p.name.endswith((".part.wav", ".fade.wav")):
            continue
        try:
            items.append(_lib_item(p))
        except Exception:
            continue
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def clean_temp() -> None:
    """Remove sobras de execuções antigas (mais de 24h)."""
    if not baixar.TEMP_DIR.exists():
        return
    cutoff = time.time() - 86400
    for p in baixar.TEMP_DIR.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# rotas
# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return HTML


@app.get("/api/status")
def api_status():
    with JOBS_LOCK:
        fila = [dict(j) for j in JOBS]
    trabalhando = any(j["status"] in ("baixando", "convertendo") for j in fila)
    return jsonify({
        "trabalhando": trabalhando,
        "fila": fila,
        "ok_count": OK_COUNT,
        "ffmpeg": bool(shutil.which("ffmpeg")),
    })


@app.post("/api/baixar")
def api_baixar():
    data = request.get_json(silent=True) or {}
    fontes = [str(s).strip() for s in (data.get("fontes") or []) if str(s).strip()]
    cfg = data.get("config") or {}
    if not fontes:
        return jsonify({"erro": "Nenhuma fonte informada."}), 400
    if len(fontes) > 50:
        return jsonify({"erro": "Máximo de 50 itens por vez."}), 400
    cfg = {
        "bit_depth": int(cfg.get("bit_depth", 24)),
        "sample_rate": int(cfg.get("sample_rate", 48000)),
        "channels": int(cfg.get("channels", 2)),
        "normalize": bool(cfg.get("normalize", True)),
        "trim": bool(cfg.get("trim", False)),
        "fade": float(cfg.get("fade", 0) or 0),
        "playlist": bool(cfg.get("playlist", False)),
    }
    ids = [enqueue(f, cfg)["id"] for f in fontes]
    return jsonify({"ok": True, "ids": ids})


@app.get("/api/biblioteca")
def api_biblioteca():
    return jsonify(scan_library())


@app.post("/api/apagar")
def api_apagar():
    data = request.get_json(silent=True) or {}
    name = str(data.get("arquivo") or "")
    if not name or Path(name).name != name or not name.lower().endswith(".wav"):
        return jsonify({"erro": "Nome inválido."}), 400
    p = WAV_DIR / name
    if not p.exists():
        return jsonify({"erro": "Arquivo não encontrado."}), 404
    try:
        p.unlink()
        side = p.with_suffix(".jpg")
        if side.exists():
            side.unlink()
    except Exception as exc:
        return jsonify({"erro": str(exc)}), 500
    return jsonify({"ok": True})


@app.post("/api/abrir-pasta")
def api_abrir_pasta():
    WAV_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(WAV_DIR))  # type: ignore[attr-defined]
    except Exception:
        subprocess.Popen(["explorer", str(WAV_DIR)])
    return jsonify({"ok": True})


@app.post("/api/fila/limpar")
def api_limpar_fila():
    with JOBS_LOCK:
        JOBS[:] = [j for j in JOBS if j["status"] in ("fila", "baixando", "convertendo")]
    return jsonify({"ok": True})


@app.post("/api/sair")
def api_sair():
    def _exit() -> None:
        time.sleep(0.3)
        os._exit(0)

    threading.Thread(target=_exit, daemon=True).start()
    return jsonify({"ok": True})


@app.get("/audio/<path:name>")
def audio(name: str):
    return send_from_directory(WAV_DIR, name, conditional=True)


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sonora - Baixar música em WAV</title>
<style>
  :root{
    --bg:#070a12; --card:rgba(255,255,255,.035); --line:rgba(255,255,255,.09);
    --txt:#e9edf7; --mut:#8d96ad; --a:#6ee7ff; --b:#a78bfa; --ok:#34d399; --err:#fb7185;
  }
  *{box-sizing:border-box}
  html,body{margin:0;padding:0}
  body{
    font-family:"Segoe UI",system-ui,-apple-system,Roboto,Arial,sans-serif;
    background:
      radial-gradient(900px 500px at 12% -10%, rgba(110,231,255,.13), transparent 60%),
      radial-gradient(800px 500px at 92% 0%, rgba(167,139,250,.14), transparent 60%),
      var(--bg);
    color:var(--txt); min-height:100vh; padding:26px 18px 60px;
  }
  .wrap{max-width:1180px;margin:0 auto}
  header.top{display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;
    background:linear-gradient(180deg,rgba(255,255,255,.055),rgba(255,255,255,.02));
    border:1px solid var(--line);border-radius:20px;padding:18px 22px;margin-bottom:18px}
  .brand{display:flex;align-items:center;gap:14px}
  .logo{width:46px;height:46px;border-radius:14px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--a),var(--b));color:#07101c;box-shadow:0 10px 30px rgba(110,231,255,.18)}
  .logo svg{width:24px;height:24px}
  h1{font-size:22px;margin:0;letter-spacing:.2px}
  .brand p{margin:2px 0 0;color:var(--mut);font-size:13px}
  .top-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .pill{font-size:12px;color:var(--mut);border:1px solid var(--line);padding:7px 12px;border-radius:999px;background:rgba(255,255,255,.03)}
  .pill.on{color:#07101c;background:linear-gradient(135deg,var(--a),var(--b));border-color:transparent;font-weight:600}
  .card{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:22px;margin-bottom:16px}
  .chead{display:flex;align-items:center;gap:10px;margin-bottom:16px}
  .num{width:26px;height:26px;border-radius:8px;display:grid;place-items:center;font-size:13px;font-weight:700;
    color:#07101c;background:linear-gradient(135deg,var(--a),var(--b))}
  h2{font-size:16px;margin:0;letter-spacing:.2px}
  .count{margin-left:auto;color:var(--mut);font-size:12px}
  label{font-size:12px;color:var(--mut);text-transform:uppercase;letter-spacing:.08em}
  textarea,input,select{width:100%;background:#0a0f1b;border:1px solid var(--line);color:var(--txt);
    border-radius:12px;padding:11px 13px;font-size:14px;outline:none;font-family:inherit}
  textarea{resize:vertical;min-height:96px;line-height:1.5}
  textarea:focus,input:focus,select:focus{border-color:rgba(110,231,255,.5);box-shadow:0 0 0 3px rgba(110,231,255,.08)}
  .grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
  .f{display:flex;flex-direction:column;gap:6px}
  .row{display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-top:14px}
  .row.end{justify-content:flex-end}
  .check{display:flex;align-items:center;gap:8px;text-transform:none;letter-spacing:0;font-size:13px;color:var(--txt)}
  .check input{width:16px;height:16px;accent-color:#6ee7ff}
  .hint{color:var(--mut);font-size:12px}
  button{font-family:inherit;font-size:13px;border-radius:11px;padding:10px 16px;cursor:pointer;
    border:1px solid var(--line);background:rgba(255,255,255,.04);color:var(--txt);transition:.15s}
  button:hover{background:rgba(255,255,255,.09)}
  button.primary{background:linear-gradient(135deg,var(--a),var(--b));color:#07101c;border:none;font-weight:700;
    padding:12px 22px;box-shadow:0 10px 26px rgba(110,231,255,.16)}
  button.primary:hover{filter:brightness(1.06)}
  button.ghost{background:transparent}
  button:disabled{opacity:.5;cursor:not-allowed}
  .fila{display:flex;flex-direction:column;gap:10px}
  .job{border:1px solid var(--line);border-radius:14px;padding:12px 14px;background:rgba(255,255,255,.02)}
  .job.ok{border-color:rgba(52,211,153,.35)}
  .job.err{border-color:rgba(251,113,133,.45)}
  .job-top{display:flex;justify-content:space-between;gap:12px;font-size:13px}
  .job-name{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .job-st{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.08em}
  .job.ok .job-st{color:var(--ok)}
  .job.err .job-st{color:var(--err)}
  .bar{height:7px;border-radius:999px;background:rgba(255,255,255,.07);margin:9px 0 6px;overflow:hidden}
  .bar i{display:block;height:100%;width:0;border-radius:999px;background:linear-gradient(90deg,var(--a),var(--b));transition:width .25s}
  .job-msg{font-size:12px;color:var(--mut);min-height:15px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .empty{color:var(--mut);font-size:13px;padding:18px;text-align:center;border:1px dashed var(--line);border-radius:14px}
  .bib{display:flex;flex-direction:column;gap:8px;margin-top:12px}
  .tr{display:flex;align-items:center;gap:14px;padding:10px 12px;border:1px solid transparent;border-radius:13px}
  .tr:hover{background:rgba(255,255,255,.035);border-color:var(--line)}
  .play{width:38px;height:38px;border-radius:50%;padding:0;display:grid;place-items:center;font-size:13px;
    background:linear-gradient(135deg,rgba(110,231,255,.18),rgba(167,139,250,.18));border:1px solid var(--line)}
  .meta{min-width:0;flex:1}
  .meta .t{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .meta .s{font-size:12px;color:var(--mut);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .acts{display:flex;gap:8px}
  .toast{position:fixed;left:50%;bottom:24px;transform:translate(-50%,20px);opacity:0;pointer-events:none;
    background:#111827;border:1px solid var(--line);color:var(--txt);padding:11px 18px;border-radius:12px;font-size:13px;
    transition:.25s;z-index:50}
  .toast.on{opacity:1;transform:translate(-50%,0)}
  .toast.erro{border-color:rgba(251,113,133,.5)}
  .foot{color:var(--mut);font-size:12px;text-align:center;margin-top:6px}
  .foot code{background:rgba(255,255,255,.06);padding:2px 7px;border-radius:6px;color:#cdd5e6}
  @media (max-width:820px){ .grid{grid-template-columns:1fr 1fr} }
  @media (max-width:520px){ .grid{grid-template-columns:1fr} }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></div>
      <div>
        <h1>Sonora</h1>
        <p>Baixe e converta música para WAV com qualidade de estúdio.</p>
      </div>
    </div>
    <div class="top-actions">
      <span id="status" class="pill">parado</span>
      <button class="ghost" onclick="abrirPasta()">Pasta</button>
      <button class="ghost" onclick="carregarBiblioteca()">Atualizar</button>
      <button class="ghost" onclick="sair()">Sair</button>
    </div>
  </header>

  <section class="card">
    <div class="chead"><span class="num">1</span><h2>Fonte</h2><span class="count">um por linha</span></div>
    <label for="fontes">Links ou nomes</label>
    <textarea id="fontes" placeholder="https://www.youtube.com/watch?v=...&#10;https://soundcloud.com/...&#10;C:\Musicas\faixa.flac&#10;nome da música para buscar"></textarea>
    <div class="row">
      <label class="check"><input type="checkbox" id="playlist"> Baixar playlist inteira</label>
      <span class="hint">YouTube, SoundCloud, Bandcamp, arquivo local ou busca por nome.</span>
    </div>
  </section>

  <section class="card">
    <div class="chead"><span class="num">2</span><h2>Qualidade WAV</h2></div>
    <div class="grid">
      <div class="f"><label>Profundidade</label>
        <select id="bit">
          <option value="24" selected>24-bit PCM</option>
          <option value="16">16-bit PCM</option>
          <option value="32">32-bit float</option>
        </select>
      </div>
      <div class="f"><label>Taxa de amostragem</label>
        <select id="sr">
          <option value="48000" selected>48 kHz</option>
          <option value="44100">44.1 kHz</option>
          <option value="96000">96 kHz</option>
        </select>
      </div>
      <div class="f"><label>Canais</label>
        <select id="ch">
          <option value="2" selected>Estéreo</option>
          <option value="1">Mono</option>
        </select>
      </div>
      <div class="f"><label>Fade in/out (s)</label>
        <input id="fade" type="number" min="0" max="30" step="0.5" value="0">
      </div>
    </div>
    <div class="row">
      <label class="check"><input type="checkbox" id="norm" checked> Normalizar volume (EBU R128, -14 LUFS)</label>
      <label class="check"><input type="checkbox" id="trim"> Remover silêncio</label>
    </div>
    <div class="row end">
      <button class="primary" id="btnBaixar" onclick="baixar()">Baixar e converter</button>
    </div>
  </section>

  <section class="card">
    <div class="chead"><span class="num">3</span><h2>Fila</h2><span id="filaInfo" class="count" style="margin-left:4px"></span>
      <button class="ghost" style="margin-left:auto" onclick="limparFila()">limpar concluídos</button>
    </div>
    <div id="fila" class="fila"><div class="empty">Nada na fila.</div></div>
  </section>

  <section class="card">
    <div class="chead"><span class="num">4</span><h2>Biblioteca</h2><span id="bibInfo" class="count"></span></div>
    <input id="busca" placeholder="Filtrar por título, artista ou arquivo..." oninput="renderBiblioteca()">
    <div id="bib" class="bib"></div>
  </section>
  <footer class="foot">Arquivos salvos em <code>wav/</code> &middot; WAV PCM com tags ID3 e capa embutida</footer>
</div>
<audio id="player"></audio>
<div id="toast" class="toast"></div>

<script>
const $ = (id) => document.getElementById(id);
let BIB = [];
let LAST_OK = -1;
let AUDIO = new Audio();
let PLAYING = null;

function esc(s){ return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmtDur(s){ if(!s) return '--:--'; s=Math.round(s); const m=Math.floor(s/60), r=s%60; return m+':'+String(r).padStart(2,'0'); }
function fmtSize(b){ if(!b) return '0 MB'; return (b/1048576).toFixed(1)+' MB'; }

function cfg(){
  return {
    bit_depth: +$('bit').value,
    sample_rate: +$('sr').value,
    channels: +$('ch').value,
    fade: +($('fade').value || 0),
    normalize: $('norm').checked,
    trim: $('trim').checked,
    playlist: $('playlist').checked
  };
}

async function baixar(){
  const linhas = $('fontes').value.split(/\n+/).map(s=>s.trim()).filter(Boolean);
  if(!linhas.length){ toast('Cole pelo menos um link ou nome.', 'erro'); return; }
  const btn = $('btnBaixar'); btn.disabled = true;
  try{
    const r = await fetch('/api/baixar', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({fontes: linhas, config: cfg()})});
    const j = await r.json();
    if(!r.ok){ toast(j.erro || 'Falha ao enfileirar.', 'erro'); return; }
    $('fontes').value = '';
    toast(linhas.length + (linhas.length === 1 ? ' item na fila' : ' itens na fila'));
    poll();
  }catch(e){ toast('Erro de conexão com o painel.', 'erro'); }
  finally{ btn.disabled = false; }
}

function renderFila(jobs){
  const el = $('fila');
  if(!jobs.length){ el.innerHTML = '<div class="empty">Nada na fila.</div>'; return; }
  el.innerHTML = jobs.map(j=>{
    const pct = Math.max(0, Math.min(100, j.pct || 0));
    const cls = j.status === 'erro' ? 'err' : (j.status === 'ok' ? 'ok' : '');
    const label = (j.resultado && j.resultado.name) ? j.resultado.name : j.fonte;
    return '<div class="job ' + cls + '">' +
      '<div class="job-top"><span class="job-name">' + esc(label) + '</span><span class="job-st">' + esc(j.status) + '</span></div>' +
      '<div class="bar"><i style="width:' + pct + '%"></i></div>' +
      '<div class="job-msg">' + esc(j.erro || j.msg || '') + '</div>' +
    '</div>';
  }).join('');
}

async function poll(){
  try{
    const r = await fetch('/api/status');
    const j = await r.json();
    $('status').textContent = j.trabalhando ? 'trabalhando' : 'parado';
    $('status').className = 'pill' + (j.trabalhando ? ' on' : '');
    renderFila(j.fila || []);
    const total = (j.fila || []).length;
    const ok = (j.fila || []).filter(x=>x.status === 'ok').length;
    $('filaInfo').textContent = total ? ok + '/' + total + (total === 1 ? ' concluído' : ' concluídos') : '';
    if(j.ok_count !== LAST_OK){ LAST_OK = j.ok_count; carregarBiblioteca(); }
  }catch(e){}
}
setInterval(poll, 1000);

async function carregarBiblioteca(){
  try{
    const r = await fetch('/api/biblioteca');
    BIB = await r.json();
    $('bibInfo').textContent = BIB.length + (BIB.length === 1 ? ' arquivo' : ' arquivos');
    renderBiblioteca();
  }catch(e){}
}

function renderBiblioteca(){
  const q = ($('busca').value || '').toLowerCase();
  const list = BIB.filter(x => !q || ((x.title||'') + ' ' + (x.artist||'') + ' ' + x.name).toLowerCase().includes(q));
  const el = $('bib');
  if(!list.length){ el.innerHTML = '<div class="empty">Nenhum WAV ainda. Baixe algo na seção 1.</div>'; return; }
  el.innerHTML = list.map(x=>{
    const bit = x.bit_depth ? x.bit_depth + 'bit' : '?';
    const khz = x.sample_rate ? Math.round(x.sample_rate/1000) + 'kHz' : '?';
    return '<div class="tr">' +
      '<button class="play" data-act="play" data-name="' + esc(x.name) + '" title="Ouvir">▶</button>' +
      '<div class="meta"><div class="t">' + esc(x.title) + '</div>' +
        '<div class="s">' + esc(x.artist || '—') + ' · ' + fmtDur(x.duration) + ' · ' + bit + '/' + khz + ' · ' + fmtSize(x.size) + '</div></div>' +
      '<div class="acts"><button class="ghost" data-act="del" data-name="' + esc(x.name) + '">apagar</button></div>' +
    '</div>';
  }).join('');
}

$('bib').addEventListener('click', (ev)=>{
  const b = ev.target.closest('button[data-act]');
  if(!b) return;
  const name = b.dataset.name;
  if(b.dataset.act === 'play') tocar(name, b);
  if(b.dataset.act === 'del') apagar(name);
});

function tocar(name, btn){
  if(PLAYING === name){
    if(AUDIO.paused){ AUDIO.play(); btn.textContent = '⏸'; }
    else { AUDIO.pause(); btn.textContent = '▶'; }
    return;
  }
  PLAYING = name;
  AUDIO.src = '/audio/' + encodeURIComponent(name);
  AUDIO.play();
  btn.textContent = '⏸';
  AUDIO.onended = ()=>{ btn.textContent = '▶'; };
}

async function apagar(name){
  if(!confirm('Apagar "' + name + '"?')) return;
  await fetch('/api/apagar', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({arquivo: name})});
  carregarBiblioteca();
}

async function abrirPasta(){ await fetch('/api/abrir-pasta', {method:'POST'}); }
async function limparFila(){ await fetch('/api/fila/limpar', {method:'POST'}); poll(); }
async function sair(){ if(confirm('Encerrar o painel?')){ await fetch('/api/sair', {method:'POST'}); } }

function toast(msg, tipo){
  const t = $('toast');
  t.textContent = msg;
  t.className = 'toast on ' + (tipo || '');
  setTimeout(()=>{ t.className = 'toast'; }, 3000);
}

carregarBiblioteca();
poll();
</script>
</body>
</html>
"""


def main() -> None:
    global PORT
    parser = argparse.ArgumentParser(description="Sonora - painel local para baixar música em WAV")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    PORT = args.port
    baixar.ensure_dirs()
    load_history()
    clean_temp()
    threading.Thread(target=worker, daemon=True).start()

    url = f"http://127.0.0.1:{PORT}"
    print(f"\n  Sonora rodando em {url}")
    print("  Ctrl+C para parar\n")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
