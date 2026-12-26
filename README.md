# Traghetto

Client SFTP/SSH per Linux e macOS con il flusso di lavoro di WinSCP. È un'applicazione
scritta da zero (Python + GTK4), non una conversione di WinSCP, e non è affiliata
al progetto WinSCP.

## Installazione

Copia la cartella del progetto sul computer, poi:

```bash
./install.sh
```

Lo script non usa `sudo`: se manca qualcosa dice cosa installare. Servono GTK 4,
libadwaita 1.5 o più recente, PyGObject e OpenSSH.

| Sistema | Dipendenze |
|---|---|
| Ubuntu 24.04+ / Debian 13+ | `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-secret-1 openssh-client` |
| Fedora | `sudo dnf install python3-gobject gtk4 libadwaita libsecret openssh-clients` |
| Arch | `sudo pacman -S --needed python-gobject gtk4 libadwaita libsecret openssh` |
| macOS (Apple silicon) | `brew install python pygobject3 gtk4 libadwaita adwaita-icon-theme` |

Su Linux le password vanno in un portachiavi «Secret Service» (GNOME Keyring o KWallet),
su macOS nel Portachiavi. Per disinstallare: `./install.sh --uninstall`.

**Stato delle prove:** usato e provato solo su Ubuntu 26.04. Il supporto a Fedora, Arch
e macOS non è ancora stato provato su quei sistemi.

### DMG per macOS (trascina e basta)

GitHub Actions costruisce un DMG con dentro Python e GTK: nel repository, scheda
**Actions** → *DMG macOS* → ultima esecuzione riuscita → **Artifacts**. Serve macOS 15
o successivo su Apple silicon.

L'app non è notarizzata da Apple: al primo avvio macOS la blocca e va autorizzata da
*Impostazioni di Sistema → Privacy e sicurezza → Apri comunque*.

### Differenze su macOS

- L'app finisce in `~/Applications/Traghetto.app` e usa Python e GTK di Homebrew.
- Il terminale SSH si apre in Terminal.app (nelle Preferenze: `open -a iTerm`, ecc.).
- Cmd+S e Cmd+H al posto di Ctrl; Cmd+⌫ elimina. I tasti F richiedono Fn.
- Sul disco del Mac `File` e `file` sono lo stesso nome: scaricando non viene
  sovrascritto il primo con il secondo, e la sincronizzazione li segnala come conflitto.
- L'aspetto è quello di GTK, non di un'app nativa.

## Cosa fa

- Siti salvati, raggruppati in cartelle; password nel portachiavi di sistema.
- Doppio pannello locale/remoto: carica, scarica, trascina, rinomina, elimina, permessi.
- **Terminale SSH** nella cartella remota corrente. Con password salvata accede da solo,
  altrimenti la chiede nel terminale. La password non passa dalla riga di comando.
- Doppio clic: apre con l'editor predefinito (`subl`) e ricarica a ogni salvataggio.
  Tasto destro → *Apri con* per scegliere sul momento.
- Indietro, avanti e home in entrambi i pannelli; creazione di link simbolici.
- Cartella temporanea per i file in modifica a scelta, nelle Preferenze.
- Sincronizzazione di cartelle: carica, scarica o in entrambe le direzioni, sempre con
  l'elenco delle operazioni da controllare prima di eseguirle.
- Importa i siti (password comprese) da `WinSCP.ini`.

## Sincronizzazione

Si confrontano data e dimensione. In una direzione sola, un file di pari dimensione e più
recente a destinazione è considerato aggiornato; se è più recente ma diverso compare
nell'elenco non spuntato. «Entrambe» non elimina mai nulla. L'eliminazione, se scelta,
è definitiva sul server e va nel cestino in locale. Link simbolici ed elementi esclusi
sono ignorati da tutti e due i lati.

## Scorciatoie

F2 rinomina · F4 apri nell'editor · F5 carica/scarica · F7 nuova cartella ·
Alt+←/→ indietro/avanti · Alt+Home home · Ctrl+S sincronizza · F9 terminale · Canc elimina · Ctrl+H file nascosti · Backspace cartella superiore.

## Da sapere

- Solo SFTP/SSH: niente FTP, WebDAV, S3, né server solo-SCP.
- La ricarica automatica funziona finché la scheda resta aperta.
- Le copie dei file aperti restano nella cartella temporanea scelta (predefinita
  `~/.cache/traghetto/edit`), in sottocartelle leggibili solo da te. Ogni salvataggio
  viene caricato sul server dopo circa 1-2 secondi.
- Le chiavi `.ppk` di PuTTY vanno convertite (pacchetto `putty-tools`, o `brew install putty`):
  `puttygen chiave.ppk -O private-openssh -o chiave`.
- Per importare da Windows: in WinSCP *Strumenti → Esporta/Backup configurazione*
  salva un file INI (senza password principale). **Quel file contiene le password in
  forma reversibile: cancellalo dopo l'importazione.**

## Sviluppo

```bash
python3 -m traghetto
```

```bash
python3 -m unittest discover tests
```

Licenza: GPL-3.0-or-later (l'importazione da WinSCP deriva dal suo codice).
