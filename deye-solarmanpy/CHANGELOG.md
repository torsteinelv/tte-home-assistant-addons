# Changelog

## 2.0.0

- Skrevet om fra bunnen.
- Leser og publiserer alle sensorene (MQTT discovery), så den kan erstatte
  den arkiverte Solarman-integrasjonen.
- Styring med hvitliste, grenser, tilbakelesing, rate limit, feil-lås,
  trygg tilstand når Home Assistant forsvinner, og prøvemodus.
- Ny: valgfri styring av arbeidsmodus (salg fra batteriet).
- Signerte verdier regnes nå riktig (Solarman-integrasjonen var 1 av, f.eks.
  -98 W i stedet for -99 W).
- Tokenet logges ikke.
- 1.x-innstillingene `ip`/`serialnumber` blir tatt over. `dry_run` er på som
  standard, så styringen står stille til den slås av.

## 1.0.11

- `dump_registers` (bare lesing) og tokenet fjernet fra loggen.
