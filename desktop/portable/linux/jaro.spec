# The staged payload already contains stripped native helpers and hash-pinned
# Python wheels. Keep their files and permissions as staged.
%global debug_package %{nil}
%global __os_install_post %{nil}
%global _build_id_links none
%global _binary_payload w9.zstdio

Name: jaro
Version: %{jaro_version}
Release: %{jaro_release}
Summary: Local audio recording, transcription, and dictation
License: Apache-2.0
URL: https://www.jard.ai/
# Wheel dependencies are private to Jaro. Fedora supplies the desktop and system libraries.
AutoReqProv: no
Requires: python3.13, python3-gobject, gtk4, webkitgtk6.0, gtk4-layer-shell
Requires: libgcc, libstdc++, libgomp, libX11, libXext, libwayland-client, libxkbcommon
Requires: pulseaudio-libs, /usr/bin/pactl, /usr/bin/ffmpeg, /usr/bin/ffprobe
Requires: gstreamer1, gstreamer1-plugin-libav, gstreamer1-plugin-openh264, gstreamer1-plugins-base
Requires: gstreamer1-plugins-good, gstreamer1-plugins-bad-free, pipewire-gstreamer
Requires: ca-certificates, /usr/bin/curl, /usr/bin/openssl, /usr/bin/xclip, /usr/bin/wl-copy, /usr/bin/flock
Requires(pre): /usr/bin/flock
Requires(preun): /usr/bin/flock
Recommends: xdg-desktop-portal, at-spi2-core, pipewire, wtype

%description
Jaro records audio and transcribes it on this computer with local models.

%install
mkdir -p "%{buildroot}"
cp -a "%{jaro_payload}/." "%{buildroot}/"

%pre
mkdir -p /run/jaro-package-changing || exit 1
if [ -f /usr/lib/jaro/in-use ]; then
    exec 9</usr/lib/jaro/in-use
    if ! /usr/bin/flock --exclusive --nonblock 9; then
        rmdir /run/jaro-package-changing
        echo "Quit Jaro and wait for any jardctl jobs to finish, then retry." >&2
        exit 1
    fi
fi

%posttrans
rmdir /run/jaro-package-changing 2>/dev/null || :

%preun
if [ "$1" -eq 0 ]; then
    mkdir -p /run/jaro-package-changing || exit 1
    if [ -f /usr/lib/jaro/in-use ]; then
        exec 9</usr/lib/jaro/in-use
        if ! /usr/bin/flock --exclusive --nonblock 9; then
            rmdir /run/jaro-package-changing
            echo "Quit Jaro and wait for any jardctl jobs to finish, then retry." >&2
            exit 1
        fi
    fi
fi

%postun
if [ "$1" -eq 0 ]; then
    rmdir /run/jaro-package-changing 2>/dev/null || :
fi

%files
%defattr(-,root,root,-)
/usr/bin/jaro
/usr/bin/jardctl
/usr/lib/jaro/
/usr/share/applications/local.jardaudio.desktop
/usr/share/applications/local.jardaudio.desktop.desktop
/usr/share/icons/hicolor/512x512/apps/local.jardaudio.desktop.png
/usr/share/doc/jaro/
