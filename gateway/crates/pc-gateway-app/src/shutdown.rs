// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Process shutdown deadlines and an independent last-resort exit watchdog.

use pc_gateway_core::ModelAdmission;
use std::{
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};

const DRAIN: Duration = Duration::from_secs(25);
const EXIT: Duration = Duration::from_secs(30);
// Windows terminates the process shortly after a console-close handler returns
// (~5s control-event timeout). Keep the handler alive within a conservative 4s
// budget and shorten the drain deadline so in-flight work flushes before return.
#[cfg(windows)]
const CONSOLE_CLOSE_DRAIN: Duration = Duration::from_millis(3500);
#[cfg(windows)]
const CONSOLE_CLOSE_EXIT: Duration = Duration::from_secs(4);
#[cfg(windows)]
const CONSOLE_CLOSE_WAIT: Duration = Duration::from_secs(4);
// Bound observation of earlier signal timestamps without millisecond wakeups.
const SIGNAL_POLL: Duration = Duration::from_millis(50);

pub(crate) fn valid_stop_pid(pid: u32) -> bool {
    // On Unix a negative pid denotes a process group. Never let the u32-to-i32
    // conversion turn an invalid CLI value into a signal directed at a group.
    pid > 0 && pid <= i32::MAX as u32
}

/// Request graceful shutdown of a running Gateway. `stop <pid>` uses SIGTERM
/// on Unix and a per-process local event on Windows.
pub(crate) fn request_stop(pid: u32) -> std::io::Result<()> {
    if !valid_stop_pid(pid) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "invalid Gateway process id",
        ));
    }
    #[cfg(unix)]
    {
        // SAFETY: kill is called with a positive process id and SIGTERM; no memory access.
        let result = unsafe { libc::kill(pid as i32, libc::SIGTERM) };
        if result == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::Threading::{OpenEventW, SetEvent, EVENT_MODIFY_STATE};
        let name = stop_event_name(pid);
        // SAFETY: name is a NUL-terminated UTF-16 string and the handle is closed
        // after SetEvent. No inherited handle or foreign pointer is used.
        unsafe {
            let handle = OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr());
            if handle.is_null() {
                return Err(std::io::Error::last_os_error());
            }
            let result = SetEvent(handle);
            let error = std::io::Error::last_os_error();
            CloseHandle(handle);
            if result == 0 {
                Err(error)
            } else {
                Ok(())
            }
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = pid;
        Err(std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "stop is unsupported on this platform",
        ))
    }
}

#[cfg(windows)]
fn stop_event_name(pid: u32) -> Vec<u16> {
    format!(r"Local\PowerContextGatewayStop-{pid}")
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect()
}

#[cfg(windows)]
static CONSOLE_SHUTDOWN: std::sync::OnceLock<Shutdown> = std::sync::OnceLock::new();

#[cfg(windows)]
unsafe extern "system" fn console_handler(control: u32) -> i32 {
    use windows_sys::Win32::System::Console::{
        CTRL_BREAK_EVENT, CTRL_CLOSE_EVENT, CTRL_C_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT,
    };
    match control {
        CTRL_C_EVENT | CTRL_BREAK_EVENT => {
            if let Some(shutdown) = CONSOLE_SHUTDOWN.get() {
                shutdown.record_signal();
            }
            1
        }
        CTRL_CLOSE_EVENT | CTRL_LOGOFF_EVENT | CTRL_SHUTDOWN_EVENT => {
            if let Some(shutdown) = CONSOLE_SHUTDOWN.get() {
                shutdown.record_console_close();
                let _ = shutdown.wait_for_completion(CONSOLE_CLOSE_WAIT);
            }
            1
        }
        _ => 0,
    }
}

#[derive(Clone)]
pub(crate) struct Deadlines {
    pub drain: tokio::time::Instant,
    pub exit: tokio::time::Instant,
    source: Option<Shutdown>,
}

impl Deadlines {
    #[cfg(test)]
    pub(crate) fn from_signal(started: tokio::time::Instant) -> Self {
        Self {
            drain: started + DRAIN,
            exit: started + EXIT,
            source: None,
        }
    }

    // An older handler can publish after a later one. Never freeze a later
    // snapshot into connection timers or owner joins: they must shorten too.
    pub(crate) fn drain(&self) -> tokio::time::Instant {
        self.source
            .as_ref()
            .and_then(|source| source.started().map(|start| (start, source.drain_budget())))
            .map_or(self.drain, |(start, budget)| {
                tokio::time::Instant::from_std(start) + budget
            })
    }

    pub(crate) fn exit(&self) -> tokio::time::Instant {
        self.source
            .as_ref()
            .and_then(|source| source.started().map(|start| (start, source.exit_budget())))
            .map_or(self.exit, |(start, budget)| {
                tokio::time::Instant::from_std(start) + budget
            })
    }

    async fn expired(&self, exit: bool) {
        loop {
            let deadline = if exit { self.exit() } else { self.drain() };
            let now = tokio::time::Instant::now();
            if now >= deadline {
                return;
            }
            // Polling avoids locks/notification in signal handlers and leaves
            // the independent process watchdog free of runtime-owned locks.
            let wake = if self.source.is_some() {
                deadline.min(now + SIGNAL_POLL)
            } else {
                deadline
            };
            tokio::time::sleep_until(wake).await;
        }
    }

    pub(crate) async fn drain_expired(&self) {
        self.expired(false).await;
    }
    pub(crate) async fn exit_expired(&self) {
        self.expired(true).await;
    }
}

struct Shared {
    origin: Instant,
    // Nanoseconds since origin. MAX means no signal. Written inside the signal
    // handler, before any runtime scheduling or potentially blocking operation.
    first_signal: AtomicU64,
    admission: ModelAdmission,
    #[cfg(windows)]
    console_close: std::sync::atomic::AtomicBool,
    #[cfg(windows)]
    completed: (std::sync::Mutex<bool>, std::sync::Condvar),
}

#[derive(Clone)]
pub(crate) struct Shutdown(Arc<Shared>);

impl Shutdown {
    fn unarmed(admission: ModelAdmission) -> Self {
        Self(Arc::new(Shared {
            origin: Instant::now(),
            first_signal: AtomicU64::new(u64::MAX),
            admission,
            #[cfg(windows)]
            console_close: std::sync::atomic::AtomicBool::new(false),
            #[cfg(windows)]
            completed: (std::sync::Mutex::new(false), std::sync::Condvar::new()),
        }))
    }

    fn drain_budget(&self) -> Duration {
        #[cfg(windows)]
        if self.0.console_close.load(Ordering::SeqCst) {
            return CONSOLE_CLOSE_DRAIN;
        }
        DRAIN
    }

    fn exit_budget(&self) -> Duration {
        #[cfg(windows)]
        if self.0.console_close.load(Ordering::SeqCst) {
            return CONSOLE_CLOSE_EXIT;
        }
        EXIT
    }

    fn record_signal(&self) {
        // Signal/console handlers only read a monotonic clock and use lock-free
        // atomics. No allocator, locks, logging, or Tokio in this path.
        self.record_signal_at(Instant::now());
    }

    #[cfg(windows)]
    fn record_console_close(&self) {
        self.0.console_close.store(true, Ordering::SeqCst);
        self.record_signal();
    }

    #[cfg(windows)]
    fn wait_for_completion(&self, timeout: Duration) -> bool {
        let (lock, cvar) = &self.0.completed;
        let deadline = Instant::now() + timeout;
        let mut done = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        while !*done {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return false;
            }
            let (guard, result) = cvar
                .wait_timeout(done, remaining)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            done = guard;
            if result.timed_out() {
                break;
            }
        }
        *done
    }

    pub(crate) fn mark_complete(&self) {
        #[cfg(windows)]
        {
            let (lock, cvar) = &self.0.completed;
            let mut done = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            *done = true;
            cvar.notify_all();
        }
        #[cfg(not(windows))]
        {
            let _ = self;
        }
    }

    fn record_signal_at(&self, timestamp: Instant) {
        let elapsed = timestamp
            .duration_since(self.0.origin)
            .as_nanos()
            .min(u128::from(u64::MAX - 1)) as u64;
        self.0.first_signal.fetch_min(elapsed, Ordering::SeqCst);
        self.0.admission.close();
    }

    fn started(&self) -> Option<Instant> {
        let nanos = self.0.first_signal.load(Ordering::SeqCst);
        (nanos != u64::MAX).then(|| self.0.origin + Duration::from_nanos(nanos))
    }

    pub(crate) fn deadlines(&self) -> Option<Deadlines> {
        self.started().map(|start| {
            let started = tokio::time::Instant::from_std(start);
            Deadlines {
                drain: started + self.drain_budget(),
                exit: started + self.exit_budget(),
                source: Some(self.clone()),
            }
        })
    }

    pub(crate) fn install(admission: ModelAdmission) -> std::io::Result<Self> {
        let shutdown = Self::unarmed(admission);
        #[cfg(unix)]
        for signal in [libc::SIGINT, libc::SIGTERM] {
            let handler = shutdown.clone();
            // SAFETY: record_signal only reads a monotonic clock and uses
            // lock-free atomics. Captured Arcs stay alive until process exit.
            unsafe {
                signal_hook_registry::register(signal, move || handler.record_signal())?;
            }
        }
        #[cfg(windows)]
        let stop_event = {
            use windows_sys::Win32::System::Console::SetConsoleCtrlHandler;
            use windows_sys::Win32::System::Threading::{CreateEventW, GetCurrentProcessId};

            CONSOLE_SHUTDOWN
                .set(shutdown.clone())
                .map_err(|_| std::io::Error::other("console shutdown already installed"))?;
            // SAFETY: console_handler is a fixed callback with no captured state,
            // and the process-lifetime OnceLock keeps its Shutdown value alive.
            if unsafe { SetConsoleCtrlHandler(Some(console_handler), 1) } == 0 {
                return Err(std::io::Error::last_os_error());
            }
            let name = stop_event_name(unsafe { GetCurrentProcessId() });
            // SAFETY: the name is NUL-terminated and all pointer arguments are
            // either null or valid for this call. The handle is intentionally
            // retained until process exit so `stop <pid>` can open the event.
            unsafe {
                let handle = CreateEventW(std::ptr::null(), 1, 0, name.as_ptr());
                if handle.is_null() {
                    return Err(std::io::Error::last_os_error());
                }
                // A newly created event starts unsignaled. Never reset it after
                // creation: a concurrent `stop` may have just set the event, and
                // clearing it would silently lose that request. If PID reuse
                // exposes a stale signaled object whose old handles remain open,
                // honor it as a fail-safe stop rather than dropping a real one.
                handle as isize
            }
        };
        let watchdog = shutdown.clone();
        let (ready, started) = std::sync::mpsc::sync_channel(0);
        std::thread::Builder::new()
            .name("gateway-exit-watchdog".into())
            .spawn(move || {
                let _ = ready.send(());
                loop {
                    #[cfg(windows)]
                    {
                        use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
                        use windows_sys::Win32::System::Threading::WaitForSingleObject;
                        // SAFETY: stop_event is the process-lifetime event handle
                        // created before this thread started.
                        if unsafe { WaitForSingleObject(stop_event as *mut _, 0) } == WAIT_OBJECT_0
                        {
                            watchdog.record_signal();
                        }
                    }
                    let delay = match watchdog.started() {
                        Some(start) => {
                            let remaining = (start + watchdog.exit_budget())
                                .saturating_duration_since(Instant::now());
                            if remaining.is_zero() {
                                // No Rust drops, atexit hooks, task joins, runtime shutdown,
                                // or logging may delay this final abnormal exit.
                                #[cfg(unix)]
                                unsafe {
                                    libc::_exit(1);
                                }
                                #[cfg(windows)]
                                unsafe {
                                    use windows_sys::Win32::System::Threading::{
                                        GetCurrentProcess, TerminateProcess,
                                    };
                                    TerminateProcess(GetCurrentProcess(), 1);
                                }
                            }
                            remaining.min(SIGNAL_POLL)
                        }
                        None => SIGNAL_POLL,
                    };
                    std::thread::sleep(delay);
                }
            })?;
        started.recv().map_err(std::io::Error::other)?;
        // Deliberately detached and never disarmed, even after all request
        // owners end: runtime destruction still belongs to the exit budget.
        Ok(shutdown)
    }

    pub(crate) async fn signalled(&self) -> Deadlines {
        loop {
            if let Some(deadlines) = self.deadlines() {
                return deadlines;
            }
            tokio::time::sleep(SIGNAL_POLL).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repeated_signals_keep_the_first_absolute_deadlines() {
        let signal = Shutdown::unarmed(pc_gateway_core::ModelAdmission::default());
        signal.record_signal();
        let first = signal.deadlines().unwrap();
        std::thread::sleep(Duration::from_millis(5));
        signal.record_signal();
        let repeated = signal.deadlines().unwrap();
        assert_eq!(first.drain, repeated.drain);
        assert_eq!(first.exit, repeated.exit);
        assert_eq!(
            first.drain - tokio::time::Instant::from_std(signal.started().unwrap()),
            Duration::from_secs(25)
        );
        assert_eq!(
            first.exit - tokio::time::Instant::from_std(signal.started().unwrap()),
            Duration::from_secs(30)
        );
    }

    #[test]
    fn invalid_stop_pids_are_rejected_before_a_signal_or_event_open() {
        for pid in [0, i32::MAX as u32 + 1, u32::MAX] {
            assert!(!valid_stop_pid(pid));
            assert_eq!(
                request_stop(pid).unwrap_err().kind(),
                std::io::ErrorKind::InvalidInput
            );
        }
        assert!(valid_stop_pid(1));
        assert!(valid_stop_pid(i32::MAX as u32));
    }

    #[tokio::test(start_paused = true)]
    async fn delayed_first_handler_shortens_already_broadcast_deadlines() {
        let signal = Shutdown::unarmed(pc_gateway_core::ModelAdmission::default());
        let first = signal.0.origin;
        // The later handler publishes first, while the first handler was
        // preempted after reading its clock. Connections already received it.
        signal.record_signal_at(first + Duration::from_secs(5));
        let broadcast = signal.deadlines().unwrap();
        let drain = broadcast.clone();
        let exit = broadcast.clone();
        let draining = tokio::spawn(async move {
            drain.drain_expired().await;
            tokio::time::Instant::now()
        });
        let exiting = tokio::spawn(async move {
            exit.exit_expired().await;
            tokio::time::Instant::now()
        });
        tokio::time::advance(Duration::from_secs(20)).await;
        signal.record_signal_at(first);
        assert_eq!(
            broadcast.drain(),
            tokio::time::Instant::from_std(first) + Duration::from_secs(25)
        );
        assert_eq!(
            broadcast.exit(),
            tokio::time::Instant::from_std(first) + Duration::from_secs(30)
        );
        tokio::time::advance(Duration::from_secs(5)).await;
        // The absolute boundaries above are exact; Tokio's timer wheel rounds
        // wakes to milliseconds, including with deterministic paused time.
        let drained = draining.await.unwrap();
        let drain_limit = tokio::time::Instant::from_std(first) + Duration::from_secs(25);
        assert!((drain_limit..drain_limit + Duration::from_millis(1)).contains(&drained));
        assert!(!exiting.is_finished());
        tokio::time::advance(Duration::from_secs(5)).await;
        let exited = exiting.await.unwrap();
        let exit_limit = tokio::time::Instant::from_std(first) + Duration::from_secs(30);
        assert!((exit_limit..exit_limit + Duration::from_millis(1)).contains(&exited));
    }

    // Fault injection exists only in the test binary. Both children install the
    // product watchdog and drive the product listener, without a test timeout
    // being able to supply the successful exit evidence.
    #[test]
    fn stalled_process_child() {
        use std::io::Write;
        let Ok(kind) = std::env::var("PC_TEST_SHUTDOWN_CHILD") else {
            return;
        };
        let shutdown = Shutdown::install(pc_gateway_core::ModelAdmission::default()).unwrap();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        println!("LISTEN {}", listener.local_addr().unwrap());
        std::io::stdout().flush().unwrap();
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async move {
            let app = axum::Router::new().route(
                "/freeze",
                axum::routing::post(move || {
                    let kind = kind.clone();
                    async move {
                        let stall = || {
                            println!("STALLED");
                            std::io::stdout().flush().unwrap();
                            loop {
                                std::thread::park();
                            }
                        };
                        if kind == "request_runtime" {
                            stall();
                        }
                        tokio::task::spawn_blocking(stall);
                        "ok"
                    }
                }),
            );
            crate::connection::serve(
                tokio::net::TcpListener::from_std(listener).unwrap(),
                app,
                shutdown.signalled(),
            )
            .await
            .unwrap();
            println!("OWNERS_JOINED");
            std::io::stdout().flush().unwrap();
        });
        drop(runtime); // Running spawn_blocking work makes this wait forever.
        panic!("fault child incorrectly completed a normal runtime shutdown");
    }

    fn assert_default_process_exit(kind: &str) {
        use std::io::{BufRead, Write};
        use std::process::{Command, Stdio};
        struct Child(std::process::Child);
        impl Drop for Child {
            fn drop(&mut self) {
                let _ = self.0.kill();
                let _ = self.0.wait();
            }
        }
        // With one test thread (one available CPU or RUST_TEST_THREADS=1),
        // libtest prints `test <name> ... ` without a newline before the test
        // body runs, so the first marker shares that line. Pin it so every
        // host produces the same output.
        let mut child = Child(
            Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "shutdown::tests::stalled_process_child",
                    "--nocapture",
                    "--test-threads=1",
                ])
                .env("PC_TEST_SHUTDOWN_CHILD", kind)
                .stdout(Stdio::piped())
                .stderr(Stdio::inherit())
                .spawn()
                .unwrap(),
        );
        let stdout = child.0.stdout.take().unwrap();
        let (lines, output) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for line in std::io::BufReader::new(stdout).lines() {
                if lines.send(line.unwrap()).is_err() {
                    break;
                }
            }
        });
        let address = loop {
            let line = output.recv_timeout(Duration::from_secs(5)).unwrap();
            if let Some((_, address)) = line.split_once("LISTEN ") {
                break address.to_owned();
            }
        };
        let mut client = std::net::TcpStream::connect(address).unwrap();
        client.write_all(b"POST /freeze HTTP/1.1\r\nHost: local\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
        loop {
            if output.recv_timeout(Duration::from_secs(5)).unwrap() == "STALLED" {
                break;
            }
        }
        // Measurement starts BEFORE the first stop request and ends at actual exit.
        let started = Instant::now();
        request_stop(child.0.id()).unwrap();
        if kind == "runtime_shutdown" {
            loop {
                if output.recv_timeout(Duration::from_secs(3)).unwrap() == "OWNERS_JOINED" {
                    break;
                }
            }
        }
        std::thread::sleep(Duration::from_secs(1));
        request_stop(child.0.id()).unwrap();
        let status = loop {
            if let Some(status) = child.0.try_wait().unwrap() {
                break status;
            }
            assert!(
                started.elapsed() < Duration::from_secs(32),
                "product watchdog did not exit; fixture kill is cleanup only"
            );
            std::thread::sleep(Duration::from_millis(5));
        };
        let elapsed = started.elapsed();
        assert_eq!(status.code(), Some(1), "must report abnormal termination");
        assert!(
            elapsed >= Duration::from_millis(29_990),
            "watchdog fired before the default exit deadline"
        );
        assert!(
            elapsed <= Duration::from_secs(32),
            "30s default plus 2s scheduling/measurement tolerance"
        );
        eprintln!(
            "platform={} kind={kind} budget=25/30s elapsed={elapsed:?} exit={status}",
            std::env::consts::OS
        );
    }

    #[test]
    fn default_watchdog_exits_when_request_runtime_cannot_yield() {
        assert_default_process_exit("request_runtime");
    }

    #[cfg(windows)]
    #[test]
    fn console_close_shortens_budgets_and_waits_for_completion() {
        let signal = Shutdown::unarmed(pc_gateway_core::ModelAdmission::default());
        signal.record_console_close();
        let deadlines = signal.deadlines().unwrap();
        let started = tokio::time::Instant::from_std(signal.started().unwrap());
        assert_eq!(deadlines.drain() - started, CONSOLE_CLOSE_DRAIN);
        assert_eq!(deadlines.exit() - started, CONSOLE_CLOSE_EXIT);
        assert!(!signal.wait_for_completion(Duration::from_millis(20)));

        let completer = signal.clone();
        let handle = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(25));
            completer.mark_complete();
        });
        assert!(signal.wait_for_completion(Duration::from_secs(1)));
        handle.join().unwrap();
    }

    #[test]
    fn default_watchdog_remains_armed_through_runtime_shutdown() {
        assert_default_process_exit("runtime_shutdown");
    }
}
