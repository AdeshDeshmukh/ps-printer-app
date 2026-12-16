"""Fork-only Linux CI. Migrate a stopped, drained test queue on disposable volumes."""

from contextlib import contextmanager, ExitStack
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
from queue import Queue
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


def mounts(pair, source=False):
    paths = ("/old-data", "/old-spool") if source else (DATA, SPOOL)
    return [
        item
        for name, path in zip(pair, paths, strict=True)
        for item in ("-v", f"{name}:{path}" + (":ro" if source else ""))
    ]


def helper(image, pair, script, *, source=None, data=None, root=False, params=()):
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
        args += mounts(source, True)
    return docker(
        *args,
        *mounts(pair),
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
test -z "$spool" || { echo 'Spool is not empty. Stop the migration.'; exit 42; }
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
  test "$(stat -c '%u:%g:%a' "$dir")" = "1001:$5:755"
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
        ppd.replace(b"Generic PostScript Printer", b"Testvendor Migrationproof")
        .replace(b"(PostScript Printer)", b"(Testvendor Migrationproof)")
        .replace(b'"Generic"', b'"Testvendor"')
        .replace(b'"CMD:PS;"', b'"MFG:Testvendor;MDL:Migrationproof;CMD:PS;"')
    )
    helper(image, pair, 'umask 022; cat > "$4"', data=ppd)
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
        "-o",
        "log-level=debug",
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
        print(docker("logs", "--tail", "60", cid))
        raise
    finally:
        docker("rm", "-f", cid)


def location(port, value, *, change=False):
    # Ask the running queue directly. Reading the on-disk state alone can miss a failed load.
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
ATTR keyword requested-attributes printer-location,printer-name
STATUS successful-ok
EXPECT printer-name WITH-VALUE {QUEUE}
EXPECT printer-location WITH-VALUE {value}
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
        except OSError:
            return
        with conn:
            conn.settimeout(15)
            try:
                with conn.makefile("rb") as stream:
                    payload = stream.read(4 * 1024 * 1024)
            except OSError:
                continue
            if payload:
                captures.put(payload)


def print_job(cid, port, captures, marker):
    document = f"""%!PS-Adobe-3.0
%%Pages: 1
%%EndComments
%%Page: 1 1
/Helvetica findfont 12 scalefont setfont
72 720 moveto ({marker}) show
showpage
%%Trailer
%%EOF
"""
    docker("exec", "-i", cid, "sh", "-ec", "cat > /tmp/test.ps", data=document.encode())
    docker(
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

    def completed():
        logs = docker("logs", cid)
        check(not re.search(r"(Aborted|Canceled), job-impressions-completed=", logs), "Job failed")
        return "Completed, job-impressions-completed=" in logs

    wait_for(completed, f"No completed job for {marker}", 90)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        payload = captures.get(timeout=15)
        if b"%!PS" in payload and marker.encode() in payload and b"showpage" in payload:
            print(f"{marker} received {len(payload)} bytes of PostScript on loopback")
            return
    raise RuntimeError(f"No matching PostScript payload for {marker}")


def verify_ppd(cid, digest):
    check(docker("exec", cid, "sha256sum", PPD).split()[0] == digest, "PPD changed")
    check(f"Using PPD {PPD}" in docker("logs", cid), "Queue did not select the user PPD")


def main():
    baseline, candidate = os.environ["BASELINE"], os.environ["CANDIDATE"]
    check(baseline != candidate, "Images must differ")
    for image in (baseline, candidate):
        check(re.fullmatch("sha256:[0-9a-f]{64}", image), "Expected loaded image ID")
    with ExitStack() as stack:
        original = new_pair(stack)
        gid = helper(baseline, original, "id -g")
        check(gid.isdecimal() and helper(baseline, original, "id -gn") == "lp", "Expected lp")
        driver, digest = prepare_queue(baseline, original)
        captures = Queue()
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        Thread(target=receive, args=(listener, captures), daemon=True).start()
        print("Seed baseline queue with", driver)
        with server(baseline, original, 1001, gid) as (cid, port):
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
            location(port, "before", change=True)
            verify_ppd(cid, digest)
            print_job(cid, port, captures, "PS43-BASELINE")
        manifest = helper(baseline, original, INVENTORY, root=True)
        print("Stopped baseline\n" + manifest)
        trial = clone(stack, baseline, original, manifest)
        rollback = clone(stack, baseline, original, manifest)
        try:
            migrate(candidate, trial, manifest, gid)
            with server(candidate, trial, 1000, 1000) as (cid, port):
                location(port, "before")
                verify_ppd(cid, digest)
                location(port, "after", change=True)
            print("Restart candidate without adding a queue")
            with server(candidate, trial, 1000, 1000) as (cid, port):
                location(port, "after")
                verify_ppd(cid, digest)
                print_job(cid, port, captures, "PS43-RESTART")
        finally:
            # Keep the original offline. Roll back with a different writable copy.
            print("Verify rollback using baseline and independent original data")
            try:
                with server(baseline, rollback, 1001, gid) as (cid, port):
                    location(port, "before")
                    verify_ppd(cid, digest)
                    print_job(cid, port, captures, "PS43-ROLLBACK")
            finally:
                check(
                    helper(baseline, original, INVENTORY, root=True) == manifest, "Original changed"
                )
                print("Original file hashes, ownership and modes are unchanged")


if __name__ == "__main__":
    main()
