-- =============================================================================
-- Evolución del precio por kg, l o ud de cada referencia de tienda.
--
--   · variacion_*:      de la primera captura a la última.
--   · ultimo_cambio_*:  de la captura anterior a la última (con LAG); vacío si solo hay una.
--   · cambio_envase:    el envase cambió entre la primera y la última captura (p. ej. una
--                       reduflación: mismo precio por menos producto).
--
-- Las diferencias van en milésimas de euro, la misma precisión con la que se guardan.
-- =============================================================================

WITH serie AS (
    SELECT
        h.producto_tienda_id,
        h.fecha,
        h.cantidad,
        h.precio_ref_milesimas,
        LAG(h.precio_ref_milesimas)          OVER w AS anterior_milesimas,
        FIRST_VALUE(h.precio_ref_milesimas)  OVER w AS inicial_milesimas,
        FIRST_VALUE(h.fecha)                 OVER w AS primera_fecha,
        FIRST_VALUE(h.cantidad)              OVER w AS cantidad_inicial,
        COUNT(*)                             OVER w AS capturas,
        ROW_NUMBER() OVER (PARTITION BY h.producto_tienda_id ORDER BY h.fecha DESC) AS desde_el_final
    FROM historico_precios h
    WINDOW w AS (PARTITION BY h.producto_tienda_id ORDER BY h.fecha)
)
SELECT
    p.nombre                                                   AS producto,
    s.nombre                                                   AS supermercado,
    pt.nombre_original                                         AS referencia,
    sr.primera_fecha                                           AS desde,
    sr.fecha                                                   AS hasta,
    sr.capturas                                                AS capturas,
    round(sr.inicial_milesimas / 1000.0, 3)                    AS eur_unidad_inicial,
    round(sr.precio_ref_milesimas / 1000.0, 3)                 AS eur_unidad_actual,
    sr.precio_ref_milesimas - sr.inicial_milesimas             AS variacion_milesimas,
    round(100.0 * (sr.precio_ref_milesimas - sr.inicial_milesimas)
          / sr.inicial_milesimas, 1)                           AS variacion_pct,
    sr.precio_ref_milesimas - sr.anterior_milesimas            AS ultimo_cambio_milesimas,
    round(100.0 * (sr.precio_ref_milesimas - sr.anterior_milesimas)
          / sr.anterior_milesimas, 1)                          AS ultimo_cambio_pct,
    CASE WHEN sr.cantidad <> sr.cantidad_inicial
         THEN replace(printf('%g → %g %s', sr.cantidad_inicial, sr.cantidad, pt.unidad), '.', ',')
         ELSE '' END                                           AS cambio_envase
FROM serie sr
JOIN productos_tienda pt ON pt.id = sr.producto_tienda_id
JOIN productos p         ON p.id = pt.producto_id
JOIN supermercados s     ON s.id = pt.supermercado_id
WHERE sr.desde_el_final = 1 AND pt.activo = 1
ORDER BY p.nombre, s.nombre, pt.nombre_original;
