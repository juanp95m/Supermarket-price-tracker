# 🛒 Supermarket Price Tracker

> Histórico y comparación de precios **por kilo, litro o unidad** de productos básicos en
> **Mercadona**, **Lidl** y **Aldi** (España), con Python y SQLite.

> 🚧 **Estado:** en construcción. Ya están hechos el análisis de fuentes y la estructura del repositorio.
> Faltan el esquema SQL, los adaptadores y el análisis.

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

*(Pendiente: el comando `report` con las consultas de análisis.)*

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
