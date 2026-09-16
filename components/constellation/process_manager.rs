/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

use std::process::Child;

use crossbeam_channel::{Receiver, Select};
use log::{debug, warn};
use profile_traits::mem::{ProfilerChan, ProfilerMsg};
use servo_base::generic_channel::SendError;

use crate::fork_server::ForkServerClient;
use crate::sandboxing::UnprivilegedContent;

/// A content process, and who is responsible for reaping it.
pub struct Process {
    pid: u32,
    reap: Reap,
}

/// How a content process gets reaped, which is the only thing that varies between the ways one
/// can be created.
enum Reap {
    /// Our own child: `wait` on the handle.
    OwnedChild(Child),
    /// Reparented to us by `gaol`'s double fork, so ours to reap, but we only have a pid.
    ///
    /// TODO: use nix::waitpid() on supported platforms.
    Waitpid,
    /// A child of the fork server, which has `SIGCHLD` set to `SIG_IGN` so the kernel reaps it.
    /// Not ours to wait on, and there is nothing to do.
    Foreign,
}

impl Process {
    pub(crate) fn unsandboxed(child: Child) -> Self {
        Self {
            pid: child.id(),
            reap: Reap::OwnedChild(child),
        }
    }

    pub(crate) fn sandboxed(pid: u32) -> Self {
        Self {
            pid,
            reap: Reap::Waitpid,
        }
    }

    pub(crate) fn forked(pid: u32) -> Self {
        Self {
            pid,
            reap: Reap::Foreign,
        }
    }

    fn pid(&self) -> u32 {
        self.pid
    }

    fn wait(&mut self) {
        match &mut self.reap {
            Reap::OwnedChild(child) => {
                let _ = child.wait();
            },
            Reap::Waitpid => {
                warn!("wait() is not yet implemented for sandboxed processes.");
            },
            Reap::Foreign => {},
        }
    }
}

type ProcessReceiver = Receiver<Result<(), SendError>>;

pub(crate) struct ProcessManager {
    processes: Vec<(Process, ProcessReceiver)>,
    mem_profiler_chan: ProfilerChan,
    /// The fork server, if one could be started. When present, content processes are forked from
    /// it rather than exec'd, so they share its pre-initialized state copy-on-write. `None`
    /// whenever the fork server is disabled, unsupported, or failed to start, in which case
    /// content processes are launched the usual way.
    fork_server: Option<ForkServerClient>,
}

impl ProcessManager {
    pub fn new(mem_profiler_chan: ProfilerChan) -> Self {
        Self {
            processes: vec![],
            mem_profiler_chan,
            fork_server: ForkServerClient::maybe_spawn(),
        }
    }

    /// Launch `content` in its own process and start tracking it.
    ///
    /// `lifeline` is the receiver whose disconnection tells the constellation that the process
    /// has died; see `handle_request` in constellation.rs.
    pub fn spawn(
        &mut self,
        content: UnprivilegedContent,
        lifeline: ProcessReceiver,
    ) -> Result<(), ipc_channel::IpcError> {
        let process = crate::sandboxing::spawn_multiprocess(content, self.fork_server.as_ref())?;
        self.add(lifeline, process);
        Ok(())
    }

    fn add(&mut self, receiver: ProcessReceiver, process: Process) {
        debug!("Adding process pid={}", process.pid());
        self.processes.push((process, receiver));
    }

    pub fn register<'a>(&'a self, select: &mut Select<'a>) {
        for (_, receiver) in &self.processes {
            select.recv(receiver);
        }
    }

    pub fn receiver_at(&self, index: usize) -> &ProcessReceiver {
        let (_, receiver) = &self.processes[index];
        receiver
    }

    #[servo_tracing::instrument(skip_all)]
    pub fn remove(&mut self, index: usize) {
        let (mut process, _) = self.processes.swap_remove(index);
        debug!("Removing process pid={}", process.pid());
        // Unregister this process system memory profiler
        self.mem_profiler_chan
            .send(ProfilerMsg::UnregisterReporter(format!(
                "system-content-{}",
                process.pid()
            )));
        process.wait();
    }
}
