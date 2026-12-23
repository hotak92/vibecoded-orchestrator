// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The redirect rule of every HTTP client the launcher and the hub build for
//! a service endpoint (Weaviate / Ollama / code-embed) — v0.2.97, R7a F7 —
//! and the "did it answer?" rule. Callers build clients through
//! [`super::loopback_http`], which adds the no-proxy rule for a loopback host.
//!
//! A probe asks "does THIS endpoint answer as the service?", so it must never
//! be answered by another one. reqwest follows up to 10 redirects by default:
//! an unrelated app on the probed port (a dev proxy, a login page) answering
//! `302 https://elsewhere/…` would make the probe leave the endpoint — off
//! loopback, through whatever proxy is configured — and read that answer as
//! the service's. A probe client built here does not follow redirects, and a
//! probe counts only a 2xx as "answers" ([`answered`]): a 3xx is an answer,
//! but not the service's.
//!
//! MUST MATCH the Python probes' rule (`vco_lib/service_probe_http.py`,
//! used by the detector, the lifecycle health checks and the adoption).

/// A `reqwest` client builder that follows NO redirect. Callers build their
/// clients through [`super::loopback_http`] (which adds the no-proxy rule for
/// a loopback host); this is its redirect half.
pub fn probe_client_builder() -> reqwest::ClientBuilder {
    reqwest::Client::builder().redirect(reqwest::redirect::Policy::none())
}

/// Did a probe's response say the service answered? Only a 2xx does.
pub fn answered(status: reqwest::StatusCode) -> bool {
    status.is_success()
}

/// v0.2.111 NETX: the local model server's listing paths. The key is sent
/// only when one of these paths is at the exact origin of VCO's own managed
/// loopback row ([`needs_local_models_key_for_row`]). Weaviate and code-embed
/// have no such route. MUST MATCH
/// `KEY_GATED_PROBE_PATHS` in `vco_lib/local_model_server/llamacpp.py`
/// (pinned by tests/test_v02111_netx_exposure.py).
pub const KEY_GATED_PROBE_PATHS: [&str; 2] = ["/v1/models", "/models"];

/// Is `url` exactly this row's own managed loopback origin — the host it names
/// or the address it is rendered at (`service_endpoints::render_host`)? No
/// other loopback spelling counts. Shared by every keyed Rust client; the
/// probe helper below adds only its listing-path rule.
pub fn local_models_key_origin_for_row(
    url: &str,
    row: &crate::db::service_endpoints::ServiceEndpointRow,
) -> bool {
    use crate::db::service_endpoints::EndpointMode;

    let Ok(u) = reqwest::Url::parse(url) else {
        return false;
    };
    let Some(host) = u.host_str() else {
        return false;
    };
    let Some(port) = u.port_or_known_default() else {
        return false;
    };
    let row_host = row
        .host
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']');
    let url_host = host.trim().trim_start_matches('[').trim_end_matches(']');
    row.service == "local_models"
        && row.mode == EndpointMode::VcoManaged
        && u.scheme().eq_ignore_ascii_case(&row.scheme)
        && (url_host.eq_ignore_ascii_case(row_host)
            || url_host == super::service_endpoints::render_host(row))
        && port == row.port
        && super::service_endpoints::is_loopback_host(row_host)
        && super::service_endpoints::is_loopback_host(url_host)
}

/// Does a probe of `url` need the key for this exact managed row? Tier-C
/// mirror of `vco_lib.service_probe_http.probe_key_required`: the hub probes
/// synchronously and cannot spawn Python per request. Both sides execute
/// `tests/fixtures/local_models_probe_key_parity.json`.
pub fn needs_local_models_key_for_row(
    url: &str,
    row: &crate::db::service_endpoints::ServiceEndpointRow,
) -> bool {
    reqwest::Url::parse(url)
        .map(|u| KEY_GATED_PROBE_PATHS.contains(&u.path().trim_end_matches('/')))
        .unwrap_or(false)
        && local_models_key_origin_for_row(url, row)
}

/// Does a probe of `url` need the local model server's key? Only the exact
/// origin of the machine's own managed loopback row qualifies. Every legacy,
/// adopted, LAN or merely co-resident endpoint is probed without the key.
pub fn needs_local_models_key(url: &str) -> bool {
    super::service_endpoints::machine_row_from_disk(
        super::service_endpoints::CoreService::LocalModels,
    )
    .map(|row| needs_local_models_key_for_row(url, &row))
    .unwrap_or(false)
}

/// `GET url` on a probe client — with the local model server's key when the
/// path is its listing ([`needs_local_models_key`]). The ONE probe request
/// builder (mirror of `vco_lib.service_probe_http.open_probe`); `Err` when
/// the key is needed but cannot be read — the probe reports that, never asks
/// again without the key.
pub fn get(client: &reqwest::Client, url: &str) -> Result<reqwest::RequestBuilder, String> {
    let row = super::service_endpoints::machine_row_from_disk(
        super::service_endpoints::CoreService::LocalModels,
    );
    get_for_row(client, url, row.as_ref())
}

/// [`get`] for a caller that already holds the local model server's row (a
/// probe loop must not open the database again for every request).
pub fn get_for_row(
    client: &reqwest::Client,
    url: &str,
    local_models: Option<&crate::db::service_endpoints::ServiceEndpointRow>,
) -> Result<reqwest::RequestBuilder, String> {
    let rb = client.get(url);
    if local_models.is_some_and(|row| needs_local_models_key_for_row(url, row)) {
        super::local_models_key::authorize_for_row(rb, url, local_models)
    } else {
        Ok(rb)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    /// A loopback responder: `/start` answers `302 → /landed`, `/landed`
    /// answers 200 and counts its hits. Test-owned, bound to an ephemeral
    /// port on 127.0.0.1 — never a real service.
    fn redirecting_server() -> (String, Arc<AtomicUsize>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let landed = Arc::new(AtomicUsize::new(0));
        let hits = Arc::clone(&landed);
        let target = format!("{base}/landed");
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let mut stream = stream;
                let mut buf = [0u8; 2048];
                let n = stream.read(&mut buf).unwrap_or(0);
                let head = String::from_utf8_lossy(&buf[..n]);
                let resp = if head.starts_with("GET /landed") {
                    hits.fetch_add(1, Ordering::SeqCst);
                    "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
                        .to_string()
                } else {
                    format!(
                        "HTTP/1.1 302 Found\r\nLocation: {target}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                };
                let _ = stream.write_all(resp.as_bytes());
            }
        });
        (base, landed)
    }

    #[test]
    fn local_models_key_origin_matches_the_python_parity_table() {
        use crate::db::service_endpoints::{EndpointMode, ServiceEndpointRow};

        let text = include_str!("../../../../../tests/fixtures/local_models_probe_key_parity.json");
        let cases: serde_json::Value = serde_json::from_str(text).unwrap();
        for case in cases.as_array().unwrap() {
            let row_case = &case["row"];
            let row = ServiceEndpointRow {
                mode: EndpointMode::parse(row_case["mode"].as_str().unwrap()).unwrap(),
                scheme: row_case["scheme"].as_str().unwrap().to_string(),
                ..ServiceEndpointRow::new(
                    "local_models",
                    EndpointMode::VcoManaged,
                    row_case["host"].as_str().unwrap(),
                    row_case["port"].as_u64().unwrap() as u16,
                )
            };
            assert_eq!(
                needs_local_models_key_for_row(case["url"].as_str().unwrap(), &row),
                case["expected"].as_bool().unwrap(),
                "{}",
                case["name"].as_str().unwrap()
            );
            assert_eq!(
                local_models_key_origin_for_row(case["url"].as_str().unwrap(), &row),
                case["auth_expected"].as_bool().unwrap(),
                "origin: {}",
                case["name"].as_str().unwrap()
            );
        }
    }

    /// Red if the builder follows redirects (reqwest's default): the probe
    /// would make a SECOND request, to wherever the 302 points, and read a
    /// 200 from it as the service answering.
    #[tokio::test]
    async fn a_probe_never_follows_a_redirect_and_a_3xx_is_not_an_answer() {
        let (base, landed) = redirecting_server();
        let client = probe_client_builder()
            .timeout(std::time::Duration::from_secs(5))
            .build()
            .unwrap();
        let resp = client.get(format!("{base}/start")).send().await.unwrap();
        assert_eq!(resp.status().as_u16(), 302);
        assert!(!answered(resp.status()));
        assert_eq!(
            landed.load(Ordering::SeqCst),
            0,
            "the redirect target was fetched"
        );
        let ok = client.get(format!("{base}/landed")).send().await.unwrap();
        assert!(answered(ok.status()));
    }
}
