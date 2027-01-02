use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct SiftPaths {
    pub data_dir: PathBuf,
    pub config_dir: PathBuf,
    pub state_dir: PathBuf,
    pub db_path: PathBuf,
}

impl SiftPaths {
    pub fn resolve(db_override: Option<&Path>) -> Self {
        let home = dirs::home_dir().unwrap_or_else(|| PathBuf::from("."));

        let resolve_dir = |sift_env: &str, xdg_env: &str, posix_rel: &str, win_env: &str| -> PathBuf {
            if let Ok(val) = env::var(sift_env) {
                if !val.trim().is_empty() {
                    return PathBuf::from(val);
                }
            }
            if let Ok(val) = env::var(xdg_env) {
                if !val.trim().is_empty() {
                    return PathBuf::from(val).join("sift");
                }
            }
            #[cfg(windows)]
            {
                if let Ok(val) = env::var(win_env) {
                    if !val.trim().is_empty() {
                        return PathBuf::from(val).join("sift");
                    }
                }
            }
            let _ = win_env;
            home.join(posix_rel).join("sift")
        };

        let mut data_dir = resolve_dir("SIFT_DATA_DIR", "XDG_DATA_HOME", ".local/share", "LOCALAPPDATA");
        let config_dir = resolve_dir("SIFT_CONFIG_DIR", "XDG_CONFIG_HOME", ".config", "APPDATA");
        let mut state_dir = resolve_dir("SIFT_STATE_DIR", "XDG_STATE_HOME", ".local/state", "LOCALAPPDATA");
        let default_db_path = data_dir.join("sift.db");

        let db_path = if let Some(p) = db_override {
            let p = p.to_path_buf();
            let same_as_default = p == default_db_path
                || fs::canonicalize(&p)
                    .ok()
                    .zip(fs::canonicalize(&default_db_path).ok())
                    .map(|(a, b)| a == b)
                    .unwrap_or(false);
            if !same_as_default {
                if env::var_os("SIFT_DATA_DIR").is_none() && env::var_os("XDG_DATA_HOME").is_none() {
                    if let Some(parent) = p.parent() {
                        data_dir = parent.to_path_buf();
                    }
                }
                if env::var_os("SIFT_STATE_DIR").is_none() && env::var_os("XDG_STATE_HOME").is_none() {
                    if let Some(parent) = p.parent() {
                        state_dir = parent.to_path_buf();
                    }
                }
            }
            p
        } else if let Ok(val) = env::var("SIFT_DB") {
            if !val.trim().is_empty() {
                PathBuf::from(val)
            } else {
                default_db_path
            }
        } else {
            default_db_path
        };

        Self {
            data_dir,
            config_dir,
            state_dir,
            db_path,
        }
    }

    pub fn worker_pid_path(&self) -> PathBuf {
        self.state_dir.join("worker.pid")
    }

    pub fn sync_state_path(&self) -> PathBuf {
        self.state_dir.join("sync_state.json")
    }

    pub fn watch_ui_state_path(&self) -> PathBuf {
        self.state_dir.join("watch_ui.json")
    }

    pub fn db_wal_path(&self) -> PathBuf {
        let mut s = self.db_path.as_os_str().to_os_string();
        s.push("-wal");
        PathBuf::from(s)
    }

    /// Lightweight metadata fingerprint across sift.db, sift.db-wal, sync_state.json, worker.pid,
    /// and optionally the active workspace's `.git/HEAD` + `packed-refs` + `refs/heads`.
    /// Does not open any SQLite handle, so Windows `sift sync pull` is never blocked.
    pub fn poll_fingerprint(&self) -> String {
        self.poll_fingerprint_for(None)
    }

    pub fn poll_fingerprint_for(&self, workspace_path: Option<&Path>) -> String {
        let mut files = vec![
            self.db_path.clone(),
            self.db_wal_path(),
            self.sync_state_path(),
            self.worker_pid_path(),
        ];
        if let Some(ws) = workspace_path {
            let git_dir = ws.join(".git");
            if git_dir.is_dir() {
                files.push(git_dir.join("HEAD"));
                files.push(git_dir.join("packed-refs"));
                files.push(git_dir.join("refs").join("heads"));
                files.push(git_dir.join("logs").join("HEAD"));
            } else if git_dir.is_file() {
                files.push(git_dir);
            }
        }
        let mut parts = Vec::with_capacity(files.len());
        for path in &files {
            match fs::metadata(path) {
                Ok(meta) => {
                    let mtime = meta
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    parts.push(format!("{}:{}", meta.len(), mtime));
                }
                Err(_) => parts.push("missing".to_string()),
            }
        }
        parts.join("|")
    }
}

#[derive(Debug, Clone, Default)]
#[allow(dead_code)]
pub struct SyncStatusInfo {
    pub generation: Option<i64>,
    pub last_action: Option<String>,
    pub machine_label: Option<String>,
}

pub fn read_sync_state(path: &Path) -> SyncStatusInfo {
    let Ok(raw) = fs::read_to_string(path) else {
        return SyncStatusInfo::default();
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return SyncStatusInfo::default();
    };
    SyncStatusInfo {
        generation: val.get("last_synced_generation").and_then(|v| v.as_i64()),
        last_action: val
            .get("last_action")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string()),
        machine_label: val
            .get("machine_label")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string()),
    }
}

pub fn read_worker_status(pid_path: &Path) -> (Option<u32>, bool) {
    let Ok(raw) = fs::read_to_string(pid_path) else {
        return (None, false);
    };
    let Ok(pid) = raw.trim().parse::<u32>() else {
        return (None, false);
    };
    if pid == 0 {
        return (None, false);
    }
    (Some(pid), is_pid_alive(pid))
}

#[cfg(windows)]
fn is_pid_alive(pid: u32) -> bool {
    // Use OpenProcess + GetExitCodeProcess via raw FFI to kernel32 (zero extra crates).
    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const STILL_ACTIVE: u32 = 259;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn OpenProcess(desired_access: u32, inherit_handle: i32, process_id: u32) -> *mut core::ffi::c_void;
        fn GetExitCodeProcess(process: *mut core::ffi::c_void, exit_code: *mut u32) -> i32;
        fn CloseHandle(object: *mut core::ffi::c_void) -> i32;
    }

    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut exit_code: u32 = 0;
        let ok = GetExitCodeProcess(handle, &mut exit_code);
        CloseHandle(handle);
        ok != 0 && exit_code == STILL_ACTIVE
    }
}

#[cfg(unix)]
fn is_pid_alive(pid: u32) -> bool {
    unsafe extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }
    let res = unsafe { kill(pid as i32, 0) };
    if res == 0 {
        return true;
    }
    let err = std::io::Error::last_os_error();
    // EPERM (1) means the process exists, owned by another user
    err.raw_os_error() == Some(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_db_override_preserves_state_dir() {
        let base = SiftPaths::resolve(None);
        let same = SiftPaths::resolve(Some(&base.db_path));
        assert_eq!(same.db_path, base.db_path);
        assert_eq!(same.data_dir, base.data_dir);
        assert_eq!(same.state_dir, base.state_dir);

        let custom_db = env::temp_dir().join("sift-watch-test-isolated").join("sift.db");
        let custom = SiftPaths::resolve(Some(&custom_db));
        assert_eq!(custom.db_path, custom_db);
        if env::var_os("SIFT_DATA_DIR").is_none() && env::var_os("XDG_DATA_HOME").is_none() {
            assert_eq!(custom.data_dir, custom_db.parent().unwrap());
        }
        if env::var_os("SIFT_STATE_DIR").is_none() && env::var_os("XDG_STATE_HOME").is_none() {
            assert_eq!(custom.state_dir, custom_db.parent().unwrap());
        }
    }
}
