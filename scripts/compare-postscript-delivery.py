"""Private Linux control for the dc9071b helper. No migration or packaging changes."""

from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from queue import Queue
from threading import Event, Thread
import importlib.util
import os
import re
import socket
import time

HELPER_HASH = "8f84a1d7b453e6005ca691f9957a930445ecc4dd4d893af3d06d3a99070eb561"
PPD_HASH = "45cfa9c5a89425b642e45ed926083310552cd505c6ec88dd8479bae689830448"
INPUT_HASH = "edc30238e39b5f4838bdc2e35498aa9588190642fc49ee45d0765641b424b084"
MARKER = "PS43-BASELINE"
# Two ordinary jobs first. Reverse the order for the second pair.
MODES = ("default", "default", "snmp-off", "snmp-off", "default")


def load_helper(path):
    if sha256(path.read_bytes()).hexdigest() != HELPER_HASH:
        raise ValueError("Expected the dc9071b migration helper")
    spec = importlib.util.spec_from_file_location("migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TimedListener:
    """Stamp the original receiver's accept calls without modifying its payload."""

    def __init__(self, listener, label):
        self.listener = listener
        self.label = label
        self.start = None
        self.accepts = []
        self.done = Event()
        listener.settimeout(0.25)

    def accept(self):
        while not self.done.is_set():
            try:
                connection = self.listener.accept()
                break
            except TimeoutError:
                continue
        else:
            raise OSError("control finished")
        elapsed = time.monotonic() - self.start if self.start is not None else None
        self.accepts.append(elapsed)
        print(self.label, "accept relative to print_job entry (s)", elapsed, flush=True)
        return connection


def trial(app, image, label, mode):
    app.check(mode in MODES, "Unexpected mode")
    with ExitStack() as stack:
        pair = app.new_pair(stack)
        gid = app.helper(image, pair, "id -g", initialize=True)
        app.check(
            gid.isdecimal() and app.helper(image, pair, "id -gn") == "lp", "Expected lp"
        )
        driver, digest = app.prepare_queue(image, pair)
        app.check(digest == PPD_HASH, "PPD fixture changed")
        captures = Queue()
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        receiver = TimedListener(listener, label)
        # Wake the receiver during cleanup, even after a missed page.
        thread = Thread(target=app.receive, args=(receiver, captures), daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(receiver.done.set)
        with app.server(image, pair, 1001, gid) as (cid, port):
            app.check_backend(cid, image)
            if mode == "default":
                app.seed_queue(cid, port, driver, digest, listener)
            else:
                uri = f"cups:socket://127.0.0.1:{listener.getsockname()[1]}/?waiteof=false&snmp=false"
                app.docker(
                    "exec",
                    cid,
                    app.APP,
                    "add",
                    "-u",
                    f"ipp://localhost:{port}/ipp/system",
                    "-d",
                    app.QUEUE,
                    "-m",
                    driver,
                    "-v",
                    uri,
                )
                app.check_queue(port, "before", change=True)
                app.verify_ppd(cid, digest)
            app.direct_socket(cid)
            app.check(
                not receiver.accepts and captures.empty(),
                "Unexpected pre-job connection",
            )
            receiver.start = time.monotonic()
            try:
                app.print_job(cid, port, captures, MARKER)
            finally:
                print(
                    label,
                    "accepts",
                    receiver.accepts,
                    "elapsed",
                    time.monotonic() - receiver.start,
                )
            app.check(len(receiver.accepts) == 1, "Expected one queue connection")


def compare(app, image):
    app.check(
        re.fullmatch("sha256:[0-9a-f]{64}", image), "Expected an immutable baseline ID"
    )
    app.check(sha256(app.page(MARKER)).hexdigest() == INPUT_HASH, "Input changed")
    failures = []
    for index, mode in enumerate(MODES, 1):
        label = f"control {index}/{len(MODES)} {mode}"
        print(label, image, "starting", flush=True)
        try:
            trial(app, image, label, mode)
        except Exception as exc:
            failures.append((label, exc))
            print(label, "FAILED", repr(exc), flush=True)
        else:
            print(label, "PASS", flush=True)
    if failures:
        raise RuntimeError(
            f"Failed controls: {[label for label, _ in failures]}"
        ) from failures[0][1]


if __name__ == "__main__":
    compare(
        load_helper(Path(__file__).with_name("validate-postscript-migration.py")),
        os.environ["BASELINE"],
    )
