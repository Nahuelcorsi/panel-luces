"""Panel de luces: servidor local para luces Tuya / Smart Life.

Uso:
    python server.py          # usa devices.json (generado por el asistente de TinyTuya)
    python server.py --demo   # luces falsas, para ver el panel sin luces reales
"""
import colorsys
import json
import math
import os
import random
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tiempo_real

BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "web")
PUERTO = int(os.environ.get("PANEL_PUERTO") or 8080)
DEMO = "--demo" in sys.argv
CANAL = tiempo_real.Canal()   # pantallas conectadas por WebSocket (ver tiempo_real.py)
TIPOS = {".html": "text/html; charset=utf-8", ".svg": "image/svg+xml",
         ".webmanifest": "application/manifest+json", ".js": "text/javascript", ".css": "text/css"}

if not DEMO:
    import tinytuya


class RecuerdaBrillo:
    """El apagado gradual deja la lámpara en 1 %. Acá se recuerda cómo estaba antes, para que la próxima vez que la
    prendas vuelva así y no casi a oscuras."""
    al_prender = None

    def _con_recuerdo(self, cambios):
        antes = self.al_prender
        if not antes:
            return cambios
        if "color" in cambios or "blanco" in cambios:
            return {**cambios, "brillo": cambios.get("brillo") or antes["brillo"]}
        if cambios.get("encendida") and not cambios.get("brillo"):
            return dict(antes)
        return cambios


class LuzFalsa(RecuerdaBrillo):
    """Luz simulada para el modo demo."""

    def __init__(self, nombre, ident):
        self.nombre, self.id = nombre, ident
        self.encendida, self.brillo, self.color = True, 80, "#ffb347"
        self.blanco = None   # 0-100 si está en modo blanco; None si está en modo color

    def estado(self):
        return {"id": self.id, "nombre": self.nombre, "online": True, "encendida": self.encendida,
                "brillo": self.al_prender["brillo"] if self.al_prender else self.brillo, "color": self.color}

    def aplicar(self, cambios, si=None):
        if si and not si():
            return
        cambios = self._con_recuerdo(cambios)
        if cambios.get("encendida"):
            self.al_prender = None
        if "encendida" in cambios:
            self.encendida = bool(cambios["encendida"])
        if "brillo" in cambios:
            self.brillo = int(cambios["brillo"])
        if "color" in cambios:
            self.color, self.blanco = cambios["color"], None
        if "blanco" in cambios:
            self.blanco = max(0, min(100, int(cambios["blanco"])))
            self.color = ("#ffb86b", "#fff1dc", "#cfe3ff")[min(2, int(cambios["blanco"]) // 34)]

    def rapido(self, color, brillo):
        self.aplicar({"encendida": False} if brillo <= 0 else {"encendida": True, "color": color, "brillo": brillo})


def tono_blanco(temperatura):
    """Color con el que se muestra un blanco: 0 = cálido, 100 = frío."""
    t = min(1, max(0, temperatura / 100))
    cal, fri = (255, 184, 107), (207, 227, 255)
    return "#%02x%02x%02x" % tuple(round(a + (b - a) * t) for a, b in zip(cal, fri))


def color_hex(estado):
    """Color a mostrar. En modo color viene como HSV hexadecimal (HHHHSSSSVVVV); en blanco, un tono cálido."""
    c = estado.get("colour")
    if estado.get("mode") != "colour" or not isinstance(c, str) or len(c) != 12:
        return tono_blanco((estado.get("colourtemp") or 0) / 10)
    h, s = int(c[0:4], 16) / 360, int(c[4:8], 16) / 1000
    r, g, b = colorsys.hsv_to_rgb(h, s, 1)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def brillo_real(estado):
    """Brillo (1-100) que se ve. En modo color está en el color (HHHHSSSSVVVV), no en "brightness",
    que es el del modo blanco y puede haber quedado en otro valor."""
    c = estado.get("colour")
    if estado.get("mode") == "colour" and isinstance(c, str) and len(c) == 12:
        return max(1, round(int(c[8:12], 16) / 10))
    return max(1, round((estado.get("brightness") or 1000) / 10))


class SinConexion(RuntimeError):
    """La luz no contestó, así que el cambio no se hizo."""


# TinyTuya no lanza un error si la luz no contesta: lo devuelve. Estos son los de "no llegó" (conexión, espera
# vencida, fuera de la red, clave o versión); sin mirarlos, el despertador creía haber prendido una luz desenchufada.
ERRORES_DE_RED = ("901", "902", "905", "914")
CADA_CUANTO_SEG = 5        # cada cuánto se le pregunta a cada luz cómo está
CADA_CUANTO_CAIDA_SEG = 15   # a una que no contesta, menos seguido
PRIMERA_ESPERA_SEG = 4     # recién arrancado todavía no se sabe nada: cuánto se espera la primera respuesta


class LuzTuya(RecuerdaBrillo):
    """Luz real controlada por la red local con TinyTuya.

    Preguntarle a una luz tarda (y varios segundos si está desenchufada), así que de eso se ocupa un hilo por luz
    (vigilar) y estado() contesta al instante con lo último que se supo."""

    def __init__(self, datos):
        self.datos = datos
        self.nombre = datos.get("name") or datos["id"]
        self.id = datos["id"]
        self.lock = threading.Lock()
        self.dev = None
        self.ultimo_fallo = 0
        self.brillo = 100   # último brillo conocido (1-100), para conservarlo al cambiar de color
        self.dev_rapido = None   # conexión aparte, siempre abierta, para efectos y música
        self.lock_rapido = threading.Lock()
        self.ultimo_rapido = 0
        self.pendiente, self.mandando = None, False
        self.ultimo_estado = None
        self.buscando, self.ultima_busqueda = False, 0
        self.blanco = None   # 0-100 si está en modo blanco; None si está en modo color
        self.online = False
        self.ya_se_sabe = threading.Event()   # llegó la primera respuesta
        self.preguntar_ya = threading.Event()

    def reubicar(self):
        """Si la luz no contesta, puede que el router le haya dado otra dirección (IP), por ejemplo después de un
        corte de luz. Se la busca en la red (las luces avisan dónde están) y, si cambió, se usa y se guarda."""
        if self.buscando or time.time() - self.ultima_busqueda < 60:
            return
        self.buscando, self.ultima_busqueda = True, time.time()
        threading.Thread(target=self._reubicar, daemon=True).start()

    def _reubicar(self):
        try:
            ip = (tinytuya.find_device(self.id) or {}).get("ip")
            if not ip or ip == self.datos.get("ip"):
                return
            anotar(f"{self.nombre}: cambió de dirección, {self.datos.get('ip')} -> {ip}")
            with self.lock, self.lock_rapido:
                self.datos["ip"] = ip
                for dev in (self.dev, self.dev_rapido):
                    if dev:
                        dev.close()
                self.dev = self.dev_rapido = None
                self.ultimo_fallo = 0
            guardar_ip(self.id, ip)
        except Exception as e:
            anotar(f"{self.nombre}: no pude buscarla en la red ({e})")
        finally:
            self.buscando = False

    def rapido(self, color, brillo):
        """Cambio de color sin esperar respuesta (~10 ms en vez de ~400): para efectos y música.
        Si la luz todavía está con el cambio anterior, este queda esperando y pisa a cualquier otro que esperaba:
        así nunca se atrasa más de un cambio y el último (por ejemplo, apagarse) nunca se pierde."""
        with self.lock_rapido:
            self.pendiente = (color, brillo)
            if self.mandando:
                return
            self.mandando = True
        while True:
            with self.lock_rapido:
                orden, self.pendiente = self.pendiente, None
                if orden is None:
                    self.mandando = False
                    return
            self._mandar_rapido(*orden)

    def _mandar_rapido(self, color, brillo):
        try:
            if self.dev_rapido and time.time() - self.ultimo_rapido > 8:
                # La luz corta la conexión si queda quieta, y sin esperar respuesta no nos enteramos: se abre otra
                self.dev_rapido.close()
                self.dev_rapido = None
            self.ultimo_rapido = time.time()
            if self.dev_rapido is None:
                d = self.datos
                dev = tinytuya.BulbDevice(d["id"], d.get("ip") or "Auto", d["key"], version=float(d.get("version") or 3.3))
                dev.set_socketTimeout(2)
                dev.set_socketPersistent(True)
                self.dev_rapido = dev
            if int(brillo) <= 0:   # brillo 0 = apagada (modo música de a una luz)
                self.dev_rapido.set_value(20, False, nowait=True)
                return
            c = color.lstrip("#")
            h, s, _ = colorsys.rgb_to_hsv(int(c[0:2], 16) / 255, int(c[2:4], 16) / 255, int(c[4:6], 16) / 255)
            v = max(10, min(1000, int(brillo) * 10))
            # Prender, modo color y color en un solo mensaje (20, 21 y 24 son los datos de estas lámparas)
            self.dev_rapido.set_multiple_values({"20": True, "21": "colour", "24": "%04x%04x%04x" % (round(h * 360), round(s * 1000), v)},
                                                nowait=True)
        except Exception:
            if self.dev_rapido:
                self.dev_rapido.close()
            self.dev_rapido = None

    def _conectar(self):
        """Crea el dispositivo la primera vez que se lo necesita; reintenta si no lo encuentra."""
        if self.dev is None:
            if time.time() - self.ultimo_fallo < 60:
                raise RuntimeError("luz no encontrada, reintenta en un rato")
            d = self.datos
            try:
                dev = tinytuya.BulbDevice(
                    d["id"], d.get("ip") or "Auto", d["key"],
                    version=float(d.get("version") or 3.3))
            except Exception:
                self.ultimo_fallo = time.time()
                raise
            dev.set_socketTimeout(3)
            dev.set_socketRetryLimit(1)
            self.dev = dev
        return self.dev

    def vigilar(self):
        """Hilo propio de la luz: le pregunta cada tanto cómo está. Si cambió por afuera (la app Smart Life, la llave
        de la pared), avisa a las pantallas conectadas."""
        while True:
            antes = self.estado() if self.ya_se_sabe.is_set() else None
            self.consultar()
            if antes is not None and self.estado() != antes:
                avisar_luces([self.id])
            if self.preguntar_ya.wait(CADA_CUANTO_SEG if self.online else CADA_CUANTO_CAIDA_SEG):
                time.sleep(.5)   # que la luz termine de cambiar; de paso junta varios cambios seguidos
                self.preguntar_ya.clear()

    def consultar(self, igual=False):
        """Le pregunta a la luz cómo está y lo guarda. Es lo que tarda."""
        if not igual and self.ultimo_estado and time.time() - self.ultimo_rapido < 5:
            return   # durante la música o un efecto no: la luz anda lenta y cada consulta atrasa los cambios
        with self.lock:   # se guarda con el candado puesto: así una respuesta vieja no pisa un cambio nuevo
            try:
                e = self._conectar().state()
                if "Error" in e:
                    raise SinConexion(str(e["Error"]))
                self.brillo = brillo_real(e)
                self.blanco = None if e.get("mode") == "colour" else round(min(1000, max(0, e.get("colourtemp") or 0)) / 10)
                if e.get("is_on"):   # la prendieron por otro lado (Smart Life, la llave)
                    self.al_prender = None
                self._guardar(bool(e.get("is_on")), color_hex(e))
            except Exception:
                self._se_cayo()
            finally:
                self.ya_se_sabe.set()

    def _se_cayo(self):   # con el candado puesto
        self.online = False
        self.ya_se_sabe.set()
        olvidar_enviado(self.id)   # si vuelve, vuelve apagada o como sea: la rutina en curso se la manda de nuevo
        self.reubicar()

    def _guardar(self, encendida, color):
        self.ultimo_estado = {"id": self.id, "nombre": self.nombre, "online": True, "encendida": encendida,
                              "brillo": self.brillo, "color": color}
        self.online = True

    def estado(self):
        """Lo último que se supo de la luz, sin ir a preguntarle."""
        self.ya_se_sabe.wait(PRIMERA_ESPERA_SEG)
        if self.online and self.ultimo_estado:
            antes = self.al_prender
            return {**self.ultimo_estado, "brillo": antes["brillo"]} if antes else dict(self.ultimo_estado)
        return {"id": self.id, "nombre": self.nombre, "online": False}

    def _ver(self, respuesta):
        if isinstance(respuesta, dict) and str(respuesta.get("Err")) in ERRORES_DE_RED:
            raise SinConexion("sin conexión")

    def aplicar(self, cambios, si=None):
        """Cambia la luz; lanza SinConexion si no contestó. `si` se mira justo antes de mandar, con el candado puesto:
        si da falso no se hace nada (para que una rutina no pise lo que acabás de tocar)."""
        with self.lock:
            if si and not si():
                return
            try:
                self._aplicar(self._con_recuerdo(cambios))
                if cambios.get("encendida"):
                    self.al_prender = None
            except (ValueError, TypeError, KeyError):   # una orden mal escrita no es una luz caída
                raise
            except Exception as e:
                self._se_cayo()
                raise e if isinstance(e, SinConexion) else SinConexion(str(e) or "sin conexión") from e
            finally:
                self.preguntar_ya.set()   # confirmar enseguida cómo quedó

    def _aplicar(self, cambios):
        dev = self._conectar()
        brillo = max(1, min(100, int(cambios.get("brillo") or self.brillo)))
        antes = self.ultimo_estado or {}
        encendida, color, blanco = antes.get("encendida", False), antes.get("color", "#ffb347"), self.blanco
        if "color" in cambios:
            # En modo color el brillo va dentro del color: se manda junto, así elegir un color no lo sube al 100%
            color, blanco = cambios["color"].lower(), None
            c = color.lstrip("#")
            h, s, _ = colorsys.rgb_to_hsv(int(c[0:2], 16) / 255, int(c[2:4], 16) / 255, int(c[4:6], 16) / 255)
            self._ver(dev.set_hsv(h, s, brillo / 100))
        elif "blanco" in cambios:
            blanco = max(0, min(100, int(cambios["blanco"])))
            color = tono_blanco(blanco)
            self._ver(dev.set_white_percentage(brillo, blanco))
        elif "brillo" in cambios:
            self._ver(dev.set_brightness_percentage(brillo))
        if "encendida" in cambios:
            encendida = bool(cambios["encendida"])
            self._ver((dev.turn_on if encendida else dev.turn_off)())
        self.brillo, self.blanco = brillo, blanco
        self._guardar(encendida, color)


LOCK_DEVICES = threading.Lock()


def guardar_ip(ident, ip):
    """Anota la dirección nueva en devices.json, así al reiniciar el panel ya la encuentra."""
    ruta = os.path.join(BASE, "devices.json")
    with LOCK_DEVICES:
        with open(ruta, encoding="utf-8") as f:
            lista = json.load(f)
        for d in lista:
            if d.get("id") == ident:
                d["ip"] = ip
        with open(ruta + ".nuevo", "w", encoding="utf-8") as f:
            json.dump(lista, f, ensure_ascii=False, indent=4)
        os.replace(ruta + ".nuevo", ruta)


def cargar_luces():
    if DEMO:
        return [LuzFalsa(n, f"demo{i}") for i, n in enumerate(
            ["Habitacion", "Lampara", "Living 1", "Living 2", "Living 3", "Cocina"], 1)]
    ruta = os.path.join(BASE, "devices.json")
    if not os.path.exists(ruta):
        sys.exit("Falta devices.json. Generalo con: python -m tinytuya wizard")
    with open(ruta, encoding="utf-8") as f:
        return [LuzTuya(d) for d in json.load(f) if d.get("key")]


LUCES = {}


def en_paralelo(funcion, luces):
    """Corre funcion(luz) en todas las luces a la vez; devuelve (resultados, fallas)."""
    resultados, fallas = [None] * len(luces), []

    def una(i, luz):
        try:
            resultados[i] = funcion(luz)
        except Exception as e:
            fallas.append(f"{luz.nombre} ({e})")
    hilos = [threading.Thread(target=una, args=(i, l)) for i, l in enumerate(luces)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    return resultados, fallas


# ---- Grupos: varias luces que se manejan juntas, como las 3 del living ----
# grupos.json: {"Living": ["Living 1", "Living 2", "Living 3"]}, con nombres o ids de devices.json (ver grupos.example.json).
# Cada luz del grupo se sigue manejando sola en /api/luces/<id>; el grupo entero, en /api/grupos/<nombre>.

class Grupo:
    def __init__(self, nombre, ids):
        self.nombre, self.ids = nombre, ids

    def luces(self):
        return [LUCES[i] for i in self.ids if i in LUCES]

    def estado(self):
        """Prendido si alguna está prendida; brillo y color de la primera prendida (o de la primera que responda)."""
        estados, _ = en_paralelo(lambda l: l.estado(), self.luces())
        return self.estado_desde(estados)

    def estado_desde(self, estados):
        online = [e for e in estados if e and e.get("online")]
        prendidas = [e for e in online if e["encendida"]]
        ref = (prendidas or online or [{}])[0]
        return {"id": sin_tildes(self.nombre), "nombre": self.nombre, "luces": self.ids, "online": bool(online),
                "encendida": bool(prendidas), "brillo": ref.get("brillo"), "color": ref.get("color")}

    def aplicar(self, cambios):
        """Manda el cambio a todas al mismo tiempo, así se prenden juntas y no de a una."""
        luces = self.luces()
        _, fallas = en_paralelo(lambda l: l.aplicar(dict(cambios)), luces)
        if fallas and len(fallas) == len(luces):   # con una desenchufada, las demás igual cambiaron
            raise SinConexion("no pude cambiar " + ", ".join(fallas))


def cargar_grupos():
    ruta = os.path.join(BASE, "grupos.json")
    if not os.path.exists(ruta):
        return {}
    with open(ruta, encoding="utf-8") as f:
        datos = json.load(f)
    grupos = {}
    for nombre, miembros in datos.items():
        ids = []
        for m in miembros:
            luz = LUCES.get(m) or next((l for l in LUCES.values() if sin_tildes(l.nombre) == sin_tildes(m)), None)
            if luz:
                ids.append(luz.id)
            else:
                anotar(f"grupo {nombre}: no encuentro la luz «{m}» en devices.json")
        grupos[sin_tildes(nombre)] = Grupo(nombre, ids)
    return grupos


GRUPOS = {}


# ---- Efectos animados y música: colores que cambian solos en las luces de una sala ----
# Los efectos los corre el servidor (siguen con la pantalla apagada). Cualquier otra orden a esas luces los corta.
# La música la escucha la página con el micrófono y manda acá cada golpe (/api/musica).

def hsv_hex(h, s=1.0, v=1.0):
    r, g, b = colorsys.hsv_to_rgb(h % 1, s, v)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def efecto_arcoiris(n, paso):   # los colores del arcoíris giran por las luces
    return [(hsv_hex(paso * .02 + i / n), 100) for i in range(n)], .5


def efecto_fiesta(n, paso):   # colores al azar bien distintos entre sí
    base = random.random()
    return [(hsv_hex(base + i / n + random.uniform(-.08, .08)), 100) for i in range(n)], .9


def efecto_ola(n, paso):   # una luz fuerte que recorre la sala; el color cambia en cada vuelta
    actual, color = paso % n, hsv_hex(paso // n * .17)
    return [(color, 100 if i == actual else 8) for i in range(n)], .6


def efecto_fuego(n, paso):   # naranjas que titilan
    return [(hsv_hex(random.uniform(.0, .09)), random.randint(35, 100)) for _ in range(n)], .35


def efecto_respirar(n, paso):   # un mismo color que sube y baja despacio
    return [(hsv_hex(paso * .004 + .7), round(55 + 45 * math.sin(paso / 4))) for _ in range(n)], .45


EFECTOS = {"arcoiris": efecto_arcoiris, "fiesta": efecto_fiesta, "ola": efecto_ola,
           "fuego": efecto_fuego, "respirar": efecto_respirar}
CORRIENDO = {}   # id de sala -> {"efecto": nombre, "parar": Event}


def parar_efectos(ids):
    """Corta los efectos que usan alguna de estas luces, y las saca del apagado gradual."""
    soltar_dormir(ids)
    for sala, e in list(CORRIENDO.items()):
        if set(ids) & set(GRUPOS[sala].ids):
            e["parar"].set()
            CORRIENDO.pop(sala, None)


def correr_efecto(sala, nombre):
    luces = GRUPOS[sala].luces()
    parar_efectos(GRUPOS[sala].ids)
    en_paralelo(lambda l: l.aplicar({"encendida": True}), luces)
    parar = threading.Event()
    CORRIENDO[sala] = {"efecto": nombre, "parar": parar}

    def bucle():
        paso = 0
        while not parar.is_set():
            colores, espera = EFECTOS[nombre](len(luces), paso)
            for luz, (color, brillo) in zip(luces, colores):
                threading.Thread(target=luz.rapido, args=(color, brillo), daemon=True).start()
            paso += 1
            parar.wait(espera)
    threading.Thread(target=bucle, daemon=True).start()


def musica(cambios):
    """Un golpe de la música: {id de luz: {"color": "#rrggbb", "brillo": 1-100}}. No espera a las luces."""
    parar_efectos(list(cambios))
    for ident, c in cambios.items():
        luz = LUCES.get(ident)
        if luz and re.fullmatch(r"#[0-9a-fA-F]{6}", str(c.get("color"))):
            brillo = c.get("brillo")
            threading.Thread(target=luz.rapido, args=(c["color"], 100 if brillo is None else brillo), daemon=True).start()


# ---- Viaje al trabajo y clima ----
# lugares.json: direcciones de casa y trabajo, hora de llegada y clave de TomTom (ver lugares.example.json).

def cargar_lugares():
    ruta = os.path.join(BASE, "lugares.json")
    if not os.path.exists(ruta):
        return {}
    with open(ruta, encoding="utf-8") as f:
        return json.load(f)


try:
    # En Windows al almacén de certificados de Python le pueden faltar raíces (como la de TomTom); certifi las trae todas.
    import certifi
    SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL = ssl.create_default_context()


def pedir_json(url, intentos=2):
    req = urllib.request.Request(url, headers={"User-Agent": "panel-luces/1.0 (panel casero)"})
    for n in range(intentos):
        try:
            with urllib.request.urlopen(req, timeout=10, context=SSL) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if n == intentos - 1:
                raise
            time.sleep(1)


class Cache:
    """Guarda el último resultado de una función durante unos segundos."""

    def __init__(self, segundos, funcion):
        self.segundos, self.funcion = segundos, funcion
        self.lock = threading.Lock()
        self.valor, self.cuando = None, 0

    def obtener(self):
        with self.lock:
            vigencia = 30 if isinstance(self.valor, dict) and self.valor.get("ok") is False else self.segundos
            if self.valor is None or time.time() - self.cuando > vigencia:
                self.valor, self.cuando = self.funcion(), time.time()
            return self.valor


COORDENADAS = {}


def coordenadas(lugar):
    """Lat/lon del lugar: las del archivo si están, si no busca la dirección en OpenStreetMap (una sola vez)."""
    if lugar.get("lat") is not None and lugar.get("lon") is not None:
        return float(lugar["lat"]), float(lugar["lon"])
    direccion = (lugar.get("direccion") or "").strip()
    if not direccion:
        raise ValueError("falta la dirección")
    if direccion not in COORDENADAS:
        r = pedir_json("https://nominatim.openstreetmap.org/search?format=json&limit=1&q="
                       + urllib.parse.quote(direccion))
        if not r:
            raise ValueError(f"no encontré la dirección «{direccion}»")
        COORDENADAS[direccion] = (float(r[0]["lat"]), float(r[0]["lon"]))
    return COORDENADAS[direccion]


def proxima_llegada(cfg, ahora):
    """Próximo día laboral (lunes a sábado por defecto) a la hora de llegada que todavía no pasó."""
    h, m = (int(x) for x in cfg.get("llegada", "08:00").split(":"))
    dias = cfg.get("dias_laborales", [1, 2, 3, 4, 5, 6])  # 1 = lunes … 7 = domingo
    for n in range(8):
        dia = (ahora + timedelta(days=n)).replace(hour=h, minute=m, second=0, microsecond=0)
        if dia.isoweekday() in dias and dia > ahora:
            return dia
    raise ValueError("no hay días laborales configurados")


def calcular_viaje():
    cfg = cargar_lugares()
    ahora = datetime.now().astimezone()
    if DEMO:
        llegada = proxima_llegada(cfg, ahora)
        return {"ok": True, "llegada": llegada.isoformat(), "salida": (llegada - timedelta(minutes=47)).isoformat(),
                "minutos": 47, "demora": 9, "km": 31.4}
    clave = (cfg.get("tomtom_key") or "").strip()
    if not cfg.get("casa") or not cfg.get("trabajo"):
        return {"ok": False, "error": "Falta configurar las direcciones en lugares.json"}
    if not clave:
        return {"ok": False, "error": "Falta la clave de TomTom en lugares.json"}
    try:
        (la1, lo1), (la2, lo2) = coordenadas(cfg["casa"]), coordenadas(cfg["trabajo"])
        llegada = proxima_llegada(cfg, ahora)
        # Con arriveAt, TomTom calcula a qué hora salir; cerca de la salida usa el tráfico en vivo.
        url = (f"https://api.tomtom.com/routing/1/calculateRoute/{la1},{lo1}:{la2},{lo2}/json"
               f"?key={urllib.parse.quote(clave)}&traffic=true&travelMode=car"
               f"&arriveAt={urllib.parse.quote(llegada.isoformat(timespec='seconds'))}")
        resumen = pedir_json(url)["routes"][0]["summary"]
        return {"ok": True, "llegada": llegada.isoformat(), "salida": resumen["departureTime"],
                "minutos": round(resumen["travelTimeInSeconds"] / 60),
                "demora": round(resumen.get("trafficDelayInSeconds", 0) / 60),
                "km": round(resumen["lengthInMeters"] / 1000, 1)}
    except Exception as e:
        return {"ok": False, "error": f"No pude calcular el viaje: {e}"}


def clima_de(lugar):
    la, lo = coordenadas(lugar)
    d = pedir_json(
        f"https://api.open-meteo.com/v1/forecast?latitude={la}&longitude={lo}&timezone=auto&forecast_days=2"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,is_day"
        "&hourly=precipitation_probability&daily=temperature_2m_max,temperature_2m_min")
    c, dia, h = d["current"], d["daily"], d["hourly"]
    # Probabilidad de lluvia de las próximas horas (no la del día entero, que incluye horas que ya pasaron)
    i = h["time"].index(c["time"][:13] + ":00")
    prox = [x or 0 for x in h["precipitation_probability"][i:]]
    return {"temp": c["temperature_2m"], "sensacion": c["apparent_temperature"], "humedad": c["relative_humidity_2m"],
            "codigo": c["weather_code"], "viento": c["wind_speed_10m"], "dia": bool(c["is_day"]),
            "max": dia["temperature_2m_max"][0], "min": dia["temperature_2m_min"][0],
            "lluvia_3h": max(prox[:3]), "lluvia_12h": max(prox[:12])}


def calcular_clima():
    cfg = cargar_lugares()
    salida = {}
    for clave, nombre in (("casa", "Casa"), ("trabajo", "Trabajo")):
        if DEMO:
            salida[clave] = {"nombre": nombre, "ok": True, "temp": 18.4 if clave == "casa" else 20.1, "sensacion": 17.2,
                             "humedad": 64, "codigo": 2 if clave == "casa" else 61, "viento": 12, "dia": True,
                             "max": 22, "min": 11, "lluvia_3h": 10 if clave == "casa" else 70,
                             "lluvia_12h": 30 if clave == "casa" else 80}
            continue
        try:
            salida[clave] = {"nombre": nombre, "ok": True, **clima_de(cfg.get(clave) or {})}
        except Exception as e:
            salida[clave] = {"nombre": nombre, "ok": False, "error": str(e)}
    salida["ok"] = all(v["ok"] for v in salida.values())   # si algo falló, la caché lo reintenta antes
    return salida


VIAJE = Cache(5 * 60, calcular_viaje)
CLIMA = Cache(10 * 60, calcular_clima)


# ---- Despertador y modo trabajo ----
# Corren en el servidor, así funcionan aunque la pantalla del panel esté apagada.
# ajustes.json guarda lo que se elige en el panel (hora, días, luces…).

RUTA_AJUSTES = os.path.join(BASE, "ajustes-demo.json" if DEMO else "ajustes.json")
AJUSTES_BASE = {
    "despertador": {"activo": False, "hora": "06:30", "dias": [1, 2, 3, 4, 5, 6], "luces": None, "minutos": 20,
                    "sonido": "siempre"},   # siempre | falla (solo si alguna luz no anduvo) | nunca
    "dormir": {"luces": None, "minutos": 20},
    "trabajo": {"activo": False, "luces": None, "minutos": 30},
}
LOCK_AJUSTES = threading.Lock()


def leer_ajustes():
    ajustes = json.loads(json.dumps(AJUSTES_BASE))
    if os.path.exists(RUTA_AJUSTES):
        with open(RUTA_AJUSTES, encoding="utf-8") as f:
            for modo, valores in json.load(f).items():
                if modo in ajustes:
                    ajustes[modo].update(valores)
    for modo in ajustes.values():
        if modo["luces"] is None:          # sin elegir todavía: todas las luces
            modo["luces"] = list(LUCES)
    return ajustes


def guardar_ajustes(nuevos):
    with LOCK_AJUSTES:
        ajustes = leer_ajustes()
        for modo, valores in nuevos.items():
            if modo in ajustes and isinstance(valores, dict):
                ajustes[modo].update({k: v for k, v in valores.items() if k in AJUSTES_BASE[modo]})
        d = ajustes["despertador"]
        h, m = (int(x) for x in d["hora"].split(":"))
        d["hora"] = f"{h % 24:02d}:{m % 60:02d}"
        if d["sonido"] not in ("siempre", "falla", "nunca"):
            raise ValueError("sonido desconocido")
        for modo in ajustes.values():
            modo["minutos"] = max(1, min(120, int(modo["minutos"])))
        guardar_json(RUTA_AJUSTES, ajustes)
        return ajustes


def guardar_json(ruta, datos):
    """Escribe aparte y recién al final reemplaza: si el celu se apaga en el medio, no queda un archivo cortado."""
    with open(ruta + ".nuevo", "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)
    os.replace(ruta + ".nuevo", ruta)


def mezclar(a, b, t):
    a, b = a.lstrip("#"), b.lstrip("#")
    return "#" + "".join("%02x" % round(int(a[i:i + 2], 16) + (int(b[i:i + 2], 16) - int(a[i:i + 2], 16)) * t)
                         for i in (0, 2, 4))


def amanecer(p):
    """Paso del despertador (p de 0 a 1): rojo anaranjado muy tenue, después naranja y al final blanco cálido fuerte."""
    if p < .6:
        q = p / .6
        return {"encendida": True, "color": mezclar("#ff3000", "#ffa040", q), "brillo": round(1 + q * 34)}
    q = (p - .6) / .4
    return {"encendida": True, "blanco": round(q * 35), "brillo": round(35 + q * 65)}


def semaforo(p):
    """Paso del modo trabajo (p de 0 a 1): de verde a rojo pasando por amarillo."""
    r, g, b = colorsys.hsv_to_rgb((1 - p) / 3, 1, 1)
    return {"encendida": True, "color": "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255)), "brillo": 100}


ENVIADO = {}   # (modo, id de luz) -> último cambio mandado, para no repetir lo mismo cada vuelta
# Lo que está haciendo cada rutina, para mostrarlo en el panel y entender qué pasó si algo falla
ESTADO = {"despertador": {}, "trabajo": {}, "dormir": {}}


def olvidar_enviado(ident):
    for clave in list(ENVIADO):
        if clave[1] == ident:
            ENVIADO.pop(clave, None)


def anotar(texto):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), texto, flush=True)


# ---- Aviso de luces por WebSocket ----
# Cada vez que una luz cambia (desde el panel, la botonera, una rutina o el amigo) se manda su estado nuevo a todas las
# pantallas conectadas. Se espera un ratito (AVISO_LUCES_SEG) para juntar cambios seguidos, por ejemplo mientras
# deslizás el brillo, y mandar uno solo. Los cambios hechos desde la app Smart Life no pasan por acá: para eso las
# pantallas igual refrescan cada tanto.
AVISO_LUCES_SEG = 0.4
LUCES_A_AVISAR = {"ids": set(), "timer": None}
LOCK_AVISO_LUCES = threading.Lock()


def avisar_luces(ids):
    if not CANAL.lista():
        return
    with LOCK_AVISO_LUCES:
        LUCES_A_AVISAR["ids"].update(ids)
        if LUCES_A_AVISAR["timer"]:
            LUCES_A_AVISAR["timer"].cancel()
        LUCES_A_AVISAR["timer"] = threading.Timer(AVISO_LUCES_SEG, _mandar_luces)
        LUCES_A_AVISAR["timer"].daemon = True
        LUCES_A_AVISAR["timer"].start()


def _mandar_luces():
    with LOCK_AVISO_LUCES:
        ids, LUCES_A_AVISAR["ids"], LUCES_A_AVISAR["timer"] = LUCES_A_AVISAR["ids"], set(), None
    grupos = [g for g in GRUPOS.values() if ids & set(g.ids)]
    todas = ids | {i for g in grupos for i in g.ids}   # para el estado del grupo hacen falta todas sus luces
    luces = [LUCES[i] for i in todas if i in LUCES]
    estados, _ = en_paralelo(lambda l: l.estado(), luces)
    por_id = {l.id: e for l, e in zip(luces, estados) if e}
    CANAL.avisar("luces", luces=[e for i, e in por_id.items() if i in ids],
                 grupos=[g.estado_desde([por_id.get(i) for i in g.ids]) for g in grupos])


def aplicar_a(ids, cambios, modo):
    """Una rutina cambia estas luces, todas a la vez. La que falla queda para reintentar en la próxima vuelta."""
    parar_efectos(ids)   # las rutinas mandan sobre los efectos y el apagado gradual
    luces = [LUCES[i] for i in ids if i in LUCES and ENVIADO.get((modo, i)) != cambios]

    def una(luz):
        luz.aplicar(cambios)
        ENVIADO[(modo, luz.id)] = cambios
    _, fallas = en_paralelo(una, luces)
    if fallas:
        anotar(f"{modo}: no pude cambiar {', '.join(fallas)}")
    if modo in ESTADO:
        ESTADO[modo]["error"] = ", ".join(fallas) or None
        if len(fallas) < len(luces):
            ESTADO[modo]["ultimo"] = datetime.now().astimezone().isoformat(timespec="seconds")
    avisar_luces(ids)
    return not fallas


def parpadear(ids, veces=4):
    """Aviso de que es la hora de salir: parpadea en rojo y queda roja."""
    rojo = {"encendida": True, "color": "#ff0000", "brillo": 100}
    for _ in range(veces):
        aplicar_a(ids, {"encendida": False}, "aviso")
        time.sleep(.7)
        aplicar_a(ids, rojo, "aviso")
        time.sleep(.7)
    ENVIADO.clear()


HECHO = set()   # (modo, fecha) que ya terminaron, para no repetirlos
AVANCE = {}     # (modo, fecha) -> (avance, hora) de la última vuelta, para que el color no vuelva atrás


def vuelta_automatica(ahora):
    a = leer_ajustes()
    d = a["despertador"]
    if d["activo"] and ahora.isoweekday() in d["dias"] and ("despertador", ahora.date()) not in HECHO:
        h, m = (int(x) for x in d["hora"].split(":"))
        hora = ahora.replace(hour=h, minute=m, second=0, microsecond=0)
        inicio = hora - timedelta(minutes=d["minutos"])
        gracia = hora + timedelta(minutes=5)   # si a la hora una luz no contesta, se insiste un rato más
        if inicio <= ahora <= gracia:
            p = min(1, (ahora - inicio) / (hora - inicio))
            ESTADO["despertador"].update(avance=round(p, 3), hasta=hora.isoformat(timespec="seconds"))
            salio = aplicar_a(d["luces"], amanecer(p), "despertador")
            if ahora >= hora and (salio or ahora >= gracia - timedelta(seconds=30)):
                HECHO.add(("despertador", ahora.date()))
                ESTADO["despertador"]["avance"] = None
                anotar("despertador: terminado" + ("" if salio else " (con luces que no contestaron)"))
    t = a["trabajo"]
    if t["activo"]:
        v = VIAJE.obtener()
        if v.get("ok"):
            salida = datetime.fromisoformat(v["salida"])
            inicio = salida - timedelta(minutes=t["minutos"])
            if ("trabajo", salida.date()) in HECHO:
                return
            if inicio <= ahora < salida:
                # La hora de salida se recalcula con el tráfico cada 5 minutos. Si se atrasa, el color no vuelve
                # hacia el verde: sigue avanzando desde donde estaba hasta la nueva hora.
                clave = ("trabajo", salida.date())
                p = (ahora - inicio) / (salida - inicio)
                if clave in AVANCE:
                    antes, cuando = AVANCE[clave]
                    if p < antes:   # sigue desde el último color y llega al rojo justo a la nueva hora
                        p = antes + (1 - antes) * (ahora - cuando) / (salida - cuando)
                AVANCE[clave] = (p, ahora)
                ESTADO["trabajo"].update(avance=round(p, 3), hasta=salida.isoformat(timespec="seconds"))
                aplicar_a(t["luces"], semaforo(p), "trabajo")
            elif salida <= ahora <= salida + timedelta(minutes=5):
                anotar("trabajo: hora de salir, parpadeo")
                parpadear(t["luces"])
                HECHO.add(("trabajo", salida.date()))
                ESTADO["trabajo"]["avance"] = None


def bucle_automatico():
    while True:
        try:
            vuelta_automatica(datetime.now().astimezone())
        except Exception as e:
            anotar(f"Error en despertador/modo trabajo: {e}")
        time.sleep(10)


# ---- Apagado gradual ("me voy a dormir") ----
# El amanecer al revés: las luces que están prendidas bajan de a poco, cada una con su color, y al final se apagan.
# Si tocás una en el medio, esa queda como la pusiste y las demás siguen.

DORMIR = {"tanda": None}   # {"ids": luces que siguen bajando, "parar": Event} o None
LOCK_DORMIR = threading.Lock()


def foto_luz(luz):
    """Cómo está la luz ahora, escrito como la orden que la vuelve a dejar así. None si no contesta."""
    if time.time() - getattr(luz, "ultimo_rapido", 0) < 15:
        luz.consultar(igual=True)   # venía de un efecto o de la música: lo guardado es de antes
    e = luz.estado()
    if not e.get("online"):
        return None
    if not e["encendida"]:
        return {"encendida": False}
    modo = {"color": e["color"]} if luz.blanco is None else {"blanco": luz.blanco}
    return {"encendida": True, "brillo": e["brillo"], **modo}


def fotos_de(ids):
    fotos, _ = en_paralelo(foto_luz, [LUCES[i] for i in ids])
    return {i: f for i, f in zip(ids, fotos) if f}


def soltar_dormir(ids):
    """Estas luces las tocó alguien (o las usa otra rutina): el apagado gradual no las maneja más."""
    with LOCK_DORMIR:
        tanda = DORMIR["tanda"]
        if tanda:
            tanda["ids"] -= set(ids)
            if not tanda["ids"]:
                _terminar_dormir()


def _terminar_dormir():   # con LOCK_DORMIR puesto
    DORMIR["tanda"]["parar"].set()
    DORMIR["tanda"] = None
    ESTADO["dormir"].update(avance=None, hasta=None)


def cancelar_dormir():
    with LOCK_DORMIR:
        if DORMIR["tanda"]:
            _terminar_dormir()


def empezar_dormir(ids, minutos):
    """Devuelve cuántas luces van a bajar (solo las que están prendidas)."""
    ids = [i for i in ids if i in LUCES]
    parar_efectos(ids)
    cancelar_dormir()
    fotos = {i: f for i, f in fotos_de(ids).items() if f["encendida"]}
    if not fotos:
        return 0
    tanda = {"ids": set(fotos), "parar": threading.Event()}
    segundos = minutos * 60
    with LOCK_DORMIR:
        if DORMIR["tanda"]:
            _terminar_dormir()
        DORMIR["tanda"] = tanda
        ESTADO["dormir"].update(avance=0, error=None, hasta=(datetime.now().astimezone() + timedelta(seconds=segundos))
                                .isoformat(timespec="seconds"))
    threading.Thread(target=_bajar_luces, args=(tanda, fotos, segundos), daemon=True).start()
    anotar(f"dormir: bajo {len(fotos)} luces en {minutos} min")
    return len(fotos)


def _bajar_luces(tanda, fotos, segundos):
    empezo, mandado = time.monotonic(), {}
    fin = empezo + segundos
    paso = min(10, segundos / 20)
    while not tanda["parar"].wait(paso):
        ahora = time.monotonic()
        p = min(1, (ahora - empezo) / segundos)

        def una(luz):
            orden = {"encendida": False} if p >= 1 else {**fotos[luz.id], "brillo": max(1, round(fotos[luz.id]["brillo"] * (1 - p)))}
            if mandado.get(luz.id) == orden:
                return
            if hasattr(luz, "consultar"):
                luz.consultar()
            e = luz.estado()
            if e["online"] and not e["encendida"]:   # la apagaron por otro lado: no volver a prenderla
                luz.al_prender = fotos[luz.id]
                return soltar_dormir([luz.id])
            luz.aplicar(orden, si=lambda: luz.id in tanda["ids"] and not tanda["parar"].is_set())
            mandado[luz.id] = orden
            if p >= 1 and luz.id in tanda["ids"]:
                luz.al_prender = fotos[luz.id]
        ids = list(tanda["ids"])
        _, fallas = en_paralelo(una, [LUCES[i] for i in ids])
        avisar_luces(ids)
        with LOCK_DORMIR:
            if DORMIR["tanda"] is not tanda:
                return
            ESTADO["dormir"].update(avance=round(p, 3), error=", ".join(fallas) or None)
            if p >= 1 and (not fallas or ahora > fin + 60):   # si una no contesta, se insiste un minuto
                _terminar_dormir()
                anotar("dormir: listo" + (f" (no contestaron {', '.join(fallas)})" if fallas else ""))
                return


# ---- Escenas propias: "guardar así" ----
# escenas.json: [{"id", "nombre", "luces": {id de luz: orden}}]. Cada luz se guarda con su color, su brillo o apagada.

RUTA_ESCENAS = os.path.join(BASE, "escenas-demo.json" if DEMO else "escenas.json")
LOCK_ESCENAS = threading.Lock()
MAX_ESCENAS = 12


def leer_escenas():
    if not os.path.exists(RUTA_ESCENAS):
        return []
    with open(RUTA_ESCENAS, encoding="utf-8") as f:
        return json.load(f)


def escena_propia(nombre):
    return next((e for e in leer_escenas() if sin_tildes(e["nombre"]) == sin_tildes(nombre)), None)


def guardar_escena(nombre, ids):
    """Guarda cómo están ahora esas luces. Con un nombre que ya existe, la reemplaza."""
    nombre = " ".join(str(nombre).split())[:16]
    if not nombre:
        raise ValueError("Poné un nombre")
    if sin_tildes(nombre) in ESCENAS:
        raise ValueError(f"«{nombre}» ya es una escena del panel")
    fotos = fotos_de([i for i in ids if i in LUCES])
    if not fotos:
        raise ValueError("Ninguna de esas luces contesta")
    with LOCK_ESCENAS:
        lista = leer_escenas()
        e = next((e for e in lista if sin_tildes(e["nombre"]) == sin_tildes(nombre)), None)
        if e:
            # la que ahora no contesta queda como estaba guardada, en vez de perderse
            e.update(nombre=nombre, luces={**{i: f for i, f in e["luces"].items() if i in ids}, **fotos})
        elif len(lista) >= MAX_ESCENAS:
            raise ValueError(f"Hasta {MAX_ESCENAS} escenas: borrá alguna")
        else:
            lista.append({"id": uuid.uuid4().hex[:8], "nombre": nombre, "luces": fotos})
        guardar_json(RUTA_ESCENAS, lista)
        return lista


def borrar_escena(ident):
    with LOCK_ESCENAS:
        lista = [e for e in leer_escenas() if e["id"] != ident]
        guardar_json(RUTA_ESCENAS, lista)
        return lista


def aplicar_escena(escena):
    """Devuelve las luces que no contestaron."""
    luces = [LUCES[i] for i in escena["luces"] if i in LUCES]
    ids = [l.id for l in luces]
    parar_efectos(ids)
    _, fallas = en_paralelo(lambda l: l.aplicar(dict(escena["luces"][l.id])), luces)
    avisar_luces(ids)
    return fallas


def probar(modo, ids):
    """Versión rápida para ver cómo queda: el despertador en 30 s y el modo trabajo en 20 s más el parpadeo."""
    pasos, funcion = (15, amanecer) if modo == "despertador" else (10, semaforo)
    for i in range(pasos + 1):
        aplicar_a(ids, funcion(i / pasos), "prueba")
        time.sleep(2)
    if modo == "trabajo":
        parpadear(ids)
    ENVIADO.clear()


# ---- El amigo: el cerebro del panel ----
# La página del amigo (web/amigo/) le manda la charla a /cerebro. Acá se arma el contexto de la casa, se elige
# el cerebro que responda (la PC con Ollama si está prendida, si no Gemini) y se ejecutan las acciones que pida.
# amigo.json (en .gitignore) guarda la IP de la PC, la clave de Gemini y el nombre; ver amigo.example.json.

RUTA_AMIGO = os.path.join(BASE, "amigo.json")
NOMBRE_AMIGO = "Licenciado Capsulito"   # si amigo.json no trae "nombre"
RUTA_CHARLAS = os.path.join(BASE, "amigo-charlas-demo.jsonl" if DEMO else "amigo-charlas.jsonl")
LOCK_CHARLAS = threading.Lock()
MAX_ACCIONES = 6
LOCAL_CAIDO = {"hasta": 0}   # si la PC no responde, no se vuelve a probar durante un rato (para no demorar cada charla)

ESCENAS = {
    "apagar": {"encendida": False},
    "prender": {"encendida": True, "blanco": 50, "brillo": 100},
    "relax": {"encendida": True, "blanco": 0, "brillo": 45},
    "tenue": {"encendida": True, "blanco": 0, "brillo": 8},
    "cine": {"encendida": True, "color": "#5b3cff", "brillo": 25},
}
BLANCOS = {"calido": 0, "neutro": 50, "frio": 100}

# Memoria: datos duraderos que el amigo recuerda de Nahuel y de la casa (amigo-memoria.json, en .gitignore).
# Los guarda cuando Nahuel se lo pide o cuenta algo duradero; se ven y se borran desde su pantalla.
RUTA_MEMORIA = os.path.join(BASE, "amigo-memoria-demo.json" if DEMO else "amigo-memoria.json")
LOCK_MEMORIA = threading.Lock()
MAX_RECUERDOS = 60
MAX_LARGO = 160


def leer_memoria():
    try:
        with open(RUTA_MEMORIA, encoding="utf-8") as f:
            lista = json.load(f)
        return [r for r in lista if isinstance(r, dict) and r.get("texto")]
    except (OSError, ValueError):
        return []


def escribir_memoria(lista):
    with open(RUTA_MEMORIA, "w", encoding="utf-8") as f:
        json.dump(lista, f, ensure_ascii=False, indent=2)


def recordar(texto):
    """Guarda un dato nuevo. Devuelve (ok, detalle)."""
    texto = " ".join(str(texto).split())[:MAX_LARGO]
    if len(texto) < 4:
        return False, "no entendí qué recordar"
    with LOCK_MEMORIA:
        lista = leer_memoria()
        clave = sin_tildes(texto)
        if any(sin_tildes(r["texto"]) == clave for r in lista):
            return True, "ya lo recordaba"
        if len(lista) >= MAX_RECUERDOS:
            return False, "la memoria está llena, borrá algo de la lista"
        lista.append({"id": max([r.get("id", 0) for r in lista] + [0]) + 1, "texto": texto,
                      "fecha": datetime.now().astimezone().isoformat(timespec="seconds")})
        escribir_memoria(lista)
    return True, ""


def olvidar(fragmento):
    """Borra los recuerdos que contengan el fragmento. Devuelve (ok, detalle)."""
    clave = sin_tildes(str(fragmento))
    if len(clave) < 3:
        return False, "no entendí qué olvidar"
    with LOCK_MEMORIA:
        lista = leer_memoria()
        quedan = [r for r in lista if clave not in sin_tildes(r["texto"])]
        if len(quedan) == len(lista):
            return False, f"no recordaba nada de «{fragmento}»"
        escribir_memoria(quedan)
    return True, ""


def borrar_recuerdo(ident):
    with LOCK_MEMORIA:
        escribir_memoria([r for r in leer_memoria() if r.get("id") != ident])


def contexto_memoria():
    lista = leer_memoria()
    if not lista:
        return "Todavía no recordás nada en particular de Nahuel."
    return "Esto es lo que recordás de Nahuel y de la casa (usalo con naturalidad, sin recitarlo):\n" + \
        "\n".join(f"- {r['texto']}" for r in lista)

INSTRUCCIONES_CASA = """
Además de charlar, manejás la casa de Nahuel. Abajo tenés el estado actual.
Para hacer algo, escribí al FINAL de tu respuesta una marca por acción, con este formato exacto:
[accion:luz|NOMBRE|encender]   [accion:luz|NOMBRE|apagar]   [accion:luz|NOMBRE|brillo|50]
[accion:luz|NOMBRE|color|#ff0000]   [accion:luz|NOMBRE|blanco|calido]  (calido, neutro o frio)
[accion:escena|cine]  (apagar, prender, relax, tenue o cine; afecta a todas las luces)
NOMBRE es el nombre de una luz de la lista, o "todas". El brillo va de 1 a 100.
Las marcas solo van cuando Nahuel te ORDENA hacer algo ("apagá", "prendé", "poné", "subí el brillo"). Si charla o pregunta
(por ejemplo "¿cómo está el dormitorio?", "¿está prendida?", "¿qué hora es?"), contestá con el estado de abajo y NO pongas ninguna marca:
una pregunta nunca cambia nada. Ante la duda, no pongas marca.
Tu texto se lee en voz alta y las marcas se quitan solas: no las nombres ni las expliques.
Solo podés hacer lo de esta lista; no inventes otras acciones ni otras luces.

También tenés memoria. Si Nahuel te pide que te acuerdes de algo, o cuenta un dato duradero sobre él o la casa
(gustos, horarios, costumbres), agregá al final [memoria:frase corta y clara en tercera persona].
Ejemplo: [memoria:Nahuel prefiere la luz cálida de noche]
Si te pide que olvides algo: [olvidar:palabra clave]. No guardes charla pasajera, claves, contraseñas ni datos de tarjetas,
ni algo que ya figura en lo que recordás.
Ejemplos:
Nahuel: "apagá todo" -> "[feliz] ¡Listo, todo a oscuras! [accion:luz|todas|apagar]"
Nahuel: "¿está prendida la lámpara?" -> "[neutral] Sí, está prendida al 80%."
(Esta segunda respuesta no lleva marca porque Nahuel solo preguntó; no repitas esta nota.)
"""


def sin_tildes(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c)).lower().strip()


def cargar_amigo():
    if not os.path.exists(RUTA_AMIGO):
        return {}
    with open(RUTA_AMIGO, encoding="utf-8") as f:
        return json.load(f)


def resumen_luz(e):
    if not e.get("online"):
        return f"- {e['nombre']}: sin conexión"
    return f"- {e['nombre']}: " + (f"prendida, brillo {e['brillo']}%, color {e['color']}" if e["encendida"] else "apagada")


def contexto_casa():
    """Estado de la casa que se le pasa al amigo en cada charla."""
    ahora = datetime.now().astimezone()
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    lineas = [f"Ahora es {dias[ahora.weekday()]} {ahora:%d/%m/%Y %H:%M}.", "Luces:"]
    lineas += [resumen_luz(l.estado()) for l in LUCES.values()]
    for g in GRUPOS.values():   # pedirle "living" maneja todas las del grupo juntas
        lineas.append(f"Grupo «{g.nombre}»: " + ", ".join(l.nombre for l in g.luces()))
    try:
        propias = [e["nombre"] for e in leer_escenas()]
        if propias:
            lineas.append("Escenas que guardó Nahuel (se piden igual que las otras): " + ", ".join(propias) + ".")
        v = VIAJE.obtener()
        if v.get("ok"):
            lineas.append(f"Para llegar al trabajo a las {datetime.fromisoformat(v['llegada']):%H:%M} tiene que salir a las "
                          f"{datetime.fromisoformat(v['salida']):%H:%M} (viaje de {v['minutos']} min, {v['demora']} de demora por tráfico).")
        c = CLIMA.obtener().get("casa", {})
        if c.get("ok"):
            lineas.append(f"Clima en casa: {c['temp']:.0f}°, sensación {c['sensacion']:.0f}°, máxima {c['max']:.0f}° y mínima {c['min']:.0f}°, "
                          f"lluvia en las próximas 3 h: {c['lluvia_3h']}%.")
        a = leer_ajustes()
        d = a["despertador"]
        lineas.append(f"Despertador: {'activado a las ' + d['hora'] if d['activo'] else 'apagado'}. "
                      f"Modo trabajo: {'activado' if a['trabajo']['activo'] else 'apagado'}.")
    except Exception as e:
        anotar(f"amigo: no pude armar todo el contexto: {e}")
    return "\n".join(lineas)


def luces_por_nombre(nombre):
    n = sin_tildes(nombre)
    if n in ("todas", "todo", "todos"):
        return list(LUCES.values())
    if n in GRUPOS:
        return GRUPOS[n].luces()
    return [l for l in LUCES.values() if n in sin_tildes(l.nombre)]


def ejecutar_accion(partes):
    """Ejecuta una acción pedida por el amigo. Solo se aceptan las de la lista; devuelve (ok, detalle)."""
    tipo = sin_tildes(partes[0]) if partes else ""
    if tipo == "escena" and len(partes) >= 2 and (propia := escena_propia(partes[1])):
        fallas = aplicar_escena(propia)
        return (not fallas), ", ".join(fallas)
    if tipo == "escena" and len(partes) >= 2 and sin_tildes(partes[1]) in ESCENAS:
        cambios = ESCENAS[sin_tildes(partes[1])]
        luces = list(LUCES.values())
    elif tipo == "luz" and len(partes) >= 3:
        luces = luces_por_nombre(partes[1])
        if not luces:
            return False, f"no existe la luz «{partes[1]}»"
        accion = sin_tildes(partes[2])
        valor = partes[3].strip() if len(partes) > 3 else ""
        if accion in ("encender", "prender"):
            cambios = {"encendida": True}
        elif accion == "apagar":
            cambios = {"encendida": False}
        elif accion == "brillo" and valor.isdigit():
            cambios = {"encendida": True, "brillo": max(1, min(100, int(valor)))}
        elif accion == "color" and re.fullmatch(r"#[0-9a-fA-F]{6}", valor):
            cambios = {"encendida": True, "color": valor.lower()}
        elif accion == "blanco" and sin_tildes(valor) in BLANCOS:
            cambios = {"encendida": True, "blanco": BLANCOS[sin_tildes(valor)], "brillo": None}
        else:
            return False, "acción de luz no válida"
    else:
        return False, "acción no válida"
    def una(luz):
        c = dict(cambios)
        if "brillo" in c and c["brillo"] is None:   # blanco: conserva el brillo que tenía
            c["brillo"] = luz.estado().get("brillo") or 100
        luz.aplicar(c)
    parar_efectos([l.id for l in luces])
    _, fallas = en_paralelo(una, luces)   # todas a la vez, así un grupo cambia junto
    avisar_luces([l.id for l in luces])
    return (not fallas), ", ".join(fallas)


MARCA = re.compile(r"\[\s*(acci[oó]n|memoria|olvidar)\s*:([^\]]*)\]", re.IGNORECASE)


def sacar_acciones(crudo):
    """Separa el texto hablado de las marcas, ejecuta las marcas y avisa si alguna falló."""
    hechas = []
    for tipo, m in MARCA.findall(crudo)[:MAX_ACCIONES]:
        tipo = sin_tildes(tipo)
        if tipo == "memoria":
            partes = ["memoria", m.strip()]
            ok, detalle = recordar(m)
        elif tipo == "olvidar":
            partes = ["olvidar", m.strip()]
            ok, detalle = olvidar(m)
        else:
            partes = [p.strip() for p in m.split("|")]
            ok, detalle = ejecutar_accion(partes)
        hechas.append({"accion": "|".join(partes), "ok": ok, "detalle": detalle})
        anotar(f"amigo: {'|'.join(partes)} -> {'ok' if ok else 'falló: ' + detalle}")
    texto = " ".join(MARCA.sub("", crudo).split())
    fallas = [h["detalle"] for h in hechas if not h["ok"] and h["detalle"]]
    if fallas:
        texto += " Ojo, no pude hacer algo: " + "; ".join(fallas) + "."
    return texto, hechas


def pedir_post(url, cuerpo, headers, espera):
    req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(), headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=espera, context=SSL) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code}: {e.read().decode(errors='replace')[:300]}")


def pedir_lineas(url, cuerpo, headers, espera):
    """Como pedir_post, pero va devolviendo la respuesta línea por línea a medida que llega (streaming)."""
    req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(), headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=espera, context=SSL) as r:
            for linea in r:
                linea = linea.decode("utf-8", errors="replace").strip()
                if linea:
                    yield linea
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code}: {e.read().decode(errors='replace')[:300]}")


def pensar_local(cfg, sistema, mensajes, al_trozo=None):
    """Ollama en la PC de la casa. Si no está prendida falla enseguida (no espera a que venza el timeout)."""
    url = cfg["local_url"].rstrip("/")
    if time.time() < LOCAL_CAIDO["hasta"]:
        raise RuntimeError("la PC no respondió hace poco")
    host = urllib.parse.urlparse(url)
    try:
        socket.create_connection((host.hostname, host.port or 80), timeout=1.5).close()
    except OSError:
        LOCAL_CAIDO["hasta"] = time.time() + 30
        raise RuntimeError("la PC no está prendida")
    # Con el modelo ya cargado contesta en ~1,5 s, pero cargarlo tarda más de un minuto: mientras tanto contesta
    # Gemini y la PC lo va cargando de fondo para la próxima
    modelo = cfg.get("local_modelo", "gemma3:12b")
    try:
        with urllib.request.urlopen(f"{url}/api/ps", timeout=2) as r:
            cargados = [m.get("name", "") for m in json.load(r).get("models", [])]
    except Exception:
        cargados = [modelo]   # si no se puede saber, se prueba igual
    if modelo not in cargados and f"{modelo}:latest" not in cargados:
        calentar_local()
        raise RuntimeError("la PC está cargando el modelo")
    cuerpo = {"model": cfg.get("local_modelo", "gemma3:12b"), "stream": bool(al_trozo), "options": {"num_predict": 300},
              "keep_alive": cfg.get("local_mantener", "30m"),
              "messages": [{"role": "system", "content": sistema}, *mensajes]}
    if not al_trozo:
        return pedir_post(f"{url}/api/chat", cuerpo, {}, cfg.get("local_espera", 120)).get("message", {}).get("content", "")
    # En streaming Ollama manda una línea JSON por pedacito: {"message": {"content": "Ho"}, "done": false}
    texto = []
    for linea in pedir_lineas(f"{url}/api/chat", cuerpo, {}, cfg.get("local_espera", 120)):
        trozo = json.loads(linea).get("message", {}).get("content", "")
        if trozo:
            texto.append(trozo)
            al_trozo(trozo)
    return "".join(texto)


CALENTADO = {"hasta": 0}


def calentar_local():
    """Carga el modelo de la PC en memoria de antemano: si estaba descargado, la primera respuesta tarda ~1 minuto."""
    cfg = cargar_amigo()
    if not cfg.get("local_url") or time.time() < CALENTADO["hasta"]:
        return
    CALENTADO["hasta"] = time.time() + 120

    def trabajo():
        try:
            url = cfg["local_url"].rstrip("/")
            host = urllib.parse.urlparse(url)
            socket.create_connection((host.hostname, host.port or 80), timeout=1.5).close()
            pedir_post(f"{url}/api/generate", {"model": cfg.get("local_modelo", "gemma3:12b"),
                                               "keep_alive": cfg.get("local_mantener", "30m")}, {}, 180)
        except Exception as e:
            anotar(f"amigo: no pude precargar el modelo: {e}")
    threading.Thread(target=trabajo, daemon=True).start()


def pensar_gemini(cfg, sistema, mensajes, modelo=None, espera=60, al_trozo=None):
    base = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo or cfg.get('gemini_modelo', 'gemini-flash-lite-latest')}"
    url = base + ":generateContent"
    cuerpo = {"systemInstruction": {"parts": [{"text": sistema}]},
              "contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in mensajes],
              # sin pensar de antemano: contesta igual de bien y mucho más rápido
              "generationConfig": {"maxOutputTokens": 800, "thinkingConfig": {"thinkingLevel": "minimal"}}}
    if al_trozo:
        return pensar_gemini_en_trozos(cfg, base, cuerpo, espera, al_trozo)
    for intento in range(3):
        try:
            d = pedir_post(url, cuerpo, {"x-goog-api-key": cfg["gemini_key"]}, espera)
            break
        except RuntimeError as e:
            # 503 (alta demanda) y 429 (límite por minuto) suelen pasar solos en unos segundos
            if intento == 2 or not str(e).startswith(("503", "429")):
                raise
            time.sleep(2 + intento * 2)
    return "".join(p.get("text", "") for p in d.get("candidates", [{}])[0].get("content", {}).get("parts", []))


def pensar_gemini_en_trozos(cfg, base, cuerpo, espera, al_trozo):
    """streamGenerateContent con alt=sse: cada pedacito llega como una línea "data: {...}" (Server-Sent Events)."""
    texto = []
    for intento in range(3):
        try:
            for linea in pedir_lineas(base + ":streamGenerateContent?alt=sse", cuerpo, {"x-goog-api-key": cfg["gemini_key"]}, espera):
                if not linea.startswith("data:"):
                    continue
                d = json.loads(linea[5:])
                for p in d.get("candidates", [{}])[0].get("content", {}).get("parts", []):
                    if p.get("text") and not p.get("thought"):
                        texto.append(p["text"])
                        al_trozo(p["text"])
            return "".join(texto)
        except RuntimeError as e:
            # mismo criterio que sin streaming, pero solo si todavía no salió nada
            if texto or intento == 2 or not str(e).startswith(("503", "429")):
                raise
            time.sleep(2 + intento * 2)


def pensar_demo(sistema, mensajes, al_trozo=None):
    """Cerebro de mentira para probar el panel sin PC ni claves (solo en modo demo). En streaming larga la
    respuesta de a una palabra, como haría un modelo de verdad."""
    crudo = respuesta_demo(mensajes)
    if al_trozo:
        time.sleep(0.6)   # lo que tardaría en empezar a contestar
        for palabra in re.findall(r"\S+\s*", crudo):
            al_trozo(palabra)
            time.sleep(0.12)
    return crudo


def respuesta_demo(mensajes):
    t = sin_tildes(mensajes[-1]["content"])
    if "apag" in t:
        return "[neutral] Listo, todo apagado. [accion:luz|todas|apagar]"
    if "prend" in t:
        return "[feliz] ¡Luces prendidas! [accion:luz|todas|encender]"
    if "cine" in t:
        return "[feliz] Modo cine, che. [accion:escena|cine]"
    if "acordate" in t or "acuerdate" in t:
        return "[feliz] ¡Anotado! [memoria:Nahuel prefiere la luz cálida de noche]"
    if "olvida" in t:
        return "[neutral] Ya lo borré. [olvidar:luz cálida]"
    if "inventa" in t:
        return "[pensando] Probemos algo raro. [accion:luz|cocina|apagar]"
    if "cuento" in t or "larg" in t:
        return ("[feliz] Había una vez un robotito de dos ojitos que vivía en un panel. Cada noche apagaba las luces "
                "de a una, despacito, para que nadie se asustara. [accion:luz|todas|apagar] Y colorín colorado.")
    return "[pensando] Estoy en modo demo, Nahuel: sin cerebro de verdad."


def cerebros_disponibles(cfg):
    orden = []
    if cfg.get("local_url"):
        orden.append(("local", lambda s, m, t=None: pensar_local(cfg, s, m, t), cfg.get("local_modelo", "gemma3:12b")))
    if cfg.get("gemini_key"):
        # Primero el rápido (~1,5 s en las pruebas del 3/11; el lite tardaba 15-20 s) y el de amigo.json de respaldo
        rapido = cfg.get("gemini_rapido", "gemini-3.5-flash")
        orden.append(("gemini", lambda s, m, t=None: pensar_gemini(cfg, s, m, rapido, 20, t), rapido))
        orden.append(("gemini", lambda s, m, t=None: pensar_gemini(cfg, s, m, al_trozo=t),
                      cfg.get("gemini_modelo", "gemini-flash-lite-latest")))
    # Medido el 3/11 desde el celular: Gemini rápido ~2-5 s y la PC ~45 s (con todo el estado de la casa el
    # modelo tarda en leer). Por eso la PC va de respaldo, salvo que amigo.json diga "primero": "pc".
    if cfg.get("primero", "gemini") != "pc" and orden and orden[0][0] == "local":
        orden.append(orden.pop(0))
    if DEMO and not orden:
        orden.append(("demo", pensar_demo, "demo"))
    return orden


class FiltroMarcas:
    """En streaming, las marcas [accion:...] / [memoria:...] llegan partidas en varios pedacitos. Esto retiene lo que
    empieza con "[" hasta ver el "]": si era una marca la saca; si no (por ejemplo la emoción "[feliz]") la deja pasar."""

    def __init__(self, salida):
        self.salida, self.pendiente = salida, ""

    def agregar(self, trozo):
        self.pendiente += trozo
        listo = []
        while self.pendiente:
            i = self.pendiente.find("[")
            if i == -1:
                listo.append(self.pendiente)
                self.pendiente = ""
                break
            listo.append(self.pendiente[:i])
            j = self.pendiente.find("]", i)
            if j == -1:
                if len(self.pendiente) - i > 200:   # demasiado largo para ser una marca: no era
                    listo.append(self.pendiente[i:])
                    self.pendiente = ""
                else:
                    self.pendiente = self.pendiente[i:]
                break
            segmento = self.pendiente[i:j + 1]
            if not MARCA.fullmatch(segmento):
                listo.append(segmento)
            self.pendiente = self.pendiente[j + 1:]
        texto = "".join(listo)
        if texto:
            self.salida(texto)

    def terminar(self):
        if self.pendiente and not MARCA.fullmatch(self.pendiente):
            self.salida(self.pendiente)
        self.pendiente = ""


def pensar(sistema, mensajes, al_trozo=None, al_reiniciar=None):
    """Prueba los cerebros en orden (Gemini, después la PC). Devuelve (texto sin marcas, acciones, cerebro, texto
    crudo, charla). Con al_trozo va pasando la respuesta de a pedacitos (sin las marcas) mientras se genera; si un
    cerebro se cae a mitad de camino se llama a al_reiniciar() y el siguiente empieza de cero."""
    errores = []
    for nombre, usar, modelo in cerebros_disponibles(cargar_amigo()):
        filtro = FiltroMarcas(al_trozo) if al_trozo else None
        salio = []

        def trozo(t, filtro=filtro, salio=salio):
            salio.append(t)
            filtro.agregar(t)
        try:
            contexto = (sistema + "\n" + INSTRUCCIONES_CASA + "\n" + contexto_memoria() +
                        "\n\nEstado de la casa:\n" + contexto_casa())
            crudo = usar(contexto, mensajes, trozo) if al_trozo else usar(contexto, mensajes)
            if filtro:
                filtro.terminar()
        except Exception as e:
            errores.append(f"{nombre}: {e}")
            anotar(f"amigo: falló el cerebro {nombre}: {e}")
            if salio and al_reiniciar:
                al_reiniciar()
            continue
        if not crudo.strip():
            errores.append(f"{nombre}: respuesta vacía")
            continue
        texto, acciones = sacar_acciones(crudo)
        charla = guardar_charla(mensajes[-1]["content"], crudo, nombre, modelo, acciones)
        return texto, acciones, f"{nombre}:{modelo}", crudo, charla
    raise RuntimeError("No tengo cerebro disponible (" + "; ".join(errores) + ")" if errores else
                       "Falta configurar el cerebro en amigo.json")


# La botonera manda lo que le dijiste (WAV) a /api/voz y acá se pasa a texto: primero la PC de la casa
# (pc/oido_pc.py, Whisper, en "oido_url" de amigo.json o en el puerto 8071 de la PC del cerebro) y, si está
# apagada o falla, Gemini con la misma clave del cerebro. Devuelve (texto, quién lo entendió).
OIDO_CAIDO = {"hasta": 0}


def url_oido(cfg):
    if cfg.get("oido_url"):
        return cfg["oido_url"].rstrip("/")
    if cfg.get("local_url"):
        return f"http://{urllib.parse.urlparse(cfg['local_url']).hostname}:8071"
    return ""


def oir_pc(url, wav):
    if time.time() < OIDO_CAIDO["hasta"]:
        raise RuntimeError("la PC no respondió hace poco")
    host = urllib.parse.urlparse(url)
    try:
        socket.create_connection((host.hostname, host.port or 80), timeout=2).close()
    except OSError:
        OIDO_CAIDO["hasta"] = time.time() + 30
        raise RuntimeError("la PC no está prendida")
    req = urllib.request.Request(f"{url}/voz/transcribir", data=wav, headers={"Content-Type": "audio/wav"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("texto", "")


NADA = "(nada)"   # lo que contesta Gemini si en la grabación no se oye ninguna palabra


def oir_gemini(cfg, wav, modelo, espera):
    import base64
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
    cuerpo = {"contents": [{"role": "user", "parts": [
        {"text": "Transcribí textual lo que se dice en esta grabación (español rioplatense). Respondé solo con el "
                 f"texto, sin comillas ni comentarios. Si no se oye ninguna palabra, respondé exactamente: {NADA}"},
        {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(wav).decode()}}]}],
        # sin pensar: con eso tardaba de 20 a 45 s en vez de 2-3 s
        "generationConfig": {"maxOutputTokens": 200, "thinkingConfig": {"thinkingLevel": "minimal"}}}
    d = pedir_post(url, cuerpo, {"x-goog-api-key": cfg["gemini_key"]}, espera)
    texto = "".join(p.get("text", "") for p in d.get("candidates", [{}])[0].get("content", {}).get("parts", [])).strip()
    return "" if texto.lower() == NADA else texto


def oir(wav):
    cfg = cargar_amigo()
    errores = []
    orden = []
    if url_oido(cfg):
        orden.append(("pc", lambda: oir_pc(url_oido(cfg), wav)))
    if cfg.get("gemini_key"):
        # El más rápido primero (2-3 s en las pruebas del 3/11); el de respaldo es más lento pero casi siempre está
        rapido = cfg.get("gemini_oido_modelo", "gemini-3.5-flash")
        orden.append((rapido, lambda: oir_gemini(cfg, wav, rapido, 12)))
        orden.append(("gemini-flash-lite-latest", lambda: oir_gemini(cfg, wav, "gemini-flash-lite-latest", 20)))
    for nombre, usar in orden:
        try:
            return usar().strip().strip('"'), nombre
        except Exception as e:
            errores.append(f"{nombre}: {e}")
            anotar(f"amigo: no pude pasar la voz a texto con {nombre}: {e}")
    raise RuntimeError("No tengo oído disponible (" + "; ".join(errores) + ")" if errores else
                       "Falta configurar el oído en amigo.json")


def guardar_charla(pregunta, respuesta, cerebro, modelo, acciones):
    """Cada intercambio queda guardado: es el material para entrenar el modelo propio del amigo. Devuelve su id."""
    ident = uuid.uuid4().hex[:12]
    with LOCK_CHARLAS, open(RUTA_CHARLAS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": ident, "fecha": datetime.now().astimezone().isoformat(timespec="seconds"),
                            "cerebro": cerebro, "modelo": modelo, "pregunta": pregunta, "respuesta": respuesta,
                            "acciones": acciones}, ensure_ascii=False) + "\n")
    return ident


# ---- Calificaciones: 👍/👎 de Nahuel a cada respuesta, para quedarse con las buenas al entrenar ----
RUTA_CALIF = os.path.join(BASE, "amigo-calificaciones-demo.json" if DEMO else "amigo-calificaciones.json")
LOCK_CALIF = threading.Lock()
ID_CHARLA = re.compile(r"[0-9a-f]{12}")


def leer_calificaciones():
    try:
        with open(RUTA_CALIF, encoding="utf-8") as f:
            datos = json.load(f)
        return datos if isinstance(datos, dict) else {}
    except (OSError, ValueError):
        return {}


def calificar(ident, voto, mejor=""):
    """voto: 1 (buena), -1 (mala) o 0 (sacar la nota). En las malas, `mejor` es cómo debió responder (opcional)."""
    if not isinstance(ident, str) or not ID_CHARLA.fullmatch(ident) or voto not in (-1, 0, 1):
        raise ValueError("calificación no válida")
    with LOCK_CALIF:
        notas = leer_calificaciones()
        if voto == 0:
            notas.pop(ident, None)
        else:
            notas[ident] = {"voto": voto, "mejor": " ".join(str(mejor or "").split())[:500],
                            "fecha": datetime.now().astimezone().isoformat(timespec="seconds")}
        with open(RUTA_CALIF, "w", encoding="utf-8") as f:
            json.dump(notas, f, ensure_ascii=False, indent=1)


def resumen_calificaciones():
    notas = leer_calificaciones().values()
    return {"buenas": sum(n["voto"] == 1 for n in notas), "malas": sum(n["voto"] == -1 for n in notas),
            "corregidas": sum(n["voto"] == -1 and bool(n.get("mejor")) for n in notas)}


def armar_entrenamiento():
    """Charlas para afinar el modelo (formato de mensajes, una por línea): las 👍 tal cual y las 👎 con la respuesta
    que Nahuel escribió. Las 👎 sin corrección y las que no calificó quedan afuera."""
    notas, filas = leer_calificaciones(), []
    try:
        with open(RUTA_CHARLAS, encoding="utf-8") as f:
            for linea in f:
                try:
                    c = json.loads(linea)
                except ValueError:
                    continue
                n = notas.get(c.get("id"))
                if not n:
                    continue
                if n["voto"] == 1:
                    respuesta = c["respuesta"]
                elif n.get("mejor"):
                    respuesta = n["mejor"] if re.match(r"\s*\[\w+\]", n["mejor"]) else "[neutral] " + n["mejor"]
                else:
                    continue
                filas.append(json.dumps({"messages": [{"role": "user", "content": c["pregunta"]},
                                                      {"role": "assistant", "content": respuesta}]}, ensure_ascii=False))
    except OSError:
        pass
    return "\n".join(filas) + ("\n" if filas else "")


# ---- El amigo habla donde estés ----
# El amigo se puede abrir desde varias pantallas: el panel, la PC (pc/amigo_pc.py) o el celular. Cada una consulta
# /api/amigo/avisos cada pocos segundos (así se sabe cuáles están abiertas) y avisa cuando la tocás
# (/api/amigo/presencia). Lo que el amigo diga sin que le pregunten (/api/amigo/aviso) va a una sola pantalla:
# la que usaste hace menos de 20 minutos, o si no el panel.

RUTA_AJUSTES_AMIGO = os.path.join(BASE, "amigo-ajustes-demo.json" if DEMO else "amigo-ajustes.json")
AJUSTES_AMIGO_BASE = {"salida": "auto"}   # salida: auto, pc, panel o celu
PANTALLAS = ("panel", "pc", "celu")
CONECTADA_SEG = 15        # una pantalla que no consultó en este rato se da por cerrada
RECIENTE_SEG = 20 * 60    # "estás ahí" si la tocaste hace menos de esto
AVISO_VENCE_SEG = 5 * 60  # lo que nadie recibió en este rato ya no tiene sentido decirlo
LOCK_PRESENCIA = threading.Lock()
VISTA = {}     # pantalla -> última consulta
TOCADA = {}    # pantalla -> último toque o mensaje
AVISOS = []    # {"id", "texto", "destino", "hora"}


def leer_ajustes_amigo():
    ajustes = dict(AJUSTES_AMIGO_BASE)
    try:
        with open(RUTA_AJUSTES_AMIGO, encoding="utf-8") as f:
            ajustes.update({k: v for k, v in json.load(f).items() if k in AJUSTES_AMIGO_BASE})
    except (OSError, ValueError):
        pass
    return ajustes


def guardar_ajustes_amigo(nuevos):
    with LOCK_PRESENCIA:
        ajustes = leer_ajustes_amigo()
        if nuevos.get("salida") in ("auto",) + PANTALLAS:
            ajustes["salida"] = nuevos["salida"]
        with open(RUTA_AJUSTES_AMIGO, "w", encoding="utf-8") as f:
            json.dump(ajustes, f, ensure_ascii=False, indent=2)
        return ajustes


def pantalla_valida(nombre):
    return nombre if nombre in PANTALLAS else "panel"


def pantallas_conectadas(ahora):
    """Las que consultaron hace poco o tienen el WebSocket abierto."""
    por_ws = CANAL.pantallas()
    return [p for p in PANTALLAS if p in por_ws or ahora - VISTA.get(p, 0) < CONECTADA_SEG]


def donde_hablar(ahora=None):
    """A qué pantalla va lo que el amigo dice por su cuenta."""
    ahora = ahora or time.time()
    conectadas = pantallas_conectadas(ahora)
    salida = leer_ajustes_amigo()["salida"]
    if salida in conectadas:
        return salida
    recientes = [p for p in conectadas if ahora - TOCADA.get(p, 0) < RECIENTE_SEG]
    if recientes:
        return max(recientes, key=lambda p: TOCADA.get(p, 0))
    if salida in PANTALLAS:     # elegida a mano pero cerrada: la espera
        return salida
    return "panel"


def estado_amigo():
    ahora = time.time()
    with LOCK_PRESENCIA:
        return {**leer_ajustes_amigo(), "habla_en": donde_hablar(ahora),
                "conectadas": pantallas_conectadas(ahora),
                "pendientes": {p: sum(a["destino"] == p for a in AVISOS) for p in PANTALLAS}}


def nuevo_aviso(texto):
    texto = str(texto).strip()[:500]
    if not texto:
        raise ValueError("texto vacío")
    with LOCK_PRESENCIA:
        ahora = time.time()
        AVISOS[:] = [a for a in AVISOS if ahora - a["hora"] < AVISO_VENCE_SEG]
        aviso = {"id": uuid.uuid4().hex[:12], "texto": texto, "destino": donde_hablar(ahora), "hora": ahora}
        AVISOS.append(aviso)
    # Si esa pantalla tiene el WebSocket abierto le llega ya; si no, queda en la lista hasta que la venga a buscar
    if CANAL.mandar_a(aviso["destino"], "aviso", solo_rol="amigo", id=aviso["id"], texto=aviso["texto"]):
        with LOCK_PRESENCIA:
            AVISOS[:] = [a for a in AVISOS if a["id"] != aviso["id"]]
    else:   # la cara no está abierta: el inicio del panel la abre y, al conectarse, se lleva el aviso
        CANAL.mandar_a(aviso["destino"], "hay_aviso", solo_rol="inicio")
    return aviso


def avisos_para(pantalla):
    """La pantalla pasa a buscar lo suyo; consultar cuenta como estar abierta."""
    with LOCK_PRESENCIA:
        ahora = time.time()
        VISTA[pantalla] = ahora
        mios = [a for a in AVISOS if a["destino"] == pantalla and ahora - a["hora"] < AVISO_VENCE_SEG]
        AVISOS[:] = [a for a in AVISOS if a["destino"] != pantalla and ahora - a["hora"] < AVISO_VENCE_SEG]
        return [{"id": a["id"], "texto": a["texto"]} for a in mios]


def tocar(pantalla):
    with LOCK_PRESENCIA:
        TOCADA[pantalla] = VISTA[pantalla] = time.time()


# ---- El amigo mira lo que hacés en la PC ----
# pc/ojo_pc.py avisa qué tipo de cosa tenés en primer plano (solo una categoría y el nombre de la app, nunca el
# título de la ventana ni lo que escribís) y si estás quieto. Todas las pantallas abiertas del amigo lo consultan
# en /api/amigo/pc y reaccionan con cara y ruidito.
CATEGORIAS_PC = ("programando", "navegando", "video", "musica", "juego", "charla", "oficina", "inactivo", "vuelve",
                 "descanso")
EVENTO_PC = {}   # {"id", "categoria", "app", "hora"}


def nuevo_evento_pc(datos):
    categoria = str(datos.get("categoria", ""))
    if categoria not in CATEGORIAS_PC:
        raise ValueError("categoría desconocida")
    evento = {"id": uuid.uuid4().hex[:12], "categoria": categoria, "app": str(datos.get("app", ""))[:40],
              "hora": time.time()}
    with LOCK_PRESENCIA:
        EVENTO_PC.clear()
        EVENTO_PC.update(evento)
    CANAL.avisar("pc", **evento, hace=0)
    return evento


def evento_pc():
    with LOCK_PRESENCIA:
        return {**EVENTO_PC, "hace": round(time.time() - EVENTO_PC["hora"])} if EVENTO_PC else {}


class Handler(BaseHTTPRequestHandler):
    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        if self.path.split("?")[0] == "/ws":
            return self._websocket()
        if self.path == "/api/luces":
            return self._json([l.estado() for l in LUCES.values()])
        if self.path == "/api/grupos":
            return self._json([g.estado() for g in GRUPOS.values()])
        if self.path == "/api/efectos":
            return self._json({sala: e["efecto"] for sala, e in CORRIENDO.items()})
        if self.path == "/api/salas":   # solo qué luces tiene cada grupo, sin preguntarle nada a las luces
            return self._json([{"id": i, "nombre": g.nombre, "luces": g.ids} for i, g in GRUPOS.items()])
        if self.path == "/api/escenas":
            return self._json(leer_escenas())
        if self.path == "/api/viaje":
            return self._json(VIAJE.obtener())
        if self.path == "/api/clima":
            return self._json(CLIMA.obtener())
        if self.path == "/api/ajustes":
            return self._json({**leer_ajustes(), "estado": ESTADO})
        if self.path == "/api/memoria":
            return self._json(leer_memoria())
        if self.path == "/api/calificaciones":
            return self._json(resumen_calificaciones())
        if self.path.startswith("/api/amigo"):
            ruta, _, consulta = self.path.partition("?")
            pantalla = pantalla_valida(urllib.parse.parse_qs(consulta).get("pantalla", [""])[0])
            if ruta == "/api/amigo/avisos":   # la pantalla del amigo se lleva lo que le toca decir
                return self._json(avisos_para(pantalla))
            if ruta == "/api/amigo/pc":       # lo último que pasó en la PC
                return self._json(evento_pc())
            if ruta == "/api/amigo":          # el inicio del panel también cuenta como pantalla abierta
                if consulta:
                    with LOCK_PRESENCIA:
                        VISTA[pantalla] = time.time()
                return self._json(estado_amigo())
        if self.path == "/api/entrenamiento":   # se baja desde el navegador, para llevarlo a Colab
            cuerpo = armar_entrenamiento().encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="entrenamiento-amigo.jsonl"')
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            return self.wfile.write(cuerpo)
        if self.path == "/salud":   # así la página del amigo sabe que está dentro del panel
            calentar_local()        # y de paso se va cargando el modelo mientras Nahuel escribe
            cfg = cargar_amigo()
            return self._json({"panel": True, "tieneCerebro": bool(cerebros_disponibles(cfg)), "tieneVoz": bool(cfg.get("voz_url")),
                               "nombre": str(cfg.get("nombre") or NOMBRE_AMIGO)[:30]})
        self._estatico()

    def _websocket(self):
        """/ws?pantalla=panel&rol=amigo — la conexión queda abierta y por acá van los avisos en vivo y el cerebro en
        streaming. Mensajes que entiende: {"tipo": "pensar", "id", "sistema", "mensajes"} y {"tipo": "toque"}."""
        consulta = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        rol = consulta.get("rol", ["inicio"])[0]
        if rol not in ("inicio", "amigo", "botonera"):
            rol = "inicio"
        pantalla = "botonera" if rol == "botonera" else pantalla_valida(consulta.get("pantalla", [""])[0])
        conexion = tiempo_real.aceptar(self, CANAL, pantalla, rol)
        if conexion is None:
            return
        anotar(f"tiempo real: se conectó {rol} ({pantalla})")
        try:
            if rol == "amigo":   # lo que quedó esperando mientras estaba cerrada
                for a in avisos_para(pantalla):
                    conexion.mandar("aviso", **a)
            for mensaje in conexion.mensajes():
                self._mensaje_ws(conexion, mensaje)
        finally:
            CANAL.sacar(conexion)
            conexion.cerrar()
            if pantalla in PANTALLAS:   # cuenta como vista recién, igual que si hubiera consultado
                with LOCK_PRESENCIA:
                    VISTA[pantalla] = time.time()
            anotar(f"tiempo real: se fue {rol} ({pantalla})")

    def _mensaje_ws(self, conexion, mensaje):
        tipo = mensaje.get("tipo")
        if tipo == "toque" and conexion.pantalla in PANTALLAS:
            tocar(conexion.pantalla)
        elif tipo == "pensar":
            # en otro hilo: mientras piensa, esta conexión sigue atendiendo pings y otros mensajes
            threading.Thread(target=pensar_por_ws, args=(conexion, mensaje), daemon=True).start()

    def _estatico(self):
        """Sirve los archivos de web/ (solo de esa carpeta)."""
        ruta = self.path.split("?")[0]
        if ruta.endswith("/"):
            ruta += "index.html"
        destino = os.path.realpath(os.path.join(WEB, ("index.html" if ruta == "/" else ruta.lstrip("/"))))
        if not destino.startswith(os.path.realpath(WEB) + os.sep) or not os.path.isfile(destino):
            return self.send_error(404)
        with open(destino, "rb") as f:
            cuerpo = f.read()
        self.send_response(200)
        self.send_header("Content-Type", TIPOS.get(os.path.splitext(destino)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_POST(self):
        if self.path == "/api/voz":   # la botonera manda un WAV con lo que le dijiste; devuelve {"texto": ...}
            try:
                wav = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if len(wav) < 1000 or wav[:4] != b"RIFF":
                    return self._json({"error": {"message": "eso no es una grabación"}}, 400)
                texto, oido = oir(wav)
                return self._json({"texto": texto, "oido": oido})
            except Exception as e:
                return self._json({"error": {"message": str(e)}}, 500)
        try:
            largo = int(self.headers.get("Content-Length", 0))
            cuerpo = json.loads(self.rfile.read(largo) or b"{}")
        except Exception as e:
            return self._json({"error": str(e)}, 400)
        if self.path == "/api/ajustes":
            try:
                return self._json({**guardar_ajustes(cuerpo), "estado": ESTADO})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if self.path == "/api/calificar":
            try:
                calificar(cuerpo.get("charla"), cuerpo.get("voto"), cuerpo.get("mejor", ""))
                return self._json(resumen_calificaciones())
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if self.path == "/api/amigo":   # {"salida": "auto"}
            guardar_ajustes_amigo(cuerpo)
            return self._json(estado_amigo())
        if self.path == "/api/amigo/presencia":   # {"pantalla": "pc"}: la tocaste recién
            tocar(pantalla_valida(cuerpo.get("pantalla")))
            return self._json({"ok": True})
        if self.path == "/api/amigo/pc":   # {"categoria": "video", "app": "YouTube"}: lo manda pc/ojo_pc.py
            try:
                return self._json(nuevo_evento_pc(cuerpo))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if self.path == "/api/amigo/aviso":   # {"texto": "[feliz] ..."}: el amigo habla sin que le pregunten
            try:
                return self._json(nuevo_aviso(cuerpo.get("texto", "")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if self.path == "/api/memoria/borrar":
            borrar_recuerdo(cuerpo.get("id"))
            return self._json(leer_memoria())
        if self.path == "/hablar":   # la voz del amigo vive en la PC (pc/voz_pc.py); acá solo se le pasa el texto
            url = cargar_amigo().get("voz_url")
            if not url:
                return self._json({"error": {"message": "Falta voz_url en amigo.json"}}, 404)
            try:
                # con la PC apagada, en 2 segundos ya se sabe: así la pantalla cae enseguida a la voz del navegador
                destino = urllib.parse.urlsplit(url)
                socket.create_connection((destino.hostname, destino.port or 80), timeout=2).close()
                req = urllib.request.Request(url.rstrip("/") + "/hablar", json.dumps({"texto": cuerpo.get("texto", "")}).encode(),
                                             {"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    audio = r.read()
            except Exception as e:
                return self._json({"error": {"message": f"La voz no responde ({e})"}}, 502)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            return self.wfile.write(audio)
        if self.path == "/cerebro":
            try:
                texto, acciones, cerebro, crudo, charla = pensar(cuerpo["sistema"], cuerpo["mensajes"])
                return self._json({"texto": texto, "acciones": acciones, "cerebro": cerebro, "crudo": crudo, "charla": charla})
            except Exception as e:   # la cara muestra el error en vez de quedarse colgada
                return self._json({"error": {"message": str(e)}}, 500)
        if self.path in ("/api/probar/despertador", "/api/probar/trabajo"):
            modo = self.path.rsplit("/", 1)[1]
            threading.Thread(target=probar, args=(modo, leer_ajustes()[modo]["luces"]), daemon=True).start()
            return self._json({"ok": True})
        if self.path == "/api/dormir":   # {"empezar": true} usa las luces y minutos de los ajustes; {"empezar": false} lo corta
            if cuerpo.get("empezar"):
                d = leer_ajustes()["dormir"]
                if not empezar_dormir(d["luces"], d["minutos"]):
                    return self._json({"error": "No hay ninguna de esas luces prendida"}, 400)
            else:
                cancelar_dormir()
            return self._json({**leer_ajustes(), "estado": ESTADO})
        if self.path == "/api/escenas":   # {"nombre", "luces": [ids]}: guarda cómo están ahora
            try:
                return self._json(guardar_escena(cuerpo.get("nombre", ""), cuerpo.get("luces") or []))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if self.path == "/api/escenas/borrar":
            return self._json(borrar_escena(cuerpo.get("id")))
        if self.path == "/api/escenas/aplicar":
            escena = next((e for e in leer_escenas() if e["id"] == cuerpo.get("id")), None)
            if escena is None:
                return self._json({"error": "escena desconocida"}, 404)
            return self._json({"ok": True, "fallas": aplicar_escena(escena)})
        if self.path == "/api/efecto":   # {"sala": "living", "efecto": "fiesta"}; efecto vacío lo apaga
            sala = sin_tildes(str(cuerpo.get("sala", "")))
            if sala not in GRUPOS:
                return self._json({"error": "sala desconocida"}, 404)
            if cuerpo.get("efecto") in EFECTOS:
                correr_efecto(sala, cuerpo["efecto"])
            else:
                parar_efectos(GRUPOS[sala].ids)
            return self._json({s: e["efecto"] for s, e in CORRIENDO.items()})
        if self.path == "/api/musica":
            musica(cuerpo)
            return self._json({"ok": True})
        if self.path.startswith("/api/grupos/"):
            grupo = GRUPOS.get(sin_tildes(urllib.parse.unquote(self.path.rsplit("/", 1)[1])))
            if grupo is None:
                return self._json({"error": "grupo desconocido"}, 404)
            parar_efectos(grupo.ids)
            try:
                grupo.aplicar(cuerpo)
            except SinConexion:
                pass   # como con una luz sola: la botonera toma un error como que se cayó el panel
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            avisar_luces(grupo.ids)
            return self._json(grupo.estado())
        if not self.path.startswith("/api/luces/"):
            return self.send_error(404)
        luz = LUCES.get(self.path.rsplit("/", 1)[1])
        if luz is None:
            return self._json({"error": "luz desconocida"}, 404)
        parar_efectos([luz.id])
        try:
            luz.aplicar(cuerpo)
        except SinConexion:
            pass   # el estado de abajo ya dice que está sin conexión
        except Exception as e:
            return self._json({"error": str(e)}, 400)
        avisar_luces([luz.id])
        self._json(luz.estado())

    def log_message(self, *args):
        pass


def pensar_por_ws(conexion, mensaje):
    """Igual que /cerebro, pero manda la respuesta de a pedacitos: "trozo" (varios), "reinicio" (si un cerebro se
    cayó a mitad de camino y empieza otro: hay que borrar lo mostrado) y al final "respuesta" o "error"."""
    ident = mensaje.get("id")
    try:
        texto, acciones, cerebro, crudo, charla = pensar(
            str(mensaje.get("sistema", "")), list(mensaje.get("mensajes") or []),
            al_trozo=lambda t: conexion.mandar("trozo", id=ident, texto=t),
            al_reiniciar=lambda: conexion.mandar("reinicio", id=ident))
        conexion.mandar("respuesta", id=ident, texto=texto, acciones=acciones, cerebro=cerebro, crudo=crudo, charla=charla)
    except Exception as e:
        conexion.mandar("error", id=ident, mensaje=str(e))


class Servidor(ThreadingHTTPServer):
    # En Windows, reusar el puerto deja que dos servidores escuchen a la vez y las consultas se reparten entre ambos.
    allow_reuse_address = os.name != "nt"


if __name__ == "__main__":
    LUCES = {l.id: l for l in cargar_luces()}
    GRUPOS = cargar_grupos()
    try:
        servidor = Servidor(("0.0.0.0", PUERTO), Handler)
    except OSError:
        sys.exit(f"El puerto {PUERTO} ya está en uso: cerrá el otro servidor del panel antes de abrir este.")
    if not DEMO:
        for luz in LUCES.values():
            threading.Thread(target=luz.vigilar, daemon=True).start()
    threading.Thread(target=bucle_automatico, daemon=True).start()
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), f"Panel de luces en http://localhost:{PUERTO}" + (" (modo demo)" if DEMO else ""), flush=True)
    servidor.serve_forever()
