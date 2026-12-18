// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Capture what code LOGS, so a test asserts on real `tracing` output rather
//! than on a reading of the source (v0.2.111: one home for the capture that
//! `chat_model_context` and `upstream_fetch` each carried a copy of).
//!
//! Each event is kept twice: its `message` alone ([`LogCapture::messages`],
//! [`capture_tracing`] — what the two former copies recorded), and the
//! message followed by every other field as ` name=value`
//! ([`LogCapture::lines`]) — so a test can find a value a call site passes
//! as a structured field (`error = %e`) as well as one in the text.
//!
//! The capture is the THREAD's default subscriber for as long as the
//! returned [`LogCapture`] lives: a `#[tokio::test]` (current-thread runtime)
//! sees every event its futures emit; a task moved to another thread does
//! not. Gated like `test_env`: visible to every crate's tests and to dev
//! builds, absent from `--release`.

use std::sync::{Arc, Mutex};

#[derive(Default)]
struct Event {
    message: String,
    fields: String,
}

impl tracing::field::Visit for Event {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn std::fmt::Debug) {
        if field.name() == "message" {
            self.message = format!("{value:?}");
        } else {
            self.fields
                .push_str(&format!(" {}={value:?}", field.name()));
        }
    }
    fn record_str(&mut self, field: &tracing::field::Field, value: &str) {
        if field.name() == "message" {
            self.message = value.to_string();
        } else {
            self.fields.push_str(&format!(" {}={value}", field.name()));
        }
    }
}

type Events = Arc<Mutex<Vec<(String, String)>>>;

struct Collector(Events);

impl tracing::Subscriber for Collector {
    fn enabled(&self, _: &tracing::Metadata<'_>) -> bool {
        true
    }
    fn new_span(&self, _: &tracing::span::Attributes<'_>) -> tracing::span::Id {
        tracing::span::Id::from_u64(1)
    }
    fn record(&self, _: &tracing::span::Id, _: &tracing::span::Record<'_>) {}
    fn record_follows_from(&self, _: &tracing::span::Id, _: &tracing::span::Id) {}
    fn event(&self, event: &tracing::Event<'_>) {
        let mut e = Event::default();
        event.record(&mut e);
        if let Ok(mut events) = self.0.lock() {
            events.push((e.message, e.fields));
        }
    }
    fn enter(&self, _: &tracing::span::Id) {}
    fn exit(&self, _: &tracing::span::Id) {}
}

/// A live capture; events are recorded until it is dropped.
pub struct LogCapture {
    events: Events,
    _guard: tracing::subscriber::DefaultGuard,
}

impl LogCapture {
    /// Start capturing this thread's events.
    pub fn start() -> Self {
        let events: Events = Arc::new(Mutex::new(Vec::new()));
        let guard = tracing::subscriber::set_default(Collector(events.clone()));
        Self {
            events,
            _guard: guard,
        }
    }

    fn map(&self, f: impl Fn(&(String, String)) -> String) -> Vec<String> {
        self.events
            .lock()
            .map(|e| e.iter().map(f).collect())
            .unwrap_or_default()
    }

    /// Each event's message, then its other fields as ` name=value`.
    pub fn lines(&self) -> Vec<String> {
        self.map(|(m, f)| format!("{m}{f}"))
    }

    /// Each event's message alone.
    pub fn messages(&self) -> Vec<String> {
        self.map(|(m, _)| m.clone())
    }
}

/// Run `f` and return the message of every event it logged.
pub fn capture_tracing(f: impl FnOnce()) -> Vec<String> {
    let capture = LogCapture::start();
    f();
    capture.messages()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_carries_the_message_then_the_fields() {
        let capture = LogCapture::start();
        tracing::error!(step = "build", error = %"exit 1: boom", "install failed for {}", "m");
        assert_eq!(
            capture.lines(),
            vec!["install failed for m step=build error=exit 1: boom"]
        );
        assert_eq!(capture.messages(), vec!["install failed for m"]);
        drop(capture);
        assert_eq!(
            capture_tracing(|| tracing::info!(k = 1, "only")),
            vec!["only"]
        );
    }
}
