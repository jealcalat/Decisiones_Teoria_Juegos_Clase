#!/usr/bin/env python3
"""Sincroniza los recursos públicos del curso hacia docs/.

Lee el repositorio fuente en modo estrictamente de solo lectura, construye en un
directorio temporal lo que declara scripts/manifest.json (lista blanca) y copia a
docs/ solo los archivos nuevos o modificados (comparación SHA-256). Nunca ejecuta
git add, git commit ni git push: los cambios quedan listos para revisión manual.

Uso:
    python3 scripts/sync_recursos.py --source RUTA_AL_REPOSITORIO_FUENTE
    python3 scripts/sync_recursos.py --dry-run          # simula, no toca docs/
    python3 scripts/sync_recursos.py --prune            # borra huérfanos de docs/
    python3 scripts/sync_recursos.py --solo u1-c01,tarea1
    python3 scripts/sync_recursos.py --solo-verificar   # solo verificaciones sobre docs/

La ruta del repositorio fuente también puede guardarse en sync.local.json (no
versionado), en la raíz de este repositorio:
    {"source": "RUTA_AL_REPOSITORIO_FUENTE"}

Códigos de salida:
    0  sincronización y verificaciones correctas
    1  falló una verificación o la construcción de algún recurso
    2  error de uso o de configuración
    3  el repositorio fuente cambió durante la ejecución (posible escritura)

Las diapositivas, los enunciados y los cuadernos se sanean en la copia temporal
(reglas del manifiesto) y los PDF se compilan desde esa copia, con caché en .cache/.

Solo usa la biblioteca estándar de Python 3.8+. Herramientas externas: quarto,
pdflatex, gs, pdfcrop y pdftocairo para las presentaciones y los PDF; pdftotext y
pdfinfo (opcionales) para revisar el texto y los metadatos de los PDF; git para
vigilar el repositorio fuente.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import fnmatch
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

RAIZ = Path(__file__).resolve().parent.parent
DOCS = RAIZ / "docs"
MANIFIESTO = RAIZ / "scripts" / "manifest.json"
CONFIG_LOCAL = RAIZ / "sync.local.json"
CACHE = RAIZ / ".cache"
REVEALJS = RAIZ / "scripts" / "revealjs"

EXT_TEXTO = {".html", ".htm", ".css", ".js", ".mjs", ".svg", ".json", ".ipynb", ".txt",
             ".md", ".xml", ".map", ".csv", ".yml", ".yaml", ".tex"}
ARCHIVOS_DE_SISTEMA = {".DS_Store", "Thumbs.db", "desktop.ini"}


class ErrorConfig(Exception):
    """Error de uso o de configuración (código 2)."""


class ErrorConstruccion(Exception):
    """Error al construir un recurso (código 1)."""


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------

class Informe:
    def __init__(self) -> None:
        self.nuevos: list[str] = []
        self.actualizados: list[str] = []
        self.sin_cambios: list[str] = []
        self.huerfanos: list[str] = []
        self.eliminados: list[str] = []
        self.errores: list[str] = []
        self.advertencias: list[str] = []

    def error(self, msg: str) -> None:
        self.errores.append(msg)
        print(f"  ERROR: {msg}", file=sys.stderr)

    def aviso(self, msg: str) -> None:
        self.advertencias.append(msg)
        print(f"  aviso: {msg}")


def titulo(texto: str) -> None:
    print(f"\n== {texto}")


# ---------------------------------------------------------------------------
# Rutas seguras
# ---------------------------------------------------------------------------

def ruta_relativa(texto: object, contexto: str) -> PurePosixPath:
    """Valida una ruta relativa del manifiesto (sin '..', sin absolutas)."""
    if not isinstance(texto, str) or not texto.strip():
        raise ErrorConfig(f"{contexto}: ruta vacía o inválida")
    if texto.startswith(("/", "~")) or "\\" in texto or re.match(r"^[A-Za-z]:", texto):
        raise ErrorConfig(f"{contexto}: '{texto}' debe ser una ruta relativa con '/'")
    p = PurePosixPath(texto)
    if not p.parts or ".." in p.parts:
        raise ErrorConfig(f"{contexto}: '{texto}' no puede contener '..'")
    return p


def dentro_de(base: Path, rel: PurePosixPath, contexto: str) -> Path:
    """Devuelve base/rel comprobando (tras resolver enlaces) que no sale de base."""
    base_real = base.resolve()
    destino = (base_real / Path(*rel.parts)).resolve()
    if destino != base_real and base_real not in destino.parents:
        raise ErrorConfig(f"{contexto}: '{rel}' sale de su carpeta base")
    return destino


def posix(p: Path, base: Path) -> str:
    return p.relative_to(base).as_posix()


def sha256(ruta: Path) -> str:
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def archivos_bajo(base: Path) -> list[Path]:
    if not base.exists():
        return []
    return sorted(p for p in base.rglob("*")
                  if p.is_file() and p.name not in ARCHIVOS_DE_SISTEMA)


# ---------------------------------------------------------------------------
# Repositorio fuente: solo lectura
# ---------------------------------------------------------------------------

ENV_GIT = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")


def git(src: Path, *args: str) -> str:
    """Ejecuta un comando git de solo lectura sobre el origen."""
    r = subprocess.run(["git", "--no-optional-locks", "-C", str(src), *args],
                       capture_output=True, text=True, env=ENV_GIT)
    return r.stdout if r.returncode == 0 else f"<error {r.returncode}> {r.stderr.strip()}"


def es_repo_git(src: Path) -> bool:
    return (src / ".git").exists() and shutil.which("git") is not None


def estado_fuente(src: Path) -> dict:
    """Huella del origen: estado de git (sin tomar candados) y de cada archivo."""
    estado: dict = {}
    if es_repo_git(src):
        estado["git status --porcelain"] = git(src, "status", "--porcelain=v1", "-uall", "--ignored")
        estado["HEAD"] = git(src, "rev-parse", "HEAD")
        estado["ramas y referencias"] = git(src, "for-each-ref", "--format=%(refname) %(objectname)")
        estado["configuración local"] = git(src, "config", "--local", "--list")
    archivos = {}
    for raiz, dirs, nombres in os.walk(src):
        dirs[:] = [d for d in dirs if d != ".git"]
        for n in nombres:
            if n in ARCHIVOS_DE_SISTEMA:
                continue
            p = os.path.join(raiz, n)
            st = os.lstat(p)
            archivos[os.path.relpath(p, src)] = (st.st_size, st.st_mtime_ns)
    estado["archivos"] = archivos
    return estado


def diferencias_estado(antes: dict, despues: dict) -> list[str]:
    difs = []
    for clave in sorted(set(antes) | set(despues)):
        if clave == "archivos":
            continue
        if antes.get(clave) != despues.get(clave):
            difs.append(f"cambió {clave}")
    a, d = antes.get("archivos", {}), despues.get("archivos", {})
    for rel in sorted(set(a) | set(d)):
        if rel not in a:
            difs.append(f"archivo nuevo en el origen: {rel}")
        elif rel not in d:
            difs.append(f"archivo eliminado del origen: {rel}")
        elif a[rel] != d[rel]:
            difs.append(f"archivo modificado en el origen: {rel}")
    return difs


def nombres_privados(src: Path) -> list[str]:
    """Nombres del repositorio fuente (de sus remotos) que no deben aparecer en docs/."""
    nombres = set()
    if es_repo_git(src):
        for linea in git(src, "remote", "-v").splitlines():
            partes = linea.split()
            if len(partes) >= 2:
                m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?$", partes[1])
                if m:
                    nombres.add(f"{m.group(1)}/{m.group(2)}")
                    nombres.add(m.group(2))
    if not nombres and len(src.name) >= 12:
        nombres.add(src.name)
    return sorted(n for n in nombres if len(n) >= 4)


# ---------------------------------------------------------------------------
# Manifiesto
# ---------------------------------------------------------------------------

class Patron:
    def __init__(self, d: dict, origen: str) -> None:
        try:
            self.id = d["id"]
            self.regex = re.compile(d["regex"])
        except (KeyError, re.error) as e:
            raise ErrorConfig(f"patrón inválido en {origen}: {d!r} ({e})")
        self.aplica_a = d.get("aplica_a", ["*"])
        self.excluir = d.get("excluir", [])
        self.ambito = d.get("ambito", "todo")   # "todo" o "texto"
        self.descripcion = d.get("descripcion", "")

    def aplica(self, rel: str) -> bool:
        return (any(fnmatch.fnmatchcase(rel, g) for g in self.aplica_a)
                and not any(fnmatch.fnmatchcase(rel, g) for g in self.excluir))


TIPOS = ("revealjs", "copiar", "markdown_html", "latex_pdf", "cuaderno")


def cargar_manifiesto(ruta: Path) -> dict:
    try:
        m = json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ErrorConfig(f"no se pudo leer el manifiesto {ruta.name}: {e}")
    for clave in ("entradas", "patrones_prohibidos"):
        if clave not in m:
            raise ErrorConfig(f"al manifiesto le falta la clave '{clave}'")
    ids, destinos = set(), set()

    def registrar_destino(rel: PurePosixPath, ctx: str) -> None:
        dentro_de(DOCS, rel, ctx)
        clave = rel.as_posix()
        if clave in destinos:
            raise ErrorConfig(f"{ctx}: destino duplicado '{clave}'")
        destinos.add(clave)

    for ent in m["entradas"]:
        ctx = f"entrada {ent.get('id', '?')}"
        if "id" not in ent or ent["id"] in ids:
            raise ErrorConfig(f"{ctx}: falta 'id' o está repetido")
        ids.add(ent["id"])
        if ent.get("tipo") not in TIPOS:
            raise ErrorConfig(f"{ctx}: tipo desconocido '{ent.get('tipo')}'")
        ruta_relativa(ent.get("origen"), ctx + " (origen)")
        registrar_destino(ruta_relativa(ent.get("destino"), ctx + " (destino)"), ctx)
        if ent.get("pdf"):
            if ent["pdf"].get("origen"):
                ruta_relativa(ent["pdf"]["origen"], ctx + " (pdf.origen)")
            registrar_destino(ruta_relativa(ent["pdf"].get("destino"), ctx + " (pdf.destino)"), ctx)
        for rel in ent.get("insumos", []):
            ruta_relativa(rel, ctx + " (insumo)")
    for act in m.get("activos", []) + m.get("activos_locales", []):
        ctx = f"activo {act.get('origen', '?')}"
        ruta_relativa(act.get("origen"), ctx)
        registrar_destino(ruta_relativa(act.get("destino"), ctx), ctx)
    for rel in m.get("revealjs", {}).get("insumos", []):
        ruta_relativa(rel, "insumo de revealjs")
    m["_patrones"] = [Patron(p, "el manifiesto") for p in m["patrones_prohibidos"]]
    return m


def publicada(ent: dict) -> bool:
    return ent.get("publicar", True) is not False


# ---------------------------------------------------------------------------
# Lectura del origen
# ---------------------------------------------------------------------------

def ruta_fuente(src: Path, rel: str, ctx: str) -> Path:
    p = dentro_de(src, ruta_relativa(rel, ctx), ctx)
    if not p.is_file():
        raise ErrorConstruccion(f"{ctx}: no existe en el origen: {rel}")
    return p


def copiar_fuente(src: Path, rel: str, destino: Path, ctx: str) -> None:
    """Copia un archivo del origen (solo lectura) a una ruta temporal o de docs/."""
    p = ruta_fuente(src, rel, ctx)
    destino.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(p, destino)


def leer_fuente(src: Path, rel: str, ctx: str) -> str:
    return ruta_fuente(src, rel, ctx).read_text(encoding="utf-8")


def verificar_existencia(src: Path, m: dict, informe: Informe) -> None:
    titulo("Existencia de las entradas del manifiesto en el origen")
    faltan = 0

    def comprobar(rel: str, ctx: str, base: Path = src) -> None:
        nonlocal faltan
        try:
            p = dentro_de(base, ruta_relativa(rel, ctx), ctx)
        except ErrorConfig as e:
            informe.error(str(e))
            faltan += 1
            return
        if not p.is_file():
            informe.error(f"{ctx}: no existe {'en el origen' if base == src else 'en este repositorio'}: {rel}")
            faltan += 1

    for ent in m["entradas"]:
        ctx = f"entrada {ent['id']}" + ("" if publicada(ent) else " (no publicada)")
        comprobar(ent["origen"], ctx)
        if ent.get("pdf", {}).get("origen"):
            comprobar(ent["pdf"]["origen"], ctx + " (pdf)")
        for rel in ent.get("insumos", []):
            comprobar(rel, ctx + " (insumo)")
    for rel in m.get("revealjs", {}).get("insumos", []):
        comprobar(rel, "insumo de revealjs")
    for act in m.get("activos", []):
        comprobar(act["origen"], "activo")
    for act in m.get("activos_locales", []):
        comprobar(act["origen"], "activo local", RAIZ)
    total = len(m["entradas"])
    print(f"  {total} entradas revisadas; faltan {faltan} archivos")


# ---------------------------------------------------------------------------
# Herramientas externas
# ---------------------------------------------------------------------------

def herramientas(m: dict, informe: Informe, construir: bool) -> None:
    titulo("Herramientas externas")
    tipos = {e["tipo"] for e in m["entradas"] if publicada(e)}
    necesarias = []
    if construir and "revealjs" in tipos:
        necesarias += ["quarto", "pdflatex", "gs", "pdfcrop", "pdftocairo"]
    if construir and "markdown_html" in tipos:
        necesarias += ["quarto"]
    if construir and "latex_pdf" in tipos:
        necesarias += ["pdflatex"]
    for h in sorted(set(necesarias)):
        if shutil.which(h) is None:
            informe.error(f"falta la herramienta '{h}' en el PATH")
    for h in ("pdftotext", "pdfinfo"):
        if shutil.which(h) is None:
            informe.aviso(f"falta '{h}': no se revisará el texto ni los metadatos de los PDF")
    if shutil.which("quarto"):
        v = subprocess.run(["quarto", "--version"], capture_output=True, text=True).stdout.strip()
        print(f"  quarto {v}")


# ---------------------------------------------------------------------------
# Construcción
# ---------------------------------------------------------------------------

def separar_front_matter(texto: str, ctx: str) -> tuple[dict, str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", texto, re.S)
    if not m:
        raise ErrorConstruccion(f"{ctx}: el .qmd no tiene encabezado YAML")
    meta = {}
    for linea in m.group(1).splitlines():
        mm = re.match(r"^([A-Za-z][\w-]*):\s*(.*?)\s*$", linea)
        if not mm:
            continue
        valor = mm.group(2)
        if len(valor) >= 2 and valor[0] == valor[-1] == '"':
            try:
                valor = json.loads(valor)
            except json.JSONDecodeError:
                valor = valor[1:-1]
        elif len(valor) >= 2 and valor[0] == valor[-1] == "'":
            valor = valor[1:-1].replace("''", "'")
        meta[mm.group(1)] = valor
    return meta, texto[m.end():]


def q(s: str) -> str:
    """Cadena YAML entre comillas dobles (JSON es YAML válido)."""
    return json.dumps(s, ensure_ascii=False)


def rel_desde(destino_html: str, objetivo: str) -> str:
    return PurePosixPath(os.path.relpath(objetivo, PurePosixPath(destino_html).parent.as_posix())).as_posix()


def front_matter_revealjs(meta: dict, ent: dict, m: dict) -> str:
    sitio, rj = m.get("sitio", {}), m.get("revealjs", {})
    destino = ent["destino"]
    libs = rel_desde(destino, rj.get("libs", "libs"))
    pie = [sitio.get("curso", "")]
    if meta.get("shortsubtitle"):
        pie.append(meta["shortsubtitle"])
    if ent.get("pdf"):
        pie.append(f"[PDF]({rel_desde(destino, ent['pdf']['destino'])})")
    pie.append(f"[Índice]({rel_desde(destino, 'index.html')})")
    hoja_fuentes = '<link rel="stylesheet" href="' + libs + '/fuentes/fira.css">'
    lineas = [
        "---",
        f"title: {q(meta['title'])}",
    ]
    if meta.get("subtitle"):
        lineas.append(f"subtitle: {q(meta['subtitle'])}")
    lineas += [
        f"author: {q(sitio.get('autor', ''))}",
        f"institute: {q(sitio.get('institucion', ''))}",
        f"lang: {q(rj.get('lang', 'es'))}",
        "filters:",
        f"  - {q(str(REVEALJS / 'latex_a_html.lua'))}",
        "format:",
        "  revealjs:",
        f"    theme: [default, {q(str(REVEALJS / 'tema.scss'))}]",
        "    width: 1280",
        "    height: 720",
        "    margin: 0.04",
        "    center: false",
        "    slide-level: 2",
        "    slide-number: c/t",
        "    hash: true",
        "    controls: true",
        "    progress: true",
        "    scrollable: true",
        "    transition: fade",
        "    transition-speed: fast",
        "    background-transition: fade",
        f"    footer: {q(' · '.join(p for p in pie if p))}",
        "    html-math-method:",
        "      method: mathjax",
        f"      url: {q(libs + '/mathjax/mathjax-revealjs.js')}",
        "    include-in-header:",
        f"      text: {q(hoja_fuentes)}",
    ]
    if rj.get("logo"):
        lineas += [
            "    title-slide-attributes:",
            f"      data-background-image: {q(rel_desde(destino, rj['logo']))}",
            "      data-background-size: \"13%\"",
            "      data-background-position: \"91% 50%\"",
        ]
    lineas.append("---")
    return "\n".join(lineas) + "\n"


def lineas_aviso(texto: str) -> list[str]:
    avisos = []
    for linea in texto.splitlines():
        if "DTJ-ADVERTENCIA" in linea:
            avisos.append(linea.split("DTJ-ADVERTENCIA:", 1)[-1].strip())
        elif re.search(r"\bWARN(ING)?\b", linea):
            avisos.append(re.sub(r"\x1b\[[0-9;]*m", "", linea).strip())
    return avisos


def construir_revealjs(ent: dict, src: Path, m: dict, tmp: Path, insumos: Path) -> dict:
    """Genera una presentación Reveal.js en su propio árbol temporal."""
    ctx = f"entrada {ent['id']}"
    nombre = PurePosixPath(ent["destino"]).stem
    arbol = tmp / "presentaciones" / ent["id"]
    for rel in m["revealjs"]["insumos"]:
        destino = arbol / rel
        destino.parent.mkdir(parents=True, exist_ok=True)
        os.link(insumos / rel, destino)
    origen = PurePosixPath(ent["origen"])
    dir_qmd = arbol / Path(*origen.parent.parts)
    dir_qmd.mkdir(parents=True, exist_ok=True)
    original = leer_fuente(src, ent["origen"], ctx)
    meta, cuerpo = separar_front_matter(original, ctx)
    if "title" not in meta:
        raise ErrorConstruccion(f"{ctx}: el .qmd no tiene título")
    cuerpo = sanear_diapositiva(cuerpo, ent, m)
    encabezado = original[:len(original) - len(separar_front_matter(original, ctx)[1])]
    (dir_qmd / f"{nombre}.qmd").write_text(front_matter_revealjs(meta, ent, m) + cuerpo, encoding="utf-8")
    entorno = dict(
        os.environ,
        DTJ_DIR_QMD=str(dir_qmd),
        DTJ_PREAMBULO=os.path.relpath(arbol / m["revealjs"]["preambulo"], dir_qmd),
        DTJ_PLANTILLA_SVG=str(REVEALJS / "plantilla_svg.tex"),
        DTJ_CACHE_SVG=str(CACHE / "svg"),
        DTJ_DIR_FIGURAS=f"figuras/{nombre}",
        DTJ_PREFIJO_FIG=f"figuras/{nombre}",
    )
    r = subprocess.run(["quarto", "render", f"{nombre}.qmd", "--to", "revealjs"],
                       cwd=dir_qmd, env=entorno, capture_output=True, text=True, timeout=1800)
    salida = r.stdout + "\n" + r.stderr
    if r.returncode != 0:
        detalle = [l for l in salida.splitlines() if "DTJ-ERROR" in l or "ERROR" in l or l.startswith("!")]
        raise ErrorConstruccion(f"{ctx}: quarto falló ({r.returncode}): "
                                + " | ".join(detalle[-6:] or salida.splitlines()[-6:]))
    pdf = None
    if ent.get("pdf") and not ent["pdf"].get("origen"):
        pdf = compilar_beamer(ent, sin_ptex(encabezado, ctx) + cuerpo, dir_qmd, m)
    return {"ent": ent, "nombre": nombre, "dir_qmd": dir_qmd, "pdf": pdf, "avisos": lineas_aviso(salida)}


def sin_ptex(encabezado: str, ctx: str) -> str:
    """Agrega al front matter una cabecera que suprime los metadatos PTEX.* del PDF.

    pdfTeX anota en cada figura PDF incluida su nombre y su ruta relativa (PTEX.FileName),
    lo que revela la organización de carpetas del origen.
    """
    cierre = encabezado.rstrip().rfind("\n---")
    if not encabezado.startswith("---") or cierre <= 0:
        raise ErrorConstruccion(f"{ctx}: front matter inesperado")
    if "include-in-header" in encabezado:
        raise ErrorConstruccion(f"{ctx}: el front matter ya define include-in-header; revisa sin_ptex()")
    # Quarto suma esta entrada a la de beamer.yml (el preámbulo del curso se conserva)
    extra = "\ninclude-in-header:\n  - text: |\n      \\pdfsuppressptexinfo=-1"
    return encabezado[:cierre] + extra + encabezado[cierre:]


def guardar_en_cache(origen: Path, destino: Path) -> None:
    destino.parent.mkdir(parents=True, exist_ok=True)
    provisional = destino.with_name(f"{destino.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    shutil.copyfile(origen, provisional)
    os.replace(provisional, destino)


def clave_cache(*partes: str) -> str:
    return hashlib.sha256("\0".join(partes).encode("utf-8")).hexdigest()[:24]


def entorno_reproducible(epoca: str) -> dict:
    """Fecha fija para que pdfTeX genere PDF reproducibles (fechas e /ID)."""
    return dict(os.environ, SOURCE_DATE_EPOCH=epoca, FORCE_SOURCE_DATE="1")


def compilar_beamer(ent: dict, texto: str, dir_qmd: Path, m: dict) -> Path:
    """Compila con beamer la copia saneada de la presentación (o la toma de la caché)."""
    ctx = f"entrada {ent['id']} (pdf)"
    nombre = PurePosixPath(ent["origen"]).stem
    epoca = epoca_fuente(m["_src"], ent["origen"])
    cache = CACHE / "pdf" / f"{clave_cache('beamer-v3', m['_quarto'], m['_huella_insumos'], epoca, texto)}.pdf"
    if cache.is_file():
        return cache
    (dir_qmd / f"{nombre}.qmd").write_text(texto, encoding="utf-8")
    r = subprocess.run(["quarto", "render", f"{nombre}.qmd", "--to", "beamer"],
                       cwd=dir_qmd, env=entorno_reproducible(epoca), capture_output=True, text=True, timeout=1800)
    pdf = dir_qmd / f"{nombre}.pdf"
    if r.returncode != 0 or not pdf.is_file():
        salida = (r.stdout + "\n" + r.stderr).splitlines()
        detalle = [l for l in salida if "ERROR" in l or l.startswith("!")]
        raise ErrorConstruccion(f"{ctx}: quarto (beamer) falló ({r.returncode}): "
                                + " | ".join(detalle[-6:] or salida[-6:]))
    guardar_en_cache(pdf, cache)
    return cache


def compilar_latex(ent: dict, src: Path, m: dict, tmp: Path) -> Path:
    """Compila con pdflatex la copia saneada de un documento LaTeX (o la toma de la caché)."""
    ctx = f"entrada {ent['id']}"
    reglas = ent.get("saneamiento", {})
    texto = aplicar_reemplazos(leer_fuente(src, ent["origen"], ctx), reglas.get("reemplazos", []), ctx)
    verificar_ausencia(texto, reglas.get("verificar_ausente", []), ctx)
    huellas = [f"{rel}:{sha256(ruta_fuente(src, rel, ctx))}" for rel in sorted(ent.get("insumos", []))]
    epoca = epoca_fuente(src, ent["origen"])
    cache = CACHE / "pdf" / f"{clave_cache('latex-v2', m['_pdflatex'], epoca, *huellas, texto)}.pdf"
    if cache.is_file():
        return cache
    arbol = tmp / "latex" / ent["id"]
    for rel in ent.get("insumos", []):
        copiar_fuente(src, rel, arbol / rel, ctx + " (insumo)")
    origen = PurePosixPath(ent["origen"])
    carpeta = arbol / Path(*origen.parent.parts)
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / origen.name).write_text(texto, encoding="utf-8")
    for _ in range(2):
        r = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape",
                            r"\pdfsuppressptexinfo=-1 \input{" + origen.name + "}"], cwd=carpeta, env=entorno_reproducible(epoca),
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            errores = [l for l in r.stdout.splitlines() if l.startswith("!") or l.startswith("l.")]
            raise ErrorConstruccion(f"{ctx}: pdflatex falló: " + " | ".join(errores[-6:]))
    guardar_en_cache(carpeta / (origen.stem + ".pdf"), cache)  # \input conserva el nombre del .tex
    return cache


def texto_visible(nb: dict) -> str:
    """Fuentes y salidas de texto de un cuaderno (sin imágenes codificadas en base64)."""
    partes = []
    for celda in nb.get("cells", []):
        partes.append("".join(celda.get("source", [])))
        for salida in celda.get("outputs", []):
            partes.append("".join(salida.get("text", [])))
            for tipo, valor in salida.get("data", {}).items():
                if tipo.startswith("text/"):
                    partes.append("".join(valor) if isinstance(valor, list) else str(valor))
            partes.append("\n".join(salida.get("traceback", [])))
    return "\n".join(partes)


def construir_cuaderno(ent: dict, src: Path, staging: Path) -> None:
    """Copia saneada de un cuaderno de Jupyter: reemplazos, salidas borradas y metadatos mínimos."""
    ctx = f"entrada {ent['id']}"
    reglas = ent.get("saneamiento", {})
    try:
        nb = json.loads(leer_fuente(src, ent["origen"], ctx))
    except json.JSONDecodeError as e:
        raise ErrorConstruccion(f"{ctx}: el cuaderno no es JSON válido: {e}")
    pendientes = list(reglas.get("reemplazos", []))
    usados = set()
    for celda in nb.get("cells", []):
        fuente = "".join(celda.get("source", []))
        cambio = False
        for k, r in enumerate(pendientes):
            if r["buscar"] in fuente:
                fuente = fuente.replace(r["buscar"], r["reemplazar"])
                usados.add(k)
                cambio = cambio or r.get("borrar_salida", False)
        celda["source"] = fuente.splitlines(keepends=True)
        celda["metadata"] = {k: v for k, v in celda.get("metadata", {}).items() if k == "tags"}
        if celda.get("cell_type") == "code" and cambio:
            celda["outputs"] = []
            celda["execution_count"] = None
    faltan = [r["buscar"] for k, r in enumerate(pendientes) if k not in usados]
    if faltan:
        raise ErrorConstruccion(f"{ctx}: no se encontró el texto a reemplazar: {faltan[0][:140]!r}")
    nb["metadata"] = {k: v for k, v in nb.get("metadata", {}).items() if k in ("kernelspec", "language_info")}
    texto = json.dumps(nb, ensure_ascii=False, indent=1) + "\n"
    verificar_ausencia(texto_visible(nb), reglas.get("verificar_ausente", []), ctx)
    salida = dentro_de(staging, ruta_relativa(ent["destino"], ctx), ctx)
    salida.parent.mkdir(parents=True, exist_ok=True)
    salida.write_text(texto, encoding="utf-8")


def integrar_revealjs(res: dict, staging: Path, m: dict, src: Path, informe: Informe) -> None:
    """Pasa una presentación generada al área de preparación, con bibliotecas compartidas."""
    ent, nombre, dir_qmd = res["ent"], res["nombre"], res["dir_qmd"]
    destino = PurePosixPath(ent["destino"])
    libs_rel = m["revealjs"].get("libs", "libs")
    libs_desde_html = rel_desde(ent["destino"], libs_rel)
    html_txt = (dir_qmd / f"{nombre}.html").read_text(encoding="utf-8")
    html_txt = html_txt.replace(f"{nombre}_files/libs/", f"{libs_desde_html}/")
    salida_html = dentro_de(staging, destino, ent["id"])
    salida_html.parent.mkdir(parents=True, exist_ok=True)
    salida_html.write_text(html_txt, encoding="utf-8")
    carpeta = dir_qmd / f"{nombre}_files"
    for f in archivos_bajo(carpeta):
        rel = f.relative_to(carpeta)
        if rel.parts[0] == "libs":
            d = staging / libs_rel / Path(*rel.parts[1:])
            if d.exists():
                if sha256(d) != sha256(f):
                    raise ErrorConstruccion(
                        f"entrada {ent['id']}: la biblioteca {rel.as_posix()} difiere entre presentaciones")
                continue
        else:
            d = salida_html.parent / f"{nombre}_files" / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, d)
    figuras = dir_qmd / "figuras" / nombre
    for f in archivos_bajo(figuras):
        d = salida_html.parent / "figuras" / nombre / f.relative_to(figuras)
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, d)
    if ent.get("pdf"):
        destino_pdf = dentro_de(staging, ruta_relativa(ent["pdf"]["destino"], ent["id"]), ent["id"])
        if ent["pdf"].get("origen"):
            copiar_fuente(src, ent["pdf"]["origen"], destino_pdf, f"entrada {ent['id']} (pdf)")
        else:
            destino_pdf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(res["pdf"], destino_pdf)
    for a in res["avisos"]:
        informe.aviso(f"{ent['id']}: {a}")


# ---------------------------------------------------------------------------
# Saneamiento (siempre sobre copias temporales, nunca sobre el origen)
# ---------------------------------------------------------------------------

def aplicar_reemplazos(texto: str, reemplazos: list, ctx: str) -> str:
    """Reemplazos literales (o regex con "regex": true); cada uno debe aplicarse al menos una vez."""
    for r in reemplazos:
        if r.get("regex"):
            texto, n = re.subn(r["buscar"], lambda _m, s=r["reemplazar"]: s, texto)
        else:
            n = texto.count(r["buscar"])
            texto = texto.replace(r["buscar"], r["reemplazar"])
        if n == 0:
            raise ErrorConstruccion(f"{ctx}: no se encontró el texto a reemplazar: {r['buscar'][:140]!r}")
    return texto


def verificar_ausencia(texto: str, patrones: list, ctx: str) -> None:
    for patron in patrones:
        mt = re.search(patron, texto)
        if mt:
            frag = texto[max(0, mt.start() - 60): mt.end() + 60].replace("\n", " ")
            raise ErrorConstruccion(f"{ctx}: tras el saneamiento persiste el patrón {patron!r}: «{frag.strip()}»")


def cierre_de_llave(texto: str, i: int) -> int:
    """Índice de la llave que cierra el grupo que empieza en texto[i] (justo después de '{')."""
    nivel = 1
    while i < len(texto):
        c = texto[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            nivel += 1
        elif c == "}":
            nivel -= 1
            if nivel == 0:
                return i
        i += 1
    return -1


def podar_notas_al_pie(texto: str, regla: dict) -> str:
    """En cada \\nota{...} que empieza con regla['prefijo'] quita las remisiones a material no público.

    La nota se divide en segmentos separados por ' · '. El segmento que empieza con el prefijo
    (p. ej. «Notas de la Unidad 2, sec. 2.5») se elimina, salvo la oración que lo siga; también
    se eliminan los segmentos que cumplen regla['quitar_segmentos']. Si no queda nada, se quita
    la nota completa.
    """
    prefijo, quitar = regla["prefijo"], re.compile(regla.get("quitar_segmentos", r"(?!)"))
    salida, pos = [], 0
    for mt in re.finditer(r"\\nota\{", texto):
        if mt.start() < pos:
            continue
        ini = mt.end()
        fin = cierre_de_llave(texto, ini)
        if fin < 0:
            break
        contenido = texto[ini:fin]
        if not contenido.startswith(prefijo):
            continue
        quedan = []
        for seg in contenido.split(" · "):
            if seg.startswith(prefijo):
                oracion = re.search(r"\.\s+(?=[A-ZÁÉÍÓÚÑ¿])", seg)
                if oracion:
                    quedan.append(seg[oracion.end():])
            elif not quitar.search(seg):
                quedan.append(seg)
        nuevo = " · ".join(s.strip() for s in quedan if s.strip())
        if nuevo and not nuevo.endswith((".", "?", "!")):
            nuevo += "."
        salida.append(texto[pos:mt.start()])
        if nuevo:
            salida.append("\\nota{" + nuevo + "}")
        pos = fin + 1
    salida.append(texto[pos:])
    return "".join(salida)


def url_cuaderno(ent: dict, m: dict) -> str:
    """Vista del cuaderno publicado en GitHub (renderiza el .ipynb y permite descargarlo)."""
    sitio = m.get("sitio", {})
    return f"https://github.com/{sitio['repositorio']}/blob/{sitio.get('rama', 'main')}/docs/{ent['destino']}"


def enlazar_cuadernos(texto: str, m: dict) -> str:
    """Convierte las menciones a cuadernos publicados en enlaces a su vista en GitHub."""
    for ent in m["entradas"]:
        if ent["tipo"] != "cuaderno" or not publicada(ent):
            continue
        nombre = PurePosixPath(ent["destino"]).stem
        url = url_cuaderno(ent, m)
        tex = nombre.replace("_", "\\_")
        enlace_tex = "\\href{" + url + "}{\\texttt{" + tex + ".ipynb}}"
        texto = re.sub(r"\\texttt\{(?:Unidad\\_\d+/)?" + re.escape(tex) + r"\.ipynb\}",
                       lambda _m: enlace_tex, texto)
        texto = re.sub(r"(?<!\[)`" + re.escape(nombre) + r"\.ipynb`(?!\])",
                       lambda _m: f"[`{nombre}.ipynb`]({url})", texto)
    return texto


def sanear_diapositiva(cuerpo: str, ent: dict, m: dict) -> str:
    """Quita de una presentación las remisiones a material que no se publica."""
    ctx = f"entrada {ent['id']}"
    reglas = m.get("revealjs", {}).get("saneamiento", {})
    if reglas.get("notas_al_pie"):
        cuerpo = podar_notas_al_pie(cuerpo, reglas["notas_al_pie"])
    propios = [r for r in reglas.get("reemplazos", []) if r.get("entrada") == ent["id"]]
    cuerpo = aplicar_reemplazos(cuerpo, propios, ctx)
    cuerpo = enlazar_cuadernos(cuerpo, m)
    verificar_ausencia(cuerpo, reglas.get("verificar_ausente", []), ctx)
    return cuerpo


def sanear_markdown(texto: str, reglas: dict, ctx: str) -> str:
    """Quita bloques (p. ej. respuestas) y aplica reemplazos declarados en el manifiesto."""
    marcador = reglas.get("quitar_bloques")
    if marcador:
        rx = re.compile(marcador)
        salida, quitando = [], False
        for linea in texto.splitlines():
            if rx.search(linea):
                quitando = True
                continue
            if quitando and (linea.strip() == "" or linea[:1].isspace()):
                continue
            quitando = False
            salida.append(linea)
        texto = "\n".join(salida) + "\n"
    texto = aplicar_reemplazos(texto, reglas.get("reemplazos", []), ctx)
    verificar_ausencia(texto, reglas.get("verificar_ausente", []), ctx)
    return texto


def construir_markdown_html(ent: dict, src: Path, m: dict, tmp: Path, staging: Path) -> list[str]:
    ctx = f"entrada {ent['id']}"
    texto = sanear_markdown(leer_fuente(src, ent["origen"], ctx), ent.get("saneamiento", {}), ctx)
    trabajo = tmp / "markdown" / ent["id"]
    trabajo.mkdir(parents=True, exist_ok=True)
    (trabajo / "entrada.md").write_text(texto, encoding="utf-8")
    indice = rel_desde(ent["destino"], "index.html")
    (trabajo / "nav.html").write_text(
        f'<p><a href="{html.escape(indice)}">&larr; Materiales del curso</a></p>\n', encoding="utf-8")
    libs = rel_desde(ent["destino"], m.get("revealjs", {}).get("libs", "libs"))
    (trabajo / "estilo.html").write_text(
        f'<link rel="stylesheet" href="{html.escape(libs)}/fuentes/fira.css">\n'
        "<style>\n"
        "  body { font-family: 'Fira Sans', 'Helvetica Neue', Arial, sans-serif; color: #1F1F1F;"
        " max-width: 46em; line-height: 1.5; }\n"
        "  h1, h2, h3 { color: #00467F; }\n"
        "  h1 { border-bottom: 3px solid #E30A5C; padding-bottom: .2em; }\n"
        "  a { color: #00467F; }\n"
        "</style>\n", encoding="utf-8")
    salida = dentro_de(staging, ruta_relativa(ent["destino"], ctx), ctx)
    salida.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["quarto", "pandoc", "entrada.md", "-f", "markdown", "-t", "html5", "-s",
         f"--mathjax={libs}/mathjax/tex-svg-full.js",
         "-M", f"pagetitle={ent.get('titulo', 'Decisiones y Teoría de Juegos')}",
         "-M", "lang=es", "--include-in-header=estilo.html", "--include-before-body=nav.html",
         "-o", str(salida)],
        cwd=trabajo, capture_output=True, text=True)
    if r.returncode != 0:
        raise ErrorConstruccion(f"{ctx}: pandoc falló: {r.stderr.strip()[-400:]}")
    return lineas_aviso(r.stderr)


def generar_indice(m: dict, src: Path) -> str:
    sitio = m.get("sitio", {})
    e = html.escape
    secciones = []
    for u in m.get("unidades", []):
        filas = []
        for ent in m["entradas"]:
            if ent["tipo"] != "revealjs" or ent.get("unidad") != u["numero"] or not publicada(ent):
                continue
            meta, _ = separar_front_matter(leer_fuente(src, ent["origen"], ent["id"]), ent["id"])
            sub = meta.get("subtitle", "")
            sub = re.sub(r"^Unidad \d+ · Clase \d+ · ", "", sub)
            enlaces = [f'<a href="{e(ent["destino"])}">Diapositivas</a>']
            if ent.get("pdf"):
                enlaces.append(f'<a href="{e(ent["pdf"]["destino"])}">PDF</a>')
            filas.append(
                f'      <li><span class="num">Clase {ent.get("clase", "")}</span>'
                f'<span class="tit"><strong>{e(meta["title"])}</strong>'
                + (f'<br><span class="sub">{e(sub)}</span>' if sub else "")
                + f'</span><span class="enl">{" · ".join(enlaces)}</span></li>')
        for ent in m["entradas"]:
            if ent["tipo"] != "cuaderno" or ent.get("unidad") != u["numero"] or not publicada(ent):
                continue
            colab = url_cuaderno(ent, m).replace("https://github.com/", "https://colab.research.google.com/github/", 1)
            enlaces = [f'<a href="{e(url_cuaderno(ent, m))}">Ver</a>', f'<a href="{e(colab)}">Colab</a>',
                       f'<a href="{e(ent["destino"])}" download>Descargar</a>']
            filas.append(
                f'      <li><span class="num">Cuaderno</span>'
                f'<span class="tit"><strong>{e(ent.get("titulo", ent["id"]))}</strong>'
                + (f'<br><span class="sub">{e(ent["descripcion"])}</span>' if ent.get("descripcion") else "")
                + f'</span><span class="enl">{" · ".join(enlaces)}</span></li>')
        if filas:
            secciones.append(
                f'    <section>\n      <h2>Unidad {u["numero"]}. {e(u["titulo"])}</h2>\n'
                f'      <ul class="clases">\n' + "\n".join(filas) + "\n      </ul>\n    </section>")
    evaluaciones = []
    for ent in m["entradas"]:
        if ent["tipo"] in ("revealjs", "cuaderno") or not publicada(ent):
            continue
        formato = "HTML" if ent["destino"].endswith(".html") else "PDF"
        evaluaciones.append(
            f'      <li><a href="{e(ent["destino"])}">{e(ent.get("titulo", ent["id"]))}</a>'
            f' <span class="sub">({formato}{", " + e(ent["descripcion"]) if ent.get("descripcion") else ""})</span></li>')
    if evaluaciones:
        secciones.append('    <section>\n      <h2>Tareas y evaluaciones</h2>\n      <ul class="evals">\n'
                         + "\n".join(evaluaciones) + "\n      </ul>\n    </section>")
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(sitio.get("curso", ""))} · Materiales de clase</title>
  <link rel="stylesheet" href="libs/fuentes/fira.css">
  <style>
    :root {{ --azul: #00467F; --frambuesa: #E30A5C; --gris: #5f6368; }}
    body {{ font-family: "Fira Sans", "Helvetica Neue", Arial, sans-serif; color: #1f1f1f;
           max-width: 60rem; margin: 0 auto; padding: 2rem 1.25rem 3rem; line-height: 1.45; }}
    header h1 {{ color: var(--azul); margin: 0 0 .2rem; font-size: 2rem; }}
    header h1::after {{ content: ""; display: block; width: 3.2rem; height: 4px;
                        background: var(--frambuesa); margin-top: .5rem; }}
    header p {{ margin: .4rem 0; color: var(--gris); }}
    h2 {{ color: var(--azul); font-size: 1.2rem; margin: 2rem 0 .6rem;
          border-bottom: 1px solid #dbe5ed; padding-bottom: .3rem; }}
    ul {{ list-style: none; padding: 0; margin: 0; }}
    ul.clases li {{ display: grid; grid-template-columns: 5.2rem 1fr auto; gap: .75rem;
                    padding: .45rem 0; border-bottom: 1px solid #f0f0f0; align-items: baseline; }}
    ul.evals li {{ padding: .35rem 0; }}
    .num {{ color: var(--gris); font-size: .9rem; }}
    .sub {{ color: var(--gris); font-size: .9rem; }}
    .enl {{ white-space: nowrap; }}
    a {{ color: var(--azul); }}
    a:hover {{ color: var(--frambuesa); }}
    footer {{ margin-top: 2.5rem; color: var(--gris); font-size: .85rem; }}
    kbd {{ border: 1px solid #ccc; border-radius: 3px; padding: 0 .3em; font-size: .85em; }}
    @media (max-width: 40rem) {{ ul.clases li {{ grid-template-columns: 1fr; gap: .1rem; }} }}
  </style>
</head>
<body>
  <header>
    <h1>{e(sitio.get("curso", ""))}</h1>
    <p>{e(sitio.get("programa", ""))}</p>
    <p>{e(sitio.get("descripcion", ""))}</p>
  </header>
  <main>
{chr(10).join(secciones)}
  </main>
  <footer>
    <p>En las diapositivas: <kbd>&rarr;</kbd>/<kbd>&larr;</kbd> para avanzar o regresar, <kbd>F</kbd> pantalla
    completa, <kbd>O</kbd> vista general, <kbd>Esc</kbd> salir, <kbd>?</kbd> ayuda.</p>
    <p>Los cuadernos de Jupyter (Python) se pueden ver en GitHub, abrir en Google Colab o descargar para
    ejecutarlos en su computadora; si no encuentran sus datos, los simulan.</p>
    <p>{e(sitio.get("autor", ""))} · {e(sitio.get("pie", ""))}</p>
  </footer>
</body>
</html>
"""


def version_de(herramienta: str) -> str:
    if shutil.which(herramienta) is None:
        return "ausente"
    r = subprocess.run([herramienta, "--version"], capture_output=True, text=True)
    return (r.stdout.strip().splitlines() or ["?"])[0]


def epoca_fuente(src: Path, rel: str) -> str:
    """Fecha del último commit que tocó `rel` en el origen (lectura de git); fija las fechas del PDF."""
    if es_repo_git(src):
        try:
            valor = git(src, "log", "-1", "--format=%ct", "--", rel).strip()
            if valor.isdigit():
                return valor
        except OSError:
            pass
    return "0"


def construir(src: Path, m: dict, staging: Path, tmp: Path, solo: set[str] | None,
              trabajos: int, informe: Informe) -> None:
    entradas = [e for e in m["entradas"] if publicada(e) and (solo is None or e["id"] in solo)]
    m["_src"] = src
    m["_quarto"] = version_de("quarto")
    m["_pdflatex"] = version_de("pdflatex")
    omitidas = [e["id"] for e in m["entradas"] if not publicada(e)]
    if omitidas:
        print(f"  entradas declaradas pero no publicadas: {', '.join(omitidas)}")

    titulo("Activos")
    for act in m.get("activos", []):
        copiar_fuente(src, act["origen"], dentro_de(staging, ruta_relativa(act["destino"], "activo"), "activo"),
                      "activo")
    for act in m.get("activos_locales", []):
        o = dentro_de(RAIZ, ruta_relativa(act["origen"], "activo local"), "activo local")
        d = dentro_de(staging, ruta_relativa(act["destino"], "activo local"), "activo local")
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(o, d)
    print(f"  {len(m.get('activos', [])) + len(m.get('activos_locales', []))} activos")

    titulo("Copias, páginas, enunciados y cuadernos")
    for ent in entradas:
        ctx = f"entrada {ent['id']}"
        try:
            if ent["tipo"] == "copiar":
                copiar_fuente(src, ent["origen"], dentro_de(staging, ruta_relativa(ent["destino"], ctx), ctx), ctx)
                print(f"  {ent['id']}: {ent['destino']}")
            elif ent["tipo"] == "markdown_html":
                for a in construir_markdown_html(ent, src, m, tmp, staging):
                    informe.aviso(f"{ent['id']}: {a}")
                print(f"  {ent['id']}: {ent['destino']} (saneado)")
            elif ent["tipo"] == "latex_pdf":
                pdf = compilar_latex(ent, src, m, tmp)
                d = dentro_de(staging, ruta_relativa(ent["destino"], ctx), ctx)
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(pdf, d)
                print(f"  {ent['id']}: {ent['destino']} (compilado desde la copia saneada)")
            elif ent["tipo"] == "cuaderno":
                construir_cuaderno(ent, src, staging)
                print(f"  {ent['id']}: {ent['destino']} (saneado)")
        except (ErrorConstruccion, ErrorConfig, OSError) as e:
            informe.error(str(e))

    presentaciones = [e for e in entradas if e["tipo"] == "revealjs"]
    if presentaciones:
        titulo(f"Presentaciones Reveal.js ({len(presentaciones)}, {trabajos} en paralelo)")
        insumos = tmp / "insumos"
        for rel in m["revealjs"]["insumos"]:
            copiar_fuente(src, rel, insumos / rel, "insumo de revealjs")
        m["_huella_insumos"] = clave_cache(*[f"{rel}:{sha256(insumos / rel)}"
                                            for rel in sorted(m["revealjs"]["insumos"])])
        resultados = []
        with cf.ThreadPoolExecutor(max_workers=trabajos) as ex:
            futuros = {ex.submit(construir_revealjs, e, src, m, tmp, insumos): e for e in presentaciones}
            for fut in cf.as_completed(futuros):
                e = futuros[fut]
                try:
                    resultados.append(fut.result())
                    print(f"  {e['id']}: {e['destino']}")
                except (ErrorConstruccion, ErrorConfig, OSError, subprocess.TimeoutExpired) as err:
                    informe.error(str(err))
        for res in sorted(resultados, key=lambda r: r["ent"]["id"]):
            try:
                integrar_revealjs(res, staging, m, src, informe)
            except (ErrorConstruccion, ErrorConfig, OSError) as err:
                informe.error(str(err))

    titulo("Índice")
    (staging / "index.html").write_text(generar_indice(m, src), encoding="utf-8")
    (staging / ".nojekyll").write_text("", encoding="utf-8")
    print("  index.html y .nojekyll")


# ---------------------------------------------------------------------------
# Verificaciones sobre la salida
# ---------------------------------------------------------------------------

def textos_de(ruta: Path, informe: Informe, avisados: set) -> list[tuple[str, str, str]]:
    """Devuelve (ámbito, descripción, texto) para revisar un archivo."""
    datos = ruta.read_bytes()
    ext = ruta.suffix.lower()
    if ext in EXT_TEXTO:
        return [("texto", "contenido", datos.decode("utf-8", "replace"))]
    salida = [("bytes", "bytes", datos.decode("latin-1"))]
    if ext == ".pdf":
        for herramienta, desc, args in (("pdftotext", "texto del PDF", ["-q", "-enc", "UTF-8", str(ruta), "-"]),
                                        ("pdfinfo", "metadatos del PDF", ["-meta", str(ruta)])):
            if shutil.which(herramienta):
                r = subprocess.run([herramienta, *args], capture_output=True)
                salida.append(("texto", desc, r.stdout.decode("utf-8", "replace")))
            elif herramienta not in avisados:
                avisados.add(herramienta)
                informe.aviso(f"sin {herramienta}: no se revisó el {desc}")
    return salida


def escanear_filtraciones(vista: list[Path], patrones: list[Patron], informe: Informe,
                          etiqueta: str) -> None:
    titulo(f"Filtraciones ({etiqueta})")
    archivos = archivos_vista(vista)
    hallazgos, avisados = 0, set()
    for rel, ruta in sorted(archivos.items()):
        aplicables = [p for p in patrones if p.aplica(rel)]
        if not aplicables:
            continue
        for ambito, desc, texto in textos_de(ruta, informe, avisados):
            for p in aplicables:
                if p.ambito == "texto" and ambito != "texto":
                    continue
                mt = p.regex.search(texto)
                if mt:
                    hallazgos += 1
                    frag = texto[max(0, mt.start() - 40): mt.end() + 40].replace("\n", " ")
                    informe.error(f"{rel} ({desc}): patrón '{p.id}' → «{frag.strip()}»")
    print(f"  {len(archivos)} archivos revisados con {len(patrones)} patrones; {hallazgos} hallazgos")


def archivos_vista(vista: list[Path]) -> dict[str, Path]:
    """Une varias raíces (la primera tiene prioridad) en un solo árbol virtual."""
    archivos: dict[str, Path] = {}
    for raiz in reversed(vista):
        for f in archivos_bajo(raiz):
            archivos[posix(f, raiz)] = f
    return archivos


class Enlaces(HTMLParser):
    ATRIBUTOS = {"href", "src", "data-src", "data-background-image", "data-background-video",
                 "data-background-iframe", "poster", "data"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.encontrados: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if v is None:
                continue
            if k in self.ATRIBUTOS:
                self.encontrados.append((f"<{tag} {k}>", v))
            elif k == "srcset":
                for parte in v.split(","):
                    if parte.strip():
                        self.encontrados.append((f"<{tag} srcset>", parte.strip().split()[0]))


class Secciones(HTMLParser):
    """Detecta <section> anidados dentro de una diapositiva (Reveal.js los toma por pilas)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pila: list[bool] = []
        self.anidadas: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "section":
            return
        d = dict(attrs)
        es_diapositiva = "slide" in (d.get("class") or "").split()
        if any(self.pila):
            self.anidadas.append(d.get("id") or "(sin id)")
        self.pila.append(es_diapositiva)

    def handle_endtag(self, tag):
        if tag == "section" and self.pila:
            self.pila.pop()


def verificar_estructura(vista: list[Path], m: dict, informe: Informe, etiqueta: str) -> None:
    titulo(f"Estructura de las presentaciones ({etiqueta})")
    archivos = archivos_vista(vista)
    destinos = {e["destino"] for e in m["entradas"] if e["tipo"] == "revealjs" and publicada(e)}
    revisadas = 0
    for rel in sorted(destinos & set(archivos)):
        revisadas += 1
        p = Secciones()
        p.feed(archivos[rel].read_text(encoding="utf-8", errors="replace"))
        for ident in p.anidadas:
            informe.error(f"{rel}: <section id=\"{ident}\"> anidado dentro de una diapositiva")
    print(f"  {revisadas} presentaciones revisadas")


RX_CSS_URL = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)|@import\s+(['"])([^'"]+)\3""")
RX_MATHJAX = re.compile(r"""mathjax:\s*['"]([^'"]+)['"]""")


def prefijos_propios(m: dict) -> list[str]:
    """URL absolutas que apuntan a archivos de docs/ (el sitio, su vista en GitHub y en Colab)."""
    s = m.get("sitio", {})
    pref = []
    if s.get("url"):
        pref.append(s["url"].rstrip("/") + "/")
    if s.get("repositorio"):
        r, rama = s["repositorio"], s.get("rama", "main")
        pref += [f"https://github.com/{r}/blob/{rama}/docs/",
                 f"https://colab.research.google.com/github/{r}/blob/{rama}/docs/"]
    return pref


def verificar_enlaces(vista: list[Path], informe: Informe, etiqueta: str, propios: list[str] = ()) -> None:
    titulo(f"Enlaces y activos ({etiqueta})")
    archivos = archivos_vista(vista)
    revisados = externos = rotos = absolutos_propios = 0

    def existe(rel: str) -> bool:
        # Un enlace a una carpeta es válido si la carpeta tiene index.html.
        return rel in archivos or (rel.rstrip("/") + "/index.html") in archivos

    def comprobar(origen_rel: str, donde: str, url: str) -> None:
        nonlocal revisados, externos, rotos, absolutos_propios
        url = url.strip()
        if not url or url.startswith("#"):
            return
        for pref in propios:
            if url.startswith(pref):
                absolutos_propios += 1
                rel = unquote(urlsplit(url[len(pref):]).path).lstrip("/") or "index.html"
                if not existe(rel):
                    rotos += 1
                    informe.error(f"{origen_rel}: {donde} = '{url}' apunta a '{rel}', que no existe en docs/")
                return
        partes = urlsplit(url)
        if partes.scheme or url.startswith("//"):
            externos += 1
            return
        revisados += 1
        ruta = unquote(partes.path)
        if not ruta:
            return
        if ruta.startswith("/"):
            rotos += 1
            informe.error(f"{origen_rel}: {donde} = '{url}' es absoluta desde la raíz (se rompe bajo la subruta del sitio)")
            return
        base = PurePosixPath(origen_rel).parent
        destino = os.path.normpath((base / ruta).as_posix())
        if destino.startswith("..") or destino == "..":
            rotos += 1
            informe.error(f"{origen_rel}: {donde} = '{url}' sale de docs/")
            return
        destino = PurePosixPath(destino).as_posix()
        if not existe(destino):
            rotos += 1
            informe.error(f"{origen_rel}: {donde} = '{url}' no existe en docs/")

    for rel, ruta in sorted(archivos.items()):
        if rel.endswith((".html", ".htm")):
            texto = ruta.read_text(encoding="utf-8", errors="replace")
            p = Enlaces()
            p.feed(texto)
            for donde, url in p.encontrados:
                comprobar(rel, donde, url)
            for mt in RX_MATHJAX.finditer(texto):
                comprobar(rel, "configuración de MathJax", mt.group(1))
        elif rel.endswith(".css"):
            texto = ruta.read_text(encoding="utf-8", errors="replace")
            for mt in RX_CSS_URL.finditer(texto):
                url = mt.group(2) or mt.group(4)
                if not url.startswith("data:"):
                    comprobar(rel, "url() de CSS", url)
    print(f"  {revisados} enlaces relativos y {absolutos_propios} absolutos al propio sitio revisados, "
          f"{externos} externos (no se revisan), {rotos} rotos")


# ---------------------------------------------------------------------------
# Comparación y escritura en docs/
# ---------------------------------------------------------------------------

def comparar_y_escribir(staging: Path, dry: bool, prune: bool, parcial: bool, informe: Informe) -> None:
    titulo("Cambios en docs/" + (" (simulación)" if dry else ""))
    preparados = {posix(f, staging): f for f in archivos_bajo(staging)}
    if (staging / ".nojekyll").exists():
        preparados[".nojekyll"] = staging / ".nojekyll"
    for rel, f in sorted(preparados.items()):
        d = dentro_de(DOCS, PurePosixPath(rel), "salida")
        if not d.exists():
            informe.nuevos.append(rel)
        elif sha256(d) != sha256(f):
            informe.actualizados.append(rel)
        else:
            informe.sin_cambios.append(rel)
            continue
        if not dry:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, d)
    if parcial:
        print("  con --solo no se buscan huérfanos")
        return
    existentes = {posix(f, DOCS) for f in archivos_bajo(DOCS)}
    if (DOCS / ".nojekyll").exists():
        existentes.add(".nojekyll")
    informe.huerfanos = sorted(existentes - set(preparados))
    if prune and informe.huerfanos:
        for rel in informe.huerfanos:
            if not dry:
                dentro_de(DOCS, PurePosixPath(rel), "huérfano").unlink()
            informe.eliminados.append(rel)
        if not dry:
            for carpeta in sorted((p for p in DOCS.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
                if not any(carpeta.iterdir()):
                    carpeta.rmdir()


def resumen(informe: Informe, dry: bool, detallado: bool) -> None:
    titulo("Resumen de auditoría" + (" (simulación: docs/ no se modificó)" if dry else ""))

    def lista(nombre: str, elementos: list[str], completa: bool = True) -> None:
        print(f"\n{nombre}: {len(elementos)}")
        if completa:
            for x in elementos:
                print(f"  - {x}")
        else:
            grupos: dict[str, int] = {}
            for x in elementos:
                k = x.split("/")[0] if "/" in x else "(raíz)"
                grupos[k] = grupos.get(k, 0) + 1
            for k, n in sorted(grupos.items()):
                print(f"  - {k}/: {n}")

    lista("Nuevos", informe.nuevos)
    lista("Actualizados", informe.actualizados)
    lista("Sin cambios", informe.sin_cambios, completa=detallado)
    lista("Huérfanos en docs/ (no están en el manifiesto)", informe.huerfanos)
    if informe.eliminados:
        lista("Eliminados con --prune" + (" (simulación)" if dry else ""), informe.eliminados)
    lista("Advertencias", informe.advertencias)
    lista("Errores", informe.errores)


# ---------------------------------------------------------------------------
# Programa principal
# ---------------------------------------------------------------------------

def leer_config_local() -> dict:
    if not CONFIG_LOCAL.exists():
        return {}
    try:
        return json.loads(CONFIG_LOCAL.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ErrorConfig(f"{CONFIG_LOCAL.name} no es JSON válido: {e}")


def patrones_dinamicos(src: Path, local: dict) -> list[Patron]:
    """Patrones que dependen de la máquina y del origen; no se guardan en el repositorio."""
    pats = []
    for n in nombres_privados(src):
        pats.append(Patron({"id": "nombre-del-repositorio-fuente",
                            "regex": r"(?<![\w-])" + re.escape(n) + r"(?![\w-])"}, "origen"))
    for ruta in {str(src), str(src.resolve()), str(Path.home())}:
        if len(ruta) > 3:
            pats.append(Patron({"id": "ruta-local", "regex": re.escape(ruta)}, "origen"))
    for p in local.get("patrones_extra", []):
        pats.append(Patron(p, CONFIG_LOCAL.name))
    return pats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Sincroniza los recursos públicos del curso hacia docs/ (lista blanca de scripts/manifest.json).")
    ap.add_argument("--source", help="ruta al repositorio fuente (si no, se lee de sync.local.json)")
    ap.add_argument("--dry-run", action="store_true", help="construye en un temporal y reporta, sin modificar docs/")
    ap.add_argument("--prune", action="store_true", help="elimina de docs/ los archivos que no estén en el manifiesto")
    ap.add_argument("--solo", help="ids separados por comas: construye solo esas entradas")
    ap.add_argument("--solo-verificar", action="store_true",
                    help="no construye: solo verifica el origen y lo que ya hay en docs/")
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1),
                    help="presentaciones que se generan en paralelo (por omisión, hasta 4)")
    ap.add_argument("--detallado", action="store_true", help="lista también los archivos sin cambios")
    ap.add_argument("--preparado", metavar="CARPETA",
                    help="conserva en CARPETA (vacía o inexistente) lo construido, para revisarlo; útil con --dry-run")
    args = ap.parse_args(argv)
    informe = Informe()

    try:
        local = leer_config_local()
        fuente = args.source or local.get("source")
        if not fuente:
            raise ErrorConfig("indica el repositorio fuente con --source o en sync.local.json")
        src = Path(fuente).expanduser().resolve()
        if not src.is_dir():
            raise ErrorConfig("el repositorio fuente no existe o no es una carpeta")
        if src == RAIZ or RAIZ in src.parents or src in RAIZ.parents:
            raise ErrorConfig("el repositorio fuente no puede contener ni estar dentro de este repositorio")
        m = cargar_manifiesto(MANIFIESTO)
        solo = None
        if args.solo:
            solo = {s.strip() for s in args.solo.split(",") if s.strip()}
            desconocidos = solo - {e["id"] for e in m["entradas"]}
            if desconocidos:
                raise ErrorConfig(f"ids desconocidos en --solo: {', '.join(sorted(desconocidos))}")
        patrones = m["_patrones"] + patrones_dinamicos(src, local)
        preparado = None
        if args.preparado:
            preparado = Path(args.preparado).expanduser().resolve()
            if preparado.exists() and any(preparado.iterdir()):
                raise ErrorConfig("la carpeta de --preparado debe estar vacía o no existir")
            if src == preparado or src in preparado.parents or DOCS.resolve() in [preparado, *preparado.parents]:
                raise ErrorConfig("la carpeta de --preparado no puede estar dentro del origen ni de docs/")
    except ErrorConfig as e:
        print(f"ERROR de configuración: {e}", file=sys.stderr)
        return 2

    print(f"Origen (solo lectura): {'repositorio git' if es_repo_git(src) else 'carpeta'}")
    print(f"Destino: {DOCS.relative_to(RAIZ)}/")
    antes = estado_fuente(src)

    herramientas(m, informe, construir=not args.solo_verificar)
    verificar_existencia(src, m, informe)
    if informe.errores:
        resumen(informe, True, args.detallado)
        return 1

    if args.solo_verificar:
        escanear_filtraciones([DOCS], patrones, informe, "docs/")
        verificar_enlaces([DOCS], informe, "docs/", prefijos_propios(m))
        verificar_estructura([DOCS], m, informe, "docs/")
    else:
        with tempfile.TemporaryDirectory(prefix="dtj-sync-") as t:
            tmp = Path(t)
            staging = preparado or (tmp / "docs")
            staging.mkdir(parents=True, exist_ok=True)
            try:
                construir(src, m, staging, tmp, solo, max(1, args.jobs), informe)
            except (ErrorConstruccion, ErrorConfig, OSError) as e:
                informe.error(str(e))

            difs = diferencias_estado(antes, estado_fuente(src))
            if difs:
                for d in difs[:20]:
                    informe.error(f"ALERTA de solo lectura: {d}")
                print("\nALERTA: el repositorio fuente cambió durante la construcción; no se tocó docs/.",
                      file=sys.stderr)
                resumen(informe, True, args.detallado)
                return 3

            vista = [staging] + ([DOCS] if solo else [])
            escanear_filtraciones([staging], patrones, informe, "preparado")
            verificar_enlaces(vista, informe, "preparado", prefijos_propios(m))
            verificar_estructura(vista, m, informe, "preparado")
            if informe.errores:
                print("\nHay errores: no se modificó docs/.", file=sys.stderr)
                resumen(informe, True, args.detallado)
                return 1
            DOCS.mkdir(exist_ok=True)
            comparar_y_escribir(staging, args.dry_run, args.prune, solo is not None, informe)

        if not args.dry_run:
            escanear_filtraciones([DOCS], patrones, informe, "docs/ final")
            verificar_enlaces([DOCS], informe, "docs/ final", prefijos_propios(m))
            verificar_estructura([DOCS], m, informe, "docs/ final")

    difs = diferencias_estado(antes, estado_fuente(src))
    if difs:
        for d in difs[:20]:
            informe.error(f"ALERTA de solo lectura: {d}")
        resumen(informe, args.dry_run, args.detallado)
        print("\nALERTA: el repositorio fuente cambió durante la ejecución.", file=sys.stderr)
        return 3
    print("\nOrigen intacto: el estado de git y de los archivos es el mismo que al inicio.")
    resumen(informe, args.dry_run or args.solo_verificar, args.detallado)
    return 1 if informe.errores else 0


if __name__ == "__main__":
    sys.exit(main())
