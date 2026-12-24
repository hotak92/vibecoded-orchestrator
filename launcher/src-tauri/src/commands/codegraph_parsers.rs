// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Code-graph parsers on demand — the launcher half (v0.2.102 W6-L).
//!
//! Two tree-sitter parsers (PowerShell, Protocol Buffers) are OPTIONAL: VCO
//! does not install them by default, it detects which languages each
//! registered project contains and OFFERS the missing parsers in a modal
//! (`CodegraphParsersModal.svelte`) before installing anything. Missing
//! default grammars (an opted-out or failed `codegraph-ts` install) are offered
//! the same way.
//!
//! ## Where each decision lives (A>B>C, rule A)
//!
//! Detection, the "Not now" rule and the installer are decided ONCE, in
//! Python: `python -m vco_lib.codegraph_parsers offer|decline|install`. This
//! file only spawns it and parses its one-JSON-object stdout. The install
//! runs in the orchestrator venv's interpreter (the one `python_or_err`
//! resolves), so it lands once per machine, never per project.
//!
//! ## Environment
//!
//! `offer` / `decline` read files only, so they run in the `vco_lib` env
//! sandbox. `install` INHERITS the launcher's environment: pip and the
//! language pack's grammar download must see the user's proxy settings.

use std::path::Path;
use std::process::Command;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::command;

use crate::commands::model_gateway::{
    orchestrator_pythonpath, python_or_err, run_to_completion_within,
};
use crate::commands::single_flight::{self, OP_CODEGRAPH_PARSERS_INSTALL};
use vct_launcher_core::process::CommandExt as _;

const MODULE: &str = "vco_lib.codegraph_parsers";
/// A cold scan of a large project plus one `stat` per cached directory.
const OFFER_TIMEOUT: Duration = Duration::from_secs(120);
const DECLINE_TIMEOUT: Duration = Duration::from_secs(120);
/// pip (900 s in the Python helper) + the verify step that downloads the
/// language pack's bundle (600 s) — the Python side enforces both; this is
/// the outer backstop.
const INSTALL_TIMEOUT: Duration = Duration::from_secs(1600);

/// Mirrors `vco_lib.codegraph_parsers.Offer`.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ParserOffer {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub package: String,
    #[serde(default)]
    pub optional: bool,
    #[serde(default)]
    pub languages: Vec<String>,
    #[serde(default)]
    pub projects: Vec<String>,
}

/// Mirrors `vco_lib.codegraph_parsers.OfferReport.to_dict`. Every field is
/// defaulted: a payload the launcher cannot fully parse degrades to "nothing
/// to offer", never to a guess.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ParserOfferReport {
    #[serde(default)]
    pub offers: Vec<ParserOffer>,
    #[serde(default)]
    pub broken: Vec<serde_json::Value>,
    #[serde(default)]
    pub errors: Vec<String>,
}

/// Mirrors `vco_lib.codegraph_parsers.InstallResult.to_dict`.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ParserInstallReport {
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub installed: Vec<String>,
    #[serde(default)]
    pub failed: Vec<serde_json::Value>,
    #[serde(default)]
    pub log_path: String,
    #[serde(default)]
    pub log_tail: String,
}

/// The CLI argv tail for a subcommand: `--parsers a,b` and one `--project`
/// per path. Pure, so the shape is unit-tested.
pub fn cli_args(sub: &str, parsers: &[String], projects: &[String]) -> Vec<String> {
    let mut out = vec![sub.to_string()];
    let ids: Vec<&str> = parsers
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .collect();
    if !ids.is_empty() {
        out.push("--parsers".to_string());
        out.push(ids.join(","));
    }
    for p in projects.iter().map(|s| s.trim()).filter(|s| !s.is_empty()) {
        out.push("--project".to_string());
        out.push(p.to_string());
    }
    out
}

fn module_command(python: &Path, module: &str, sandboxed: bool) -> Command {
    let mut cmd = Command::new(python).silent();
    cmd.arg("-m").arg(module);
    if sandboxed {
        crate::services::vco_lib_bridge::reinject_minimal_env(&mut cmd);
    }
    if let Ok(root) = crate::commands::installer::find_local_repo_root() {
        cmd.env("PYTHONPATH", orchestrator_pythonpath(&root));
    }
    cmd
}

/// Run `python -m <module> <args>` and parse its one-JSON-object stdout.
pub(crate) fn run_json(
    module: &str,
    args: &[String],
    sandboxed: bool,
    timeout: Duration,
) -> Result<serde_json::Value, String> {
    let python = python_or_err()?;
    let mut cmd = module_command(&python, module, sandboxed);
    cmd.args(args);
    let (code, stdout, stderr) = run_to_completion_within(cmd, module, timeout)?;
    parse_last_json(module, code, &stdout, &stderr)
}

/// The helper's answer is the LAST stdout line, one JSON object — the same
/// rule for the plain and the streaming run.
fn parse_last_json(
    module: &str,
    code: i32,
    stdout: &str,
    stderr: &str,
) -> Result<serde_json::Value, String> {
    let last = stdout.trim().lines().last().unwrap_or("").to_string();
    serde_json::from_str::<serde_json::Value>(&last).map_err(|e| {
        format!(
            "{} exited {} and did not return JSON ({}): {}",
            module,
            code,
            e,
            without_progress_lines(stderr).trim()
        )
    })
}

// ─── Live install progress (audit #16) ─────────────────────────────────────
//
// `install --progress` makes the helper write, on STDERR, one line per phase
// (`VCO-PROGRESS step <text>`) and one per line pip / the verify step prints
// (`VCO-PROGRESS line <text>`); stdout stays the one JSON object. Line 1 of
// the display is the phase, line 2 the latest line. There is no counter: the
// install is one pip run for every chosen parser, so no real total exists.

/// Must match `PROGRESS_PREFIX` in `vco_lib/codegraph_parsers.py`.
const PROGRESS_PREFIX: &str = "VCO-PROGRESS ";
/// Activity-registry id of the (machine-wide, single-flight) parser install.
/// Must match `PARSERS_INSTALL_ACTIVITY_ID` in `launcher/src/lib/codegraph-parsers.ts`.
pub(crate) const INSTALL_ACTIVITY_ID: &str = "codegraph_parsers:install";
/// Line 2 is one display line; a longer pip line is cut here.
const DETAIL_MAX_CHARS: usize = 160;

/// One report of the install: the phase and the latest output line.
#[derive(Debug, Clone, Default, PartialEq)]
struct InstallProgress {
    step: Option<String>,
    line: Option<String>,
}

/// Turns the helper's stderr, fed in arbitrary chunks, into
/// [`InstallProgress`] reports. Pure (no I/O), so the protocol is unit-tested.
#[derive(Default)]
struct InstallProgressFeed {
    pending: Vec<u8>,
    current: InstallProgress,
}

impl InstallProgressFeed {
    /// Feed a chunk; returns the new report when a complete progress line in
    /// it changed what is shown. Lines without the prefix (a Python warning,
    /// the helper's own failure sentence) are not progress and change nothing.
    fn push(&mut self, chunk: &[u8]) -> Option<InstallProgress> {
        self.pending.extend_from_slice(chunk);
        let mut changed = false;
        while let Some(pos) = self.pending.iter().position(|b| *b == b'\n') {
            let raw: Vec<u8> = self.pending.drain(..=pos).collect();
            let text = String::from_utf8_lossy(&raw);
            let Some(rest) = text.trim().strip_prefix(PROGRESS_PREFIX) else {
                continue;
            };
            let (kind, body) = rest.split_once(' ').unwrap_or((rest, ""));
            let body = body.trim();
            if body.is_empty() {
                continue;
            }
            let next = match kind {
                // A new phase starts with no line of its own yet.
                "step" => InstallProgress {
                    step: Some(body.to_string()),
                    line: None,
                },
                "line" => InstallProgress {
                    step: self.current.step.clone(),
                    line: Some(body.chars().take(DETAIL_MAX_CHARS).collect()),
                },
                _ => continue,
            };
            if next != self.current {
                self.current = next;
                changed = true;
            }
        }
        changed.then(|| self.current.clone())
    }
}

/// The registry report of an [`InstallProgress`]: phase on line 1, latest
/// line on line 2, never a counter.
fn activity_progress(p: &InstallProgress) -> vct_launcher_core::activity::Progress {
    let report = vct_launcher_core::activity::Progress::step(
        p.step
            .clone()
            .unwrap_or_else(|| INSTALL_FIRST_STEP.to_string()),
    );
    match &p.line {
        Some(line) => report.detail(line.clone()),
        None => report,
    }
}

/// Shown until the helper names its first phase.
const INSTALL_FIRST_STEP: &str = "Installing parsers";

/// stderr without the progress lines: what is left is the helper's real
/// diagnostics, the part worth quoting in an error.
fn without_progress_lines(stderr: &str) -> String {
    stderr
        .lines()
        .filter(|l| !l.trim_start().starts_with(PROGRESS_PREFIX))
        .collect::<Vec<_>>()
        .join("\n")
}

/// [`run_json`] for the install: same command, same bound, same final-JSON
/// rule, with the helper's stderr progress handed to `on_progress` while it
/// runs (through the ONE bounded runner's tap — both pipes stay drained).
fn run_json_reporting(
    args: &[String],
    timeout: Duration,
    on_progress: impl Fn(&InstallProgress) + Send + 'static,
) -> Result<serde_json::Value, String> {
    let python = python_or_err()?;
    let mut cmd = module_command(&python, MODULE, false);
    cmd.args(args);
    let mut feed = InstallProgressFeed::default();
    let out = vct_launcher_core::process::output_bounded_tapped(
        &mut cmd,
        None,
        timeout,
        Some(Box::new(move |chunk| {
            if let Some(report) = feed.push(chunk) {
                on_progress(&report);
            }
        })),
    )
    .map_err(|e| format!("{}: {}", MODULE, e))?;
    parse_last_json(
        MODULE,
        out.status.code().unwrap_or(-1),
        &String::from_utf8_lossy(&out.stdout),
        &String::from_utf8_lossy(&out.stderr),
    )
}

/// How a finished install ends its activity: a report with `ok: false` is a
/// failure the panel must show, even though the command itself returned it.
fn install_outcome(result: &Result<ParserInstallReport, String>) -> Result<(), String> {
    match result {
        Ok(report) if report.ok => Ok(()),
        Ok(report) if report.message.trim().is_empty() => {
            Err("the parser install failed".to_string())
        }
        Ok(report) => Err(report.message.clone()),
        Err(e) => Err(e.clone()),
    }
}

/// Which parsers should the launcher offer for these projects? Installs
/// nothing; refreshes the per-project detection cache.
#[command]
pub async fn codegraph_parser_offers(
    project_paths: Vec<String>,
) -> Result<ParserOfferReport, String> {
    if project_paths.iter().all(|p| p.trim().is_empty()) {
        return Ok(ParserOfferReport::default());
    }
    let args = cli_args("offer", &[], &project_paths);
    let value =
        tauri::async_runtime::spawn_blocking(move || run_json(MODULE, &args, true, OFFER_TIMEOUT))
            .await
            .map_err(|e| format!("parser offer task failed: {}", e))??;
    serde_json::from_value::<ParserOfferReport>(value)
        .map_err(|e| format!("unexpected codegraph_parsers offer payload: {}", e))
}

/// "Not now": remember the declined parsers for these projects' languages.
#[command]
pub async fn codegraph_parsers_decline(
    parsers: Vec<String>,
    project_paths: Vec<String>,
) -> Result<(), String> {
    if parsers.iter().all(|p| p.trim().is_empty()) {
        return Ok(());
    }
    let args = cli_args("decline", &parsers, &project_paths);
    tauri::async_runtime::spawn_blocking(move || run_json(MODULE, &args, true, DECLINE_TIMEOUT))
        .await
        .map_err(|e| format!("parser decline task failed: {}", e))??;
    Ok(())
}

/// Install exactly the checked parsers into the orchestrator venv. One
/// install at a time per launcher; a refusal installs nothing.
#[command]
pub async fn codegraph_parsers_install(
    parsers: Vec<String>,
) -> Result<ParserInstallReport, String> {
    let ids: Vec<String> = parsers
        .into_iter()
        .filter(|p| !p.trim().is_empty())
        .collect();
    if ids.is_empty() {
        return Err("no parser selected".to_string());
    }
    let Some(_claim) = single_flight::try_begin(OP_CODEGRAPH_PARSERS_INSTALL) else {
        return Err("a parser install is already running".to_string());
    };
    use vct_launcher_core::activity;
    let job = activity::ActivityGuard::start(activity::ActivitySpec::new(
        INSTALL_ACTIVITY_ID,
        "codegraph_parsers_install",
        ids.join(", "),
        "Code-graph parsers",
    ));
    activity::progress(
        INSTALL_ACTIVITY_ID,
        activity_progress(&InstallProgress::default()),
    );
    let result = install_reporting(&ids).await;
    job.finish(&install_outcome(&result));
    result
}

/// The install itself; every report goes to the activity registry, which the
/// tray panel and the modal (`CodegraphParsersModal.svelte`) both read.
async fn install_reporting(ids: &[String]) -> Result<ParserInstallReport, String> {
    let mut args = cli_args("install", ids, &[]);
    args.push("--progress".to_string());
    let value = tauri::async_runtime::spawn_blocking(move || {
        run_json_reporting(&args, INSTALL_TIMEOUT, |report| {
            vct_launcher_core::activity::progress(INSTALL_ACTIVITY_ID, activity_progress(report));
        })
    })
    .await
    .map_err(|e| format!("parser install task failed: {}", e))??;
    let report = serde_json::from_value::<ParserInstallReport>(value)
        .map_err(|e| format!("unexpected codegraph_parsers install payload: {}", e))?;
    if report.ok {
        tracing::info!(
            "[vct] code-graph parsers installed: {}",
            report.installed.join(", ")
        );
    } else {
        tracing::error!(
            "[vct] code-graph parser install FAILED: {} (log: {}) {}",
            report.message,
            report.log_path,
            report.log_tail
        );
    }
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_args_carry_exactly_the_given_parsers_and_projects() {
        let a = cli_args(
            "install",
            &["powershell".into(), " ".into(), "proto".into()],
            &[],
        );
        assert_eq!(a, vec!["install", "--parsers", "powershell,proto"]);
        let o = cli_args("offer", &[], &["/a".into(), "".into(), "/b c".into()]);
        assert_eq!(o, vec!["offer", "--project", "/a", "--project", "/b c"]);
    }

    #[test]
    fn the_feed_puts_the_phase_on_line_one_and_the_latest_line_on_line_two() {
        let mut feed = InstallProgressFeed::default();
        // A chunk that ends mid-line reports nothing yet.
        assert_eq!(feed.push(b"VCO-PROGRESS step Installing the pars"), None);
        let r = feed.push(b"ers for Kotlin\nVCO-PROGRESS line Collecting tree-sitter-kotlin\r\n");
        assert_eq!(
            r,
            Some(InstallProgress {
                step: Some("Installing the parsers for Kotlin".into()),
                line: Some("Collecting tree-sitter-kotlin".into()),
            })
        );
        // A new phase clears the previous phase's line.
        let r = feed.push(b"VCO-PROGRESS step Checking they load: parsers for Kotlin\n");
        assert_eq!(
            r,
            Some(InstallProgress {
                step: Some("Checking they load: parsers for Kotlin".into()),
                line: None,
            })
        );
    }

    #[test]
    fn the_feed_ignores_what_is_not_progress() {
        let mut feed = InstallProgressFeed::default();
        assert_eq!(feed.push(b"DeprecationWarning: something\n"), None);
        assert_eq!(feed.push(b"VCO-PROGRESS line \n"), None);
        assert_eq!(feed.push(b"VCO-PROGRESS bogus text\n"), None);
        assert_eq!(feed.push(b"codegraph_parsers: failed. Log: /x\n"), None);
        // The same line twice is one report.
        assert!(feed.push(b"VCO-PROGRESS line a\n").is_some());
        assert_eq!(feed.push(b"VCO-PROGRESS line a\n"), None);
    }

    #[test]
    fn a_long_line_is_cut_and_the_report_never_carries_a_counter() {
        let mut feed = InstallProgressFeed::default();
        let long = format!("VCO-PROGRESS line {}\n", "x".repeat(500));
        let r = feed.push(long.as_bytes()).expect("a report");
        assert_eq!(
            r.line.as_deref().map(|l| l.chars().count()),
            Some(DETAIL_MAX_CHARS)
        );
        let p = activity_progress(&r);
        assert_eq!(p.line1.as_deref(), Some(INSTALL_FIRST_STEP));
        assert!(p.done.is_none() && p.total.is_none());
        let p = activity_progress(&InstallProgress {
            step: Some("Installing the parsers for Kotlin".into()),
            line: None,
        });
        assert_eq!(
            p.line1.as_deref(),
            Some("Installing the parsers for Kotlin")
        );
        assert!(p.line2.is_none());
    }

    #[test]
    fn progress_lines_do_not_break_the_final_json_or_pollute_the_error() {
        let stderr = "VCO-PROGRESS step Installing\nreal problem\nVCO-PROGRESS line x\n";
        let v = parse_last_json(MODULE, 0, "noise\n{\"ok\":true}\n", stderr).expect("json");
        assert_eq!(v["ok"], true);
        let e = parse_last_json(MODULE, 1, "not json", stderr).expect_err("no json");
        assert!(e.contains("real problem"));
        assert!(e.starts_with(MODULE), "names the module that ran: {e}");
        assert!(!e.contains("VCO-PROGRESS"));
    }

    #[test]
    fn a_report_that_is_not_ok_ends_the_activity_as_failed() {
        let ok = ParserInstallReport {
            ok: true,
            ..Default::default()
        };
        assert_eq!(install_outcome(&Ok(ok)), Ok(()));
        let bad = ParserInstallReport {
            ok: false,
            message: "pip exited 1".into(),
            ..Default::default()
        };
        assert_eq!(install_outcome(&Ok(bad)), Err("pip exited 1".to_string()));
        assert!(install_outcome(&Ok(ParserInstallReport::default())).is_err());
        assert_eq!(
            install_outcome(&Err("boom".into())),
            Err("boom".to_string())
        );
    }

    /// The Python helper writes the prefix this file reads: one protocol.
    #[test]
    fn the_progress_prefix_matches_the_python_helper() {
        let py = include_str!("../../../../vco_lib/codegraph_parsers.py");
        assert!(py.contains(&format!("PROGRESS_PREFIX = \"{}\"", PROGRESS_PREFIX)));
        assert!(py.contains("PROGRESS_STEP = \"step\"") && py.contains("PROGRESS_LINE = \"line\""));
    }

    #[test]
    fn an_unparseable_offer_payload_degrades_to_nothing_offered() {
        let r: ParserOfferReport = serde_json::from_str("{}").unwrap();
        assert!(r.offers.is_empty());
        let r: ParserOfferReport = serde_json::from_str(
            r#"{"offers":[{"id":"proto","label":"Protocol Buffers","languages":["proto"]}]}"#,
        )
        .unwrap();
        assert_eq!(r.offers[0].id, "proto");
        assert!(r.offers[0].projects.is_empty());
    }
}
