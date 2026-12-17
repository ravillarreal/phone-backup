# phone-backup

Respalda fotos y videos de un teléfono Android a una PC con Linux por `adb` y los
comprime para guardarlos como recuerdos, ocupando mucho menos espacio.

- Analiza el teléfono y te deja **elegir qué carpetas** respaldar (vienen marcadas
  las recomendadas: cámara, WhatsApp, Telegram, Pictures, Movies).
- **Filtra solo** screenshots, grabaciones de pantalla, miniaturas, papelera y la
  carpeta `Sent` de WhatsApp.
- Copia **de los archivos más grandes a los más chicos**. Si lo interrumpes, sigue
  donde quedó.
- Comprime:
  - **Fotos → AVIF** (unos 80 % menos y se ven igual). Conserva fecha, GPS y
    orientación. Las *fotos en movimiento* (MVIMG) guardan su video aparte como
    `_motion.mp4`.
  - **Videos → AV1**, reducidos a 1080p. Usa la **GPU** (VAAPI) si puede
    codificar AV1, más de 10 veces más rápido. Si no, usa la CPU (SVT-AV1).
    Los videos que ya vienen comprimidos (WhatsApp, etc.) se copian sin tocar.
  - Si comprimir no ahorra al menos un 5 %, se queda el original.
- Te ayuda a **liberar espacio en el teléfono**:
  - borra solo lo que está en la PC con el tamaño exacto, verificado archivo por
    archivo;
  - lista lo pesado que podrías borrar (instaladores, zips de actualizaciones,
    copias viejas de chats…);
  - nunca ofrece la caja fuerte de Xiaomi ni el respaldo actual de WhatsApp.

Lo probé con un Poco X7 Pro (HyperOS), pero debería funcionar con cualquier Android.

## Requisitos

```bash
# Arch
sudo pacman -S android-tools ffmpeg libavif libjxl imagemagick perl-image-exiftool gum
# Debian/Ubuntu
sudo apt install adb ffmpeg libavif-bin libjxl-tools imagemagick libimage-exiftool-perl
```

Python 3.10 o más nuevo. `gum` es opcional: si está instalado, los menús son de
casillas; si no, se elige por números.

En el teléfono hay que activar las **Opciones de desarrollador** (tocar 7 veces
"Versión de HyperOS/MIUI" o "Número de compilación") y activar la **Depuración USB**.

## Uso

```bash
./phone_backup.py            # asistente: analizar → elegir → copiar → liberar → comprimir
```

Comandos sueltos:

```bash
./phone_backup.py pull DCIM/Camera Pictures      # copiar carpetas sin asistente
./phone_backup.py convert                        # comprimir lo ya copiado
./phone_backup.py liberar                        # borrar del teléfono lo ya respaldado
```

Todo queda en `~/PhoneBackup` (se cambia con `--dest`):

```
~/PhoneBackup/
  raw/          originales, con la misma estructura que el teléfono
  compressed/   versión liviana
```

Cuando revises que lo de `compressed/` se ve bien, puedes borrar `raw/`.

### Opciones de compresión

| Opción | Default | Qué hace |
|---|---|---|
| `--encoder gpu\|cpu` | `gpu` | La GPU es mucho más rápida. La CPU deja los archivos ~25 % más chicos |
| `--max-height N` | `1080` | Lado corto máximo de los videos (`0` = no reducir) |
| `--gpu-quality N` | `100` | Calidad AV1 por GPU: menos es mejor calidad y más peso |
| `--crf N` / `--preset N` | `32` / `6` | Calidad y velocidad de SVT-AV1 (CPU) |
| `--photo-format` | `avif` | `jxl` (con pérdida) o `jxl-lossless` (se recupera el JPEG exacto, ~20 % menos) |
| `--avif-quality N` | `65` | Calidad AVIF, de 0 a 100 |
| `--copy-below-mbps N` | `4` | Los videos con menos bitrate que esto se copian sin recomprimir |

Ejemplo: `./phone_backup.py convert --encoder cpu --max-height 0`

## GPU

Usa VAAPI y elige solo el primer dispositivo que pueda codificar AV1:

- AMD RX 7000/9000
- Intel Arc
- Intel Core Ultra

En NVIDIA o en GPUs sin AV1 usa la CPU. Si la GPU falla con un video, ese video
se hace con la CPU.

## Licencia

MIT. Ver [LICENSE](LICENSE).
