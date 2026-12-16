"""Fork-only Linux CI. Migrate a stopped, drained test queue on disposable volumes."""

from contextlib import contextmanager, ExitStack
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import plistlib
from queue import Empty, Queue
import re
import socket
import subprocess
import tempfile
from threading import Thread
import time

APP = "ps-printer-app"
DATA, SPOOL, RUNTIME = (f"/var/{part}/{APP}" for part in ("lib", "spool", "run"))
STATE = DATA + "/ps-printer-app.state"
PPD = DATA + "/ppd/migration.ppd"
QUEUE = "psmigration"
MODEL = "Testvendor Migrationproof"
IPP_CANCELED, IPP_ABORTED, IPP_COMPLETED = 7, 8, 9
BACKEND = "/usr/libexec/ps-printer-app/backend/socket"
PROBE = "./socket-probe"


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*args, data=None):
    p = subprocess.run(
        ["docker", *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90
    )
    text = p.stdout.decode(errors="replace")
    check(p.returncode == 0, f"docker {args[0]} failed\n{text[-3000:]}")
    return text.strip()


def new_pair(stack):
    pair = []
    for _ in range(2):
        volume = docker("volume", "create")
        check(re.fullmatch("[a-f0-9]{64}", volume), "Expected an anonymous volume")
        stack.callback(docker, "volume", "rm", volume)
        pair.append(volume)
    return pair


def mounts(pair, *, source=False, nocopy=False):
    paths = ("/old-data", "/old-spool") if source else (DATA, SPOOL)
    args = []
    for name, path in zip(pair, paths, strict=True):
        if source or nocopy:
            spec = f"type=volume,src={name},dst={path},volume-nocopy"
            args += ["--mount", spec + (",readonly" if source else "")]
        else:
            args += ["-v", f"{name}:{path}"]
    return args


def helper(image, pair, script, *, source=None, data=None, root=False, params=(), initialize=False):
    args = ["run", "--rm", "--pull=never", "--network", "none", "--cap-drop=ALL", "-i"]
    if root:
        args += [
            "--user",
            "0:0",
            "--cap-add=CHOWN",
            "--cap-add=FOWNER",
            "--cap-add=FSETID",
            "--cap-add=DAC_OVERRIDE",
        ]
    if source:
        check(set(pair).isdisjoint(source), "Source and destination overlap")
        args += mounts(source, source=True)
    # A drained spool is empty. Docker can reset its mode from the image before stat runs.
    return docker(
        *args,
        *mounts(pair, nocopy=not initialize),
        "--entrypoint",
        "/bin/sh",
        image,
        "-ec",
        script,
        "sh",
        DATA,
        SPOOL,
        STATE,
        PPD,
        *params,
        data=data,
    )


# Operate only on the known, drained fixture. Reject extra files, links and jobs.
INVENTORY = r"""
for dir in "$1" "$1/ppd" "$2"; do
  test -d "$dir" && test ! -L "$dir" || exit 41
done
export LC_ALL=C
spool=$(ls -A "$2")
test -z "$spool" || { echo 'Spool is not empty. Stop the migration.'; ls -lan "$2"; exit 42; }
test "$(ls -A "$1/ppd")" = migration.ppd || { echo 'Unexpected PPD collection'; exit 42; }
if [ "$(ls -A "$1")" != "$(printf 'ppd\nps-printer-app.state\n')" ]; then
  echo 'Unexpected data directory contents'
  ls -lan "$1"
  exit 42
fi
for file in "$3" "$4"; do
  test -f "$file" && test ! -L "$file" && test "$(stat -c %h "$file")" = 1 || exit 43
done
stat -c '%n %u:%g %a' "$1" "$1/ppd" "$2" "$3" "$4"
sha256sum "$3" "$4"
"""

MIGRATE = r"""
for dir in "$1" "$1/ppd" "$2"; do
  actual=$(stat -c '%u:%g:%a' "$dir")
  if [ "$actual" != "1001:$5:755" ]; then
    echo "Unexpected directory metadata for $dir (expected 1001:$5:755, got $actual)" >&2
    exit 44
  fi
done
for file in "$3" "$4"; do
  test "$(stat -c '%u:%g' "$file")" = "1001:$5"
done
chmod 2775 "$1" "$1/ppd" "$2"
chown 1000 "$3"
"""


def clone(stack, image, original, manifest):
    copy = new_pair(stack)
    helper(
        image, copy, 'cp -a /old-data/. "$1/"\ncp -a /old-spool/. "$2/"', source=original, root=True
    )
    check(helper(image, copy, INVENTORY, root=True) == manifest, "Copy differs from source")
    return copy


def migrate(image, copy, manifest, gid):
    # Recheck the fixture inside the helper immediately before changing metadata.
    helper(image, copy, INVENTORY + MIGRATE, root=True, params=(gid,))
    expected = manifest
    for path in (DATA, DATA + "/ppd", SPOOL):
        expected = expected.replace(f"{path} 1001:{gid} 755", f"{path} 1001:{gid} 2775")
    expected = expected.replace(f"{STATE} 1001:", f"{STATE} 1000:")
    actual = helper(image, copy, INVENTORY, root=True)
    print("Migrated copy\n" + actual)
    check(actual == expected, "Unexpected metadata change or content mismatch")


def prepare_queue(image, pair):
    # Install a unique copy in the user PPD collection before starting the server.
    ppd = Path("baseline/generic-ps-printer.ppd").read_bytes()
    ppd = (
        ppd.replace(b"Generic PostScript Printer", MODEL.encode())
        .replace(b"(PostScript Printer)", f"({MODEL})".encode())
        .replace(b'"Generic"', b'"Testvendor"')
        .replace(b'"CMD:PS;"', b'"MFG:Testvendor;MDL:Migrationproof;CMD:PS;"')
    )
    helper(image, pair, 'umask 022; cat > "$4"', data=ppd, initialize=True)
    listing = docker(
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--cap-drop=ALL",
        *mounts(pair),
        image,
        "drivers",
    )
    drivers = {
        line.split()[0]
        for line in listing.splitlines()
        if line.strip() and "migrationproof" in line.split()[0].lower()
    }
    check(len(drivers) == 1, f"Expected one fixture driver, got {drivers}")
    return drivers.pop(), sha256(ppd).hexdigest()


def wait_for(predicate, reason, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)
    raise TimeoutError(reason)


def ready(port):
    client = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request("GET", "/", headers={"Host": f"localhost:{port}"})
        return client.getresponse().status == 200
    except (OSError, HTTPException):
        return False
    finally:
        client.close()


@contextmanager
def server(image, pair, uid, gid):
    # The GitHub-hosted Linux runner and app share loopback. No host paths are mounted.
    with socket.create_server(("127.0.0.1", 0)) as reservation:
        port = reservation.getsockname()[1]
    identity = [] if uid == 1001 else ["--user", "1000:1000", "--group-add", "lp"]
    cid = docker(
        "run",
        "-d",
        "--pull=never",
        "--network",
        "host",
        "--cap-drop=ALL",
        *identity,
        "--tmpfs",
        f"{RUNTIME}:rw,uid={uid},gid={gid},mode=0700",
        *mounts(pair),
        image,
        "-o",
        f"server-port={port}",
        "-o",
        "listen-hostname=127.0.0.1",
        # Debug logging leaves a copy of each completed job in the spool.
        "-o",
        "log-level=info",
        "server",
    ).splitlines()[-1]
    try:
        wait_for(lambda: ready(port), "Application startup timed out")
        check(docker("exec", cid, "id", "-u") == str(uid), "Wrong application UID")
        yield cid, port
        docker("stop", "-t", "25", cid)
        check(docker("inspect", "-f", "{{.State.ExitCode}}", cid) == "0", "Unclean server stop")
        check("Unable to create system state file" not in docker("logs", cid), "State save failed")
    except Exception:
        # Repeated IPP queries can push the backend messages out of the log tail.
        try:
            logs = [line for line in docker("logs", cid).splitlines() if "envp[" not in line]
            backend = [
                line
                for line in logs
                if re.search(
                    r"cfFilterChain|cfFilterP(Open|Close)|Backend:|cfFilterExternal \(socket\)|job-impressions-completed=",
                    line,
                )
            ]
            print("Recent backend messages", *backend[-25:], sep="\n")
            print("Server log tail", *logs[-30:], sep="\n")
            print(
                docker(
                    "exec",
                    cid,
                    "sh",
                    "-c",
                    'id; ls -l "$BACKEND_DIR/socket"; test -x "$BACKEND_DIR/socket" && echo "socket executable"',
                )
            )
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"Additional server diagnostics unavailable: {exc}")
        raise
    finally:
        docker("rm", "-f", cid)


def check_queue(port, value, *, change=False):
    # The active driver reports the fixture PPD's nickname as its make and model.
    common = """GROUP operation-attributes-tag
ATTR charset attributes-charset utf-8
ATTR language attributes-natural-language en
ATTR uri printer-uri $uri
ATTR name requesting-user-name tester"""
    tests = ""
    if change:
        tests += f"""{{
OPERATION Set-Printer-Attributes
{common}
GROUP printer-attributes-tag
ATTR text printer-location {value}
STATUS successful-ok
}}
"""
    tests += f"""{{
OPERATION Get-Printer-Attributes
{common}
ATTR keyword requested-attributes printer-location,printer-name,printer-make-and-model
STATUS successful-ok
EXPECT printer-name WITH-VALUE {QUEUE}
EXPECT printer-location WITH-VALUE {value}
EXPECT printer-make-and-model OF-TYPE text COUNT 1 WITH-VALUE "{MODEL}"
}}
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "queue.test"
        path.write_text(tests)
        subprocess.run(
            ["ipptool", "-t", "-T", "10", f"ipp://localhost:{port}/ipp/print/{QUEUE}", str(path)],
            check=True,
            timeout=35,
        )


def receive(listener, captures):
    while True:
        try:
            conn, _ = listener.accept()
        except OSError as exc:
            print(f"Loopback accept stopped: {exc}")
            return
        with conn:
            print("Loopback connected")
            conn.settimeout(15)
            payload = bytearray()
            try:
                while chunk := conn.recv(65536):
                    if not payload:
                        print(f"Loopback first read: {len(chunk)} bytes")
                    payload.extend(chunk)
                    if len(payload) > 4 * 1024 * 1024:
                        raise OSError("page exceeds the 4 MiB fixture limit")
            except OSError as exc:
                print(f"Loopback read error after {len(payload)} bytes: {exc}")
                continue
            print(f"Loopback EOF after {len(payload)} bytes")
            if payload:
                captures.put(payload)


def job_status(port, job_id):
    # Use the numeric ID returned by submit -u, including after a queue restart.
    query = f"""{{
OPERATION Get-Job-Attributes
GROUP operation-attributes-tag
ATTR charset attributes-charset utf-8
ATTR language attributes-natural-language en
ATTR uri printer-uri $uri
ATTR integer job-id {job_id}
ATTR keyword requested-attributes job-id,job-state,job-state-reasons
STATUS successful-ok
EXPECT job-id
EXPECT job-state
EXPECT job-state-reasons
}}
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "job.test"
        path.write_text(query)
        result = subprocess.run(
            [
                "ipptool",
                "-X",
                "-L",
                "-T",
                "3",
                f"ipp://localhost:{port}/ipp/print/{QUEUE}",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=5,
        )
    (test,) = plistlib.loads(result.stdout)["Tests"]
    (job,) = [group for group in test["ResponseAttributes"] if "job-id" in group]
    check(job["job-id"] == job_id, f"Unexpected IPP job-id {job['job-id']}, expected {job_id}")
    reasons = job["job-state-reasons"]
    return job["job-state"], [reasons] if isinstance(reasons, str) else reasons


def page(marker):
    return f"""%!PS-Adobe-3.0
%%Pages: 1
%%EndComments
%%Page: 1 1
/Helvetica findfont 12 scalefont setfont
72 720 moveto ({marker}) show
showpage
%%Trailer
%%EOF
""".encode()


def print_job(cid, port, captures, marker):
    docker("exec", "-i", cid, "sh", "-ec", "cat > /tmp/test.ps", data=page(marker))
    submitted = docker(
        "exec",
        cid,
        APP,
        "submit",
        "-u",
        f"ipp://localhost:{port}/ipp/print/{QUEUE}",
        "-o",
        "document-format=application/postscript",
        "/tmp/test.ps",
    )

    check(re.fullmatch(r"[1-9][0-9]*", submitted), f"Invalid submitted job-id {submitted!r}")
    job_id = int(submitted)
    print(f"{marker} submitted as job {job_id}")
    deadline = time.monotonic() + 90
    state, reasons, matched = None, [], False
    query_error = None
    while time.monotonic() < deadline:
        # A completed job and a complete page may arrive in either order.
        if state != IPP_COMPLETED:
            try:
                status = job_status(port, job_id)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
                detail = (exc.stderr or b"").decode(errors="replace").strip()
                error = detail[-500:] or str(exc)
                if error != query_error:
                    print(f"{marker} IPP job query failed: {error}")
                query_error = error
            else:
                query_error = None
                if status != (state, reasons):
                    state, reasons = status
                    print(f"{marker} job {job_id} state={state} reasons={reasons}")
                if state == IPP_COMPLETED:
                    deadline = time.monotonic() + 15
        while not matched:
            try:
                payload = captures.get_nowait()
            except Empty:
                break
            matched = b"%!PS" in payload and marker.encode() in payload and b"showpage" in payload
            print(f"{marker} loopback bytes={len(payload)} matched={matched}")
        if state in (IPP_CANCELED, IPP_ABORTED) or "job-completed-with-errors" in reasons:
            raise RuntimeError(
                f"{marker} job {job_id} failed: state={state} reasons={reasons} matched={matched}"
            )
        if state == IPP_COMPLETED and matched:
            print(f"{marker} job {job_id} completed with matching PostScript")
            return
        time.sleep(1)
    raise TimeoutError(
        f"{marker} job {job_id} timed out: state={state} reasons={reasons} matched={matched} "
        f"query_error={query_error}"
    )


def verify_ppd(cid, digest):
    check(docker("exec", cid, "sha256sum", PPD).split()[0] == digest, "PPD changed")


def check_backend(cid, baseline):
    check(docker("inspect", "-f", "{{.Image}}", cid) == baseline, "Baseline image changed")
    print("Baseline", baseline, docker("exec", cid, "id"), BACKEND)
    print(docker("exec", cid, "sh", "-c", "rpm -q cups || echo 'CUPS version unavailable'"))
    hashes = docker("exec", cid, "sha256sum", BACKEND, "/usr/lib/cups/backend/socket").splitlines()
    check(len(hashes) == 2 and hashes[0].split()[0] == hashes[1].split()[0], "Socket copies differ")
    print("Socket SHA-256", hashes[0].split()[0])


def direct_socket(cid):
    # Use an independent port and marker. Direct bytes must never satisfy a queue check.
    document = page("PS43-DIRECT")
    docker("cp", PROBE, f"{cid}:/tmp/ps43-direct")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        uri = f"socket://127.0.0.1:{listener.getsockname()[1]}/?waiteof=false"
        started = time.monotonic()
        # Record the connection even if the process reported a nonzero exit.
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                "-e",
                f"DEVICE_URI={uri}",
                cid,
                "/tmp/ps43-direct",
                "--direct",
            ],
            input=document,
            capture_output=True,
            timeout=30,
        )
        print(f"PS43-DIRECT exit={result.returncode} elapsed={time.monotonic() - started:.2f}s")
        print(result.stderr[-500:].decode(errors="replace"))
        # One small page fits in the socket buffer. The backend does not wait for a reply.
        listener.settimeout(3)
        try:
            conn, _ = listener.accept()
        except TimeoutError as exc:
            raise RuntimeError("PS43-DIRECT no connection recorded") from exc
        with conn:
            print("PS43-DIRECT connected")
            conn.settimeout(3)
            with conn.makefile("rb") as stream:
                received = stream.read(len(document) + 1)
        print(f"PS43-DIRECT bytes={len(received)} exact={received == document}")
        check(result.returncode == 0, "Direct backend exited unsuccessfully")
        check(received == document, "Direct backend did not deliver the exact control page")


def seed_queue(cid, port, driver, digest, listener):
    docker(
        "exec",
        cid,
        APP,
        "add",
        "-u",
        f"ipp://localhost:{port}/ipp/system",
        "-d",
        QUEUE,
        "-m",
        driver,
        "-v",
        f"cups:socket://127.0.0.1:{listener.getsockname()[1]}/?waiteof=false",
    )
    check_queue(port, "before", change=True)
    verify_ppd(cid, digest)


def trace_queue(baseline, gid):
    # Only this disposable container gets a wrapper. Never change the original volumes.
    with ExitStack() as stack:
        pair = new_pair(stack)
        driver, digest = prepare_queue(baseline, pair)
        captures = Queue()
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        Thread(target=receive, args=(listener, captures), daemon=True).start()
        with server(baseline, pair, 1001, gid) as (cid, port):
            check_backend(cid, baseline)
            seed_queue(cid, port, driver, digest, listener)
            docker("cp", PROBE, f"{cid}:{BACKEND}")
            try:
                print_job(cid, port, captures, "PS43-TRACE")
            finally:
                for _ in range(10):
                    log = docker(
                        "exec", cid, "sh", "-c", "cat /tmp/ps43-socket.log 2>/dev/null || :"
                    )
                    if "socket exit=" in log:
                        break
                    time.sleep(0.3)
                print("Diagnostic queue", log or "No backend invocation recorded", sep="\n")


def main():
    baseline, candidate = os.environ["BASELINE"], os.environ["CANDIDATE"]
    check(baseline != candidate, "Images must differ")
    for image in (baseline, candidate):
        check(re.fullmatch("sha256:[0-9a-f]{64}", image), "Expected loaded image ID")
    with ExitStack() as stack:
        original = new_pair(stack)
        gid = helper(baseline, original, "id -g", initialize=True)
        check(gid.isdecimal() and helper(baseline, original, "id -gn") == "lp", "Expected lp")
        driver, digest = prepare_queue(baseline, original)
        captures = Queue()
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        Thread(target=receive, args=(listener, captures), daemon=True).start()
        print("Seed baseline queue with", driver)
        with server(baseline, original, 1001, gid) as (cid, port):
            check_backend(cid, baseline)
            seed_queue(cid, port, driver, digest, listener)
            direct_error = None
            try:
                direct_socket(cid)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                direct_error = exc
                print("Direct control failed. Still checking the original queue.", exc)
            try:
                print_job(cid, port, captures, "PS43-BASELINE")
            except (RuntimeError, TimeoutError):
                print("Baseline queue failed. Tracing a fresh queue for evidence only.")
                try:
                    trace_queue(baseline, gid)
                except Exception as exc:
                    print("Diagnostic queue also failed", exc)
                raise
            if direct_error is not None:
                raise direct_error
        manifest = helper(baseline, original, INVENTORY, root=True)
        print("Stopped baseline\n" + manifest)
        trial = clone(stack, baseline, original, manifest)
        rollback = clone(stack, baseline, original, manifest)
        try:
            migrate(candidate, trial, manifest, gid)
            with server(candidate, trial, 1000, 1000) as (cid, port):
                check_queue(port, "before")
                verify_ppd(cid, digest)
                check_queue(port, "after", change=True)
            print("Restart candidate without adding a queue")
            with server(candidate, trial, 1000, 1000) as (cid, port):
                check_queue(port, "after")
                verify_ppd(cid, digest)
                print_job(cid, port, captures, "PS43-RESTART")
        finally:
            # Keep the original offline. Roll back with a different writable copy.
            print("Verify rollback using baseline and independent original data")
            try:
                with server(baseline, rollback, 1001, gid) as (cid, port):
                    check_queue(port, "before")
                    verify_ppd(cid, digest)
                    print_job(cid, port, captures, "PS43-ROLLBACK")
            finally:
                check(
                    helper(baseline, original, INVENTORY, root=True) == manifest, "Original changed"
                )
                print("Original file hashes, ownership and modes are unchanged")


if __name__ == "__main__":
    main()
