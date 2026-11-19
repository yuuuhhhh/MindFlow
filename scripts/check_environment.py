"""Offline setup checks. Does not scan Bluetooth or open/create a session."""
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    missing = []
    for line in (ROOT / "requirements-lock.txt").read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, expected = line.split("==", 1)
        try:
            if version(name) != expected:
                missing.append(line)
        except PackageNotFoundError:
            missing.append(line)
    if missing:
        print("Dependencies to install: " + ", ".join(missing))
        return 1
    if "--dependencies-only" in sys.argv:
        return 0
    import app.main  # noqa: F401
    from bleak.backends.winrt.client import BleakClientWinRT  # noqa: F401
    from app.configuration import load_settings, validate_manifest, media_catalog, expected_video_count
    load_settings(ROOT)
    try:
        validate_manifest(ROOT)
        catalog = media_catalog(ROOT)
        expected = expected_video_count(ROOT)
    except (OSError, ValueError) as exc:
        print(f"Application imports and device settings: OK; materials invalid: {exc}")
        return 1
    if not catalog:
        print("Application imports and configuration: OK. Materials pending; formal capture is disabled.")
        return 1 if "--strict-materials" in sys.argv else 0
    if len(catalog) < 2:
        print("Application imports and configuration: OK. At least 2 valid videos are required for H/L selection.")
        return 1 if "--strict-materials" in sys.argv else 0
    if expected is not None and len(catalog) != expected:
        print(f"Application imports and configuration: OK. Valid material count: {len(catalog)}; declared target is {expected}.")
        return 1 if "--strict-materials" in sys.argv else 0
    count = f"{len(catalog)}/{expected}" if expected is not None else str(len(catalog))
    print(f"Application imports, configuration and material metadata: OK ({count}).")
    print("Browser decoding, audible playback and real EEG validation are separate checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
