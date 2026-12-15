"""El Capsulito lee tu segundo cerebro: busca en las notas del vault de Obsidian y contesta citando de qué nota sale.

Fase 1, prueba suelta en consola: todavía no está conectado al panel. Sirve para ver si encuentra bien las notas.
Se corre en la PC de escritorio (la que tiene Ollama), con el Python común, sin instalar nada:

  ollama pull embeddinggemma                 una sola vez: el modelo que convierte texto en números para comparar
  python vault_pc.py indexar                 lee el vault y arma el índice (la primera vez tarda; después solo lo nuevo)
  python vault_pc.py buscar "netlify"        muestra los pedazos de notas que encontró, sin pensar respuesta
  python vault_pc.py preguntar "¿por qué dejé Netlify?"
  python vault_pc.py                         modo charla: preguntás una y otra vez (Enter vacío para salir)
  python vault_pc.py pedazos                 muestra cómo parte las notas (no necesita Ollama)

Con --gemini (desde cualquier compu, sin Ollama) usa Gemini para todo: gemini-embedding-001 para los vectores y
gemini-3.5-flash para contestar, con la clave de amigo.json (la misma del panel). Tiene su propio índice.
  python vault_pc.py --gemini indexar
  python vault_pc.py --gemini preguntar "¿por qué dejé Netlify?"

Cómo funciona: cada nota se parte en pedazos por sus títulos (##). Cada pedazo se convierte en un vector (una lista
de números que representa de qué habla) y se guarda en vault-indice*.json (en .gitignore). Al preguntar, la pregunta
también se convierte y se buscan los pedazos más parecidos; esos van al cerebro con la orden de contestar solo con eso.
Solo lee el vault: nunca lo modifica.
"""
import argparse
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

AQUI = Path(__file__).resolve().parent
VAULT = AQUI.parents[1] / "segundo cerebro"           # Proyectos-personales/segundo cerebro
AMIGO = AQUI.parent / "amigo.json"                    # de acá sale la clave de Gemini
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models"
SALTEAR = {".obsidian", ".trash", "99-Plantillas"}    # carpetas que no son notas propias
MAX_PEDAZO = 1500                                     # caracteres; un título largo se parte por párrafos
MIN_PEDAZO = 40                                       # más corto que esto no aporta (un título solo)
CUANTOS = 5                                           # pedazos que van al cerebro

SISTEMA = """Sos el Licenciado Capsulito y contestás preguntas de Nahuel usando SOLO las notas de su segundo cerebro
que te paso abajo. Respondé corto, en español rioplatense, y decí de qué nota sale cada dato entre corchetes,
por ejemplo [panel-luces]. Si las notas no alcanzan para contestar, decí "eso no lo tengo en tus notas" y no inventes."""


# ---------- Partir las notas ----------

def leer_frontmatter(texto):
    """Devuelve (datos del frontmatter, cuerpo sin frontmatter). Solo lee claves simples (clave: valor)."""
    datos = {}
    if texto.startswith("---"):
        fin = texto.find("\n---", 3)
        if fin != -1:
            for linea in texto[3:fin].splitlines():
                if ":" in linea:
                    clave, valor = linea.split(":", 1)
                    datos[clave.strip()] = valor.strip().strip('"')
            texto = texto[fin + 4:]
    return datos, texto


def partir_largo(texto):
    """Parte un texto en tramos de hasta MAX_PEDAZO, cortando entre párrafos (o entre líneas si un párrafo es enorme)."""
    tramos, actual = [], ""
    for parrafo in re.split(r"\n\s*\n", texto):
        largo = len(parrafo) > MAX_PEDAZO
        for i, parte in enumerate(parrafo.splitlines() if largo else [parrafo]):
            if actual and len(actual) + len(parte) + 2 > MAX_PEDAZO:
                tramos.append(actual)
                actual = ""
            junta = "\n" if largo and i > 0 else "\n\n"      # renglones del mismo párrafo van pegados
            actual = f"{actual}{junta}{parte}" if actual else parte
    if actual:
        tramos.append(actual)
    return tramos


def pedazos_de_nota(ruta):
    """Una nota → lista de pedazos {nota, titulo, texto}. El resumen de la nota va en el primer pedazo."""
    datos, cuerpo = leer_frontmatter(ruta.read_text(encoding="utf-8", errors="replace"))
    nota = ruta.stem
    secciones, titulo, lineas = [], nota, []
    for linea in cuerpo.splitlines():
        m = re.match(r"^(#{1,3})\s+(.*)", linea)
        if m and lineas:
            secciones.append((titulo, "\n".join(lineas).strip()))
            lineas = []
        if m:
            titulo = m.group(2).strip()
        else:
            lineas.append(linea)
    secciones.append((titulo, "\n".join(lineas).strip()))

    salida = []
    if datos.get("resumen"):
        salida.append({"nota": nota, "titulo": "Resumen", "texto": datos["resumen"]})
    for titulo, texto in secciones:
        for tramo in partir_largo(texto):
            if len(tramo.strip()) >= MIN_PEDAZO:
                salida.append({"nota": nota, "titulo": titulo, "texto": tramo.strip()})
    return salida


def notas_del_vault(vault):
    for ruta in sorted(vault.rglob("*.md")):
        relativa = ruta.relative_to(vault)
        if not SALTEAR.intersection(relativa.parts) and ruta.name not in {"CLAUDE.md"}:
            yield ruta, relativa.as_posix()


# ---------- Cerebros: Ollama (PC de escritorio) o Gemini ----------

def pedir(url, cuerpo, espera, cabeceras=None):
    """POST con JSON. Si Gemini dice 429 (límite por minuto) o 503 (mucha demanda), espera y reintenta."""
    for intento in range(5):
        req = urllib.request.Request(url, json.dumps(cuerpo).encode("utf-8"),
                                     {"Content-Type": "application/json", **(cabeceras or {})})
        try:
            with urllib.request.urlopen(req, timeout=espera) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or intento == 4:
                detalle = e.read().decode("utf-8", errors="replace")[:300]
                raise RuntimeError(f"{e.code}: {detalle}") from None
            print(f"  (Gemini pide esperar: {e.code}, reintento en {15 * (intento + 1)} s)")
            time.sleep(15 * (intento + 1))


def clave_gemini():
    try:
        clave = json.loads(AMIGO.read_text(encoding="utf-8")).get("gemini_key", "")
    except (OSError, ValueError):
        clave = ""
    if not clave:
        sys.exit(f"Para --gemini hace falta la clave de Gemini en {AMIGO} (campo gemini_key).")
    return {"x-goog-api-key": clave}


def vectores(args, pedazos=None, pregunta=None):
    """Convierte pedazos (o una pregunta) en vectores, de a tandas."""
    if args.gemini:
        if pregunta is not None:
            tareas = [{"taskType": "RETRIEVAL_QUERY", "content": {"parts": [{"text": pregunta}]}}]
        else:
            tareas = [{"taskType": "RETRIEVAL_DOCUMENT", "title": f"{p['nota']} - {p['titulo']}",
                       "content": {"parts": [{"text": p["texto"]}]}} for p in pedazos]
        salida = []
        for i in range(0, len(tareas), 100):
            tanda = [{"model": f"models/{args.modelo_embed}", "outputDimensionality": 768, **t}
                     for t in tareas[i:i + 100]]
            d = pedir(f"{GEMINI}/{args.modelo_embed}:batchEmbedContents", {"requests": tanda}, 120, args.clave)
            salida.extend(e["values"] for e in d["embeddings"])
        return salida
    # embeddinggemma rinde mejor con estos prefijos (documento: título | texto; pregunta: tarea | consulta)
    if pregunta is not None:
        textos = [f"task: search result | query: {pregunta}"]
    else:
        textos = [f"title: {p['nota']} - {p['titulo']} | text: {p['texto']}" for p in pedazos]
    salida = []
    for i in range(0, len(textos), 32):
        d = pedir(f"{args.ollama}/api/embed", {"model": args.modelo_embed, "input": textos[i:i + 32]}, 300)
        salida.extend(d["embeddings"])
    return salida


def contestar(args, texto):
    if args.gemini:
        d = pedir(f"{GEMINI}/{args.modelo}:generateContent", {
            "systemInstruction": {"parts": [{"text": SISTEMA}]},
            "contents": [{"role": "user", "parts": [{"text": texto}]}],
            "generationConfig": {"maxOutputTokens": 800, "thinkingConfig": {"thinkingLevel": "minimal"}},
        }, 60, args.clave)
        partes = d.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in partes)
    d = pedir(f"{args.ollama}/api/chat", {
        "model": args.modelo, "stream": False,
        "messages": [{"role": "system", "content": SISTEMA}, {"role": "user", "content": texto}],
    }, 300)
    return d["message"]["content"]


# ---------- Índice ----------

def ruta_indice(args):
    return AQUI / ("vault-indice-gemini.json" if args.gemini else "vault-indice.json")


def cargar_indice(args):
    try:
        return json.loads(ruta_indice(args).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"modelo": None, "notas": {}}


def indexar(args):
    indice = cargar_indice(args)
    if indice.get("modelo") != args.modelo_embed:
        indice = {"modelo": args.modelo_embed, "notas": {}}      # otro modelo: los vectores viejos no sirven
    vistas, cambiadas = set(), []
    inicio = time.time()
    for ruta, relativa in notas_del_vault(args.vault):
        vistas.add(relativa)
        cambio = ruta.stat().st_mtime
        guardada = indice["notas"].get(relativa)
        if not guardada or guardada["cambio"] != cambio:
            cambiadas.append((relativa, cambio, pedazos_de_nota(ruta)))
    # todos los pedazos nuevos juntos: menos pedidos (a Gemini le importa el límite por minuto)
    juntos = [p for _, _, pedazos in cambiadas for p in pedazos]
    if juntos:
        print(f"Convirtiendo {len(juntos)} pedazos de {len(cambiadas)} notas...")
        for p, v in zip(juntos, vectores(args, pedazos=juntos)):
            p["vector"] = [round(x, 5) for x in v]
    for relativa, cambio, pedazos in cambiadas:
        indice["notas"][relativa] = {"cambio": cambio, "pedazos": pedazos}
        print(f"  + {relativa} ({len(pedazos)} pedazos)")
    nuevas = len(cambiadas)
    borradas = [n for n in indice["notas"] if n not in vistas]
    for n in borradas:
        del indice["notas"][n]
    ruta_indice(args).write_text(json.dumps(indice, ensure_ascii=False), encoding="utf-8")
    total = sum(len(n["pedazos"]) for n in indice["notas"].values())
    print(f"Listo en {time.time() - inicio:.0f} s: {nuevas} notas nuevas o cambiadas, {len(borradas)} borradas, "
          f"{len(indice['notas'])} notas y {total} pedazos en el índice.")


def coseno(a, b):
    punto = sum(x * y for x, y in zip(a, b))
    return punto / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)) or 1)


def buscar(args, pregunta, cuantos=CUANTOS):
    indice = cargar_indice(args)
    extra = " --gemini" if args.gemini else ""
    if not indice["notas"]:
        sys.exit(f"No hay índice todavía: corré primero  python vault_pc.py{extra} indexar")
    if indice.get("modelo") != args.modelo_embed:
        sys.exit(f"El índice se hizo con {indice.get('modelo')}: volvé a correr indexar con {args.modelo_embed}")
    q = vectores(args, pregunta=pregunta)[0]
    todos = [p for n in indice["notas"].values() for p in n["pedazos"]]
    return sorted(((coseno(q, p["vector"]), p) for p in todos), key=lambda t: t[0], reverse=True)[:cuantos]


def preguntar(args, pregunta):
    inicio = time.time()
    encontrados = buscar(args, pregunta)
    notas = "\n\n".join(f"[{p['nota']}] {p['titulo']}:\n{p['texto']}" for _, p in encontrados)
    respuesta = contestar(args, f"Notas:\n{notas}\n\nPregunta: {pregunta}")
    print(f"\n{respuesta.strip()}\n")
    print(f"(usó: {', '.join(dict.fromkeys(p['nota'] for _, p in encontrados))} · {time.time() - inicio:.0f} s)")


# ---------- Consola ----------

def main():
    ap = argparse.ArgumentParser(description="El Capsulito busca en tu segundo cerebro.")
    ap.add_argument("accion", nargs="?", default="charla", choices=["indexar", "buscar", "preguntar", "pedazos", "charla"])
    ap.add_argument("texto", nargs="*")
    ap.add_argument("--vault", type=Path, default=VAULT)
    ap.add_argument("--ollama", default="http://localhost:11434")
    ap.add_argument("--gemini", action="store_true", help="usar Gemini (clave de amigo.json) en vez de Ollama")
    ap.add_argument("--modelo-embed", help="embeddinggemma (Ollama) o gemini-embedding-001 (Gemini)")
    ap.add_argument("--modelo", help="gemma3:12b (Ollama) o gemini-3.5-flash (Gemini)")
    args = ap.parse_args()
    args.ollama = args.ollama.rstrip("/")
    args.modelo_embed = args.modelo_embed or ("gemini-embedding-001" if args.gemini else "embeddinggemma")
    args.modelo = args.modelo or ("gemini-3.5-flash" if args.gemini else "gemma3:12b")
    if args.gemini and args.accion != "pedazos":
        args.clave = clave_gemini()
    texto = " ".join(args.texto)
    if not args.vault.is_dir():
        sys.exit(f"No encuentro el vault en {args.vault} (pasalo con --vault)")

    try:
        if args.accion == "pedazos":
            todos = [p for ruta, _ in notas_del_vault(args.vault) for p in pedazos_de_nota(ruta)]
            for p in todos:
                if not texto or texto.lower() in p["nota"].lower():
                    print(f"--- [{p['nota']}] {p['titulo']} ({len(p['texto'])} letras)\n{p['texto'][:200]}\n")
            largos = sorted(len(p["texto"]) for p in todos)
            print(f"{len(todos)} pedazos; el más corto {largos[0]}, el típico {largos[len(largos) // 2]}, "
                  f"el más largo {largos[-1]} letras.")
        elif args.accion == "indexar":
            indexar(args)
        elif args.accion == "buscar":
            for puntaje, p in buscar(args, texto):
                print(f"{puntaje:.3f}  [{p['nota']}] {p['titulo']}\n       {p['texto'][:160]!r}")
        elif args.accion == "preguntar":
            preguntar(args, texto)
        else:
            print("Preguntale al Capsulito sobre tus notas (Enter vacío para salir).")
            while (pregunta := input("\n> ").strip()):
                preguntar(args, pregunta)
    except RuntimeError as e:
        sys.exit(f"{'Gemini' if args.gemini else 'Ollama'} contestó con error: {e}")
    except urllib.error.URLError as e:
        if args.gemini:
            sys.exit(f"No pude hablar con Gemini ({e.reason}). ¿Hay internet?")
        sys.exit(f"No pude hablar con Ollama en {args.ollama} ({e.reason}). ¿Está prendido? "
                 f"¿Bajaste el modelo con  ollama pull {args.modelo_embed}?")


if __name__ == "__main__":
    main()
