"""Connessione SFTP con thread dedicato, autenticazione e riconnessione automatica."""

import queue
import threading

from . import config, sshcmd
from .sftp import ConnectionLost, SftpClient


class Credentials:
    """Segreti di un sito, condivisi tra le connessioni della stessa scheda.

    `prompt(text, secret)` chiede all'utente e ritorna la risposta o None.
    """

    def __init__(self, site, prompt):
        self.site = site
        self.prompt = prompt
        self.answers = {}
        self.lock = threading.Lock()

    def answerer(self):
        """Gestore per un singolo tentativo di connessione."""
        asked = set()
        identity = {}
        refused = []

        def answer(text):
            with self.lock:
                if refused:  # l'utente ha annullato: ssh riprova, noi non richiediamo
                    return None
                retry = text in asked
                asked.add(text)
                if sshcmd.is_confirmation(text):
                    return self.prompt(text, False)
                if not retry:
                    if text in self.answers:
                        return self.answers[text]
                    if not identity:
                        user, hosts = sshcmd.effective_identity(self.site)
                        identity.update(user=user, hosts=hosts)
                    if self.site.save_password and sshcmd.is_password_prompt_for(
                            text, identity["user"], identity["hosts"]):
                        stored = config.load_password(self.site.id)
                        if stored is not None:
                            return stored
                # Non salvata, oppure rifiutata dal server: la chiediamo.
                reply = self.prompt(text, True)
                if reply is None:
                    refused.append(True)
                else:
                    self.answers[text] = reply
                return reply

        return answer


class Session:
    """Esegue le operazioni in ordine su un thread proprio.

    `post(fn, *args)` riporta i risultati sul thread dell'interfaccia.
    """

    def __init__(self, credentials, askpass, post, argv=None):
        self.credentials = credentials
        self.askpass = askpass
        self.post = post
        self.argv = argv or sshcmd.sftp_argv(credentials.site)
        self.client = None
        self.closed = False
        self.jobs = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, operation, done=None, failed=None):
        self.jobs.put((operation, done, failed))

    def _connect(self):
        token, env = self.askpass.env_for(self.credentials.answerer())
        try:
            return SftpClient(self.argv, env)
        except ConnectionLost:
            self.credentials.answers.clear()
            raise
        finally:
            self.askpass.forget(token)

    def _run(self):
        while True:
            job = self.jobs.get()
            if job is None or self.closed:
                break
            operation, done, failed = job
            try:
                if self.client is None or not self.client.alive:
                    if self.client:
                        self.client.close()
                    self.client = None
                    self.client = self._connect()
                result = operation(self.client)
            except BaseException as error:  # il thread non deve morire
                if isinstance(error, ConnectionLost) and self.client:
                    self.client.close()
                    self.client = None
                if failed and not self.closed:
                    self.post(failed, error)
            else:
                if done and not self.closed:
                    self.post(done, result)
        if self.client:
            self.client.close()

    def close(self):
        self.closed = True
        self.jobs.put(None)
        client = self.client
        if client and client.alive:
            client._proc.kill()  # sblocca un trasferimento in corso
