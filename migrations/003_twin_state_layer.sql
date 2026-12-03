-- =============================================================================
-- ENTWINE — Phase 1: Unified Data Model, Asset Graph, Continuous Aggregates,
-- and Baseline Schema Extensions
-- Migration: 003_twin_state_layer.sql
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1.1 Retire legacy Block A prototype identifiers without deleting rows
--     (state_telemetry and legacy v1 endpoints still reference PH-A-MAIN).
-- ---------------------------------------------------------------------------
ALTER TABLE meters
    ADD COLUMN IF NOT EXISTS notes TEXT;

UPDATE meters
SET is_active = FALSE,
    notes = COALESCE(notes, 'superseded by PH-01-A'),
    updated_at = now()
WHERE meter_code = 'PH-A-MAIN';

UPDATE buildings
SET notes = COALESCE(notes, 'superseded by PH-01 / PH-01-A'),
    updated_at = now()
WHERE building_code = 'PH-A-BLK';

-- ---------------------------------------------------------------------------
-- 1.2 Compatibility view for legacy EAV state_telemetry readers (PH-01-A)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_state_telemetry_compat AS
SELECT
    it.ts AS time,
    ms.meter_id::bigint AS meter_id,
    kv.parameter_name::varchar(128) AS parameter_name,
    kv.reading_value::numeric(14, 6) AS reading_value
FROM interval_telemetry AS it
JOIN measurement_sources AS ms
    ON ms.measurement_source_id = it.measurement_source_id
CROSS JOIN LATERAL (
    VALUES
        ('Real Power (kW)', it.real_power_kw),
        ('Real Power A (kW)', it.real_power_a_kw),
        ('Real Power B (kW)', it.real_power_b_kw),
        ('Real Power C (kW)', it.real_power_c_kw),
        ('Reactive Energy Into the Load (kVARh)', it.reactive_energy_kvarh),
        ('Real Energy Into the Load (kWh)', it.real_energy_kwh),
        ('Apparent Energy (kVAh)', it.apparent_energy_kvah),
        ('Apparent Energy Into the Load (kVAh)', it.apparent_energy_into_load_kvah),
        ('Apparent Power (kVA)', it.apparent_power_kva),
        ('Current Avg (A)', it.current_avg_a),
        ('Current A (A)', it.current_a_a),
        ('Current B (A)', it.current_b_a),
        ('Current C (A)', it.current_c_a),
        ('Voltage L-L Avg (V)', it.voltage_ll_avg_v),
        ('Voltage L-N Avg (V)', it.voltage_ln_avg_v),
        ('Frequency (Hz)', it.frequency_hz),
        ('Power Factor (%)', it.power_factor_pct)
) AS kv(parameter_name, reading_value)
WHERE ms.source_name = 'POWERHOUSE_1.A_BLOCK'
  AND kv.reading_value IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 1.3 Asset graph edges (only among the 9 in-scope sources; no quarantined feeders)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_asset_edges (
    edge_id                       SERIAL      PRIMARY KEY,
    parent_measurement_source_id  INTEGER     NOT NULL
                                      REFERENCES measurement_sources(measurement_source_id),
    child_measurement_source_id   INTEGER     NOT NULL
                                      REFERENCES measurement_sources(measurement_source_id),
    edge_type                     VARCHAR(40) NOT NULL,
    confirmed                     BOOLEAN     NOT NULL DEFAULT FALSE,
    evidence                      TEXT,
    created_at                    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_no_self_edge CHECK (parent_measurement_source_id <> child_measurement_source_id),
    UNIQUE (parent_measurement_source_id, child_measurement_source_id)
);

-- Seed B_BLOCK -> B_BLOCK_UPS (unconfirmed: CSV confidence=strong_inference)
INSERT INTO twin_asset_edges (
    parent_measurement_source_id, child_measurement_source_id, edge_type, confirmed, evidence
)
SELECT p.measurement_source_id, c.measurement_source_id, 'feeds', FALSE,
       'registry/asset_mapping.csv: POWERHOUSE_1.B_BLOCK_UPS parent_asset=PH-01-B, confidence=strong_inference'
FROM measurement_sources p
JOIN measurement_sources c ON c.source_name = 'POWERHOUSE_1.B_BLOCK_UPS'
WHERE p.source_name = 'POWERHOUSE_1.B_BLOCK'
ON CONFLICT (parent_measurement_source_id, child_measurement_source_id) DO NOTHING;

-- Seed MAIN_VCB -> downstream PH-01 load blocks (unconfirmed: CSV confidence=strong_inference)
INSERT INTO twin_asset_edges (
    parent_measurement_source_id, child_measurement_source_id, edge_type, confirmed, evidence
)
SELECT p.measurement_source_id, c.measurement_source_id, 'feeds', FALSE,
       'registry/asset_mapping.csv: POWERHOUSE_1.MAIN_VCB switchgear (strong_inference) upstream of ' || c.source_name
FROM measurement_sources p
JOIN measurement_sources c
  ON c.source_name IN (
      'POWERHOUSE_1.A_BLOCK',
      'POWERHOUSE_1.B_BLOCK',
      'POWERHOUSE_1.C_BLOCK',
      'POWERHOUSE_1.D_BLOCK',
      'POWERHOUSE_1.E_BLOCK',
      'POWERHOUSE_1.LIGHTING'
  )
WHERE p.source_name = 'POWERHOUSE_1.MAIN_VCB'
ON CONFLICT (parent_measurement_source_id, child_measurement_source_id) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 1.4 Continuous aggregates over interval_telemetry (1h and 1d)
--     Instantaneous metrics: avg / min / max.
--     Cumulative energy counters: last(col, ts) — never averaged.
-- ---------------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS cagg_telemetry_1h
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 hour', ts) AS bucket,
    measurement_source_id,
    COUNT(*) AS sample_count,
    AVG(real_power_kw) AS real_power_kw_avg,
    MIN(real_power_kw) AS real_power_kw_min,
    MAX(real_power_kw) AS real_power_kw_max,
    AVG(apparent_power_kva) AS apparent_power_kva_avg,
    MIN(apparent_power_kva) AS apparent_power_kva_min,
    MAX(apparent_power_kva) AS apparent_power_kva_max,
    AVG(current_avg_a) AS current_avg_a_avg,
    MIN(current_avg_a) AS current_avg_a_min,
    MAX(current_avg_a) AS current_avg_a_max,
    AVG(voltage_ll_avg_v) AS voltage_ll_avg_v_avg,
    MIN(voltage_ll_avg_v) AS voltage_ll_avg_v_min,
    MAX(voltage_ll_avg_v) AS voltage_ll_avg_v_max,
    AVG(voltage_ln_avg_v) AS voltage_ln_avg_v_avg,
    MIN(voltage_ln_avg_v) AS voltage_ln_avg_v_min,
    MAX(voltage_ln_avg_v) AS voltage_ln_avg_v_max,
    AVG(frequency_hz) AS frequency_hz_avg,
    MIN(frequency_hz) AS frequency_hz_min,
    MAX(frequency_hz) AS frequency_hz_max,
    AVG(power_factor_pct) AS power_factor_pct_avg,
    MIN(power_factor_pct) AS power_factor_pct_min,
    MAX(power_factor_pct) AS power_factor_pct_max,
    last(real_energy_kwh, ts) AS real_energy_kwh_last,
    last(reactive_energy_kvarh, ts) AS reactive_energy_kvarh_last,
    last(apparent_energy_kvah, ts) AS apparent_energy_kvah_last,
    last(apparent_energy_into_load_kvah, ts) AS apparent_energy_into_load_kvah_last
FROM interval_telemetry
GROUP BY time_bucket('1 hour', ts), measurement_source_id
WITH NO DATA;

CREATE MATERIALIZED VIEW IF NOT EXISTS cagg_telemetry_1d
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 day', ts) AS bucket,
    measurement_source_id,
    COUNT(*) AS sample_count,
    AVG(real_power_kw) AS real_power_kw_avg,
    MIN(real_power_kw) AS real_power_kw_min,
    MAX(real_power_kw) AS real_power_kw_max,
    AVG(apparent_power_kva) AS apparent_power_kva_avg,
    MIN(apparent_power_kva) AS apparent_power_kva_min,
    MAX(apparent_power_kva) AS apparent_power_kva_max,
    AVG(current_avg_a) AS current_avg_a_avg,
    MIN(current_avg_a) AS current_avg_a_min,
    MAX(current_avg_a) AS current_avg_a_max,
    AVG(voltage_ll_avg_v) AS voltage_ll_avg_v_avg,
    MIN(voltage_ll_avg_v) AS voltage_ll_avg_v_min,
    MAX(voltage_ll_avg_v) AS voltage_ll_avg_v_max,
    AVG(voltage_ln_avg_v) AS voltage_ln_avg_v_avg,
    MIN(voltage_ln_avg_v) AS voltage_ln_avg_v_min,
    MAX(voltage_ln_avg_v) AS voltage_ln_avg_v_max,
    AVG(frequency_hz) AS frequency_hz_avg,
    MIN(frequency_hz) AS frequency_hz_min,
    MAX(frequency_hz) AS frequency_hz_max,
    AVG(power_factor_pct) AS power_factor_pct_avg,
    MIN(power_factor_pct) AS power_factor_pct_min,
    MAX(power_factor_pct) AS power_factor_pct_max,
    last(real_energy_kwh, ts) AS real_energy_kwh_last,
    last(reactive_energy_kvarh, ts) AS reactive_energy_kvarh_last,
    last(apparent_energy_kvah, ts) AS apparent_energy_kvah_last,
    last(apparent_energy_into_load_kvah, ts) AS apparent_energy_into_load_kvah_last
FROM interval_telemetry
GROUP BY time_bucket('1 day', ts), measurement_source_id
WITH NO DATA;

-- ---------------------------------------------------------------------------
-- 1.5 Baseline parameters schema extension
-- ---------------------------------------------------------------------------
ALTER TABLE baseline_parameters
    ADD COLUMN IF NOT EXISTS measurement_source_id INTEGER
        REFERENCES measurement_sources(measurement_source_id);

ALTER TABLE baseline_parameters
    ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64);

CREATE INDEX IF NOT EXISTS idx_baseline_msource
    ON baseline_parameters (measurement_source_id, parameter_name, valid_from);

CREATE UNIQUE INDEX IF NOT EXISTS uq_baseline_msource_param_window
    ON baseline_parameters (measurement_source_id, parameter_name, valid_from, source)
    WHERE measurement_source_id IS NOT NULL;
