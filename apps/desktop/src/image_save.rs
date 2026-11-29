//! Save a chat image in a folder selected in the native picker. Paths used for
//! writes and Finder reveals stay in the shell, scoped to the requesting window.

use std::{
    collections::HashMap,
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Mutex,
};

use serde::Serialize;
use tauri::{ipc::InvokeBody, Manager, State, WebviewWindow};
use tauri_plugin_dialog::DialogExt;
use tempfile::NamedTempFile;

const MAX_IMAGE_BYTES: usize = 64 * 1024 * 1024;
const LAST_FOLDER: &str = "image-save-folder.json";

#[derive(Default)]
pub(crate) struct ImageSaveState(Mutex<Destinations>);

#[derive(Default)]
struct Destinations {
    next: u64,
    drafts: HashMap<String, Draft>,
    saved: HashMap<String, Vec<(u64, PathBuf)>>,
}

struct Draft {
    id: u64,
    folder: PathBuf,
    conflict: Option<PathBuf>,
}

#[derive(Serialize)]
pub(crate) struct Folder {
    id: u64,
    path: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SaveError {
    code: &'static str,
    detail: String,
}

impl SaveError {
    fn new(code: &'static str) -> Self {
        Self {
            code,
            detail: String::new(),
        }
    }

    fn io(code: &'static str, error: io::Error) -> Self {
        Self {
            code,
            detail: error.to_string(),
        }
    }
}

impl Destinations {
    fn select(&mut self, window: &str, folder: PathBuf) -> Folder {
        self.next += 1;
        let id = self.next;
        let path = folder.to_string_lossy().into_owned();
        self.drafts.insert(
            window.into(),
            Draft {
                id,
                folder,
                conflict: None,
            },
        );
        Folder { id, path }
    }
}

fn open_folder(path: PathBuf) -> Option<PathBuf> {
    let folder = path.canonicalize().ok()?;
    folder.is_dir().then_some(folder)
}

fn last_folder(pref: &Path) -> Option<PathBuf> {
    let bytes = fs::read(pref).ok()?;
    open_folder(serde_json::from_slice(&bytes).ok()?)
}

fn remember_folder(pref: &Path, folder: &Path) {
    // A preference failure does not turn a successfully written image into a failure.
    let _ = (|| {
        let parent = pref.parent().ok_or(io::ErrorKind::InvalidInput)?;
        let mut tmp = NamedTempFile::new_in(parent)?;
        serde_json::to_writer(&mut tmp, folder)?;
        tmp.persist(pref)?;
        Ok::<(), io::Error>(())
    })();
}

#[tauri::command]
pub(crate) async fn image_save_folder(
    window: WebviewWindow,
    state: State<'_, ImageSaveState>,
    previous: Option<u64>,
    choose: bool,
    title: String,
) -> Result<Option<Folder>, SaveError> {
    let pref = crate::common::ginno_home_path(&window).join(LAST_FOLDER);
    let initial = if let Some(id) = previous {
        let inner = state.0.lock().unwrap();
        let draft = inner
            .drafts
            .get(window.label())
            .filter(|draft| draft.id == id)
            .ok_or_else(|| SaveError::new("directoryUnavailable"))?;
        open_folder(draft.folder.clone())
    } else {
        None
    }
    .or_else(|| last_folder(&pref))
    .or_else(|| window.path().picture_dir().ok().and_then(open_folder))
    .or_else(|| window.path().home_dir().ok().and_then(open_folder));
    let folder = if choose {
        let mut picker = window.dialog().file().set_title(title).set_parent(&window);
        if let Some(initial) = initial {
            picker = picker.set_directory(initial);
        }
        let (send, receive) = tokio::sync::oneshot::channel();
        picker.pick_folder(move |value| {
            let _ = send.send(value);
        });
        let Some(choice) = receive
            .await
            .map_err(|_| SaveError::new("directoryUnavailable"))?
        else {
            return Ok(None);
        };
        choice.into_path().ok().and_then(open_folder)
    } else {
        let Some(initial) = initial else {
            return Ok(None);
        };
        Some(initial)
    }
    .ok_or_else(|| SaveError::new("directoryUnavailable"))?;
    let mut inner = state.0.lock().unwrap();
    if let Some(id) = previous {
        if !inner
            .drafts
            .get(window.label())
            .is_some_and(|draft| draft.id == id)
        {
            return Err(SaveError::new("directoryUnavailable"));
        }
    }
    Ok(Some(inner.select(window.label(), folder)))
}

#[tauri::command]
pub(crate) fn image_save_cancel(window: WebviewWindow, state: State<'_, ImageSaveState>, id: u64) {
    let mut inner = state.0.lock().unwrap();
    if inner
        .drafts
        .get(window.label())
        .is_some_and(|draft| draft.id == id)
    {
        inner.drafts.remove(window.label());
    }
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 220
        && !name.starts_with('.')
        && !name.ends_with([' ', '.'])
        && !name
            .chars()
            .any(|c| c.is_control() || "/\\:<>|?*\"".contains(c))
}

fn format_matches(ext: &str, data: &[u8]) -> bool {
    match ext {
        "png" => data.starts_with(b"\x89PNG\r\n\x1a\n"),
        "jpeg" | "jpg" => data.starts_with(b"\xff\xd8\xff"),
        "gif" => data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a"),
        "webp" => data.starts_with(b"RIFF") && data.get(8..12) == Some(b"WEBP"),
        "ico" => data.starts_with(b"\x00\x00\x01\x00"),
        "bmp" => data.starts_with(b"BM"),
        "tif" | "tiff" => data.starts_with(b"II*\x00") || data.starts_with(b"MM\x00*"),
        "avif" | "heic" | "heif" => {
            data.get(4..8) == Some(b"ftyp")
                && data.get(8..32).is_some_and(|brands| {
                    brands.chunks_exact(4).any(|brand| match ext {
                        "avif" => matches!(brand, b"avif" | b"avis"),
                        _ => matches!(
                            brand,
                            b"heic" | b"heix" | b"hevc" | b"hevx" | b"mif1" | b"msf1"
                        ),
                    })
                })
        }
        "svg" => std::str::from_utf8(data).is_ok_and(|text| {
            let start = text.trim_start_matches('\u{feff}').trim_start();
            (start.starts_with("<svg") || start.starts_with("<?xml") || start.starts_with("<!--"))
                && start.find("<svg").is_some_and(|index| {
                    start.as_bytes().get(index + 4).is_some_and(|byte| {
                        byte.is_ascii_whitespace() || matches!(byte, b'>' | b'/')
                    })
                })
        }),
        _ => false,
    }
}

#[derive(PartialEq, Eq)]
enum SaveMode {
    New,
    Copy,
    Replace,
}

fn write_image(
    draft: &mut Draft,
    stem: &str,
    ext: &str,
    bytes: &[u8],
    mode: SaveMode,
) -> Result<PathBuf, SaveError> {
    if !valid_name(stem) {
        return Err(SaveError::new("invalidName"));
    }
    if bytes.len() > MAX_IMAGE_BYTES {
        return Err(SaveError::new("imageTooLarge"));
    }
    if !format_matches(ext, bytes) {
        return Err(SaveError::new("unsupportedImage"));
    }
    if open_folder(draft.folder.clone()).as_ref() != Some(&draft.folder) {
        return Err(SaveError::new("directoryUnavailable"));
    }
    let target = draft.folder.join(format!("{stem}.{ext}"));
    if mode == SaveMode::Replace && draft.conflict.as_ref() != Some(&target) {
        return Err(SaveError::new("fileExists"));
    }
    let mut temp =
        NamedTempFile::new_in(&draft.folder).map_err(|e| SaveError::io("writeFailed", e))?;
    temp.write_all(bytes)
        .and_then(|_| temp.as_file().sync_all())
        .map_err(|e| SaveError::io("writeFailed", e))?;

    if mode == SaveMode::Replace {
        match fs::symlink_metadata(&target) {
            Ok(metadata) if !metadata.is_file() => return Err(SaveError::new("cannotReplace")),
            Err(error) if error.kind() != io::ErrorKind::NotFound => {
                return Err(SaveError::io("writeFailed", error))
            }
            _ => {}
        }
        temp.persist(&target)
            .map_err(|e| SaveError::io("writeFailed", e.error))?;
        return Ok(target);
    }

    // Atomic no-clobber, including if another writer creates a name between attempts.
    for number in 1..=10_000 {
        let candidate = if number == 1 {
            target.clone()
        } else {
            draft.folder.join(format!("{stem} ({number}).{ext}"))
        };
        match temp.persist_noclobber(&candidate) {
            Ok(_) => return Ok(candidate),
            Err(error) if error.error.kind() == io::ErrorKind::AlreadyExists => {
                if mode == SaveMode::New {
                    draft.conflict = Some(target);
                    return Err(SaveError::new("fileExists"));
                }
                temp = error.file;
            }
            Err(error) => return Err(SaveError::io("writeFailed", error.error)),
        }
    }
    Err(SaveError::new("tooManyCopies"))
}

#[derive(Serialize)]
pub(crate) struct SavedImage {
    name: String,
    folder: String,
}

#[tauri::command]
pub(crate) async fn image_save_write(
    window: WebviewWindow,
    state: State<'_, ImageSaveState>,
    request: tauri::ipc::Request<'_>,
) -> Result<SavedImage, SaveError> {
    let header = |key: &str| {
        request
            .headers()
            .get(key)
            .and_then(|value| value.to_str().ok())
            .unwrap_or("")
    };
    let id: u64 = header("x-ginno-save-id")
        .parse()
        .map_err(|_| SaveError::new("directoryUnavailable"))?;
    let ext = header("x-ginno-image-ext");
    let stem = percent_encoding::percent_decode_str(header("x-ginno-image-name"))
        .decode_utf8()
        .map_err(|_| SaveError::new("invalidName"))?;
    let mode = match header("x-ginno-save-mode") {
        "new" => SaveMode::New,
        "copy" => SaveMode::Copy,
        "replace" => SaveMode::Replace,
        _ => return Err(SaveError::new("writeFailed")),
    };
    let InvokeBody::Raw(bytes) = request.body() else {
        return Err(SaveError::new("unsupportedImage"));
    };
    let pref = crate::common::ginno_home_path(&window).join(LAST_FOLDER);
    let label = window.label();
    let mut inner = state.0.lock().unwrap();
    let draft = inner
        .drafts
        .get_mut(label)
        .filter(|draft| draft.id == id)
        .ok_or_else(|| SaveError::new("directoryUnavailable"))?;
    let path = write_image(draft, &stem, ext, bytes, mode)?;
    remember_folder(&pref, &draft.folder);
    let name = path
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned();
    let folder = draft.folder.to_string_lossy().into_owned();
    inner.drafts.remove(label);
    let saved = inner.saved.entry(label.into()).or_default();
    saved.push((id, path));
    if saved.len() > 8 {
        saved.remove(0);
    }
    Ok(SavedImage { name, folder })
}

#[tauri::command]
pub(crate) fn image_save_reveal(
    window: WebviewWindow,
    state: State<'_, ImageSaveState>,
    id: u64,
) -> Result<(), SaveError> {
    let path = state
        .0
        .lock()
        .unwrap()
        .saved
        .get(window.label())
        .and_then(|saved| saved.iter().find(|(saved_id, _)| *saved_id == id))
        .map(|(_, path)| path.clone())
        .ok_or_else(|| SaveError::new("revealFailed"))?;
    if !path.is_file() {
        return Err(SaveError::new("revealFailed"));
    }
    tauri_plugin_opener::reveal_item_in_dir(&path).map_err(|e| SaveError {
        code: "revealFailed",
        detail: e.to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const OLD: &[u8] = b"\x89PNG\r\n\x1a\nold";
    const NEW: &[u8] = b"\x89PNG\r\n\x1a\nnew";

    #[test]
    fn writes_original_bytes_and_resolves_conflict_explicitly() {
        let temp = tempfile::tempdir().unwrap();
        let mut draft = Draft {
            id: 1,
            folder: temp.path().canonicalize().unwrap(),
            conflict: None,
        };
        let old = write_image(&mut draft, "蓝色杯子", "png", OLD, SaveMode::New).unwrap();
        assert_eq!(
            write_image(&mut draft, "蓝色杯子", "png", NEW, SaveMode::Replace)
                .unwrap_err()
                .code,
            "fileExists"
        );
        assert_eq!(
            write_image(&mut draft, "蓝色杯子", "png", NEW, SaveMode::New)
                .unwrap_err()
                .code,
            "fileExists"
        );
        let copy = write_image(&mut draft, "蓝色杯子", "png", NEW, SaveMode::Copy).unwrap();
        assert_eq!(copy.file_name().unwrap(), "蓝色杯子 (2).png");
        assert_eq!(fs::read(&copy).unwrap(), NEW);
        assert_eq!(fs::read(&old).unwrap(), OLD);
        assert_eq!(
            write_image(&mut draft, "蓝色杯子", "png", NEW, SaveMode::Replace).unwrap(),
            old
        );
        assert_eq!(fs::read(&old).unwrap(), NEW);
        assert_eq!(fs::read_dir(&draft.folder).unwrap().count(), 2);
    }

    #[test]
    fn paths_and_formats_are_checked_and_native_preference_is_round_tripped() {
        let temp = tempfile::tempdir().unwrap();
        let folder = temp.path().canonicalize().unwrap();
        let mut draft = Draft {
            id: 2,
            folder: folder.clone(),
            conflict: None,
        };
        assert_eq!(
            write_image(&mut draft, "../outside", "png", NEW, SaveMode::New)
                .unwrap_err()
                .code,
            "invalidName"
        );
        assert_eq!(
            write_image(&mut draft, "name", "jpg", NEW, SaveMode::New)
                .unwrap_err()
                .code,
            "unsupportedImage"
        );
        assert_eq!(fs::read_dir(&folder).unwrap().count(), 0);
        let pref = folder.join(LAST_FOLDER);
        remember_folder(&pref, &folder);
        assert_eq!(last_folder(&pref), Some(folder));
    }
}
