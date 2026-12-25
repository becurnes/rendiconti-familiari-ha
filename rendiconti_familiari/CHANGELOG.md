# 1.10.2

- Companion supporta HTTPS su un indirizzo IPv4 privato nella sottorete autorizzata, senza DNS. Il certificato deve includere quell’indirizzo nel campo SAN di tipo IP. L’accesso tramite nome DNS resta compatibile.
- Il collegamento tra i due servizi in modalità IP richiede rendiCo 1.10.2 e Autorimessa 2.0.4. Copiare il solo certificato pubblico di rendiCo nella cartella di configurazione di Autorimessa come rendico-public.pem. Gli invii non confermati restano in coda.
- Nessuna migrazione dei dati. Le porte e le scritture restano disattivate per impostazione predefinita. Creare un backup prima di aggiornare.

# 1.10.1

- Collegamento facoltativo a Companion per iPhone per consultare saldi, arretrati e ultime spese senza scaricare i movimenti bancari.
- Con la scrittura abilitata, le nuove spese condivise sono registrate una sola volta anche in caso di invio ripetuto.
- Accesso HTTPS e scritture disattivati per impostazione predefinita. Il collegamento cifrato con Autorimessa richiede la versione 2.0.3 e la configurazione di entrambi i servizi. Prima di aggiornare, crea un backup.

# 1.10.0

- Riceve da Autorimessa le cancellazioni dei rifornimenti e rimuove le relative registrazioni contabili. I movimenti bancari importati restano disponibili.

# 1.7.0

- Interfaccia rinominata rendiCo e pagina Statistiche con filtri per persona, anno e date.
- Archivio mensile dei movimenti BPER in entrata e in uscita, con riconoscimento dei duplicati e attribuzioni visibili.
- Stampa del mese contabile o di un intervallo per data, con impaginazione più chiara e orario di preparazione.
- Esportazione .stampa58 per Ponte Termico e HOIN, oltre alla stampa da browser e al formato .rendiconto.

# 1.6.0

- Importazione mensile da file Excel .xls BPER e CSV con selezione e assegnazione delle uscite.
- Lettura dei file Excel in un processo separato con limiti di tempo e memoria.
- Versamenti imputabili agli arretrati mantenendo la data dell’incasso.
- Riepilogo per persona in tabella e stampa individuale o complessiva.
- Rimozione del collegamento bancario e dei relativi file locali.

# 1.5.1

- Accesso HTTP locale facoltativo tramite indirizzo IPv4, sottorete autorizzata e password dedicata.
- Open Banking rimane accessibile dal pannello Home Assistant.

# 1.5.0

- Accesso facoltativo dalla LAN su HTTPS con certificato dedicato, filtro IPv4 e autenticazione separata.
- Le richieste dirette usano lo stesso registro. Il collegamento e la consultazione tramite Enable Banking restano nel pannello Home Assistant.

# 1.4.0

- L’accesso avviene dal pannello Home Assistant anche via VPN. Rimossi il listener 8100, la password dedicata e il mount dei certificati Home Assistant.
- Server con limiti di connessione, concorrenza e dimensioni delle richieste. L’esecuzione del servizio avviene con un utente senza privilegi dopo l’assegnazione dei permessi dei file esistenti.
- Le chiamate Enable Banking rispettano un limite temporale complessivo. Il registro rimane disponibile durante le richieste alla banca.

# 1.3.1

- Accetta entrambi i domini ufficiali di autorizzazione di Enable Banking per il collegamento BPER.

# 1.3.0

- Collegamento BPER in sola lettura con Enable Banking per uso personale.
- Anteprima manuale delle uscite del mese, con scelta delle spese da registrare.

# 1.2.0

- Mostra per persona gli arretrati ancora aperti, con importo e mese di origine.
- Registra gli acconti direttamente sul mese arretrato.
- Riporta gli arretrati nella stampa da browser e nell’esportazione per ScontrinoStudio 6.5.

# 1.1.0

- Accesso diretto da browser su LAN e VPN, attivabile con una password dedicata.
- Esportazione del rendiconto per ScontrinoStudio 6.4 su Mac.
