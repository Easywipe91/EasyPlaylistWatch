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
2. Committen und einen passenden Tag pushen: `git tag v1.0.1 && git push origin v1.0.1`
3. GitHub Actions baut die EXE und hängt sie automatisch an das Release.
