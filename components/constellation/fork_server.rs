/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

//! The constellation's side of the fork server.
//!
//! A fork server is a single-threaded helper process that pre-initializes the process-global
//! state every content process needs — most importantly `script::init()` — and then `fork()`s on
//! demand, so that each content process inherits that state copy-on-write instead of paying for
//! a fresh `execve` and dynamic relocation. This mirrors Firefox's `ForkServer`
//! (`ipc/glue/ForkServer.cpp`). See `fork-server-proposal.md` for the design and the measured
//! costs.
//!
//! This module contains only the client: the wire types, and the code that launches the fork
//! server and asks it to fork. The server loop lives in the `servo` crate because it has to call
//! that crate's content-process entry points, and `servo` depends on this one — so the server
//! half cannot live here without inverting the dependency.

use std::cell::RefCell;
use std::time::Duration;
use std::{env, process};

use crossbeam_channel::Receiver;
use ipc_channel::ipc::{self, IpcOneShotServer, IpcReceiver, IpcSender};
use log::{debug, warn};
use serde::{Deserialize, Serialize};
use servo_config::opts::Opts;
use servo_config::prefs::Preferences;
use servo_config::{opts, pref, prefs};

use crate::sandboxing::setup_common;

/// How long to wait for a freshly launched fork server to connect back before giving up and
/// falling back to launching content processes directly.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(30);

/// Whether this platform can host a fork server.
///
/// Restricted to Linux and the BSDs, matching Firefox's `MOZ_ENABLE_FORKSERVER` gating:
///
/// - On macOS a forked child does not inherit a usable copy of its parent's Mach port namespace,
///   which is what `ipc-channel`'s Darwin backend bootstraps over, and CoreText/CoreGraphics are
///   not safe to use after `fork()` without `exec()`.
/// - Windows has no `fork()`.
/// - Android and OpenHarmony would need a zygote design rather than this one, since they cannot
///   re-exec the Servo binary in the first place.
///
/// This is the single source of truth for that policy: the `servo` crate compiles its fork-server
/// module on all of `unix` and defers to this at runtime.
pub const fn platform_supports_fork_server() -> bool {
    cfg!(all(
        unix,
        not(target_os = "macos"),
        not(target_os = "ios"),
        not(target_os = "android"),
        not(target_env = "ohos"),
    ))
}

/// Everything the fork server needs in order to pre-initialize itself, sent once at startup.
#[derive(Deserialize, Serialize)]
pub struct ForkServerBootstrap {
    /// Where the fork server receives requests.
    pub request_receiver: IpcReceiver<ForkRequest>,
    /// Where the fork server sends replies.
    pub reply_sender: IpcSender<ForkReply>,
    /// The [`Opts`] every content process this fork server creates will run with.
    ///
    /// `Opts` is fixed for the lifetime of the process ("initialized once and cannot be changed
    /// at runtime"), and every content process is handed a clone of the constellation's, so one
    /// snapshot taken here is valid for every process the fork server will ever create.
    pub opts: Opts,
    /// The preferences to pre-initialize with. Unlike `opts`, preferences *can* change at
    /// runtime, so this is only a starting point: each forked process re-applies the
    /// preferences carried by its own content payload.
    pub prefs: Box<Preferences>,
}

/// A request to fork one content process.
#[derive(Deserialize, Serialize)]
pub struct ForkRequest {
    /// The `IpcOneShotServer` token that the new content process should connect back to.
    ///
    /// This is why Servo's fork server can be so much smaller than Firefox's: on Unix the token
    /// is a plain name — a filesystem socket path — so `fork()` copying the parent's memory is
    /// enough to deliver it. Firefox's launch configuration contains file descriptors, which
    /// `fork()` cannot deliver, so it needs a second socket per launch, `SCM_RIGHTS` transfer,
    /// and argv rewriting in the child.
    pub content_token: String,
}

/// The fork server's reply to a [`ForkRequest`].
#[derive(Deserialize, Serialize)]
pub enum ForkReply {
    /// The process id of the newly forked content process.
    Forked(u32),
    /// The fork failed. The caller should fall back to launching the content process itself.
    Failed(String),
}

/// A handle to a running fork server.
///
/// All requests are a blocking round trip, so this must only be used from a single thread. In
/// practice that is the constellation thread, which is the only caller of
/// [`spawn_multiprocess`](crate::sandboxing::spawn_multiprocess).
pub(crate) struct ForkServerClient {
    request_sender: IpcSender<ForkRequest>,
    reply_receiver: IpcReceiver<ForkReply>,
    /// See [`ensure_bootstrapped`](Self::ensure_bootstrapped).
    bootstrap: RefCell<Bootstrap>,
    /// The fork server process, kept so that dropping this client reaps it.
    process: process::Child,
}

/// Progress of the bootstrap handover that `spawn` deliberately leaves unfinished.
enum Bootstrap {
    /// Not handed over yet.
    Pending(PendingBootstrap),
    /// Handed over; the fork server is serving requests.
    Ready,
    /// The handover failed. Recorded so that later requests fail fast instead of being sent to a
    /// fork server that is still blocked waiting for a bootstrap it will never receive.
    Failed,
}

/// The half of startup that is deliberately not done on the constellation thread.
struct PendingBootstrap {
    /// Yields the fork server's end of the bootstrap channel once it has connected back.
    connected: Receiver<IpcSender<ForkServerBootstrap>>,
    bootstrap: ForkServerBootstrap,
}

impl ForkServerClient {
    /// Launch a fork server, if this build, platform and configuration all want one.
    ///
    /// Failure is never fatal: without a fork server, content processes are launched by exec'ing
    /// the Servo binary as before.
    pub(crate) fn maybe_spawn() -> Option<Self> {
        if !opts::get().multiprocess || !pref!(perf_fork_server_enabled) {
            return None;
        }

        if !platform_supports_fork_server() {
            warn!("perf_fork_server_enabled is set, but this platform has no fork server support.");
            return None;
        }

        // `gaol` sets up its namespaces as part of spawning a `Command` and has no
        // fork-without-exec entry point, so a forked content process could not be sandboxed.
        // Refuse rather than silently dropping the sandbox. Firefox handles the equivalent with
        // `SandboxLaunch::Prepare` inside its fork server; doing the same here needs a `gaol`
        // change.
        if opts::get().sandbox {
            warn!("Ignoring perf_fork_server_enabled: the fork server cannot sandbox content yet.");
            return None;
        }

        match Self::spawn(opts::get(), Box::new(prefs::get().clone())) {
            Ok(client) => Some(client),
            Err(error) => {
                warn!(
                    "Could not start a fork server, launching content processes directly: {error}"
                );
                None
            },
        }
    }

    /// Launch a fork server without blocking on it.
    ///
    /// Waiting here for the fork server to connect would mean waiting for a full `execve` and
    /// dynamic relocation of the Servo binary on the constellation's startup path — exactly the
    /// cost this whole mechanism exists to remove. So the connect and the bootstrap handover
    /// happen on a helper thread, and the first [`request_fork`](Self::request_fork) collects the
    /// result. Requests can be sent before then regardless: they queue in the IPC channel until
    /// the fork server finishes pre-initializing and reads them.
    fn spawn(opts: &Opts, prefs: Box<Preferences>) -> Result<Self, String> {
        let (bootstrap_server, bootstrap_token) =
            IpcOneShotServer::<IpcSender<ForkServerBootstrap>>::new()
                .map_err(|error| format!("could not create the bootstrap channel: {error}"))?;

        // Created before the process is spawned so that no fallible step sits between spawning
        // and returning: an early `?` after the spawn would leak a fork server.
        let (request_sender, request_receiver) = ipc::channel()
            .map_err(|error| format!("could not create the request channel: {error}"))?;
        let (reply_sender, reply_receiver) = ipc::channel()
            .map_err(|error| format!("could not create the reply channel: {error}"))?;

        let path_to_self = env::current_exe()
            .map_err(|error| format!("could not find our own binary: {error}"))?;
        let mut command = process::Command::new(path_to_self);
        setup_common(&mut command, "--fork-server", bootstrap_token);

        let process = command
            .spawn()
            .map_err(|error| format!("could not launch the fork server: {error}"))?;

        debug!("Fork server launched with pid {}", process.id());

        Ok(Self {
            request_sender,
            reply_receiver,
            bootstrap: RefCell::new(Bootstrap::Pending(PendingBootstrap {
                connected: accept_in_background(bootstrap_server),
                bootstrap: ForkServerBootstrap {
                    request_receiver,
                    reply_sender,
                    opts: opts.clone(),
                    prefs,
                },
            })),
            process,
        })
    }

    /// Hand the fork server its bootstrap message, if that has not happened yet.
    ///
    /// Once this has failed it keeps failing: the fork server is stuck waiting for a bootstrap it
    /// will never get, so sending it a request would block forever.
    fn ensure_bootstrapped(&self) -> Result<(), String> {
        let mut state = self.bootstrap.borrow_mut();
        let pending = match std::mem::replace(&mut *state, Bootstrap::Failed) {
            Bootstrap::Pending(pending) => pending,
            Bootstrap::Ready => {
                *state = Bootstrap::Ready;
                return Ok(());
            },
            Bootstrap::Failed => return Err("fork server bootstrap already failed".to_owned()),
        };

        let connected = pending
            .connected
            .recv_timeout(CONNECT_TIMEOUT)
            .map_err(|error| format!("fork server did not connect back: {error}"))?;

        connected
            .send(pending.bootstrap)
            .map_err(|error| format!("could not send the bootstrap message: {error}"))?;

        *state = Bootstrap::Ready;
        Ok(())
    }

    /// Ask the fork server to fork a content process that will connect back using `content_token`.
    ///
    /// Blocks until the fork server replies. The first call additionally waits for the fork
    /// server to connect and finish pre-initializing.
    pub(crate) fn request_fork(&self, content_token: String) -> Result<u32, String> {
        self.ensure_bootstrapped()?;

        self.request_sender
            .send(ForkRequest { content_token })
            .map_err(|error| format!("could not send a fork request: {error}"))?;

        match self.reply_receiver.recv() {
            Ok(ForkReply::Forked(pid)) => Ok(pid),
            Ok(ForkReply::Failed(error)) => Err(format!("the fork server failed to fork: {error}")),
            Err(error) => Err(format!("lost the connection to the fork server: {error}")),
        }
    }
}

impl Drop for ForkServerClient {
    fn drop(&mut self) {
        // Kill rather than letting the request channel close on its own: `Drop::drop` runs before
        // our fields are dropped, so `request_sender` is still open here and the fork server
        // would not see a disconnect until later.
        //
        // Content processes the fork server created are its children, so killing it orphans them.
        // That is harmless: they are reparented to init and exit on their own once the
        // constellation tells them to, and their lifelines are what the constellation watches.
        debug!("Shutting down the fork server");
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

/// Wait for the fork server to connect back, on a helper thread.
///
/// `IpcOneShotServer::accept` blocks and cannot be polled, so it gets its own thread and the
/// caller decides how long to wait. If nobody ever connects, that thread stays blocked for the
/// rest of the process's life — which only happens when the fork server failed to start at all,
/// and leaking one blocked thread beats deadlocking the constellation.
fn accept_in_background(
    server: IpcOneShotServer<IpcSender<ForkServerBootstrap>>,
) -> Receiver<IpcSender<ForkServerBootstrap>> {
    let (sender, receiver) = crossbeam_channel::bounded(1);
    let spawned = std::thread::Builder::new()
        .name("ForkServerAccept".to_owned())
        .spawn(move || match server.accept() {
            Ok((_receiver, connected)) => {
                let _ = sender.send(connected);
            },
            Err(error) => warn!("Fork server failed to connect: {error}"),
        });

    if let Err(error) = spawned {
        warn!("Could not spawn the fork server accept thread: {error}");
    }

    // On spawn failure the sender is dropped with the closure, so the receiver reports
    // disconnection rather than waiting out the timeout.
    receiver
}
