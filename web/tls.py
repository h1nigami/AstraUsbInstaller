"""Сертификат панели: самоподписанный по умолчанию или свой из настроек."""

import ipaddress
import os
import shutil
import socket
import ssl
import subprocess


def local_ips():
    """IPv4-адреса станции, кроме петли; адрес исходящего маршрута — первым."""
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # пакет не уходит, это только выбор маршрута
            found.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(found) if not ipaddress.ip_address(ip).is_loopback]


def ensure_self_signed(directory):
    """Создать (если нет) сертификат на 10 лет; вернуть пути (cert, key)."""
    cert, key = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    if os.path.isfile(cert) and os.path.isfile(key):
        return cert, key
    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError("Не найден openssl: создать сертификат нельзя, укажите свой в настройках")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    san = ",".join(["DNS:localhost", "IP:127.0.0.1"] + [f"IP:{ip}" for ip in local_ips()])
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                    "-subj", "/CN=BestCam", "-addext", f"subjectAltName={san}",
                    "-keyout", key, "-out", cert],
                   check=True, capture_output=True, timeout=60)
    for path in (cert, key):
        os.chmod(path, 0o600)
    return cert, key


def make_context(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
