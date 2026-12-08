-- Expired offers release their editorial seat; accepted receipts remain valid.
ALTER TABLE invitations ADD COLUMN expires_at timestamptz;
ALTER TABLE invitations DROP CONSTRAINT invitations_stage_check;
ALTER TABLE invitations ADD CONSTRAINT invitations_stage_check
    CHECK(stage IN('sent','accepted','declined','withdrawn','expired','scheduled'));

-- One compiled editorial round after the invitation window has lapsed.
CREATE TABLE dispatch_rounds (
    round_code text PRIMARY KEY,
    decided_by text NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE dispatch_outcomes (
    round_code text NOT NULL REFERENCES dispatch_rounds(round_code),
    manuscript text NOT NULL REFERENCES manuscripts(code),
    reader text REFERENCES readers(code),
    decision text NOT NULL CHECK(decision IN('assigned','pending')),
    docket text,
    deadline date NOT NULL,
    topic text,
    fit_probability numeric(8,6),
    reason text NOT NULL,
    PRIMARY KEY(round_code, manuscript)
);
