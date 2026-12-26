//! Ownership of cancellation belongs to one request. A Stop command can
//! reach the native dispatcher before its asynchronously scheduled Start.
use std::{
    collections::VecDeque,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};
use tokio::sync::oneshot;

// Remember recent cancelled IDs only. IDs contain neither speech nor prompts.
pub struct Stops<T>(VecDeque<T>);
impl<T> Default for Stops<T> {
    fn default() -> Self {
        Self(VecDeque::new())
    }
}
impl<T: PartialEq> Stops<T> {
    pub fn mark(&mut self, id: T) {
        if self.0.contains(&id) {
            return;
        }
        if self.0.len() >= 64 {
            self.0.pop_front();
        }
        self.0.push_back(id);
    }
    pub fn contains(&self, id: &T) -> bool {
        self.0.contains(id)
    }
}

#[derive(Default)]
pub struct Chat {
    active: Option<(String, oneshot::Sender<()>)>,
    stopped: Stops<String>,
}
impl Chat {
    pub fn begin(&mut self, id: String) -> Result<oneshot::Receiver<()>, String> {
        if self.stopped.contains(&id) {
            return Err("Chat stopped.".into());
        }
        if self.active.is_some() {
            return Err("A chat is already running.".into());
        }
        let (tx, rx) = oneshot::channel();
        self.active = Some((id, tx));
        Ok(rx)
    }
    pub fn end(&mut self, id: &str) {
        if self.active.as_ref().is_some_and(|a| a.0 == id) {
            self.active.take();
        }
    }
    pub fn cancel(&mut self, id: String) {
        if self.active.as_ref().is_some_and(|a| a.0 == id) {
            self.cancel_current();
        }
        self.stopped.mark(id);
    }
    pub fn cancel_current(&mut self) {
        if let Some((id, tx)) = self.active.take() {
            self.stopped.mark(id);
            let _ = tx.send(());
        }
    }
}

#[derive(Default, Clone)]
pub struct Voice(Arc<Mutex<Mic>>);
#[derive(Default)]
struct Mic {
    active: Option<Recording>,
    stopped: Stops<u64>,
}
#[derive(Default, Clone)]
struct Recording {
    id: u64,
    stop: Arc<AtomicBool>,
    discard: Arc<AtomicBool>,
}

pub struct Lease {
    owner: Voice,
    capture: Recording,
}
impl Lease {
    pub fn flags(&self) -> (Arc<AtomicBool>, Arc<AtomicBool>) {
        (self.capture.stop.clone(), self.capture.discard.clone())
    }
}
impl Drop for Lease {
    fn drop(&mut self) {
        if let Ok(mut mic) = self.owner.0.lock() {
            if mic.active.as_ref().is_some_and(|r| r.id == self.capture.id) {
                mic.active.take();
                mic.stopped.mark(self.capture.id);
            }
        }
    }
}
impl Voice {
    pub fn busy(&self) -> bool {
        self.0.lock().is_ok_and(|m| m.active.is_some())
    }
    fn try_begin(&self, id: u64) -> Result<Option<Lease>, String> {
        let mut mic = self.0.lock().map_err(|_| "Microphone unavailable.")?;
        if mic.stopped.contains(&id) {
            return Err("Capture cancelled.".into());
        }
        if let Some(other) = mic.active.as_ref() {
            if other.discard.load(Ordering::Acquire) {
                return Ok(None);
            }
            return Err("Microphone already in use.".into());
        }
        let capture = Recording {
            id,
            ..Recording::default()
        };
        mic.active = Some(capture.clone());
        Ok(Some(Lease {
            owner: self.clone(),
            capture,
        }))
    }
    pub async fn begin(&self, id: u64) -> Result<Lease, String> {
        for _ in 0..25 {
            if let Some(lease) = self.try_begin(id)? {
                return Ok(lease);
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
        Err("The previous microphone session is still closing.".into())
    }
    pub fn stop(&self, id: Option<u64>, discard: bool) {
        if let Ok(mut mic) = self.0.lock() {
            if let Some(id) = id {
                mic.stopped.mark(id);
            }
            if let Some(active) = mic.active.as_ref() {
                if id.is_none() || id == Some(active.id) {
                    if discard {
                        active.discard.store(true, Ordering::Release);
                    }
                    active.stop.store(true, Ordering::Release);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stop_before_start_never_opens_microphone() {
        let voice = Voice::default();
        voice.stop(Some(3), true);
        assert!(voice.try_begin(3).is_err());
        assert!(voice.try_begin(4).unwrap().is_some());
    }
    #[test]
    fn late_stop_cannot_discard_new_turn() {
        let voice = Voice::default();
        let a = voice.try_begin(3).unwrap().unwrap();
        voice.stop(Some(3), true);
        assert!(a.flags().1.load(Ordering::Acquire));
        assert!(voice.try_begin(4).unwrap().is_none());
        drop(a);
        let b = voice.try_begin(4).unwrap().unwrap();
        voice.stop(Some(3), true);
        assert!(!b.flags().0.load(Ordering::Acquire));
        voice.stop(Some(4), false);
        assert!(b.flags().0.load(Ordering::Acquire));
        assert!(!b.flags().1.load(Ordering::Acquire));
    }
    #[test]
    fn pause_discards_current_microphone_and_closes_lease() {
        let voice = Voice::default();
        let a = voice.try_begin(15).unwrap().unwrap();
        assert!(voice.try_begin(16).is_err());
        voice.stop(None, true);
        assert!(a.flags().1.load(Ordering::Acquire));
        drop(a);
        assert!(voice.try_begin(15).is_err());
    }
    #[tokio::test]
    async fn cancelled_waiter_cannot_restart_after_cleanup() {
        let voice = Voice::default();
        let old = voice.begin(1).await.unwrap();
        voice.stop(Some(1), true);
        let cancel = async {
            tokio::time::sleep(std::time::Duration::from_millis(2)).await;
            voice.stop(Some(2), true);
            drop(old);
        };
        let (result, _) = tokio::join!(voice.begin(2), cancel);
        assert!(result.is_err());
    }
    #[test]
    fn stop_chat_race_and_stale_finish_cannot_affect_next_answer() {
        let mut chat = Chat::default();
        chat.cancel("first".into());
        assert!(chat.begin("first".into()).is_err());
        let mut second = chat.begin("second".into()).unwrap();
        chat.end("first");
        chat.cancel("first".into());
        assert!(matches!(
            second.try_recv(),
            Err(oneshot::error::TryRecvError::Empty)
        ));
        chat.cancel("second".into());
        assert!(second.try_recv().is_ok());
        assert!(chat.begin("third".into()).is_ok());
    }
}
