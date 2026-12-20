# ============================================================================
# LOCK
# ============================================================================

class Locked(Exception):
    pass


def lock_dir():
    candidates = [Path("/run/kwbackup"),
                  Path(tempfile.gettempdir()) / f"kwbackup-{os.getuid()}"]
    for cand in candidates:
        try:
            ensure_private_dir(cand)
        except OSError:
            continue
        if os.access(cand, os.W_OK | os.X_OK):
            return cand
    raise Locked("no safe writable directory for lock files")


_HELD_LOCKS = set()


@contextlib.contextmanager
def task_lock(name, config_path):
    """flock-based lock: the kernel releases it if the process dies.

    Re-entrant within one process: run_action holds the task locks before the
    hooks, and the action handler entering task_lock for the same name again
    becomes a no-op.
    """
    if name in _HELD_LOCKS:
        yield lock_dir() / f"{name}.lock"
        return
    path = lock_dir() / f"{name}.lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise Locked(f"{name}: cannot open lock file: {exc}") from None
    fh = os.fdopen(fd, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        holder = fh.read().strip()
        fh.close()
        raise Locked(f"{name}: already running" + (f" ({holder})" if holder else "")) from None
    _HELD_LOCKS.add(name)
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} since={dt.datetime.now():%Y-%m-%d %H:%M:%S} "
                 f"config={config_path}\n")
        fh.flush()
        yield path
    finally:
        _HELD_LOCKS.discard(name)
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


