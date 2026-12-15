"""El amigo en la PC: abre la pantalla del amigo del panel en el navegador de la PC, con su micrófono y sus parlantes.

El navegador solo deja usar el micrófono en páginas seguras (https o localhost), y el panel es http://<celular>:8080.
Por eso este programa hace de puente: sirve en http://localhost:8070 todo lo que le pide al panel, y la página
se abre con ?pantalla=pc para que el panel sepa que es la PC (y el amigo hable por acá cuando la estés usando).
Solo usa la biblioteca estándar:
  python amigo_pc.py --panel http://192.168.0.20:8080 [--puerto 8070] [--sin-abrir]
Con /amigo/?proyector muestra solo la cara, más viva: le suma proyector/vivo.js y vivo.css, que se sirven desde
esta PC (no hace falta tocar el celular), y /proyector/estado, con lo que pasa en la PC (ver sentidos.py).
"""
import argparse
import json
import os
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sentidos import Sentidos

PANEL = ""

# Modo proyector (/amigo/?proyector): solo la cara, en negro y a pantalla completa. Lo agrega este puente, así no
# hace falta tocar el celular. Lo abre proyector.bat en la segunda pantalla (el proyector).
ESTILO_PROYECTOR = b"""<style>
html, body { background: #000 !important; cursor: none; overflow: hidden; }
#app { width: 100vw !important; height: 100vh; justify-content: center; gap: 0 !important; }
#app > :not(#cara), body > :not(#app) { display: none !important; }
#cara { width: min(100vw, 133vh) !important; }
#pantalla { fill: #000 !important; stroke: none !important; }
.tapa { fill: #000 !important; }
</style><link rel="stylesheet" href="/proyector/vivo.css">"""
SCRIPT_PROYECTOR = b'<script src="/proyector/vivo.js"></script>'
CARPETA_PROYECTOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proyector")
TIPOS = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
sentidos = None   # se crea al arrancar el puente
ESPERA = 120   # el cerebro puede tardar más de un minuto si el modelo se estaba cargando


class Puente(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _pasar(self, cuerpo=None):
        req = urllib.request.Request(PANEL + self.path, data=cuerpo, method=self.command)
        if self.headers.get("Content-Type"):
            req.add_header("Content-Type", self.headers["Content-Type"])
        try:
            with urllib.request.urlopen(req, timeout=ESPERA) as r:
                codigo, tipo, datos = r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            codigo, tipo, datos = e.code, e.headers.get("Content-Type", ""), e.read()
        except Exception as e:   # el celular apagado o fuera de la red
            codigo, tipo = 502, "application/json"
            datos = ('{"error": {"message": "No encuentro el panel en %s (%s)"}}' % (PANEL, e)).encode()
        if "proyector" in self.path and "html" in tipo and b"</head>" in datos:
            datos = datos.replace(b"</head>", ESTILO_PROYECTOR + b"</head>", 1)
            datos = datos.replace(b"</body>", SCRIPT_PROYECTOR + b"</body>", 1)
        self.send_response(codigo)
        if tipo:
            self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(datos)

    def _local(self, tipo, datos):
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(datos)

    def do_GET(self):
        ruta = self.path.split("?")[0]
        if ruta == "/proyector/estado":   # lo que pasa en esta PC, para la cara del proyector
            return self._local("application/json", json.dumps(sentidos.estado).encode())
        if ruta.startswith("/proyector/"):
            nombre = os.path.basename(ruta)
            archivo = os.path.join(CARPETA_PROYECTOR, nombre)
            if nombre and os.path.isfile(archivo):
                with open(archivo, "rb") as f:
                    return self._local(TIPOS.get(os.path.splitext(nombre)[1], "application/octet-stream"), f.read())
        self._pasar()

    def do_POST(self):
        self._pasar(self.rfile.read(int(self.headers.get("Content-Length", 0))))


class Servidor(ThreadingHTTPServer):
    allow_reuse_address = False   # en Windows, reusar el puerto dejaría abrir dos puentes a la vez


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--panel", required=True, help="dirección del panel, por ejemplo http://192.168.0.20:8080")
    p.add_argument("--puerto", type=int, default=8070)
    p.add_argument("--sin-abrir", action="store_true", help="no abrir el navegador")
    a = p.parse_args()
    PANEL = a.panel.rstrip("/")
    url = f"http://localhost:{a.puerto}/amigo/?panel&pantalla=pc"
    try:
        servidor = Servidor(("127.0.0.1", a.puerto), Puente)   # solo para esta PC
    except OSError:   # ya estaba abierto: alcanza con abrir la página
        if not a.sin_abrir:
            webbrowser.open(url)
        raise SystemExit
    sentidos = Sentidos()
    print(f"El amigo en la PC: {url} (panel: {PANEL})")
    if not a.sin_abrir:
        webbrowser.open(url)
    servidor.serve_forever()
