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
| `dump_registers` | | Bare lesing, f.eks. `140-180,244-285`, logges ved oppstart |

## Forhold til deye-solarmanpy

Dette er etterfølgeren til `deye-solarmanpy` (1.x), men en egen add-on slik at
de kan kjøre side om side mens den nye testes i `dry_run`. `ip` og
`serialnumber` i 1.x-format blir også forstått her (som `inverter1` med
styring) hvis `inverters` er tom.
