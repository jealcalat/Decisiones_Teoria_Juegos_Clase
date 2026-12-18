--[[
latex_a_html.lua: filtro de Quarto/Pandoc para generar las diapositivas en
Reveal.js a partir de fuentes escritas para beamer.

  * Diagramas, matrices de pagos, árboles, gráficas, tablas y figuras se
    compilan con el mismo preámbulo de beamer y se insertan como SVG, con la
    misma escala relativa que tienen en la diapositiva beamer.
  * \nota{...}, \fuente{...} y el recuadro resultado se convierten en bloques
    HTML con clase (el tema tema.scss les da estilo).
  * Cualquier otro bloque de LaTeX se intenta leer como LaTeX; si no se puede,
    se avisa con una línea "DTJ-ADVERTENCIA" que recoge sync_recursos.py.

Variables de entorno (las fija scripts/sync_recursos.py):
  DTJ_DIR_QMD        carpeta del .qmd; las rutas relativas del preámbulo parten de ahí
  DTJ_PREAMBULO      preámbulo de beamer, relativo a DTJ_DIR_QMD
  DTJ_PLANTILLA_SVG  ruta absoluta de plantilla_svg.tex
  DTJ_CACHE_SVG      carpeta absoluta de caché de SVG
  DTJ_DIR_FIGURAS    carpeta, relativa a DTJ_DIR_QMD, donde se escriben los SVG
  DTJ_PREFIJO_FIG    prefijo con que el HTML refiere esos SVG
]]

local VERSION = 'svg-v1'
local PX_POR_PT = 1280 / 453.5433   -- 1280 px de Reveal.js = 160 mm de beamer 16:9

local function env(nombre)
  local v = os.getenv(nombre)
  if v == nil or v == '' then
    error('DTJ-ERROR: falta la variable de entorno ' .. nombre)
  end
  return v
end

local DIR_QMD, PREAMBULO, PLANTILLA, CACHE, DIR_FIG, PREFIJO

local function leer(ruta, binario)
  local f = io.open(ruta, binario and 'rb' or 'r')
  if not f then return nil end
  local t = f:read('a')
  f:close()
  return t
end

local function escribir(ruta, datos)
  local tmp = ruta .. '.tmp' .. tostring(math.random(1, 1e9))
  local f = assert(io.open(tmp, 'wb'))
  f:write(datos)
  f:close()
  assert(os.rename(tmp, ruta))
end

local function shq(s)
  return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function ejecutar(cmd)
  local ok = os.execute(cmd)
  return ok == true or ok == 0
end

local function salida(cmd)
  local p = assert(io.popen(cmd .. ' 2>&1', 'r'))
  local t = p:read('a')
  p:close()
  return t
end

local function advertir(msg)
  io.stderr:write('DTJ-ADVERTENCIA: ' .. msg .. '\n')
end

local function sha1(s)
  return pandoc.utils.sha1(s)
end

-- ---------------------------------------------------------------------
-- Utilidades de texto
-- ---------------------------------------------------------------------

-- Devuelve el contenido del grupo {...} que abre en la posición i y la
-- posición siguiente al cierre. Respeta llaves escapadas.
local function grupo(s, i)
  if s:sub(i, i) ~= '{' then return nil end
  local nivel, j = 0, i
  while j <= #s do
    local c = s:sub(j, j)
    if c == '\\' then
      j = j + 2
    else
      if c == '{' then nivel = nivel + 1
      elseif c == '}' then
        nivel = nivel - 1
        if nivel == 0 then return s:sub(i + 1, j - 1), j + 1 end
      end
      j = j + 1
    end
  end
  return nil
end

local function recortar(s)
  return (s:gsub('^%s+', ''):gsub('%s+$', ''))
end

local GRAFICOS = {
  {'istgame', 'Árbol del juego'},
  {'\\begin{forest}', 'Árbol de decisión'},
  {'\\begin{game}', 'Matriz de pagos'},
  {'\\begin{axis}', 'Gráfica'},
  {'\\begin{tabular}', 'Tabla'},
  {'\\includegraphics', 'Figura'},
  {'\\begin{tikzpicture}', 'Diagrama'},
}

local function tipo_grafico(s)
  for _, g in ipairs(GRAFICOS) do
    if s:find(g[1], 1, true) then return g[2] end
  end
  return nil
end

local function latex_a_bloques(s)
  local ok, doc = pcall(pandoc.read, s, 'latex')
  if not ok then return nil end
  return doc.blocks
end

-- ---------------------------------------------------------------------
-- Compilación de un bloque a SVG (con caché)
-- ---------------------------------------------------------------------

local TEXTO_PREAMBULO, TEXTO_PLANTILLA

-- Huella de los archivos que incluye el bloque, para recompilar si cambian.
local function huella_imagenes(cuerpo)
  local partes = {}
  local dir_pre = PREAMBULO:match('^(.*)/[^/]*$') or '.'
  local dirs = {dir_pre .. '/', '../figs/', './'}
  for nombre in cuerpo:gmatch('\\includegraphics%s*%b[]%s*(%b{})') do
    partes[#partes + 1] = nombre
  end
  for nombre in cuerpo:gmatch('\\includegraphics%s*(%b{})') do
    partes[#partes + 1] = nombre
  end
  local huella = {}
  for _, n in ipairs(partes) do
    local base = n:sub(2, -2)
    local encontrado = nil
    for _, d in ipairs(dirs) do
      for _, ext in ipairs({'', '.pdf', '.png', '.jpg'}) do
        local datos = leer(DIR_QMD .. '/' .. d .. base .. ext, true)
        if datos and not encontrado then encontrado = sha1(datos) end
      end
    end
    huella[#huella + 1] = base .. '=' .. (encontrado or 'no-encontrado')
  end
  return table.concat(huella, ';')
end

local function envolver(cuerpo, ancho)
  if ancho < 0.999 then
    return string.format(
      '\\begin{columns}[T]\n\\begin{column}{%.4f\\linewidth}\n%s\n\\end{column}\n\\end{columns}',
      ancho, cuerpo)
  end
  return cuerpo
end

local function cajas(texto)
  local lista = {}
  for a, b, c, d in texto:gmatch('%%%%HiResBoundingBox:%s*([%d%.%-]+)%s+([%d%.%-]+)%s+([%d%.%-]+)%s+([%d%.%-]+)') do
    lista[#lista + 1] = {tonumber(a), tonumber(b), tonumber(c), tonumber(d)}
  end
  return lista
end

local function compilar(cuerpo, ancho)
  local doc = envolver(cuerpo, ancho)
  local clave = sha1(table.concat({VERSION, TEXTO_PLANTILLA, TEXTO_PREAMBULO,
    string.format('%.4f', ancho), huella_imagenes(cuerpo), doc}, '\0')):sub(1, 16)
  local marca = CACHE .. '/' .. clave .. '.n'
  local n = tonumber(leer(marca) or '')
  if n then return clave, n end

  local ok, err = pcall(pandoc.system.with_temporary_directory, 'dtj-svg', function(tmp)
    local tex = TEXTO_PLANTILLA
      :gsub('%%%%PREAMBULO%%%%', function() return PREAMBULO end)
      :gsub('%%%%CUERPO%%%%', function() return doc end)
    escribir(tmp .. '/fig.tex', tex)
    local cmd = 'cd ' .. shq(DIR_QMD) .. ' && pdflatex -interaction=nonstopmode -halt-on-error -output-directory='
      .. shq(tmp) .. ' ' .. shq(tmp .. '/fig.tex') .. ' > ' .. shq(tmp .. '/salida.txt') .. ' 2>&1'
    if not ejecutar(cmd) then
      local log = leer(tmp .. '/fig.log') or leer(tmp .. '/salida.txt') or ''
      local errores = {}
      for linea in log:gmatch('[^\n]+') do
        if linea:match('^!') or linea:match('^l%.%d+') then errores[#errores + 1] = linea end
      end
      error('DTJ-ERROR: pdflatex no compiló un bloque: ' .. table.concat(errores, ' | ')
        .. '\n--- bloque ---\n' .. cuerpo:sub(1, 400))
    end
    local lista = cajas(salida('gs -q -dSAFER -dNOPAUSE -dBATCH -sDEVICE=bbox ' .. shq(tmp .. '/fig.pdf')))
    local x0, y0, x1, y1 = math.huge, math.huge, -math.huge, -math.huge
    local paginas = 0
    for _, c in ipairs(lista) do
      paginas = paginas + 1
      if c[3] > c[1] and c[4] > c[2] then
        x0, y0 = math.min(x0, c[1]), math.min(y0, c[2])
        x1, y1 = math.max(x1, c[3]), math.max(y1, c[4])
      end
    end
    if paginas == 0 or x0 == math.huge then
      error('DTJ-ERROR: el bloque compilado no dibuja nada\n' .. cuerpo:sub(1, 400))
    end
    local m = 1.5
    local bbox = string.format('%.3f %.3f %.3f %.3f', x0 - m, y0 - m, x1 + m, y1 + m)
    if not ejecutar('pdfcrop --bbox ' .. shq(bbox) .. ' ' .. shq(tmp .. '/fig.pdf') .. ' '
        .. shq(tmp .. '/recorte.pdf') .. ' > /dev/null 2>&1') then
      error('DTJ-ERROR: pdfcrop falló')
    end
    for k = 1, paginas do
      local svg = string.format('%s/p%d.svg', tmp, k)
      if not ejecutar(string.format('pdftocairo -svg -f %d -l %d %s %s', k, k,
          shq(tmp .. '/recorte.pdf'), shq(svg))) then
        error('DTJ-ERROR: pdftocairo falló')
      end
      escribir(string.format('%s/%s-%d.svg', CACHE, clave, k), assert(leer(svg, true)))
    end
    escribir(marca, tostring(paginas))
  end)
  if not ok then error(err, 0) end
  return clave, tonumber(leer(marca))
end

local function imagen_svg(clave, k, alt, clases)
  local nombre = string.format('%s-%d.svg', clave, k)
  local datos = assert(leer(string.format('%s/%s', CACHE, nombre), true))
  escribir(DIR_QMD .. '/' .. DIR_FIG .. '/' .. nombre, datos)
  local ancho_pt = tonumber(datos:match('<svg[^>]-width="([%d%.]+)pt"') or '')
  local attrs = {}
  if ancho_pt then attrs.width = string.format('%dpx', math.floor(ancho_pt * PX_POR_PT + 0.5)) end
  return pandoc.Image(pandoc.Inlines(alt), PREFIJO .. '/' .. nombre, '', pandoc.Attr('', clases or {}, attrs))
end

-- Un bloque gráfico se convierte en una figura; si tiene capas de beamer
-- (\only<n>, \pause) cada capa es un fragmento de Reveal.js apilado.
local function figura(cuerpo, ancho, alt)
  local clave, n = compilar(cuerpo, ancho)
  local imgs = {}
  for k = 1, n do
    imgs[#imgs + 1] = imagen_svg(clave, k, alt, k > 1 and {'fragment'} or {})
  end
  local clases = n > 1 and {'figura', 'r-stack'} or {'figura'}
  return pandoc.Div({pandoc.Plain(imgs)}, pandoc.Attr('', clases))
end

-- ---------------------------------------------------------------------
-- Conversión de bloques de LaTeX que no son gráficos
-- ---------------------------------------------------------------------

local function macro_bloque(s, nombre, clase)
  local ini = s:find('\\' .. nombre .. '{', 1, true)
  if ini ~= 1 then return nil end
  local arg, fin = grupo(s, #nombre + 2)
  if not arg then return nil end
  local resto = recortar(s:sub(fin))
  local bloques = latex_a_bloques(arg) or {}
  local salida_bloques = {pandoc.Div(bloques, pandoc.Attr('', {clase}))}
  if resto ~= '' then
    advertir('texto después de \\' .. nombre .. '{...}: ' .. resto:sub(1, 80))
    for _, b in ipairs(latex_a_bloques(resto) or {}) do salida_bloques[#salida_bloques + 1] = b end
  end
  return salida_bloques
end

local function recuadro_resultado(s)
  local _, i2 = s:find('\\begin{resultado}', 1, true)
  if not i2 then return nil end
  local j1 = s:find('\\end{resultado}', i2, true)
  if not j1 then return nil end
  local interior = s:sub(i2 + 1, j1 - 1):gsub('^%s*%b[]', '')
  return {pandoc.Div(latex_a_bloques(interior) or {}, pandoc.Attr('', {'resultado'}))}
end

local ESTILOS = {
  {'\\large', 'grande'}, {'\\Large', 'grande'}, {'\\small', 'chico'},
  {'\\footnotesize', 'chico'}, {'\\itshape', 'cursiva'}, {'\\bfseries', 'negrita'},
}

local function texto_centrado(s)
  if not s:find('\\begin{center}', 1, true) then return nil end
  local interior = s:gsub('\\begin{center}', ''):gsub('\\end{center}', '')
  local clases = {'centrado'}
  for _, e in ipairs(ESTILOS) do
    -- La barra invertida no es especial en los patrones de Lua.
    if interior:find(e[1] .. '%f[^%a]') then
      clases[#clases + 1] = e[2]
      interior = interior:gsub(e[1] .. '%f[^%a]', '')
    end
  end
  interior = interior:gsub('\\color(%b{})', function(c)
    clases[#clases + 1] = 'color-' .. c:sub(2, -2)
    return ''
  end)
  return {pandoc.Div(latex_a_bloques(interior) or {}, pandoc.Attr('', clases))}
end

local function convertir_raw(s, ancho)
  s = recortar(s)
  local tipo = tipo_grafico(s)
  if tipo then return {figura(s, ancho, tipo)} end
  local r = macro_bloque(s, 'nota', 'nota')
    or macro_bloque(s, 'fuente', 'fuente')
    or recuadro_resultado(s)
    or texto_centrado(s)
  if r then return r end
  local bloques = latex_a_bloques(s)
  if bloques and #bloques > 0 then
    advertir('bloque LaTeX convertido sin estilo: ' .. s:sub(1, 80):gsub('\n', ' '))
    return {pandoc.Div(bloques, pandoc.Attr('', {'latex-convertido'}))}
  end
  advertir('bloque LaTeX omitido: ' .. s:sub(1, 80):gsub('\n', ' '))
  return {}
end

-- ---------------------------------------------------------------------
-- Recorrido del documento, llevando el ancho relativo de la columna
-- ---------------------------------------------------------------------

local function es_latex(formato)
  return formato == 'latex' or formato == 'tex' or formato == 'beamer'
end

local function math_con_grafico(el)
  return el.t == 'Math' and tipo_grafico(el.text) ~= nil
end

local function ancho_columna(div, ancho)
  local w = div.attributes and div.attributes.width
  if w then
    local pct = tonumber(w:match('^([%d%.]+)%%$'))
    if pct then return ancho * pct / 100 end
  end
  return ancho
end

local procesar_bloques

local function es_pausa(b)
  return b.t == 'Para' and pandoc.utils.stringify(b) == '. . .'
end

-- Dentro de un bloque (p. ej. una columna) Pandoc no interpreta '. . .'
-- como pausa: lo que sigue a cada pausa se envuelve en un fragmento.
local function fragmentar(bloques)
  for i, b in ipairs(bloques) do
    if es_pausa(b) then
      local antes, resto = pandoc.List(), pandoc.List()
      for j = 1, i - 1 do antes:insert(bloques[j]) end
      for j = i + 1, #bloques do resto:insert(bloques[j]) end
      if #resto > 0 then
        antes:insert(pandoc.Div(fragmentar(resto), pandoc.Attr('', {'fragment'})))
      end
      return antes
    end
  end
  return bloques
end

-- En beamer, las capas \only<k> de un dibujo y las pausas del texto de la
-- columna vecina avanzan juntas (diapositiva k). Si unas columnas tienen
-- una figura con capas, se numeran los fragmentos para reproducirlo: la
-- capa k y lo que sigue a la pausa k-1 comparten data-fragment-index = k-2.
local function sincronizar_capas(columnas)
  local tiene_capas = false
  pandoc.walk_block(columnas, {Div = function(d)
    if d.classes:includes('r-stack') then tiene_capas = true end
  end})
  if not tiene_capas then return columnas end
  local pausa = 0
  return columnas:walk({
    traverse = 'topdown',
    Div = function(d)
      if d.classes:includes('r-stack') then
        local k = 0
        d = d:walk({Image = function(im)
          k = k + 1
          if k > 1 then im.attributes['fragment-index'] = tostring(k - 2) end
          return im
        end})
        return d, false
      elseif d.classes:includes('fragment') then
        d.attributes['fragment-index'] = tostring(pausa)
        pausa = pausa + 1
        return d
      end
    end,
  })
end

local function procesar_inlines(inlines, ancho)
  local out = pandoc.List()
  for _, el in ipairs(inlines) do
    if math_con_grafico(el) then
      local clave, _ = compilar('\\[' .. el.text .. '\\]', ancho)
      out:insert(imagen_svg(clave, 1, tipo_grafico(el.text)))
    elseif el.t == 'RawInline' and es_latex(el.format) then
      local bloques = latex_a_bloques(el.text)
      if bloques and #bloques == 1 and bloques[1].content then
        out:extend(bloques[1].content)
      else
        advertir('LaTeX en línea omitido: ' .. el.text:sub(1, 60))
      end
    else
      out:insert(el)
    end
  end
  return out
end

procesar_bloques = function(bloques, ancho)
  local out = pandoc.List()
  for _, b in ipairs(bloques) do
    if b.t == 'RawBlock' and es_latex(b.format) then
      out:extend(convertir_raw(b.text, ancho))
    elseif (b.t == 'Para' or b.t == 'Plain') and #b.content == 1 and math_con_grafico(b.content[1]) then
      local m = b.content[1]
      out:insert(figura('\\[' .. m.text .. '\\]', ancho, tipo_grafico(m.text)))
    elseif b.t == 'Para' or b.t == 'Plain' then
      b.content = procesar_inlines(b.content, ancho)
      out:insert(b)
    elseif b.t == 'Div' then
      -- Un bloque (def, alert, example) que empieza con un encabezado se
      -- convertiría en un <section> anidado, y Reveal.js tomaría la
      -- diapositiva por una pila vertical. El título pasa a ser un div.
      if #b.content > 0 and b.content[1].t == 'Header' then
        b.content[1] = pandoc.Div({pandoc.Plain(b.content[1].content)},
          pandoc.Attr('', {'titulo-bloque'}))
      end
      b.content = fragmentar(procesar_bloques(b.content, ancho_columna(b, ancho)))
      if b.classes:includes('columns') then b = sincronizar_capas(b) end
      out:insert(b)
    elseif b.t == 'BlockQuote' then
      b.content = procesar_bloques(b.content, ancho)
      out:insert(b)
    elseif b.t == 'BulletList' or b.t == 'OrderedList' then
      for i, item in ipairs(b.content) do
        b.content[i] = procesar_bloques(item, ancho)
      end
      out:insert(b)
    else
      out:insert(b)
    end
  end
  return out
end

function Pandoc(doc)
  DIR_QMD = env('DTJ_DIR_QMD')
  PREAMBULO = env('DTJ_PREAMBULO')
  PLANTILLA = env('DTJ_PLANTILLA_SVG')
  CACHE = env('DTJ_CACHE_SVG')
  DIR_FIG = env('DTJ_DIR_FIGURAS')
  PREFIJO = env('DTJ_PREFIJO_FIG')
  TEXTO_PLANTILLA = assert(leer(PLANTILLA), 'DTJ-ERROR: no se pudo leer ' .. PLANTILLA)
  TEXTO_PREAMBULO = assert(leer(DIR_QMD .. '/' .. PREAMBULO), 'DTJ-ERROR: no se pudo leer el preámbulo')
  local dir_pre = PREAMBULO:match('^(.*)/[^/]*$') or '.'
  TEXTO_PREAMBULO = TEXTO_PREAMBULO .. (leer(DIR_QMD .. '/' .. dir_pre .. '/sgamex.sty') or '')
  pandoc.system.make_directory(CACHE, true)
  pandoc.system.make_directory(DIR_QMD .. '/' .. DIR_FIG, true)
  doc.blocks = procesar_bloques(doc.blocks, 1.0)
  return doc
end
