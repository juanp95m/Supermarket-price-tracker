-- =============================================================================
-- Datos maestros iniciales: supermercados y productos canónicos.
--
-- Idempotente gracias a UPSERT (INSERT ... ON CONFLICT DO UPDATE): ejecutarlo de
-- nuevo actualiza los nombres o las URL sin duplicar filas ni cambiar los id.
-- =============================================================================

INSERT INTO supermercados (codigo, nombre, url_base) VALUES
    ('mercadona', 'Mercadona', 'https://tienda.mercadona.es'),
    ('lidl',      'Lidl',      'https://www.lidl.es'),
    ('aldi',      'Aldi',      'https://www.aldi.es')
ON CONFLICT (codigo) DO UPDATE SET
    nombre   = excluded.nombre,
    url_base = excluded.url_base;

INSERT INTO productos (slug, nombre, categoria, unidad_referencia) VALUES
    ('queso-cottage',       'Queso cottage',       'lácteos',  'kg'),
    ('copos-avena',         'Copos de avena',      'cereales', 'kg'),
    ('leche-semidesnatada', 'Leche semidesnatada', 'lácteos',  'l'),
    ('pechuga-pollo',       'Pechuga de pollo',    'carne',    'kg'),
    ('huevos',              'Huevos',              'huevos',   'ud')
ON CONFLICT (slug) DO UPDATE SET
    nombre            = excluded.nombre,
    categoria         = excluded.categoria,
    unidad_referencia = excluded.unidad_referencia;
