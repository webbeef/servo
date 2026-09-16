/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#![deny(unsafe_code)]
#![deny(clippy::unwrap_used)]
#![deny(clippy::panic)]

#[macro_use]
mod tracing;

mod broadcastchannel;
mod browsingcontext;
mod constellation;
mod constellation_webview;
mod embedder;
mod event_loop;
#[cfg(feature = "multiprocess")]
mod fork_server;
mod logging;
mod pipeline;
#[cfg(feature = "multiprocess")]
mod process_manager;
#[cfg(feature = "multiprocess")]
mod sandboxing;
mod screenshot_readiness_request;
mod serviceworker;
mod session_history;

pub use crate::constellation::{Constellation, InitialConstellationState};
pub use crate::embedder::ConstellationToEmbedderMsg;
pub use crate::event_loop::EventLoop;
#[cfg(feature = "multiprocess")]
pub use crate::event_loop::NewScriptEventLoopProcessInfo;
// The wire types the fork server process needs; its client stays private to this crate. Exported
// here for the same reason `UnprivilegedContent` is: they cross the constellation/content-process
// boundary and the process side lives in the `servo` crate.
#[cfg(feature = "multiprocess")]
pub use crate::fork_server::{
    ForkReply, ForkRequest, ForkServerBootstrap, platform_supports_fork_server,
};
pub use crate::logging::{FromEmbedderLogger, FromScriptLogger};
#[cfg(feature = "multiprocess")]
pub use crate::sandboxing::{UnprivilegedContent, content_process_sandbox_profile};
