# Decisiones y Teoría de Juegos · materiales de clase

Recursos para estudiantes del curso *Decisiones y Teoría de Juegos* (Ingeniería Financiera, ITESO):

**https://jealcalat.github.io/Decisiones_Teoria_Juegos_Clase/**

El sitio contiene:

- las diapositivas de cada clase, para verlas en el navegador (Reveal.js) o descargarlas en PDF;
- un cuaderno de Jupyter por unidad, que reproduce las cifras y figuras de sus clases (se puede ver
  en GitHub, abrir en Google Colab o descargar);
- los enunciados de las tareas, en PDF;
- la evaluación diagnóstica de repaso.

## Estructura

```
docs/       sitio publicado con GitHub Pages (rama main, carpeta /docs)
  cuadernos/         cuadernos de Jupyter
scripts/    herramientas de mantenimiento; no se publican
  sync_recursos.py   sincroniza y verifica los recursos
  manifest.json      lista blanca: qué se publica y a qué ruta de docs/ va
  revealjs/          filtro, tema, fuentes y MathJax para generar las diapositivas
```

## Mantenimiento

`scripts/sync_recursos.py` toma los recursos del repositorio fuente del curso **en modo de solo
lectura**. Construye en un directorio temporal solo lo que declara `scripts/manifest.json` y copia
a `docs/` los archivos nuevos o modificados. No hace `git add`, `git commit` ni `git push`.

Antes de publicar, el script sanea una copia temporal de cada recurso según las reglas del
manifiesto (`saneamiento`): quita las remisiones a material que no se publica, enlaza los
cuadernos y, en los cuadernos, deja solo los metadatos necesarios y borra las salidas de las
celdas modificadas. Los PDF de las diapositivas y de las tareas se compilan desde esa copia
saneada; se guardan en `.cache/` (no versionada) para no recompilar lo que no cambió. Si un texto
que el manifiesto manda reemplazar ya no existe en el origen, el script se detiene con un error:
hay que revisar la regla.

Requisitos: Python 3.8 o posterior (solo biblioteca estándar), Quarto, TeX Live (`pdflatex`,
`pdfcrop` y los paquetes de beamer), Ghostscript y Poppler (`pdftocairo`; `pdftotext` y `pdfinfo`
para revisar los PDF).

La ruta del repositorio fuente se pasa con `--source` o se guarda en un archivo local
`sync.local.json`, que no se versiona:

```json
{"source": "RUTA_AL_REPOSITORIO_FUENTE"}
```

Comandos habituales, desde la raíz de este repositorio:

```bash
python3 scripts/sync_recursos.py --dry-run
```

```bash
python3 scripts/sync_recursos.py
```

```bash
python3 scripts/sync_recursos.py --solo-verificar
```

- `--dry-run` construye y verifica todo en un temporal y reporta qué cambiaría, sin tocar `docs/`.
- Sin opciones, copia a `docs/` lo nuevo o modificado (comparación SHA-256) y reporta los huérfanos.
- `--prune` elimina de `docs/` los huérfanos (archivos que ya no declara el manifiesto).
- `--solo u1-c01,tarea1` reconstruye solo esas entradas.
- `--solo-verificar` no construye nada: revisa el origen y lo que ya está en `docs/`.
- `--preparado CARPETA` conserva lo construido en esa carpeta, para revisarlo antes de sincronizar.

En cada ejecución el script verifica que:

1. todas las entradas del manifiesto existen en el origen;
2. el origen no cambió (estado de git y de cada archivo, antes y después);
3. ningún archivo de `docs/` contiene patrones prohibidos (marcadores de solución, rúbricas,
   bloques ocultos, rutas locales o referencias al repositorio fuente);
4. todos los `href` y `src` relativos del índice y de las presentaciones apuntan a archivos que
   existen dentro de `docs/`, igual que los enlaces absolutos al propio sitio (su URL y la vista
   de los cuadernos en GitHub y en Colab).

Termina con un resumen de archivos nuevos, actualizados, sin cambios y huérfanos, y con las
advertencias y los errores. El código de salida es distinto de 0 si algo falla.

Una entrada con `"publicar": false` en el manifiesto queda declarada (y se verifica que exista en
el origen), pero no se publica.

### Probar el sitio localmente bajo su subruta

```bash
mkdir -p /tmp/sitio-dtj && ln -sfn "$PWD/docs" /tmp/sitio-dtj/Decisiones_Teoria_Juegos_Clase && python3 -m http.server 8000 -d /tmp/sitio-dtj
```

Luego abre `http://localhost:8000/Decisiones_Teoria_Juegos_Clase/`.

### Publicar

Revisa los cambios con `git status` y `git diff --stat`, haz commit y push a `main`. GitHub Pages
publica la carpeta `docs/` de la rama `main`.

## Licencias de terceros

- Reveal.js (MIT), incluido por Quarto.
- MathJax 3.2.2 (Apache 2.0): `docs/libs/mathjax/LICENSE`.
- Fira Sans (SIL Open Font License 1.1): `docs/libs/fuentes/LICENSE-OFL.txt`.

Los contenidos del curso son de su autor.
