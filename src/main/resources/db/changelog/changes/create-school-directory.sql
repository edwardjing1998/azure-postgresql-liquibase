-- Apply via Liquibase using the migration account, not the API runtime role.
CREATE SCHEMA IF NOT EXISTS school_directory;

CREATE TABLE school_directory.countries (
    code varchar(2) PRIMARY KEY,
    name text NOT NULL
);
INSERT INTO school_directory.countries (code,name) VALUES ('US','United States');

CREATE TABLE school_directory.states (
    code varchar(2) PRIMARY KEY CHECK (code ~ '^[A-Z]{2}$'),
    country_code varchar(2) NOT NULL REFERENCES school_directory.countries(code),
    name text,
    source_year integer NOT NULL CHECK (source_year BETWEEN 2000 AND 2099),
    last_synced_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE school_directory.counties (
    fips varchar(5) PRIMARY KEY CHECK (fips ~ '^[0-9]{5}$'),
    state_code varchar(2) NOT NULL REFERENCES school_directory.states(code),
    name text NOT NULL,
    source_year integer NOT NULL
);

-- These are NCES school-address locality names, not Census place IDs.
-- City and school district are independent; neither contains the other.
CREATE TABLE school_directory.cities (
    state_code varchar(2) NOT NULL REFERENCES school_directory.states(code),
    city_key text NOT NULL,
    name text NOT NULL,
    source_year integer NOT NULL,
    PRIMARY KEY (state_code,city_key)
);

CREATE TABLE school_directory.school_districts (
    nces_id varchar(7) PRIMARY KEY CHECK (nces_id ~ '^[0-9]{7}$'),
    name text NOT NULL,
    source_year integer NOT NULL
);

CREATE TABLE school_directory.schools (
    nces_id varchar(12) PRIMARY KEY CHECK (nces_id ~ '^[0-9]{12}$'),
    district_id varchar(7) NOT NULL REFERENCES school_directory.school_districts(nces_id),
    state_code varchar(2) NOT NULL REFERENCES school_directory.states(code),
    city_key text,
    county_fips varchar(5) REFERENCES school_directory.counties(fips),
    name text NOT NULL,
    address text,
    address2 text,
    zip_code text,
    phone text,
    low_grade text,
    high_grade text,
    low_grade_number smallint CHECK (low_grade_number BETWEEN -1 AND 13),
    high_grade_number smallint CHECK (high_grade_number BETWEEN -1 AND 13),
    school_level text,
    status text,
    charter text,
    school_type text,
    latitude double precision CHECK (latitude BETWEEN -90 AND 90),
    longitude double precision CHECK (longitude BETWEEN -180 AND 180),
    source_year integer NOT NULL,
    present_in_latest_import boolean NOT NULL DEFAULT true,
    last_synced_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (state_code,city_key) REFERENCES school_directory.cities(state_code,city_key),
    CHECK (low_grade_number IS NULL OR high_grade_number IS NULL OR low_grade_number <= high_grade_number)
);

CREATE INDEX schools_state_city_idx ON school_directory.schools(state_code,city_key,name,nces_id) WHERE present_in_latest_import;
CREATE INDEX schools_district_idx ON school_directory.schools(district_id,state_code,city_key) WHERE present_in_latest_import;
CREATE INDEX schools_county_idx ON school_directory.schools(county_fips) WHERE present_in_latest_import;

CREATE TABLE school_directory.school_statistics (
    school_id varchar(12) NOT NULL REFERENCES school_directory.schools(nces_id),
    source_year integer NOT NULL,
    enrollment integer CHECK (enrollment >= 0),
    teachers_fte double precision CHECK (teachers_fte >= 0),
    student_teacher_ratio double precision CHECK (student_teacher_ratio >= 0),
    enrollment_by_grade jsonb NOT NULL,
    last_synced_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (school_id,source_year)
);

CREATE TABLE school_directory.sync_history (
    id uuid PRIMARY KEY,
    state_code varchar(2) NOT NULL,
    source_year integer,
    status text NOT NULL CHECK (status IN ('succeeded','failed')),
    record_count integer NOT NULL CHECK (record_count >= 0),
    message text,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX sync_history_state_time_idx ON school_directory.sync_history(state_code,finished_at DESC);

CREATE VIEW school_directory.school_profiles AS
SELECT s.*, c.name AS city, d.name AS district_name, co.name AS county_name,
       st.name AS state_name, stats.enrollment, stats.teachers_fte, stats.student_teacher_ratio
FROM school_directory.schools s
JOIN school_directory.states st ON st.code=s.state_code
JOIN school_directory.school_districts d ON d.nces_id=s.district_id
LEFT JOIN school_directory.cities c ON c.state_code=s.state_code AND c.city_key=s.city_key
LEFT JOIN school_directory.counties co ON co.fips=s.county_fips
LEFT JOIN school_directory.school_statistics stats ON stats.school_id=s.nces_id AND stats.source_year=s.source_year;
