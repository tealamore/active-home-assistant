-- How many subtasks written exactly like this one should still be open once it's done. If Asana's
-- answer got lost, this tells whether it had already ticked one of two that read the same.
ALTER TABLE completions ADD COLUMN left_open integer NOT NULL DEFAULT 0 CHECK (left_open >= 0);
