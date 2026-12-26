import os
import sys


def main():
    # Quando ssh ci richiama per chiedere una password non va caricata l'interfaccia.
    if os.environ.get("TRAGHETTO_ASKPASS"):
        from traghetto.sshcmd import askpass_main
        sys.exit(askpass_main(sys.argv[1] if len(sys.argv) > 1 else ""))
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        from traghetto.selftest import run as selftest
        sys.exit(selftest())
    if len(sys.argv) > 2 and sys.argv[1] == "ssh":
        from traghetto.sshcmd import run_in_terminal
        cwd = sys.argv[4] if len(sys.argv) > 4 and sys.argv[3] == "--cwd" else ""
        sys.exit(run_in_terminal(sys.argv[2], cwd))
    from traghetto.ui.app import run
    sys.exit(run(sys.argv))


if __name__ == "__main__":
    main()
