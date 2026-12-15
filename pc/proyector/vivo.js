// Capsulito en el proyector, mucho más vivo. Lo suma amigo_pc.py solo en la cara del proyector (?proyector), después
// de app.js, así que usa sus cosas: cara, emocion, ponerCara, sonar, tomarCafe, mirada, moverPupilas, ultimaActividad.
// Cada 150 ms le pregunta al puente qué pasa en la PC (/proyector/estado, ver sentidos.py) y reacciona:
//  - los ojos siguen al mouse; si escribís, mira para abajo (al teclado) y se mueve al ritmo de las teclas;
//  - según el programa: piensa con ? (código, oficina), baila con notas (música o Spotify sonando), se agita (juegos)...
//  - si el mouse vuela, se asusta; si volvés después de un rato, salta de alegría;
//  - y cuando no pasa nada hace cosas solo: mira para los costados, salta, ladea la cabeza, se estira, guiña;
//  - con vista.py, el cerebro de la PC mira la pantalla de verdad y le dice qué cara poner, cómo moverse y qué signo largar.
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const azar = (a, b) => a + Math.random() * (b - a);
  const uno = (lista) => lista[Math.floor(Math.random() * lista.length)];
  const ocupado = () => cara.classList.contains('hablando') || ['cafe', 'dormido'].includes(emocion);

  // ---- Signos que flotan arriba a la derecha (o donde digas) ----
  const capa = document.createElementNS(NS, 'g');
  cara.appendChild(capa);
  function lanzar(texto, n = 1, { clase = '', x = null } = {}) {
    for (let i = 0; i < n; i++) {
      setTimeout(() => {
        const t = document.createElementNS(NS, 'text');
        t.textContent = texto;
        t.setAttribute('class', 'simbolo ' + clase);
        t.setAttribute('x', x ?? azar(300, 360));
        t.setAttribute('y', azar(70, 110));
        t.style.setProperty('--giro', `${azar(-25, 25)}deg`);
        capa.appendChild(t);
        setTimeout(() => t.remove(), 2400);
      }, i * 380);
    }
  }

  // ---- Movimientos del cuerpo: uno a la vez ----
  const MOVIMIENTOS = ['bailando', 'tecleando', 'saltito', 'ladeado', 'otro-lado', 'temblor', 'estirar'];
  let movFijo = '';   // el que dura mientras pasa algo (bailar, teclear)
  let movTimer = null;
  function mover(m, ms) {   // un movimiento corto, y vuelve al fijo
    clearTimeout(movTimer);
    document.body.classList.remove(...MOVIMIENTOS);
    void cara.getBoundingClientRect();
    if (m) document.body.classList.add(...m.split(' '));
    movTimer = setTimeout(() => { document.body.classList.remove(...MOVIMIENTOS); if (movFijo) document.body.classList.add(movFijo); }, ms);
  }
  function fijar(m) {
    if (m === movFijo) return;
    movFijo = m;
    document.body.classList.remove(...MOVIMIENTOS);
    if (m) document.body.classList.add(m);
  }

  // ---- Caras cortitas: pone una emoción un rato y vuelve a la de base ----
  let base = 'feliz', caraTimer = null;
  function momento(emo, ms = 2500, sonido = true) {
    if (ocupado()) return;
    clearTimeout(caraTimer);
    ponerCara(emo);
    if (sonido) sonar(emo);
    caraTimer = setTimeout(() => { if (!ocupado()) ponerCara(base); }, ms);
  }

  // ---- Lo que hace según el programa de adelante ----
  const PROGRAMAS = {
    programando: { base: 'neutral', al: () => { momento('pensando', 3500); lanzar('?', 3); } },
    oficina: { base: 'neutral', al: () => { momento('pensando', 3000); lanzar('?', 2); } },
    musica: { base: 'feliz', al: () => { momento('feliz', 1500); lanzar('♪', 3); } },
    video: { base: 'feliz', al: () => { momento('sorprendido', 1200); lanzar('★', 2, { clase: 'chico' }); } },
    juego: { base: 'feliz', al: () => { momento('sorprendido', 1800); lanzar('!', 3); mover('saltito', 600); } },
    charla: { base: 'feliz', al: () => { momento('guino', 1400); lanzar('…', 2); } },
    navegando: { base: 'feliz', al: () => { mover('ladeado', 1200); } },
  };
  let categoria = null, candidata = null, desde = 0, quietoAntes = 0, ultimoSusto = 0;
  let vistaId = null, bailarHasta = 0, ultimoMouse = 0;

  // ---- Lo que vio de verdad en la pantalla (vista.py) ----
  const MOV_VISTA = { saltar: ['saltito', 600], ladear: ['ladeado', 1500], temblar: ['temblor', 700], estirar: ['estirar', 1600] };
  function reaccionarVista(v) {
    if (ocupado()) return;
    base = ['pensando', 'enojado', 'triste'].includes(v.emocion) ? 'neutral' : v.emocion;
    momento(v.emocion, 5000);
    if (v.simbolo) lanzar(v.simbolo, 3, { clase: [...v.simbolo].length > 1 || /\p{Extended_Pictographic}/u.test(v.simbolo) ? 'chico' : '' });
    if (v.movimiento === 'bailar') bailarHasta = Date.now() + 15000;
    else if (MOV_VISTA[v.movimiento]) mover(...MOV_VISTA[v.movimiento]);
    window.capsulitoVio = v;   // para curiosear desde la consola: qué vio y qué diría
  }

  // ---- Mirada: al mouse, o al teclado si escribís ----
  function mirar(e) {
    if (emocion === 'pensando' || emocion === 'cafe') return;
    if (e.teclas >= 1.5) { mirada = [azar(-4, 4), 20]; return moverPupilas(); }
    const d = Math.hypot(e.mx, e.my) || 1, k = Math.min(1, d * 1.6) * 24;
    mirada = [e.mx / d * k, e.my / d * k];
    moverPupilas();
  }

  async function sentir() {
    let e;
    try { e = await (await fetch('/proyector/estado', { cache: 'no-store' })).json(); } catch { return; }
    const ahora = Date.now();
    const activo = e.quieto < 2;
    if (activo) ultimaActividad = ahora;   // si estás usando la PC, no se duerme ni se va a tomar café

    // Volviste después de un rato (o lo despertaste)
    if (activo && (quietoAntes > 90 || emocion === 'dormido')) {
      if (emocion === 'dormido') ponerCara('feliz');
      momento('sorprendido', 1500); lanzar('!', 2); mover('saltito', 600);
    }
    quietoAntes = e.quieto;

    if (e.mvel > 30) ultimoMouse = ahora;
    if (ahora - ultimoMouse < 1500 || e.teclas >= 1.5) mirar(e);   // si el mouse está quieto, la mirada pasea sola

    if (e.vista && e.vista.id !== vistaId) {
      if (vistaId !== null) reaccionarVista(e.vista);
      vistaId = e.vista.id;
    }

    // Mouse volando: se asusta (no más de una vez cada 15 s)
    if (e.mvel > 6000 && ahora - ultimoSusto > 15000 && !ocupado()) {
      ultimoSusto = ahora;
      momento('sorprendido', 900); mover('temblor', 500); lanzar('!', 1);
    }

    // Programa nuevo (tiene que quedar 2 segundos, así no salta con cada Alt+Tab)
    const cat = e.categoria || '';
    if (cat !== candidata) { candidata = cat; desde = ahora; }
    else if (cat !== categoria && ahora - desde > 2000) {
      categoria = cat;
      const p = PROGRAMAS[cat];
      base = p?.base || 'feliz';
      if (p && !ocupado()) p.al();
      else if (!ocupado()) ponerCara(base);
    }

    // Movimiento que dura: bailar con música, seguir el teclado
    const bailar = e.musica || cat === 'musica' || ahora < bailarHasta;
    fijar(ocupado() ? '' : bailar ? 'bailando' : e.teclas >= 1.5 ? 'tecleando' : '');
  }
  setInterval(sentir, 150);

  // ---- Mirada que pasea: con el mouse quieto, los ojos nunca se quedan clavados ----
  setInterval(() => {
    if (Date.now() - ultimoMouse < 1500 || ocupado() || emocion === 'pensando' || movFijo === 'tecleando') return;
    mirada = [Math.max(-24, Math.min(24, mirada[0] + azar(-12, 12))), Math.max(-16, Math.min(20, mirada[1] + azar(-9, 9)))];
    moverPupilas();
  }, 900);

  // ---- Mientras dura algo: cada tanto un signo ----
  setInterval(() => {
    if (cara.classList.contains('hablando')) return;
    if (emocion === 'pensando') lanzar('?', 1);
    else if (movFijo === 'bailando') lanzar(uno(['♪', '♫', '♪']), 1);
    else if (emocion === 'enamorado') lanzar('♥', 1, { clase: 'rosa chico' });
  }, 1100);

  // ---- Si escribís un buen rato, de vez en cuando se pone a pensar con vos ----
  let tecleo = 0;
  setInterval(() => {
    tecleo = movFijo === 'tecleando' ? tecleo + 1 : 0;
    if (tecleo && tecleo % 12 === 0 && !ocupado()) { momento('pensando', 2500, false); lanzar(uno(['?', '{ }', '…']), 1, { clase: 'chico' }); }
  }, 1000);

  // ---- Tics: cuando no pasa nada, hace cosas solo cada 2 a 5 segundos ----
  const TICS = [
    () => { const v = [[-24, -6], [24, -6], [-18, 14], [18, 14], [0, -18]]; let i = 0;   // mira para los costados
            const t = setInterval(() => { mirada = uno(v); moverPupilas(); if (++i > 3) clearInterval(t); }, 450); },
    () => mover('saltito', 600),
    () => mover(Math.random() < .5 ? 'ladeado' : 'ladeado otro-lado', 1400),
    () => mover('estirar', 1600),
    () => momento('guino', 700, false),
    () => momento('feliz', 1500, false),
    () => { cara.classList.add('parpadeo'); setTimeout(() => cara.classList.remove('parpadeo'), 140);
            setTimeout(() => { cara.classList.add('parpadeo'); setTimeout(() => cara.classList.remove('parpadeo'), 140); }, 280); },
    () => { momento('pensando', 2200, false); lanzar('?', 2, { clase: 'chico' }); },
    () => { if (Math.random() < .3) { momento('enamorado', 2500, false); lanzar('♥', 2, { clase: 'rosa chico' }); } },
  ];
  (function tic() {
    if (!ocupado() && !movFijo) uno(TICS)();
    setTimeout(tic, azar(2200, 5000));
  })();
})();
