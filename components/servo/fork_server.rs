/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

//! The fork server process itself.
//!
//! This is the counterpart to `servo_constellation::fork_server`, which holds the wire types and
//! the constellation-side client. It lives here because it has to call this crate's
//! content-process entry points, and this crate depends on `servo-constellation` — so the server
//! half cannot live next to the client without inverting that dependency.
//!
//! **This process must never initialize the `log` crate.** `log::set_boxed_logger` can only
//! succeed once per process, and a forked content process needs that one chance in order to
//! install the logger that forwards its messages to the constellation (`set_logger` in servo.rs).
//! If the fork server installed one first, every forked child would inherit it and either panic
//! or lose its constellation logging. So this module reports its own problems with `eprintln!`
//! rather than `error!`; anything logged through the `log` macros here would be discarded anyway,
//! since no logger is installed.
//!
//! See `fork-server-proposal.md` for the design.

use std::io;
use std::io::Write;

use ipc_channel::ipc::{IpcReceiver, IpcSender};
use script::JSEngineSetup;
use servo_config::prefs;
use servo_constellation::{
    ForkReply, ForkRequest, ForkServerBootstrap, UnprivilegedContent, platform_supports_fork_server,
};

use crate::servo::{connect_and_receive, content_process_preinit, run_content_process_with};

/// Fork server entry point.
///
/// Connects back to the constellation using `bootstrap_token`, pre-initializes the state every
/// content process needs, and then serves fork requests until the constellation goes away.
///
/// Like Firefox's `ForkServer::RunForkServer`, this function returns in two different processes:
/// in the fork server when it is done serving, and in each forked content process once that
/// process has finished hosting its content.
pub fn run_fork_server(bootstrap_token: String) {
    // This module compiles on all of `unix`; whether a fork server is actually sound here is
    // decided in one place, in the constellation.
    if !platform_supports_fork_server() {
        eprintln!("servo fork server: not supported on this platform");
        return;
    }

    let bootstrap: ForkServerBootstrap = match connect_and_receive(bootstrap_token) {
        Ok(bootstrap) => bootstrap,
        Err(error) => {
            eprintln!("servo fork server: could not receive its bootstrap message: {error}");
            return;
        },
    };
    let ForkServerBootstrap {
        request_receiver,
        reply_sender,
        opts,
        prefs,
    } = bootstrap;

    set_thread_name("servo-forksrv");

    // Forked content processes are our children, but the constellation learns that one has died
    // from its lifeline channel rather than from an exit status, so we never need to wait on
    // them. Ignoring SIGCHLD makes the kernel reap them for us. Firefox does the same when it
    // has no signal pipe to report exits over (`ForkServer.cpp`).
    //
    // SAFETY: setting a disposition of SIG_IGN for SIGCHLD has no preconditions.
    unsafe {
        libc::signal(libc::SIGCHLD, libc::SIG_IGN);
    }

    // The expensive part, and the entire point of this process: done once, inherited
    // copy-on-write by every content process we fork.
    let engine = content_process_preinit(opts, *prefs);

    // Checked here rather than per request: `content_process_preinit` is the only thing that
    // could have started a thread, and the serve loop below cannot. `fork()` from a
    // multi-threaded process would give the child a copy of any lock another thread held at the
    // moment of the fork, with no thread left alive to release it — the invariant this whole
    // design rests on. Firefox checks it indirectly by asserting jemalloc has a single arena.
    debug_assert!(
        is_single_threaded(),
        "the fork server must be single-threaded when it forks",
    );

    if let Some(request) = serve_forks(request_receiver, reply_sender) {
        // We are a newly forked content process.
        run_forked_content_process(engine, request);
    }
}

/// Serve fork requests until the constellation disconnects.
///
/// Takes the channels by value so that a forked child can close its inherited copies as soon as
/// it has them; holding them would keep those file descriptors alive for the content process's
/// entire lifetime.
///
/// Returns `None` in the fork server, and `Some(request)` **in a newly forked child process**.
fn serve_forks(
    request_receiver: IpcReceiver<ForkRequest>,
    reply_sender: IpcSender<ForkReply>,
) -> Option<ForkRequest> {
    loop {
        // The constellation closing the channel, or exiting, is the normal way this ends.
        let request = request_receiver.recv().ok()?;

        // Flush first, or every child would inherit — and later re-emit — whatever is sitting in
        // our stdio buffers.
        let _ = io::stdout().flush();
        let _ = io::stderr().flush();

        // SAFETY: this process is single-threaded, as asserted by our caller, so no other thread
        // can be holding a lock — the allocator's included — that the child would inherit in a
        // locked state.
        let pid = unsafe { libc::fork() };

        match pid {
            // We are the newly forked child.
            0 => {
                drop(request_receiver);
                drop(reply_sender);
                return Some(request);
            },
            -1 => {
                let error = io::Error::last_os_error();
                eprintln!("servo fork server: fork() failed: {error}");
                reply_sender
                    .send(ForkReply::Failed(error.to_string()))
                    .ok()?;
            },
            pid => {
                // If this send fails the constellation is gone, so nobody is left to care that
                // we forked a child it will never hear about.
                reply_sender.send(ForkReply::Forked(pid as u32)).ok()?;
            },
        }
    }
}

/// Run a content process that was forked from the fork server rather than exec'd.
fn run_forked_content_process(engine: JSEngineSetup, request: ForkRequest) {
    set_thread_name("servo-content");

    let content: UnprivilegedContent = match connect_and_receive(request.content_token) {
        Ok(content) => content,
        Err(error) => {
            eprintln!("servo content process: could not receive its configuration: {error}");
            return;
        },
    };

    // Re-apply preferences. The fork server pre-initialized them when it started, which may have
    // been long before this fork, and preferences change at runtime — the constellation pushes
    // updates to content processes. `Opts` needs no equivalent refresh: it cannot change after
    // startup, so the snapshot the fork server was given still matches.
    prefs::set(content.prefs().clone());

    run_content_process_with(engine, content);
}

/// Whether this process has exactly one thread.
#[cfg(target_os = "linux")]
fn is_single_threaded() -> bool {
    let Ok(status) = std::fs::read_to_string("/proc/self/status") else {
        // If we cannot tell, do not claim the invariant is broken.
        return true;
    };
    status
        .lines()
        .find_map(|line| line.strip_prefix("Threads:"))
        .and_then(|count| count.trim().parse::<u32>().ok())
        .is_none_or(|count| count == 1)
}

/// The BSDs have no `/proc/self/status`, so the check is Linux-only.
#[cfg(not(target_os = "linux"))]
fn is_single_threaded() -> bool {
    true
}

/// Set this thread's name, so that `ps -o comm` and `top` can tell a fork server and its forked
/// content processes apart.
///
/// A forked process inherits the fork server's `argv`, so unlike an exec'd content process its
/// full command line is misleading. Rewriting `argv` in place — what Firefox's `SetProcessTitle`
/// does — would fix `ps` output too, but needs the original `argv` pointers, which are not
/// reachable from here.
#[cfg(target_os = "linux")]
fn set_thread_name(name: &str) {
    use std::ffi::CString;

    let Ok(name) = CString::new(name) else {
        return;
    };
    // SAFETY: `PR_SET_NAME` reads at most 16 bytes from a NUL-terminated string, which is what
    // `CString` guarantees; it has no other preconditions.
    unsafe {
        libc::prctl(libc::PR_SET_NAME, name.as_ptr());
    }
}

#[cfg(not(target_os = "linux"))]
fn set_thread_name(_name: &str) {}
