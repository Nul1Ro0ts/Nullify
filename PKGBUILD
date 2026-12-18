# Maintainer: nul1
pkgname=nullify
pkgver=1.0.0
pkgrel=1
pkgdesc="Ad-free YouTube music for the terminal — CLIAMP-style TUI (search, stream, download)"
arch=('any')
url="https://github.com/nul1/nullify"
license=('MIT')
depends=('python' 'yt-dlp' 'mpv' 'ffmpeg')
optdepends=('python-numpy: real-time FFT spectrum visualizer'
            'libpulse: audio monitor capture for the visualizer')
source=("nullify.py" "nullify_vis.py" "nullify_dl.py" "nullify.svg" "nullify.desktop")
sha256sums=('SKIP' 'SKIP' 'SKIP' 'SKIP' 'SKIP')

package() {
    install -Dm755 "$srcdir/nullify.py" "$pkgdir/usr/bin/nullify"
    install -Dm644 "$srcdir/nullify_vis.py" "$pkgdir/usr/share/nullify/nullify_vis.py"
    install -Dm644 "$srcdir/nullify_dl.py" "$pkgdir/usr/share/nullify/nullify_dl.py"
    install -Dm644 "$srcdir/nullify.svg" "$pkgdir/usr/share/icons/hicolor/scalable/apps/nullify.svg"
    install -Dm644 "$srcdir/nullify.desktop" "$pkgdir/usr/share/applications/nullify.desktop"
}
