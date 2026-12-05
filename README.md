# EasyPlaylistWatch

Windows-Tool für Spotify-Playlists:

- **Playlist-Log:** protokolliert, wann Titel hinzugefügt oder entfernt werden (Datum, Uhrzeit, Titel, Künstler, Album, wer).
- **Rotation:** sorgt dafür, dass jeder Song der Playlist genau einmal läuft, bevor eine neue, zufällig gemischte Runde beginnt. Der Stand übersteht Neustarts.
- Play/Pause/Skip, Autostart mit Windows, Tray-Symbol, eingebauter Update-Button.

## Download

Die fertige `EasyPlaylistWatch.exe` gibt es unter **[Releases](../../releases/latest)**.
Updates lassen sich direkt im Tool über **„Nach Updates suchen“** installieren.

Einrichtung (Spotify-Developer-App, Login, Rotation): siehe [ANLEITUNG.txt](ANLEITUNG.txt).

## Neue Version veröffentlichen

1. `APP_VERSION` in `EasyPlaylistWatch.py` erhöhen, z. B. `1.0.1`
2. Auf `main` pushen.
3. GitHub Actions baut die EXE und veröffentlicht automatisch das Release `v1.0.1` (Tag wird automatisch angelegt).
