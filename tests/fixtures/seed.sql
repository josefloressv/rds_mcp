-- Seed schema for integration tests. Every object here exists to exercise a
-- specific diagnostic, so keep the pathologies intentional.

CREATE TABLE staff (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  email VARCHAR(200),
  UNIQUE KEY uk_email (email)
) ENGINE=InnoDB;

-- `marked_for_drop` is deliberately NOT indexed: filtering on it must scan.
-- `staff_id` is indexed, so index_check has a positive case too.
CREATE TABLE team (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  staff_id INT,
  marked_for_drop TINYINT DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_staff_id (staff_id),
  KEY idx_staff_created (staff_id, created_at)  -- makes idx_staff_id redundant
) ENGINE=InnoDB;

CREATE TABLE tournament (
  id INT AUTO_INCREMENT PRIMARY KEY,
  team_id INT,
  played_at DATETIME,
  KEY idx_team (team_id)
) ENGINE=InnoDB;

-- Inlined into the outer query, so base-table indexes stay usable.
CREATE ALGORITHM=MERGE VIEW team_active AS
  SELECT id, name, staff_id FROM team WHERE marked_for_drop = 0;

-- Materialised before the outer query runs: the case that surprises people.
CREATE ALGORITHM=TEMPTABLE VIEW tournament_matches AS
  SELECT t.id AS team_id, t.name AS team_name, COUNT(m.id) AS matches
  FROM team t LEFT JOIN tournament m ON m.team_id = t.id
  GROUP BY t.id, t.name;

INSERT INTO staff (name, email)
SELECT CONCAT('staff_', seq), CONCAT('user', seq, '@example.invalid')
FROM seq_1_to_500;

INSERT INTO team (name, staff_id, marked_for_drop)
SELECT CONCAT('team_', seq), (seq % 500) + 1, IF(seq % 97 = 0, 1, 0)
FROM seq_1_to_20000;

INSERT INTO tournament (team_id, played_at)
SELECT (seq % 20000) + 1, NOW() - INTERVAL (seq % 365) DAY
FROM seq_1_to_50000;

-- The image's MARIADB_USER/MARIADB_DATABASE pair auto-grants ALL PRIVILEGES on
-- the database, so the user must be stripped back before being granted what a
-- real read-only account would have. Without this REVOKE the fixture user can
-- write, and the tests asserting that writes are refused prove nothing.
REVOKE ALL PRIVILEGES ON appdb.* FROM 'readonly'@'%';

-- Mirrors what suggest_statement('create_readonly_user') produces, so the
-- integration tests exercise the privileges a real deployment would have.
GRANT SELECT, SHOW VIEW ON appdb.* TO 'readonly'@'%';
-- SLAVE MONITOR rather than REPLICATION CLIENT: on MariaDB 10.5+ the latter is
-- an alias for BINLOG MONITOR and does not permit SHOW REPLICA STATUS, so a
-- fixture granting it would leave replication_status failing against a user the
-- tests call read-only-complete.
GRANT PROCESS, SLAVE MONITOR ON *.* TO 'readonly'@'%';
GRANT SELECT ON performance_schema.* TO 'readonly'@'%';
GRANT SELECT ON mysql.slow_log TO 'readonly'@'%';
FLUSH PRIVILEGES;
