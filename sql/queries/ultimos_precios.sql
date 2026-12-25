-- =============================================================================
-- Último precio de cada producto en cada supermercado, del más barato al más caro.
--
-- Solo lectura. Base de la comparativa del futuro comando `report`. Se puede lanzar
-- a mano con:  sqlite3 -readonly -header -column data/prices.db < sql/queries/ultimos_precios.sql
--
-- Los importes se guardan como enteros (céntimos y milésimas): aquí se pasan a euros solo
-- para mostrarlos.
-- =============================================================================

WITH ultimo AS (
    -- Fecha más reciente de cada referencia de tienda.
    SELECT producto_tienda_id, MAX(fecha) AS fecha
    FROM historico_precios
    GROUP BY producto_tienda_id
)
SELECT
    p.nombre                                        AS producto,
    s.nombre                                        AS supermercado,
    pt.nombre_original                              AS referencia,
    h.fecha                                         AS fecha,
    h.cantidad || ' ' || pt.unidad                  AS envase,
    printf('%.2f', h.precio_centimos / 100.0)       AS precio_eur,
    printf('%.3f', h.precio_ref_milesimas / 1000.0) AS eur_por_unidad,
    p.unidad_referencia                             AS unidad,
    CASE h.en_oferta WHEN 1 THEN 'sí' ELSE '' END   AS oferta,
    h.fuente                                        AS fuente
FROM ultimo u
JOIN historico_precios h ON h.producto_tienda_id = u.producto_tienda_id AND h.fecha = u.fecha
JOIN productos_tienda pt ON pt.id = h.producto_tienda_id
JOIN productos p         ON p.id = pt.producto_id
JOIN supermercados s     ON s.id = pt.supermercado_id
WHERE pt.activo = 1
ORDER BY p.nombre, h.precio_ref_milesimas, s.nombre;  -- empates en orden alfabético
