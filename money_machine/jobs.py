"""One mm.job_runs row per job. The row commits even when the work rolls back."""
from contextlib import contextmanager

from money_machine.db import connect


@contextmanager
def job(name):
    """Yield a connection for the work. Commits it on success.

    The status row lives on its own connection, so a failure in the work still
    leaves status='error' and the message for the screen.
    """
    log = connect()
    log.autocommit = True
    with log.cursor() as cur:
        cur.execute("INSERT INTO mm.job_runs (job) VALUES (%s) RETURNING id", (name,))
        job_id = cur.fetchone()["id"]
    work = connect()
    info = {"rows_in": None, "message": None}
    try:
        yield work, info
        work.commit()
        with log.cursor() as cur:
            cur.execute(
                """UPDATE mm.job_runs
                      SET finished_at = now(), status = 'ok', rows_in = %s, message = %s
                    WHERE id = %s""",
                (info["rows_in"], info["message"], job_id))
    except Exception as err:
        work.rollback()
        with log.cursor() as cur:
            cur.execute(
                """UPDATE mm.job_runs
                      SET finished_at = now(), status = 'error', message = %s
                    WHERE id = %s""",
                (str(err).split("\n", 1)[0][:500], job_id))
        raise
    finally:
        work.close()
        log.close()
