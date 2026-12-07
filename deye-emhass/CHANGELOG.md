# Changelog

## 2.10.0

- Nytt valg `emhass.dev_url` (og `dev_api_token`, `dev_publish_prefix`, standard
  `dev_`): en ekstra EMHASS-instans som får nøyaktig samme data i hver runde
  og publiserer planen sin som `sensor.dev_*`. Den brukes bare til å
  sammenligne, for eksempel en annen lastprognose. Ingenting styres etter den,
  og feil der logges bare som en advarsel.

## 2.9.0

- Færre skrivinger når planen lages på nytt hvert 5. minutt. SOC-målet (262)
  endres ikke for mindre enn 2 % (0,34 V), og ladestrømmen (210) ikke for
  mindre enn 3 A. Et register som ble skrevet for under 10 minutter siden,
  venter med neste endring.
- Unntak som skrives med en gang: nødlading (lav SOC), strømbrudd, start
  eller stopp av salg, og lavere ladestrøm. Lavere ladestrøm betyr mindre
  strøm fra nettet, så det å vente kan aldri øke effekttoppen.
- Før ble 262 og 210 skrevet 10–15 ganger i timen mens batteriet ladet om
  natten, mest fordi målet fulgte SOC opp ett og ett prosentpoeng.

## 2.8.0

- Nytt valg `emhass.api_token` for EMHASS 0.19+, som krever token på API-et.
  Det sendes som `Authorization: Bearer <token>` på alle kall. Tomt valg
  sender ingen token, slik som før.
- Svar med feilkode fra `/api/v1/last-run` og `/api/v1/plan`, for eksempel
  401, regnes nå som feil og logges som det. Før ble de tolket som «ingen
  plan».

## 2.7.0

- Strømbrudd (nettspenning under 50 V, inverteren går som UPS): ladestrømmen
  (210) settes til `max_charge_amps` i hver runde, før alt annet og også ved
  feil, uten plan eller uten svar fra Home Assistant. Før skjedde det bare
  når planen var fersk, så en feil eller gammel plan kunne la 210 stå på 0,
  og solen kunne ikke lade batteriet.
- Strømbrudd oppdages på status for nettilkobling (register 194, 0 =
  off-grid) eller nettspenning under 50 V. En lesefeil beholder siste kjente
  tilstand, og salg slås av med en gang nettet faller.
- Når pluginen stopper eller får feil og styrer ladestrømmen (kilde emhass
  eller `charge_amps_entity` satt), settes 210 til `max_charge_amps`. Det
  retter også en 0 etter et krasj.
- Kjent begrensning: sikringen virker bare mens pluginen kjører og når
  loggeren. Home Assistant og nettverket til inverteren bør stå på UPS-kursen.

## 2.6.0

- Batteriprosenten regnes fra spenningen korrigert for strømmen
  (spenning + strøm x indre motstand, `emhass.battery_resistance_mohm`,
  standard 10 mΩ, 0 slår av). Før hoppet prosenten ca. ±6 % mellom lading og
  utlading med 4 kW, så EMHASS-planen vekslet mellom å lade og selge flere
  ganger i timen.
- Mens batteriet selger senkes spenningsmålet (262) med spenningsfallet ved
  målt effekt (høyst 1,5 V, aldri under `min_soc`, og aldri så langt at
  redningsregelen slår inn).
  Før stoppet Deye salget for tidlig fordi spenningen under last nådde målet.
  Senkingen følger målt effekt (aldri mer enn planlagt), i steg på 0,1 V, og
  262 skrives ikke på nytt for små endringer i den.
- Redningsregelen slår inn under 28 % (korrigert), eller når ukorrigert
  prosent er mer enn 4 under det, så et stort spenningsfall ikke skjuler et
  tomt batteri.
- Effekten summeres fra alle inverterne (en som ikke svarer teller 0), og
  den korrigerte spenningen holdes innenfor gyldig område.

## 2.5.2

- `Total Grid Production` (0x3F/0x40) har `state_class: total` i stedet for
  `total_increasing`. Telleren går ned mens inverteren lader batteriet fra
  nett, så Home Assistant fikk negative timer og filteret i pluginen logget
  «holding» hele natten.

## 2.5.1

Rettelser etter Fable-gjennomgang av salgsbitene (274 bit 0, 280 bit 8):

- Hvilke biter pluginen har slått av lagres i `/data/sell_bits.json` før
  første skriving, og slås på igjen etter neste oppstart hvis et krasj, en
  stopp eller en mislykket gjenoppretting etterlot dem av. Det skjer også
  når salg ikke lenger er tillatt.
- Bitene slås bare på igjen når 244 er bekreftet tilbake på nulleksport.
- Bitene slås ikke lenger på bare fordi pluginen finner Selling First. Feil
  og manuell Selling First på panelet lar dine egne innstillinger være.
- Salg starter ikke når en bit er slått på igjen fra panelet mellom to salg
  (gammel bekreftet verdi ble brukt).
- Ingen veksling av, på, av når én av bitene ikke kan slås av.
- Dry run skriver aldri til 274/280.
- Klarer den ikke å lagre tilstanden, selger den ikke.
- `timeout` 30 → 60 s, så stoppen rekker å rydde.
- Rydding etter en tidligere kjøring skjer også i dry run, og når styringen
  er slått av (da bare 244 → 2 og bitene på, aldri noe annet).
- Bitene leses på nytt før hvert salg, så en lesefeil kan ikke gi salg med
  en bit på.
- Gjenoppretting som ikke lykkes venter stadig lenger (1 min til 1 t) og gir
  varsel i Home Assistant etter fem forsøk.
- Ødelagt tilstandsfil gir gjenoppretting av begge biter i stedet for krasj.
  Filen og mappen synkroniseres til disk.
- Dry run fyller ikke lenger opp skrivegrensen per time.

## 2.5.0

- «Grid»-lading av var ikke nok, Deye solgte fortsatt ikke fra batteriet.
  «Grid Peak Shaving» (bit 8 i register 280) slås nå også av mens den
  selger, og på igjen etterpå. Salg starter først når begge er bekreftet av.
- Et vanlig salgsstopp slår bare på igjen det pluginen selv slo av. Alt
  slås på igjen bare når salgsmodus blir funnet uten at pluginen satte den
  (krasj).

## 2.4.0

- Salg fra batteriet virket ikke: i Selling First dekket Deye bare sin egen
  lastutgang (ca. 0,9 kW) og huset kjøpte resten, når «Grid»-lading var
  krysset av i tidsluke 1 (register 274 = 5). Mens den selger slås nå bit 0
  i register 274 av, og på igjen når salget stopper, ved stopp, ved feil og
  når salgsmodus blir funnet på ved oppstart. Bare den ene biten kan endres.

## 2.3.1

- Rettet (funnet i første ekte kjøring): en liten planlagt lading (f.eks.
  -90 W) mens huset kjøper strøm ble tolket som sollading og satte målet til
  30 %, så batteriet ble tømt i stedet for spart. Batterieffekt innenfor
  100 W regnes nå som hvile (låst), og sollading mens huset kjøper beholder
  nåværende mål i stedet for 30 %.

## 2.3.0

- Planen ser så langt fram som det finnes priser, 24-48 timer (i praksis til
  midnatt i morgen når morgendagens priser er kjent, ca. 35 timer), i stedet
  for alltid 24 timer. Da ser EMHASS også neste dags topper og kan lade
  mellom dem. `delta_forecast_daily` sendes med.

## 2.2.2

- En manglende `soc_entity`/`charge_amps_entity`/`export_entity`/`plan_entity`
  betyr «ikke i bruk», ikke en innebygd standard. Et skjema som dropper tomme
  felt kan dermed ikke skru på styring av SOC og ladestrøm. Inngangene logges
  ved oppstart.
- Salg av (244 -> 2) sjekkes hver runde med en fersk lesing, uten rate limit,
  tak eller back-off, og prøves på nytt med ny tilkobling, også ved stopp.
- Ved salg settes SOC-gulvet (262) før 244 -> 0; salg nektes hvis SOC-målet
  ikke er lovlig.
- Ved feil-lås sjekkes salg av hvert 5. minutt i stedet for hvert minutt.
- Rettet: sensorpublisering krasjet (manglende variabler etter omskriving).

## 2.2.1

- Sollading regnes ut fra planen (sol minus forbruk): når batteriet lader fra
  sola mens huset kjøper litt, heves ikke målet, så inverteren ikke begynner
  å lade fra nettet.

## 2.2.0

- Nye regler for `source: emhass`: når planen ikke kjøper strøm, settes målet
  til 30 % og ladestrømmen til maks, så inverteren balanserer selv (dekker
  forbruket fra batteriet og lader med sol). Batteriet låses bare når planen
  kjøper strøm og vil spare det til senere.
- Ladestrømmen er aldri 0 når sola kan lade: register 210 begrenser også
  lading fra sol, og 0 A ved «hvile» (som i HA-automasjonen) blokkerte det.

## 2.1.0

- Ny kilde `control.source: emhass`: add-on-en kjører EMHASS-optimeringen selv
  i bakgrunnen, henter planen fra `/api/v1/plan` og regner ut målene, så
  automasjonen, `rest_command` og malsensorene i Home Assistant ikke trengs.
- Utsatte laster (bil, bereder) er en liste i innstillingene.
- Batterispenning, SOC og nettspenning leses rett fra inverteren, med
  sjekk av at spenningen er rimelig.
- Optimerer ikke på manglende priser, solprognose eller timer.
- Timepriser legges på riktig kvarter (malen la prisendringer opptil 45 min
  for sent), og fristen til kl. 08 er riktig over midnatt og ved sommertid.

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
