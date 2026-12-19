/*
 * Adaptador entre Quarto/Reveal.js y MathJax 3.
 *
 * El plugin de matemáticas que usa Quarto espera MathJax 2 (llama a
 * MathJax.Hub.Config y MathJax.Hub.Queue). Este archivo se carga en su lugar:
 * define esas dos funciones, configura MathJax 3 y carga tex-svg-full.js,
 * que vive en la misma carpeta. MathJax 3 compone todas las fórmulas al
 * cargar la página (todas las diapositivas están en el documento).
 */
(function () {
  var base = (document.currentScript && document.currentScript.src) || document.baseURI;

  // Ejecuta las funciones que el plugin encola (p. ej. Reveal.layout) e
  // ignora las órdenes de composición de MathJax 2.
  var hub = {
    Config: function () {},
    Queue: function () {
      for (var i = 0; i < arguments.length; i++) {
        if (typeof arguments[i] === 'function') {
          try { arguments[i](); } catch (e) { /* sin efecto */ }
        }
      }
    }
  };

  window.MathJax = {
    Hub: hub,
    tex: {
      inlineMath: [['\\(', '\\)']],
      displayMath: [['\\[', '\\]']],
      macros: {
        E: '\\mathbb{E}',
        br: ['\\underline{#1}', 1],
        argmax: '\\operatorname*{argmax}',
        argmin: '\\operatorname*{argmin}'
      }
    },
    svg: { fontCache: 'global' },
    startup: {
      ready: function () {
        MathJax.startup.defaultReady();
        MathJax.Hub = hub;
        MathJax.startup.promise.then(function () {
          var R = window.Reveal;
          if (!R) return;
          var ajustar = function (s) {
            ajustarEcuaciones(s);
            ajustarAlto(s, R.getConfig().height);
          };
          var enlazar = function () {
            pegarPuntuacion(document);
            ajustarEcuaciones(document);
            ajustar(R.getCurrentSlide());
            R.on('slidechanged', function (e) { ajustar(e.currentSlide); });
            R.on('overviewhidden', function () { ajustar(R.getCurrentSlide()); });
            if (typeof R.layout === 'function') R.layout();
          };
          if (typeof R.isReady === 'function' && R.isReady()) enlazar();
          else R.on('ready', enlazar);
        });
      }
    }
  };

  // Una ecuación en display más ancha que su contenedor se saldría de la diapositiva
  // (en beamer cabe, pero aquí la letra es relativamente más grande). Se reduce su
  // tamaño lo justo para que quepa. Solo se puede medir lo que está visible, por eso
  // se repite al cambiar de diapositiva.
  function ajustarEcuaciones(raiz) {
    if (!raiz) return;
    var ecuaciones = raiz.querySelectorAll('mjx-container[display="true"]');
    for (var i = 0; i < ecuaciones.length; i++) {
      var c = ecuaciones[i];
      var svg = c.querySelector(':scope > svg');
      if (!svg || !svg.width || !svg.width.baseVal) continue;
      if (svg.width.baseVal.unitType === SVGLength.SVG_LENGTHTYPE_PERCENTAGE) continue;
      c.style.fontSize = '';
      var disponible = c.clientWidth;
      if (!disponible) continue;
      var ancho = svg.width.baseVal.value;
      if (ancho > disponible) {
        c.style.fontSize = (Math.floor(1000 * disponible / ancho) / 10) + '%';
      }
    }
  }

  // El navegador permite cortar la línea justo antes o después de una fórmula en línea,
  // así que un paréntesis, una coma o un punto podían quedar solos al inicio del renglón.
  // Se agrupan la fórmula y la puntuación pegada a ella en un bloque que no se corta.
  function pegarPuntuacion(raiz) {
    var cs = raiz.querySelectorAll('mjx-container:not([display="true"])');
    for (var i = 0; i < cs.length; i++) {
      var el = cs[i];
      var padre = el.parentNode;
      if (padre && padre.classList && padre.classList.contains('math') && padre.childNodes.length === 1) el = padre;
      if (!el.parentNode || (el.parentNode.classList && el.parentNode.classList.contains('mjx-pegado'))) continue;
      var prev = el.previousSibling, next = el.nextSibling, antes = '', despues = '', m;
      if (prev && prev.nodeType === 3 && (m = prev.data.match(/[(\[¿¡«“]+$/))) antes = m[0];
      if (next && next.nodeType === 3 && (m = next.data.match(/^[)\],.;:!?%»”…]+/))) despues = m[0];
      if (!antes && !despues) continue;
      var grupo = document.createElement('span');
      grupo.className = 'mjx-pegado';
      grupo.style.whiteSpace = 'nowrap';
      el.parentNode.insertBefore(grupo, el);
      if (antes) {
        prev.data = prev.data.slice(0, prev.data.length - antes.length);
        grupo.appendChild(document.createTextNode(antes));
      }
      grupo.appendChild(el);
      if (despues) {
        next.data = next.data.slice(despues.length);
        grupo.appendChild(document.createTextNode(despues));
      }
    }
  }

  // Red de seguridad: si el contenido de una diapositiva es más alto que la diapositiva,
  // se reduce su letra (todo lo demás está en em o ex y se reduce con ella).
  function ajustarAlto(s, alto) {
    if (!s || !s.classList || !s.classList.contains('slide')) return;
    s.style.fontSize = '';
    for (var k = 0; k < 3 && s.scrollHeight > alto + 2; k++) {
      var actual = parseFloat(s.style.fontSize) || 100;
      s.style.fontSize = (Math.floor(10 * actual * alto / s.scrollHeight) / 10) + '%';
    }
  }

  var s = document.createElement('script');
  s.src = new URL('tex-svg-full.js', base).href;
  s.async = true;
  document.head.appendChild(s);
})();
