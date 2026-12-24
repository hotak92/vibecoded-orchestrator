// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Is the fine-tune behind a `<module>.finetuning` sentinel still running?
//!
//! v0.2.113. The sentinel's age proves nothing: the launcher stops WATCHING a
//! job after 5 minutes, the job itself has no time limit, and re-creating the
//! container kills it. The sentinel therefore names the job (the launcher
//! writes the id `/finetune` returned), and the container is asked about it.

use std::path::Path;
use std::time::Duration;

/// What the container says about the sentinel's job.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FinetuneLiveness {
    /// The job is queued or training: the container must not be re-created.
    Running,
    /// The job ended, or the container knows no such job (it was restarted).
    Over,
    /// No answer, or a sentinel that names no job (its kick-off never
    /// returned one).
    Unknown,
}

/// Ask the container on `port` about the job `sentinel` names.
pub async fn ask(sentinel: &Path, port: u16) -> FinetuneLiveness {
    let content = std::fs::read_to_string(sentinel).unwrap_or_default();
    // `1`: written before the job has an id.
    let job_id = content.trim();
    if job_id.is_empty() || job_id == "1" {
        return FinetuneLiveness::Unknown;
    }
    let client = match vct_launcher_core::services::loopback_http::client(Duration::from_secs(30)) {
        Ok(c) => c,
        Err(_) => return FinetuneLiveness::Unknown,
    };
    let answer = client
        .get(format!("http://127.0.0.1:{port}/finetune_status"))
        .query(&[("job_id", job_id)])
        .send()
        .await;
    match answer {
        Ok(r) if r.status() == reqwest::StatusCode::NOT_FOUND => FinetuneLiveness::Over,
        Ok(r) if r.status().is_success() => {
            let body: serde_json::Value = r.json().await.unwrap_or_default();
            match body.get("state").and_then(|s| s.as_str()) {
                Some("done" | "failed" | "error") => FinetuneLiveness::Over,
                Some(_) => FinetuneLiveness::Running,
                None => FinetuneLiveness::Unknown,
            }
        }
        _ => FinetuneLiveness::Unknown,
    }
}

/// Wait until the job behind `sentinel` is over, however long it trains, and
/// remove the sentinel. Checked every `interval`. Only `max_unanswered` checks
/// IN A ROW without an answer end the wait early: then nothing is left to ask
/// (a crashed launcher's sentinel, a container that is gone). "Over" has to be
/// heard twice: a launcher still watching the job first loads the new weights
/// into the container, then clears the sentinel itself.
pub async fn wait_until_over(
    module_id: &str,
    sentinel: &Path,
    port: u16,
    interval: Duration,
    max_unanswered: u32,
) {
    let mut unanswered = 0u32;
    let mut heard_over = false;
    loop {
        tokio::time::sleep(interval).await;
        if !sentinel.exists() {
            tracing::info!(
                module_id,
                "[finetune_liveness] fine-tune finished (sentinel cleared)"
            );
            return;
        }
        let answer = ask(sentinel, port).await;
        let over_before = std::mem::replace(&mut heard_over, answer == FinetuneLiveness::Over);
        match answer {
            FinetuneLiveness::Running => unanswered = 0,
            FinetuneLiveness::Over if !over_before => unanswered = 0,
            FinetuneLiveness::Over => {
                tracing::info!(
                    module_id,
                    "[finetune_liveness] the container reports the fine-tune over"
                );
                let _ = std::fs::remove_file(sentinel);
                return;
            }
            FinetuneLiveness::Unknown => {
                unanswered += 1;
                if unanswered >= max_unanswered {
                    tracing::warn!(
                        module_id,
                        unanswered,
                        "[finetune_liveness] nobody answers for the fine-tune sentinel; \
                         treating it as stale"
                    );
                    let _ = std::fs::remove_file(sentinel);
                    return;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    /// A container that answers `/finetune_status` with `answers[n]` to the
    /// n-th request (the last one repeats). Returns its port and the count.
    async fn container(answers: Vec<(u16, &'static str)>) -> (u16, Arc<AtomicUsize>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let asked = Arc::new(AtomicUsize::new(0));
        let count = asked.clone();
        tokio::spawn(async move {
            loop {
                let (mut s, _) = listener.accept().await.unwrap();
                let mut buf = vec![0u8; 4096];
                let n = s.read(&mut buf).await.unwrap_or(0);
                assert!(String::from_utf8_lossy(&buf[..n]).contains("job_id=job-7"));
                let i = count.fetch_add(1, Ordering::SeqCst).min(answers.len() - 1);
                let (code, body) = answers[i];
                let reply = format!(
                    "HTTP/1.1 {code} X\r\nContent-Type: application/json\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = s.write_all(reply.as_bytes()).await;
            }
        });
        (port, asked)
    }

    fn sentinel(dir: &tempfile::TempDir, content: &str) -> std::path::PathBuf {
        let path = dir.path().join("m.finetuning");
        std::fs::write(&path, content).unwrap();
        path
    }

    #[tokio::test]
    async fn the_containers_answer_decides() {
        let dir = tempfile::tempdir().unwrap();
        let file = sentinel(&dir, "job-7");
        for (code, body, expected) in [
            (200, r#"{"state":"running"}"#, FinetuneLiveness::Running),
            (200, r#"{"state":"done"}"#, FinetuneLiveness::Over),
            (200, r#"{"state":"failed"}"#, FinetuneLiveness::Over),
            (404, r#"{"error":"unknown job_id"}"#, FinetuneLiveness::Over),
            (500, "{}", FinetuneLiveness::Unknown),
            (200, "{}", FinetuneLiveness::Unknown),
        ] {
            let (port, _) = container(vec![(code, body)]).await;
            assert_eq!(ask(&file, port).await, expected, "{code} {body}");
        }
        let no_job = sentinel(&dir, "1");
        assert_eq!(ask(&no_job, 9).await, FinetuneLiveness::Unknown);
    }

    /// The old cap removed the sentinel after a fixed number of polls and the
    /// container was re-created under a job that was still training.
    #[tokio::test]
    async fn a_running_job_outlasts_the_silence_cap() {
        let dir = tempfile::tempdir().unwrap();
        let file = sentinel(&dir, "job-7");
        let mut answers = vec![(200, r#"{"state":"running"}"#); 12];
        answers.push((200, r#"{"state":"done"}"#));
        let (port, asked) = container(answers).await;
        wait_until_over("m", &file, port, Duration::from_millis(1), 3).await;
        assert_eq!(asked.load(Ordering::SeqCst), 14);
        assert!(!file.exists());
    }

    #[tokio::test]
    async fn a_sentinel_nobody_answers_for_is_stale() {
        let dir = tempfile::tempdir().unwrap();
        let file = sentinel(&dir, "1");
        wait_until_over("m", &file, 9, Duration::from_millis(1), 3).await;
        assert!(!file.exists());
    }
}
