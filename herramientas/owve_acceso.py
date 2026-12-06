# -*- coding: utf-8 -*-
"""
OWVE Acceso - herramienta del administrador de Hartley Coffee.
Compatible con Python 3.4 (Windows XP) y versiones posteriores.

Funciones:
  1) Codigo de turno de hoy para un cajero (16 caracteres, cambia cada dia).
  2) Hash de la contrasena del administrador (para ADMIN_PASSWORD_HASH).
  3) Generar secretos nuevos (SECRET_KEY y DAILY_SECRET) para Render.

El secreto diario (DAILY_SECRET) se guarda SOLO en este equipo, en el archivo
secreto_turno.txt junto a este script. Ese archivo esta en .gitignore: nunca
debe subirse a GitHub.
"""
from __future__ import print_function

import binascii
import datetime
import getpass
import hashlib
import hmac
import os
import random

# Debe ser identico al de app.py (sin 0/O ni 1/I para evitar confusiones).
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secreto_turno.txt")
PBKDF2_ITERATIONS = 600000


def leer_secreto():
    """Lee DAILY_SECRET desde el archivo local o lo pide por teclado."""
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "r") as f:
            valor = f.read().strip()
        if valor:
            return valor
    valor = getpass.getpass("Pega el DAILY_SECRET (no se vera en pantalla): ").strip()
    if valor and input("Guardarlo en secreto_turno.txt para la proxima vez? (s/n): ").strip().lower() == "s":
        with open(SECRET_FILE, "w") as f:
            f.write(valor)
        print("Guardado. Recuerda: ese archivo NO se sube a GitHub.")
    return valor


def codigo_turno(secreto, usuario, fecha_iso):
    """HMAC-SHA256(secreto, 'usuario|AAAA-MM-DD') -> 16 simbolos base 32.
    Es el mismo calculo que hace el servidor en app.py (shift_code)."""
    mensaje = ("%s|%s" % (usuario.lower(), fecha_iso)).encode("utf-8")
    digest = hmac.new(secreto.encode("utf-8"), mensaje, hashlib.sha256).digest()
    numero = int.from_bytes(digest[:10], "big")
    simbolos = []
    for _ in range(16):
        simbolos.append(CODE_ALPHABET[numero & 31])
        numero >>= 5
    return "".join(simbolos)


def agrupar(codigo):
    return "-".join(codigo[i:i + 4] for i in range(0, len(codigo), 4))


def opcion_codigo():
    secreto = leer_secreto()
    if not secreto:
        print("Sin DAILY_SECRET no se puede generar el codigo.")
        return
    usuario = input("Usuario del cajero (ej: barista1): ").strip().lower()
    if not usuario:
        return
    hoy = datetime.date.today().isoformat()  # el equipo debe estar en hora de Chile
    print("")
    print("  Fecha  : %s" % hoy)
    print("  Usuario: %s" % usuario)
    print("  Codigo : %s" % agrupar(codigo_turno(secreto, usuario, hoy)))
    print("")
    print("  Valido solo hoy. A medianoche deja de funcionar.")


def opcion_hash():
    """Genera un hash en el formato de Werkzeug: pbkdf2:sha256:N$sal$hash"""
    while True:
        clave = getpass.getpass("Nueva contrasena de administrador (min. 12): ")
        if len(clave) < 12:
            print("Muy corta. Usa al menos 12 caracteres.")
            continue
        if clave != getpass.getpass("Repitela: "):
            print("No coinciden.")
            continue
        break
    rnd = random.SystemRandom()
    sal = "".join(rnd.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
                  for _ in range(16))
    print("Calculando (%d iteraciones, puede tardar unos segundos)..." % PBKDF2_ITERATIONS)
    dk = hashlib.pbkdf2_hmac("sha256", clave.encode("utf-8"), sal.encode("utf-8"), PBKDF2_ITERATIONS)
    resultado = "pbkdf2:sha256:%d$%s$%s" % (PBKDF2_ITERATIONS, sal, binascii.hexlify(dk).decode("ascii"))
    print("")
    print("Copia esto en Render como ADMIN_PASSWORD_HASH:")
    print(resultado)


def opcion_secretos():
    rnd = random.SystemRandom()
    secret_key = binascii.hexlify(os.urandom(32)).decode("ascii")
    daily = "".join(rnd.choice(CODE_ALPHABET) for _ in range(32))
    print("")
    print("Pega estos valores en Render > Environment:")
    print("  SECRET_KEY   = %s" % secret_key)
    print("  DAILY_SECRET = %s" % daily)
    print("")
    print("Ojo: si cambias DAILY_SECRET, cambian todos los codigos de turno.")
    if input("Guardar DAILY_SECRET en secreto_turno.txt? (s/n): ").strip().lower() == "s":
        with open(SECRET_FILE, "w") as f:
            f.write(daily)
        print("Guardado.")


def main():
    while True:
        print("")
        print("==============================================")
        print("  OWVE Acceso - Hartley Coffee")
        print("==============================================")
        print("  1) Codigo de turno de hoy (cajero)")
        print("  2) Hash de contrasena del administrador")
        print("  3) Generar secretos nuevos para Render")
        print("  0) Salir")
        op = input("Opcion: ").strip()
        if op == "1":
            opcion_codigo()
        elif op == "2":
            opcion_hash()
        elif op == "3":
            opcion_secretos()
        elif op == "0":
            break


if __name__ == "__main__":
    main()
