//! Screenshots of a frozen screen: a click takes the whole screen, a drag a region. See README.md

mod frame;
mod geometry;
mod label;
mod memory;
mod overlay;
mod service;

use std::{
    env,
    error::Error,
    fs::{self, File, OpenOptions, TryLockError},
    io::{self, Write},
    path::{Path, PathBuf},
    process::{Command, ExitCode, Stdio},
};

use overlay::Freezer;

const USAGE: &str = "Usage: freezeshot copy         to the clipboard
       freezeshot save FOLDER  as FOLDER/<date>_<time>.png
       freezeshot serve [FOLDER]  waits in the background to do the above at once, and saves only to FOLDER

A click takes the whole screen, a drag a region. While dragging, Space moves the region and Shift keeps it square.
Escape cancels.
";

#[derive(Debug, PartialEq, Eq)]
enum Target {
    Clipboard,
    Folder(PathBuf),
}

fn main() -> ExitCode {
    let mut args = env::args_os().skip(1);
    let first = args.next();
    let target = match (first.as_deref().and_then(|a| a.to_str()), args.next()) {
        (Some("copy"), None) => Target::Clipboard,
        (Some("save"), Some(folder)) => match absolute(folder) {
            Ok(folder) => Target::Folder(folder),
            Err(error) => return finish(Err(error)),
        },
        (Some("serve"), folder) => {
            return finish(
                folder
                    .map(absolute)
                    .transpose()
                    .and_then(|folder| service::serve(folder.as_deref())),
            );
        }
        (Some("-h" | "--help"), None) => {
            let _ = io::stdout().write_all(USAGE.as_bytes());
            return ExitCode::SUCCESS;
        }
        _ => {
            let _ = io::stderr().write_all(USAGE.as_bytes());
            return ExitCode::FAILURE;
        }
    };
    finish(run(&target))
}

fn finish(result: Result<(), Box<dyn Error>>) -> ExitCode {
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            let _ = writeln!(io::stderr(), "freezeshot: {error}");
            ExitCode::FAILURE
        }
    }
}

fn absolute(folder: impl AsRef<Path>) -> Result<PathBuf, Box<dyn Error>> {
    Ok(std::path::absolute(folder)?)
}

fn run(target: &Target) -> Result<(), Box<dyn Error>> {
    if service::ask(target) {
        return Ok(());
    }
    let Some(_lock) = lock()? else {
        return Ok(());
    };
    take(&mut Freezer::new()?, target)
}

fn take(freezer: &mut Freezer, target: &Target) -> Result<(), Box<dyn Error>> {
    let Some(png) = freezer.screenshot()? else {
        return Ok(());
    };
    match target {
        Target::Clipboard => copy(&png),
        Target::Folder(folder) => save(folder, &png),
    }
}

/// A file of this compositor's: a nested one is another screen
fn runtime_file(extension: &str) -> Result<PathBuf, Box<dyn Error>> {
    let folder = env::var_os("XDG_RUNTIME_DIR").ok_or("XDG_RUNTIME_DIR is not set")?;
    let display = env::var("WAYLAND_DISPLAY").unwrap_or_default().replace('/', "_");
    Ok(Path::new(&folder).join(format!("freezeshot-{display}.{extension}")))
}

/// One screenshot at a time, until it is saved. The kernel lets go of the lock when the process ends, however it ends
fn lock() -> Result<Option<File>, Box<dyn Error>> {
    let file = File::create(runtime_file("lock")?)?;
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(TryLockError::WouldBlock) => Ok(None),
        Err(TryLockError::Error(error)) => Err(error.into()),
    }
}

fn copy(png: &[u8]) -> Result<(), Box<dyn Error>> {
    // It stays behind to answer whoever pastes
    let mut child = Command::new("wl-copy")
        .args(["-t", "image/png"])
        .stdin(Stdio::piped())
        .spawn()
        .map_err(|error| format!("wl-copy: {error}"))?;
    child.stdin.take().ok_or("wl-copy has no input")?.write_all(png)?;
    let status = child.wait()?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("wl-copy: {status}").into())
    }
}

fn save(folder: &Path, png: &[u8]) -> Result<(), Box<dyn Error>> {
    fs::create_dir_all(folder)?;
    let time = jiff::ZonedDateTime::now().strftime("%Y-%m-%d_%H-%M-%S").to_string();
    for attempt in 1..100 {
        let name = if attempt == 1 {
            format!("{time}.png")
        } else {
            format!("{time}_{attempt}.png")
        };
        match OpenOptions::new().write(true).create_new(true).open(folder.join(name)) {
            Ok(mut file) => return Ok(file.write_all(png)?),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
    }
    Err("too many screenshots in one second".into())
}
