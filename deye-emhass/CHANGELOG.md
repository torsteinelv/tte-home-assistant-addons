# Changelog

## 2.1.0

- Ny kilde `control.source: emhass`: add-on-en kjører EMHASS-optimeringen selv,
  henter planen fra `/api/v1/plan` og regner ut målene, så automasjonen,
  `rest_command` og malsensorene i Home Assistant ikke trengs.
- Batterispenning, SOC og nettspenning leses rett fra inverteren.
- Fristen til kl. 08 regnes riktig også etter midnatt.

## 2.0.1

- Standard `plan_entity` er nå `sensor.soc_batt_forecast`. `sensor.optim_status`
  står ofte uendret, og Home Assistant oppdaterer da ikke tidsstempelet, så
  planen så alltid gammel ut og salg ble nektet.

## 2.0.0

- Ny add-on (`deye-emhass`), etterfølger til `deye-solarmanpy` 1.x.
- Skrevet om fra bunnen.
- Leser og publiserer alle sensorene (MQTT discovery), så den kan erstatte
  den arkiverte Solarman-integrasjonen.
- Styring med hvitliste, grenser, tilbakelesing, rate limit, feil-lås,
  trygg tilstand når Home Assistant forsvinner, og prøvemodus.
- Ny: valgfri styring av arbeidsmodus (salg fra batteriet).
- Signerte verdier regnes nå riktig (Solarman-integrasjonen var 1 av, f.eks.
  -98 W i stedet for -99 W).
- Tokenet logges ikke.
- 1.x-innstillingene `ip`/`serialnumber` forstås. `dry_run` er på som standard.
