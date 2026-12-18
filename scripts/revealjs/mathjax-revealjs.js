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
          if (window.Reveal && typeof window.Reveal.layout === 'function') {
            window.Reveal.layout();
          }
        });
      }
    }
  };

  var s = document.createElement('script');
  s.src = new URL('tex-svg-full.js', base).href;
  s.async = true;
  document.head.appendChild(s);
})();
