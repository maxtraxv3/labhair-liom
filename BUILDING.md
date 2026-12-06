# Building Labhair-liom

This guide covers building the desktop client, the relay, and the Android app
on Windows, Linux, macOS, and Android's build hosts.

The project has two separate UI stacks:

| Target | UI stack | Build tool |
|---|---|---|
| Windows / Linux / macOS desktop | Flet (Flutter) | `flet pack` or PyInstaller |
| Android | Kivy + python-for-android | Buildozer |
| Relay (all desktop OSes) | Python console/Tk | PyInstaller |

**Build on the target OS and CPU architecture.** PyInstaller, Flet desktop
bundles, and Buildozer do not cross-compile reliably. Build an Intel macOS
artifact on Intel, an Apple Silicon artifact on Apple Silicon, and a Windows
artifact on Windows.

---

## 1. Common prerequisites

- Git
- Python **3.12** for desktop builds (3.11 also works; CI uses 3.12)
- Python **3.11 or 3.12** for Android/Buildozer builds (CI uses 3.11)
- A checkout of this repository

```bash
git clone <your-repository-url> labhair-liom
cd labhair-liom
```

Desktop dependencies are in `requirements.txt`. Build tools are in
`requirements-build.txt`:

```text
pyinstaller>=6.10
flet-cli==0.25.2
```

`flet-cli` is required for the Flet/Flutter runtime hook. Without it a
PyInstaller client build can start and immediately exit because it cannot find
the Flutter desktop runtime.

### Optional: run from source first

This is the fastest way to verify the checkout before packaging:

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# Terminal 1: relay
python server/relay.py --port 9473

# Terminal 2: desktop client
python client/gui_flet.py
```

The relay listens on `127.0.0.1:9473` by default. Use `--host 0.0.0.0` to
accept LAN connections and `--no-gui` for a headless relay.

---

## 2. Desktop standalone builds

There are two supported packaging paths. Use **Flet pack** for the GUI unless
you specifically need the checked-in PyInstaller specs.

### 2.1 Flet pack (recommended for the GUI)

With the virtual environment activated, run this from a separate build
directory so `flet pack` does not overwrite the repository's
`labhairliom-client.spec`:

```bash
pip install -r requirements-build.txt

mkdir -p build-flet
cd build-flet
flet pack ../client/gui_flet.py -n labhairliom-client -y
```

Windows PowerShell:

```powershell
pip install -r requirements-build.txt

New-Item -ItemType Directory -Force build-flet | Out-Null
Set-Location build-flet
flet pack ..\client\gui_flet.py -n labhairliom-client -y
```

Output:

| OS | Output |
|---|---|
| Windows | `build-flet\dist\labhairliom-client.exe` |
| Linux | `build-flet/dist/labhairliom-client` |
| macOS | `build-flet/dist/labhairliom-client.app` |

`flet pack` bundles the Python runtime, dependencies, and the Flutter desktop
runtime. The result is large (roughly 100–150 MB) because it contains Flutter.

### 2.2 PyInstaller specs

The checked-in specs build the relay and, optionally, the client. Install the
build requirements first so the Flet hook is available:

```bash
pip install -r requirements-build.txt

# Console relay (Tk control window by default when frozen)
pyinstaller labhairliom-relay.spec

# GUI client (alternative to flet pack)
pyinstaller labhairliom-client.spec
```

Output is in `dist/`:

| OS | Relay | Client |
|---|---|---|
| Windows | `dist\labhairliom-relay.exe` | `dist\labhairliom-client.exe` |
| Linux | `dist/labhairliom-relay` | `dist/labhairliom-client` |
| macOS | `dist/labhairliom-relay` | `dist/labhairliom-client` |

The client spec produces a bare executable on macOS; use `flet pack` if you
want a proper `.app` bundle.

### 2.3 Windows convenience script

On Windows only, `build.py` builds both executables with PyInstaller:

```powershell
pip install -r requirements.txt
pip install -r requirements-build.txt
python build.py
```

Outputs:

- `dist\labhairliom-relay.exe`
- `dist\labhairliom-client.exe`

`build.py` refuses to run on Linux/macOS. Use the specs or `flet pack` there.

### 2.4 Running built binaries

The bundled client opens the connection dialog. It still accepts the same
command-line flags as the source entry point:

```bash
./build-flet/dist/labhairliom-client --host 192.168.1.10 --port 9473
```

The relay runs in the foreground:

```bash
./dist/labhairliom-relay --port 9473
```

On Linux/macOS add `--no-gui` if the relay host has no display or Tk:

```bash
./dist/labhairliom-relay --no-gui --port 9473
```

---

## 3. Windows 10 / 11

### Install tools

1. Install **Python 3.12 (64-bit)** from <https://www.python.org/downloads/windows/>.
   Enable **Add python.exe to PATH** during installation.
2. Install **Git for Windows** from <https://git-scm.com/download/win>.
3. Optional: install **Visual Studio Build Tools** with the *Desktop development
   with C++* workload if pip needs to compile a native dependency. Most
   dependencies ship prebuilt wheels.

Verify:

```powershell
py -3.12 --version
git --version
```

### Create the environment

```powershell
git clone <your-repository-url> labhair-liom
Set-Location labhair-liom

py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell blocks activation:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

### Run from source

```powershell
python server\relay.py --port 9473
python client\gui_flet.py
```

### Build executables

```powershell
pip install -r requirements-build.txt
python build.py
```

Or build only the GUI with Flet pack:

```powershell
New-Item -ItemType Directory -Force build-flet | Out-Null
Set-Location build-flet
flet pack ..\client\gui_flet.py -n labhairliom-client -y
```

The packaged relay opens its Tk control window by default. For a console-only
relay:

```powershell
.\dist\labhairliom-relay.exe --no-gui --port 9473
```

Windows SmartScreen and Defender may warn about unsigned executables. Sign the
binaries with an Authenticode certificate before distributing them, or add a
local exclusion for development only.

---

## 4. Linux — Debian / Ubuntu

### Install system packages

```bash
sudo apt update
sudo apt install -y \
  git python3 python3-venv python3-pip build-essential pkg-config \
  libssl-dev libffi-dev zlib1g-dev \
  portaudio19-dev libasound2-dev libpulse0 \
  libgtk-3-0 libxkbcommon0 libxcb-xinerama0 \
  libgl1 libglib2.0-0 \
  python3-tk
```

Notes:

- `libgtk-3-0` and the GL/X11 libraries are needed by the Flutter desktop
  runtime.
- `portaudio19-dev` / `libasound2-dev` are for microphone/speaker support.
- `python3-tk` is only needed if you want the relay's Tk control window.
- On very minimal/server installs, also install `libblkid1` and `liblzma5`.

### Build

```bash
git clone <your-repository-url> labhair-liom
cd labhair-liom

python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -r requirements-build.txt

# GUI bundle (recommended)
mkdir -p build-flet
cd build-flet
flet pack ../client/gui_flet.py -n labhairliom-client -y
cd ..

# Relay
pyinstaller labhairliom-relay.spec
```

Output:

- `build-flet/dist/labhairliom-client`
- `dist/labhairliom-relay`

Run:

```bash
./dist/labhairliom-relay --port 9473
./build-flet/dist/labhairliom-client
```

### Notes

- PyInstaller and Flet bundles are tied to the host architecture and glibc
  version. Build on the oldest distro release you plan to support, or build per
  distro.
- If your distro's default `python3` is newer than 3.12 and Flet/PyInstaller
  fails, create the environment with `python3.12 -m venv .venv` (install the
  matching package first).
- If the window is blank or fails to open on Wayland, try:
  ```bash
  GDK_BACKEND=x11 ./build-flet/dist/labhairliom-client
  ```
- If OpenGL fails on a VM, try:
  ```bash
  LIBGL_ALWAYS_SOFTWARE=1 ./build-flet/dist/labhairliom-client
  ```

---

## 5. Linux — CachyOS / Arch Linux

### Install system packages

```bash
sudo pacman -S --needed \
  base-devel git python python-pip python-virtualenv pkgconf \
  openssl libffi zlib \
  portaudio gtk3 libxkbcommon mesa libglvnd libpulse tk
```

CachyOS is Arch-based, so the same commands apply. If your rolling Python
version causes trouble with Flet/PyInstaller, create the environment with
Python 3.12:

```bash
sudo pacman -S python312      # if available in your repos/AUR
python3.12 -m venv .venv
```

Alternatively use `pyenv` or `uv` to install Python 3.12.

### Build

```bash
git clone <your-repository-url> labhair-liom
cd labhair-liom

python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -r requirements-build.txt

mkdir -p build-flet
cd build-flet
flet pack ../client/gui_flet.py -n labhairliom-client -y
cd ..

pyinstaller labhairliom-relay.spec
```

Output and runtime notes are the same as Debian/Ubuntu.

---

## 6. macOS — Intel

### Install tools

```bash
xcode-select --install
```

Install Python 3.12 from <https://www.python.org/downloads/macos/> (the
universal2 installer) or with Homebrew:

```bash
brew install python@3.12
```

Verify the architecture and version:

```bash
uname -m
python3.12 -c "import platform; print(platform.machine(), platform.python_version())"
```

On Intel, `platform.machine()` should print `x86_64`.

### Build

```bash
git clone <your-repository-url> labhair-liom
cd labhair-liom

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -r requirements-build.txt

# GUI .app bundle
mkdir -p build-flet
cd build-flet
flet pack ../client/gui_flet.py -n labhairliom-client -y
cd ..

# Relay
pyinstaller labhairliom-relay.spec
```

If `python3.12` is not on `PATH` after a Homebrew install, invoke it directly:

```bash
"$(brew --prefix python@3.12)/bin/python3.12" -m venv .venv
```

Output:

- `build-flet/dist/labhairliom-client.app`
- `dist/labhairliom-relay`

### Gatekeeper

The bundle is unsigned. On first launch macOS may say it is damaged or from an
unidentified developer. Either right-click → **Open**, or remove the quarantine
flag:

```bash
xattr -dr com.apple.quarantine build-flet/dist/labhairliom-client.app
open build-flet/dist/labhairliom-client.app
```

For distribution, sign with a Developer ID and notarize. From the
`build-flet/` directory:

```bash
flet pack ../client/gui_flet.py \
  -n labhairliom-client \
  --codesign-identity "Developer ID Application: Your Name (TEAMID)" \
  --bundle-id org.labhairliom.client \
  -y
```

Notarization with `notarytool` additionally needs your Apple ID/team
credentials. Unsigned local builds do not need notarization.

---

## 7. macOS — Apple Silicon (M1/M2/M3/M4)

The steps are identical to Intel, but build **natively on the Apple Silicon
machine**. Do not build inside a Rosetta x86_64 terminal and expect an arm64
app.

Verify you are native:

```bash
uname -m                          # arm64
python3.12 -c "import platform; print(platform.machine())"   # arm64
```

If you use Homebrew under Rosetta, install an arm64 Homebrew and Python, or use
the python.org universal2 installer. You can force a native shell with:

```bash
arch -arm64 zsh
```

Then repeat the Intel build steps.

Notes:

- `flet-desktop` ships separate Intel and Apple Silicon wheels; pip selects the
  correct one.
- Flet 0.25's packer looks for the Intel macOS runtime archive name when
  patching icons/version metadata. On Apple Silicon it may skip that cosmetic
  patch, but the Flutter runtime is still bundled. Pass `--codesign-identity`
  yourself if you distribute the app.
- Build separate artifacts for Intel and Apple Silicon unless you deliberately
  configure a universal2 Python and all dependencies for universal2.
- macOS asks for Microphone, Camera, and Screen Recording permissions on first
  use. Grant them in **System Settings → Privacy & Security**.
- If `sounddevice` cannot find PortAudio:
  ```bash
  brew install portaudio
  pip install --force-reinstall sounddevice
  ```

---

## 8. Android (Buildozer)

The Android app is **Kivy**, not Flet. It is packaged with
[Buildozer](https://buildozer.readthedocs.io/) and
[python-for-android](https://python-for-android.readthedocs.io/).

### Supported build hosts

| Host | Recommendation |
|---|---|
| Debian / Ubuntu | Recommended |
| CachyOS / Arch | Recommended |
| Windows 10/11 | Use WSL2 with Ubuntu, or Docker |
| macOS | Possible, but not recommended; use Linux, Docker, or CI |

Buildozer needs a Linux-like toolchain, Java 17, and a lot of disk space. The
first build downloads the Android SDK, NDK, and python-for-android
dependencies (typically 10–20 GB). Use Python 3.11 or 3.12 for the Buildozer host
environment.

### 8.1 Debian / Ubuntu host

```bash
sudo apt update
sudo apt install -y \
  build-essential git python3 python3-venv python3-pip \
  autoconf automake libtool pkg-config \
  zlib1g-dev libncurses-dev libtinfo6 \
  cmake libffi-dev libssl-dev \
  openjdk-17-jdk zip unzip
```

On older Ubuntu 22.04 releases, `libncurses5-dev` and `libtinfo5` may be used
instead of `libncurses-dev`/`libtinfo6`.

Create the environment and build:

```bash
git clone <your-repository-url> labhair-liom
cd labhair-liom

python3 -m venv .venv-android
source .venv-android/bin/activate
python -m pip install --upgrade pip
pip install buildozer cython

buildozer android debug
```

The first run accepts the SDK licenses automatically because
`android.accept_sdk_license = True` is set in `buildozer.spec`. If a license
prompt still appears, accept it with `y`.

Output:

```text
bin/labhairliom-0.5.0-arm64-v8a-debug.apk
```

The exact version in the filename comes from `version = 0.5.0` in
`buildozer.spec`.

### 8.2 CachyOS / Arch host

```bash
sudo pacman -S --needed \
  base-devel git python python-pip \
  autoconf automake libtool pkgconf \
  zlib ncurses cmake libffi openssl \
  jdk17-openjdk zip unzip

git clone <your-repository-url> labhair-liom
cd labhair-liom

python3 -m venv .venv-android
source .venv-android/bin/activate
python -m pip install --upgrade pip
pip install buildozer cython

buildozer android debug
```

If your system Python is too new for Buildozer, install 3.11 explicitly:

```bash
sudo pacman -S python311        # if available
# or use pyenv/uv to install 3.11
```

### 8.3 Windows host — WSL2

Native Windows is not supported by Buildozer. Use WSL2:

```powershell
wsl --install -d Ubuntu-24.04
```

Inside WSL, install the Debian packages from §8.1, then clone and build in the
Linux filesystem (not `/mnt/c`) for speed and correct permissions:

```bash
cd ~
git clone <your-repository-url> labhair-liom
cd labhair-liom
python3 -m venv .venv-android
source .venv-android/bin/activate
pip install buildozer cython
buildozer android debug
```

Copy the APK back to Windows:

```bash
cp bin/*.apk /mnt/c/Users/<YourName>/Desktop/
```

Then install it with Windows `adb`, or copy it to the device:

```powershell
adb install -r "$env:USERPROFILE\Desktop\labhairliom-0.5.0-arm64-v8a-debug.apk"
```

USB access from WSL to a phone is possible with `usbipd`, but copying the APK
to Windows first is simpler.

### 8.4 Windows host — Docker

```powershell
docker run --rm -v "%CD%:/app" -w /app kivy/buildozer android debug
```

The APK appears in `bin\` on the host.

### 8.5 macOS host (not recommended)

Buildozer can run on macOS with Homebrew dependencies, but python-for-android
is much more reliable on Linux. If you must try:

```bash
xcode-select --install
brew install autoconf automake libtool pkg-config openssl@3 readline \
  sqlite xz zlib openjdk@17

export LDFLAGS="-L$(brew --prefix openssl@3)/lib"
export CPPFLAGS="-I$(brew --prefix openssl@3)/include"
export PKG_CONFIG_PATH="$(brew --prefix openssl@3)/lib/pkgconfig"

python3 -m venv .venv-android
source .venv-android/bin/activate
pip install buildozer cython
buildozer android debug
```

If this fails, use Docker (`kivy/buildozer`) or the GitHub Actions workflow.

### 8.6 Install and test the APK

```bash
adb install -r bin/labhairliom-0.5.0-arm64-v8a-debug.apk
```

Or copy the APK to the phone and open it. Enable **Install unknown apps** for
your file manager.

The app requests internet, microphone, camera, storage, notification, and
foreground-service permissions. Android 14+ also requires granting screen
capture through the system MediaProjection dialog.

### 8.7 Release signing

`buildozer android debug` produces a debug-signed APK for testing. For a
release build:

```bash
buildozer android release
```

Sign the release APK with your own keystore before distribution:

```bash
keytool -genkey -v -keystore labhairliom.keystore \
  -alias labhairliom -keyalg RSA -keysize 2048 -validity 10000

apksigner sign --ks labhairliom.keystore \
  --out labhairliom-release.apk \
  bin/labhairliom-*-release-unsigned.apk
```

Keep the keystore and passwords out of the repository. The CI workflow builds
debug APKs unless you add signing secrets.

### 8.8 Android build settings

These come from `buildozer.spec`:

| Setting | Value |
|---|---|
| `android.api` | 35 |
| `android.minapi` | 24 |
| `android.ndk` | 26b |
| `android.archs` | `arm64-v8a` |
| `p4a.branch` | `v2026.05.09` |
| `version` | `0.5.0` |

Only arm64-v8a devices are packaged. To support older 32-bit devices or Intel
Android emulators, add architectures to `android.archs` and rebuild. Expect
longer builds and larger APKs.

---

## 9. GitHub Actions builds

Pushing a tag that starts with `v` runs
`.github/workflows/release.yml`:

```bash
git tag v0.5.0
git push --tags
```

The workflow:

1. Runs the test suite on Ubuntu.
2. Builds Windows relay/client executables on `windows-latest`.
3. Builds an Android debug APK on `ubuntu-latest`.
4. Creates a GitHub Release with the artifacts.

This is the easiest way to produce Windows and Android artifacts without a
local toolchain. Linux/macOS desktop artifacts are not built by the current
workflow; add jobs if you need them.

---

## 10. Verify a build

Run the test suite before packaging:

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q --ignore=tests/test_voice_e2e.py
python -m compileall -q client shared server
```

Quick checks after packaging:

```bash
# Relay responds to --help
./dist/labhairliom-relay --help

# GUI client parses arguments (does not open a window)
./build-flet/dist/labhairliom-client --help
```

Then start the relay and client and confirm you can sign in and send a message.

---

## 11. Troubleshooting

### Clean rebuild

If a build appears stale or a previous `flet pack` left a generated spec behind:

```bash
rm -rf build dist build-flet
```

Windows PowerShell:

```powershell
Remove-Item -Recurse -Force build, dist, build-flet -ErrorAction SilentlyContinue
```

Android:

```bash
buildozer android clean
```

### The packaged client opens and immediately closes

The Flutter runtime was not bundled. Install the build requirements and rebuild:

```bash
pip install -r requirements-build.txt
```

Do not build the GUI with a bare `pyinstaller` invocation that omits the Flet
hook or the `flet_desktop` data files.

### `flet pack` overwrote `labhairliom-client.spec`

`flet pack` writes a generated spec into the current directory. Always run it
from `build-flet/` (or another scratch directory) as shown above. Restore the
tracked spec with `git checkout -- labhairliom-client.spec` if needed.

### `ERROR: script '.../server/relay.py' not found`

The specs use `SPECPATH` to locate the repository root. Make sure you are using
the current specs and run PyInstaller from the repository root. The paths are
resolved from the spec directory, not the current working directory.

### Linux: blank window, GL errors, or no window on Wayland

```bash
GDK_BACKEND=x11 ./build-flet/dist/labhairliom-client
LIBGL_ALWAYS_SOFTWARE=1 ./build-flet/dist/labhairliom-client
```

Also make sure `libgtk-3-0`, `libxkbcommon0`, and the GL libraries from §4 are
installed.

### macOS: “app is damaged and can’t be opened”

Remove the quarantine attribute for a local build:

```bash
xattr -dr com.apple.quarantine build-flet/dist/labhairliom-client.app
```

For distribution, sign and notarize the app.

### Android: SDK/NDK download or license failure

- Ensure you have 10–20 GB free.
- Re-run `buildozer android debug`; the first run downloads the SDK/NDK.
- Accept licenses manually if needed:
  ```bash
  ~/.buildozer/android/platform/android-sdk/cmdline-tools/latest/bin/sdkmanager --licenses
  ```
- Delete `.buildozer/android/platform/` only if you are prepared to re-download
  everything.

### Android: `libncurses5-dev` / `libtinfo5` not found on Ubuntu 24.04+

Use `libncurses-dev` and `libtinfo6` instead:

```bash
sudo apt install libncurses-dev libtinfo6
```

### Windows: long path or permission errors

- Enable long paths in Windows or clone to a short path such as `C:\src\labhair-liom`.
- Run the build from a normal user shell, not a protected directory.
- Install the Visual C++ Build Tools if pip tries to compile `miniupnpc` or
  `sounddevice`.

### Python version problems

If a dependency or Flet/PyInstaller fails on Python 3.13/3.14, use Python 3.12
for desktop builds and Python 3.11 for Android builds. The CI workflows use
those versions.
