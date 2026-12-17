#!/usr/bin/env python3
"""Respaldo del teléfono Android por adb + compresión para archivo de recuerdos.

Uso normal (asistente interactivo):
  ./phone_backup.py

  1. analiza todo el teléfono
  2. te deja elegir qué carpetas respaldar (las recomendadas vienen marcadas)
  3. te muestra archivos/carpetas pesadas que podrías borrar del teléfono
  4. copia lo elegido a la PC, de los archivos más grandes a los más chicos
  5. comprime: fotos -> AVIF, videos -> AV1 1080p (conserva fecha, GPS, fotos en movimiento)

Todo se puede interrumpir con Ctrl+C y retomar después: lo ya hecho se salta.

Modo manual:
  ./phone_backup.py pull DCIM/Camera "Pictures/Telegram"
  ./phone_backup.py convert [--photo-format jxl] [--max-height 0]
  ./phone_backup.py liberar     # borrar del teléfono lo ya respaldado + screenshots, etc.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

SDCARD = "/sdcard"
MEDIASTORE_ROOT = "/storage/emulated/0"
DEFAULT_DEST = Path.home() / "PhoneBackup"
HEAVY_FILE = 50 * 1024**2     # archivos sueltos desde este tamaño se listan como "pesados"
HEAVY_DIR = 20 * 1024**2      # carpetas filtradas desde este tamaño se listan para borrar
MIN_GROUP = 1 * 1024**2       # carpetas más chicas no se muestran en el menú

IMAGE_EXT = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".dng"}
VIDEO_EXT = {".mp4", ".mov", ".3gp", ".mkv", ".webm", ".m4v"}

# Nunca se respalda lo que matchee esto (ruta relativa a /sdcard)
EXCLUDE = re.compile(
    r"(^|/)\.|"                                   # ocultos: .thumbnails, .trashed, .Statuses...
    r"(^|/)(Screenshots?|ScreenRecorder|ScreenRecordings?|Screen ?recordings?)(/|$)|"
    r"(^|/)Screenshot[_ -]|"                       # screenshots sueltos
    r"(^|/)Sent(/|$)|"                             # copias de lo que enviaste por WhatsApp
    r"^Android/(data|obb)/",
    re.IGNORECASE,
)
# Carpetas que vienen marcadas por defecto
RECOMMENDED = re.compile(
    r"^(DCIM|Pictures|Movies)(/|$)|"
    r"/WhatsApp (Images|Video)$|"
    r"/Telegram (Images|Video)$",
)
# Nunca se ofrece borrar esto
PROTECTED = re.compile(
    r"(^|/)\.safebox(/|$)|"                                   # caja fuerte de Xiaomi
    r"^Android/media/com\.whatsapp/WhatsApp/(Databases/msgstore\.db\.crypt\d+$|Backups/)",
)
JUNK_EXT = {".exe", ".apk", ".apks", ".xapk", ".zip", ".rar", ".7z", ".iso", ".img", ".tgz",
            ".msi", ".bin", ".obb"}


# ================================================================ util
def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def adb_shell(cmd: str) -> str:
    return subprocess.run(["adb", "shell", cmd], capture_output=True, text=True,
                          errors="replace", stdin=subprocess.DEVNULL).stdout


def require_device():
    if not shutil.which("adb"):
        sys.exit("Falta adb: sudo pacman -S android-tools")
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True,
                         stdin=subprocess.DEVNULL).stdout
    lines = [l for l in out.splitlines()[1:] if l.strip()]
    if not lines:
        sys.exit("No hay teléfono conectado. Conéctalo por USB y activa la depuración USB.")
    if any("unauthorized" in l for l in lines):
        sys.exit("El teléfono no autorizó esta PC: acepta el aviso 'Permitir depuración USB'.")


def scan_phone(sub: str = ""):
    """[(size, mtime, relpath)] de todos los archivos (sin Android/data ni obb)."""
    root = f"{SDCARD}/{sub.strip('/')}".rstrip("/") + "/"
    cmd = (f"find {shlex.quote(root)} \\( -path {SDCARD}/Android/data -o -path {SDCARD}/Android/obb \\) "
           f"-prune -o -type f -print0 | xargs -0 stat -c '%s\t%Y\t%n' 2>/dev/null")
    files = []
    for line in adb_shell(cmd).splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        rel = re.sub(r"^/sdcard/+", "", parts[2])
        files.append((int(parts[0]), int(parts[1]), rel))
    return files


def group_of(rel: str) -> str:
    """Carpeta "lógica" a la que pertenece un archivo (lo que se ofrece en el menú)."""
    parts = rel.split("/")[:-1]
    if not parts:
        return "(archivos sueltos en la raíz)"
    if parts[:2] == ["Android", "media"]:
        if "Media" in parts:
            i = parts.index("Media")
            return "/".join(parts[: i + 2])
        return "/".join(parts[:5])
    return "/".join(parts[:2])


def excluded_dir(rel: str):
    """Carpeta que hizo que este archivo se filtre (o None si es un archivo suelto)."""
    parts = rel.split("/")
    for i in range(1, len(parts)):
        d = "/".join(parts[:i])
        if EXCLUDE.search(d + "/"):
            return d
    return None


def tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def choose(header: str, items: list[str], selected: list[str]) -> list[str]:
    """Menú de selección múltiple (gum si hay terminal, si no por números)."""
    if not items:
        return []
    if tty() and shutil.which("gum"):
        cmd = ["gum", "choose", "--no-limit", "--height", "25", "--header", header,
               "--cursor-prefix", "[ ] ", "--selected-prefix", "[x] ", "--unselected-prefix", "[ ] "]
        safe_sel = [s for s in selected if "," not in s]
        if safe_sel:
            cmd += ["--selected", ",".join(safe_sel)]
        r = subprocess.run(cmd + items, stdout=subprocess.PIPE, text=True)
        if r.returncode not in (0, 1):
            sys.exit("Cancelado.")
        return [l for l in r.stdout.splitlines() if l]
    print(header)
    for i, it in enumerate(items, 1):
        print(f"  {'*' if it in selected else ' '} {i:>3}. {it}")
    ans = input("Números separados por espacio (rangos 1-5), Enter = los marcados con *, "
                "'0' = ninguno: ").strip()
    if not ans:
        return list(selected)
    picked = []
    for tok in ans.replace(",", " ").split():
        if tok == "0":
            return []
        a, _, b = tok.partition("-")
        for k in range(int(a), int(b or a) + 1):
            if 1 <= k <= len(items):
                picked.append(items[k - 1])
    return picked


def confirm(msg: str, default: bool = True) -> bool:
    if tty() and shutil.which("gum"):
        cmd = ["gum", "confirm", msg, "--affirmative", "Sí", "--negative", "No"]
        if not default:
            cmd.append("--default=false")
        return subprocess.run(cmd).returncode == 0
    ans = input(f"{msg} [{'S/n' if default else 's/N'}] ").strip().lower()
    return default if not ans else ans in ("s", "si", "sí", "y", "yes")


# ================================================================ pull
def pull_files(files: list, dest: Path):
    """files: [(size, mtime, rel)]. Copia de mayor a menor, retomable."""
    raw = dest / "raw"
    order = sorted(files, reverse=True)
    total = sum(f[0] for f in order)
    done = copied = 0
    errors = []
    for i, (size, mtime, rel) in enumerate(order, 1):
        local = raw / rel
        done += size
        if local.exists() and local.stat().st_size == size:
            continue
        local.parent.mkdir(parents=True, exist_ok=True)
        tmp = local.with_name(local.name + ".part")
        print(f"[{i}/{len(order)}  {human(done)}/{human(total)}] {human(size):>9}  {rel}", flush=True)
        r = subprocess.run(["adb", "pull", "-a", f"{SDCARD}/{rel}", str(tmp)],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size != size:
            errors.append(rel)
            print(f"   ERROR copiando: {r.stderr.strip()}", file=sys.stderr)
            tmp.unlink(missing_ok=True)
            continue
        os.utime(tmp, (mtime, mtime))
        tmp.rename(local)
        copied += 1
    print(f"\nCopia lista: {copied} archivos nuevos en {raw}"
          + (f" — {len(errors)} con error (vuelve a correr para reintentar)" if errors else ""))


def cmd_pull(a):
    require_device()
    files = []
    for folder in a.folders:
        files += [f for f in scan_phone(folder) if not EXCLUDE.search(f[2])]
    pull_files(files, a.dest)


# ================================================================ convert
def split_motion_photo(data: bytes):
    """Fotos en movimiento (MVIMG): JPEG + MP4 pegado al final. Devuelve el offset del MP4."""
    head = data[:300_000]
    if b"MotionPhoto" not in head and b"MicroVideo" not in head:
        return None
    pos = data.find(b"ftyp", 1000)
    if pos < 4:
        return None
    start = pos - 4
    if not 8 <= int.from_bytes(data[start:pos], "big") <= 64:
        return None
    return start


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} falló: {r.stderr.strip()[-500:]}")


def copy_meta(src: Path, dst: Path):
    run(["exiftool", "-q", "-q", "-overwrite_original", "-tagsFromFile", str(src),
         "-all:all", "-unsafe", "--Orientation", str(dst)])


def keep_times(src: Path, dst: Path):
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))


def finish(src: Path, tmp: Path, out: Path) -> tuple[int, int]:
    """Si comprimir no ahorra al menos 5 %, guarda el original tal cual."""
    insize = src.stat().st_size
    if tmp.stat().st_size >= insize * 0.95:
        tmp.unlink()
        out = out.with_suffix(src.suffix)
        shutil.copy2(src, out)
    else:
        tmp.rename(out)
    keep_times(src, out)
    return insize, out.stat().st_size


def convert_image(src: Path, out_base: Path, a) -> tuple[int, int]:
    ext = ".avif" if a.photo_format == "avif" else ".jxl"
    out = out_base.with_suffix(ext)
    tmp = out.with_name(out.stem + ".tmp" + ext)
    extra = 0
    with tempfile.TemporaryDirectory() as td:
        source = src
        if src.suffix.lower() in (".jpg", ".jpeg"):
            data = src.read_bytes()
            cut = split_motion_photo(data)
            if cut:
                mp4 = out_base.with_name(out_base.stem + "_motion.mp4")
                mp4.write_bytes(data[cut:])
                keep_times(src, mp4)
                extra = mp4.stat().st_size
                source = Path(td) / "still.jpg"
                source.write_bytes(data[:cut])
        elif src.suffix.lower() in (".heic", ".heif", ".webp", ".dng"):
            source = Path(td) / "img.png"
            run(["magick", str(src), "-auto-orient", str(source)])

        if a.photo_format == "avif":
            run(["avifenc", "-q", str(a.avif_quality), "-s", "6", "-j", "4",
                 str(source), str(tmp)])
        elif a.photo_format == "jxl-lossless":
            run(["cjxl", str(source), str(tmp), "-e", "7", "--lossless_jpeg=1", "--quiet"])
        else:
            run(["cjxl", str(source), str(tmp), "-d", str(a.jxl_distance), "-e", "7",
                 "--lossless_jpeg=0", "--quiet"])
        copy_meta(src, tmp)
    i, o = finish(src, tmp, out)
    return i, o + extra


def probe(src: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                        "-show_streams", str(src)], capture_output=True, text=True)
    return json.loads(r.stdout or "{}")


def convert_video(src: Path, out_base: Path, a) -> tuple[int, int]:
    info = probe(src)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    br = int(info.get("format", {}).get("bit_rate", 0) or 0)
    if v is None or (br and br < a.copy_below_mbps * 1_000_000):
        out = out_base.with_suffix(src.suffix)   # ya viene comprimido (WhatsApp, etc.)
        shutil.copy2(src, out)
        return src.stat().st_size, out.stat().st_size
    out = out_base.with_suffix(".mp4")
    tmp = out.with_name(out.stem + ".tmp.mp4")
    vf = []
    if a.max_height:
        m = a.max_height  # limita el lado corto: sirve para videos horizontales y verticales
        vf = ["-vf", f"scale='if(gte(iw,ih),-2,min(iw,{m}))':'if(gte(iw,ih),min(ih,{m}),-2)'"
                     f":flags=lanczos"]
    common_out = ["-c:a", "libopus", "-b:a", "128k",
                  "-map_metadata", "0", "-movflags", "+faststart+use_metadata_tags", str(tmp)]
    cpu = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-map", "0:v:0", "-map", "0:a?", *vf,
           "-c:v", "libsvtav1", "-preset", str(a.preset), "-crf", str(a.crf),
           "-pix_fmt", "yuv420p10le", "-g", "240", *common_out]
    attempts = [cpu]
    dev = gpu_device() if a.encoder == "gpu" else None
    if dev:
        # decodifica en CPU (respeta la rotación), codifica AV1 en la GPU
        hwfmt = "p010" if "10" in (v.get("pix_fmt") or "") else "nv12"
        chain = (vf[1] + "," if vf else "") + f"format={hwfmt},hwupload"
        gpu = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-vaapi_device", dev,
               "-i", str(src), "-map", "0:v:0", "-map", "0:a?", "-vf", chain,
               "-c:v", "av1_vaapi", "-rc_mode", "CQP", "-global_quality:v", str(a.gpu_quality),
               *common_out]
        attempts = [gpu, cpu]
    for k, cmd in enumerate(attempts):
        try:
            run(cmd)
            break
        except Exception as e:
            tmp.unlink(missing_ok=True)
            if k == len(attempts) - 1:
                raise
            print(f"  (GPU falló con {src.name}, uso CPU: {str(e)[:120]})", file=sys.stderr)
    return finish(src, tmp, out)


_GPU = []


def gpu_device():
    """Primer render node que puede codificar AV1 por VAAPI (prefiere AMD, después Intel)."""
    if _GPU:
        return _GPU[0]
    found = None
    nodes = sorted(Path("/dev/dri").glob("renderD*"),
                   key=lambda n: (Path(f"/sys/class/drm/{n.name}/device/vendor").read_text().strip()
                                  != "0x1002") if Path(f"/sys/class/drm/{n.name}/device/vendor").exists() else True)
    for n in nodes:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-vaapi_device", str(n),
                            "-f", "lavfi", "-i", "testsrc2=size=640x480:duration=0.2",
                            "-vf", "format=nv12,hwupload", "-c:v", "av1_vaapi", "-f", "null", "-"],
                           capture_output=True)
        if r.returncode == 0:
            found = str(n)
            break
    _GPU.append(found)
    return found


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)


def cmd_convert(a):
    for tool in ("ffmpeg", "avifenc" if a.photo_format == "avif" else "cjxl", "exiftool"):
        if not shutil.which(tool):
            sys.exit(f"Falta {tool}.")
    raw, dst = a.dest / "raw", a.dest / "compressed"
    if not raw.exists():
        sys.exit(f"No existe {raw}. Primero copia algo del teléfono.")
    imgs, vids, others = [], [], []
    for src in raw.rglob("*"):
        if not src.is_file() or src.name.endswith(".part"):
            continue
        out_base = dst / src.relative_to(raw)
        stem = glob_escape(out_base.stem)
        for old in out_base.parent.glob(stem + ".tmp.*"):
            old.unlink()  # restos de una corrida interrumpida
        if any(out_base.parent.glob(stem + ".*")):
            continue      # ya convertido
        ext = src.suffix.lower()
        (imgs if ext in IMAGE_EXT else vids if ext in VIDEO_EXT else others).append((src, out_base))
    for lst in (imgs, vids):
        lst.sort(key=lambda t: t[0].stat().st_size, reverse=True)
    print(f"Por procesar: {len(vids)} videos, {len(imgs)} fotos, {len(others)} otros (se copian igual).")
    if not (imgs or vids or others):
        print("Nada nuevo que convertir.")
        return

    tot = {"in": 0, "out": 0, "err": 0}

    def report(tag, src, i, o):
        tot["in"] += i
        tot["out"] += o
        pct = 100 * (1 - o / i) if i else 0
        print(f"{tag} {human(i):>9} → {human(o):>9}  (-{pct:4.1f}%)  {src.relative_to(raw)}", flush=True)

    for src, out_base in others:
        out_base.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out_base)
        tot["in"] += src.stat().st_size
        tot["out"] += src.stat().st_size

    def img_job(t):
        t[1].parent.mkdir(parents=True, exist_ok=True)
        return convert_image(t[0], t[1], a)

    # Fotos en paralelo mientras los videos van de a uno (SVT-AV1 ya usa varios núcleos)
    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = {ex.submit(img_job, t): t for t in imgs}
        for n, (src, out_base) in enumerate(vids, 1):
            out_base.parent.mkdir(parents=True, exist_ok=True)
            try:
                report(f"[video {n}/{len(vids)}]", src, *convert_video(src, out_base, a))
            except Exception as e:
                tot["err"] += 1
                print(f"  ERROR {src.name}: {e}", file=sys.stderr)
        for n, f in enumerate(cf.as_completed(futs), 1):
            src = futs[f][0]
            try:
                report(f"[foto {n}/{len(imgs)}]", src, *f.result())
            except Exception as e:
                tot["err"] += 1
                print(f"  ERROR {src.name}: {e}", file=sys.stderr)

    if tot["in"]:
        print(f"\nTotal: {human(tot['in'])} → {human(tot['out'])}  "
              f"(ahorro {100 * (1 - tot['out'] / tot['in']):.1f}%)")
    if tot["err"]:
        print(f"{tot['err']} archivos con error (los originales siguen en raw/).")
    print("Resultado en", dst)


# ================================================================ asistente
def delete_on_phone(paths: list[str], dirs: list[str]):
    for p in paths + dirs:
        ms = f"{MEDIASTORE_ROOT}/{p}".replace("'", "''")
        where = f"_data LIKE '{ms}/%'" if p in dirs else f"_data='{ms}'"
        # quitar de la galería (MediaStore) y después borrar el archivo
        adb_shell(f"content delete --uri content://media/external/file --where {shlex.quote(where)}")
        adb_shell(f"rm -rf {shlex.quote(f'{SDCARD}/{p}')}")
        print(f"  borrado: {p}")


def wizard(a):
    require_device()
    model = adb_shell("getprop ro.product.model").strip()
    print(f"Analizando el teléfono {model}… (unos segundos)")
    files = scan_phone()
    total = sum(f[0] for f in files)
    print(f"{len(files)} archivos, {human(total)} en almacenamiento interno.\n")

    # ---- agrupar
    groups = defaultdict(lambda: [0, 0, []])        # nombre -> [bytes, n, files] (sin filtrados)
    filtered = defaultdict(lambda: [0, 0])          # carpeta filtrada -> [bytes, n]
    for f in files:
        if EXCLUDE.search(f[2]):
            d = excluded_dir(f[2])
            if d:
                filtered[d][0] += f[0]
                filtered[d][1] += 1
            continue
        g = groups[group_of(f[2])]
        g[0] += f[0]
        g[1] += 1
        g[2].append(f)

    # ---- 1. elegir carpetas
    names = sorted((n for n, g in groups.items() if g[0] >= MIN_GROUP),
                   key=lambda n: groups[n][0], reverse=True)
    label = {n: f"{human(groups[n][0]):>9}  {groups[n][1]:>6} arch   {n}" for n in names}
    sel_file = a.dest / "seleccion.json"
    try:
        prev = set(json.loads(sel_file.read_text()))
    except Exception:
        prev = None
    pre = [label[n] for n in names if (n in prev if prev is not None else RECOMMENDED.search(n))]
    skipped = sum(fb for fb, _ in filtered.values())
    print(f"Ya se filtran automáticamente {human(skipped)} de screenshots, grabaciones de pantalla, "
          f"miniaturas, papelera y 'Sent' de WhatsApp.")
    print("Marcadas por defecto: " + ("tu selección anterior." if prev is not None else
                                      "cámara, fotos/videos de apps y WhatsApp/Telegram."))
    picked = choose("Elige qué respaldar (espacio = marcar, enter = aceptar):",
                    [label[n] for n in names], pre)
    chosen = [n for n in names if label[n] in picked]
    if not chosen:
        print("No elegiste nada.")
    else:
        a.dest.mkdir(parents=True, exist_ok=True)
        sel_file.write_text(json.dumps(chosen, indent=1, ensure_ascii=False))
        for n in chosen:
            print(f"  ✓ {human(groups[n][0]):>9}  {n}")

    if chosen:
        # ---- 2. copiar
        sel = [f for n in chosen for f in groups[n][2]]
        need = sum(f[0] for f in sel)
        have = sum(f[0] for f in sel if on_pc(a.dest, f))
        free = shutil.disk_usage(a.dest).free
        print(f"\nSelección: {len(sel)} archivos, {human(need)} "
              f"({human(have)} ya copiados antes). Libre en disco: {human(free)}.")
        if need - have > free * 0.9:
            sys.exit("No hay espacio suficiente en el disco.")
        copied = confirm(f"¿Copiar a {a.dest / 'raw'}? (de los más grandes a los más chicos)")
        if copied:
            pull_files(sel, a.dest)
    else:
        copied = False

    # ---- 3. liberar espacio en el teléfono
    if free_space(a, files):
        files = scan_phone()
    cleanup(a, files)

    # ---- 4. comprimir
    if copied or (a.dest / "raw").exists():
        print("\nCompresión: fotos → AVIF (calidad 65), videos → AV1 1080p por GPU.")
        print("Puede tardar un par de horas. Ctrl+C para pausar; "
              "al volver a correr sigue donde quedó.")
        if confirm("¿Comprimir ahora?"):
            cmd_convert(a)
        else:
            print(f"Cuando quieras: {sys.argv[0]} convert")


def on_pc(dest: Path, f) -> bool:
    p = dest / "raw" / f[2]
    return p.exists() and p.stat().st_size == f[0]


def filtered_dirs(files):
    filtered = defaultdict(lambda: [0, 0])
    for f in files:
        if EXCLUDE.search(f[2]):
            d = excluded_dir(f[2])
            if d:
                filtered[d][0] += f[0]
                filtered[d][1] += 1
    return filtered


def delete_files(paths: list[str]):
    """Borra muchos archivos del teléfono en lotes (galería + archivo)."""
    for i in range(0, len(paths), 200):
        chunk = paths[i:i + 200]
        ms = ",".join("'" + f"{MEDIASTORE_ROOT}/{p}".replace("'", "''") + "'" for p in chunk)
        adb_shell("content delete --uri content://media/external/file --where "
                  + shlex.quote(f"_data IN ({ms})"))
        adb_shell("rm -f " + " ".join(shlex.quote(f"{SDCARD}/{p}") for p in chunk))
        print(f"\r  borrando… {min(i + 200, len(paths))}/{len(paths)}", end="", flush=True)
    print()


def free_space(a, files) -> bool:
    """Ofrece borrar del teléfono lo que ya está verificado en la PC + lo filtrado."""
    backed = defaultdict(list)
    pending = defaultdict(int)
    for f in files:
        if EXCLUDE.search(f[2]):
            continue
        g = group_of(f[2])
        if on_pc(a.dest, f):
            backed[g].append(f)
        else:
            pending[g] += 1
    filtered = {d: v for d, v in filtered_dirs(files).items()
                if v[0] >= MIN_GROUP and not PROTECTED.search(d + "/")}
    if not backed and not filtered:
        return False

    print("\nLIBERAR ESPACIO EN EL TELÉFONO")
    print("Solo se borra lo que está en la PC con el mismo tamaño exacto (verificado archivo por archivo).")
    gnames = sorted(backed, key=lambda g: sum(f[0] for f in backed[g]), reverse=True)
    glabel = {g: f"{human(sum(f[0] for f in backed[g])):>9}  {len(backed[g]):>6} arch   {g}"
                 + (f"   (+{pending[g]} sin copiar, esos no se tocan)" if pending[g] else "")
              for g in gnames}
    pg = choose("Borrar del teléfono lo que YA está respaldado (espacio = marcar):",
                [glabel[g] for g in gnames], [])
    fnames = sorted(filtered, key=lambda d: filtered[d][0], reverse=True)
    flabel = {d: f"{human(filtered[d][0]):>9}  {filtered[d][1]:>6} arch   {d}   (no respaldado)"
              for d in fnames}
    pf = choose("Borrar también lo ignorado: screenshots, grabaciones, 'Sent', miniaturas… (espacio = marcar):",
                [flabel[d] for d in fnames], [])
    del_files = [f[2] for g in gnames if glabel[g] in pg for f in backed[g]]
    del_dirs = [d for d in fnames if flabel[d] in pf]
    size = (sum(f[0] for g in gnames if glabel[g] in pg for f in backed[g])
            + sum(filtered[d][0] for d in del_dirs))
    if not del_files and not del_dirs:
        return False
    print(f"\nSe van a BORRAR del teléfono {len(del_files)} archivos respaldados y "
          f"{len(del_dirs)} carpetas ignoradas: {human(size)} en total.")
    print("  • Es permanente: no pasa por la papelera de la Galería.")
    print("  • Si tienes sincronización con Xiaomi Cloud o Google Fotos que borra en la nube "
          "lo que borras en el teléfono, desactívala antes.")
    print(f"  • La única copia de lo respaldado quedará en {a.dest / 'raw'}: no lo borres sin "
          "revisar 'compressed/' primero.")
    if not (confirm("¿Borrar?", default=False) and
            confirm(f"Seguro? Se liberan {human(size)} del teléfono.", default=False)):
        print("No se borró nada.")
        return False
    if del_files:
        delete_files(del_files)
    if del_dirs:
        delete_on_phone([], del_dirs)
    print(f"Listo: {human(size)} liberados.")
    return True


def cmd_free(a):
    require_device()
    print("Analizando el teléfono…")
    files = scan_phone()
    if free_space(a, files):
        files = scan_phone()
    cleanup(a, files)


def cleanup(a, files):
    filtered = filtered_dirs(files)
    cands = []  # (bytes, label, kind, path)
    for d, (b, n) in filtered.items():
        if b >= HEAVY_DIR and not PROTECTED.search(d + "/"):
            cands.append((b, f"{human(b):>9}  [carpeta, {n} arch]  {d}", "dir", d))
    for f in files:
        size, _, rel = f
        if size < HEAVY_FILE or rel.startswith("DCIM/Camera/") or PROTECTED.search(rel):
            continue
        d = excluded_dir(rel) if EXCLUDE.search(rel) else None
        if d and filtered[d][0] >= HEAVY_DIR:
            continue  # ya aparece como carpeta
        ext = Path(rel).suffix.lower()
        why = ("✓ ya en la PC" if on_pc(a.dest, f) else
               "instalador/comprimido" if ext in JUNK_EXT else
               "copia vieja de chats de WhatsApp" if "/WhatsApp/Databases/" in rel else
               "descarga" if rel.startswith("Download/") else "")
        cands.append((size, f"{human(size):>9}  {rel}" + (f"   ({why})" if why else ""), "file", rel))
    cands.sort(reverse=True)
    if not cands:
        return
    print(f"\nCosas pesadas en el teléfono ({human(sum(c[0] for c in cands))} entre todas). "
          "Puedes borrar las que no quieras. La cámara, la caja fuerte (.safebox) y el respaldo "
          "actual de WhatsApp nunca aparecen aquí.")
    dl = choose("¿Borrar algo del TELÉFONO? (espacio = marcar, enter sin marcar = nada):",
                [c[1] for c in cands], [])
    dl = [c for c in cands if c[1] in dl]
    if not dl:
        return
    print("\nSe van a BORRAR del teléfono (no se puede deshacer):")
    for c in dl:
        print("   ", c[1])
    if confirm(f"¿Borrar {len(dl)} elementos ({human(sum(c[0] for c in dl))})?", default=False):
        delete_on_phone([c[3] for c in dl if c[2] == "file"],
                        [c[3] for c in dl if c[2] == "dir"])


# ================================================================ main
def add_convert_opts(p):
    p.add_argument("--photo-format", choices=["avif", "jxl", "jxl-lossless"], default="avif",
                   help="avif (default), jxl (con pérdida), jxl-lossless (reversible, ~20%% menos)")
    p.add_argument("--avif-quality", type=int, default=65, help="0-100 (default 65)")
    p.add_argument("--jxl-distance", type=float, default=1.0, help="1.0 = visualmente igual")
    p.add_argument("--encoder", choices=["gpu", "cpu"], default="gpu",
                   help="gpu = AV1 por hardware, ~10x más rápido (default); cpu = SVT-AV1, ~25%% más chico")
    p.add_argument("--gpu-quality", type=int, default=100,
                   help="calidad AV1 por GPU, menor = mejor y más pesado (default 100)")
    p.add_argument("--crf", type=int, default=32, help="calidad AV1, menor = mejor (default 32)")
    p.add_argument("--preset", type=int, default=6, help="velocidad SVT-AV1 0-13, menor = más lento/mejor")
    p.add_argument("--max-height", type=int, default=1080,
                   help="lado corto máximo de los videos (default 1080, 0 = no reducir)")
    p.add_argument("--copy-below-mbps", type=float, default=4.0,
                   help="videos con menos bitrate se copian sin recomprimir (default 4)")
    p.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) // 4),
                   help="fotos en paralelo")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dest", type=Path, default=DEFAULT_DEST,
                   help=f"carpeta de respaldo (default {DEFAULT_DEST})")
    add_convert_opts(p)
    sub = p.add_subparsers(dest="cmd")
    pp = sub.add_parser("pull", help="copiar carpetas sin asistente")
    pp.add_argument("folders", nargs="+", help="rutas relativas a /sdcard, ej. DCIM/Camera")
    add_convert_opts(sub.add_parser("convert", help="comprimir lo ya copiado"))
    sub.add_parser("liberar", help="borrar del teléfono lo ya respaldado y lo pesado")
    a = p.parse_args()
    try:
        {"pull": cmd_pull, "convert": cmd_convert, "liberar": cmd_free, None: wizard}[a.cmd](a)
    except KeyboardInterrupt:
        print("\nPausado. Vuelve a correr el comando para seguir donde quedó.")


if __name__ == "__main__":
    main()
