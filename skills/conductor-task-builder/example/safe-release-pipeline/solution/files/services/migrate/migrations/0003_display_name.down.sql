-- Reverting the expand step only removes the sync triggers; display_name keeps its data.
DROP TRIGGER IF EXISTS users_display_name_on_insert;
DROP TRIGGER IF EXISTS users_display_name_on_fullname;
DROP TRIGGER IF EXISTS users_fullname_on_display_name;
