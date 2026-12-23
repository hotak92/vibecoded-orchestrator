// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! "Add several projects": find the project folders under a parent folder.
//!
//! READ-ONLY. The scan registers nothing and writes nothing; the dialog
//! (`BulkImportProjectsModal.svelte`) shows the result and adds each chosen
//! folder through the same queue and `create_project_v2` as "+ Add Project".
//! It runs in Rust because the frontend has no file-system access.
//!
//! What counts as what is decided by the detectors "+ Add Project" uses, so
//! the two surfaces agree: `inspect_orchestrator_at` names a VCO clone,
//! `detect_third_party_project_signals` finds existing project content.
//!
//! The walk is breadth-first and bounded: [`MAX_DEPTH`] levels, at most
//! [`MAX_FOLDERS`] folders read and [`MAX_PROJECTS`] projects returned. It
//! never follows a symbolic link (or a Windows junction) and never looks
//! inside a folder it already recognised as a project.

use std::collections::{HashSet, VecDeque};
use std::ffi::OsString;
use std::path::{Path, PathBuf};

use serde::Serialize;
use tauri::command;

use crate::commands::blocking::run_with_db_on_blocking_pool;
use crate::commands::installer::{detect_third_party_project_signals, inspect_orchestrator_at};
use crate::commands::projects_v2::sanitize_kg_collection;

/// Levels below the chosen folder that are searched (1 = its own children).
const MAX_DEPTH: usize = 3;
/// Folders read before the scan stops and reports `truncated`.
const MAX_FOLDERS: usize = 5_000;
/// Projects returned before the scan stops and reports `truncated`.
const MAX_PROJECTS: usize = 200;

/// Folder of git worktrees VCO makes for lane reservations:
/// `<repo>.vco-lanes/`. Must match `vco_lib/lane_reservation.py::LANES_SUFFIX`
/// (pinned by a test below).
const LANES_SUFFIX: &str = ".vco-lanes";

/// Files that mark a folder as a project even without git or `.claude/`.
const PROJECT_FILES: &[&str] = &[
    "package.json",
    "pyproject.toml",
    "setup.py",
    "requirements.txt",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "CMakeLists.txt",
    "composer.json",
    "Gemfile",
];
/// The same, by extension (.NET solutions and projects).
const PROJECT_EXTENSIONS: &[&str] = &["sln", "csproj", "fsproj", "vbproj", "vcxproj"];

/// One project folder found by the scan.
#[derive(Debug, Clone, Serialize)]
pub struct ScannedProject {
    pub folder_path: String,
    /// Proposed project name: the folder's own name, made distinct when it
    /// would share a knowledge-graph collection with another project.
    pub name: String,
    /// Why the folder looks like a project, ready to display.
    pub signals: Vec<String>,
    /// The folder holds content the "Existing project detected" question of
    /// "+ Add Project" is about (and no VCO manifest).
    pub existing_content: bool,
    /// A valid VCO manifest is present: the folder was set up before.
    pub previously_set_up: bool,
    /// A linked git worktree of another repository. Offered, never pre-ticked.
    pub linked_worktree: bool,
    /// Why VCO cannot add this folder; `None` = it can.
    pub blocked: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ProjectScan {
    pub root: String,
    /// The chosen folder is itself a project (its subfolders were searched).
    pub root_is_project: bool,
    pub projects: Vec<ScannedProject>,
    /// Folders left out because they are registered already.
    pub already_registered: usize,
    /// Folders left out because they are VCO orchestrator clones.
    pub vco_clones: usize,
    /// Folders that could not be read.
    pub unreadable: Vec<String>,
    /// A limit was reached, so more projects may exist.
    pub truncated: bool,
}

#[derive(Clone, Copy)]
struct Limits {
    depth: usize,
    folders: usize,
    projects: usize,
}

const LIMITS: Limits = Limits {
    depth: MAX_DEPTH,
    folders: MAX_FOLDERS,
    projects: MAX_PROJECTS,
};

/// Find the project folders under `root`. Registers nothing.
#[command]
pub async fn scan_projects_under_root(
    root: String,
    app: tauri::AppHandle,
) -> Result<ProjectScan, String> {
    run_with_db_on_blocking_pool(app, "scan_projects_under_root", move |db| {
        db.ensure_live()?;
        let registered: Vec<(String, String)> = db
            .list_projects()?
            .into_iter()
            .map(|p| (p.name, p.folder_path))
            .collect();
        scan(
            Path::new(&root),
            &registered,
            vct_launcher_core::paths::user_home_dir().as_deref(),
            LIMITS,
        )
    })
    .await?
}

/// One spelling per folder: canonical where it exists, and case-folded on
/// Windows, where `C:\Code` and `c:\code` are the same folder.
fn folder_key(path: &Path) -> String {
    let canonical = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let text = canonical.to_string_lossy();
    if cfg!(windows) {
        text.to_lowercase()
    } else {
        text.into_owned()
    }
}

struct Listing {
    files: Vec<OsString>,
    dirs: Vec<OsString>,
}

/// `read_dir` split into files and real folders. `DirEntry::file_type` does
/// not follow links, so a symlink or junction lands in neither list.
fn list(dir: &Path) -> std::io::Result<Listing> {
    let mut out = Listing {
        files: Vec::new(),
        dirs: Vec::new(),
    };
    for entry in std::fs::read_dir(dir)? {
        let Ok(entry) = entry else { continue };
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        if kind.is_dir() {
            out.dirs.push(entry.file_name());
        } else if kind.is_file() {
            out.files.push(entry.file_name());
        }
    }
    out.dirs.sort();
    out.files.sort();
    Ok(out)
}

impl Listing {
    fn has_file(&self, name: &str) -> bool {
        self.files.iter().any(|f| f == name)
    }
    fn has_dir(&self, name: &str) -> bool {
        self.dirs.iter().any(|d| d == name)
    }
    /// A Python virtual environment, or a bare repository / the inside of a
    /// `.git` folder. Neither is a project nor holds one.
    fn is_internal(&self) -> bool {
        self.has_file("pyvenv.cfg")
            || (self.has_file("HEAD") && self.has_dir("objects") && self.has_dir("refs"))
    }
}

/// Folder names that are never opened.
fn skipped_name(name: &str, parent_is_home: bool) -> bool {
    name.starts_with('.')
        || name.starts_with('$') // $RECYCLE.BIN and friends
        || name.ends_with(LANES_SUFFIX)
        || matches!(
            name,
            "node_modules" | "__pycache__" | "site-packages" | "System Volume Information"
        )
        // Application data: thousands of folders, no projects, and on macOS
        // opening it raises a permission prompt.
        || (parent_is_home && matches!(name, "Library" | "AppData"))
}

/// The `.git` FILE of a linked worktree points into `<repo>/.git/worktrees/`
/// (a submodule's points into `/modules/`).
fn is_linked_worktree(dir: &Path, listing: &Listing) -> bool {
    listing.has_file(".git")
        && std::fs::read_to_string(dir.join(".git"))
            .is_ok_and(|text| text.replace('\\', "/").contains("/worktrees/"))
}

/// Can this account create a file in `dir`? Asks the OS, writes nothing.
#[cfg(unix)]
fn can_write(dir: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(path) = std::ffi::CString::new(dir.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: `path` is a valid NUL-terminated string for the whole call.
    unsafe { libc::access(path.as_ptr(), libc::W_OK | libc::X_OK) == 0 }
}

#[cfg(windows)]
fn can_write(dir: &Path) -> bool {
    use std::os::windows::fs::OpenOptionsExt;
    // Opening the folder for FILE_ADD_FILE is the access check itself;
    // FILE_FLAG_BACKUP_SEMANTICS is what lets a folder be opened at all.
    const FILE_ADD_FILE: u32 = 0x0002;
    const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;
    std::fs::OpenOptions::new()
        .access_mode(FILE_ADD_FILE)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(dir)
        .is_ok()
}

/// `Some` when `dir` is a project folder. The name is filled in later.
fn classify(dir: &Path, listing: &Listing) -> Option<ScannedProject> {
    let folder_path = dir.to_string_lossy().into_owned();
    let detection = detect_third_party_project_signals(folder_path.clone());
    let mut signals = detection.signals;
    let linked_worktree = is_linked_worktree(dir, listing);
    if linked_worktree {
        signals.push(".git (worktree of another repository)".into());
    } else if listing.has_dir(".git") || listing.has_file(".git") {
        signals.push(".git (git repository)".into());
    }
    if let Some(marker) = listing.files.iter().find_map(|f| {
        let name = f.to_str()?;
        let by_extension = Path::new(name)
            .extension()
            .and_then(|e| e.to_str())
            .is_some_and(|e| PROJECT_EXTENSIONS.contains(&e));
        (PROJECT_FILES.contains(&name) || by_extension).then(|| name.to_string())
    }) {
        signals.push(marker);
    }
    if signals.is_empty() && !detection.manifest_present {
        return None;
    }
    let blocked = if dir.to_str().is_none() {
        Some("Its path has characters VCO cannot store.".to_string())
    } else if !can_write(dir) {
        Some("Your account cannot write to this folder.".to_string())
    } else {
        None
    };
    Some(ScannedProject {
        folder_path,
        name: String::new(),
        signals,
        existing_content: detection.has_signals,
        previously_set_up: detection.manifest_present,
        linked_worktree,
        blocked,
    })
}

fn scan(
    root: &Path,
    registered: &[(String, String)],
    home: Option<&Path>,
    limits: Limits,
) -> Result<ProjectScan, String> {
    if !root.is_dir() {
        return Err(format!("Not a folder: {}", root.display()));
    }
    let top = list(root).map_err(|e| format!("Cannot read {}: {}", root.display(), e))?;
    let registered_keys: HashSet<String> = registered
        .iter()
        .map(|(_, folder)| folder_key(Path::new(folder)))
        .collect();
    let home_key = home.map(folder_key);
    let is_home = |dir: &Path| home_key.as_deref() == Some(folder_key(dir).as_str());

    let mut out = ProjectScan {
        root: root.to_string_lossy().into_owned(),
        root_is_project: !is_home(root) && classify(root, &top).is_some(),
        projects: Vec::new(),
        already_registered: 0,
        vco_clones: 0,
        unreadable: Vec::new(),
        truncated: false,
    };

    let mut queue: VecDeque<(PathBuf, usize)> = VecDeque::new();
    let enqueue = |queue: &mut VecDeque<(PathBuf, usize)>, dir: &Path, dirs: &[OsString], depth| {
        let parent_is_home = is_home(dir);
        for name in dirs {
            if !skipped_name(&name.to_string_lossy(), parent_is_home) {
                queue.push_back((dir.join(name), depth));
            }
        }
    };
    if limits.depth > 0 {
        enqueue(&mut queue, root, &top.dirs, 1);
    }

    let mut read = 0;
    while let Some((dir, depth)) = queue.pop_front() {
        if read >= limits.folders || out.projects.len() >= limits.projects {
            out.truncated = true;
            break;
        }
        read += 1;
        if registered_keys.contains(&folder_key(&dir)) {
            out.already_registered += 1;
            continue;
        }
        let listing = match list(&dir) {
            Ok(l) => l,
            Err(_) => {
                out.unreadable.push(dir.to_string_lossy().into_owned());
                continue;
            }
        };
        if listing.is_internal() {
            continue;
        }
        if listing.has_file("vct-module.json")
            && inspect_orchestrator_at(dir.to_string_lossy().into_owned()).installed
        {
            out.vco_clones += 1;
            continue;
        }
        // The home folder has a `.claude/` of its own; it is a place that
        // holds projects, never one.
        if !is_home(&dir) {
            if let Some(project) = classify(&dir, &listing) {
                out.projects.push(project);
                continue;
            }
        }
        if depth < limits.depth {
            enqueue(&mut queue, &dir, &listing.dirs, depth + 1);
        }
    }

    assign_names(
        &mut out.projects,
        registered.iter().map(|(name, _)| name.as_str()),
    );
    // What can be added first; the walk order (nearest first) within each.
    out.projects
        .sort_by_key(|p| (p.blocked.is_some(), p.linked_worktree));
    Ok(out)
}

/// Give each project its folder's name, or a longer one when that name leads
/// to a knowledge-graph collection another project already has: collections
/// are named after the project, so `client-a/api` and `client-b/api` both
/// added as "api" would silently share one knowledge graph.
fn assign_names<'a>(projects: &mut [ScannedProject], registered: impl Iterator<Item = &'a str>) {
    // Weaviate class names differ by more than case.
    let key = |name: &str| sanitize_kg_collection(name).to_lowercase();
    let mut taken: HashSet<String> = registered.map(key).collect();
    for project in projects {
        let path = Path::new(&project.folder_path);
        let leaf = path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| project.folder_path.clone());
        let parent = path
            .parent()
            .and_then(Path::file_name)
            .map(|n| format!("{}-{}", n.to_string_lossy(), leaf));
        // The numbered form starts with a letter and carries its number, so
        // it is always a usable name and one of them is always free.
        let numbered = (2..).map(|n| format!("project-{n}-{leaf}"));
        let name = std::iter::once(leaf.clone())
            .chain(parent)
            .chain(numbered)
            .find(|candidate| !taken.contains(&key(candidate)))
            .unwrap_or(leaf);
        taken.insert(key(&name));
        project.name = name;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mkdir(root: &Path, rel: &str) -> PathBuf {
        let dir = rel.split('/').fold(root.to_path_buf(), |p, s| p.join(s));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }
    fn repo(root: &Path, rel: &str) -> PathBuf {
        let dir = mkdir(root, rel);
        mkdir(&dir, ".git");
        dir
    }
    fn run(root: &Path) -> ProjectScan {
        scan(root, &[], None, LIMITS).unwrap()
    }
    fn names(s: &ProjectScan) -> Vec<&str> {
        s.projects.iter().map(|p| p.name.as_str()).collect()
    }

    #[test]
    fn finds_projects_at_several_levels_and_does_not_open_a_project() {
        let t = tempfile::tempdir().unwrap();
        repo(t.path(), "app");
        repo(t.path(), "app/packages/inner");
        repo(t.path(), "clients/acme/site");
        std::fs::write(mkdir(t.path(), "plain-node").join("package.json"), "{}").unwrap();
        std::fs::write(mkdir(t.path(), "dotnet").join("App.csproj"), "").unwrap();
        mkdir(t.path(), "holiday-photos");
        let s = run(t.path());
        assert_eq!(names(&s), ["app", "dotnet", "plain-node", "site"]);
        assert!(s.projects.iter().all(|p| p.blocked.is_none()));
        assert!(!s.truncated && !s.root_is_project);
    }

    #[test]
    fn stops_below_the_depth_limit() {
        let t = tempfile::tempdir().unwrap();
        repo(t.path(), "a/b/found");
        repo(t.path(), "a/b/c/too-deep");
        assert_eq!(names(&run(t.path())), ["found"]);
    }

    #[test]
    fn folder_and_project_limits_report_truncation() {
        let t = tempfile::tempdir().unwrap();
        for n in ["a", "b", "c"] {
            repo(t.path(), n);
        }
        let limited = |folders, projects| {
            let l = Limits {
                depth: 3,
                folders,
                projects,
            };
            scan(t.path(), &[], None, l).unwrap()
        };
        let by_projects = limited(100, 2);
        assert_eq!(
            (by_projects.projects.len(), by_projects.truncated),
            (2, true)
        );
        let by_folders = limited(1, 100);
        assert_eq!((by_folders.projects.len(), by_folders.truncated), (1, true));
        let exact = limited(3, 3);
        assert_eq!((exact.projects.len(), exact.truncated), (3, false));
    }

    #[test]
    fn skips_internals_dependencies_venvs_and_lane_worktrees() {
        let t = tempfile::tempdir().unwrap();
        repo(t.path(), "keep");
        repo(t.path(), "group/node_modules/pkg");
        repo(t.path(), ".hidden/repo");
        repo(t.path(), "keep.vco-lanes/lane-1");
        let venv = mkdir(t.path(), "myenv");
        std::fs::write(venv.join("pyvenv.cfg"), "").unwrap();
        std::fs::write(mkdir(&venv, "src/dep").join("setup.py"), "").unwrap();
        let bare = mkdir(t.path(), "mirror.git");
        std::fs::write(bare.join("HEAD"), "ref: refs/heads/main").unwrap();
        mkdir(&bare, "refs");
        std::fs::write(mkdir(&bare, "objects/x").join("package.json"), "{}").unwrap();
        assert_eq!(names(&run(t.path())), ["keep"]);
    }

    #[test]
    fn the_lane_folder_suffix_matches_the_python_side() {
        let py = include_str!("../../../../vco_lib/lane_reservation.py");
        assert!(py.contains(&format!("LANES_SUFFIX = \"{LANES_SUFFIX}\"")));
    }

    #[test]
    fn leaves_out_registered_folders_and_vco_clones() {
        let t = tempfile::tempdir().unwrap();
        let mine = repo(t.path(), "mine");
        repo(t.path(), "new");
        let clone = repo(t.path(), "vco");
        std::fs::write(
            clone.join("vct-module.json"),
            format!(
                r#"{{"id":"{}"}}"#,
                vct_launcher_core::services::install_root::ORCHESTRATOR_MODULE_ID
            ),
        )
        .unwrap();
        // A module's own repository carries another id and is a project.
        let module = repo(t.path(), "some-module");
        std::fs::write(module.join("vct-module.json"), r#"{"id":"other"}"#).unwrap();

        // A trailing separator and, on Windows, another case still match.
        let mut stored = format!("{}{}", mine.display(), std::path::MAIN_SEPARATOR);
        if cfg!(windows) {
            stored = stored.to_uppercase();
        }
        let s = scan(t.path(), &[("Mine".into(), stored)], None, LIMITS).unwrap();
        assert_eq!(names(&s), ["new", "some-module"]);
        assert_eq!((s.already_registered, s.vco_clones), (1, 1));
    }

    #[test]
    fn a_link_is_not_followed() {
        let t = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        repo(outside.path(), "elsewhere");
        repo(t.path(), "real");
        let link = t.path().join("link");
        #[cfg(unix)]
        std::os::unix::fs::symlink(outside.path(), &link).unwrap();
        // A junction needs no privilege, unlike a Windows symlink.
        #[cfg(windows)]
        assert!(std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&link)
            .arg(outside.path())
            .status()
            .unwrap()
            .success());
        assert!(link.join("elsewhere").is_dir());
        assert_eq!(names(&run(t.path())), ["real"]);
    }

    #[test]
    fn the_home_folder_is_searched_but_never_offered() {
        let t = tempfile::tempdir().unwrap();
        let home = mkdir(t.path(), "me");
        std::fs::write(mkdir(&home, ".claude").join("settings.json"), "{}").unwrap();
        repo(&home, "code");
        repo(&home, "AppData/tool");
        repo(&home, "Library/tool");
        let from_above = scan(t.path(), &[], Some(&home), LIMITS).unwrap();
        assert_eq!(names(&from_above), ["code"]);
        let from_home = scan(&home, &[], Some(&home), LIMITS).unwrap();
        assert_eq!(names(&from_home), ["code"]);
        assert!(!from_home.root_is_project);
    }

    #[test]
    fn says_when_the_chosen_folder_is_a_project_itself() {
        let t = tempfile::tempdir().unwrap();
        let app = repo(t.path(), "app");
        let s = run(&app);
        assert!(s.root_is_project && s.projects.is_empty());
    }

    #[test]
    fn reports_existing_content_earlier_setup_and_linked_worktrees() {
        let t = tempfile::tempdir().unwrap();
        std::fs::write(repo(t.path(), "a-content").join("CLAUDE.md"), "hello").unwrap();
        let before = mkdir(&repo(t.path(), "b-before"), ".claude");
        std::fs::write(before.join(".vco-manifest.json"), r#"{"files":{}}"#).unwrap();
        for (name, gitdir) in [
            ("c-worktree", r"C:\code\x\.git\worktrees\c"),
            ("d-submodule", "../x/.git/modules/d"),
        ] {
            let dir = mkdir(t.path(), name);
            std::fs::write(dir.join(".git"), format!("gitdir: {gitdir}\n")).unwrap();
        }
        let s = run(t.path());
        let flags: Vec<_> = s
            .projects
            .iter()
            .map(|p| {
                (
                    p.name.as_str(),
                    p.existing_content,
                    p.previously_set_up,
                    p.linked_worktree,
                )
            })
            .collect();
        assert_eq!(
            flags,
            [
                ("a-content", true, false, false),
                ("b-before", false, true, false),
                ("d-submodule", false, false, false),
                ("c-worktree", false, false, true),
            ]
        );
    }

    #[test]
    fn a_folder_that_cannot_be_written_is_listed_as_blocked() {
        let t = tempfile::tempdir().unwrap();
        let locked = repo(t.path(), "locked");
        repo(t.path(), "open");
        assert!(can_write(&locked), "a fresh folder is writable");
        assert!(!can_write(&t.path().join("missing")));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o555)).unwrap();
            // An administrator account can write anyway: nothing to block.
            let expect_blocked = !can_write(&locked);
            let s = run(t.path());
            std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755)).unwrap();
            let got = s.projects.iter().find(|p| p.name == "locked").unwrap();
            assert_eq!(got.blocked.is_some(), expect_blocked);
            if expect_blocked {
                assert_eq!(names(&s), ["open", "locked"], "blocked folders come last");
            }
        }
    }

    #[test]
    fn a_missing_root_is_an_error_not_an_empty_list() {
        let t = tempfile::tempdir().unwrap();
        assert!(scan(&t.path().join("nope"), &[], None, LIMITS).is_err());
    }

    #[test]
    fn names_never_lead_to_a_shared_knowledge_graph() {
        let t = tempfile::tempdir().unwrap();
        for rel in ["one/api", "two/api", "two/web", "x/2048", "y/2048"] {
            repo(t.path(), rel);
        }
        let s = scan(t.path(), &[("Web".into(), "/gone".into())], None, LIMITS).unwrap();
        assert_eq!(names(&s), ["api", "two-api", "two-web", "2048", "y-2048"]);
        let keys: HashSet<String> = names(&s)
            .iter()
            .map(|n| sanitize_kg_collection(n).to_lowercase())
            .collect();
        assert_eq!(keys.len(), s.projects.len());
    }

    #[test]
    fn a_name_without_latin_letters_still_becomes_distinct() {
        let t = tempfile::tempdir().unwrap();
        for rel in ["文/字", "字/字", "文/文"] {
            repo(t.path(), rel);
        }
        let s = run(t.path());
        let keys: HashSet<String> = names(&s)
            .iter()
            .map(|n| sanitize_kg_collection(n).to_lowercase())
            .collect();
        assert_eq!(keys.len(), 3, "{:?}", names(&s));
    }
}
