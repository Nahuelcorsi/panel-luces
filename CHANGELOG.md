# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) y [Versionado Semántico](https://semver.org/lang/es/).

## [Sin publicar]
### Cambiado
- **Rickuel se reemplaza por un amigo nuevo, de cero.** Su cara ahora son dos ojitos celestes en una pantallita (parpadean, siguen el dedo, cambian con la emoción y rebotan al hablar), se llama Licenciado Capsulito (configurable en `amigo.json`) y tiene personalidad nueva, tierna y enérgica. La página pasa a `web/amigo/`, la API a `/api/amigo`, y la configuración, la memoria, las charlas y las calificaciones a archivos nuevos (`amigo.json`, `amigo-memoria.json`, `amigo-charlas.jsonl`, `amigo-calificaciones.json`, `amigo-ajustes.json`): arranca sin recuerdos.
- Voz de dibujito: en el navegador sale aguda y rápida; en la PC, `pc/voz_pc.py` usa la voz de Piper que haya en `pc/voces/` y la sube de tono con `--tono`. `pc/instalar-voz-pc.py` baja una voz provisoria (`es_AR-daniela-high`) hasta que haya una entrenada.
- Con la PC apagada, `/hablar` se da cuenta en 2 segundos (antes esperaba 30) y la pantalla pasa enseguida a la voz del navegador.
- Botonera: la pestaña «Amigo» dibuja los mismos ojitos (sin imágenes) y usa la personalidad y el nombre nuevos.

### Agregado
- Vista para la PC: una tarjeta por sala con el color de sus luces. Se arrastra de costado para el brillo y un clic la abre al costado.
- Despertador con sonido en el celu a la hora exacta (siempre, solo si falla una luz, o nunca), con «5 minutos más». Lo hace la página con su propio reloj, así suena aunque el servidor o las luces fallen. Necesita que el panel esté abierto en la pantalla.
- Desde 12 horas antes de la alarma, aviso en el inicio y en el modo noche si una de sus luces está sin conexión, si el celu no está cargando o si falta habilitar el sonido.
- Escenas propias: «guardar así» deja cada luz con su color, su brillo o apagada (`escenas.json`, `/api/escenas`). También por voz y con el amigo.
- Dormir: las luces prendidas bajan de a poco y se apagan (`/api/dormir`). La que tocás en el medio queda como la pusiste, y al prenderlas de nuevo vuelven con el brillo de antes.
- `pruebas/probar_panel.py`: pruebas del servidor con lámparas simuladas.
- **Tiempo real con WebSocket** (`/ws`, hecho a mano en `tiempo_real.py`, sin dependencias): el panel, la cara del amigo y la botonera quedan conectados y el servidor les avisa al instante los cambios de luz (de donde vengan), lo que el amigo dice por su cuenta y lo que pasa en la PC. La respuesta del cerebro (Gemini u Ollama) llega de a pedacitos: el amigo empieza a escribir y a hacer bips en 1-2 s en vez de esperar la respuesta entera. Sin conexión, todo vuelve a consultar como antes. La botonera usa su propio cliente (`botonera/botonera/ws_panel.h`).
- El amigo habla por la pantalla que estás usando: el panel, la PC o el celular avisan al servidor cuando los tocás y `/api/amigo/aviso` manda lo que diga por su cuenta a la última que usaste (o al panel). En «Por dónde habla» se fija la salida y se prueba.
- El amigo en la PC: `pc/amigo_pc.py` (o `pc/amigo-pc.bat`, con la IP del celular del panel) abre su pantalla en el navegador de la PC, con el micrófono y los parlantes de la PC, haciendo de puente en `localhost` hacia el panel.
- Calificar las respuestas con 👍/👎 (y una corrección opcional en las 👎): cada charla tiene un `id` y `/api/entrenamiento` arma el archivo para entrenar con las buenas y las corregidas.

### Arreglado
- El estado de las luces sale al instante: un hilo por luz le pregunta cada 5 s y el panel contesta con lo último que supo. Antes las consultaba de a una en cada pedido, y una desenchufada demoraba a todas (4,5 s medidos).
- Si una luz no contesta, el despertador reintenta hasta 5 minutos después de la hora. Antes TinyTuya devolvía el error sin lanzarlo y la daba por prendida.
- `ajustes.json` se escribe aparte y se reemplaza al final, para que un corte no lo deje a medias.

### Quitado
- La cámara: el vigía que miraba la cámara Imou y comentaba lo que hacías (`pc/vigia.py` y sus arrancadores) y el interruptor «observa».

## [0.2.0] - 2026-10-15
### Agregado
- Látigo en la pantalla de Rickuel: un iconito arriba a la derecha saca un látigo animado que sigue al mouse o al dedo; con un agitón chasquea (sonido), Rickuel se sobresalta y el látigo cae (`web/rickuel/latigo.js`, física adaptada de OpenWhip, licencia MIT).
- Al abrir la pantalla de Rickuel se precarga el modelo de la PC y se le pide que se quede 30 minutos en memoria (`local_mantener` en `rickuel.json`): sin esto, la primera respuesta tras un rato sin uso tardaba más de un minuto.
- Memoria de hechos de Rickuel: guarda y olvida datos (`memoria.json`), se los pasa al modelo en cada charla y se pueden ver y borrar desde su pantalla (`/api/memoria`).
- Rickuel dentro del panel: mosaico en el inicio, pantalla con su cara y chat, y un servidor `/cerebro` que le pasa el estado de la casa, prueba la PC con Ollama y después Gemini, y ejecuta las acciones de luces y escenas que pida. Configuración en `rickuel.json`; las charlas se guardan en `charlas.jsonl`.

## [0.1.0] - 2026-10-15
### Agregado
- Versión inicial del sistema de versionado. Estado actual del proyecto antes de empezar a registrar cambios.
