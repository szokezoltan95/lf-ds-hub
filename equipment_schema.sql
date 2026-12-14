-- Equipment beyond batteries and the shared teams/lineups permission.
CREATE TABLE IF NOT EXISTS equipment_assets (
    code text PRIMARY KEY CHECK (code ~ '^LF-(C|D|X)[0-9]{2,6}$'),
    kind text NOT NULL CHECK (kind IN ('controller','drone','charger')),
    label text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS equipment_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL REFERENCES equipment_assets(code) ON DELETE CASCADE,
    actor_id bigint REFERENCES members(id) ON DELETE SET NULL,
    action text NOT NULL CHECK (action IN (
        'assigned','returned','inspection','training','fault','repair','maintenance',
        'propeller_replacement','motor_replacement','battery_check','retired','note'
    )),
    note text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE equipment_events ADD COLUMN IF NOT EXISTS member_id bigint REFERENCES members(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS equipment_events_code_idx ON equipment_events(code,id DESC);
CREATE INDEX IF NOT EXISTS equipment_events_created_at_idx ON equipment_events(created_at);

UPDATE role_menu_permissions AS destination SET
    access_level = CASE
        WHEN source.access_level='edit' OR destination.access_level='edit' THEN 'edit'
        WHEN source.access_level='read' OR destination.access_level='read' THEN 'read'
        ELSE 'none' END,
    enabled = source.enabled OR destination.enabled
FROM role_menu_permissions AS source
WHERE destination.role_key=source.role_key AND destination.menu_key='team' AND source.menu_key='lineups';
UPDATE role_menu_permissions SET menu_key='team'
WHERE menu_key='lineups' AND NOT EXISTS (
    SELECT 1 FROM role_menu_permissions target WHERE target.role_key=role_menu_permissions.role_key AND target.menu_key='team'
);
DELETE FROM role_menu_permissions WHERE menu_key='lineups';

CREATE TABLE IF NOT EXISTS equipment_flights (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE,
    drone_code text NOT NULL REFERENCES equipment_assets(code),
    battery_code text NOT NULL REFERENCES batteries(code),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_by bigint REFERENCES members(id) ON DELETE SET NULL,
    ended_at timestamptz,
    ended_by bigint REFERENCES members(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS equipment_flights_active_drone_idx ON equipment_flights(drone_code) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS equipment_flights_active_battery_idx ON equipment_flights(battery_code) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS equipment_flights_drone_history_idx ON equipment_flights(drone_code, ended_at DESC) WHERE ended_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS equipment_flights_battery_history_idx ON equipment_flights(battery_code, ended_at DESC) WHERE ended_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS equipment_flights_completed_idx ON equipment_flights(ended_at) WHERE ended_at IS NOT NULL;
ALTER TABLE battery_events ADD COLUMN IF NOT EXISTS flight_id bigint REFERENCES equipment_flights(id);

CREATE OR REPLACE VIEW equipment_activity_events AS
SELECT id, code, actor_id, action, note, created_at, member_id FROM equipment_events
UNION ALL
SELECT -id, drone_code, ended_by, 'flight', battery_code, ended_at, NULL::bigint
FROM equipment_flights WHERE ended_at IS NOT NULL;

-- An explicit NULL suppresses the default pair for this device.
CREATE TABLE IF NOT EXISTS equipment_pair_overrides (
    code text PRIMARY KEY REFERENCES equipment_assets(code) ON DELETE CASCADE,
    partner_code text UNIQUE REFERENCES equipment_assets(code) ON DELETE CASCADE,
    CHECK (code <> partner_code)
);
CREATE OR REPLACE VIEW equipment_default_pairs AS
WITH numbered AS (
    SELECT code,kind,substring(code FROM 5)::integer AS number,
        count(*) OVER (PARTITION BY kind,substring(code FROM 5)::integer) AS candidates
    FROM equipment_assets WHERE kind IN ('drone','controller')
)
SELECT a.code,b.code AS partner_code FROM numbered a JOIN numbered b
ON a.number=b.number AND a.kind<>b.kind
WHERE a.candidates=1 AND b.candidates=1;

CREATE OR REPLACE VIEW equipment_pairs AS
SELECT a.code,
    CASE WHEN own.code IS NOT NULL THEN own.partner_code
         WHEN other.code IS NULL THEN defaults.partner_code END AS partner_code,
    CASE WHEN own.code IS NOT NULL THEN 'manual'
         WHEN other.code IS NULL AND defaults.partner_code IS NOT NULL THEN 'default' END AS source
FROM equipment_assets a
LEFT JOIN equipment_default_pairs defaults ON defaults.code=a.code
LEFT JOIN equipment_pair_overrides own ON own.code=a.code
LEFT JOIN equipment_pair_overrides other ON other.code=defaults.partner_code
WHERE a.kind IN ('drone','controller');
