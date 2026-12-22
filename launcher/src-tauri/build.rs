use std::path::PathBuf;

/// The application manifest: ONE home for both Windows consumers below.
///
/// This is the manifest `tauri_build::build()` embedded from its own crate (tauri-build 2.6.2
/// `src/windows-app-manifest.xml`, copied byte for byte), so the release binary's manifest is
/// what it was before this file existed.
const APP_MANIFEST: &str = include_str!("windows-app-manifest.xml");

/// Stem of the resource compiled for the test executables. The library's unit-test harness links
/// that resource by this stem (`src/lib.rs`), and embed-resource names the compiled file
/// `<stem>.lib` (MSVC) or `lib<stem>.a` (GNU).
const TEST_MANIFEST_RC: &str = "vct_launcher_temp_test_manifest.rc";

fn main() {
    let attributes = tauri_build::Attributes::new()
        .windows_attributes(tauri_build::WindowsAttributes::new().app_manifest(APP_MANIFEST));
    if let Err(error) = tauri_build::try_build(attributes) {
        // Reported the way `tauri_build::build()` reports it; that function takes no attributes.
        let error = format!("{error:#}");
        println!("{error}");
        if error.starts_with("unknown field") {
            print!("found an unknown configuration field. This usually means that you are using a CLI version that is newer than `tauri-build` and is incompatible. ");
            println!(
                "Please try updating the Rust crates by running `cargo update` in the Tauri app folder."
            );
        }
        std::process::exit(1);
    }

    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        embed_test_manifest();
    }
}

/// Embed `APP_MANIFEST` into the package's test executables on Windows.
///
/// `tauri_build` gives the manifest to the release binary by linking a resource with
/// `cargo:rustc-link-arg-bins`, which reaches binaries only. The library's unit-test harness is
/// therefore built without a manifest, loads Common-Controls 5.82 and exits `0xC0000139` before
/// its first test (`TaskDialogIndirect` does not exist there). No build-script directive reaches
/// that harness alone: `cargo:rustc-link-arg-tests` skips it, and `cargo:rustc-link-lib` or
/// `cargo:rustc-link-arg` would also add a second manifest to the release binary. So this compiles
/// a manifest-only resource that the harness asks for itself from `cfg(all(test, windows))` code.
///
/// `compile_for_tests` also links that resource into the `[[test]]` targets (they carry no other
/// manifest) and names it after the `.rc` stem.
fn embed_test_manifest() {
    assert!(
        APP_MANIFEST.contains("name=\"Microsoft.Windows.Common-Controls\""),
        "windows-app-manifest.xml no longer depends on Common-Controls 6"
    );

    let out_dir = PathBuf::from(std::env::var_os("OUT_DIR").expect("OUT_DIR is not set"));
    let manifest = out_dir.join("vct_launcher_temp_test_manifest.manifest");
    std::fs::write(&manifest, APP_MANIFEST)
        .expect("failed to write the application manifest for the test executables");

    // `1 24` is RT_MANIFEST, resource id 1: the manifest a process activation context is built
    // from. Forward slashes need no escaping and are accepted by rc.exe and windres alike.
    let rc = out_dir.join(TEST_MANIFEST_RC);
    std::fs::write(
        &rc,
        format!(
            "1 24 \"{}\"\n",
            manifest.display().to_string().replace('\\', "/")
        ),
    )
    .expect("failed to write the resource script of the test manifest");

    embed_resource::compile_for_tests(&rc, embed_resource::NONE)
        .manifest_required()
        .expect("failed to compile the application manifest for the test executables");
    println!("cargo:rustc-link-search=native={}", out_dir.display());
}
