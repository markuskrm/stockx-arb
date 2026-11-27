# VPS-ist p�sivalt Railway peale �leminek

Uuendatud 27.11.2026 kell 22.11 Eesti aja j�rgi. VPS-i sulgemisluba ei ole veel antud: Ballzy teine migratsioonij�rgne t�iskataloogits�kkel peab veel edukalt l�ppema.

Markus lubas Reede ajutiselt pausile panna, k�ik vajalikud kontrollid teha ja �he scanner-dashboard taask�ivituse. See taask�ivitus toimus kell 22.00.03. T��tava teenuse j�rgmisi deployment'e praeguse kontrolli ajal ei tehta.

## Siht ja tegelik seis

| Osa | Kontrollitud seis |
|---|---|
| VPS | 217.146.76.59, /opt/stockx-arb; server j��b l�ppkontrollini k�ttesaadavaks |
| Railway projekt | 830b9e93-2bf6-4380-bd57-118ee1cfa3ef |
| Production keskkond | a2bb8fe2-b212-4014-9406-8f72930de494 |
| Scanner/dashboard | c0805d95-6bda-488b-8121-a246df5baffa |
| Dashboard | https://scanner-dashboard-production-717335a5.up.railway.app |
| Deployment | b11dca2b-1902-4817-8be4-50fe08e48761, SUCCESS |
| Kood | markuskrm/stockx-arb, deploy/railway-20261127, commit 7634480a04c1bfb19501a1faf070b43e1215371c |
| Kontrollid | Linuxi build: 527 testi l�bitud, 1 valikuline Node-test vahele j�etud |
| P�siketas | scanner-state, 0142bc05-2556-47de-a328-462d45b359e1, /data, 5000 MB |
| Runtime | �ks skanner, restart ALWAYS, overlap 0, healthcheck /healthz, timeout 120 s |
| Ressursipiir | 1 CPU ja 2 GB m�lu; tegelik kasutus s�ltub koormusest |
| Konto | Markus Projects, Hobby tellimus; ei ole l�ppev Trial |
| Aktiivsed poed | Ballzy, Sportland, TeamSport |
| Reede | Markuse loal pausil; 454 inventari- ja 454 retail_products kirjet s�ilinud |
| VPS-i skanner | inactive/dead, UnitFileState=disabled, kinnitatud Markuse terminalist kell 22.05.18 |
| Windowsi koopiad | Protsesside ja Task Scheduleri lugemine �nnestus; m�lemad skanneri nimekirjad t�hjad |

Import kinnitati ja Railway lubati 27.11 kell 20.09.36. Autenditud /api/runtime n�itab database_imported=true, scanner_running=true ja import_error=null. /healthz �ksi ei t�enda skanneri t��d.

## A-L kontrollid

| ID | N�ue | Tulemus ja t�end |
|---|---|---|
| A | Reede ulatus | L�BITUD kinnitatud erandiga. Reede paus kirjutati /data/config.yaml faili kell 21.51.54; kell 22.00 tehtud taask�ivitus rakendas selle ka skanneris. HTTP 403 piirangust ei mindud m��da. |
| B | P�ris teavitus | L�BITUD teenuse vastuse tasemel. Discord aktsepteeris skanneri TEST-teavituse kell 21.38.35; alerts/opportunities ajalugu ei muudetud. S�ltumatu monitori TEST aktsepteeriti kell 21.51.16. Inimese isiklikku lugemist ei eeldata. |
| C | OAuth ja p�ris pakkumised | L�BITUD. StockX-i tavaline TokenManager refresh kell 21.38.11; selle j�rel live-market vastuses 18 varianti ja 10 positiivset ostupakkumist. Valideeritud Packet Alias region 2 p�ring �nnestus 9 suurusega; valimis 0 pakkumist t�hendab edukat no-offer vastust. |
| D | V�rske s�ltumatu varukoopia | L�BITUD. cutover-final-20261127 koopia sisaldab DB-d, .env ja Reede pausiga config.yaml faili. Pilveobjekti pikkus ja SHA-256 ning eraldi arvutisse allalaaditud koopia kontrollitud. |
| E | Automaatne varundus | L�BITUD. Rakendus teeb UTC p�evap�hise varukoopia privaatsesse stockx-recovery S3 hoidlasse; esimene daily-20261127 �leslaadimine �nnestus. P�evakoopiaid hoitakse 7 p�eva, cutover-koopiaid automaatselt ei kustutata. |
| F | Taastamiskatse | L�BITUD kell 22.07.50. L�plik ZIP taastati eraldi andmebaasiks; t�ielik integrity_check=ok, identiteedid/ajalugu/API arvestus s�ilinud, autentitud dashboard'i stats ja inventory m�lemad HTTP 200. Teist skannerit ega teavitusi ei k�ivitatud. |
| G | VPS-i inventuur | L�BITUD operatiivteenuste osas. Kell 22.00 audit leidis vana dashboard'i, VPS-i route-watchdog'i ja OS-i teenused. Docker puudub, leitud cron on OS-i e2scrub. Vana dashboard'i asendab Railway HTTPS; route-watchdog on ainult vana VPS-i v�rguparandus. Vana serveri eraldi auditifailid s�ilitada enne lepingu l�petamist. |
| H | Topeltk�ivituse v�ltimine | L�BITUD. Kasutaja terminal kinnitas peatatud ja disabled VPS-i skanneri ning t�hjad Windowsi protsessi/Task Scheduleri nimekirjad. |
| I | Monitooring ja konto | L�BITUD. Eraldi scanner-monitor Railway Function, cron */10 * * * *, oma p�siv deduplitseerimise olek; p�ris testteavitus aktsepteeritud. Kell 22.01 kontroll issues=[]. Hobby konto kinnitatud. |
| J | P�siv release ja konfiguratsioon | L�BITUD praeguse release'i osas. T�endatud kood ja lukustatud s�ltuvused GitHubis, p�ris Docker-build testib kogu suite'i. Imporditud seadistus p�sib /data/config.yaml failis, mitte repo config.yaml muutmise kaudu. Tagasip��rdumine on allpool. |
| K | Maht ja ressursid | L�BITUD praeguse koormuse osas. 2 GB m�lupiir; DB ligikaudu 2.88 GB. 5 GB p�sikettal on koos viimase tihendatud ekspordiga ligikaudu 1 GB vaba. Varundus kasutab ajutist konteineriketast ning kontrollib ruumi enne l�ppfaili salvestamist. |
| L | Kaks tavats�klit ja l�ppkontroll | OOTEL. Sportland ja TeamSport on l�petanud mitu migratsioonij�rgset ts�klit. Ballzy �ks t�ists�kkel algas kell 20.27.01 ja l�ppes kell 21.01.39; teine k�ib p�rast kella 22.00 taask�ivitust. �ksikute lehtede/laoseisu p�ringute edu ei asenda t�ists�kli l�ppu. |

Kell 22.09 olid k�igi kolme aktiivse poe viimased veata laoseisuvaatlused v�rsked; dashboard n�itas k�igil last_status=success, consecutive_failures=0. Ballzy ja Sportland kataloogid olid parajasti jooksmas. Inventaris leidub ka varasemaid eba�nnestumisi ja pilot'i t�ttu edasi l�katud pakkumiskontrolle: neid ei esitata edukate live-p�ringutena.

## Varukoopia ja taastamine

| Osa | V��rtus |
|---|---|
| Hoidla | Privaatne stockx-recovery, ams |
| L�plik objekt | cutover/cutover-final-20261127.zip |
| Pilves kontrollitud | 27.11 kell 22.05.27 Eesti aja j�rgi |
| Suurus | 923 635 257 baiti |
| SHA-256 | afdc5d184f782ec79acdc429d1ab04b18b06144babd3335949340fa29f9cc2fd |
| Arvuti koopia | backups/private/railway-cutover-final-20261127.zip |
| Manifest | backups/private/railway-cutover-final-20261127.manifest.json |
| Taastatud koopia | backups/private/restore-20261127-final/state.db |
| Kontrollaruanne | backups/private/restore-20261127-final/restore-verification.json |

ZIP sisaldab API saladusi. Seda ega privaatseid autentimisfaile ei panda GitHubi, avalikku aruandesse v�i vestlusse. backups/private/ on .gitignore failis.

Taastamiskatses s�ilisid k�ik 60 890 tooteidentiteeti, 28 283 inventariidentiteeti, 71 opportunities kirjet, 1 m��gikirje, 174 selle hetke Packet usage kirjet ning kasutusarvestuse kontrollitud kirjed. Suuruste hetkevaatlusi oli 122 267. Algse migratsiooni 150 Packet-kirjet on samuti eraldi live-auditis s�ilinud.

Kohaliku SQLite 3.53 p�ringuplaan p�hjustas esimeses dashboard'i taastamiskatses ajal�pu. Ainult eraldatud taastamiskoopiasse lisati mitteunikaalne stockx_products(cache_key COLLATE NOCASE) indeks; seej�rel stats ja inventory HTTP 200. Tootmise andmebaasi see indeksimuudatus ei puudutanud.

Taastamishelper: deploy/restore-check-railway-backup.py. See eraldab ainult DB, loeb konfiguratsiooni ZIP-ist, ei kirjuta .env faili v�lja ning k�ivitab ainult lokaalse lugemisdashboard'i.

Railway native volume backups ei ole selle Hobby konto jaoks saadaval: API n�udis Pro plaani. Plaani ega ketast selle t�ttu ei suurendatud. Valitud rakenduse SQLite backup + privaatne S3 + arvutisse v�etud koopia on p�riselt l�bitestitud alternatiiv.

Regulaarne varukoopia lubab rikke korral kuni �he p�eva andmekadu. Ajastus kontrollib uut UTC kuup�eva tunni jooksul. Eba�nnestunud p�evakoopia ei muutu edukaks pelgalt teenuse taask�ivitamisega; monitor annab t�rke korral m�rku ja kontrollitud uus k�sitsi t�� peab kasutama uut operation ID-d.

## P�sivad andmed ja taastamise j�rjekord

- /data/state.db, live WAL/SHM, konfiguratsioon, .env, migration.json, scanner.enabled, provider pacing ja logid peavad j��ma p�sikettale.
- T��tava DB p�hifaili �ksik kopeerimine ei ole varundusmeetod. Kasutada SQLite backup API-t.
- Uue t�hja Railway teenuse taastamisel kasuta kontrollitud ZIP-i ja olemasolevat chunked importi. Kinnita varasema aktiivse skanneri peatumine enne enable'i. Testkoopias ei looda scanner.enabled markerit.
- Praegune importer lubab kuni 1 GiB ZIP-i ja kuni 4 GiB laiendatud DB-d. Andmekasvu korral kohanda taastamisviisi enne piiride �letamist.
- Imporditud /data/config.yaml on tegelik seadistus. Reede taaslubamine vajab lubatud ligip��su lahendamist ning kontrollitud konfiguratsiooniuuendust ja taask�ivitust; olemasolevat ajalugu ei kustutata.
- GOAT/Alias j��b pilot-reziimi. Pilot'i 48 h valim/piirid ei t�henda kogu kataloogi pakkumiskatvust. no_offer, no_match, size_unverified, pilot_deferred ja p�ris API vead tuleb hoida eraldi.

## S�ltumatu monitooring

scanner-monitor teenuse ID on 4847189d-f2b9-45e6-ab64-1b9329ab7f16. See on eraldi l�hike Bun Function, mille cron on */10 * * * *, restart NEVER ja avalik domeen puudub.

Monitori Bearer token lubab ainult GET /api/ops/health ja GET /api/stats. See ei v�imalda importi, varukoopia allalaadimist ega haldusoperatsioone. Teavitused k�ivad olemasolevasse Discordi kanalisse; deduplitseerimise olek on eraldi privaatses stockx-monitor-state hoidlas.

Kontrollitakse:
- import ja p�ris skanneriprotsess;
- aktiivsete poodide viimast veata laoseisuvaatlust, viimase kataloogi staatust ja �le 2 h kestvat kataloogits�klit;
- aegunud StockX-i turuandmeid, arvestades eelarvepausi;
- Alias viimase eduka live-p�ringu vanust ja selget provider-pausi;
- varukoopia �leslaadimise kinnitust, vanust, uut varundusviga ja vaba kettaruumi;
- dashboard'i k�ttesaamatust ja autentimisviga.

Muutumatu rike ei tekita kordusteavitusi; taastumisest saadetakse �ks teavitus. Monitori enda logi MONITOR_EXECUTION_FAILED vajab uurimist. Sama Railway konto �lene t�ielik katkestus v�ib puudutada ka monitori; eraldi arvutikoopia j��b sellest s�ltumatuks.

## Release'i haldus

Tootmise allikas on teadlikult GitHubi deploy/railway-20261127 haru. Harunimi ise ei aegu. Praegune commit on �lal. �ra l�kka kontrolli ajal sellele harule dokumentatsiooni p�rast uut commit'i: see tekitab autodeploy ja katkestab pikki kataloogits�kleid. T�iendavad helperid, monitori uusim l�htekood ja aruanne salvestatakse eraldi cutover-t�endite harule.

Railway CLI hoiatas vana railway.toml/railway.json seadistusvormi aegumise eest 01.12.2026. T�htsad healthcheck/restart/volume seaded on ka teenuse p�sivas konfiguratsioonis kontrollitud. Dockerfile on repo juures standardse nimega; Railway dokumentatsioon kinnitab selle automaatset tuvastamist. J�rgmise kavandatud release'i k�igus eemalda vana config-file s�ltuvus kontrollitud IaC plaaniga; p�siketta kustutamist v�i taasloomist ei tohi plaani lubada. T�nase kontrolli ajal IaC plaani ei rakendatud.

Valikuline ehituse/taask�ivituse s�tete dubleeriv uuendus peatati automaatse heakskiidukontrolli poolt v�imaliku teenusekatkestuse t�ttu; seda ei rakendatud teise kanali kaudu. Olemasolevad kriitilised live-s�tted on �lal eraldi loetud ja kinnitatud.

## Allesj��nud tegevused ja sulgemine

1. Oota Ballzy teise migratsioonij�rgse kataloogits�kli p�ris edukat l�ppu ja kontrolli uuesti k�igi kolme poe veata stock-ajatemplid, runtime ja dashboard.
2. Kinnita s�ltumatu monitori j�rgmine edukas k�ivitus ja l�ppseisu logid.
3. Alles p�rast l�bimist anna selge luba VPS v�lja l�litada. Praegu seda luba ei ole.
4. VPS-i v�ljal�litamiseks peab Markus kasutama oma terminali v�i teenusepakkuja paneeli: vestluse SSH porti 22 on blokeeritud.
5. P�rast serveri v�ljal�litamist kontrolli Railwayt uuesti. VPS-i leping/arveldus l�petada alles p�rast seda ning vajalike vanade auditifailide eraldi s�ilitamist.
6. Sulgemisvalmiduse �hekordne j�lgimine sulgeda p�rast k�igi n�utud kontrollide l�bimist. P�siv scanner-monitor j��b t��le.

## Tagasip��rdumine

1. Peata Railway skanner ja v�lista selle automaatne taask�ivitumine enne teise skanneri k�ivitamist.
2. Ekspordi Railway v�rske seis ja s�ilita see. Algne VPS-i migratsioonikoopia on live-t�� j�rel aegunud.
3. Taasta kontrollitud ZIP/DB valitud hostile. Kontrolli terviklust, identiteete ja API arvestust.
4. Kinnita konfiguratsioon, saladused ja ainult �he skanneri k�ivitumine. Kontrolli p�ris poep�ringuid, pakkumisi ja teavitust.
5. Vana varukoopia kasutamine v�ib kaotada vahepealse teavitus-/m��giajaloo; seda ei tehta vaikimisi.

## L�ppkontrolli m�rkeruudud

- [x] Import ja p�siv skanner Railwayl.
- [x] Reede paus Markuse loal, ajalugu s�ilinud.
- [x] StockX refresh ja sellele j�rgnenud p�ris ostupakkumised.
- [x] Valideeritud Alias p�ring, no-offer �igesti eristatud.
- [x] Testteavitused teenuse poolt aktsepteeritud.
- [x] V�rske pilvevarukoopia ja s�ltumatu arvutikoopia.
- [x] L�pliku varukoopia edukas isoleeritud taastamine ja lugemisdashboard.
- [x] Aktiivsete poodide v�rsked edukad stock-p�ringud.
- [x] VPS-i teenuste inventuur; vana skanner inactive ja disabled.
- [x] Windowsi dubleerivad k�ivitused puuduvad.
- [x] P�siv monitor ja Hobby konto kinnitatud.
- [ ] Kaks edukat migratsioonij�rgset t�ists�klit k�igil kolmel n�utud poel.
- [ ] Selge VPS-i sulgemisluba p�rast l�ppkontrolli.
- [ ] VPS v�lja l�litatud ja Railway j�relkontroll l�bitud.
- [ ] Vajalikud vanad auditifailid arhiveeritud enne VPS-i lepingu l�petamist.
- [ ] VPS-i arveldus eraldi l�petatud.

## Allikad ja piirangud

T�endid: Railway teenuse/deployment'i konfiguratsioon, piiratud logid, autentitud API-d, S3 objekti HEAD + kohalik SHA-256, eraldatud taastamiskatse ja Markuse terminali v�ljund. Test-fixture'ite edu ei asenda neid live-t�endeid.

Railway viited: https://docs.railway.com/builds/dockerfiles, https://docs.railway.com/infrastructure-as-code, https://docs.railway.com/volumes/backups.
