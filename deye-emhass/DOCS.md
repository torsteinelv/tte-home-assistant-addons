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

Pluginen kan bare skrive fem registre:

| Register | Hva | Lovlige verdier |
|---|---|---|
| 210 | Maks ladestrøm | 0 til `max_charge_amps` (aldri over 40 A) |
| 262 | Spenningsmål tidsluke 1 | `min_soc`-`max_soc` gjort om til spenning, aldri over batteriets float-spenning (register 203) eller under tom-spenning (205) |
| 244 | Arbeidsmodus | 2 = nulleksport, 0 = selge (bare med `allow_export_mode`) |
| 274 | «Grid»-lading tidsluke 1 | Bare bit 0 kan endres, resten av registeret blir aldri rørt (bare med `allow_export_mode`) |
| 280 | Grid Peak Shaving | Bare bit 8 kan endres, resten av registeret blir aldri rørt (bare med `allow_export_mode`) |

Mens den selger, slås «Grid»-lading i tidsluke 1 og «Grid Peak Shaving» av.
I Selling First dekket Deye bare sin egen lastutgang og solgte ingenting
(målt 3. desember 2026); peak shaving hindrer salg fra batteriet. Begge slås
på igjen med en gang salget stopper, når pluginen stopper, ved feil, og hvis
pluginen har krasjet (hvilke biter den slo av lagres i `/data/sell_bits.json`).
De slås bare på igjen hvis det var pluginen som slo dem av. Salg starter
først når begge er bekreftet av. Taket mot nettet
ligger uansett i EMHASS (`maximum_power_from_grid`).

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

- `home_assistant`: leses fra `soc_entity`, `charge_amps_entity` og
  `export_entity` (automasjoner/maler i Home Assistant regner dem ut).
- `emhass`: add-on-en kjører optimeringen selv, uten automasjoner.

Med `emhass` er delingen slik: add-on-en eier optimeringen og batteriet. Det
som er spesielt for huset blir i Home Assistant som vanlige sensorer: prisen
(`sensor.fastpris_kalkulert`, Nord Pool), solprognosen (Solcast) og per
utsatt last (bil, bereder) en sensor med timer den trenger og en valgfri
«kjør nå»-bryter (`emhass.deferrable_loads`). Styring av bilen selv er fortsatt
en automasjon i Home Assistant som følger den publiserte planen.

Slik går det:

1. I bakgrunnen, hvert `emhass.interval_minutes`, leses batterispenningen fra
   inverteren og sensorene over fra Home Assistant. Mangler priser (under 4
   timer), solprognose eller timer for en last, optimeres det ikke den runden.
   Prisene legges per kvarter etter tiden de gjelder for. Planen ser så langt
   fram som det finnes priser (24-48 timer), så morgendagens topper kommer med
   når Nord Pool har publisert dem.
2. `naive-mpc-optim` kjøres, og planen hentes fra `/api/v1/plan`. Den brukes
   bare når `/api/v1/last-run` sier `ok`, kjøringen var en
   `naive-mpc-optim`, og planen er fra etter forespørselen.
3. Med `emhass.publish_prefix` publiseres planen også til Home Assistant
   (`""` = vanlige navn som `sensor.p_batt_forecast`, `dev_` =
   `sensor.dev_*`). Feiler publiseringen, brukes planen likevel.
4. Hvert minutt regnes målene ut fra planens rad for nå (EMHASS kan starte
   planen et halvt kvarter fram). Mangler verdier i raden, eller er planen eldre
   enn 4 x `plan_max_age_minutes`, endres ingenting. Salg krever en plan nyere
   enn `plan_max_age_minutes`. Reglene, første som passer gjelder:

   | Planen | SOC-mål | Ladestrøm | Salg |
   |---|---|---|---|
   | SOC under 30 % | 30 % | maks | nei |
   | batteri ut, nett ut (selger) | planens | 0 | ja |
   | nett kjøper ikke (≤ 100 W) | 30 % | maks | nei |
   | batteri lader fra sol, nett kjøper litt | nåværende | maks | nei |
   | batteri lader fra nettet | max(planens, nå) | effekt / spenning / 2 | nei |
   | batteri ut, nett kjøper | planens | 0 | nei |
   | batteri hviler (±100 W), nett kjøper | nåværende (låst) | 0 | nei |

   Utgangspunktet er at inverteren styrer selv: når planen ikke kjøper strøm,
   går målet ned til 30 % og inverteren dekker forbruket fra batteriet og lader
   med sol i nulleksport. Ladestrømmen (register 210) begrenser også lading
   fra sol, så den står på maks her; med målet på 30 % lades det ikke fra
   nettet. EMHASS griper bare inn for å lade fra nettet i billige timer, selge
   i dyre timer, eller spare batteriet når det kjøpes strøm (vinter). Faller
   nettet ut, lades det med maks strøm.

   Hvor mye av ladingen som kommer fra nettet regnes ut fra planen: lading
   minus solstrøm til overs etter forbruk og utsatte laster (`P_PV`,
   `P_Load`, `P_deferrable*`). Er det under 100 W, regnes det som sollading,
   og målet heves ikke (et høyere mål ville fått inverteren til å fylle på
   fra nettet). Dette er reglene fra den gamle
   Node-RED-flyten («Oppdater status») kombinert med automasjonen «EMHASS: Styr
   Deye Inverter».

5. Urimelig batterispenning (utenfor 42-59,5 V) gjør at runden hoppes over.

Fristen for utsatte laster er neste `emhass.deadline_hour` i Home Assistants
tidssone (riktig også over midnatt og ved sommertid). Tidssonen hentes fra Home
Assistant; før den er kjent optimeres det ikke.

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
| `emhass.api_token` | | Token for EMHASS 0.19+ (`EMHASS_API_TOKEN` hos EMHASS). Sendes som `Authorization: Bearer`. Tom = ingen token |
| `emhass.publish_prefix` | (av) | Publiser planen som `sensor.<prefix>*`; `""` = vanlige navn |
| `emhass.dev_url` | | EMHASS-instans til sammenligning, f.eks. `http://10.10.0.29`. Den får samme data som den ekte i hver runde og publiserer planen med `dev_publish_prefix`. Ingenting styres etter den, og feil der påvirker ikke styringen |
| `emhass.dev_api_token` | | Token for dev-instansen |
| `emhass.dev_publish_prefix` | `dev_` | |
| `emhass.deferrable_loads` | bereder + bil | Liste med `hours_entity` og valgfri `rush_entity` |
| `emhass.interval_minutes` | 5 | |
| `emhass.deadline_hour` | 8 | Frist for utsatte laster (Tesla, bereder) |
| `emhass.soc_final` | 0.5 | |
| `emhass.battery_resistance_mohm` | 10 | Indre motstand i batteribanken. Brukes til å korrigere spenningen for strømmen før den gjøres om til prosent, og til å senke målet med spenningsfallet når batteriet lader ut. 0 slår av. |
| `dump_registers` | | Bare lesing, f.eks. `140-180,244-285`, logges ved oppstart |

## Forhold til deye-solarmanpy

Dette er etterfølgeren til `deye-solarmanpy` (1.x), men en egen add-on slik at
de kan kjøre side om side mens den nye testes i `dry_run`. `ip` og
`serialnumber` i 1.x-format blir også forstått her (som `inverter1` med
styring) hvis `inverters` er tom.
