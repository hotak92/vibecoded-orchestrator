// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

//! `vct-hub --stop`: the shutdown request and the stop decision.
//!
//! Windows has no signal for the hub: it is spawned `DETACHED_PROCESS |
//! CREATE_NEW_PROCESS_GROUP`, so `GenerateConsoleCtrlEvent` cannot reach it
//! and its `ctrl_c()` never fires. Until v0.2.112 `--stop` there was
//! `TerminateProcess` at once — an in-flight native local model server
//! action was interrupted wherever it was, the hub's child was not stopped
//! by the hub, and the lockfile was left behind.
//!
//! Now `--stop` on Windows sends the hub's shutdown request
//! (`POST /api/v1/internal/shutdown`, the hub's own bearer token) and waits
//! for the hub to run its graceful sequence; `TerminateProcess` is the last
//! resort, for a hub that outlives that wait or never took the request.
//!
//! Three parts, so the decision is testable with nothing real:
//!
//! * [`post_shutdown`] — the request over a raw loopback `TcpStream` (the
//!   shape of `child_supervision::health_status`: no HTTP client, no
//!   runtime), answering a [`RequestOutcome`]. The token goes into the
//!   `Authorization` header and into no log, error text or return value.
//! * [`stop_hub`] — the decision, over injected closures (`request`,
//!   `is_alive`, `identify`, `terminate`, a clock and a sleep). One
//!   function for every OS: Unix passes SIGTERM as the request and has no
//!   termination to fall back to. Nothing is sent to, waited for or
//!   terminated on a pid that `identify` did not confirm as the hub
//!   ([`identified`]).
//! * `lifecycle::stop` — the production closures of each OS.

use std::time::{Duration, Instant};

use vct_launcher_core::services::hub_identity::HubIdentity;
use vct_launcher_core::services::native_lifecycle_timing::{
    HUB_STOP_TIMEOUT, SHUTDOWN_REQUEST, STOP_CONFIRM,
};

/// The poll granularity of every wait below.
const POLL: Duration = Duration::from_millis(100);

/// What the shutdown request got back.
///
/// `Unconfirmed` and `Refused` are built by the shutdown request only — on
/// Windows, and on every OS in the tests — so a Unix build that is not
/// running them never constructs the two.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum RequestOutcome {
    /// The hub acknowledged (202): it is shutting down.
    Accepted,
    /// The request was written but not answered properly (the connection
    /// closed, was reset, timed out, or answered something that is not a
    /// status line). The hub may have taken it — the sequence can finish
    /// before the 202 is written — so the stop waits exactly as after an
    /// acknowledgement.
    #[cfg_attr(not(any(windows, test)), allow(dead_code))]
    Unconfirmed(String),
    /// Something answered, but not with the acknowledgement.
    #[cfg_attr(not(any(windows, test)), allow(dead_code))]
    Refused(String),
    /// Nothing was written: no port, no token, or the connect failed.
    NotDelivered(String),
}

/// What one `--stop` decided.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum StopVerdict {
    /// The lockfile's owner was already gone: nothing was sent.
    AlreadyGone,
    /// The pid is a live process that is not the hub (its executable): the
    /// lockfile is stale and the hub is not running. Nothing was sent.
    NotTheHub(std::path::PathBuf),
    /// The hub exited after the request. `unacknowledged` is set when the
    /// request was sent but not answered.
    Graceful {
        after: Duration,
        unacknowledged: Option<String>,
    },
    /// The hub was terminated after it did not exit on its own; `why` says
    /// what the graceful stop did not achieve.
    Terminated { after: Duration, why: String },
    /// Nothing can be done for this pid: the text is the reason. Nothing
    /// was terminated.
    Refused(String),
}

/// What the pid of the lockfile turned out to be.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Identified {
    /// The hub, and this process may act on it.
    Hub,
    /// Another program (its executable).
    NotTheHub(std::path::PathBuf),
    /// It exited meanwhile.
    Gone,
    /// The hub cannot be confirmed, or cannot be acted on: the reason.
    No(String),
}

/// The identity decision, from what the OS said: `access` — may this process
/// act on the pid (Windows: did it open; Unix has no such step) — `exited`,
/// and the executable's identity. Provably another program wins over a
/// denied access: a stale lockfile naming a service's pid must not read as
/// "a hub that cannot be stopped". An unreadable executable is refused, not
/// guessed (`services::hub_identity` says why that blocks no stop that
/// would have worked).
pub(crate) fn identified(
    pid: u32,
    access: Result<(), String>,
    exited: bool,
    identity: HubIdentity,
) -> Identified {
    match (identity, access) {
        _ if exited => Identified::Gone,
        (HubIdentity::NotHub(exe), _) => Identified::NotTheHub(exe),
        (_, Err(why)) => Identified::No(why),
        (HubIdentity::Hub, Ok(())) => Identified::Hub,
        (HubIdentity::Unreadable, Ok(())) => Identified::No(format!(
            "cannot read which program pid {pid} is, so it was not stopped. If it is not \
             vct-hub, delete {} and retry",
            crate::lockfile::pid_path().display()
        )),
    }
}

/// Everything [`stop_hub`] does to the world, injected.
pub(crate) struct StopIo<'a> {
    /// Send the stop to the hub (the shutdown request, or SIGTERM on Unix).
    pub request: Box<dyn FnMut() -> RequestOutcome + 'a>,
    /// Is the pid still alive?
    pub is_alive: Box<dyn FnMut() -> bool + 'a>,
    /// Confirm the pid is the hub and can be acted on, before anything is
    /// sent to it ([`identified`]).
    pub identify: Box<dyn FnMut() -> Identified + 'a>,
    /// Today's last resort on this OS.
    pub terminate: Box<dyn FnMut() -> Result<(), String> + 'a>,
    pub now: Box<dyn Fn() -> Instant + 'a>,
    pub sleep: Box<dyn FnMut(Duration) + 'a>,
}

/// The stop decision for the lockfile's `pid`, in today's order:
///
/// 1. dead already → [`StopVerdict::AlreadyGone`], nothing sent;
/// 2. another program → [`StopVerdict::NotTheHub`]; not identifiable or not
///    accessible → [`StopVerdict::Refused`]; nothing sent either way;
/// 3. the request:
///     * acknowledged, or sent and unanswered → wait up to
///       [`HUB_STOP_TIMEOUT`] (plus one request bound,
///       [`SHUTDOWN_REQUEST`], from the start of the stop) for the pid to exit;
///     * refused or not delivered → today's termination at once, with the
///       reason carried in the verdict;
/// 4. still alive when the wait runs out → today's termination, then
///       [`STOP_CONFIRM`] to see it gone.
///
/// A termination is confirmed with today's patience: until the stop's own
/// deadline while that is still ahead, else one confirmation budget.
pub(crate) fn stop_hub(pid: u32, io: &mut StopIo<'_>) -> StopVerdict {
    let entered = (io.now)();
    if !(io.is_alive)() {
        return StopVerdict::AlreadyGone;
    }
    match (io.identify)() {
        Identified::Hub => {}
        Identified::NotTheHub(exe) => return StopVerdict::NotTheHub(exe),
        Identified::Gone => return StopVerdict::AlreadyGone,
        Identified::No(why) => return StopVerdict::Refused(why),
    }
    let deadline = entered + SHUTDOWN_REQUEST + HUB_STOP_TIMEOUT;
    let unacknowledged = match (io.request)() {
        RequestOutcome::Accepted => None,
        RequestOutcome::Unconfirmed(note) => Some(note),
        RequestOutcome::Refused(why) | RequestOutcome::NotDelivered(why) => {
            return terminate_and_confirm(pid, io, entered, deadline, format!(
                "did not take the shutdown request ({why})")
            );
        }
    };
    while (io.now)() < deadline {
        if !(io.is_alive)() {
            return StopVerdict::Graceful {
                after: (io.now)() - entered,
                unacknowledged,
            };
        }
        (io.sleep)(POLL);
    }
    terminate_and_confirm(
        pid,
        io,
        entered,
        deadline,
        format!(
            "did not exit within {:.1}s of the shutdown request",
            HUB_STOP_TIMEOUT.as_secs_f64()
        ),
    )
}

/// Today's last resort: terminate once, then wait for the pid to be gone.
fn terminate_and_confirm(
    pid: u32,
    io: &mut StopIo<'_>,
    entered: Instant,
    deadline: Instant,
    why: String,
) -> StopVerdict {
    let at = (io.now)();
    if let Err(refusal) = (io.terminate)() {
        return StopVerdict::Refused(format!("hub pid {pid} {why}; not terminated: {refusal}"));
    }
    let confirm_by = if at < deadline { deadline } else { at + STOP_CONFIRM };
    loop {
        if !(io.is_alive)() {
            return StopVerdict::Terminated {
                after: (io.now)() - entered,
                why,
            };
        }
        if (io.now)() >= confirm_by {
            break;
        }
        (io.sleep)(POLL);
    }
    StopVerdict::Refused(format!(
        "hub pid {} {}; terminated, but it is still alive",
        pid, why
    ))
}

/// The hub's port (`hub.port`) and token (`hub.token`), read from the
/// lockfile's own root — never `resolve_hub_port`, which would guess 7700
/// and send the token to whatever holds that port.
#[cfg(any(windows, test))]
fn shutdown_address() -> Result<(u16, String), String> {
    let root = vct_launcher_core::paths::vct_root_dir();
    let port = vct_launcher_core::services::hub_port::read_hub_port_file_in(&root)?;
    let token = vct_launcher_core::services::boot_token::read_nonempty_token_file(
        &root.join(crate::auth::TOKEN_FILE),
    )?;
    Ok((port, token))
}

/// An I/O error's kind as one word for an outcome text. A timed-out read on
/// a non-blocking-ish socket reports `WouldBlock` on Linux and `TimedOut`
/// elsewhere: both are "the answer did not come in time".
#[cfg(any(windows, test))]
fn kind_label(kind: std::io::ErrorKind) -> String {
    match kind {
        std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut => "TimedOut".to_string(),
        other => format!("{other:?}"),
    }
}

/// `vct-hub --stop` on Windows: send the shutdown request to the hub named
/// by the lockfile.
#[cfg(windows)]
pub(crate) fn request_shutdown() -> RequestOutcome {
    let (port, token) = match shutdown_address() {
        Ok(address) => address,
        Err(why) => return RequestOutcome::NotDelivered(why),
    };
    post_shutdown(port, &token, SHUTDOWN_REQUEST)
}

/// One `POST /api/v1/internal/shutdown` over a raw loopback socket, each
/// step (connect, write, read) bounded by `timeout` on its own. The token appears only in
/// the request's `Authorization` header: every outcome text is built from
/// the port, an error KIND and an HTTP status, never from the request.
#[cfg(any(windows, test))]
pub(crate) fn post_shutdown(port: u16, token: &str, timeout: Duration) -> RequestOutcome {
    use std::io::{Read, Write};
    use std::net::{Ipv4Addr, SocketAddr, TcpStream};
    use vct_launcher_core::services::child_supervision::parse_status_line;

    // The hub's token is hex (`auth::generate_token`). Anything that could
    // end the header line early would split the request — refused before a
    // connection is even made.
    if token.is_empty() || token.bytes().any(|b| b.is_ascii_control() || b == b' ') {
        return RequestOutcome::NotDelivered(
            "hub.token under the lockfile's root is not a single-line token".into(),
        );
    }
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = match TcpStream::connect_timeout(&addr, timeout) {
        Ok(stream) => stream,
        Err(e) => {
            return RequestOutcome::NotDelivered(format!(
                "connect to 127.0.0.1:{port} failed ({})",
                kind_label(e.kind())
            ));
        }
    };
    let _ = stream.set_write_timeout(Some(timeout));
    let _ = stream.set_read_timeout(Some(timeout));
    let request = format!(
        "POST /api/v1/internal/shutdown HTTP/1.1\r\n\
         Host: 127.0.0.1:{port}\r\n\
         Authorization: Bearer {token}\r\n\
         Content-Length: 0\r\n\
         Connection: close\r\n\r\n"
    );
    if let Err(e) = stream.write_all(request.as_bytes()) {
        return RequestOutcome::Unconfirmed(format!(
            "the request could not be written whole ({})",
            kind_label(e.kind())
        ));
    }
    drop(request);
    let mut head = Vec::with_capacity(64);
    let mut buf = [0u8; 64];
    while !head.contains(&b'\n') && head.len() < 1024 {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => head.extend_from_slice(&buf[..n]),
            Err(e) => {
                return RequestOutcome::Unconfirmed(format!(
                    "no answer from the hub ({})",
                    kind_label(e.kind())
                ));
            }
        }
    }
    match parse_status_line(&head) {
        Some(202) => RequestOutcome::Accepted,
        Some(code) => RequestOutcome::Refused(format!("the hub answered HTTP {code}")),
        None => RequestOutcome::Unconfirmed(
            "the hub closed the connection without an HTTP answer".into(),
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::io::{Read, Write};
    use std::rc::Rc;

    /// A clock the test moves: `sleep` advances it, nothing really sleeps.
    #[derive(Default)]
    struct Clock {
        base: Cell<Option<Instant>>,
        elapsed: Cell<Duration>,
    }

    impl Clock {
        fn now(&self) -> Instant {
            // ONE real base, read on the first call: every later read is
            // that base plus the test's own elapsed time, so no real time
            // leaks into a duration under test.
            let base = match self.base.get() {
                Some(base) => base,
                None => {
                    let base = Instant::now();
                    self.base.set(Some(base));
                    base
                }
            };
            base + self.elapsed.get()
        }
        fn sleep(&self, d: Duration) {
            self.elapsed.set(self.elapsed.get() + d);
        }
        fn io<'a>(&'a self) -> StopIo<'a> {
            StopIo {
                request: Box::new(|| RequestOutcome::Accepted),
                is_alive: Box::new(|| false),
                identify: Box::new(|| Identified::Hub),
                terminate: Box::new(|| Ok(())),
                now: Box::new(move || self.now()),
                sleep: Box::new(move |d| self.sleep(d)),
            }
        }
    }

    /// The whole stop budget, in test time: the wait runs while the clock
    /// is below this, one poll per step, so it asks `is_alive` this many
    /// times after the entry check.
    fn whole_budget() -> Duration {
        SHUTDOWN_REQUEST + HUB_STOP_TIMEOUT
    }

    fn polls_within(d: Duration) -> usize {
        (d.as_millis() / POLL.as_millis()) as usize
    }

    /// Drives `stop_hub` with the table's closures and returns the verdict
    /// together with how often each closure ran.
    fn run(
        alive: Vec<bool>,
        request: RequestOutcome,
        identify: Identified,
        terminate: Result<(), String>,
    ) -> (StopVerdict, Counts) {
        let clock = Clock::default();
        let mut io = clock.io();
        let alive = Rc::new(alive.into_iter().collect::<Vec<_>>());
        let requests = Rc::new(Cell::new(0));
        let terminates = Rc::new(Cell::new(0));
        let identifies = Rc::new(Cell::new(0));
        {
            let alive = alive.clone();
            let left = Rc::new(Cell::new(alive.len()));
            io.is_alive = Box::new(move || {
                let remaining = left.get();
                if remaining == 0 {
                    return false;
                }
                let i = alive.len() - remaining;
                left.set(remaining - 1);
                alive[i]
            });
        }
        {
            let requests = requests.clone();
            io.request = Box::new(move || {
                requests.set(requests.get() + 1);
                request.clone()
            });
        }
        {
            let identifies = identifies.clone();
            io.identify = Box::new(move || {
                identifies.set(identifies.get() + 1);
                identify.clone()
            });
        }
        {
            let terminates = terminates.clone();
            io.terminate = Box::new(move || {
                terminates.set(terminates.get() + 1);
                terminate.clone()
            });
        }
        let verdict = stop_hub(4242, &mut io);
        let counts = Counts {
            requests: requests.get(),
            terminates: terminates.get(),
            identifies: identifies.get(),
        };
        (verdict, counts)
    }

    struct Counts {
        requests: usize,
        terminates: usize,
        identifies: usize,
    }

    #[test]
    fn a_hub_that_exits_after_the_graceful_request_is_never_terminated() {
        // Alive at the entry check, alive on the first poll, gone on the
        // second: one poll of 100 ms.
        let (verdict, counts) = run(vec![true, true, false], RequestOutcome::Accepted, Identified::Hub, Ok(()));
        assert_eq!(
            verdict,
            StopVerdict::Graceful {
                after: POLL,
                unacknowledged: None
            }
        );
        assert_eq!(counts.requests, 1);
        assert_eq!(counts.terminates, 0, "a graceful exit never terminates");
    }

    #[test]
    fn a_request_sent_but_not_answered_is_waited_for_like_an_acknowledged_one() {
        let (verdict, counts) = run(
            vec![true, false],
            RequestOutcome::Unconfirmed("no answer from the hub (TimedOut)".into()),
            Identified::Hub,
            Ok(()),
        );
        assert_eq!(
            verdict,
            StopVerdict::Graceful {
                after: Duration::ZERO,
                unacknowledged: Some("no answer from the hub (TimedOut)".into())
            }
        );
        assert_eq!(counts.terminates, 0);
    }

    #[test]
    fn a_hub_still_alive_at_the_deadline_is_terminated_once_and_the_verdict_says_so() {
        // Alive at the entry check and for every poll of the whole budget,
        // gone right after the termination.
        let alive = vec![true; polls_within(whole_budget()) + 1];
        let (verdict, counts) = run(alive, RequestOutcome::Accepted, Identified::Hub, Ok(()));
        assert_eq!(
            verdict,
            StopVerdict::Terminated {
                after: whole_budget(),
                why: "did not exit within 356.5s of the shutdown request".into(),
            }
        );
        assert_eq!(counts.terminates, 1, "the last resort runs exactly once");
        assert_eq!(counts.requests, 1);
    }

    #[test]
    fn a_request_the_hub_refused_falls_through_to_the_termination_with_the_reason() {
        for outcome in [
            RequestOutcome::Refused("the hub answered HTTP 401".into()),
            RequestOutcome::NotDelivered("connect to 127.0.0.1:7700 failed (ConnectionRefused)".into()),
            RequestOutcome::NotDelivered("read /x/hub.port: not found".into()),
            RequestOutcome::NotDelivered("/x/hub.token is empty".into()),
        ] {
            let (verdict, counts) = run(vec![true, true, false], outcome.clone(), Identified::Hub, Ok(()));
            let why = match &outcome {
                RequestOutcome::Refused(w) | RequestOutcome::NotDelivered(w) => w.clone(),
                _ => unreachable!(),
            };
            assert_eq!(
                verdict,
                StopVerdict::Terminated {
                    after: POLL,
                    why: format!("did not take the shutdown request ({why})"),
                }
            );
            assert_eq!(counts.requests, 1);
            assert_eq!(counts.terminates, 1, "at once, not after the wait");
        }
    }

    #[test]
    fn a_pid_already_gone_before_the_request_sends_nothing() {
        let (verdict, counts) = run(vec![], RequestOutcome::Accepted, Identified::Hub, Ok(()));
        assert_eq!(verdict, StopVerdict::AlreadyGone);
        assert_eq!(counts.requests, 0, "nothing was sent");
        assert_eq!(counts.identifies, 0);
        assert_eq!(counts.terminates, 0);
    }

    #[test]
    fn an_unidentifiable_pid_is_refused_and_nothing_is_sent() {
        let (verdict, counts) = run(
            vec![true, true],
            RequestOutcome::Accepted,
            Identified::No("OpenProcess(4242, TERMINATE): access is denied (os error 5)".into()),
            Ok(()),
        );
        assert_eq!(
            verdict,
            StopVerdict::Refused("OpenProcess(4242, TERMINATE): access is denied (os error 5)".into())
        );
        assert_eq!(counts.requests, 0, "nothing was sent");
        assert_eq!(counts.terminates, 0, "nothing was terminated");
    }

    #[test]
    fn a_termination_that_fails_is_the_refusal_with_its_reason() {
        // Both reasons are kept: why the graceful stop did not work, and
        // why the termination did not. (`lifecycle`'s tests do the same
        // through the production closures.)
        let (verdict, _) = run(
            vec![true, true],
            RequestOutcome::NotDelivered("connect failed".into()),
            Identified::Hub,
            Err("TerminateProcess(4242): access is denied (os error 5)".into()),
        );
        assert_eq!(
            verdict,
            StopVerdict::Refused(
                "hub pid 4242 did not take the shutdown request (connect failed); not \
                 terminated: TerminateProcess(4242): access is denied (os error 5)"
                    .into()
            )
        );
    }

    #[test]
    fn a_pid_that_is_another_program_is_left_alone() {
        for (identity, want) in [
            (
                Identified::NotTheHub("/usr/bin/editor".into()),
                StopVerdict::NotTheHub("/usr/bin/editor".into()),
            ),
            (Identified::Gone, StopVerdict::AlreadyGone),
        ] {
            let (verdict, counts) = run(vec![true, true], RequestOutcome::Accepted, identity, Ok(()));
            assert_eq!(verdict, want);
            assert_eq!(counts.requests, 0, "nothing was sent");
            assert_eq!(counts.terminates, 0, "nothing was terminated");
        }
    }

    /// The whole identity table: only a readable, accessible, live hub is
    /// acted on.
    #[test]
    fn only_a_confirmed_hub_is_identified_as_one() {
        let denied = || Err::<(), _>("OpenProcess(7): denied".to_string());
        let other = || HubIdentity::NotHub("/usr/bin/editor".into());
        let not_hub = Identified::NotTheHub("/usr/bin/editor".into());
        assert_eq!(identified(7, Ok(()), false, HubIdentity::Hub), Identified::Hub);
        assert_eq!(identified(7, Ok(()), false, other()), not_hub);
        assert_eq!(identified(7, denied(), false, other()), not_hub);
        for identity in [HubIdentity::Hub, HubIdentity::Unreadable] {
            assert_eq!(
                identified(7, denied(), false, identity),
                Identified::No("OpenProcess(7): denied".into())
            );
        }
        match identified(7, Ok(()), false, HubIdentity::Unreadable) {
            Identified::No(why) => assert!(why.contains("pid 7") && why.contains("hub.pid"), "{why}"),
            other => panic!("an unreadable identity must not be acted on: {other:?}"),
        }
        for identity in [HubIdentity::Hub, other(), HubIdentity::Unreadable] {
            assert_eq!(identified(7, Ok(()), true, identity), Identified::Gone);
        }
    }

    #[test]
    fn a_hub_alive_even_after_the_termination_is_refused_not_reported_stopped() {
        // Alive at the entry check, through the whole budget and through
        // the confirmation budget after the termination.
        let alive = vec![true; polls_within(whole_budget()) + polls_within(STOP_CONFIRM) + 3];
        let (verdict, counts) = run(alive, RequestOutcome::Accepted, Identified::Hub, Ok(()));
        assert_eq!(
            verdict,
            StopVerdict::Refused(
                "hub pid 4242 did not exit within 356.5s of the shutdown request; terminated, \
                 but it is still alive"
                    .into()
            )
        );
        assert_eq!(counts.terminates, 1);
    }

    #[test]
    fn a_terminated_hub_is_given_the_remaining_stop_budget_to_be_gone() {
        // Refused request at once, then alive at the entry check and
        // through 100 polls (10 s), then gone: today's patience — the
        // remaining stop budget, not one confirmation budget (2 s).
        let (verdict, _) = run(
            vec![true; 101],
            RequestOutcome::Refused("the hub answered HTTP 500".into()),
            Identified::Hub,
            Ok(()),
        );
        assert_eq!(
            verdict,
            StopVerdict::Terminated {
                after: POLL * 100,
                why: "did not take the shutdown request (the hub answered HTTP 500)".into(),
            }
        );
    }

    // ─── The request itself, against a tiny loopback server ────────────

    const TOKEN: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    /// Serve ONE connection on a random port: record the request bytes,
    /// answer `reply`, then (optionally) close.
    fn serve(reply: Option<&'static str>) -> (u16, std::sync::mpsc::Receiver<Vec<u8>>) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let mut request = Vec::new();
            let mut buf = [0u8; 512];
            loop {
                let n = socket.read(&mut buf).unwrap();
                if n == 0 {
                    break;
                }
                request.extend_from_slice(&buf[..n]);
                if request.ends_with(b"\r\n\r\n") {
                    break;
                }
            }
            let _ = tx.send(request);
            if let Some(reply) = reply {
                let _ = socket.write_all(reply.as_bytes());
            }
        });
        (port, rx)
    }

    fn free_port() -> u16 {
        std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap()
            .port()
    }

    #[test]
    fn the_request_is_a_bearer_post_that_accepts_202() {
        let (port, seen) = serve(Some(
            "HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
        ));
        assert_eq!(
            post_shutdown(port, TOKEN, Duration::from_secs(5)),
            RequestOutcome::Accepted
        );
        let request = String::from_utf8(seen.recv().unwrap()).unwrap();
        assert!(request.starts_with("POST /api/v1/internal/shutdown HTTP/1.1\r\n"));
        assert!(
            request.contains(&format!("\r\nAuthorization: Bearer {TOKEN}\r\n")),
            "the token rides in the header"
        );
        assert!(request.contains("Content-Length: 0\r\n"));
    }

    #[test]
    fn another_status_is_a_refusal_naming_it_and_never_the_token() {
        for (reply, code) in [
            ("HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n", "401"),
            ("HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n", "405"),
            ("HTTP/1.1 500 Internal Server Error\r\n\r\n", "500"),
        ] {
            let (port, _seen) = serve(Some(reply));
            let outcome = post_shutdown(port, TOKEN, Duration::from_secs(5));
            assert_eq!(
                outcome,
                RequestOutcome::Refused(format!("the hub answered HTTP {code}"))
            );
        }
    }

    #[test]
    fn a_closed_connection_without_an_answer_is_unconfirmed() {
        let (port, _seen) = serve(None);
        assert_eq!(
            post_shutdown(port, TOKEN, Duration::from_secs(5)),
            RequestOutcome::Unconfirmed(
                "the hub closed the connection without an HTTP answer".into()
            )
        );
    }

    #[test]
    fn a_connect_that_is_refused_delivered_nothing() {
        let port = free_port();
        let outcome = post_shutdown(port, TOKEN, Duration::from_secs(5));
        match &outcome {
            RequestOutcome::NotDelivered(why) => assert_eq!(
                why.as_str(),
                format!("connect to 127.0.0.1:{port} failed (ConnectionRefused)")
            ),
            other => panic!("expected NotDelivered, got {other:?}"),
        }
    }

    #[test]
    fn a_hub_that_never_answers_is_unconfirmed_within_the_bound() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        // Accept and hold the connection open without a word.
        std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let _ = socket.set_read_timeout(Some(Duration::from_secs(5)));
            let mut buf = [0u8; 64];
            let _ = std::io::Read::read(&mut socket, &mut buf);
            std::thread::sleep(Duration::from_secs(5));
        });
        let started = Instant::now();
        let outcome = post_shutdown(port, TOKEN, Duration::from_millis(400));
        assert!(
            matches!(outcome, RequestOutcome::Unconfirmed(ref why) if why == "no answer from the hub (TimedOut)"),
            "got {outcome:?}"
        );
        assert!(started.elapsed() < Duration::from_secs(4), "bounded by the request timeout");
    }

    #[test]
    fn a_token_that_could_split_the_header_is_never_sent() {
        for token in ["", "abc\r\nX-Injected: 1", "abc def"] {
            let (port, seen) = serve(Some("HTTP/1.1 202 Accepted\r\n\r\n"));
            assert_eq!(
                post_shutdown(port, token, Duration::from_secs(5)),
                RequestOutcome::NotDelivered(
                    "hub.token under the lockfile's root is not a single-line token".into()
                ),
                "token {token:?}"
            );
            assert!(
                seen.recv_timeout(Duration::from_millis(300)).is_err(),
                "token {token:?}: no connection was made"
            );
        }
    }

    /// The port and the token come from the lockfile's own root — the same
    /// `vct_root_dir()` the lockfile is read from — and no other source.
    #[test]
    fn the_address_is_read_from_the_lockfile_root_only() {
        vct_launcher_core::test_env::with_state_dir(|root| {
            // No hub.port there yet: nothing is guessed (7700 is not).
            let missing = shutdown_address().unwrap_err();
            assert!(missing.starts_with("read hub.port:"), "{missing}");
            std::fs::write(root.join("hub.port"), "7731\n").unwrap();
            let missing = shutdown_address().unwrap_err();
            assert!(
                missing.starts_with("read ") && missing.contains("hub.token"),
                "{missing}"
            );
            std::fs::write(root.join("hub.token"), format!("{TOKEN}\n")).unwrap();
            assert_eq!(shutdown_address().unwrap(), (7731, TOKEN.to_string()));
        });
    }

    /// The token reaches the wire and nothing else: no outcome text carries
    /// it, whichever way the request goes.
    #[test]
    fn no_outcome_text_carries_the_token() {
        let (port, _seen) = serve(Some("HTTP/1.1 401 Unauthorized\r\n\r\n"));
        let refused = post_shutdown(port, TOKEN, Duration::from_secs(5));
        let (port, _seen) = serve(None);
        let closed = post_shutdown(port, TOKEN, Duration::from_secs(5));
        let not_delivered = post_shutdown(free_port(), TOKEN, Duration::from_secs(5));
        for outcome in [refused, closed, not_delivered] {
            let text = format!("{outcome:?}");
            assert!(!text.contains(TOKEN), "{text}");
        }
    }
}
