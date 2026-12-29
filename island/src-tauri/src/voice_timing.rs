//! All values in milliseconds. Windows audio arrives in 80 ms blocks.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pace {
    Live,
    Quick,
    Balanced,
    Patient,
    Stop,
}
impl Pace {
    pub fn from_name(pace: Option<&str>) -> Self {
        match pace {
            Some("live") => Self::Live,
            Some("quick") => Self::Quick,
            Some("patient") => Self::Patient,
            Some("stop") => Self::Stop,
            _ => Self::Balanced,
        }
    }
    #[allow(dead_code)]
    pub fn endpoint(self, voiced_blocks: u32, quiet: u128) -> bool {
        self.endpoint_with_bonus(voiced_blocks, quiet, 0)
    }
    pub fn endpoint_with_bonus(self, voiced_blocks: u32, quiet: u128, bonus_ms: u128) -> bool {
        let (short, long) = match self {
            // Natural conversational pause for hands-free Live Voice:
            // never chops mid-breath (old 280ms cut users off mid-sentence!), still responds in <0.9s.
            Self::Live => (1040, 820),
            Self::Quick => (560, 400),
            Self::Balanced => (800, 560),
            Self::Patient => (1200, 960),
            Self::Stop => (480, 400),
        };
        let threshold = (if voiced_blocks < 6 { short } else { long }) + bonus_ms;
        voiced_blocks > 0 && quiet >= threshold
    }
}

/// If the live preview ends with a trailing connector/verb ("change to", "open Chrome and"),
/// grant extra silence patience so we don't chop off the user mid-thought!
pub fn trailing_continuation_ms(preview: &str) -> u128 {
    let cleaned: String = preview
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '\'' { c.to_ascii_lowercase() } else { ' ' })
        .collect();
    let Some(last) = cleaned.split_whitespace().last() else {
        return 0;
    };
    const CONNECTORS: &[&str] = &[
        "to", "and", "in", "on", "at", "for", "of", "the", "a", "an", "my", "your",
        "with", "then", "or", "but", "actually", "please", "open", "go", "play",
        "search", "find", "set", "change", "click", "type", "into", "from", "about",
        "like", "let's", "lets", "can", "could", "would", "just",
    ];
    if CONNECTORS.contains(&last) {
        650
    } else {
        0
    }
}

// A mid-phrase preview can finish during speech. A pause preview can be
// promoted to the final transcript only while no later speech was captured.
pub fn stale_preview(ended: bool, pause: bool, voiced_at_start: u32, voiced_now: u32) -> bool {
    if pause {
        voiced_now != voiced_at_start
    } else {
        ended
    }
}

/// An interim result captured during a word is not the completed clause,
/// even when their counts of voiced blocks are identical.
#[derive(Default)]
pub struct Schedule {
    last_blocks: u32,
    last_ms: u128,
    at_pause: bool,
}
impl Schedule {
    pub fn due(&self, blocks: u32, ms: u128, quiet: u128) -> bool {
        if blocks < 3 {
            return false;
        }
        if quiet >= 160 {
            return !self.at_pause || self.last_blocks != blocks;
        }
        blocks >= 12 && self.last_blocks != blocks && ms.saturating_sub(self.last_ms) >= 1150
    }
    pub fn sent(&mut self, blocks: u32, ms: u128, at_pause: bool) {
        self.last_blocks = blocks;
        self.last_ms = ms;
        self.at_pause = at_pause;
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn short_phrases_allow_a_pause() {
        assert!(!Pace::Balanced.endpoint(3, 580));
        assert!(Pace::Balanced.endpoint(4, 800));
        assert!(!Pace::Balanced.endpoint(0, 9999));
    }
    #[test]
    fn long_phrases_finish_earlier() {
        assert!(!Pace::Balanced.endpoint(8, 500));
        assert!(Pace::Balanced.endpoint(8, 560));
    }
    #[test]
    fn preview_before_endpoint_and_dedup() {
        let mut sched = Schedule::default();
        assert!(sched.due(4, 540, 160));
        assert!(!Pace::Balanced.endpoint(4, 160));
        assert!(sched.due(18, 1600, 0));
        sched.sent(18, 1600, true);
        assert!(!sched.due(18, 2900, 220));
    }
    #[test]
    fn final_pause_overtakes_an_interim_decode() {
        let mut sched = Schedule::default();
        sched.sent(15, 1200, false);
        assert!(!sched.due(15, 1280, 80));
        assert!(sched.due(15, 1360, 160));
        sched.sent(15, 1360, true);
        assert!(!sched.due(15, 1440, 240));
        assert!(sched.due(16, 1680, 160));
    }
}

// Require three consecutive voiced 80 ms chunks. Do not cancel a reply for a key tap.
#[derive(Default)]
pub struct Onset {
    run: usize,
    emitted: bool,
}
impl Onset {
    pub fn observe(&mut self, voiced: bool) -> bool {
        if self.emitted {
            return false;
        }
        self.run = if voiced { self.run + 1 } else { 0 };
        if self.run >= 3 {
            self.emitted = true;
            return true;
        }
        false
    }
}
#[cfg(test)]
mod onset_tests {
    use super::*;
    #[test]
    fn onset_is_once_per_capture() {
        let mut o = Onset::default();
        for v in [true, false, true, true, false, true, true] {
            assert!(!o.observe(v))
        }
        assert!(o.observe(true));
        for v in [true, false, true, true, true] {
            assert!(!o.observe(v))
        }
    }
}

#[cfg(test)]
mod pace_checks {
    use super::*;
    #[test]
    fn quick_and_patient_are_opt_in() {
        assert!(!Pace::from_name(None).endpoint(13, 400));
        assert!(Pace::from_name(Some("quick")).endpoint(13, 400));
        assert!(!Pace::Patient.endpoint(5, 1150));
        assert!(Pace::Patient.endpoint(12, 960));
        assert_eq!(Pace::from_name(Some("unknown")), Pace::Balanced);
        assert!(!Pace::Quick.endpoint(0, 9999));
    }
    #[test]
    fn stop_only_listening_uses_shorter_silence() {
        assert!(Pace::Stop.endpoint(4, 480));
        assert!(!Pace::Balanced.endpoint(4, 480));
    }
    #[test]
    fn resuming_speech_invalidates_the_pause_immediately() {
        assert!(stale_preview(false, true, 12, 13));
        assert!(stale_preview(true, true, 12, 13));
        assert!(!stale_preview(true, true, 12, 12));
        assert!(stale_preview(true, false, 12, 12));
        assert!(!stale_preview(false, false, 12, 30));
    }
    #[test]
    fn live_pace_allows_natural_breath_and_extends_incomplete_clause() {
        assert!(!Pace::Live.endpoint(8, 280));
        assert!(!Pace::Live.endpoint(8, 650));
        assert!(Pace::Live.endpoint(8, 820));
        let bonus = trailing_continuation_ms("Let's go actually change to");
        assert_eq!(bonus, 650);
        assert!(!Pace::Live.endpoint_with_bonus(8, 900, bonus));
        assert!(Pace::Live.endpoint_with_bonus(8, 1480, bonus));
        assert_eq!(trailing_continuation_ms("Open Chrome and play Run 3"), 0);
    }
}

// Estimate the floor from quieter frames before speech. An isolated key tap
// must neither start a silence timer nor raise the floor over the next word.
#[derive(Default)]
pub struct Detector {
    baseline: Option<f64>,
    consecutive: u32,
    confirmed: bool,
    onset: Onset,
}
pub struct Frame {
    pub voiced: bool,
    pub started: bool,
    pub interrupt: bool,
}
impl Detector {
    pub fn observe(&mut self, rms: f64) -> Frame {
        let floor = self.baseline.unwrap_or_else(|| rms.clamp(70., 420.));
        let voiced = rms >= (floor * 2.25).max(240.);
        if self.baseline.is_none() && voiced {
            // Speech already present at mic open. Do not use it as the baseline.
            self.baseline = Some(160.);
        }
        if !self.confirmed && !voiced {
            // Fall quickly as a noisy start clears. Rise slowly with drifting room noise.
            self.baseline = Some(
                if rms < floor {
                    rms
                } else {
                    floor * 0.92 + rms * 0.08
                }
                .clamp(70., 420.),
            );
        }
        self.consecutive = if voiced { self.consecutive + 1 } else { 0 };
        let started = !self.confirmed && self.consecutive >= 2;
        self.confirmed |= started;
        Frame {
            voiced,
            started,
            interrupt: self.onset.observe(voiced),
        }
    }
}

#[cfg(test)]
mod detector_checks {
    use super::*;
    #[test]
    fn immediate_loud_first_syllable_does_not_hide_the_tail() {
        let mut det = Detector::default();
        assert!(det.observe(1500.).voiced);
        assert!(det.observe(550.).started);
        assert!(det.observe(490.).interrupt);
        assert!(!det.observe(60.).voiced);
    }
    #[test]
    fn typing_does_not_start_a_false_turn() {
        let mut det = Detector::default();
        for rms in [25., 80., 70., 1600., 65., 60., 1700., 70., 92., 80.] {
            let frame = det.observe(rms);
            assert!(!frame.started && !frame.interrupt);
        }
    }
    #[test]
    fn soft_speech_after_an_early_tap_still_interrupts() {
        let mut det = Detector::default();
        for rms in [1700., 60., 350.] {
            let frame = det.observe(rms);
            assert!(!frame.started && !frame.interrupt);
        }
        let start = det.observe(360.);
        assert!(start.started && !start.interrupt);
        assert!(det.observe(330.).interrupt);
        assert!(!det.observe(1000.).interrupt);
    }
    #[test]
    fn room_noise_and_speech_are_distinct() {
        let mut det = Detector::default();
        for rms in [300., 325., 315., 330., 375., 355., 370.] {
            assert!(!det.observe(rms).voiced);
        }
        assert!(det.observe(1000.).voiced);
        assert!(det.observe(1200.).started);
        assert!(det.observe(900.).interrupt);
    }
    #[test]
    fn brief_pause_does_not_duplicate_interruption() {
        let mut det = Detector::default();
        let frames = [
            50., 1200., 1150., 60., 1200., 1190., 1450., 1200., 50., 1300., 1660., 1200.,
        ];
        let observations: Vec<_> = frames.into_iter().map(|r| det.observe(r)).collect();
        assert_eq!(observations.iter().filter(|f| f.started).count(), 1);
        assert_eq!(observations.iter().filter(|f| f.interrupt).count(), 1);
    }
}

// Whisper's audio_ctx is measured in encoder positions. The optional
// 512-position context is used only for <= 6 seconds of 16 kHz mono PCM,
// including pre-roll and trailing silence. Never crop a longer utterance.
pub fn short_context(enabled: bool, samples: usize) -> Option<&'static str> {
    if enabled && samples > 0 && samples <= 6 * 16_000 {
        Some("512")
    } else {
        None
    }
}
pub fn compare_order(short_first: bool) -> [bool; 2] {
    [short_first, !short_first]
}

#[cfg(test)]
mod short_context_checks {
    use super::*;
    #[test]
    fn default_does_not_change_recognition() {
        assert_eq!(short_context(false, 16_000), None);
        assert_eq!(short_context(true, 0), None);
    }
    #[test]
    fn compact_window_has_a_fixed_limit() {
        assert_eq!(short_context(true, 1_280 * 4), Some("512"));
        assert_eq!(short_context(true, 96_000), Some("512"));
        assert_eq!(short_context(true, 96_001), None);
        assert_eq!(short_context(true, 320_000), None);
    }
    #[test]
    fn benchmark_alternates_without_skipping_a_mode() {
        assert_eq!(compare_order(false), [false, true]);
        assert_eq!(compare_order(true), [true, false]);
    }
}
