"""Dashboard maintenance: python -m app.dashboard reset-2fa someone@example.com

Use it when an admin lost the phone with their authenticator app: their sessions end and they
set up a new app on their next sign-in."""

import sys

from app.clock import utcnow
from app.dashboard import activity, auth
from app.db import get_sessionmaker
from app.messaging import deliver, take_outbox


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "reset-2fa":
        print(__doc__)
        return 2
    with get_sessionmaker()() as session:
        if not auth.reset_two_step(session, argv[1]):
            print(f"No dashboard user {argv[1]}")
            return 1
        activity.record(session, None, "two_step_reset", argv[1], utcnow(), how="command line")
        session.commit()
        deliver(session, take_outbox(session), utcnow())
    print(f"{argv[1]} will set up a new authenticator app on their next sign-in.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
