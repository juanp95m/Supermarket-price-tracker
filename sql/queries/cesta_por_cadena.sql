-- =============================================================================
-- Coste de la cesta básica en cada supermercado, con el último precio de cada producto.
--
-- Cesta de referencia: 1 kg o 1 l de cada producto que se mide por peso o volumen y una
-- docena de los que se miden por unidad (huevos).
--
-- Para que la comparación sea honesta:
--   · `productos` dice cuántos productos de la cesta tiene registrados cada cadena; el
--     `total_eur` de una cadena con menos productos no es comparable con el de otra.
--   · `total_comun_eur` suma solo los productos que tienen TODAS las cadenas con datos
--     (cuántos son lo dice `productos_comunes`): esa columna sí es comparable.
--   · `faltan` lista los productos sin precio en esa cadena.
-- =============================================================================

WITH ultima_fecha AS (
    SELECT producto_tienda_id, MAX(fecha) AS fecha
    FROM historico_precios
    GROUP BY producto_tienda_id
),
por_cadena AS (
    SELECT
        pt.producto_id,
        pt.supermercado_id,
        h.precio_ref_milesimas,
        ROW_NUMBER() OVER (
            PARTITION BY pt.producto_id, pt.supermercado_id
            ORDER BY h.precio_ref_milesimas
        ) AS n
    FROM ultima_fecha u
    JOIN historico_precios h USING (producto_tienda_id, fecha)
    JOIN productos_tienda pt ON pt.id = h.producto_tienda_id
    WHERE pt.activo = 1
),
lineas AS (
    -- Coste en la cesta de cada producto en cada cadena, en milésimas de euro.
    SELECT
        c.supermercado_id,
        c.producto_id,
        c.precio_ref_milesimas
            * CASE p.unidad_referencia WHEN 'ud' THEN 12 ELSE 1 END AS coste_milesimas
    FROM por_cadena c
    JOIN productos p ON p.id = c.producto_id
    WHERE c.n = 1
),
comunes AS (
    SELECT producto_id
    FROM lineas
    GROUP BY producto_id
    HAVING COUNT(*) = (SELECT COUNT(DISTINCT supermercado_id) FROM lineas)
)
SELECT
    s.nombre                                                    AS supermercado,
    COUNT(l.producto_id) || '/' || (SELECT COUNT(*) FROM productos) AS productos,
    round(SUM(l.coste_milesimas) / 1000.0, 2)                  AS total_eur,
    (SELECT COUNT(*) FROM comunes)                              AS productos_comunes,
    round(SUM(CASE WHEN l.producto_id IN (SELECT producto_id FROM comunes)
                   THEN l.coste_milesimas END) / 1000.0, 2)    AS total_comun_eur,
    coalesce((
        SELECT group_concat(nombre, ', ')
        FROM (
            SELECT p.nombre
            FROM productos p
            WHERE p.id NOT IN (SELECT producto_id FROM lineas WHERE supermercado_id = s.id)
            ORDER BY p.nombre
        )
    ), '')                                                      AS faltan
FROM supermercados s
LEFT JOIN lineas l ON l.supermercado_id = s.id
GROUP BY s.id
ORDER BY total_comun_eur IS NULL, total_comun_eur, s.nombre;
