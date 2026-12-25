# 🛒 Supermarket Price Tracker

> Histórico y comparación de precios **por kilo, litro o unidad** de productos básicos en
> **Mercadona**, **Lidl** y **Aldi** (España), con Python y SQLite.

> ✅ **Estado:** MVP funcional: captura diaria (Mercadona por API, Aldi por HTML, Lidl y el resto
> por CSV manual), histórico en SQLite e informes comparativos en la terminal.

## ¿Qué hace?

Cada día recoge el precio de una cesta básica, lo convierte a un precio de referencia comparable
(€/kg, €/L o €/ud) y lo guarda en una base de datos SQLite con su histórico. Con consultas SQL se puede ver:

- qué cadena es más barata para cada producto,
- cómo evoluciona cada precio con el tiempo,
- cuándo hay subidas o bajadas relevantes,
- cuánto cuesta la cesta completa en cada supermercado.

### Productos iniciales

| Producto | Unidad de referencia |
|---|---|
| Queso cottage | €/kg |
| Copos de avena | €/kg |
| Leche semidesnatada | €/L |
| Pechuga de pollo | €/kg |
| Huevos | €/ud |

Se prioriza la **marca blanca** de cada cadena (Hacendado, Milbona, Milsani…) o, si no existe,
la alternativa equivalente más barata.

## Arquitectura

El proyecto sigue un flujo **ETL por etapas** con **adaptadores desacoplados**: cada supermercado tiene su
propio adaptador con la misma interfaz, así que cambiar de fuente (API, HTML o CSV manual) no afecta
al resto del sistema.

```
config/products.yaml
        │
        ▼
[1] EXTRACCIÓN     adaptadores/*  ──►  data/raw/AAAA-MM-DD/<cadena>/       (respuesta cruda)
        │
        ▼
[2] NORMALIZACIÓN  normalize.py   ──►  precio por kg / L / ud validado
        │
        ▼
[3] CARGA          storage.py     ──►  SQLite (upsert idempotente)
        │
        ▼
[4] ANÁLISIS       sql/queries/   ──►  informes y comparativas
```

### Fuentes de datos

| Cadena | Fuente | Notas |
|---|---|---|
| Mercadona | API JSON interna de su tienda online | Se usa un almacén de referencia (ver *Aviso*). |
| Aldi | JSON incrustado en las fichas públicas de producto | Los productos que no están en el catálogo online se registran a mano (CSV). |
| Lidl | CSV manual | Su web muestra los productos de alimentación sin precio ("solo en tienda"). |

### Capturas manuales (CSV)

Los precios que no se pueden obtener online (Lidl y algunos productos de Aldi) se apuntan en
`data/manual/precios.csv`. Copia `data/manual/plantilla_precios.csv`, que explica cada columna,
y añade una fila por producto, supermercado y día. Usa `;` como separador y coma decimal, como
el Excel en español:

```csv
fecha;supermercado;producto;sku_externo;nombre_original;marca;formato;precio;precio_ref;en_oferta;url
2026-11-20;lidl;huevos;;Huevos frescos L;;12 ud;2,39;;no;
```

## Estructura del repositorio

```
├── config/            # catálogo de productos y mapeo a referencias de cada cadena
├── sql/               # esquema, datos iniciales, vistas y consultas de análisis
├── src/price_tracker/ # código de la aplicación
│   └── adapters/      # un adaptador por fuente de datos
├── tests/             # tests sin red, con respuestas reales guardadas (fixtures)
├── notebooks/         # análisis exploratorio (opcional)
└── data/
    ├── raw/           # respuestas crudas por fecha (no se versiona)
    └── manual/        # capturas manuales en CSV (sí se versiona)
```

## Instalación

Requiere Python 3.11 o superior.

```bash
git clone <url-del-repo>
cd supermarket-price-tracker
python -m venv .venv
source .venv/bin/activate        # En Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env
```

## Uso

```bash
price-tracker init-db                    # crea data/prices.db con el esquema y los datos maestros
price-tracker run                        # captura los precios del día (Mercadona, Aldi y CSV manual)
price-tracker run --fuentes manual       # solo importa data/manual/precios.csv, sin red
price-tracker run --fuentes mercadona -v # una sola cadena, mostrando los logs
```

`run` termina con un resumen de lo guardado por supermercado, los fallos (producto por
producto) y los avisos, y lo deja registrado en la tabla `ejecuciones`. Un producto que falla
no impide guardar los demás, y repetirlo el mismo día no duplica filas. Devuelve 0 si la
ejecución acaba `ok` o `parcial`, y 1 si acaba en `error`.

```bash
price-tracker report                                # todas las comparativas, como tablas
price-tracker report --consulta cesta               # solo una (ultimos, mas-barato, cesta, evolucion)
price-tracker report --consulta evolucion --formato csv > evolucion.csv   # para Excel
```

`report` abre la base de datos en solo lectura y ejecuta las consultas de `sql/queries/`, que
también se pueden lanzar a mano con `sqlite3`:

| Consulta | Qué responde |
|---|---|
| `ultimos_precios.sql` | Último precio de cada referencia, de la más barata a la más cara. |
| `mas_barato_por_producto.sql` | Qué cadena es más barata en cada producto y cuánto se ahorra frente a la más cara. |
| `cesta_por_cadena.sql` | Coste de la cesta (1 kg / 1 l de cada producto y una docena de huevos). Indica cuántos productos tiene cada cadena y da un total solo con los productos comunes, que es el comparable. |
| `evolucion_precios.sql` | Variación desde la primera captura y respecto a la anterior (con `LAG`), y cambios de envase (reduflación). |

## Ejemplo de salida

Salida real de `price-tracker report --consulta mas-barato --consulta cesta`, con los precios
capturados el **2026-12-25**: Mercadona por su API, Aldi por su web y Lidl, más la pechuga de
Aldi, apuntados a mano en `data/manual/precios.csv`.

```text
Cadena más barata por producto
==============================
producto             unidad  cadenas  mas barato  eur unidad min  mas caro   eur unidad max  ahorro eur unidad  ahorro pct
-------------------  ------  -------  ----------  --------------  ---------  --------------  -----------------  ----------
Copos de avena       kg            3  Lidl                 1,450  Mercadona           4,000              2,550     +63,8 %
Huevos               ud            2  Lidl                 0,198  Mercadona           0,254              0,056     +22,0 %
Leche semidesnatada  l             3  Aldi                 0,830  Lidl                1,090              0,260     +23,9 %
Pechuga de pollo     kg            3  Lidl                 6,090  Mercadona           8,200              2,110     +25,7 %
Queso cottage        kg            2  Lidl                 6,250  Mercadona           6,750              0,500      +7,4 %


Cesta básica por cadena
=======================
supermercado  productos  total eur  productos comunes  total comun eur  faltan
------------  ---------  ---------  -----------------  ---------------  ---------------------
Lidl          5/5            17,26                  3             8,63
Aldi          3/5             8,79                  3             8,79  Huevos, Queso cottage
Mercadona     5/5            22,83                  3            13,03
```

Cómo leerla:

- **La cesta solo es comparable en `total comun eur`**: de Aldi faltan los huevos y el queso
  cottage (no están en su web ni se apuntaron a mano), así que su total (3/5 productos) no se
  puede comparar con el de las otras. Con los 3
  productos que tienen todas, Lidl es la más barata (8,63 €) y Mercadona la más cara (13,03 €).
- **La avena de Mercadona es sin gluten**: es la única avena en copos de su marca blanca
  (Hacendado), y eso explica buena parte del 63,8 % de diferencia.
- Es un solo día de datos: la consulta `evolucion` empezará a mostrar subidas y bajadas
  conforme se acumulen ejecuciones.

`data/prices.db` no se versiona (está en `.gitignore`), pero `data/manual/precios.csv` sí: con
`price-tracker run --fuentes manual` se reconstruyen los precios apuntados a mano. El resto de
consultas (`ultimos`, `evolucion`) están en [`sql/queries/`](sql/queries/).

## Decisiones de diseño

- **Precios en enteros** para evitar errores de redondeo de coma flotante: el precio del envase
  en céntimos y el precio por kg / L / ud en milésimas de euro, para no perder precisión en
  productos por unidad como los huevos.
- **Formato del envase en cada captura**, para detectar la reduflación (mismo precio, menos producto).
- **Fechas en ISO 8601** (`AAAA-MM-DD`), compatibles con las funciones de fecha de SQLite.
- **Cargas idempotentes**: como mucho un precio por producto y día; volver a ejecutar no duplica datos.
- **Capa cruda**: se guarda siempre la respuesta original para poder volver a normalizarla sin repetir peticiones.

## Aviso sobre el uso de datos

Proyecto **educativo y sin ánimo de lucro**. Para reducir al mínimo la carga sobre las webs consultadas:

- se hace como mucho una ejecución al día y unas pocas peticiones, con pausas entre ellas;
- no se inicia sesión ni se evita ningún mecanismo de protección;
- se guardan en caché las respuestas.

**Mercadona:** su `robots.txt` no permite acceder a `/api`, que es la ruta de donde salen los precios de su
tienda online. Este proyecto la usa con muy poco volumen y solo para aprender. Además, el código postal de
referencia (29130, Málaga) queda fuera de su zona de venta online, así que los precios son los del almacén
de Sevilla (`svq1`) y **pueden diferir de los de una tienda física concreta**.

Los precios mostrados son orientativos. Las marcas citadas pertenecen a sus respectivos propietarios.

## Licencia

[MIT](LICENSE)
