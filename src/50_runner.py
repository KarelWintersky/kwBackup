# ============================================================================
# RUNNER
# ============================================================================

class ActionFailed(Exception):
    """An action finished with errors; the message is already user-facing.

    failures is a list of {action, entity, reason} dicts for notifications:
    the message may quote a command line, those entries never do.
    """

    def __init__(self, message, failures=None):
        super().__init__(message)
        self.failures = failures or []


class CommandError(Exception):
    def __init__(self, stage, returncode, stderr=""):
        self.stage, self.returncode, self.stderr = stage, returncode, stderr
        super().__init__(f"{stage} failed with exit code {returncode}"
                         + (f": {stderr.strip()[:2000]}" if stderr.strip() else ""))


def ensure_private_dir(path, mode=0o700):
    """Create or validate a directory only the current user can use.

    Raises OSError with a user-facing message when the path is a symlink, a
    regular file, owned by someone else, or cannot be created.
    """
    path = Path(path)
    try:
        st = path.lstat()
    except FileNotFoundError:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)
        st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"not a directory: {path}")
    if st.st_uid != os.geteuid():
        raise OSError(f"owned by uid {st.st_uid}, expected {os.geteuid()}: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(path, mode)
    return path


def ensure_temp_dir(cfg):
    try:
        return ensure_private_dir(cfg.temp_dir)
    except OSError as exc:
        raise ActionFailed(f"temp dir {cfg.temp_dir}: {exc}") from None


def _fmt_cmd(cmd):
    return " ".join(cmd)


SECRET_FLAGS = ("--s3-access-key-id", "--s3-secret-access-key",
                "--s3-session-token")


def _mask_cmd(cmd):
    """Command line safe for INFO output: S3 credentials become ***."""
    out, hide = [], False
    for arg in cmd:
        if hide:
            out.append("***")
            hide = False
            continue
        flag, eq, _value = arg.partition("=")
        if flag in SECRET_FLAGS:
            if eq:
                out.append(f"{flag}=***")
            else:
                out.append(arg)
                hide = True
            continue
        out.append(arg)
    return " ".join(out)


def failure_reason(exc):
    """Short, safe reason for a notification: no command lines, no keys."""
    if isinstance(exc, CommandError):
        stage = str(exc.stage or "").split()
        tool = Path(stage[0]).name if stage else "command"
        return f"{tool} exited with {exc.returncode}"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, ActionFailed):
        return str(exc)[:500]
    return type(exc).__name__


def failure_entries(exc, action):
    """Structured failures for the notifier; falls back to a safe reason."""
    entries = getattr(exc, "failures", None)
    if entries:
        return entries
    return [{"action": action, "reason": failure_reason(exc)}]


def run(cmd, env=None, check=True, timeout=None, capture=True, banner=False,
        force=False):
    """Run one command.

    capture=True  - stdout/stderr are collected (needed to parse lsf output).
    capture=False - the child writes straight to our terminal: this is how
                    rclone --progress becomes visible under --verbose.
    banner=True   - put an empty line before and after the streamed output,
                    so it does not glue to the script's log lines.
    force=True    - a read-only command that must run even under --dry-run
                    (restore reads manifests and volumes).
    """
    if DRY and not force:
        LOG.info("dry-run: %s", _mask_cmd(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    LOG.debug("run: %s", _fmt_cmd(cmd))
    if capture:
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        stderr = res.stderr or res.stdout
    else:
        if banner:
            print(file=sys.stderr)
        res = subprocess.run(cmd, env=env, timeout=timeout)
        if banner:
            print(file=sys.stderr)
        stderr = ""
    if check and res.returncode != 0:
        raise CommandError(_fmt_cmd(cmd), res.returncode, stderr)
    return res


PROGRESS_INTERVAL = 1.0


def progress_line(verb, size, rate, percent, name, width=None):
    """'  packing 1.2 GiB, 84 MiB/s, 35% (site_...tar.zst)'.

    With width the filename is shortened so the line never wraps: a wrapped
    line breaks the \r redraw and leaves garbage on the previous row.
    """
    parts = [fmt_bytes(size), f"{fmt_bytes(rate)}/s"]
    if percent is not None:
        parts.append(f"{percent:.0f}%")
    numbers = ", ".join(parts)
    if width:
        head = f"  {verb} {numbers} ("
        keep = width - len(head) - 1
        if keep < 8:
            return f"  {verb} {numbers}"[:width]
        if len(name) > keep:
            name = name[:keep - 3] + "..."
        return head + name + ")"
    return f"  {verb} {numbers} ({name})"


def _file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _read_bytes(pid):
    """Bytes read by the process, from /proc/<pid>/io (Linux).

    For 'tar | zstd' this is the uncompressed tar stream, so it can be
    compared with the source size to get a percentage.
    """
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("rchar:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _current_file(files, size):
    """The file a sequential tar is writing at the given output size."""
    total = 0
    for path, file_size in files:
        total += file_size
        if size <= total:
            return path
    return files[-1][0] if files else None


def _wait_with_progress(procs, out_path, verb, total, progress_files=None,
                        show_files=False):
    """Wait for the pipeline, redrawing a progress line once a second.

    The size comes from the output file itself, so no data passes through
    Python; the percentage (debug mode only) compares the bytes the last
    stage has read with the precomputed source size.
    """
    last = procs[-1]
    name = Path(out_path).name
    width = 79
    try:
        columns = os.get_terminal_size(sys.stderr.fileno()).columns
        if columns >= 20:              # 0x0 before the first resize
            width = columns - 1
    except (OSError, ValueError, AttributeError):
        pass
    shown_width, size = 0, 0
    previous = time.monotonic()
    while True:
        try:
            last.wait(timeout=PROGRESS_INTERVAL)
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            current = _file_size(out_path) or 0
            read = _read_bytes(last.pid) if total else None
            percent = min(99.0, 100.0 * read / total) if (total and read) else None
            shown_name = name
            if show_files and progress_files:
                shown_name = _current_file(progress_files, current) or name
                percent = None
            rate = max(0.0, (current - size) / (now - previous)) if now > previous else 0
            line = progress_line(verb, current, rate, percent, shown_name, width)
            # A shorter line must overwrite the tail of the previous one.
            if len(line) < shown_width:
                line += " " * (shown_width - len(line))
            else:
                shown_width = len(line)
            sys.stderr.write("\r" + line)
            sys.stderr.flush()
            size, previous = current, now
    if shown_width:
        sys.stderr.write("\r" + " " * shown_width + "\r")
        sys.stderr.flush()
    return [p.wait() for p in procs]


def run_pipeline(stages, out_path, env=None, last_writes_file=False,
                 progress=None, total=None, progress_files=None,
                 show_files=False, tolerate=None):
    """Run a chain of commands connected by pipes; the last one writes out_path.

    last_writes_file=True is for tools that create the archive themselves
    (rar), instead of streaming to stdout.

    progress="packing" draws a live line on the terminal (only under
    --verbose/debug and only with a tty); total is the uncompressed source
    size and enables the percentage in debug mode.

    tolerate maps stage index to exit codes that are accepted with a warning
    (GNU tar returns 1 when a file changed while it was being read).
    """
    tolerate = tolerate or {}
    if DRY:
        for cmd in stages:
            LOG.info("dry-run: %s", _mask_cmd(cmd))
        LOG.info("dry-run: output -> %s", out_path)
        return
    err_files, procs, out_fh, prev = [], [], None, None
    try:
        for i, cmd in enumerate(stages):
            last = i == len(stages) - 1
            ef = tempfile.TemporaryFile()
            err_files.append(ef)
            if last and not last_writes_file:
                fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                             | os.O_NOFOLLOW, 0o600)
                out_fh = os.fdopen(fd, "wb")
                stdout = out_fh
            elif last:
                stdout = subprocess.DEVNULL
            else:
                stdout = subprocess.PIPE
            LOG.debug("run: %s", _fmt_cmd(cmd))
            proc = subprocess.Popen(
                cmd, stdin=prev if prev is not None else subprocess.DEVNULL,
                stdout=stdout, stderr=ef, env=env,
            )
            if prev is not None:
                prev.close()
            prev = None if last else proc.stdout
            procs.append(proc)
        if progress and VERBOSE and sys.stderr.isatty():
            codes = _wait_with_progress(procs, out_path, progress, total,
                                        progress_files, show_files)
        else:
            codes = [p.wait() for p in procs]
        errors = []
        for ef in err_files:
            ef.seek(0)
            errors.append(ef.read().decode("utf-8", "replace"))
    finally:
        if out_fh:
            out_fh.close()
        for ef in err_files:
            ef.close()
    for i, (code, cmd, stderr) in enumerate(zip(codes, stages, errors)):
        if code == 0:
            continue
        if code in (tolerate.get(i) or ()):
            tail = "; ".join(line.strip() for line in stderr.splitlines()
                             if line.strip())[:500]
            LOG.warning("%s exited with %d%s", Path(cmd[0]).name, code,
                        f": {tail}" if tail else "")
            continue
        raise CommandError(_fmt_cmd(cmd), code, stderr)
    return


