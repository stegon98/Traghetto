"""Importa i siti da un WinSCP.ini (WinSCP: Preferenze > Archiviazione > File INI).

La decodifica delle password deriva da source/core/Security.cpp di WinSCP (GPL-3.0).
Vale solo senza "password principale".
"""

# SPDX-License-Identifier: GPL-3.0-or-later

from urllib.parse import unquote_to_bytes

from .config import Site

MAGIC = 0xA3
FLAG = 0xFF
BOM = b"\xef\xbb\xbf"
SSH_PROTOCOLS = {0, 1, 2}  # SCP, SFTP con ripiego, solo SFTP


def decrypt_password(encrypted, key):
    try:
        data = bytes.fromhex(encrypted)
    except ValueError:
        return None
    values = iter((~(b ^ MAGIC)) & 0xFF for b in data)
    try:
        flag = next(values)
        if flag == FLAG:
            version = next(values)
            if version == 0:
                length = next(values)
            elif version == 2:
                length = (next(values) << 8) + next(values)
            else:
                return None
        else:
            length = flag
        for _ in range(next(values)):
            next(values)
        result = bytes(next(values) for _ in range(length))
    except (StopIteration, RuntimeError):
        return None
    if flag == FLAG:
        prefix = key.encode("utf-8")
        if not result.startswith(prefix):
            return None
        result = result[len(prefix):]
    return result.decode("utf-8", "replace")


def unescape(text):
    raw = unquote_to_bytes(text)
    if raw.startswith(BOM):
        return raw[len(BOM):].decode("utf-8", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def read_sections(text):
    sections, current = {}, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
        elif current is not None and "=" in line and not line.startswith(";"):
            key, value = line.split("=", 1)
            current[key] = value
    return sections


def parse_ini(text):
    """Ritorna ([(Site, password o None)], [avvisi])."""
    sections = read_sections(text)
    found, warnings = [], []
    master = sections.get("Configuration\\Security", {}).get("UseMasterPassword") == "1"
    for section, values in sections.items():
        if not section.startswith("Sessions\\"):
            continue
        full_name = unescape(section[len("Sessions\\"):])
        if full_name == "Default Settings":
            continue
        folder, _, name = full_name.rpartition("/")
        host = unescape(values.get("HostName", ""))
        if not host:
            continue
        protocol = int(values.get("FSProtocol", "") or 1)
        if protocol not in SSH_PROTOCOLS:
            warnings.append(f"{full_name}: non è un sito SSH/SFTP (FTP, WebDAV o S3), saltato")
            continue
        user = unescape(values.get("UserName", ""))
        site = Site(name=name, folder=folder, host=host, user=user,
                    port=int(values.get("PortNumber", "") or 22),
                    remote_dir=unescape(values.get("RemoteDirectory", "")))
        password = None
        if values.get("PasswordPlain"):
            password = unescape(values["PasswordPlain"])
        elif values.get("Password"):
            if not master:
                password = decrypt_password(values["Password"], user + host)
            if password is None:
                warnings.append(f"{full_name}: password non decodificabile"
                                + (" (password principale attiva)" if master else ""))
        site.save_password = bool(password)
        key = unescape(values.get("PublicKeyFile", ""))
        if key:
            warnings.append(f"{full_name}: usava la chiave «{key}»: copiala su Linux, "
                            "convertila in formato OpenSSH se è un .ppk e indicala nel sito")
        if values.get("Tunnel") == "1" or values.get("ProxyMethod", "0") not in ("", "0"):
            warnings.append(f"{full_name}: tunnel/proxy non importato, "
                            "configuralo in ~/.ssh/config")
        found.append((site, password or None))
    return found, warnings


def read_file(path):
    with open(path, "rb") as handle:
        data = handle.read(20 * 1024 * 1024)
    try:
        return parse_ini(data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return parse_ini(data.decode("cp1252", "replace"))
