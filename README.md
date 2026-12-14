# BerFuel

Spritverbrauch-App fürs iPhone – läuft offline als Web-App.

- Gefahrene km und getankte Liter eingeben → Verbrauch auf 100 km
- Zuschlag (+1,0 bis +2,5 l/100 km), errechnete Menge, Differenz
- KM-Stand, der mit jeder Tankfüllung weiterzählt
- Daten bleiben nur auf dem Gerät

Auf dem iPhone: Seite in Safari öffnen → Teilen → „Zum Home-Bildschirm“.

created by MarLeo & DioBer

## Kilometerstand vom Auto (server/)

`server/app.py` läuft als eigener Render-Dienst (`berfuel-api`) und holt den
Kilometerstand über die inoffizielle Renault-Schnittstelle (Bibliothek `renault-api`).
Zugangsdaten nur als Umgebungsvariablen bei Render: `RENAULT_EMAIL`, `RENAULT_PASSWORD`
(optional `RENAULT_VIN`). Ergebnisse werden 15 Minuten zwischengespeichert; nach einer
fehlgeschlagenen Anmeldung pausiert der Dienst 6 Stunden, damit das Konto nicht gesperrt wird.
