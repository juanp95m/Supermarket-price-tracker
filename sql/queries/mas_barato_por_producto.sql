-- =============================================================================
-- Para cada producto canónico: qué cadena lo tiene más barato (por kg, l o ud) y cuánto
-- se ahorra frente a la más cara.
--
-- Se compara el último precio de cada cadena. Si una cadena tiene varias referencias del
-- mismo producto (p. ej. una online y otra apuntada a mano), cuenta la más barata.
-- Los productos sin datos salen igualmente, con `cadenas` = 0. Con una sola cadena no hay
-- comparación: `mas_caro` y el ahorro quedan vacíos. En un empate, la más barata es la
-- primera en orden alfabético, la más cara la última, y el ahorro es 0.
-- =============================================================================

WITH ultima_fecha AS (
    SELECT producto_tienda_id, MAX(fecha) AS fecha
    FROM historico_precios
    GROUP BY producto_tienda_id
),
por_cadena AS (
    -- Último precio de cada producto en cada cadena (la referencia más barata).
    SELECT
        pt.producto_id,
        pt.supermercado_id,
        s.nombre AS supermercado,
        h.precio_ref_milesimas,
        ROW_NUMBER() OVER (
            PARTITION BY pt.producto_id, pt.supermercado_id
            ORDER BY h.precio_ref_milesimas
        ) AS n
    FROM ultima_fecha u
    JOIN historico_precios h USING (producto_tienda_id, fecha)
    JOIN productos_tienda pt ON pt.id = h.producto_tienda_id
    JOIN supermercados s     ON s.id = pt.supermercado_id
    WHERE pt.activo = 1
),
orden AS (
    SELECT
        *,
        ROW_NUMBER() OVER (
            PARTITION BY producto_id ORDER BY precio_ref_milesimas, supermercado
        ) AS puesto_barato,
        ROW_NUMBER() OVER (
            -- desempate inverso: en un empate, la más cara no es la misma que la más barata
            PARTITION BY producto_id ORDER BY precio_ref_milesimas DESC, supermercado DESC
        ) AS puesto_caro,
        COUNT(*) OVER (PARTITION BY producto_id) AS cadenas
    FROM por_cadena
    WHERE n = 1
)
SELECT
    p.nombre                                         AS producto,
    p.unidad_referencia                              AS unidad,
    coalesce(b.cadenas, 0)                           AS cadenas,
    b.supermercado                                   AS mas_barato,
    round(b.precio_ref_milesimas / 1000.0, 3)        AS eur_unidad_min,
    CASE WHEN b.cadenas > 1 THEN c.supermercado END  AS mas_caro,
    CASE WHEN b.cadenas > 1
         THEN round(c.precio_ref_milesimas / 1000.0, 3) END AS eur_unidad_max,
    CASE WHEN b.cadenas > 1
         THEN round((c.precio_ref_milesimas - b.precio_ref_milesimas) / 1000.0, 3)
    END                                              AS ahorro_eur_unidad,
    CASE WHEN b.cadenas > 1
         THEN round(100.0 * (c.precio_ref_milesimas - b.precio_ref_milesimas)
                    / c.precio_ref_milesimas, 1)
    END                                              AS ahorro_pct
FROM productos p
LEFT JOIN orden b ON b.producto_id = p.id AND b.puesto_barato = 1
LEFT JOIN orden c ON c.producto_id = p.id AND c.puesto_caro = 1
ORDER BY p.nombre;
