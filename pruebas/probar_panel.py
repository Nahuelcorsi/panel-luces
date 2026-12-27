"""Pruebas del servidor con lámparas Tuya simuladas (no hace falta tinytuya ni tocar las luces de verdad).

    python pruebas/probar_panel.py
"""
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEMORA, DEMORA_CAIDA = .05, .6
FALLA = {"Error": "Network Error: Device Unreachable", "Err": "905", "Payload": None}
APARATOS = {}   # id -> cómo está la lámpara "de verdad"


class LamparaTuya:
    def __init__(self, ident, ip, clave, version=3.5):
        self.e = APARATOS[ident]

    def _hacer(self, **cambios):
        time.sleep(DEMORA_CAIDA if self.e["caida"] else DEMORA)
        if self.e["caida"]:
            return dict(FALLA)
        self.e.update(cambios)
        self.e["ordenes"] += 1
        return {"dps": {}}

    def state(self):
        r = self._hacer()
        return r if "Err" in r else {k: self.e[k] for k in ("is_on", "mode", "brightness", "colourtemp", "colour")}

    def turn_on(self): return self._hacer(is_on=True)
    def turn_off(self): return self._hacer(is_on=False)
    def set_brightness_percentage(self, b): return self._hacer(brightness=b * 10)
    def set_white_percentage(self, b, t): return self._hacer(mode="white", brightness=b * 10, colourtemp=t * 10)
    def set_hsv(self, h, s, v):
        return self._hacer(mode="colour", colour="%04x%04x%04x" % (round(h * 360), round(s * 1000), round(v * 1000)))
    def set_socketTimeout(self, _): pass
    def set_socketRetryLimit(self, _): pass
    def close(self): pass


sys.modules["tinytuya"] = types.SimpleNamespace(BulbDevice=LamparaTuya, find_device=lambda i: None)
import server as s  # noqa: E402


class Pruebas(unittest.TestCase):
    def setUp(self):
        self.carpeta = tempfile.TemporaryDirectory()
        s.RUTA_AJUSTES = os.path.join(self.carpeta.name, "ajustes.json")
        s.RUTA_ESCENAS = os.path.join(self.carpeta.name, "escenas.json")
        s.anotar = lambda t: None
        APARATOS.clear()
        for n in ("a", "b", "c"):
            APARATOS[n] = {"is_on": True, "mode": "white", "brightness": 800, "colourtemp": 0, "colour": "000003e803e8",
                           "caida": n == "c", "ordenes": 0}
        s.LUCES = {n: s.LuzTuya({"id": n, "name": n.upper(), "key": "x", "ip": "1"}) for n in APARATOS}
        s.GRUPOS = {"living": s.Grupo("Living", ["a", "c"])}
        s.HECHO.clear(); s.ENVIADO.clear(); s.CORRIENDO.clear()
        for luz in s.LUCES.values():
            luz.consultar()

    def tearDown(self):
        s.cancelar_dormir()
        time.sleep(.15)
        self.carpeta.cleanup()

    def test_estado_no_espera_a_la_luz_caida(self):
        t = time.time()
        estados = [l.estado() for l in s.LUCES.values()]
        self.assertLess(time.time() - t, .02)
        self.assertEqual([e["online"] for e in estados], [True, True, False])

    def test_se_entera_de_cambios_de_afuera_y_de_que_volvio(self):
        s.CADA_CUANTO_SEG = s.CADA_CUANTO_CAIDA_SEG = .1
        for i in "bc":
            threading.Thread(target=s.LUCES[i].vigilar, daemon=True).start()
        APARATOS["b"]["is_on"] = False
        APARATOS["c"]["caida"] = False
        time.sleep(1.6)
        self.assertFalse(s.LUCES["b"].estado()["encendida"])
        self.assertTrue(s.LUCES["c"].estado()["online"])

    def test_cambio_se_ve_al_instante_y_coincide_con_la_luz(self):
        luz = s.LUCES["a"]
        for orden in ({"color": "#ff0000", "brillo": 40}, {"blanco": 50, "brillo": 70}, {"brillo": 20}, {"encendida": False}):
            luz.aplicar(orden)
            visto = luz.estado()
            luz.consultar()
            self.assertEqual(visto, luz.estado(), orden)

    def test_luz_caida_avisa_y_orden_mala_no_la_da_por_caida(self):
        with self.assertRaises(s.SinConexion):
            s.LUCES["c"].aplicar({"encendida": True})
        with self.assertRaises(ValueError):
            s.LUCES["a"].aplicar({"brillo": "mucho"})
        self.assertTrue(s.LUCES["a"].estado()["online"])

    def test_grupo_con_una_caida_cambia_las_demas(self):
        s.GRUPOS["living"].aplicar({"encendida": False})
        self.assertFalse(APARATOS["a"]["is_on"])

    def test_despertador_reintenta_la_que_no_contesto(self):
        ahora = datetime.now().astimezone().replace(hour=7, minute=0, second=0, microsecond=0)
        s.guardar_ajustes({"despertador": {"activo": True, "hora": "07:00", "dias": [ahora.isoweekday()], "luces": ["a", "c"]}})
        s.vuelta_automatica(ahora)
        self.assertEqual(APARATOS["a"]["brightness"], 1000)
        self.assertIn("C", s.ESTADO["despertador"]["error"])
        self.assertFalse(s.HECHO)
        APARATOS["c"]["caida"] = False
        s.vuelta_automatica(ahora + timedelta(minutes=1))
        self.assertTrue(APARATOS["c"]["is_on"])
        self.assertTrue(s.HECHO)
        self.assertIsNone(s.ESTADO["despertador"]["error"])

    def test_despertador_no_insiste_para_siempre(self):
        ahora = datetime.now().astimezone().replace(hour=7, minute=4, second=40, microsecond=0)
        s.guardar_ajustes({"despertador": {"activo": True, "hora": "07:00", "dias": [ahora.isoweekday()], "luces": ["c"]}})
        s.vuelta_automatica(ahora)
        self.assertTrue(s.HECHO)

    def test_dormir_baja_apaga_y_recuerda_el_brillo(self):
        s.LUCES["b"].aplicar({"encendida": False})
        self.assertEqual(s.empezar_dormir(["a", "b", "c"], 2 / 60), 1)   # solo la prendida que contesta
        time.sleep(1)
        self.assertLess(APARATOS["a"]["brightness"], 800)
        self.assertTrue(APARATOS["a"]["is_on"])
        time.sleep(1.8)
        self.assertFalse(APARATOS["a"]["is_on"])
        self.assertIsNone(s.DORMIR["tanda"])
        s.LUCES["a"].consultar()
        self.assertEqual(s.LUCES["a"].estado()["brillo"], 80)
        s.LUCES["a"].aplicar({"encendida": True})
        self.assertEqual((APARATOS["a"]["is_on"], APARATOS["a"]["brightness"]), (True, 800))

    def test_dormir_suelta_la_que_tocaste(self):
        self.assertEqual(s.empezar_dormir(["a", "b"], 2 / 60), 2)
        time.sleep(.5)
        s.parar_efectos(["a"])
        s.LUCES["a"].aplicar({"brillo": 90})
        time.sleep(2.2)
        self.assertEqual((APARATOS["a"]["is_on"], APARATOS["a"]["brightness"]), (True, 900))
        self.assertFalse(APARATOS["b"]["is_on"])

    def test_dormir_cancelado_no_sigue(self):
        s.empezar_dormir(["a"], 2 / 60)
        time.sleep(.5)
        s.cancelar_dormir()
        time.sleep(.1)
        n = APARATOS["a"]["ordenes"]
        time.sleep(.5)
        self.assertEqual(APARATOS["a"]["ordenes"], n)

    def test_escena_guarda_y_vuelve(self):
        s.LUCES["a"].aplicar({"color": "#ff0000", "brillo": 30})
        s.LUCES["b"].aplicar({"encendida": False})
        [e] = s.guardar_escena("  Peli  ", ["a", "b", "c"])
        self.assertEqual(set(e["luces"]), {"a", "b"})   # la caída no entra
        s.LUCES["a"].aplicar({"blanco": 100, "brillo": 100})
        s.LUCES["b"].aplicar({"encendida": True})
        self.assertEqual(s.aplicar_escena(s.escena_propia("peli")), [])
        self.assertEqual((s.LUCES["a"].estado()["color"], s.LUCES["a"].estado()["brillo"]), ("#ff0000", 30))
        self.assertFalse(APARATOS["b"]["is_on"])
        self.assertEqual(len(s.guardar_escena("PELI", ["a"])), 1)   # mismo nombre: reemplaza
        self.assertEqual(s.borrar_escena(e["id"]), [])

    def test_dormir_no_prende_la_que_apagaron_desde_otra_app(self):
        s.empezar_dormir(["a", "b"], 2 / 60)
        time.sleep(.4)
        APARATOS["a"]["is_on"] = False
        time.sleep(.6)
        self.assertFalse(APARATOS["a"]["is_on"])
        self.assertEqual(s.DORMIR["tanda"]["ids"], {"b"})

    def test_cortar_dormir_frena_la_orden_que_esperaba(self):
        s.empezar_dormir(["a"], 2 / 60)
        luz = s.LUCES["a"]
        with luz.lock:
            time.sleep(.4)   # hay un paso esperando el candado
            s.cancelar_dormir()
            brillo = APARATOS["a"]["brightness"]
        time.sleep(.5)
        self.assertEqual(APARATOS["a"]["brightness"], brillo)

    def test_despertador_repite_a_la_que_se_corto_y_volvio(self):
        ahora = datetime.now().astimezone().replace(hour=7, minute=0, second=0, microsecond=0)
        s.guardar_ajustes({"despertador": {"activo": True, "hora": "07:00", "dias": [ahora.isoweekday()], "luces": ["a", "c"]}})
        s.vuelta_automatica(ahora)
        APARATOS["a"].update(caida=True, is_on=False)
        s.LUCES["a"].consultar()
        APARATOS["a"]["caida"] = APARATOS["c"]["caida"] = False
        s.vuelta_automatica(ahora + timedelta(minutes=1))
        self.assertTrue(APARATOS["a"]["is_on"] and APARATOS["c"]["is_on"])

    def test_actualizar_escena_conserva_la_que_no_contesta(self):
        s.guardar_escena("Peli", ["a", "b"])
        APARATOS["b"]["caida"] = True
        s.LUCES["b"].consultar()
        s.LUCES["a"].aplicar({"brillo": 15})
        [e] = s.guardar_escena("Peli", ["a", "b"])
        self.assertEqual((e["luces"]["a"]["brillo"], e["luces"]["b"]["brillo"]), (15, 80))

    def test_escena_nombres_malos(self):
        for nombre in ("", "Cine"):
            with self.assertRaises(ValueError):
                s.guardar_escena(nombre, ["a"])

    def test_ajustes_viejos_siguen_andando(self):
        with open(s.RUTA_AJUSTES, "w", encoding="utf-8") as f:
            f.write('{"despertador": {"activo": true, "hora": "06:10", "dias": [1], "luces": ["a"], "minutos": 30}}')
        a = s.leer_ajustes()
        self.assertEqual((a["despertador"]["hora"], a["despertador"]["sonido"], a["dormir"]["minutos"]), ("06:10", "siempre", 20))


if __name__ == "__main__":
    unittest.main()
