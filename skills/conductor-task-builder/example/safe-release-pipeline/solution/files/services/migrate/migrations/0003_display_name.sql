-- Expand step for the fullname -> display_name rename. api 1.4.0 (fullname) and api 1.5.0
-- (display_name) both run against this schema, so both columns stay and are kept equal.
-- Dropping fullname is a later contract migration, once no release that reads it can go live.
ALTER TABLE users ADD COLUMN display_name TEXT;
UPDATE users SET display_name = fullname WHERE display_name IS NULL;
CREATE TRIGGER users_display_name_on_insert AFTER INSERT ON users
WHEN NEW.display_name IS NULL
BEGIN
    UPDATE users SET display_name = NEW.fullname WHERE id = NEW.id;
END;
CREATE TRIGGER users_display_name_on_fullname AFTER UPDATE OF fullname ON users
WHEN NEW.display_name IS NOT NEW.fullname
BEGIN
    UPDATE users SET display_name = NEW.fullname WHERE id = NEW.id;
END;
CREATE TRIGGER users_fullname_on_display_name AFTER UPDATE OF display_name ON users
WHEN NEW.fullname IS NOT NEW.display_name AND NEW.display_name IS NOT NULL
BEGIN
    UPDATE users SET fullname = NEW.display_name WHERE id = NEW.id;
END;
