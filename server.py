#!/usr/bin/env python3
"""BenCut — servidor local que serve a UI e executa operações FFmpeg.

Uso: python3 server.py  →  http://localhost:8765
"""
import bisect
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import urllib.parse
import uuid
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from record_crop import crop_filter

PORT = 8765
ROOT = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
START_DIR = os.path.join(HOME, "Vídeos") if os.path.isdir(os.path.join(HOME, "Vídeos")) else HOME
# A pasta de vídeos pode estar em outro disco, ligada ao home por symlink.
ALLOWED_ROOTS = tuple(dict.fromkeys(map(os.path.realpath, (HOME, START_DIR))))

VIDEO_EXTS = {".mp4", ".mkv", ".m4v", ".mov", ".avi", ".webm", ".ts", ".flv", ".wmv", ".mpg", ".mpeg", ".3gp"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wav", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff"}
PROJECT_EXT = ".evp"   # projeto do BenCut (JSON com os segmentos da timeline)
BG_RE = re.compile(r"^backgownd(\d+)\.(jpg|jpeg|png|webp)$", re.IGNORECASE)
# content-type por extensão de imagem (para o <img> exibir corretamente)
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
              ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
              ".avif": "image/avif", ".tif": "image/tiff", ".tiff": "image/tiff"}
AUDIO_COPY = {"aac": ".m4a", "mp3": ".mp3", "opus": ".opus", "flac": ".flac", "vorbis": ".ogg"}

# formatos que o <video> do navegador reproduz nativamente; os demais (mkv,
# avi, wmv, flv, ts, mpg, 3gp…) precisam de uma prévia transcodificada
DIRECT_PLAYABLE_EXTS = {".mp4", ".m4v", ".mov", ".webm"}
# áudios que o navegador toca direto no player (sem transcodificar); wma fica
# de fora e cai no caminho de prévia
BROWSER_PLAYABLE_AUDIO = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wav"}
PREVIEW_CACHE_DIR = os.path.join(HOME, ".cache", "editorvideo", "previews")
os.makedirs(PREVIEW_CACHE_DIR, exist_ok=True)
THUMB_CACHE_DIR = os.path.join(HOME, ".cache", "editorvideo", "thumbs")
os.makedirs(THUMB_CACHE_DIR, exist_ok=True)

FFMPEG = shutil.which("ffmpeg") or os.path.join(HOME, ".local/bin/ffmpeg")
FFPROBE = shutil.which("ffprobe") or os.path.join(HOME, ".local/bin/ffprobe")
WF_RECORDER = shutil.which("wf-recorder") or ""
SLURP = shutil.which("slurp") or ""

# jobs[id] = {status, progress, output, error, op}
jobs = {}
jobs_lock = threading.Lock()
procs = {}   # job_id -> Popen do ffmpeg em execução (para cancelamento)

record_state = {'active': False, 'file': None, 'proc': None, 'overlay': None}
record_lock = threading.Lock()
record_stop_lock = threading.Lock()


def has_nvenc():
    """Confirma que a GPU consegue codificar, não apenas que o encoder existe."""
    try:
        result = subprocess.run(
            [FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             "color=s=128x128:r=1", "-frames:v", "1", "-c:v", "h264_nvenc",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=10)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def cpu_fallback_cmd(cmd):
    """Mantém entradas/filtros e troca somente as opções do encoder NVENC."""
    if "-c:v" not in cmd:
        return None
    encoder = cmd[cmd.index("-c:v") + 1]
    software = {"h264_nvenc": "libx264", "hevc_nvenc": "libx265"}.get(encoder)
    if software is None:
        return None
    result = []
    i = 0
    while i < len(cmd):
        arg = cmd[i]
        if arg in ("-rc", "-forced-idr", "-b:v"):
            i += 2
            continue
        if arg in ("-c:v", "-preset", "-cq"):
            value = cmd[i + 1]
            result += (["-c:v", software] if arg == "-c:v" else
                       ["-preset", "medium"] if arg == "-preset" else ["-crf", value])
            i += 2
            continue
        result.append(arg)
        i += 1
    return result


def run_encode(cmd, timeout):
    """Uma falha NVENC permite uma única nova tentativa por software."""
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    fallback = cpu_fallback_cmd(cmd) if result.returncode != 0 else None
    if fallback:
        result = subprocess.run(fallback, capture_output=True, text=True, timeout=timeout)
    return result


NVENC = None  # preenchido no main


def safe_path(path):
    """Permite o home e o destino da pasta Vídeos; resolve links antes de validar."""
    real = os.path.realpath(path)
    if not any(os.path.commonpath((root, real)) == root for root in ALLOWED_ROOTS):
        raise PermissionError(f"acesso negado fora das pastas permitidas: {real}")
    return real


def trash_file(path):
    """Move para a lixeira, inclusive entre montagens diferentes do sandbox."""
    gio = shutil.which("gio")
    if gio:
        r = subprocess.run([gio, "trash", "--", path],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return
    # O gio pode recusar a lixeira do disco em montagens isoladas. Nesse caso,
    # usa a lixeira pessoal e copia entre discos, sem apagar definitivamente.
    trash = os.path.join(os.environ.get("XDG_DATA_HOME") or
                         os.path.join(HOME, ".local", "share"), "Trash")
    files = os.path.join(trash, "files")
    info = os.path.join(trash, "info")
    os.makedirs(files, mode=0o700, exist_ok=True)
    os.makedirs(info, mode=0o700, exist_ok=True)
    name = uuid.uuid4().hex + "_" + os.path.basename(path)
    dest = os.path.join(files, name)
    metadata = os.path.join(info, name + ".trashinfo")
    with open(metadata, "x", encoding="utf-8") as f:
        f.write("[Trash Info]\nPath=" + urllib.parse.quote(os.path.abspath(path)) +
                "\nDeletionDate=" + datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S") + "\n")
    try:
        shutil.move(path, dest)
    except Exception:
        if not os.path.exists(dest):
            os.remove(metadata)
        raise


def unique_output(dirname, base, suffix, ext):
    """Gera nome de saída que não sobrescreve nada: base_suffix.ext, base_suffix2.ext…"""
    n = 0
    while True:
        tag = suffix if n == 0 else f"{suffix}{n + 1}"
        out = os.path.join(dirname, f"{base}_{tag}{ext}")
        if not os.path.exists(out):
            return out
        n += 1


def probe(path):
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-400:])
    data = json.loads(r.stdout)
    fmt = data.get("format", {})
    info = {"duration": float(fmt.get("duration", 0) or 0),
            "size": int(fmt.get("size", 0) or 0),
            "format": fmt.get("format_name", ""),
            "video": None, "audio": None}
    for s in data.get("streams", []):
        if s["codec_type"] == "video" and not info["video"]:
            info["video"] = {"codec": s.get("codec_name"),
                             "width": s.get("width"), "height": s.get("height"),
                             "fps": s.get("avg_frame_rate")}
        elif s["codec_type"] == "audio" and not info["audio"]:
            info["audio"] = {"codec": s.get("codec_name"),
                             "channels": s.get("channels"),
                             "sample_rate": s.get("sample_rate")}
    return info


def needs_preview(path):
    ext = os.path.splitext(path)[1].lower()
    return ext not in DIRECT_PLAYABLE_EXTS and ext not in BROWSER_PLAYABLE_AUDIO


def cache_key(src):
    """Chave de cache determinística por conteúdo (invalida se o arquivo mudar)."""
    st = os.stat(src)
    return hashlib.sha1(f"{src}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()


def preview_cache_path(src):
    return os.path.join(PREVIEW_CACHE_DIR, cache_key(src) + ".mp4")


_meta_cache = {}
_meta_lock = threading.Lock()


def quick_duration(src):
    """Duração em segundos lendo só o header (ffprobe rápido), com cache em memória."""
    key = cache_key(src)
    with _meta_lock:
        if key in _meta_cache:
            return _meta_cache[key]
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", src],
        capture_output=True, text=True, timeout=20)
    try:
        dur = float(r.stdout.strip())
    except ValueError:
        dur = 0.0
    with _meta_lock:
        _meta_cache[key] = dur
    return dur


THUMB_SEM = threading.Semaphore(3)   # limita ffmpegs simultâneos gerando miniaturas


def make_thumb(src):
    """Extrai 1 frame do vídeo como miniatura jpg, com cache em disco."""
    out = os.path.join(THUMB_CACHE_DIR, cache_key(src) + ".jpg")
    if os.path.exists(out):
        return out
    dur = quick_duration(src)
    # frame a 10% da duração (máx. 5 s): pula telas pretas de abertura sem
    # decodificar demais em arquivos com poucos keyframes (gravações de tela)
    t = min(dur * 0.1, 5.0) if dur > 0 else 0.0
    with THUMB_SEM:
        for ss in ([t, 0.0] if t > 0 else [0.0]):
            # -ss só quando >0: em imagens estáticas, "-ss 0" cai depois do único
            # frame e gera saída vazia (o mesmo -ss 0 é inócuo em vídeos)
            seek = ["-ss", f"{ss:.3f}"] if ss > 0 else []
            r = subprocess.run(
                [FFMPEG, "-nostdin", "-y", *seek, "-i", src,
                 "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", out],
                capture_output=True, text=True, timeout=60)
            if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
                return out
    raise RuntimeError("falha ao gerar miniatura")


def build_preview_cmd(src, out, info):
    """Gera uma prévia .mp4 tocável no navegador: remuxa (cópia) o que já for
    compatível e recodifica só o que não for, para ficar o mais rápido possível."""
    vcodec = info["video"]["codec"] if info["video"] else None
    acodec = info["audio"]["codec"] if info["audio"] else None
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats", "-i", src]
    if vcodec == "h264":
        cmd += ["-c:v", "copy"]
    elif NVENC:
        cmd += ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    if acodec is None:
        cmd += ["-an"]
    elif acodec == "aac":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", out]
    return cmd


KEYFRAME_EPS = 0.05  # mesma tolerância usada no frontend (CUT_EPS)

# codec de origem -> args de recodificação de borda (mesmo codec, para permitir
# concatenar por stream copy com o restante do arquivo original)
EDGE_VIDEO_ENCODERS = {
    "h264": ["-c:v", "libx264", "-preset", "medium", "-crf", "12", "-pix_fmt", "yuv420p"],
    "hevc": ["-c:v", "libx265", "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p"],
    "vp8": ["-c:v", "libvpx", "-crf", "10", "-b:v", "2M"],
    "vp9": ["-c:v", "libvpx-vp9", "-crf", "18", "-b:v", "0"],
}
EDGE_VIDEO_ENCODERS_NVENC = {
    "h264": ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "12"],
    "hevc": ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "14"],
}
EDGE_AUDIO_ENCODERS = {
    "aac": ["-c:a", "aac", "-b:a", "192k"],
    "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
    "opus": ["-c:a", "libopus", "-b:a", "160k"],
    "vorbis": ["-c:a", "libvorbis", "-q:a", "5"],
    "flac": ["-c:a", "flac"],
}


def get_keyframes(path):
    """Lista os instantes (segundos) dos keyframes do vídeo, em ordem crescente."""
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
         "-show_entries", "frame=pts_time", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return []
    kfs = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                kfs.append(float(line))
            except ValueError:
                pass
    kfs.sort()
    return kfs


def encode_edge(src, start, end, info, out_dir, tmp_files, use_nvenc):
    """Recodifica com precisão de frame um trecho curto [start, end) de `src`.

    Usado só nas bordas que não caem num keyframe: reencoda no MESMO codec de
    origem para que o resultado possa ser concatenado por stream copy com o
    restante do arquivo, sem quebrar a cadeia de referência de P-frames (causa
    dos blocos corrompidos no preview ao cortar/remover trechos no meio do vídeo).
    """
    vcodec = info["video"]["codec"] if info["video"] else None
    vargs = None
    if use_nvenc and vcodec in EDGE_VIDEO_ENCODERS_NVENC:
        vargs = EDGE_VIDEO_ENCODERS_NVENC[vcodec]
    elif vcodec in EDGE_VIDEO_ENCODERS:
        vargs = EDGE_VIDEO_ENCODERS[vcodec]
    if vargs is None:
        raise RuntimeError(
            f"corte preciso não suportado para o codec de vídeo '{vcodec}'")
    ext = os.path.splitext(src)[1]
    tmp_out = os.path.join(out_dir, f".edge_{uuid.uuid4().hex[:8]}{ext}")
    acodec = (EDGE_AUDIO_ENCODERS.get(info["audio"]["codec"], ["-c:a", "aac", "-b:a", "192k"])
              if info["audio"] else ["-an"])

    # busca de entrada (-ss antes de -i): rápida, mas alguns arquivos (ex.: gravações
    # de tela VFR com um único keyframe) têm índice de seek problemático e o ffmpeg
    # falha ao decodificar a partir do ponto buscado. Nesse caso cai para busca de
    # saída (decodifica do início e corta depois) — mais lenta, porém sempre confiável.
    fast_cmd = [FFMPEG, "-nostdin", "-y", "-ss", str(start), "-to", str(end),
                "-i", src] + vargs + acodec + [tmp_out]
    r = run_encode(fast_cmd, timeout=120)
    if r.returncode != 0:
        slow_cmd = [FFMPEG, "-nostdin", "-y", "-i", src, "-ss", str(start), "-to", str(end)] \
            + vargs + acodec + [tmp_out]
        r = run_encode(slow_cmd, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"falha ao recodificar borda: {r.stderr.strip()[-300:]}")
    tmp_files.append(tmp_out)
    return tmp_out


_FONT = None
def find_font():
    """Localiza uma fonte TTF do sistema para o drawtext (cacheada)."""
    global _FONT
    if _FONT:
        return _FONT
    import glob
    for pat in ["/usr/share/fonts/**/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/**/DejaVuSans.ttf",
                "/usr/share/fonts/**/FreeSansBold.ttf",
                "/usr/share/fonts/**/*.ttf"]:
        m = glob.glob(pat, recursive=True)
        if m:
            _FONT = m[0]
            return _FONT
    raise RuntimeError("nenhuma fonte TTF encontrada para desenhar textos")


def drawtext_filters(texts, height, out_dir, tmp_files):
    """Cadeia de drawtext p/ gravar os textos no vídeo exportado.

    texts = [{text, start, end, pos, x, y}] com tempos na linha do tempo do
    ARQUIVO FINAL (o filtro roda depois da concatenação). Estilo espelha o
    preview: branco, caixa preta translúcida, fonte ~altura/14. `pos` ancora
    em topo/centro/base (h/12 de margem); x/y (opcionais, % da tela, 0-100)
    posicionam livremente e têm prioridade sobre `pos` quando presentes —
    mesmo ponto de ancoragem do preview (centro da caixa no ponto arrastado).

    O conteúdo vai em textfile= (arquivo temporário) porque no FFmpeg 7 as
    aspas não protegem mais ':' no parser de opções — assim nenhum caractere
    do usuário precisa de escape. Só as vírgulas do between() levam '\\,'.
    """
    font = find_font()
    fs = max(12, int(height) // 14)
    bw = max(4, fs // 5)
    chain = []
    for t in texts:
        tf = os.path.join(out_dir, f".text_{uuid.uuid4().hex[:8]}.txt")
        with open(tf, "w") as f:
            f.write(str(t.get("text", "")))
        tmp_files.append(tf)
        if t.get("x") is not None and t.get("y") is not None:
            xf, yf = float(t["x"]) / 100.0, float(t["y"]) / 100.0
            xy = f"x={xf:.4f}*w-text_w/2:y={yf:.4f}*h-text_h/2"
        else:
            pos = t.get("pos", "bottom")
            if pos == "top":
                xy = "x=(w-text_w)/2:y=h/12"
            elif pos == "center":
                xy = "x=(w-text_w)/2:y=(h-text_h)/2"
            else:
                xy = "x=(w-text_w)/2:y=h-text_h-h/12"
        st, en = float(t.get("start", 0)), float(t.get("end", 0))
        chain.append(
            f"drawtext=fontfile={font}:textfile={tf}:expansion=none:"
            f"enable=between(t\\,{st:.3f}\\,{en:.3f}):fontcolor=white:fontsize={fs}:"
            f"box=1:boxcolor=black@0.45:boxborderw={bw}:{xy}")
    return ",".join(chain)


def parse_part(x):
    """Normaliza um item de `parts` [start, end, speed, gap, vol, op, fadein,
    fadeout] — campos ausentes (payloads antigos) assumem o valor neutro."""
    dflt = [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 0.0]
    vals = [float(v) for v in x] + dflt[len(x):]
    return tuple(vals[:8])


def part_needs_encode(sp, vol, op, fi, fo):
    """True se o trecho tem algum ajuste que não sai com stream copy."""
    return (abs(sp - 1.0) > 1e-6 or abs(vol - 1.0) > 1e-6 or
            abs(op - 1.0) > 1e-6 or fi > 1e-6 or fo > 1e-6)


def clip_vf_extras(op, fadein, fadeout, vis_dur):
    """Filtros de vídeo por trecho além do setpts: opacidade (fusão para preto,
    escalando RGB) e fades preto de entrada/saída. Tempos na saída do trecho."""
    extras = []
    if abs(op - 1.0) > 1e-6:
        extras.append(f"lutrgb=r=val*{op:.4f}:g=val*{op:.4f}:b=val*{op:.4f},format=yuv420p")
    if fadein > 1e-6:
        extras.append(f"fade=t=in:st=0:d={fadein:.3f}")
    if fadeout > 1e-6:
        extras.append(f"fade=t=out:st={max(0.0, vis_dur - fadeout):.3f}:d={fadeout:.3f}")
    return extras


def atempo_chain(speed):
    """O filtro atempo só aceita [0.5, 2.0]; encadeia para cobrir qualquer fator."""
    filters, remaining = [], speed
    while remaining > 2.0:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining /= 0.5
    filters.append(f"atempo={remaining:.6f}")
    return ",".join(filters)


def encode_speed(src, start, end, speed, info, out_dir, tmp_files, use_nvenc,
                 vol=1.0, op=1.0, fadein=0.0, fadeout=0.0):
    """Recodifica [start, end) de `src` com velocidade, volume, opacidade e
    fades preto de transição aplicados (1.0/0 = sem alteração).

    Sempre precisa recodificar (nada disso sai com stream copy); usa o mesmo
    codec de origem para poder concatenar o resultado com o resto do arquivo
    por stream copy quando o segmento vizinho não for alterado.
    """
    vcodec = info["video"]["codec"] if info["video"] else None
    vargs = None
    if use_nvenc and vcodec in EDGE_VIDEO_ENCODERS_NVENC:
        vargs = EDGE_VIDEO_ENCODERS_NVENC[vcodec]
    elif vcodec in EDGE_VIDEO_ENCODERS:
        vargs = EDGE_VIDEO_ENCODERS[vcodec]
    if vargs is None:
        raise RuntimeError(
            f"aceleração não suportada para o codec de vídeo '{vcodec}'")
    ext = os.path.splitext(src)[1]
    tmp_out = os.path.join(out_dir, f".speed_{uuid.uuid4().hex[:8]}{ext}")
    vchain = [f"setpts=PTS/{speed}"] + \
        clip_vf_extras(op, fadein, fadeout, (end - start) / speed)
    vf = ["-vf", ",".join(vchain)]
    if info["audio"]:
        acodec = EDGE_AUDIO_ENCODERS.get(info["audio"]["codec"], ["-c:a", "aac", "-b:a", "192k"])
        af = atempo_chain(speed)
        if abs(vol - 1.0) > 1e-6:
            af += f",volume={vol:.4f}"
        aargs = ["-af", af] + acodec
    else:
        aargs = ["-an"]

    fast_cmd = [FFMPEG, "-nostdin", "-y", "-ss", str(start), "-to", str(end),
                "-i", src] + vf + vargs + aargs + [tmp_out]
    r = run_encode(fast_cmd, timeout=600)
    if r.returncode != 0:
        slow_cmd = [FFMPEG, "-nostdin", "-y", "-i", src, "-ss", str(start), "-to", str(end)] \
            + vf + vargs + aargs + [tmp_out]
        r = run_encode(slow_cmd, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"falha ao acelerar trecho: {r.stderr.strip()[-300:]}")
    tmp_files.append(tmp_out)
    return tmp_out


def encode_black(dur, info, src, out_dir, tmp_files, use_nvenc):
    """Gera um clipe de `dur` s de tela preta + silêncio, no MESMO codec/resolução/
    fps/áudio do source, para representar uma lacuna e ser concatenado com os demais
    trechos (o concat demuxer exige mesmo codec)."""
    v = info.get("video") or {}
    vcodec = v.get("codec")
    if use_nvenc and vcodec in EDGE_VIDEO_ENCODERS_NVENC:
        vargs = EDGE_VIDEO_ENCODERS_NVENC[vcodec]
    elif vcodec in EDGE_VIDEO_ENCODERS:
        vargs = EDGE_VIDEO_ENCODERS[vcodec]
    else:
        raise RuntimeError(f"lacuna preta não suportada para o codec de vídeo '{vcodec}'")
    w = int(v.get("width") or 1920)
    h = int(v.get("height") or 1080)
    fps = str(v.get("fps") or "30/1")
    if "/" in fps:
        n, _, den = fps.partition("/")
        if not n or n == "0" or not den or den == "0":
            fps = "30/1"
    ext = os.path.splitext(src)[1]
    tmp_out = os.path.join(out_dir, f".black_{uuid.uuid4().hex[:8]}{ext}")
    inputs = ["-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps}"]
    if info.get("audio"):
        sr = info["audio"].get("sample_rate") or "48000"
        cl = "mono" if (info["audio"].get("channels") or 2) == 1 else "stereo"
        inputs += ["-f", "lavfi", "-i", f"anullsrc=r={sr}:cl={cl}"]
        aargs = EDGE_AUDIO_ENCODERS.get(info["audio"]["codec"], ["-c:a", "aac", "-b:a", "192k"])
    else:
        aargs = ["-an"]
    cmd = [FFMPEG, "-nostdin", "-y"] + inputs + ["-t", f"{dur:.4f}"] \
        + vargs + ["-pix_fmt", "yuv420p"] + aargs + [tmp_out]
    r = run_encode(cmd, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"falha ao gerar lacuna preta: {r.stderr.strip()[-300:]}")
    tmp_files.append(tmp_out)
    return tmp_out


def build_segment(src, start, end, info, keyframes, out_dir, tmp_files, use_nvenc):
    """Gera as linhas do concat-list representando o trecho [start, end) de `src`.

    Se `start` já cai num keyframe (dentro de KEYFRAME_EPS), usa cópia direta
    (rápido, comportamento original). Caso contrário, insere antes um pedaço
    curto recodificado até o próximo keyframe, evitando que o restante — copiado
    sem recodificar — comece com um P-frame sem sua referência (o que corrompe
    o vídeo na reprodução).
    """
    esc = src.replace("'", "'\\''")
    i = bisect.bisect_left(keyframes, start - KEYFRAME_EPS)
    kf = keyframes[i] if i < len(keyframes) else None
    aligned = kf is not None and abs(kf - start) <= KEYFRAME_EPS

    if aligned:
        lines = [f"file '{esc}'\n"]
        if start > 0.01:
            lines.append(f"inpoint {start}\n")
        lines.append(f"outpoint {end}\n")
        return lines

    if kf is None or kf >= end:
        # nenhum keyframe alcançável dentro do trecho: recodifica ele inteiro
        edge = encode_edge(src, start, end, info, out_dir, tmp_files, use_nvenc)
        edge_esc = edge.replace("'", "'\\''")
        return [f"file '{edge_esc}'\n"]

    edge = encode_edge(src, start, kf, info, out_dir, tmp_files, use_nvenc)
    edge_esc = edge.replace("'", "'\\''")
    return [f"file '{edge_esc}'\n", f"file '{esc}'\n",
            f"inpoint {kf}\n", f"outpoint {end}\n"]


def run_job(job_id, cmd, total_duration, output, cleanup=None, cleanup_success=None):
    """Executa ffmpeg lendo -progress de stdout e atualiza jobs[job_id]."""
    try:
        fallback = cpu_fallback_cmd(cmd)
        for attempt in (cmd, fallback):
            if attempt is None:
                break
            with jobs_lock:
                if jobs[job_id].get("cancelled"):
                    break
                jobs[job_id]["progress"] = 0
            proc = subprocess.Popen(attempt, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            with jobs_lock:
                procs[job_id] = proc
            stderr_tail = []

            def read_err():
                for line in proc.stderr:
                    stderr_tail.append(line)
                    if len(stderr_tail) > 30:
                        stderr_tail.pop(0)
            t = threading.Thread(target=read_err, daemon=True)
            t.start()

            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_ms=") and total_duration > 0:
                    try:
                        ms = int(line.split("=")[1])
                        pct = min(99, ms / 1_000_000 / total_duration * 100)
                        with jobs_lock:
                            jobs[job_id]["progress"] = round(pct, 1)
                    except ValueError:
                        pass
            proc.wait()
            t.join(timeout=5)
            if proc.returncode == 0:
                break
        with jobs_lock:
            if jobs[job_id].get("cancelled"):
                jobs[job_id].update(status="cancelled")
                if os.path.exists(output):
                    os.remove(output)     # descarta a saída parcial
            elif proc.returncode == 0:
                jobs[job_id].update(status="done", progress=100, output=output)
            else:
                jobs[job_id].update(status="error",
                                    error="".join(stderr_tail)[-500:])
                if os.path.exists(output):
                    os.remove(output)
    except Exception as e:
        with jobs_lock:
            jobs[job_id].update(status="error", error=str(e))
    finally:
        with jobs_lock:
            procs.pop(job_id, None)
            succeeded = jobs[job_id]['status'] == 'done'
        paths = cleanup if isinstance(cleanup, list) else ([cleanup] if cleanup else [])
        if succeeded:
            paths = paths + (cleanup_success or [])
        for c in paths:
            if c and os.path.exists(c):
                os.remove(c)


def start_job(op, cmd, duration, output, cleanup=None, cleanup_success=None):
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"status": "running", "progress": 0, "op": op,
                        "output": output, "error": None}
    threading.Thread(target=run_job, args=(job_id, cmd, duration, output, cleanup, cleanup_success),
                     daemon=True).start()
    return job_id


# ---------- operações ----------

def finish_recording():
    # O botão flutuante e o navegador podem pedir a parada ao mesmo tempo.
    with record_stop_lock:
        with record_lock:
            if record_state.get('job'):
                return {'ok': True, 'job': record_state['job'], 'file': record_state['output']}
            file_path = record_state['file']
            rec_proc = record_state.get('proc')
            overlay_proc = record_state.get('overlay')
            moving = record_state.get('moving', False)
        if overlay_proc:
            try:
                overlay_proc.terminate()
            except (ProcessLookupError, OSError):
                pass
        if rec_proc:
            try:
                rec_proc.send_signal(signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
            rec_proc.wait(timeout=15)
        with record_lock:
            record_state.update(active=False, proc=None, overlay=None)
        if moving:
            positions = file_path + '.positions.json'
            commands_path = None
            try:
                with open(positions) as f:
                    metadata = json.load(f)
                if not metadata.get('complete'):
                    raise ValueError('registro de posições não foi finalizado')
                info = probe(file_path)
                fd, commands_path = tempfile.mkstemp(prefix='bencut-crop-', suffix='.txt')
                os.close(fd)
                vf = crop_filter(metadata, info['video']['width'], info['video']['height'], commands_path)
            except Exception as e:
                if commands_path and os.path.exists(commands_path):
                    os.remove(commands_path)
                raise RuntimeError(f'Não foi possível preparar o recorte: {e}. Captura completa preservada em {file_path}') from e
            output = record_state['output']
            cmd = [FFMPEG, '-y', '-i', file_path, '-map', '0:v:0', '-map', '0:a?',
                   '-vf', vf, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
                   '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-af', 'asetpts=PTS-STARTPTS',
                   '-movflags', '+faststart', '-progress', 'pipe:1', '-nostats', output]
            job = start_job('record_crop', cmd, info['duration'], output,
                            cleanup=[commands_path],
                            cleanup_success=[file_path, positions])
            with record_lock:
                record_state['job'] = job
            return {'ok': True, 'job': job, 'file': output}
        if file_path and os.path.exists(file_path):
            fixed = file_path + '.tmp.webm'
            result = subprocess.run([FFMPEG, '-y', '-i', file_path, '-c', 'copy', fixed],
                                    capture_output=True, env=os.environ)
            if result.returncode == 0 and os.path.getsize(fixed) > 0:
                os.replace(fixed, file_path)
        return {'ok': True, 'file': file_path}

def op_cut(p):
    src = safe_path(p["input"])
    start, end = float(p["start"]), float(p["end"])
    info = probe(src)
    keyframes = get_keyframes(src)
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    out = unique_output(d, name[0], "corte", name[1])
    tmp_files = []
    lines = build_segment(src, start, end, info, keyframes, d, tmp_files, NVENC)
    lst = out + ".txt"
    with open(lst, "w") as f:
        f.writelines(lines)
    tmp_files.append(lst)
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-f", "concat", "-safe", "0", "-i", lst,
           "-c", "copy", "-avoid_negative_ts", "make_zero", out]
    return start_job("cut", cmd, end - start, out, cleanup=tmp_files)


def op_join(p):
    srcs = [safe_path(f) for f in p["inputs"]]
    if len(srcs) < 2:
        raise ValueError("junte pelo menos 2 arquivos")
    total = sum(probe(s)["duration"] for s in srcs)
    d, name = os.path.dirname(srcs[0]), os.path.splitext(os.path.basename(srcs[0]))
    out = unique_output(d, name[0], "juntado", name[1])
    lst = out + ".txt"
    with open(lst, "w") as f:
        for s in srcs:
            f.write("file '" + s.replace("'", "'\\''") + "'\n")
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out]
    return start_job("join", cmd, total, out, cleanup=lst)


# H.264 em MP4: yuv420p exige largura/altura pares (gravações/webm podem ser
# ímpares) e é o único formato que players comuns tocam
EVEN_420 = "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"


def op_convert(p):
    src = safe_path(p["input"])
    ext = p.get("format", "mp4")
    quality = p.get("quality", "media")  # alta | media | baixa
    duration = probe(src)["duration"]
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    out = unique_output(d, name[0], "convertido", "." + ext)
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats", "-i", src]
    if ext == "webm":
        # NVENC não codifica VP9 (só decodifica em algumas placas); sempre CPU.
        cq = {"alta": "24", "media": "31", "baixa": "37"}[quality]
        cmd += ["-c:v", "libvpx-vp9", "-crf", cq, "-b:v", "0",
                "-row-mt", "1", "-cpu-used", "2",
                "-c:a", "libopus", "-b:a", "128k"]
    else:
        cq = {"alta": "19", "media": "23", "baixa": "28"}[quality]
        cmd += ["-vf", EVEN_420]
        if NVENC and p.get("gpu", True):
            # -forced-idr: sem ela o NVENC ignora o -force_key_frames abaixo
            cmd += ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", cq,
                    "-b:v", "0", "-forced-idr", "1"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", cq]
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    # keyframe a cada 2 s DE TEMPO (não de quadros: gravações de tela são VFR e
    # emitem poucos quadros, então -g sozinho deixaria intervalos enormes); sem
    # isso a saída herda o padrão do encoder e vídeos convertidos continuariam
    # lentos de cortar/buscar depois
    cmd += ["-force_key_frames", "expr:gte(t,n_forced*2)", out]
    return start_job("convert", cmd, duration, out)


def op_extract_audio(p):
    src = safe_path(p["input"])
    info = probe(src)
    if not info["audio"]:
        raise ValueError("o arquivo não tem faixa de áudio")
    codec = info["audio"]["codec"]
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    if codec in AUDIO_COPY:
        out = unique_output(d, name[0], "audio", AUDIO_COPY[codec])
        acodec = ["-c:a", "copy"]
    else:
        out = unique_output(d, name[0], "audio", ".mp3")
        acodec = ["-c:a", "libmp3lame", "-q:a", "2"]
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-i", src, "-vn"] + acodec + [out]
    return start_job("extract", cmd, info["duration"], out)


def op_export_audio(p):
    """Mixa a timeline diretamente em áudio, sem criar vídeo temporário."""
    fmt = p.get('format')
    if fmt not in ('mp3', 'wav'):
        raise ValueError('Escolha MP3 ou WAV para exportar somente áudio')
    out = safe_path(p['output'])
    if os.path.splitext(out)[1].lower() != '.' + fmt:
        raise ValueError(f'O nome do arquivo deve terminar em .{fmt}')
    duration = float(p.get('duration') or 0)
    if not math.isfinite(duration) or duration < 0:
        raise ValueError('Duração inválida')
    tracks, infos = [], {}
    for row in p.get('tracks', []):
        src = safe_path(row[0])
        if os.path.realpath(src) == os.path.realpath(out):
            raise ValueError('Escolha um nome diferente do arquivo de origem')
        start, end, at, volume, speed = map(float, row[1:6])
        if (not all(math.isfinite(n) for n in (start, end, at, volume, speed))
                or start < 0 or end <= start or at < 0 or volume < 0 or speed <= 0):
            raise ValueError('Corte, posição, volume ou velocidade inválidos')
        length = (end - start) / speed
        duration = max(duration, at + length)
        if src not in infos:
            infos[src] = probe(src)
        if infos[src]['audio']:
            tracks.append((src, start, end, at, volume, speed, length))
    if not tracks:
        raise ValueError('A timeline não contém nenhuma faixa de áudio para exportar')
    cmd = [FFMPEG, '-nostdin', '-y', '-progress', 'pipe:1', '-nostats',
           '-f', 'lavfi', '-t', str(duration), '-i', 'anullsrc=r=48000:cl=stereo']
    filters, labels = [], ['[0:a]']
    for i, (src, start, end, at, volume, speed, length) in enumerate(tracks, 1):
        cmd += ['-ss', str(start), '-t', str(end - start), '-i', src]
        filters.append(f'[{i}:a:0]asetpts=PTS-STARTPTS,{atempo_chain(speed)},'
                       f'aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,'
                       f'volume={volume},apad,atrim=duration={length},'
                       f'adelay={round(at * 48000)}S:all=1[a{i}]')
        labels.append(f'[a{i}]')
    filters.append(f'{"".join(labels)}amix=inputs={len(labels)}:duration=first:'
                   'normalize=0:dropout_transition=0[aout]')
    encoder = ['-c:a', 'libmp3lame', '-q:a', '2'] if fmt == 'mp3' else ['-c:a', 'pcm_s16le']
    cmd += ['-filter_complex', ';'.join(filters), '-map', '[aout]', '-vn',
            '-t', str(duration)] + encoder + [out]
    return start_job('export_audio', cmd, duration, out)


def op_delete(p):
    """Gera o vídeo SEM o intervalo [start, end], emendando o resto com -c copy."""
    src = safe_path(p["input"])
    start, end = float(p["start"]), float(p["end"])
    info = probe(src)
    dur = info["duration"]
    keep_head = start > 0.1
    keep_tail = end < dur - 0.1
    if not keep_head and not keep_tail:
        raise ValueError("o trecho marcado cobre o vídeo inteiro")
    keyframes = get_keyframes(src)
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    out = unique_output(d, name[0], "semtrecho", name[1])
    tmp_files = []
    lines = []
    if keep_head:
        lines += build_segment(src, 0.0, start, info, keyframes, d, tmp_files, NVENC)
    if keep_tail:
        lines += build_segment(src, end, dur, info, keyframes, d, tmp_files, NVENC)
    lst = out + ".txt"
    with open(lst, "w") as f:
        f.writelines(lines)
    tmp_files.append(lst)
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-f", "concat", "-safe", "0", "-i", lst,
           "-c", "copy", "-avoid_negative_ts", "make_zero", out]
    return start_job("delete", cmd, dur - (end - start), out, cleanup=tmp_files)


def op_render(p):
    """Monta o vídeo a partir dos segmentos mantidos [[start, end, speed, gap, vol]…],
    com -c copy — segmentos com speed != 1 ou volume != 1 são recodificados antes
    (não dá com stream copy) e emendados aos demais igual às bordas de corte."""
    src = safe_path(p["input"])
    parts = [parse_part(x) for x in p["parts"]]
    if not parts:
        raise ValueError("nenhum segmento restante para exportar")
    info = probe(src)
    keyframes = get_keyframes(src)
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    out = safe_path(p["output"]) if p.get("output") else unique_output(d, name[0], "editado", name[1])
    tmp_files = []
    lines = []
    for s, e, sp, gap, vol, op, fi, fo in parts:
        if gap > 0.001:   # lacuna → trecho de preto+silêncio antes do segmento
            blk = encode_black(gap, info, src, d, tmp_files, NVENC)
            lines.append(f"file '{blk.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
        if part_needs_encode(sp, vol, op, fi, fo):
            seg = encode_speed(src, s, e, sp, info, d, tmp_files, NVENC,
                               vol=vol, op=op, fadein=fi, fadeout=fo)
            lines.append(f"file '{seg.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
        else:
            lines += build_segment(src, s, e, info, keyframes, d, tmp_files, NVENC)
    lst = out + ".txt"
    with open(lst, "w") as f:
        f.writelines(lines)
    tmp_files.append(lst)
    total = sum((e - s) / sp + gap for s, e, sp, gap, *_ in parts)
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-f", "concat", "-safe", "0", "-i", lst,
           "-c", "copy", "-avoid_negative_ts", "make_zero", out]
    return start_job("render", cmd, total, out, cleanup=tmp_files)


def op_render_convert(p):
    """Exporta os segmentos e recodifica para um novo formato. Segmentos com
    speed != 1 passam antes por encode_speed (todo o resto já é recodificado
    aqui mesmo, então não precisa casar codec nem alinhar keyframe)."""
    src = safe_path(p["input"])
    parts = [parse_part(x) for x in p["parts"]]
    fmt = p.get("format", "mp4")
    if not parts:
        raise ValueError("nenhum segmento restante para exportar")
    info = probe(src)
    d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
    out = safe_path(p["output"]) if p.get("output") else unique_output(d, name[0], "editado", "." + fmt)
    esc = src.replace("'", "'\\''")
    tmp_files = []
    lst = out + ".txt"
    with open(lst, "w") as f:
        for s, e, sp, gap, vol, op, fi, fo in parts:
            if gap > 0.001:
                blk = encode_black(gap, info, src, d, tmp_files, NVENC)
                f.write(f"file '{blk.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
            if part_needs_encode(sp, vol, op, fi, fo):
                seg = encode_speed(src, s, e, sp, info, d, tmp_files, NVENC,
                                   vol=vol, op=op, fadein=fi, fadeout=fo)
                f.write(f"file '{seg.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
            else:
                f.write(f"file '{esc}'\n")
                if s > 0.01:
                    f.write(f"inpoint {s}\n")
                f.write(f"outpoint {e}\n")
    tmp_files.append(lst)
    total = sum((e - s) / sp + gap for s, e, sp, gap, *_ in parts)
    if fmt == "webm":
        enc = ["-c:v", "libvpx-vp9", "-crf", "31", "-b:v", "0",
               "-row-mt", "1", "-cpu-used", "2", "-c:a", "libopus", "-b:a", "128k"]
    else:
        enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "23",
               "-c:a", "aac", "-b:a", "160k"]
    # textos gravados sobre o vídeo final (tempos já na linha do tempo da saída)
    texts = p.get("texts") or []
    vf = []
    if texts and info["video"]:
        vf = [drawtext_filters(texts, info["video"]["height"], d, tmp_files)]
    if fmt != "webm" and info["video"]:
        vf.insert(0, EVEN_420)
    vf = ["-vf", ",".join(vf)] if vf else []
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-f", "concat", "-safe", "0", "-i", lst] + vf + enc + \
        ["-force_key_frames", "expr:gte(t,n_forced*2)", out]
    return start_job("render_convert", cmd, total, out, cleanup=tmp_files)


def op_render_multi(p):
    """Exporta uma timeline que mistura VÁRIOS arquivos-fonte.

    Como os arquivos podem ter codec/resolução/fps/áudio diferentes, o -c copy do
    concat demuxer não serve. Aqui cada trecho é normalizado (escala+pad para um
    tamanho comum, fps e samplerate fixos, aceleração aplicada) e todos são unidos
    pelo filtro concat, recodificando uma única vez. As lacunas viram trechos de
    preto+silêncio já no tamanho-alvo.

    parts = [[src, start, end, speed, gap, vol, op, fadein, fadeout], ...]
    """
    parts = [(safe_path(x[0]),) + parse_part(x[1:]) for x in p["parts"]]
    if not parts:
        raise ValueError("nenhum segmento para exportar")
    fmt = p.get("format") or "mp4"
    infos = {}
    for src, *_ in parts:
        if src not in infos:
            infos[src] = probe(src)
    # tamanho-alvo: primeiro vídeo disponível define WxH; fps/samplerate fixos
    W = H = None
    for src, *_ in parts:
        v = infos[src]["video"]
        if v and v.get("width") and v.get("height"):
            W, H = int(v["width"]), int(v["height"])
            break
    if not W:
        W, H = 1920, 1080
    W -= W % 2   # dimensões pares: yuv420p exige, e evita o scale arredondar 1px
    H -= H % 2   # para cima e estourar o pad ("padded dims smaller than input")
    FPS, SR = 30, 48000

    inputs, vfilters, afilters, labels = [], [], [], []
    idx = 0

    def add_black(gap):
        nonlocal idx
        inputs.extend(["-f", "lavfi", "-t", f"{gap:.4f}",
                       "-i", f"color=c=black:s={W}x{H}:r={FPS}"])
        vi = idx
        idx += 1
        inputs.extend(["-f", "lavfi", "-t", f"{gap:.4f}",
                       "-i", f"anullsrc=r={SR}:cl=stereo"])
        ai = idx
        idx += 1
        vfilters.append(f"[{vi}:v]setsar=1,format=yuv420p[v{vi}]")
        afilters.append(f"[{ai}:a]aformat=sample_fmts=fltp:channel_layouts=stereo[a{ai}]")
        labels.append((f"v{vi}", f"a{ai}"))

    def add_clip(src, s, e, sp, vol=1.0, op=1.0, fi=0.0, fo=0.0):
        nonlocal idx
        # trim por -ss/-to na entrada (rápido); depois normaliza no grafo
        inputs.extend(["-ss", f"{s}", "-to", f"{e}", "-i", src])
        vi = idx
        idx += 1
        vchain = [
            f"setpts=PTS/{sp:.6f}",
            f"scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,fps={FPS},setsar=1,format=yuv420p",
        ] + clip_vf_extras(op, fi, fo, (e - s) / sp)
        vfilters.append(f"[{vi}:v]" + ",".join(vchain) + f"[v{vi}]")
        if infos[src]["audio"]:
            volf = f"volume={vol:.4f}," if abs(vol - 1.0) > 1e-6 else ""
            afilters.append(
                f"[{vi}:a]{atempo_chain(sp)},{volf}aresample={SR},"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{vi}]")
            labels.append((f"v{vi}", f"a{vi}"))
        else:  # arquivo sem áudio: gera silêncio da mesma duração para o concat casar
            dur = (e - s) / sp
            inputs.extend(["-f", "lavfi", "-t", f"{dur:.4f}",
                           "-i", f"anullsrc=r={SR}:cl=stereo"])
            ai = idx
            idx += 1
            afilters.append(f"[{ai}:a]aformat=sample_fmts=fltp:channel_layouts=stereo[a{ai}]")
            labels.append((f"v{vi}", f"a{ai}"))

    for src, s, e, sp, gap, vol, op, fi, fo in parts:
        if gap > 0.001:
            add_black(gap)
        add_clip(src, s, e, sp, vol, op, fi, fo)

    d = os.path.dirname(parts[0][0])
    base = os.path.splitext(os.path.basename(parts[0][0]))[0]
    out = safe_path(p["output"]) if p.get("output") else unique_output(d, base, "editado", "." + fmt)

    n = len(labels)
    concat_in = "".join(f"[{v}][{a}]" for v, a in labels)
    nodes = vfilters + afilters + [f"{concat_in}concat=n={n}:v=1:a=1[vout][aout]"]
    # textos gravados por cima do vídeo já concatenado (tempos = saída final)
    texts = p.get("texts") or []
    tmp_files = []
    vmap = "[vout]"
    if texts:
        nodes.append(f"[vout]{drawtext_filters(texts, H, d, tmp_files)}[vtxt]")
        vmap = "[vtxt]"
    graph = ";".join(nodes)

    if fmt == "webm":
        venc = ["-c:v", "libvpx-vp9", "-crf", "31", "-b:v", "0", "-row-mt", "1", "-cpu-used", "2"]
        aenc = ["-c:a", "libopus", "-b:a", "128k"]
        tail = []
    else:
        venc = (["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", "0"]
                if NVENC else ["-c:v", "libx264", "-preset", "medium", "-crf", "23"])
        aenc = ["-c:a", "aac", "-b:a", "160k"]
        tail = ["-movflags", "+faststart"]

    total = sum((e - s) / sp + gap for _, s, e, sp, gap, *_ in parts)
    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats"] + inputs + \
        ["-filter_complex", graph, "-map", vmap, "-map", "[aout]"] + venc + aenc + tail + [out]
    return start_job("render_multi", cmd, total, out, cleanup=tmp_files)


def op_mix_audio(p):
    """2ª passagem da exportação: mixa a trilha de áudio sobre um vídeo já
    renderizado. O vídeo é COPIADO (sem re-encode); só o áudio é recodificado.

    input  = vídeo-base (temporário, apagado ao fim)
    tracks = [[src, start, end, at, volume, speed], ...]  (at = posição em s na saída)
    """
    base = safe_path(p["input"]) if p.get("input") else None
    tracks = [(safe_path(x[0]), float(x[1]), float(x[2]), float(x[3]),
               float(x[4]) if len(x) > 4 else 1.0,
               float(x[5]) if len(x) > 5 else 1.0) for x in p["tracks"]]
    out = safe_path(p["output"])
    fmt = p.get("format") or os.path.splitext(out)[1].lstrip(".") or "mp4"

    inputs = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats"]
    if base:                                   # mixa sobre um vídeo já renderizado
        base_info = probe(base)
        base_dur = base_info["duration"]
        base_has_audio = bool(base_info["audio"])
        inputs += ["-i", base]
    else:                                       # projeto só de áudio: base preta
        base_dur = float(p.get("base_duration") or 0) or max(
            (at + (e - s) / sp for _, s, e, at, _v, sp in tracks), default=1.0)
        base_has_audio = False
        inputs += ["-f", "lavfi", "-t", f"{base_dur:.3f}",
                   "-i", "color=c=black:s=1280x720:r=30"]
    labels, filters = [], []
    if base_has_audio:
        labels.append("[0:a]")
    for k, (src, s, e, at, vol, speed) in enumerate(tracks, start=1):
        inputs += ["-ss", f"{s}", "-to", f"{e}", "-i", src]
        ms = int(round(at * 1000))
        volf = f"volume={vol:.4f}," if abs(vol - 1.0) > 1e-6 else ""
        tempof = f"{atempo_chain(speed)}," if abs(speed - 1.0) > 1e-6 else ""
        # adelay atrasa cada trilha até sua posição na linha do tempo da saída
        filters.append(f"[{k}:a]{volf}{tempof}adelay={ms}|{ms},aresample=48000[a{k}]")
        labels.append(f"[a{k}]")
    n = len(labels)
    # normalize=0 preserva os níveis (amix por padrão divide pela contagem)
    filters.append(f"{''.join(labels)}amix=inputs={n}:normalize=0:"
                   f"dropout_transition=0[aout]")
    graph = ";".join(filters)

    aenc = ["-c:a", "libopus", "-b:a", "160k"] if fmt == "webm" \
        else ["-c:a", "aac", "-b:a", "192k"]
    tail = ["-movflags", "+faststart"] if fmt == "mp4" else []
    # com base real, copia o vídeo; base preta sintetizada precisa ser codificada
    if base:
        venc = ["-c:v", "copy"]
    elif fmt == "webm":
        venc = ["-c:v", "libvpx-vp9", "-crf", "34", "-b:v", "0", "-row-mt", "1", "-cpu-used", "4"]
    else:
        venc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p"]
    cmd = inputs + ["-filter_complex", graph,
                    "-map", "0:v", "-map", "[aout]"] + venc + aenc + tail + [out]
    return start_job("mix_audio", cmd, base_dur, out, cleanup=[base] if base else None)


def op_overlay_images(p):
    """Passada extra da exportação: grava IMAGENS sobre um vídeo já renderizado
    (overlay centralizado, escalado para caber no quadro), cada uma visível no
    seu intervalo [at, at+dur] da linha do tempo da saída. O vídeo é recodificado
    (overlay muda os pixels); o áudio da base é copiado.

    input  = vídeo-base (temporário, apagado ao fim); sem input, gera uma base
             preta de base_duration s (projeto sem vídeo).
    images = [[src, at, dur, opacity], ...]
    """
    base = safe_path(p["input"]) if p.get("input") else None
    def _parse_img(x):
        return (safe_path(x[0]), float(x[1]), float(x[2]),
                float(x[3]) if len(x) > 3 else 1.0,   # opacity
                float(x[4]) if len(x) > 4 else 0.0,   # x offset (fração do frame)
                float(x[5]) if len(x) > 5 else 0.0,   # y offset
                float(x[6]) if len(x) > 6 else 1.0,   # scale
                float(x[7]) if len(x) > 7 else 0.0)   # rotation (graus)
    images = [_parse_img(x) for x in p["images"]]
    if not images:
        raise ValueError("nenhuma imagem para gravar")
    out = safe_path(p["output"])
    fmt = p.get("format") or os.path.splitext(out)[1].lstrip(".") or "mp4"

    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats"]
    if base:
        info = probe(base)
        dur = info["duration"]
        v = info["video"] or {}
        W, H = int(v.get("width") or 1920), int(v.get("height") or 1080)
        has_audio = bool(info["audio"])
        cmd += ["-i", base]
    else:
        dur = float(p.get("base_duration") or 0) or max(at + d for _, at, d, *_ in images)
        W, H, has_audio = 1920, 1080, False
        cmd += ["-f", "lavfi", "-t", f"{dur:.3f}",
                "-i", f"color=c=black:s={W}x{H}:r=30"]

    filters, prev = [], "[0:v]"
    for k, (src, at, d, op, ix, iy, iscale, irot) in enumerate(images, start=1):
        cmd += ["-loop", "1", "-t", f"{dur:.3f}", "-i", src]

        sw = round(W * iscale)
        sh = round(H * iscale)
        need_alpha = abs(op - 1.0) > 1e-6 or abs(irot) > 1e-4

        # escala; só converte para RGBA quando realmente necessário (opacidade ou rotação)
        if need_alpha:
            filters.append(
                f"[{k}:v]scale={sw}:{sh}:force_original_aspect_ratio=decrease,"
                f"format=rgba[imsc{k}]")
        else:
            filters.append(
                f"[{k}:v]scale={sw}:{sh}:force_original_aspect_ratio=decrease[imsc{k}]")

        prev_img = f"[imsc{k}]"

        # opacidade parcial: reduz canal alfa
        if abs(op - 1.0) > 1e-6:
            filters.append(f"[imsc{k}]colorchannelmixer=aa={op:.4f}[imop{k}]")
            prev_img = f"[imop{k}]"

        # rotação: expande o bounding box, fundo transparente
        if abs(irot) > 1e-4:
            r_rad = irot * math.pi / 180
            filters.append(
                f"{prev_img}rotate={r_rad:.6f}:"
                f"ow=rotw(iw):oh=roth(ih):fillcolor=black@0[imr{k}]")
            prev_img = f"[imr{k}]"

        # posição: centro + offset do usuário (ix/iy em fração do frame)
        x_expr = f"(W-w)/2+{ix:.6f}*W"
        y_expr = f"(H-h)/2+{iy:.6f}*H"
        filters.append(
            f"{prev}{prev_img}overlay={x_expr}:{y_expr}:"
            f"enable='between(t,{at:.3f},{at + d:.3f})'[v{k}]")
        prev = f"[v{k}]"
    # textos entram na última passada visual, por cima das sobreposições
    tmp_files = []
    texts = p.get("texts") or []
    if texts:
        filters.append(f"{prev}{drawtext_filters(texts, H, os.path.dirname(out), tmp_files)}[vtxt]")
        prev = "[vtxt]"
    filters.append(f"{prev}{EVEN_420}[vout]")
    graph = ";".join(filters)

    if fmt == "webm":
        venc = ["-c:v", "libvpx-vp9", "-crf", "31", "-b:v", "0",
                "-row-mt", "1", "-cpu-used", "2"]
    elif NVENC:
        venc = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", "0"]
    else:
        venc = ["-c:v", "libx264", "-preset", "medium", "-crf", "23"]
    amap = ["-map", "0:a", "-c:a", "copy"] if has_audio else ["-an"]
    tail = ["-movflags", "+faststart"] if fmt == "mp4" else []
    cmd += ["-filter_complex", graph, "-map", "[vout]"] + amap + venc + tail + [out]
    return start_job("overlay_images", cmd, dur, out,
                     cleanup=tmp_files + ([base] if base else []))


def op_overlay_vclips(p):
    """Passada extra: grava VCLIPS sobre um vídeo já renderizado como overlays (PiP).

    input         = vídeo-base (apagado ao fim); sem input, gera base preta
    vclips        = [[src, ss, se, at, speed, vol, x, y, scale, opacity, track,
                       cropL, cropR, cropT, cropB], ...]
    base_duration = duração da base preta (quando não há input)
    """
    base = safe_path(p["input"]) if p.get("input") else None
    out = safe_path(p["output"])
    fmt = p.get("format") or os.path.splitext(out)[1].lstrip(".") or "mp4"

    def _vc(x):
        return (safe_path(x[0]), float(x[1]), float(x[2]), float(x[3]),
                float(x[4]) if len(x) > 4 else 1.0,   # speed
                float(x[5]) if len(x) > 5 else 1.0,   # vol (reservado)
                float(x[6]) if len(x) > 6 else 0.0,   # x offset (fração)
                float(x[7]) if len(x) > 7 else 0.0,   # y offset
                float(x[8]) if len(x) > 8 else 1.0,   # scale
                float(x[9]) if len(x) > 9 else 1.0,   # opacity
                int(x[10]) if len(x) > 10 else 0,      # track (z-order)
                float(x[11]) if len(x) > 11 else 0.0,  # cropL
                float(x[12]) if len(x) > 12 else 0.0,  # cropR
                float(x[13]) if len(x) > 13 else 0.0,  # cropT
                float(x[14]) if len(x) > 14 else 0.0)  # cropB

    # ordena por track ascendente: faixas de fundo são compostas primeiro
    vclips = [_vc(x) for x in sorted(p["vclips"], key=lambda x: int(x[10]) if len(x) > 10 else 0)]
    if not vclips:
        raise ValueError("nenhum vclip para gravar")

    cmd = [FFMPEG, "-nostdin", "-y", "-progress", "pipe:1", "-nostats"]
    if base:
        info = probe(base)
        dur = info["duration"]
        v = info["video"] or {}
        W, H = int(v.get("width") or 1920), int(v.get("height") or 1080)
        has_audio = bool(info["audio"])
        cmd += ["-i", base]
    else:
        dur = float(p.get("base_duration") or 0)
        W, H, has_audio = 1920, 1080, False
        cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", f"color=c=black:s={W}x{H}:r=30"]

    for src, ss, se, *_ in vclips:
        cmd += ["-ss", f"{ss:.6f}", "-to", f"{se:.6f}", "-i", src]

    filters, prev = [], "[0:v]"
    for k, (src, ss, se, at, speed, vol, x, y, scale, op, track,
            cropL, cropR, cropT, cropB) in enumerate(vclips, start=1):
        sw = round(W * scale)
        sh = round(H * scale)
        need_crop = cropL > 1e-6 or cropR > 1e-6 or cropT > 1e-6 or cropB > 1e-6
        need_alpha = abs(op - 1.0) > 1e-6

        # normaliza PTS (seek de input pode não zerar), aplica speed e desloca para `at`
        filters.append(f"[{k}:v]setpts=(PTS-STARTPTS)/{speed:.6f}+{at:.6f}/TB[vspd{k}]")

        # object-fit: contain — escala para caber em sw×sh, centra, preenche com preto.
        # Dimensões pré-calculadas via probe para evitar erros de reinicialização de filtro.
        vi = (probe(src).get("video") or {})
        vw = int(vi.get("width") or sw)
        vh = int(vi.get("height") or sh)
        fac = min(sw / max(vw, 1), sh / max(vh, 1))
        iw = max(1, round(vw * fac))
        ih = max(1, round(vh * fac))
        # garante dimensões pares (exigido pelo libvpx-vp9 / libx264)
        iw -= iw % 2
        ih -= ih % 2
        px = (sw - iw) // 2
        py = (sh - ih) // 2
        filters.append(f"[vspd{k}]scale={iw}:{ih},setsar=1,pad={sw}:{sh}:{px}:{py}:black[vsc{k}]")
        cur = f"[vsc{k}]"

        # crop: extrai a janela visível sem redimensionar o conteúdo
        # as frações cropL/R/T/B são relativas ao elemento (= ao tamanho escalado)
        if need_crop:
            cw = max(1, round(sw * (1 - cropL - cropR)))
            ch = max(1, round(sh * (1 - cropT - cropB)))
            cx = round(sw * cropL)
            cy = round(sh * cropT)
            filters.append(f"{cur}crop={cw}:{ch}:{cx}:{cy}[vcrop{k}]")
            cur = f"[vcrop{k}]"

        # opacidade (requer canal alfa)
        if need_alpha:
            filters.append(f"{cur}format=rgba[vfmt{k}]")
            filters.append(f"[vfmt{k}]colorchannelmixer=aa={op:.4f}[vpre{k}]")
            cur = f"[vpre{k}]"

        # posição do overlay: centro + deslocamento do usuário + compensação do crop
        # fórmula: W*((1-scale)/2 + x + scale*cropL) — o crop da esquerda empurra
        # o overlay para a direita na mesma proporção que o conteúdo foi deslocado
        ox = W * ((1 - scale) / 2 + x + scale * cropL)
        oy = H * ((1 - scale) / 2 + y + scale * cropT)
        filters.append(f"{prev}{cur}overlay={ox:.2f}:{oy:.2f}:eof_action=pass[vo{k}]")
        prev = f"[vo{k}]"

    # textos entram na última passada visual, por cima das sobreposições
    tmp_files = []
    texts = p.get("texts") or []
    if texts:
        filters.append(f"{prev}{drawtext_filters(texts, H, os.path.dirname(out), tmp_files)}[vtxt]")
        prev = "[vtxt]"
    filters.append(f"{prev}{EVEN_420}[vout]")
    graph = ";".join(filters)

    if fmt == "webm":
        venc = ["-c:v", "libvpx-vp9", "-crf", "31", "-b:v", "0",
                "-row-mt", "1", "-cpu-used", "2"]
    elif NVENC:
        venc = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", "0"]
    else:
        venc = ["-c:v", "libx264", "-preset", "medium", "-crf", "23"]
    amap = ["-map", "0:a", "-c:a", "copy"] if has_audio else ["-an"]
    tail = ["-movflags", "+faststart"] if fmt == "mp4" else []
    cmd += ["-filter_complex", graph, "-map", "[vout]"] + amap + venc + tail + [out]
    return start_job("overlay_vclips", cmd, dur, out,
                     cleanup=tmp_files + ([base] if base else []))


OPS = {"cut": op_cut, "join": op_join, "convert": op_convert,
       "export_audio": op_export_audio,
       "extract": op_extract_audio, "delete": op_delete, "render": op_render,
       "render_convert": op_render_convert, "render_multi": op_render_multi,
       "mix_audio": op_mix_audio, "overlay_images": op_overlay_images,
       "overlay_vclips": op_overlay_vclips}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # silencia log de cada request

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _static(self, rel):
        path = os.path.realpath(os.path.join(ROOT, rel.lstrip("/")))
        if not path.startswith(ROOT) or not os.path.isfile(path):
            self._json({"error": "não encontrado"}, 404)
            return
        ctype = {"html": "text/html", "js": "text/javascript",
                 "css": "text/css", "svg": "image/svg+xml",
                 "jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "png": "image/png", "webp": "image/webp"}.get(
                     path.rsplit(".", 1)[-1], "application/octet-stream")
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _media(self, path):
        """Serve vídeo com suporte a Range (necessário para seek no <video>)."""
        try:
            path = safe_path(path)
        except PermissionError:
            self._json({"error": "acesso negado"}, 403)
            return
        if not os.path.isfile(path):
            self._json({"error": "não encontrado"}, 404)
            return
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
        length = end - start + 1
        self.send_response(206 if rng else 200)
        ctype = IMAGE_MIME.get(os.path.splitext(path)[1].lower(), "video/mp4")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 512, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        route = url.path

        if route == "/":
            return self._static("index.html")
        if route.startswith("/js/") or route.startswith("/css/") or route.startswith("/icons/"):
            return self._static(route)

        if route == "/api/config":
            return self._json({"nvenc": NVENC, "startDir": START_DIR,
                               "ffmpeg": FFMPEG, "movingRecording": True, "recordCropSize": True, "cursorLayer": True})

        if route == "/api/record/status":
            with record_lock:
                active = record_state['active']
                proc   = record_state.get('proc')
                fpath  = record_state['file']
            if active and proc and proc.poll() is not None:
                # processo morreu (parada externa via Ctrl+Alt+Shift+R)
                with record_lock:
                    record_state['active'] = False
                active = False
            return self._json({'recording': active, 'file': fpath})

        if route == "/api/list":
            try:
                d = safe_path(q.get("dir", [START_DIR])[0])
                # Na raiz de vídeos externa, Voltar retorna ao home, não a /mnt.
                parent = HOME if d in ALLOWED_ROOTS else os.path.dirname(d)
                entries = {"dir": d, "parent": parent,
                           "dirs": [], "files": []}
                for name in sorted(os.listdir(d), key=str.lower):
                    if name.startswith("."):
                        continue
                    full = os.path.join(d, name)
                    if os.path.isdir(full):
                        entries["dirs"].append(name)
                        continue
                    ext = os.path.splitext(name)[1].lower()
                    if ext in VIDEO_EXTS:
                        kind = "video"
                    elif ext in AUDIO_EXTS:
                        kind = "audio"
                    elif ext in IMAGE_EXTS:
                        kind = "image"
                    elif name.lower().endswith(PROJECT_EXT):
                        kind = "project"
                    else:
                        continue
                    entries["files"].append(
                        {"name": name, "size": os.path.getsize(full), "kind": kind})
                return self._json(entries)
            except (PermissionError, FileNotFoundError) as e:
                return self._json({"error": str(e)}, 403)

        if route == "/api/backgrounds":
            # lista as variantes de fundo do app (icons/backgownd/) — quem
            # decide qual usar é o front (localStorage), aqui só descobrimos quais existem
            icons_dir = os.path.join(ROOT, "icons", "backgownd")
            names = [n for n in os.listdir(icons_dir) if BG_RE.match(n)]
            names.sort(key=lambda n: int(BG_RE.match(n).group(1)))
            return self._json({"backgrounds": names})

        if route == "/api/probe":
            try:
                return self._json(probe(safe_path(q["path"][0])))
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/media":
            return self._media(q.get("path", [""])[0])

        if route == "/api/thumb":
            try:
                thumb = make_thumb(safe_path(q["path"][0]))
                with open(thumb, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                return self._json({"error": str(e)}, 404)

        if route == "/api/meta":
            try:
                return self._json(
                    {"duration": quick_duration(safe_path(q["path"][0]))})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/preview":
            try:
                src = safe_path(q["path"][0])
                if not needs_preview(src):
                    return self._json({"ready": True, "path": src})
                out = preview_cache_path(src)
                if os.path.exists(out):
                    return self._json({"ready": True, "path": out})
                info = probe(src)
                job_id = start_job("preview", build_preview_cmd(src, out, info),
                                   info["duration"], out)
                return self._json({"ready": False, "job": job_id})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/pick-open":
            try:
                title = q.get("title", ["Abrir arquivo"])[0]
                pattern = q.get("filter", ["*"])[0]
                cmd = ["zenity", "--file-selection", f"--title={title}",
                       f"--filename={START_DIR}/", f"--file-filter={pattern}"]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    return self._json({"cancelled": True})
                return self._json({"path": safe_path(r.stdout.strip())})
            except FileNotFoundError:
                return self._json(
                    {"error": "zenity não encontrado (instale: sudo apt install zenity)"}, 500)
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/pick-dir":
            try:
                title = q.get("title", ["Escolher pasta de destino"])[0]
                start = q.get("start", [START_DIR])[0]
                cmd = ["zenity", "--file-selection", "--directory",
                       f"--title={title}", f"--filename={start}/"]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    return self._json({"cancelled": True})
                return self._json({"path": safe_path(r.stdout.strip())})
            except FileNotFoundError:
                return self._json(
                    {"error": "zenity não encontrado (instale: sudo apt install zenity)"}, 500)
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/pick-save":
            try:
                src = safe_path(q["input"][0])
                ext = (q.get("ext", [None])[0] or os.path.splitext(src)[1].lstrip(".")).lstrip(".")
                suffix = q.get("suffix", ["editado"])[0]
                title = q.get("title", ["Salvar vídeo exportado"])[0]
                d, name = os.path.dirname(src), os.path.splitext(os.path.basename(src))
                suggested = unique_output(d, name[0], suffix, "." + ext)
                r = subprocess.run(
                    ["zenity", "--file-selection", "--save", "--confirm-overwrite",
                     f"--title={title}", f"--filename={suggested}"],
                    capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    return self._json({"cancelled": True})
                chosen = safe_path(r.stdout.strip())
                return self._json({"path": chosen})
            except FileNotFoundError:
                return self._json(
                    {"error": "zenity não encontrado (instale: sudo apt install zenity)"}, 500)
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/project-load":
            try:
                path = safe_path(q["path"][0])
                with open(path, encoding="utf-8") as f:
                    proj = json.load(f)
                if not isinstance(proj.get("segments"), list):
                    raise ValueError("arquivo de projeto inválido")
                return self._json(proj)
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if route == "/api/jobs":
            with jobs_lock:
                return self._json(jobs)

        if route == "/api/cancel":
            job_id = q.get("job", [""])[0]
            with jobs_lock:
                j = jobs.get(job_id)
                if not j or j["status"] != "running":
                    return self._json({"ok": False})
                j["cancelled"] = True
                proc = procs.get(job_id)
            if proc:
                proc.terminate()   # run_job percebe, marca "cancelled" e limpa a saída
            return self._json({"ok": True})

        self._json({"error": "rota desconhecida"}, 404)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/api/import":
            temp_path = None
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = q.get("name", [""])[0]
                if not name or name.startswith(".") or "/" in name or "\\" in name:
                    raise ValueError("nome de arquivo inválido")
                ext = os.path.splitext(name)[1].lower()
                if ext not in VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS:
                    raise ValueError("selecione um arquivo de vídeo, áudio ou imagem")
                length = int(self.headers.get("Content-Length", 0))
                if length <= 0:
                    raise ValueError("arquivo vazio")
                directory = safe_path(os.path.join(START_DIR, "BenCut importados"))
                os.makedirs(directory, exist_ok=True)
                # Recebe em blocos para não manter vídeos grandes na memória.
                with tempfile.NamedTemporaryFile(prefix=".import-", dir=directory,
                                                 delete=False) as f:
                    temp_path = f.name
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("transferência interrompida")
                        f.write(chunk)
                        remaining -= len(chunk)
                output = os.path.join(directory, uuid.uuid4().hex[:12] + "_" + name)
                os.rename(temp_path, output)
                temp_path = None
                kind = "video" if ext in VIDEO_EXTS else "audio" if ext in AUDIO_EXTS else "image"
                return self._json({"path": output, "dir": directory, "kind": kind})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
        except Exception as e:
            return self._json({"error": str(e)}, 400)

        if self.path == "/api/project-save":
            try:
                path = safe_path(body["path"])
                if not path.lower().endswith(PROJECT_EXT):
                    path += PROJECT_EXT
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(body["project"], f, ensure_ascii=False, indent=1)
                return self._json({"path": path})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/file-rename":
            try:
                src = safe_path(body["path"])
                if not os.path.isfile(src):
                    raise ValueError("arquivo não encontrado")
                new_name = (body.get("newName") or "").strip()
                if not new_name or "/" in new_name or "\\" in new_name \
                        or new_name.startswith("."):
                    raise ValueError("nome inválido")
                dst = safe_path(os.path.join(os.path.dirname(src), new_name))
                if os.path.dirname(dst) != os.path.dirname(src):
                    raise ValueError("nome inválido")
                if os.path.exists(dst):
                    raise ValueError("já existe um arquivo com esse nome")
                os.rename(src, dst)
                return self._json({"path": dst})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/file-move":
            try:
                src = safe_path(body["path"])
                if not os.path.isfile(src):
                    raise ValueError("arquivo não encontrado")
                dst_dir = safe_path(body["destDir"])
                if not os.path.isdir(dst_dir):
                    raise ValueError("pasta de destino inválida")
                if dst_dir == os.path.dirname(src):
                    raise ValueError("o arquivo já está nessa pasta")
                dst = safe_path(os.path.join(dst_dir, os.path.basename(src)))
                if os.path.dirname(dst) != dst_dir:
                    raise ValueError("destino inválido")
                if os.path.exists(dst):
                    raise ValueError("já existe um arquivo com esse nome no destino")
                shutil.move(src, dst)
                return self._json({"path": dst})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/file-delete":
            try:
                src = safe_path(body["path"])
                if not os.path.isfile(src):
                    raise ValueError("arquivo não encontrado")
                trash_file(src)
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/job":
            try:
                op = body["op"]
                job_id = OPS[op](body)
                return self._json({"job": job_id})
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/record/start":
            try:
                with record_lock:
                    if record_state['active']:
                        return self._json({"error": "já está gravando"}, 400)
                    job = record_state.get('job')
                    if job and jobs.get(job, {}).get('status') == 'running':
                        return self._json({"error": "Aguarde o processamento da gravação"}, 400)
                aspect = body.get("aspect") or None
                fullscreen = bool(body.get("fullscreen", False))
                cursor_layer = bool(body.get('cursorLayer', False))
                moving = bool(body.get('movePositions', False)) or cursor_layer
                crop_size = body.get('cropSize') or ''
                if crop_size and (crop_size != '540x960' or aspect != '9:16' or fullscreen):
                    raise ValueError('O recorte 540 × 960 está disponível somente em 9:16')
                if moving:
                    if aspect != '9:16' or fullscreen:
                        raise ValueError('Alterar posição com Tab está disponível somente em 9:16')
                    check = subprocess.run(['python3', os.path.join(ROOT, 'screen_recorder.py'),
                                            'check-moving'] + (['--cursor-layer'] if cursor_layer else []), capture_output=True, text=True, timeout=10)
                    if check.returncode:
                        if cursor_layer:
                            raise RuntimeError('Ative a extensão atualizada do BenCut. Se ela já estiver instalada, saia e entre na conta do Ubuntu para carregar a camada do cursor.')
                        raise RuntimeError('Ative a extensão “BenCut — posição da gravação” no GNOME para usar Tab.')
                vid_dir = os.path.join(HOME, "Vídeos")
                os.makedirs(vid_dir, exist_ok=True)
                ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                # sem extensão — o GNOME adiciona automaticamente
                template = os.path.join(vid_dir, f"BenCut_{ts}")
                REC_OUT = "/tmp/bencut_rec_out.txt"
                if os.path.exists(REC_OUT):
                    os.remove(REC_OUT)
                area_arg = "fullscreen"
                if cursor_layer:
                    area_arg = '0,0,540,960'
                elif not fullscreen:
                    sel_cmd = ["python3", os.path.join(ROOT, "screen_select.py")]
                    if aspect:
                        sel_cmd.append(aspect)
                    if crop_size:
                        sel_cmd.append(crop_size)
                    sel = subprocess.run(
                        sel_cmd, capture_output=True, text=True,
                        timeout=120, env=os.environ)
                    SEL_LOG = "/tmp/bencut_sel.log"
                    with open(SEL_LOG, "w") as _lf:
                        _lf.write(f"cmd: {sel_cmd}\nreturncode: {sel.returncode}\nstdout: {sel.stdout!r}\nstderr: {sel.stderr!r}\n")
                    if sel.returncode != 0:
                        detail = sel.stderr.strip() if sel.stderr.strip() else "Seleção cancelada"
                        return self._json({"error": detail}, 400)
                    geo = sel.stdout.strip()        # "x,y WxH"
                    xy, wh = geo.split()
                    x, y = xy.split(",")
                    w, h = wh.split("x")
                    area_arg = f"{x},{y},{w},{h}"
                ERR_FILE = "/tmp/bencut_rec_err.txt"
                rec_proc = subprocess.Popen(
                    ["python3", os.path.join(ROOT, "screen_recorder.py"),
                     "start", template, area_arg] + (['--moving'] if moving else []) + (['--cursor-layer'] if cursor_layer else []),
                    env=os.environ,
                    stderr=open(ERR_FILE, "w"))
                # aguarda o script confirmar início (cria o arquivo de saída)
                import time
                for _ in range(50):
                    if os.path.exists(REC_OUT):
                        break
                    if rec_proc.poll() is not None:
                        err = ""
                        try:
                            with open(ERR_FILE) as ef:
                                err = ef.read().strip()
                        except Exception:
                            pass
                        return self._json({"error": err or "falha ao iniciar gravação"}, 400)
                    time.sleep(0.1)
                else:
                    rec_proc.terminate()
                    return self._json({"error": "timeout ao iniciar gravação"}, 400)
                with open(REC_OUT) as f:
                    actual_file = f.read().strip()
                overlay_proc = subprocess.Popen(
                    ["python3", os.path.join(ROOT, "rec_overlay.py"), str(PORT)],
                    env=os.environ,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with record_lock:
                    record_state['active'] = True
                    record_state['file'] = actual_file
                    record_state['proc'] = rec_proc
                    record_state['overlay'] = overlay_proc
                    record_state['moving'] = moving
                    record_state['output'] = template + '.mp4' if moving else actual_file
                    record_state['job'] = None
                return self._json({"ok": True, "file": actual_file})
            except subprocess.TimeoutExpired:
                return self._json({"error": "Tempo esgotado na seleção"}, 400)
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        if self.path == "/api/record/stop":
            try:
                return self._json(finish_recording())
            except Exception as e:
                return self._json({"error": str(e)}, 400)

        return self._json({"error": "rota desconhecida"}, 404)


def main():
    global NVENC
    if not os.path.isfile(FFMPEG):
        print("ERRO: ffmpeg não encontrado. Instale com: sudo apt install ffmpeg")
        return
    NVENC = has_nvenc()
    print(f"FFmpeg: {FFMPEG}")
    print(f"NVENC (GPU): {'disponível' if NVENC else 'indisponível — usando CPU'}")
    print(f"BenCut rodando em http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
