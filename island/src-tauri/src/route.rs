//! Local Tray discovery does not submit a prompt or wake a worker.
use futures_util::{stream::FuturesOrdered, StreamExt};
use serde_json::Value;
use std::time::Duration;

pub fn client(millis: u64) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_millis(millis))
        .build()
        .map_err(|e| e.to_string())
}

#[derive(Debug, PartialEq, Eq)]
pub struct Route {
    pub port: u16,
    pub label: String,
    pub generation: String,
}

pub fn valid_generation(s: &str) -> bool {
    s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit())
}

pub fn health(port: u16, json: &Value) -> Option<Route> {
    if json["proxy"] != "onionmint-tray"
        || json["status"] != "ok"
        || json["port"].as_u64() != Some(port as u64)
    {
        return None;
    }
    if json["island_protocol"] != 2 {
        return None;
    }
    let generation = json["route_generation"].as_str()?;
    if !valid_generation(generation) {
        return None;
    }
    let label = match json["pool_mode"].as_str()? {
        "room" if !json["room_code"].as_str().unwrap_or("").trim().is_empty() => "Friend Room",
        "public" => "Public pool",
        _ => return None,
    };
    Some(Route {
        port,
        label: label.into(),
        generation: generation.to_string(),
    })
}

pub async fn probe(client: &reqwest::Client, port: u16) -> Option<Route> {
    let url = format!("http://127.0.0.1:{port}/health");
    let response = client.get(url).send().await.ok()?.error_for_status().ok()?;
    let json: Value = response.json().await.ok()?;
    health(port, &json)
}

// Wait once for parallel probes. Keep priority deterministic and never
// move an already selected request to another port when that route fails.
pub async fn find(ports: &[u16], preferred: Option<u16>) -> Option<Route> {
    let http = client(420).ok()?;
    if let Some(port) = preferred {
        if !ports.contains(&port) {
            return None;
        }
        return probe(&http, port).await;
    }
    // Poll all ports concurrently but consume in priority order. Drop any slower,
    // lower-priority probes as soon as the first eligible route is known.
    let mut probes: FuturesOrdered<_> = ports.iter().map(|&port| probe(&http, port)).collect();
    while let Some(candidate) = probes.next().await {
        if candidate.is_some() {
            return candidate;
        }
    }
    None
}

pub fn read_event(data: &str) -> Result<(Option<String>, bool), String> {
    if data == "[DONE]" {
        return Ok((None, true));
    }
    let json: Value = serde_json::from_str(data).map_err(|_| "Invalid GPU stream frame.")?;
    if !json["error"].is_null() {
        return Err(json["error"]["message"]
            .as_str()
            .or(json["error"].as_str())
            .unwrap_or("GPU worker reported an error.")
            .chars()
            .take(240)
            .collect());
    }
    let choice = &json["choices"][0];
    if matches!(
        choice["finish_reason"].as_str(),
        Some(reason) if !reason.is_empty() && reason != "stop"
    ) {
        return Err("Worker stopped before completing the response.".into());
    }
    Ok((
        choice["delta"]["content"].as_str().map(String::from),
        choice["finish_reason"] == "stop",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn excludes_foreign_services_and_incomplete_rooms() {
        let mut h = json!({"port":11434,"proxy":"onionmint-tray","island_protocol":2,"route_generation":"aabbccddaabbccddaabbccddaabbccdd","pool_mode":"room","status":"ok"});
        assert!(health(11434, &h).is_none());
        h["room_code"] = json!("test-room");
        assert_eq!(health(11434, &h).unwrap().label, "Friend Room");
        assert!(health(11442, &h).is_none());
        h["proxy"] = json!("other");
        assert!(health(11434, &h).is_none());
        assert!(health(11434, &json!({"data":[]})).is_none());
    }
    #[test]
    fn rejects_unpinned_and_old_trays() {
        let mut h =
            json!({"port":11434,"proxy":"onionmint-tray","status":"ok","pool_mode":"public"});
        assert!(health(11434, &h).is_none());
        h["island_protocol"] = json!(2);
        h["route_generation"] = json!("bad token");
        assert!(health(11434, &h).is_none());
        h["route_generation"] = json!("aabbccddaabbccddaabbccddaabbccdd");
        assert!(health(11434, &h).is_some());
    }
    #[test]
    fn stream_distinguishes_progress_failure_and_end() {
        assert_eq!(
            read_event(r#"{"choices":[{"delta":{"content":"text"}}]}"#).unwrap(),
            (Some("text".into()), false)
        );
        assert!(read_event("[DONE]").unwrap().1);
        assert!(read_event(r#"{"error":"worker left"}"#).is_err());
        assert!(read_event("broken").is_err());
        assert!(read_event(r#"{"choices":[{"finish_reason":"length"}]}"#).is_err());
    }
    #[tokio::test]
    async fn selected_failure_does_not_switch_to_public() {
        use std::{
            io::{Read, Write},
            net::TcpListener,
        };
        let s = TcpListener::bind("127.0.0.1:0").unwrap();
        let p = s.local_addr().unwrap().port();
        let bad = TcpListener::bind("127.0.0.1:0").unwrap();
        let b = bad.local_addr().unwrap().port();
        drop(bad);
        let listener = std::thread::spawn(move || {
            let (mut sk, _) = s.accept().unwrap();
            let mut buffer = [0; 1024];
            let _ = sk.read(&mut buffer);
            let data =
                json!({"status":"ok","proxy":"onionmint-tray","island_protocol":2,"route_generation":"aabbccddaabbccddaabbccddaabbccdd","port":p,"pool_mode":"public"})
                    .to_string();
            write!(
                sk,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                data.len(),
                data
            )
            .unwrap();
        });
        assert!(find(&[b, p], Some(b)).await.is_none());
        assert_eq!(find(&[b, p], None).await.unwrap().port, p);
        listener.join().unwrap();
    }

    async fn fake_tray(delay: u64) -> u16 {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::TcpListener,
        };
        let socket = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = socket.local_addr().unwrap().port();
        tokio::spawn(async move {
            let (mut conn, _) = socket.accept().await.unwrap();
            let mut buf = [0; 2048];
            if conn.read(&mut buf).await.unwrap_or(0) == 0 {
                return;
            }
            tokio::time::sleep(Duration::from_millis(delay)).await;
            let data=json!({"status":"ok","proxy":"onionmint-tray","island_protocol":2,
                "route_generation":"aabbccddaabbccddaabbccddaabbccdd","port":port,"pool_mode":"public"}).to_string();
            let _ = conn
                .write_all(
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        data.len(),
                        data
                    )
                    .as_bytes(),
                )
                .await;
        });
        port
    }

    #[tokio::test]
    async fn does_not_wait_for_unneeded_port() {
        let ports = [fake_tray(0).await, fake_tray(600).await];
        let started = std::time::Instant::now();
        let selected = tokio::time::timeout(Duration::from_millis(300), find(&ports, None))
            .await
            .unwrap()
            .unwrap();
        eprintln!(
            "First eligible Tray with a stalled second port in {:?}",
            started.elapsed()
        );
        assert_eq!(selected.port, ports[0]);
    }

    #[tokio::test]
    async fn fast_other_tray_cannot_steal_priority() {
        let ports = [fake_tray(45).await, fake_tray(0).await];
        assert_eq!(find(&ports, None).await.unwrap().port, ports[0]);
    }
}
