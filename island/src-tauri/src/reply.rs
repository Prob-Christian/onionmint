//! Streaming and single-response adapters for local Tray workers.
use crate::route;
use serde_json::Value;

const CAP: usize = 4 * 1024 * 1024;
#[derive(Default)]
pub struct Reply {
    pending: Vec<u8>,
    answer: String,
    single: bool,
    saw_stop: bool,
    detected: bool,
    finished: bool,
    bytes: usize,
}
impl Reply {
    pub fn new(mime: &str) -> Self {
        Self {
            single: mime.to_ascii_lowercase().contains("application/json"),
            ..Self::default()
        }
    }
    pub fn push(
        &mut self,
        fragment: &[u8],
        eof: bool,
        mut emit: impl FnMut(&str),
    ) -> Result<bool, String> {
        self.bytes = self.bytes.saturating_add(fragment.len());
        if self.bytes > CAP {
            return Err("GPU response exceeded the size limit.".into());
        }
        self.pending.extend_from_slice(fragment);
        // Some coordinators strip or rewrite Content-Type. The first nonblank
        // byte disambiguates a JSON document from an SSE response.
        if !self.detected {
            if let Some(&first) = fragment.iter().find(|b| !b.is_ascii_whitespace()) {
                self.single = first == b'{';
                self.detected = true;
            }
        }
        if self.single {
            if !eof {
                return Ok(false);
            }
            let root: Value =
                serde_json::from_slice(&self.pending).map_err(|_| "Malformed worker response.")?;
            if !root["error"].is_null() {
                return Err("GPU worker reported an error.".into());
            }
            let item = &root["choices"][0];
            if !item["finish_reason"].is_null() && item["finish_reason"] != "stop" {
                return Err("Worker stopped before completing the response.".into());
            }
            let text = item["message"]["content"]
                .as_str()
                .ok_or("Worker returned no message.")?;
            self.answer.push_str(text);
            self.finished = true;
            emit(text);
            return Ok(true);
        }
        if eof {
            self.pending.push(b'\n')
        }
        let mut used = 0;
        for line in self.pending.split_inclusive(|b| *b == b'\n') {
            if line.last() != Some(&b'\n') {
                break;
            }
            used += line.len();
            let line = std::str::from_utf8(line)
                .map_err(|_| "Worker sent invalid text.")?
                .trim();
            if let Some(event) = line.strip_prefix("event:") {
                if matches!(event.trim(), "error" | "failed" | "response.failed") {
                    return Err("GPU worker signaled an error. Review any partial reply.".into());
                }
            }
            if let Some(data) = line.strip_prefix("data:") {
                if data.trim().is_empty() {
                    continue;
                }
                let (text, end) = route::read_event(data.trim())?;
                if let Some(text) = text {
                    if self.saw_stop && !text.is_empty() {
                        return Err("Worker sent extra content after the final token.".into());
                    }
                    self.answer.push_str(&text);
                    if !text.is_empty() {
                        emit(&text)
                    }
                }
                if end && data.trim() == "[DONE]" {
                    self.finished = true;
                    break;
                }
                // finish_reason describes a choice. A subsequent transport
                // error must not turn an incomplete request into a success.
                self.saw_stop |= end;
            }
        }
        self.pending.drain(..used);
        self.finished |= eof && self.saw_stop;
        Ok(self.finished)
    }
    pub fn result(self) -> Result<String, String> {
        if !self.finished || self.answer.trim().is_empty() {
            return Err("Worker disconnected without a complete reply. Review the partial text before retrying.".into());
        }
        Ok(self.answer)
    }
}
pub async fn read_response(
    resp: reqwest::Response,
    idle: std::time::Duration,
    mut emit: impl FnMut(&str),
) -> Result<String, String> {
    use futures_util::StreamExt;
    let mime = resp
        .headers()
        .get("content-type")
        .and_then(|h| h.to_str().ok())
        .unwrap_or("");
    let mut reply = Reply::new(mime);
    let mut stream = resp.bytes_stream();
    loop {
        let next = tokio::time::timeout(idle, stream.next())
            .await
            .map_err(|_| "GPU timed out. Check the worker before retrying.")?;
        let eof = next.is_none();
        let bytes = next
            .transpose()
            .map_err(|_| "Worker connection interrupted. No request was replayed.")?
            .unwrap_or_default();
        let finished = reply.push(&bytes, eof, &mut emit)?;
        if finished || eof {
            break;
        }
    }
    reply.result()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn split_utf8_crlf_and_heartbeat() {
        let mut reply = Reply::default();
        let mut visible = String::new();
        for b in ": ping\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"hi café 🌱\"}}]}\r\n\ndata: [DONE]\n".as_bytes(){
            reply.push(&[*b],false,|t|visible.push_str(t)).unwrap();
        }
        assert_eq!(visible, "hi café 🌱");
        assert_eq!(reply.result().unwrap(), visible);
    }
    #[test]
    fn incomplete_not_a_success() {
        let mut r = Reply::default();
        assert!(!r
            .push(
                b"data: {\"choices\":[{\"delta\":{\"content\":\"part\"}}]}",
                true,
                |_| {}
            )
            .unwrap());
        assert!(r.result().is_err());
        let mut blank = Reply::default();
        blank.push(b"data: [DONE]", true, |_| {}).unwrap();
        assert!(blank.result().is_err());
    }
    #[test]
    fn final_single_json() {
        let mut r = Reply::new("application/json; charset=utf-8");
        assert!(!r
            .push(br#"{"choices":[{"message":"#, false, |_| panic!())
            .unwrap());
        assert!(r
            .push(
                br#"{"content":"yes"},"finish_reason":"stop"}]}"#,
                true,
                |_| {}
            )
            .unwrap());
        assert_eq!(r.result().unwrap(), "yes");
    }
    #[test]
    fn rejects_unusable_replies() {
        for payload in [
            r#"{"error":{"message":"no worker"}}"#,
            r#"{"choices":[{"message":{"content":"half"},"finish_reason":"length"}]}"#,
            "{",
        ] {
            assert!(Reply::new("application/json")
                .push(payload.as_bytes(), true, |_| {})
                .is_err());
        }
        assert!(Reply::default()
            .push(&vec![42u8; CAP + 1], false, |_| {})
            .is_err());
    }

    #[test]
    fn reject_late_stream_error_after_choice_stop() {
        let mut r = Reply::default();
        assert!(!r.push(b"data: {\"choices\":[{\"delta\":{\"content\":\"partial\"},\"finish_reason\":\"stop\"}]}\n\n", false, |_|{}).unwrap());
        assert!(r
            .push(b"event: error\ndata: upstream lost\n", true, |_| {})
            .is_err());
    }

    #[test]
    fn mislabeled_json_and_mislabeled_sse() {
        let mut r = Reply::new("text/plain");
        r.push(b" \n", false, |_| {}).unwrap();
        assert!(r
            .push(
                br#"{"choices":[{"message":{"content":"ok"}}]}"#,
                true,
                |_| {}
            )
            .unwrap());
        assert_eq!(r.result().unwrap(), "ok");
        let mut r = Reply::new("application/json");
        assert!(r.push(b"data: {\"choices\":[{\"delta\":{\"content\":\"yes\"},\"finish_reason\":\"stop\"}]}\n\n",true,|_|{}).unwrap());
        assert_eq!(r.result().unwrap(), "yes");
    }

    async fn loopback(tail: &'static [u8], delay: u64) -> reqwest::Response {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::TcpListener,
        };
        let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = server.local_addr().unwrap().port();
        tokio::spawn(async move {
            let (mut sk, _) = server.accept().await.unwrap();
            let mut buf = [0; 2048];
            let _ = sk.read(&mut buf).await.unwrap();
            sk.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"first\"}}]}\n\n").await.unwrap();
            tokio::time::sleep(std::time::Duration::from_millis(delay)).await;
            let _ = sk.write_all(tail).await;
        });
        route::client(2500)
            .unwrap()
            .get(format!("http://127.0.0.1:{port}/"))
            .send()
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn real_http_stream_displays_progress_before_finish() {
        let resp = loopback(
            b"data: {\"choices\":[{\"delta\":{\"content\":\" second\"}}]}\n\ndata: [DONE]\n",
            100,
        )
        .await;
        let mut chunks = Vec::new();
        let out = read_response(resp, std::time::Duration::from_secs(1), |s| {
            chunks.push(s.to_owned())
        })
        .await
        .unwrap();
        assert_eq!(out, "first second");
        assert_eq!(chunks, vec!["first", " second"]);
    }
    #[tokio::test]
    async fn real_disconnect_is_partial_only() {
        let mut partial = String::new();
        let out = read_response(
            loopback(b"", 5).await,
            std::time::Duration::from_secs(1),
            |s| partial.push_str(s),
        )
        .await;
        assert!(out.is_err());
        assert_eq!(partial, "first");
    }
    #[tokio::test]
    async fn stalled_worker_times_out_without_replay() {
        let out = read_response(
            loopback(b"data: [DONE]\n", 600).await,
            std::time::Duration::from_millis(100),
            |_| {},
        )
        .await;
        assert!(out.unwrap_err().contains("timed out"));
    }
}
