#!/usr/bin/env python3
"""Create an independently signed ChatGPT.app copy with Codex multiplexing."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECT_VERSION = (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
DEFAULT_SOURCE = Path("/Applications/ChatGPT.app")
DEFAULT_DESTINATION = Path.home() / "Applications" / "Codex Subscription Router.app"
DEFAULT_STATE_ROOT = Path.home() / ".codex-mux"
CONTROL_PORT = 48123
DESKTOP_PROFILE_NAME = "Codex Subscription Router"
# The name shown in the Dock, menu bar, and app switcher. Paths, identifiers,
# and the desktop profile keep DESKTOP_PROFILE_NAME so a rename never moves
# state or invalidates macOS privacy grants.
DESKTOP_DISPLAY_NAME = (
    os.environ.get("CODEX_MUX_DISPLAY_NAME", "").strip() or DESKTOP_PROFILE_NAME
)
DESKTOP_BUNDLE_IDENTIFIER = "app.cdxmux.multi"
OPENAI_DESKTOP_CODE_IDENTIFIER = "com.openai.codex"
OPENAI_COMPUTER_USE_BUNDLE_IDENTIFIER = "com.openai.sky.CUAService"
COMPUTER_USE_BUNDLE_IDENTIFIER = "com.cdxmux.sky.CUAService"
COMPUTER_USE_DISPLAY_NAME = "Codex Subscription Router Computer Use"
COMPUTER_USE_APP_NAME = f"{COMPUTER_USE_DISPLAY_NAME}.app"
LAUNCH_SERVICES_REGISTER = Path(
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
# Marks the __asar_integrity section Electron 154 compiles into its framework:
# an enabled flag, a format version, and a digest of Info.plist's integrity entry.
ASAR_INTEGRITY_SENTINEL = b"AGbevlPCksUGKNL8TSn7wGmJEuJsXb2A"
ASAR_UNPACK_DIRECTORIES = (
    "node_modules/{@worklouder,better-sqlite3,node-mac-permissions,node-pty,objc-js}"
)
PREFERRED_SIGNING_IDENTITY_PREFIXES = (
    "Developer ID Application:",
    "Apple Development:",
)
OPENAI_INTERNAL_TEAM_IDENTIFIER = "HX7739G8FX"
OPENAI_DISTRIBUTION_TEAM_IDENTIFIER = "2DC432GLL2"


@dataclass(frozen=True)
class SourceBuild:
    """What one official build must contain before it is patched."""

    asar_sha256: str
    cua_identifier_replacements: int = 49
    asar_cua_identifier_replacements: int = 8
    cua_service_layout: tuple[tuple[str, int], ...] = (("Codex Computer Use.app", 17),)


# Newest three official builds, keyed by (version, build).
SUPPORTED_BUILDS = {
    ('26.1103.41825', '25679'): SourceBuild(
        '766faa8a3da8f6d6902c751d5b6b29395a6c5bf3c966ef7f8ca3f629d931df85'
    ),
    ('26.1103.60933', '25894'): SourceBuild(
        'a77588b2dcfa9b394d722dd8c2c8b13d3a09bacd49c839cc715245742dba6048'
    ),
    ('26.1106.51428', '26605'): SourceBuild(
        '3695c17edcab8d66c1e5f2faa03e07826a59a39bf78b369ec87854547d4843c1'
    ),
}

# Counts assumed for a build passed with --allow-untested-source.
UNTESTED_BUILD = SourceBuild(asar_sha256="")

SUPPORTED_CODEX_RUNTIMES = {
    ("26.1212.21740", "41015"): (
        "0.178.0-alpha.5",
        "3b5d27fa797887349bf144e55dfcd1529edb0aee72f073d0f0ec1afacc7a8b56",
        ("26605",),
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {PROJECT_VERSION}")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument(
        "--codex-source", type=Path,
        help="Use a verified newer Codex runtime from this official ChatGPT app, "
        "while keeping --source's supported desktop UI.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing destination after moving it to a timestamped backup.",
    )
    parser.add_argument(
        "--stage",
        type=Path,
        help="Build for --destination but leave the app pair in this directory "
        "instead of replacing the installed one; the app may keep running.",
    )
    parser.add_argument(
        "--install-staged",
        type=Path,
        metavar="STAGE",
        help="Install the pair a --stage run left in STAGE; the app must be quit.",
    )
    parser.add_argument(
        "--allow-adhoc-signing",
        action="store_true",
        help="Allow an ad-hoc signature (Appshots and Computer Use may stop working).",
    )
    parser.add_argument(
        "--allow-untested-source",
        action="store_true",
        help="Continue after an explicit version, build, or ASAR hash mismatch.",
    )
    parser.add_argument(
        "--allow-signing-team-change",
        action="store_true",
        help="Replace an existing build signed by a different Apple team.",
    )
    return parser.parse_args()


def run(command: list[str], *, cwd: Path | None = None) -> None:
    subprocess.run(command, cwd=cwd, check=True)


def output(command: list[str]) -> str:
    return subprocess.check_output(command, text=True).strip()


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(f"required tool not found: {name}")


def resolve_signing_identity(allow_adhoc: bool) -> str:
    configured = os.environ.get("CODEX_MUX_SIGNING_IDENTITY", "").strip()
    if configured:
        return configured
    identities = output(["security", "find-identity", "-v", "-p", "codesigning"])
    available = re.findall(
        r'^\s*\d+\)\s+[0-9A-F]+\s+"([^"]+)"',
        identities,
        re.MULTILINE,
    )
    for prefix in PREFERRED_SIGNING_IDENTITY_PREFIXES:
        for identity in available:
            if identity.startswith(prefix):
                return identity
    if allow_adhoc:
        print(
            "Warning: using an ad-hoc signature; Appshots and Computer Use may be unavailable.",
            file=sys.stderr,
        )
        return "-"
    raise RuntimeError(
        "no team-backed code-signing identity found; set CODEX_MUX_SIGNING_IDENTITY "
        "or explicitly pass --allow-adhoc-signing"
    )


def signing_team_identifier(identity: str) -> str | None:
    if identity == "-":
        return None
    match = re.search(r"\(([A-Z0-9]{10})\)$", identity)
    if match is None:
        raise RuntimeError(
            "the signing identity must end with its 10-character Apple team ID"
        )
    return match.group(1)


def signed_code_metadata(path: Path) -> tuple[str | None, str | None]:
    result = subprocess.run(
        ["codesign", "--display", "--verbose=4", str(path)],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    details = result.stdout + result.stderr
    identifier_match = re.search(r"^Identifier=(.+)$", details, re.MULTILINE)
    team_match = re.search(r"^TeamIdentifier=(.+)$", details, re.MULTILINE)
    identifier = identifier_match.group(1).strip() if identifier_match else None
    team = team_match.group(1).strip() if team_match else None
    if team == "not set":
        team = None
    return identifier, team


def verify_signed_code(
    path: Path,
    expected_identifier: str,
    expected_team: str | None,
) -> None:
    run(["codesign", "--verify", "--deep", "--strict", str(path)])
    identifier, team = signed_code_metadata(path)
    if identifier != expected_identifier:
        raise RuntimeError(
            f"unexpected signing identifier on {path}: {identifier!r}"
        )
    if team != expected_team:
        raise RuntimeError(f"unexpected signing team on {path}: {team!r}")


def existing_signing_team(path: Path) -> str | None:
    if not path.exists():
        return None
    plist_path = path / "Contents" / "Info.plist"
    if plist_path.is_file():
        try:
            with plist_path.open("rb") as handle:
                recorded = plistlib.load(handle).get("CodexMuxSigningTeamIdentifier")
            if isinstance(recorded, str) and recorded != "":
                return None if recorded == "adhoc" else recorded
        except (OSError, plistlib.InvalidFileException):
            pass
    _, team = signed_code_metadata(path)
    return team


def pgrep_literal(text: str) -> str:
    """Escape a path for pgrep's extended regular expressions."""
    return re.sub(r"([][.^$*+?(){}|\\])", r"\\\1", text)


# Helpers that outlive the app: Chromium's crash reporters and the desktop's
# modifier-key monitor. They hold no state and are ended when the bundle is replaced.
LINGERING_HELPERS = ("crashpad_handler", "bare-modifier-monitor")


def bundle_processes(path: Path) -> list[tuple[int, str]]:
    result = subprocess.run(
        ["pgrep", "-fl", pgrep_literal(str(path))],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    processes = []
    for line in result.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            processes.append((int(pid), command))
    return processes


# The sessions MCP server runs from the bundle for as long as the Claude Code
# session that started it stays open. It keeps working from the replaced files
# and does not use the app, so it never holds up an install.
SESSION_TOOLS = (" sessions-mcp",)


def running_components(path: Path) -> list[str]:
    return [
        command for _, command in bundle_processes(path)
        if not any(helper in command for helper in LINGERING_HELPERS + SESSION_TOOLS)
    ]


def stop_lingering_helpers(path: Path) -> None:
    for pid, command in bundle_processes(path):
        if any(helper in command for helper in LINGERING_HELPERS):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def ensure_components_are_stopped(paths: tuple[Path, ...]) -> None:
    for path in paths:
        if path.exists() and running_components(path):
            raise RuntimeError(
                f"quit the running component before replacing it: {path}"
            )


MACH_O_MAGICS = {
    b"\xfe\xed\xfa\xce",  # 32-bit, big endian
    b"\xfe\xed\xfa\xcf",  # 64-bit, big endian
    b"\xce\xfa\xed\xfe",  # 32-bit, little endian
    b"\xcf\xfa\xed\xfe",  # 64-bit, little endian
    b"\xca\xfe\xba\xbe",  # universal binary
    b"\xbe\xba\xfe\xca",  # universal binary, little endian
}


def is_mach_o(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as handle:
            return handle.read(4) in MACH_O_MAGICS
    except OSError:
        return False


def arm64_swift_small_string(value: str) -> bytes:
    """Encode the instructions used to materialize a 10-byte Swift string."""
    encoded = value.encode("ascii")
    if len(encoded) != 10:
        raise ValueError("a signing team identifier must contain 10 ASCII bytes")

    def instruction(base: int, immediate: int, register: int, shift: int = 0) -> bytes:
        word = base | ((shift // 16) << 21) | (immediate << 5) | register
        return word.to_bytes(4, "little")

    chunks = [
        int.from_bytes(encoded[index : index + 2], "little")
        for index in range(0, len(encoded), 2)
    ]
    return b"".join(
        (
            instruction(0xD2800000, chunks[0], 0),
            instruction(0xF2800000, chunks[1], 0, 16),
            instruction(0xF2800000, chunks[2], 0, 32),
            instruction(0xF2800000, chunks[3], 0, 48),
            instruction(0xD2800000, chunks[4], 1),
            instruction(0xF2800000, 0xEA00, 1, 48),
        )
    )


def replace_same_length_identifier(
    path: Path, original: str, replacement: str
) -> int:
    """Replace an embedded identifier without changing binary or bundle offsets."""
    original_bytes = original.encode("ascii")
    replacement_bytes = replacement.encode("ascii")
    if len(original_bytes) != len(replacement_bytes):
        raise RuntimeError("replacement identifiers must have the same byte length")
    data = path.read_bytes()
    count = data.count(original_bytes)
    if count:
        path.write_bytes(data.replace(original_bytes, replacement_bytes))
    return count


def computer_use_package(app: Path) -> Path:
    return (
        app
        / "Contents"
        / "Resources"
        / "cua_node"
        / "lib"
        / "node_modules"
        / "@oai"
        / "sky"
    )


def retire_stale_cached_computer_use_app() -> None:
    """Remove only a prior custom helper copied into the shared Codex home;
    every install ships its own."""
    cached_app = (
        Path.home() / ".codex" / "computer-use" / "Codex Computer Use.app"
    )
    plist_path = cached_app / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return
    try:
        with plist_path.open("rb") as handle:
            bundle_identifier = plistlib.load(handle).get("CFBundleIdentifier")
    except (OSError, plistlib.InvalidFileException):
        return
    if bundle_identifier != COMPUTER_USE_BUNDLE_IDENTIFIER:
        return
    if LAUNCH_SERVICES_REGISTER.is_file():
        run([str(LAUNCH_SERVICES_REGISTER), "-u", str(cached_app)])
    shutil.rmtree(cached_app)
    print(f"Stale cached Computer Use helper removed from {cached_app}")


def patch_computer_use_identity(
    app: Path,
    team_identifier: str | None,
    expected_replacements: int = UNTESTED_BUILD.cua_identifier_replacements,
    service_layout: tuple[tuple[str, int], ...] = UNTESTED_BUILD.cua_service_layout,
) -> None:
    """Give the copied CUA service an independent identity and trusted callers."""
    package = computer_use_package(app)
    for profile in package.rglob("embedded.provisionprofile"):
        profile.unlink()

    identifier_replacements = 0
    for candidate in package.rglob("*"):
        if candidate.is_file() and not candidate.is_symlink():
            identifier_replacements += replace_same_length_identifier(
                candidate,
                OPENAI_COMPUTER_USE_BUNDLE_IDENTIFIER,
                COMPUTER_USE_BUNDLE_IDENTIFIER,
            )
    if identifier_replacements != expected_replacements:
        raise RuntimeError(
            "expected "
            f"{expected_replacements} Computer Use identity "
            f"references, found {identifier_replacements}"
        )

    expected_service_paths = {relative for relative, _ in service_layout}
    actual_service_paths = {
        str(candidate.relative_to(package))
        for candidate in package.rglob("Codex Computer Use.app")
        if candidate.is_dir()
    }
    if actual_service_paths != expected_service_paths:
        raise RuntimeError(
            "unexpected Computer Use service layout: "
            f"expected {sorted(expected_service_paths)}, "
            f"found {sorted(actual_service_paths)}"
        )

    for relative, expected_distribution_matches in service_layout:
        service = package / relative
        executable = service / "Contents" / "MacOS" / "SkyComputerUseService"
        if not executable.is_file():
            raise RuntimeError(f"bundled Computer Use service was not found: {relative}")

        plist_path = service / "Contents" / "Info.plist"
        with plist_path.open("rb") as handle:
            info = plistlib.load(handle)
        info["CFBundleIdentifier"] = COMPUTER_USE_BUNDLE_IDENTIFIER
        info["CFBundleDisplayName"] = COMPUTER_USE_DISPLAY_NAME
        info["CFBundleName"] = COMPUTER_USE_DISPLAY_NAME
        for key in list(info):
            if key.startswith("SU"):
                del info[key]
        with plist_path.open("wb") as handle:
            plistlib.dump(info, handle, fmt=plistlib.FMT_BINARY, sort_keys=False)

        if team_identifier is None:
            continue
        binary = executable.read_bytes()
        replacement = arm64_swift_small_string(team_identifier)
        for original_team, description, expected_raw_matches in (
            (OPENAI_INTERNAL_TEAM_IDENTIFIER, "internal", 1),
            (
                OPENAI_DISTRIBUTION_TEAM_IDENTIFIER,
                "distribution",
                expected_distribution_matches,
            ),
        ):
            original = arm64_swift_small_string(original_team)
            match_count = binary.count(original)
            if match_count != 2:
                raise RuntimeError(
                    f"expected two Computer Use {description}-team checks in "
                    f"{relative}, found {match_count}; the official app layout may "
                    "have changed"
                )
            binary = binary.replace(original, replacement)

            raw_original = original_team.encode("ascii")
            raw_replacement = team_identifier.encode("ascii")
            raw_match_count = binary.count(raw_original)
            if raw_match_count != expected_raw_matches:
                raise RuntimeError(
                    f"expected {expected_raw_matches} Computer Use {description}-team "
                    f"constants in {relative}, found {raw_match_count}; the official "
                    "app layout may have changed"
                )
            binary = binary.replace(raw_original, raw_replacement)

        original_bundle_id = b"com.openai.codex\0"
        replacement_bundle_id = DESKTOP_BUNDLE_IDENTIFIER.encode("ascii") + b"\0"
        if len(replacement_bundle_id) != len(original_bundle_id):
            raise RuntimeError(
                "the independent bundle identifier must match the CUA identifier length"
            )
        if binary.count(original_bundle_id) != 1:
            raise RuntimeError(
                f"could not find the Computer Use production bundle ID in {relative}"
            )
        executable.write_bytes(binary.replace(original_bundle_id, replacement_bundle_id))


def patch_asar_computer_use_identity(
    extracted: Path,
    expected_replacements: int = UNTESTED_BUILD.asar_cua_identifier_replacements,
) -> None:
    """Keep desktop launch, temp-file, and service references on the new CUA ID."""
    replacements = 0
    for candidate in extracted.rglob("*"):
        if candidate.is_file() and not candidate.is_symlink():
            replacements += replace_same_length_identifier(
                candidate,
                OPENAI_COMPUTER_USE_BUNDLE_IDENTIFIER,
                COMPUTER_USE_BUNDLE_IDENTIFIER,
            )
    if replacements != expected_replacements:
        raise RuntimeError(
            "expected "
            f"{expected_replacements} Computer Use references "
            f"in app.asar, found {replacements}"
        )


def sign_native_code_tree(root: Path, identity: str) -> None:
    """Sign native modules before ASAR records their final sizes."""
    if not root.is_dir():
        return
    for candidate in root.rglob("*"):
        if not is_mach_o(candidate):
            continue
        run(
            [
                "codesign",
                "--force",
                "--sign",
                identity,
                "--timestamp=none",
                "--options",
                "runtime",
                str(candidate),
            ]
        )


TEAM_SCOPED_ENTITLEMENTS = (
    "com.apple.application-identifier",
    "com.apple.developer.aps-environment",
    "com.apple.developer.associated-domains",
    "com.apple.developer.team-identifier",
    "com.apple.developer.usernotifications.communication",
    "com.apple.security.application-groups",
    "keychain-access-groups",
)


def sanitized_runtime_entitlements(executable: Path) -> dict[str, object] | None:
    """Keep runtime capabilities while removing the official app's team grants."""
    result = subprocess.run(
        ["codesign", "--display", "--entitlements", ":-", str(executable)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if not result.stdout.strip():
        return None
    try:
        entitlements = plistlib.loads(result.stdout)
    except plistlib.InvalidFileException as error:
        raise RuntimeError(
            f"could not read signing entitlements from {executable}"
        ) from error
    if not isinstance(entitlements, dict):
        raise RuntimeError(f"invalid signing entitlements on {executable}")
    for key in TEAM_SCOPED_ENTITLEMENTS:
        entitlements.pop(key, None)
    return entitlements or None


AUTO_ENTITLEMENTS = object()


def sign_runtime_executable(
    executable: Path,
    identity: str,
    identifier: str | None = None,
    entitlements: dict[str, object] | None | object = AUTO_ENTITLEMENTS,
    runtime: bool = True,
) -> None:
    """Re-sign an embedded runtime without breaking JIT-backed processes."""
    if entitlements is AUTO_ENTITLEMENTS:
        entitlements = sanitized_runtime_entitlements(executable)
    command = [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--timestamp=none",
    ]
    if runtime:
        command.extend(("--options", "runtime"))
    if identifier is None:
        command.append("--preserve-metadata=identifier")
    else:
        command.extend(("--identifier", identifier))
    if entitlements is None:
        run([*command, str(executable)])
        return
    with tempfile.TemporaryDirectory(prefix=".codesign-entitlements-") as temporary:
        entitlements_path = Path(temporary) / "entitlements.plist"
        with entitlements_path.open("wb") as handle:
            plistlib.dump(
                entitlements,
                handle,
                fmt=plistlib.FMT_XML,
                sort_keys=True,
            )
        run([*command, "--entitlements", str(entitlements_path), str(executable)])


def bundle_main_executable(bundle: Path) -> Path | None:
    plist_path = bundle / "Contents" / "Info.plist"
    executable_root = bundle / "Contents" / "MacOS"
    if bundle.suffix == ".framework":
        plist_path = bundle / "Versions" / "Current" / "Resources" / "Info.plist"
        executable_root = bundle / "Versions" / "Current"
    if not plist_path.is_file():
        return None
    with plist_path.open("rb") as handle:
        executable_name = plistlib.load(handle).get("CFBundleExecutable")
    if not isinstance(executable_name, str) or executable_name == "":
        return None
    executable = executable_root / executable_name
    return executable if executable.is_file() else None


def sign_runtime_bundle(
    bundle: Path,
    identity: str,
    identifier: str | None = None,
    entitlements: dict[str, object] | None | object = AUTO_ENTITLEMENTS,
    runtime: bool = True,
) -> None:
    if entitlements is AUTO_ENTITLEMENTS:
        executable = bundle_main_executable(bundle)
        entitlements = (
            sanitized_runtime_entitlements(executable)
            if executable is not None
            else None
        )
    command = [
        "codesign",
        "--force",
        "--sign",
        identity,
        "--timestamp=none",
    ]
    if runtime:
        command.extend(("--options", "runtime"))
    if identifier is not None:
        command.extend(("--identifier", identifier))
    if entitlements is None:
        run([*command, str(bundle)])
        return
    with tempfile.TemporaryDirectory(prefix=".codesign-entitlements-") as temporary:
        entitlements_path = Path(temporary) / "entitlements.plist"
        with entitlements_path.open("wb") as handle:
            plistlib.dump(
                entitlements,
                handle,
                fmt=plistlib.FMT_XML,
                sort_keys=True,
            )
        run([*command, "--entitlements", str(entitlements_path), str(bundle)])


def capture_computer_use_entitlements(
    app: Path,
    service_layout: tuple[tuple[str, int], ...] = UNTESTED_BUILD.cua_service_layout,
) -> dict[Path, dict[str, object] | None]:
    package = computer_use_package(app)
    entitlements: dict[Path, dict[str, object] | None] = {}
    for relative, _ in service_layout:
        service = package / relative
        if not service.is_dir():
            raise RuntimeError(f"bundled Computer Use service was not found: {relative}")
        entitlements.update(
            {
                executable.relative_to(package): sanitized_runtime_entitlements(
                    executable
                )
                for executable in service.rglob("*")
                if is_mach_o(executable)
            }
        )
    return entitlements


def sign_computer_use_code(
    app: Path,
    identity: str,
    preserved_entitlements: dict[Path, dict[str, object] | None],
    service_layout: tuple[tuple[str, int], ...] = UNTESTED_BUILD.cua_service_layout,
) -> None:
    """Keep the Computer Use service and its callers on one signing team."""
    resources = app / "Contents" / "Resources"
    package = computer_use_package(app)
    for relative, _ in service_layout:
        service = package / relative
        if not service.is_dir():
            raise RuntimeError(f"bundled Computer Use service was not found: {relative}")

        for executable in sorted(
            (candidate for candidate in service.rglob("*") if is_mach_o(candidate)),
            key=lambda candidate: len(candidate.parts),
            reverse=True,
        ):
            executable_relative = executable.relative_to(package)
            sign_runtime_executable(
                executable,
                identity,
                entitlements=preserved_entitlements.get(executable_relative),
            )

        bundle_suffixes = {".app", ".appex", ".bundle", ".framework", ".xpc"}
        bundles = [
            candidate
            for candidate in service.rglob("*")
            if candidate.is_dir() and candidate.suffix in bundle_suffixes
        ]
        bundles.append(service)
        for bundle in sorted(
            set(bundles),
            key=lambda candidate: len(candidate.parts),
            reverse=True,
        ):
            identifier = (
                COMPUTER_USE_BUNDLE_IDENTIFIER if bundle == service else None
            )
            executable = bundle_main_executable(bundle)
            entitlements = (
                preserved_entitlements.get(executable.relative_to(package))
                if executable is not None
                else None
            )
            sign_runtime_bundle(bundle, identity, identifier, entitlements)
            run(["codesign", "--verify", "--deep", "--strict", str(bundle)])

    for executable_name in ("node", "node_repl"):
        executable = resources / "cua_node" / "bin" / executable_name
        sign_runtime_executable(executable, identity)
    sign_runtime_executable(
        app / "Contents" / "MacOS" / "ChatGPT",
        identity,
        OPENAI_DESKTOP_CODE_IDENTIFIER,
        runtime=False,
    )


def codex_cli_app(resources: Path) -> Path:
    """The packaged Codex CLI app whose `codex` executable the desktop launches."""
    return resources / "codex-cli" / "CodexCLI.app"


def codex_entrypoint(resources: Path) -> Path:
    return codex_cli_app(resources) / "Contents" / "MacOS" / "codex"


def validated_codex_runtime(source: Path, desktop_build: str) -> tuple[Path, str]:
    source = source.expanduser().resolve()
    info = plistlib.loads((source / "Contents" / "Info.plist").read_bytes())
    key = (info.get("CFBundleShortVersionString"), info.get("CFBundleVersion"))
    approved = SUPPORTED_CODEX_RUNTIMES.get(key)
    if approved is None:
        raise RuntimeError(f"unsupported Codex runtime source: {key}")
    resources = source / "Contents" / "Resources"
    executable = codex_entrypoint(resources)
    version, digest, desktop_builds = approved
    if desktop_build not in desktop_builds:
        raise RuntimeError(f"Codex runtime is not approved for desktop build {desktop_build}")
    if hashlib.sha256(executable.read_bytes()).hexdigest() != digest:
        raise RuntimeError("the Codex runtime executable hash is not approved")
    verify_signed_code(source, OPENAI_DESKTOP_CODE_IDENTIFIER, OPENAI_DISTRIBUTION_TEAM_IDENTIFIER)
    verify_signed_code(codex_cli_app(resources), "codex", OPENAI_DISTRIBUTION_TEAM_IDENTIFIER)
    if output([str(executable), "--version"]) != f"codex-cli {version}":
        raise RuntimeError("the Codex runtime version does not match its approved build")
    return resources / "codex-cli", version


def install_codex_runtime(runtime: Path, resources: Path) -> None:
    target = resources / "codex-cli"
    shutil.rmtree(target)
    run(["ditto", str(runtime), str(target)])


def sign_independent_app(
    app: Path,
    identity: str,
    team_identifier: str | None,
    expected_cua_replacements: int = UNTESTED_BUILD.cua_identifier_replacements,
    service_layout: tuple[tuple[str, int], ...] = UNTESTED_BUILD.cua_service_layout,
) -> None:
    """Apply one stable identity throughout the modified Electron bundle."""
    computer_use_entitlements = capture_computer_use_entitlements(app, service_layout)
    patch_computer_use_identity(
        app,
        team_identifier,
        expected_cua_replacements,
        service_layout,
    )
    sign_computer_use_code(app, identity, computer_use_entitlements, service_layout)
    resources = app / "Contents" / "Resources"
    # A re-sealed CLI app no longer matches its profile, so the official binary
    # keeps only the runtime entitlements it needs to run.
    (codex_cli_app(resources) / "Contents" / "embedded.provisionprofile").unlink(missing_ok=True)
    sign_runtime_executable(codex_entrypoint(resources).with_name("codex.real"), identity)
    run(["codesign", "--force", "--sign", identity, "--timestamp=none", str(codex_cli_app(resources))])
    run(
        [
            "codesign",
            "--force",
            "--sign",
            identity,
            "--timestamp=none",
            str(app),
        ]
    )


def load_or_create_token() -> str:
    DEFAULT_STATE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    DEFAULT_STATE_ROOT.chmod(0o700)
    token_path = DEFAULT_STATE_ROOT / "control-token"
    if token_path.exists():
        token = token_path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{64}", token) is None:
            raise RuntimeError(f"invalid control token at {token_path}")
        token_path.chmod(0o600)
        return token
    token = secrets.token_hex(32)
    descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(token)
    return token


def build_proxy(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            "go",
            "build",
            "-trimpath",
            "-ldflags=-s -w",
            "-o",
            str(destination),
            "./cmd/codex-mux",
        ],
        cwd=PROJECT_ROOT,
    )
    destination.chmod(destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def install_launcher(app: Path) -> None:
    """Pass Chromium its isolated profile before Electron's main process starts."""
    launcher = app / "Contents" / "MacOS" / "CodexSubscriptionRouterLauncher"
    run(
        [
            "xcrun",
            "clang",
            "-Os",
            "-Wall",
            "-Wextra",
            "-o",
            str(launcher),
            str(PROJECT_ROOT / "native" / "launcher.c"),
        ]
    )


def ensure_asar_tool() -> Path:
    asar = PROJECT_ROOT / "node_modules" / ".bin" / "asar"
    package_manifest = PROJECT_ROOT / "node_modules" / "@electron" / "asar" / "package.json"
    expected = json.loads(
        (PROJECT_ROOT / "package.json").read_text(encoding="utf-8")
    )["devDependencies"]["@electron/asar"]
    if not asar.exists() or not package_manifest.is_file():
        raise RuntimeError("run `npm ci --ignore-scripts` before patching")
    actual = json.loads(package_manifest.read_text(encoding="utf-8")).get("version")
    if actual != expected:
        raise RuntimeError(
            f"installed @electron/asar is {actual!r}, expected {expected!r}; "
            "run `npm ci --ignore-scripts`"
        )
    return asar


def replace_javascript_identifiers(source: str, replacements: dict[str, str]) -> str:
    """Retarget injected source to the minified imports in a supported build."""
    for original, replacement in replacements.items():
        pattern = rf"(?<![A-Za-z0-9_$]){re.escape(original)}(?![A-Za-z0-9_$])"
        source, count = re.subn(pattern, replacement, source)
        if count == 0:
            raise RuntimeError(
                f"could not retarget injected JavaScript identifier {original!r}"
            )
    return source


@dataclass(frozen=True)
class RendererBuild:
    """Anchors and minified identifiers of one official renderer layout.

    Every anchor must match exactly once so a build that moves any of them
    fails closed instead of producing a partially patched renderer. Pairs are
    (anchor, replacement).
    """

    marker: str
    data_anchor: str
    menu_identifiers: dict[str, str]
    menu_anchor: str
    settings_slot: tuple[str, str]
    settings_probes: tuple[str, ...]
    plugin_request_checks: tuple[str, ...]
    reset_query: tuple[str, str]
    reset_mutation: tuple[str, str]
    usage_modal: str
    usage_windows: str
    usage_header: tuple[str, str]
    profile_avatar: tuple[str, str]
    profile_name: tuple[str, str]
    profile_identity: tuple[str, str]
    plugin_scope: tuple[str, str]
    thread_identifiers: dict[str, str]
    thread_anchor: str
    thread_sections: tuple[str, str]
    composer_actions: tuple[str, ...]
    session_message: tuple[str, str]
    native_message: tuple[str, str]
    fork_titles: tuple[str, str]
    fork_identifiers: dict[str, str]
    # Unique probes name borrowed identifiers for the porter and patcher.
    identifier_probes: tuple[str, ...]
    usage_status: tuple[str, str]
    usage_export: str
    menu_jsx: str
    profile_query: tuple[str, str]
    fork_injection_anchor: str
    startup: tuple[str, str]
    plugin_request: tuple[str, str]
    profile_page_patches: tuple[tuple[str, str], ...] = ()


RENDERER_BUILD_25679 = RendererBuild(
    marker="(0,o.jsx)(tJ,{accountIcon:m,accountSwitcher:e2,additionalItems:i,displayName:x,showWorkspaceSettings:w,identityItems:_,isOverlayOpen:tv,onCloseMenu:tx,onCopyUserId:y,onLogOut:v,onOpenChatGptAnalytics:a,onOpenPersonalization:s,onOpenProfile:b,onOpenSettings:ot,onOpenWorkspaceSettings:l,profileTrailing:r,personalPlanLabel:C,onTogglePet:c,petShortcut:nj,settingsShortcut:nI,usageItems:I,workspaceInviteItem:ol})",
    data_anchor="class F{hostId;dispatchMessage;useHostRequestScheduler;getThreadAccess;getRequestRejection;requestClientId=(0,A.A)();appServerVersion=null;",
    menu_identifiers={
        "e7": "o",
        "kXc": "w",
        "Lo": "C.gh",
        "Q": "eg.u",
        "BW": "R.qf",
        "QLs": "$.w",
        "_H": "D.tJ",
        "CH": "D.ms",
        "jLa": "S.Dv",
        "lt": "n(\"irkb\").jE",
        "Rv": "n(\"Oj9r\").GD",
        "RD": "n(\"v7qY\")",
    },
    menu_anchor="function t2(e){var t;let n,a,s,h,Z,et,en,ew,ey,eL,eO,eP,eU,eD,eH,eG,eZ,eR,eB,eV,ez,eW,eJ,eq,eQ,e$,eX,eK,e1,e0,e2,e3,e6,e5,e4,e9,e8,e7,te,tt,tn,to,ti,ta,ts,tl,tr,tc,td,tu,tp=(0,i.c)(324),",
    settings_slot=(
        "function aH(){let e,t,a,s,i=(0,r.c)(7),o=(0,g.Ul)(S.ph);if(o){let t;i[1]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(aZ,{}),i[1]=t):t=i[1],e=t}else{let t;i[2]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(aY,{}),i[2]=t):t=i[2],e=t}return i[3]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(eV.s,{slug:\"general-settings\"}),i[3]=t):t=i[3],i[4]===Symbol.for(\"react.memo_cache_sentinel\")?(a=(0,n.jsx)(j.m,{name:\"toys\",children:(0,n.jsx)(t$,{})}),i[4]=a):a=i[4],i[5]!==e?(s=(0,n.jsxs)(eB.P,{title:t,children:[e,a]}),i[5]=e,i[6]=s):s=i[6],s}",
        "function aH(){let e,t,a,s,i=(0,r.c)(7),o=(0,g.Ul)(S.ph);if(o){let t;i[1]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(aZ,{}),i[1]=t):t=i[1],e=t}else{let t;i[2]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(aY,{}),i[2]=t):t=i[2],e=t}return i[3]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,n.jsx)(eV.s,{slug:\"general-settings\"}),i[3]=t):t=i[3],i[4]===Symbol.for(\"react.memo_cache_sentinel\")?(a=(0,n.jsx)(j.m,{name:\"toys\",children:(0,n.jsx)(t$,{})}),i[4]=a):a=i[4],i[5]!==e?(s=(0,n.jsxs)(eB.P,{title:t,children:[e,(0,n.jsx)(globalThis.CodexMuxSettings,{Group:P.X,Stack:B.t,Row:D.ic,Button:$.$,Switch:L.l}),a]}),i[5]=e,i[6]=s):s=i[6],s}",
    ),
    settings_probes=(
        "function U(){let e,t,a,s,i=(0,r.c)(9),o=(0,g.gh)(N.u),l=(0,b.A)(),c=(0,F.iK)(f.Szl.showEducationalTips);return i[0]===Symbol.for(\"react.memo_cache_sentinel\")?(e=(0,n.jsx)(x.A,{...W.showEducationalTips}),i[0]=e):e=i[0],i[1]!==o?(t=e=>{(0,F.gc)(o,f.Szl.showEducationalTips,e)},i[1]=o,i[2]=t):t=i[2],i[3]!==l?(a=l.formatMessage(W.showEducationalTips),i[3]=l,i[4]=a):a=i[4],i[5]!==c||i[6]!==t||i[7]!==a?(s=(0,n.jsx)(D.ic,{label:e,control:(0,n.jsx)(L.l,{checked:c,onChange:t,ariaLabel:a})}),i[5]=c,i[6]=t,i[7]=a,i[8]=s):s=i[8],s}",
        "(0,n.jsxs)(P.X,{id:\"notifications\",children:[k,(0,n.jsx)(P.X.Content,{children:(0,n.jsx)(B.t,{children:(0,n.jsx)(t0.I,{})})})]})",
        "(0,n.jsx)($.$,{color:\"ghost\",disabled:w,size:\"toolbar\",type:\"button\",onClick:d,children:u})",
    ),
    plugin_request_checks=(
        "listMcpServers(e,t){return function(e,t,n,r,i){",
        "u=e.sendRequest(\"mcpServerStatus/list\",n,a)",
    ),
    reset_query=(
        "function $(){let e,t=(0,r.c)(1);return(0,E.As)(),(0,p.Ul)(null),t[0]===Symbol.for(\"react.memo_cache_sentinel\")?(e={queryKey:[\"rate-limit-reset-credits\"],queryFn:K,select:Y,refetchInterval:w.D.ONE_MINUTE,staleTime:w.D.FIVE_SECONDS},t[0]=e):e=t[0],(0,i.I)(e)}",
        "function $(){(0,E.As)(),(0,p.Ul)(null);let e=window.__codexMuxResetAccountId;return(0,i.I)({queryKey:[\"rate-limit-reset-credits\",e??\"primary\"],queryFn:e?()=>codexMuxRateLimitResets(e):K,select:Y,refetchInterval:w.D.ONE_MINUTE,staleTime:w.D.FIVE_SECONDS})}",
    ),
    reset_mutation=(
        "function V(){let e,t=(0,r.c)(3),n=(0,s.jE)(),i=(0,T.B)();return t[0]!==i||t[1]!==n?(e={mutationFn:z,onSuccess:(e,t)=>{let{creditId:r}=t,a=e.code;if(\"reset\"===a||\"already_redeemed\"===a){let t=\"reset\"===e.code?e.credit?.id??r:r;n.setQueryData([\"rate-limit-reset-credits\"],e=>(function(e,t,n){if(null==e)return e;if(null==n)return\"reset\"===t?{...e,available_count:Math.max(e.available_count-1,0)}:e;let r=e.credits.find(e=>e.id===n);return null==r?e:{...e,available_count:\"available\"===r.status?Math.max(e.available_count-1,0):e.available_count,credits:e.credits.filter(e=>e.id!==n)}})(e,a,t))}Promise.all([i([\"rate-limit-status\"]),i([\"rate-limit-reset-credits\"])])}},t[0]=i,t[1]=n,t[2]=e):e=t[2],(0,o.n)(e)}",
        "function V(){let e,t=(0,r.c)(3),n=(0,s.jE)(),i=(0,T.B)();return t[0]!==i||t[1]!==n?(e={mutationFn:async codexMuxInput=>{const codexMuxId=window.__codexMuxResetAccountId;const codexMuxResult=await(codexMuxId?codexMuxConsumeRateLimitReset(codexMuxId,codexMuxInput):z(codexMuxInput));return{...codexMuxResult,codexMuxAccountId:codexMuxId??\"primary\"}},onSuccess:(e,t)=>{const codexMuxId=e.codexMuxAccountId;let{creditId:r}=t,a=e.code;if(\"reset\"===a||\"already_redeemed\"===a){let t=\"reset\"===e.code?e.credit?.id??r:r;n.setQueryData([\"rate-limit-reset-credits\",codexMuxId],e=>(function(e,t,n){if(null==e)return e;if(null==n)return\"reset\"===t?{...e,available_count:Math.max(e.available_count-1,0)}:e;let r=e.credits.find(e=>e.id===n);return null==r?e:{...e,available_count:\"available\"===r.status?Math.max(e.available_count-1,0):e.available_count,credits:e.credits.filter(e=>e.id!==n)}})(e,a,t))}Promise.all([i([\"rate-limit-status\"]),i([\"rate-limit-reset-credits\",codexMuxId])])}},t[0]=i,t[1]=n,t[2]=e):e=t[2],(0,o.n)(e)}",
    ),
    usage_modal="function et(e){let t,a,r,l,d=(0,s.c)(28),{defaultResetCreditsOpen:o,",
    usage_windows="let L=r;if(null!=R){let e;return d[7]!==j",
    usage_header=(
        "S[41]===Symbol.for(\"react.memo_cache_sentinel\")?(b=(0,i.jsx)(O.OO,{children:(0,i.jsx)(O.c7,{title:(0,i.jsx)(N.L3,{asChild:!0,children:(0,i.jsx)(\"h2\",{className:\"m-0\",children:(0,i.jsx)(o.A,{id:\"codex.rateLimitResetPromptModal.usageTrackingHeading\",defaultMessage:\"Usage\",description:\"Heading for the Codex usage limit modal\"})})})})}),S[41]=b):b=S[41]",
        "b=(0,i.jsxs)(O.OO,{children:[(0,i.jsx)(O.c7,{title:(0,i.jsx)(N.L3,{asChild:!0,children:(0,i.jsx)(\"h2\",{className:\"m-0\",children:(0,i.jsx)(o.A,{id:\"codex.rateLimitResetPromptModal.usageTrackingHeading\",defaultMessage:\"Usage\",description:\"Heading for the Codex usage limit modal\"})})})}),window.__codexMuxResetAccountSelector??null]})",
    ),
    profile_avatar=(
        "avatar:(0,l.jsxs)(\"div\",{className:\"relative z-10\",children:[(0,l.jsxs)(\"div\",{\"aria-disabled\":iE,\"data-profile-sticker-photo\":!0,\"data-sticker-ui\":tS&&tw?\"\":void 0,onPointerEnter:e=>t9(!iE&&\"touch\"!==e.pointerType),onPointerLeave:()=>t9(!1),onPointerCancel:()=>t9(!1),className:(0,d.A)(\"group relative flex rounded-full outline-none\",",
        "avatar:(0,l.jsxs)(\"div\",{className:\"relative z-10\",children:[e9?.is_self?(globalThis.CodexMuxProfileAvatarStack?.({onSelect:()=>eO.refetch()})??null):null,(0,l.jsxs)(\"div\",{\"aria-disabled\":iE,\"data-profile-sticker-photo\":!0,\"data-sticker-ui\":tS&&tw?\"\":void 0,onPointerEnter:e=>t9(!iE&&\"touch\"!==e.pointerType),onPointerLeave:()=>t9(!1),onPointerCancel:()=>t9(!1),className:(0,d.A)(e9?.is_self&&globalThis.CodexMuxProfileAvatarStack?\"hidden\":\"group relative flex rounded-full outline-none\",",
    ),
    profile_name=(
        "displayName:(0,l.jsx)(\"span\",{className:\"block\",\"data-profile-sticker-exclusion\":!0,children:i0})",
        "displayName:(0,l.jsx)(\"span\",{className:\"block\",\"data-profile-sticker-exclusion\":!0,children:e9?.codexMuxIdentity&&!tS?(globalThis.__codexMuxSelectedProfileAccountId?e9.codexMuxIdentity.display_name??null:null):i0})",
    ),
    profile_identity=(
        ",username:i9}),lh=e0&&",
        ",username:e9?.codexMuxIdentity&&!tS?(globalThis.__codexMuxSelectedProfileAccountId&&e9.codexMuxIdentity.username?`@${e9.codexMuxIdentity.username}`:null):i9}),lh=e0&&",
    ),
    plugin_scope=(
        "(w=(0,a.jsx)(er.P,{title:x,subtitle:b,action:M,children:z})",
        "(w=(0,a.jsx)(er.P,{title:x,subtitle:b,action:M,children:[globalThis.CodexMuxPluginScope?.()??null,z]})",
    ),
    thread_identifiers={
        "K": "D.x",
    },
    thread_anchor="function lN(e){let t,n=(0,a.c)(4),{onOpenPullRequestSidePanel:o,onForceShow:i,registerEnvironmentActionCommands:c}=e,",
    thread_sections=(
        "(x=(0,r.jsxs)(r.Fragment,{children:[c,d,u,m,h,p,g,v]}),P[29]=h",
        "(x=(0,r.jsxs)(r.Fragment,{children:[c,d,u,m,h,p,(0,r.jsx)(CodexMuxThreadSubscription,{}),g,v]}),P[29]=h",
    ),
    composer_actions=(
        "(0,o.jsxs)(k.r.FooterActions,{ref:er,spacing:\"none\",children:[$,null!=ee?(0,o.jsx)(\"div\",{className:\"ms-2 flex items-center\",children:ee}):null]})",
    ),
    session_message=(
        "case\"user-message\":{let e,s,c,u,h,g,x,v,y,k,M,R,E,D,F,O,U,H,V,Q,K;B[30]!==es?",
        "case\"user-message\":{{let codexMuxCard=globalThis.codexMuxSessionMessage(Z,{conversationId:es,cwd:eh,hostId:ef,compactActions:tx},codexMuxNativeMessage);if(codexMuxCard)return codexMuxCard;}let e,s,c,u,h,g,x,v,y,k,M,R,E,D,F,O,U,H,V,Q,K;B[30]!==es?",
    ),
    # The turn renderer shadows J twice (a prop, then a block `let J`), so the card gets a module alias.
    native_message=(
        "K=n(\"on57\");function J(e){let t,",
        "K=n(\"on57\"),codexMuxNativeMessage=J;function J(e){let t,",
    ),
    fork_titles=(
        "function({scope:e,dispatchMessageFromView:t,manager:n,readLatestImageEditTurnState:i}){let s,o;if(null==e)return;",
        "function({scope:e,dispatchMessageFromView:t,manager:n,readLatestImageEditTurnState:i}){let s,o;if(null==e)return;codexMuxForkTitles(e,n);",
    ),
    fork_identifiers={
        "CODEX_MUX_SERVICES": "A.appServices",
        "codexMuxConversationTurns": "n(\"tgom\").tv",
        "codexMuxTurnWithId": "((e,t)=>e==null?null:n(\"tgom\").tv(e).find(v=>v.turnId===t)??null)",
        "codexMuxRememberDescription": "n(\"IBLs\").X",
    },
    identifier_probes=(
        "n3=(0,S.Dv)(tm?.profileIdentity?.profileImageUrl??null)",
        "(0,R.qf)(t_,$.w,{defaultResetCreditsOpen:!0,",
        "t_=(0,C.gh)(eg.u),ty=(0,C.Ul)(I.ph)",
        "(0,o.jsx)(D.ms.Separator,{}),tp[280]=e6.length",
        "(0,o.jsx)(D.tJ,{leftIconAsset:c.$,disabled:!0,children:(0,o.jsx)(y.A,{id:\"codex.profileDropdown.apiKeyAuth\"",
        "(0,a.jsx)(J,{accentColor:l,conversationId:x,label:u,message:b,sentAtMs:w,cwd:j,hostId:C,compactActions:I,onLabelClick:p})",
        "(0,r.jsx)(D.x.Section,{sectionKey:\"triggers\",title:t,",
        "tgom(e,t,n){n.d(t,{DI:()=>s,tv:()=>a,IO:()=>o});let r=new WeakMap;function i(e){let t=r.get(e);if(null!=t)return t;let n=e.islands.flatMap(t=>t.entries.map(t=>e.entitiesByKey[t.value]));return r.set(e,n),n}function a(e){return e.turnHistory?.kind===\"canonical\"?i(e.turnHistory.history):e.turns}function s(e){var t;if(null==e||!a(e).every(e=>null!=e&&e.itemsPagination?.hasLoadedOldest!==!1))return null;if(e.turnHistory?.kind===\"canonical\"){let{history:t}=e.turnHistory;if(t.isComplete&&1===t.islands.length)return i(t)}return\"resumed\"===(t=e).resumeState&&(t.turnHistory?.kind===\"canonical\"?t.turnsPagination?.hasLoadedOldest===!0:t.turnsPagination?.hasLoadedOldest??!0)?e.turns:null}function o(e){return\"needs_resume\"!==e.resumeState||e.turnHistory?.kind===\"canonical\"?null:e.turns}}",
        "IBLs(e,t,n){var r=n(\"kpIY\"),i=n(\"Nwp9\");let a=\"thread-descriptions-v1\",s=(0,i.m3)(a,{});n.d(t,{},{V:function(e,t){return e.get(s)[t]??null},X:function(e,t,n){let i={...(0,r.TB)(a,{}),[t]:n};(0,r.jx)(a,i),e.set(s,i)}})}",
        "if(A.appServices?.executionPaths!=null)return(0,S.P)(A.appServices.executionPaths.readCodexHome(e))",
        "{page:e9,profileDetails:te,isLoading:tt,isError:tr,error:ta}=eO;",
        "async()=>(await Promise.all([n.e(543449),n.e(904485),n.e(851321),n.e(18538)]).then(n.bind(n,\"ox6k\"))).ProfileDropdownItems",
        "if(null!=Z.automationTitle){let e,t;return B[33]===Symbol.for(\"react.memo_cache_sentinel\")?(e=(0,a.jsx)(N.m,{speaker:\"user\"}),B[33]=e):e=B[33],B[34]!==tx||B[35]!==es||B[36]!==eh||B[37]!==ef||B[38]!==Z.message||B[39]!==Z.sentAtMs?(t=(0,a.jsxs)(a.Fragment,{children:[e,(0,a.jsx)(eJ,{conversationId:es,message:Z.message,sentAtMs:Z.sentAtMs,cwd:eh,hostId:ef,compactActions:tx})",
        "irkb(e,t,r){var n=r(\"zd8w\"),i=r(\"ABep\"),o=n.createContext(void 0);r.d(t,{},{Ht:({client:e,children:t})=>(n.useEffect(()=>(e.mount(),()=>{e.unmount()}),[e]),(0,i.jsx)(o.Provider,{value:e,children:t})),jE:e=>{let t=n.useContext(o);if(e)return e;if(!t)throw Error(\"No QueryClient set, use QueryClientProvider to set one\");return t},v4:o})}",
        "let y=(0,i.z8)(\"RouteScope\",{key:T,parent:g.l7,retain:{max:20}})",
        "v7qY(e,n,t){!function e(){if(\"u\">typeof __REACT_DEVTOOLS_GLOBAL_HOOK__&&\"function\"==typeof __REACT_DEVTOOLS_GLOBAL_HOOK__.checkDCE)try{__REACT_DEVTOOLS_GLOBAL_HOOK__.checkDCE(e)}catch(e){console.error(e)}}(),e.exports=t(\"Ji1y\")}",
        "n.createPortal=function(e,n){var t=2<arguments.length&&void 0!==arguments[2]?arguments[2]:null;if(!n||1!==n.nodeType&&9!==n.nodeType&&11!==n.nodeType)throw Error(l(299));return function(e,n,t){var r=3<arguments.length&&void 0!==arguments[3]?arguments[3]:null;return{$$typeof:i,key:null==r?null:\"\"+r,children:e,containerInfo:n,implementation:t}}(e,n,null,t)},n.flushSync=",
        "n3=(0,S.Dv)(tm?.profileIdentity?.profileImageUrl??null),[n6,n5]=(0,w.useState)(null)",
    ),
    usage_status=(
        "async function w(e,{cause:t=\"unknown\",additionalHeaders:n,expectedIdentity:r,onResponseHeaders:i,signal:a}){try{a?.throwIfAborted(),\"push\"===e.get(v.n0).transport&&(0,_.z4)(e,\"function\"==typeof t?t():t,(0,_.Rr)(e.get(v.y8)));let s=await f.CodexRequest.safeGet(\"/wham/usage\",{additionalHeaders:{\"OAI-App-Brand\":l.C.toLowerCase(),\"x-openai-codex-pricing-chooser\":\"1\",...n,...null==r?{}:{[o.zBc]:r.accountId}},expectedIdentity:r,onResponseHeaders:i,signal:a});return(0,g.M)(s)}catch(e){if(e instanceof m.fk&&[401,403,404].includes(e.status))return null;throw e}}",
        "async function w(e,{cause:t=\"unknown\",additionalHeaders:n,expectedIdentity:r,onResponseHeaders:i,signal:a}){try{a?.throwIfAborted(),\"push\"===e.get(v.n0).transport&&(0,_.z4)(e,\"function\"==typeof t?t():t,(0,_.Rr)(e.get(v.y8)));let s=await f.CodexRequest.safeGet(\"/wham/usage\",{additionalHeaders:{\"OAI-App-Brand\":l.C.toLowerCase(),\"x-openai-codex-pricing-chooser\":\"1\",...n,...null==r?{}:{[o.zBc]:r.accountId}},expectedIdentity:r,onResponseHeaders:i,signal:a});return(0,g.M)(await codexMuxFilterUsageStatus(s))}catch(e){if(e instanceof m.fk&&[401,403,404].includes(e.status))return null;throw e}}",
    ),
    usage_export="a.d(t,{RateLimitResetModal:()=>es})",
    menu_jsx="o",
    profile_query=(
        "let e=await h.CodexRequest.safeGet(\"/wham/profiles/me\")",
        "let e=await codexMuxProfileData(globalThis.__codexMuxSelectedProfileAccountId??null)",
    ),
    fork_injection_anchor="var r=n(\"V7mA\"),i=n(\"zTeN\"),a=n(\"DBCl\"),s=n(\"hms3\"),",
    startup=(
        "]).then(o.bind(o,\"bREQ\"));return e()})().then(e=>c.render(e))",
        "]).then(o.bind(o,\"bREQ\"));await Promise.all([o.e(543449),o.e(904485),o.e(851321),o.e(18538)]).then(o.bind(o,\"ox6k\"));return e()})().then(e=>c.render(e))",
    ),
    plugin_request=(
        "async sendRequest(e,t,n){if(null==this.dispatchMessage)throw Error(\"AppServerRequestClient is missing a message dispatcher\");return\"config/read\"===e?",
        "async sendRequest(e,t,n){if(null==this.dispatchMessage)throw Error(\"AppServerRequestClient is missing a message dispatcher\");t=codexMuxScopePluginRequest(e,t);return\"config/read\"===e?",
    ),
    profile_page_patches=(
        (
            "let r=await (null==n?s.Request.safeGet(\"/profiles/me/page\",{...d&&{parameters:{query:{include_search_visibility:!0}}},signal:t,additionalHeaders:{\"ChatGPT-Account-ID\":e}}):s.Request.safeGet(\"/profiles/{username}/page\",{parameters:{path:{username:n},query:{personal:a,...d&&{include_search_visibility:!0},workspace_slug:a?void 0:u}},signal:t,expectedErrorStatuses:[403,404],additionalHeaders:{\"ChatGPT-Account-ID\":e}}));return t.aborted||l?.(\"success\",r.is_self?\"self\":\"other\"),r",
            "let r=await (null==n?s.Request.safeGet(\"/profiles/me/page\",{...d&&{parameters:{query:{include_search_visibility:!0}}},signal:t,additionalHeaders:{\"ChatGPT-Account-ID\":e}}):s.Request.safeGet(\"/profiles/{username}/page\",{parameters:{path:{username:n},query:{personal:a,...d&&{include_search_visibility:!0},workspace_slug:a?void 0:u}},signal:t,expectedErrorStatuses:[403,404],additionalHeaders:{\"ChatGPT-Account-ID\":e}}));return t.aborted||l?.(\"success\",r.is_self?\"self\":\"other\"),await codexMuxProfilePageData(r)",
        ),
        (
            "function d(e){return null==e?void 0:{tokens:e.map(e=>({date:e.start_date,credits:e.tokens})),chats:e.map(e=>({date:e.start_date,credits:e.chat_turns}))}}",
            "function d(e){return null==e?void 0:{tokens:e.map(e=>({date:e.start_date,credits:e.tokens})),chats:e.every(e=>typeof e.chat_turns===\"number\")?e.map(e=>({date:e.start_date,credits:e.chat_turns})):void 0}}",
        ),
    ),
)

RENDERER_BUILD_25894 = RENDERER_BUILD_25679

RENDERER_BUILD_26605 = replace(
    RENDERER_BUILD_25679,
    marker="(0,o.jsx)(tX,{accountIcon:m,accountSwitcher:te,additionalItems:i,displayName:x,showWorkspaceSettings:_,identityItems:y,isOverlayOpen:tM,onCloseMenu:tj,onCopyUserId:w,logoutItem:b,onOpenChatGptAnalytics:a,onOpenPersonalization:l,onOpenProfile:v,onOpenSettings:od,onOpenWorkspaceSettings:s,profileTrailing:r,personalPlanLabel:C,onTogglePet:c,petShortcut:nE,settingsShortcut:nP,usageItems:A,workspaceInviteItem:o_})",
    menu_anchor="function t7(e){var t;let n,a,l,h,b,B,ei,ea,eb,eA,eE,eD,eR,eZ,eG,eF,eB,eV,ez,eJ,eY,eq,eQ,eK,eX,e1,e0,e3,e6,e4,e5,e9,e8,e7,te,tt,tn,to,ti,ta,tl,ts,tr,tc,td,tu,tp,th,tm,tf,tg,tC,tx,t_,ty=(0,i.c)(346),",
    menu_identifiers={
        "e7": "o",
        "kXc": "w",
        "Lo": "x.gh",
        "Q": "e_.u",
        "BW": "V.qf",
        "QLs": "ee.w",
        "_H": "Z.tJ",
        "CH": "Z.ms",
        "jLa": "O.Dv",
        "lt": "n(\"irkb\").jE",
        "Rv": "n(\"Oj9r\").GD",
        "RD": "n(\"v7qY\")",
    },
    settings_slot=(
        "function aH(){let e,t,a,n,i=(0,r.c)(7),o=(0,g.Ul)(A.ph);if(o){let t;i[1]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(aq,{}),i[1]=t):t=i[1],e=t}else{let t;i[2]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(aY,{}),i[2]=t):t=i[2],e=t}return i[3]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(eH.s,{slug:\"general-settings\"}),i[3]=t):t=i[3],i[4]===Symbol.for(\"react.memo_cache_sentinel\")?(a=(0,s.jsx)(j.m,{name:\"toys\",children:(0,s.jsx)(tX,{})}),i[4]=a):a=i[4],i[5]!==e?(n=(0,s.jsxs)(eG.P,{title:t,children:[e,a]}),i[5]=e,i[6]=n):n=i[6],n}",
        "function aH(){let e,t,a,n,i=(0,r.c)(7),o=(0,g.Ul)(A.ph);if(o){let t;i[1]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(aq,{}),i[1]=t):t=i[1],e=t}else{let t;i[2]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(aY,{}),i[2]=t):t=i[2],e=t}return i[3]===Symbol.for(\"react.memo_cache_sentinel\")?(t=(0,s.jsx)(eH.s,{slug:\"general-settings\"}),i[3]=t):t=i[3],i[4]===Symbol.for(\"react.memo_cache_sentinel\")?(a=(0,s.jsx)(j.m,{name:\"toys\",children:(0,s.jsx)(tX,{})}),i[4]=a):a=i[4],i[5]!==e?(n=(0,s.jsxs)(eG.P,{title:t,children:[e,(0,s.jsx)(globalThis.CodexMuxSettings,{Group:P.X,Stack:B.t,Row:D.ic,Button:X.$,Switch:N.l}),a]}),i[5]=e,i[6]=n):n=i[6],n}",
    ),
    settings_probes=(
        "function z(){let e,t,a,n,i=(0,r.c)(9),o=(0,g.gh)(L.u),l=(0,y.A)(),c=(0,F.iK)(m.Szl.showEducationalTips);return i[0]===Symbol.for(\"react.memo_cache_sentinel\")?(e=(0,s.jsx)(x.A,{...U.showEducationalTips}),i[0]=e):e=i[0],i[1]!==o?(t=e=>{(0,F.gc)(o,m.Szl.showEducationalTips,e)},i[1]=o,i[2]=t):t=i[2],i[3]!==l?(a=l.formatMessage(U.showEducationalTips),i[3]=l,i[4]=a):a=i[4],i[5]!==c||i[6]!==t||i[7]!==a?(n=(0,s.jsx)(D.ic,{label:e,control:(0,s.jsx)(N.l,{checked:c,onChange:t,ariaLabel:a})}),i[5]=c,i[6]=t,i[7]=a,i[8]=n):n=i[8],n}",
        "(0,s.jsxs)(P.X,{id:\"notifications\",children:[k,(0,s.jsx)(P.X.Content,{children:(0,s.jsx)(B.t,{children:(0,s.jsx)(t0.I,{})})})]})",
        "(0,s.jsx)(X.$,{color:\"ghost\",disabled:w,size:\"toolbar\",type:\"button\",onClick:d,children:u})",
    ),
    reset_query=(
        "function $(){let e,t=(0,r.c)(1);return(0,E.As)(),(0,p.Ul)(null),t[0]===Symbol.for(\"react.memo_cache_sentinel\")?(e={queryKey:[\"rate-limit-reset-credits\"],queryFn:K,select:V,refetchInterval:w.D.ONE_MINUTE,staleTime:w.D.FIVE_SECONDS},t[0]=e):e=t[0],(0,i.I)(e)}",
        "function $(){(0,E.As)(),(0,p.Ul)(null);let e=window.__codexMuxResetAccountId;return(0,i.I)({queryKey:[\"rate-limit-reset-credits\",e??\"primary\"],queryFn:e?()=>codexMuxRateLimitResets(e):K,select:V,refetchInterval:w.D.ONE_MINUTE,staleTime:w.D.FIVE_SECONDS})}",
    ),
    reset_mutation=(
        "function Y(){let e,t=(0,r.c)(3),n=(0,s.jE)(),i=(0,T.B)();return t[0]!==i||t[1]!==n?(e={mutationFn:z,onSuccess:(e,t)=>{let{creditId:r}=t,a=e.code;if(\"reset\"===a||\"already_redeemed\"===a){let t=\"reset\"===e.code?e.credit?.id??r:r;n.setQueryData([\"rate-limit-reset-credits\"],e=>(function(e,t,n){if(null==e)return e;if(null==n)return\"reset\"===t?{...e,available_count:Math.max(e.available_count-1,0)}:e;let r=e.credits.find(e=>e.id===n);return null==r?e:{...e,available_count:\"available\"===r.status?Math.max(e.available_count-1,0):e.available_count,credits:e.credits.filter(e=>e.id!==n)}})(e,a,t))}Promise.all([i([\"rate-limit-status\"]),i([\"rate-limit-reset-credits\"])])}},t[0]=i,t[1]=n,t[2]=e):e=t[2],(0,o.n)(e)}",
        "function Y(){let e,t=(0,r.c)(3),n=(0,s.jE)(),i=(0,T.B)();return t[0]!==i||t[1]!==n?(e={mutationFn:async codexMuxInput=>{const codexMuxId=window.__codexMuxResetAccountId;const codexMuxResult=await(codexMuxId?codexMuxConsumeRateLimitReset(codexMuxId,codexMuxInput):z(codexMuxInput));return{...codexMuxResult,codexMuxAccountId:codexMuxId??\"primary\"}},onSuccess:(e,t)=>{const codexMuxId=e.codexMuxAccountId;let{creditId:r}=t,a=e.code;if(\"reset\"===a||\"already_redeemed\"===a){let t=\"reset\"===e.code?e.credit?.id??r:r;n.setQueryData([\"rate-limit-reset-credits\",codexMuxId],e=>(function(e,t,n){if(null==e)return e;if(null==n)return\"reset\"===t?{...e,available_count:Math.max(e.available_count-1,0)}:e;let r=e.credits.find(e=>e.id===n);return null==r?e:{...e,available_count:\"available\"===r.status?Math.max(e.available_count-1,0):e.available_count,credits:e.credits.filter(e=>e.id!==n)}})(e,a,t))}Promise.all([i([\"rate-limit-status\"]),i([\"rate-limit-reset-credits\",codexMuxId])])}},t[0]=i,t[1]=n,t[2]=e):e=t[2],(0,o.n)(e)}",
    ),
    usage_modal="function et(e){let t,a,r,l,d=(0,s.c)(29),{defaultResetCreditsOpen:o,",
    usage_windows="let A=r;if(null!=R){let e;return d[8]!==j",
    usage_header=(
        "E[41]===Symbol.for(\"react.memo_cache_sentinel\")?(b=(0,i.jsx)(k.OO,{children:(0,i.jsx)(k.c7,{title:(0,i.jsx)(N.L3,{asChild:!0,children:(0,i.jsx)(\"h2\",{className:\"m-0\",children:(0,i.jsx)(o.A,{id:\"codex.rateLimitResetPromptModal.usageTrackingHeading\",defaultMessage:\"Usage\",description:\"Heading for the Codex usage limit modal\"})})})})}),E[41]=b):b=E[41]",
        "b=(0,i.jsxs)(k.OO,{children:[(0,i.jsx)(k.c7,{title:(0,i.jsx)(N.L3,{asChild:!0,children:(0,i.jsx)(\"h2\",{className:\"m-0\",children:(0,i.jsx)(o.A,{id:\"codex.rateLimitResetPromptModal.usageTrackingHeading\",defaultMessage:\"Usage\",description:\"Heading for the Codex usage limit modal\"})})})}),window.__codexMuxResetAccountSelector??null]})",
    ),
    profile_avatar=(
        "avatar:(0,l.jsxs)(\"div\",{className:\"relative z-10\",children:[(0,l.jsxs)(\"div\",{\"aria-disabled\":i0,\"data-profile-sticker-photo\":!0,\"data-sticker-ui\":tJ&&tq?\"\":void 0,onPointerEnter:e=>iN(!i0&&\"touch\"!==e.pointerType),onPointerLeave:()=>iN(!1),onPointerCancel:()=>iN(!1),className:(0,d.A)(\"group relative flex rounded-full outline-none\",",
        "avatar:(0,l.jsxs)(\"div\",{className:\"relative z-10\",children:[tP?.is_self?(globalThis.CodexMuxProfileAvatarStack?.({onSelect:()=>td.refetch()})??null):null,(0,l.jsxs)(\"div\",{\"aria-disabled\":i0,\"data-profile-sticker-photo\":!0,\"data-sticker-ui\":tJ&&tq?\"\":void 0,onPointerEnter:e=>iN(!i0&&\"touch\"!==e.pointerType),onPointerLeave:()=>iN(!1),onPointerCancel:()=>iN(!1),className:(0,d.A)(tP?.is_self&&globalThis.CodexMuxProfileAvatarStack?\"hidden\":\"group relative flex rounded-full outline-none\",",
    ),
    profile_name=(
        "displayName:(0,l.jsx)(\"span\",{className:\"block\",\"data-profile-sticker-exclusion\":!0,children:lk})",
        "displayName:(0,l.jsx)(\"span\",{className:\"block\",\"data-profile-sticker-exclusion\":!0,children:tP?.codexMuxIdentity&&!tJ?(globalThis.__codexMuxSelectedProfileAccountId?tP.codexMuxIdentity.display_name??null:null):lk})",
    ),
    profile_identity=(
        ",username:lA}),eZ[221]=tz",
        ",username:tP?.codexMuxIdentity&&!tJ?(globalThis.__codexMuxSelectedProfileAccountId&&tP.codexMuxIdentity.username?\"@\"+tP.codexMuxIdentity.username:null):lA}),eZ[221]=tz",
    ),
    thread_identifiers={
        "K": "L.x",
    },
    thread_anchor="function sD(e){let t,n=(0,a.c)(4),{onOpenPullRequestSidePanel:o,onForceShow:i,registerEnvironmentActionCommands:c}=e,",
    session_message=(
        "case\"user-message\":{let e,s,c,u,m,f,x,v,y,w,b,S,N,T,D,O,U,B,z,q,$,Z;W[30]!==eo?",
        "case\"user-message\":{{let codexMuxCard=globalThis.codexMuxSessionMessage(J,{conversationId:eo,cwd:ex,hostId:ev,compactActions:tC},codexMuxNativeMessage);if(codexMuxCard)return codexMuxCard;}let e,s,c,u,m,f,x,v,y,w,b,S,N,T,D,O,U,B,z,q,$,Z;W[30]!==eo?",
    ),
    native_message=(
        "X=n(\"on57\");function ee(e){let t,",
        "X=n(\"on57\"),codexMuxNativeMessage=ee;function ee(e){let t,",
    ),
    fork_identifiers={
        "CODEX_MUX_SERVICES": "C.appServices",
        "codexMuxConversationTurns": "n(\"tgom\").tv",
        "codexMuxTurnWithId": "((e,t)=>e==null?null:n(\"tgom\").tv(e).find(v=>v.turnId===t)??null)",
        "codexMuxRememberDescription": "n(\"IBLs\").X",
    },
    identifier_probes=(
        "on=(0,O.Dv)(tb?.profileIdentity?.profileImageUrl??null)",
        "(0,V.qf)(tT,ee.w,{defaultResetCreditsOpen:!0,",
        "tT=(0,x.gh)(e_.u),tS=(0,x.Ul)(T.ph)",
        "(0,o.jsx)(Z.ms.Separator,{}),ty[304]=tn.length",
        "(0,o.jsx)(Z.tJ,{leftIconAsset:d.$,disabled:!0,children:(0,o.jsx)(A.A,{id:\"codex.profileDropdown.apiKeyAuth\"",
        "(0,a.jsx)(ee,{accentColor:l,conversationId:x,label:u,message:w,sentAtMs:b,cwd:C,hostId:j,compactActions:I,onLabelClick:m})",
        "(0,r.jsx)(L.x.Section,{sectionKey:\"triggers\",title:t,",
        "tgom(e,t,n){n.d(t,{DI:()=>s,tv:()=>a,IO:()=>o});let r=new WeakMap;function i(e){let t=r.get(e);if(null!=t)return t;let n=e.islands.flatMap(t=>t.entries.map(t=>e.entitiesByKey[t.value]));return r.set(e,n),n}function a(e){return e.turnHistory?.kind===\"canonical\"?i(e.turnHistory.history):e.turns}function s(e){var t;if(null==e||!a(e).every(e=>null!=e&&e.itemsPagination?.hasLoadedOldest!==!1))return null;if(e.turnHistory?.kind===\"canonical\"){let{history:t}=e.turnHistory;if(t.isComplete&&1===t.islands.length)return i(t)}return\"resumed\"===(t=e).resumeState&&(t.turnHistory?.kind===\"canonical\"?t.turnsPagination?.hasLoadedOldest===!0:t.turnsPagination?.hasLoadedOldest??!0)?e.turns:null}function o(e){return\"needs_resume\"!==e.resumeState||e.turnHistory?.kind===\"canonical\"?null:e.turns}}",
        "IBLs(e,t,n){var r=n(\"kpIY\"),i=n(\"Nwp9\");let a=\"thread-descriptions-v1\",s=(0,i.m3)(a,{});n.d(t,{},{V:function(e,t){return e.get(s)[t]??null},X:function(e,t,n){let i={...(0,r.TB)(a,{}),[t]:n};(0,r.jx)(a,i),e.set(s,i)}})}",
        "if(C.appServices?.executionPaths!=null)return(0,T.P)(C.appServices.executionPaths.readCodexHome(e))",
        "{page:tP,profileDetails:tI,isLoading:tM,isError:tT,error:tN}=td;",
        "async()=>(await Promise.all([n.e(543449),n.e(904485),n.e(851321),n.e(62425)]).then(n.bind(n,\"NyjU\"))).ProfileDropdownItems",
        "if(null!=J.automationTitle){let e,t;return W[33]===Symbol.for(\"react.memo_cache_sentinel\")?(e=(0,a.jsx)(R.m,{speaker:\"user\"}),W[33]=e):e=W[33],W[34]!==tC||W[35]!==eo||W[36]!==ex||W[37]!==ev||W[38]!==J.message||W[39]!==J.sentAtMs?(t=(0,a.jsxs)(a.Fragment,{children:[e,(0,a.jsx)(eX,{conversationId:eo,message:J.message,sentAtMs:J.sentAtMs,cwd:ex,hostId:ev,compactActions:tC})",
        "irkb(e,t,r){var n=r(\"zd8w\"),i=r(\"ABep\"),o=n.createContext(void 0);r.d(t,{},{Ht:({client:e,children:t})=>(n.useEffect(()=>(e.mount(),()=>{e.unmount()}),[e]),(0,i.jsx)(o.Provider,{value:e,children:t})),jE:e=>{let t=n.useContext(o);if(e)return e;if(!t)throw Error(\"No QueryClient set, use QueryClientProvider to set one\");return t},v4:o})}",
        "let y=(0,i.z8)(\"RouteScope\",{key:T,parent:_.l7,retain:{max:20}})",
        "v7qY(e,n,t){!function e(){if(\"u\">typeof __REACT_DEVTOOLS_GLOBAL_HOOK__&&\"function\"==typeof __REACT_DEVTOOLS_GLOBAL_HOOK__.checkDCE)try{__REACT_DEVTOOLS_GLOBAL_HOOK__.checkDCE(e)}catch(e){console.error(e)}}(),e.exports=t(\"Ji1y\")}",
        "n.createPortal=function(e,n){var t=2<arguments.length&&void 0!==arguments[2]?arguments[2]:null;if(!n||1!==n.nodeType&&9!==n.nodeType&&11!==n.nodeType)throw Error(l(299));return function(e,n,t){var r=3<arguments.length&&void 0!==arguments[3]?arguments[3]:null;return{$$typeof:i,key:null==r?null:\"\"+r,children:e,containerInfo:n,implementation:t}}(e,n,null,t)},n.flushSync=",
        "on=(0,O.Dv)(tb?.profileIdentity?.profileImageUrl??null),[oo,oi]=(0,w.useState)(null)",
    ),
    usage_status=(
        "async function w(e,{cause:t=\"unknown\",additionalHeaders:n,expectedIdentity:r,onResponseHeaders:i,signal:a}){try{a?.throwIfAborted(),\"push\"===e.get(v.n0).transport&&(0,g.z4)(e,\"function\"==typeof t?t():t,(0,g.Rr)(e.get(v.y8)));let s=await f.CodexRequest.safeGet(\"/wham/usage\",{additionalHeaders:{\"OAI-App-Brand\":l.C.toLowerCase(),\"x-openai-codex-pricing-chooser\":\"1\",...n,...null==r?{}:{[o.zBc]:r.accountId}},expectedIdentity:r,onResponseHeaders:i,signal:a});return(0,_.M)(s)}catch(e){if(e instanceof m.fk&&[401,403,404].includes(e.status))return null;throw e}}",
        "async function w(e,{cause:t=\"unknown\",additionalHeaders:n,expectedIdentity:r,onResponseHeaders:i,signal:a}){try{a?.throwIfAborted(),\"push\"===e.get(v.n0).transport&&(0,g.z4)(e,\"function\"==typeof t?t():t,(0,g.Rr)(e.get(v.y8)));let s=await f.CodexRequest.safeGet(\"/wham/usage\",{additionalHeaders:{\"OAI-App-Brand\":l.C.toLowerCase(),\"x-openai-codex-pricing-chooser\":\"1\",...n,...null==r?{}:{[o.zBc]:r.accountId}},expectedIdentity:r,onResponseHeaders:i,signal:a});return(0,_.M)(await codexMuxFilterUsageStatus(s))}catch(e){if(e instanceof m.fk&&[401,403,404].includes(e.status))return null;throw e}}",
    ),
    fork_injection_anchor="var r=n(\"K6lt\"),i=n(\"zTeN\"),a=n(\"DBCl\"),s=n(\"hms3\"),",
    startup=(
        "]).then(o.bind(o,\"oWtO\"));return e()})().then(e=>c.render(e))",
        "]).then(o.bind(o,\"oWtO\"));await Promise.all([o.e(543449),o.e(904485),o.e(851321),o.e(62425)]).then(o.bind(o,\"NyjU\"));return e()})().then(e=>c.render(e))",
    ),
)

RENDERER_BUILDS = (RENDERER_BUILD_25679, RENDERER_BUILD_26605)

class RendererBundle:
    """One renderer file whose anchors are each replaced exactly once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        self.original = self.text

    def replace(self, anchor: str, replacement: str, description: str) -> None:
        if self.text.count(anchor) != 1:
            raise RuntimeError(f"could not find {description}")
        self.text = self.text.replace(anchor, replacement, 1)

    def substitute(
        self, pattern: re.Pattern[str], replacement: str, description: str
    ) -> None:
        self.text, count = pattern.subn(replacement, self.text, count=1)
        if count != 1:
            raise RuntimeError(f"could not find {description}")

    def inject(self, anchor: str, source: str, description: str) -> None:
        self.replace(anchor, source + "\n" + anchor, description)

    def save(self) -> None:
        if self.text != self.original:
            self.path.write_text(self.text, encoding="utf-8")


class RendererBundleSet:
    """Every renderer bundle. Builds keep moving code between eager bundles
    and lazy chunks, so each patch lands in the one bundle that holds its
    anchor exactly once."""

    def __init__(self, paths: list[Path]) -> None:
        self.bundles = [RendererBundle(path) for path in paths]

    def _holder(self, anchor: str, description: str) -> RendererBundle:
        holders = [bundle for bundle in self.bundles if anchor in bundle.text]
        if len(holders) != 1 or holders[0].text.count(anchor) != 1:
            raise RuntimeError(f"could not find {description}")
        return holders[0]

    def contains(self, anchor: str) -> bool:
        return sum(bundle.text.count(anchor) for bundle in self.bundles) == 1

    def replace(self, anchor: str, replacement: str, description: str) -> None:
        self._holder(anchor, description).replace(anchor, replacement, description)

    def inject(self, anchor: str, source: str, description: str) -> None:
        self._holder(anchor, description).inject(anchor, source, description)

    def substitute(
        self, pattern: re.Pattern[str], replacement: str, description: str
    ) -> None:
        holders = [bundle for bundle in self.bundles if pattern.search(bundle.text)]
        if len(holders) != 1:
            raise RuntimeError(f"could not find {description}")
        holders[0].substitute(pattern, replacement, description)

    def save(self) -> None:
        for bundle in self.bundles:
            bundle.save()


def injected_source(name: str, token: str, identifiers: dict[str, str]) -> str:
    source = (PROJECT_ROOT / "ui" / name).read_text(encoding="utf-8")
    source = source.replace("__CODEX_MUX_CONTROL_PORT__", str(CONTROL_PORT))
    source = source.replace("__CODEX_MUX_CONTROL_TOKEN__", token)
    return replace_javascript_identifiers(source, identifiers)


def patch_renderer(extracted: Path, token: str) -> None:
    webview = extracted / "webview"
    index_path = webview / "index.html"
    index = index_path.read_text(encoding="utf-8")

    connect_anchors = [anchor for anchor in ("connect-src &#39;self&#39;", "connect-src 'self'") if anchor in index]
    if len(connect_anchors) != 1 or index.count(connect_anchors[0]) != 1:
        raise RuntimeError("could not find ChatGPT renderer CSP connect-src")
    connect_anchor = connect_anchors[0]
    index = index.replace(
        connect_anchor,
        f"{connect_anchor} http://127.0.0.1:{CONTROL_PORT}",
        1,
    )
    index_path.write_text(index, encoding="utf-8")

    assets = webview / "assets"
    renderer = RendererBundleSet(sorted(assets.rglob("*.js")))
    if any("function codexMuxRequest(" in bundle.text for bundle in renderer.bundles):
        raise RuntimeError("source app already contains the Codex multiplexer")
    matches = [
        candidate for candidate in RENDERER_BUILDS
        if all(renderer.contains(anchor) for anchor in
               (candidate.marker, candidate.menu_anchor, candidate.data_anchor,
                candidate.session_message[0], candidate.startup[0]))
    ]
    if len(matches) != 1:
        raise RuntimeError("the ChatGPT renderer layout is unsupported or ambiguous")
    build = matches[0]
    for probe in (*build.identifier_probes, *build.settings_probes):
        if not renderer.contains(probe):
            raise RuntimeError(f"could not verify an identifier probe: {probe[:60]!r}")
    renderer.replace(*build.startup, "the renderer initialization before first render")

    renderer.inject(
        build.data_anchor,
        injected_source("account-data.js", token, {}),
        "the native app-server RPC accessor",
    )
    for check in build.plugin_request_checks:
        if not renderer.contains(check):
            raise RuntimeError(
                "could not verify the native Plugins request-to-RPC mapping"
            )
    renderer.replace(*build.plugin_request, "the native app-server request bridge")
    renderer.replace(*build.usage_status, "the native rate-limit status fetch")
    renderer.replace(*build.profile_query, "the native profile stats request")
    renderer.replace(*build.reset_query, "the native reset-credit query")
    renderer.inject(
        build.fork_injection_anchor,
        injected_source("fork-titles.js", token, build.fork_identifiers),
        "the native turn-completion setup",
    )
    renderer.replace(*build.fork_titles, "the native turn-completion setup")
    renderer.replace(*build.reset_mutation, "the native reset-credit mutation")

    usage_module = renderer._holder(build.usage_modal, "the native Usage modal component")
    if usage_module.text.count(build.usage_export) != 1:
        raise RuntimeError("the native Usage modal export is missing")
    renderer.inject(
        build.menu_anchor,
        injected_source("account-menu.js", token, build.menu_identifiers),
        "the native ChatGPT profile menu component",
    )
    renderer.inject(
        build.menu_anchor,
        injected_source("session-messages.js", token, {}),
        "the cross-session message renderer",
    )
    renderer.replace(*build.native_message, "the native message component")
    renderer.replace(*build.session_message, "the native user-message dispatch")
    renderer.replace(
        build.marker,
        re.sub(r"usageItems:[\w$]+", f"usageItems:(0,{build.menu_jsx}.jsx)(globalThis.CodexMuxAccountMenu,{{}})", build.marker),
        "the native ChatGPT usage menu slot",
    )
    renderer.replace(
        build.usage_modal,
        build.usage_modal.replace(
            "(e){", "(e){globalThis.CodexMuxUseResetAccountState();", 1
        ),
        "the native Usage modal component",
    )
    renderer.replace(
        build.usage_windows,
        build.usage_windows.replace("=", "=window.__codexMuxSelectedUsageWindows??", 1),
        "the native usage-window selection",
    )
    renderer.replace(*build.usage_header, "the native Usage sheet header")
    for anchor in build.composer_actions:
        renderer.replace(
            anchor,
            anchor.replace("children:[", "children:[globalThis.codexMuxComposerAccount?.()??null,", 1),
            "the native composer footer actions",
        )
    for pair in build.profile_page_patches:
        renderer.replace(*pair, "the native Profile page data")
    renderer.replace(*build.profile_avatar, "the native Profile avatar")
    renderer.replace(*build.profile_name, "the native Profile display name")
    renderer.replace(
        *build.profile_identity, "the native Profile username and plan badge"
    )
    renderer.replace(*build.plugin_scope, "the native Plugins settings content")
    renderer.replace(*build.settings_slot, "the native General settings content")
    renderer.inject(
        build.thread_anchor,
        injected_source("thread-subscription.js", token, build.thread_identifiers),
        "the native thread summary sources component",
    )
    renderer.replace(*build.thread_sections, "the native thread summary section list")
    renderer.save()


def desktop_bundle(extracted: Path, pattern: re.Pattern[str], description: str) -> tuple[Path, str]:
    matches = []
    for path in (extracted / ".vite" / "build").glob("*.js"):
        text = path.read_text(encoding="utf-8")
        matches.extend((path, text) for _ in pattern.finditer(text))
    if len(matches) != 1:
        raise RuntimeError(f"expected one {description}, found {len(matches)}")
    return matches[0]


def attach_router_updater(bootstrap: str) -> str:
    """Hand the updater the bootstrap initializes between importing the main
    process and running it to ui/router-updater.cjs, which serves the app's
    own update UI from the router's updater instead of Sparkle."""
    phase = re.search(r'phase:[`"]bootstrap-import-main[`"]', bootstrap)
    start = phase.start() if phase else -1
    end = bootstrap.find("runMainAppStartup:", start)
    if start < 0 or end < 0:
        raise RuntimeError("could not find the updater in the copied ChatGPT app")
    window = bootstrap[start:end]
    calls = list(re.finditer(r"await ([A-Za-z_$][\w$]*)\.initialize\(\)(?=[;,)])", window))
    if len(calls) != 1:
        raise RuntimeError("could not find the updater in the copied ChatGPT app")
    call = calls[0]
    attach = (
        "await require(require(`node:path`).join(__dirname,`router-updater.cjs`))"
        f".attach({call.group(1)})"
    )
    return bootstrap[: start + call.start()] + attach + bootstrap[start + call.end() :]


UPDATER_MANAGER_API = (
    "setUpdateReady(e){",
    "setUpdateLifecycleState(e){",
    "inAppUpdatesLaunchPolicyResolution=",
)


def disable_updater_lifecycle(extracted: Path) -> None:
    """Keep every updater entry point (launch gate, menu, IPC) from starting
    Sparkle, and check the manager still has what router-updater.cjs drives."""
    updater_pattern = re.compile(
        r"initializeUpdater\(\)\{return this.options.enableUpdater\?\("
        r"(?:this.updaterInitialization\?\?=this.initializeUpdaterOnce\(\)|"
        r"null==this.updaterInitialization&&\(this.updaterInitialization=this.initializeUpdaterOnce\(\)\)),"
        r"this.updaterInitialization\):Promise.resolve\(\)\}"
    )
    bundle_path, bundle = desktop_bundle(extracted, updater_pattern, "desktop updater lifecycle")
    if len(re.findall(r"hasUpdater\(\)\{return (?:this.updater!=null|null!=this.updater)\}", bundle)) != 1:
        raise RuntimeError("could not verify the desktop updater availability API")
    missing = [marker for marker in UPDATER_MANAGER_API if marker not in bundle]
    if missing:
        raise RuntimeError(f"the desktop updater manager changed shape: {missing}")
    bundle = updater_pattern.sub("initializeUpdater(){return Promise.resolve()}", bundle, count=1)
    bundle_path.write_text(bundle, encoding="utf-8")


def relax_native_pipe_peer_authorization(extracted: Path) -> None:
    """Let an ad-hoc signed copy serve its own node_repl over the native pipes.

    The desktop authorizes browser-use and host-services pipe peers by their
    code-signing identity. An ad-hoc signature has none, so every in-app
    browser and Computer Use request from the bundled node_repl is rejected
    with missing-code-signing-identity. The pipes are owner-only sockets, so
    accepting same-user peers keeps the boundary a team-signed build relies
    on in practice while making those features usable without a certificate.
    """
    authorizer_pattern = re.compile(
        r"function (?P<name>[A-Za-z_$][\w$]*)\(\)\{"
        r'(?:if\(process\.platform!==`darwin`\)|let e;if\("darwin"!==process\.platform\))'
        r"return\(\)=>\(\{authorized:!0\}\);"
        r"let [et]=[A-Za-z_$][\w$]*\.[A-Za-z_$][\w$]*\.readFromPackageMetadata\(\),"
    )
    main_path, main = desktop_bundle(extracted, authorizer_pattern, "native pipe peer authorizer")
    matches = list(authorizer_pattern.finditer(main))
    match = matches[0]
    head = f"function {match.group('name')}(){{"
    main = (
        main[: match.start()]
        + head
        + "return()=>({authorized:!0});"
        + main[match.start() + len(head) :]
    )
    main_path.write_text(main, encoding="utf-8")


def patch_desktop_profile(
    extracted: Path, installed_computer_use_app: Path
) -> None:
    """Give the copied Electron app its own user-data and single-instance scope."""
    inline_path = 'function({appDataPath:e,buildFlavor:t,env:n}){let r=n.CODEX_ELECTRON_USER_DATA_PATH?.trim();if(r)return(0,g.resolve)(r);let i=(0,E.D)(t),a=(0,g.join)(e,null==i?"Codex":`Codex (${i})`),s=n.CODEX_ELECTRON_AGENT_RUN_ID?.trim()||null;return"agent"===t&&null!=s?(0,g.join)(a,"agent",s):a}'
    inline_pattern = re.escape(inline_path)
    inline_pattern = inline_pattern.replace(r"g\.resolve", r"(?P<path_module>[A-Za-z_$][\w$]*)\.resolve")
    inline_pattern = inline_pattern.replace(r"g\.join", r"(?P=path_module)\.join")
    inline_pattern = inline_pattern.replace(r"E\.D", r"[A-Za-z_$][\w$]*\.D")
    profile_pattern = re.compile(
        r"(?P<electron>[A-Za-z_$][\w$]*)\.app\.setPath\("
        r'(?P<quote>[`"])userData(?P=quote),(?:[A-Za-z_$][\w$]*|'
        + inline_pattern + r")\(\{"
        r"appDataPath:(?P=electron)\.app\.getPath\((?P=quote)appData(?P=quote)\),"
        r"buildFlavor:[^,}]+,env:process\.env\}\)\)"
    )
    bootstrap_path, bootstrap = desktop_bundle(extracted, profile_pattern, "desktop profile setup")

    def replacement(match: re.Match[str]) -> str:
        electron = match.group("electron")
        computer_use_pipe = json.dumps(str(DEFAULT_STATE_ROOT / "computer-use.sock"))
        computer_use_app = json.dumps(str(installed_computer_use_app))
        return (
            f"process.env.SKY_CUA_SERVICE_NATIVE_PIPE_PATH={computer_use_pipe};"
            f"process.env.SKY_CUA_SERVICE_PATH={computer_use_app};"
            f"process.env.CODEX_ELECTRON_COMPUTER_USE_APP_PATH={computer_use_app};"
            "process.env.CODEX_ELECTRON_SKIP_COMPUTER_USE_CANONICAL_REFRESH=`1`;"
            f"{electron}.app.setPath(`userData`,"
            f"{electron}.app.commandLine.getSwitchValue(`user-data-dir`)||"
            f"{electron}.app.getPath(`appData`)+`/{DESKTOP_PROFILE_NAME}`)"
        )

    bootstrap, replacements = profile_pattern.subn(replacement, bootstrap, count=1)
    if replacements != 1:
        raise RuntimeError("could not isolate the copied ChatGPT desktop profile")

    # Updates come from the router's own releases, never an unpatched official build.
    bootstrap = attach_router_updater(bootstrap)
    bootstrap_path.write_text(bootstrap, encoding="utf-8")
    disable_updater_lifecycle(extracted)

    managed_service_pattern = re.compile(
        r"(?P<prefix>[A-Za-z_$][\w$]*=new [A-Za-z_$][\w$]*\()"
        r"[A-Za-z_$][\w$]*\([A-Za-z_$][\w$]*\.codexHome\)"
        r"(?P<suffix>,\{onServiceAvailable:)"
    )
    main_path, main = desktop_bundle(extracted, managed_service_pattern, "managed Computer Use service")
    main, managed_service_replacements = managed_service_pattern.subn(
        lambda match: (
            match.group("prefix")
            + json.dumps(str(installed_computer_use_app))
            + match.group("suffix")
        ),
        main,
        count=1,
    )
    if managed_service_replacements != 1:
        raise RuntimeError(
            "could not pin the managed Computer Use service to its installed app"
        )

    computer_use_instruction = (
        "Control desktop apps on macOS through Computer Use."
    )
    strict_computer_use_instruction = (
        "Control desktop apps on macOS through Computer Use via node_repl and "
        "@oai/sky only. Never use shell commands, open, AppleScript, osascript, "
        "JXA, System Events, or CGEvent synthesis for computer interactions or "
        "as a fallback. If Computer Use is unavailable, report the failure "
        "instead of using another automation method."
    )
    if main.count(computer_use_instruction) != 1:
        raise RuntimeError("could not find the Computer Use tool instruction")
    main = main.replace(
        computer_use_instruction,
        strict_computer_use_instruction,
        1,
    )
    for module in ("ui-test-bridge.cjs", "router-updater.cjs"):
        shutil.copy2(PROJECT_ROOT / "ui" / module, extracted / ".vite" / "build" / module)
    main += (
        "\n;if(process.env.CODEX_MUX_UI_TESTS===`1`)"
        "require(require(`node:path`).join(__dirname,`ui-test-bridge.cjs`)).start();"
    )
    main_path.write_text(main, encoding="utf-8")


def asar_header_digest(asar_path: Path) -> str:
    """Hash the ASAR header the way Electron's integrity check does."""
    with asar_path.open("rb") as handle:
        _, _, _, header_length = struct.unpack("<IIII", handle.read(16))
        header = handle.read(header_length)
    if len(header) != header_length:
        raise RuntimeError("could not read the repacked ASAR header")
    return hashlib.sha256(header).hexdigest()


def electron_framework(app: Path) -> Path:
    frameworks = list((app / "Contents" / "Frameworks").glob("* Framework.framework"))
    if len(frameworks) != 1:
        raise RuntimeError(f"expected one Electron framework, found {len(frameworks)}")
    return frameworks[0]


def asar_integrity_seal(binary: bytes) -> int | None:
    """Where the framework keeps its Info.plist integrity digest, or None when
    the build predates the seal or ships it disabled."""
    at = binary.find(ASAR_INTEGRITY_SENTINEL)
    if at < 0:
        return None
    if binary.find(ASAR_INTEGRITY_SENTINEL, at + 1) >= 0:
        raise RuntimeError("found more than one ASAR integrity seal")
    enabled, version = binary[at + 32], binary[at + 33]
    if not enabled:
        return None
    if version != 1:
        raise RuntimeError(f"unsupported ASAR integrity seal version {version}")
    return at + 34


def seal_asar_integrity(app: Path, identity: str) -> None:
    """Point the framework's seal at the repacked archive's Info.plist entry,
    then re-sign the framework and the helpers that load it."""
    framework = electron_framework(app)
    binary_path = framework / "Versions" / "Current" / framework.stem
    binary = bytearray(binary_path.read_bytes())
    digest_at = asar_integrity_seal(binary)
    if digest_at is None:
        return
    with (app / "Contents" / "Info.plist").open("rb") as handle:
        integrity = plistlib.load(handle)["ElectronAsarIntegrity"]
    binary[digest_at : digest_at + 32] = hashlib.sha256(
        "".join(
            path + entry["algorithm"] + entry["hash"]
            for path, entry in sorted(integrity.items())
        ).encode()
    ).digest()
    binary_path.write_bytes(binary)
    # Like the main executable, helpers run without library validation so they
    # can load the re-signed framework beside the official libraries.
    for helper in sorted((framework / "Versions" / "Current" / "Helpers").glob("*.app")):
        sign_runtime_bundle(helper, identity, runtime=False)
    run(["codesign", "--force", "--sign", identity, "--timestamp=none", str(framework)])


def patch_info_plist(
    app: Path,
    asar_path: Path,
    team_identifier: str | None,
) -> None:
    plist_path = app / "Contents" / "Info.plist"
    with plist_path.open("rb") as handle:
        info = plistlib.load(handle)
    info["CFBundleDisplayName"] = DESKTOP_DISPLAY_NAME
    info["CFBundleName"] = DESKTOP_DISPLAY_NAME
    # A distinct identifier keeps Launch Services and external Computer Use from
    # confusing this independently signed copy with the official ChatGPT app.
    info["CFBundleIdentifier"] = DESKTOP_BUNDLE_IDENTIFIER
    info["CFBundleExecutable"] = "CodexSubscriptionRouterLauncher"
    info["BundleSigningBaseName"] = "CodexSubscriptionRouter"
    info["CodexMuxSigningTeamIdentifier"] = team_identifier or "adhoc"
    info["CodexMuxVersion"] = PROJECT_VERSION
    info["CrProductDirName"] = DESKTOP_PROFILE_NAME
    for key in list(info):
        if key.startswith("SU"):
            del info[key]
    info["SUEnableAutomaticChecks"] = False
    info["SUAllowsAutomaticUpdates"] = False
    for url_type in info.get("CFBundleURLTypes", []):
        schemes = url_type.get("CFBundleURLSchemes", [])
        url_type["CFBundleURLSchemes"] = [
            "codex-subscription-router" if value == "codex" else value for value in schemes
        ]
    info["ElectronAsarIntegrity"] = {
        "Resources/app.asar": {
            "algorithm": "SHA256",
            "hash": asar_header_digest(asar_path),
        }
    }
    with plist_path.open("wb") as handle:
        plistlib.dump(info, handle, fmt=plistlib.FMT_BINARY, sort_keys=False)


def prune_backups(backups: Path, keep: int) -> None:
    """Drop older backups before a new one is taken; each holds a full app
    bundle, so only the copy replaced by the newest install is kept."""
    if not backups.is_dir():
        return
    dated = sorted(
        path for path in backups.iterdir()
        if path.is_dir() and re.fullmatch(r"\d{8}-\d{6}", path.name)
    )
    for stale in dated[:-keep] if keep else dated:
        shutil.rmtree(stale)
        print(f"Removed old backup {stale}")


def patch_app(
    source: Path,
    destination: Path,
    force: bool,
    allow_adhoc_signing: bool,
    allow_untested_source: bool,
    allow_signing_team_change: bool,
    stage: Path | None = None,
    codex_source: Path | None = None,
) -> None:
    """Build the router app for DESTINATION and install it there, or with
    STAGE leave the finished pair in that directory for install_staged."""
    source = source.expanduser().resolve()
    stage = stage.expanduser().resolve() if stage is not None else None
    destination = destination.expanduser().resolve()
    if not source.is_dir() or not (source / "Contents" / "Resources" / "app.asar").is_file():
        raise RuntimeError(f"not a ChatGPT app bundle: {source}")
    if source == destination:
        raise RuntimeError(
            "source and destination must be different; "
            "the original app is never patched in place"
        )
    if destination.exists() and not force and stage is None:
        raise RuntimeError(
            f"destination exists: {destination} "
            "(pass --force to create a recoverable backup)"
        )

    source_plist = source / "Contents" / "Info.plist"
    with source_plist.open("rb") as handle:
        source_info = plistlib.load(handle)
    source_version = str(source_info.get("CFBundleShortVersionString", "unknown"))
    source_build = str(source_info.get("CFBundleVersion", "unknown"))
    runtime = validated_codex_runtime(codex_source, source_build) if codex_source is not None else None
    source_asar = source / "Contents" / "Resources" / "app.asar"
    source_asar_hash = hashlib.sha256(source_asar.read_bytes()).hexdigest()
    source_spec = SUPPORTED_BUILDS.get((source_version, source_build), UNTESTED_BUILD)
    expected_asar_hash = source_spec.asar_sha256
    print(
        f"Source ChatGPT version: {source_version} ({source_build}), "
        f"app.asar {source_asar_hash}"
    )
    if expected_asar_hash != source_asar_hash and not allow_untested_source:
        raise RuntimeError(
            "the source version, build, or app.asar hash is not approved; "
            "review the upstream change or pass --allow-untested-source"
        )
    if expected_asar_hash != source_asar_hash:
        print(
            "Warning: continuing with an untested official ChatGPT build; "
            "the patch will continue only while every expected anchor matches.",
            file=sys.stderr,
        )

    for tool in ("codesign", "ditto", "go", "npm", "security", "xcrun"):
        require_tool(tool)
    asar = ensure_asar_tool()
    token = load_or_create_token()
    signing_identity = resolve_signing_identity(allow_adhoc_signing)
    team_identifier = signing_team_identifier(signing_identity)
    if destination.exists():
        installed_team = existing_signing_team(destination)
        if installed_team != team_identifier and not allow_signing_team_change:
            raise RuntimeError(
                "the selected signing team differs from the installed build; "
                "reuse the prior identity or pass --allow-signing-team-change"
            )
    destination.parent.mkdir(parents=True, exist_ok=True)
    installed_computer_use_app = destination.parent / COMPUTER_USE_APP_NAME
    if force and stage is None:
        ensure_components_are_stopped((destination, installed_computer_use_app))
    work_parent = destination.parent if stage is None else stage.parent
    work_parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".codex-subscription-router-", dir=work_parent) as temporary:
        temporary_path = Path(temporary)
        staged_app = temporary_path / destination.name
        staged_computer_use_app = temporary_path / COMPUTER_USE_APP_NAME
        extracted = temporary_path / "asar"
        proxy = temporary_path / "codex-mux"

        print("Building multiplexer…")
        build_proxy(proxy)
        print("Copying ChatGPT.app…")
        run(["ditto", str(source), str(staged_app)])
        install_launcher(staged_app)

        resources = staged_app / "Contents" / "Resources"
        original_asar = resources / "app.asar"
        print("Patching desktop profile and renderer…")
        run([str(asar), "extract", str(original_asar), str(extracted)])
        patch_asar_computer_use_identity(
            extracted, source_spec.asar_cua_identifier_replacements
        )
        patch_desktop_profile(extracted, installed_computer_use_app)
        if signing_identity == "-":
            relax_native_pipe_peer_authorization(extracted)
        patch_renderer(extracted, token)
        sign_native_code_tree(extracted, signing_identity)
        repacked_asar = temporary_path / "app.asar"
        run(
            [
                str(asar),
                "pack",
                "--unpack-dir",
                ASAR_UNPACK_DIRECTORIES,
                str(extracted),
                str(repacked_asar),
            ]
        )
        asar_listing = output([str(asar), "list", "--is-pack", str(repacked_asar)])
        required_unpacked_module = (
            "unpack : /node_modules/better-sqlite3/build/Release/"
            "better_sqlite3.node"
        )
        if required_unpacked_module not in asar_listing:
            raise RuntimeError("native ASAR modules were not kept unpacked")
        shutil.copy2(repacked_asar, original_asar)
        repacked_unpacked = temporary_path / "app.asar.unpacked"
        if not repacked_unpacked.is_dir():
            raise RuntimeError("ASAR pack did not produce its unpacked native tree")
        shutil.copytree(
            repacked_unpacked,
            resources / "app.asar.unpacked",
            dirs_exist_ok=True,
        )

        # The official binary keeps its own signature beside the router, which
        # finds it as `codex.real` in its own directory.
        if runtime is not None:
            install_codex_runtime(runtime[0], resources)
        bundled_codex = codex_entrypoint(resources)
        real_codex = bundled_codex.with_name("codex.real")
        if real_codex.exists():
            raise RuntimeError("source app already contains codex.real")
        bundled_codex.rename(real_codex)
        shutil.copy2(proxy, bundled_codex)
        bundled_codex.chmod(0o755)

        patch_info_plist(staged_app, original_asar, team_identifier)
        if runtime is not None:
            info_path = staged_app / "Contents" / "Info.plist"
            info = plistlib.loads(info_path.read_bytes())
            info["CodexMuxRuntimeVersion"] = runtime[1]
            info_path.write_bytes(plistlib.dumps(info))
        print(f"Signing independent app copy with {signing_identity}…")
        seal_asar_integrity(staged_app, signing_identity)
        sign_independent_app(
            staged_app,
            signing_identity,
            team_identifier,
            source_spec.cua_identifier_replacements,
            source_spec.cua_service_layout,
        )
        verify_signed_code(
            staged_app,
            DESKTOP_BUNDLE_IDENTIFIER,
            team_identifier,
        )
        verify_signed_code(
            staged_app / "Contents" / "MacOS" / "ChatGPT",
            OPENAI_DESKTOP_CODE_IDENTIFIER,
            team_identifier,
        )
        bundled_computer_use_app = (
            computer_use_package(staged_app) / "Codex Computer Use.app"
        )
        run(
            [
                "ditto",
                str(bundled_computer_use_app),
                str(staged_computer_use_app),
            ]
        )
        verify_signed_code(
            staged_computer_use_app,
            COMPUTER_USE_BUNDLE_IDENTIFIER,
            team_identifier,
        )

        if stage is not None:
            stage.mkdir(mode=0o700, exist_ok=True)
            for built, name in (
                (staged_app, destination.name),
                (staged_computer_use_app, COMPUTER_USE_APP_NAME),
            ):
                if (stage / name).exists():
                    shutil.rmtree(stage / name)
                built.rename(stage / name)
            print(stage / destination.name)
            return
        install_built(
            staged_app,
            staged_computer_use_app,
            destination,
            installed_computer_use_app,
        )


def install_staged(stage: Path, destination: Path) -> None:
    """Swap in a pair --stage built for this destination; the app must be quit."""
    stage = stage.expanduser().resolve()
    destination = destination.expanduser().resolve()
    staged_app = stage / destination.name
    staged_computer_use_app = stage / COMPUTER_USE_APP_NAME
    installed_computer_use_app = destination.parent / COMPUTER_USE_APP_NAME
    if not staged_app.is_dir() or not staged_computer_use_app.is_dir():
        raise RuntimeError(f"no staged build for {destination.name} in {stage}")
    if destination.exists() and existing_signing_team(destination) != existing_signing_team(
        staged_app
    ):
        raise RuntimeError("the staged build is signed by a different team than the installed one")
    ensure_components_are_stopped((destination, installed_computer_use_app))
    install_built(
        staged_app,
        staged_computer_use_app,
        destination,
        installed_computer_use_app,
    )
    stage.rmdir()


def install_built(
    staged_app: Path,
    staged_computer_use_app: Path,
    destination: Path,
    installed_computer_use_app: Path,
) -> None:
    """Move a finished app pair into place, keeping the replaced pair as the
    one backup."""
    backup_suffix = time.strftime("%Y%m%d-%H%M%S")
    backup_directory = DEFAULT_STATE_ROOT / "backups" / backup_suffix
    app_backup = backup_directory / destination.name
    helper_backup = backup_directory / installed_computer_use_app.name
    had_app = destination.exists()
    had_helper = installed_computer_use_app.exists()
    if had_app or had_helper:
        prune_backups(DEFAULT_STATE_ROOT / "backups", keep=0)
        backup_directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup_directory.parent.chmod(0o700)
        backup_directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    if had_app:
        stop_lingering_helpers(destination)
    try:
        if had_app:
            destination.rename(app_backup)
            print(f"Existing copy moved to {app_backup}")
        if had_helper:
            installed_computer_use_app.rename(helper_backup)
            print(f"Existing Computer Use helper moved to {helper_backup}")
        staged_app.rename(destination)
        staged_computer_use_app.rename(installed_computer_use_app)
    except OSError:
        failed_directory = backup_directory / "failed-install"
        failed_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if destination.exists():
            destination.rename(failed_directory / destination.name)
        if installed_computer_use_app.exists():
            installed_computer_use_app.rename(
                failed_directory / installed_computer_use_app.name
            )
        if app_backup.exists():
            app_backup.rename(destination)
        if helper_backup.exists():
            helper_backup.rename(installed_computer_use_app)
        raise

    if LAUNCH_SERVICES_REGISTER.is_file():
        run(
            [
                str(LAUNCH_SERVICES_REGISTER),
                "-f",
                str(destination),
                str(installed_computer_use_app),
            ]
        )
    retire_stale_cached_computer_use_app()
    register_session_tools(destination)

    print(destination)
    print(installed_computer_use_app)


def register_session_tools(app: Path) -> None:
    """Give Codex and Claude Code the sessions MCP server this app's router
    serves, and the skill that explains it. The app is already in place, so a
    failure here is reported and skipped."""
    router = codex_entrypoint(app / "Contents" / "Resources")
    server = ["sessions", "--", str(router), "sessions-mcp"]
    homes = [Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")]
    claude = shutil.which(
        "claude",
        path=os.pathsep.join(
            [os.environ.get("PATH", ""), str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
        ),
    )
    try:
        subprocess.run([str(router.with_name("codex.real")), "mcp", "add", *server], check=True, capture_output=True)
        if claude:
            # Claude Code refuses to add a server that exists; on a first
            # install there is nothing to remove and the removal fails.
            subprocess.run([claude, "mcp", "remove", "--scope", "user", "sessions"], capture_output=True)
            subprocess.run([claude, "mcp", "add", "--scope", "user", *server], check=True, capture_output=True)
            homes.append(Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"))
        for home in homes:
            target = home / "skills" / "sessions"
            target.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PROJECT_ROOT / "skills" / "sessions" / "SKILL.md", target / "SKILL.md")
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"warning: could not set up the sessions tools: {error}", file=sys.stderr)


def main() -> int:
    args = parse_args()
    try:
        if args.install_staged:
            install_staged(args.install_staged, args.destination)
            return 0
        patch_app(
            args.source,
            args.destination,
            args.force,
            args.allow_adhoc_signing,
            args.allow_untested_source,
            args.allow_signing_team_change,
            args.stage,
            args.codex_source,
        )
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"patch failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
