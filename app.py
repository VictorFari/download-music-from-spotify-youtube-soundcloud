import html as htmllib
import json
import logging
import os
import re
import shutil
import subprocess
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, jsonify, request
from yt_dlp.utils import sanitize_filename

try:
    import imageio_ffmpeg  # opcional: traz um ffmpeg embutido (útil no Windows)
except ImportError:
    imageio_ffmpeg = None

# Pasta padrão: <sua pasta de usuário>/Music/Downloads/NA
#   Windows: C:\Users\victo\Music\Music\Downloads\NA   |   Linux: /home/<você>/Music/Downloads/NA
# Para usar outra pasta, defina a variável de ambiente BAIXADOR_DIR.
DOWNLOAD_DIR = os.environ.get(
    "BAIXADOR_DIR", os.path.join(os.path.expanduser("~"), "Music", "Downloads", "NA")
)
PLAYLIST_SUBFOLDER = True   # playlists/álbuns vão para uma subpasta com o nome da playlist
MAX_PARALLEL = 3            # downloads simultâneos
MAX_TRACKS = 500

# Formato do áudio salvo: "wav" (PCM sem perdas, ideal para Rekordbox/Serato) ou "mp3".
# Dá para trocar sem editar o código: defina a variável de ambiente BAIXADOR_FORMATO.
AUDIO_FORMAT = os.environ.get("BAIXADOR_FORMATO", "wav").lower()
if AUDIO_FORMAT not in ("wav", "mp3"):
    AUDIO_FORMAT = "wav"
MP3_QUALITY = "320"         # só é usado quando AUDIO_FORMAT == "mp3"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

logging.basicConfig(
    filename=os.path.join(os.path.dirname(os.path.abspath(__file__)), "baixador.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)
logging.getLogger("werkzeug").setLevel(logging.WARNING)  # não registrar cada consulta de progresso


def find_ffmpeg_dir():
    """Usa o ffmpeg do sistema se existir; senão, o embutido do imageio-ffmpeg (nada para instalar)."""
    if shutil.which("ffmpeg") or imageio_ffmpeg is None:
        return None
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        bindir = os.path.join(os.path.expanduser("~"), ".baixador", "bin")
        os.makedirs(bindir, exist_ok=True)
        dest = os.path.join(bindir, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not os.path.exists(dest) or os.path.getsize(dest) != os.path.getsize(exe):
            shutil.copy2(exe, dest)
        return bindir
    except Exception:
        logging.exception("Não consegui preparar o ffmpeg embutido")
        return None


FFMPEG_DIR = find_ffmpeg_dir()


def ffmpeg_exe():
    """Caminho do ffmpeg em uso (embutido do imageio ou do sistema)."""
    if FFMPEG_DIR:
        return os.path.join(FFMPEG_DIR, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return shutil.which("ffmpeg")


def embed_cover_wav(audio_path, thumb_path, title, artist):
    """Embutir capa (e título/artista) num bloco ID3 dentro do WAV.

    O yt-dlp não sabe colocar capa em WAV, então usamos o mutagen.
    A capa é convertida para JPEG, formato aceito por mais players/DJ software.
    """
    try:
        from mutagen.id3 import APIC, TIT2, TPE1
        from mutagen.wave import WAVE
    except ImportError:
        logging.warning("mutagen não instalado: capa não sera embutida no WAV")
        return False

    cover = thumb_path
    if not cover.lower().endswith((".jpg", ".jpeg")):
        exe = ffmpeg_exe()
        if not exe:
            logging.warning("ffmpeg nao encontrado: nao consegui converter a capa")
            return False
        jpg = os.path.splitext(thumb_path)[0] + ".cover.jpg"
        r = subprocess.run(
            [exe, "-y", "-loglevel", "error", "-i", thumb_path, "-q:v", "2", jpg],
            capture_output=True,
        )
        if r.returncode != 0 or not os.path.exists(jpg):
            logging.warning("falha ao converter a capa: %s",
                            r.stderr.decode("utf-8", "replace")[-300:])
            return False
        cover = jpg

    with open(cover, "rb") as f:
        data = f.read()
    mime = "image/jpeg" if cover.lower().endswith((".jpg", ".jpeg")) else "image/png"

    audio = WAVE(audio_path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
    if title:
        audio.tags.add(TIT2(encoding=3, text=title))
    if artist:
        audio.tags.add(TPE1(encoding=3, text=artist))
    audio.save()

    if cover != thumb_path:
        try:
            os.remove(cover)
        except OSError:
            pass
    return True


logging.info("Pasta de destino: %s | formato: %s | ffmpeg: %s",
             DOWNLOAD_DIR, AUDIO_FORMAT.upper(), FFMPEG_DIR or "do sistema")


class YDLLogger:
    """Manda as mensagens do yt-dlp para o arquivo baixador.log (nada é escrito no terminal)."""

    def debug(self, msg):
        pass

    def info(self, msg):
        logging.info(ANSI_RE.sub("", str(msg)))

    def warning(self, msg):
        logging.warning(ANSI_RE.sub("", str(msg)))

    def error(self, msg):
        logging.error(ANSI_RE.sub("", str(msg)))


app = Flask(__name__)
pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
jobs = {}

ALLOWED_HOSTS = ("youtube.com", "youtu.be", "soundcloud.com")
SPOTIFY_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?|spotify:)(playlist|album|track)[/:]([A-Za-z0-9]{22})"
)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# --------------------------------------------------------------------------- utilidades

def host_ok(url):
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and any(
        host == d or host.endswith("." + d) for d in ALLOWED_HOSTS
    )


def clean(s):
    return re.sub(r"\s+", " ", (s or "").replace(" ", " ")).strip()


def entry_url(e):
    u = e.get("webpage_url") or e.get("url") or ""
    if u.startswith("http"):
        return u
    if e.get("id"):
        return f"https://www.youtube.com/watch?v={e['id']}"
    return None


def entry_thumb(e, url):
    if url and "youtube.com" in url and e.get("id"):
        return f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg"
    if e.get("thumbnail"):
        return e["thumbnail"]
    thumbs = e.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs else None


def entry_to_track(e):
    url = entry_url(e)
    return {
        "title": clean(e.get("title") or e.get("id") or ""),
        "artist": "",
        "channel": clean(e.get("uploader") or e.get("channel") or ""),
        "duration": e.get("duration"),
        "thumbnail": entry_thumb(e, url),
        "url": url,
    }


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


# --------------------------------------------------------------------------- Spotify

def spotify_track(title, artist, duration):
    d = float(duration or 0)
    if d >= 10000:  # veio em milissegundos
        d /= 1000
    return {
        "title": clean(title),
        "artist": clean(artist),
        "channel": "",
        "duration": round(d) if d else None,
        "thumbnail": None,
        "url": None,  # será procurada no YouTube na hora de baixar
    }


def fetch_spotify(kind, sid):
    """Lê as faixas pela página pública de embed do Spotify (sem login; até ~100 faixas)."""
    page = http_get(f"https://open.spotify.com/embed/{kind}/{sid}")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("Não consegui ler a página do Spotify. O link é público?")
    data = json.loads(m.group(1))

    name, tracks = "Spotify", []
    ent = next((d for d in walk(data) if isinstance(d.get("trackList"), list)), None)
    if ent:
        name = clean(ent.get("name") or ent.get("title") or name)
        for t in ent["trackList"]:
            if isinstance(t, dict) and t.get("title"):
                tracks.append(spotify_track(t["title"], t.get("subtitle"), t.get("duration")))
    else:
        ent = next(
            (d for d in walk(data)
             if isinstance(d.get("artists"), list) and (d.get("name") or d.get("title"))),
            None,
        )
        if ent:
            title = ent.get("name") or ent.get("title")
            artist = ", ".join(a.get("name", "") for a in ent["artists"] if isinstance(a, dict))
            tracks.append(spotify_track(title, artist, ent.get("duration")))
            name = clean(title)
    if not tracks:
        raise RuntimeError("Nenhuma faixa encontrada nesse link do Spotify.")
    return name, tracks


# --------------------------------------------------------------------------- busca / resolução

@app.get("/api/search")
def search():
    q = request.args.get("q", "").strip()
    source = request.args.get("source", "youtube")
    if not q:
        return jsonify([])
    prefix = "scsearch10" if source == "soundcloud" else "ytsearch10"
    opts = {"quiet": True, "extract_flat": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"{prefix}:{q}", download=False)
    except Exception as e:
        return jsonify({"error": ANSI_RE.sub("", str(e))[:300]}), 500
    out = [entry_to_track(e) for e in (info.get("entries") or []) if e]
    return jsonify([t for t in out if t["url"]])


@app.post("/api/resolve")
def resolve():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    try:
        m = SPOTIFY_RE.search(url)
        if m:
            kind, sid = m.groups()
            name, tracks = fetch_spotify(kind, sid)
            note = None
            if len(tracks) >= 100:
                note = "o Spotify libera só as primeiras 100 faixas por esse método"
            return jsonify({
                "title": name, "source": "Spotify", "tracks": tracks[:MAX_TRACKS],
                "subfolder": name if PLAYLIST_SUBFOLDER and len(tracks) > 1 else "",
                "note": note,
            })

        if not host_ok(url):
            return jsonify({"error": "Link não suportado. Use Spotify, SoundCloud ou YouTube."}), 400

        opts = {"quiet": True, "extract_flat": "in_playlist", "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        entries = [e for e in (info.get("entries") or []) if e]
        if entries:
            tracks = [t for t in map(entry_to_track, entries[:MAX_TRACKS]) if t["url"]]
            name = clean(info.get("title") or "Playlist")
            return jsonify({
                "title": name, "source": "Playlist", "tracks": tracks,
                "subfolder": name if PLAYLIST_SUBFOLDER and len(tracks) > 1 else "",
                "note": None,
            })
        t = entry_to_track(info)
        t["url"] = t["url"] or url
        return jsonify({"title": t["title"], "source": "Faixa", "tracks": [t],
                        "subfolder": "", "note": None})
    except Exception as e:
        return jsonify({"error": ANSI_RE.sub("", str(e))[:300]}), 500


# --------------------------------------------------------------------------- download

def pick_match(query, want_duration):
    """Procura a faixa no YouTube; prefere o resultado com duração mais próxima da original."""
    opts = {"quiet": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch6:{query}", download=False)
    cands = [e for e in (info.get("entries") or []) if e and entry_url(e)]
    if not cands:
        return None, None
    best, note = cands[0], None
    if want_duration:
        with_dur = [e for e in cands if e.get("duration")]
        if with_dur:
            best = min(with_dur, key=lambda e: abs(e["duration"] - want_duration))
            if abs(best["duration"] - want_duration) > 15:
                note = "duração diferente do original, confira"
    return entry_url(best), note


def run_item(job, idx, spec):
    st = job["items"][idx]
    try:
        title, artist = spec["title"], spec["artist"]
        base = sanitize_filename(f"{artist} - {title}" if artist else title)[:150].strip()

        sub = sanitize_filename(spec["subfolder"])[:100].strip(" .") if spec["subfolder"] else ""
        folder = os.path.join(DOWNLOAD_DIR, sub) if sub else DOWNLOAD_DIR
        os.makedirs(folder, exist_ok=True)

        if base and os.path.exists(os.path.join(folder, base + "." + AUDIO_FORMAT)):
            st["percent"], st["status"] = 100, "exists"
            return

        url = spec["url"]
        if not url:
            st["status"] = "searching"
            url, note = pick_match(f"{artist} {title} audio".strip(), spec["duration"])
            if note:
                st["note"] = note
            if not url:
                raise RuntimeError("não achei essa música no YouTube")

        def hook(d):
            if d["status"] == "downloading":
                st["status"] = "downloading"
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if total:
                    st["percent"] = round(d["downloaded_bytes"] / total * 100)
            elif d["status"] == "finished":
                st["percent"], st["status"] = 100, "converting"

        name = base.replace("%", "%%") if base else "%(title)s"
        extract = {"key": "FFmpegExtractAudio", "preferredcodec": AUDIO_FORMAT}
        if AUDIO_FORMAT == "mp3":
            extract["preferredquality"] = MP3_QUALITY
        pps = [extract]
        if AUDIO_FORMAT == "mp3":
            pps.append({"key": "EmbedThumbnail"})  # MP3: o próprio yt-dlp embute a capa
        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(folder.replace("%", "%%"), name + ".%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "noprogress": True,
            "logger": YDLLogger(),
            "progress_hooks": [hook],
            "writethumbnail": True,   # baixa a capa (usada abaixo / pelo EmbedThumbnail)
            "postprocessors": pps,
        }
        if FFMPEG_DIR:
            opts["ffmpeg_location"] = FFMPEG_DIR
        if artist and title:  # grava as tags ID3 (útil no Rekordbox/Serato)
            opts["postprocessor_args"] = {
                "extractaudio": ["-metadata", f"artist={artist}", "-metadata", f"title={title}"]
            }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if AUDIO_FORMAT == "wav":  # WAV: o yt-dlp não embute capa, então fazemos na mão
            info = info if isinstance(info, dict) else {}
            final = info.get("filepath")
            if not final or not os.path.exists(final):
                final = os.path.join(folder, (base or info.get("title") or "audio") + ".wav")
            thumb = next((t.get("filepath") for t in (info.get("thumbnails") or [])
                          if t.get("filepath") and os.path.exists(t["filepath"])), None)
            if not thumb:
                root = os.path.splitext(final)[0]
                thumb = next((root + ext for ext in (".jpg", ".jpeg", ".png", ".webp")
                              if os.path.exists(root + ext)), None)
            if thumb and os.path.exists(final):
                try:
                    if embed_cover_wav(final, thumb, title, artist):
                        os.remove(thumb)
                except Exception:
                    logging.exception("Falha ao embutir a capa em %s", final)
        st["status"] = "done"
    except Exception as e:
        logging.error("Falha ao baixar %r", spec, exc_info=True)
        st["status"] = "error"
        st["error"] = f"{type(e).__name__}: {ANSI_RE.sub('', str(e))}"[:200]


@app.post("/api/download")
def download():
    specs = (request.get_json(silent=True) or {}).get("items")
    if not isinstance(specs, list) or not specs or len(specs) > MAX_TRACKS:
        return jsonify({"error": "nada para baixar"}), 400
    clean_specs = []
    for s in specs:
        if not isinstance(s, dict):
            return jsonify({"error": "item inválido"}), 400
        url = s.get("url") or None
        if url and not host_ok(url):
            return jsonify({"error": "link não suportado"}), 400
        title = clean(str(s.get("title") or ""))
        if not url and not title:
            return jsonify({"error": "item sem título"}), 400
        dur = s.get("duration")
        clean_specs.append({
            "url": url,
            "title": title,
            "artist": clean(str(s.get("artist") or "")),
            "duration": dur if isinstance(dur, (int, float)) else None,
            "subfolder": clean(str(s.get("subfolder") or "")),
        })

    job_id = uuid.uuid4().hex
    job = {"items": [{"status": "queued", "percent": 0, "error": "", "note": ""} for _ in clean_specs]}
    jobs[job_id] = job
    for i, spec in enumerate(clean_specs):
        pool.submit(run_item, job, i, spec)
    return jsonify({"job": job_id})


@app.get("/api/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "job não encontrado"}), 404
    finished = all(i["status"] in ("done", "exists", "error") for i in job["items"])
    return jsonify({"items": job["items"], "finished": finished})


# --------------------------------------------------------------------------- interface

HTML = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Baixar Músicas</title>
<style>
  :root { --bg:#0f1115; --card:#181b22; --text:#e8eaf0; --muted:#8b92a5; --accent:#ff4d5a; --ok:#4ade80; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font-family: system-ui, sans-serif; }
  main { max-width: 800px; margin: 0 auto; padding: 32px 16px; }
  h1 { font-size: 1.5rem; margin: 0 0 4px; }
  .sub { color: var(--muted); font-size: .85rem; margin-bottom: 20px; word-break: break-all; }
  form { display:flex; gap:8px; margin-bottom: 20px; }
  input, select { padding:12px 14px; border-radius:10px; border:1px solid #2a2f3a; background:var(--card); color:var(--text); font-size:1rem; }
  input { flex:1; min-width:0; }
  button { padding:10px 16px; border:0; border-radius:10px; background:var(--accent); color:#fff; font-weight:600; cursor:pointer; white-space:nowrap; }
  button:disabled { opacity:.5; cursor:default; }
  .head { display:flex; gap:12px; align-items:center; justify-content:space-between; margin-bottom:12px; }
  .head .meta { margin-top:2px; }
  .item { display:flex; gap:12px; align-items:center; background:var(--card); border-radius:12px; padding:10px; margin-bottom:10px; }
  .item img, .ph { width:96px; height:54px; object-fit:cover; border-radius:8px; flex-shrink:0; }
  .ph { background:#232734; display:flex; align-items:center; justify-content:center; color:var(--muted); font-size:1.4rem; }
  .info { flex:1; min-width:0; }
  .title { font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .meta { color:var(--muted); font-size:.8rem; margin-top:2px; }
  .state { font-size:.8rem; margin-top:4px; min-height:1em; color:var(--muted); }
  .state.ok { color:var(--ok); }
  .state.err { color:#ff8a93; }
  .bar { height:4px; background:#2a2f3a; border-radius:2px; margin-top:6px; overflow:hidden; display:none; }
  .bar > div { height:100%; width:0; background:var(--accent); transition: width .2s; }
  .msg { color:var(--muted); padding:20px 0; text-align:center; }
  .err { color:#ff8a93; }
  @media (max-width: 560px) { form { flex-wrap:wrap; } .item img, .ph { width:64px; height:36px; } }
</style>
</head>
<body>
<main>
  <h1>Baixar Músicas</h1>
  <div class="sub">Salva em __FORMAT__ (com capa) em: __FOLDER__</div>
  <form id="f">
    <input id="q" placeholder="Nome da música, ou cole um link (Spotify, SoundCloud, YouTube)" autofocus>
    <select id="source" title="Onde buscar">
      <option value="youtube">YouTube</option>
      <option value="soundcloud">SoundCloud</option>
    </select>
    <button>Buscar</button>
  </form>
  <div id="results"></div>
</main>
<script>
const $ = s => document.querySelector(s);
const results = $("#results");
const LABEL = {queued:"Na fila...", searching:"Procurando a faixa no YouTube...", downloading:"Baixando",
               converting:"Convertendo...", done:"Baixado ✓", exists:"Já existia ✓", error:"Erro"};
let tracks = [];
let subfolder = "";
let gen = 0;   // identifica a lista atual (evita atualizar linhas de uma busca antiga)

function fmt(sec) {
  if (!sec) return "";
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return m + ":" + String(s).padStart(2, "0");
}
function esc(t) {
  return String(t == null ? "" : t).replace(/[&<>"']/g, c =>
    ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
const isLink = t => /^(https?:\\/\\/|spotify:)/i.test(t);

function render(header) {
  gen++;
  let h = "";
  if (header) {
    const extra = [header.source, tracks.length + " faixas", header.note].filter(Boolean).join(" · ");
    h += `<div class="head"><div><b>${esc(header.title)}</b><div class="meta">${esc(extra)}</div></div>
          <button id="all">Baixar tudo</button></div>`;
  }
  h += tracks.map((v, i) => {
    const thumb = v.thumbnail ? `<img src="${esc(v.thumbnail)}" alt="" loading="lazy">` : `<div class="ph">♪</div>`;
    const sub = [v.artist || v.channel, fmt(v.duration)].filter(Boolean).join(" · ");
    return `<div class="item" data-i="${i}">${thumb}
      <div class="info">
        <div class="title" title="${esc(v.title)}">${esc(v.title)}</div>
        <div class="meta">${esc(sub)}</div>
        <div class="state"></div>
        <div class="bar"><div></div></div>
      </div>
      <button class="dl">Baixar</button></div>`;
  }).join("");
  results.innerHTML = h;
}

$("#f").addEventListener("submit", async e => {
  e.preventDefault();
  const q = $("#q").value.trim();
  if (!q) return;
  results.innerHTML = '<div class="msg">' + (isLink(q) ? "Lendo o link..." : "Buscando...") + '</div>';
  try {
    let r, data;
    if (isLink(q)) {
      r = await fetch("/api/resolve", {method: "POST", headers: {"Content-Type": "application/json"},
                                        body: JSON.stringify({url: q})});
      data = await r.json();
      if (!r.ok) throw new Error(data.error || "Erro ao ler o link");
      tracks = data.tracks; subfolder = data.subfolder || "";
      render(data.tracks.length > 1 ? data : null);
    } else {
      r = await fetch("/api/search?q=" + encodeURIComponent(q) + "&source=" + $("#source").value);
      data = await r.json();
      if (!r.ok) throw new Error(data.error || "Erro na busca");
      tracks = data; subfolder = "";
      render(null);
    }
    if (!tracks.length) results.innerHTML = '<div class="msg">Nada encontrado.</div>';
  } catch (err) {
    results.innerHTML = '<div class="msg err">' + esc(err.message) + '</div>';
  }
});

function applyState(i, it) {
  const row = results.querySelector('.item[data-i="' + i + '"]');
  if (!row) return;
  const btn = row.querySelector("button.dl"), st = row.querySelector(".state");
  const bar = row.querySelector(".bar"), fill = bar.firstElementChild;
  let text = LABEL[it.status] || it.status;
  if (it.status === "downloading") text += " " + (it.percent || 0) + "%";
  if (it.status === "error") text += ": " + (it.error || "falhou");
  if (it.note && it.status !== "error") text += " · " + it.note;
  st.textContent = text;
  st.className = "state" + (["done", "exists"].includes(it.status) ? " ok" : it.status === "error" ? " err" : "");
  bar.style.display = ["downloading", "converting"].includes(it.status) ? "block" : "none";
  fill.style.width = (it.percent || 0) + "%";
  if (it.status === "done" || it.status === "exists") { btn.textContent = "Baixado ✓"; btn.disabled = true; tracks[i].started = true; }
  else if (it.status === "error") { btn.textContent = "Tentar de novo"; btn.disabled = false; tracks[i].started = false; }
}

async function start(idx) {
  const myGen = gen;
  idx.forEach(i => {
    tracks[i].started = true;
    const b = results.querySelector('.item[data-i="' + i + '"] button.dl');
    if (b) { b.disabled = true; b.textContent = "Baixando..."; }
    applyState(i, {status: "queued", percent: 0});
  });
  const body = {items: idx.map(i => ({
    title: tracks[i].title, artist: tracks[i].artist, url: tracks[i].url,
    duration: tracks[i].duration, subfolder: subfolder}))};
  let job;
  try {
    const r = await fetch("/api/download", {method: "POST", headers: {"Content-Type": "application/json"},
                                            body: JSON.stringify(body)});
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || "erro");
    job = data.job;
  } catch (err) {
    idx.forEach(i => applyState(i, {status: "error", error: err.message}));
    return;
  }
  const timer = setInterval(async () => {
    if (gen !== myGen) { clearInterval(timer); return; }
    let s;
    try { s = await (await fetch("/api/status/" + job)).json(); } catch (e) { return; }
    if (!s.items) return;
    s.items.forEach((it, k) => applyState(idx[k], it));
    if (s.finished) clearInterval(timer);
  }, 800);
}

results.addEventListener("click", e => {
  const btn = e.target.closest("button");
  if (!btn) return;
  if (btn.id === "all") {
    const idx = tracks.map((t, i) => i).filter(i => !tracks[i].started);
    if (idx.length) start(idx);
    return;
  }
  if (btn.classList.contains("dl")) start([+btn.closest(".item").dataset.i]);
});
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return (HTML
            .replace("__FORMAT__", htmllib.escape(AUDIO_FORMAT.upper()))
            .replace("__FOLDER__", htmllib.escape(DOWNLOAD_DIR)))


if __name__ == "__main__":
    print(f"Abra http://127.0.0.1:5000  |  Pasta de destino: {DOWNLOAD_DIR}")
    app.run(host="127.0.0.1", port=5000, threaded=True)
