#!/usr/bin/env python3

# Copyright 2026 The Servo Project Developers. See the COPYRIGHT
# file at the top-level directory of this distribution.
#
# Licensed under the Apache License, Version 2.0 <LICENSE-APACHE or
# http://www.apache.org/licenses/LICENSE-2.0> or the MIT license
# <LICENSE-MIT or http://opensource.org/licenses/MIT>, at your
# option. This file may not be copied, modified, or distributed
# except according to those terms.

"""Serve a page with N cross-origin iframes, to control Servo's content-process count.

Used with fork_server_memory.py to measure the fork server across a range of process counts,
since whether a fork server pays for itself depends on where its fixed cost breaks even.

Servo keys script event loops -- and so content processes in multiprocess mode -- by the
*registrable domain* of a URL, not by its full origin. From `registered_domain_name` in
components/shared/net/pub_domains.rs:

    ImmutableOrigin::Tuple(_, Host::Domain(domain), _) => Some(reg_suffix(&domain))
    ImmutableOrigin::Tuple(_, ip, _)                   => Some(ip)
    ImmutableOrigin::Opaque(_)                         => None

Two consequences that make the obvious approaches useless:

  - Distinct *ports* do not help. http://127.0.0.1:9001 and http://127.0.0.1:9002 both reduce to
    Host::Ipv4(127.0.0.1) and share a single content process.
  - Distinct *subdomains* do not help either, since a.example.com and b.example.com both reduce
    to example.com.

Distinct loopback IPs do work: Linux routes all of 127.0.0.0/8 to `lo` with no configuration, so
127.0.0.1, 127.0.0.2, ... are genuinely distinct hosts. One HTTP server is bound per address so
nothing is exposed off-host.

    ./etc/fork_server_test_page.py --iframes 8      # serve until Ctrl-C, print the URL
"""

import argparse
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DEFAULT_PORT = 8712

PARENT_TEMPLATE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>fork server test: {count} iframes</title>
<style>body{{font:14px monospace;margin:8px}}iframe{{width:220px;height:120px;border:1px solid #ccc}}</style>
</head><body>
<h1>{count} cross-origin iframes</h1>
{iframes}
</body></html>
"""

# Deliberately small and identical for every origin: per-page work happens after the fork and is
# private in both the baseline and the fork-server run, so a heavy page adds the same constant to
# both sides while making RSS noisier. The script exists only so each content process really
# initializes a JS realm and touches the DOM bindings.
CHILD_TEMPLATE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>child {index}</title></head><body>
<p id="label">child {index} @ {host}</p>
<ul id="list"></ul>
<script>
const list = document.getElementById("list");
for (let i = 0; i < 20; i++) {{
  const item = document.createElement("li");
  item.textContent = "item " + i + " of child {index}";
  item.dataset.index = String(i);
  list.appendChild(item);
}}
document.getElementById("label").textContent += " (" + list.children.length + " items)";
</script>
</body></html>
"""


def loopback_ip(index):
    """The `index`-th usable address in 127.0.0.0/8, starting at 127.0.0.1.

    Skips the .0 and .255 of each /24 so the addresses stay usable as unicast hosts.
    """
    third, fourth = divmod(index, 254)
    return f"127.0.{third}.{fourth + 1}"


class Handler(BaseHTTPRequestHandler):
    # Set by TestPageServer.
    iframe_count = 0
    port = DEFAULT_PORT

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = self.parent_page()
        elif parsed.path == "/child":
            index = parse_qs(parsed.query).get("i", ["0"])[0]
            body = CHILD_TEMPLATE.format(index=index, host=self.headers.get("Host", "?"))
        else:
            self.send_error(404)
            return

        encoded = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        # No caching, so every origin really performs its own load.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def parent_page(self):
        # Child i lives on loopback address i+2, leaving 127.0.0.1 for the parent document, which
        # gets a content process of its own.
        iframes = "\n".join(
            f'<iframe src="http://{loopback_ip(i + 1)}:{self.port}/child?i={i}"></iframe>'
            for i in range(self.iframe_count)
        )
        return PARENT_TEMPLATE.format(count=self.iframe_count, iframes=iframes)

    def log_message(self, *_args):
        pass  # The default handler logs every request to stderr.


class TestPageServer:
    """One HTTP server per loopback address, all sharing a port and a handler.

    Binding each address separately rather than 0.0.0.0 keeps this off every non-loopback
    interface, which matters because a measurement run may sit idle for a couple of minutes.
    """

    def __init__(self, iframe_count, port=DEFAULT_PORT):
        self.iframe_count = iframe_count
        self.port = port
        self.servers = []
        self.threads = []

    @property
    def url(self):
        return f"http://{loopback_ip(0)}:{self.port}/"

    def expected_content_processes(self):
        """The parent document plus one per iframe, each a distinct registrable domain."""
        return self.iframe_count + 1

    def start(self):
        handler = type(
            "BoundHandler",
            (Handler,),
            {"iframe_count": self.iframe_count, "port": self.port},
        )

        # The parent's address plus one per iframe.
        for index in range(self.iframe_count + 1):
            address = loopback_ip(index)
            try:
                server = ThreadingHTTPServer((address, self.port), handler)
            except OSError as error:
                self.stop()
                raise OSError(f"could not bind {address}:{self.port}: {error}") from error
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.servers.append(server)
            self.threads.append(thread)

    def stop(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.servers.clear()
        self.threads.clear()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--iframes",
        type=int,
        default=8,
        help="number of cross-origin iframes (default: 8)",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port to serve on")
    args = parser.parse_args()

    if args.iframes < 0:
        parser.error("--iframes cannot be negative")
    if not sys.platform.startswith("linux"):
        print(
            "warning: this relies on all of 127.0.0.0/8 being routed to loopback, which is "
            "Linux behaviour; on other platforms the extra addresses need configuring by hand",
            file=sys.stderr,
        )

    server = TestPageServer(args.iframes, args.port)
    server.start()
    print(f"serving {args.iframes} cross-origin iframes at {server.url}")
    print(f"expect {server.expected_content_processes()} content processes under `servo -M`")
    print("Ctrl-C to stop")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
