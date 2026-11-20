-- =============================================================================
-- Esquema de la base de datos SQLite del rastreador de precios.
--
-- Requiere SQLite >= 3.37 (tablas STRICT) y >= 3.35 (RETURNING).
-- Es idempotente: se puede ejecutar varias veces sin error (IF NOT EXISTS).
--
-- Modelo:
--   supermercados ─┐
--                  ├─< productos_tienda >─< historico_precios >── ejecuciones
--   productos ─────┘
--
--   · productos          → producto canónico, independiente de la cadena.
--   · productos_tienda   → la referencia concreta que vende cada cadena (SKU, formato).
--   · historico_precios  → un precio por referencia y día.
--   · ejecuciones        → registro de cada ejecución del pipeline (trazabilidad).
-- =============================================================================

PRAGMA foreign_keys = ON;

-- -----------------------------------------------------------------------------
-- Cadenas de supermercados.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS supermercados (
    id        INTEGER PRIMARY KEY,
    codigo    TEXT    NOT NULL UNIQUE CHECK (codigo = lower(codigo)),  -- 'mercadona', 'lidl', 'aldi'
    nombre    TEXT    NOT NULL,
    url_base  TEXT
) STRICT;

-- -----------------------------------------------------------------------------
-- Producto canónico: lo que queremos comparar entre cadenas.
-- La unidad de referencia fija cómo se compara: €/kg, €/l o €/ud.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS productos (
    id                 INTEGER PRIMARY KEY,
    slug               TEXT    NOT NULL UNIQUE,                -- 'leche-semidesnatada'
    nombre             TEXT    NOT NULL,
    categoria          TEXT    NOT NULL,
    unidad_referencia  TEXT    NOT NULL CHECK (unidad_referencia IN ('kg', 'l', 'ud'))
) STRICT;

-- -----------------------------------------------------------------------------
-- Referencia concreta de un producto en una cadena (p. ej. "Leche semidesnatada
-- Hacendado pack 6"). `cantidad` + `unidad` describen el envase completo:
-- pack 6 x 1 L → cantidad = 6, unidad = 'l'; docena de huevos → 12, 'ud'.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS productos_tienda (
    id               INTEGER PRIMARY KEY,
    producto_id      INTEGER NOT NULL REFERENCES productos(id),
    supermercado_id  INTEGER NOT NULL REFERENCES supermercados(id),
    sku_externo      TEXT    NOT NULL,                         -- id del producto en la web de la cadena
    nombre_original  TEXT    NOT NULL,
    marca            TEXT,
    cantidad         REAL    NOT NULL CHECK (cantidad > 0),
    unidad           TEXT    NOT NULL CHECK (unidad IN ('kg', 'l', 'ud')),
    url              TEXT,
    activo           INTEGER NOT NULL DEFAULT 1 CHECK (activo IN (0, 1)),
    UNIQUE (supermercado_id, sku_externo)                      -- clave natural → permite UPSERT
) STRICT;

CREATE INDEX IF NOT EXISTS idx_productos_tienda_producto
    ON productos_tienda (producto_id);

-- Regla que un CHECK no puede expresar (afecta a dos tablas): la unidad del envase
-- debe coincidir con la unidad de referencia del producto canónico. Si no, los
-- precios de referencia no serían comparables (€/kg frente a €/ud).
CREATE TRIGGER IF NOT EXISTS trg_productos_tienda_unidad_ins
BEFORE INSERT ON productos_tienda
WHEN NEW.unidad <> (SELECT unidad_referencia FROM productos WHERE id = NEW.producto_id)
BEGIN
    SELECT RAISE(ABORT, 'La unidad no coincide con la unidad de referencia del producto');
END;

CREATE TRIGGER IF NOT EXISTS trg_productos_tienda_unidad_upd
BEFORE UPDATE OF unidad, producto_id ON productos_tienda
WHEN NEW.unidad <> (SELECT unidad_referencia FROM productos WHERE id = NEW.producto_id)
BEGIN
    SELECT RAISE(ABORT, 'La unidad no coincide con la unidad de referencia del producto');
END;

-- -----------------------------------------------------------------------------
-- Registro de ejecuciones del pipeline (cuándo se capturó cada precio y cómo acabó).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ejecuciones (
    id             INTEGER PRIMARY KEY,
    iniciada_en    TEXT    NOT NULL,                           -- ISO 8601 en UTC
    finalizada_en  TEXT,
    estado         TEXT    NOT NULL DEFAULT 'en_curso'
                   CHECK (estado IN ('en_curso', 'ok', 'parcial', 'error')),
    detalle        TEXT
) STRICT;

-- -----------------------------------------------------------------------------
-- Histórico de precios: como mucho una fila por referencia y día. Si el mismo día se
-- captura dos veces, la última captura sustituye a la anterior (UPSERT en storage.py).
--
-- Importes enteros para evitar errores de coma flotante:
--   · precio_centimos       → precio del envase, en céntimos (como en la etiqueta).
--   · precio_ref_milesimas  → precio por kg / l / ud, en milésimas de euro. Los céntimos se
--     quedan cortos en productos por unidad: una docena de huevos a 2,39 € sale a 19,92 cts/ud
--     y otra a 2,45 € a 20,42 cts/ud; redondeadas a céntimos, las dos serían 20 cts y no se
--     podrían distinguir. Se guarda (en vez de calcularse con precio / cantidad) porque en
--     productos de peso variable, como la pechuga "aprox. 500 g", el precio de referencia
--     que vale es el que da la cadena.
--
-- `cantidad` repite el formato del envase en el momento de la captura. productos_tienda
-- solo guarda el formato actual; aquí queda el de cada día, así que si un fabricante
-- reduce el envase (reduflación) se ve en el histórico.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS historico_precios (
    id                    INTEGER PRIMARY KEY,
    producto_tienda_id    INTEGER NOT NULL REFERENCES productos_tienda(id),
    ejecucion_id          INTEGER REFERENCES ejecuciones(id),
    -- 'AAAA-MM-DD' válida. Se usa IS y no =: date('18/11/2026') devuelve NULL, y un CHECK
    -- cuyo resultado es NULL se da por bueno. Con IS, la comparación con NULL es falsa.
    fecha                 TEXT    NOT NULL CHECK (fecha IS date(fecha)),
    cantidad              REAL    NOT NULL CHECK (cantidad > 0),               -- formato ese día
    precio_centimos       INTEGER NOT NULL CHECK (precio_centimos > 0),        -- precio del envase
    precio_ref_milesimas  INTEGER NOT NULL CHECK (precio_ref_milesimas > 0),   -- por kg / l / ud
    en_oferta             INTEGER NOT NULL DEFAULT 0 CHECK (en_oferta IN (0, 1)),
    fuente                TEXT    NOT NULL CHECK (fuente IN ('api', 'html', 'manual')),
    UNIQUE (producto_tienda_id, fecha)                         -- idempotencia: re-ejecutar no duplica
) STRICT;

-- El UNIQUE anterior ya crea un índice (producto_tienda_id, fecha) para consultar
-- el histórico de una referencia. Este otro acelera los filtros por fecha.
CREATE INDEX IF NOT EXISTS idx_historico_precios_fecha
    ON historico_precios (fecha);
