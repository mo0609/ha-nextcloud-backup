# Nextcloud Backup für Home Assistant

Custom Integration, die deine Nextcloud als **Backup-Speicherort** in Home Assistant einbindet
(Einstellungen → System → Backups → Speicherorte).

## Funktionen
- Einrichtung nur mit **IP/URL, Benutzername und Passwort** (Ordner + SSL-Prüfung optional)
- Upload per **Nextcloud Chunked Upload v2** (WebDAV-Erweiterung von Nextcloud): die Datei wird in
  64-MB-Stücken übertragen und auf dem Server zusammengesetzt – schneller und stabiler als ein einzelner
  WebDAV-PUT, keine PHP-Upload-Limits/Timeouts, automatische Wiederholung fehlgeschlagener Stücke.
  Fallback auf normalen WebDAV-PUT, falls nicht verfügbar.
- Werden alte Backups gelöscht (manuell oder durch die automatische Aufbewahrung von HA), werden sie
  **sofort auch aus dem Nextcloud-Papierkorb entfernt**. Dabei werden auch übrig gebliebene alte Backups
  (`.tar` / `.metadata.json` aus dem Backup-Ordner) mit aufgeräumt. Andere Dateien im Papierkorb bleiben unberührt.
- Nach jedem Backup werden außerdem Backups, die du direkt in der Nextcloud gelöscht hast, aus dem
  Papierkorb entfernt.
- Download/Wiederherstellung direkt aus der Nextcloud
- **Neu konfigurieren** ohne Löschen: Einstellungen → Geräte & Dienste → Nextcloud Backup → ⋮ →
  „Neu konfigurieren“ – IP/URL, Benutzer, Passwort, Ordner und SSL-Prüfung ändern (Passwort leer lassen = bleibt).
  Backups im alten Ordner werden dabei nicht verschoben.
- Upload-Fortschritt wird in Home Assistant angezeigt (neuere HA-Versionen)
- Eigenes Icon (wird von neueren HA-Versionen direkt aus der Integration geladen)
- Neu-Anmeldung, falls sich das Passwort ändert

> Schnellere Protokolle als WebDAV bietet Nextcloud nicht an – Chunked Upload v2 ist der schnellste
> offizielle Weg.

## Installation
### HACS (empfohlen)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mo0609&repository=ha-nextcloud-backup&category=integration)

Oder von Hand: HACS → ⋮ → **Benutzerdefinierte Repositories** →
`https://github.com/mo0609/ha-nextcloud-backup`, Typ **Integration** → hinzufügen →
„Nextcloud Backup“ herunterladen → Home Assistant neu starten.

**Manuell:** Ordner `custom_components/nextcloud_backup` nach `/config/custom_components/` kopieren
und Home Assistant neu starten.

Dann: Einstellungen → Geräte & Dienste → Integration hinzufügen → **Nextcloud Backup**.
Anschließend unter Einstellungen → System → Backups → „Backup-Einstellungen“ den neuen
Speicherort aktivieren.

## Hinweise
- **2FA aktiv?** Dann in Nextcloud unter Einstellungen → Sicherheit ein **App-Passwort** erzeugen.
- Bei Angabe nur einer IP wird zuerst HTTPS, dann HTTP probiert. Bei selbstsignierten Zertifikaten
  „SSL-Zertifikat prüfen“ deaktivieren. Nextcloud in einem Unterpfad: komplette URL angeben, z. B.
  `http://192.168.1.10/nextcloud`.
- Fehler „untrusted domain“: IP in der Nextcloud-`config.php` unter `trusted_domains` eintragen.
- Ablage: `HomeAssistant/Backups/<Name>.tar` + `<backup_id>.metadata.json`.
- Backups verschlüsselt HA selbst (Verschlüsselungsschlüssel in den Backup-Einstellungen gut aufbewahren!).
