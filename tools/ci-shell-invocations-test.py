#!/usr/bin/env python3
"""Keep CI shell-script entrypoints independent of Git executable-bit metadata."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
android = (ROOT / "ci" / "android-apk.sh").read_text(encoding="utf-8")

# Boost preparation runs in Linux, Switch, PS4, PS5 and Android jobs.
assert workflow.count("bash ci/boost-headers.sh") == 5
assert "sudo -E ci/boost-headers.sh" not in workflow
assert "run: ci/boost-headers.sh" not in workflow

# The small platform helper scripts are Bash-invoked in multiline workflow steps.
assert "bash ci/ps4-check-sections.sh build/src/app/p2play" in workflow
assert "bash ci/ps4-check-sections.sh build-ps5pkg/p2play_launcher" in workflow
assert 'bash ci/android-apk.sh "$BOOST_HEADERS" 2>&1 | tee build.log' in workflow
assert "          ci/ps4-check-sections.sh " not in workflow
assert "          ci/android-apk.sh " not in workflow

# Gradle's wrapper is a shell script too; execute it through Bash instead of
# relying on chmod or the checkout's tracked executable mode.
assert "bash ./gradlew --no-daemon assembleRelease" in android
assert "chmod +x gradlew" not in android
assert "\n./gradlew --no-daemon assembleRelease" not in android

print("PASS P2Play CI shell entrypoints do not depend on executable-bit metadata")
