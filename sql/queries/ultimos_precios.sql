-- =============================================================================
-- Último precio de cada referencia de tienda, del más barato al más caro por producto.
--
-- Solo lectura. La usa `price-tracker report`; también se puede lanzar a mano con:
--   sqlite3 -readonly -header -column data/prices.db < sql/queries/ultimos_precios.sql
--
-- Los importes se guardan como enteros (céntimos y milésimas) y aquí se pasan a euros.
-- =============================================================================

WITH ultima_fecha AS (
    SELECT producto_tienda_id, MAX(fecha) AS fecha
    FROM historico_precios
    GROUP BY producto_tienda_id
)
SELECT
    p.nombre                                       AS producto,
    s.nombre                                       AS supermercado,
    pt.nombre_original                             AS referencia,
    h.fecha                                        AS fecha,
    replace(printf('%g %s', h.cantidad, pt.unidad), '.', ',') AS envase,
    round(h.precio_centimos / 100.0, 2)            AS precio_eur,
    round(h.precio_ref_milesimas / 1000.0, 3)      AS eur_unidad,
    p.unidad_referencia                            AS unidad,
    CASE h.en_oferta WHEN 1 THEN 'sí' ELSE '' END  AS oferta,
    h.fuente                                       AS fuente
FROM ultima_fecha u
JOIN historico_precios h USING (producto_tienda_id, fecha)
JOIN productos_tienda pt ON pt.id = h.producto_tienda_id
JOIN productos p         ON p.id = pt.producto_id
JOIN supermercados s     ON s.id = pt.supermercado_id
WHERE pt.activo = 1
ORDER BY p.nombre, h.precio_ref_milesimas, s.nombre;  -- empates en orden alfabético
