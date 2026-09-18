#!/usr/bin/env python3

# Copyright 2026 The Servo Project Developers. See the COPYRIGHT
# file at the top-level directory of this distribution.
#
# Licensed under the Apache License, Version 2.0 <LICENSE-APACHE or
# http://www.apache.org/licenses/LICENSE-2.0> or the MIT license
# <LICENSE-MIT or http://opensource.org/licenses/MIT>, at your
# option. This file may not be copied, modified, or distributed
# except according to those terms.

"""Measure per-content-process memory in Servo's multiprocess mode.

This is the harness for the fork server work (see fork-server-proposal.md). It reports every
smaps_rollup field per content process, but the figure to quote is Pss: a fork server does not
make the pages it saves each child disappear, it turns them into pages shared with the fork
server, and Pss is the field that accounts for that correctly.

    # Record a baseline, then the same run with the fork server enabled:
    ./etc/fork_server_memory.py --label baseline --json baseline.json --iframes 8 -- -M --headless
    ./etc/fork_server_memory.py --label forkserver --json fork.json --iframes 8 \\
        -- -M --headless --pref perf_fork_server_enabled
    ./etc/fork_server_memory.py --compare baseline.json fork.json

`--iframes N` serves the page itself (see fork_server_test_page.py) so the content-process count
is a knob: N + 1 processes. Sweeping it is the point, because a fork server has a fixed cost of
its own and what matters is where that breaks even:

    for n in 1 2 4 8 16; do
      for pref in "" "--pref perf_fork_server_enabled"; do
        label=$([ -z "$pref" ] && echo base || echo fork)
        ./etc/fork_server_memory.py --label "$label-$n" --json "$label-$n.json" \\
            --iframes $n -- -M --headless $pref
      done
      ./etc/fork_server_memory.py --compare "base-$n.json" "fork-$n.json"
    done

Linux only: it reads /proc/<pid>/smaps_rollup, which has no portable equivalent, and the test
page relies on all of 127.0.0.0/8 routing to loopback.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time

# Import the sibling test-page server regardless of how this script was invoked.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fork_server_test_page import DEFAULT_PORT, TestPageServer  # noqa: E402

# Fields of interest from /proc/<pid>/smaps_rollup, in kB.
SMAPS_FIELDS = (
    "Rss",
    "Pss",
    "Shared_Clean",
    "Shared_Dirty",
    "Private_Clean",
    "Private_Dirty",
)

# The metric the fork server is supposed to move; used for the verdict in `compare`.
PRIMARY_FIELD = "Private_Dirty"

# argv markers identifying the two kinds of helper process.
CONTENT_PROCESS_ARG = "--content-process"
FORK_SERVER_ARG = "--fork-server"

PAGE_SIZE_KB = os.sysconf("SC_PAGE_SIZE") // 1024 if hasattr(os, "sysconf") else 4


def read_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode("utf-8", "replace").split("\0")
    except OSError:
        return []


def read_ppid(pid):
    """Parent pid from /proc/<pid>/stat, skipping past the comm field.

    comm is parenthesised and may itself contain spaces and parentheses, so split on the
    last ')' rather than on whitespace.
    """
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return None
    try:
        fields = stat[stat.rindex(")") + 1 :].split()
        return int(fields[1])
    except (ValueError, IndexError):
        return None


def read_rss_kb(pid):
    """Resident size in kB from /proc/<pid>/statm, or None if the process is gone.

    Used for the settling poll instead of smaps_rollup: reading smaps_rollup makes the
    kernel walk every VMA and page table of the target under mmap_lock, which is far too
    expensive to repeat hundreds of times against multi-hundred-MB processes -- and it
    perturbs the very processes being measured.
    """
    try:
        with open(f"/proc/{pid}/statm") as f:
            return int(f.read().split()[1]) * PAGE_SIZE_KB
    except (OSError, ValueError, IndexError):
        return None


def read_rss_only(pid):
    """Just the Rss field, cheaply, in the shape `sample` expects."""
    rss = read_rss_kb(pid)
    return None if rss is None else {"Rss": rss}


def read_smaps_rollup(pid):
    """Return {field: kB} for the fields in SMAPS_FIELDS, or None if the process is gone."""
    try:
        with open(f"/proc/{pid}/smaps_rollup") as f:
            lines = f.readlines()
    except OSError:
        return None

    result = {}
    for line in lines:
        name, _, rest = line.partition(":")
        if name in SMAPS_FIELDS:
            result[name] = int(rest.strip().split()[0])
    return result if len(result) == len(SMAPS_FIELDS) else None


def parent_map():
    """{pid: ppid} for every process we can read."""
    parents = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        ppid = read_ppid(pid)
        if ppid is not None:
            parents[pid] = ppid
    return parents


def ancestor_chains(parents):
    """{pid: [ancestors, nearest first]} for every known pid."""
    chains = {}
    for pid in parents:
        chain = []
        walker = pid
        # Bound the walk: a cycle should be impossible, but a truncated read is not.
        for _ in range(64):
            walker = parents.get(walker)
            if walker is None or walker <= 1:
                break
            chain.append(walker)
        chains[pid] = chain
    return chains


def classify_all(root_pid, parents):
    """{pid: kind} for the processes under root_pid that we want to measure.

    A process forked from the fork server inherits the fork server's `/proc/<pid>/cmdline`
    verbatim, so cmdline alone cannot tell them apart -- every forked content process looks
    like the fork server. Identify the fork servers first, then treat everything beneath one
    as a content process regardless of what its command line claims.
    """
    chains = ancestor_chains(parents)
    candidates = [pid for pid, chain in chains.items() if root_pid in chain]

    # Only a direct child of the root can be a fork server or an exec'd content process, so
    # only those need a cmdline read: a forked grandchild's cmdline is a verbatim copy of the
    # fork server's and tells us nothing that `chains` does not already say.
    cmdlines = {pid: read_cmdline(pid) for pid in candidates if parents.get(pid) == root_pid}
    fork_servers = {pid for pid, argv in cmdlines.items() if FORK_SERVER_ARG in argv}

    kinds = {}
    for pid in candidates:
        if fork_servers.intersection(chains[pid]):
            kinds[pid] = "content"
        elif pid in fork_servers:
            kinds[pid] = "forkserver"
        elif CONTENT_PROCESS_ARG in cmdlines.get(pid, ()):
            kinds[pid] = "content"
    return kinds


def sample(root_pid, read_memory):
    """{pid: {'kind': ..., 'smaps': {...}}}, including the root process itself.

    `read_memory` is `read_smaps_rollup` for the reported sample, or `read_rss_kb`-based
    for the cheap settling poll.
    """
    processes = {}
    kinds = {root_pid: "parent"}
    kinds.update(classify_all(root_pid, parent_map()))

    for pid, kind in kinds.items():
        memory = read_memory(pid)
        if memory is not None:
            processes[pid] = {"kind": kind, "smaps": memory}
    return processes


def content_totals(processes, fields=SMAPS_FIELDS):
    """(count, {field: total}) over just the content processes."""
    content = [p for p in processes.values() if p["kind"] == "content"]
    return len(content), {f: sum(p["smaps"][f] for p in content) for f in fields}


def wait_until_stable(process, stable_samples, interval, timeout):
    """Poll until the content-process set and their total RSS stop changing.

    Returns True once things have settled (or the timeout expired with content processes
    present), False if servo exited or no content process ever appeared. Waiting for a fixed
    sleep instead would systematically under-report, since lazily-initialized subsystems keep
    dirtying pages for a while after a process appears.
    """
    deadline = time.monotonic() + timeout
    previous_key = None
    repeats = 0
    saw_content = False

    while time.monotonic() < deadline:
        time.sleep(interval)

        if process.poll() is not None:
            print("servo exited before its memory could be sampled", file=sys.stderr)
            return False

        latest = sample(process.pid, read_rss_only)
        count, totals = content_totals(latest, ("Rss",))
        saw_content = saw_content or count > 0

        # Round total RSS to 256 kB so ordinary jitter does not prevent settling.
        pids = tuple(sorted(pid for pid, p in latest.items() if p["kind"] == "content"))
        key = (pids, totals["Rss"] // 256) if count else None

        if key is not None and key == previous_key:
            repeats += 1
            if repeats >= stable_samples:
                return True
        else:
            repeats, previous_key = 0, key

    if saw_content:
        print(
            f"warning: memory never stabilized within {timeout}s; reporting last sample",
            file=sys.stderr,
        )
        return True
    return False


def format_report(report):
    lines = []
    processes = {int(pid): p for pid, p in report["processes"].items()}
    content_pids = sorted(pid for pid, p in processes.items() if p["kind"] == "content")
    other_pids = sorted(pid for pid, p in processes.items() if p["kind"] != "content")

    lines.append(f"=== {report['label']} ===")
    lines.append(f"content processes: {len(content_pids)}")
    lines.append("")

    header = f"{'pid':>8} {'kind':<11}" + "".join(f"{f:>15}" for f in SMAPS_FIELDS)
    lines.append(header)
    lines.append("-" * len(header))

    def row(label, kind, values, fmt=",.0f"):
        return f"{label:>8} {kind:<11}" + "".join(f"{values[f]:>15{fmt}}" for f in SMAPS_FIELDS)

    for pid in other_pids + content_pids:
        lines.append(row(pid, processes[pid]["kind"], processes[pid]["smaps"]))

    if content_pids:
        count, totals = content_totals(processes)
        means = {f: totals[f] / count for f in SMAPS_FIELDS}
        lines.append("-" * len(header))
        lines.append(row("total", "content", totals))
        lines.append(row("mean", "content", means))

    lines.append("")
    lines.append("all values in kB, from /proc/<pid>/smaps_rollup")
    return "\n".join(lines)


def compare(before, after):
    lines = [f"=== {before['label']} -> {after['label']} ===", ""]

    stats = {}
    for name, report in (("before", before), ("after", after)):
        count, totals = content_totals({int(k): v for k, v in report["processes"].items()})
        if not count:
            return "one of the runs recorded no content processes; nothing to compare"
        stats[name] = (count, {f: totals[f] / count for f in SMAPS_FIELDS})

    (before_count, before_means), (after_count, after_means) = stats["before"], stats["after"]

    if before_count != after_count:
        lines.append(
            f"warning: different content-process counts ({before_count} vs {after_count}); "
            f"per-process means are comparable, totals are not"
        )
        lines.append("")

    header = f"{'field':<16}{'before/proc':>15}{'after/proc':>15}{'delta':>15}{'change':>10}"
    lines.append(header)
    lines.append("-" * len(header))

    for field in SMAPS_FIELDS:
        delta = after_means[field] - before_means[field]
        percent = (delta / before_means[field] * 100) if before_means[field] else 0.0
        lines.append(
            f"{field:<16}{before_means[field]:>15,.0f}{after_means[field]:>15,.0f}{delta:>+15,.0f}{percent:>+9.1f}%"
        )

    lines.append("")
    lines.append("per content process, in kB")
    lines.append("")

    saved = before_means[PRIMARY_FIELD] - after_means[PRIMARY_FIELD]
    if saved >= 0:
        lines.append(f"{PRIMARY_FIELD} saved per content process: {saved:,.0f} kB")
    else:
        lines.append(f"{PRIMARY_FIELD} REGRESSED per content process: {-saved:,.0f} kB")

    # Break-even has to be computed from Pss, not Private_Dirty. A fork server does not make the
    # pages it saves each child disappear: it turns them into pages shared with the fork server,
    # which still have to live somewhere once. Pss splits every shared page across its sharers, so
    # summing it over every measured process gives the true system-wide cost, and the difference in
    # the non-content processes is the fork server's real fixed cost. Using Private_Dirty here
    # counts only the fork server's private pages and so understates that cost substantially.
    def pss_totals(report):
        content = other = 0.0
        for process in report["processes"].values():
            if process["kind"] == "content":
                content += process["smaps"]["Pss"]
            else:
                other += process["smaps"]["Pss"]
        return content, other

    before_content_pss, before_other_pss = pss_totals(before)
    after_content_pss, after_other_pss = pss_totals(after)

    lines.append("")
    lines.append("system-wide, counting every shared page once (Pss):")
    lines.append(f"  content processes : {before_content_pss:>10,.0f} -> {after_content_pss:>10,.0f} kB")
    lines.append(f"  everything else   : {before_other_pss:>10,.0f} -> {after_other_pss:>10,.0f} kB")
    total_before = before_content_pss + before_other_pss
    total_after = after_content_pss + after_other_pss
    total_delta = total_after - total_before
    percent = (total_delta / total_before * 100) if total_before else 0.0
    lines.append(
        f"  total             : {total_before:>10,.0f} -> {total_after:>10,.0f} kB "
        f"({total_delta:+,.0f}, {percent:+.1f}%)"
    )

    pss_saved = before_means["Pss"] - after_means["Pss"]
    fixed_cost = after_other_pss - before_other_pss
    lines.append("")
    lines.append(f"Pss saved per content process: {pss_saved:,.0f} kB")
    lines.append(f"fork server's fixed cost (Pss): {fixed_cost:,.0f} kB")
    if pss_saved > 0:
        break_even = fixed_cost / pss_saved
        lines.append(f"break-even at {break_even:.2f} content processes ({after_count} in this run)")
        if break_even > after_count:
            lines.append(
                "This run has fewer content processes than break-even: the fork server "
                "costs more than it saves at this process count."
            )
    else:
        lines.append("No per-process Pss saving, so the fork server is pure overhead here.")

    # The proposal's stated walk-away threshold.
    if saved < 1024:
        lines.append(
            "Saving is under the ~1 MB/process threshold in fork-server-proposal.md §11. "
            "Record the number; do not ship the complexity on this evidence alone."
        )
    return "\n".join(lines)


def find_binary():
    """The servoshell binary, honouring CARGO_TARGET_DIR the way `mach` does.

    Note the binary is `servoshell`, not `servo` -- see `BuildTarget.binary_name` in
    python/servo/platform/build_target.py.
    """
    target_dir = os.environ.get("CARGO_TARGET_DIR", "target")
    for profile in ("release", "production", "debug"):
        candidate = os.path.join(target_dir, profile, "servoshell")
        if os.path.exists(candidate):
            return candidate
    return None


def run(args, servo_args):
    binary = args.binary or find_binary()
    if binary is None:
        print("could not find a servoshell binary; pass --binary <path>", file=sys.stderr)
        return 1

    if not any(arg in ("-M", "--multiprocess") for arg in servo_args):
        print(
            "warning: no -M/--multiprocess in the servo arguments; there will be no content processes to measure",
            file=sys.stderr,
        )

    # Serving the page ourselves is what makes the content-process count a knob rather than a
    # property of whatever URL was passed; see fork_server_test_page.py for why iframes need
    # distinct loopback IPs.
    page_server = None
    if args.iframes is not None:
        page_server = TestPageServer(args.iframes, args.port)
        page_server.start()
        servo_args = servo_args + [page_server.url]
        print(
            f"serving {args.iframes} cross-origin iframes at {page_server.url} "
            f"(expect {page_server.expected_content_processes()} content processes)",
            file=sys.stderr,
        )

    command = [binary] + servo_args
    print(f"$ {' '.join(command)}", file=sys.stderr)

    # New process group, so a timeout or Ctrl-C takes the whole tree down rather than
    # leaving orphaned content processes behind.
    process = subprocess.Popen(command, start_new_session=True)
    try:
        settled = wait_until_stable(process, args.stable_samples, args.interval, args.timeout)
        # Read smaps_rollup exactly once, for the sample actually reported.
        processes = sample(process.pid, read_smaps_rollup) if settled else None
    finally:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        if page_server is not None:
            page_server.stop()

    if not processes:
        return 1

    report = {
        "label": args.label,
        "binary": binary,
        "servo_args": servo_args,
        "iframes": args.iframes,
        "processes": {str(pid): p for pid, p in processes.items()},
    }

    print(format_report(report))

    if args.json:
        with open(args.json, "w") as f:
            json.dump(report, f, indent=2)
        print(f"\nwrote {args.json}", file=sys.stderr)

    return 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("BEFORE.json", "AFTER.json"),
        help="compare two previously recorded runs and exit",
    )
    parser.add_argument("--binary", help="path to the servoshell binary (default: search target/)")
    parser.add_argument("--label", default="run", help="name for this run in the report")
    parser.add_argument("--json", help="write the raw sample to this path")
    parser.add_argument(
        "--iframes",
        type=int,
        help="serve a page with this many cross-origin iframes and load it, instead of taking a "
        "URL in the servo arguments; yields --iframes + 1 content processes",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"port for the --iframes test server (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="seconds between samples (default: 0.5)",
    )
    parser.add_argument(
        "--stable-samples",
        type=int,
        default=6,
        help="consecutive unchanged samples required before reporting (default: 6)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="give up waiting for stability after this many seconds (default: 120)",
    )
    parser.add_argument(
        "servo_args",
        nargs=argparse.REMAINDER,
        help="arguments passed to servo, after a literal --; must include -M, and a URL unless --iframes is given",
    )
    args = parser.parse_args()

    if args.compare:
        with open(args.compare[0]) as f:
            before = json.load(f)
        with open(args.compare[1]) as f:
            after = json.load(f)
        print(compare(before, after))
        return 0

    if not sys.platform.startswith("linux"):
        print("this harness needs /proc/<pid>/smaps_rollup, which is Linux-only", file=sys.stderr)
        return 1

    servo_args = args.servo_args
    if servo_args and servo_args[0] == "--":
        servo_args = servo_args[1:]
    if not servo_args:
        parser.error("pass servo's arguments after a literal --, e.g. -- -M --headless")
    if args.iframes is not None and args.iframes < 0:
        parser.error("--iframes cannot be negative")

    return run(args, servo_args)


if __name__ == "__main__":
    sys.exit(main())
