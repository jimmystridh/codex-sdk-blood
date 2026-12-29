#!/usr/bin/env bash
# Packs what Blood needs of macOS and Xcode in /tmp/idroid/image, as a file system that Linux can mount.
# A tar file would have to be unpacked on every run, which takes a minute.
set -euo pipefail

root=/tmp/idroid/work/root
image=/tmp/idroid/image
xcode="$root/Applications/Xcode.app/Contents"
sdks="$xcode/Developer/Platforms/MacOSX.platform"
tools="$xcode/Developer/Toolchains/XcodeDefault.xctoolchain/usr"
library="$root/System/Library"

find "$xcode" -mindepth 1 -maxdepth 1 ! -name Developer ! -name '*.plist' -exec rm -rf {} +
find "$xcode/Developer/Platforms" -mindepth 1 -maxdepth 1 ! -name MacOSX.platform -exec rm -rf {} +
rm -rf "$sdks/System" "$sdks/Developer/SDKs/MacOSX.sdk/usr/share"
rm -rf "$tools"/{share,bin/swift*,bin/sourcekit*,lib/swift,lib/swift-*,lib/swift_static,lib/sourcekitd*.framework}
# The code of these frameworks is in the shared cache of dyld. Without any framework at all, macOS starts slowly.
rm -rf "$library"/{PrivateFrameworks,ExtensionKit,Components,Perl,CoreImage}
rm -rf "$library"/Frameworks/{CoreImage,Vision,MetalPerformanceShaders,Ruby}.framework
rm -rf "$root"/usr/{standalone,share/tokenizer,share/man,share/cups,share/vim,share/emoji,share/doc}
rm -rf "$root"/Library/{Apple,WebServer,Documentation,Developer,"Application Support","User Pictures"}
# Apple's /usr/bin/git looks for the real one with xcodebuild, which is gone now.
ln -sfn /Applications/Xcode.app/Contents/Developer/usr/bin/git "$root/usr/bin/git"

mkdir -p "$image"
sudo apt-get install -y -qq squashfs-tools
# Keeps the extended attributes, where iDroid has the owners and modes of files.
mksquashfs "$root" "$image/macos.squashfs" -comp zstd -Xcompression-level 9 -b 256K -no-progress -quiet
cp "$IKERNEL" "$image/ikernel"
cp "$RUN" "$image/run.sh"
rm -rf "$root"
ls -lh "$image"
