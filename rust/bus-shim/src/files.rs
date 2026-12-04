use std::{
    env, fs,
    io::{self, Read, Write},
    path::{Component, Path, PathBuf},
};

use rustix::fs::{Mode, OFlags, open, openat};
use sha2::{Digest, Sha256};

pub fn expand_home(path: &str) -> PathBuf {
    if let Some(rest) = path
        .strip_prefix("~/")
        .or_else(|| (path == "~").then_some(""))
        && let Some(home) = env::var_os("HOME")
    {
        return PathBuf::from(home).join(rest);
    }
    path.into()
}

pub fn resolve_missing(path: &Path) -> io::Result<PathBuf> {
    match fs::canonicalize(path) {
        Ok(p) => Ok(p),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            let parent = path.parent().ok_or(e)?;
            let mut resolved = resolve_missing(if parent.as_os_str().is_empty() {
                Path::new(".")
            } else {
                parent
            })?;
            if let Some(name) = path.file_name() {
                resolved.push(name);
            }
            Ok(resolved)
        }
        Err(e) => Err(e),
    }
}

pub fn locate(roots: &[PathBuf], input: &str, new: bool) -> Result<PathBuf, String> {
    let path = env::current_dir()
        .map_err(|_| "cannot resolve current directory")?
        .join(expand_home(input));
    let resolved = if new {
        let parent = path
            .parent()
            .ok_or("path_outside_roots: path must be beneath BUS_FILE_ROOTS")?;
        let name = path
            .file_name()
            .ok_or("path_outside_roots: path must be beneath BUS_FILE_ROOTS")?;
        resolve_missing(parent).map(|p| p.join(name))
    } else {
        resolve_missing(&path)
    }
    .map_err(|_| format!("cannot_read: {}", path.display()))?;
    if roots.iter().any(|r| resolved.starts_with(r)) {
        Ok(resolved)
    } else {
        Err(outside(roots, &expand_home(input)))
    }
}

pub fn outside(roots: &[PathBuf], path: &Path) -> String {
    let roots = roots
        .iter()
        .map(|root| root.display().to_string())
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        "path_outside_roots: {} is outside the allowed directories ({roots}), or a directory on the way is a symlink out of them. Use a path inside them, or ask the user to extend BUS_FILE_ROOTS",
        path.display()
    )
}

pub fn changed_symlink(error: &io::Error) -> bool {
    matches!(error.raw_os_error(), Some(code) if code == rustix::io::Errno::LOOP.raw_os_error() || code == rustix::io::Errno::NOTDIR.raw_os_error())
}

fn open_beneath(path: &Path, flags: OFlags) -> io::Result<fs::File> {
    // Resolve from / without following symlinks, including ancestors of the approved root.
    let dir_flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let mut parts = path.components();
    if parts.next() != Some(Component::RootDir) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let mut parts = parts.peekable();
    let mut dir = open("/", dir_flags, Mode::empty())?;
    while let Some(Component::Normal(part)) = parts.next() {
        if parts.peek().is_none() {
            let fd = openat(
                dir,
                part,
                flags | OFlags::NOFOLLOW | OFlags::CLOEXEC,
                Mode::from_raw_mode(0o666),
            )?;
            return Ok(fd.into());
        }
        dir = openat(dir, part, dir_flags, Mode::empty())?;
    }
    Err(io::ErrorKind::InvalidInput.into())
}

pub fn read(path: &Path) -> io::Result<Vec<u8>> {
    let mut file = open_beneath(path, OFlags::RDONLY | OFlags::NONBLOCK)?;
    if !file.metadata()?.is_file() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let mut data = Vec::new();
    file.read_to_end(&mut data)?;
    Ok(data)
}

pub fn create(path: &Path, data: &[u8]) -> io::Result<()> {
    open_beneath(path, OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL)?.write_all(data)
}

pub fn sha256(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

pub fn is_text(mime: &str) -> bool {
    let mime = mime.split(';').next().unwrap_or("").trim().to_lowercase();
    mime.starts_with("text/")
        || matches!(
            mime.as_str(),
            "application/json"
                | "application/xml"
                | "application/javascript"
                | "application/yaml"
                | "application/x-yaml"
                | "application/x-sh"
                | "application/toml"
        )
        || mime.ends_with("+json")
        || mime.ends_with("+xml")
}

pub fn decode_window(window: &[u8], max_chars: usize, at_end: bool) -> (String, usize) {
    let skipped = window
        .iter()
        .take(3)
        .take_while(|&&b| b & 0xc0 == 0x80)
        .count();
    let mut consumed = skipped;
    let mut remaining = max_chars;
    while consumed < window.len() && remaining > 0 {
        let rest = &window[consumed..];
        let parsed = std::str::from_utf8(rest);
        let valid = match parsed {
            Ok(s) => s,
            Err(e) => std::str::from_utf8(&rest[..e.valid_up_to()]).unwrap_or_default(),
        };
        for c in valid.chars().take(remaining) {
            consumed += c.len_utf8();
            remaining -= 1;
        }
        // Python's surrogateescape counts each invalid byte before replacing them for display.
        if let Err(e) = parsed {
            let invalid = e
                .error_len()
                .or_else(|| at_end.then(|| rest.len() - e.valid_up_to()));
            let Some(width) = invalid else {
                break;
            };
            let take = width.min(remaining);
            consumed += take;
            remaining -= take;
        } else {
            break;
        }
    }
    (
        String::from_utf8_lossy(&window[skipped..consumed]).into_owned(),
        consumed,
    )
}

#[cfg(test)]
mod tests {
    use super::decode_window;

    #[test]
    fn decode_preserves_byte_offsets_across_utf8_boundaries() {
        assert_eq!(decode_window("🎉á€".as_bytes(), 2, true), ("🎉á".into(), 6));
        assert_eq!(
            decode_window(&[0x9f, 0x8e, 0x89, b'a'], 1, true),
            ("a".into(), 4)
        );
        assert_eq!(
            decode_window(&[b'a', 0xe2, 0x82], 8, false),
            ("a".into(), 1)
        );
        assert_eq!(
            decode_window(&[b'a', 0xe2, 0x82], 8, true),
            ("a�".into(), 3)
        );
        assert_eq!(
            decode_window(&[b'a', 0xe2, 0x82, b'x'], 2, true),
            ("a�".into(), 2)
        );
    }
}
