//! Timing at Cordial's Vulkan and EGL presentation boundaries.
//!
//! The last-1024-interval summary cannot say when the CachyOS host's 1.49-second
//! pause occurred, or whether an earlier pause was overwritten. It also lacks
//! the timestamps needed to correlate it with thread scheduling and power
//! telemetry. The optional `frames`
//! devctl stream retains entry and return events on CLOCK_MONOTONIC, with a
//! cursor and explicit loss accounting, so a caller can collect the whole run.
//!
//! These are host API calls, not displayed frames or GPU completion. A return
//! measures the wrapper too, including a screenshot if one was requested.
//! Nothing reads engine memory. Off by default, the stream allocates only when
//! started; its writer never waits for a reader or another presenting thread.

use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::OnceLock;

/// About seventeen seconds at sixty calls per second. Power of two so the
/// index wraps with a mask rather than a division.
const RING: usize = 1024;

static INTERVALS_US: [AtomicU32; RING] = [const { AtomicU32::new(0) }; RING];
static HEAD: AtomicUsize = AtomicUsize::new(0);
/// Nanoseconds, from the same monotonic base as every other reading here.
static LAST_NS: AtomicU64 = AtomicU64::new(0);

fn now_ns() -> u64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // A process-local Instant origin cannot be joined to perf or /proc samples.
    // CLOCK_MONOTONIC is shared with the collector on this Linux host.
    // SAFETY: ts is a writable timespec and CLOCK_MONOTONIC takes no other input.
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) } != 0 {
        CLOCK_ERRORS.fetch_add(1, Ordering::Relaxed);
        return 0;
    }
    ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64
}

#[derive(Clone, Copy)]
pub enum Backend {
    Vulkan = 1,
    OpenGl = 2,
}

/// Called on entry, before the host present or any requested image capture.
pub fn record_present(backend: Backend) -> Option<Present> {
    let now = now_ns();
    let last = LAST_NS.swap(now, Ordering::Relaxed);
    if last != 0 && now > last {
        // A suspended session must not wrap into a small interval and hide a stall.
        let us = ((now - last) / 1_000).min(u32::MAX as u64) as u32;
        let slot = HEAD.fetch_add(1, Ordering::Relaxed) & (RING - 1);
        INTERVALS_US[slot].store(us, Ordering::Relaxed);
    }
    let trace = TRACE.get()?;
    let capture_id = trace.enabled.load(Ordering::Acquire);
    if capture_id == 0 || now == 0 {
        return None;
    }
    thread_local! {
        // SAFETY: Linux gettid takes no arguments and returns this thread's id.
        static TID: u64 = unsafe { libc::syscall(libc::SYS_gettid) as u64 };
    }
    let tid = TID.with(|tid| *tid);
    let call_id = trace.record(Event {
        seq: 0,
        call_id: 0,
        capture_id,
        monotonic_ns: now,
        tid,
        backend: backend as u64,
        phase: 0,
        result: 0,
    })?;
    Some(Present {
        trace,
        call_id,
        capture_id,
        tid,
        backend,
    })
}

pub struct Present {
    trace: &'static Trace,
    call_id: u64,
    capture_id: u64,
    tid: u64,
    backend: Backend,
}

/// Separate return events keep a blocked call's entry visible to a live reader.
pub fn record_return(present: Option<Present>, result: i32) {
    let Some(present) = present else { return };
    let now = now_ns();
    if now == 0 {
        return;
    }
    let _ = present.trace.record(Event {
        seq: 0,
        call_id: present.call_id,
        capture_id: present.capture_id,
        monotonic_ns: now,
        tid: present.tid,
        backend: present.backend as u64,
        phase: 1,
        result: result as i64 as u64,
    });
}

const TRACE_CAPACITY: usize = 16_384;
const READ_LIMIT: usize = 4096;
static TRACE: OnceLock<Trace> = OnceLock::new();
static CLOCK_ERRORS: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Event {
    seq: u64,
    call_id: u64,
    capture_id: u64,
    monotonic_ns: u64,
    tid: u64,
    backend: u64,
    phase: u64,
    result: u64,
}

struct Slot([AtomicU64; 8]);

impl Slot {
    fn new() -> Self {
        Self(std::array::from_fn(|_| AtomicU64::new(0)))
    }

    fn write(&self, e: Event) {
        // The zero stamp invalidates the old event before any payload changes.
        // SeqCst across the stamp and payload prevents a reader accepting an
        // old stamp around a new payload when the ring wraps under it.
        self.0[0].store(0, Ordering::SeqCst);
        for (slot, value) in self.0[1..].iter().zip([
            e.call_id,
            e.capture_id,
            e.monotonic_ns,
            e.tid,
            e.backend,
            e.phase,
            e.result,
        ]) {
            slot.store(value, Ordering::SeqCst);
        }
        self.0[0].store(e.seq, Ordering::SeqCst);
    }

    fn read(&self, seq: u64) -> Option<Event> {
        if self.0[0].load(Ordering::SeqCst) != seq {
            return None;
        }
        let e = Event {
            seq,
            call_id: self.0[1].load(Ordering::SeqCst),
            capture_id: self.0[2].load(Ordering::SeqCst),
            monotonic_ns: self.0[3].load(Ordering::SeqCst),
            tid: self.0[4].load(Ordering::SeqCst),
            backend: self.0[5].load(Ordering::SeqCst),
            phase: self.0[6].load(Ordering::SeqCst),
            result: self.0[7].load(Ordering::SeqCst),
        };
        (self.0[0].load(Ordering::SeqCst) == seq).then_some(e)
    }
}

struct Trace {
    slots: Box<[Slot]>,
    head: AtomicU64,
    writer: AtomicBool,
    dropped: AtomicU64,
    enabled: AtomicU64,
    generation: AtomicU64,
}

struct Batch {
    events: Vec<Event>,
    next_cursor: u64,
    latest_cursor: u64,
    lost: u64,
}

impl Trace {
    fn new(capacity: usize) -> Self {
        Self {
            slots: (0..capacity).map(|_| Slot::new()).collect(),
            head: AtomicU64::new(0),
            writer: AtomicBool::new(false),
            dropped: AtomicU64::new(0),
            enabled: AtomicU64::new(0),
            generation: AtomicU64::new(0),
        }
    }

    fn record(&self, mut event: Event) -> Option<u64> {
        // Concurrent presents must not block each other for a diagnostic. A
        // failed claim is counted, never disguised as an uneventful interval.
        if self
            .writer
            .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
            .is_err()
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return None;
        }
        let seq = self.head.load(Ordering::Relaxed) + 1;
        event.seq = seq;
        if event.phase == 0 {
            event.call_id = seq;
        }
        self.slots[(seq as usize - 1) % self.slots.len()].write(event);
        self.head.store(seq, Ordering::Release);
        self.writer.store(false, Ordering::Release);
        Some(seq)
    }

    fn read(&self, cursor: u64, limit: usize) -> Batch {
        let latest_cursor = self.head.load(Ordering::Acquire);
        let first = latest_cursor.saturating_sub(self.slots.len() as u64);
        let mut next_cursor = cursor.max(first);
        let lost = next_cursor.saturating_sub(cursor);
        let mut events = Vec::new();
        while next_cursor < latest_cursor && events.len() < limit {
            let seq = next_cursor + 1;
            let Some(event) = self.slots[(seq as usize - 1) % self.slots.len()].read(seq) else {
                // A producer wrapped over this batch while it was copied.
                // Retry from this cursor; the next read accounts for the loss.
                break;
            };
            events.push(event);
            next_cursor = seq;
        }
        Batch {
            events,
            next_cursor,
            latest_cursor,
            lost,
        }
    }
}

/// `start` establishes a fresh capture id and cursor without reusing sequence
/// numbers. A late return from the preceding capture retains its original id.
pub fn trace_command(action: &str, cursor: Option<u64>, limit: Option<usize>) -> String {
    if !matches!(action, "start" | "stop" | "status" | "read") {
        return "err frames <start|stop|status|read <cursor> [limit]>".into();
    }
    if action == "read"
        && (cursor.is_none()
            || matches!(limit, Some(0))
            || limit.unwrap_or(READ_LIMIT) > READ_LIMIT)
    {
        return format!("err frames read <cursor> [limit: 1..{READ_LIMIT}]");
    }
    let trace = match TRACE.get() {
        Some(trace) => trace,
        None if action == "start" => TRACE.get_or_init(|| Trace::new(TRACE_CAPACITY)),
        None => return "err frame capture has not been started".into(),
    };
    let cursor_at_start = trace.head.load(Ordering::Acquire);
    match action {
        "start" => {
            if trace.enabled.load(Ordering::Acquire) != 0 {
                return "err frame capture is already running; stop it before starting another"
                    .into();
            }
            let generation = trace.generation.fetch_add(1, Ordering::Relaxed) + 1;
            trace.enabled.store(generation, Ordering::Release);
        }
        "stop" => {
            trace.enabled.store(0, Ordering::Release);
        }
        _ => {}
    }
    let mut reply = serde_json::json!({
        "clock": "CLOCK_MONOTONIC", "units": "ns",
        "boundary": "Cordial present wrapper entry/return; not scanout or GPU completion",
        "capacity": TRACE_CAPACITY,
        "enabled": trace.enabled.load(Ordering::Acquire) != 0,
        "capture_id": trace.generation.load(Ordering::Relaxed),
        "cursor": if action == "start" { cursor_at_start } else { trace.head.load(Ordering::Acquire) },
        "now_ns": now_ns(),
        "dropped": trace.dropped.load(Ordering::Relaxed),
        "clock_errors": CLOCK_ERRORS.load(Ordering::Relaxed),
    });
    if action == "read" {
        let cursor = cursor.unwrap();
        if cursor > trace.head.load(Ordering::Acquire) {
            return "err cursor is ahead of this process's frame stream".into();
        }
        let batch = trace.read(cursor, limit.unwrap_or(READ_LIMIT));
        reply["next_cursor"] = batch.next_cursor.into();
        reply["latest_cursor"] = batch.latest_cursor.into();
        reply["lost"] = batch.lost.into();
        reply["events"] = serde_json::Value::Array(batch.events.iter().map(|e| serde_json::json!({
            "seq": e.seq, "call_id": e.call_id, "capture_id": e.capture_id,
            "monotonic_ns": e.monotonic_ns, "tid": e.tid,
            "backend": if e.backend == Backend::Vulkan as u64 { "vulkan" } else { "opengl" },
            "phase": if e.phase == 0 { "entry" } else { "return" },
            "result": if e.phase == 0 { serde_json::Value::Null } else { (e.result as i64).into() },
        })).collect());
    }
    format!("ok {reply}")
}

/// The distribution of the last few seconds of frame intervals.
///
/// `None` until enough frames have gone out to say anything: a percentile over
/// three samples is not a percentile, and reporting one would invite exactly
/// the over-reading of a thin measurement this file exists to prevent.
pub fn summary() -> Option<String> {
    let seen = HEAD.load(Ordering::Relaxed);
    if seen < 32 {
        return None;
    }
    let n = seen.min(RING);
    let mut v: Vec<u32> = (0..n)
        .map(|i| INTERVALS_US[i].load(Ordering::Relaxed))
        .collect();
    v.retain(|&x| x > 0);
    if v.len() < 32 {
        return None;
    }
    v.sort_unstable();
    let at = |q: f64| -> f64 {
        let i = ((v.len() - 1) as f64 * q).round() as usize;
        v[i] as f64 / 1000.0
    };
    let p50 = at(0.50);
    // An inverse API interval, not physical scanout. Keep the tail alongside
    // it: a median alone conceals any stall affecting fewer than half the calls.
    let fps = if p50 > 0.0 { 1000.0 / p50 } else { 0.0 };
    Some(format!(
        "frames n={} p50={:.1}ms p95={:.1}ms p99={:.1}ms max={:.1}ms median_fps={:.0}",
        v.len(),
        p50,
        at(0.95),
        at(0.99),
        v[v.len() - 1] as f64 / 1000.0,
        fps
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn event(value: u64) -> Event {
        Event {
            capture_id: value,
            monotonic_ns: value * 2,
            tid: value * 3,
            backend: Backend::Vulkan as u64,
            ..Event::default()
        }
    }

    #[test]
    fn draining_in_batches_keeps_every_event_once() {
        let trace = Trace::new(8);
        for i in 1..=6 {
            trace.record(event(i)).unwrap();
        }
        let first = trace.read(0, 2);
        assert_eq!((first.next_cursor, first.lost), (2, 0));
        let second = trace.read(first.next_cursor, 8);
        assert_eq!((second.next_cursor, second.lost), (6, 0));
        let sequence: Vec<_> = first
            .events
            .iter()
            .chain(&second.events)
            .map(|e| e.seq)
            .collect();
        assert_eq!(sequence, [1, 2, 3, 4, 5, 6]);
        assert!(trace.read(6, 8).events.is_empty());
    }

    #[test]
    fn overwritten_records_are_reported_instead_of_hidden() {
        let trace = Trace::new(4);
        for i in 1..=9 {
            trace.record(event(i)).unwrap();
        }
        let batch = trace.read(2, 4);
        assert_eq!(
            (batch.next_cursor, batch.latest_cursor, batch.lost),
            (9, 9, 3)
        );
        assert_eq!(
            batch.events.iter().map(|e| e.seq).collect::<Vec<_>>(),
            [6, 7, 8, 9]
        );
    }

    #[test]
    fn entry_is_available_before_return_and_the_pair_survives_a_drain() {
        let trace = Trace::new(4);
        let call_id = trace.record(event(1)).unwrap();
        let entry = trace.read(0, 4);
        assert_eq!(entry.events.len(), 1);
        assert_eq!(
            (entry.events[0].phase, entry.events[0].call_id),
            (0, call_id)
        );
        let mut returned = event(1);
        returned.phase = 1;
        returned.call_id = call_id;
        returned.monotonic_ns += 1_490_000_000;
        returned.result = (-1i64) as u64;
        trace.record(returned).unwrap();
        let finish = trace.read(entry.next_cursor, 4);
        assert_eq!(finish.events.len(), 1);
        assert_eq!(
            (finish.events[0].phase, finish.events[0].call_id),
            (1, call_id)
        );
        assert_eq!(
            finish.events[0].monotonic_ns - entry.events[0].monotonic_ns,
            1_490_000_000
        );
        assert_eq!(finish.events[0].result as i64, -1);
    }

    #[test]
    fn a_contended_writer_counts_loss_without_waiting_or_leaving_a_cursor_hole() {
        let trace = Trace::new(4);
        trace.writer.store(true, Ordering::Relaxed);
        assert_eq!(trace.record(event(1)), None);
        assert_eq!(trace.dropped.load(Ordering::Relaxed), 1);
        assert_eq!(trace.head.load(Ordering::Relaxed), 0);
        trace.writer.store(false, Ordering::Relaxed);
        assert_eq!(trace.record(event(2)), Some(1));
        assert_eq!(trace.read(0, 4).events[0].capture_id, 2);
    }

    #[test]
    fn a_reader_never_accepts_mixed_payloads_while_the_ring_wraps() {
        let trace = std::sync::Arc::new(Trace::new(16));
        let finished = std::sync::Arc::new(AtomicBool::new(false));
        let producer = {
            let trace = trace.clone();
            let finished = finished.clone();
            std::thread::spawn(move || {
                for i in 1..=10_000 {
                    trace.record(event(i)).unwrap();
                }
                finished.store(true, Ordering::Release);
            })
        };
        let mut cursor = 0;
        let mut accounted = 0;
        while !finished.load(Ordering::Acquire) || cursor < trace.head.load(Ordering::Acquire) {
            let batch = trace.read(cursor, 7);
            for e in &batch.events {
                assert_eq!(e.call_id, e.seq);
                assert_eq!(e.monotonic_ns, e.capture_id * 2);
                assert_eq!(e.tid, e.capture_id * 3);
            }
            accounted += batch.lost + batch.events.len() as u64;
            cursor = batch.next_cursor;
        }
        producer.join().unwrap();
        assert_eq!(accounted, 10_000);
    }
}
