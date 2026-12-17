"""Fork diagnostics. Check Quadlet output separately from the rootless app lifecycle."""

from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import traceback

APP = "ps-printer-app"
QUEUE = "ps43persist"
DATA = f"/var/lib/{APP}"
SPOOL = f"/var/spool/{APP}"
RUNTIME = f"/var/run/{APP}"
USB = "/dev/bus/usb"
BUS = "/run/dbus/system_bus_socket"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def validate_unit(output, label, usb_present):
    # Read the generated service, never the echoed [X-Container] source fields.
    header, _, body = output.partition("\n")
    require(re.fullmatch(r"---(?:.*/)?ps-printer-app\.service---", header), "Expected user unit")
    service = re.search(r"(?ms)^\[Service\]\n(.*?)(?=^\[|\Z)", body)
    require(service, "Missing generated Service section")
    starts = re.findall(r"^ExecStart=(.+)$", service[1], re.M)
    require(len(starts) == 1, "Expected exactly one generated ExecStart")
    args = shlex.split(starts[0])
    require(Path(args[0]).name == "podman" and "run" in args, "Expected podman run")
    require(args[-1] == f"localhost/{APP}:{label}", "Unexpected service image")

    def values(*keys):
        result = []
        for i, arg in enumerate(args[:-1]):
            key, sep, value = arg.partition("=")
            if key in keys:
                result.append(value if sep else args[i + 1])
        return result

    candidate = label == "candidate"
    expected = {
        "--network": ["host"],
        "--name": [APP],
        "--userns": ["keep-id"] if candidate else [],
        "--user": ["%U:%G"] if candidate else [],
        "--group-add": ["lp"] if candidate else [],
        "--tmpfs": [RUNTIME] if candidate else [],
        "--device": [f"{USB}:{USB}:rwm"] if usb_present or not candidate else [],
    }
    for key, wanted in expected.items():
        require(values(key) == wanted, f"Unexpected {key} in generated command")
    require([v.lower() for v in values("--cap-drop")] == ["all"], "Missing capability drop")
    mounts = [f"{BUS}:{BUS}:ro", f"{APP}-data:{DATA}", f"{APP}-spool:{SPOOL}"]
    require(sorted(values("-v", "--volume")) == sorted(mounts), "Unexpected service mounts")
    timeout = "infinity" if candidate else "60s"
    require(f"TimeoutStartSec={timeout}" in service[1].splitlines(), "Wrong timeout")
    require("Restart=on-failure" in service[1].splitlines(), "Wrong restart policy")


def generate():
    generator = next(
        (
            path
            for path in (
                "/usr/lib/systemd/system-generators/podman-system-generator",
                "/usr/lib/systemd/user-generators/podman-user-generator",
                "/usr/libexec/podman/quadlet",
            )
            if os.access(path, os.X_OK)
        ),
        None,
    )
    require(generator, "Runner lacks the Podman Quadlet generator")
    require(Path("/sys/fs/cgroup/cgroup.controllers").exists(), "Quadlet requires cgroup v2")
    for label in ("baseline", "candidate"):
        unit = Path(label) / "packaging/quadlet/ps-printer-app.container"
        with tempfile.TemporaryDirectory() as directory:
            content, count = re.subn(
                r"^Image=.*$", f"Image=localhost/{APP}:{label}", unit.read_text(), flags=re.M
            )
            require(count == 1, "Expected one Image entry")
            (Path(directory) / unit.name).write_text(content)
            out = subprocess.check_output(
                [generator, "--user", "--dryrun"],
                env={**os.environ, "QUADLET_UNIT_DIRS": directory},
                text=True,
                timeout=30,
            )
            print(label, out, sep="\n")
            validate_unit(out, label, Path(USB).exists())


def podman(*args):
    # Preserve the identity and permission diagnostics even if a probe fails.
    result = subprocess.run(["podman", *args], stdout=subprocess.PIPE, text=True, timeout=240)
    if result.returncode:
        print(result.stdout[-3000:])
        result.check_returncode()
    return result.stdout.strip()


def wait_ready(port):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        client = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            client.request("GET", "/", headers={"Host": f"localhost:{port}"})
            if client.getresponse().status == 200:
                return
        except (OSError, HTTPException):
            pass
        finally:
            client.close()
        time.sleep(1)
    raise RuntimeError("Rootless application did not return HTTP 200")


IPP = """{
NAME "Find saved queue"
OPERATION Get-Printer-Attributes
GROUP operation-attributes-tag
ATTR charset attributes-charset utf-8
ATTR language attributes-natural-language en
ATTR uri printer-uri $uri
ATTR keyword requested-attributes printer-name
STATUS successful-ok
EXPECT printer-name WITH-VALUE ps43persist
}
{
NAME "Print marked page"
OPERATION Print-Job
GROUP operation-attributes-tag
ATTR charset attributes-charset utf-8
ATTR language attributes-natural-language en
ATTR uri printer-uri $uri
ATTR name requesting-user-name tester
ATTR mimeMediaType document-format application/postscript
FILE $filename
STATUS successful-ok
STATUS successful-ok-ignored-or-substituted-attributes
EXPECT job-id
DISPLAY job-id
}
{
NAME "Wait for this job to complete"
OPERATION Get-Job-Attributes
GROUP operation-attributes-tag
ATTR charset attributes-charset utf-8
ATTR language attributes-natural-language en
ATTR uri printer-uri $uri
ATTR integer job-id $job-id
ATTR keyword requested-attributes job-id,job-state,job-state-reasons
STATUS successful-ok
EXPECT job-id WITH-VALUE $job-id
EXPECT job-state WITH-VALUE 9 REPEAT-NO-MATCH REPEAT-LIMIT 45
DISPLAY job-state-reasons
}
"""


def print_page(uri, sink, marker):
    with tempfile.TemporaryDirectory() as tmp:
        page, test = Path(tmp) / "page.ps", Path(tmp) / "print.test"
        page.write_text(
            "%!PS-Adobe-3.0\n%%Pages: 1\n%%Page: 1 1\n/Courier findfont 14 scalefont setfont\n"
            f"72 720 moveto ({marker}) show\nshowpage\n%%EOF\n"
        )
        test.write_text(IPP)
        test_run = subprocess.run(
            ["ipptool", "-t", "-L", "-T", "5", "-f", str(page), uri, str(test)],
            text=True,
            timeout=75,
            stdout=subprocess.PIPE,
        )
        result = test_run.stdout
        print(result)
        test_run.check_returncode()
        require("job-completed-with-errors" not in result, "IPP job completed with errors")
    # Only one small page is in flight. Completion alone cannot prove delivery.
    sink.settimeout(15)
    with sink.accept()[0] as conn:
        conn.settimeout(15)
        with conn.makefile("rb") as stream:
            payload = stream.read(4 * 1024 * 1024 + 1)
    require(
        len(payload) <= 4 * 1024 * 1024
        and all(part in payload for part in (b"%!PS", marker.encode(), b"showpage")),
        f"{marker} missing or invalid",
    )
    print(f"{marker} received {len(payload)} matching PostScript bytes")


PROBE = """
id
test "$(id -u)" = "$1" && test "$(id -g)" = "$2" || exit 1
id -Gn | grep -qw lp
owner=$1:$2
variant=$3
shift 3
runtime=$(readlink -f "$1")
echo "workdir=$(pwd -P) runtime=$runtime"
test "$(pwd -P)" = "$runtime"
mount=none
while read -r _ _ _ _ dest rest; do
    if [ "$dest" = "$runtime" ]; then
        mount=$rest
        echo "mountinfo $dest $rest"
    fi
done < /proc/self/mountinfo
fs=$(stat -f -c %T "$runtime")
echo "runtime filesystem=$fs mount=$mount"
failed=0
case "$variant" in
    bare|owned)
        if [ "$mount" = none ] || [ "$fs" != tmpfs ]; then
            echo "Expected a tmpfs at $runtime"
            failed=1
        fi ;;
    omitted)
        if [ "$mount" != none ]; then
            echo "Unexpected mount at $runtime"
            failed=1
        fi ;;
    *) exit 2 ;;
esac
if [ "$variant" = owned ] && [ "$(stat -c '%u:%g %a' "$runtime")" != "$owner 700" ]; then
    echo "Expected $owner mode 700"
    failed=1
fi
for dir do
    stat -c "%n %u:%g %a" "$dir" || failed=1
    if file=$(mktemp "$dir/.ps43.XXXXXX") && rm "$file"; then
        echo "WRITE PASS $dir"
    else
        echo "WRITE FAIL $dir"
        failed=1
    fi
done
exit "$failed"
"""


def runtime(image):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "Expected candidate image ID")
    uid, gid = os.getuid(), os.getgid()
    require(uid != 0, "Must run rootless")
    # Podman 4.9 turns U into uid/gid for tmpfs. Never apply it to persistent volumes.
    variants = {
        "bare": ["--tmpfs", RUNTIME],
        "omitted": [],
        "owned": ["--tmpfs", f"{RUNTIME}:rw,U,mode=0700"],
    }
    failures = []
    for name, options in variants.items():
        print(f"::group::Runtime {name} {options}")
        try:
            trial(image, uid, gid, name, options)
        except Exception as exc:
            traceback.print_exc()
            failures.append(name)
            result = f"FAIL ({type(exc).__name__}, see log)"
        else:
            result = "PASS (writes and both deliveries with one saved queue)"
        finally:
            print("::endgroup::")
        line = f"- Runtime {name} — {result}"
        print(line)
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as out:
                print(line, file=out)
    require(not failures, f"Failed runtime configurations: {', '.join(failures)}")


def trial(image, uid, gid, name, options):
    # Only the two launches within a trial share storage.
    with ExitStack() as stack:
        mounts = []
        for dest in (DATA, SPOOL):
            volume = podman("volume", "create")
            require(re.fullmatch("[a-f0-9]{64}", volume), "Expected anonymous volume")
            stack.callback(podman, "volume", "rm", volume)
            mounts.extend(["-v", f"{volume}:{dest}"])
        sink = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        with socket.create_server(("127.0.0.1", 0)) as reservation:
            port = reservation.getsockname()[1]
        # Recreate the container. Reuse only the named storage.
        for marker in ("PS43-FIRST", "PS43-SECOND"):
            start = time.monotonic()
            cid = podman(
                "run",
                "-d",
                "--pull=never",
                "--network=host",
                "--cap-drop=ALL",
                "--userns=keep-id",
                "--user",
                f"{uid}:{gid}",
                "--group-add=lp",
                *options,
                *mounts,
                image[7:],
                "-o",
                f"server-port={port}",
                "-o",
                "listen-hostname=127.0.0.1",
                "server",
            )
            try:
                actual = podman("inspect", "-f", "{{.Image}}", cid).removeprefix("sha256:")
                require(actual == image[7:], "Unexpected image in Podman")
                wait_ready(port)
                print(f"{marker} HTTP 200 after {time.monotonic() - start:.1f}s")
                print(
                    podman(
                        "exec",
                        cid,
                        "sh",
                        "-ec",
                        PROBE,
                        "sh",
                        str(uid),
                        str(gid),
                        name,
                        RUNTIME,
                        DATA,
                        DATA + "/ppd",
                        SPOOL,
                    )
                )
                if marker == "PS43-FIRST":
                    podman(
                        "exec",
                        cid,
                        APP,
                        "add",
                        "-u",
                        f"ipp://localhost:{port}/ipp/system",
                        "-d",
                        QUEUE,
                        "-m",
                        "generic--postscript-printer--en",
                        "-v",
                        f"socket://127.0.0.1:{sink.getsockname()[1]}",
                    )
                print_page(f"ipp://localhost:{port}/ipp/print/{QUEUE}", sink, marker)
                podman("stop", "-t", "25", cid)
                require(podman("inspect", "-f", "{{.State.ExitCode}}", cid) == "0", "Unclean stop")
                require(
                    "Unable to create system state file" not in podman("logs", cid),
                    "State save failed",
                )
            except Exception:
                try:
                    print(podman("logs", "--tail", "60", cid))
                except (OSError, subprocess.SubprocessError) as exc:
                    print("Container logs unavailable", exc)
                raise
            finally:
                podman("rm", "-f", cid)


if __name__ == "__main__":
    if sys.argv[1:] == ["generate"]:
        generate()
    elif sys.argv[1:] == ["runtime"]:
        runtime(os.environ["PODMAN_IMAGE_ID"])
    else:
        raise SystemExit("Expected generate or runtime")
