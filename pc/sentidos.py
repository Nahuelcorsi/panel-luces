"""Los sentidos del Capsulito en el proyector: qué pasa en esta PC, mirado varias veces por segundo.

Lo usa amigo_pc.py para responder /proyector/estado, que la cara del proyector (proyector/vivo.js) consulta
todo el tiempo. Todo queda en la PC: no se manda a ningún lado. Mira:
  - dónde está el mouse, comparado con la pantalla del proyector (para que los ojos lo sigan) y qué tan rápido va;
  - cuánto estás tecleando (toques sin mover el mouse) y hace cuánto no tocás nada;
  - qué programa tenés adelante (con la misma lista que ojo_pc.py) y si Spotify está sonando;
  - y, con vista.py, qué hay de verdad en tu pantalla (lo mira el cerebro de tu PC, Ollama).
Fuera de Windows devuelve todo quieto, para poder probar la página en otro lado.
"""
import ctypes
import os
import threading
import time
from collections import deque

try:
    from ctypes import wintypes
    import ojo_pc
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    WINDOWS = True
except (ImportError, AttributeError, OSError):
    WINDOWS = False

def leer_config():
    """capsulito.txt (al lado de este archivo): líneas CLAVE=valor."""
    config = {}
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "capsulito.txt"), encoding="utf-8-sig") as f:
            for linea in f:
                if "=" in linea:
                    k, v = linea.split("=", 1)
                    config[k.strip().upper()] = v.strip()
    except OSError:
        pass
    return config


QUIETO = {"mx": 0, "my": 0.6, "mvel": 0, "teclas": 0, "quieto": 0, "categoria": "", "app": "", "musica": False}


class Sentidos:
    def __init__(self):
        self.estado = dict(QUIETO)
        self.toques = deque()      # momentos en que hubo teclado (o clic) sin mover el mouse
        self.proyector = None      # (izq, arriba, der, abajo) de la pantalla de más arriba
        if WINDOWS:
            try:
                user32.SetProcessDPIAware()   # coordenadas reales, igual que capsulito.exe
            except OSError:
                pass
            threading.Thread(target=self._rapido, daemon=True).start()
            threading.Thread(target=self._lento, daemon=True).start()
            config = leer_config()
            if config.get("MIRAR", "si").lower() != "no":
                import vista
                threading.Thread(target=vista.mirar_siempre, daemon=True,
                                 args=(self, config.get("OLLAMA", "http://localhost:11434"), config.get("MODELO", "gemma3:12b"))).start()

    # --- cada 50 ms: mouse y teclado ---
    def _rapido(self):
        info = ojo_pc.LASTINPUTINFO(ctypes.sizeof(ojo_pc.LASTINPUTINFO))
        punto, antes, ultimo, t0 = wintypes.POINT(), None, None, time.time()
        vel = 0.0
        while True:
            time.sleep(0.05)
            ahora = time.time()
            try:
                user32.GetCursorPos(ctypes.byref(punto))
                user32.GetLastInputInfo(ctypes.byref(info))
            except Exception:   # pantalla bloqueada o similar: se sigue intentando
                continue
            p = (punto.x, punto.y)
            movio = antes is not None and p != antes
            if antes is not None:
                d = ((p[0] - antes[0]) ** 2 + (p[1] - antes[1]) ** 2) ** 0.5
                vel = vel * 0.7 + (d / max(ahora - t0, 0.01)) * 0.3
            if ultimo is not None and info.dwTime != ultimo and not movio:
                self.toques.append(ahora)
            while self.toques and ahora - self.toques[0] > 2:
                self.toques.popleft()
            antes, ultimo, t0 = p, info.dwTime, ahora
            mx, my = 0.0, 0.6
            if self.proyector:
                izq, arr, der, aba = self.proyector
                ancho, alto = max(der - izq, 1), max(aba - arr, 1)
                mx = (p[0] - (izq + der) / 2) / ancho
                my = (p[1] - (arr + aba) / 2) / alto
            try:
                quieto = round(ojo_pc.segundos_quieto(), 1)
            except Exception:
                quieto = 0
            self.estado.update(mx=round(mx, 3), my=round(my, 3), mvel=int(vel), teclas=round(len(self.toques) / 2, 1),
                               quieto=quieto)

    # --- cada segundo: pantallas, programa de adelante y Spotify ---
    def _lento(self):
        while True:
            try:
                self.proyector = self._pantalla_de_arriba() or self.proyector
                cosa = ojo_pc.clasificar(*ojo_pc.ventana_activa())
                self.estado.update(categoria=cosa[0] if cosa else "", app=cosa[1] if cosa else "",
                                   musica=self._spotify_sonando())
            except Exception:
                pass
            time.sleep(1)

    def _pantalla_de_arriba(self):
        pantallas = []
        PROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.RECT), ctypes.c_void_p)

        def una(m, dc, r, p):
            pantallas.append((r.contents.left, r.contents.top, r.contents.right, r.contents.bottom))
            return 1
        user32.EnumDisplayMonitors(None, None, PROC(una), None)
        return min(pantallas, key=lambda r: r[1]) if pantallas else None

    def _spotify_sonando(self):
        """Spotify pone "Artista - Tema" de título mientras suena, y "Spotify..." cuando está en pausa."""
        sonando = []
        PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def una(hwnd, p):
            largo = user32.GetWindowTextLengthW(hwnd)
            if not largo or " - " not in self._titulo(hwnd, largo):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proceso = kernel32.OpenProcess(0x1000, False, pid.value)
            if proceso:
                buf, tam = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(proceso, 0, buf, ctypes.byref(tam)):
                    if os.path.basename(buf.value).lower() == "spotify.exe":
                        sonando.append(True)
                kernel32.CloseHandle(proceso)
            return not sonando
        user32.EnumWindows(PROC(una), 0)
        return bool(sonando)

    @staticmethod
    def _titulo(hwnd, largo):
        buf = ctypes.create_unicode_buffer(largo + 1)
        user32.GetWindowTextW(hwnd, buf, largo + 1)
        return buf.value
