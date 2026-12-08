"""Compile the next editorial dispatch once invitation windows have lapsed.

Accepted receipts and signed dockets stay authoritative. A dispatch round is
fully transactional: if any seat handover fails, nothing is written and the
old receipts/dockets remain in place. A repeated round replays the stored
decision instead of reserving seats a second time.
"""
from datetime import date, datetime, timezone

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import catalog, eligibility, invitations, schedule

# Only one history docket remains for this week.
HISTORY_DOCKETS_PER_ROUND = 1
WINDOW_STAGES = ("sent", "accepted", "scheduled")


class Candidate(BaseModel):
    manuscript: str = Field(pattern=catalog.Code)
    deadline: date


class Dispatch(BaseModel):
    round_code: str = Field(pattern=catalog.Code)
    candidates: list[Candidate] = Field(min_length=1)


def _record(conn, round_code, manuscript, reader, decision, deadline, docket, topic, probability, reason):
    conn.execute(
        "INSERT INTO dispatch_outcomes(round_code,manuscript,reader,decision,deadline,docket,"
        "topic,fit_probability,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (round_code, manuscript, reader, decision, deadline, docket, topic, probability, reason),
    )


def _candidate_view(conn, candidate):
    """Return the live accepted receipt for a manuscript, re-checking conflicts."""
    catalog.manuscript(conn, candidate.manuscript, lock=True)
    invite = conn.execute(
        "SELECT * FROM invitations WHERE manuscript=%s AND stage='accepted' ORDER BY id LIMIT 1 FOR UPDATE",
        (candidate.manuscript,),
    ).fetchone()
    if invite is None:
        return None, "No accepted receipt in time; the manuscript stays undelivered"
    reader = catalog.reader(conn, invite["reader"], lock=True)
    # A reader who later becomes conflicted can no longer inherit the seat.
    eligibility.require(conn, candidate.manuscript, reader, invite["screening"])
    screening = eligibility.topic_model.get(conn, invite["screening"])
    top = screening["recommendations"]["ranked"][0]
    if top["topic"] not in reader["specialties"]:
        raise DomainError(409, "Reader specialty no longer covers the supported topic")
    return (invite, reader, top), None


def _spare_seats(conn, reader, own_invitation):
    busy = conn.execute(
        "SELECT count(*) AS n FROM invitations WHERE reader=%s AND stage = ANY(%s) AND id <> %s",
        (reader["code"], list(WINDOW_STAGES), own_invitation["id"]),
    ).fetchone()["n"]
    return reader["capacity"] - busy


def run_round(conn, body, actor):
    conn.execute("SELECT pg_advisory_xact_lock(884401)")
    existing = conn.execute("SELECT round_code FROM dispatch_rounds WHERE round_code=%s",
                            (body.round_code,)).fetchone()
    if existing is not None:
        # Repeated call: replay the stored decision, never reserve seats again.
        return get_round(conn, body.round_code)

    invitations.sweep_expired(conn)
    decided = datetime.now(timezone.utc)

    views = []
    for candidate in body.candidates:
        accepted, reason = _candidate_view(conn, candidate)
        views.append({"candidate": candidate, "accepted": accepted, "reason": reason,
                      "weekend": candidate.deadline.weekday() >= 5})

    for view in views:
        if view["accepted"] is None:
            continue
        _invite, _reader, top = view["accepted"]
        if top["topic"] != "history":
            # Only one history docket remains this week.
            view["accepted"] = None
            view["reason"] = "Remaining docket is a history seat; supported topic is not history"

    # Higher topic fit first; the earlier (weekend) deadline only breaks an exact tie.
    eligible = [v for v in views if v["accepted"] is not None]
    eligible.sort(key=lambda v: (
        -v["accepted"][2]["probability"],
        v["candidate"].deadline,
        v["candidate"].manuscript,
    ))

    # Hand seats out in fit order. A reader whose docket is full is skipped so the
    # seat rolls to the next eligible manuscript instead of being wasted.
    assignments, pending = [], []
    assigned_codes = set()
    seats_left = HISTORY_DOCKETS_PER_ROUND
    for view in eligible:
        if seats_left == 0:
            break
        invite, reader, top = view["accepted"]
        if _spare_seats(conn, reader, invite) <= 0:
            continue
        docket = f"BLIND-DSP-{view['candidate'].manuscript.split('-')[-1]}"
        signed = schedule.sign(conn, invite["id"], schedule.Docket(docket=docket), actor)
        seats_left -= 1
        assigned_codes.add(view["candidate"].manuscript)
        basis = f"history fit {top['probability']:.4f}" + (
            " with a weekend deadline" if view["weekend"] else " with a weekday deadline")
        assignments.append((view, docket, basis, signed))
    awarded = assignments[0][0] if assignments else None

    for view in views:
        candidate = view["candidate"]
        if candidate.manuscript in assigned_codes:
            continue
        if view["accepted"] is None:
            pending.append((view, view["reason"]))
            continue
        _invite, reader, top = view["accepted"]
        basis = f"history fit {top['probability']:.4f}" + (
            " with a weekend deadline" if view["weekend"] else " with a weekday deadline")
        if _spare_seats(conn, reader, _invite) <= 0:
            pending.append((view, f"No spare editorial seat on {reader['code']} ({basis})"))
        elif awarded is not None:
            win_top = awarded["accepted"][2]
            pending.append((view, (
                f"Only one history seat; {awarded['candidate'].manuscript} wins on higher topic fit "
                f"({win_top['probability']:.4f} vs {top['probability']:.4f}). This manuscript has the earlier "
                f"weekend deadline but fit decides ({basis})")))
        else:
            pending.append((view, f"No history seat could be awarded ({basis})"))

    conn.execute("INSERT INTO dispatch_rounds(round_code,decided_by,decided_at) VALUES(%s,%s,%s)",
                 (body.round_code, actor, decided))

    for view, docket, basis, _signed in assignments:
        invite, reader, top = view["accepted"]
        _record(conn, body.round_code, view["candidate"].manuscript,
                reader["code"], "assigned", view["candidate"].deadline, docket,
                top["topic"], top["probability"], f"Awarded the sole history seat: {basis}")
    for view, reason in pending:
        invite = view["accepted"]
        reader_code = invite[1]["code"] if invite else None
        topic = invite[2]["topic"] if invite else None
        probability = invite[2]["probability"] if invite else None
        _record(conn, body.round_code, view["candidate"].manuscript, reader_code, "pending",
                view["candidate"].deadline, None, topic, probability, reason)

    return get_round(conn, body.round_code)


def get_round(conn, code):
    header = conn.execute("SELECT * FROM dispatch_rounds WHERE round_code=%s", (code,)).fetchone()
    if header is None:
        raise DomainError(404, "Dispatch round not found")
    outcomes = conn.execute(
        "SELECT manuscript,reader,decision,docket,deadline,topic,fit_probability,reason "
        "FROM dispatch_outcomes WHERE round_code=%s ORDER BY decision DESC, fit_probability DESC, manuscript",
        (code,),
    ).fetchall()
    return {"round_code": header["round_code"], "decided_by": header["decided_by"],
            "decided_at": header["decided_at"],
            "assigned": [o for o in outcomes if o["decision"] == "assigned"],
            "pending": [o for o in outcomes if o["decision"] == "pending"]}
