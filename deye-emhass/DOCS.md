# Deye EMHASS

Leser Deye hybrid-invertere (enfase, SUN-*-SG*LP1) over Solarman V5 og
styrer batteriet trygt etter planen fra EMHASS.

## Lesing

Med `publish_sensors: true` blir alle 83 sensorene publisert til Home
Assistant via MQTT (krever Mosquitto). Navn og enheter er de samme som i den
arkiverte Solarman-integrasjonen, så entitetene kan overta historikken.
Registerkartet ligger i `app/registers.yaml`.

Hver inverter får i tillegg `connection`, `last_update` og
`control_status` (på den som styrer).

## Styring

Bare den inverteren som har `control: true` blir styrt. I et
parallelloppsett er det masteren; den andre følger etter.

Pluginen kan bare skrive tre registre:

| Register | Hva | Lovlige verdier |
|---|---|---|
| 210 | Maks ladestrøm | 0 til `max_charge_amps` (aldri over 40 A) |
| 262 | Spenningsmål tidsluke 1 | `min_soc`-`max_soc` gjort om til spenning, aldri over batteriets float-spenning (register 203) eller under tom-spenning (205) |
| 244 | Arbeidsmodus | 2 = nulleksport, 0 = selge (bare med `allow_export_mode`) |

Sikringer:

- Alt annet blir nektet i koden, uansett innstillinger.
- Ønsker utenfor lovlig område (eller tekst, uendelig, NaN) blir ignorert og
  logget, aldri presset inn i området.
- Et register skrives bare når ønsket endrer seg, som i 1.x. Endrer du noe på
  inverteren selv, står det til planen ber om en ny verdi.
- Verdien leses før skriving og leses tilbake etterpå (med nye forsøk ved en
  forvrengt pakke). Stemmer den fortsatt ikke, stopper all skriving til
  pluginen startes på nytt, salg fra batteriet slås av, og det kommer et
  varsel i Home Assistant. Ladeinnstillingene røres ikke, så batteriet lades
  fortsatt.
- Urimelige batteriinnstillinger (203/205) hopper over runden; først tre
  ganger på rad regnes som feil.
- Hvert register skrives høyst én gang i minuttet og høyst 40 ganger i timen
  totalt; over det blir skrivingen utsatt. Mislykkede forsøk telles og venter
  stadig lenger.
- Når Home Assistant ikke svarer på 10 minutter, når pluginen stopper eller
  får en uventet feil: salg fra batteriet slås av. SOC og ladestrøm blir
  stående.
- Salg fra batteriet krever en fersk plan: `plan_entity` må være oppdatert de
  siste `plan_max_age_minutes`. Ellers går den tilbake til nulleksport.
- `dry_run: true` logger bare hva som ville blitt skrevet.

## Kilde for målene

`control.source` bestemmer hvor SOC-mål, ladestrøm og salg kommer fra:

- `home_assistant`: leses fra entitetene `soc_entity`, `charge_amps_entity` og
  `export_entity` (automasjoner/maler i Home Assistant regner dem ut).
- `emhass`: add-on-en kjører optimeringen selv, uten automasjoner:
  1. Hvert `emhass.interval_minutes` henter den priser (`sensor.fastpris_kalkulert`,
     Nord Pool), solprognose (Solcast) og behov for utsatte laster
     (`sensor.def_total_hours_*`, «Lad nå») fra Home Assistant, og leser
     batterispenning, SOC og nettspenning rett fra inverteren. Forespørselen er
     den samme som malen i `packages/emhass.yaml` laget (testet mot et ekte
     øyeblikksbilde).
  2. Den kjører `naive-mpc-optim` og henter planen fra `/api/v1/plan`. En plan
     brukes bare når `/api/v1/last-run` sier `ok` (ikke infeasible/feil).
  3. Hvert minutt regnes målene ut fra planens kvarter med de samme reglene som
     før. Med `emhass.publish_prefix` (f.eks. `dev_`) publiseres planen også til
     Home Assistant som `sensor.dev_*`.
  4. Feiler EMHASS, brukes forrige plan; når den blir eldre enn
     `plan_max_age_minutes` slås salg av, og når den er brukt opp røres ingenting.

Fristen for utsatte laster er neste `emhass.deadline_hour` (08) i Home
Assistants tidssone; malen regnet for langt etter midnatt.

## Innstillinger

| Innstilling | Standard | |
|---|---|---|
| `inverters` | (tom) | `name` (brukes i entity_id), `host`, `serial` (dataloggerens serienummer), `port` (8899), `control` |
| `poll_interval` | 30 | Sekunder mellom hver lesing |
| `publish_sensors` | false | Publiser sensorer via MQTT |
| `control.enabled` | true | |
| `control.dry_run` | true | Bare logg |
| `control.min_soc` / `max_soc` | 20 / 90 | |
| `control.max_charge_amps` | 40 | |
| `control.allow_export_mode` | false | Tillat salg fra batteriet (register 244) |
| `control.soc_entity` | `input_text.emhass_deye_set_soc` | Ønsket SOC i % |
| `control.charge_amps_entity` | `input_text.emhass_deye_charge_amps` | Ønsket ladestrøm i A |
| `control.export_entity` | | Entitet som er `on` når planen vil selge |
| `control.plan_entity` | `sensor.soc_batt_forecast` | Hjerteslag fra EMHASS. Må være en sensor som får nytt tidsstempel ved hver publisering; `optim_status` står ofte uendret på «Optimal» og ser da gammel ut |
| `control.plan_max_age_minutes` | 15 | |
| `control.source` | `home_assistant` | `home_assistant` eller `emhass` |
| `emhass.url` | | F.eks. `http://10.10.0.29` |
| `emhass.publish_prefix` | | Publiser planen som `sensor.<prefix>*` |
| `emhass.interval_minutes` | 5 | |
| `emhass.deadline_hour` | 8 | Frist for utsatte laster (Tesla, bereder) |
| `emhass.soc_final` | 0.5 | |
| `dump_registers` | | Bare lesing, f.eks. `140-180,244-285`, logges ved oppstart |

## Forhold til deye-solarmanpy

Dette er etterfølgeren til `deye-solarmanpy` (1.x), men en egen add-on slik at
de kan kjøre side om side mens den nye testes i `dry_run`. `ip` og
`serialnumber` i 1.x-format blir også forstått her (som `inverter1` med
styring) hvis `inverters` er tom.
