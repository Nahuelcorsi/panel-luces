"""La vista del Capsulito: le saca una foto a tu pantalla y se la muestra al cerebro de tu PC (Ollama, con un
modelo que ve imágenes, como gemma3) para que reaccione a lo que estás haciendo de verdad.

Todo queda en tu casa: la foto va de la memoria directo a Ollama y no se guarda en ningún lado.
Mira cuando cambiás de ventana (a los 3 segundos) y, si no, cada MIRAR_SEG. Nunca dos a la vez.
Configuración en capsulito.txt (OLLAMA=..., MODELO=..., MIRAR=no para apagarla).
"""
import base64
import ctypes
import json
import random
import struct
import time
import urllib.request
import zlib
from ctypes import wintypes

MIRAR_SEG = 40        # cada cuánto mira aunque no cambies de ventana
ANCHO_FOTO = 768      # la foto se achica a este ancho (alcanza para entender y es más rápido)

PEDIDO = """Sos el Licenciado Capsulito, un robotito de escritorio tierno y enérgico que acompaña a Nahuel.
Esta es una foto de la pantalla de Nahuel ahora mismo. Mirala y reaccioná a lo que está haciendo.
Contestá SOLO con un JSON así:
{"que_ve": "qué está haciendo, en 3 a 6 palabras",
 "emocion": una de "feliz", "sorprendido", "pensando", "enamorado", "triste", "enojado", "guino", "neutral",
 "movimiento": uno de "bailar", "saltar", "ladear", "temblar", "estirar", "nada",
 "simbolo": uno o dos caracteres que floten sobre su cabeza (por ejemplo ? ! ♪ ♥ ★ $ ⚡ 🔥 😂 💡 🎮 🎬),
 "frase": "algo cortito que diría, máximo 8 palabras"}
Si hay música o video musical: bailar. Si programa o lee mucho texto: pensando con ?. Si juega: sorprendido o saltar.
Si ve algo lindo o gracioso: enamorado o feliz. Sé expresivo y variado."""

EMOCIONES = {"feliz", "sorprendido", "pensando", "enamorado", "triste", "enojado", "guino", "neutral"}
MOVIMIENTOS = {"bailar", "saltar", "ladear", "temblar", "estirar", "nada"}


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def foto_png():
    """PNG (bytes) de la pantalla donde está la ventana de adelante, achicada a ANCHO_FOTO."""
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    for f in (user32.GetDC, user32.GetForegroundWindow, user32.MonitorFromWindow, gdi32.CreateCompatibleDC,
              gdi32.CreateCompatibleBitmap, gdi32.SelectObject):
        f.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.StretchBlt.argtypes = [ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_void_p] + [ctypes.c_int] * 4 + [wintypes.DWORD]
    gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

    info = MONITORINFO(ctypes.sizeof(MONITORINFO))
    monitor = user32.MonitorFromWindow(user32.GetForegroundWindow(), 2)   # MONITOR_DEFAULTTONEAREST
    user32.GetMonitorInfoW(monitor, ctypes.byref(info))
    r = info.rcMonitor
    w, h = r.right - r.left, r.bottom - r.top
    ancho = min(ANCHO_FOTO, w)
    alto = max(1, h * ancho // w)

    pantalla = user32.GetDC(None)
    dc = gdi32.CreateCompatibleDC(pantalla)
    bmp = gdi32.CreateCompatibleBitmap(pantalla, ancho, alto)
    viejo = gdi32.SelectObject(dc, bmp)
    gdi32.SetStretchBltMode(dc, 4)   # HALFTONE: se achica lindo
    gdi32.StretchBlt(dc, 0, 0, ancho, alto, pantalla, r.left, r.top, w, h, 0x00CC0020)   # SRCCOPY
    cab = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), ancho, -alto, 1, 32, 0, 0, 0, 0, 0, 0)
    crudo = ctypes.create_string_buffer(ancho * alto * 4)
    gdi32.GetDIBits(dc, bmp, 0, alto, crudo, ctypes.byref(cab), 0)
    gdi32.SelectObject(dc, viejo)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(dc)
    user32.ReleaseDC(None, pantalla)

    bgra = crudo.raw
    filas = bytearray()
    paso = ancho * 4
    for y in range(alto):
        fila = bgra[y * paso:(y + 1) * paso]
        rgb = bytearray(ancho * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = fila[2::4], fila[1::4], fila[0::4]
        filas += b"\x00" + rgb

    def trozo(tipo, datos):
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + trozo(b"IHDR", struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0))
            + trozo(b"IDAT", zlib.compress(bytes(filas), 6)) + trozo(b"IEND", b""))


def preguntar(ollama, modelo, png):
    cuerpo = json.dumps({"model": modelo, "prompt": PEDIDO, "images": [base64.b64encode(png).decode()],
                         "format": "json", "stream": False, "keep_alive": "30m",
                         "options": {"temperature": 0.9, "num_predict": 160}}).encode()
    req = urllib.request.Request(ollama.rstrip("/") + "/api/generate", cuerpo, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        texto = json.loads(r.read())["response"]
    d = json.loads(texto)
    emo = str(d.get("emocion", "feliz")).lower().replace("ñ", "n")
    mov = str(d.get("movimiento", "nada")).lower()
    return {"que_ve": str(d.get("que_ve", ""))[:80], "emocion": emo if emo in EMOCIONES else "feliz",
            "movimiento": mov if mov in MOVIMIENTOS else "nada", "simbolo": str(d.get("simbolo", "") or "")[:3],
            "frase": str(d.get("frase", ""))[:80]}


def mirar_siempre(sentidos, ollama, modelo):
    """Hilo: mira cuando cambiás de ventana o cada MIRAR_SEG, y deja la reacción en sentidos.estado["vista"]."""
    ultima, ventana_antes, cambio = 0.0, None, 0.0
    errores = 0
    while True:
        time.sleep(1)
        try:
            ahora = time.time()
            ventana = ctypes.windll.user32.GetForegroundWindow()
            if ventana != ventana_antes:
                ventana_antes, cambio = ventana, ahora
            nueva = cambio > ultima and ahora - cambio > 3
            if sentidos.estado.get("quieto", 0) > 120 or not (nueva or ahora - ultima > MIRAR_SEG):
                continue   # si no estás, no mira
            ultima = ahora
            reaccion = preguntar(ollama, modelo, foto_png())
            reaccion["id"] = int(ahora * 1000) + random.randint(0, 999)
            sentidos.estado["vista"] = reaccion
            errores = 0
        except Exception as e:   # Ollama apagado o lento: espera más la próxima
            errores += 1
            sentidos.estado["vista_error"] = str(e)[:120]
            time.sleep(min(300, 20 * errores))
