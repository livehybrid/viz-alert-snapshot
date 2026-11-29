#!/usr/bin/env python3
"""
Fail unless both alert actions and the REST handlers ran on the expected Python.

Why not splunkd.log: the shared expected-python check reads ExecProcessor launch lines,
which exist only for inputs. splunkd logs no interpreter for alert actions (`| sendalert`
runs them from the search process, whose search.log names the action but not the
interpreter) or for persistent REST handlers (they run inside a shared
persistconn/appserver.py process, named only when it writes to stderr). Checked on
10.4 and 10.6 with DEBUG on sendmodalert, PersistentScript*, PythonVersion and script.

So this reads the kernel's view instead, sampled inside the Splunk container while the
integration tests ran (see the CI step "Sample the app's processes"). Each line is:

    <pid> exe=<readlink /proc/pid/exe> holds_app_log=<n> cmd=<cmdline>

An alert action is identified by its script path in the command line. A REST handler
process is the appserver.py that holds viz_alert_snapshot.log open (the handlers open it
at import), so a handler is attributed by what the process has open, never by what the
app says about itself. The interpreter is the binary the kernel is executing.

usage: check_runtime_python.py SAMPLES EXPECTED_EXE
"""
import re
import sys

ACTIONS = ("render_and_notify.py", "render_viz_email.py")
LINE = re.compile(r"^(\d+) exe=(\S*) holds_app_log=(\d+) cmd=(.*)$")


def runs(script_re, cmd):
    """True when the command line is `<interpreter> [flags] <script> ...`."""
    return re.match(r"^\S+( -\S+)* \S*" + script_re + r"( |$)", cmd) is not None


def main(samples_path, expected_exe):
    seen = {}   # (kind, pid) -> exe
    for raw in open(samples_path, encoding="utf-8", errors="replace"):
        m = LINE.match(raw.rstrip("\n"))
        if not m:
            continue
        pid, exe, held, cmd = m.group(1), m.group(2), int(m.group(3)), m.group(4)
        for a in ACTIONS:
            if runs(re.escape("/etc/apps/viz-alert-snapshot/bin/" + a), cmd):
                seen[(a, pid)] = exe
        if runs(re.escape("/splunk/persistconn/appserver.py"), cmd) and held:
            seen[("REST handlers (appserver.py holding viz_alert_snapshot.log)", pid)] = exe

    kinds = list(ACTIONS) + ["REST handlers (appserver.py holding viz_alert_snapshot.log)"]
    bad = []
    for k in kinds:
        procs = {pid: exe for (kind, pid), exe in seen.items() if kind == k}
        wrong = {pid: exe for pid, exe in procs.items() if exe != expected_exe}
        print(f"{k}: {len(procs)} process(es); interpreters: {sorted(set(procs.values())) or '-'}")
        if not procs:
            bad.append(f"{k}: never seen running")
        elif wrong:
            bad.append(f"{k}: ran on {sorted(set(wrong.values()))}, want {expected_exe}")
    if bad:
        for b in bad:
            print(f"::error::{b}")
        return 1
    print(f"every alert action and REST handler process ran on {expected_exe}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
