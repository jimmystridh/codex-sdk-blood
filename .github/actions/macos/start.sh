#!/usr/bin/env bash
# Mounts the image so that it can be written to, with this repo in /work/workspace, and adds Blood and `macos`.
set -euo pipefail

root=/tmp/idroid/work/root
image=/tmp/idroid/image
mkdir -p "$root" /tmp/idroid/{lower,upper,overlay,bin}
sudo mount -t squashfs -o loop,ro "$image/macos.squashfs" /tmp/idroid/lower
sudo mount -t overlay overlay -o lowerdir=/tmp/idroid/lower,upperdir=/tmp/idroid/upper,workdir=/tmp/idroid/overlay "$root"
mkdir -p "$root"/work/{workspace,blood-sdk}
sudo mount --bind "$GITHUB_WORKSPACE" "$root/work/workspace"

archive="blood-$VERSION-macos-arm64.tar.gz"
curl --fail --silent --show-error --location --retry 3 \
  "https://github.com/anomalyco/blood/releases/download/v$VERSION/$archive" -o "/tmp/idroid/$archive"
echo "$SHA256  /tmp/idroid/$archive" | sha256sum -c -
tar -xzf "/tmp/idroid/$archive" -C "$root/work/blood-sdk"

cat > /tmp/idroid/bin/macos <<'END'
#!/usr/bin/env bash
# Runs a shell command in macOS, in the folder of the repo.
exec /tmp/idroid/image/run.sh --root /tmp/idroid/work/root --ikernel /tmp/idroid/image/ikernel --timeout 1500 -- \
  /bin/bash -c "set -e; export PATH=/work/blood-sdk:\$PATH BLOOD_TOOLCHAIN_AUTO=0; cd /work/workspace; $*"
END
chmod +x /tmp/idroid/bin/macos
echo /tmp/idroid/bin >> "$GITHUB_PATH"
/tmp/idroid/bin/macos 'sw_vers; clang --version | head -1; blood --version'
